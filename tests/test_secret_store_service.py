"""Save and use secrets in a registered store, through a real worker process."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from sandbox.secrets.models import SecretBrokerError
from sandbox.secrets.ownership.protocol import ProtocolError, WorkerError
from sandbox.secrets.stores.broker import StoreSession
from sandbox.secrets.stores.config import load_stores
from tests.secret_store_support import CREATE_ONLY_STORE, OPEN_STORE, ChildAdapter, Machine


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.machine = Machine(Path(directory.name))
        self.service = self.machine.service()

    def refused(self, code: str, call, *args, **kwargs) -> SecretBrokerError:
        with self.assertRaises(SecretBrokerError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertTrue(self.machine.holds_no_value(str(caught.exception.as_dict())))
        return caught.exception

    def save(self, key="NEW_KEY", value=None, *, store="personal", folder="/shared", **options):
        value = value if value is not None else self.machine.value()
        return value, self.service.set(store, folder, key, value, **options)


class Saving(StoreCase):
    def test_a_new_key_is_created_and_read_back_before_it_is_reported(self) -> None:
        value, result = self.save()
        self.assertEqual(self.machine.stored("project-p", "/shared"), {"NEW_KEY": value})
        self.assertEqual((result["ok"], result["action"], result["store"], result["folder"]),
                         (True, "created", "personal", "/shared"))
        self.assertTrue(result["login_closed"])
        self.assertTrue(self.machine.holds_no_value(result))
        self.assertEqual(self.machine.requests(), [
            ["login", "personal-writer"], ["get", "NEW_KEY", False], ["post", "NEW_KEY"],
            ["get", "NEW_KEY", True], ["revoke"]])

    def test_create_is_the_default_and_never_overwrites(self) -> None:
        first, _ = self.save()
        self.refused("intent_conflict", self.save)
        self.assertEqual(self.machine.stored("project-p", "/shared"), {"NEW_KEY": first})

    def test_replace_needs_the_key_and_changes_it(self) -> None:
        self.refused("intent_conflict", self.save, intent="replace")
        _first, before = self.save()
        second, after = self.save(intent="replace")
        self.assertEqual(after["action"], "updated")
        self.assertNotEqual(before["revision"], after["revision"])
        self.assertEqual(self.machine.stored("project-p", "/shared"), {"NEW_KEY": second})

    def test_the_same_value_can_be_left_in_place(self) -> None:
        value, before = self.save()
        self.machine.requests()
        for intent in ("create", "replace"):
            _, again = self.save(value=value, intent=intent, skip_unchanged=True)
            self.assertEqual((again["action"], again["revision"]),
                             ("already_current", before["revision"]))
        self.assertNotIn("post", [request[0] for request in self.machine.requests()])
        self.refused("intent_conflict", self.save, skip_unchanged=True)

    def test_a_revision_guards_an_update(self) -> None:
        _first, before = self.save()
        second, after = self.save(intent="replace", expected_revision=before["revision"])
        self.refused("revision_conflict", self.save, intent="replace",
                     expected_revision=before["revision"])
        self.refused("revision_conflict", self.save, key="OTHER", intent="replace",
                     expected_revision=after["revision"])
        self.assertEqual(self.machine.stored("project-p", "/shared"), {"NEW_KEY": second})

    def test_a_key_moves_from_a_file_source_without_passing_the_caller(self) -> None:
        result = self.service.set("personal", "/asb", "LOCAL_KEY", reference=("personal", "LOCAL_KEY"))
        self.assertEqual(self.machine.stored("project-p", "/asb"), {"LOCAL_KEY": self.machine.local})
        self.assertTrue(self.machine.holds_no_value(result, self.machine.audit()))
        self.refused("key_missing", self.service.set, "personal", "/asb", "ABSENT",
                     reference=("personal", "ABSENT"))

    def test_a_generated_value_is_stored_and_not_shown(self) -> None:
        result = self.service.set("personal", "/asb", "MADE", generator="random-base64url-32-v1")
        made = self.machine.stored("project-p", "/asb")["MADE"]
        self.assertEqual(len(made), 43)
        self.assertNotIn(made, str(result))
        self.refused("profile_unknown", self.service.set, "personal", "/asb", "MORE", generator="own")

    def test_a_value_with_the_wrong_shape_never_leaves_the_machine(self) -> None:
        self.refused("shape_failed", self.save, value="short", validation_profile="opaque-token-v1")
        for value in (" padded", "bell\x07inside", "x" * 65_537):
            with self.subTest(length=len(value)), self.assertRaises(SecretBrokerError):
                self.save(value=value)
        self.assertEqual(self.machine.requests(), [])

    def test_what_the_server_did_instead_is_reported(self) -> None:
        for behavior, code in (("denied", "provider_denied"), ("limited", "provider_rate_limited"),
                               ("refused", "store_refused"), ("approval", "store_approval_pending"),
                               ("raced", "intent_conflict"), ("dropped", "store_unconfirmed")):
            with self.subTest(behavior=behavior):
                self.machine.change(script={"NEW_KEY": behavior}, items={})
                self.refused(code, self.save)
        self.machine.change(script={}, no_folder=["/shared"], items={})
        self.refused("store_folder_missing", self.save)

    def test_a_lost_answer_is_settled_by_reading(self) -> None:
        self.machine.change(script={"NEW_KEY": "lost_answer"})
        value, result = self.save()
        self.assertEqual(result["action"], "created")
        self.assertEqual(self.machine.stored("project-p", "/shared"), {"NEW_KEY": value})
        self.assertEqual([r[0] for r in self.machine.requests()].count("post"), 1)

    def test_an_accepted_save_that_cannot_be_confirmed_is_not_a_success(self) -> None:
        for behavior in ("overwritten", "unreadable"):
            for intent in ("create", "replace"):
                with self.subTest(behavior=behavior, intent=intent):
                    self.machine.change(script={}, items={})
                    if intent == "replace":
                        self.save()
                    self.machine.change(script={"NEW_KEY": behavior})
                    self.refused("store_unconfirmed", self.save, intent=intent)

    def test_a_key_deleted_right_before_the_update_is_reported_as_missing(self) -> None:
        self.save()
        self.machine.change(script={"NEW_KEY": "deleted_first"})
        error = self.refused("intent_conflict", self.save, intent="replace")
        self.assertIn("does not have this key", str(error))

    def test_the_worker_compares_the_revision_again(self) -> None:
        _value, saved = self.save()
        self.machine.requests()
        self.machine.change(script={"NEW_KEY": "moves"})
        self.refused("revision_conflict", self.save, intent="replace",
                     expected_revision=saved["revision"])
        self.assertEqual([request[0] for request in self.machine.requests()],
                         ["login", "get", "get", "revoke"])

    def test_a_broken_answer_after_the_request_is_uncertain(self) -> None:
        original = StoreSession._require_channel

        class Broken:
            def __init__(self, channel) -> None:
                self.channel = channel

            def __getattr__(self, name):
                return getattr(self.channel, name)

            def recv_json(self, *expected):
                self.channel.recv_json(*expected)
                raise ProtocolError()
        with patch.object(StoreSession, "_require_channel", lambda session: Broken(original(session))):
            self.refused("store_unconfirmed", self.save)
        self.assertEqual([r[0] for r in self.machine.requests()].count("post"), 1)

    def test_a_reference_must_be_a_file(self) -> None:
        with patch.object(self.service._secrets, "_is_provider_source", lambda _source: True):
            self.refused("update_denied", self.service.set, "personal", "/asb", "NEW_KEY",
                         reference=("vault", "NEW_KEY"))
        self.assertEqual(self.machine.requests(), [])

    def test_an_unreachable_server_saves_nothing_anywhere(self) -> None:
        self.machine.change(down=True)
        before = self.machine.personal.read_bytes()
        error = self.refused("endpoint_unreachable", self.save)
        self.assertIn("Nothing was read or saved", error.remedy)
        self.assertEqual(self.machine.personal.read_bytes(), before)

    def test_a_sign_out_that_failed_is_visible(self) -> None:
        self.machine.change(revoke_fails=True)
        _value, result = self.save()
        self.assertEqual((result["ok"], result["login_closed"]), (True, False))


class Limits(StoreCase):
    def test_a_store_does_only_what_it_was_registered_for(self) -> None:
        self.save(store="office")
        self.refused("store_operation_denied", self.save, store="office", intent="replace")
        self.refused("store_read_only", self.save, store="live", folder="/production")
        self.refused("store_unknown", self.save, store="other")
        self.refused("store_folder_unknown", self.save, folder="/else")
        self.refused("store_folder_required", self.save, folder=None)
        _value, result = self.save(key="SECOND", store="office", folder=None)
        self.assertEqual(result["folder"], "/shared")

    def test_a_key_name_is_exact_and_bounded(self) -> None:
        for key in ("lower", "WITH-DASH", "", "../UP", "A" * 129, "A\n"):
            with self.subTest(key=key[:12]):
                self.refused("key_invalid", self.save, key=key)
        self.refused("selection_invalid", self.service.inspect, "personal", "/shared", ())

    def test_a_changed_registration_needs_a_new_login(self) -> None:
        cases = {
            "wider rules": {"office": {**CREATE_ONLY_STORE, "operations": ["create", "replace"]}},
            "more folders": {"office": {**CREATE_ONLY_STORE, "folders": ["/more", "/shared"]}},
            "other server": {"office": {**CREATE_ONLY_STORE, "endpoint": "https://other.example.invalid"}},
            "no questions": {"office": {**CREATE_ONLY_STORE, "confirmWrites": True}},
        }
        for name, stores in cases.items():
            with self.subTest(change=name):
                self.machine.register(stores)
                service = self.machine.service(confirm=lambda *_args: None)
                self.machine.requests()
                self.refused("credential_missing", service.set, "office", "/shared", "NEW_KEY",
                             self.machine.value())
                self.assertEqual(self.machine.requests(), [])

    def test_a_new_key_name_needs_no_new_login(self) -> None:
        for number in range(3):
            _value, result = self.save(key=f"KEY_{number}")
            self.assertEqual(result["action"], "created")

    def test_saving_can_need_the_owner_every_time(self) -> None:
        self.machine.register({"office": {**CREATE_ONLY_STORE, "confirmWrites": True}})
        self.machine.sign_in()
        asked = []

        def says_no(store, folder, key, intent):
            asked.append((store.name, folder, key, intent))
            raise SecretBrokerError("confirmation_failed", "no")
        self.refused("confirmation_required", self.machine.service().set, "office", None, "NEW_KEY",
                     self.machine.value())
        self.refused("confirmation_failed", self.machine.service(confirm=says_no).set, "office", None,
                     "NEW_KEY", self.machine.value())
        self.assertEqual(asked, [("office", "/shared", "NEW_KEY", "create")])
        self.assertEqual(self.machine.requests(), [])
        self.machine.service(confirm=lambda *_args: None).set("office", None, "NEW_KEY",
                                                              self.machine.value())
        self.assertIn("NEW_KEY", self.machine.stored("project-o", "/shared"))

    def test_a_locked_key_store_says_so(self) -> None:
        self.machine.change(locked=True)
        self.refused("credential_locked", self.save)

    def test_the_audit_names_the_place_and_never_the_value(self) -> None:
        self.save()
        self.refused("intent_conflict", self.save)
        events = [(event["phase"], event["operation"], event["source"], event["destination"],
                   event["keys"], event["decision"], event["reason_code"])
                  for event in self.machine.audit()]
        place = ("set", "store:personal", "/shared", ["NEW_KEY"])
        self.assertEqual(events, [
            ("intent", *place, "requested", None), ("outcome", *place, "succeeded", "created"),
            ("intent", *place, "requested", None), ("outcome", *place, "refused", "intent_conflict")])
        self.assertTrue(self.machine.holds_no_value(self.machine.audit()))


class Worker(StoreCase):
    """The worker does not trust the process that started it."""

    def session(self, store: str, capability: str, names=("NEW_KEY",)) -> StoreSession:
        grant = load_stores(self.machine.home)[store].grant(
            capability, "/shared", tuple(names), home=self.machine.home)
        return ChildAdapter(self.machine.state_file).open_session(grant, deadline=time.time() + 20)

    def test_a_request_outside_the_grant_never_reaches_the_server(self) -> None:
        def save(name="NEW_KEY", intent="create"):
            return {"op": "save", "name": name, "intent": intent, "skipUnchanged": False,
                    "expected": None}
        cases = {
            "replace in a create-only store": ("office", "write", save(intent="replace")),
            "save with a reading login": ("personal", "read", save()),
            "read with a saving login": ("personal", "write", {"op": "read", "names": ["NEW_KEY"]}),
            "a name that was not granted": ("personal", "write", save(name="OTHER")),
            "an operation that does not exist": ("personal", "read", {"op": "list"}),
        }
        for name, (store, capability, frame) in cases.items():
            with self.subTest(case=name):
                with self.session(store, capability) as session:
                    channel = session._require_channel()
                    with self.assertRaises((ProtocolError, WorkerError)):
                        channel.send_json(frame)
                        if frame["op"] == "save":
                            channel.send_value(bytearray(b"synthetic"))
                        channel.recv_json("saved")
                    session._broken = True
                self.assertLessEqual({request[0] for request in self.machine.requests()},
                                     {"login", "revoke"})

    def test_one_session_saves_a_name_once(self) -> None:
        with self.session("personal", "write") as session:
            options = dict(intent="create", skip_unchanged=False, expected=None)
            self.assertEqual(session.save("NEW_KEY", bytearray(b"synthetic"), **options)[0], "created")
            self.refused("authority_mismatch", session.save, "NEW_KEY", bytearray(b"synthetic"), **options)


class Using(StoreCase):
    def test_a_name_check_does_not_read_a_value(self) -> None:
        self.save()
        self.machine.requests()
        result = self.service.inspect("personal", "/shared", ["NEW_KEY", "ABSENT"])
        self.assertEqual([(entry["key"], entry["state"]) for entry in result["entries"]],
                         [("NEW_KEY", "present"), ("ABSENT", "missing")])
        self.assertEqual(self.machine.requests(), [
            ["login", "personal-reader"], ["get", "NEW_KEY", False], ["get", "ABSENT", False],
            ["revoke"]])

    def test_metadata_gives_the_shape_and_the_revision_of_the_last_save(self) -> None:
        _value, saved = self.save()
        result = self.service.inspect("personal", "/shared", ["NEW_KEY"], mode="metadata")
        entry, = result["entries"]
        self.assertEqual((entry["length_bucket"], entry["revision"]), ("32-63", saved["revision"]))
        self.assertTrue(self.machine.holds_no_value(result))
        self.refused("mode_invalid", self.service.inspect, "personal", "/shared", ["NEW_KEY"],
                     mode="masked")
        self.refused("exact_length_denied", self.service.inspect, "personal", "/shared", ["NEW_KEY"],
                     mode="metadata", exact_length=True)

    def test_metadata_uses_one_login_and_shows_a_failed_sign_out(self) -> None:
        self.save()
        self.machine.requests()
        self.machine.change(revoke_fails=True)
        result = self.service.inspect("personal", "/shared", ["NEW_KEY"], mode="metadata")
        self.assertFalse(result["login_closed"])
        self.assertEqual([request[0] for request in self.machine.requests()],
                         ["login", "get", "get", "revoke"])

    def test_a_key_that_vanishes_during_a_look_is_missing(self) -> None:
        self.save()
        self.save(key="OTHER")
        self.machine.change(script={"NEW_KEY": "vanishes"})
        result = self.service.inspect("personal", "/shared", ["NEW_KEY", "OTHER"], mode="metadata")
        self.assertEqual([(entry["key"], entry["state"], "length_bucket" in entry)
                          for entry in result["entries"]],
                         [("NEW_KEY", "missing", False), ("OTHER", "present", True)])
        self.assertEqual(result["count"], 1)

    def test_a_shape_check_reads_one_key(self) -> None:
        self.save()
        result = self.service.validate("personal", "/shared", "NEW_KEY", "opaque-token-v1")
        self.assertEqual(result["validation"]["checks"]["length"], "pass")
        self.refused("key_missing", self.service.validate, "personal", "/shared", "ABSENT",
                     "opaque-token-v1")

    def test_a_command_gets_the_named_keys_and_its_output_is_filtered(self) -> None:
        first, _ = self.save(key="FIRST")
        second, _ = self.save(key="SECOND")
        self.save(key="THIRD")
        code = ("import os; print(os.environ['ONE'], os.environ['SECOND'], len(os.environ['ONE']), "
                "'THIRD' in os.environ or 'SYNTHETIC_PARENT_NAME' in os.environ)")
        with patch.dict(os.environ, {"SYNTHETIC_PARENT_NAME": "1"}):
            result = self.service.run("personal", "/shared", [("FIRST", "ONE"), ("SECOND", "SECOND")],
                                      [sys.executable, "-I", "-c", code])
        self.assertTrue(self.machine.holds_no_value(result))
        self.assertIn(f"{len(first)} False", result["result"]["output"])
        self.assertNotIn(second, result["result"]["output"])

    def test_a_command_that_cannot_run_costs_no_sign_in(self) -> None:
        self.save()
        self.machine.requests()
        run = self.service.run
        self.refused("destination_denied", run, "personal", "/shared", [("NEW_KEY", "LD_PRELOAD")], ["true"])
        self.refused("command_invalid", run, "personal", "/shared", [("NEW_KEY", "A")], [])
        for limits in ({"timeout_seconds": 0}, {"timeout_seconds": 1_801}, {"max_output_bytes": 0}):
            self.refused("command_invalid", run, "personal", "/shared", [("NEW_KEY", "A")], ["true"],
                         **limits)
        with self.assertRaises(SecretBrokerError):
            run("personal", "/shared", [("NEW_KEY", "A")], ["sudo", "true"])
        self.assertEqual(self.machine.requests(), [])
        self.refused("key_missing", run, "personal", "/shared", [("ABSENT", "A")], ["true"])

    def test_an_answer_that_does_not_fit_is_refused(self) -> None:
        self.save()
        for behavior in ("hidden", "elsewhere"):
            with self.subTest(behavior=behavior):
                self.machine.change(script={"NEW_KEY": behavior})
                self.refused("response_invalid", self.service.validate, "personal", "/shared",
                             "NEW_KEY", "opaque-token-v1")


class Logins(StoreCase):
    def test_the_owner_approves_once_and_the_login_is_tested(self) -> None:
        state = self.machine.state()
        clients = state["clients"]
        self.machine.change(logins={})
        seen = []

        def read(store, capabilities):
            seen.append(capabilities)
            return {name: clients[store.client_for(name)] for name in capabilities}
        for _repeat in range(2):    # A login that stopped half-way is repaired by a second one.
            result = self.service.login("personal", read, approve=lambda store: seen.append(store.name))
            self.assertEqual((result["ok"], result["logins"]), (True, {"read": "ready", "write": "ready"}))
        self.assertEqual(seen, ["personal", ("read", "write")] * 2)
        self.assertTrue(self.machine.holds_no_value(result, self.machine.audit()))
        self.save()

    def test_nothing_is_asked_or_kept_without_the_approval(self) -> None:
        self.machine.change(logins={})

        def says_no(_store):
            raise SecretBrokerError("confirmation_failed", "no")
        self.refused("confirmation_failed", self.service.login, "personal",
                     lambda *_args: self.fail("asked for a login"), approve=says_no)
        self.assertEqual(self.machine.state()["logins"], {})

    def test_one_login_cannot_serve_as_both(self) -> None:
        self.machine.change(logins={})
        same = self.machine.value()
        self.refused("input_invalid", self.service.login, "personal",
                     lambda _store, names: dict.fromkeys(names, same), approve=lambda _store: None)
        self.assertEqual(self.machine.state()["logins"], {})

    def test_a_damaged_login_does_not_replace_a_good_one(self) -> None:
        before = self.machine.state()["logins"]
        for damaged in ("tab\tinside", "\x1b[A", "two words", "x" * 4_097, ""):
            with self.subTest(length=len(damaged)):
                self.refused("input_invalid", self.service.login, "personal",
                             lambda _store, _names: {"read": "synthetic", "write": damaged},
                             approve=lambda _store: None)
        self.assertEqual(self.machine.state()["logins"], before)

    def test_a_store_for_reading_keeps_one_login(self) -> None:
        clients = self.machine.state()["clients"]
        result = self.service.login("live", lambda store, names: {
            name: clients[store.client_for(name)] for name in names}, approve=lambda _store: None)
        self.assertEqual(result["logins"], {"read": "ready"})

    def test_check_reports_each_login(self) -> None:
        self.assertTrue(self.service.check("personal")["ok"])
        clients = self.machine.state()["clients"]
        self.machine.change(clients={**clients, "personal-writer": self.machine.value()})
        result = self.service.check("personal")
        self.assertEqual((result["ok"], result["logins"]),
                         (False, {"read": "ready", "write": "authentication_denied"}))
        self.assertEqual([(event["phase"], event["decision"], event["reason_code"])
                          for event in self.machine.audit()],
                         [("intent", "requested", None), ("outcome", "succeeded", None),
                          ("intent", "requested", None),
                          ("outcome", "failed", "authentication_denied")])

    def test_check_shows_a_failed_sign_out(self) -> None:
        self.assertTrue(self.service.check("personal")["login_closed"])
        self.machine.change(revoke_fails=True)
        result = self.service.check("personal")
        self.assertEqual((result["ok"], result["login_closed"]), (True, False))

    def test_the_list_shows_the_registration(self) -> None:
        stores = {store["store"]: store for store in self.service.registered()["stores"]}
        self.assertEqual(sorted(stores), ["live", "office", "personal"])
        self.assertEqual((stores["live"]["operations"], stores["office"]["operations"]), ([], ["create"]))
        self.assertEqual(stores["personal"]["endpoint"], OPEN_STORE["endpoint"])


if __name__ == "__main__":
    unittest.main()

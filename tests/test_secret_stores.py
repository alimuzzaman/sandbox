"""The store registration file, the login binding, and what the worker accepts."""

from __future__ import annotations

import ast
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest

from sandbox.secrets.credentials.base import (
    CREDENTIAL_SERVICE, OWNERSHIP_CREDENTIAL_SERVICE, STORE_CREDENTIAL_SERVICE, locator_for_policy,
)
from sandbox.secrets.models import SecretBrokerError
from sandbox.secrets.ownership.worker import _Worker
from sandbox.secrets.stores import config
from sandbox.secrets.stores.models import validate_store_grant
from sandbox.secrets.stores.worker import StoreWorker
from tests.secret_store_support import CREATE_ONLY_STORE, OPEN_STORE, READ_ONLY_STORE


REPO = Path(__file__).resolve().parents[1]


def document(**stores) -> bytes:
    return json.dumps({"version": 1, "stores": stores}).encode()


class Registration(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        self.file = self.home / config.STORES_FILE

    def write(self, content: bytes, mode: int = 0o600) -> None:
        self.file.write_bytes(content)
        self.file.chmod(mode)

    def invalid(self, call, *args) -> None:
        with self.assertRaises(SecretBrokerError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, "store_config_invalid")

    def test_no_file_means_no_stores(self) -> None:
        self.assertEqual(config.load_stores(self.home), {})

    def test_the_defaults_are_the_careful_ones(self) -> None:
        plain = {key: value for key, value in OPEN_STORE.items()
                 if key not in ("operations", "confirmWrites", "timeoutSeconds")}
        self.write(document(personal=plain, live=READ_ONLY_STORE))
        stores = config.load_stores(self.home)
        self.assertEqual((stores["personal"].operations, stores["personal"].confirm_writes),
                         (("create",), True))
        self.assertEqual((stores["live"].operations, stores["live"].write_client_id), ((), None))

    def test_the_file_must_belong_to_the_owner_alone(self) -> None:
        content = document(personal=OPEN_STORE)
        for mode in (0o644, 0o640, 0o602):
            with self.subTest(mode=oct(mode)):
                self.write(content, mode)
                self.invalid(config.load_stores, self.home)
        real = self.home / "real.json"
        self.write(content)
        self.file.rename(real)
        self.file.symlink_to(real)
        self.invalid(config.load_stores, self.home)
        self.file.unlink()
        os.link(real, self.file)
        self.invalid(config.load_stores, self.home)
        self.file.unlink()
        self.file.mkdir()
        self.invalid(config.load_stores, self.home)

    def test_a_wrong_field_is_refused_and_not_repeated(self) -> None:
        changes = [
            {"domain": "other"}, {"endpoint": "http://vault.example.invalid"},
            {"endpoint": "https://user:pass@vault.example.invalid"}, {"projectId": ""},
            {"environment": "pro d"}, {"folders": []}, {"folders": ["shared"]},
            {"folders": ["/a/../b"]}, {"folders": ["/a", "/a"]}, {"folders": "/a"},
            {"readClientId": None}, {"writeClientId": OPEN_STORE["readClientId"]},
            {"operations": ["delete"]}, {"operations": ["create", "create"]}, {"operations": []},
            {"confirmWrites": "no"}, {"timeoutSeconds": 0}, {"timeoutSeconds": True},
            {"timeoutSeconds": 61}, {"unknownField": 1}, {"writeClientId": None},
        ]
        for change in changes:
            with self.subTest(change=change):
                self.invalid(config.parse_stores, document(personal={**OPEN_STORE, **change}))
        with self.assertRaises(SecretBrokerError) as caught:
            config.parse_stores(document(personal={**OPEN_STORE, "clientSecret": "pasted-by-mistake"}))
        self.assertNotIn("pasted-by-mistake", str(caught.exception.as_dict()))

    def test_a_wrong_document_is_refused(self) -> None:
        for content in (b"", b"[]", b"{}", b'{"version":2,"stores":{}}', b'{"version":true,"stores":{}}',
                        b'{"version":1,"stores":{},"more":1}', b"\xff", b"[" * 60_000,
                        b'{"version":1,"stores":{"a":{},"a":{}}}', b'{"version":NaN,"stores":{}}',
                        document(**{"Bad Name": OPEN_STORE})):
            with self.subTest(content=content[:30]):
                self.invalid(config.parse_stores, content)
        self.write(b" " * (config.MAX_FILE_BYTES + 1))
        self.invalid(config.load_stores, self.home)

    def test_office_and_personal_never_share_a_project(self) -> None:
        office = {**CREATE_ONLY_STORE, "projectId": OPEN_STORE["projectId"]}
        self.invalid(config.parse_stores, document(personal=OPEN_STORE, office=office))
        config.parse_stores(document(personal=OPEN_STORE, office=CREATE_ONLY_STORE))

    def test_a_login_has_one_project_and_one_role(self) -> None:
        other = {**OPEN_STORE, "projectId": "project-2", "writeClientId": "writer-2"}
        self.invalid(config.parse_stores, document(one=OPEN_STORE, two=other))
        swapped = {**OPEN_STORE, "readClientId": "reader-2",
                   "writeClientId": OPEN_STORE["readClientId"]}
        self.invalid(config.parse_stores, document(one=OPEN_STORE, two=swapped))
        same_project = {**OPEN_STORE, "folders": ["/lenzora"], "operations": ["create"]}
        config.parse_stores(document(one=OPEN_STORE, two=same_project))


class Binding(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.gettempdir()).resolve()
        self.stores = config.parse_stores(document(personal=OPEN_STORE, live=READ_ONLY_STORE))
        self.store = self.stores["personal"]

    def grant(self, capability="write", folder="/shared", names=("KEY",), store=None):
        return (store or self.store).grant(capability, folder, names, home=self.home)

    def test_the_login_has_its_own_place_in_the_key_store(self) -> None:
        locator = locator_for_policy(self.grant())
        self.assertEqual(locator.service, STORE_CREDENTIAL_SERVICE)
        self.assertNotIn(STORE_CREDENTIAL_SERVICE, (CREDENTIAL_SERVICE, OWNERSHIP_CREDENTIAL_SERVICE))
        self.assertTrue(locator.account.startswith("personal:write:s1-"))

    def test_names_and_folder_do_not_change_the_login_and_the_rest_does(self) -> None:
        account = locator_for_policy(self.grant()).account
        for same in (self.grant(names=("OTHER",)), self.grant(folder="/asb"), self.grant(names=())):
            self.assertEqual(locator_for_policy(same).account, account)
        changed = [
            replace(self.store, name="other"), replace(self.store, domain="office"),
            replace(self.store, endpoint="https://other.example.invalid"),
            replace(self.store, project_id="other"), replace(self.store, environment="dev"),
            replace(self.store, folders=("/shared",)), replace(self.store, write_client_id="other"),
            replace(self.store, operations=("create",)), replace(self.store, confirm_writes=True),
            replace(self.store, timeout_seconds=6),
        ]
        accounts = {locator_for_policy(self.grant(store=store)).account for store in changed}
        self.assertEqual(len(accounts), len(changed))
        self.assertNotIn(account, accounts)
        elsewhere = self.store.grant("write", "/shared", ("KEY",), home=self.home / "other")
        self.assertNotEqual(locator_for_policy(elsewhere).account, account)

    def test_the_rules_for_saving_leave_the_reading_login_alone(self) -> None:
        reading = locator_for_policy(self.grant("read")).account
        stricter = replace(self.store, operations=("create",), confirm_writes=True)
        self.assertEqual(locator_for_policy(self.grant("read", store=stricter)).account, reading)

    def test_a_forged_grant_finds_no_login(self) -> None:
        good = self.grant()
        forged = [
            replace(good, capability="read"), replace(good, capability="admin"),
            replace(good, names=("lower",)), replace(good, names=("A", "A")), replace(good, names=["A"]),
            replace(good, home="relative"), replace(good, authority_digest="s1-" + "0" * 64),
            replace(good, authority_digest=None),
            replace(good, store=replace(self.store, project_id="other")),
            replace(good, destination=replace(good.destination, path="/else")),
            replace(good, destination=replace(good.destination, project_id="other")),
            replace(good, destination=replace(good.destination, endpoint="https://x.example.invalid")),
        ]
        for grant in forged:
            with self.subTest(grant=grant), self.assertRaises(SecretBrokerError) as caught:
                validate_store_grant(grant)
            self.assertEqual(caught.exception.code, "authority_mismatch")
        with self.assertRaises(SecretBrokerError) as caught:
            self.stores["live"].grant("write", "/production", ("KEY",), home=self.home)
        self.assertEqual(caught.exception.code, "store_read_only")

    def test_the_worker_rebuilds_the_same_grant_or_refuses(self) -> None:
        good = self.grant()
        frame = {"store": good.store.name, "registration": good.store.as_registered(),
                 "capability": "write", "folder": "/shared", "names": ["KEY"], "home": good.home,
                 "authorityDigest": good.authority_digest}
        self.assertEqual(StoreWorker._grant_from_frame(frame), good)
        wider = {**good.store.as_registered(), "folders": ["/asb", "/more", "/shared"]}
        with self.assertRaises(SecretBrokerError):
            validate_store_grant(StoreWorker._grant_from_frame({**frame, "registration": wider}))
        for change in ({"registration": {**good.store.as_registered(), "folders": ["/shared", "/asb"]}},
                       {"registration": None}, {"store": "Bad Name"}, {"names": "KEY"}):
            with self.subTest(change=change), self.assertRaises(SecretBrokerError):
                StoreWorker._grant_from_frame({**frame, **change})


class Boundary(unittest.TestCase):
    """The store code keeps the limits of the reviewed ownership worker."""

    def test_the_worker_can_only_look_up_create_and_update_named_items(self) -> None:
        source = (REPO / "sandbox/secrets/stores/worker.py").read_text("utf-8")
        texts = {node.value for node in ast.walk(ast.parse(source))
                 if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        self.assertEqual({text for text in texts if text in ("GET", "POST", "PATCH", "PUT", "DELETE")},
                         {"GET", "POST", "PATCH"})
        self.assertFalse([text for text in texts if text.startswith("/")])
        self.assertIs(StoreWorker._request, _Worker._request)
        self.assertIs(StoreWorker.revoke, _Worker.revoke)

    def test_no_store_code_reads_the_environment_or_finds_a_proxy(self) -> None:
        for path in sorted((REPO / "sandbox/secrets/stores").glob("*.py")):
            tree = ast.parse(path.read_text("utf-8"))
            names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
            imports = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
                       for alias in node.names} | {node.module for node in ast.walk(tree)
                                                   if isinstance(node, ast.ImportFrom)}
            with self.subTest(file=path.name):
                self.assertFalse(names & {"environ", "getenv", "getproxies"})
                self.assertFalse(imports & {"requests", "urllib.request", "keyring", "subprocess"})


if __name__ == "__main__":
    unittest.main()

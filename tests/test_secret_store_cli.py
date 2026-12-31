"""``sb secrets`` with stores: selection, stdin, the owner's word, and the personal file."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import pty
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from sandbox.commands import secrets as command
from sandbox.secrets.models import SecretBrokerError
from sandbox.secrets.stores import service as store_service
from tests.secret_store_support import CREATE_ONLY_STORE, ChildAdapter, Machine


class StdIn:
    def __init__(self, content: bytes) -> None:
        self.buffer = io.BytesIO(content)

    def isatty(self) -> bool:
        return False


class CommandCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.machine = Machine(Path(directory.name))
        original = store_service.StoreService

        def synthetic(secrets, stores, **options):
            return original(secrets, stores, adapter=ChildAdapter(self.machine.state_file), **options)
        for target in (
                patch("sandbox.core._paths.BASE", self.machine.home),
                patch.object(command, "_service", lambda _project: self.machine.secrets()),
                patch.object(store_service, "StoreService", synthetic),
                patch("sandbox.secrets.credentials.manifest.create_credential_store",
                      lambda **_options: self.machine.key_store)):
            self.enterContext(target)

    def run_command(self, *argv: str, stdin: bytes = b"") -> tuple[int, str]:
        parser = argparse.ArgumentParser()
        command.configure_parser(parser)
        output, errors = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(output), redirect_stderr(errors), patch.object(sys, "stdin", StdIn(stdin)):
            try:
                code = command.cmd_secrets({}, parser.parse_args(list(argv)))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        text = output.getvalue() + errors.getvalue()
        self.assertTrue(self.machine.holds_no_value(text))
        return code, text

    def result(self, *argv: str, stdin: bytes = b"") -> dict:
        code, text = self.run_command(*argv, "--json", stdin=stdin)
        body = json.loads(text.splitlines()[-1])
        self.assertEqual(code == 0, body["ok"])
        return body

    def error(self, *argv: str, stdin: bytes = b"") -> str:
        return self.result(*argv, stdin=stdin)["error"]["code"]


class Commands(CommandCase):
    def test_save_look_and_use(self) -> None:
        value = self.machine.value()
        place = ("--store", "personal", "--folder", "/shared")
        saved = self.result("set", *place, "NEW_KEY", "--stdin", stdin=value.encode() + b"\n")
        self.assertEqual(saved["action"], "created")
        self.assertEqual(self.machine.stored("project-p", "/shared"), {"NEW_KEY": value})
        seen = self.result("inspect", *place, "--key", "NEW_KEY", "--mode", "metadata")
        self.assertEqual(seen["entries"][0]["revision"], saved["revision"])
        self.assertEqual(self.result(
            "set", *place, "NEW_KEY", "--stdin", "--replace-only", "--if-revision", saved["revision"],
            stdin=self.machine.value().encode())["action"], "updated")
        code, text = self.run_command(
            "run", *place, "--key", "NEW_KEY", "--", sys.executable, "-I", "-c",
            "import os; print(len(os.environ['NEW_KEY'])); raise SystemExit(3)")
        self.assertEqual(code, 3)
        self.assertIn("48", text)
        self.assertEqual(self.result("validate", *place, "--key", "NEW_KEY", "--profile",
                                     "opaque-token-v1")["validation"]["key"], "NEW_KEY")
        _code, text = self.run_command("set", *place, "OTHER", "--generate", "random-base64url-32-v1")
        self.assertIn("created: OTHER in personal /shared", text)
        self.assertEqual(self.result("set", *place, "LOCAL_KEY", "--from-ref",
                                     "personal:LOCAL_KEY")["action"], "created")

    def test_the_key_store_is_ready_before_a_value_is_read(self) -> None:
        order = []
        with patch.object(self.machine.key_store, "prepare", lambda: order.append("prepare")), \
                patch.object(command, "_stdin_secret", lambda: order.append("read") or self.machine.value()):
            self.result("set", "--store", "office", "NEW_KEY", "--stdin")
        self.assertEqual(order, ["prepare", "read"])

    def test_wrong_combinations_are_refused_before_any_sign_in(self) -> None:
        for argv in (("inspect", "--store", "personal", "--key", "A", "--folder", "/shared",
                      "--remote", "box"),
                     ("inspect", "--source", "personal", "--folder", "/shared"),
                     ("set", "--store", "office", "A", "--local-only")):
            with self.subTest(argv=argv):
                self.assertEqual(self.error(*argv), "option_conflict")
        code, text = self.run_command("run", "--store", "office", "--key", "A", "--session", "--", "true")
        self.assertIn("option_conflict", text)
        self.assertEqual(self.error("inspect", "--store", "office"), "selection_invalid")
        self.assertEqual(self.error("set", "--store", "nothing", "A", "--stdin", stdin=b"x"),
                         "store_unknown")
        for argv in (("set", "A"), ("set", "--source", "personal", "--store", "office", "A")):
            self.assertEqual(self.run_command(*argv)[0], 2)
        self.assertEqual(self.machine.requests(), [])

    def test_the_list_asks_nobody(self) -> None:
        _code, text = self.run_command("store", "list")
        self.assertIn("office: office, https://vault.example.invalid, environment prod, "
                      "folders /shared, may create", text)
        self.assertIn("read only", text)
        self.assertEqual(self.machine.key_store.prepared, 0)
        self.assertEqual(self.machine.requests(), [])

    def test_check_fails_when_a_login_fails(self) -> None:
        self.assertEqual(self.result("store", "check", "personal")["logins"],
                         {"read": "ready", "write": "ready"})
        self.machine.change(logins={})
        code, text = self.run_command("store", "check", "personal")
        self.assertEqual(code, 1)
        self.assertIn("saving login: credential_missing", text)


class PersonalFile(CommandCase):
    def test_a_new_key_goes_to_a_store_and_not_to_the_file(self) -> None:
        before = self.machine.personal.read_bytes()
        for extra in ((), ("--create-only",)):
            result = self.result("set", "--source", "personal", "NEW_KEY", "--stdin", *extra, stdin=b"synthetic")
            self.assertEqual(result["error"]["code"], "store_preferred")
            self.assertIn("--store office or --store personal", result["error"]["remedy"])
        self.assertEqual(self.error("set", "--source", "personal", "NEW_KEY", "--generate",
                                    "random-base64url-32-v1"), "store_preferred")
        self.assertEqual(self.error("set", "--source", "personal", "NEW_KEY", "--from-ref",
                                    "personal:LOCAL_KEY"), "store_preferred")
        self.assertEqual(self.machine.personal.read_bytes(), before)

    def test_an_existing_key_and_a_deliberate_one_still_work(self) -> None:
        self.assertEqual(self.result("set", "--source", "personal", "LOCAL_KEY", "--stdin",
                                     stdin=b"synthetic-new")["action"], "updated")
        self.assertEqual(self.error("set", "--source", "personal", "ABSENT", "--stdin", "--replace-only",
                                    stdin=b"synthetic"), "intent_conflict")
        self.assertEqual(self.result("set", "--source", "personal", "NEW_KEY", "--stdin", "--local-only",
                                     stdin=b"synthetic")["action"], "created")

    def test_nothing_changes_without_a_store_that_takes_new_keys(self) -> None:
        self.machine.register({"office": {**CREATE_ONLY_STORE, "operations": ["replace"]}})
        self.assertEqual(self.result("set", "--source", "personal", "NEW_KEY", "--stdin",
                                     stdin=b"synthetic")["action"], "created")

    def test_a_broken_registration_stops_new_keys_only(self) -> None:
        (self.machine.home / "secret-stores.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.error("set", "--source", "personal", "NEW_KEY", "--stdin",
                                    stdin=b"synthetic"), "store_config_invalid")
        self.assertEqual(self.result("set", "--source", "personal", "LOCAL_KEY", "--stdin",
                                     stdin=b"synthetic-new")["action"], "updated")
        self.assertTrue(self.result("inspect", "--source", "personal")["ok"])


class OwnersWord(CommandCase):
    def test_a_login_without_a_terminal_is_refused(self) -> None:
        self.machine.change(logins={})
        with patch.object(command, "_controlling_tty", side_effect=OSError("no terminal")):
            self.assertEqual(self.error("store", "login", "personal", "--stdin", stdin=b"a\nb\n"),
                             "approval_human_only")
        self.assertEqual(self.machine.state()["logins"], {})

    def test_the_owner_approves_the_login_and_stdin_gives_both_secrets(self) -> None:
        clients = self.machine.state()["clients"]
        lines = f"{clients['personal-reader']}\n{clients['personal-writer']}\n".encode()
        self.machine.change(logins={})
        said = []
        with patch.object(command, "_owner_types", lambda *words: said.append(words)):
            result = self.result("store", "login", "personal", "--stdin", stdin=lines)
            self.assertEqual(self.error("store", "login", "personal", "--stdin", stdin=lines + b"more\n"),
                             "input_invalid")
        self.assertEqual(result["logins"], {"read": "ready", "write": "ready"})
        self.assertEqual(said[0][0], "personal")
        text = "\n".join(said[0])
        for part in ("https://vault.example.invalid", "project-p", "/asb, /shared",
                     "read, create and replace; no list, no delete", "without asking again"):
            self.assertIn(part, text)

    def test_a_save_that_needs_the_owner_asks_for_the_exact_key(self) -> None:
        self.machine.register({"office": {**CREATE_ONLY_STORE, "confirmWrites": True}})
        self.machine.sign_in()
        said = []
        with patch.object(command, "_owner_types", lambda *words: said.append(words)):
            self.result("set", "--store", "office", "NEW_KEY", "--stdin", stdin=b"synthetic")
        self.assertEqual(said, [("save", "Secret store office: create NEW_KEY in /shared")])

    def typed(self, answer: bytes) -> tuple[int, bytes]:
        """Run the real prompt in a child whose controlling terminal is a new pty."""
        child, terminal = pty.fork()
        if child == 0:
            code = 9
            try:
                command._owner_types("office", "Synthetic question")
                code = 0
            except SecretBrokerError as exc:
                code = 1 if exc.code == "confirmation_failed" else 2
            finally:
                os._exit(code)
        shown = b""
        end = time.monotonic() + 10
        while b"approve: " not in shown and time.monotonic() < end:
            shown += os.read(terminal, 4_096)
        os.write(terminal, answer)
        reader = threading.Thread(target=self._drain, args=(terminal,), daemon=True)
        reader.start()
        _pid, status = os.waitpid(child, 0)
        os.close(terminal)
        return os.waitstatus_to_exitcode(status), shown

    @staticmethod
    def _drain(terminal: int) -> None:
        try:
            while os.read(terminal, 4_096):
                pass
        except OSError:
            pass

    def test_only_the_exact_word_approves(self) -> None:
        code, shown = self.typed(b"office\n")
        self.assertEqual(code, 0)
        self.assertIn(b"Type office and press Enter to approve: ", shown)
        self.assertEqual(self.typed(b"yes\n")[0], 1)
        self.assertEqual(self.typed(b"\n")[0], 1)


if __name__ == "__main__":
    unittest.main()

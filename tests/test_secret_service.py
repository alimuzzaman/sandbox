from __future__ import annotations

import json
import os
import stat
import subprocess
import time
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest import mock

from sandbox.secrets.audit import SecretAudit
from sandbox.secrets.credentials.base import locator_for_policy
from sandbox.secrets.models import SecretBrokerError, UseProfile
from sandbox.secrets.providers.base import ProviderError
from sandbox.secrets.providers.broker import BoundedProviderBroker
from sandbox.secrets.runner import minimal_environment, run_with_secret, run_with_secrets
from sandbox.secrets.service import SecretService
from sandbox.secrets.sources import SourceRegistry
from sandbox.secrets.context import build_secret_service


class TestProviderSecretService(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.value = "SB_SYNTHETIC_PROVIDER_VALUE_8c42"
        self.credential = "SB_SYNTHETIC_BOOTSTRAP_4a12"
        self.order = []
        self.provider = mock.Mock()
        self.store = mock.Mock()
        self.store.get.side_effect = lambda policy: self._observe("credential", self.credential)
        self.provider.resolve_exact.side_effect = lambda policy, credential: self._observe(
            "provider", self.value)
        self.store.status.return_value = "present"
        self.provider.status.return_value = {
            "state": "available", "endpoint_reachable": True,
            "token": self.credential, "value": self.value,
        }
        self.descriptor = {
            "type": "infisical", "endpoint": "https://vault.example.invalid",
            "projectId": "synthetic-project", "environment": "dev", "path": "/sandbox",
            "key": "API_TOKEN", "clientId": "controller-one",
            "mcpModes": ["source_info", "keys", "metadata", "validate", "use"],
        }
        self.config = {"secrets": {"sources": {"vault": self.descriptor}, "useProfiles": {
            "fixed": {"source": "vault", "key": "API_TOKEN", "destination": "API_TOKEN",
                      "argv": [sys.executable, "-c", "import os; print(os.environ['API_TOKEN'])"],
                      "timeoutSeconds": 2, "mcp": True},
        }}}
        self.service = self.build()

    def build(self, **kwargs):
        return build_secret_service(
            project_root=self.root, config=self.config, personal_path=self.root / "personal",
            runtime_root=self.root / "runtime", provider_adapter=self.provider,
            credential_store=self.store, **kwargs,
        )

    def _observe(self, phase, result):
        events = self.events()
        self.assertEqual(events[-1]["phase"], "intent")
        self.order.append(phase)
        return result

    def events(self):
        path = self.root / "runtime/secrets/audit.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_value_free(self, payload):
        rendered = repr(payload) + repr(self.events())
        self.assertNotIn(self.value, rendered)
        self.assertNotIn(self.credential, rendered)

    def test_registration_neither_reads_files_nor_calls_provider_or_store(self):
        with mock.patch.object(SourceRegistry, "read", side_effect=AssertionError("read")), \
             mock.patch.object(SecretAudit, "intent", side_effect=AssertionError("audit")):
            service = self.build()
        self.assertEqual(service.registry.policy("vault")["projectId"], "synthetic-project")
        self.assertEqual(self.provider.mock_calls, [])
        self.assertEqual(self.store.mock_calls, [])
        self.assertFalse((self.root / "runtime").exists())

    def test_credential_authority_binds_project_root_grants_and_fixed_profiles(self):
        baseline = locator_for_policy(self.service.registry.policy("vault"))
        variants = []
        other_root = self.root / "other-project"
        other_root.mkdir()
        variants.append(build_secret_service(
            project_root=other_root, config=self.config, personal_path=other_root / "personal",
            runtime_root=other_root / "runtime", provider_adapter=self.provider,
            credential_store=self.store,
        ))
        changed_modes = json.loads(json.dumps(self.config))
        changed_modes["secrets"]["sources"]["vault"]["mcpModes"] = ["keys"]
        variants.append(build_secret_service(
            project_root=self.root, config=changed_modes, personal_path=self.root / "personal",
            runtime_root=self.root / "runtime", provider_adapter=self.provider,
            credential_store=self.store,
        ))
        changed_profile = json.loads(json.dumps(self.config))
        changed_profile["secrets"]["useProfiles"]["fixed"]["argv"].append("--synthetic-change")
        variants.append(build_secret_service(
            project_root=self.root, config=changed_profile, personal_path=self.root / "personal",
            runtime_root=self.root / "runtime", provider_adapter=self.provider,
            credential_store=self.store,
        ))
        for service in variants:
            with self.subTest(policy=service.registry.policy("vault")):
                self.assertNotEqual(baseline, locator_for_policy(service.registry.policy("vault")))
        self.store.get.assert_not_called()
        self.provider.resolve_exact.assert_not_called()

    def test_isolated_provider_reads_credential_only_inside_adapter(self):
        isolated = mock.Mock(isolates_credential_store=True)
        isolated.resolve_exact.return_value = self.value.encode()
        service = build_secret_service(
            project_root=self.root, config=self.config, personal_path=self.root / "personal",
            runtime_root=self.root / "runtime", provider_adapter=isolated,
            credential_store=self.store,
        )
        payload = service.inspect("vault", mode="metadata")
        isolated.resolve_exact.assert_called_once()
        self.assertIsNone(isolated.resolve_exact.call_args.args[1])
        self.store.get.assert_not_called()
        self.assertEqual(payload["entries"][0]["key"], "API_TOKEN")

    def test_keys_are_registered_singleton_without_credential_or_provider_read(self):
        payload = self.service.inspect("vault", surface="mcp")
        self.assertEqual(payload["keys"], ["API_TOKEN"])
        self.assertEqual(payload["count"], 1)
        self.store.get.assert_not_called()
        self.provider.resolve_exact.assert_not_called()
        self.assert_value_free(payload)

    def test_source_info_reports_scope_and_status_without_value_resolution(self):
        payload = self.service.source_info("vault", surface="mcp")
        self.assertEqual(payload["credential_state"], "present")
        self.assertEqual(payload["reachability"], "reachable")
        self.assertEqual(payload["provider_authorization_scope"], "configured_project")
        self.assertEqual(payload["sandbox_selection_policy"], "exact_item")
        self.store.get.assert_not_called()
        self.provider.resolve_exact.assert_not_called()
        self.assert_value_free(payload)

    def test_isolated_source_status_replaces_parent_store_probe_and_projects_safe_fields(self):
        value = self.value
        credential = self.credential

        class CombinedAdapter:
            def source_status(self, _policy):
                return {
                    "state": "available", "endpoint_reachable": True,
                    "credential_state": "present", "credential_backend": "linux_secret_service",
                    "token": credential, "value": value,
                }

        service = build_secret_service(
            project_root=self.root, config=self.config, personal_path=self.root / "personal",
            runtime_root=self.root / "runtime", provider_adapter=CombinedAdapter(),
            credential_store=self.store,
        )
        payload = service.source_info("vault", surface="cli")
        self.assertEqual(payload["credential_state"], "present")
        self.assertEqual(payload["credential_backend"], "linux_secret_service")
        self.assertEqual(payload["reachability"], "reachable")
        self.assertNotIn("token", payload)
        self.assertNotIn("value", payload)
        self.store.status.assert_not_called()

    def test_source_info_degrades_safely_when_isolated_status_times_out(self):
        broker = BoundedProviderBroker()
        service = build_secret_service(
            project_root=self.root, config=self.config, personal_path=self.root / "personal",
            runtime_root=self.root / "runtime", provider_adapter=broker,
            credential_store=self.store,
        )
        with mock.patch.object(broker, "_call", side_effect=ProviderError("operation_timeout")):
            payload = service.source_info("vault", surface="cli")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["provider_state"], "timed_out")
        self.assertEqual(payload["reachability"], "unreachable")
        self.assertEqual(payload["credential_state"], "unknown")
        self.store.status.assert_not_called()

    def test_metadata_resolves_one_exact_item_after_durable_audit_intent(self):
        payload = self.service.inspect("vault", mode="metadata")
        self.assertEqual(self.order, ["credential", "provider"])
        policy = self.store.get.call_args.args[0]
        self.assertEqual({name: policy[name] for name in self.descriptor}, self.descriptor)
        self.provider.resolve_exact.assert_called_once_with(policy, self.credential)
        self.assertEqual(payload["entries"][0]["key"], "API_TOKEN")
        self.assertNotIn("exact_length", payload["entries"][0])
        self.assertEqual([event["phase"] for event in self.events()], ["intent", "outcome"])
        self.assert_value_free(payload)

    def test_fixed_profile_child_receives_value_and_only_redacted_output_is_retained(self):
        payload = self.service.use_profile("fixed", surface="cli")
        self.assertEqual(payload["result"]["exit_code"], 0)
        self.assertIn("[REDACTED]", payload["result"]["output"])
        self.assertEqual(self.order, ["credential", "provider"])
        self.assert_value_free(payload)

    def test_provider_refusals_do_not_read_credentials_provider_or_files(self):
        calls = (
            ("selection_invalid", lambda: self.service.inspect("vault", keys=["OTHER_TOKEN"])),
            ("mode_invalid", lambda: self.service.inspect("vault", keys=["API_TOKEN"], mode="masked")),
            ("exact_length_denied", lambda: self.service.inspect(
                "vault", keys=["API_TOKEN"], mode="metadata", exact_length=True)),
            ("command_denied", lambda: self.service.run_many(
                "vault", [("API_TOKEN", "API_TOKEN")], [sys.executable, "-c", "print(1)"])),
            ("command_denied", lambda: self.service.run_session(
                "vault", [("API_TOKEN", "API_TOKEN")], ["child"], display=lambda _: None)),
            ("update_denied", lambda: self.service.set("vault", "API_TOKEN", "synthetic")),
            ("reveal_denied", lambda: self.service.reveal(
                "vault", "API_TOKEN", lambda _: self.fail("reveal"), confirmed=True)),
            ("organize_denied", lambda: self.service.organize("vault")),
            ("update_denied", lambda: self.service.generate("vault", "API_TOKEN", "random")),
            ("update_denied", lambda: self.service.copy_reference("vault", "API_TOKEN", "vault", "API_TOKEN")),
        )
        with mock.patch.object(self.service.registry, "read", side_effect=AssertionError("read")):
            for code, invoke in calls:
                with self.subTest(code=code), self.assertRaises(SecretBrokerError) as raised:
                    invoke()
                self.assertEqual(raised.exception.code, code)
        self.store.get.assert_not_called()
        self.provider.resolve_exact.assert_not_called()
        self.assertEqual(self.events(), [])

    def test_credential_missing_refuses_before_provider_and_has_no_fallback(self):
        self.store.get.side_effect = SecretBrokerError(
            "credential_missing", "local credential is absent", remedy="Place a local credential.")
        with mock.patch.object(self.service.registry, "read", side_effect=AssertionError("fallback")), \
             self.assertRaises(SecretBrokerError) as raised:
            self.service.use_profile("fixed", surface="cli")
        self.assertEqual(raised.exception.code, "credential_missing")
        self.assertEqual(raised.exception.remedy, "Place a local credential.")
        self.provider.resolve_exact.assert_not_called()
        self.assertEqual(self.events()[-1]["reason_code"], "credential_missing")
        self.assert_value_free(raised.exception.as_dict())

    def test_unrecordable_intent_precedes_all_credential_and_provider_access(self):
        with mock.patch.object(self.service.audit, "intent", side_effect=SecretBrokerError(
                "audit_unavailable", "audit journal unavailable")), \
             self.assertRaises(SecretBrokerError) as raised:
            self.service.use_profile("fixed", surface="cli")
        self.assertEqual(raised.exception.code, "audit_unavailable")
        self.store.get.assert_not_called()
        self.provider.resolve_exact.assert_not_called()
        self.assertEqual(self.events(), [])

    def test_unknown_provider_error_is_bounded_and_does_not_retry(self):
        self.provider.resolve_exact.side_effect = RuntimeError(self.value + self.credential)
        with self.assertRaises(SecretBrokerError) as raised:
            self.service.inspect("vault", mode="metadata")
        self.assertEqual(raised.exception.code, "operation_failed")
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)
        self.store.get.assert_called_once()
        self.provider.resolve_exact.assert_called_once()
        self.assert_value_free(raised.exception.as_dict())

    def test_cross_project_scope_refuses_before_adapters_or_audit(self):
        with self.assertRaises(SecretBrokerError) as raised:
            self.build(project_scope=self.root / "other-project")
        self.assertEqual(raised.exception.code, "source_scope_denied")
        self.assertEqual(self.provider.mock_calls, [])
        self.assertEqual(self.store.mock_calls, [])
        self.assertEqual(self.events(), [])

    def test_credential_placement_is_local_explicit_audited_and_value_free(self):
        for intent in ("create", "replace"):
            with self.subTest(intent=intent):
                self.store.put.side_effect = lambda *args, **kwargs: self._observe("store", None)
                payload = self.service.set_provider_credential(
                    "vault", self.credential, intent=intent, input_channel="stdin")
                self.assertEqual(payload["action"], intent)
                self.assertEqual(self.events()[-1]["input_channel"], "stdin")
                self.assert_value_free(payload)
        self.provider.resolve_exact.assert_not_called()
        for kwargs, code in (({"intent": "either"}, "credential_intent_required"),
                             ({"intent": "create", "surface": "mcp"}, "credential_write_denied")):
            with self.subTest(kwargs=kwargs), self.assertRaises(SecretBrokerError) as raised:
                self.service.set_provider_credential("vault", self.credential, **kwargs)
            self.assertEqual(raised.exception.code, code)

    def test_file_only_context_never_imports_provider_or_keyring_backends(self):
        import builtins

        real_import = builtins.__import__
        def guarded_import(name, *args, **kwargs):
            if any(part in name for part in ("providers", "credentials", "keyring", "secretstorage")):
                raise AssertionError("file context imported optional backend")
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=guarded_import):
            service = build_secret_service(
                project_root=self.root, config={"secrets": {"sources": {
                    "file": {"type": "file", "path": ".env.synthetic"},
                }}}, personal_path=self.root / "personal", runtime_root=self.root / "file-runtime")
        self.assertIsNone(service.provider_adapter)
        self.assertIsNone(service.credential_store)
        self.assertFalse((self.root / "file-runtime").exists())

    def test_file_source_operations_remain_identical_with_provider_adapters_present(self):
        source = self.root / ".env.synthetic"
        source.write_text("API_TOKEN=SB_SYNTHETIC_FILE_TOKEN_92ad\n")
        source.chmod(0o600)
        descriptor = {"path": source.name, "mcpModes": ["keys", "metadata", "masked"]}
        results = []
        for explicit in (False, True):
            item = {**descriptor, **({"type": "file"} if explicit else {})}
            registry = SourceRegistry(self.root, {"file": item}, personal_path=self.root / "personal")
            service = SecretService(registry, SecretAudit(self.root / "file-audit.jsonl"),
                                    revision_key_path=self.root / "file-revision.key",
                                    provider_adapter=self.provider, credential_store=self.store)
            outputs = [service.inspect("file"), service.inspect("file", mode="metadata"),
                       service.inspect("file", mode="masked", keys=["API_TOKEN"]),
                       service.source_info("file")]
            results.append([{k: v for k, v in payload.items() if k != "correlation_id"}
                            for payload in outputs])
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.provider.mock_calls, [])
        self.assertEqual(self.store.mock_calls, [])


class TestSecretSources(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / ".env.fixture"
        self.source.write_text("API_TOKEN=test-only\n")
        self.source.chmod(0o600)
        self.registry = SourceRegistry(
            self.root,
            {"fixture-env": {"path": ".env.fixture", "mcp_modes": ("keys",)}},
            personal_path=self.root / "personal",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_descriptor_safe_read(self):
        opened = self.registry.read("fixture-env")
        self.assertEqual(opened.policy.alias, "fixture-env")
        self.assertEqual(opened.content, b"API_TOKEN=test-only\n")

    def test_probe_reports_registered_file_metadata_without_reading_contents(self):
        with mock.patch("sandbox.secrets.sources.os.read", side_effect=AssertionError("read")):
            result = self.registry.probe("fixture-env")

        self.assertEqual(result, {
            "source": "fixture-env",
            "scope": "project",
            "format": "dotenv",
            "exists": True,
            "file_type": "regular_file",
            "content_state": "nonempty",
            "size_bucket": "1_to_1_kib",
            "broker_readable": True,
            "safety": "safe",
        })
        exact = self.registry.probe("fixture-env", exact_size=True)
        self.assertEqual(exact["size_bytes"], self.source.stat().st_size)
        self.assertNotIn(str(self.root), repr(result))
        self.assertNotIn("test-only", repr(result))

    def test_probe_distinguishes_missing_empty_and_unsafe_types_without_following_links(self):
        self.source.unlink()
        missing = self.registry.probe("fixture-env")
        self.assertEqual(
            (missing["exists"], missing["file_type"], missing["content_state"], missing["safety"]),
            (False, "missing", "not_applicable", "missing"),
        )

        self.source.write_bytes(b"")
        self.source.chmod(0o600)
        empty = self.registry.probe("fixture-env")
        self.assertEqual((empty["content_state"], empty["size_bucket"]), ("empty", "empty"))

        target = self.root / ".env.target"
        self.source.rename(target)
        self.source.symlink_to(target)
        linked = self.registry.probe("fixture-env")
        self.assertEqual(
            (linked["file_type"], linked["content_state"], linked["broker_readable"]),
            ("symlink", "unknown", False),
        )

        self.source.unlink()
        self.source.mkdir(mode=0o700)
        directory = self.registry.probe("fixture-env")
        self.assertEqual(directory["file_type"], "directory")
        self.assertEqual(directory["safety"], "unsafe")

    def test_probe_returns_stable_inaccessible_state_without_os_error_detail(self):
        canary = "SB_SYNTHETIC_PATH_CANARY_31f2"
        with mock.patch("sandbox.secrets.sources.os.lstat", side_effect=OSError(canary)):
            result = self.registry.probe("fixture-env")
        self.assertEqual(result["safety"], "inaccessible")
        self.assertIsNone(result["exists"])
        self.assertNotIn(canary, repr(result))

    def test_probe_detects_source_swap_and_oversize_without_reading(self):
        changed = list(os.lstat(self.source))
        changed[1] += 1
        with mock.patch("sandbox.secrets.sources.os.fstat", return_value=os.stat_result(changed)), \
             mock.patch("sandbox.secrets.sources.os.read", side_effect=AssertionError("read")):
            swapped = self.registry.probe("fixture-env", exact_size=True)
        self.assertEqual(swapped["safety"], "changed")
        self.assertEqual(swapped["content_state"], "unknown")
        self.assertNotIn("size_bucket", swapped)
        self.assertNotIn("size_bytes", swapped)

        self.source.write_bytes(b"x" * (1_048_576 + 1))
        with mock.patch("sandbox.secrets.sources.os.read", side_effect=AssertionError("read")):
            oversized = self.registry.probe("fixture-env")
        self.assertEqual(oversized["safety"], "too_large")
        self.assertFalse(oversized["broker_readable"])
        self.assertEqual(oversized["size_bucket"], "over_1_mib")

    def test_broad_permissions_are_refused(self):
        self.source.chmod(0o640)
        with self.assertRaisesRegex(SecretBrokerError, "permissions"):
            self.registry.read("fixture-env")

    def test_symlink_is_refused(self):
        target = self.root / ".env.target"
        self.source.rename(target)
        self.source.symlink_to(target)
        with self.assertRaises(SecretBrokerError):
            self.registry.read("fixture-env")

    def test_directory_hardlink_and_oversized_sources_are_refused(self):
        original = self.source.read_bytes()
        self.source.unlink()
        self.source.mkdir(mode=0o700)
        with self.assertRaises(SecretBrokerError):
            self.registry.read("fixture-env")
        self.source.rmdir()
        self.source.write_bytes(original)
        self.source.chmod(0o600)
        hardlink = self.root / ".env.hardlink"
        os.link(self.source, hardlink)
        with self.assertRaises(SecretBrokerError):
            self.registry.read("fixture-env")
        hardlink.unlink()
        self.source.write_bytes(b"x" * (1_048_576 + 1))
        with self.assertRaisesRegex(SecretBrokerError, "1 MiB"):
            self.registry.read("fixture-env")

    def test_unknown_alias_does_not_expose_path(self):
        with self.assertRaises(SecretBrokerError) as raised:
            self.registry.read("missing")
        self.assertNotIn(str(self.root), str(raised.exception))


class TestSecretAudit(unittest.TestCase):
    def test_intent_and_outcome_are_owner_only_and_value_free(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.jsonl"
            audit = SecretAudit(path, actor="fixture")
            correlation = audit.intent(
                "metadata", "fixture-env", ["API_TOKEN"], surface="cli"
            )
            audit.outcome(
                correlation, "metadata", "fixture-env", ["API_TOKEN"],
                surface="cli", decision="succeeded", count=1,
            )
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            events = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual([event["phase"] for event in events], ["intent", "outcome"])
            rendered = json.dumps(events)
            self.assertNotIn("test-only", rendered)
            self.assertNotIn('"value"', rendered)

    def test_unsafe_audit_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.jsonl"
            path.write_text("")
            path.chmod(0o644)
            with self.assertRaisesRegex(SecretBrokerError, "unsafe"):
                SecretAudit(path).intent("keys", "fixture", [], surface="cli")


class TestSecretRunner(unittest.TestCase):
    def test_minimal_environment_contains_one_selected_secret(self):
        secret = "TestOnly_Abcdefghijklmnop123456"
        environment = minimal_environment("API_TOKEN", secret)
        self.assertEqual(environment["API_TOKEN"], secret)
        self.assertNotIn("NODE_OPTIONS", environment)

    def test_child_output_is_redacted(self):
        secret = "TestOnly_Abcdefghijklmnop123456"
        result = run_with_secret(
            [sys.executable, "-c", "import os; print(os.environ['API_TOKEN'])"],
            destination="API_TOKEN",
            value=secret,
            timeout_seconds=5,
            max_output_bytes=1024,
        )
        self.assertEqual(result.exit_code, 0)
        self.assertIn("[REDACTED]", result.output)
        self.assertNotIn(secret, result.output)

    def test_child_receives_multiple_selected_secrets_and_redacts_each(self):
        first = "TestOnly_First123456789AbCd"
        second = "TestOnly_Second12345678AbCd"
        result = run_with_secrets(
            [sys.executable, "-c",
             "import os; print(os.environ['ACCESS_KEY']); print(os.environ['ACCESS_SECRET'])"],
            secrets={"ACCESS_KEY": first, "ACCESS_SECRET": second},
            timeout_seconds=5,
            max_output_bytes=1024,
        )
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.output.count("[REDACTED]"), 2)
        self.assertNotIn(first, result.output)
        self.assertNotIn(second, result.output)

    def test_output_is_bounded(self):
        result = run_with_secret(
            [sys.executable, "-c", "print('x' * 10000)"],
            destination="API_TOKEN",
            value="TestOnly_Abcdefghijklmnop123456",
            timeout_seconds=5,
            max_output_bytes=128,
        )
        self.assertTrue(result.truncated)
        self.assertLessEqual(len(result.output.encode()), 128)

    def test_cross_chunk_secret_output_is_redacted(self):
        secret = "TestOnly_CrossChunk123456789AbCd"
        program = (
            "import os,sys,time; s=os.environ['API_TOKEN']; "
            "sys.stdout.write(s[:11]); sys.stdout.flush(); time.sleep(.05); "
            "sys.stdout.write(s[11:]); sys.stdout.flush()"
        )
        result = run_with_secret(
            [sys.executable, "-c", program], destination="API_TOKEN", value=secret,
            timeout_seconds=5, max_output_bytes=1024,
        )
        self.assertNotIn(secret, result.output)
        self.assertIn("[REDACTED]", result.output)

    def test_timeout_terminates_process_group(self):
        started = time.monotonic()
        result = run_with_secret(
            [sys.executable, "-c", "import subprocess,sys,time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); time.sleep(30)"],
            destination="API_TOKEN", value="TestOnly_Timeout123456789AbCd",
            timeout_seconds=1, max_output_bytes=1024,
        )
        self.assertEqual(result.termination, "timed_out")
        self.assertIsNone(result.exit_code)
        self.assertLess(time.monotonic() - started, 4)
        self.assertNotIn("elapsed_seconds", result.as_dict())


class TestSecretBrokerService(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / ".env.fixture"
        self.source.write_bytes(
            b"# preserved\nPUBLIC_NAME=visible-label\n"
            b"API_TOKEN=sk_test_" + b"Fixture1234567890AbCd\n"
        )
        self.source.chmod(0o600)
        registry = SourceRegistry(
            self.root, {"fixture": {"path": ".env.fixture", "mcpModes": [
                "source_info", "keys", "metadata", "validate", "masked", "use",
            ]}}, personal_path=self.root / ".personal",
        )
        self.service = SecretService(
            registry, SecretAudit(self.root / "runtime/audit.jsonl"),
            revision_key_path=self.root / "runtime/revision.key",
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_default_keys_metadata_validation_and_fixed_mask(self):
        keys = self.service.inspect("fixture")
        self.assertEqual(keys["keys"], ["API_TOKEN", "PUBLIC_NAME"])
        meta = self.service.inspect("fixture", keys=["API_TOKEN"], mode="metadata")
        self.assertEqual(meta["entries"][0]["state"], "present")
        self.assertNotIn("exact_length", meta["entries"][0])
        checked = self.service.validate("fixture", "API_TOKEN", "stripe-secret-v1")
        self.assertFalse(checked["validation"]["live_checked"])
        masked = self.service.inspect("fixture", keys=["API_TOKEN"], mode="masked")
        self.assertEqual(masked["entries"][0]["public_prefix"], "sk_test_")
        self.assertIn("<redacted>", masked["entries"][0]["masked"])
        for payload in (keys, meta, checked, masked):
            self.assertNotIn("Fixture1234567890", repr(payload))

    def test_mcp_modes_fail_closed(self):
        restricted = SourceRegistry(
            self.root, {"fixture": {"path": ".env.fixture", "mcpModes": ["keys"]}},
            personal_path=self.root / ".personal",
        )
        service = SecretService(restricted, SecretAudit(self.root / "runtime/audit2.jsonl"),
                                revision_key_path=self.root / "runtime/revision.key")
        service.inspect("fixture", surface="mcp")
        with self.assertRaisesRegex(SecretBrokerError, "not authorized"):
            service.inspect("fixture", keys=["API_TOKEN"], mode="masked", surface="mcp")

    def test_source_info_does_not_parse_content_and_exact_size_is_cli_only(self):
        with mock.patch.object(self.service.registry, "read", side_effect=AssertionError("read")):
            result = self.service.source_info("fixture", surface="mcp")
        self.assertEqual(result["operation"], "source_info")
        self.assertTrue(result["exists"])
        self.assertEqual(result["content_state"], "nonempty")
        self.assertIn("size_bucket", result)
        self.assertNotIn("size_bytes", result)
        self.assertNotIn("Fixture1234567890", repr(result))

        exact = self.service.source_info("fixture", exact_size=True)
        self.assertEqual(exact["size_bytes"], self.source.stat().st_size)
        with self.assertRaisesRegex(SecretBrokerError, "local CLI"):
            self.service.source_info("fixture", exact_size=True, surface="mcp")

        self.service.registry._sources["missing"] = {
            "path": ".env.missing", "mcpModes": ["source_info"],
        }
        missing = self.service.source_info("missing", surface="mcp")
        self.assertFalse(missing["exists"])
        self.assertEqual(missing["safety"], "missing")

    def test_structured_source_lists_paths_and_denies_derived_disclosure_and_update(self):
        structured = self.root / "credentials.json"
        structured.write_text(json.dumps({
            "type": "service_account",
            "private_key": "SB_SYNTHETIC_PRIVATE_KEY_NOT_REAL",
            "nested": {"token": "SB_SYNTHETIC_TOKEN_NOT_REAL"},
        }))
        structured.chmod(0o600)
        self.service.registry._sources["structured"] = {
            "path": "credentials.json", "format": "json",
            "mcpModes": ["keys", "metadata"],
        }

        listed = self.service.inspect("structured")
        self.assertEqual(
            listed["keys"], ["/nested/token", "/private_key", "/type"],
        )
        metadata_result = self.service.inspect(
            "structured", keys=["/private_key"], mode="metadata",
        )
        self.assertEqual(metadata_result["entries"][0]["kind"], "password")
        self.assertNotIn("SB_SYNTHETIC", repr(metadata_result))
        with self.assertRaisesRegex(SecretBrokerError, "exact length"):
            self.service.inspect(
                "structured", keys=["/private_key"], mode="metadata", exact_length=True,
            )
        with self.assertRaisesRegex(SecretBrokerError, "mask"):
            self.service.inspect("structured", keys=["/nested/token"], mode="masked")
        with self.assertRaisesRegex(SecretBrokerError, "update"):
            self.service.set("structured", "/nested/token", "SB_SYNTHETIC_REPLACEMENT")

        with mock.patch.object(self.service, "_document") as read_reference, \
             self.assertRaisesRegex(SecretBrokerError, "update"):
            self.service.copy_reference(
                "structured", "/nested/token", "fixture", "API_TOKEN",
            )
        read_reference.assert_not_called()

    def test_mcp_use_accepts_only_an_authorized_fixed_profile(self):
        profile = UseProfile(
            name="fixture-status", source="fixture", key="API_TOKEN",
            argv=(sys.executable, "-c", "import os; print(os.environ['API_TOKEN'])"),
            destination="API_TOKEN", timeout_seconds=5, max_output_bytes=1024, mcp=True,
        )
        self.service.use_profiles[profile.name] = profile
        result = self.service.use_profile(profile.name, surface="mcp")
        self.assertIn("[REDACTED]", result["result"]["output"])
        self.assertNotIn("elapsed_seconds", result["result"])
        with self.assertRaisesRegex(SecretBrokerError, "not registered"):
            self.service.use_profile("missing", surface="mcp")

    def test_run_many_injects_paired_credentials_in_one_child(self):
        self.source.write_bytes(
            self.source.read_bytes()
            + b"ACCESS_KEY=AccessKeyFixture123456789AbCd\n"
            + b"ACCESS_SECRET=AccessSecretFixture123456789AbCd\n"
        )
        result = self.service.run_many(
            "fixture",
            (("ACCESS_KEY", "AWS_ACCESS_KEY_ID"),
             ("ACCESS_SECRET", "AWS_SECRET_ACCESS_KEY")),
            [sys.executable, "-c", "import os; print(os.environ['AWS_ACCESS_KEY_ID']); print(os.environ['AWS_SECRET_ACCESS_KEY'])"],
            timeout_seconds=5,
            max_output_bytes=1024,
        )
        self.assertEqual(result["keys"], ["ACCESS_KEY", "ACCESS_SECRET"])
        self.assertEqual(result["result"]["output"].count("[REDACTED]"), 2)
        self.assertNotIn("AccessKeyFixture", repr(result))
        self.assertNotIn("AccessSecretFixture", repr(result))

    def test_update_preserves_unrelated_bytes_and_checks_revision_and_intent(self):
        before = self.source.read_bytes()
        metadata_result = self.service.inspect("fixture", keys=["API_TOKEN"], mode="metadata")
        revision = metadata_result["revision"]
        result = self.service.set(
            "fixture", "API_TOKEN", "sk_test_" + "Replaced123456789AbCd",
            intent="replace", expected_revision=revision, input_channel="stdin",
        )
        after = self.source.read_bytes()
        self.assertEqual(result["action"], "updated")
        self.assertTrue(after.startswith(before.split(b"API_TOKEN=", 1)[0]))
        self.assertNotIn("Replaced123", repr(result))
        with self.assertRaisesRegex(SecretBrokerError, "revision"):
            self.service.set("fixture", "API_TOKEN", "another-Fixture-123456789",
                             expected_revision=revision)
        with self.assertRaisesRegex(SecretBrokerError, "already exists"):
            self.service.set("fixture", "API_TOKEN", "another-Fixture-123456789", intent="create")

    def test_update_can_create_one_key_and_preserves_owner_only_modes(self):
        result = self.service.set(
            "fixture", "NEW_TOKEN", "Synthetic-NewValue123456789AbCd", intent="create",
        )
        self.assertEqual(result["action"], "created")
        self.assertIn(b"NEW_TOKEN=", self.source.read_bytes())
        self.assertEqual(stat.S_IMODE(self.source.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.root / "runtime/revision.key").stat().st_mode), 0o600)
        self.assertEqual(
            stat.S_IMODE((self.root / ".env.fixture.sb-secrets.lock").stat().st_mode), 0o600,
        )

    def test_reference_generation_profile_validation_and_atomic_failure(self):
        other = self.root / ".env.other"
        other.write_text("COPY_FROM=SyntheticReference123456789AbCd\n")
        other.chmod(0o600)
        self.service.registry._sources["other"] = {"path": ".env.other"}
        copied = self.service.copy_reference(
            "fixture", "COPIED_TOKEN", "other", "COPY_FROM", intent="create",
        )
        self.assertEqual(copied["action"], "created")
        generated = self.service.generate(
            "fixture", "GENERATED_TOKEN", "random-base64url-32-v1", intent="create",
            validation_profile="opaque-token-v1",
        )
        self.assertEqual(generated["validation"]["syntax"], "pass")
        before = self.source.read_bytes()
        with mock.patch("sandbox.secrets.writer.os.replace", side_effect=OSError("fixture")), \
             self.assertRaisesRegex(SecretBrokerError, "update"):
            self.service.set("fixture", "API_TOKEN", "SyntheticAtomic123456789AbCd")
        self.assertEqual(self.source.read_bytes(), before)
        leftovers = [
            path for path in self.root.iterdir()
            if path.name.startswith(".env.fixture.") and not path.name.endswith(".lock")
        ]
        self.assertEqual(leftovers, [])

    def test_near_limit_inventory_completes_within_budget(self):
        content = b"".join(f"KEY_{index}=fixture-{index}\n".encode() for index in range(4096))
        self.source.write_bytes(content)
        started = time.monotonic()
        result = self.service.inspect("fixture")
        self.assertEqual(result["count"], 4096)
        self.assertLess(time.monotonic() - started, 2)

    def test_reveal_uses_callback_and_returns_no_value_model(self):
        seen = []
        result = self.service.reveal("fixture", "PUBLIC_NAME", seen.append, confirmed=True)
        self.assertIsNone(result)
        self.assertEqual(len(seen), 1)
        self.assertFalse(any("value" in name.lower() for name in vars(self.service)))

    def test_reveal_confirmation_failure_is_audited_before_read(self):
        seen = []
        with self.assertRaisesRegex(SecretBrokerError, "confirmation"):
            self.service.reveal("fixture", "PUBLIC_NAME", seen.append, confirmed=False)
        self.assertEqual(seen, [])
        events = [json.loads(line) for line in (self.root / "runtime/audit.jsonl").read_text().splitlines()]
        self.assertEqual(events[-1]["reason_code"], "confirmation_failed")

    def test_unknown_failure_is_bounded_without_exception_or_traceback_leakage(self):
        canary = "SB_SYNTHETIC_SECRET_CANARY_7f34"
        retained_failures = (
            RuntimeError(canary),
            json.JSONDecodeError("invalid", canary, 0),
            subprocess.CalledProcessError(
                7, ["synthetic-backend"], output=canary, stderr=canary,
            ),
        )
        for retained in retained_failures:
            with self.subTest(kind=type(retained).__name__), mock.patch.object(
                self.service.registry, "read", side_effect=retained
            ), self.assertRaises(SecretBrokerError) as raised:
                self.service.inspect("fixture")

            error = raised.exception
            self.assertEqual(error.code, "operation_failed")
            self.assertIsNone(error.__cause__)
            self.assertIsNone(error.__context__)
            self.assertNotIn(canary, str(error))
            self.assertNotIn(canary, repr(error))
            self.assertNotIn(canary, "".join(traceback.format_exception(error)))
        events = [
            json.loads(line)
            for line in (self.root / "runtime/audit.jsonl").read_text().splitlines()
        ]
        self.assertEqual(events[-1]["reason_code"], "operation_failed")

    def test_malformed_structured_source_does_not_leak_parser_input_or_chain(self):
        canary = "SB_SYNTHETIC_SECRET_CANARY_91ac"
        structured = self.root / "credentials.json"
        structured.write_text('{"private_key":"' + canary + '",')
        structured.chmod(0o600)
        self.service.registry._sources["structured"] = {
            "path": "credentials.json", "format": "json",
            "mcpModes": ["keys", "metadata"],
        }

        with self.assertRaises(SecretBrokerError) as raised:
            self.service.inspect("structured")

        error = raised.exception
        self.assertEqual(error.code, "syntax_unsupported")
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        rendered = "".join(traceback.format_exception(error))
        self.assertNotIn(canary, rendered)
        self.assertNotIn("credentials.json", rendered)

    def test_malformed_dotenv_reports_value_free_reason_line_and_key(self):
        canary = "SB_SYNTHETIC_DOTENV_CANARY_419f"
        dotenv_path = self.root / ".env.broken"
        dotenv_path.write_text(f"FIRST=ok\n# comment\nBAD_KEY={canary}$OTHER\n", encoding="utf-8")
        dotenv_path.chmod(0o600)
        self.service.registry._sources["broken"] = {
            "path": ".env.broken", "format": "dotenv",
            "mcpModes": ["keys", "metadata"],
        }

        for label, call in (
            ("inspect", lambda: self.service.inspect("broken")),
            ("organize", lambda: self.service.organize("broken")),
            ("unset", lambda: self.service.unset("broken", "FIRST")),
        ):
            with self.subTest(call=label):
                with self.assertRaises(SecretBrokerError) as raised:
                    call()
                error = raised.exception
                self.assertEqual(error.code, "syntax_unsupported")
                self.assertIn("expansion_not_allowed", str(error))
                self.assertIn("line 3", str(error))
                self.assertIn("key BAD_KEY", str(error))
                self.assertIsNone(error.__cause__)
                self.assertIsNone(error.__context__)
                rendered = "".join(traceback.format_exception(error))
                self.assertNotIn(canary, rendered)
                self.assertNotIn(".env.broken", rendered)


if __name__ == "__main__":
    unittest.main()


class RunWithSecretsArgvTests(unittest.TestCase):
    @staticmethod
    def assert_pid_gone(pid):
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.02)
        raise AssertionError(f"synthetic child {pid} survived process-group cleanup")

    def test_empty_argument_is_allowed_but_empty_executable_is_not(self):
        from sandbox.secrets.runner import run_with_secrets
        from sandbox.secrets.models import SecretBrokerError
        result = run_with_secrets([sys.executable, "-c", "import sys; print(len(sys.argv))", ""],
                                  secrets={"PROBE_VALUE": "fixture-value"}, timeout_seconds=30)
        self.assertEqual(result.exit_code, 0)
        for argv in ([""], ["python3", "a\x00b"]):
            with self.assertRaises(SecretBrokerError):
                run_with_secrets(argv, secrets={"PROBE_VALUE": "fixture-value"},
                                 timeout_seconds=30)

    def test_descendant_holding_stdout_gets_bounded_post_exit_drain(self):
        program = (
            "import subprocess,sys;"
            "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);"
            "print(p.pid,flush=True)"
        )
        started = time.monotonic()
        result = run_with_secrets(
            [sys.executable, "-c", program], secrets={"PROBE_VALUE": "fixture-value"},
            timeout_seconds=1,
        )
        self.assertEqual(result.termination, "exited")
        self.assertEqual(result.exit_code, 0)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assert_pid_gone(int(result.output.strip()))

    def test_normal_leader_exit_still_ends_redirected_background_descendant(self):
        program = (
            "import subprocess,sys;"
            "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
            "print(p.pid,flush=True)"
        )
        result = run_with_secrets(
            [sys.executable, "-c", program], secrets={"PROBE_VALUE": "fixture-value"},
            timeout_seconds=3,
        )
        self.assertEqual(result.termination, "exited")
        self.assertEqual(result.exit_code, 0)
        self.assert_pid_gone(int(result.output.strip()))


class SessionServiceTests(unittest.TestCase):
    """Spec 059: SecretService.run_session and the shared binding checks."""

    SESSION_VALUE = "TestOnly_" + "Session123456789AbCd"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / ".env.fixture"
        self.source.write_bytes(
            b"API_TOKEN=" + self.SESSION_VALUE.encode() + b"\nOTHER=plain-label\n"
        )
        self.source.chmod(0o600)
        self.registry = SourceRegistry(
            self.root, {"fixture": {"path": ".env.fixture"}},
            personal_path=self.root / ".personal",
        )
        self.audit_path = self.root / "runtime/audit.jsonl"
        self.service = SecretService(
            self.registry, SecretAudit(self.audit_path),
            revision_key_path=self.root / "runtime/revision.key",
        )
        self.sink = []

    def tearDown(self):
        self.temp.cleanup()

    def events(self):
        if not self.audit_path.exists():
            return []
        return [json.loads(line) for line in self.audit_path.read_text().splitlines()]

    def session(self, program="print('ok')", bindings=(("API_TOKEN", "API_TOKEN"),), **kwargs):
        kwargs.setdefault("lifetime_seconds", 10)
        return self.service.run_session(
            "fixture", bindings, [sys.executable, "-c", program],
            display=self.sink.append, **kwargs,
        )

    def test_escalating_command_refused_before_audit(self):
        with self.assertRaises(SecretBrokerError) as raised:
            self.service.run_session("fixture", (("API_TOKEN", "API_TOKEN"),), ["sudo", "true"],
                                     lifetime_seconds=10, display=self.sink.append)
        self.assertEqual(raised.exception.code, "escalation_unsupported")
        self.assertEqual(self.events(), [])

    def test_run_refuses_escalating_command_before_audit(self):
        for argv in (["sudo", "true"], ["/usr/bin/doas", "true"],
                     ["env", "sudo-rs", "true"], ["timeout", "1", "sudo", "true"]):
            with self.subTest(argv=argv):
                with self.assertRaises(SecretBrokerError) as raised:
                    self.service.run("fixture", "API_TOKEN", argv, destination="API_TOKEN")
                self.assertEqual(raised.exception.code, "escalation_unsupported")
        self.assertEqual(self.events(), [])

    def test_file_fixed_profile_refuses_wrapped_escalation_before_audit(self):
        self.service.use_profiles["unsafe"] = UseProfile(
            name="unsafe", source="fixture", key="API_TOKEN",
            argv=("env", "sudo", "true"), destination="API_TOKEN",
        )
        with self.assertRaises(SecretBrokerError) as raised:
            self.service.use_profile("unsafe", surface="cli")
        self.assertEqual(raised.exception.code, "escalation_unsupported")
        self.assertEqual(self.events(), [])

    def test_normalize_bindings_refuses_without_audit(self):
        cases = {
            "selection_invalid": [(), [("API_TOKEN",)], [("API_TOKEN", "A"), ("API_TOKEN", "B")]],
            "selection_too_large": [[(f"K{i}", f"D{i}") for i in range(101)]],
            "destination_denied": [[("API_TOKEN", "LD_PRELOAD")], [("API_TOKEN", 5)],
                                   [("API_TOKEN", "A"), ("OTHER", "A")]],
            "key_invalid": [[("bad key", "A")]],
        }
        for code, variants in cases.items():
            for bindings in variants:
                with self.subTest(code=code, bindings=bindings):
                    with self.assertRaises(SecretBrokerError) as raised:
                        self.service._normalize_bindings("fixture", bindings)
                    self.assertEqual(raised.exception.code, code)
        with self.assertRaises(SecretBrokerError) as raised:
            self.service._normalize_bindings("missing", [("API_TOKEN", "A")])
        self.assertEqual(raised.exception.code, "source_unknown")
        self.assertEqual(self.events(), [])
        normalized, keys = self.service._normalize_bindings(
            "fixture", [("API_TOKEN", "A"), ("OTHER", "B")])
        self.assertEqual((normalized, keys), ([("API_TOKEN", "A"), ("OTHER", "B")],
                                              ("API_TOKEN", "OTHER")))

    def test_operate_records_success_reason_code_only_when_given(self):
        self.service._operate("keys", "fixture", (), "cli",
                              lambda correlation: {"ok": True, "reason_code": "child_exited"})
        self.service._operate("keys", "fixture", (), "cli", lambda correlation: {"ok": True})
        outcomes = [event for event in self.events() if event["phase"] == "outcome"]
        self.assertEqual([event["reason_code"] for event in outcomes], ["child_exited", None])
        self.assertEqual({event["decision"] for event in outcomes}, {"succeeded"})

    def test_intent_written_before_read_and_outcome_carries_end_reason(self):
        order = []
        real_read = self.registry.read
        real_intent = self.service.audit.intent

        def intent(*args, **kwargs):
            order.append("intent")
            return real_intent(*args, **kwargs)

        def read(*args, **kwargs):
            order.append("read")
            return real_read(*args, **kwargs)

        with mock.patch.object(self.service.audit, "intent", side_effect=intent), \
             mock.patch.object(self.registry, "read", side_effect=read):
            payload = self.session("import os; print(os.environ['API_TOKEN'])")
        self.assertEqual(order, ["intent", "read"])
        self.assertEqual(payload["operation"], "run_session")
        self.assertEqual(payload["source"], "fixture")
        self.assertEqual(payload["key"], "API_TOKEN")
        self.assertEqual(payload["reason_code"], "child_exited")
        self.assertEqual(set(payload["result"]), {
            "end_reason", "exit_code", "elapsed_class", "dropped_chunks", "lifetime_seconds",
            "group_ended",
        })
        self.assertTrue(payload["result"]["group_ended"])
        self.assertIn("correlation_id", payload)
        events = self.events()
        self.assertEqual([(event["phase"], event["operation"]) for event in events],
                         [("intent", "use_session"), ("outcome", "use_session")])
        self.assertEqual((events[1]["decision"], events[1]["reason_code"]),
                         ("succeeded", "child_exited"))
        rendered = json.dumps(events) + repr(payload)
        self.assertNotIn(self.SESSION_VALUE, rendered)
        self.assertIn(b"[REDACTED]", b"".join(self.sink))
        self.assertNotIn(self.SESSION_VALUE.encode(), b"".join(self.sink))

    def test_multiple_keys_payload(self):
        payload = self.session(bindings=(("API_TOKEN", "A"), ("OTHER", "B")))
        self.assertEqual(payload["keys"], ["API_TOKEN", "OTHER"])
        self.assertNotIn("key", payload)

    def test_key_missing_refused_after_intent_without_child(self):
        with mock.patch("sandbox.secrets.session.subprocess.Popen") as popen, \
             self.assertRaises(SecretBrokerError) as raised:
            self.session(bindings=(("MISSING", "MISSING"),))
        self.assertEqual(raised.exception.code, "key_missing")
        popen.assert_not_called()
        events = self.events()
        self.assertEqual([event["phase"] for event in events], ["intent", "outcome"])
        self.assertEqual((events[1]["decision"], events[1]["reason_code"]),
                         ("refused", "key_missing"))

    def test_unrecordable_intent_refuses_before_read_and_child(self):
        self.audit_path.parent.mkdir(parents=True, mode=0o700)
        self.audit_path.write_text("")
        self.audit_path.chmod(0o644)
        with mock.patch.object(self.registry, "read") as read, \
             mock.patch("sandbox.secrets.session.subprocess.Popen") as popen, \
             self.assertRaises(SecretBrokerError) as raised:
            self.session()
        self.assertEqual(raised.exception.code, "audit_unavailable")
        read.assert_not_called()
        popen.assert_not_called()

    def test_refusals_before_audit_read_and_child(self):
        cases = [
            ("destination_denied", "fixture", (("API_TOKEN", "LD_PRELOAD"),), "cli"),
            ("destination_denied", "fixture", (("API_TOKEN", "NODE_OPTIONS"),), "cli"),
            ("source_unknown", "missing", (("API_TOKEN", "API_TOKEN"),), "cli"),
            ("selection_invalid", "fixture", (), "cli"),
            ("command_denied", "fixture", (("API_TOKEN", "API_TOKEN"),), "mcp"),
        ]
        for code, source, bindings, surface in cases:
            with self.subTest(code=code, bindings=bindings, surface=surface), \
                 mock.patch.object(self.registry, "read") as read, \
                 mock.patch("sandbox.secrets.session.subprocess.Popen") as popen, \
                 self.assertRaises(SecretBrokerError) as raised:
                self.service.run_session(
                    source, bindings, [sys.executable, "-c", "print(1)"],
                    lifetime_seconds=10, display=self.sink.append, surface=surface,
                )
            self.assertEqual(raised.exception.code, code)
            read.assert_not_called()
            popen.assert_not_called()
        self.assertEqual(self.events(), [])

    def test_invalid_lifetime_refused_before_audit(self):
        with self.assertRaises(SecretBrokerError) as raised:
            self.session(lifetime_seconds=43_201)
        self.assertEqual(raised.exception.code, "lifetime_invalid")
        self.assertEqual(self.events(), [])

    def test_outcome_reason_code_matches_each_end_reason(self):
        from sandbox.secrets.session import SessionSignals
        for reason in ("interrupted", "hangup"):
            with self.subTest(reason=reason):
                signals = SessionSignals()
                signals.request_end(reason)
                payload = self.session(signals=signals)
                self.assertEqual(payload["result"]["end_reason"], reason)
                self.assertEqual(self.events()[-1]["reason_code"], reason)
        payload = self.session("import time; time.sleep(30)", lifetime_seconds=1)
        self.assertEqual(payload["result"]["end_reason"], "lifetime_expired")
        self.assertEqual(self.events()[-1]["reason_code"], "lifetime_expired")
        payload = self.session("raise SystemExit(4)")
        self.assertEqual((payload["result"]["end_reason"], payload["result"]["exit_code"]),
                         ("child_exited", 4))
        self.assertEqual(self.events()[-1]["reason_code"], "child_exited")
        self.assertEqual({event["decision"] for event in self.events()
                          if event["phase"] == "outcome"}, {"succeeded"})

class ProjectContextErrorTests(unittest.TestCase):
    def test_project_denial_is_typed_redacted_and_has_no_original_chain(self):
        from sandbox.application.context import ProjectRootNotAllowedError
        from sandbox.secrets.service import _bounded_call
        def denied():
            raise ProjectRootNotAllowedError('/forbidden/SB_SYNTHETIC_PRIVATE')
        result, error = _bounded_call(denied)
        self.assertIsNone(result)
        self.assertEqual(error.code, 'project_root_not_allowed')
        self.assertIn('SANDBOX_PROJECT_ROOTS', error.remedy)
        self.assertNotIn('/forbidden', str(error.as_dict()))
        self.assertNotIn('SB_SYNTHETIC_PRIVATE', str(error.as_dict()))
        self.assertIsNone(error.__context__)
        self.assertIsNone(error.__cause__)
        _, unknown = _bounded_call(lambda: (_ for _ in ()).throw(ValueError('SB_SYNTHETIC_PRIVATE')))
        self.assertEqual(unknown.code, 'operation_failed')
        self.assertNotIn('SB_SYNTHETIC_PRIVATE', str(unknown.as_dict()))

    def test_allowed_and_denied_offload_contexts(self):
        from sandbox.application.context import load_project_descriptor, ProjectRootNotAllowedError
        import sandbox_core as sc
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(sc, '_allowed_roots', return_value=[root.resolve().parent]), \
                 mock.patch.object(sc, 'load_project_config', return_value={'kind': 'compose'}) as load:
                self.assertEqual(load_project_descriptor(root), {'kind': 'compose'})
                load.assert_called_once_with(str(root.resolve()))
            with mock.patch.object(sc, '_allowed_roots', return_value=[root / 'other']), \
                 mock.patch.object(sc, 'load_project_config') as load:
                with self.assertRaises(ProjectRootNotAllowedError) as caught:
                    load_project_descriptor(root)
                self.assertNotIn(str(root), str(caught.exception))
                load.assert_not_called()

"""Offline evidence for the exact hosted Compose credential binding."""
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

from sandbox.commands import host_stack, hosting as hosting_cmd
from sandbox.config.secrets import normalize_secret_config
from sandbox.core import _hosting as hosting, _secrets as personal
from sandbox.hosting.secret_resolution import HostingSecretRefusal, resolve_provider_values
from sandbox.secrets.authority import bind_provider_authorities
from sandbox.secrets.context import build_secret_service
from sandbox.secrets.models import SecretBrokerError
from sandbox.secrets.service import HOSTING_READS_AT_ONCE
from sandbox.services.redaction import redact_text


VALUE = "synthetic-host-item-501"
PRIVATE_DIAGNOSTIC = "unpublishable-synthetic-diagnostic"


def _config():
    return {
        "sources": {"database-item": {
            "type": "infisical", "endpoint": "https://vault.example.test", "projectId": "test",
            "environment": "prod", "path": "/app", "key": "DATABASE_PASSWORD",
            "clientId": "synthetic-client",
        }},
        "useProfiles": {"database": {
            "consumer": "hosting", "project": "example-app", "environment": "production",
            "destination": "APP_PASSWORD", "source": "database-item", "key": "DATABASE_PASSWORD",
        }},
    }


class HostingProviderSecretsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="hosting-provider-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.provider = Mock(spec=["resolve_exact"])
        self.provider.resolve_exact.return_value = VALUE.encode()
        self.store = Mock(spec=["get"])
        self.handle = object()
        self.store.get.return_value = self.handle
        self.config = {"secrets": normalize_secret_config({"secrets": _config()})}
        self.service = self.make_service(self.config)
        self.audits = self.root / "secrets" / "audit.jsonl"
        self.validated = {
            "project": "example-app", "environment": "production",
            "manifest_root": str(self.root), "project_root": str(self.root), "secrets": {
                "values": {}, "generated": {}, "required": {"APP_PASSWORD": "APP_PASSWORD_SOURCE"},
                "provider_profiles": {"APP_PASSWORD_SOURCE": "database"},
            },
        }

    def make_service(self, config):
        return build_secret_service(
            project_root=self.root, config=config, personal_path=self.root / "unused",
            runtime_root=self.root, provider_adapter=self.provider, credential_store=self.store,
        )

    def test_exact_selection_mixed_legacy_values_and_audit(self):
        self.validated["secrets"]["required"]["LEGACY"] = "LEGACY_SOURCE"
        with (
            patch("sandbox.hosting.secret_resolution._service", return_value=self.service),
            patch.object(personal, "resolve_secret", return_value="synthetic-legacy") as legacy,
        ):
            values, missing = hosting_cmd._secret_status(self.validated)
            legacy.assert_called_once_with("LEGACY_SOURCE")
        self.assertEqual(values, {"APP_PASSWORD_SOURCE": VALUE, "LEGACY_SOURCE": "synthetic-legacy"})
        self.assertEqual(missing, [])
        rendered = hosting.render_env_file({**self.validated, "deploy": {}}, values)
        self.assertIn(f"APP_PASSWORD={VALUE}\n", rendered)
        policy = self.store.get.call_args.args[0]
        self.assertEqual((policy["environment"], policy["path"], policy["key"]),
                         ("prod", "/app", "DATABASE_PASSWORD"))
        self.provider.resolve_exact.assert_called_once_with(policy, self.handle)
        events = [json.loads(line) for line in self.audits.read_text().splitlines()]
        self.assertEqual([event["phase"] for event in events], ["intent", "outcome"])
        self.assertEqual(events[-1]["decision"], "succeeded")
        self.assertEqual(events[-1]["keys"], ["DATABASE_PASSWORD"])
        self.assertNotIn(VALUE, self.audits.read_text())

    def test_all_profile_bindings_are_checked_before_reading_any_item(self):
        self.validated["secrets"]["required"]["OTHER"] = "OTHER_SOURCE"
        self.validated["secrets"]["provider_profiles"]["OTHER_SOURCE"] = "database"
        with (
            patch("sandbox.hosting.secret_resolution._service", return_value=self.service),
            self.assertRaises(HostingSecretRefusal) as refusal,
        ):
            resolve_provider_values(self.validated)
        self.assertEqual(refusal.exception.code, "hosting_secret_profile_denied")
        self.store.get.assert_not_called()
        self.provider.resolve_exact.assert_not_called()
        self.assertFalse(self.audits.exists())

    def bind_items(self, count, value):
        """Bind ``count`` required keys through the manifest parser and return their service."""
        config = {"sources": {}, "useProfiles": {}}
        required = {}
        for index in range(count):
            item = _config()
            source = {**item["sources"]["database-item"], "key": f"ITEM_{index}"}
            config["sources"][f"item-{index}"] = source
            config["useProfiles"][f"profile-{index}"] = {
                **item["useProfiles"]["database"], "source": f"item-{index}",
                "key": f"ITEM_{index}", "destination": f"APP_{index}",
            }
            required[f"APP_{index}"] = {
                "source": f"SOURCE_{index}", "provider_profile": f"profile-{index}"}
        self.provider.resolve_exact.side_effect = lambda policy, _handle: value(policy["key"]).encode()
        self.validated["secrets"] = hosting._secrets({"secrets": {"required": required}})
        self.assertEqual(len(self.validated["secrets"]["provider_profiles"]), count)
        return self.make_service({"secrets": normalize_secret_config({"secrets": config})})

    def reads_made(self):
        """Items are read by several threads, and ``Mock.call_count`` then misses some calls."""
        return len(self.provider.resolve_exact.call_args_list)

    def test_an_environment_can_bind_every_required_item_to_the_provider(self):
        count = 40
        service = self.bind_items(count, lambda key: f"value-of-{key}")
        with (
            patch("sandbox.hosting.secret_resolution._service", return_value=service),
            patch.object(personal, "resolve_secret") as legacy,
        ):
            values, missing = hosting_cmd._secret_status(self.validated)
        legacy.assert_not_called()
        self.assertEqual(missing, [])
        self.assertEqual(values, {
            f"SOURCE_{index}": f"value-of-ITEM_{index}" for index in range(count)})
        self.assertEqual(self.reads_made(), count)
        events = [json.loads(line) for line in self.audits.read_text().splitlines()]
        self.assertEqual(len(events), 2 * count)
        rendered = hosting.render_env_file({**self.validated, "deploy": {}}, values)
        for index in range(count):
            self.assertIn(f"APP_{index}=value-of-ITEM_{index}\n", rendered)
        self.assertNotIn("value-of-", redact_text(rendered, exact_values=tuple(values.values())))

    def test_items_apply_cannot_redact_are_refused_before_submission(self):
        large = lambda key: key.ljust(60 * 1024, "x")  # noqa: E731
        # (bindings, provider value, personal value, missing generated keys, provider reads, accepted)
        for count, value, own, generated, reads, accepted in (
                (17, large, "", 0, 17, True), (18, large, "", 0, 18, False),
                (17, large, "p" * 5120, 0, 17, False), (17, large, "p" * 4060, 0, 17, True),
                (17, large, "p" * 4060, 1, 17, False), (1, str, "p" * 65 * 1024, 0, 1, False),
                (255, str, "", 1, 255, True), (256, str, "", 0, 256, True), (256, str, "", 1, 256, False),
                (257, str, "", 0, 0, False)):
            service = self.bind_items(count, value)
            if own:
                self.validated["secrets"]["required"]["LEGACY"] = "LEGACY_SOURCE"
            self.validated["secrets"]["generated"] = {
                f"GENERATED_{index}": f"GENERATED_SOURCE_{index}" for index in range(generated)}
            self.provider.resolve_exact.reset_mock()
            with (
                self.subTest(count=count, own=len(own), generated=generated, accepted=accepted),
                patch("sandbox.hosting.secret_resolution._service", return_value=service),
                patch.object(personal, "resolve_secret",
                             side_effect=lambda key, own=own: own if key == "LEGACY_SOURCE" else ""),
                patch.object(personal, "write_secret") as write,
            ):
                args = Namespace(action="apply", project_dir=str(self.root), environment="production",
                                 remote="synthetic-host", confirm=True, generate_secrets=True, json=True)
                if accepted:
                    with (
                        patch.object(hosting, "validate_manifest", return_value=self.validated),
                        patch.object(hosting_cmd, "host_target", return_value=object()),
                        patch("sandbox.hosting.server_cli_target.is_owner_target", return_value=True),
                        patch.object(hosting_cmd, "_submit_existing_owner_apply", return_value=True) as submit,
                    ):
                        hosting_cmd.cmd_host({}, args)
                    submit.assert_called_once_with(self.validated, args)
                    self.provider.resolve_exact.reset_mock()
                    self.assertEqual(host_stack._secrets_gate(self.validated, generate=True, confirm=True), [])
                    self.assertEqual(self.reads_made(), reads)
                    self.assertEqual(write.call_count, generated)
                    continue
                with self.assertRaises(HostingSecretRefusal) as refusal:
                    host_stack._secrets_gate(self.validated, generate=True, confirm=True)
                self.assertEqual(refusal.exception.code, "hosting_secret_values_too_large")
                self.assertIn("256 values, 64 KiB in one value and 1024 KiB in total", refusal.exception.detail)
                self.assertEqual(self.reads_made(), reads)
                output = io.StringIO()
                with (
                    patch.object(hosting, "validate_manifest", return_value=self.validated),
                    patch.object(hosting_cmd, "host_target", return_value=object()),
                    patch("sandbox.hosting.server_cli_target.is_owner_target", return_value=True),
                    patch.object(hosting_cmd, "_submit_existing_owner_apply") as submit,
                    patch.object(hosting_cmd, "_acquire_host_apply_lease") as reserve,
                    patch.object(hosting_cmd, "_generate_missing_secrets") as generate,
                    redirect_stdout(output), redirect_stderr(output),
                    self.assertRaises(SystemExit),
                ):
                    hosting_cmd.cmd_host({}, args)
                self.assertEqual(json.loads(output.getvalue())["code"], "hosting_secret_values_too_large")
                self.assertNotIn("ITEM_", output.getvalue())
                for effect in (submit, reserve, generate, write):
                    effect.assert_not_called()

    def test_an_oversized_environment_can_store_a_shorter_personal_value(self):
        service = self.bind_items(17, lambda key: key.ljust(60 * 1024, "x"))
        self.validated["secrets"]["required"]["LEGACY"] = "LEGACY_SOURCE"
        args = Namespace(set_secret="LEGACY_SOURCE", generate_secrets=False, json=True)
        with (
            patch("sandbox.hosting.secret_resolution._service", return_value=service),
            patch.object(personal, "resolve_secret", return_value="p" * 5120),
            patch.object(personal, "write_secret") as write,
            patch.object(hosting_cmd, "getpass", return_value="shorter"),
            redirect_stdout(io.StringIO()),
        ):
            hosting_cmd._cmd_host_secrets(self.validated, args)
        write.assert_called_once_with("LEGACY_SOURCE", "shorter")

    def test_reads_run_side_by_side_up_to_the_limit(self):
        service = self.bind_items(3 * HOSTING_READS_AT_ONCE, str)
        together = threading.Barrier(HOSTING_READS_AT_ONCE)
        lock, running, most = threading.Lock(), [], []

        def read(policy, _handle):
            with lock:
                running.append(policy["key"])
                most.append(len(running))
            together.wait(timeout=20)
            with lock:
                running.remove(policy["key"])
            return policy["key"].encode()

        self.provider.resolve_exact.side_effect = read
        with patch("sandbox.hosting.secret_resolution._service", return_value=service):
            values = resolve_provider_values(self.validated)
        self.assertEqual(values, {f"SOURCE_{index}": f"ITEM_{index}"
                                  for index in range(3 * HOSTING_READS_AT_ONCE)})
        self.assertEqual(max(most), HOSTING_READS_AT_ONCE)

    def test_a_timed_out_item_stops_the_remaining_reads(self):
        service = self.bind_items(5 * HOSTING_READS_AT_ONCE, str)
        refused, together = threading.Event(), threading.Barrier(HOSTING_READS_AT_ONCE)

        def read(policy, _handle):
            together.wait(timeout=20)  # A slow machine must not refuse before the last read starts.
            if policy["key"] == "ITEM_1":
                refused.set()
                raise SecretBrokerError("operation_timeout", PRIVATE_DIAGNOSTIC)
            refused.wait(timeout=20)
            time.sleep(0.3)
            return VALUE.encode()

        self.provider.resolve_exact.side_effect = read
        with (
            patch("sandbox.hosting.secret_resolution._service", return_value=service),
            patch.object(personal, "resolve_secret") as legacy,
            self.assertRaises(HostingSecretRefusal) as failure,
        ):
            hosting_cmd._secret_status(self.validated)
        self.assertEqual(failure.exception.code, "hosting_secret_unavailable")
        self.assertIn("operation_timeout", failure.exception.detail)
        self.assertEqual(self.reads_made(), HOSTING_READS_AT_ONCE)
        legacy.assert_not_called()
        audit = self.audits.read_text()
        events = [json.loads(line) for line in audit.splitlines()]
        started = sorted(f"ITEM_{index}" for index in range(5 * HOSTING_READS_AT_ONCE))[:HOSTING_READS_AT_ONCE]
        for phase in ("intent", "outcome"):
            self.assertEqual(sorted(event["keys"][0] for event in events if event["phase"] == phase), started)
        for private in (VALUE, PRIVATE_DIAGNOSTIC):
            self.assertNotIn(private, audit)

    def test_consumer_only_profile_cannot_be_run_or_edited_as_a_personal_item(self):
        for surface in ("cli", "mcp"):
            with self.subTest(surface=surface), self.assertRaises(SecretBrokerError) as refusal:
                self.service.use_profile("database", surface=surface)
            self.assertEqual(refusal.exception.code, "profile_denied")
        args = Namespace(set_secret="APP_PASSWORD_SOURCE")
        with (
            patch("sandbox.hosting.secret_resolution._service") as service,
            patch.object(hosting_cmd, "getpass") as prompt,
            self.assertRaises(HostingSecretRefusal),
        ):
            hosting_cmd._cmd_host_secrets(self.validated, args)
        prompt.assert_not_called()
        service.assert_not_called()
        self.provider.resolve_exact.assert_not_called()

    def test_apply_refuses_denied_provider_before_nested_submission_or_generation(self):
        self.provider.resolve_exact.side_effect = SecretBrokerError("provider_denied", PRIVATE_DIAGNOSTIC)
        args = Namespace(action="apply", project_dir=str(self.root), environment="production",
                         remote="synthetic-host", confirm=True, generate_secrets=True, json=True)
        output = io.StringIO()
        with (
            patch.object(hosting, "validate_manifest", return_value=self.validated),
            patch.object(hosting_cmd, "host_target", return_value=object()),
            patch("sandbox.hosting.server_cli_target.is_owner_target", return_value=True),
            patch("sandbox.hosting.secret_resolution._service", return_value=self.service),
            patch.object(hosting_cmd, "_submit_existing_owner_apply") as submit,
            patch.object(hosting_cmd, "_generate_missing_secrets") as generate,
            patch.object(hosting_cmd, "RecoveryRepository") as repository,
            redirect_stdout(output),
            redirect_stderr(output),
            self.assertRaises(SystemExit) as failure,
        ):
            hosting_cmd.cmd_host({}, args)
        self.assertEqual(failure.exception.code, 1)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["code"], "hosting_secret_unavailable")
        self.assertIn("provider_denied", payload["error"])
        self.assertNotIn(PRIVATE_DIAGNOSTIC, output.getvalue())
        self.assertNotIn(PRIVATE_DIAGNOSTIC, self.audits.read_text())
        submit.assert_not_called()
        generate.assert_not_called()
        repository.assert_not_called()

    def test_missing_item_refuses_stack_secret_gate_before_personal_generation(self):
        self.provider.resolve_exact.return_value = b""
        self.validated["secrets"]["generated"]["OTHER"] = "GENERATED_SOURCE"
        with (
            patch("sandbox.hosting.secret_resolution._service", return_value=self.service),
            patch.object(personal, "resolve_secret") as legacy,
            patch.object(personal, "write_secret") as write,
            self.assertRaises(HostingSecretRefusal) as failure,
        ):
            host_stack._secrets_gate(self.validated, generate=True, confirm=True)
        self.assertEqual(failure.exception.code, "hosting_secret_unavailable")
        self.assertIn("item_unavailable", failure.exception.detail)
        legacy.assert_not_called()
        write.assert_not_called()

    def test_profile_edits_invalidate_provider_authority(self):
        source = self.config["secrets"]["sources"]
        profiles = self.config["secrets"]["useProfiles"]
        initial = bind_provider_authorities(source, profiles, project_root=self.root)
        for field, changed in (("destination", "ANOTHER"), ("project", "other-app"),
                               ("environment", "staging")):
            with self.subTest(field=field):
                edited = {"database": {**profiles["database"], field: changed}}
                rebound = bind_provider_authorities(source, edited, project_root=self.root)
                self.assertNotEqual(initial["database-item"]["authorityDigest"],
                                    rebound["database-item"]["authorityDigest"])

    def test_hosting_composition_disables_credential_dependency_bootstrap(self):
        with patch("sandbox.secrets.credentials.manifest.create_credential_store") as create:
            build_secret_service(
                project_root=self.root, config=self.config, personal_path=self.root / "unused",
                runtime_root=self.root, provider_adapter=self.provider, bootstrap_dependencies=False,
            )
        create.assert_called_once_with(bootstrap_dependencies=False)
        create.return_value.prepare.assert_not_called()

    def test_invalid_and_ambiguous_bindings_are_refused(self):
        for change in ({"key": "OTHER"}, {"argv": ["unused"]}, {"mcp": True},
                       {"destination": "COMPOSE_FILE"}):
            with self.subTest(change=change):
                config = _config()
                config["useProfiles"]["database"].update(change)
                with self.assertRaises(ValueError):
                    normalize_secret_config({"secrets": config})
        binding = {"source": "SOURCE", "provider_profile": "database"}
        self.assertEqual(hosting._secrets({"secrets": {"required": {"A": binding}}})["provider_profiles"],
                         {"SOURCE": "database"})
        for required, generated, detail in (
                ({"A": {"source": "SOURCE"}}, {}, ""),
                ({"A": binding, "B": "SOURCE"}, {}, "exactly one required key and no generated key"),
                ({"A": binding}, {"B": "SOURCE"}, "exactly one required key and no generated key")):
            with (self.subTest(required=required, generated=generated),
                  self.assertRaises(hosting.HostingRefusal) as refusal):
                hosting._secrets({"secrets": {"required": required, "generated": generated}})
            self.assertEqual(refusal.exception.code, "hosting_secret_profile_invalid")
            self.assertIn(detail, refusal.exception.detail)

    def test_provider_marker_preserves_live_checkpoint_and_refuses_recovery(self):
        target = "synthetic-host/example-app/production"
        key_path = self.root / "binding.key"
        metadata_root = self.root / "bindings"
        unused_file = self.root / "absent"
        key, version = personal.hosting_binding_key(key_path)
        prepared = personal.prospective_hosting_binding_reference(
            target, {}, key=key, key_version=version, path=metadata_root,
            secret_path=unused_file, provider_bound=True,
        )
        published = personal.write_hosting_binding_metadata(
            target, {}, key=key, key_version=version, path=metadata_root,
            secret_path=unused_file, prepared=prepared, provider_bound=True,
        )
        options = {"path": metadata_root, "key_path": key_path, "secret_path": unused_file}
        self.assertEqual(personal.read_hosting_binding_metadata(target, compare_values=True, **options),
                         published)
        with self.assertRaisesRegex(ValueError, "recovery is unavailable"):
            personal.read_hosting_binding_metadata(target, **options)
        self.assertFalse(unused_file.exists())
        self.assertEqual(prepared["bindings"], [])
        self.assertTrue(prepared["provider_bound"])
        self.assertEqual(prepared["schema_version"], 2)

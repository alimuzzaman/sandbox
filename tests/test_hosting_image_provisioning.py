from __future__ import annotations

import json
import hashlib
from contextlib import contextmanager, nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.hosting.images.provisioning import (
    ProvisioningError, SshAgentRollbackSigner, install_owner_only_json,
    install_owner_only_json_pair, install_activation_bundle,
    prepare_activation_bundle, prepare_machine_policy, prepare_stage_binding,
    prepare_stage_bundle, replace_expired_stage_bundle, reuse_owner_only_stage_bundle,
    target_policy_selector,
)
from sandbox.hosting.images.staging_models import HelperIdentity, StagingTarget
from tests.test_hosting_image_plan_set import FakeVerifier, make_bundle, policy_mapping
from tests.test_hosting_image_staging_v2 import observation, plan_set, policy_set, request_set


class ProvisioningTests(unittest.TestCase):
    def test_candidate_selector_uses_its_own_project_directory(self):
        from sandbox.commands.hosting import _host_image_v2_runtime_selector
        validated = {"project": "widget", "environment": "production",
                     "compose": {"files": ["compose.yml"]}}
        snapshot = SimpleNamespace(snapshot_id="compose-snapshot/candidate-a",
            snapshot_digest="sha256:" + "a" * 64, provider_revision="candidate-test",
            configuration_digest="sha256:" + "b" * 64, input_contract="candidate-v1",
            target={"machine_identity": "machine-a", "target_identity": "target-a", "daemon_identity": "daemon-a"})
        with patch("sandbox.commands.hosting.remote.resolve_sandbox_home", return_value="/srv/sandbox"), \
                patch("sandbox.commands.hosting.hosting.compose_project_name", return_value="widget-production"):
            selector = _host_image_v2_runtime_selector(validated, {}, snapshot)
        self.assertEqual(selector["project_directory"], str(Path(selector["environment_file"]).parent))
        self.assertNotIn("deploy-src", json.dumps(selector))

    def test_candidate_preparation_uses_signed_revision_and_refuses_active_before_secrets(self):
        from sandbox.commands.hosting import _host_image_prepare_candidate_inputs

        validated = {"project": "widget", "environment": "production",
            "source_root": "/synthetic/source", "manifest_path": "/synthetic/source/sandbox.hosting.yml",
            "compose": {"files": ["compose.yml"], "service": "web", "container_port": 3000},
            "secrets": {"values": {"JOBS_ENABLED": "true"},
                        "required": {"TOKEN": "WIDGET_TOKEN"}, "generated": {}},
            "deploy": {"derived_environment": {"APP_SHA": "pushed_commit_sha"}}}
        revision = "a" * 40
        plan = SimpleNamespace(policy=SimpleNamespace(source_revision=revision,
            activation_environment_bindings=(("web", "WEB_IMAGE"),),
            persistent_services=("web",), one_shot_services=()),
            receipt=SimpleNamespace(images=(SimpleNamespace(name="web", image_ref="ghcr.io/acme/web@sha256:" + "a" * 64),)))
        host_state = {"hosts": {"target-a": {"loopback_port": 18300}}}
        calls = []

        def ssh(_entry, command, **kwargs):
            calls.append((command, kwargs["input_data"]))
            return SimpleNamespace(returncode=0, stdout='{"ok":true,"result":"prepared"}', stderr="")

        with patch("sandbox.commands.hosting.remote.resolve_sandbox_home", return_value="/srv/sandbox"), \
                patch("sandbox.commands.hosting.hosting.state_key", return_value="target-a"), \
                patch("sandbox.commands.hosting._secret_status", return_value=(
                    {"WIDGET_TOKEN": "synthetic-private-input-canary"}, [])) as secrets, \
                patch("sandbox.hosting.images.activation.private_inputs.capture_source",
                      return_value={"compose.yml": "c3ludGhldGlj", "sandbox.hosting.yml": "c3ludGhldGlj"}) as capture, \
                patch("sandbox.commands.hosting.hosting.validate_manifest", return_value=validated) as validate, \
                patch("sandbox.commands.hosting.personal_secrets.hosting_binding_broker_lock", side_effect=nullcontext), \
                patch("sandbox.commands.hosting.remote.ssh_run", side_effect=ssh):
            with self.assertRaises(ValueError):
                _host_image_prepare_candidate_inputs(validated, {}, plan,
                    snapshot_id="compose-snapshot/candidate-a", activation_state={"active": {}},
                    host_state=host_state, remote_name="registered", configuration_key=b"k" * 32)
            secrets.assert_not_called(); self.assertEqual(calls, [])
            capture.assert_not_called()
            _host_image_prepare_candidate_inputs(validated, {}, plan,
                snapshot_id="compose-snapshot/candidate-a", activation_state={"active": None},
                host_state=host_state, remote_name="registered", configuration_key=b"k" * 32)
            secrets.reset_mock()
            validate.return_value = {**validated, "secrets": {**validated["secrets"], "values": {"JOBS_ENABLED": "false"}}}
            with self.assertRaisesRegex(ValueError, "manifest changed"):
                _host_image_prepare_candidate_inputs(validated, {}, plan,
                    snapshot_id="compose-snapshot/candidate-b", activation_state={"active": None},
                    host_state=host_state, remote_name="registered", configuration_key=b"k" * 32)
            secrets.assert_not_called()
        self.assertEqual(len(calls), 1)
        command, private = calls[0]; frame = json.loads(private)
        self.assertEqual(frame["source_revision"], revision)
        self.assertEqual(frame["source_files"]["compose.yml"], "c3ludGhldGlj")
        self.assertNotIn("source_directory", frame)
        self.assertEqual(frame["render_contract"]["captured_environment"]["TOKEN"],
                         "synthetic-private-input-canary")
        self.assertIn("JOBS_ENABLED=true", frame["environment"])
        self.assertIn("APP_SHA=" + revision, frame["environment"])
        self.assertIn("synthetic-private-input-canary", frame["environment"])
        self.assertNotIn("synthetic-private-input-canary", command)
        self.assertIn("127.0.0.1:18300:3000", frame["compose_override"])

    def test_activation_rotation_expiry_authority_and_atomic_publication(self):
        from sandbox.hosting.images.activation.models import activation_digest
        from sandbox.hosting.images.activation.v2_models import PrivateComposeInputSnapshotV2
        from tests.test_hosting_image_activation_v2 import artifacts, grant_for
        plan, proof, snapshot = artifacts()
        grant = grant_for(plan, proof)

        def bundle(expiry, **grant_changes):
            snap = snapshot.body_mapping()
            snap.pop("schema_version")
            snap["selected_services"] = tuple(snap["selected_services"])
            snap["expires_at"] = expiry
            body = {**grant.body_mapping(), "expires_at": expiry, **grant_changes}
            return {"schema_version": 2,
                "compose_snapshot": PrivateComposeInputSnapshotV2.create(**snap).as_mapping(),
                "rollback_grant": {**body, "grant_digest": activation_digest(
                    "sandbox.hosting.images.rollback-grant.v2", body)},
                "rollback_grant_public_key": "ssh-ed25519 Zml4dHVyZQ==",
                "stage_ledger": {"authority": "feature-050-stage-ledger-v2", "revision": 7}}

        with tempfile.TemporaryDirectory(dir=Path.home()) as temp, patch(
                "sandbox.hosting.images.provisioning.SshRollbackGrantVerifier.verify",
                return_value=True):
            root = Path(temp); root.chmod(0o700)
            path = root / "activation.json"
            old, fresh = bundle(100), bundle(300)
            install_owner_only_json(path, old)
            original = path.read_bytes()
            for invalid in (bundle(300, authority_revision="other"),
                            bundle(300, prior_generation_digest="sha256:" + "f" * 64),
                            {**fresh, "unexpected": True}):
                with self.assertRaises(ProvisioningError):
                    install_activation_bundle(path, invalid, now=200)
                self.assertEqual(path.read_bytes(), original)
            with self.assertRaisesRegex(ProvisioningError, "conflict"):
                install_activation_bundle(path, fresh, now=50)
            with patch("sandbox.hosting.images.provisioning.SshRollbackGrantVerifier.verify",
                       return_value=False), self.assertRaises(ProvisioningError):
                install_activation_bundle(path, fresh, now=200)
            with patch("sandbox.hosting.images.provisioning.os.replace",
                       side_effect=OSError("synthetic failure")), self.assertRaises(ProvisioningError):
                install_activation_bundle(path, fresh, now=200)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(install_activation_bundle(path, fresh, now=200), "installed")
            self.assertEqual(json.loads(path.read_bytes()), fresh)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            archived = list(root.glob("activation.json.expired-*"))
            self.assertEqual(len(archived), 1)
            self.assertEqual(archived[0].read_bytes(), original)
            self.assertEqual(archived[0].stat().st_mode & 0o777, 0o600)
            self.assertEqual(install_activation_bundle(path, fresh, now=200), "replayed")
            self.assertEqual(list(root.glob(".provision-*")), [])
            for retained in ({**old, "compose_snapshot": fresh["compose_snapshot"]},
                             {**old, "rollback_grant": fresh["rollback_grant"]},
                             {**old, "stage_ledger": {}},
                             bundle(100, expected_generation=1)):
                path.unlink(); install_owner_only_json(path, retained)
                with self.assertRaises(ProvisioningError):
                    install_activation_bundle(path, fresh, now=200)
                self.assertEqual(json.loads(path.read_bytes()), retained)
            path.chmod(0o644)
            with self.assertRaises(ProvisioningError):
                install_activation_bundle(path, fresh, now=200)
            path.unlink(); path.symlink_to(archived[0])
            with self.assertRaises(ProvisioningError):
                install_activation_bundle(path, fresh, now=200)

    @staticmethod
    def _stage_bundle_fixture(root: Path, *, expires_at: str = "2999-01-01T00:00:00Z"):
        plan = plan_set(); scope = plan.policy.target_scope
        target = StagingTarget("machine-a",
            f"{scope.remote}/{scope.project}/{scope.environment}", "daemon-a")
        helper = HelperIdentity("sha256:" + "9" * 64,
            "sandbox-image-stage-helper-v2", "a" * 40,
            "systemd-cgroup-v2-batch-stage-v2")
        binding = prepare_stage_binding(
            plan=plan, target=target, machine_identity="machine-a",
            source_reference="personal/GHCR_TOKEN", expires_at=expires_at,
            owner="personal")
        bundle = prepare_stage_bundle(
            plan=plan, target=target, helper=helper, binding=binding,
            credential_reference_revision="credential-revision-a",
            secret_sources={})
        path = root / "policies" / "stage.json"
        install_owner_only_json(path, bundle)
        return plan, target, helper, bundle, path

    def test_stage_bundle_reuses_exact_unexpired_policy_despite_new_requested_expiry(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700)
            plan, target, helper, bundle, path = self._stage_bundle_fixture(root)
            reused = reuse_owner_only_stage_bundle(
                path, plan=plan, target=target, helper=helper,
                machine_identity="machine-a",
                source_reference="personal/GHCR_TOKEN", owner="personal",
                credential_reference_revision="credential-revision-a",
                secret_sources={})
        self.assertEqual(reused, bundle)

    def test_stage_bundle_replays_legacy_millisecond_expiry_after_reload(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700)
            plan, target, helper, bundle, path = self._stage_bundle_fixture(
                root, expires_at="2999-01-01T00:00:00.466Z")
            # Reproduce a bundle written before timestamp hashing used the
            # binding model's canonical form: the persisted field had six
            # fractional digits while its binding id was derived from .466Z.
            legacy = {**bundle, "binding": {
                **bundle["binding"], "expires_at": "2999-01-01T00:00:00.466000Z"}}
            path.unlink(); install_owner_only_json(path, legacy)
            reused = reuse_owner_only_stage_bundle(
                path, plan=plan, target=target, helper=helper,
                machine_identity="machine-a",
                source_reference="personal/GHCR_TOKEN", owner="personal",
                credential_reference_revision="credential-revision-a",
                secret_sources={})
        self.assertEqual(reused, legacy)

    def test_stage_bundle_reuse_refuses_expired_policy(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700)
            plan, target, helper, bundle, path = self._stage_bundle_fixture(root)
            expired_binding = prepare_stage_binding(
                plan=plan, target=target, machine_identity="machine-a",
                source_reference="personal/GHCR_TOKEN",
                expires_at="2000-01-01T00:00:00Z", owner="personal")
            bundle["binding"] = expired_binding.to_dict()
            path.unlink(); install_owner_only_json(path, bundle)
            self.assertIsNone(reuse_owner_only_stage_bundle(
                path, plan=plan, target=target, helper=helper,
                machine_identity="machine-a",
                source_reference="personal/GHCR_TOKEN", owner="personal",
                credential_reference_revision="credential-revision-a",
                secret_sources={}))

    def test_stage_bundle_rotates_only_an_expired_ready_policy(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700)
            plan, target, helper, bundle, path = self._stage_bundle_fixture(root)
            expired_binding = prepare_stage_binding(
                plan=plan, target=target, machine_identity="machine-a",
                source_reference="personal/GHCR_TOKEN",
                expires_at="2000-01-01T00:00:00Z", owner="personal")
            bundle["binding"] = expired_binding.to_dict()
            path.unlink(); install_owner_only_json(path, bundle)
            fresh_binding = prepare_stage_binding(
                plan=plan, target=target, machine_identity="machine-a",
                source_reference="personal/GHCR_TOKEN",
                expires_at="2999-01-01T00:00:00Z", owner="personal")
            replacement = prepare_stage_bundle(
                plan=plan, target=target, helper=helper, binding=fresh_binding,
                credential_reference_revision="credential-revision-a",
                secret_sources={})
            self.assertEqual(replace_expired_stage_bundle(path, replacement), "rotated")
            self.assertEqual(json.loads(path.read_text()), replacement)
            with self.assertRaisesRegex(ProvisioningError, "conflict"):
                replace_expired_stage_bundle(path, bundle)

    def test_stage_bundle_reuse_refuses_malformed_or_mismatched_authority(self):
        mutations = {
            "schema": lambda value: value.update(extra="unexpected"),
            "plan": lambda value: value["policy"].update(
                plan_set_digest="sha256:" + "f" * 64),
            "target": lambda value: value["policy"]["target"].update(
                daemon_identity="daemon-b"),
            "helper": lambda value: value["policy"]["helper"].update(
                runtime_revision="b" * 40),
            "capability": lambda value: value["policy"].update(
                capability_revision="other-capability"),
            "source": lambda value: value["binding"].update(
                source_reference="personal/OTHER_TOKEN"),
            "reference_revision": lambda value: value["policy"].update(
                credential_reference_revision="credential-revision-b"),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory(dir=Path.home()) as temp:
                root = Path(temp); root.chmod(0o700)
                plan, target, helper, bundle, path = self._stage_bundle_fixture(root)
                mutate(bundle); path.unlink(); install_owner_only_json(path, bundle)
                with self.assertRaises(ProvisioningError):
                    reuse_owner_only_stage_bundle(
                        path, plan=plan, target=target, helper=helper,
                        machine_identity="machine-a",
                        source_reference="personal/GHCR_TOKEN", owner="personal",
                        credential_reference_revision="credential-revision-a",
                        secret_sources={})

    def test_authenticated_identity_is_independent_of_optional_resource_telemetry(self):
        from sandbox.commands.hosting import _authenticated_machine_identity
        from sandbox.hosting.recovery.service import RecoveryAuthorityError

        with patch("sandbox.resources.context.authenticated_target_identity",
                   return_value={"target_identity": "a" * 24,
                                 "evidence_state": "partial"}) as identity, \
             patch("sandbox.resources.context._build_host_memory_service",
                   side_effect=AssertionError("optional telemetry service was opened")):
            self.assertEqual(_authenticated_machine_identity(
                "scaleway-sandbox", allow_partial=True), "a" * 24)
            self.assertEqual(_authenticated_machine_identity("scaleway-sandbox"), "a" * 24)
            self.assertEqual(identity.call_count, 2)
            identity.side_effect = ValueError("recovery_target_identity_unavailable")
            with self.assertRaises(RecoveryAuthorityError):
                _authenticated_machine_identity("scaleway-sandbox", allow_partial=True)

    def test_missing_authority_refuses_before_target_mutation_port_is_opened(self):
        from sandbox.commands.hosting import _cmd_host_image_provision
        class Recovery:
            def target_mutation_port(self, _name):
                raise AssertionError("authority must be complete before opening target state")
        args = SimpleNamespace(remote="production", environment="production",
            provision_phase="machine-policy", confirm=True,
            signed_receipt_directory=None, policy_authority_id=None, policy_revision=None,
            rollback_public_key=None, rollback_authority_id=None,
            rollback_authority_revision=None, compose_provider_revision=None,
            service_image_binding=[], activation_environment_binding=[])
        output = StringIO()
        with patch("sandbox.commands.hosting.RecoveryRepository", return_value=Recovery()), \
                redirect_stdout(output), self.assertRaises(SystemExit):
            _cmd_host_image_provision({}, {"project": "p", "environment": "production",
                "compose": {}}, args)
        self.assertEqual(json.loads(output.getvalue())["code"], "artifact_invalid")

    def test_machine_policy_cli_installs_authority_pair_and_replays(self):
        from sandbox.commands.hosting import _cmd_host_image_provision
        template = None
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700); receipts = root / "receipts"; receipts.mkdir()
            digest = make_bundle(receipts); template = policy_mapping(digest)
            private = root / "signer"
            subprocess.run(("/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                "-f", str(private)), check=True)
            public = private.with_suffix(".pub"); public.chmod(0o600)
            class Port:
                @contextmanager
                def target_mutation_transaction(self, _target): yield
            class Recovery:
                def target_mutation_port(self, _name): return Port()
            compose = {"service": "lenzora-web",
                "background_services": [item for item in template["persistent_services"]
                                        if item != "lenzora-web"],
                "init_services": template["one_shot_services"]}
            validated = {"project": "lenzora", "environment": "production",
                         "compose": compose}
            args = SimpleNamespace(remote="production", environment="production",
                provision_phase="machine-policy", confirm=True,
                signed_receipt_directory=str(receipts),
                policy_authority_id=template["authority_id"], policy_revision=1,
                rollback_public_key=str(public),
                rollback_authority_id="rollback-authority/controller-a",
                rollback_authority_revision="rollback-v2",
                compose_provider_revision="compose-provider-v2",
                service_image_binding=[f"{row['service']}={row['image']}"
                    for row in template["service_image_bindings"]],
                activation_environment_binding=[
                    f"{row['image']}={row['environment_variable']}"
                    for row in template["activation_environment_bindings"]])
            outputs = []
            with patch("sandbox.commands.hosting.RUNTIME_DIR", root / "runtime"), \
                    patch("sandbox.commands.hosting.RecoveryRepository", return_value=Recovery()):
                for _ in range(2):
                    stream = StringIO()
                    with redirect_stdout(stream): _cmd_host_image_provision({}, validated, args)
                    outputs.append(json.loads(stream.getvalue()))
            self.assertEqual([item["result_class"] for item in outputs],
                             ["installed", "replayed"])
            self.assertEqual([item["authority_result_class"] for item in outputs],
                             ["installed", "replayed"])
            for item in outputs:
                self.assertNotIn(str(private), json.dumps(item))

    def test_machine_policy_cli_retains_prior_receipt_policy_for_release_rotation(self):
        from sandbox.commands.hosting import _cmd_host_image_provision
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700)
            first_receipt = root / "first"; first_receipt.mkdir()
            second_receipt = root / "second"; second_receipt.mkdir()
            first_digest = make_bundle(first_receipt)
            make_bundle(second_receipt)
            second = json.loads((second_receipt / "receipt.json").read_text())
            second_sha = "a" * 40
            second["source_sha"] = second_sha
            second["sentry_sha"] = second_sha
            second["workflow"]["sha"] = second_sha
            second_bytes = json.dumps(second, sort_keys=True, separators=(",", ":")).encode()
            (second_receipt / "receipt.json").write_bytes(second_bytes)
            (second_receipt / "receipt.sha256").write_text(
                f"{__import__('hashlib').sha256(second_bytes).hexdigest()}  receipt.json\n")
            template = policy_mapping(first_digest)
            private = root / "signer"
            subprocess.run(("/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                "-f", str(private)), check=True)
            public = private.with_suffix(".pub"); public.chmod(0o600)
            class Port:
                @contextmanager
                def target_mutation_transaction(self, _target): yield
            class Recovery:
                def target_mutation_port(self, _name): return Port()
            validated = {"project": "lenzora", "environment": "production", "compose": {
                "service": "lenzora-web",
                "background_services": [item for item in template["persistent_services"]
                                        if item != "lenzora-web"],
                "init_services": template["one_shot_services"],
            }}
            args = SimpleNamespace(remote="production", environment="production",
                provision_phase="machine-policy", confirm=True,
                signed_receipt_directory=str(first_receipt),
                policy_authority_id=template["authority_id"], policy_revision=1,
                rollback_public_key=str(public),
                rollback_authority_id="rollback-authority/controller-a",
                rollback_authority_revision="rollback-v2",
                compose_provider_revision="compose-provider-v2",
                service_image_binding=[f"{row['service']}={row['image']}"
                    for row in template["service_image_bindings"]],
                activation_environment_binding=[
                    f"{row['image']}={row['environment_variable']}"
                    for row in template["activation_environment_bindings"]])
            outputs = []
            with patch("sandbox.commands.hosting.RUNTIME_DIR", root / "runtime"), \
                    patch("sandbox.commands.hosting.RecoveryRepository", return_value=Recovery()):
                for receipt in (first_receipt, second_receipt, second_receipt):
                    args.signed_receipt_directory = str(receipt)
                    stream = StringIO()
                    with redirect_stdout(stream): _cmd_host_image_provision({}, validated, args)
                    outputs.append(json.loads(stream.getvalue()))

            self.assertEqual([item["result_class"] for item in outputs],
                             ["installed", "installed", "replayed"])
            self.assertEqual([item["authority_result_class"] for item in outputs],
                             ["installed", "replayed", "replayed"])
            self.assertNotEqual(outputs[0]["installed_path"], outputs[1]["installed_path"])
            self.assertEqual(outputs[1]["installed_path"], outputs[2]["installed_path"])
            self.assertTrue(Path(outputs[0]["installed_path"]).is_file())
            self.assertTrue(Path(outputs[1]["installed_path"]).is_file())

    def test_stage_bundle_cli_mints_fixed_binding_without_printing_secret(self):
        from sandbox.commands.hosting import _cmd_host_image_provision
        from sandbox.hosting.images.staging_repository import StageRepository
        from sandbox.hosting.recovery.repository import RecoveryRepository
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700); project = root / "project"; project.mkdir()
            personal = root / ".env"; canary = "secret-stage-canary-never-output"
            personal.write_text(f"GHCR_TOKEN={canary}\n"); personal.chmod(0o600)
            plan = plan_set(); plan_path = root / "plan.json"
            plan_path.write_text(json.dumps(plan.as_mapping()))
            class ShortTimeoutRecoveryRepository(RecoveryRepository):
                def target_mutation_port(self, capability, *, timeout_seconds=0.05):
                    return super().target_mutation_port(
                        capability, timeout_seconds=timeout_seconds)
            validated = {"project": "lenzora", "environment": "production",
                "project_root": str(project), "compose": {}}
            args = SimpleNamespace(remote="production", environment="production",
                provision_phase="stage-bundle", confirm=True, verified_plan=str(plan_path),
                expected_generation=0, credential_source_reference="personal/GHCR_TOKEN",
                credential_expires_at="2999-01-01T00:00:00Z")
            outputs = []
            runtime = root / "runtime"
            (runtime / "hosting").mkdir(parents=True, mode=0o700)
            recovery = ShortTimeoutRecoveryRepository(
                runtime / "hosts.json", runtime / "hosting" / "locks")
            stage = StageRepository(runtime / "hosting" / "image-staging")
            target_id = "production/lenzora/production"
            with stage.target_lock(target_id):
                state = stage._load_unlocked(target_id)
                state.update(generation=1, ledger_revision=7)
                stage._write_unlocked(target_id, state)
            # A retained policy from an earlier plan must not block this exact
            # v2 plan.  V2 storage is digest-scoped; the legacy target-scoped
            # filename remains inert evidence.
            scope_id = hashlib.sha256(b"production\0lenzora\0production").hexdigest()
            legacy_path = runtime / "hosting" / "image-staging" / "policies" / f"{scope_id}.json"
            legacy_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            legacy_path.write_text(json.dumps({"retained": "prior-plan"}))
            with patch("sandbox.commands.hosting.RUNTIME_DIR", runtime), \
                    patch("sandbox.core._paths.RUNTIME_DIR", runtime), \
                    patch("sandbox.hosting.images.staging_repository.RUNTIME_DIR", runtime), \
                    patch("sandbox.commands.hosting.personal_secrets.secret_file",
                          return_value=personal), \
                    patch("sandbox.commands.hosting.RecoveryRepository", return_value=recovery), \
                    patch("sandbox.commands.hosting._authenticated_machine_identity",
                          return_value="machine-a"), \
                    patch("sandbox.transports.remote_hosting_images.RegisteredRemoteImageTransport.observe_authority",
                          return_value={"daemon_identity": "daemon-a", "helper": {}}):
                for expiry in ("2999-01-01T00:00:00Z", "2999-02-01T00:00:00Z"):
                    args.credential_expires_at = expiry
                    output = StringIO()
                    with redirect_stdout(output):
                        try: _cmd_host_image_provision({}, validated, args)
                        except SystemExit: pass
                    outputs.append((json.loads(output.getvalue()), output.getvalue()))
                from sandbox.transports.remote_hosting_images import RemoteImageStageError
                refused = StringIO()
                with patch("sandbox.transports.remote_hosting_images.RegisteredRemoteImageTransport.observe_authority",
                           side_effect=RemoteImageStageError("helper_failed", step="helper_digest")), \
                        redirect_stdout(refused), self.assertRaises(SystemExit):
                    _cmd_host_image_provision({}, validated, args)
            refused = json.loads(refused.getvalue())
            self.assertEqual((refused["code"], refused["detail"]),
                             ("helper_failed", "helper_digest"))
            payload = outputs[0][0]
            self.assertTrue(payload["ok"], payload)
            self.assertEqual(payload["target"]["target_identity"], target_id)
            self.assertEqual(payload["stage_generation"], 1)
            self.assertEqual(payload["stage_ledger_revision"], 7)
            self.assertEqual(payload["activation_generation"], 0)
            self.assertEqual([item[0]["result_class"] for item in outputs],
                             ["installed", "replayed"])
            self.assertEqual([item[0]["stage_generation"] for item in outputs], [1, 1])
            self.assertEqual([item[0]["staging_policy_digest"] for item in outputs],
                             [payload["staging_policy_digest"], payload["staging_policy_digest"]])
            self.assertNotIn(canary, "".join(item[1] for item in outputs))
            installed = json.loads(Path(payload["installed_path"]).read_text())
            self.assertEqual(installed["binding"]["owner"], "personal")
            self.assertNotIn(canary, json.dumps(installed))

    def test_machine_policy_is_receipt_bound_and_selector_is_fixed(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); digest = make_bundle(root); receipt = (root / "receipt.json").read_bytes()
            template = policy_mapping(digest)
            policy = prepare_machine_policy(
                receipt_bytes=receipt, authority_id=template["authority_id"],
                policy_revision=1, target_scope=template["target_scope"],
                persistent_services=tuple(template["persistent_services"]),
                one_shot_services=tuple(template["one_shot_services"]),
                service_image_bindings={row["service"]: row["image"]
                    for row in template["service_image_bindings"]},
                activation_environment_bindings={row["image"]: row["environment_variable"]
                    for row in template["activation_environment_bindings"]})
        self.assertEqual(policy.approved_receipt_digest, digest)
        self.assertEqual(target_policy_selector("production", "lenzora", "production"),
            __import__("hashlib").sha256(b"production\0lenzora\0production").hexdigest())

    def test_owner_only_install_replays_and_refuses_conflict_or_symlink(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700); path = root / "policy" / "a.json"
            self.assertEqual(install_owner_only_json(path, {"schema_version": 2}), "installed")
            self.assertEqual(install_owner_only_json(path, {"schema_version": 2}), "replayed")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaisesRegex(ProvisioningError, "conflict"):
                install_owner_only_json(path, {"schema_version": 3})
            linked = root / "linked"; linked.symlink_to(root / "policy", target_is_directory=True)
            with self.assertRaisesRegex(ProvisioningError, "path_unsafe"):
                install_owner_only_json(linked / "b.json", {"schema_version": 2})

    def test_pair_preflight_leaves_no_new_companion_on_known_conflict(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700)
            conflict = root / "policy.json"; companion = root / "authority.json"
            install_owner_only_json(conflict, {"value": "old"})
            with self.assertRaisesRegex(ProvisioningError, "conflict"):
                install_owner_only_json_pair(((companion, {"value": "new"}),
                    (conflict, {"value": "different"})))
            self.assertFalse(companion.exists())

    def test_stage_bundle_binds_plan_target_helper_and_existing_broker_metadata(self):
        from sandbox.isolation.credential_binding import CredentialBinding
        plan = plan_set(); scope = plan.policy.target_scope
        target = StagingTarget("machine-a",
            f"{scope.remote}/{scope.project}/{scope.environment}", "daemon-a")
        helper = HelperIdentity("sha256:" + "9" * 64, "sandbox-image-stage-helper-v2",
            "a" * 40, "systemd-cgroup-v2-batch-stage-v2")
        binding = CredentialBinding(
            binding_id="binding-a", instance_id="machine-a", source_reference="personal/GHCR_TOKEN",
            policy_digest="a" * 64, egress_digest="b" * 64, broker_digest="c" * 64,
            scheme="https", host="ghcr.io", port=443, method="GET", path="/token",
            auth_form="authorization_bearer", expires_at="2999-01-01T00:00:00Z",
            owner="hosting/image-stage", version=3, state="ready")
        bundle = prepare_stage_bundle(plan=plan, target=target, helper=helper,
            binding=binding, credential_reference_revision="credential-revision-a",
            secret_sources={})
        self.assertEqual(set(bundle), {"policy", "binding", "secret_sources"})
        self.assertEqual(bundle["policy"]["target"], target.as_mapping())
        self.assertNotIn("GHCR_TOKEN", json.dumps(bundle).replace("personal/GHCR_TOKEN", ""))
        wrong = StagingTarget("machine-a", "other/target/value", "daemon-a")
        with self.assertRaisesRegex(ProvisioningError, "target_mismatch"):
            prepare_stage_bundle(plan=plan, target=wrong, helper=helper, binding=binding,
                credential_reference_revision="credential-revision-a", secret_sources={})

    def test_broker_revision_observer_returns_no_credential_value(self):
        from sandbox.isolation.credential_binding import CredentialBinding
        from sandbox.isolation.credential_resolver import SecretReferenceResolver
        from sandbox.secrets.sources import SourceRegistry
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700); source = root / ".env"
            source.write_text("GHCR_TOKEN=secret-canary-never-output\n"); source.chmod(0o600)
            binding = CredentialBinding(
                binding_id="binding-a", instance_id="machine-a",
                source_reference="personal/GHCR_TOKEN", policy_digest="a" * 64,
                egress_digest="b" * 64, broker_digest="c" * 64, scheme="https",
                host="ghcr.io", port=443, method="GET", path="/token",
                auth_form="authorization_bearer", expires_at="2999-01-01T00:00:00Z",
                owner="personal", state="ready")
            resolver = SecretReferenceResolver(SourceRegistry(
                root, {}, personal_path=source, project_scope=root), owner=binding.owner)
            revision = resolver.observe_reference_revision(binding, revision_key=b"k" * 32)
        self.assertRegex(revision, r"^r1_[0-9a-f]{32}$")
        self.assertNotIn("secret-canary", revision)

    def test_provisioning_error_detail_is_value_free(self):
        self.assertEqual(ProvisioningError("bogus_code").code, "artifact_invalid")
        self.assertEqual(ProvisioningError("bogus_code").detail, "unlisted_code:bogus_code")
        self.assertIsNone(ProvisioningError("conflict", "/home/u/secret path").detail)
        self.assertIsNone(ProvisioningError("conflict").detail)

    def test_activation_bundle_uses_exact_ledger_and_verified_signature(self):
        plan = plan_set(); policy = policy_set(plan); request = request_set(plan, policy)
        proof = __import__("sandbox.hosting.images.staging_v2", fromlist=["StagedImageProofSet"]).StagedImageProofSet.create(
            request, policy, observation(plan, policy), 1)
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp); root.chmod(0o700); private = root / "authority"
            env = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}
            subprocess.run(("/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                "-f", str(private)), env=env, check=True)
            public = private.with_suffix(".pub"); public.chmod(0o600)
            def runner(argv, **kwargs):
                changed = tuple(str(private) if item == str(public) else item for item in argv)
                return subprocess.run(changed, **kwargs)
            signer = SshAgentRollbackSigner(public, "rollback-authority/controller-a", runner=runner)
            record = {"phase": "succeeded", "request_id": proof.request_id,
                "request_digest": proof.request_digest, "generation": proof.staging_generation,
                "ledger_revision": 7}
            bundle = prepare_activation_bundle(plan=plan, proof=proof, stage_record=record,
                stage_ledger_revision=7, current_generation=0,
                current_generation_digest="sha256:" + "0" * 64,
                target=proof.target.as_mapping(), configuration_digest="sha256:" + "b" * 64,
                snapshot_id="compose-snapshot/test-a", provider_revision="provider-v2",
                snapshot_expires_at=1000, authority_revision="rollback-v2",
                signer=signer, now=100, input_contract="candidate-v1")
            from sandbox.hosting.images.provisioning import reuse_activation_bundle
            path = root / "activation.json"
            install_owner_only_json(path, bundle)
            selectors = dict(plan=plan, proof=proof, current_generation=0,
                current_generation_digest="sha256:" + "0" * 64, stage_ledger_revision=7,
                snapshot_id="compose-snapshot/test-a", provider_revision="provider-v2",
                authority_id=signer.authority_id, authority_revision="rollback-v2",
                public_key=signer.public_key, now=200)
            with patch.object(signer, "sign", side_effect=AssertionError("replay cannot sign")):
                self.assertEqual(reuse_activation_bundle(path, **selectors), bundle)
            with self.assertRaisesRegex(ProvisioningError, "conflict") as caught:
                reuse_activation_bundle(path, **{**selectors, "stage_ledger_revision": 8})
            self.assertEqual(caught.exception.detail, "activation_bundle.compare")
            corrupt = root / "corrupt.json"
            corrupt.write_text("{not json"); corrupt.chmod(0o600)
            with self.assertRaisesRegex(ProvisioningError, "artifact_invalid") as caught:
                reuse_activation_bundle(corrupt, **selectors)
            self.assertTrue(caught.exception.detail.startswith("activation_bundle.read:"))
            with self.assertRaisesRegex(ProvisioningError, "expired"):
                reuse_activation_bundle(path, **{**selectors, "now": 1001})
            retained = path.read_bytes()
            migration = {**selectors, "input_contract": "candidate-v2",
                         "snapshot_id": "compose-snapshot/candidate-v2-distinct"}
            with self.assertRaisesRegex(ProvisioningError, "conflict"):
                reuse_activation_bundle(path, **migration)
            self.assertIsNone(reuse_activation_bundle(path, **{**migration, "now": 1001}))
            self.assertEqual(path.read_bytes(), retained)
            with self.assertRaisesRegex(ProvisioningError, "conflict"):
                reuse_activation_bundle(path, **{**migration, "now": 1001,
                                                "authority_revision": "different-authority"})
        self.assertEqual(bundle["stage_ledger"],
            {"authority": "feature-050-stage-ledger-v2", "revision": 7})
        self.assertEqual(bundle["compose_snapshot"]["input_contract"], "candidate-v1")
        self.assertEqual(bundle["rollback_grant"]["compose_snapshot_digest"],
                         bundle["compose_snapshot"]["snapshot_digest"])
        self.assertNotIn(str(private), json.dumps(bundle))
        record["ledger_revision"] = 8
        with self.assertRaisesRegex(ProvisioningError, "ledger_mismatch"):
            prepare_activation_bundle(plan=plan, proof=proof, stage_record=record,
                stage_ledger_revision=7, current_generation=0,
                current_generation_digest="sha256:" + "0" * 64,
                target=proof.target.as_mapping(), configuration_digest="sha256:" + "b" * 64,
                snapshot_id="compose-snapshot/test-a", provider_revision="provider-v2",
                snapshot_expires_at=1000, authority_revision="rollback-v2",
                signer=signer, now=100)
        record["ledger_revision"] = 7
        with self.assertRaisesRegex(ProvisioningError, "artifact_invalid"):
            prepare_activation_bundle(plan=plan, proof=proof, stage_record=record,
                stage_ledger_revision=7, current_generation=0,
                current_generation_digest="sha256:" + "0" * 64,
                target=proof.target.as_mapping(), configuration_digest="sha256:" + "b" * 64,
                snapshot_id="compose-snapshot/test-a", provider_revision="provider-v2",
                snapshot_expires_at=100, authority_revision="rollback-v2",
                signer=signer, now=100)
        class BadSigner:
            authority_id = "rollback-authority/controller-a"
            public_key = signer.public_key
            def sign(self, _unsigned): return "YmFk"
        with self.assertRaisesRegex(ProvisioningError, "signature_invalid"):
            prepare_activation_bundle(plan=plan, proof=proof, stage_record=record,
                stage_ledger_revision=7, current_generation=0,
                current_generation_digest="sha256:" + "0" * 64,
                target=proof.target.as_mapping(), configuration_digest="sha256:" + "b" * 64,
                snapshot_id="compose-snapshot/test-a", provider_revision="provider-v2",
                snapshot_expires_at=1000, authority_revision="rollback-v2",
                signer=BadSigner(), now=100)


if __name__ == "__main__": unittest.main()

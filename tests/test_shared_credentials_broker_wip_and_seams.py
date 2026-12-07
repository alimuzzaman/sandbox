"""Focused regressions for reconciled WIP broker modules, runtime plans, and sibling seams.

Tests run strictly in-process with synthetic fixtures and never require sibling
Stack 1 / Stack 3 modules or live Docker/network resources.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from sandbox.config.secrets import normalize_secret_config
from sandbox.hosting.recovery.repository import RecoveryRepository
from sandbox.hosting.shared_credentials import BROKER_PUBLIC_DISPATCH_ENABLED
from sandbox.hosting.shared_credentials.admission import CredentialAdmissionService
from sandbox.hosting.shared_credentials.application import RuntimeAction, _observe_ready
from sandbox.hosting.shared_credentials.authentication import (
    AuthenticationError, _ControlReceiptIssuer, require_authenticated,
)
from sandbox.hosting.shared_credentials.broker import _compose_registered_broker
from sandbox.hosting.shared_credentials.consumers import ConsumerError
from sandbox.hosting.shared_credentials.models import parse_operation
from sandbox.hosting.shared_credentials.owner_authentication import authenticate_owner_operation
from sandbox.hosting.shared_credentials.ports import (
    SiblingPortUnavailableError,
    load_held_writer_port,
    load_installation_binding_port,
    load_owner_endpoint_port,
    load_owner_peer_admission_port,
    load_owner_target_port,
)
from sandbox.hosting.shared_credentials.profiles import (
    normalize_hosting_profiles, registered_profiles,
)
from sandbox.hosting.shared_credentials.resolver import RegisteredCredentialResolver, ResolutionError
from sandbox.hosting.shared_credentials.runtime_plans import RuntimeRecipientPlan, compile_runtime_plan
from sandbox.hosting.shared_credentials import service
from sandbox.jobs.credential_operations import OperationState
from sandbox.jobs.registry import JobRepository
from sandbox.project_registry.json import JsonRegistryRepository, RegistryUpdateConflict
from sandbox.secrets.context import build_secret_service
from sandbox.secrets.models import SecretBrokerError
from sandbox.secrets.writer import load_revision_key, opaque_revision
from sandbox.services.process import ProcessResult
from tests.subprocess_support import run_test_process


def _binding_dict(**overrides):
    base = dict(
        schema_version=1,
        installation_id="1" * 32,
        incarnation="2" * 32,
        machine_identity="3" * 24,
        ownership_marker="4" * 24,
        runtime_revision="5" * 24,
        policy_revision="broad-owner-v2",
        policy_digest="6" * 64,
        execution_capabilities={"hosting.credentials": 1},
        layout_kind="owner",
    )
    base.update(overrides)
    return base


class _Gate:
    def __init__(self):
        self.epoch = uuid4().hex
        self.issuer = _ControlReceiptIssuer(self._valid)

    def _valid(self, receipt):
        return receipt._issuer is self.issuer and receipt.policy_epoch == self.epoch

    def token(self, principal="svc-a"):
        return self.issuer._issue(via="token", policy_epoch=self.epoch, service_principal=principal)

    def tailnet(self, login="alice@example.test", node="node-1"):
        return self.issuer._issue(via="tailnet", policy_epoch=self.epoch, login=login, node=node)


class GatedAndSiblingSeamTests(unittest.TestCase):
    def test_public_dispatch_flag_is_explicitly_disabled(self):
        self.assertIs(BROKER_PUBLIC_DISPATCH_ENABLED, False)

    def test_installation_binding_port_resolves_with_stack1_landed(self):
        port = load_installation_binding_port()
        self.assertTrue(callable(port.read_installation_binding))
        self.assertTrue(callable(port.validate_current))

    def test_sibling_stack_ports_fail_closed_when_absent(self):
        import sys
        from unittest import mock

        blocked = {
            "sandbox.installation.binding": None,
            "sandbox.hosting.canonical_held_writer": None,
            "sandbox.hosting.baselines.held_writer": None,
            "sandbox.hosting.owner_job_admission": None,
            "sandbox.hosting.owner_peers": None,
            "sandbox.hosting.owner_targets": None,
            "sandbox.hosting.endpoints.local": None,
            "sandbox.hosting.endpoints.authority": None,
            "sandbox.hosting.endpoints.repository": None,
        }
        with mock.patch.dict(sys.modules, blocked):
            for loader, expected_code in (
                (load_installation_binding_port, "credential_installation_adapter_unavailable"),
                (load_held_writer_port, "credential_held_writer_adapter_unavailable"),
                (load_owner_peer_admission_port, "owner_peer_admission_unavailable"),
                (load_owner_target_port, "credential_owner_target_adapter_unavailable"),
                (load_owner_endpoint_port, "credential_owner_endpoint_adapter_unavailable"),
            ):
                with self.subTest(loader=loader.__name__):
                    with self.assertRaises(SiblingPortUnavailableError) as caught:
                        loader()
                    self.assertEqual(caught.exception.code, expected_code)

    def test_owner_authentication_fails_closed_without_sibling_stack_and_delegates_policy(self):
        with self.assertRaises(AuthenticationError) as absent:
            authenticate_owner_operation(object())
        self.assertEqual(absent.exception.code, "owner_peer_admission_unavailable")

        # Simulate wired Stack 1 + Stack 3 ports via narrow seam module.
        validated = []

        class _FakePeer:
            def __init__(self, owner):
                self.owner = owner

        class _FakeAdmission:
            def __init__(self, peer, binding, initiating=None):
                self.peer = peer
                self.installation_binding = binding
                self.initiating_control_receipt = initiating
                self.live = True

            def require_current(self):
                if not self.live:
                    raise RuntimeError("ended")

        owner = SimpleNamespace(uid=1000, machine_identity="3" * 24, home=Path("/tmp/owner-home"))
        binding = _binding_dict(policy_revision="custom-broad-owner-policy")
        admission = _FakeAdmission(_FakePeer(owner), binding)
        peer_port = SimpleNamespace(OriginalPeerAdmission=_FakeAdmission, AuthenticatedOwnerPeer=_FakePeer)
        install_port = SimpleNamespace(
            validate_current=lambda raw, *, home: validated.append((raw["policy_revision"], home)),
        )
        with (
            patch("sandbox.hosting.shared_credentials.ports.load_owner_peer_admission_port", return_value=peer_port),
            patch("sandbox.hosting.shared_credentials.ports.load_installation_binding_port", return_value=install_port),
        ):
            owner_receipt = authenticate_owner_operation(admission)
            self.assertEqual(owner_receipt.via, "owner-peer")
            self.assertEqual(owner_receipt.service_principal, "owner:" + "1" * 32 + ":1000")
            self.assertEqual(validated[0], ("custom-broad-owner-policy", owner.home))
            gate = _Gate()
            token_receipt = gate.token("owner:" + "1" * 32 + ":1000")
            tailnet_receipt = gate.tailnet("owner@example.test", "owner-node")
            # Token, Tailnet, and owner-peer principal partitions stay strictly distinct.
            self.assertEqual(
                len({
                    require_authenticated(owner_receipt),
                    require_authenticated(token_receipt),
                    require_authenticated(tailnet_receipt),
                }),
                3,
            )
            # Machine-identity mismatch refuses before issuing.
            bad_admission = _FakeAdmission(_FakePeer(owner), _binding_dict(machine_identity="f" * 24))
            with self.assertRaises(AuthenticationError):
                authenticate_owner_operation(bad_admission)


class ProfilesAndSecretServiceHostingTests(unittest.TestCase):
    def _profile_descriptor(self, source="personal"):
        return {
            "source": source,
            "action": "host_apply",
            "environment": "staging",
            "sourceCommit": "a" * 40,
            "artifactDigest": "b" * 64,
            "manifestDigest": "c" * 64,
            "mappings": [{
                "kind": "provider",
                "source_key": "API_TOKEN",
                "destination": "API_TOKEN",
                "consumer_id": "runtime-app",
                "consumer_revision": "runtime-env-v1",
                "purpose": "runtime-environment",
            }],
        }

    def test_personal_source_is_accepted_without_explicit_sources_entry(self):
        normalized = normalize_hosting_profiles({"app": self._profile_descriptor("personal")}, {})
        self.assertEqual(normalized["app"]["source"], "personal")
        config = normalize_secret_config({"secrets": {"hostingProfiles": {"app": self._profile_descriptor("personal")}}})
        self.assertIn("app", config["hostingProfiles"])

    def test_hosting_snapshot_uses_hosting_surface_and_enforces_registered_profile(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="hosting-secrets-")))
        personal = root / "personal.env"
        secret_value = "SYNTHETIC_HOSTING_SECRET_VALUE_98765"
        personal.write_text(f"API_TOKEN={secret_value}\nUNREGISTERED_KEY=other\n")
        os.chmod(personal, 0o600)
        descriptor = self._profile_descriptor("personal")
        config = {"secrets": normalize_secret_config({"secrets": {"hostingProfiles": {"app": descriptor}}})}
        secret_service = build_secret_service(
            project_root=root, config=config, personal_path=personal, runtime_root=root / "runtime",
        )
        revision = opaque_revision(load_revision_key(secret_service.revision_key_path), personal.read_bytes())

        # Unregistered profile or unregistered key is refused before source access.
        with self.assertRaises(SecretBrokerError) as unknown_profile:
            secret_service._hosting_snapshot("personal", ("API_TOKEN",),
                expected_revision=revision, profile_name="missing")
        self.assertEqual(unknown_profile.exception.code, "hosting_profile_denied")

        with self.assertRaises(SecretBrokerError) as unknown_key:
            secret_service._hosting_snapshot("personal", ("UNREGISTERED_KEY",),
                expected_revision=revision, profile_name="app")
        self.assertEqual(unknown_key.exception.code, "hosting_profile_denied")

        # Registered hosting profile works on surface="hosting" without MCP export grants.
        preflight = secret_service._hosting_snapshot("personal", ("API_TOKEN",),
            expected_revision=revision, profile_name="app")
        self.assertEqual(preflight["names"], (("API_TOKEN", "present"),))
        self.assertNotIn(secret_value, json.dumps(preflight))

        borrowed = []
        outcome = secret_service._hosting_snapshot(
            "personal", ("API_TOKEN",),
            expected_revision=revision,
            expected_registration=preflight["registration"],
            profile_name="app",
            consumer=lambda values: (borrowed.append(dict(values)), "succeeded")[1],
        )
        self.assertEqual(outcome, {"code": "succeeded", "reason_code": "succeeded"})
        self.assertEqual(borrowed, [{"API_TOKEN": secret_value}])
        audit_text = (root / "runtime" / "secrets" / "audit.jsonl").read_text()
        self.assertNotIn(secret_value, audit_text)
        events = [json.loads(line) for line in audit_text.splitlines() if line.strip()]
        self.assertTrue(events)
        self.assertTrue(all(event["surface"] == "hosting" for event in events))


class RuntimePlansAndReadinessTests(unittest.TestCase):
    def _git(self, repo: Path, *args: str) -> str:
        result = run_test_process(
            ["git", "-C", str(repo), *args],
            env={
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.test",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.test",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_compile_runtime_plan_deterministic_and_enforces_custody(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="runtime-plans-"))).resolve()
        home = (root / "home").resolve()
        repo = (root / "repo").resolve()
        home.mkdir()
        repo.mkdir()
        os.chmod(repo, 0o755)
        self._git(repo, "init")
        image_db = "registry.example/db@sha256:" + "1" * 64
        image_app = "registry.example/app@sha256:" + "2" * 64
        compose_bytes = (
            "services:\n"
            "  db:\n"
            f"    image: {image_db}\n"
            "    environment:\n"
            "      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}\n"
            "    healthcheck:\n"
            "      test: ['CMD', 'pg_isready']\n"
            "    volumes:\n"
            "      - dbdata:/var/lib/postgresql/data\n"
            "    networks:\n"
            "      - internal\n"
            "  app:\n"
            f"    image: {image_app}\n"
            "    depends_on:\n"
            "      db:\n"
            "        condition: service_healthy\n"
            "    environment:\n"
            "      API_KEY: ${API_KEY}\n"
            "      PUBLIC_HOST: ${PUBLIC_HOST}\n"
            "    networks:\n"
            "      - internal\n"
            "volumes:\n"
            "  dbdata:\n"
            "networks:\n"
            "  internal:\n"
        ).encode("utf-8")
        compose_path = repo / "compose.yml"
        compose_path.write_bytes(compose_bytes)
        os.chmod(compose_path, 0o644)
        self._git(repo, "add", "compose.yml")
        self._git(repo, "commit", "-m", "init")
        tree = self._git(repo, "rev-parse", "HEAD^{tree}")
        owner = SimpleNamespace(
            home=home,
            uid=os.geteuid(),
            policy=SimpleNamespace(engine_socket="/var/run/docker.sock"),
        )
        raw_db = {
            "kind": "runtime_env",
            "compose_relative": "compose.yml",
            "compose_digest": hashlib.sha256(compose_bytes).hexdigest(),
            "service": "db",
            "image": image_db,
            "slots": ["POSTGRES_PASSWORD"],
        }
        git_bin = shutil.which("git")
        git_path = (os.path.dirname(git_bin) + os.pathsep + os.defpath) if git_bin else os.defpath
        self.enterContext(patch("sandbox.hosting.shared_credentials.resolver.os.defpath", git_path))
        plan_db = compile_runtime_plan(
            owner=owner, project="demo", environment="staging", name="demo-1",
            source_root=repo, checkout_root=repo, source_tree=tree,
            consumer_id="runtime-db", raw=raw_db,
        )
        self.assertIsInstance(plan_db, RuntimeRecipientPlan)
        self.assertEqual(plan_db.ready_condition, "service_healthy")
        self.assertEqual(plan_db.dependencies, ())
        compiled_db = json.loads(plan_db.compose_bytes.decode("utf-8"))
        self.assertEqual(list(compiled_db["services"]), ["db"])
        self.assertEqual(compiled_db["services"]["db"]["environment"], {"POSTGRES_PASSWORD": "${POSTGRES_PASSWORD}"})

        raw_app = {
            "kind": "runtime_env",
            "compose_relative": "compose.yml",
            "compose_digest": hashlib.sha256(compose_bytes).hexdigest(),
            "service": "app",
            "image": image_app,
            "slots": ["API_KEY"],
            "parameters": {"PUBLIC_HOST": "app.example.test"},
        }
        plan_app = compile_runtime_plan(
            owner=owner, project="demo", environment="staging", name="demo-1",
            source_root=repo, checkout_root=repo, source_tree=tree,
            consumer_id="runtime-app", raw=raw_app,
        )
        self.assertEqual(plan_app.ready_condition, "service_started")
        self.assertEqual(plan_app.dependencies, (("db", "service_healthy"),))
        compiled_app = json.loads(plan_app.compose_bytes.decode("utf-8"))
        self.assertEqual(compiled_app["services"]["app"]["environment"], {
            "API_KEY": "${API_KEY}", "PUBLIC_HOST": "app.example.test",
        })
        self.assertNotIn("depends_on", compiled_app["services"]["app"])

        # Host bind mount must be denied.
        bad_compose = compose_bytes.replace(b"dbdata:/var/lib/postgresql/data", b"/etc:/host-etc:ro")
        compose_path.write_bytes(bad_compose)
        self._git(repo, "add", "compose.yml")
        self._git(repo, "commit", "-m", "bad mount")
        bad_tree = self._git(repo, "rev-parse", "HEAD^{tree}")
        with self.assertRaises(ResolutionError) as denied:
            compile_runtime_plan(
                owner=owner, project="demo", environment="staging", name="demo-1",
                source_root=repo, checkout_root=repo, source_tree=bad_tree,
                consumer_id="runtime-db",
                raw={**raw_db, "compose_digest": hashlib.sha256(bad_compose).hexdigest()},
            )
        self.assertEqual(denied.exception.code, "credential_runtime_mount_denied")

    def test_runtime_action_zero_slots_and_observe_ready_states(self):
        action = RuntimeAction(
            compose_file=Path("/tmp/compose.json"),
            compose_digest="a" * 64,
            compose_project="demo-staging",
            service="migrate",
            image="registry.example/migrate@sha256:" + "b" * 64,
            engine_socket=Path("/var/run/docker.sock"),
            slot_names=(),
            owner_uid=0,
            original_deadline=time.time() + 30,
            ready_condition="service_completed_successfully",
        )
        self.assertEqual(action.slot_names, ())
        with self.assertRaises(ConsumerError):
            RuntimeAction(
                compose_file=Path("/tmp/compose.json"),
                compose_digest="a" * 64,
                compose_project="demo-staging",
                service="migrate",
                image="registry.example/migrate@sha256:" + "b" * 64,
                engine_socket=Path("/var/run/docker.sock"),
                slot_names=(),
                owner_uid=0,
                original_deadline=time.time() + 30,
                ready_condition="invalid_condition",
            )
        checkpoint = SimpleNamespace(terminal_status=lambda: None)
        cid = "a" * 12
        results = [
            ProcessResult(["docker"], 0, cid + "\n", "", False, False),
            ProcessResult(["docker"], 0, '"exited" "none" 0\n', "", False, False),
        ]
        with patch("sandbox.hosting.shared_credentials.application.BoundedProcessRunner") as runner_cls:
            runner_cls.return_value.run.side_effect = results
            self.assertTrue(_observe_ready(action, checkpoint=checkpoint, deadline=time.time() + 5))


class LifecycleEffectAndRegistryCasTests(unittest.TestCase):
    def test_lifecycle_effect_boundary_and_terminal_status_cancellation(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="lifecycle-effect-")))
        gate = _Gate()
        actor = gate.token()
        mapping = dict(
            kind="provider", source_key="PROVIDER_KEY", destination="API_KEY",
            consumer_id="fixture-app", consumer_revision="consumer-r1", purpose="app",
        )
        descriptor = dict(
            source="fixture-source", action="host_apply", environment="fixture",
            sourceCommit="c" * 40, artifactDigest="d" * 64, manifestDigest="e" * 64,
            mappings=[mapping],
        )
        profiles = registered_profiles({"fixture-profile": descriptor})
        body = dict(
            schema_version=1, request_id="lifecycle:test", action="host_apply",
            project_ref="fixture-project", expected_installation=_binding_dict(),
            target_ref=dict(target_id="fixture-target", copy_id="fixture-copy", incarnation="i-" + "7" * 32),
            source_commit=descriptor["sourceCommit"], artifact_digest=descriptor["artifactDigest"],
            manifest_digest=descriptor["manifestDigest"], environment="fixture",
            source_ref="fixture-source", source_revision="source-r1",
            profile_ref="fixture-profile", profile_revision=profiles["fixture-profile"].revision,
            mappings=[mapping], generate_requested=False, requested_deadline=time.time() + 30,
        )
        intent = parse_operation(json.dumps(body).encode(), actor)
        jobs = JobRepository(root / "jobs.sqlite")
        self.addCleanup(jobs.close)
        ledger = jobs.credential_operations()
        target = RecoveryRepository(root / "hosts.json", root / "locks")
        secrets = SimpleNamespace(
            hosting_profiles=profiles,
            _hosting_snapshot=lambda source, keys, **kw: {
                "names": tuple((key, "present") for key in keys),
                "registration": "fixture-reg",
            },
        )
        broker = _compose_registered_broker(secrets, actor)
        reserved = ledger.reserve(intent, project_identity="fixture-identity",
                                  effective_deadline=intent.requested_deadline)
        admission = CredentialAdmissionService(ledger, broker, revalidate=lambda item: None)
        receipt = admission.commit(actor, intent, broker.preflight(intent))
        writer = object()
        expected = SimpleNamespace(canonical_target_key="a" * 64)
        with (
            patch.object(service, "_host_binding", return_value=expected),
            patch.object(service, "_require_host_writer", return_value=None),
        ):
            with service.held_credential_execution(
                receipt, intent=intent, held_writer=writer, canonical_target_key="a" * 64,
                native_mutations=((target, "fixture/fixture/fixture"),),
            ):
                with service.lifecycle_effect_boundary(
                    receipt, intent=intent, step=service.LifecycleEffect.STAGE_RUNTIME,
                ) as checkpoint:
                    self.assertIsNone(checkpoint.terminal_status())
                    checkpoint.complete("succeeded")
                    self.assertEqual(checkpoint.terminal_status(), "disconnected")
            # Cancelling while a lifecycle effect is in flight switches terminal_status to cancelled
            # and leaves the operation frozen as effects_unknown.
            with self.assertRaises(service.CredentialExecutionError) as cancelled_err:
                with service.held_credential_execution(
                    receipt, intent=intent, held_writer=writer, canonical_target_key="a" * 64,
                    native_mutations=((target, "fixture/fixture/fixture"),),
                ):
                    with service.lifecycle_effect_boundary(
                        receipt, intent=intent, step=service.LifecycleEffect.PUBLISH_SOURCE,
                    ) as checkpoint:
                        ledger.cancel(intent.request_scope(), reserved.operation_id)
                        self.assertEqual(checkpoint.terminal_status(), "cancelled")
            self.assertEqual(cancelled_err.exception.code, "credential_effects_unknown")
        final = ledger.lookup(intent.request_scope(), operation_id=reserved.operation_id)
        self.assertIs(final.state, OperationState.EFFECTS_UNKNOWN)

    def test_project_registry_update_if_current_detects_concurrent_drift(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="reg-cas-")))
        project = root / "proj"
        project.mkdir()
        repo = JsonRegistryRepository(root / "registry.json")
        initial = repo.put(str(project), "default", name="demo")
        updated = repo.update_if_current(str(project), "default", expected=initial, changes={"note": "v1"})
        self.assertEqual(updated["note"], "v1")
        with self.assertRaises(RegistryUpdateConflict):
            repo.update_if_current(str(project), "default", expected=initial, changes={"note": "v2"})

    def test_resolver_git_listing_refuses_quoted_paths(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="resolver-git-")))
        resolver = RegisteredCredentialResolver(home=root)
        intent = SimpleNamespace(source_commit="a" * 40, artifact_digest="b" * 64)
        with patch.object(resolver, "_git", side_effect=[
            "a" * 40 + "\n",
            "c" * 40 + "\n",
            '100644 blob ' + "d" * 40 + '\t"weird\\nname.txt"\n',
        ]):
            with self.assertRaises(ResolutionError) as caught:
                resolver._artifact(root, {"artifact_relative": "art.tar"}, intent,
                                   checkout_root=root, source_tree="c" * 40)
        self.assertEqual(caught.exception.code, "credential_source_entry_unsupported")


if __name__ == "__main__":
    unittest.main()

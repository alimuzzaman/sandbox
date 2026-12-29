import base64
import hashlib
import json
import subprocess
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path

from sandbox.core import _remote
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.resources.network_capacity import evaluate_network_capacity
from sandbox.transports.remote_jobs import (
    RemoteJobAdmissionError,
    RemoteJobTransport,
    RemoteJobTransportError,
)


_SOURCE_COMMIT = "a" * 40
_CONTENT_DIGEST = "sha256:" + "b" * 64


def _deployment(target_path, *, identity="sha256:id", commit=_SOURCE_COMMIT,
                dirty_digest=None):
    """Explicit deployment double; it does not prove remote source admission."""
    return {"target_path": target_path, "identity": identity, "commit": commit,
            "dirty": bool(dirty_digest), "dirty_digest": dirty_digest,
            "content_digest": _CONTENT_DIGEST}


def _retained_ack_json(payload, *, identity='sha256:id', commit=_SOURCE_COMMIT,
                       dirty_digest=None, request_id=None):
    """Wire double only; SQLite receipt and real source admission have separate coverage."""
    if isinstance(payload, str):
        payload = json.loads(payload)
    return json.dumps({'ok': True, 'status': 'accepted', 'acceptance_contract': 'job.acceptance-receipt.v1',
        'request_id': request_id, 'request_digest': 'd' * 64,
        'source': {'identity': identity, 'commit': commit,
                   'dirty_digest': dirty_digest, 'dirty': bool(dirty_digest),
                   'content_digest': _CONTENT_DIGEST}, **payload})


class RemoteJobTransportTests(unittest.TestCase):
    def test_credential_like_source_in_argv_gets_project_file_guidance_before_side_effects(self):
        def unexpected(*_args, **_kwargs):
            self.fail("credential-like argv must be rejected before remote access")

        transport = RemoteJobTransport(
            deploy=unexpected,
            ssh_run=unexpected,
            remote_lookup=unexpected,
        )
        submission = JobSubmission(
            "test", "/project", "project:remote", "remote", "unit",
            ("python", "-c", "api_key=synthetic-fixture"), 60,
            SourceIdentity("caller"), remote_name="vps",
        )

        for kind, submit in (
            ("single", lambda: transport.submit(submission)),
            ("matrix", lambda: transport.submit_many([submission])),
        ):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(
                        RemoteJobTransportError, "project-relative file path") as caught:
                    submit()
                self.assertIn("commit and dirty digest", str(caught.exception))

    def test_deploy_only_submission_ignores_generation_authority(self):
        calls = []
        transport = RemoteJobTransport(
            deploy=lambda _remote, _root: _deployment("/srv/project"),
            ssh_run=lambda _remote, command, **_kwargs: SimpleNamespace(
                returncode=0,
                stdout=_retained_ack_json({
                    "ok": True, "status": "accepted", "job_id": "j_" + "a" * 32,
                    "kind": "test", "execution_policy": {
                        "profile": "exec", "deadline_seconds": 60,
                        "deadline_source": "explicit", "deadline_reminder": None,
                        "stall_seconds": 300, "cancel_grace_seconds": 20,
                        "cancel_on_stall": False, "cleanup_policy": "retain",
                        "provenance": {},
                    },
                }), stderr="",
            ),
            remote_lookup=lambda _name: {
                "provisioned": True,
                "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"],
            },
            sync_submit=lambda *_args: calls.append("sync"),
        )
        with patch.object(
                transport, "_prepare_workspace", return_value="/srv/project-unit"):
            result = transport.submit(JobSubmission(
                "test", "/project", "project:remote", "remote", "unit",
                ("python3", "canary/reopen.py", "--fixture",
                 "canary/fixtures/synthetic.json"),
                60, SourceIdentity("caller"), remote_name="vps",
            ))
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [])

    def test_inline_helper_source_rejection_gives_safe_file_path_guidance(self):
        transport = RemoteJobTransport(
            deploy=lambda *_args, **_kwargs: self.fail("unsafe argv must stop before deploy"),
            ssh_run=lambda *_args, **_kwargs: self.fail("unsafe argv must stop before SSH"),
            remote_lookup=lambda *_args: self.fail("unsafe argv must stop before lookup"),
        )
        submission = JobSubmission(
            "test", "/project", "project:remote", "remote", "unit",
            ("python3", "-c", "api_key='synthetic-fixture'"), 60,
            SourceIdentity("caller"), remote_name="vps",
        )
        with self.assertRaisesRegex(
                RemoteJobTransportError,
                "save it under the project directory and pass its project-relative file path"):
            transport.submit(submission)

    def test_synchronized_submission_fails_closed_without_runtime_authority(self):
        calls = []
        transport = RemoteJobTransport(
            deploy=lambda *_args, **_kwargs: calls.append("deploy"),
            ssh_run=lambda *_args, **_kwargs: calls.append("ssh"),
            remote_lookup=lambda _name: {
                "provisioned": True,
                "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"],
            },
        )
        submission = JobSubmission(
            "test", "/project", "project:remote", "remote", "unit",
            ("echo", "ok"), 60, SourceIdentity("caller"), remote_name="vps",
            sync_relationship_id="rel_fixture", sync_generation_id="gen_fixture",
            source_access="managed_read_only",
        )
        with self.assertRaisesRegex(
                RemoteJobTransportError, "synchronized job execution is unavailable"):
            transport.submit(submission)
        self.assertEqual(calls, [])

    def test_synchronized_submission_uses_generation_authority_without_deploy(self):
        calls = []

        def sync_submit(_remote, submission):
            calls.append((submission.sync_generation_id, submission.source_access))
            return {
                "ok": True, "status": "accepted", "job_id": "j_" + "a" * 32,
                "acceptance_contract": "job.acceptance-receipt.v1", "request_id": None, "request_digest": "d" * 64,
                "source": {"identity": "generation:gen_fixture", "commit": None, "dirty_digest": None, "dirty": False},
                "generation": {
                    "relationship_id": submission.sync_relationship_id,
                    "generation_id": submission.sync_generation_id,
                    "source_access": submission.source_access,
                },
                "projection": {
                    "read_only": True, "isolated": False,
                    "artifact_only_output": False,
                },
            }

        transport = RemoteJobTransport(
            deploy=lambda *_args, **_kwargs: self.fail("deploy-only source must not run"),
            ssh_run=lambda *_args, **_kwargs: self.fail("free-form SSH must not run"),
            remote_lookup=lambda _name: {
                "provisioned": True,
                "capabilities": [
                    "job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1", "job.sync-generation.v1",
                ],
            },
            sync_submit=sync_submit,
        )
        submission = JobSubmission(
            "test", "/project", "project:remote", "remote", "unit",
            ("echo", "ok"), 60, SourceIdentity("caller"), remote_name="vps",
            sync_relationship_id="rel_fixture", sync_generation_id="gen_fixture",
            source_access="managed_read_only",
        )
        accepted = transport.submit(submission)
        self.assertEqual(calls, [("gen_fixture", "managed_read_only")])
        self.assertEqual(accepted["generation"]["generation_id"], "gen_fixture")

    def test_synchronized_submission_rejects_missing_projection_proof(self):
        transport = RemoteJobTransport(
            deploy=lambda *_args, **_kwargs: self.fail("deploy must not run"),
            ssh_run=lambda *_args, **_kwargs: None,
            remote_lookup=lambda _name: {
                "provisioned": True,
                "capabilities": [
                    "job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1", "job.sync-generation.v1",
                ],
            },
            sync_submit=lambda _remote, submission: {
                "ok": True, "status": "accepted", "job_id": "j_" + "a" * 32,
                "generation": {
                    "relationship_id": submission.sync_relationship_id,
                    "generation_id": submission.sync_generation_id,
                    "source_access": submission.source_access,
                },
            },
        )
        submission = JobSubmission(
            "test", "/project", "project:remote", "remote", "unit",
            ("echo", "ok"), 60, SourceIdentity("caller"), remote_name="vps",
            sync_relationship_id="rel_fixture", sync_generation_id="gen_fixture",
        )
        with self.assertRaisesRegex(
                RemoteJobTransportError, "generation-pinned job acceptance is invalid"):
            transport.submit(submission)

    def test_synchronized_acceptance_omits_paths_arguments_and_private_values(self):
        private = "sync-job-private-fixture"
        transport = RemoteJobTransport(
            deploy=lambda *_args, **_kwargs: self.fail("deploy must not run"),
            ssh_run=lambda *_args, **_kwargs: None,
            remote_lookup=lambda _name: {
                "provisioned": True,
                "capabilities": [
                    "job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1", "job.sync-generation.v1",
                ],
            },
            sync_submit=lambda _remote, submission: {
                "ok": True, "status": "accepted", "job_id": "j_" + "a" * 32,
                "acceptance_contract": "job.acceptance-receipt.v1", "request_id": None, "request_digest": "d" * 64,
                "source": {"identity": "generation:gen_fixture", "commit": None, "dirty_digest": None, "dirty": False},
                "generation": {
                    "relationship_id": submission.sync_relationship_id,
                    "generation_id": submission.sync_generation_id,
                    "source_access": submission.source_access,
                },
                "projection": {
                    "read_only": True, "isolated": False,
                    "artifact_only_output": False,
                },
                "project_root": "/private/controller/source",
                "argv": ["tool", "--token", private],
                "diagnostic": private,
            },
        )
        result = transport.submit(JobSubmission(
            "test", "/project", "project:remote", "remote", "unit",
            ("echo", "ok"), 60, SourceIdentity("caller"), remote_name="vps",
            sync_relationship_id="rel_fixture", sync_generation_id="gen_fixture",
        ))
        serialized = json.dumps(result, sort_keys=True)
        self.assertNotIn(private, serialized)
        self.assertNotIn("project_root", result)
        self.assertNotIn("argv", result)
    def test_job_deadline_is_forwarded_to_deploy_push_when_supported(self):
        observed = {}

        def deploy(_remote, _root, *, push_timeout=None):
            observed["push_timeout"] = push_timeout
            return {"target_path": "/srv/p", "identity": "sha256:id"}

        transport = RemoteJobTransport(
            deploy=deploy,
            ssh_run=lambda *_args, **_kwargs: None,
            remote_lookup=lambda _name: {},
        )
        deployed = transport._deploy(
            {}, "/project", deployment_timeout=900,
        )
        self.assertEqual(deployed["target_path"], "/srv/p")
        self.assertEqual(observed["push_timeout"], 900)

    def test_short_job_deadline_keeps_minimum_push_budget(self):
        observed = {}

        def deploy(_remote, _root, *, push_timeout=None):
            observed["push_timeout"] = push_timeout
            return {"target_path": "/srv/p", "identity": "sha256:id"}

        transport = RemoteJobTransport(
            deploy=deploy,
            ssh_run=lambda *_args, **_kwargs: None,
            remote_lookup=lambda _name: {},
        )
        transport._deploy({}, "/project", deployment_timeout=60)
        self.assertEqual(observed["push_timeout"], 120)
    @staticmethod
    def _blocked_admission(remote_name="vps"):
        decision = evaluate_network_capacity({"status": "partial"}, remote_name=remote_name)
        # Exercise the evaluator's real exception source while ensuring the
        # transport boundary is tested against untrusted, noisy decision data.
        secret = "admission-fixture-private-value"
        decision["capacity"]["subnet"] = secret
        decision["evidence"]["ssh_output"] = secret
        decision["recovery"]["next_command"] = secret
        decision["target"]["path"] = secret
        return _remote.NetworkCapacityAdmissionError(decision), decision, secret

    def test_network_capacity_admission_blocks_submit_before_downstream_calls(self):
        admission, _decision, secret = self._blocked_admission()
        calls = []

        def deploy(*_args):
            calls.append("deploy")
            raise admission

        transport = RemoteJobTransport(
            deploy=deploy,
            ssh_run=lambda *_args, **_kwargs: calls.append("ssh"),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        submission = JobSubmission(
            "test", "/project", "project:remote", "remote", "unit",
            ("echo", "ok"), 60, SourceIdentity("caller"), remote_name="vps",
        )

        with self.assertRaises(RemoteJobAdmissionError) as raised:
            transport.submit(submission)

        error = raised.exception
        payload = error.to_payload()
        self.assertEqual(calls, ["deploy"])
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["code"], "docker_network_capacity_unavailable")
        self.assertFalse(payload["retryable"])
        self.assertEqual(payload["side_effects"], {
            "staging_started": False,
            "network_allocation_started": False,
        })
        self.assertEqual(payload["target"], {"kind": "remote", "remote": "vps"})
        self.assertNotIn("next_command", payload["recovery"])
        serialized = json.dumps(payload, sort_keys=True)
        self.assertNotIn(secret, str(error))
        self.assertNotIn(secret, repr(error))
        self.assertNotIn(secret, serialized)

    def test_network_capacity_admission_blocks_submit_many_before_matrix_calls(self):
        admission, _decision, secret = self._blocked_admission()
        calls = []

        def deploy(*_args):
            calls.append("deploy")
            raise admission

        transport = RemoteJobTransport(
            deploy=deploy,
            ssh_run=lambda *_args, **_kwargs: calls.append("ssh"),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        source = SourceIdentity("caller")
        submissions = [
            JobSubmission("test", "/project", "project:remote", "remote", label,
                          ("echo", label), 60, source, remote_name="vps",
                          workspace_mode="isolated")
            for label in ("one", "two")
        ]

        with self.assertRaises(RemoteJobAdmissionError) as raised:
            transport.submit_many(submissions)

        error = raised.exception
        payload = error.to_payload()
        self.assertEqual(calls, ["deploy"])
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["code"], "docker_network_capacity_unavailable")
        self.assertFalse(payload["retryable"])
        self.assertEqual(payload["side_effects"]["staging_started"], False)
        self.assertEqual(payload["side_effects"]["network_allocation_started"], False)
        self.assertNotIn("next_command", payload["recovery"])
        self.assertNotIn(secret, str(error))
        self.assertNotIn(secret, repr(error))
        self.assertNotIn(secret, json.dumps(payload, sort_keys=True))

    def test_unrelated_deploy_value_error_propagates_unchanged(self):
        marker = ValueError("deploy-private-value")

        def deploy(*_args):
            raise marker

        transport = RemoteJobTransport(
            deploy=deploy,
            ssh_run=lambda *_args, **_kwargs: self.fail("SSH must not run"),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        submission = JobSubmission(
            "test", "/project", "project:remote", "remote", "unit",
            ("echo", "ok"), 60, SourceIdentity("caller"), remote_name="vps",
        )
        with self.assertRaises(ValueError) as raised:
            transport.submit(submission)
        self.assertIs(raised.exception, marker)

    def test_deploy_timeout_is_typed_and_actionable(self):
        def deploy(*_args):
            raise subprocess.TimeoutExpired(
                cmd=["git", "push", "/private/deploy/path"], timeout=120,
            )

        transport = RemoteJobTransport(
            deploy=deploy,
            ssh_run=lambda *_args, **_kwargs: self.fail("SSH must not run"),
            remote_lookup=lambda _name: {
                "provisioned": True,
                "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"],
            },
        )
        submission = JobSubmission(
            "test", "/project", "project:remote", "remote", "unit",
            ("echo", "ok"), 60, SourceIdentity("caller"), remote_name="vps",
        )

        with self.assertRaisesRegex(RemoteJobTransportError, "timed out.*--local") as raised:
            transport.submit(submission)

        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)
        self.assertNotIn("/private/deploy/path", str(raised.exception))

    def test_unrelated_deploy_value_error_propagates_unchanged_for_submit_many(self):
        marker = ValueError("matrix-deploy-private-value")

        def deploy(*_args):
            raise marker

        transport = RemoteJobTransport(
            deploy=deploy,
            ssh_run=lambda *_args, **_kwargs: self.fail("SSH must not run"),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        source = SourceIdentity("caller")
        submissions = [
            JobSubmission("test", "/project", "project:remote", "remote", label,
                          ("echo", label), 60, source, remote_name="vps",
                          workspace_mode="isolated")
            for label in ("one", "two")
        ]
        with self.assertRaises(ValueError) as raised:
            transport.submit_many(submissions)
        self.assertIs(raised.exception, marker)

    def test_synchronized_submit_many_refuses_before_deployment(self):
        transport = RemoteJobTransport(
            deploy=lambda *_args, **_kwargs: self.fail("must not deploy"),
            ssh_run=lambda *_args, **_kwargs: self.fail("must not run"),
            remote_lookup=lambda _name: {
                "provisioned": True,
                "capabilities": [
                    "job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1",
                    "job.source-content.v1", "job.sync-generation.v1",
                ],
            },
        )
        synchronized = JobSubmission(
            "test", "/project", "project:remote", "remote", "unit",
            ("echo", "ok"), 60, SourceIdentity("caller"), remote_name="vps",
            sync_relationship_id="rel_fixture",
            sync_generation_id="gen_fixture",
        )
        with self.assertRaisesRegex(
                RemoteJobTransportError, "explicit batch source authority"):
            transport.submit_many([synchronized])

    def test_admission_payload_whitelists_codes_and_fails_closed_for_unknown_codes(self):
        exhausted = evaluate_network_capacity({
            "status": "complete",
            "pools": [{
                "pool_id": "pool-" + "a" * 16,
                "capacity_subnets": 1,
                "allocated_subnets": 1,
                "usable_subnets": 0,
            }],
            "totals": {"total_subnets": 1, "allocated_subnets": 1, "usable_subnets": 0},
            "ownership": {
                "sandbox_allocated_subnets": 1,
                "foreign_allocated_subnets": 0,
                "unattributed_allocated_subnets": 0,
            },
        }, remote_name="vps")
        conflict = evaluate_network_capacity({
            "status": "partial",
            "collisions": [{"pool_id": "pool-" + "b" * 16}],
        }, remote_name="vps")
        secret = "payload-fixture-private-value"

        def noisy(decision, code):
            return {
                **decision,
                "code": code,
                "capacity": {**decision["capacity"], "subnet": secret},
                "evidence": {**decision["evidence"], "ssh_output": secret},
                "recovery": {**decision["recovery"], "next_command": secret},
                "target": {**decision["target"], "path": secret},
            }

        expected_keys = {
            "ok", "status", "code", "error", "resource_class", "resource_kind",
            "owner_classes", "target", "capacity", "evidence", "recovery",
            "retryable", "side_effects",
        }
        for expected_code, decision in (
            ("docker_network_subnet_exhausted", exhausted),
            ("network_allocation_conflict", conflict),
        ):
            with self.subTest(code=expected_code):
                error = RemoteJobAdmissionError(noisy(decision, expected_code))
                payload = error.to_payload()
                self.assertEqual(payload["code"], expected_code)
                self.assertEqual(set(payload), expected_keys)
                self.assertEqual(set(payload["target"]), {"kind", "remote"})
                self.assertNotIn("subnet", payload["capacity"])
                self.assertNotIn("ssh_output", payload["evidence"])
                self.assertNotIn("next_command", payload["recovery"])
                self.assertNotIn("path", payload["target"])
                self.assertNotIn(secret, str(error))
                self.assertNotIn(secret, repr(error))
                self.assertNotIn(secret, json.dumps(payload, sort_keys=True))

        for malformed_code in (None, {"raw": secret}, "unknown-capacity-code"):
            with self.subTest(code=malformed_code):
                error = RemoteJobAdmissionError(noisy(exhausted, malformed_code))
                payload = error.to_payload()
                self.assertEqual(payload["code"], "docker_network_capacity_unavailable")
                self.assertNotIn(secret, json.dumps(payload, sort_keys=True))

    def test_missing_execution_capability_rejects_before_deployment(self):
        calls = []
        transport = RemoteJobTransport(
            deploy=lambda *_args: calls.append("deploy"),
            ssh_run=lambda *_args, **_kwargs: calls.append("ssh"),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["status"]},
        )
        submission = JobSubmission("test", "/p", "p", "remote", "w", ("npm", "test"), 60,
            SourceIdentity("ignored"), remote_name="r")
        # Fable [3]: a short recorded list costs one live job-capabilities read,
        # which fails here; either way nothing is deployed.
        with self.assertRaises(RemoteJobTransportError):
            transport.submit(submission)
        self.assertNotIn("deploy", calls)
        self.assertLessEqual(len(calls), 1)

    def test_stale_controller_acknowledgement_cannot_drop_resolved_policy(self):
        calls = []
        transport = RemoteJobTransport(
            deploy=lambda *_args: calls.append("deploy") or _deployment("/srv/p", identity="sha256:deployed"),
            ssh_run=lambda *_args, **_kwargs: calls.append("ssh") or SimpleNamespace(
                returncode=0, stdout=_retained_ack_json('{"ok":true,"status":"accepted","job_id":"abc","execution_policy":{"profile":"custom","deadline_seconds":61,"deadline_source":"profile:custom","deadline_reminder":"profile reminder","stall_seconds":12,"cancel_grace_seconds":13,"cancel_on_stall":false,"cleanup_policy":"ephemeral","provenance":{"execution_profile":"workspace","deadline":"profile:workspace","stall":"profile:workspace","cancel_grace":"profile:workspace","cancel_on_stall":"profile:workspace","cleanup":"profile:workspace"}}}\n', identity="sha256:deployed"), stderr=""),
            remote_lookup=lambda _name: {"provisioned": True,
                "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        submission = JobSubmission(
            "test", "/p", "p", "remote", "w", ("npm", "test"), 60,
            SourceIdentity("caller"), remote_name="r", execution_profile="custom",
            deadline_source="profile:custom", deadline_reminder="profile reminder",
            stall_seconds=12, cancel_grace_seconds=13, cancel_on_stall=False,
            cleanup_policy="ephemeral", execution_policy_provenance={
                "execution_profile": "workspace", "deadline": "profile:workspace",
                "stall": "profile:workspace", "cancel_grace": "profile:workspace",
                "cancel_on_stall": "profile:workspace", "cleanup": "profile:workspace",
            },
        )

        with self.assertRaisesRegex(RemoteJobTransportError, "exact execution policy"):
            transport.submit(submission)
        self.assertEqual(calls, ["deploy", "ssh", "ssh"])

    def test_deployment_precedes_bounded_json_acceptance(self):
        calls = []
        transport = RemoteJobTransport(
            deploy=lambda remote, root: calls.append(("deploy", root)) or _deployment("/srv/p", dirty_digest="d"),
            ssh_run=lambda remote, command, timeout: calls.append(("ssh", command, timeout)) or SimpleNamespace(returncode=0, stdout=_retained_ack_json('{"ok":true,"status":"accepted","job_id":"abc","execution_policy":{"profile":"exec","deadline_seconds":60,"deadline_source":"explicit","deadline_reminder":null,"stall_seconds":300,"cancel_grace_seconds":20,"cancel_on_stall":false,"cleanup_policy":"retain","provenance":{}}}\n', dirty_digest="d", request_id="retry")),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        result = transport.submit(JobSubmission("test", "/p", "p", "remote", "w", ("npm", "test"), 60,
            SourceIdentity("ignored"), remote_name="r", request_id="retry"))
        self.assertEqual(calls[0], ("deploy", "/p"))
        self.assertIn("workspace-", calls[1][1])
        self.assertIn("job-start", calls[2][1])
        self.assertIn("--request-id retry", calls[2][1])
        self.assertIn("workspace-", calls[2][1])
        self.assertEqual(result["source"]["identity"], "sha256:id")
        self.assertEqual(result["target"], {"kind": "remote", "remote": "r", "workspace": "w"})

    def test_343d1a5a_silent_job_start_acceptance_is_rejected(self):
        transport = RemoteJobTransport(
            deploy=lambda *_: _deployment("/srv/p", identity="sha256:deployed"),
            ssh_run=lambda _remote, command, timeout: SimpleNamespace(
                returncode=0, stdout='{"ok":true}\n'),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        submission = JobSubmission("test", "/p", "p", "remote", "w", ("echo", "ok"), 60,
            SourceIdentity("caller"), remote_name="r")
        with self.assertRaisesRegex(RemoteJobTransportError, "acceptance|job id|status"):
            transport.submit(submission)

    def test_3da039b4_empty_job_id_is_rejected_even_when_marked_accepted(self):
        transport = RemoteJobTransport(
            deploy=lambda *_: _deployment("/srv/p", identity="sha256:deployed"),
            ssh_run=lambda _remote, command, timeout: SimpleNamespace(
                returncode=0, stdout='{"ok":true,"status":"accepted","job_id":""}\n'),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        submission = JobSubmission("test", "/p", "p", "remote", "w", ("echo", "ok"), 60,
            SourceIdentity("caller"), remote_name="r")
        with self.assertRaisesRegex(RemoteJobTransportError, "job id"):
            transport.submit(submission)

    def test_b027d2ab_checkout_identity_and_resolved_cwd_reach_detached_submission(self):
        commands = []

        def run(_remote, command, timeout):
            commands.append(command)
            if "job-start" in command:
                return SimpleNamespace(
                    returncode=0,
                    stdout=_retained_ack_json('{"ok":true,"status":"accepted","job_id":"abc","execution_policy":{"profile":"ci","deadline_seconds":60,"deadline_source":"explicit","deadline_reminder":null,"stall_seconds":45,"cancel_grace_seconds":20,"cancel_on_stall":true,"cleanup_policy":"retain","provenance":{}}}\n', identity="sha256:deployed", commit=_SOURCE_COMMIT, dirty_digest="deployed-dirty", request_id="fixture-request"),
                )
            return SimpleNamespace(returncode=0, stdout="")

        transport = RemoteJobTransport(
            deploy=lambda *_: {
                "target_path": "/srv/proof-checkout",
                "identity": "sha256:deployed",
                "commit": _SOURCE_COMMIT,
                "dirty": True,
                "dirty_digest": "deployed-dirty",
                "content_digest": _CONTENT_DIGEST,
            },
            ssh_run=run,
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        submission = JobSubmission(
            "test", "/caller-checkout", "project:canonical", "remote", "proof",
            ("python", "-m", "tests"), 60,
            SourceIdentity("caller", "caller-commit", "caller-dirty"),
            remote_name="r", cwd_relative="tests/fixtures", execution_profile="ci",
            stall_seconds=45, cancel_on_stall=True, request_id="fixture-request",
        )
        result = transport.submit(submission)
        prepare = commands[0]
        command = commands[-1]
        self.assertIn(f"--source-content-digest {_CONTENT_DIGEST}", prepare)
        self.assertIn("--source-identity sha256:deployed", prepare)
        self.assertIn(f"--source-commit {_SOURCE_COMMIT}", prepare)
        self.assertIn("--request-id fixture-request", prepare)
        self.assertIn("--project-identity project:canonical", prepare)
        self.assertIn("--project-dir /srv/proof-checkout-workspace-", command)
        self.assertIn("--project-identity project:canonical", command)
        self.assertIn("--cwd-relative tests/fixtures", command)
        self.assertIn("--source-identity sha256:deployed", command)
        self.assertIn(f"--source-content-digest {_CONTENT_DIGEST}", command)
        self.assertIn(f"--source-commit {_SOURCE_COMMIT}", command)
        self.assertIn("--source-dirty-digest deployed-dirty", command)
        self.assertIn("--profile ci", command)
        self.assertIn("--execution-policy-json", command)
        encoded = command.split("--execution-policy-json ", 1)[1].split(" ", 1)[0]
        policy = json.loads(__import__("base64").b64decode(encoded))
        self.assertEqual(policy["stall_seconds"], 45)
        self.assertTrue(policy["cancel_on_stall"])
        self.assertNotIn("caller-commit", command)
        self.assertEqual(result["source"]["identity"], "sha256:deployed")

    def test_status_list_cancel_and_metrics_use_bounded_json_control(self):
        commands = []
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda remote, command, timeout: commands.append((command, timeout)) or SimpleNamespace(
                returncode=0, stdout='{"ok":true,"jobs":[],"job_id":"abc","samples":[{"timestamp":1}]}\n'),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        self.assertEqual(transport.status("r", "abc")["ok"], True)
        self.assertEqual(transport.status("r", "abc", timeout=3)["ok"], True)
        self.assertEqual(transport.list("r")["jobs"], [])
        transport.cancel("r", "abc", force=True)
        transport.metrics("r", "abc")
        self.assertTrue(all("--json" in command for command, _ in commands))
        self.assertEqual(commands[1][1], 3)
        self.assertIn("job-cancel abc --force", commands[3][0])

    def test_bare_job_snapshot_from_cancel_is_success_but_ok_false_is_not(self):
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        outputs = iter([
            '{"job_id":"' + "a" * 32 + '","lifecycle":"cancelled"}\n',
            '{"ok":false,"job_id":"' + "a" * 32 + '"}\n',
            '{"lifecycle":"cancelled"}\n',
        ])
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda remote, command, timeout: SimpleNamespace(
                returncode=0, stdout=next(outputs), stderr=""),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec"]},
        )
        self.assertEqual(transport.cancel("r", "a" * 32)["lifecycle"], "cancelled")
        with self.assertRaises(RemoteJobTransportError):
            transport.cancel("r", "a" * 32)
        with self.assertRaises(RemoteJobTransportError):
            transport.cancel("r", "a" * 32)

    def test_remote_list_filters_by_canonical_project_identity_without_forwarding_local_path(self):
        commands = []
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda remote, command, timeout: commands.append(command) or SimpleNamespace(
                returncode=0, stdout='{"ok":true,"jobs":[]}\n'),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
            remote_sb_path=lambda remote: "/srv/sandbox/sb-src/sb",
        )
        identity = "a" * 64

        transport.list("r", project_identity=identity, workspace="unit")

        self.assertEqual(commands, [
            f"/srv/sandbox/sb-src/sb job-list --limit 50 --project-identity {identity} "
            "--workspace unit --json",
        ])
        self.assertNotIn("--project-dir", commands[0])

    def test_remote_active_only_is_forwarded_to_controller_boundary(self):
        commands = []
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda _remote, command, timeout: commands.append(command) or SimpleNamespace(
                returncode=0, stdout='{"ok":true,"jobs":[]}'
            ),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
            remote_sb_path=lambda _remote: "/srv/sandbox/sb-src/sb",
        )

        transport.list("r", active_only=True, limit=1)

        self.assertEqual(commands, [
            "/srv/sandbox/sb-src/sb job-list --limit 1 --active-only --json",
        ])

    def test_control_uses_the_staged_remote_cli_not_path_lookup(self):
        commands = []
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda remote, command, timeout: commands.append(command) or SimpleNamespace(
                returncode=0, stdout='{"ok":true,"jobs":[]}\n'),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
            remote_sb_path=lambda remote: "/srv/sandbox/sb-src/sb",
        )
        transport.list("r")
        self.assertTrue(commands[0].startswith("/srv/sandbox/sb-src/sb job-list"))

    def test_79d775b4_job_list_uses_canonical_identity_not_local_parser_flags(self):
        commands = []
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda _remote, command, timeout: commands.append(command) or SimpleNamespace(
                returncode=0, stdout='{"ok":true,"jobs":[]}\n'),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        transport.list("r", project_dir="/tmp/project", workspace="proof")
        expected = hashlib.sha256(
            str(Path("/tmp/project").expanduser().resolve()).encode()).hexdigest()
        self.assertIn(f"--project-identity {expected}", commands[0])
        self.assertNotIn(" --local ", commands[0])

    def test_6bc4c6d5_job_list_rejects_a_nested_data_envelope(self):
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda _remote, _command, **_kwargs: SimpleNamespace(
                returncode=0, stdout='{"ok":true,"data":{"jobs":[]}}\n'),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        with self.assertRaisesRegex(RemoteJobTransportError, "top-level jobs"):
            transport.list("r")

    def test_reconcile_uses_bounded_remote_control(self):
        commands = []
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda remote, command, timeout: commands.append((command, timeout)) or SimpleNamespace(
                returncode=0, stdout='{"ok":true,"interrupted":[]}\n'),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
            remote_sb_path=lambda remote: "/srv/sandbox/sb-src/sb",
        )
        result = transport.control("r", ["job-reconcile", "--limit", "200"])
        self.assertTrue(result["ok"])
        self.assertEqual(commands, [("/srv/sandbox/sb-src/sb job-reconcile --limit 200 --json", 25)])

    def test_all_remote_control_operations_use_the_staged_cli_path(self):
        commands = []
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda remote, command, timeout: commands.append(command) or SimpleNamespace(
                returncode=0, stdout='{"ok":true,"job_id":"abc","samples":[{"timestamp":1}]}\n'),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
            remote_sb_path=lambda remote: "/srv/sandbox/sb-src/sb",
        )
        transport.cancel("r", "abc", force=True)
        transport.metrics("r", "abc")
        transport.artifacts("r", "abc")
        transport.artifact_get("r", "abc", "artifact")
        transport.retry("r", "abc", request_id="retry")
        transport.cleanup("r", "abc")
        self.assertEqual(len(commands), 6)
        self.assertTrue(all(command.startswith("/srv/sandbox/sb-src/sb job-")
                            for command in commands))
        self.assertIn("job-retry abc --request-id retry --json", commands[4])

    def test_workspace_copy_path_is_slug_safe_for_remote_project_resolution(self):
        commands = []
        transport = RemoteJobTransport(
            deploy=lambda remote, root: _deployment("/srv/sandbox/project"),
            ssh_run=lambda remote, command, timeout: commands.append(command) or SimpleNamespace(
                returncode=0, stdout=_retained_ack_json('{"ok":true,"status":"accepted","job_id":"abc","execution_policy":{"profile":"exec","deadline_seconds":60,"deadline_source":"explicit","deadline_reminder":null,"stall_seconds":300,"cancel_grace_seconds":20,"cancel_on_stall":false,"cleanup_policy":"retain","provenance":{}}}\n')),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        transport.submit(JobSubmission("test", "/p", "p", "remote", "workspace", ("npm", "test"), 60,
            SourceIdentity("ignored"), remote_name="r"))
        self.assertIn("project-workspace-", commands[0])
        self.assertNotIn("project.workspace-", commands[0])

    def test_workspace_prepare_delegates_to_shared_bounded_materializer(self):
        commands = []
        transport = RemoteJobTransport(
            deploy=lambda remote, root: _deployment("/srv/project"),
            ssh_run=lambda remote, command, timeout: commands.append(command) or SimpleNamespace(
                returncode=0, stdout=_retained_ack_json('{"ok":true,"status":"accepted","job_id":"abc","execution_policy":{"profile":"exec","deadline_seconds":60,"deadline_source":"explicit","deadline_reminder":null,"stall_seconds":300,"cancel_grace_seconds":20,"cancel_on_stall":false,"cleanup_policy":"retain","provenance":{}}}\n')),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        transport.submit(JobSubmission("test", "/p", "p", "remote", "workspace", ("npm", "test"), 60,
            SourceIdentity("ignored"), remote_name="r"))
        prepare = commands[0]
        self.assertIn("python3 -m sandbox.workspaces.checkout materialize", prepare)
        self.assertIn("/srv/project-workspace-", prepare)
        self.assertNotIn("rm -rf /srv/project-workspace-", prepare)
        self.assertNotIn("docker run", prepare)

    def test_workspace_prepare_has_no_pre_materialization_cleanup(self):
        commands = []
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda remote, command, timeout: commands.append(command) or SimpleNamespace(
                returncode=0, stdout=""),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        transport._prepare_workspace({}, "/srv/project", "workspace")
        prepare = commands[0]
        self.assertIn("sandbox.workspaces.checkout", prepare)
        self.assertNotIn("find ", prepare)
        self.assertNotIn("rm -rf", prepare)

    def test_workspace_prepare_retains_bounded_remote_error_detail(self):
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda *_args, **_kwargs: SimpleNamespace(
                returncode=1, stdout="copy failed\n", stderr="permission denied\n"),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        with self.assertRaisesRegex(Exception, "(?s)permission denied.*copy failed"):
            transport._prepare_workspace({}, "/srv/project", "workspace")

    def test_workspace_prepare_reports_materializer_stage_cause_and_entry(self):
        document = {"ok": False, "code": "workspace_materialization_failed",
                    "error": "workspace materialization failed during publish",
                    "detail": {"stage": "publish", "errno": "EACCES",
                               "reason": "Permission denied", "entry": ".pnpm-store",
                               "owner_uid": 0, "process_uid": 1000,
                               "next_step": "remove it as root, then retry."}}
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda *_args, **_kwargs: SimpleNamespace(
                returncode=1, stdout=json.dumps(document) + "\n", stderr=""),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        with self.assertRaises(RemoteJobTransportError) as caught:
            transport._prepare_workspace({}, "/srv/project", "workspace")
        payload = caught.exception.to_payload(remote="r", operation="exec")
        self.assertFalse(payload["retryable"])
        self.assertIn("during publish", payload["error"])
        self.assertIn("EACCES", payload["error"])
        self.assertIn("'.pnpm-store', owner uid 0", payload["error"])
        self.assertIn("next: remove it as root", payload["error"])
        self.assertEqual(payload["detail"]["stage"], "publish")
        self.assertEqual(payload["detail"]["owner_uid"], 0)

    def test_remote_runtime_exec_ensures_and_executes_in_the_deployed_instance(self):
        calls = []
        transport = RemoteJobTransport(
            deploy=lambda remote, root: _deployment("/srv/project"),
            ssh_run=lambda remote, command, timeout: calls.append(command) or SimpleNamespace(
                returncode=0, stdout=_retained_ack_json('{"ok":true,"status":"accepted","job_id":"abc","execution_policy":{"profile":"exec","deadline_seconds":60,"deadline_source":"explicit","deadline_reminder":null,"stall_seconds":300,"cancel_grace_seconds":20,"cancel_on_stall":false,"cleanup_policy":"retain","provenance":{}}}\n')),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
            remote_sb_path=lambda remote: "/srv/sandbox/sb-src/sb",
        )
        transport.submit(JobSubmission("runtime-exec", "/p", "p", "remote", "workspace", ("npm", "test"), 60,
            SourceIdentity("ignored"), remote_name="r"))
        controller = calls[-1]
        self.assertIn("env -u SANDBOX_INSTANCE -u SANDBOX_LABEL /srv/sandbox/sb-src/sb ensure "
                      "--local --json --project-dir ", controller)
        # The inner exec names the workspace's default instance by root and
        # label, the pair the remote admission locks, never an ambient selector.
        self.assertIn("env -u SANDBOX_INSTANCE -u SANDBOX_LABEL /srv/sandbox/sb-src/sb exec "
                      "--local --in-instance --project-dir ", controller)
        self.assertIn(" --label default --timeout 60 -- npm test", controller)

    def test_remote_runtime_exec_uses_the_selected_config_file_on_both_steps(self):
        calls = []
        transport = RemoteJobTransport(
            deploy=lambda remote, root: _deployment("/srv/project"),
            ssh_run=lambda remote, command, timeout: calls.append(command) or SimpleNamespace(
                returncode=0, stdout=_retained_ack_json('{"ok":true,"status":"accepted","job_id":"abc","execution_policy":{"profile":"exec","deadline_seconds":60,"deadline_source":"explicit","deadline_reminder":null,"stall_seconds":300,"cancel_grace_seconds":20,"cancel_on_stall":false,"cleanup_policy":"retain","provenance":{}}}\n')),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
            remote_sb_path=lambda remote: "/srv/sandbox/sb-src/sb",
        )
        transport.submit(JobSubmission("runtime-exec", "/p", "p", "remote", "workspace", ("npm", "test"), 60,
            SourceIdentity("ignored"), remote_name="r", config_file="e2e/sandbox.config.json"))
        ensure, execute = calls[-1].split(" && ")[-2:]
        self.assertIn(" ensure --local --json --project-dir ", ensure)
        self.assertIn(" --config-file e2e/sandbox.config.json", ensure)
        # A variable, so a remote that does not know it still runs the command.
        self.assertIn("-u SANDBOX_LABEL SANDBOX_EXEC_CONFIG_FILE=e2e/sandbox.config.json "
                      "/srv/sandbox/sb-src/sb exec ", execute)
        self.assertNotIn("--config-file", execute)

    def test_remote_job_commands_repair_workspace_ownership_and_keep_exit_status(self):
        for kind, argv in (("runtime-exec", ("npm", "test")),
                           ("test", ("sb", "test", "--local", "integration"))):
            with self.subTest(kind=kind):
                calls = []
                transport = RemoteJobTransport(
                    deploy=lambda remote, root: _deployment("/srv/project"),
                    ssh_run=lambda remote, command, timeout: calls.append(command) or SimpleNamespace(
                        returncode=0, stdout=_retained_ack_json('{"ok":true,"status":"accepted","job_id":"abc","execution_policy":{"profile":"exec","deadline_seconds":60,"deadline_source":"explicit","deadline_reminder":null,"stall_seconds":300,"cancel_grace_seconds":20,"cancel_on_stall":false,"cleanup_policy":"retain","provenance":{}}}\n')),
                    remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
                    remote_sb_path=lambda remote: "/srv/sandbox/sb-src/sb",
                )
                transport.submit(JobSubmission(kind, "/p", "p", "remote", "workspace", argv, 60,
                    SourceIdentity("ignored"), remote_name="r"))
                self.assertIn("sb exec --local --repair-workspace-ownership --project-dir "
                              "/srv/project-workspace-", calls[-1])
                self.assertIn("|| true", calls[-1])
                self.assertIn("exit $sandbox_rc", calls[-1])

    def test_ownership_repair_wrapper_preserves_status_even_when_repair_fails(self):
        import subprocess
        from sandbox.transports.remote_jobs import with_ownership_repair
        for status in (0, 7):
            for repair in ("true", "false"):
                with self.subTest(status=status, repair=repair):
                    command = with_ownership_repair(f"exit {status}" if status else "true",
                                                    repair, "/ws")
                    command = command.replace("timeout -k 5 330 ", "")
                    result = subprocess.run(["sh", "-c", command], capture_output=True,
                                            timeout=10)
                    self.assertEqual(result.returncode, status)

    def test_workspace_prepare_self_heals_root_owned_entries_once(self):
        refusal = json.dumps({"ok": False, "code": "workspace_materialization_failed",
                              "detail": {"stage": "publish", "errno": "EACCES",
                                         "entry": "node_modules", "owner_uid": 0,
                                         "process_uid": 1000}}) + "\n"
        for retry_ok in (True, False):
            with self.subTest(retry_ok=retry_ok):
                commands = []

                def run(remote, command, timeout):
                    commands.append(command)
                    if "repair-workspace-ownership" in command:
                        return SimpleNamespace(returncode=0, stdout="", stderr="")
                    if len(commands) > 1 and retry_ok:
                        return SimpleNamespace(returncode=0, stdout="{}", stderr="")
                    return SimpleNamespace(returncode=1, stdout=refusal, stderr="")

                transport = RemoteJobTransport(
                    deploy=lambda *_: {}, ssh_run=run,
                    remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
                    remote_sb_path=lambda remote: "/srv/sandbox/sb-src/sb",
                )
                if retry_ok:
                    transport._prepare_workspace({}, "/srv/project", "workspace")
                else:
                    with self.assertRaises(RemoteJobTransportError) as caught:
                        transport._prepare_workspace({}, "/srv/project", "workspace")
                    payload = caught.exception.to_payload(remote="r", operation="exec")
                    self.assertIn("ownership repair was attempted", payload["error"])
                self.assertEqual(len(commands), 3)
                self.assertIn("--repair-workspace-ownership --project-dir /srv/project-workspace-",
                              commands[1])

    def test_workspace_prepare_does_not_repair_other_refusals(self):
        commands = []
        refusal = json.dumps({"ok": False, "code": "workspace_materialization_failed",
                              "detail": {"errno": "ENOSPC", "process_uid": 1000}})
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda remote, command, timeout: commands.append(command) or SimpleNamespace(
                returncode=1, stdout=refusal, stderr=""),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        with self.assertRaises(RemoteJobTransportError):
            transport._prepare_workspace({}, "/srv/project", "workspace")
        self.assertEqual(len(commands), 1)

    def test_remote_nested_cli_uses_the_staged_path(self):
        calls = []
        transport = RemoteJobTransport(
            deploy=lambda remote, root: _deployment("/srv/project"),
            ssh_run=lambda remote, command, timeout: calls.append(command) or SimpleNamespace(
                returncode=0, stdout=_retained_ack_json('{"ok":true,"status":"accepted","job_id":"abc","execution_policy":{"profile":"exec","deadline_seconds":60,"deadline_source":"explicit","deadline_reminder":null,"stall_seconds":300,"cancel_grace_seconds":20,"cancel_on_stall":false,"cleanup_policy":"retain","provenance":{}}}\n')),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
            remote_sb_path=lambda remote: "/srv/sandbox/sb-src/sb",
        )
        transport.submit(JobSubmission("test", "/p", "p", "remote", "workspace",
            ("sb", "test", "--local", "--project-dir", ".", "integration"), 60,
            SourceIdentity("ignored"), remote_name="r"))
        self.assertIn("/srv/sandbox/sb-src/sb ensure --local --json", calls[-1])
        self.assertIn("/srv/sandbox/sb-src/sb test --local --project-dir . integration", calls[-1])

    def test_status_reports_unreachable_without_inventing_terminal_success(self):
        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout=""),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        result = transport.status("r", "a" * 32)
        self.assertFalse(result["ok"])
        self.assertEqual(result["health"], "unreachable")
        self.assertEqual(result["lifecycle"], "unknown")
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["code"], "remote_job_transport_error")
        self.assertEqual(result["operation"], "job-status")
        self.assertEqual(result["acceptance"], None)

    def test_output_controls_and_matrix_deploy_once(self):
        calls = []
        policy = {"profile": "custom", "deadline_seconds": 60,
                  "deadline_source": "profile:custom", "deadline_reminder": "profile reminder",
                  "stall_seconds": 12, "cancel_grace_seconds": 13,
                  "cancel_on_stall": False, "cleanup_policy": "ephemeral",
                  "provenance": {"execution_profile": "workspace", "deadline": "profile:workspace",
                                 "stall": "profile:workspace", "cancel_grace": "profile:workspace",
                                 "cancel_on_stall": "profile:workspace", "cleanup": "profile:workspace"}}
        transport = RemoteJobTransport(
            deploy=lambda remote, root: calls.append(("deploy", root)) or _deployment("/srv/p"),
            ssh_run=lambda remote, command, timeout: calls.append(("ssh", command)) or SimpleNamespace(
                returncode=0, stdout=_retained_ack_json({"ok": True, "status": "accepted", "kind": "matrix", "parent_job_id": "parent",
                    "children": [json.loads(_retained_ack_json({"job_id": "a", "status": "accepted", "workspace": "a", "execution_policy": policy})),
                                 json.loads(_retained_ack_json({"job_id": "b", "status": "accepted", "workspace": "b", "execution_policy": policy}))]})),
            remote_lookup=lambda name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        source = SourceIdentity("ignored")
        children = [JobSubmission("test", "/p", "p", "remote", label, ("npm", "test"), 60, source,
            remote_name="r", workspace_mode="isolated", execution_profile="custom",
            deadline_source="profile:custom", deadline_reminder="profile reminder", stall_seconds=12,
            cancel_grace_seconds=13, cancel_on_stall=False, cleanup_policy="ephemeral",
            execution_policy_provenance=policy["provenance"]) for label in ("a", "b")]
        result = transport.submit_many(children)
        self.assertEqual(result["parent_job_id"], "parent")
        self.assertEqual(len(result["children"]), 2)
        self.assertEqual([item[0] for item in calls].count("deploy"), 1)
        workspace_commands = [item[1] for item in calls if item[0] == "ssh" and "workspace-" in item[1]]
        self.assertEqual(len(workspace_commands), 2)
        self.assertNotEqual(workspace_commands[0].split("workspace-")[1].split()[0],
                            workspace_commands[1].split("workspace-")[1].split()[0])
        matrix_command = next(item[1] for item in calls if item[0] == "ssh" and "job-matrix" in item[1])
        encoded = matrix_command.split("--spec-json ", 1)[1].split(" ", 1)[0]
        self.assertEqual(json.loads(base64.b64decode(encoded))[0]["execution_policy"], {
            "execution_profile": "custom", "deadline_seconds": 60,
            "deadline_source": "profile:custom", "deadline_reminder": "profile reminder",
            "stall_seconds": 12, "cancel_grace_seconds": 13, "cancel_on_stall": False,
            "cleanup_policy": "ephemeral", "provenance": policy["provenance"],
        })
        calls.clear()
        page = {"ok": True, "job_id": "abc", "stream": "stderr", "data": ""}

        def output_reply(remote, command, timeout):
            calls.append(("ssh", command))
            return subprocess.CompletedProcess([], 0, json.dumps(page), "")

        with patch.object(transport, "ssh_run", side_effect=output_reply):
            transport.read_output("r", "abc", stream="stderr", cursor="cursor", tail_bytes=10,
                                  offset=None, lines=None, since=None, max_bytes=12, wait_seconds=2, encoding="base64")
        command = calls[-1][1]
        self.assertIn("--stream stderr", command)
        self.assertIn("--tail-bytes 10", command)
        self.assertIn("--wait-seconds 2", command)
        self.assertIn("--encoding base64", command)

    def test_output_refuses_pages_for_a_different_job_or_stream(self):
        job_id = "b" * 32
        expected = {"ok": True, "job_id": job_id, "stream": "stdout", "data": ""}
        with patch.object(RemoteJobTransport, "_read") as read:
            transport = RemoteJobTransport(deploy=None, ssh_run=None,
                                           remote_lookup=lambda _: {"provisioned": True})
            read.return_value = subprocess.CompletedProcess([], 0, json.dumps(expected), "")
            self.assertEqual(transport.read_output("r", job_id, stream="stdout"), expected)
            for wrong in ({"job_id": "a" * 32}, {"stream": "stderr"}, {"job_id": None}):
                with self.subTest(wrong=wrong):
                    stale = {**expected, "data": "RUNMARK-prior", **wrong}
                    read.return_value = subprocess.CompletedProcess([], 0, json.dumps(stale), "")
                    with self.assertRaisesRegex(RemoteJobTransportError, "does not match") as caught:
                        transport.read_output("r", job_id, stream="stdout")
                    self.assertNotIn(stale["data"], str(caught.exception))

    def test_output_wait_rejects_invalid_value_before_remote_lookup(self):
        calls = []
        transport = RemoteJobTransport(
            deploy=lambda *_args: self.fail("deploy must not run"),
            ssh_run=lambda *_args, **_kwargs: self.fail("SSH must not run"),
            remote_lookup=lambda _name: calls.append("lookup") or {"provisioned": True},
        )
        for value in (True, "1", 1.5, -1, 21):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "output wait must be between 0 and 20 seconds"):
                    transport.read_output("r", "a" * 32, wait_seconds=value)
        self.assertEqual(calls, [])

    def test_output_page_rejects_oversized_value_before_remote_lookup(self):
        calls = []
        transport = RemoteJobTransport(
            deploy=lambda *_args: self.fail("deploy must not run"),
            ssh_run=lambda *_args, **_kwargs: self.fail("SSH must not run"),
            remote_lookup=lambda _name: calls.append("lookup") or {"provisioned": True},
        )
        with self.assertRaisesRegex(ValueError, "output page bytes must be between 1 and 262144"):
            transport.read_output("r", "a" * 32, max_bytes=262145)
        self.assertEqual(calls, [])

    def test_matrix_rejection_reports_structured_remote_reason(self):
        transport = RemoteJobTransport(
            deploy=lambda _remote, _root: _deployment("/srv/p"),
            ssh_run=lambda *_args, **_kwargs: SimpleNamespace(
                returncode=2, stdout='{"ok":false,"error":{"message":"matrix plan rejected"}}\n'),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        source = SourceIdentity("ignored")
        child = JobSubmission("test", "/p", "p", "remote", "a", ("npm", "test"), 60, source,
                              remote_name="r", workspace_mode="isolated")
        with self.assertRaisesRegex(RemoteJobTransportError, "matrix plan rejected"):
            transport.submit_many([child])

    def test_matrix_rejection_reports_bounded_stderr_when_json_is_absent(self):
        transport = RemoteJobTransport(
            deploy=lambda _remote, _root: _deployment("/srv/p"),
            ssh_run=lambda *_args, **_kwargs: SimpleNamespace(returncode=2, stdout="", stderr="matrix parser failed"),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        source = SourceIdentity("ignored")
        child = JobSubmission("test", "/p", "p", "remote", "a", ("npm", "test"), 60, source,
                              remote_name="r", workspace_mode="isolated")
        with self.assertRaisesRegex(RemoteJobTransportError, "matrix parser failed"):
            transport.submit_many([child])

    def test_matrix_rejection_redacts_controller_credentials(self):
        transport = RemoteJobTransport(
            deploy=lambda _remote, _root: _deployment("/srv/p"),
            ssh_run=lambda *_args, **_kwargs: SimpleNamespace(
                returncode=2, stdout="", stderr="Bearer controller-token token=second-secret"),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        source = SourceIdentity("ignored")
        child = JobSubmission("test", "/p", "p", "remote", "a", ("npm", "test"), 60, source,
                              remote_name="r", workspace_mode="isolated")
        with self.assertRaises(RemoteJobTransportError) as raised:
            transport.submit_many([child])
        self.assertIn("[REDACTED]", str(raised.exception))
        self.assertNotIn("controller-token", str(raised.exception))
        self.assertNotIn("second-secret", str(raised.exception))

    def test_runner_exception_is_replaced_without_raw_cause_or_context(self):
        fixture = "runner-private-value"

        def fail(*_args, **_kwargs):
            raise RuntimeError(fixture)

        transport = RemoteJobTransport(
            deploy=lambda *_: {},
            ssh_run=fail,
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]},
        )
        with self.assertRaises(RemoteJobTransportError) as raised:
            transport.control("r", ["job-status", "a" * 32])
        public = raised.exception
        self.assertEqual(str(public), "remote job transport runner failed")
        self.assertIsNone(public.__cause__)
        self.assertIsNone(public.__context__)
        self.assertFalse(fixture in repr(public))

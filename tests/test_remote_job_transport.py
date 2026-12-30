import base64
import contextlib
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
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
                payload = caught.exception.to_payload(remote="vps", operation="exec")
                self.assertEqual(
                    [payload[key] for key in ("code", "retryable", "status", "acceptance")],
                    ["credential_like_argv", False, "refused", "not_accepted"])

    def _submit_without_source(self, argv, *, respond=None, floor=None, **fields):
        """The one command sent for a ``--no-source`` job, and its receipt."""
        from sandbox.application.server_cli import no_source_job_dir
        folder = "/srv/sandbox/" + no_source_job_dir("project:remote")
        identity = "sha256:" + hashlib.sha256(folder.encode()).hexdigest()
        sent = []

        def ssh_run(_remote, command, **_kwargs):
            sent.append(command)
            return respond(command) if respond is not None else SimpleNamespace(
                returncode=0, stderr="", stdout=json.dumps({
                    "ok": True, "status": "accepted", "job_id": "a" * 32, "kind": "exec",
                    "acceptance_contract": "job.acceptance-receipt.v1", "request_id": "request-1",
                    "request_digest": "d" * 64,
                    "source": {"identity": identity, "commit": None, "dirty_digest": None,
                               "dirty": False},
                    "execution_policy": {
                        "profile": "exec", "deadline_seconds": 60, "deadline_source": "explicit",
                        "deadline_reminder": None, "stall_seconds": 300, "cancel_grace_seconds": 20,
                        "cancel_on_stall": False, "cleanup_policy": "retain", "provenance": {}}}))
        transport = RemoteJobTransport(
            deploy=lambda *_a, **_k: self.fail("a job without a source must upload nothing"),
            ssh_run=ssh_run, remote_sb_path=lambda _remote: "/srv/sandbox/tool/sb",
            readiness=lambda *_args: sent.append("readiness") or {},
            remote_lookup=lambda _name: {"provisioned": True, "storage_floor_gb": floor, "capabilities": [
                "job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1", "job.source-content.v1"]})
        submission = replace(JobSubmission(
            "exec", "/not-a-checkout", "project:remote", "remote", "no-source-" + "b" * 24, argv, 60,
            SourceIdentity("caller"), remote_name="vps", request_id="request-1"), **fields)
        return folder, sent, lambda: transport.submit(submission, without_source=True)

    def test_a_job_without_a_source_uploads_nothing_and_runs_in_its_projects_folder(self):
        import shlex
        folder, sent, submit = self._submit_without_source(("docker", "ps"))
        receipt = submit()
        self.assertEqual((receipt["workspace_path"], receipt["target"]["workspace"]), (folder, "no-source-" + "b" * 24))
        self.assertEqual(sent[0], "readiness")
        self.assertEqual(len(sent), 2)
        words = shlex.split(sent[1])
        self.assertEqual(words[:5], ["mkdir", "-p", "-m", "700", folder])
        self.assertEqual(words[words.index("--project-dir") + 1], folder)
        self.assertEqual(words[words.index("--project-identity") + 1], "project:remote")
        self.assertIn("--exact-project-dir", words)
        self.assertNotIn("--materialization-source-root", words)
        self.assertNotIn("--source-commit", words)
        self.assertEqual(words[-3:], ["--", "docker", "ps"])

    def test_the_storage_floor_also_stops_a_job_without_a_source(self):
        from sandbox.resources import storage_floor
        from sandbox.transports.remote_jobs import RemoteJobStorageFloorError
        GB = storage_floor.GB
        answer = {"status": "complete", "reserved_bytes": 0, "estimate_bytes": 0,
                  "estimate_source": "default"}
        for free, sent_count in ((5, 1), (25, 2)):
            _folder, sent, submit = self._submit_without_source(("docker", "ps"), floor=20)
            with self.subTest(free=free), patch.object(
                    storage_floor, "_run_probe", return_value={**answer, "free_bytes": free * GB}):
                if free < 20:
                    with self.assertRaises(RemoteJobStorageFloorError) as caught:
                        submit()
                    payload = caught.exception.to_payload(remote="vps", operation="job-start")
                    self.assertEqual(payload["code"], "remote_storage_floor")
                else:
                    submit()
                self.assertEqual(len(sent), sent_count)

    def test_sb_in_a_job_without_a_source_is_the_servers_own_and_prepares_no_instance(self):
        _folder, sent, submit = self._submit_without_source(("sb", "job-list"))
        submit()
        self.assertTrue(sent[1].endswith("-- /srv/sandbox/tool/sb job-list"), sent[1])
        self.assertNotIn("ensure", sent[1])

    def test_a_job_without_a_source_takes_only_a_plain_command(self):
        for fields in ({"kind": "test"}, {"cwd_relative": "src"},
                       {"source": SourceIdentity("caller", "a" * 40)}):
            with self.subTest(fields=fields):
                _folder, sent, submit = self._submit_without_source(("true",), **fields)
                with self.assertRaisesRegex(RemoteJobTransportError, "plain command") as caught:
                    submit()
                self.assertEqual(caught.exception.code, "no_source_conflict")
                self.assertEqual(sent, [])

    def test_a_lost_answer_of_a_job_without_a_source_is_looked_up(self):
        _folder, sent, submit = self._submit_without_source(
            ("true",), respond=lambda _command: SimpleNamespace(returncode=255, stdout="", stderr=""))
        with self.assertRaises(RemoteJobTransportError) as caught:
            submit()
        self.assertEqual(caught.exception.detail["acceptance"], "unknown")
        self.assertIn("lookup_cmd", caught.exception.detail)
        self.assertIn("job-list", sent[-1])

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


class LostJobReplyTests(unittest.TestCase):
    """A lost ``job-start`` answer: one read-only lookup, never a second submission.

    The server side is a real SQLite ledger read through the real ``job-list``
    and ``job-status`` commands.
    """

    PROJECT = "project:" + "c" * 64

    def setUp(self):
        from sandbox.application.job_service import JobService
        from sandbox.jobs.registry import JobRepository
        from sandbox.jobs.storage import JobStorage
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repository = JobRepository(root / "jobs.sqlite")
        self.addCleanup(self.repository.close)
        self.service = JobService(self.repository, JobStorage(root, free_disk_reserve=0), None,
                                  launcher=lambda _descriptor: None)
        self.source = SourceIdentity("sha256:deployed", "a" * 40, "b" * 64, "sha256:" + "e" * 64)
        self.server = JobSubmission("test", "/srv/server", self.PROJECT, "local", "unit",
                                    ("echo", "ok"), 60, self.source, request_id="once",
                                    materialization_source_root="/srv/deploy-src")
        self.client = replace(self.server, target_kind="remote", remote_name="box",
                              project_root="/project", source=SourceIdentity("caller"),
                              materialization_source_root=None)
        self.deployed = {"target_path": "/srv/deploy-src", "identity": self.source.identity,
                         "commit": self.source.commit, "dirty_digest": self.source.dirty_digest,
                         "dirty": True, "content_digest": self.source.content_digest}
        self.record = {"provisioned": True, "ssh_host": "first",
                       "capabilities": ["job.exec", "job.execution-policy.v1",
                                        "job.acceptance-receipt.v1", "job.source-content.v1"]}
        self.registered = self.record
        self.calls = []
        self.reply = subprocess.TimeoutExpired("fixture", 1)
        self.on_start = lambda: None
        self.replies = {}  # Recorded answers of an older runtime, by command.
        self.transport = RemoteJobTransport(
            deploy=lambda *_args, **_kwargs: self.deployed, ssh_run=self.ssh,
            remote_lookup=lambda _name: self.registered)
        self.enterContext(patch.object(
            self.transport, "_prepare_workspace", return_value="/srv/server"))

    def accept(self, *, reached="running", **changes):
        """A row as a finished ``job-start`` leaves it; ``reached=None``: only committed."""
        row = self.repository.accept(replace(self.server, **changes))[0]
        if reached and row["lifecycle"] == "accepted":
            row = self.repository.transition(row["job_id"], reached)
        return row

    def ssh(self, record, command, **_kwargs):
        verb = next(name for name in ("job-start", "job-list", "job-status") if name in command)
        self.calls.append((verb, record["ssh_host"]))
        if verb == "job-start":
            self.on_start()
            if isinstance(self.reply, BaseException):
                raise self.reply
            return self.reply
        if verb in self.replies:
            answer = self.replies[verb]
            if isinstance(answer, BaseException):
                raise answer
            return SimpleNamespace(returncode=0, stdout=json.dumps(answer), stderr="")
        return SimpleNamespace(returncode=0, stdout=self.ledger(verb), stderr="")

    def ledger(self, verb):
        from sandbox.commands import jobs_runtime
        output = io.StringIO()
        with patch.object(jobs_runtime, "durable_job_dependencies",
                          return_value={"job_service": self.service}), \
                contextlib.redirect_stdout(output):
            if verb == "job-list":
                jobs_runtime.cmd_job_list(None, SimpleNamespace(
                    json=True, remote=None, limit=200, project_identity=self.PROJECT))
            else:
                jobs_runtime.cmd_job_status(None, SimpleNamespace(
                    json=True, remote=None, job_id=self.job_id))
        return output.getvalue()

    def submit(self, client=None, *, own_id=True):
        """``own_id``: the request id was made by this process, as ``job-start`` does."""
        from sandbox.application import job_wait
        client = client or self.client
        if own_id:
            job_wait._own_request_ids[client.request_id] = os.getpid()
        return self.transport.submit(client)

    def verbs(self):
        return [verb for verb, _host in self.calls]

    def assert_unknown(self, lookup, client=None, *, own_id=True):
        with self.assertRaises(RemoteJobTransportError) as caught:
            self.submit(client, own_id=own_id)
        self.assertFalse(caught.exception.retryable)
        detail = caught.exception.detail
        self.assertEqual(detail["acceptance"], "unknown")
        self.assertEqual(detail.get("lookup"), lookup)
        self.assertTrue(detail["lookup_cmd"].startswith(
            f"sb job-list --remote box --project-identity {self.PROJECT} --limit 200 --json"))
        self.assertEqual(self.verbs().count("job-start"), 1)
        return detail

    def test_a_lost_answer_returns_the_accepted_jobs_receipt(self):
        row = self.accept()
        self.job_id = row["job_id"]
        direct = self.service._accepted(row, replay=False)
        bad_policy = {**direct, "execution_policy": {**direct["execution_policy"], "deadline_seconds": 9}}
        for name, reply in {
            "timeout": subprocess.TimeoutExpired("fixture", 1),
            "connection": SimpleNamespace(returncode=255, stdout="", stderr="reset"),
            "empty": SimpleNamespace(returncode=0, stdout="", stderr=""),
            "cut short": SimpleNamespace(returncode=0, stdout='{"ok": true, "job', stderr=""),
            "other request": SimpleNamespace(
                returncode=0, stdout=json.dumps({**direct, "request_id": "other"}), stderr=""),
            "other policy": SimpleNamespace(returncode=0, stdout=json.dumps(bad_policy), stderr=""),
        }.items():
            with self.subTest(reply=name):
                self.calls.clear()
                self.reply = reply
                receipt = self.submit()
                self.assertEqual(self.verbs(), ["job-start", "job-list", "job-status"])
                self.assertTrue(receipt["receipt_recovered"])
                self.assertEqual(receipt["target"]["remote"], "box")
                for key in ("job_id", "request_id", "request_digest", "source", "execution_policy"):
                    self.assertEqual(receipt[key], direct[key], key)

    def test_a_direct_answer_is_not_looked_up(self):
        row = self.accept()
        self.reply = SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
            self.service._accepted(row, replay=False)))
        self.assertNotIn("receipt_recovered", self.submit())
        self.assertEqual(self.verbs(), ["job-start"])

    def test_no_job_with_that_request_id_stays_unknown(self):
        self.accept(request_id="another")
        detail = self.assert_unknown("no_match")
        self.assertTrue(detail["lookup_cmd"].endswith("# find request_id=once"))
        self.assertEqual(self.verbs(), ["job-start", "job-list"])

    def test_two_jobs_with_that_request_id_stay_unknown(self):
        self.job_id = self.accept()["job_id"]
        page = json.loads(self.ledger("job-list"))
        page["jobs"].append({**page["jobs"][0], "job_id": "f" * 32})
        self.replies["job-list"] = page
        self.assert_unknown("ambiguous")
        self.assertEqual(self.verbs(), ["job-start", "job-list"])

    def test_a_job_that_differs_in_any_sent_field_stays_unknown(self):
        source = self.source
        for index, (name, change) in enumerate({
            "kind": {"kind": "exec"}, "workspace": {"workspace_label": "other"},
            "command": {"argv": ("echo", "other")}, "folder": {"cwd_relative": "sub"},
            "deadline": {"deadline_seconds": 61}, "output profile": {"output_profile": "full"},
            "commit": {"source": replace(source, commit="9" * 40)},
            "changes": {"source": replace(source, dirty_digest="9" * 64)},
            "content": {"source": replace(source, content_digest="sha256:" + "9" * 64)},
        }.items()):
            with self.subTest(field=name):
                self.calls.clear()
                client = replace(self.client, request_id=f"req-{index}")
                self.job_id = self.accept(**{"request_id": client.request_id, **change})["job_id"]
                self.assert_unknown("mismatch", client)
                # What the list shows decides first; only the rest needs a status read.
                shown = name not in ("command", "folder", "content")
                self.assertEqual(self.verbs(), ["job-start", "job-list"]
                                 + ([] if shown else ["job-status"]))
        self.calls.clear()
        self.job_id = self.accept()["job_id"]
        page = json.loads(self.ledger("job-status"))
        for key, value in (("project_identity", "project:" + "d" * 64), ("job_id", "f" * 32),
                           ("request_digest", None), ("request_digest", "d" * 64),
                           ("submission", None)):
            with self.subTest(status_field=key):
                self.calls.clear()
                self.replies["job-status"] = {**page, key: value}
                self.assert_unknown("mismatch")

    def test_the_lookup_stays_on_the_registration_that_got_the_submission(self):
        self.job_id = self.accept()["job_id"]

        def repoint():
            self.registered = {**self.record, "ssh_host": "second"}
        self.on_start = repoint
        self.assertEqual(self.submit()["job_id"], self.job_id)
        self.assertEqual(self.calls, [("job-start", "first"), ("job-list", "first"),
                                      ("job-status", "first")])

    def test_the_replies_of_a_protocol_41_runtime_are_understood(self):
        recorded = json.loads((Path(__file__).parent / "fixtures" /
                               "job_ledger_replies_protocol_41.json").read_text())
        self.replies = recorded["original"]
        # The row was recorded between its commit and its launch.
        self.assert_unknown("not_launched_yet")
        self.replies["job-status"].update(
            lifecycle="running", started_at=self.replies["job-status"]["accepted_at"])
        self.calls.clear()
        receipt = self.submit()
        self.assertEqual(receipt["job_id"], self.replies["job-status"]["job_id"])
        self.assertEqual(receipt["request_digest"], self.replies["job-status"]["request_digest"])

    def test_lost_ack_rejects_retry_and_different_project_root(self):
        from sandbox.jobs.models import Lifecycle
        recorded = json.loads((Path(__file__).parent / "fixtures" /
                               "job_ledger_replies_protocol_41.json").read_text())
        with self.subTest(row="protocol 41 retry"):
            self.replies = recorded["retry"]
            self.assertEqual(self.replies["job-status"]["attempt"], 2)
            self.assert_unknown("mismatch")
        self.replies = {}
        with self.subTest(row="retry"):
            self.calls.clear()
            first = self.accept(request_id="first")["job_id"]
            self.repository.transition(first, Lifecycle.FAILED, termination_reason="exit_nonzero")
            with patch.object(self.service, "submit",
                              side_effect=lambda item: self.repository.accept(item)[0]):
                self.job_id = self.service.retry(first, request_id="once")["job_id"]
            self.assert_unknown("mismatch")
        for index, change in enumerate(({"project_root": "/srv/other"},
                                        {"materialization_source_root": "/srv/other"})):
            with self.subTest(row=change):
                self.calls.clear()
                client = replace(self.client, request_id=f"root-{index}")
                self.job_id = self.accept(request_id=client.request_id, **change)["job_id"]
                self.assert_unknown("mismatch", client)

    def test_the_digest_equals_the_one_the_servers_job_start_records(self):
        """The sent words go through the real server parser, target and job-start."""
        import argparse
        import shlex
        from sandbox.application.target_service import TargetService
        from sandbox.commands import jobs_runtime
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        targets = TargetService(
            config_loader=lambda root, **_kwargs: {"root": root, "runtime": {
                "outputProfiles": {"smart": {"mode": "errors"}}}},
            remote_lookup=lambda _name: None)
        ssh = self.ssh

        def server(record, command, **kwargs):
            if "job-start" in command:
                parser = argparse.ArgumentParser()
                jobs_runtime.configure_start_parser(parser)
                words = shlex.split(command)
                with patch.object(jobs_runtime, "durable_job_dependencies", return_value={
                        "target_service": targets, "job_service": SimpleNamespace(
                            submit=lambda item: rows.append(self.repository.accept(item)[0])
                            or self.service._accepted(rows[-1], replay=False), get=None)}), \
                        patch.object(jobs_runtime, "_require_local_executable"), \
                        contextlib.redirect_stdout(io.StringIO()):
                    jobs_runtime.cmd_job_start(None, parser.parse_args(
                        words[words.index("job-start") + 1:]))
                self.job_id = rows[-1]["job_id"]
                self.repository.transition(self.job_id, "queued")
            return ssh(record, command, **kwargs)
        from sandbox.config.runtime import resolve_execution_policy
        policy = resolve_execution_policy({}, workspace="unit", timeout_seconds=90)
        resolved = {"deadline_seconds": policy.deadline_seconds,
                    "deadline_source": policy.deadline_source,
                    "deadline_reminder": policy.deadline_reminder,
                    "stall_seconds": policy.stall_seconds,
                    "execution_profile": policy.execution_profile,
                    "execution_policy_provenance": policy.provenance}
        self.assertTrue(policy.provenance)
        for index, change in enumerate((
                {}, {"kind": "exec", "argv": ("sb", "test", "--local")},
                {"kind": "runtime-exec", "config_file": "sandbox.config.json"})):
            with self.subTest(change=sorted(change)):
                rows = []
                self.calls.clear()
                client = replace(self.client, request_id=f"wire-{index}", **resolved, **change)
                with patch.object(self.transport, "ssh_run", server), \
                        patch.object(self.transport, "_prepare_workspace", return_value=str(workspace)):
                    receipt = self.submit(client)
                self.assertTrue(receipt["receipt_recovered"])
                self.assertEqual(receipt["request_digest"], rows[0]["request_digest"])
                self.assertEqual(self.verbs(), ["job-start", "job-list", "job-status"])

    def test_a_job_without_a_source_is_recovered_and_a_repeat_is_the_same_job(self):
        """The real server parser, job service and ledger; only ``ssh`` is replaced."""
        import argparse
        import shlex
        from sandbox.application.server_cli import no_source_job_dir, no_source_job_label
        from sandbox.application.target_service import TargetService
        from sandbox.commands import jobs_runtime
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folder = home / no_source_job_dir(self.PROJECT)
        folder.mkdir(parents=True)
        targets = TargetService(config_loader=lambda root, **_kwargs: {"root": root, "runtime": {}},
                                remote_lookup=lambda _name: None)
        rows, lost = [], [True]
        ledger = self.ssh

        def server(record, command, **kwargs):
            if "job-start" not in command:
                return ledger(record, command, **kwargs)
            self.calls.append(("job-start", record["ssh_host"]))
            parser = argparse.ArgumentParser()
            jobs_runtime.configure_start_parser(parser)
            words, output = shlex.split(command), io.StringIO()

            def submit(item):
                row, replay = self.repository.accept(item)
                if not replay:
                    row = self.repository.transition(row["job_id"], "queued")
                rows.append(row["job_id"])
                return self.service._accepted(row, replay=replay)
            with patch.object(jobs_runtime, "durable_job_dependencies", return_value={
                    "target_service": targets, "job_service": SimpleNamespace(submit=submit, get=None)}), \
                    contextlib.redirect_stdout(output):
                jobs_runtime.cmd_job_start(None, parser.parse_args(words[words.index("job-start") + 1:]))
            self.job_id = rows[-1]
            if lost[0]:
                raise subprocess.TimeoutExpired("fixture", 1)
            return SimpleNamespace(returncode=0, stdout=output.getvalue(), stderr="")
        from sandbox.config.runtime import resolve_execution_policy
        policy = resolve_execution_policy({}, workspace="unit", timeout_seconds=90)
        client = replace(
            self.client, kind="exec", argv=("sh", "-c", "true"), workspace_label=no_source_job_label("once"),
            deadline_seconds=policy.deadline_seconds, deadline_source=policy.deadline_source,
            deadline_reminder=policy.deadline_reminder, stall_seconds=policy.stall_seconds,
            execution_profile=policy.execution_profile, execution_policy_provenance=policy.provenance)
        from sandbox.application import job_wait
        job_wait._own_request_ids["once"] = os.getpid()
        with patch.object(self.transport, "ssh_run", server), \
                patch.object(self.transport, "remote_sb_path", lambda _remote: f"{home}/sb-src/sb"):
            receipt = self.transport.submit(client, without_source=True)
            self.assertTrue(receipt["receipt_recovered"])
            self.assertEqual(self.verbs(), ["job-start", "job-list", "job-status"])
            self.assertEqual(receipt["workspace_path"], str(folder))
            lost[0] = False
            again = self.transport.submit(client, without_source=True)
        self.assertEqual((again["job_id"], again["idempotent_replay"]), (receipt["job_id"], True))
        self.assertEqual(rows, [receipt["job_id"]] * 2)

    def test_lost_conflict_after_server_output_profile_change_stays_unknown(self):
        from sandbox.jobs.registry import RequestIdConflict
        self.job_id = self.accept(output_profile_definition={"mode": "errors"})["job_id"]
        refused = []

        def conflict():
            with self.assertRaises(RequestIdConflict):
                self.accept(output_profile_definition={"mode": "full"})
            refused.append(True)
        self.on_start = conflict
        detail = self.assert_unknown("unproven", own_id=False)
        self.assertEqual(detail["recorded_job_id"], self.job_id)
        self.assertEqual(refused, [True])
        self.assertEqual(self.verbs(), ["job-start", "job-list", "job-status"])

    def test_an_id_made_here_proves_only_its_first_submission(self):
        # The server's profile definition is its own; the id alone names this job.
        self.on_start = lambda: setattr(self, "job_id", self.accept(
            output_profile_definition={"mode": "errors"})["job_id"])
        self.assertEqual(self.submit()["job_id"], self.job_id)
        self.calls.clear()
        self.assert_unknown("unproven", own_id=False)
        from sandbox.application.job_wait import claim_own_request_id, new_request_id
        made = new_request_id()
        self.assertEqual([claim_own_request_id(made), claim_own_request_id(made)], [True, False])

    def test_fork_cannot_claim_parent_request_id(self):
        from sandbox.application import job_wait
        self.job_id = self.accept()["job_id"]
        made = job_wait.new_request_id()
        with patch.object(job_wait.os, "getpid", return_value=os.getpid() + 1):
            self.assertFalse(job_wait.claim_own_request_id(made))
            job_wait._own_request_ids["once"] = os.getpid() - 1  # As the fork inherits it.
            self.assert_unknown("unproven", own_id=False)
            self.assertTrue(job_wait.claim_own_request_id(job_wait.new_request_id()))

    def test_lost_reply_during_supervisor_launch_stays_unknown(self):
        """The lookup runs inside the real ``submit``, after its commit and before the launch ends."""
        from sandbox.application import job_service
        from sandbox.workspaces import content
        seen = []

        def launch(_descriptor):
            self.job_id = self.repository.replay(self.server)["job_id"]
            detail = self.assert_unknown("not_launched_yet")
            seen.append((detail["recorded_job_id"], self.verbs()))
            raise OSError("no supervisor")
        self.service.launcher = launch
        with patch.object(job_service, "_require_measured_materialization"), \
                patch.object(content, "verify_content"), \
                patch.object(content, "checkout_guard", lambda _root: contextlib.nullcontext()), \
                self.assertRaises(job_service.SupervisorLaunchFailed):
            self.service.submit(self.server)
        self.assertIsNone(self.repository.get(self.job_id)["queued_at"])
        self.assertEqual(seen, [(self.job_id, ["job-start", "job-list", "job-status"])])
        self.calls.clear()
        self.assert_unknown("launch_failed")

    def test_queued_job_whose_later_launch_failed_is_still_recovered_as_failed(self):
        """The real queue launch fails after ``job-start`` answered with a receipt."""
        from sandbox.application import job_service, job_wait
        from sandbox.commands import jobs_runtime
        self.job_id = self.accept(reached="queued")["job_id"]

        def launch(_descriptor):
            raise OSError("no supervisor")
        self.service.launcher = launch
        with self.assertRaises(job_service.SupervisorLaunchFailed):
            self.service.get(self.job_id)
        receipt = self.submit()
        self.assertEqual(self.verbs(), ["job-start", "job-list", "job-status"])
        self.assertEqual(
            (receipt["job_id"], receipt["receipt_recovered"], receipt["lifecycle"],
             receipt["termination_reason"]),
            (self.job_id, True, "failed", "supervisor_launch_failed"))
        # A caller that waits on this receipt ends with the job's failure.
        observer = jobs_runtime._job_observer(
            jobs_runtime._remote_status_reader(self.transport, "box"), self.transport,
            interval=0, remote="box")
        state = job_wait.wait_for_receipt(
            receipt, observer, budget_seconds=5, request_id="once", announce=False)
        self.assertEqual(state["lifecycle"], "failed")
        self.assertFalse(job_wait.wait_succeeded(receipt))
        self.assertEqual(job_wait.wait_failure_exit_code(receipt), 1)

    def test_only_a_queued_or_started_job_is_recovered(self):
        for index, (steps, lookup) in enumerate((
                ((), "not_launched_yet"), (("cancelled",), "not_launched_yet"),
                (("interrupted",), "not_launched_yet"), (("queued",), None), (("running",), None),
                (("queued", "cancelled"), None), (("running", "succeeded"), None),
                (("running", "failed"), None), (("launch_failed",), "launch_failed"),
                (("queued", "launch_failed"), None))):
            with self.subTest(steps=steps):
                self.calls.clear()
                client = replace(self.client, request_id=f"step-{index}")
                self.job_id = self.accept(reached=None, request_id=client.request_id)["job_id"]
                for step in steps:
                    if step == "launch_failed":
                        self.repository.transition(
                            self.job_id, "failed", termination_reason="supervisor_launch_failed")
                    else:
                        self.repository.transition(self.job_id, step)
                if lookup is None:
                    self.assertEqual(self.submit(client)["job_id"], self.job_id)
                else:
                    self.assertEqual(self.assert_unknown(lookup, client)["recorded_job_id"], self.job_id)

    def test_malformed_refusal_still_checks_the_ledger(self):
        self.job_id = self.accept()["job_id"]
        for code, reply in ((0, {"ok": False}), (1, {"ok": False}),
                            (0, {"ok": False, "code": "", "error": {}})):
            with self.subTest(exit_code=code, reply=reply):
                self.calls.clear()
                self.reply = SimpleNamespace(returncode=code, stderr="", stdout=json.dumps(reply))
                self.assertEqual(self.submit()["job_id"], self.job_id)
                self.assertEqual(self.verbs(), ["job-start", "job-list", "job-status"])

    def test_a_failed_lookup_keeps_the_first_error(self):
        self.replies["job-list"] = subprocess.TimeoutExpired("fixture", 1)
        self.assert_unknown("failed")
        self.replies["job-list"] = {"ok": True, "unexpected": []}
        self.calls.clear()
        self.assert_unknown("failed")

    def test_a_typed_refusal_is_an_answer_and_is_not_looked_up(self):
        self.accept()
        self.reply = SimpleNamespace(returncode=1, stderr="", stdout=json.dumps(
            {"ok": False, "code": "job_storage_low", "error": "disk is full"}))
        self.assert_unknown(None)
        self.assertEqual(self.verbs(), ["job-start"])

    def test_without_a_request_id_nothing_is_read_and_the_command_is_named(self):
        detail = self.assert_unknown(None, replace(self.client, request_id=None))
        self.assertNotIn("request_id=", detail["lookup_cmd"])
        self.assertEqual(self.verbs(), ["job-start"])

    def test_a_job_whose_supervisor_did_not_start_stays_an_error(self):
        from sandbox.jobs.models import Lifecycle
        self.job_id = self.accept()["job_id"]
        self.repository.transition(self.job_id, Lifecycle.FAILED,
                                   termination_reason="supervisor_launch_failed")
        self.assertEqual(self.assert_unknown("launch_failed")["recorded_job_id"], self.job_id)

    def test_the_human_error_names_the_lookup_command(self):
        from sandbox.commands.jobs_runtime import _remote_job_transport_failure
        with self.assertRaises(RemoteJobTransportError) as caught:
            self.submit()
        error = io.StringIO()
        with contextlib.redirect_stderr(error), self.assertRaises(SystemExit) as ended:
            _remote_job_transport_failure(
                caught.exception, SimpleNamespace(remote="box", json=False), "job-start")
        self.assertEqual(ended.exception.code, 1)
        self.assertIn(caught.exception.detail["lookup_cmd"], error.getvalue())

"""Regressions derived from the September delivery audit and actual CLI runs."""
import contextlib
import io
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from sandbox.application.job_service import JobService
from sandbox.core import _docker, _instances, _remote
from sandbox.commands import instances_cmd
from sandbox.jobs.listing import job_page, MAX_JOB_PAGE_BYTES
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.storage import JobStorage


class JobHistoryRegressions(unittest.TestCase):
    def test_large_history_pages_are_bounded_complete_and_continuable(self):
        rows = [{"job_id": f"{index:032x}", "lifecycle": "succeeded",
                 "project_identity": "界" * 300, "request_id": "x" * 1000,
                 "source_identity": "y" * 1000, "command_json": {"secret": "DO-NOT-LIST"},
                 "submission_json": "DO-NOT-LIST", "result_json": "DO-NOT-LIST"}
                for index in range(200)]
        remaining = rows
        seen = []
        while remaining:
            page = job_page(remaining, limit=200, has_more=False)
            encoded = json.dumps(page).encode()
            self.assertLessEqual(len(encoded), MAX_JOB_PAGE_BYTES)
            self.assertNotIn(b"DO-NOT-LIST", encoded)
            ids = [row["job_id"] for row in page["jobs"]]
            self.assertTrue(ids)
            seen.extend(ids)
            if len(ids) < len(remaining):
                self.assertTrue(page["page"]["has_more"])
                self.assertEqual(page["page"]["next_cursor"], ids[-1])
            else:
                self.assertIsNone(page["page"]["next_cursor"])
            remaining = remaining[len(ids):]
        self.assertEqual(seen, [row["job_id"] for row in rows])

    def test_old_controller_completeness_stays_unknown_and_large_fields_use_detail(self):
        page = job_page([{"job_id": "a" * 32, "request_id": "x" * 2000}], limit=10, has_more=None)
        self.assertEqual(page["page"]["completeness"], "unknown")
        self.assertIsNone(page["page"]["has_more"])
        self.assertEqual(page["page"]["next_cursor"], "a" * 32)
        self.assertNotIn("request_id", page["jobs"][0])
        self.assertIn("request_id", page["jobs"][0]["detail_required"])

    def test_cancel_then_force_preserves_identity_and_escalates(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository = JobRepository(Path(tmp) / "jobs.sqlite")
            self.addCleanup(repository.close)
            service = JobService(repository, JobStorage(tmp, free_disk_reserve=0), None,
                                 launcher=lambda _: None)
            row, _ = repository.accept(JobSubmission("test", tmp, "p", "local", "cancel",
                ("echo", "synthetic"), 30, SourceIdentity("s")))
            job_id = row["job_id"]
            repository.transition(job_id, "running")
            repository.put_process_identity(job_id, host_boot_id="boot", supervisor_pid=100,
                supervisor_start_identity="sup", supervisor_nonce_hash="nonce", child_pid=101,
                child_pgid=101, child_start_identity="child")
            with patch("sandbox.application.job_service.verify_owned_process_identity", return_value=True), \
                 patch("sandbox.application.job_service.signal_owned_process_group", return_value=True) as signal:
                self.assertEqual(service.cancel(job_id)["lifecycle"], "cancelling")
                self.assertEqual(service.cancel(job_id, force=True)["lifecycle"], "cancelling")
                self.assertEqual([call.args[1] for call in signal.call_args_list], [15, 9])
                signal.side_effect = ProcessLookupError
                self.assertEqual(service.cancel(job_id, force=True)["signal_delivery"], "process_unavailable")


class InstanceReadinessRegressions(unittest.TestCase):
    def test_port_trio_reserves_each_choice_when_ranges_converge(self):
        def next_free(base, used):
            return next(port for port in range(base, base + 10) if port not in used)

        with patch.object(_instances, "resolve_instances", return_value={}), \
             patch.object(_instances, "_next_free_port", side_effect=next_free):
            ports = _instances._pick_instance_ports({"runtime": {
                "wordpress_port": 8251, "db_port": 8251, "mailpit_port": 8251}})
        self.assertEqual(set(ports.values()), {8251, 8252, 8253})

    def test_duplicate_repair_is_scoped_and_retains_other_reservations(self):
        other = {"wordpress_port": 8251, "db_port": 3381, "mailpit_port": 8253}
        selected = {"wordpress_port": 8251, "db_port": 3381, "mailpit_port": 8251}
        config = {"other": other, "selected": selected}
        local = {}
        with patch.object(_instances, "resolve_instances", return_value=config), \
             patch.object(_instances, "_local_yaml", return_value=local), \
             patch.object(_instances, "_write_local_yaml") as write, \
             patch.object(_instances, "write_compose_files"), \
             patch.object(_instances, "load_config", return_value={}), \
             patch.object(_instances, "_port_busy_by_other", side_effect=AssertionError("unrelated port probe")), \
             patch.object(_instances, "_next_free_port", side_effect=lambda base, used:
                          next(port for port in range(base, base + 10) if port not in used)):
            _instances._resolve_port_conflicts({}, instance_names={"selected"})
        self.assertEqual(config["other"], other)
        self.assertEqual(set(local["instances"]), {"selected"})
        repaired = local["instances"]["selected"]
        self.assertEqual(len(set(repaired.values())), 3)
        self.assertFalse(set(repaired.values()) & set(other.values()))
        write.assert_called_once()

    def test_final_route_rejects_errors_and_foreign_redirects(self):
        for code, location, expected in [(200, None, True), (404, None, False),
                                        (503, None, False), (301, "/wp-admin/", True),
                                        (302, "https://foreign.test/", False), (302, None, False)]:
            with self.subTest(code=code, location=location):
                response = types.SimpleNamespace(status=code, headers={"Location": location}, close=lambda: None)
                opener = Mock()
                opener.open.return_value = response
                with patch("urllib.request.build_opener", return_value=opener), \
                     patch.object(_instances, "site_url", return_value="https://owned.test"), \
                     patch("time.sleep"):
                    actual = _instances._wait_reachable({}, timeout=1, require_application_success=True)
                self.assertEqual(actual, expected)

    def test_final_route_accepts_localhost_redirect_when_port_dropped_or_matching_domain(self):
        cases = [
            ("http://localhost:8189/", 301, "http://localhost/", {"domain": "site.tst"}, True),
            ("http://localhost:8189/", 301, "https://site.tst/", {"domain": "site.tst"}, True),
            ("http://localhost:8189/", 301, "https://foreign.com/", {"domain": "site.tst"}, False),
        ]
        for url, code, location, inst_cfg, expected in cases:
            with self.subTest(url=url, code=code, location=location):
                response = types.SimpleNamespace(status=code, headers={"Location": location}, close=lambda: None)
                opener = Mock()
                opener.open.return_value = response
                with patch("urllib.request.build_opener", return_value=opener), \
                     patch.object(_instances, "site_url", return_value=url), \
                     patch("time.sleep"):
                    actual = _instances._wait_reachable(inst_cfg, timeout=1, require_application_success=True)
                self.assertEqual(actual, expected)

    def test_backend_probe_does_not_enter_canonical_route(self):
        with patch.object(_instances, "_wait_reachable", return_value=True) as reachable:
            self.assertTrue(_instances._wait_http(8252, timeout=1))
        reachable.assert_called_once_with({"wordpress_port": 8252}, timeout=1, backend_only=True)

    def test_durable_explicit_reveal_is_still_redacted(self):
        output = io.StringIO()
        with patch("sandbox.commands.instances_cmd.os.environ", {"SANDBOX_DURABLE_JOB_ID": "a" * 32}), \
             contextlib.redirect_stdout(output):
            instances_cmd._print_ensure_json({"login_url": "https://owned.test/?sandbox_autologin=NONSECRET-SENTINEL"},
                                             reveal_login=True)
        self.assertNotIn("NONSECRET-SENTINEL", output.getvalue())

    def test_preferred_port_honored_and_distinct_from_db_and_mailpit(self):
        def next_free(base, used):
            return next(port for port in range(base, base + 50) if port not in used)

        with patch.object(_instances, "resolve_instances", return_value={}), \
             patch.object(_instances, "_next_free_port", side_effect=next_free):
            ports = _instances._pick_instance_ports(
                {"runtime": {"wordpress_port": 8188, "db_port": 3318, "mailpit_port": 8125}},
                preferred_port=8290,
            )
        self.assertEqual(ports["wordpress_port"], 8290)
        self.assertEqual(len(set(ports.values())), 3)

    def test_ensure_distinct_ports_repairs_intra_trio_collision(self):
        def next_free(base, used):
            return next(port for port in range(base, base + 50) if port not in used)

        with patch.object(_instances, "_next_free_port", side_effect=next_free):
            repaired = _instances._ensure_distinct_ports(
                {"wordpress_port": 8274, "db_port": 3394, "mailpit_port": 8274},
                used_by_others={8275},
            )
        self.assertEqual(len(set(repaired.values())), 3)
        self.assertEqual(repaired["wordpress_port"], 8274)
        self.assertNotIn(8275, repaired.values())

    def test_reachability_rejects_mailpit_signatures(self):
        # Server: Mailpit header
        response_mailpit_header = types.SimpleNamespace(
            status=200, headers={"Server": "Mailpit"}, read=lambda _n=1024: b"OK", close=lambda: None)
        opener = Mock()
        opener.open.return_value = response_mailpit_header
        with patch("urllib.request.build_opener", return_value=opener), \
             patch.object(_instances, "site_url", return_value="http://localhost:8274"):
            self.assertFalse(_instances._wait_reachable({}, timeout=1))

        # Body with <title>Mailpit</title>
        response_mailpit_body = types.SimpleNamespace(
            status=200, headers={"Server": "nginx"}, read=lambda _n=1024: b"<html><title>Mailpit</title></html>", close=lambda: None)
        opener.open.return_value = response_mailpit_body
        with patch("urllib.request.build_opener", return_value=opener), \
             patch.object(_instances, "site_url", return_value="http://localhost:8274"):
            self.assertFalse(_instances._wait_reachable({}, timeout=1))

        # Valid WordPress response
        response_wp = types.SimpleNamespace(
            status=200, headers={"Server": "nginx", "X-Powered-By": "PHP/8.3"}, read=lambda _n=1024: b"<!DOCTYPE html><html>WordPress</html>", close=lambda: None)
        opener.open.return_value = response_wp
        with patch("urllib.request.build_opener", return_value=opener), \
             patch.object(_instances, "site_url", return_value="http://localhost:8274"):
            self.assertTrue(_instances._wait_reachable({}, timeout=1))

    def test_instance_web_services_running_detects_missing_nginx(self):
        # mailpit and wp running, but nginx not running
        ps_out = json.dumps({"Service": "wp", "State": "running"}) + "\n" + \
                 json.dumps({"Service": "mailpit", "State": "running"})
        with patch.object(_instances, "compose", return_value=types.SimpleNamespace(stdout=ps_out)):
            running, msg = _instances._instance_web_services_running("demo", "nginx")
            self.assertFalse(running)
            self.assertIn("nginx", msg)

        # all running
        ps_all = ps_out + "\n" + json.dumps({"Service": "nginx", "State": "running"})
        with patch.object(_instances, "compose", return_value=types.SimpleNamespace(stdout=ps_all)):
            running, msg = _instances._instance_web_services_running("demo", "nginx")
            self.assertTrue(running)
            self.assertEqual(msg, "")

    def test_safe_alternatives_stop_points_to_instance_delete(self):
        from sandbox.runtimes.wordpress import SAFE_ALTERNATIVES
        self.assertEqual(SAFE_ALTERNATIVES["stop"], "Use instance delete for an explicit managed teardown.")

    def test_url_update_and_readback_use_exact_instance_for_all_four_commands(self):
        with patch.object(_remote, "list_remote_instances", return_value=[
                {"name": "primary", "label": "default"}, {"name": "preview", "label": "preview"}]), \
             patch.object(_remote, "remote_sb_path", return_value="/remote/sb"), \
             patch.object(_remote, "ssh_run", return_value=types.SimpleNamespace(returncode=0)) as run:
            _remote.set_remote_instance_url({}, "/remote/project", "preview", "https://preview.test")
        command = run.call_args.args[1]
        self.assertEqual(command.count("--instance preview wp --local --project-dir /remote/project"), 4)
        self.assertIn("unset SANDBOX_INSTANCE SANDBOX_LABEL", command)
        self.assertNotIn("--instance primary", command)
        with patch.object(_remote, "list_remote_instances", return_value=[]), \
             patch.object(_remote, "ssh_run") as run:
            with self.assertRaisesRegex(RuntimeError, "not uniquely registered"):
                _remote.set_remote_instance_url({}, "/remote/project", "preview", "https://preview.test")
            run.assert_not_called()


class StoppedInstanceAndExposureRegressions(unittest.TestCase):
    def test_attest_source_mounts_stopped_when_containers_absent(self):
        with patch.object(_docker, "run", return_value=types.SimpleNamespace(returncode=0, stdout="")):
            attestation = _docker.attest_source_mounts("fixture", "nginx", ["/fixture/path"])
        self.assertFalse(attestation["ok"])
        self.assertEqual(attestation["code"], "instance_runtime_stopped")

    def test_exposure_ensure_failure_checks_receipt_and_raises_specific_code(self):
        from sandbox.delivery.exposure import ExposureAttempt
        from tests.test_delivery_models import make_operation, make_target

        attempt = object.__new__(ExposureAttempt)
        attempt.operation = make_operation("exp-fail")
        attempt.repository = Mock()
        attempt.receipt = None
        attempt.prepare_creation = Mock()
        attempt.bind_creation = Mock()
        sr = Mock()
        sr.prepare_creation_context.return_value = {
            "ok": True,
            "creation_context": {"operation_id": "op", "request_id": "req"},
        }
        sr.ensure_remote_instance.return_value = {
            "ok": False,
            "error": {"code": "creation_request_conflict"},
        }
        sr.read_remote_creation_receipt.return_value = {"ok": False}
        with self.assertRaisesRegex(ValueError, "creation_request_conflict"):
            attempt.ensure({"name": "remote"}, make_target(), label="default", transport=sr)


class RetireInterruptedDeliveryTests(unittest.TestCase):
    """An owner that never reported back must not fence its target forever."""

    def setUp(self):
        from sandbox.delivery.models import request_scope
        from sandbox.delivery.repository import DeliveryRepository
        from tests.test_delivery_models import make_operation, make_target

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / 'home'
        self.repository = DeliveryRepository(self.home)
        self.target = make_target()
        self.scope = request_scope(self.target)
        self.operation = make_operation('abandoned-apply')
        self.operation['job_id'] = 'f' * 32
        self.repository.reserve_request(
            self.scope, self.operation['request_id'], self.operation['operation_id'],
            self.operation['intent_digest'], operation=self.operation)
        self.validated = {'project_root': '/fixture/project', 'environment': 'qa'}

    def retire(self, *, original='abandoned-apply', job=None):
        from sandbox.delivery import hosting as delivery_hosting

        with patch.object(delivery_hosting, 'RUNTIME_DIR', self.home / 'runtime'), \
                patch.object(delivery_hosting, 'target_for_project',
                             Mock(return_value=self.target)):
            return delivery_hosting.retire_interrupted_operation(
                self.validated, 'fixture-remote', original,
                job_lookup=Mock(return_value=job if job is not None else
                                {'job_id': 'f' * 32, 'lifecycle': 'failed'}))

    def assert_code(self, code, function, *args, **kwargs):
        from sandbox.delivery.models import DeliveryError

        with self.assertRaises(DeliveryError) as error:
            function(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_retiring_closes_the_record_without_inventing_evidence(self):
        summary = self.retire()

        self.assertEqual(summary['execution_state'], 'interrupted')
        self.assertEqual(summary['delivery_state'], 'failed')
        self.assertFalse(summary['delivery_succeeded'])
        self.assertEqual(summary['evidence_completeness'], 'missing')
        self.assertIsNotNone(summary['terminal_snapshot_digest'])

        stored = self.repository.lookup_request(self.scope, 'abandoned-apply')['operation']
        self.assertEqual(stored['pinned_reason']['code'], 'effect_unknown')
        self.assertIn('Retired without evidence', stored['pinned_reason']['message'])
        # Nothing may claim an effect the owner never observed.
        self.assertTrue(all(effect['state'] != 'succeeded' for effect in stored['effects']))

    def test_retired_record_satisfies_the_predecessor_snapshot_guard(self):
        from sandbox.delivery.models import TERMINAL

        self.retire()
        stored = self.repository.lookup_request(self.scope, 'abandoned-apply')['operation']

        self.assertIn(stored['execution_state'], TERMINAL)
        self.assertIsNotNone(stored['terminal_snapshot_digest'])

    def test_a_running_owner_keeps_authority_over_its_own_attempt(self):
        self.assert_code('authority_pending', self.retire,
                         job={'job_id': 'f' * 32, 'lifecycle': 'running'})

    def test_every_active_owner_lifecycle_keeps_authority(self):
        for lifecycle in ('accepted', 'queued', 'running', 'cancelling'):
            with self.subTest(lifecycle=lifecycle):
                self.assert_code('authority_pending', self.retire,
                                 job={'job_id': 'f' * 32, 'lifecycle': lifecycle})

    def test_a_settled_record_is_never_rewritten(self):
        first = self.retire()
        stored = self.repository.lookup_request(self.scope, 'abandoned-apply')['operation']
        self.assertEqual(self.retire(), {**first, 'already_retired': True})
        self.assertEqual(self.repository.lookup_request(self.scope, 'abandoned-apply')['operation'], stored)

    def test_a_record_its_owner_closed_is_not_already_retired(self):
        from sandbox.delivery.hosting import HostingAttempt
        from sandbox.delivery import hosting as delivery_hosting

        with patch.object(delivery_hosting, 'RUNTIME_DIR', self.home / 'runtime'):
            HostingAttempt.retained(self.operation).finish(False, failure_stage='runtime')
        self.assert_code('delivery_terminal_conflict', self.retire)

    def test_an_unknown_request_changes_nothing(self):
        self.assert_code('required_evidence_missing', self.retire, original='absent')


class PreviousHostingSnapshotTests(unittest.TestCase):
    """A new checkout must join the exact predecessor without rewriting it."""

    def setUp(self):
        from copy import deepcopy
        from sandbox.delivery.hosting import HostingAttempt
        from sandbox.delivery.models import intent_digest, request_scope, terminal_digest
        from tests.test_delivery_models import make_operation, make_target

        old_target = make_target()
        old_target['project_root_digest'] = 'sha256:' + '1' * 64
        current_target = deepcopy(old_target)
        current_target['project_identity'] = 'new-worktree-project'
        current_target['project_root_digest'] = 'sha256:' + '3' * 64

        artifact = {'schema_version': 1, 'kind': 'git_commit',
                    'root_relative': '.', 'revision': 'a' * 40}
        config_digest = 'sha256:' + '4' * 64
        job_id = 'f' * 32
        self.previous = {
            'request_id': 'previous-request', 'job_id': job_id,
            'project_identity': old_target['project_identity'],
            'project_root_digest': old_target['project_root_digest'],
            'target': {'remote': old_target['remote_name'],
                       'environment': old_target['environment']},
            'starting_generation': 7,
            'source': {'clean': True, 'identity': 'fixture-app',
                       'commit': 'a' * 40, 'artifact': artifact},
            'evidence': {'machine_identity': old_target['machine_identity'],
                         'host_identity': old_target['registered_host_digest'],
                         'runtime_identity': old_target['runtime_identity'],
                         'config_digest': config_digest},
        }

        self.old = make_operation('previous-request')
        self.old['job_id'] = job_id
        self.old['requested_outcome']['application'].update(
            source_artifact=artifact, config_digest=config_digest)
        self.old['requested_outcome']['configuration_digest'] = config_digest
        self.old['intent_digest'] = intent_digest(self.old['requested_outcome'])
        self.old['admission'] = {
            'job_id': job_id, 'generation': 7,
            'application_revision': 'a' * 40,
            'contract_digest': config_digest,
        }
        self.old.update(execution_state='interrupted', delivery_state='failed',
                        delivery_succeeded=False, evidence_completeness='missing',
                        phase='unknown', finished_at=self.old['updated_at'],
                        pinned_reason={'code': 'effect_unknown',
                                       'message': 'Retained original uncertainty.'})
        self.old['terminal_snapshot_digest'] = terminal_digest(self.old)
        self.old_bytes = json.dumps(self.old, sort_keys=True, separators=(',', ':'))

        self.old_scope = request_scope(old_target)
        self.current_scope = request_scope(current_target)
        self.decoy = deepcopy(self.old)
        self.decoy['job_id'] = 'e' * 32

        self.repository = Mock()
        self.repository.lookup_request.side_effect = lambda scope, request: {
            'operation': self.decoy if scope == self.current_scope else self.old
        }
        self.attempt = HostingAttempt.__new__(HostingAttempt)
        self.attempt.repository = self.repository
        self.attempt.operation = {'request_id': 'new-request', 'target': current_target}

    def test_uses_original_worktree_scope_and_preserves_unknown_terminal_snapshot(self):
        self.attempt.require_previous_snapshot(self.previous)

        self.repository.lookup_request.assert_called_once_with(
            self.old_scope, 'previous-request')
        self.assertEqual(self.old['pinned_reason']['code'], 'effect_unknown')
        self.assertEqual(json.dumps(self.old, sort_keys=True, separators=(',', ':')),
                         self.old_bytes)

    def test_changed_root_binding_fails_closed(self):
        from sandbox.delivery.models import DeliveryError

        self.previous['project_root_digest'] = 'sha256:' + '9' * 64
        with self.assertRaises(DeliveryError) as error:
            self.attempt.require_previous_snapshot(self.previous)
        self.assertEqual(error.exception.code, 'binding_mismatch')
        self.repository.lookup_request.assert_called_once_with(
            self.old_scope, 'previous-request')

    def differs(self):
        from sandbox.delivery.models import DeliveryError
        with self.assertRaises(DeliveryError) as error:
            self.attempt.require_previous_snapshot(self.previous)
        self.assertEqual(str(error.exception), 'binding_mismatch')
        self.assertEqual(error.exception.detail, {'differs': list(error.exception.differs)})
        return list(error.exception.differs)

    def test_a_mismatch_names_every_field_and_no_value(self):
        self.previous['evidence']['config_digest'] = 'sha256:' + '9' * 64
        self.previous['source']['commit'] = 'b' * 40
        self.assertEqual(self.differs(), ['source.commit', 'config_digest'])

    def test_a_changed_registration_names_the_host_digest(self):
        self.attempt.operation['target']['registered_host_digest'] = 'sha256:' + '9' * 64
        self.assertEqual(self.differs(), ['registered_host_digest'])

    def test_each_missing_or_changed_binding_is_named(self):
        from copy import deepcopy
        good = deepcopy(self.previous)
        for path, value, name in (
                (('target', 'environment'), 'other', 'environment'),
                (('evidence', 'machine_identity'), None, 'machine_identity'),
                (('evidence', 'runtime_identity'), None, 'runtime_identity'),
                (('job_id',), None, 'job_id'),
                (('starting_generation',), None, 'starting_generation'),
                (('source', 'clean'), False, 'source.clean'),
                (('source', 'artifact'), None, 'source.artifact')):
            with self.subTest(name=name):
                self.previous = deepcopy(good)
                owner = self.previous
                for key in path[:-1]:
                    owner = owner[key]
                owner[path[-1]] = value
                self.assertEqual(self.differs(), [name])

    def test_changed_terminal_digest_fails_closed(self):
        from sandbox.delivery.models import DeliveryError

        self.old['terminal_snapshot_digest'] = 'sha256:' + '9' * 64
        with self.assertRaises(DeliveryError) as error:
            self.attempt.require_previous_snapshot(self.previous)
        self.assertEqual(error.exception.code, 'binding_mismatch')

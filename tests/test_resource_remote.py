from __future__ import annotations

import json
import hashlib
import os
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from sandbox.resources.remote import (
    _salvage_payload,
    RemoteResourceAdapter,
    _program,
    parse_job_list_payload,
)
from sandbox.services.process import ProcessResult
from tests.resource_fixtures import NOW
from tests.subprocess_support import synthetic_environment
from tests.resource_fixtures import deep_attribution
from tests.resource_fixtures import observation
from sandbox.resources.models import (
    CleanupCandidate, NetworkLifecycle, ResourceCancellationSignal,
)


class TestRemoteResourceAdapter(unittest.TestCase):
    def _probe_namespace(self):
        source = _program({
            "action": "observe", "thorough": True, "deep": True,
            "budget_seconds": 300, "managed_host": True,
            "remote_name": "remote-a",
        }).split("\nACTIONS = {", 1)[0]
        namespace = {}
        exec(source, namespace)
        return namespace

    def test_unknown_and_unprovisioned_remotes_fail_before_probe(self):
        calls = []
        with self.assertRaisesRegex(RuntimeError, "unknown remote"):
            RemoteResourceAdapter(
                "missing", remote_lookup=lambda _name: None,
                service_request=lambda *_args, **_kwargs: calls.append("service"),
            ).target()
        with self.assertRaisesRegex(RuntimeError, "not provisioned"):
            RemoteResourceAdapter(
                "remote-a",
                remote_lookup=lambda _name: {"ssh": "host", "provisioned": False},
                service_request=lambda *_args, **_kwargs: calls.append("service"),
            ).target()
        self.assertEqual(calls, [])

    def test_remote_probe_returns_compact_snapshot_without_deployment(self):
        calls = []
        payload = {
            "identity": "remote-identity",
            "capacity": {
                "total_bytes": 100, "used_bytes": 80,
                "available_bytes": 20, "reserved_bytes": 0,
            },
            "capacity_scope_id": "capacity-root",
            "resources": [],
            "category_outcomes": [{"category": "paths", "status": "complete"}],
            "drift": None,
        }

        def ssh(_remote, command, *, input_data=None, timeout=0):
            calls.append((command, input_data, timeout))
            return ProcessResult(("ssh",), 0, json.dumps(payload), "")

        adapter = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh,
            clock=lambda: NOW,
        )
        snapshot = adapter.observe(thorough=True, budget_seconds=30)
        self.assertEqual(snapshot.target.identity, "remote-identity")
        self.assertEqual(snapshot.capacity["used_bytes"], 80)
        self.assertEqual(snapshot.capacity_scope_id, "capacity-root")
        self.assertEqual(calls[0][0], "POST /resources")
        self.assertNotIn("python3", calls[0][0])
        self.assertNotIn("deploy_exact_working_tree", str(calls))
        self.assertIn('"managed_host":true', calls[0][1])
        self.assertIn('"remote_name":"remote-a"', calls[0][1])

    def test_authoritative_target_uses_bounded_cache_only_probe(self):
        calls = []
        payload = {
            "identity": "remote-identity",
            "capacity": {
                "total_bytes": 100, "used_bytes": 80,
                "available_bytes": 20, "reserved_bytes": 0,
            },
            "resources": [],
            "category_outcomes": [],
        }

        def service(_remote, _command, *, input_data=None, timeout=0):
            calls.append((json.loads(input_data), timeout))
            return ProcessResult(("control",), 0, json.dumps(payload), "")

        adapter = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=service,
            clock=lambda: NOW,
        )
        target = adapter.authoritative_target(budget_seconds=4)
        self.assertEqual(target.identity, "remote-identity")
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0][0]["deep"])
        self.assertEqual(calls[0][0]["directory_cache"], "cache_only")
        self.assertEqual(calls[0][1], 9)

    def test_remote_program_covers_lifecycle_host_engine_and_exact_cache_evidence(self):
        program = _program({
            "action": "observe",
            "thorough": True,
            "budget_seconds": 30,
            "managed_host": True,
            "remote_name": "remote-a",
        })
        compile(program, "<remote-resource-probe>", "exec")
        for evidence in (
            "registry.sqlite3",
            "registry.json",
            "JsonRegistryRepository",
            "read_resource_index",
            "docker_build_cache",
            "host_filesystem",
            "Docker overlay layers",
            "registry_and_job_absence",
            "live_compose_project",
            "capacity_accounted",
        ):
            self.assertIn(evidence, program)
        self.assertNotIn("docker system prune", program)
        self.assertNotIn("docker volume prune", program)
        self.assertNotIn("sqlite3.connect", program)
        self.assertNotIn("registry.read_text", program)

    def test_job_list_consumer_accepts_only_top_level_ok_jobs(self):
        self.assertEqual(parse_job_list_payload({"ok": True, "jobs": []}), [])
        with self.assertRaisesRegex(ValueError, "top-level jobs"):
            parse_job_list_payload({"ok": True, "data": {"jobs": []}})
        with self.assertRaisesRegex(ValueError, "top-level list"):
            parse_job_list_payload({"ok": True, "jobs": {}})
        with self.assertRaisesRegex(ValueError, "top-level ok"):
            parse_job_list_payload({"ok": False, "jobs": []})

    def test_remote_program_embeds_strict_job_list_parser(self):
        namespace = self._probe_namespace()
        self.assertEqual(
            namespace["parse_job_list_payload"]({"ok": True, "jobs": []}),
            [],
        )
        with self.assertRaisesRegex(ValueError, "top-level jobs"):
            namespace["parse_job_list_payload"]({
                "ok": True, "data": {"jobs": []},
            })

    def test_remote_program_uses_bounded_job_list_fallback_limit(self):
        program = _program({
            "action": "observe",
            "thorough": False,
            "deep": False,
            "budget_seconds": 30,
            "managed_host": True,
            "remote_name": "remote-a",
        })
        self.assertIn('[str(SB), "job-list", "--limit", "50", "--json"]', program)
        self.assertNotIn('[str(SB), "job-list", "--limit", "200", "--json"]', program)

    def test_remote_deep_probe_is_read_only_and_uses_installed_tool_fallbacks(self):
        program = _program({
            "action": "observe",
            "thorough": True,
            "deep": True,
            "budget_seconds": 300,
            "managed_host": True,
            "remote_name": "remote-a",
        })
        compile(program, "<remote-resource-probe>", "exec")
        for evidence in (
            'shutil.which("gdu")',
            '["du", "-x", "-k", "-d", str(DIRECTORY_DEPTH)]',
            '[lsof, "-nP", "-FpcfDitsn", "+L1"]',
            '["docker", "system", "df", "-v", "--format", "json"]',
            '"deep_attribution": deep',
            '["sudo", "-n", "true"]',
            # A killed sudo leaves the real worker holding the pipe, so the
            # probe must end the whole process group to keep its budget.
            "os.killpg(os.getpgid(process.pid), signal.SIGKILL)",
            "directory_measurement_timed_out_with_partial",
            "resource_thorough = thorough and not deep_requested",
        ):
            self.assertIn(evidence, program)
        for forbidden in (
            "apt install",
            "apt-get install",
            "dnf install",
            "yum install",
            "docker system prune",
            "docker volume prune",
        ):
            self.assertNotIn(forbidden, program)

    def test_remote_program_batches_and_retains_partial_docker_inventory(self):
        program = _program({
            "action": "observe",
            "thorough": True,
            "deep": True,
            "budget_seconds": 30,
            "managed_host": True,
            "remote_name": "remote-a",
        })
        compile(program, "<remote-resource-probe>", "exec")
        for evidence in (
            "DOCKER_INSPECT_BATCH_SIZE = 10",
            "for offset in range(0, len(identifiers), DOCKER_INSPECT_BATCH_SIZE)",
            "inspect_timed_out = False",
            'status = "timed_out" if inspect_timed_out else',
            '"timed_out" if inspect_timed_out or code == 124',
            "build_rows = []",
        ):
            self.assertIn(evidence, program)

    def test_remote_deep_payload_is_validated_and_returned(self):
        calls = []
        payload = {
            "identity": "remote-identity",
            "capacity": {
                "total_bytes": 100, "used_bytes": 80,
                "available_bytes": 20, "reserved_bytes": 0,
            },
            "resources": [],
            "category_outcomes": [],
            "drift": None,
            "deep_attribution": deep_attribution().to_dict(),
        }

        def ssh(_remote, _command, *, input_data=None, timeout=0):
            calls.append((input_data, timeout))
            return ProcessResult(("ssh",), 0, json.dumps(payload), "")

        adapter = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh,
            clock=lambda: NOW,
        )
        snapshot = adapter.observe(
            thorough=True, deep=True, budget_seconds=300,
        )
        self.assertEqual(
            snapshot.deep_attribution.reconciliation.accounted_bytes, 80,
        )
        self.assertIn('"deep":true', calls[0][0])

    def test_targeted_remote_revalidation_uses_exact_kind_and_locator(self):
        calls = []
        item = observation(
            "cache", kind="build_cache", locator="a" * 24,
            evidence=(
                "buildx_disk_usage", "provisioned_sandbox_remote",
                "engine_reports_reclaimable", "immutable",
            ),
        )
        payload = {
            "identity": "remote-identity",
            "capacity": {
                "total_bytes": 100, "used_bytes": 80,
                "available_bytes": 20, "reserved_bytes": 0,
            },
            "resources": [item.internal_dict()],
            "category_outcomes": [{"category": "docker_build_cache", "status": "complete"}],
        }

        def ssh(_remote, command, *, input_data=None, timeout=0):
            calls.append(input_data)
            return ProcessResult(("ssh",), 0, json.dumps(payload), "")

        adapter = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh,
            clock=lambda: NOW,
        )
        current = adapter.revalidate(CleanupCandidate.from_observation(item))
        self.assertEqual(current.resource_id, "cache")
        self.assertIn('"target_kind":"build_cache"', calls[0])
        self.assertIn('"target_locator":"aaaaaaaaaaaaaaaaaaaaaaaa"', calls[0])

    def test_remote_timeout_is_partial_and_not_retried(self):
        calls = []

        def ssh(_remote, command, *, input_data=None, timeout=0):
            calls.append(command)
            return ProcessResult(("ssh",), 124, "", "timed out")

        adapter = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh,
            clock=lambda: NOW,
        )
        snapshot = adapter.observe(thorough=True, budget_seconds=2)
        self.assertIsNone(snapshot.capacity)
        self.assertEqual(snapshot.category_outcomes[0]["status"], "timed_out")
        self.assertEqual(len(calls), 1)

    def test_remote_transport_timeout_exception_is_structured_partial_evidence(self):
        calls = []

        def ssh(_remote, command, *, input_data=None, timeout=0):
            calls.append(command)
            raise subprocess.TimeoutExpired(("ssh", "fixture"), timeout)

        adapter = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh,
            clock=lambda: NOW,
        )

        snapshot = adapter.observe(thorough=True, budget_seconds=2)

        self.assertIsNone(snapshot.capacity)
        self.assertEqual(snapshot.category_outcomes, ({
            "category": "remote_probe", "status": "timed_out",
        },))
        self.assertEqual(len(calls), 1)

    def test_remote_timeout_retains_delivered_valid_partial_payload(self):
        payload = {
            "identity": "remote-identity",
            "capacity": {
                "total_bytes": 100, "used_bytes": 80,
                "available_bytes": 20, "reserved_bytes": 0,
            },
            "resources": [],
            "category_outcomes": [
                {"category": "paths", "status": "complete"},
            ],
            "drift": None,
        }

        def ssh(_remote, _command, *, input_data=None, timeout=0):
            self.assertLessEqual(timeout, 7)
            return ProcessResult(
                ("ssh",), 124, json.dumps(payload), "timed out",
            )

        snapshot = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh,
            clock=lambda: NOW,
        ).observe(thorough=True, budget_seconds=2)
        self.assertEqual(snapshot.target.identity, "remote-identity")
        self.assertEqual(snapshot.capacity["used_bytes"], 80)
        self.assertEqual(snapshot.category_outcomes[0]["status"], "complete")
        self.assertEqual(snapshot.category_outcomes[-1]["status"], "timed_out")

    def test_remote_pre_cancelled_probe_does_not_start_transport(self):
        calls = []
        snapshot = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=lambda *_args, **_kwargs: calls.append("service"),
            clock=lambda: NOW,
        ).observe(thorough=True, budget_seconds=30, cancelled=True)
        self.assertEqual(calls, [])
        self.assertIsNone(snapshot.capacity)
        self.assertEqual(snapshot.category_outcomes[0]["status"], "cancelled")

    def test_remote_disconnect_signal_is_shared_and_total_loss_is_explicit(self):
        signal = ResourceCancellationSignal()

        def service(_remote, _command, *, input_data=None, timeout=0,
                    cancellation=None):
            self.assertIs(cancellation, signal)
            signal.disconnect()
            return ProcessResult(("control",), 1, "", "connection lost")

        snapshot = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=service,
            clock=lambda: NOW,
        ).observe(thorough=True, budget_seconds=2, cancelled=signal)
        self.assertIsNone(snapshot.capacity)
        self.assertEqual(snapshot.category_outcomes, ({
            "category": "remote_probe", "status": "disconnected",
        },))

    def test_remote_nonzero_interruption_retains_delivered_valid_payload(self):
        payload = {
            "identity": "remote-identity",
            "capacity": None,
            "resources": [],
            "category_outcomes": [
                {"category": "directory", "status": "partial"},
            ],
        }

        adapter = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=lambda *_args, **_kwargs: ProcessResult(
                ("ssh",), 130, json.dumps(payload), "interrupted",
            ),
            clock=lambda: NOW,
        )
        snapshot = adapter.observe(thorough=True, budget_seconds=30)
        self.assertEqual(snapshot.target.identity, "remote-identity")
        self.assertEqual(snapshot.category_outcomes[0]["status"], "partial")
        self.assertEqual(snapshot.category_outcomes[-1]["status"], "disconnected")

    def test_remote_program_models_converged_deep_evidence(self):
        program = _program({
            "action": "observe", "thorough": True, "deep": True,
            "budget_seconds": 300, "managed_host": True,
            "remote_name": "remote-a",
        })
        for evidence in (
            'Path("/proc/self/mountinfo")',
            '"parent_mount_id"',
            '"filesystem_type"',
            '"nested_mount_excluded"',
            'gdu_failed_fell_back_to_du',
            'record.get("a")',
            'deleted_open_visibility_requires_elevation',
            'potentially_reclaimable',
            'shared_bytes',
            'drift_material',
            '64 * 1024 * 1024',
        ):
            self.assertIn(evidence, program)

    def test_remote_deleted_open_uses_allocated_blocks_and_device_mapping(self):
        namespace = self._probe_namespace()
        original_stat = namespace["os"].stat
        namespace["os"].stat = lambda _path: SimpleNamespace(st_blocks=8)
        try:
            findings, total = namespace["deleted_open_findings"](
                "p42\nf7\ntREG\nD0x801\ni9\ns99999\nn/redacted (deleted)\n",
                [{
                    "filesystem_id": "fs-root", "device": "8:1",
                    "selected": True,
                }],
            )
        finally:
            namespace["os"].stat = original_stat
        self.assertEqual(total, 4096)
        self.assertEqual(findings[0]["filesystem_id"], "fs-root")
        self.assertIn("allocated_blocks", findings[0]["evidence"])
        self.assertNotIn("/redacted", json.dumps(findings))

    def test_remote_deleted_open_on_unselected_filesystem_is_diagnostic_only(self):
        namespace = self._probe_namespace()
        original_stat = namespace["os"].stat
        namespace["os"].stat = lambda _path: SimpleNamespace(st_blocks=16)
        try:
            findings, total = namespace["deleted_open_findings"](
                "p9\nf3\ntREG\nD0x802\ni4\ns8192\n",
                [{
                    "filesystem_id": "fs-unrelated", "device": "8:2",
                    "selected": False,
                }],
            )
        finally:
            namespace["os"].stat = original_stat
        self.assertEqual(total, 0)
        self.assertFalse(findings[0]["capacity_accounted"])
        self.assertIn("unselected_filesystem", findings[0]["limitations"])

    def test_remote_docker_diagnostics_separate_unique_shared_and_activity(self):
        namespace = self._probe_namespace()
        findings, logical = namespace["docker_deep_findings"](json.dumps({
            "Images": [{
                "ID": "sha256:a", "Repository": "safe/image",
                "UniqueSize": "10MiB", "SharedSize": "20MiB",
                "Containers": "1", "Reclaimable": True,
            }],
            "BuildCache": [{
                "ID": "cache-a", "Size": "5MiB", "InUse": False,
                "Reclaimable": True,
            }],
            "LocalVolumes": [{
                "Name": "volume-a", "Size": "7MiB", "Links": "0",
            }],
        }))
        self.assertEqual(logical, 22 * 1024 * 1024)
        self.assertTrue(all(not item["capacity_accounted"] for item in findings))
        self.assertEqual(
            {item["activity"] for item in findings}, {"active", "inactive"},
        )
        image = next(item for item in findings if item["kind"] == "container_image")
        self.assertEqual(image["unique_bytes"], 10 * 1024 * 1024)
        self.assertEqual(image["shared_bytes"], 20 * 1024 * 1024)
        self.assertEqual(image["owner"]["id"], "sha256:a")
        volume = next(item for item in findings if item["kind"] == "volume")
        self.assertEqual(volume["observed_bytes"], 7 * 1024 * 1024)
        self.assertEqual(
            volume["potentially_reclaimable_bytes"], 7 * 1024 * 1024,
        )
        self.assertTrue(any(
            "potentially_reclaimable" in item["evidence"] for item in findings
        ))
        surviving, surviving_total = namespace["docker_deep_findings"](
            json.dumps({
                "Images": {"unexpected": "shape"},
                "LocalVolumes": [{
                    "Name": "survivor", "Size": "3MiB", "Links": "1",
                }],
            }),
        )
        self.assertEqual(surviving_total, 3 * 1024 * 1024)
        self.assertEqual([item["kind"] for item in surviving], ["volume"])

    def test_remote_deep_scan_falls_back_and_reports_material_drift(self):
        namespace = self._probe_namespace()
        base = {
            "source": "/dev/root", "mount_point": "/", "mount_id": "1",
            "parent_mount_id": "1", "device": "8:1",
            "filesystem_type": "ext4", "writable": True,
            "total_bytes": 512 * 1024 * 1024,
            "available_bytes": 128 * 1024 * 1024,
        }
        nested = dict(
            base, source="/dev/other", mount_point="/mnt", mount_id="2",
            parent_mount_id="1", device="8:2", used_bytes=10 * 1024 * 1024,
        )
        inventories = iter([
            ([dict(base, used_bytes=100 * 1024 * 1024), nested], "complete"),
            ([dict(base, used_bytes=180 * 1024 * 1024), nested], "complete"),
        ])
        namespace["df_rows"] = lambda: next(inventories)
        original_which = namespace["shutil"].which
        namespace["shutil"].which = lambda name: "/" + name

        commands = []
        behavior = {"fail_recheck": False}

        def run(argv, _timeout):
            commands.append(tuple(argv))
            if argv[:3] == ["docker", "info", "--format"]:
                return 0, '"/var/lib/docker"', ""
            if argv[:3] == ["sudo", "-n", "true"]:
                return 0, "", ""
            if argv[:2] == ["/gdu", "--version"]:
                return 0, "gdu 5", ""
            if "/gdu" in argv:
                return 2, "", "incompatible"
            if "du" in argv:
                if behavior["fail_recheck"] and "-s" in argv:
                    return 124, "", "timed out"
                if "-s" in argv:
                    return 0, "133120\t/\n", ""
                return 0, "10240\t/var\n51200\t/\n", ""
            if "/lsof" in argv:
                return 0, "", ""
            if argv[:3] == ["docker", "system", "df"]:
                return 0, "{}", ""
            raise AssertionError(argv)

        def walk_rows(argv, _timeout, multiplier, _keep_prefixes=()):
            commands.append(tuple(argv))
            if "/gdu" in argv:
                return [], False
            return [
                (10240 * multiplier, "/var"), (51200 * multiplier, "/"),
            ], True

        namespace["run"] = run
        namespace["walk_rows"] = walk_rows
        namespace["directory_cache_read"] = lambda: None
        namespace["directory_cache_write"] = lambda _payload: True
        namespace["docker_deep_findings"] = lambda _output: (_ for _ in ()).throw(
            RuntimeError("provider parser failed"),
        )
        try:
            deep = namespace["deep_attribution"]({
                "total_bytes": base["total_bytes"],
                "used_bytes": 100 * 1024 * 1024,
                "available_bytes": base["available_bytes"],
            })
        finally:
            namespace["shutil"].which = original_which
        capability = next(
            item for item in deep["capabilities"]
            if item["category"] == "directory"
        )
        self.assertTrue(capability["fallback"])
        self.assertIn("gdu_failed_fell_back_to_du", capability["limitations"])
        self.assertEqual(
            deep["reconciliation"]["drift_bytes"], 80 * 1024 * 1024,
        )
        self.assertEqual(
            deep["reconciliation"]["capacity_drift_bytes"],
            80 * 1024 * 1024,
        )
        self.assertEqual(
            deep["reconciliation"]["attributed_drift_bytes"],
            80 * 1024 * 1024,
        )
        self.assertTrue(
            deep["reconciliation"]["attributed_drift_material"],
        )
        self.assertTrue(deep["reconciliation"]["drift_material"])
        self.assertTrue(any(
            item["kind"] == "directory" for item in deep["findings"]
        ))
        docker_coverage = next(
            item for item in deep["coverage"]
            if item["category"] == "container_storage"
        )
        self.assertEqual(docker_coverage["status"], "unavailable")
        self.assertEqual(
            docker_coverage["reason"], "docker_accounting_parser_failure",
        )
        du_command = next(argv for argv in commands if "du" in argv)
        self.assertIn("--exclude=/mnt", du_command)
        root = next(item for item in deep["filesystems"] if item["selected"])
        unrelated = next(item for item in deep["filesystems"] if not item["selected"])
        self.assertIn("nested_mount_excluded", root["limitations"])
        self.assertNotIn("nested_mount_excluded", unrelated["limitations"])

        second_inventories = iter([
            ([dict(base, used_bytes=100 * 1024 * 1024), nested], "complete"),
            ([], "unavailable"),
        ])
        namespace["df_rows"] = lambda: next(second_inventories)
        namespace["shutil"].which = lambda name: "/" + name
        behavior["fail_recheck"] = True
        try:
            deep_unknown = namespace["deep_attribution"]({
                "total_bytes": base["total_bytes"],
                "used_bytes": 100 * 1024 * 1024,
                "available_bytes": base["available_bytes"],
            })
        finally:
            namespace["shutil"].which = original_which
        coverage = {item["category"]: item for item in deep_unknown["coverage"]}
        self.assertEqual(coverage["capacity_drift"]["status"], "partial")
        self.assertEqual(
            coverage["capacity_drift"]["reason"], "capacity_recheck_unknown",
        )
        self.assertEqual(coverage["attributed_drift"]["status"], "partial")
        self.assertEqual(
            coverage["attributed_drift"]["reason"],
            "attributed_recheck_unknown",
        )

    def test_remote_cleanup_timeout_has_one_indeterminate_receipt_and_no_retry(self):
        calls = []

        def ssh(_remote, command, *, input_data=None, timeout=0):
            calls.append((command, input_data))
            return ProcessResult(("ssh",), 124, "", "timed out")

        adapter = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh,
            clock=lambda: NOW,
        )
        outcome = adapter.remove(
            CleanupCandidate.from_observation(observation()),
        )
        self.assertEqual(outcome.status, "timed_out")
        self.assertEqual(outcome.reason, "cleanup_timed_out")
        self.assertEqual(len(calls), 1)

    def test_remote_build_cache_cleanup_is_exactly_id_filtered(self):
        calls = []

        def ssh(_remote, command, *, input_data=None, timeout=0):
            calls.append(input_data)
            return ProcessResult(
                ("ssh",), 0,
                json.dumps({"status": "removed", "reason": "removed"}), "",
            )

        item = observation(
            "cache", kind="build_cache", locator="b" * 24,
            evidence=(
                "buildx_disk_usage", "provisioned_sandbox_remote",
                "engine_reports_reclaimable", "immutable",
            ),
        )
        adapter = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh,
            clock=lambda: NOW,
        )
        outcome = adapter.remove(CleanupCandidate.from_observation(item))
        self.assertEqual(outcome.status, "removed")
        self.assertIn('"kind":"build_cache"', calls[0])
        self.assertIn('"locator":"bbbbbbbbbbbbbbbbbbbbbbbb"', calls[0])
        self.assertIn(f'"expected_resource_id":"{item.resource_id}"', calls[0])
        self.assertNotIn("python3", calls[0])
        self.assertNotIn("docker rm", calls[0])

    def test_remote_workspace_lifecycle_keeps_one_owner_identity_and_refs(self):
        namespace = self._probe_namespace()
        details = namespace["workspace_owner_details"](
            {
                "records": [{
                    "workspace_id": "ws_remote", "owner_kind": "workspace",
                    "lifecycle": "destroyed", "status": "destroyed",
                    "observed_at": "2026-07-28T12:00:00Z", "index_generation": 1,
                    "active_references": {"leases": 0, "containers": 0, "jobs": 0},
                    "bindings": [{
                        "resource_type": "compose_project",
                        "resource_id": "sandbox-unit", "status": "owned",
                    }],
                }],
                "index_generation": 1,
                "counts": {"total": 1, "unresolved": 0, "conflict": 0, "incomplete": 0},
            },
            "compose_project", "sandbox-unit",
        )
        self.assertEqual(
            (details["owner_kind"], details["owner_id"]),
            ("workspace", "ws_remote"),
        )
        self.assertEqual(details["lifecycle"], "destroyed")
        self.assertEqual(details["active_references"]["leases"], 0)

    def test_remote_network_release_refuses_active_references_without_transport(self):
        calls = []
        adapter = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=lambda *_args, **_kwargs: calls.append("service"),
            clock=lambda: NOW,
        )
        decision = adapter.release_network(NetworkLifecycle(
            network_id="network-1", owner_kind="workspace", owner_id="ws_remote",
            lifecycle="orphaned",
            active_references={"leases": 1, "containers": 0, "jobs": 0},
            allocation_state="allocated",
        ))
        self.assertEqual(decision["status"], "refused")
        self.assertEqual(decision["reason"], "active_references")
        self.assertEqual(calls, [])


class TestRemoteProbeResilience(unittest.TestCase):
    """A full disk must never degrade the report to "unmeasurable"."""

    def _probe_namespace(self, request=None):
        source = _program(request or {
            "action": "observe", "thorough": True, "deep": True,
            "budget_seconds": 300, "managed_host": True,
            "remote_name": "remote-a",
        }).split("\nACTIONS = {", 1)[0]
        namespace = {}
        exec(source, namespace)
        return namespace

    @staticmethod
    def _envelope_line(**overrides):
        payload = {
            "stage": "envelope",
            "identity": "remote-identity",
            "capacity": {
                "total_bytes": 200, "used_bytes": 190,
                "available_bytes": 10, "reserved_bytes": 0,
            },
            "capacity_scope_id": "capacity-root",
            "resources": [],
            "category_outcomes": [{
                "category": "remote_probe", "status": "partial",
                "reason": "probe_incomplete_capacity_only",
            }],
            "drift": None,
            "deep_attribution": None,
        }
        payload.update(overrides)
        return json.dumps(payload)

    def test_probe_publishes_capacity_before_bounded_work(self):
        program = _program({
            "action": "observe", "thorough": True, "deep": True,
            "budget_seconds": 300, "managed_host": True,
            "remote_name": "remote-a",
        })
        envelope_at = program.index('"stage": "envelope"')
        self.assertLess(envelope_at, program.index('enter_phase("lifecycle_evidence")'))
        self.assertIn("emit(ENVELOPE)", program)

    def test_remote_volume_remove_refuses_recreated_same_name_identity(self):
        locator = "sandbox-nodestore-lenzora"
        expected = "volume-" + hashlib.sha256(
            (locator + "\0" + "old-created-at").encode()
        ).hexdigest()[:20]
        namespace = self._probe_namespace({
            "action": "remove", "kind": "volume", "locator": locator,
            "expected_resource_id": expected, "budget_seconds": 60,
        })
        calls = []
        def run(argv, _timeout):
            calls.append(tuple(argv))
            return 0, json.dumps([{
                "Name": locator, "CreatedAt": "new-created-at",
            }]), ""
        namespace["run"] = run
        self.assertEqual(namespace["remove"](), {
            "status": "skipped", "reason": "volume_identity_changed",
        })
        self.assertEqual(calls, [("docker", "volume", "inspect", locator)])

    def test_remote_volume_remove_rechecks_identity_immediately_before_exact_remove(self):
        locator = "sandbox-nodestore-lenzora"
        created = "created-at"
        expected = "volume-" + hashlib.sha256(
            (locator + "\0" + created).encode()
        ).hexdigest()[:20]
        namespace = self._probe_namespace({
            "action": "remove", "kind": "volume", "locator": locator,
            "expected_resource_id": expected, "budget_seconds": 60,
        })
        calls = []
        def run(argv, _timeout):
            calls.append(tuple(argv))
            if argv[:3] == ["docker", "volume", "inspect"]:
                return 0, json.dumps([{"Name": locator, "CreatedAt": created}]), ""
            return 0, "", ""
        namespace["run"] = run
        self.assertEqual(namespace["remove"](), {
            "status": "removed", "reason": "removed",
        })
        self.assertEqual(calls, [
            ("docker", "volume", "inspect", locator),
            ("docker", "volume", "rm", locator),
        ])

    def test_killed_probe_reports_the_phase_it_stalled_in(self):
        class Killed(BaseException):
            pass

        for stalled, stub in (
            ("workspace_ownership", "load_workspace_projection"),
            ("lifecycle_evidence", "lifecycle_evidence"),
        ):
            with self.subTest(stalled=stalled):
                namespace = self._probe_namespace()
                lines = []
                namespace["emit"] = lambda payload: lines.append(json.dumps(payload))
                if stub != "load_workspace_projection":
                    namespace["load_workspace_projection"] = lambda: None

                def stall(*_args, **_kwargs):
                    raise Killed()

                namespace[stub] = stall
                with self.assertRaises(Killed):
                    namespace["scan"]()
                salvaged = _salvage_payload("\n".join(lines))
                self.assertEqual(salvaged["stage"], "envelope")
                self.assertEqual(salvaged["category_outcomes"], [{
                    "category": "remote_probe", "status": "partial",
                    "reason": "probe_incomplete_capacity_only",
                    "phase": stalled,
                }])

    def test_directory_frontier_total_matches_ancestor_rule(self):
        import os
        import random

        rank = self._probe_namespace()["rank_directory_rows"]
        generator = random.Random(7)
        names = ("a", "b", "c", "ab", "a.b")
        for _ in range(40):
            rows = []
            for _ in range(generator.randint(1, 30)):
                depth = generator.randint(1, 4)
                path = "/data/" + "/".join(generator.choice(names) for _ in range(depth))
                if generator.random() < 0.2:
                    path += "/"
                rows.append((generator.randint(1, 1000), path))
            paths = {os.path.normpath(path) for _size, path in rows}
            expected = sum(
                size for size, path in rows
                if not any(
                    parent != os.path.normpath(path)
                    and os.path.normpath(path).startswith(parent.rstrip("/") + os.sep)
                    for parent in paths
                )
            )
            self.assertEqual(rank(rows, "fs", "/data")[1], expected)

    def test_directory_frontier_total_is_fast_for_a_large_walk(self):
        rank = self._probe_namespace()["rank_directory_rows"]
        rows = [(10, "/data/w%05d" % index) for index in range(20000)]
        rows += [(1, "/data/w%05d/sub" % index) for index in range(20000)]
        rows += [(1, "/data/w%05d/sub/leaf" % index) for index in range(20000)]
        started = time.monotonic()
        findings, total = rank(rows, "fs", "/data")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(total, 200000)
        self.assertEqual(len(findings), 300)

    def test_capacity_only_snapshot_keeps_the_stalled_phase(self):
        stdout = "\n".join((
            self._envelope_line(),
            self._envelope_line(category_outcomes=[{
                "category": "remote_probe", "status": "partial",
                "reason": "probe_incomplete_capacity_only",
                "phase": "lifecycle_evidence",
            }]),
        ))

        def ssh(_remote, _command, *, input_data=None, timeout=0):
            return ProcessResult(("ssh",), 124, stdout, "timed out")

        snapshot = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh, clock=lambda: NOW,
        ).observe(thorough=True, budget_seconds=2, deep=True)
        self.assertEqual(snapshot.category_outcomes[0]["phase"], "lifecycle_evidence")

    def test_truncated_final_record_still_reports_capacity(self):
        stdout = self._envelope_line() + "\n" + '{"identity":"remote-ide'

        def ssh(_remote, _command, *, input_data=None, timeout=0):
            return ProcessResult(("ssh",), 124, stdout, "timed out")

        snapshot = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh, clock=lambda: NOW,
        ).observe(thorough=True, budget_seconds=2, deep=True)
        self.assertEqual(snapshot.capacity["used_bytes"], 190)
        self.assertEqual(snapshot.capacity_scope_id, "capacity-root")
        self.assertEqual(
            snapshot.category_outcomes[0]["reason"],
            "probe_incomplete_capacity_only",
        )
        self.assertEqual(snapshot.category_outcomes[-1]["status"], "timed_out")

    def test_final_record_supersedes_the_envelope(self):
        final = self._envelope_line(
            stage="final",
            resources=[],
            category_outcomes=[{"category": "paths", "status": "complete"}],
        )

        def ssh(_remote, _command, *, input_data=None, timeout=0):
            return ProcessResult(("ssh",), 0, self._envelope_line() + "\n" + final, "")

        snapshot = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh, clock=lambda: NOW,
        ).observe(thorough=True, budget_seconds=2)
        self.assertEqual(
            snapshot.category_outcomes[0],
            {"category": "paths", "status": "complete"},
        )

    def test_probe_failure_reports_capacity_and_failing_phase(self):
        failure = self._envelope_line(
            stage="error", error="resource probe failed",
            error_phase="docker_inventory", error_type="RuntimeError",
            category_outcomes=[{
                "category": "remote_probe", "status": "unavailable",
                "reason": "probe_failed_in_docker_inventory",
            }],
        )

        def ssh(_remote, _command, *, input_data=None, timeout=0):
            return ProcessResult(("ssh",), 1, failure, "")

        snapshot = RemoteResourceAdapter(
            "remote-a",
            remote_lookup=lambda _name: {"ssh": "host", "provisioned": True},
            service_request=ssh, clock=lambda: NOW,
        ).observe(thorough=True, budget_seconds=2)
        self.assertEqual(snapshot.capacity["used_bytes"], 190)
        self.assertEqual(
            snapshot.category_outcomes[0]["reason"],
            "probe_failed_in_docker_inventory",
        )

    def test_run_kills_the_whole_process_group_within_its_budget(self):
        namespace = self._probe_namespace()
        started = time.monotonic()
        # A backgrounded grandchild inherits stdout; killing only the direct
        # child would block the read until the grandchild exits.
        code, _out, _err = namespace["run"](
            ["sh", "-c", "sleep 30 & sleep 30"], 1,
        )
        self.assertEqual(code, 124)
        self.assertLess(time.monotonic() - started, 10)

    def test_walk_rows_keeps_managed_paths_and_partial_output(self):
        namespace = self._probe_namespace()
        namespace["DIRECTORY_MIN_BYTES"] = 1024 * 1024
        rows, complete = namespace["walk_rows"](
            ["printf", "1\t/home/alim/sandbox/deploy-src/ws\n2048\t/var\n1\t/tmp\n"],
            5, 1024, ("/home/alim/sandbox",),
        )
        self.assertIn((1024, "/home/alim/sandbox/deploy-src/ws"), rows)
        self.assertIn((2048 * 1024, "/var"), rows)
        self.assertNotIn((1024, "/tmp"), rows)
        self.assertTrue(complete)

    def test_a_file_that_vanishes_during_the_walk_leaves_it_complete(self):
        namespace = self._probe_namespace()
        namespace["DIRECTORY_MIN_BYTES"] = 0
        walk = lambda script: namespace["walk_rows"](
            ["sh", "-c", "printf '2048 /\\n'; " + script], 20, 1024)
        gone = "echo \"du: cannot access '/a/b': No such file or directory\" >&2; "
        self.assertEqual(walk(gone + "exit 1"), ([(2048 * 1024, "/")], True))
        self.assertFalse(walk(gone + "echo \"du: cannot read '/r': Permission denied\" >&2; exit 1")[1])
        self.assertFalse(walk("exit 1")[1])
        self.assertFalse(walk(gone + "exit 124")[1])
        # More messages than a pipe holds must not stop the walk.
        many = "i=0; while [ $i -lt 4000 ]; do " + gone + "i=$((i+1)); done; "
        self.assertEqual(walk(many + "printf '4096 /z\\n'; exit 1")[0][-1], (4096 * 1024, "/z"))

    def test_a_truncated_walk_never_replaces_a_complete_one(self):
        namespace = self._probe_namespace()
        old = {"created_at": time.time() - 30 * 86400, "complete": True, "rows": [[8192, "/"]]}
        stored = {"mounts": {"/": dict(old)}}
        namespace["directory_cache_write"] = lambda payload: stored.update(payload) or True
        namespace["directory_cache_read"] = lambda: stored
        namespace["walk_rows"] = lambda *_args, **_kwargs: ([(4096, "/var")], False)
        self.assertFalse(namespace["directory_index"]("/", ["du"], 1024, 5, ())["complete"])
        self.assertEqual(stored["mounts"]["/"], old)
        namespace["walk_rows"] = lambda *_args, **_kwargs: ([(4096, "/")], True)
        namespace["directory_index"]("/", ["du"], 1024, 5, ())
        self.assertEqual(stored["mounts"]["/"]["rows"], [[4096, "/"]])

    def test_a_complete_index_saved_during_a_walk_survives_its_truncated_end(self):
        namespace = self._probe_namespace()
        stored = {"mounts": {"/": {"created_at": 1, "complete": False, "rows": [[1, "/a"]]}}}
        whole = {"created_at": time.time(), "complete": True, "rows": [[8192, "/"]]}
        namespace["directory_cache_write"] = lambda payload: stored.update(payload) or True
        namespace["directory_cache_read"] = lambda: json.loads(json.dumps(stored))

        def walk(*_args, **_kwargs):
            stored["mounts"]["/"] = whole  # another process finished its walk
            return [(4096, "/var")], False

        namespace["walk_rows"] = walk
        namespace["directory_index"]("/", ["du"], 1024, 5, ())
        self.assertEqual(stored["mounts"]["/"], whole)

    def test_a_host_with_a_thousand_checkouts_is_walked_whole(self):
        namespace = self._probe_namespace()
        script = ("import sys\nfor c in range(1000):\n for d in range(25):\n"
                  "  print(f'4\\t/h/deploy-src/w{c}/d{d}')")
        rows, complete = namespace["walk_rows"](
            [sys.executable, "-c", script], 60, 1024, ("/h/deploy-src",))
        self.assertEqual((len(rows), complete), (25000, True))

    def test_small_job_directories_take_no_rows(self):
        # xspeed-dev has 53,000 of them, which filled the row limit every time.
        namespace = self._probe_namespace()
        runtime = str(namespace["RUNTIME"])
        big, small, other = runtime + "/jobs/big", runtime + "/jobs/small", runtime + "/hosts/x"
        rows, complete = namespace["walk_rows"](
            ["printf", f"40000 {big}\n4 {small}\n4 {other}\n"], 20, 1024, (runtime,))
        self.assertEqual(([path for _size, path in rows], complete), ([big, other], True))
        # A path asked for by name still gets its answer.
        rows, _complete = namespace["walk_rows"](["printf", f"4 {small}\n"], 20, 1024, (small,))
        self.assertEqual(rows, [(4096, small)])

    def test_the_walk_reads_messages_in_the_c_locale(self):
        namespace = self._probe_namespace()
        with mock.patch.dict(os.environ, {"LC_ALL": "de_DE.UTF-8"}):
            rows, _complete = namespace["walk_rows"](
                ["sh", "-c", 'printf "40000000 /$LC_ALL\\n"'], 20, 1024)
        self.assertEqual(rows[0][1], "/C")

    def test_reuse_mode_reads_an_old_index_without_walking_but_keeps_the_engine(self):
        namespace = self._probe_namespace({
            "action": "observe", "thorough": False, "deep": True, "budget_seconds": 30,
            "managed_host": True, "remote_name": None, "directory_cache": "reuse"})
        self.assertFalse(namespace["FAST"])
        namespace["walk_rows"] = lambda *_args, **_kwargs: self.fail("reuse must not walk")
        namespace["directory_cache_read"] = lambda: {"mounts": {"/": {
            "created_at": time.time() - 10 * 86400, "complete": True, "rows": [[8192, "/"]]}}}
        index = namespace["directory_index"]("/", ["du"], 1024, 5, ())
        self.assertEqual((index["source"], index["stale"], index["rows"]), ("cache", True, [(8192, "/")]))
        namespace["directory_cache_read"] = lambda: None
        self.assertEqual(namespace["directory_index"]("/", ["du"], 1024, 5, ())["source"], "cache_missing")

    def test_directory_index_reuses_cache_and_reports_provenance(self):
        namespace = self._probe_namespace()
        stored = {}
        namespace["directory_cache_write"] = lambda payload: stored.update(payload) or True
        namespace["directory_cache_read"] = lambda: stored or None
        namespace["walk_rows"] = lambda *_args, **_kwargs: (
            [(4096, "/var"), (8192, "/")], True,
        )
        fresh = namespace["directory_index"]("/", ["du"], 1024, 5, ())
        self.assertEqual(fresh["source"], "scan")
        self.assertTrue(fresh["complete"])
        namespace["walk_rows"] = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("cached index must not walk the disk"),
        )
        cached = namespace["directory_index"]("/", ["du"], 1024, 5, ())
        self.assertEqual(cached["source"], "cache")
        self.assertEqual(cached["rows"], [(4096, "/var"), (8192, "/")])
        self.assertFalse(cached["stale"])

    def test_fast_mode_never_walks_and_says_the_index_is_missing(self):
        namespace = self._probe_namespace({
            "action": "observe", "thorough": False, "deep": True,
            "budget_seconds": 10, "managed_host": True,
            "remote_name": "remote-a", "directory_cache": "cache_only",
        })
        self.assertTrue(namespace["FAST"])
        namespace["directory_cache_read"] = lambda: None
        namespace["walk_rows"] = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("fast mode must not walk the disk"),
        )
        index = namespace["directory_index"]("/", ["du"], 1024, 5, ())
        self.assertEqual(index["source"], "cache_missing")
        self.assertEqual(index["rows"], [])

    def test_managed_paths_are_named_and_unmanaged_paths_are_not(self):
        namespace = self._probe_namespace()
        home = str(namespace["HOME"])
        findings, total = namespace["rank_directory_rows"](
            [
                (90, home + "/deploy-src/feature-workspace-1"),
                (50, "/srv/private-thing"),
                (200, "/"),
            ],
            "filesystem-1", "/", None, None,
        )
        names = [item["display_name"] for item in findings]
        self.assertIn("Sandbox home/deploy-src/feature-workspace-1", names)
        self.assertTrue(any(name.startswith("entry ") for name in names))
        self.assertEqual(total, 200)

    def test_engine_storage_includes_the_containerd_content_store(self):
        namespace = self._probe_namespace()
        namespace["INDEX_ROWS"].update({
            "/var/lib/containerd": 25_000_000_000,
            "/var/lib/docker/overlay2": 35_000_000_000,
        })
        namespace["Path"] = namespace["Path"]
        resources, outcomes = namespace["docker_storage_resources"](True)
        stores = {
            item["display_name"]: item["size_bytes"] for item in resources
        }
        self.assertEqual(
            stores.get("containerd content store"), 25_000_000_000,
        )
        self.assertEqual(outcomes[0]["category"], "docker_storage")

class TestHostMemoryRemoteTransport(unittest.TestCase):
    def test_control_transport_has_no_ssh_fallback(self):
        from sandbox.core import _remote
        payload={"action":"host_memory_status","remote_name":"fixture","budget_seconds":15}
        response={"resource_schema":1,"host_memory_schema":1,"transport":"control","service":{},"result":{}}
        with mock.patch.object(_remote,"_remote_control_request",return_value=response) as request:
            self.assertIs(_remote.remote_host_memory_request({},payload),response)
        self.assertEqual(request.call_args.args[1],"/resources")

    def test_transport_rejects_arbitrary_input_before_control(self):
        from sandbox.core import _remote
        with mock.patch.object(_remote,"_remote_control_request") as request:
            with self.assertRaises(Exception):
                _remote.remote_host_memory_request({}, {"action":"host_memory_status","remote_name":"fixture","path":"/tmp/x"})
        request.assert_not_called()

    def test_transport_rejects_non_canonical_apply_before_control(self):
        from sandbox.core import _remote
        plan = {"plan_id":"a"*64, "operation":"enable", "target_identity":"host",
                "service_ownership_marker":"a"*24, "runtime_revision":"b"*24,
                "expires_at":"2026-08-30T12:15:00Z", "observation_digest":"b"*64,
                "effective_policy":{"size_gib":99}, "intended_artifact_digests":[],
                "rollback_scope":[]}
        payloads = [
            {"action":"host_memory_apply","remote_name":"fixture","operation_id":"c"*64,
             "plan":plan,"confirmed":True,"budget_seconds":15},
            {"action":"host_memory_apply","remote_name":"fixture","operation_id":"c"*64,
             "plan":{k: v for k, v in plan.items() if k != "rollback_scope"},
             "confirmed":True,"budget_seconds":15},
            {"action":"host_memory_apply","remote_name":"fixture","operation_id":"c"*64,
             "plan":{**plan,"effective_policy":{"size_gib":4}},"confirmed":True,
             "budget_seconds":15,"size_gib":8},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                with mock.patch.object(_remote,"_remote_control_request") as request:
                    with self.assertRaises(Exception):
                        _remote.remote_host_memory_request({}, payload)
                request.assert_not_called()


    def test_transport_rejects_arbitrary_actions_and_unknown_fields(self):
        from sandbox.core import _remote
        with mock.patch.object(_remote, "_remote_control_request") as request:
            for bad_action in ["host_memory_destroy", "host_memory_exec", "rm_rf"]:
                with self.assertRaises(Exception):
                    _remote.remote_host_memory_request({}, {"action": bad_action, "remote_name": "fixture", "budget_seconds": 15})
        request.assert_not_called()

if __name__ == "__main__":
    unittest.main()


class TestThoroughProbeBudget(unittest.TestCase):
    """Feedback e3d8c553: slow host du starved the managed categories."""

    def test_managed_paths_finish_before_slow_host_breakdown(self):
        import os
        import sys
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "sandbox"
            for name in ("alpha-workspace-one", "beta"):
                tree = home / "deploy-src" / name
                tree.mkdir(parents=True)
                (tree / "file.bin").write_bytes(b"x" * 65536)
            (home / "runtime" / "dl-cache").mkdir(parents=True)
            fake_bin = Path(temp) / "bin"
            fake_bin.mkdir()
            # An elevated du over a huge engine store: never finishes in budget.
            for tool, body in (("sudo", "sleep 60"), ("docker", "exit 1")):
                script = fake_bin / tool
                script.write_text("#!/bin/sh\n" + body + "\n")
                script.chmod(0o755)
            program = _program({
                "action": "observe", "thorough": True, "deep": False,
                "budget_seconds": 3.5, "managed_host": True,
                "remote_name": "remote-a",
            })
            env = synthetic_environment({
                "SANDBOX_HOME": str(home),
                "PATH": os.pathsep.join((str(fake_bin), "/opt/homebrew/bin",
                                         "/usr/local/bin", "/usr/bin", "/bin")),
            })
            started = time.monotonic()
            # Over stdin, as the adapter ships it: Linux caps one argv string at 128 KiB.
            completed = subprocess.run(
                [sys.executable, "-"], input=program, capture_output=True, text=True,
                env=env, timeout=60,
            )
            elapsed = time.monotonic() - started
        final = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(final.get("stage"), "final")
        self.assertLess(elapsed, 5)
        outcomes = {item["category"]: item for item in final["category_outcomes"]}
        self.assertEqual(outcomes["deploy_worktrees"]["status"], "complete")
        self.assertEqual(outcomes["sandbox_runtime"]["status"], "complete")
        worktrees = [item for item in final["resources"] if item["kind"] == "worktree"]
        self.assertEqual(len(worktrees), 2)
        self.assertTrue(all(item["size_state"] == "measured" for item in worktrees))
        host = outcomes["host_filesystem"]
        self.assertEqual(host["status"], "timed_out")
        self.assertEqual(host["reason"], "probe_budget_exhausted")
        self.assertIn("--remote remote-a", host["next_step"])
        self.assertIn("--refresh", host["next_step"])

    def test_a_container_removed_during_inspect_keeps_the_engine_inventory_complete(self):
        """xspeed-dev, 2026-11-22: CI containers come and go, so one inspect
        batch missed an object and every workspace became UNKNOWN."""
        import json as json_module
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "sandbox"
            (home / "runtime").mkdir(parents=True)
            namespace = self._scan_namespace(home, {
                "action": "observe", "thorough": False, "budget_seconds": 20,
            })
            listing = {"ps": ["aaa111", "bbb222", "ccc333"]}
            def run(argv, timeout):
                if argv[:2] == ["docker", "ps"]:
                    return 0, "\n".join(listing["ps"]), ""
                if argv[:2] == ["docker", "inspect"]:
                    ids = [item for item in argv[2:] if not item.startswith("-")]
                    rows = [{"Id": item + "f" * 52, "Name": "/" + item} for item in ids
                            if item not in listing.get("gone", ())]
                    err = "Error: No such object: bbb222" if len(rows) < len(ids) else ""
                    return (1 if err else 0), json_module.dumps(rows), err
                if argv[:2] == ["docker", "buildx"]:
                    return 0, "", ""
                return 0, "", ""
            namespace["run"] = run
            listing["gone"] = {"bbb222"}
            inventory, outcomes = namespace["docker_inventory"]()
            status = {item["category"]: item["status"] for item in outcomes}
            self.assertEqual(status["docker_containers"], "complete")
            self.assertEqual(len(inventory["containers"]), 2)

            # Any other inspect failure still marks the inventory incomplete.
            def failing(argv, timeout):
                if argv[:2] == ["docker", "inspect"]:
                    return 1, "[]", "Error response from daemon: context deadline exceeded"
                return run(argv, timeout)
            namespace["run"] = failing
            _inventory, outcomes = namespace["docker_inventory"]()
            status = {item["category"]: item["status"] for item in outcomes}
            self.assertNotEqual(status["docker_containers"], "complete")

    def _scan_namespace(self, home, request):
        import io
        import os
        from contextlib import redirect_stdout
        source = _program(request).split("\nACTIONS = {", 1)[0]
        namespace = {}
        with mock.patch.dict(os.environ, {"SANDBOX_HOME": str(home)}), \
                redirect_stdout(io.StringIO()):
            exec(source, namespace)
        return namespace

    def test_unreadable_docker_root_is_present_and_category_failures_are_isolated(self):
        """A root-only /var/lib/docker crashed the scan and lost every category."""
        import io
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "sandbox"
            (home / "deploy-src" / "beta").mkdir(parents=True)
            (home / "runtime").mkdir(parents=True)
            namespace = self._scan_namespace(home, {
                "action": "observe", "thorough": True, "deep": False,
                "budget_seconds": 20, "managed_host": True,
                "remote_name": "remote-a",
            })

            class Unreadable:
                def exists(self):
                    raise PermissionError(13, "Permission denied")
            self.assertTrue(namespace["path_present"](Unreadable()))

            def crash(_thorough):
                raise PermissionError(13, "Permission denied")
            namespace["docker_storage_resources"] = crash
            namespace["docker_inventory"] = lambda: ({
                "containers": [], "volumes": [], "networks": [], "images": [],
                "build_cache": [],
            }, [{"category": "docker_networks", "status": "complete"}])
            namespace["run"] = lambda argv, timeout: (127, "", "unavailable")
            with redirect_stdout(io.StringIO()):
                result = namespace["scan"]()
        outcomes = {item["category"]: item for item in result["category_outcomes"]}
        self.assertEqual(outcomes["docker_storage"]["status"], "unavailable")
        self.assertEqual(outcomes["docker_storage"]["reason"], "category_failure_isolated")
        self.assertIn("next_step", outcomes["docker_storage"])
        for kept in ("docker_networks", "host_filesystem", "deploy_worktrees",
                     "sandbox_runtime", "job_artifacts"):
            self.assertIn(kept, outcomes)
        self.assertTrue(any(item["kind"] == "worktree" for item in result["resources"]))

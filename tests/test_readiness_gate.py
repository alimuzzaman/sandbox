"""The submission gate refuses before any transfer (spec 063 US2, T019)."""
import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sandbox.jobs.models import JobSubmission, SourceIdentity  # noqa: E402
from sandbox.readiness import check, gate  # noqa: E402
from sandbox.readiness.errors import RemoteNotReadyError  # noqa: E402
from sandbox.transports.remote_jobs import RemoteJobTransport  # noqa: E402
from sandbox.jobs.acceptance import CONTRACT as ACCEPTANCE_CONTRACT  # noqa: E402
from tests.test_readiness import REMOTE, REVISION, _probes, _target  # noqa: E402

# What _execution_remote requires of a remote before the readiness gate runs.
# job.source-content.v1 keeps an unjoined fake from needing a control probe.
_EXECUTION_CAPABILITIES = ("job.exec", "job.execution-policy.v1", ACCEPTANCE_CONTRACT,
                           "job.source-content.v1")


class _Counting:
    """Counts fresh checks: every fresh run probes reachability once."""

    def __init__(self, returncode=0):
        self.calls = 0
        self.returncode = returncode

    def __call__(self, _remote, _command, timeout=None):
        self.calls += 1
        return subprocess.CompletedProcess([], self.returncode, "", "")


class GateTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def probes(self, **overrides):
        return _probes(self.home, **overrides)

    def test_first_not_ready_row_refuses_with_no_bytes_transferred(self):
        refused = lambda *_a, **_k: subprocess.CompletedProcess([], 255, "", "")  # noqa: E731
        with self.assertRaises(RemoteNotReadyError) as caught:
            gate.require_ready("/work/project", "vps", probes=self.probes(ssh_run=refused))
        error = caught.exception
        self.assertEqual(error.code, "remote_not_ready_reachability")
        self.assertEqual(error.detail["bytes_transferred"], 0)
        self.assertEqual(error.detail["remedy"], "./sb remote list")
        payload = error.to_payload()
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["side_effects"],
                         {"staging_started": False, "bytes_transferred": 0})

    def test_unknown_and_not_applicable_never_refuse(self):
        unknown = lambda _remote: None  # noqa: E731
        proof = gate.require_ready("/work/project", "vps",
                                   probes=self.probes(service_status=unknown))
        states = {item["aspect"]: item["state"] for item in proof["rows"]}
        self.assertEqual(states["runtime_compatibility"], "unknown")
        self.assertEqual(states["handoff"], "unknown")
        local = gate.require_ready("/work/project", None, probes=self.probes(
            resolve=lambda _p, _r: _target(kind="local", selection="local")))
        self.assertEqual({item["state"] for item in local["rows"]}, {"not_applicable"})

    def test_fresh_all_ready_proof_is_reused_for_the_same_project_only(self):
        counter = _Counting()
        probes = self.probes(ssh_run=counter)
        gate.require_ready("/work/project", "vps", probes=probes)
        first = counter.calls
        proof = gate.require_ready("/work/project", "vps", probes=probes)
        self.assertEqual(counter.calls, first)
        self.assertEqual(proof["remote_selection"], "explicit")

        other = _target()
        other.sources = {**other.sources, "identity": "other-project"}
        gate.require_ready("/work/other", "vps",
                           probes=self.probes(ssh_run=counter, resolve=lambda _p, _r: other))
        self.assertGreater(counter.calls, first)

    def test_not_ready_proof_is_never_reused(self):
        counter = _Counting(returncode=255)
        probes = self.probes(ssh_run=counter)
        for _ in range(2):
            with self.assertRaises(RemoteNotReadyError):
                gate.require_ready("/work/project", "vps", probes=probes)
        self.assertGreaterEqual(counter.calls, 2)

    def test_expired_proof_is_rechecked(self):
        counter = _Counting()
        now = [1000.0]
        probes = self.probes(ssh_run=counter, clock=lambda: now[0])
        gate.require_ready("/work/project", "vps", probes=probes)
        first = counter.calls
        now[0] += check.REUSE_SECONDS
        gate.require_ready("/work/project", "vps", probes=probes)
        self.assertGreater(counter.calls, first)

    def test_revision_change_is_rechecked(self):
        counter = _Counting()
        gate.require_ready("/work/project", "vps", probes=self.probes(ssh_run=counter))
        first = counter.calls
        migrated = {**REMOTE, "mcp_service": {"runtime_revision": "b" * 24}}
        gate.require_ready("/work/project", "vps", probes=self.probes(
            ssh_run=counter, remote_lookup=lambda _name: migrated))
        self.assertGreater(counter.calls, first)

    def test_invalidation_forces_a_recheck(self):
        # Same-revision migrate, provision, up and range assign all invalidate.
        counter = _Counting()
        probes = self.probes(ssh_run=counter)
        gate.require_ready("/work/project", "vps", probes=probes)
        first = counter.calls
        self.assertEqual(check.invalidate("vps", Path(self.home)), 1)
        gate.require_ready("/work/project", "vps", probes=probes)
        self.assertGreater(counter.calls, first)

    def test_transport_refuses_before_deploy(self):
        def never(*_args, **_kwargs):
            self.fail("nothing may be transferred after a not_ready row")

        def not_ready(_root, _remote, *_submission):
            raise RemoteNotReadyError({"aspect": "capacity", "state": "not_ready",
                                       "reason": "missing_pool_evidence",
                                       "remedy": "./sb remote network-range propose vps"},
                                      remote="vps")
        transport = RemoteJobTransport(
            deploy=never, ssh_run=never, readiness=not_ready,
            remote_lookup=lambda _name: {"provisioned": True,
                                         "capabilities": list(_EXECUTION_CAPABILITIES)})
        submission = JobSubmission("test", "/project", "project:remote", "remote", "unit",
                                   ("echo", "x"), 60, SourceIdentity("caller"),
                                   remote_name="vps", workspace_mode="isolated")
        for kind, submit in (("single", lambda: transport.submit(submission)),
                             ("matrix", lambda: transport.submit_many([submission]))):
            with self.subTest(kind=kind), self.assertRaises(RemoteNotReadyError) as caught:
                submit()
            self.assertEqual(caught.exception.code, "remote_not_ready_capacity")

    def test_capability_control_call_is_the_only_remote_call_before_readiness(self):
        """`job-capabilities` is a read-only control call, not a transfer: the
        transport may make it before the gate, and nothing else."""
        def never(*_args, **_kwargs):
            self.fail("nothing may be transferred after a not_ready row")

        def not_ready(_root, _remote, *_submission):
            raise RemoteNotReadyError(_ROW, remote="vps")
        marker, revision = "a" * 24, "b" * 24
        transport = RemoteJobTransport(
            deploy=never, ssh_run=never, readiness=not_ready,
            remote_lookup=lambda _name: {
                "provisioned": True, "capabilities": list(_EXECUTION_CAPABILITIES[:3]),
                "mcp_service": {"ownership_marker": marker, "runtime_revision": revision}})
        controls = []

        def control(name, argv, *, timeout=25):
            controls.append((name, list(argv)))
            return {"ok": True, "schema_version": 1, "capabilities": list(_EXECUTION_CAPABILITIES),
                    "ownership_marker": marker, "runtime_revision": revision}
        transport.control = control
        submission = JobSubmission("test", "/project", "project:remote", "remote", "unit",
                                   ("echo", "x"), 60, SourceIdentity("caller"),
                                   remote_name="vps", workspace_mode="isolated")
        with self.assertRaises(RemoteNotReadyError):
            transport.submit(submission)
        self.assertEqual(controls, [("vps", ["job-capabilities"])])


def _calls_named(node, name):
    return [item for item in ast.walk(node) if isinstance(item, ast.Call)
            and getattr(item.func, "id", getattr(item.func, "attr", None)) == name]


class SubmissionSiteTests(unittest.TestCase):
    """Every function that constructs a transport and submits through it
    passes the gate; control-only constructions (status, retry) do not."""

    def test_every_submitting_transport_passes_readiness(self):
        files = list((ROOT / "sandbox").rglob("*.py")) + \
            list((ROOT / "mcp" / "wp-server").rglob("*.py"))
        submitting = 0
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                submits = [call for call in ast.walk(function) if isinstance(call, ast.Call)
                           and isinstance(call.func, ast.Attribute)
                           and call.func.attr in {"submit", "submit_many"}]
                for construction in _calls_named(function, "RemoteJobTransport"):
                    if not submits:
                        continue
                    submitting += 1
                    with self.subTest(path=str(path.relative_to(ROOT)),
                                      line=construction.lineno):
                        self.assertIn("readiness", [k.arg for k in construction.keywords])
        self.assertGreaterEqual(submitting, 10)

    def test_mcp_run_tests_factory_passes_readiness(self):
        tree = ast.parse((ROOT / "mcp" / "wp-server" / "tools" / "wp.py").read_text())
        factory = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
                       and node.name == "_remote_job_transport")
        (construction,) = _calls_named(factory, "RemoteJobTransport")
        self.assertIn("readiness", [k.arg for k in construction.keywords])

    def test_ensure_remote_checks_readiness_before_deploying(self):
        source = (ROOT / "sandbox" / "commands" / "lifecycle.py").read_text()
        tree = ast.parse(source)
        function = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
                        and node.name == "_remote_lifecycle")
        (gate_call,) = _calls_named(function, "require_ready")
        (deploy_call,) = _calls_named(function, "deploy_exact_working_tree")
        (legacy_guard,) = _calls_named(function, "_remote_ensure_reachability")
        self.assertLess(gate_call.lineno, deploy_call.lineno)
        # The gate answers an unreachable remote before the legacy guard does.
        self.assertLess(gate_call.lineno, legacy_guard.lineno)


class CliEnvelopeTests(unittest.TestCase):
    def test_remote_readiness_json_envelope(self):
        import contextlib
        import io
        from types import SimpleNamespace
        from unittest.mock import patch

        from sandbox.commands import remote as remote_cmd
        data = {"remote": "vps", "remote_selection": "explicit", "rows": [],
                "installed_runtime_revision": REVISION, "taken_at": 1, "reusable_until": 301}
        out = io.StringIO()
        with patch.object(check, "run", return_value=data), contextlib.redirect_stdout(out):
            remote_cmd._cmd_readiness(SimpleNamespace(name="vps", project_dir="/p"), True)
        payload = json.loads(out.getvalue())
        self.assertEqual((payload["ok"], payload["action"], payload["data"]),
                         (True, "readiness", data))



_ROW = {"aspect": "capacity", "state": "not_ready", "reason": "missing_pool_evidence",
        "remedy": "./sb remote network-range propose vps"}


class RefusalEnvelopeTests(unittest.TestCase):
    """The refusal is an admission refusal, so every caller that already
    returns an admission envelope returns this one unchanged."""

    def test_refusal_is_an_admission_refusal_with_its_remedy(self):
        from sandbox.transports.remote_jobs import RemoteJobAdmissionError
        error = RemoteNotReadyError(_ROW, remote="vps")
        self.assertIsInstance(error, RemoteJobAdmissionError)
        payload = error.to_payload()
        self.assertEqual((payload["code"], payload["status"], payload["remedy"]),
                         ("remote_not_ready_capacity", "blocked",
                          "./sb remote network-range propose vps"))
        self.assertEqual(payload["detail"]["reason"], "missing_pool_evidence")
        self.assertEqual(payload["side_effects"]["bytes_transferred"], 0)

    def test_cli_edge_renders_json_and_human_remedy(self):
        import contextlib
        import io
        from types import SimpleNamespace

        from sandbox import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli._dispatch_remote_admission_error(
                RemoteNotReadyError(_ROW, remote="vps"), SimpleNamespace(json=True))
        self.assertEqual(json.loads(out.getvalue())["code"], "remote_not_ready_capacity")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            cli._dispatch_remote_admission_error(
                RemoteNotReadyError(_ROW, remote="vps"), SimpleNamespace(json=False))
        self.assertIn("Remedy: ./sb remote network-range propose vps", err.getvalue())
        self.assertNotIn("docker-pool", err.getvalue())

    def test_test_command_human_failure_names_the_remedy(self):
        import contextlib
        import io
        from types import SimpleNamespace

        from sandbox.commands import jobs_runtime
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            jobs_runtime._remote_job_transport_failure(
                RemoteNotReadyError(_ROW, remote="vps"),
                SimpleNamespace(remote="vps", json=False), "test")
        self.assertIn("Nothing was transferred", err.getvalue())
        self.assertIn("./sb remote network-range propose vps", err.getvalue())

    def test_mcp_wrappers_pass_a_blocked_envelope_through(self):
        for name in ("e2e.py", "ci.py"):
            source = (ROOT / "mcp" / "wp-server" / "tools" / name).read_text()
            with self.subTest(tool=name):
                self.assertIn('.get("status") == "blocked"', source)


class FenceAndDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def test_check_in_flight_across_an_invalidation_is_never_reused(self):
        home = Path(self.home)
        check.invalidate("vps", home)  # an earlier generation exists

        def migrate_during_probe(_remote, _command, timeout=None):
            check.invalidate("vps", home)  # a same-revision migrate lands now
            return subprocess.CompletedProcess([], 0, "", "")
        probes = _probes(self.home, ssh_run=migrate_during_probe)
        check.run("/work/project", "vps", probes=probes)
        self.assertIsNone(check.reusable("vps", "project-identity", probes=_probes(self.home)))
        # A check that starts after the invalidation is reusable again.
        check.run("/work/project", "vps", probes=_probes(self.home))
        self.assertIsNotNone(check.reusable("vps", "project-identity",
                                            probes=_probes(self.home)))

    def test_process_exits_at_the_deadline_with_a_probe_still_running(self):
        import time

        from tests.subprocess_support import synthetic_environment
        program = (
            "import sys, threading; sys.path.insert(0, sys.argv[1]); "
            "from sandbox.readiness import check; "
            "from tests.test_readiness import _probes; "
            "check.DEADLINE_SECONDS = 0.5; "
            "hang = lambda *_a, **_k: threading.Event().wait(30); "
            "result = check.run('/work/project', 'vps', probes=_probes(sys.argv[2], "
            "capacity_decision=lambda _r, *, remote_name: hang())); "
            "print([r['state'] for r in result['rows'] if r['aspect'] == 'capacity'][0])"
        )
        started = time.monotonic()
        completed = subprocess.run(
            [sys.executable, "-c", program, str(ROOT), self.home],
            capture_output=True, text=True, timeout=25, cwd=str(ROOT),
            env=synthetic_environment({"PYTHONPATH": str(ROOT)}))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "unknown")
        self.assertLess(time.monotonic() - started, 15)


class HandoffIsolationTests(unittest.TestCase):
    def test_exec_for_another_project_records_nothing(self):
        home = Path(tempfile.mkdtemp())
        proof = check.run("/work/project", "vps", probes=_probes(home), full=True)
        check.record_ensure("vps", "other-project", home=home, proof=proof)
        self.assertFalse(check.record_exec("vps", "project-identity", home=home, proof=proof))
        self.assertFalse((check.readiness_dir(home, "vps") / "handoff.json").exists())


def _ok_ssh(*_args, **_kwargs):
    return subprocess.CompletedProcess([], 0, "", "")


class RoundTwoTests(unittest.TestCase):
    """Merge-gate round 2: slow proposals, no-instance ownership, ensure's
    envelope, async MCP launches and assignment invalidation."""

    def setUp(self):
        self.home = tempfile.mkdtemp()

    def test_completed_capacity_refusal_survives_slow_proposal(self):
        import threading
        from unittest.mock import patch
        release = threading.Event()
        missing = lambda _r, *, remote_name: {  # noqa: E731
            "ok": False, "evidence": {"reason": "missing_pool_evidence"}}

        def slow_proposal(_remote):
            release.wait(5)
            return None
        try:
            with patch.object(check, "DEADLINE_SECONDS", 0.3):
                proof = gate.require_ready("/work/project", "vps", probes=_probes(
                    self.home, capacity_decision=missing, propose=slow_proposal))
        finally:
            release.set()
        # The completed row is kept (not replaced by a timeout); missing pool
        # evidence is unknown and does not refuse (audit finding 9).
        found = {item["aspect"]: item for item in proof["rows"]}
        self.assertEqual((found["capacity"]["state"], found["capacity"]["reason"]),
                         ("unknown", "missing_pool_evidence"))

    def test_exhausted_capacity_still_refuses(self):
        exhausted = lambda _r, *, remote_name: {  # noqa: E731
            "ok": False, "code": "docker_network_subnet_exhausted"}
        with self.assertRaises(RemoteNotReadyError) as caught:
            gate.require_ready("/work/project", "vps", probes=_probes(
                self.home, capacity_decision=exhausted))
        self.assertEqual(caught.exception.code, "remote_not_ready_capacity")

    def test_ownership_not_applicable_after_failed_ensure_or_instance_delete(self):
        # A workspace directory may outlive its instance; only the remote's
        # registered instance inventory decides.
        from sandbox.readiness import rows
        target = _target()
        target.workspace_label = "default"
        result = check.run("/work/project", "vps", probes=_probes(
            self.home, resolve=lambda _p, _r: target,
            instance_present=lambda _remote, _target: False))
        found = {item["aspect"]: item for item in result["rows"]}
        self.assertEqual((found["ownership_repair"]["state"], found["ownership_repair"]["reason"]),
                         ("not_applicable", "no_instance"))
        helper_missing = lambda *_a, **_k: subprocess.CompletedProcess([], 1, "", "")  # noqa: E731
        self.assertEqual(rows.ownership_repair(helper_missing, {}, "vps", "/x/sb",
                                               instance=lambda: False)["state"],
                         "not_applicable")
        self.assertEqual(rows.ownership_repair(_ok_ssh, {}, "vps", "/x/sb",
                                               instance=lambda: True)["state"], "ready")

        def unreadable():
            raise RuntimeError("could not list remote Sandbox instances")
        self.assertEqual(rows.ownership_repair(helper_missing, {}, "vps", "/x/sb",
                                               instance=unreadable)["reason"],
                         "repair_helper_missing")

    def test_workspace_resolution_shares_the_readiness_deadline(self):
        import threading
        import time
        from unittest.mock import patch
        release = threading.Event()
        target = _target()
        target.workspace_label = "default"

        def slow_inventory(_remote, _target):
            release.wait(5)
            return True

        def hang(_remote, *, remote_name):
            release.wait(5)
            return {"ok": True}
        started = time.monotonic()
        try:
            with patch.object(check, "DEADLINE_SECONDS", 0.5):
                result = check.run("/work/project", "vps", probes=_probes(
                    self.home, resolve=lambda _p, _r: target, capacity_decision=hang,
                    instance_present=slow_inventory))
        finally:
            release.set()
        self.assertLess(time.monotonic() - started, 2)
        found = {item["aspect"]: item for item in result["rows"]}
        self.assertEqual(found["ownership_repair"]["probe_state"], "timeout")

    def test_remote_ensure_and_tests_preserve_explicit_config_selection(self):
        # The caller resolved with its --config-file; the gate must not
        # resolve again (which would lose the selection).
        def no_resolution(_project, _remote):
            self.fail("the gate re-resolved a target the caller already resolved")
        target = _target()
        proof = gate.require_ready("/work/project", "vps", target=target,
                                   probes=_probes(self.home, resolve=no_resolution))
        self.assertEqual(proof["remote"], "vps")
        submission = JobSubmission("test", "/work/project", "project-identity", "remote",
                                   "unit", ("echo", "x"), 60, SourceIdentity("caller"),
                                   remote_name="vps", workspace_mode="isolated")
        proof = gate.require_ready("/work/project", "vps", submission,
                                   probes=_probes(self.home, resolve=no_resolution))
        self.assertEqual(proof["project"], "project-identity")

    def test_exec_revision_a_cannot_record_handoff_for_revision_b(self):
        home = Path(self.home)
        proof_a = check.run("/work/project", "vps", probes=_probes(self.home), full=True)
        check.record_ensure("vps", "project-identity", home=home, proof=proof_a)
        # A migrate lands between the exec's gate and its completion.
        check.invalidate("vps", home)
        migrated = {**_probes(self.home).__dict__}
        migrated["service_status"] = lambda _remote: {
            "installed_runtime_revision": "b" * 24,
            "compatibility": {"ok": True, "state": "compatible"}}
        proof_b = check.run("/work/project", "vps", probes=check.Probes(**migrated), full=True)
        self.assertFalse(check.record_exec("vps", "project-identity", home=home, proof=proof_a))
        self.assertFalse(check.record_exec("vps", "project-identity", home=home, proof=proof_b))
        self.assertFalse((check.readiness_dir(home, "vps") / "handoff.json").exists())

    def test_ensure_returns_the_blocked_envelope_and_prints_the_remedy(self):
        import contextlib
        import io
        from types import SimpleNamespace
        from unittest.mock import patch

        from sandbox.commands import instances_cmd, lifecycle
        target = SimpleNamespace(kind="remote", remote_name="vps", project_root="/work/p",
                                 remote={"name": "vps"}, workspace_label="default",
                                 sources={})

        def refuse(_root, _remote, *_args, **_kwargs):
            raise RemoteNotReadyError(_ROW, remote="vps")
        service = SimpleNamespace(resolve=lambda _request: target)
        with patch("sandbox.application.context.durable_job_dependencies",
                   return_value={"target_service": service}), \
                patch("sandbox.readiness.gate.require_ready", refuse), \
                patch.object(lifecycle, "_remote_ensure_reachability",
                             side_effect=AssertionError("gate runs first")):
            result = self._ensure_result(lifecycle, target)
        self.assertEqual((result["ok"], result["status"], result["code"]),
                         (False, "blocked", "remote_not_ready_capacity"))
        self.assertEqual(result["error"]["code"], "remote_not_ready_capacity")
        self.assertEqual(result["side_effects"]["bytes_transferred"], 0)

        err = io.StringIO()
        args = SimpleNamespace(local=False, json=False, workspace=None, label="default")
        with patch.object(lifecycle, "_remote_lifecycle", return_value=result), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit):
            instances_cmd.cmd_ensure({}, args)
        self.assertIn("Remedy: ./sb remote network-range propose vps", err.getvalue())

    def _ensure_result(self, lifecycle, target):
        """Drive _remote_lifecycle's ensure branch with resolution patched out."""
        from types import SimpleNamespace
        from unittest.mock import patch
        args = SimpleNamespace(project_dir="/work/p", remote="vps", local=False,
                               workspace=None, label=None, json=True)
        with patch.object(lifecycle, "_target_is_remote", return_value=True):
            return lifecycle._remote_lifecycle({}, args, "ensure")

    def test_async_mcp_launches_return_a_fast_refusal(self):
        import importlib.util
        from types import SimpleNamespace
        from unittest.mock import patch
        envelope = RemoteNotReadyError(_ROW, remote="vps").to_payload()
        completed = subprocess.CompletedProcess([], 1, json.dumps(envelope) + "\n", "")
        # The tool modules import the MCP app; a stub keeps this off the MCP venv.
        app = SimpleNamespace(
            SANDBOX_ROOT=ROOT, _require_project_capability=lambda *_a, **_k: None,
            _safe_json=lambda line: json.loads(line),
            mcp=SimpleNamespace(tool=lambda *_a, **_k: (lambda function: function)))
        calls = {
            "ci": lambda m: m.ci_run(project_dir="/work/p", workflow="ci.yml",
                                     async_=True, remote="vps"),
            "e2e": lambda m: m.run_e2e(project_dir="/work/p", async_=True, remote="vps"),
        }
        for name, call in calls.items():
            with self.subTest(tool=name), patch.dict(sys.modules, {"app": app}):
                path = ROOT / "mcp" / "wp-server" / "tools" / f"{name}.py"
                spec = importlib.util.spec_from_file_location(f"_readiness_{name}", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                self.assertGreater(module.ASYNC_LAUNCH_SECONDS, check.DEADLINE_SECONDS)
                with patch.object(module.subprocess, "run", return_value=completed):
                    result = call(module)
                self.assertEqual((result["status"], result["code"], result["remedy"]),
                                 ("blocked", "remote_not_ready_capacity",
                                  "./sb remote network-range propose vps"))

    def test_assign_invalidates_when_followup_inventory_fails(self):
        import contextlib
        import io
        from types import SimpleNamespace
        from unittest.mock import patch

        from sandbox.commands import remote as remote_cmd
        from sandbox.remote_network import store as range_store
        from sandbox.remote_network.ranges import RangeError

        class Store:
            def __init__(self, *_a, **_k):
                pass

            def assign(self, *_a, **_k):
                return {"status": "assigned"}

            def list(self):
                raise RangeError("range_inventory_unknown", "inventory failed")
        invalidated = []
        args = SimpleNamespace(name="assign", ssh_url="vps", cidr="10.80.0.0/16",
                               subnet_prefix=24, confirm=True)
        with patch.object(remote_cmd.sr, "get_remote", return_value={"name": "vps"}), \
                patch.object(range_store, "RangeStore", Store), \
                patch.object(remote_cmd, "_installed_protocol", return_value=3), \
                patch.object(remote_cmd, "_invalidate_readiness",
                             lambda name, before=False: invalidated.append((name, before))), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            remote_cmd._cmd_network_range(args, True)
        self.assertEqual(invalidated, [("vps", True), ("vps", False)])


class EntryPointRefusalTests(unittest.TestCase):
    """The real submission paths, driven through the real transport: a
    readiness refusal escapes before any deploy, so the CLI's admission
    dispatcher (tested above) renders it."""

    def _patches(self):
        from contextlib import ExitStack
        from unittest.mock import patch

        from sandbox.core import _remote

        def refuse(*_args, **_kwargs):
            raise RemoteNotReadyError(_ROW, remote="vps")

        def never(*_args, **_kwargs):
            raise AssertionError("nothing may be deployed after a refusal")
        stack = ExitStack()
        stack.enter_context(patch("sandbox.readiness.gate.require_ready", refuse))
        stack.enter_context(patch.object(_remote, "deploy_exact_working_tree", never))
        stack.enter_context(patch.object(_remote, "get_remote", return_value={
            "provisioned": True, "capabilities": list(_EXECUTION_CAPABILITIES)}))
        return stack

    def _submission(self):
        return JobSubmission("test", "/work/project", "project-identity", "remote", "ci",
                             ("echo", "x"), 60, SourceIdentity("caller"),
                             remote_name="vps", workspace_mode="isolated")

    def test_ci_remote_run_refuses_before_transfer(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from sandbox.commands import ci
        target = SimpleNamespace(kind="remote", remote_name="vps", workspace_label="ci")
        with self._patches(), patch.object(ci, "_remote_ci_submissions",
                                           return_value=[self._submission()]), \
                self.assertRaises(RemoteNotReadyError) as caught:
            ci._run_remote_ci(target, "/work/project", Path("ci.yml"), {}, SimpleNamespace(),
                              as_json=True)
        self.assertEqual(caught.exception.code, "remote_not_ready_capacity")

    def test_e2e_remote_run_refuses_before_transfer(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from sandbox.commands import e2e
        root = tempfile.mkdtemp()
        target = SimpleNamespace(kind="remote", remote_name="vps", workspace_label="e2e")
        core = SimpleNamespace(load_project_config=lambda _pd: {"root": root},
                               ConfigError=ValueError)
        service = SimpleNamespace(resolve=lambda _request: target)
        args = SimpleNamespace(project_dir=root, remote="vps", local=False, workspace=None,
                               json=True, timeout=60, workers=1, playwright_config=None)
        with self._patches(), patch.object(e2e, "_core", return_value=core), \
                patch.object(e2e, "_find_playwright_config",
                             return_value=Path(root) / "playwright.config.ts"), \
                patch("sandbox.application.context.durable_job_dependencies",
                      return_value={"target_service": service}), \
                patch.object(e2e, "_remote_shard_submissions",
                             return_value=[self._submission()]), \
                self.assertRaises(RemoteNotReadyError) as caught:
            e2e.cmd_e2e({}, args)
        self.assertEqual(caught.exception.code, "remote_not_ready_capacity")


class RoundFourTests(unittest.TestCase):
    """Merge-gate round 4: project-scoped instance lookup, registration
    refusals before transport construction, integrated handoff recording."""

    def setUp(self):
        self.home = tempfile.mkdtemp()

    def test_default_ownership_probe_finds_registered_project_instances(self):
        # Remote names are derived and truncated (24 chars), so the probe must
        # ask the registry by project, never by a predicted name.
        target = SimpleNamespace(project_root="/work/project", workspace_label="qa-branch")
        listed = []

        def instances(_remote, target_path=None):
            listed.append(target_path)
            return [{"name": "project-qa-branch-3", "label": "default"}]

        def ssh(code):
            return lambda *_a, **_k: subprocess.CompletedProcess([], code, "", "")
        present = check.project_instance_present(
            {}, target, ssh_run=ssh(0), workspace_path=lambda _r, _root, label: f"/r/ws-{label}",
            list_instances=instances)
        self.assertIs(present, True)
        self.assertEqual(listed, ["/r/ws-qa-branch"])
        self.assertIs(check.project_instance_present(
            {}, target, ssh_run=ssh(0), workspace_path=lambda *_a: "/r/ws",
            list_instances=lambda _r, target_path=None: []), False)
        self.assertIs(check.project_instance_present(
            {}, target, ssh_run=ssh(1), workspace_path=lambda *_a: "/r/ws",
            list_instances=instances), False)
        self.assertIsNone(check.project_instance_present(
            {}, target, ssh_run=ssh(255), workspace_path=lambda *_a: "/r/ws",
            list_instances=instances))

        resolved = _target()
        resolved.workspace_label = "qa-branch"
        result = check.run("/work/project", "vps", probes=_probes(
            self.home, resolve=lambda _p, _r: resolved,
            instance_present=lambda remote, t: check.project_instance_present(
                remote, t, ssh_run=ssh(0), workspace_path=lambda *_a: "/r/ws",
                list_instances=instances)))
        found = {item["aspect"]: item for item in result["rows"]}
        self.assertEqual(found["ownership_repair"]["state"], "ready")

    def test_registration_failure_returns_blocked_on_remote_entrypoints(self):
        from unittest.mock import patch

        from sandbox.application.target_service import TargetResolutionError
        from sandbox.commands import e2e, lifecycle
        from sandbox.readiness.errors import registration_refusal
        for code, remedy in (("unknown_remote", "./sb remote list"),
                             ("remote_not_provisioned", "./sb remote provision ghost")):
            refusal = registration_refusal(TargetResolutionError(code, "x", remote_name="ghost"))
            payload = refusal.to_payload()
            self.assertEqual((payload["code"], payload["status"], payload["remedy"]),
                             ("remote_not_ready_registration", "blocked", remedy))
            self.assertEqual(payload["side_effects"]["bytes_transferred"], 0)
        self.assertIsNone(registration_refusal(TargetResolutionError("invalid_project", "x")))

        def unregistered(_request):
            raise TargetResolutionError("unknown_remote", "not registered", remote_name="ghost")
        service = SimpleNamespace(resolve=unregistered)
        with patch("sandbox.application.context.durable_job_dependencies",
                   return_value={"target_service": service}):
            result = lifecycle._remote_lifecycle({}, SimpleNamespace(
                project_dir="/work/p", remote="ghost", local=False, workspace=None,
                label=None, json=True), "ensure")
            self.assertEqual((result["status"], result["code"]),
                             ("blocked", "remote_not_ready_registration"))
            root = tempfile.mkdtemp()
            core = SimpleNamespace(load_project_config=lambda _pd: {"root": root},
                                   ConfigError=ValueError)
            with patch.object(e2e, "_core", return_value=core), \
                    patch.object(e2e, "_find_playwright_config",
                                 return_value=Path(root) / "playwright.config.ts"), \
                    self.assertRaises(RemoteNotReadyError) as caught:
                e2e.cmd_e2e({}, SimpleNamespace(project_dir=root, remote="ghost", local=False,
                                                workspace=None, json=True, timeout=60,
                                                workers=1, playwright_config=None))
        self.assertEqual(caught.exception.code, "remote_not_ready_registration")

    def test_every_submitting_resolution_handler_maps_registration(self):
        # Each `except TargetResolutionError` on a remote submission path turns a
        # registration failure into the readiness refusal before exiting.
        exempt = {("sandbox/commands/runtime.py", "local=True")}
        files = [ROOT / "sandbox" / "commands" / name for name in (
            "jobs_runtime.py", "ci.py", "runtime.py", "e2e.py", "debug.py", "lifecycle.py")]
        files += [ROOT / "mcp" / "wp-server" / "tools" / name for name in ("wp.py", "jobs.py")]
        checked = 0
        for path in files:
            lines = path.read_text().splitlines()
            for index, line in enumerate(lines):
                if "except TargetResolutionError" not in line and not (
                        path.name in {"wp.py"} and "except (TargetResolutionError" in line):
                    continue
                window = "\n".join(lines[max(0, index - 6):index + 11])
                rel = str(path.relative_to(ROOT))
                if any(rel == name and marker in window for name, marker in exempt):
                    continue
                if path.name == "jobs_runtime.py" and "project_identity = " in window:
                    continue  # job listing: a read, not a submission
                checked += 1
                with self.subTest(path=rel, line=index + 1):
                    self.assertIn("registration_refusal", window)
        self.assertGreaterEqual(checked, 11)

    def test_remote_ensure_exec_handoff_records_operation_gate_proofs(self):
        from unittest.mock import patch

        from sandbox.commands import lifecycle
        from sandbox.core import _remote
        home = Path(self.home)
        target = SimpleNamespace(kind="remote", remote_name="vps", project_root="/work/p",
                                 remote={"name": "vps"}, workspace_label="default",
                                 sources={"identity": "project-identity"})
        service = SimpleNamespace(resolve=lambda _request: target)
        proof = check.run("/work/project", "vps", probes=_probes(self.home), full=True)

        def ensure(returncode, stdout):
            with patch("sandbox.application.context.durable_job_dependencies",
                       return_value={"target_service": service}), \
                    patch("sandbox.readiness.gate.require_ready", return_value=proof), \
                    patch.object(lifecycle, "_remote_ensure_reachability", return_value=None), \
                    patch.object(_remote, "deploy_exact_working_tree",
                                 return_value={"target_path": "/r/p"}), \
                    patch.object(_remote, "prepare_remote_workspace", return_value="/r/ws"), \
                    patch.object(_remote, "remote_sb_path", return_value="/r/sb"), \
                    patch.object(_remote, "ssh_run_bounded",
                                 return_value=subprocess.CompletedProcess(
                                     [], returncode, stdout, "")), \
                    patch("sandbox.core._paths._sandbox_base", return_value=home):
                try:
                    return lifecycle._remote_lifecycle({}, SimpleNamespace(
                        project_dir="/work/p", remote="vps", local=False, workspace=None,
                        label=None, json=True, reveal_login=False), "ensure")
                except SystemExit:
                    return None
        ensure(1, "")  # a failed ensure records nothing
        self.assertFalse((check.readiness_dir(home, "vps") / "ensure.json").exists())
        ensure(0, json.dumps({"ok": True, "instance": "project-default"}) + "\n")
        record = json.loads((check.readiness_dir(home, "vps") / "ensure.json").read_text())
        self.assertEqual((record["installed_runtime_revision"], record["generation"]),
                         (proof["installed_runtime_revision"], proof["generation"]))
        # Exec with no gate proof (e.g. transport never reached the gate) records nothing.
        self.assertFalse(check.record_exec("vps", "project-identity", home=home, proof=None))
        self.assertTrue(check.record_exec("vps", "project-identity", home=home, proof=proof))


def _listing(remote, target_path, ssh_run):
    """The real inventory helper over a fake transport."""
    from unittest.mock import patch

    from sandbox.core import _remote
    with patch.object(_remote, "ssh_run", ssh_run):
        return _remote.list_remote_instances(remote, target_path=target_path)


class RoundFiveTests(unittest.TestCase):
    """MCP run_tests keeps the registration refusal on automatic selection."""

    def _wp_tool(self):
        import importlib.util
        import types
        from unittest.mock import patch

        import sandbox.commands.jobs_runtime  # noqa: F401
        httpx = types.ModuleType("httpx")
        deps = types.ModuleType("dependencies")
        deps.ToolDependencies = object
        with patch.dict(sys.modules, {"httpx": httpx, "dependencies": deps}):
            path = ROOT / "mcp" / "wp-server" / "tools" / "wp.py"
            spec = importlib.util.spec_from_file_location("_readiness_wp", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module

    def test_mcp_run_tests_registration_refusal_without_selector(self):
        from unittest.mock import patch

        from sandbox.application.target_service import TargetResolutionError
        module = self._wp_tool()
        local_calls = []

        def local(*_a, **_k):
            local_calls.append(_a)
            return {"ok": False, "error": "local path reached"}
        module._require_project_capability = local
        module._project_instance = local
        cases = (("unknown_remote", None), ("remote_not_provisioned", None),
                 ("unknown_remote", "ghost"))
        for code, remote in cases:
            def refuse(_request, code=code):
                raise TargetResolutionError(code, "declared remote", remote_name="ghost")
            service = SimpleNamespace(resolve=refuse)
            with self.subTest(code=code, remote=remote), \
                    patch("sandbox.application.context.durable_job_dependencies",
                          return_value={"target_service": service}), \
                    patch.object(module, "_resolve_test_mode", return_value="unit"), \
                    patch.object(module.subprocess, "run", side_effect=AssertionError("ran")):
                result = module.run_tests(project_dir="/work/p", remote=remote)
                self.assertEqual((result["status"], result["code"], result["passed"]),
                                 ("blocked", "remote_not_ready_registration", False))
                self.assertEqual(result["side_effects"]["bytes_transferred"], 0)
                self.assertEqual(result["mode"], "unit")
        self.assertEqual(local_calls, [])

        # Any other resolution failure keeps the historical local PHPUnit path.
        def other(_request):
            raise TargetResolutionError("invalid_project", "not a sandbox project")
        with patch("sandbox.application.context.durable_job_dependencies",
                   return_value={"target_service": SimpleNamespace(resolve=other)}), \
                patch.object(module, "_resolve_test_mode", return_value="unit"):
            result = module.run_tests(project_dir="/work/p")
        self.assertEqual(result, {"ok": False, "error": "local path reached"})
        self.assertEqual(len(local_calls), 1)


    def test_cmd_exec_handoff_uses_successful_submission_proof(self):
        from unittest.mock import patch

        from sandbox.commands import jobs_runtime, runtime
        from sandbox.jobs import models
        from sandbox.readiness import check as readiness_check
        from sandbox.transports import remote_jobs
        target = SimpleNamespace(kind="remote", remote_name="vps", project_root="/work/p",
                                 workspace_label="default", runtime_policy={},
                                 sources={"identity": "project-identity"})
        service = SimpleNamespace(resolve=lambda _request: target)
        policy = SimpleNamespace(deadline_seconds=60, execution_profile=None,
                                 deadline_source="default", deadline_reminder=None,
                                 stall_seconds=None, cancel_grace_seconds=None,
                                 cancel_on_stall=False, cleanup_policy=None, provenance={})
        proof = {"generation": "g1", "revision": REVISION}

        class Transport:
            def __init__(self, **_kwargs):
                self.readiness_proof = None

            def submit(self, _submission):
                self.readiness_proof = proof
                return {"job_id": "job-1"}

        def exit_(*_a, **_k):
            raise SystemExit(1)
        ok = lambda *_a, **_k: "job-1"  # noqa: E731
        cases = {"success": (ok, lambda *_a, **_k: None, False, 1),
                 "failure": (ok, exit_, False, 0),
                 "malformed": (exit_, lambda *_a, **_k: None, False, 0),
                 "detached": (ok, lambda *_a, **_k: None, True, 0)}
        for name, (validate, follow, detach, expected) in cases.items():
            recorded = []
            args = SimpleNamespace(project_dir="/work/p", command=["--", "true"],
                                   repair_workspace_ownership=False, request_id=None,
                                   in_instance=False, local=False, remote=None,
                                   workspace=None, detach=detach, json=True,
                                   output_profile=None)
            with self.subTest(case=name), \
                    patch("sandbox.application.context.durable_job_dependencies",
                          return_value={"target_service": service}), \
                    patch("sandbox.config.descriptors.primary_config", return_value="sandbox.config.json"), \
                    patch.object(runtime, "_remote_descriptor_refusal", return_value=None), \
                    patch.object(runtime, "_wordpress_exec_selected", return_value=False), \
                    patch.object(runtime, "_require_matching_remote_instance"), \
                    patch.object(jobs_runtime, "_resolved_execution_policy", return_value=policy), \
                    patch.object(jobs_runtime, "_resolved_output_profile", return_value="default"), \
                    patch.object(jobs_runtime, "_resolved_project_identity",
                                 return_value="project-identity"), \
                    patch.object(jobs_runtime, "_source_identity",
                                 return_value=SourceIdentity("caller")), \
                    patch.object(models, "JobSubmission", lambda *_a, **_k: SimpleNamespace()), \
                    patch.object(remote_jobs, "RemoteJobTransport", Transport), \
                    patch.object(runtime, "_validate_remote_exec_acceptance", validate), \
                    patch.object(runtime, "_follow_remote_exec", follow), \
                    patch.object(readiness_check, "record_exec",
                                 lambda *a, **k: recorded.append((a, k))), \
                    patch("builtins.print"):
                try:
                    runtime.cmd_exec({}, args)
                except SystemExit:
                    pass
                self.assertEqual(len(recorded), expected)
                if expected:
                    self.assertEqual(recorded[0][0], ("vps", "project-identity"))
                    self.assertIs(recorded[0][1]["proof"], proof)

    def test_ownership_probe_uses_project_filtered_remote_registry(self):
        from unittest.mock import patch

        from sandbox.core import _remote
        target = SimpleNamespace(project_root="/work/project", workspace_label="qa")
        commands = []

        def ssh(listing):
            def run(_remote, command, timeout=None):
                commands.append(command)
                if command.startswith("test -d"):
                    return subprocess.CompletedProcess([], 0, "", "")
                return listing
            return run
        inventories = {
            "truncated": (subprocess.CompletedProcess([], 0, json.dumps({"instances": [
                {"name": "a-very-long-project-na-3", "token": "secret"}]}), ""), True),
            "empty": (subprocess.CompletedProcess(
                [], 0, json.dumps({"instances": []}), ""), False),
        }
        for name, (listing, expected) in inventories.items():
            commands.clear()
            with self.subTest(case=name), \
                    patch.object(_remote, "remote_sb_path", return_value="/r/sb"):
                present = check.project_instance_present(
                    {"name": "vps"}, target, ssh_run=ssh(listing),
                    workspace_path=lambda *_a: "/r/ws/qa",
                    list_instances=lambda remote, target_path=None, listing=listing:
                        _listing(remote, target_path, ssh(listing)))
                self.assertIs(present, expected)
                self.assertIn("instances --project-dir /r/ws/qa --json", commands[-1])

        # A listing failure raises, and the ownership row falls through to its
        # `test -x sb` check rather than claiming no instance.
        failed = subprocess.CompletedProcess([], 2, "", "boom")
        with patch.object(_remote, "remote_sb_path", return_value="/r/sb"), \
                self.assertRaises(RuntimeError):
            check.project_instance_present(
                {"name": "vps"}, target, ssh_run=ssh(failed),
                workspace_path=lambda *_a: "/r/ws/qa",
                list_instances=lambda remote, target_path=None:
                    _listing(remote, target_path, ssh(failed)))

    def test_install_paths_invalidate_readiness_proofs(self):
        # Migrate, provision and `remote up` record the new service with
        # put_remote(..., mcp_service=...); each must invalidate right after.
        tree = ast.parse((ROOT / "sandbox" / "commands" / "remote.py").read_text())
        checked = 0
        blocks = [getattr(node, field) for node in ast.walk(tree)
                  for field in ("body", "orelse", "finalbody")
                  if isinstance(getattr(node, field, None), list)]
        for body in blocks:
            for index, statement in enumerate(body):
                call = getattr(statement, "value", None)
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                        and call.func.attr == "put_remote"
                        and any(k.arg == "mcp_service" for k in call.keywords)):
                    continue
                checked += 1
                following = ast.unparse(body[index + 1]) if index + 1 < len(body) else ""
                with self.subTest(line=statement.lineno):
                    self.assertIn("_invalidate_readiness(name)", following)
        self.assertGreaterEqual(checked, 5)

    def _submission_cli_dispatch_preserves_registration_refusal(self, selected):
        # The real `./sb` dispatcher, a fresh SANDBOX_HOME, and a project that
        # declares a remote nobody registered: every submission refuses with
        # the registration envelope and transfers nothing.
        from tests.subprocess_support import run_test_process
        scratch = Path(tempfile.mkdtemp())
        home, project = scratch / "home", scratch / "proj"
        (project / ".github" / "workflows").mkdir(parents=True)
        home.mkdir()
        (project / "sandbox.config.json").write_text(json.dumps(
            {"name": "proj", "runtime": {"default": "remote", "remote": "ghost"}}))
        (project / "playwright.config.ts").write_text("export default {};\n")
        workflow = project / ".github" / "workflows" / "ci.yml"
        workflow.write_text("name: ci\non: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n"
                            "    steps:\n      - run: \"true\"\n")
        pd = ["--project-dir", str(project)]
        env = {"SANDBOX_HOME": str(home), "SANDBOX_PROJECT_ROOTS": str(scratch.resolve())}
        commands = {
            "test": ["test", *pd, "--json"],
            "e2e": ["e2e", *pd, "--json"],
            "ci": ["ci", "run", str(workflow), *pd, "--json"],
            "exec": ["exec", *pd, "--remote", "ghost", "--json", "--", "true"],
            "job-start": ["job-start", *pd, "--json", "--", "true"],
            "ensure": ["ensure", *pd, "--remote", "ghost", "--json"],
        }
        for name, argv in ([] if selected == "human" else [(selected, commands[selected])]):
            with self.subTest(command=name):
                result = run_test_process([str(ROOT / "sb"), *argv], capture_output=True,
                                          text=True, env=env,
                                          timeout=120, cwd=str(ROOT))
                self.assertNotEqual(result.returncode, 0)
                payload = json.loads(result.stdout.strip().splitlines()[-1])
                self.assertEqual((payload["status"], payload["code"], payload["remedy"]),
                                 ("blocked", "remote_not_ready_registration", "./sb remote list"))
                self.assertEqual(payload["side_effects"]["bytes_transferred"], 0)
        if selected == "human":
            human = run_test_process([str(ROOT / "sb"), "test", *pd], capture_output=True, text=True,
                                     env=env, timeout=120, cwd=str(ROOT))
            self.assertIn("Remedy: ./sb remote list", human.stderr)

    def test_test_cli_dispatch_preserves_registration_refusal(self):
        self._submission_cli_dispatch_preserves_registration_refusal("test")

    def test_e2e_cli_dispatch_preserves_registration_refusal(self):
        self._submission_cli_dispatch_preserves_registration_refusal("e2e")

    def test_ci_cli_dispatch_preserves_registration_refusal(self):
        self._submission_cli_dispatch_preserves_registration_refusal("ci")

    def test_exec_cli_dispatch_preserves_registration_refusal(self):
        self._submission_cli_dispatch_preserves_registration_refusal("exec")

    def test_job_start_cli_dispatch_preserves_registration_refusal(self):
        self._submission_cli_dispatch_preserves_registration_refusal("job-start")

    def test_ensure_cli_dispatch_preserves_registration_refusal(self):
        self._submission_cli_dispatch_preserves_registration_refusal("ensure")

    def test_human_cli_dispatch_preserves_registration_refusal(self):
        self._submission_cli_dispatch_preserves_registration_refusal("human")

class RoundSixTests(unittest.TestCase):
    """Fail-closed invalidation, MCP refusal envelopes, cache window, handoff."""

    def setUp(self):
        self.home = tempfile.mkdtemp()

    def _stored_proof(self):
        result = check.run("/work/project", "vps", probes=_probes(self.home), full=True)
        stored = check.reusable("vps", result["project"], probes=_probes(self.home))
        self.assertIsNotNone(stored)
        return result

    def test_failed_generation_rotation_prevents_stale_proof_reuse(self):
        import contextlib
        import io
        import os
        from unittest.mock import patch

        from sandbox.commands import remote as remote_cmd
        from sandbox.remote_network import store as range_store
        result = self._stored_proof()
        directory = check.readiness_dir(Path(self.home), "vps")
        os.chmod(directory, 0o500)
        err = io.StringIO()
        try:
            with patch("sandbox.core._paths._sandbox_base", return_value=Path(self.home)):
                # Before a change: refuse, so nothing changes under a proof
                # that could not be withdrawn.
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                    remote_cmd._invalidate_readiness("vps", before=True)
                self.assertIn("readiness_invalidation_failed", err.getvalue())
                # After a change: warn, naming the directory to delete.
                warned = io.StringIO()
                with contextlib.redirect_stderr(warned):
                    remote_cmd._invalidate_readiness("vps")
                self.assertIn(str(directory), warned.getvalue())
        finally:
            os.chmod(directory, 0o700)
        self.assertEqual(result["generation"], check.generation(Path(self.home), "vps"))

        assigned = []

        class Store:
            def __init__(self, *_a, **_k):
                pass

            def assign(self, *_a, **_k):
                assigned.append(True)
                return {"status": "assigned"}

            def list(self):
                return []

        def unwritable(_name, home=None):
            raise PermissionError(13, "Permission denied")
        args = SimpleNamespace(name="assign", ssh_url="vps", cidr="10.80.0.0/16",
                               subnet_prefix=24, confirm=True)
        with patch.object(remote_cmd.sr, "get_remote", return_value={"name": "vps"}), \
                patch.object(range_store, "RangeStore", Store), \
                patch.object(remote_cmd, "_installed_protocol", return_value=3), \
                patch.object(check, "invalidate", unwritable), \
                contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            remote_cmd._cmd_network_range(args, True)
        self.assertEqual(assigned, [])

    def test_installs_invalidate_before_the_first_remote_write(self):
        tree = ast.parse((ROOT / "sandbox" / "commands" / "remote.py").read_text())
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}

        def calls(function, name):
            return sorted(node.lineno for node in ast.walk(function)
                          if isinstance(node, ast.Call) and getattr(node.func, "id",
                                                                     getattr(node.func, "attr", None)) == name)

        def fenced(function):
            return [node.lineno for node in ast.walk(function)
                    if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_invalidate_readiness"
                    and any(k.arg == "before" for k in node.keywords)]
        for name, first_write in (("_cmd_service", "_upload_runtime_source"),
                                  ("_cmd_provision", "_upload_runtime_source"),
                                  ("_cmd_up", "_upload_runtime_source"),
                                  ("_cmd_network_range", "assign")):
            with self.subTest(function=name):
                function = functions[name]
                before, writes = fenced(function), calls(function, first_write)
                self.assertTrue(before and writes)
                self.assertLess(min(before), min(writes))

    def _tool(self, name, **modules):
        import importlib.util
        import types
        from unittest.mock import patch

        # Import outside the patched module table: patch.dict drops modules
        # first imported inside it, and a re-import registers commands twice.
        import sandbox.commands.jobs_runtime  # noqa: F401
        stubs = {"httpx": types.ModuleType("httpx")}
        deps = types.ModuleType("dependencies")
        deps.ToolDependencies = object
        stubs["dependencies"] = deps
        stubs.update(modules)
        with patch.dict(sys.modules, stubs):
            path = ROOT / "mcp" / "wp-server" / "tools" / f"{name}.py"
            spec = importlib.util.spec_from_file_location(f"_readiness6_{name}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module

    def test_mcp_submission_preserves_readiness_refusal(self):
        from unittest.mock import patch

        root = tempfile.mkdtemp()
        target = SimpleNamespace(kind="remote", remote_name="vps", project_root=root,
                                 workspace_label="default", runtime_policy={},
                                 sources={"identity": "project-identity"})
        service = SimpleNamespace(resolve=lambda _request: target)
        identity = {"_resolved_project_identity": lambda _t: "project-identity",
                    "_source_identity": lambda _root: SourceIdentity("caller")}
        wp = self._tool("wp")
        jobs = self._tool("jobs")
        jobs._target_service = service
        calls = {
            "run_tests": (wp, lambda: wp.run_tests(project_dir=root, remote="vps")),
            "job_start": (jobs, lambda: jobs.job_start(["true"], root, remote="vps")),
        }
        for name, (module, call) in calls.items():
            with self.subTest(tool=name), EntryPointRefusalTests._patches(self), \
                    patch("sandbox.application.context.durable_job_dependencies",
                          return_value={"target_service": service}), \
                    patch.multiple(module, **identity), \
                    patch.object(wp, "_resolve_test_mode", return_value="unit"):
                result = call()
                self.assertIn("status", result, result)
                self.assertEqual(
                    (result["ok"], result["status"], result["code"], result["remedy"]),
                    (False, "blocked", "remote_not_ready_capacity",
                     "./sb remote network-range propose vps"))
                self.assertEqual(result["side_effects"],
                                 {"bytes_transferred": 0, "staging_started": False})

    def test_mcp_sync_wrappers_preserve_readiness_refusal(self):
        from unittest.mock import patch
        envelope = RemoteNotReadyError(_ROW, remote="vps").to_payload()
        completed = subprocess.CompletedProcess([], 1, "progress\n" + json.dumps(envelope) + "\n", "")
        app = SimpleNamespace(
            SANDBOX_ROOT=ROOT, _require_project_capability=lambda *_a, **_k: None,
            _safe_json=lambda line: json.loads(line),
            mcp=SimpleNamespace(tool=lambda *_a, **_k: (lambda function: function)))
        calls = {
            "ci": lambda m: m.ci_run(project_dir="/work/p", workflow="ci.yml", remote="vps"),
            "e2e": lambda m: m.run_e2e(project_dir="/work/p", remote="vps"),
        }
        for name, call in calls.items():
            with self.subTest(tool=name):
                module = self._tool(name, app=app)
                with patch.object(module.subprocess, "run", return_value=completed):
                    result = call(module)
                self.assertEqual(result, envelope)

    def test_readiness_cache_window_is_300_seconds(self):
        self.assertEqual(check.REUSE_SECONDS, 300)
        result = check.run("/work/project", "vps", probes=_probes(self.home), full=True)
        self.assertEqual(result["reusable_until"] - result["taken_at"], 300)
        for now, reused in ((1000.0, True), (1299.0, True), (1300.0, False), (1301.0, False)):
            with self.subTest(now=now):
                proof = check.reusable("vps", result["project"],
                                       probes=_probes(self.home, clock=lambda now=now: now))
                self.assertIs(proof is not None, reused)

    def test_handoff_rejects_revision_mismatch_without_generation_change(self):
        home = Path(self.home)
        other = "b" * 24
        self.assertNotEqual(other, REVISION)
        for generation_token in (None, "g1"):
            with self.subTest(generation=generation_token):
                ensured = {"installed_runtime_revision": REVISION, "generation": generation_token}
                if generation_token is not None:
                    check._write_private(check.readiness_dir(home, "vps") / "generation.json",
                                         {"token": generation_token})
                check.record_ensure("vps", "project-identity", home, proof=ensured)
                self.assertFalse(check.record_exec(
                    "vps", "project-identity", home,
                    proof={"installed_runtime_revision": other, "generation": generation_token}))
                self.assertTrue(check.record_exec("vps", "project-identity", home, proof=ensured))


if __name__ == "__main__":
    unittest.main()

"""Unit tests for the CI workflow interpreter (docs/ci-e2e-runner-spec.md §3).

Stdlib `unittest` only, no docker — pure parsing/classification/interpolation
logic. Run from the repo root:

    .cli-venv/bin/python -m unittest discover -s tests -v
"""
import re
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sandbox.commands.ci as ci  # noqa: E402


class TestExpandMatrix(unittest.TestCase):
    def test_include_only_shape_is_a_literal_cell_list(self):
        # Query Monitor's real shape: matrix.include with no other axes.
        strategy = {"matrix": {"include": [
            {"wp": "6.8", "php": "8.4"}, {"wp": "6.2", "php": "7.4"},
        ]}}
        cells = ci._expand_matrix(strategy)
        self.assertEqual(cells, [{"wp": "6.8", "php": "8.4"},
                                 {"wp": "6.2", "php": "7.4"}])

    def test_cartesian_axes(self):
        strategy = {"matrix": {"os": ["a", "b"], "node": [10, 12]}}
        cells = ci._expand_matrix(strategy)
        self.assertEqual(len(cells), 4)
        self.assertIn({"os": "a", "node": 10}, cells)
        self.assertIn({"os": "b", "node": 12}, cells)

    def test_exclude_drops_matching_cells(self):
        strategy = {"matrix": {"os": ["a", "b"], "node": [10, 12]},
                   }
        strategy["matrix"]["exclude"] = [{"os": "a", "node": 12}]
        cells = ci._expand_matrix(strategy)
        self.assertEqual(len(cells), 3)
        self.assertNotIn({"os": "a", "node": 12}, cells)

    def test_include_merges_extra_keys_into_matching_cells(self):
        # GitHub semantics: an include entry matching existing axis keys adds
        # its OTHER keys onto that cell; a non-matching entry becomes new.
        strategy = {"matrix": {"animal": ["cat", "dog"]}}
        strategy["matrix"]["include"] = [{"animal": "cat", "color": "pink"},
                                         {"animal": "bird", "color": "blue"}]
        cells = ci._expand_matrix(strategy)
        by_animal = {c["animal"]: c for c in cells}
        self.assertEqual(by_animal["cat"]["color"], "pink")
        self.assertNotIn("color", by_animal["dog"])
        self.assertEqual(by_animal["bird"]["color"], "blue")

    def test_no_matrix_is_one_cell(self):
        self.assertEqual(ci._expand_matrix(None), [{}])
        self.assertEqual(ci._expand_matrix({}), [{}])


class TestClassifyStep(unittest.TestCase):
    def test_checkout_is_known_noop(self):
        s = ci._classify_step({"uses": "actions/checkout@v4"})
        self.assertEqual(s["kind"], "known")

    def test_10up_deploy_is_deploy_class(self):
        s = ci._classify_step({"name": "Deploy",
                               "uses": "10up/action-wordpress-plugin-deploy@stable",
                               "env": {"SVN_PASSWORD": "${{ secrets.SVN_PASSWORD }}"}})
        self.assertEqual(s["kind"], "deploy")
        self.assertIn("SVN_PASSWORD", s["secrets_needed"])

    def test_unrecognized_action_is_unknown_never_guessed(self):
        s = ci._classify_step({"uses": "anthropics/claude-code-action@beta"})
        self.assertEqual(s["kind"], "unknown")

    def test_run_step_is_run_kind(self):
        s = ci._classify_step({"run": "composer install"})
        self.assertEqual(s["kind"], "run")

    def test_secrets_extracted_from_run_script(self):
        s = ci._classify_step({"run": 'echo "${{ secrets.MUKUL_PAT }}"'})
        self.assertEqual(s["secrets_needed"], ["MUKUL_PAT"])


class TestSecretReferences(unittest.TestCase):
    def test_a_secret_with_a_fallback_is_still_named(self):
        s = ci._classify_step({"uses": "actions/checkout@v4", "with": {
            "repository": "o/free", "token": "${{ secrets.FREE_REPO_TOKEN || github.token }}"}})
        self.assertEqual(s["secrets_needed"], ["FREE_REPO_TOKEN"])

    def test_index_syntax_and_several_per_expression(self):
        self.assertEqual(ci._secret_refs("${{ secrets['A'] && secrets.B }} ${{ github.token }} secrets.C"),
                         ["A", "B"])


class TestActSkippedSecrets(unittest.TestCase):
    def test_a_step_act_leaves_out_needs_no_secret(self):
        steps = [ci._classify_step({"if": "${{ !env.ACT }}", "uses": "actions/checkout@v4",
                                    "with": {"token": "${{ secrets.FREE_REPO_TOKEN || github.token }}"}}),
                 ci._classify_step({"if": "!env.ACT", "run": "echo ${{ secrets.B }}"}),
                 ci._classify_step({"if": "${{ !env.ACT || true }}", "run": "echo ${{ secrets.C }}"})]
        self.assertEqual(ci._runtime_secrets_needed([{"steps": steps}], allow_deploy=False), ["C"])


class TestStdinDefault(unittest.TestCase):
    def test_reads_sys_stdin_by_default(self):
        import io
        with patch.object(ci.sys, "stdin", io.StringIO("A=b\n")):
            self.assertEqual(ci._read_stdin_secrets(), {"A": "b"})


class TestStdinSecrets(unittest.TestCase):
    def test_name_value_lines(self):
        import io
        self.assertEqual(ci._read_stdin_secrets(io.StringIO("GITHUB_TOKEN=ghs_x\n\nX_1=a.b-c\n")),
                         {"GITHUB_TOKEN": "ghs_x", "X_1": "a.b-c"})

    def test_refuses_without_echoing_the_value(self):
        import io
        for text in ("A=b c\n", "1A=b\n", "A\n", "A=b\nA=c\n", "A=\n", "x" * 70000):
            with self.assertRaises(ValueError) as caught:
                ci._read_stdin_secrets(io.StringIO(text))
            self.assertNotIn("b c", str(caught.exception))


class TestMergeEnvPrecedence(unittest.TestCase):
    def test_step_overrides_job_overrides_workflow(self):
        # docs.github.com/actions/learn-github-actions/variables
        merged = ci._merge_env({"X": "workflow"}, {"X": "job", "Y": "job"},
                               {"X": "step"})
        self.assertEqual(merged["X"], "step")
        self.assertEqual(merged["Y"], "job")

    def test_none_layers_are_skipped(self):
        merged = ci._merge_env(None, {"A": "1"}, None)
        self.assertEqual(merged, {"A": "1"})


class TestInterpolate(unittest.TestCase):
    def test_matrix_expression(self):
        out = ci._interpolate("wp ${{ matrix.wp }}", {"wp": "6.8"}, {})
        self.assertEqual(out, "wp 6.8")

    def test_env_expression_reads_declared_env_not_host_env(self):
        out = ci._interpolate("${{ env.FOO }}", {}, {}, declared_env={"FOO": "bar"})
        self.assertEqual(out, "bar")

    def test_unresolved_secret_raises_keyerror(self):
        with self.assertRaises(KeyError):
            ci._interpolate("${{ secrets.MISSING }}", {}, {})

    def test_resolved_secret_substitutes(self):
        out = ci._interpolate("${{ secrets.X }}", {}, {"X": "shh"})
        self.assertEqual(out, "shh")


class TestResolveCellVersions(unittest.TestCase):
    def test_matrix_keys_used_when_no_setup_php_step(self):
        php, wp = ci._resolve_cell_versions({"php": "8.1", "wp": "6.4"}, [])
        self.assertEqual((php, wp), ("8.1", "6.4"))

    def test_setup_php_with_php_version_overrides_matrix_key(self):
        # A project may reference the version only inside setup-php's `with:`
        # rather than naming its matrix axis literally `php` — that's the
        # more explicit "what will actually run" signal, so it wins.
        steps = [{"kind": "known", "uses": "shivammathur/setup-php@v2",
                 "with": {"php-version": "${{ matrix.phpVersion }}"}}]
        php, wp = ci._resolve_cell_versions({"phpVersion": "8.3"}, steps)
        self.assertEqual(php, "8.3")

    def test_no_version_info_returns_none(self):
        php, wp = ci._resolve_cell_versions({"variant": "alpha"}, [])
        self.assertIsNone(php)
        self.assertIsNone(wp)


class TestGuardDangerousCommands(unittest.TestCase):
    def test_git_push_is_blocked_by_default(self):
        script, warnings = ci._guard_dangerous_commands("git push origin main",
                                                         allow_deploy=False)
        self.assertIn("blocked", warnings[0])
        self.assertIn("# [sandbox-ci: blocked", script)

    def test_allow_deploy_lets_it_through(self):
        script, warnings = ci._guard_dangerous_commands("git push origin main",
                                                         allow_deploy=True)
        self.assertEqual(warnings, [])
        self.assertEqual(script, "git push origin main")

    def test_safe_commands_are_untouched(self):
        script, warnings = ci._guard_dangerous_commands("npm run build",
                                                         allow_deploy=False)
        self.assertEqual(warnings, [])
        self.assertEqual(script, "npm run build")


class TestIsDeployClass(unittest.TestCase):
    def test_known_10up_deploy_actions(self):
        self.assertTrue(ci._is_deploy_class("10up/action-wordpress-plugin-deploy@stable"))
        self.assertTrue(ci._is_deploy_class("10up/action-wordpress-plugin-asset-update@stable"))

    def test_keyword_heuristic_catches_unknown_deploy_actions(self):
        self.assertTrue(ci._is_deploy_class("some-org/publish-to-registry@v1"))
        self.assertTrue(ci._is_deploy_class("peaceiris/actions-gh-pages@v3"))
        self.assertTrue(ci._is_deploy_class("docker/build-push-action@v5"))

    def test_ordinary_actions_are_not_deploy_class(self):
        self.assertFalse(ci._is_deploy_class("actions/checkout@v4"))
        self.assertFalse(ci._is_deploy_class("actions/upload-artifact@v4"))
        self.assertFalse(ci._is_deploy_class("anthropics/claude-code-action@beta"))
        self.assertFalse(ci._is_deploy_class("shivammathur/setup-php@v2"))

    def test_upload_artifact_uses_sandbox_collection(self):
        self.assertTrue(ci._is_upload_artifact("actions/upload-artifact@v4"))
        self.assertFalse(ci._is_upload_artifact("actions/download-artifact@v4"))


class TestNeutralizeWorkflowForSafety(unittest.TestCase):
    def _workflow(self):
        return {
            "name": "Deploy",
            "jobs": {"build": {"steps": [
                {"name": "Checkout", "uses": "actions/checkout@v4"},
                {"name": "Build", "run": "npm run build"},
                {"name": "Deploy", "uses": "10up/action-wordpress-plugin-deploy@stable",
                 "env": {"SVN_PASSWORD": "${{ secrets.SVN_PASSWORD }}"}},
                {"name": "Push tag", "run": "git push origin main"},
            ]}},
        }

    def test_deploy_step_neutralized_by_default(self):
        patched, notes = ci._neutralize_workflow_for_safety(self._workflow(), allow_deploy=False)
        deploy_step = patched["jobs"]["build"]["steps"][2]
        self.assertNotIn("uses", deploy_step)
        self.assertIn("run", deploy_step)
        self.assertIn("skipped", deploy_step["run"])
        self.assertTrue(any("deploy-class" in n for n in notes))

    def test_allow_deploy_leaves_deploy_step_untouched(self):
        patched, notes = ci._neutralize_workflow_for_safety(self._workflow(), allow_deploy=True)
        deploy_step = patched["jobs"]["build"]["steps"][2]
        self.assertEqual(deploy_step["uses"], "10up/action-wordpress-plugin-deploy@stable")
        self.assertEqual(notes, [])

    def test_dangerous_run_command_neutralized_by_default(self):
        patched, notes = ci._neutralize_workflow_for_safety(self._workflow(), allow_deploy=False)
        push_step = patched["jobs"]["build"]["steps"][3]
        self.assertIn("blocked", push_step["run"])
        self.assertTrue(any("Push tag" in n for n in notes))

    def test_safe_steps_are_untouched(self):
        patched, _ = ci._neutralize_workflow_for_safety(self._workflow(), allow_deploy=False)
        self.assertEqual(patched["jobs"]["build"]["steps"][0]["uses"], "actions/checkout@v4")
        self.assertEqual(patched["jobs"]["build"]["steps"][1]["run"], "npm run build")

    def test_upload_artifact_is_replaced_with_local_collection_marker(self):
        workflow = {"jobs": {"build": {"steps": [
            {"uses": "actions/upload-artifact@v4", "with": {"path": "report.txt"}},
        ]}}}
        patched, notes = ci._neutralize_workflow_for_safety(workflow, allow_deploy=False)
        step = patched["jobs"]["build"]["steps"][0]
        self.assertNotIn("uses", step)
        self.assertIn("collected after job", step["run"])
        self.assertTrue(any("Sandbox job-artifact collection" in note for note in notes))

    def test_original_workflow_dict_is_not_mutated(self):
        original = self._workflow()
        ci._neutralize_workflow_for_safety(original, allow_deploy=False)
        self.assertEqual(original["jobs"]["build"]["steps"][2]["uses"],
                         "10up/action-wordpress-plugin-deploy@stable")


class TestActInvocation(unittest.TestCase):
    @patch("sandbox.commands.ci._core")
    @patch("sandbox.commands.ci.subprocess.run")
    @patch("sandbox.commands.ci._act_binary", return_value="act")
    def test_bind_keeps_declared_artifacts_in_the_workspace(self, _act, run, core):
        core.return_value.project_lock.return_value = nullcontext()
        run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        with __import__("tempfile").TemporaryDirectory() as temp:
            root = Path(temp)
            result = ci._run_cell_with_act(
                {"wordpress_port": 8197, "instance": "ci"},
                {"cell": {}, "job_id": "build"}, root, root / "workflow.yml",
                root / "secrets.env", False, 30)
        self.assertEqual(result["status"], "passed")
        self.assertIn("--bind", run.call_args.args[0])

    @patch("sandbox.commands.ci._core")
    @patch("sandbox.commands.ci.subprocess.run")
    @patch("sandbox.commands.ci._act_binary", return_value="act")
    def test_event_is_passed_as_acts_first_positional(self, _act, run, core):
        core.return_value.project_lock.return_value = nullcontext()
        run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        with __import__("tempfile").TemporaryDirectory() as temp:
            root = Path(temp)
            ci._run_cell_with_act(
                {"wordpress_port": 8197, "instance": "ci"},
                {"cell": {}, "job_id": "build"}, root, root / "workflow.yml",
                root / "secrets.env", False, 30, event="workflow_dispatch")
        self.assertEqual(run.call_args.args[0][:2], ["act", "workflow_dispatch"])

    @patch("sandbox.commands.ci._core")
    @patch("sandbox.commands.ci.subprocess.run")
    @patch("sandbox.commands.ci._act_binary", return_value="act")
    def test_compose_http_port_is_available_to_act(self, _act, run, core):
        core.return_value.project_lock.return_value = nullcontext()
        run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        with __import__("tempfile").TemporaryDirectory() as temp:
            root = Path(temp)
            result = ci._run_cell_with_act(
                {"http_port": 8173, "instance": "ci-compose"},
                {"cell": {}, "job_id": "build"}, root, root / "workflow.yml",
                root / "secrets.env", False, 30)
        self.assertEqual(result["status"], "passed")
        self.assertIn("WP_BASE_URL=http://host.docker.internal:8173", run.call_args.args[0])

    @patch("sandbox.commands.ci._core")
    @patch("sandbox.commands.ci.subprocess.run")
    @patch("sandbox.commands.ci._act_binary", return_value="act")
    def test_runtime_none_does_not_inject_runtime_environment(self, _act, run, core):
        core.return_value.project_lock.return_value = nullcontext()
        run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        with __import__("tempfile").TemporaryDirectory() as temp:
            root = Path(temp)
            result = ci._run_cell_with_act(
                {}, {"cell": {}, "job_id": "build"}, root,
                root / "workflow.yml", root / "secrets.env", False, 30,
                runtime="none")
        command = run.call_args.args[0]
        self.assertEqual(result["status"], "passed")
        self.assertIsNone(result["url"])
        self.assertNotIn("WP_BASE_URL=", command)
        self.assertNotIn("SANDBOX_INSTANCE=", command)

class TestContainerLimits(unittest.TestCase):
    def options(self, *limits):
        return ci._container_limit_options(limits)

    def test_each_limit_becomes_its_docker_option(self):
        self.assertEqual(self.options("memory=2g", "cpus=2", "pids=512", "cgroup-parent=miu-ci.slice"),
                         ["--memory=2g", "--memory-swap=2g", "--cpus=2", "--pids-limit=512",
                          "--cgroup-parent=miu-ci.slice"])
        self.assertEqual(self.options("cpus=0.5"), ["--cpus=0.5"])
        self.assertEqual(self.options(), [])

    def test_anything_outside_the_list_is_refused(self):
        for bad in ("privileged=true", "memory", "memory=2g --privileged", "memory=0g",
                    "cpus=two", "cgroup-parent=../escape", "cgroup-parent=miu-ci",
                    "pids=-1", "volume=/:/host"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.options(bad)

    def test_a_repeated_key_is_refused(self):
        with self.assertRaises(ValueError):
            self.options("memory=2g", "memory=4g")

    @patch("sandbox.commands.ci._core")
    @patch("sandbox.commands.ci.subprocess.run")
    @patch("sandbox.commands.ci._act_binary", return_value="act")
    def test_limits_reach_the_job_container_with_the_host_gateway(self, _act, run, core):
        core.return_value.project_lock.return_value = nullcontext()
        run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        with __import__("tempfile").TemporaryDirectory() as temp:
            root = Path(temp)
            ci._run_cell_with_act(
                {}, {"cell": {}, "job_id": "build"}, root, root / "workflow.yml",
                root / "secrets.env", False, 30, runtime="none",
                container_limits=("memory=2g", "cpus=2", "cgroup-parent=miu-ci.slice"))
        command = run.call_args.args[0]
        self.assertEqual(command.count("--container-options"), 1)
        value = command[command.index("--container-options") + 1]
        self.assertEqual(value, "--add-host=host.docker.internal:host-gateway --memory=2g "
                                "--memory-swap=2g --cpus=2 --cgroup-parent=miu-ci.slice")

    def container_options(self, slice_unit, container_limits=None):
        with patch("sandbox.commands.ci._core") as core, \
                patch("sandbox.commands.ci.subprocess.run") as run, \
                patch("sandbox.commands.ci._act_binary", return_value="act"), \
                patch("sandbox.commands.ci._CI_SLICE_UNIT", slice_unit), \
                __import__("tempfile").TemporaryDirectory() as temp:
            core.return_value.project_lock.return_value = nullcontext()
            run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
            root = Path(temp)
            ci._run_cell_with_act(
                {}, {"cell": {}, "job_id": "build"}, root, root / "workflow.yml",
                root / "secrets.env", False, 30, runtime="none",
                container_limits=container_limits)
        command = run.call_args.args[0]
        self.assertEqual(command.count("--container-options"), 1)
        return command[command.index("--container-options") + 1]

    def test_without_limits_the_job_gets_the_default_caps(self):
        self.assertEqual(self.container_options(Path("/nonexistent/ci.slice")),
                         "--add-host=host.docker.internal:host-gateway --memory=3g "
                         "--memory-swap=3g --cpus=2")

    def test_an_installed_ci_slice_becomes_the_default_parent(self):
        with __import__("tempfile").TemporaryDirectory() as temp:
            unit = Path(temp) / "ci.slice"
            unit.write_text("[Slice]\n")
            self.assertEqual(self.container_options(unit),
                             "--add-host=host.docker.internal:host-gateway --memory=3g "
                             "--memory-swap=3g --cpus=2 --cgroup-parent=ci.slice")

    def test_a_given_limit_replaces_only_its_own_default(self):
        with __import__("tempfile").TemporaryDirectory() as temp:
            unit = Path(temp) / "ci.slice"
            unit.write_text("[Slice]\n")
            self.assertEqual(
                self.container_options(unit, ("memory=2g", "cgroup-parent=miu-ci.slice")),
                "--add-host=host.docker.internal:host-gateway --memory=2g --memory-swap=2g "
                "--cgroup-parent=miu-ci.slice --cpus=2")


class TestAsRunner(unittest.TestCase):
    """`--as-runner`: GitHub's runner user (1001, passwordless sudo) instead of root."""

    def test_each_ubuntu_label_maps_to_its_runner_image(self):
        self.assertEqual(ci._ACT_RUNNER_PLATFORM_MAP, {
            "ubuntu-latest": "catthehacker/ubuntu:runner-22.04",
            "ubuntu-20.04": "catthehacker/ubuntu:runner-20.04",
            "ubuntu-22.04": "catthehacker/ubuntu:runner-22.04",
            "ubuntu-24.04": "catthehacker/ubuntu:runner-24.04",
        })
        # ubuntu-latest keeps the default map's release: only the user changes.
        self.assertEqual(ci._ACT_RUNNER_PLATFORM_MAP["ubuntu-latest"].rsplit("-", 1)[1],
                         ci._ACT_PLATFORM_MAP["ubuntu-latest"].rsplit("-", 1)[1])
        for label in ci._ACT_RUNNER_PLATFORM_MAP:
            self.assertEqual(ci._runner_platforms(label, {}), [label])
        self.assertEqual(ci._runner_platforms(["ubuntu-22.04"], {}), ["ubuntu-22.04"])
        self.assertEqual(ci._runner_platforms({"labels": "ubuntu-24.04"}, {}), ["ubuntu-24.04"])
        self.assertEqual(ci._runner_platforms("${{ matrix.os }}", {"os": "ubuntu-20.04"}),
                         ["ubuntu-20.04"])

    def test_a_platform_without_a_runner_image_refuses(self):
        for runs_on, cell in (("windows-latest", {}), ("macos-14", {}), ("ubuntu-18.04", {}),
                              (["self-hosted", "linux"], {}), (["ubuntu-22.04", "gpu"], {}),
                              ("${{ matrix.os }}", {}), ("${{ matrix.os }}", {"os": "windows-2022"}),
                              ("${{ inputs.runner }}", {}), (None, {}), ([], {}),
                              ({"group": "large"}, {})):
            with self.subTest(runs_on=runs_on, cell=cell), \
                    self.assertRaisesRegex(ValueError, "--as-runner"):
                ci._runner_platforms(runs_on, cell)

    def act_command(self, **kwargs):
        with patch("sandbox.commands.ci._core") as core, \
                patch("sandbox.commands.ci.subprocess.run") as run, \
                patch("sandbox.commands.ci._act_binary", return_value="act"):
            core.return_value.project_lock.return_value = nullcontext()
            run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
            with __import__("tempfile").TemporaryDirectory() as temp:
                root = Path(temp)
                ci._run_cell_with_act({}, {"cell": {}, "job_id": "build"}, root,
                                      root / "workflow.yml", root / "secrets.env", False, 30,
                                      runtime="none", **kwargs)
        return run.call_args.args[0]

    @staticmethod
    def platforms(command):
        return [command[i + 1] for i, part in enumerate(command) if part == "-P"]

    def test_the_default_still_maps_the_act_images(self):
        for command in (self.act_command(), self.act_command(as_runner=False)):
            self.assertEqual(self.platforms(command),
                             ["ubuntu-latest=catthehacker/ubuntu:act-22.04",
                              "ubuntu-22.04=catthehacker/ubuntu:act-22.04"])

    def test_as_runner_maps_only_runner_images_and_keeps_container_limits(self):
        command = self.act_command(as_runner=True,
                                   container_limits=("memory=2g", "cgroup-parent=miu-ci.slice"))
        self.assertEqual(self.platforms(command),
                         [f"{label}={image}" for label, image in ci._ACT_RUNNER_PLATFORM_MAP.items()])
        self.assertNotIn("act-22.04", " ".join(command))
        self.assertEqual(command[command.index("--container-options") + 1],
                         "--add-host=host.docker.internal:host-gateway --memory=2g "
                         "--memory-swap=2g --cgroup-parent=miu-ci.slice --cpus=2")
        self.assertNotIn("--user", command[command.index("--container-options") + 1])

    @staticmethod
    def env(command):
        return [command[i + 1] for i, part in enumerate(command) if part == "--env"]

    def test_as_runner_gives_the_job_a_tool_cache_runner_can_write(self):
        # act's shared act-toolcache volume at /opt/hostedtoolcache holds root
        # 0755 folders from root jobs, so setup-node failed with EACCES there.
        env = self.env(self.act_command(as_runner=True))
        self.assertIn("RUNNER_TOOL_CACHE=/home/runner/hostedtoolcache", env)
        self.assertIn("AGENT_TOOLSDIRECTORY=/home/runner/hostedtoolcache", env)
        self.assertNotIn("hostedtoolcache", " ".join(self.act_command()))


class TestAsRunnerReach(unittest.TestCase):
    """Every job act runs is checked, before any secret, instance or --async launch."""

    WORKFLOW = """on: push
jobs:
  build:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [ubuntu-22.04, ubuntu-24.04]
    steps: [{run: make}]
  test:
    needs: build
    runs-on: ubuntu-22.04
    steps: [{run: make test}]
  win:
    runs-on: windows-latest
    steps: [{run: dir}]
  reuse:
    uses: ./.github/workflows/other.yml
"""

    def workflow(self, text=None):
        temp = Path(self.enterContext(__import__("tempfile").TemporaryDirectory())).resolve()
        path = temp / "ci.yml"
        path.write_text(text or self.WORKFLOW)
        return path

    def check(self, path, selected, matrix_filter=None):
        ci._check_as_runner(path, ci._plan_workflow(path), selected, matrix_filter or {})

    def test_selected_jobs_and_their_needs_chain_are_checked(self):
        path = self.workflow()
        self.check(path, ["test"])  # test needs build: both map, win is never run
        self.check(path, ["build"], {"os": "ubuntu-22.04"})
        with self.assertRaisesRegex(ValueError, "windows-latest"):
            self.check(path, ["win"])
        with self.assertRaisesRegex(ValueError, "reusable workflow"):
            self.check(path, ["reuse"])
        with self.assertRaisesRegex(ValueError, "--as-runner"):
            self.check(path, None)  # no --job: every job runs

    def test_a_dependency_without_a_runner_image_refuses(self):
        path = self.workflow(self.WORKFLOW.replace("os: [ubuntu-22.04, ubuntu-24.04]",
                                                  "os: [ubuntu-22.04, self-hosted]"))
        with self.assertRaisesRegex(ValueError, "self-hosted"):
            self.check(path, ["test"])
        # The filter narrows only the selected job's own cells, not its dependencies'.
        self.check(path, ["build"], {"os": "ubuntu-22.04"})
        with self.assertRaisesRegex(ValueError, "self-hosted"):
            self.check(path, ["test"], {"os": "ubuntu-22.04"})

    def run_args(self, path, **extra):
        values = dict(action="run", workflow=str(path), json=True, jobs=["win"], matrix_filter=None,
                      container_limits=None, as_runner=True, run_async=True, if_event=None,
                      event=None, dry_run=False, runtime="none", local=True, remote=None,
                      project_dir=str(path.parent), secrets_stdin=False, list_secrets=False)
        values.update(extra)
        return SimpleNamespace(**values)

    def test_a_refusal_comes_before_secrets_and_the_async_launch(self):
        path = self.workflow()
        for extra in ({}, {"as_runner": False, "jobs": ["test"], "container_limits": ["memory=nope"]}):
            with self.subTest(**{k: str(v) for k, v in extra.items()}), \
                    patch("sandbox.commands.ci.launch_background_job") as launch, \
                    patch("sandbox.commands.ci._read_stdin_secrets") as secrets, \
                    patch("sandbox.commands.ci._act_binary", return_value="act"), \
                    patch("sys.stderr", __import__("io").StringIO()), \
                    self.assertRaises(SystemExit):
                ci.cmd_ci({}, self.run_args(path, **extra))
            launch.assert_not_called()
            secrets.assert_not_called()

    def test_async_forwards_as_runner_and_container_limits(self):
        path = self.workflow(self.WORKFLOW.split("  win:")[0])
        with patch("sandbox.commands.ci.launch_background_job", return_value="j1") as launch, \
                patch("sandbox.commands.ci._act_binary", return_value="act"), \
                patch("sys.stdout", __import__("io").StringIO()):
            ci.cmd_ci({}, self.run_args(path, jobs=["test"],
                                        container_limits=["memory=2g", "pids=512"]))
        argv = launch.call_args.args[0]
        self.assertIn("--as-runner", argv)
        self.assertEqual([argv[i + 1] for i, part in enumerate(argv) if part == "--container-limit"],
                         ["memory=2g", "pids=512"])


class TestRuntimeSecrets(unittest.TestCase):
    def test_skipped_deploy_secrets_do_not_block_safe_run(self):
        jobs = [{"steps": [
            {"uses": "10up/action-wordpress-plugin-deploy@stable",
             "secrets_needed": ["SVN_PASSWORD"]},
            {"run": "npm test", "secrets_needed": []},
        ]}]
        self.assertEqual(ci._runtime_secrets_needed(jobs, allow_deploy=False), [])

    def test_deploy_secrets_are_required_when_allowed(self):
        jobs = [{"steps": [{
            "uses": "10up/action-wordpress-plugin-deploy@stable",
            "secrets_needed": ["SVN_PASSWORD"],
        }]}]
        self.assertEqual(ci._runtime_secrets_needed(jobs, allow_deploy=True),
                         ["SVN_PASSWORD"])


class TestWriteTempFiles(unittest.TestCase):
    def test_write_patched_workflow_roundtrips(self):
        import yaml
        path = ci._write_patched_workflow({"name": "x", "jobs": {"a": {"steps": []}}})
        try:
            data = yaml.safe_load(path.read_text())
            self.assertEqual(data["name"], "x")
        finally:
            path.unlink()

    def test_write_secrets_file_shape_and_perms(self):
        import stat
        path = ci._write_secrets_file({"FOO": "bar", "BAZ": "qux"})
        try:
            lines = path.read_text().splitlines()
            self.assertIn("FOO=bar", lines)
            self.assertIn("BAZ=qux", lines)
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode, 0o600)
        finally:
            path.unlink()


class TestEventMatches(unittest.TestCase):
    def test_string_trigger(self):
        self.assertTrue(ci._event_matches("push", "push"))
        self.assertFalse(ci._event_matches("push", "pull_request"))

    def test_list_trigger(self):
        self.assertTrue(ci._event_matches(["push", "pull_request"], "pull_request"))
        self.assertFalse(ci._event_matches(["push"], "workflow_dispatch"))

    def test_dict_trigger(self):
        self.assertTrue(ci._event_matches({"push": {"branches": ["main"]},
                                          "pull_request": None}, "push"))
        self.assertFalse(ci._event_matches({"push": None}, "release"))

    def test_none_trigger(self):
        self.assertFalse(ci._event_matches(None, "push"))


_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,20}$")


class TestCellSlugAndLabel(unittest.TestCase):
    def test_slug_is_stable_across_runs(self):
        # Same cell -> same slug regardless of run_id.
        cell = {"wp": "6.8", "php": "8.4"}
        self.assertEqual(ci._cell_slug(cell), ci._cell_slug(dict(cell)))

    def test_empty_cell_slug_is_none(self):
        self.assertIsNone(ci._cell_slug({}))

    def test_label_is_a_valid_instance_label(self):
        label = ci._cell_label("ci", "abcd", "test", {"php": "8.3"})
        self.assertRegex(label, _LABEL_RE)

    def test_label_stable_for_same_job_and_cell(self):
        # Same (run_id, job_id, cell) -> same label, every time (not random).
        a = ci._cell_label("ci", "abcd", "test", {"php": "8.3"})
        b = ci._cell_label("ci", "abcd", "test", {"php": "8.3"})
        self.assertEqual(a, b)

    def test_different_jobs_same_empty_cell_never_collide(self):
        # Real bug found live: a workflow with two matrix-less jobs (e.g. a
        # reusable-workflow caller job + a plain job) both produce ONE cell
        # with an empty {} matrix. The old _cell_label(run_id, cell) — no
        # job_id — handed both jobs the IDENTICAL label, so two concurrent
        # ensure_instance(..., create=True) calls raced the same instance
        # name (one thread's fresh wp core install stomped the other's).
        label_a = ci._cell_label("ci", "abcd", "call-it", {})
        label_b = ci._cell_label("ci", "abcd", "direct", {})
        self.assertNotEqual(label_a, label_b)
        self.assertRegex(label_a, _LABEL_RE)
        self.assertRegex(label_b, _LABEL_RE)

    def test_different_cells_same_job_never_collide(self):
        label_a = ci._cell_label("ci", "abcd", "test", {"php": "8.3"})
        label_b = ci._cell_label("ci", "abcd", "test", {"php": "8.4"})
        self.assertNotEqual(label_a, label_b)

    def test_long_job_id_still_produces_valid_label(self):
        # Labels are capped at 21 chars (^[a-z0-9][a-z0-9_-]{0,20}$) — a
        # realistic long job id must not overflow that.
        label = ci._cell_label("ci", "abcd", "integration-tests-full-matrix",
                               {"php": "8.3", "wp": "6.8"})
        self.assertRegex(label, _LABEL_RE)
        self.assertLessEqual(len(label), 21)


if __name__ == "__main__":
    unittest.main()

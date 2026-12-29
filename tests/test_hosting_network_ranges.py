"""Exercise the hosted range program with an isolated Docker inventory."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from sandbox.commands import hosting
from sandbox.core._hosting import HostingError, HostingRefusal
from sandbox.hosting import blue_green, destroy, local_images, network_ranges
from sandbox.remote_network import store
from sandbox.remote_runtime.protocol import ControlProtocol
from sandbox.resources import network_capacity
from sandbox.services.redaction import redact_text
from tests.subprocess_support import run_test_process
from tests.test_hosting_local_images import _receipt

PROJECT = "sandbox-host-site-preview"
BASE = "services: {}\n"
ENVIRONMENT = "FIXTURE_REV=new\n"
SIDE_VALUE = "ghp_" + "syntheticFixture" * 2
DOCKER = """\
import json, os, stat, sys
from pathlib import Path

root = Path(os.environ["SANDBOX_HOME"])
args = sys.argv[1:]
rows = json.loads((root / "inventory.json").read_text())
if args[:2] == ["network", "ls"]:
    if "--filter" in args:
        key, value = args[-1].removeprefix("label=").split("=", 1)
        rows = [row for row in rows if row["Labels"].get(key) == value]
    for row in rows:
        print(row["Id"])
elif args[:2] == ["network", "inspect"]:
    print(json.dumps(rows))
elif args[:2] == ["network", "rm"]:
    remaining = [row for row in rows if row["Id"] not in args[2:]]
    (root / "inventory.json").write_text(json.dumps(remaining))
elif args[:2] == ["network", "create"]:
    assert args[2:4] == ["--subnet", "10.200.0.0/26"]
elif args[:2] == ["image", "inspect"] and "{{.Id}}" in args:
    print("sha256:fixture")
elif args[:2] == ["image", "inspect"]:
    print(json.dumps({"Id": "sha256:" + "1" * 64, "Os": "linux",
                      "Architecture": "amd64", "RootFS": {"Layers": []}}))
elif args[0] == "compose" and "config" in args:
    env_file = Path(args[args.index("--env-file") + 1])
    assert env_file == Path(os.environ["SANDBOX_HOST_ENV_FILE"])
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    if (root / "side-fixture").exists():
        value = env_file.read_text().split("=", 1)[1].strip()
        if "-" in args:
            assert sys.stdin.read() == "services: {}\\n"
        elif env_file.parent.parent == root / "candidates":
            assert stat.S_IMODE(env_file.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(env_file.with_name("compose.override.yml").stat().st_mode) == 0o600
            assert env_file.with_name("compose.override.yml").read_text() == "services: {}\\n"
            assert (root / "apply-runtime/environment.env").read_text() == "FIXTURE_REV=old\\n"
        model = json.loads((root / "model.json").read_text())
        model["services"] = {"web": {"image": "app:test", "environment": {"FIXTURE_REV": value}}}
        print(value, file=sys.stderr)  # the private renderer must suppress this
        print(json.dumps(model))
    elif "-" in args:
        assert env_file.parent == root / "candidates"
        assert env_file.read_text() == "FIXTURE_REV=new\\n"
        assert sys.stdin.read() == "services: {}\\n"
        if (root / "refuse-config").exists():
            sys.exit(1)
        print((root / "model.json").read_text())
    else:
        override = Path(args[args.index("--profile") - 1])
        assert env_file.read_text() == "FIXTURE_REV=new\\n"
        assert env_file.parent.parent == root / "candidates"
        assert override.parent == env_file.parent
        assert stat.S_IMODE(override.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(override.stat().st_mode) == 0o600
        assert override.read_text() == "services: {}\\n"
        assert "/fixture source/compose.yml" in args
        assert (root / "apply-runtime/environment.env").read_text() == "FIXTURE_REV=old\\n"
        assert (root / "apply-runtime/compose.override.yml").read_text() == "old override\\n"
        image = "app:changed" if (root / "refuse-image").exists() else "app:test"
        print(json.dumps({"services": {"web": {"image": image}}}))
elif args[0] == "compose" and "up" in args:
    project = args[args.index("-p") + 1]
    env_file = Path(args[args.index("--env-file") + 1])
    if project.startswith("sandbox-hostside-"):
        side = Path(args[args.index("-f") + 1])
        assert stat.S_IMODE(side.stat().st_mode) == 0o600
        value = json.loads(side.read_text())["services"]["web"]["environment"]["FIXTURE_REV"]
        assert env_file.read_text() == f"FIXTURE_REV={value}\\n"
        (root / "side-started").touch()
    else:
        (root / "base-started").touch()
elif args[0] == "ps" and "status=running" in args:
    print("base")
elif args[0] in {"info", "ps", "volume", "images", "image", "rmi"}:
    pass
else:
    sys.exit(91)
"""


def network(name: str, subnet: str, *, owner: str = PROJECT, key: str = "default") -> dict:
    return {"Id": name, "Name": name, "IPAM": {"Config": [{"Subnet": subnet}]},
            "Labels": {"com.docker.compose.project": owner, "com.docker.compose.network": key}}


class HostedRangeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        bindir = self.home / "bin"
        bindir.mkdir()
        self.candidates = self.home / "candidates"
        self.candidates.mkdir()
        self.environment = {"HOME": str(self.home), "SANDBOX_HOME": str(self.home),
                            "TMPDIR": str(self.candidates),
                            "PATH": f"{bindir}:/usr/bin:/bin"}
        docker = bindir / "docker"
        docker.write_text(f"#!{sys.executable}\n" + DOCKER)
        docker.chmod(0o700)
        ip = bindir / "ip"
        ip.write_text("#!/bin/sh\nprintf '%s\\n' '[{\"dst\":\"default\"}]'\n")
        ip.chmod(0o700)
        self.inventory([])
        self.model({"default": {}})
        self.store = store.RangeStore(
            {"name": "fixture"}, self.run_host,
            installed_protocol=ControlProtocol(store.RANGES_PROTOCOL, 1))
        self.enterContext(patch.object(network_ranges.remote, "ssh_run", side_effect=self.run_host))

    def run_host(self, _entry, command, timeout=90, input_data=None):
        return run_test_process(["sh", "-c", command], env=self.environment,
                                text=not isinstance(input_data, bytes),
                                capture_output=True, input=input_data, timeout=timeout)

    def inventory(self, rows):
        (self.home / "inventory.json").write_text(json.dumps(rows))

    def model(self, networks, project=PROJECT):
        (self.home / "model.json").write_text(json.dumps({"name": project, "networks": networks}))

    def assign(self):
        self.store.assign("10.200.0.0/20", confirm=True, holder="h-1111111111111111")

    def render(self, project=PROJECT):
        return network_ranges.compose_override(
            {}, home=str(self.home), project=project, source_dir="/fixture",
            compose_files=["compose.yml"], environment=ENVIRONMENT, base=BASE)

    def test_unassigned_host_keeps_base_overlay_without_engine_probe(self):
        (self.home / "bin/docker").unlink()
        self.assertEqual(self.render(), BASE)

    def test_new_networks_get_grants_and_legacy_and_explicit_ipam_keep_addresses(self):
        self.assign()
        self.model({
            "default": {},
            "external": {"external": True, "name": "shared"},
            "legacy": {},
            "pinned": {"ipam": {"config": [{"subnet": "10.200.0.0/26"}]}},
            "v6": {"enable_ipv4": False},
        })
        self.inventory([network(PROJECT + "_legacy", "10.90.0.0/24", key="legacy")])
        expected = BASE + 'networks:\n  "default":\n    ipam:\n      config:\n        - subnet: 10.200.0.64/26\n'
        self.assertEqual(self.render(), expected)
        grant, = self.store.list()["allocations"]
        self.assertEqual(grant["network"], PROJECT + "_default")
        self.assertEqual(grant["owner_kind"], "hosted")
        self.assertEqual(grant["owner_id"], f"hosted:{PROJECT}")
        self.assertEqual(grant["workspace_id"], PROJECT)
        self.assertEqual(self.render(), expected)
        self.assertEqual(self.store.list()["allocations"], [grant])
        admission = network_capacity._normalize_range(self.store.stats())
        self.assertEqual(admission["table"][0]["owner_kind"], "hosted")
        self.assertEqual(network_capacity._release_commands(admission["table"], "fixture"), [])

    def test_drift_and_foreign_name_or_subnet_refuse_without_reallocation(self):
        self.assign()
        self.render()
        grant, = self.store.list()["allocations"]
        name, subnet = grant["network"], grant["subnet"]
        for live in (network(name, "10.99.0.0/24"),
                     network(name, subnet, owner="another-stack"),
                     network("different-name", subnet, owner="another-stack")):
            with self.subTest(live=live):
                self.inventory([live])
                with self.assertRaises(HostingRefusal) as caught:
                    self.render()
                self.assertEqual(caught.exception.code, "range_network_collision")
                self.assertEqual(self.store.list()["allocations"], [grant])

    def test_later_conflict_never_commits_a_partial_allocation(self):
        self.assign()
        self.model({"a": {}, "z": {}})
        self.inventory([network(PROJECT + "_z", "10.90.0.0/24", owner="another-stack", key="z")])
        with self.assertRaisesRegex(HostingRefusal, "range_network_collision"):
            self.render()
        self.assertEqual(self.store.list()["allocations"], [])

    def test_image_and_range_refusals_preserve_the_published_runtime_files(self):
        self.assign()
        runtime_dir = self.home / "apply-runtime"
        runtime_dir.mkdir()
        env_file = runtime_dir / "environment.env"
        override_file = runtime_dir / "compose.override.yml"
        env_file.write_text("FIXTURE_REV=old\n")
        override_file.write_text("old override\n")
        env_file.chmod(0o600)
        override_file.chmod(0o600)
        validated = {"project": "site", "environment": "preview",
                     "compose": {"files": ["compose.yml"], "service": "web", "build": False}}
        runtime = {"environment": ENVIRONMENT, "compose_override": BASE}
        receipt = _receipt()
        receipt["artifacts"]["image-1"]["layers_digest"] = local_images.canonical_digest([])
        source_dir = "/fixture source"

        def assert_unchanged():
            self.assertEqual(env_file.read_text(), "FIXTURE_REV=old\n")
            self.assertEqual(override_file.read_text(), "old override\n")
            self.assertCountEqual(runtime_dir.iterdir(), [env_file, override_file])
            self.assertEqual(list(self.candidates.iterdir()), [])
            self.assertEqual(self.store.list()["allocations"], [])

        image_failure = self.home / "refuse-image"
        image_failure.touch()
        with self.assertRaisesRegex(HostingError, "remote_compose_image_mismatch"):
            hosting._verify_remote_local_image_model(validated, {}, receipt, source_dir, runtime)
        assert_unchanged()
        image_failure.unlink()

        hosting._verify_remote_local_image_model(validated, {}, receipt, source_dir, runtime)
        assert_unchanged()

        config_failure = self.home / "refuse-config"
        config_failure.touch()
        self.inventory([network(PROJECT + "_default", "10.90.0.0/24", owner="foreign")])

        for code in ("range_compose_config_unavailable", "range_network_collision"):
            with self.subTest(code=code):
                with self.assertRaises(HostingRefusal) as caught:
                    hosting._run_compose({}, validated, source_dir, str(runtime_dir), runtime,
                                         remote_home=str(self.home), local_images_verified=True)
                self.assertEqual(caught.exception.code, code)
                assert_unchanged()
            config_failure.unlink(missing_ok=True)

    def apply_with_side(self, *, foreign_side=False, publication_receipt=None):
        self.assign()
        runtime_dir = self.home / "apply-runtime"
        runtime_dir.mkdir()
        previous = {"environment.env": "FIXTURE_REV=old\n", "compose.override.yml": "old override\n"}
        for name, contents in previous.items():
            path = runtime_dir / name
            path.write_text(contents)
            path.chmod(0o600)
        (self.home / "side-fixture").touch()
        inventory = [network(PROJECT + "_default", "10.90.0.0/24")]
        if foreign_side:
            inventory.append(network("sandbox-hostside-site-preview_net", "10.91.0.0/24", owner="foreign"))
        self.inventory(inventory)
        validated = {"project": "site", "environment": "preview", "compose": {
            "files": ["compose.yml"], "service": "web", "container_port": 80, "build": False}}
        validated["deploy"] = {"blue_green_plan": blue_green.validate({}, validated["compose"])}
        runtime = {"environment": f"FIXTURE_REV={SIDE_VALUE}\n", "compose_override": BASE,
                   "compose_project": PROJECT, "loopback_port": 18044}
        edge = Mock()
        route = "proxy_pass http://127.0.0.1:18044;"
        edge.read_previous.return_value = route
        side = hosting._SideLoad({}, validated, runtime, edge=edge, caddy_name=PROJECT,
                                 previous_route=route, previous_entry={"loopback_port": 18044},
                                 runtime_dir=str(runtime_dir), remote_home=str(self.home))

        def audited_run(entry, command, **kwargs):
            self.assertNotIn(SIDE_VALUE, command)
            result = self.run_host(entry, command, **kwargs)
            if "def publish_side(" in command:
                self.assertNotIn(SIDE_VALUE, result.stdout)
                self.assertEqual(result.stderr, "")
                result.stdout = redact_text(result.stdout)
                if kwargs.get("input_data") is None and publication_receipt is not None:
                    if isinstance(publication_receipt, Exception):
                        raise publication_receipt
                    result.stdout = publication_receipt
            return result

        with patch.object(hosting.remote, "ssh_run", side_effect=audited_run), \
                patch.object(hosting.remote, "ssh_run_bounded", side_effect=AssertionError("raw model transport")), \
                patch.object(hosting, "_locked_host_compose_up", side_effect=lambda command, **_: command), \
                patch.object(hosting, "_record_built_images"), \
                patch.object(hosting, "_verify_remote_health"):
            if foreign_side:
                with self.assertRaises(HostingRefusal) as caught:
                    hosting._run_compose({}, validated, "/fixture source", str(runtime_dir), runtime,
                                         side_load=side, remote_home=str(self.home))
                self.assertEqual(caught.exception.code, "range_network_collision")
                self.assertEqual({p.name: p.read_text() for p in runtime_dir.iterdir()}, previous)
                self.assertEqual(self.store.list()["allocations"], [])
            elif publication_receipt is not None:
                with self.assertRaisesRegex(HostingError, "blue_green_side_publication_unknown"):
                    hosting._run_compose({}, validated, "/fixture source", str(runtime_dir), runtime,
                                         side_load=side, remote_home=str(self.home))
                self.assertTrue((runtime_dir / "side.compose.json").is_file())
            else:
                hosting._run_compose({}, validated, "/fixture source", str(runtime_dir), runtime,
                                     side_load=side, remote_home=str(self.home))
                published = json.loads((runtime_dir / "side.compose.json").read_text())
                self.assertEqual(published["services"]["web"]["environment"]["FIXTURE_REV"], SIDE_VALUE)
        self.assertEqual(list(self.candidates.iterdir()), [])
        if foreign_side or publication_receipt is not None:
            self.assertFalse(side.serving)
            self.assertFalse((self.home / "side-started").exists())
            self.assertFalse((self.home / "base-started").exists())
            edge.configure.assert_not_called()
        else:
            self.assertTrue(side.serving)
            self.assertTrue((self.home / "side-started").exists())
            self.assertTrue((self.home / "base-started").exists())
            edge.configure.assert_called_once()

    def test_side_collision_preserves_the_existing_runtime_files(self):
        self.apply_with_side(foreign_side=True)

    def test_side_receives_the_exact_provider_value_and_only_metadata_is_emitted(self):
        self.assertEqual(redact_text(SIDE_VALUE), "[REDACTED]")
        self.apply_with_side()

    def test_missing_side_publication_receipt_stops_both_projects(self):
        self.apply_with_side(publication_receipt="")

    def test_side_teardown_and_host_destroy_release_only_after_absence(self):
        self.assign()
        self.render()
        side = network_ranges.side_subnet({}, str(self.home), PROJECT)
        self.assertEqual(side, "10.200.0.64/26")
        side_only = network_ranges.release_command(str(self.home), PROJECT, side_only=True)
        remove = network_ranges.release_command(str(self.home), PROJECT)
        base = network(PROJECT + "_default", "10.200.0.0/26")
        side_row = network("sandbox-hostside-site-preview_net", side)
        side_row["Labels"] = {"sandbox.hostside": PROJECT}
        self.inventory([base, side_row])
        self.assertNotEqual(self.run_host({}, side_only).returncode, 0)
        self.assertNotEqual(self.run_host({}, remove).returncode, 0)
        self.assertEqual(len(self.store.list()["allocations"]), 2)
        self.inventory([base])
        self.assertEqual(self.run_host({}, side_only).returncode, 0)
        self.assertEqual(self.store.release_owner(workspace_id=PROJECT), 0)
        self.assertEqual(len(self.store.list()["allocations"]), 1)
        self.inventory([])
        teardown = destroy._remote_teardown_command(PROJECT, destroy._paths(str(self.home), "site", "preview"))
        self.assertIn(remove, teardown)
        self.assertEqual(self.run_host({}, remove).returncode, 0)
        self.assertEqual(self.store.list()["allocations"], [])

    def test_other_allocator_cannot_reserve_a_hosted_network_name(self):
        self.assign()
        self.render()
        with self.assertRaises(store.ranges.RangeError) as caught:
            self.store.allocate(owner_kind="workspace", owner_id="fixture", workspace_id="fixture",
                                networks=[PROJECT + "_default"])
        self.assertEqual(caught.exception.code, "range_network_collision")

    def test_long_project_teardown_releases_only_its_own_grants(self):
        self.assign()
        target = "fixture-" + "x" * 115
        name = destroy.compose_name(target, "preview")
        other = destroy.compose_name(target + "-other", "preview")
        self.model({"default": {}}, other)
        self.render(other)
        other_grant, = self.store.list()["allocations"]
        paths = destroy._paths(str(self.home), target, "preview")
        teardown = destroy._remote_teardown_command(name, paths)
        # A legacy target with no allocation can still be removed on an assigned host.
        self.assertEqual(self.run_host({}, teardown).returncode, 0)

        self.model({"default": {}}, name)
        overlay = self.render(name)
        side_subnet = network_ranges.side_subnet({}, str(self.home), name)
        self.assertEqual(self.render(name), overlay)
        allocations = self.store.list()["allocations"]
        self.assertEqual(len(allocations), 3)
        self.assertEqual(len({row["owner_id"] for row in allocations}), 3)
        self.assertTrue(all(len(row[key]) <= 128 for row in allocations
                            for key in ("owner_id", "workspace_id")))
        base = next(row for row in allocations if row["network"] == name + "_default")
        side = network(f"sandbox-hostside-{target}-preview_net", side_subnet, owner=name)
        side["Labels"] = {"sandbox.hostside": name}
        other_network = network(other_grant["network"], other_grant["subnet"], owner=other)
        self.inventory([network(base["network"], base["subnet"], owner=name), side, other_network])

        result = self.run_host({}, teardown)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("removed", result.stdout.split())
        self.assertEqual(self.store.list()["allocations"], [other_grant])
        self.assertEqual(json.loads((self.home / "inventory.json").read_text()), [other_network])


if __name__ == "__main__":
    unittest.main()

"""Focused regressions for locally built hosted-image receipts."""
from __future__ import annotations

import io
import json
import shlex
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.commands import hosting as hosting_cmd
from sandbox.hosting import local_images
from tests.subprocess_support import synthetic_environment


def _receipt():
    service_digest = local_images.canonical_digest({"image": "app:test", "build": {}})
    body = {
        "schema": local_images.RECEIPT_SCHEMA,
        "project": "app", "environment": "development",
        "compose_project": "sandbox-host-app-development",
        "commit": "a" * 40, "source_revision": "a" * 40,
        "source_root_relative": ".", "platform": "linux/amd64",
        "built_at": "2026-10-16T00:00:00Z", "builder": {
            "engine_platform": "linux/amd64", "engine_version": None,
            "compose_version": None},
        "build_config_digest": local_images.canonical_digest({"web": service_digest}),
        "services": {"web": {"role": "primary", "image": "app:test",
                    "build_digest": service_digest, "source": "built",
                    "artifact": "image-1"}},
        "artifacts": {"image-1": {"refs": ["app:test"],
                    "image_id": "sha256:" + "1" * 64,
                    "builder_image_id": "sha256:" + "3" * 64,
                    "manifest_digest": "sha256:" + "2" * 64,
                    "config_digest": "sha256:" + "1" * 64,
                    "layers_digest": "sha256:" + "4" * 64,
                    "platform": "linux/amd64", "archive": "image-1.tar",
                    "archive_sha256": "sha256:" + "5" * 64,
                    "archive_bytes": 10}},
    }
    return local_images.seal_receipt(body)


class LocalImageReceiptTests(unittest.TestCase):
    def test_receipt_accepts_exact_portable_engine_id(self):
        receipt = _receipt()
        self.assertEqual(local_images.validate_receipt(receipt), receipt)
        observation = {"images": {"app:test": {"present": True,
            "id": "sha256:" + "1" * 64, "platform": "linux/amd64",
            "layers_digest": "sha256:" + "4" * 64, "repo_digests": []}}}
        mismatches, verified = local_images.compare_images(receipt, observation)
        self.assertEqual(mismatches, [])
        self.assertEqual(verified["app:test"]["id"], "sha256:" + "1" * 64)

    def test_manifest_or_config_alias_does_not_replace_exact_engine_id(self):
        v1_receipt = _receipt()
        v2_receipt = SharedBundleReceiptTests.receipt()
        manifest_id = "sha256:" + "2" * 64
        builder_id = "sha256:" + "3" * 64
        config_id = "sha256:" + "1" * 64
        layers_id = "sha256:" + "4" * 64

        # V1 remains config_digest-only on every image store regardless of flags.
        for store in (None, "classic", "containerd", "other"):
            for verified_flag in (False, True):
                for observed_id in (manifest_id, builder_id):
                    observation = {"image_store": store, "images": {"app:test": {
                        "present": True, "id": observed_id, "platform": "linux/amd64",
                        "layers_digest": layers_id, "repo_digests": []}}}
                    mismatches, _ = local_images.compare_images(
                        v1_receipt, observation, manifest_binding_verified=verified_flag)
                    self.assertEqual(mismatches[0]["code"], "image_id_mismatch")

        # V2 refuses manifest_digest & builder_image_id on classic/unproven stores, and
        # refuses unverified manifest_digest or builder_image_id on containerd.
        for store, verified_flag, observed_id, expected_code in (
            ("classic", True, manifest_id, "image_id_mismatch"),
            ("classic", True, builder_id, "image_id_mismatch"),
            (None, True, manifest_id, "image_id_mismatch"),
            ("other", True, manifest_id, "image_id_mismatch"),
            ("containerd", False, manifest_id, "image_id_mismatch"),
            ("containerd", True, builder_id, "image_id_mismatch"),
        ):
            observation = {"image_store": store, "images": {"app:test": {
                "present": True, "id": observed_id, "platform": "linux/amd64",
                "layers_digest": layers_id, "repo_digests": []}}}
            mismatches, _ = local_images.compare_images(
                v2_receipt, observation, manifest_binding_verified=verified_flag)
            self.assertEqual(mismatches[0]["code"], expected_code)

        # Containerd accepts v2 manifest_digest only when binding is verified and
        # platform + layers_digest also match.
        good_obs = {"image_store": "containerd", "images": {"app:test": {
            "present": True, "id": manifest_id, "platform": "linux/amd64",
            "layers_digest": layers_id, "repo_digests": []}}}
        mismatches, verified = local_images.compare_images(
            v2_receipt, good_obs, manifest_binding_verified=True)
        self.assertEqual(mismatches, [])
        self.assertEqual(verified["app:test"]["id"], manifest_id)

        # Classic store still accepts config_digest.
        classic_obs = {"image_store": "classic", "images": {"app:test": {
            "present": True, "id": config_id, "platform": "linux/amd64",
            "layers_digest": layers_id, "repo_digests": []}}}
        mismatches, verified = local_images.compare_images(
            v2_receipt, classic_obs, manifest_binding_verified=True)
        self.assertEqual(mismatches, [])
        self.assertEqual(verified["app:test"]["id"], config_id)

        # Missing manifest_digest cannot be bypassed by containerd flag.
        no_manifest = json.loads(json.dumps(v2_receipt))
        no_manifest["artifacts"]["image-1"]["manifest_digest"] = None
        mismatches, _ = local_images.compare_images(
            no_manifest, good_obs, manifest_binding_verified=True)
        self.assertEqual(mismatches[0]["code"], "image_id_mismatch")

        # Mismatched platform or layers still refuse even with verified manifest_digest.
        bad_layers = json.loads(json.dumps(good_obs))
        bad_layers["images"]["app:test"]["layers_digest"] = "sha256:" + "9" * 64
        self.assertEqual(local_images.compare_images(
            v2_receipt, bad_layers, manifest_binding_verified=True)[0][0]["code"], "image_layers_mismatch")

    def test_probe_image_store_detection_and_local_model_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            bin_dir = Path(directory, "bin")
            bin_dir.mkdir()
            mode_file = Path(directory, "mode.txt")
            docker_bin = bin_dir / "docker"
            docker_bin.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                f"mode = open({str(mode_file)!r}).read().strip()\n"
                "args = sys.argv[1:]\n"
                "if args[:2] == ['version', '--format']:\n"
                "    print('linux/amd64')\n"
                "elif args[:2] == ['info', '--format']:\n"
                "    if mode == 'forbid': sys.exit(99)\n"
                "    if mode == 'containerd': print('[[\"driver-type\",\"io.containerd.snapshotter.v1\"]]')\n"
                "    elif mode == 'classic': print('[[\"Backing Filesystem\",\"extfs\"]]')\n"
                "    elif mode == 'empty': print('[]')\n"
                "    elif mode == 'bad_json': print('{not-json')\n"
                "    else: sys.exit(1)\n"
                "elif args[:2] == ['image', 'inspect']:\n"
                "    sys.exit(1)\n"
            )
            docker_bin.chmod(0o755)
            env = synthetic_environment({"PATH": f"{bin_dir}:{local_images.local_environment({})['PATH']}"})

            for mode, kwargs, expected_store in (
                ("containerd", {"engine": True}, "containerd"),
                ("classic", {"refs": ["app:test"]}, "classic"),
                ("empty", {"engine": True}, None),
                ("bad_json", {"engine": True}, None),
                ("fail", {"engine": True}, None),
            ):
                mode_file.write_text(mode)
                obs = local_images.parse_probe_output(
                    local_images._probe_local(local_images.probe_argv(**kwargs), env))
                self.assertEqual(obs["image_store"], expected_store, mode)

            # observe_local_model (engine=False, refs=[]) must never invoke docker info.
            mode_file.write_text("forbid")
            config = {"services": {"web": {"image": "app:test", "build": {"context": "."}}}}
            local_obs = local_images.observe_local_model(
                config_command="printf %s " + shlex.quote(json.dumps(config)),
                services=["web"], roots={}, environment=env)
            self.assertIsNone(local_obs["image_store"])
            self.assertIsNone(local_obs["config_error"])

    def test_receipt_retains_distinct_store_specific_builder_id(self):
        receipt = _receipt()
        self.assertNotEqual(receipt["artifacts"]["image-1"]["builder_image_id"],
                            receipt["artifacts"]["image-1"]["image_id"])
        self.assertEqual(local_images.validate_receipt(receipt), receipt)

    def test_tagged_digest_reference_matches_normalized_repo_digest(self):
        receipt = _receipt()
        receipt["services"]["web"].update({
            "image": "docker.io/library/mysql:8.0@sha256:" + "a" * 64,
            "source": "pinned", "artifact": None})
        receipt["artifacts"] = {}
        receipt["build_config_digest"] = local_images.canonical_digest(
            {"web": receipt["services"]["web"]["build_digest"]})
        receipt = local_images.seal_receipt({
            key: value for key, value in receipt.items() if key != "receipt_digest"})
        observation = {"images": {receipt["services"]["web"]["image"]: {
            "present": True, "id": "sha256:" + "b" * 64,
            "platform": "linux/amd64", "layers_digest": "sha256:" + "c" * 64,
            "repo_digests": ["mysql@sha256:" + "a" * 64]}}}
        mismatches, verified = local_images.compare_images(receipt, observation)
        self.assertEqual(mismatches, [])
        self.assertIn(receipt["services"]["web"]["image"], verified)

    def test_secret_value_in_build_arg_or_label_refuses_without_echo(self):
        secret = "fake-secret-one"
        for build in (
                {"context": ".", "args": {"TOKEN": secret}},
                {"context": ".", "labels": {"unsafe": "prefix-" + secret}}):
            config = {"services": {"web": {"image": "app:test", "build": build}}}
            command = "printf %s " + shlex.quote(json.dumps(config))
            observation = local_images.observe_local_model(
                config_command=command, services=["web"], roots={},
                environment=synthetic_environment({"GITHUB_TOKEN": secret}),
                symbolic_secrets={"GITHUB_TOKEN"})
            self.assertEqual(observation["config_error"], "secret_exposed")
            self.assertNotIn(secret, json.dumps(observation))

    def test_declared_secret_name_cannot_be_a_build_arg(self):
        config = {"services": {"web": {"image": "app:test", "build": {
            "context": ".", "args": {"SENTRY_AUTH_TOKEN": "unused"}}}}}
        observation = local_images.observe_local_model(
            config_command="printf %s " + shlex.quote(json.dumps(config)),
            services=["web"], roots={}, environment=synthetic_environment(),
            symbolic_secrets={"SENTRY_AUTH_TOKEN"})
        self.assertEqual(observation["config_error"], "secret_exposed")

    def test_nonbuilt_unpinned_image_refuses_before_pull_or_archive(self):
        validated = {"project": "app", "environment": "development",
                     "compose": {"service": "web"}}
        observation = {"schema": 1, "engine": "linux/amd64",
                       "config_error": None, "images": {},
                       "remote_receipt": None,
                       "services": {"web": {"present": True,
                           "image": "redis:7", "pull_policy": None,
                           "build": False,
                           "build_digest": local_images.canonical_digest(
                               {"image": "redis:7", "build": None})}}}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(local_images, "_probe_local",
                          return_value=json.dumps(observation)):
            with self.assertRaisesRegex(local_images.LocalImageError,
                                        "local_images_image_unpinned"):
                local_images.build_local_images(
                    validated=validated, commit="a" * 40,
                    source_revision="a" * 40, config_command="unused",
                    build_command=lambda _services: "unused",
                    compose_project="sandbox-host-app-development",
                    source_dir=directory, runtime_dir=directory,
                    output_dir=Path(directory, "output"), platform="linux/amd64",
                    environment=synthetic_environment(), timeout=1)

    def test_receipt_load_is_bounded_and_tamper_evident(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "receipt.json")
            receipt = _receipt()
            path.write_text(json.dumps(receipt))
            path.chmod(0o600)
            self.assertEqual(local_images.load_receipt(path)[0], receipt)
            receipt["project"] = "other"
            path.write_text(json.dumps(receipt))
            with self.assertRaisesRegex(local_images.LocalImageError, "receipt digest"):
                local_images.load_receipt(path)

    def test_receipt_target_components_refuse_before_path_use(self):
        for key, value in (
                ("project", "../../victim/deploy-src/app"),
                ("project", "/absolute"), ("environment", "../production"),
                ("environment", "production/child"),
                ("compose_project", "../sandbox-host-app-development"),
                ("compose_project", "sandbox-host-other-development"),
                ("compose_project", "UPPERCASE")):
            with self.subTest(key=key, value=value):
                receipt = _receipt()
                receipt[key] = value
                receipt = local_images.seal_receipt(receipt)
                with self.assertRaises(local_images.LocalImageError):
                    local_images.validate_receipt(receipt)

    def test_docker_client_selection_cannot_change_service_image(self):
        for key in local_images._LOCAL_ENVIRONMENT_KEYS:
            with self.subTest(key=key):
                # A shell-only stand-in for Compose's variable interpolation.
                command = "printf '%s' \"{\\\"services\\\":{\\\"web\\\":{\\\"image\\\":\\\"app:${" + key + ":-default}\\\"}}}\""
                observation = local_images.observe_local_model(
                    config_command=command, services=["web"], roots={},
                    environment=synthetic_environment({key: "desktop-linux"}))
                self.assertEqual(observation["config_error"],
                                 "docker_client_interpolation")
                self.assertTrue(local_images.compare_compose_model(_receipt(), observation))

    def test_docker_client_selection_can_still_select_builder_for_literal_images(self):
        config = {"services": {"web": {"image": "app:test"}}}
        observation = local_images.observe_local_model(
            config_command="printf %s " + shlex.quote(json.dumps(config)),
            services=["web"], roots={},
            environment=synthetic_environment({"DOCKER_CONTEXT": "desktop-linux"}))
        self.assertIsNone(observation["config_error"])
        self.assertEqual(observation["services"]["web"]["image"], "app:test")

    def test_parent_environment_is_not_enumerated(self):
        from unittest.mock import patch
        with patch.object(local_images.os, "environ", {
                "UNDECLARED_SECRET": "must-not-pass", "DOCKER_HOST": "unix:///safe"}):
            result = local_images.local_environment({"EXPLICIT": "yes"})
        self.assertNotIn("UNDECLARED_SECRET", result)
        self.assertEqual(result["DOCKER_HOST"], "unix:///safe")
        self.assertEqual(result["EXPLICIT"], "yes")

    def test_build_local_uses_validated_source_root_and_all_profiles(self):
        commit = "a" * 40
        published = "b" * 40
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory, "checkout")
            checkout.mkdir()
            output = Path(directory, "output")
            captured = {}

            def materialize(_checkout, _commit, destination):
                (destination / "config").mkdir(parents=True)
                (destination / "site").mkdir()

            def validate(selected, environment):
                source = Path(selected).parent / "site"
                return {
                    "project": "app", "environment": environment,
                    "project_root": str(source), "source_root": str(source),
                    "compose": {"build": False, "files": ["compose.yml"],
                                "service": "web", "background_services": [],
                                "init_services": ["migrate"]},
                    "secrets": {"values": {"BROWSER_DSN": "synthetic-fingerprint-dsn"}, "required": {}, "generated": {}},
                    "deploy": {"derived_environment": {"BUILD_FP": {"provider": "hmac_sha256_v1", "inputs": {"BROWSER_DSN": "value"}}}},
                }

            def build(**kwargs):
                captured.update(kwargs)
                captured["rendered_environment"] = Path(kwargs["runtime_dir"], "environment.env").read_text()
                return {"project": "app", "environment": "development",
                        "commit": commit, "platform": "linux/amd64",
                        "receipt_digest": "sha256:" + "c" * 64,
                        "services": {"web": {}, "migrate": {}},
                        "artifacts": {"image-1": {}}}

            args = SimpleNamespace(project_dir=str(checkout), environment="development",
                                   revision=commit, timeout=60, json=True)
            clean = SimpleNamespace(returncode=0, stdout="")
            with patch.object(hosting_cmd.subprocess, "run", return_value=clean), \
                 patch.object(local_images, "resolve_commit",
                              return_value=(commit, checkout, "config")), \
                 patch.object(local_images, "materialize_checkout",
                              side_effect=materialize), \
                 patch.object(hosting_cmd.hosting, "validate_manifest",
                              side_effect=validate), \
                 patch("sandbox.config.descriptors.primary_config", return_value=None), \
                 patch.object(hosting_cmd.remote, "_source_tree_commit",
                              return_value=(published, checkout)) as source_commit, \
                 patch.object(hosting_cmd, "_secret_status", return_value=({}, [])), \
                 patch.object(hosting_cmd.hosting, "compose_project_name",
                              return_value="sandbox-host-app-development"), \
                 patch.object(local_images, "default_output_directory",
                              return_value=output), \
                 patch.object(local_images, "build_local_images", side_effect=build), \
                 patch("builtins.print"):
                hosting_cmd._cmd_host_image_build_local(args)

            source = source_commit.call_args.args[0]
            self.assertEqual(source.name, "site")
            self.assertEqual(source_commit.call_args.args[1], source)
            self.assertEqual(captured["source_dir"], str(source))
            self.assertEqual(captured["source_root_relative"], "site")
            fingerprint = captured["environment"]["BUILD_FP"]
            self.assertRegex(fingerprint, r"^[0-9a-f]{32}$")
            self.assertIn("BUILD_FP=" + fingerprint, captured["rendered_environment"])
            self.assertIn("--env-file", captured["config_command"])
            self.assertIn("--env-file", captured["build_command"](["web"]))
            self.assertIn("--profile '*' config --format json",
                          captured["config_command"])
            self.assertIn(str(source / "compose.yml"), captured["config_command"])

    def test_build_local_reads_owner_scoped_items_and_never_shows_their_values(self):
        value = "opaque-synthetic-item-7"
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory, "checkout")
            checkout.mkdir()
            secrets = {"values": {}, "required": {"APP_PASSWORD": "SOURCE"}, "generated": {},
                       "provider_profiles": {"SOURCE": "database"}}

            def validate(selected, environment):
                return {"project": "app", "environment": environment,
                        "project_root": str(selected), "source_root": str(selected),
                        "compose": {"build": False, "files": ["compose.yml"], "service": "web"},
                        "secrets": secrets, "deploy": {}}

            def build(**kwargs):
                self.assertEqual(kwargs["environment"]["APP_PASSWORD"], value)
                if kwargs["progress"]:
                    kwargs["progress"](f"step {value} done")
                raise local_images.LocalImageError("local_images_build_failed", f"service {value} failed")

            def run(as_json):
                args = SimpleNamespace(project_dir=str(checkout), environment="production",
                                       revision="a" * 40, timeout=60, json=as_json)
                output = io.StringIO()
                clean = SimpleNamespace(returncode=0, stdout="")
                with patch.object(hosting_cmd.subprocess, "run", return_value=clean), \
                     patch.object(local_images, "resolve_commit", return_value=("a" * 40, checkout, ".")), \
                     patch.object(local_images, "materialize_checkout",
                                  side_effect=lambda _checkout, _commit, target: target.mkdir()), \
                     patch.object(hosting_cmd.hosting, "validate_manifest", side_effect=validate), \
                     patch("sandbox.config.descriptors.primary_config", return_value=None), \
                     patch.object(hosting_cmd.remote, "_source_tree_commit",
                                  return_value=("b" * 40, checkout)), \
                     patch("sandbox.hosting.secret_resolution.resolve_provider_values",
                           return_value={"SOURCE": value}) as resolve, \
                     patch.object(local_images, "build_local_images", side_effect=build) as built, \
                     redirect_stdout(output), redirect_stderr(output), self.assertRaises(SystemExit):
                    hosting_cmd._cmd_host_image_build_local(args)
                return output.getvalue(), resolve, built

            shown, resolve, built = run(True)
            self.assertIn("hosting_secret_profile_denied", shown)
            resolve.assert_not_called()
            built.assert_not_called()
            secrets["provider_scope"] = "owner"
            for as_json in (True, False):
                with self.subTest(json=as_json):
                    shown, resolve, built = run(as_json)
                    built.assert_called_once()
                    # The copy of the commit has no origin of its own; its checkout has.
                    self.assertEqual(resolve.call_args.args[0]["checkout_root"], str(checkout))
                    self.assertNotIn(value, shown)
                    self.assertIn("service [REDACTED] failed", shown)
            self.assertIn("step [REDACTED] done", shown)

    def test_build_local_resolves_symlinked_temporary_directory(self):
        import os
        commit = "a" * 40
        published = "b" * 40
        with tempfile.TemporaryDirectory() as directory:
            real_tmp = Path(directory, "real").resolve()
            real_tmp.mkdir()
            link_tmp = Path(directory, "link")
            os.symlink(real_tmp, link_tmp)
            checkout = Path(directory, "checkout")
            checkout.mkdir()
            output = Path(directory, "output")
            captured = {}

            class _TempDir:
                def __enter__(self):
                    return str(link_tmp)
                def __exit__(self, *_args):
                    return False

            def materialize(_checkout, _commit, destination):
                destination.mkdir(parents=True)

            def validate(selected, environment):
                source = Path(selected)
                return {
                    "project": "app", "environment": environment,
                    "project_root": str(source), "source_root": str(source),
                    "compose": {"build": False, "files": ["compose.yml"],
                                "service": "web", "background_services": [],
                                "init_services": []},
                    "secrets": {"values": {}, "required": {}, "generated": {}},
                    "deploy": {},
                }

            def build(**kwargs):
                captured.update(kwargs)
                return {"project": "app", "environment": "development",
                        "commit": commit, "platform": "linux/amd64",
                        "receipt_digest": "sha256:" + "c" * 64,
                        "services": {"web": {}},
                        "artifacts": {"image-1": {}}}

            args = SimpleNamespace(project_dir=str(checkout), environment="development",
                                   revision=commit, timeout=60, json=True)
            clean = SimpleNamespace(returncode=0, stdout="")
            with patch.object(hosting_cmd.tempfile, "TemporaryDirectory", return_value=_TempDir()), \
                 patch.object(hosting_cmd.subprocess, "run", return_value=clean), \
                 patch.object(local_images, "resolve_commit", return_value=(commit, checkout, ".")), \
                 patch.object(local_images, "materialize_checkout", side_effect=materialize), \
                 patch.object(hosting_cmd.hosting, "validate_manifest", side_effect=validate), \
                 patch("sandbox.config.descriptors.primary_config", return_value=None), \
                 patch.object(hosting_cmd.remote, "_source_tree_commit", return_value=(published, checkout)), \
                 patch.object(hosting_cmd, "_secret_status", return_value=({}, [])), \
                 patch.object(hosting_cmd.hosting, "compose_project_name", return_value="sandbox-host-app-development"), \
                 patch.object(local_images, "default_output_directory", return_value=output), \
                 patch.object(local_images, "build_local_images", side_effect=build), \
                 patch("builtins.print"):
                hosting_cmd._cmd_host_image_build_local(args)

            self.assertEqual(captured["source_root_relative"], ".")


class SharedBundleReceiptTests(unittest.TestCase):
    @staticmethod
    def receipt():
        value = _receipt()
        artifact = value['artifacts']['image-1']
        bundle = {k: artifact.pop(k) for k in ('archive', 'archive_sha256', 'archive_bytes')}
        bundle.update(archive='bundle-1.tar', members=['image-1'])
        return local_images.seal_receipt({**value, 'schema': local_images.RECEIPT_SCHEMA_V2,
                                          'bundles': {'bundle-1': bundle}})

    def test_v2_separates_transport_and_preserves_exact_identity_comparison(self):
        value = self.receipt()
        self.assertEqual(local_images.validate_receipt(value), value)
        self.assertEqual(local_images.accepted_ids(value['artifacts']['image-1']),
                         {'sha256:' + '1' * 64})
        self.assertEqual(local_images.accepted_ids(value['artifacts']['image-1'], allow_verified_manifest=True),
                         {'sha256:' + '1' * 64, 'sha256:' + '2' * 64})
        remote = local_images.remote_receipt_document(value, {}, verified_at='synthetic')
        self.assertEqual(remote['schema'], local_images.REMOTE_RECEIPT_SCHEMA_V2)
        self.assertEqual(remote['local_receipt'], value)

    def test_validate_remote_v2_and_compare_remote_receipt_containerd_policy(self):
        value = self.receipt()
        manifest_id = 'sha256:' + '2' * 64
        builder_id = 'sha256:' + '3' * 64
        manifest_doc = local_images.remote_receipt_document(
            value, {'app:test': {'id': manifest_id, 'artifact': 'image-1'}}, verified_at='synthetic')
        builder_doc = local_images.remote_receipt_document(
            value, {'app:test': {'id': builder_id, 'artifact': 'image-1'}}, verified_at='synthetic')
        with self.assertRaises(local_images.LocalImageError):
            local_images.validate_remote_v2(manifest_doc)
        local_images.validate_remote_v2(manifest_doc, allow_verified_manifest=True)
        with self.assertRaises(local_images.LocalImageError):
            local_images.validate_remote_v2(builder_doc, allow_verified_manifest=True)

        self.assertEqual(local_images.compare_remote_receipt(
            value, {'image_store': 'containerd', 'remote_receipt': {'state': 'present', 'document': manifest_doc}}), [])
        for store in ('classic', None, 'other'):
            self.assertEqual(local_images.compare_remote_receipt(
                value, {'image_store': store, 'remote_receipt': {'state': 'present', 'document': manifest_doc}}),
                [{'code': 'remote_receipt_mismatch'}])
        self.assertEqual(local_images.compare_remote_receipt(
            value, {'image_store': 'containerd', 'remote_receipt': {'state': 'present', 'document': builder_doc}}),
            [{'code': 'remote_receipt_mismatch'}])

    def test_v2_rejects_incomplete_duplicate_extra_or_unbounded_members(self):
        import copy
        for field, bad in (('members', []), ('members', ['image-1', 'image-1']),
                           ('members', ['image-1', 'image-2']), ('archive', '../bundle-1.tar'),
                           ('archive_bytes', True), ('archive_bytes', 2**50),
                           ('extra', 'field')):
            value = copy.deepcopy(self.receipt())
            value['bundles']['bundle-1'][field] = bad
            with self.subTest(field=field, bad=bad), self.assertRaises(local_images.LocalImageError):
                local_images.validate_receipt(local_images.seal_receipt(value))

    def test_v2_rejects_extra_image_refs_and_digest_tampering(self):
        value = self.receipt()
        value['artifacts']['image-1']['refs'].append('unreceipted:tag')
        with self.assertRaises(local_images.LocalImageError):
            local_images.validate_receipt(local_images.seal_receipt(value))
        value = self.receipt()
        value['bundles']['bundle-1']['archive_bytes'] += 1
        with self.assertRaises(local_images.LocalImageError):
            local_images.validate_receipt(value)

    def test_bundle_resolves_configs_and_refuses_extra_tags_platform_and_members(self):
        import hashlib
        import io
        import tarfile
        config = json.dumps({'os':'linux','architecture':'amd64',
                             'rootfs':{'diff_ids':[]}}).encode()
        digest = hashlib.sha256(config).hexdigest()
        image = {'refs':['app:test'], 'config_digest':'sha256:'+digest,
                 'layers_digest':local_images.canonical_digest([]),
                 'manifest_digest':None, 'platform':'linux/amd64'}
        with tempfile.TemporaryDirectory() as directory:
            for change in ('valid', 'extra-tag', 'extra-member', 'wrong-platform', 'missing-config'):
                path = Path(directory, change+'.tar')
                manifest = [{'Config':digest+'.json', 'RepoTags':['app:test'], 'Layers':[]}]
                selected = dict(image)
                if change == 'extra-tag': manifest[0]['RepoTags'].append('extra:test')
                if change == 'wrong-platform': selected['platform'] = 'linux/arm64'
                entries = {'manifest.json':json.dumps(manifest).encode(), digest+'.json':config}
                if change == 'extra-member': entries['unbound.json'] = b'{}'
                if change == 'missing-config': del entries[digest+'.json']
                with tarfile.open(path, 'w') as archive:
                    for name, data in entries.items():
                        member = tarfile.TarInfo(name); member.size = len(data)
                        archive.addfile(member, io.BytesIO(data))
                if change == 'valid':
                    self.assertEqual(local_images.bundle_identities(path, {'image-1':selected})
                                     ['image-1']['config_digest'], 'sha256:'+digest)
                else:
                    with self.subTest(change=change), self.assertRaises(local_images.LocalImageError):
                        local_images.bundle_identities(path, {'image-1':selected})

    def test_v2_rejects_repeated_config_identity_even_with_different_refs(self):
        import copy
        value = self.receipt()
        second = copy.deepcopy(value['artifacts']['image-1'])
        second['refs'] = ['second:test']
        value['artifacts']['image-2'] = second
        value['services']['second'] = {**value['services']['web'], 'role':'background',
                                       'image':'second:test', 'artifact':'image-2'}
        value['bundles']['bundle-1']['members'].append('image-2')
        value['build_config_digest'] = local_images.canonical_digest(
            {k:v['build_digest'] for k,v in value['services'].items()})
        with self.assertRaises(local_images.LocalImageError):
            local_images.validate_receipt(local_images.seal_receipt(value))

    def test_v2_malformed_service_reference_refuses_with_receipt_error(self):
        value = self.receipt()
        value['services']['web']['artifact'] = []
        with self.assertRaises(local_images.LocalImageError) as raised:
            local_images.validate_receipt(local_images.seal_receipt(value))
        self.assertEqual(raised.exception.code, 'local_images_receipt_invalid')

    def test_oversized_local_receipt_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, 'receipt.json')
            path.write_bytes(b' ' * (local_images.MAX_RECEIPT_BYTES + 1))
            path.chmod(0o600)
            with self.assertRaises(local_images.LocalImageError) as raised:
                local_images.load_receipt(path)
            self.assertEqual(raised.exception.code, 'local_images_receipt_invalid')


def _review_oci_archive(path, issue=None):
    """A self-contained two-layer save; semantic mutations keep hashes valid."""
    import hashlib
    import io
    import tarfile
    def digest(data):
        return 'sha256:' + hashlib.sha256(data).hexdigest()
    layers = [b'first-layer', b'second-layer']
    diff_ids = [digest(data) for data in layers]
    config = json.dumps({'os':'linux', 'architecture':'amd64',
                         'rootfs':{'type':'layers', 'diff_ids':diff_ids}}).encode()
    cd = digest(config)
    layer_paths = ['blobs/sha256/' + value[7:] for value in diff_ids]
    node = {'schemaVersion':2, 'config':{'digest':cd, 'size':len(config)},
            'layers':[{'digest':value, 'size':len(data)}
                      for value,data in zip(diff_ids,layers)]}
    if issue == 'layer-order': node['layers'].reverse()
    if issue == 'layer-size': node['layers'][0]['size'] += 1
    if issue == 'config-size': node['config']['size'] += 1
    if issue == 'nested-index': node = {'manifests':[]}
    manifest_data = json.dumps(node).encode()
    md = digest(manifest_data)
    descriptor = {'digest':md, 'size':len(manifest_data),
                  'platform':{'os':'linux', 'architecture':'amd64'},
                  'annotations':{'io.containerd.image.name':'docker.io/library/app:test'}}
    if issue == 'platform': descriptor['platform']['architecture'] = 'arm64'
    if issue == 'tag': descriptor['annotations']['io.containerd.image.name'] = 'foreign:test'
    if issue == 'descriptor-size': descriptor['size'] += 1
    index = {'manifests':[descriptor]}
    if issue == 'duplicate-tag': index['manifests'].append(descriptor)
    entries = {'manifest.json':json.dumps([{'Config':'blobs/sha256/'+cd[7:],
                 'RepoTags':['app:test'], 'Layers':layer_paths}]).encode(),
               'index.json':json.dumps(index).encode(), 'oci-layout':b'{"imageLayoutVersion":"1.0.0"}',
               'blobs/sha256/'+cd[7:]:config, 'blobs/sha256/'+md[7:]:manifest_data}
    entries.update(dict(zip(layer_paths,layers)))
    with tarfile.open(path,'w') as archive:
        for name,data in entries.items():
            member = tarfile.TarInfo(name); member.size = len(data)
            archive.addfile(member,io.BytesIO(data))
        if issue in ('absolute','parent','symlink','hardlink','duplicate','device'):
            name = {'absolute':'/foreign', 'parent':'../foreign',
                    'duplicate':'manifest.json'}.get(issue,'foreign')
            member = tarfile.TarInfo(name)
            member.type = {'symlink':tarfile.SYMTYPE,'hardlink':tarfile.LNKTYPE,
                           'device':tarfile.CHRTYPE}.get(issue,tarfile.REGTYPE)
            member.linkname = layer_paths[0]
            archive.addfile(member)
    image = {'refs':['app:test'], 'image_id':cd, 'config_digest':cd,
             'builder_image_id':md, 'manifest_digest':md,
             'layers_digest':local_images.canonical_digest(diff_ids), 'platform':'linux/amd64'}
    return {'image-1':image}, diff_ids


class BundleReviewArchiveTests(unittest.TestCase):
    def test_oci_index_resolves_identity_and_rejects_inconsistent_descriptors(self):
        with tempfile.TemporaryDirectory() as directory:
            for issue in (None,'nested-index','platform','tag','layer-order','layer-size',
                          'config-size','duplicate-tag','descriptor-size'):
                with self.subTest(issue=issue):
                    path = Path(directory,'bundle.tar')
                    images,_ = _review_oci_archive(path,issue)
                    if issue is None:
                        result = local_images.bundle_identities(path,images)
                        self.assertEqual(result['image-1']['manifest_digest'],images['image-1']['manifest_digest'])
                    else:
                        with self.assertRaises(local_images.LocalImageError):
                            local_images.bundle_identities(path,images)

    def test_unsafe_members_refuse_without_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            for issue in ('absolute','parent','symlink','hardlink','duplicate','device'):
                with self.subTest(issue=issue):
                    path = Path(directory,'bundle.tar')
                    images,_ = _review_oci_archive(path,issue)
                    with self.assertRaises(local_images.LocalImageError):
                        local_images.bundle_identities(path,images)

    def test_classic_repositories_archive_has_clear_refusal(self):
        import hashlib
        import io
        import tarfile
        config = json.dumps({'os':'linux','architecture':'amd64','rootfs':{'diff_ids':[]}}).encode()
        cd = hashlib.sha256(config).hexdigest()
        entries = {'manifest.json':json.dumps([{'Config':cd+'.json', 'RepoTags':['app:test'],
                                              'Layers':[]}]).encode(),
                   'repositories':json.dumps({'app':{'test':cd}}).encode(), cd+'.json':config}
        images = {'image-1':{'refs':['app:test'],'config_digest':'sha256:'+cd,
                            'layers_digest':local_images.canonical_digest([]),
                            'manifest_digest':None,'platform':'linux/amd64'}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory,'classic.tar')
            with tarfile.open(path,'w') as archive:
                for name,data in entries.items():
                    member = tarfile.TarInfo(name); member.size = len(data)
                    archive.addfile(member,io.BytesIO(data))
            with self.assertRaises(local_images.LocalImageError) as raised:
                local_images.bundle_identities(path,images)
            self.assertEqual(raised.exception.code,'local_images_v2_unsupported_builder')
            self.assertIn('containerd',str(raised.exception))

    def test_unsupported_builder_refuses_before_probe_build_or_output(self):
        for version,status in (('24.0.9', [['driver-type','io.containerd.snapshotter.v1']]),
                               ('29.0.0', [['Backing Filesystem','extfs']])):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory, \
                 patch.object(local_images.subprocess,'run',side_effect=[
                     SimpleNamespace(stdout=version),SimpleNamespace(stdout=json.dumps(status))]), \
                 patch.object(local_images,'_probe_local') as probe, \
                 patch.object(local_images,'_run_local') as build:
                output = Path(directory,'output')
                with self.assertRaises(local_images.LocalImageError) as raised:
                    local_images.build_local_images(validated={},commit='a'*40,source_revision='a'*40,
                        config_command='unused',build_command=lambda _: 'unused',compose_project='unused',
                        source_dir=directory,runtime_dir=directory,output_dir=output,
                        platform='linux/amd64',environment=synthetic_environment(),timeout=1,receipt_version='v2')
                self.assertEqual(raised.exception.code,'local_images_v2_unsupported_builder')
                probe.assert_not_called(); build.assert_not_called()
                self.assertFalse(output.exists())

    def test_v2_build_resolves_portable_config_and_v1_restores_stale_cleanup(self):
        import shutil
        for version in ('v1','v2'):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                fixture = Path(directory,'fixture.tar')
                images,layers = _review_oci_archive(fixture)
                image = images['image-1']
                output = Path(directory,'output'); output.mkdir()
                stale = output/'image-99.tar'; stale.write_bytes(b'stale')
                observation = {'schema':1,'config_error':None,'engine':'linux/amd64',
                    'services':{'web':{'present':True,'image':'app:test','build':True,
                        'pull_policy':None,'build_digest':_receipt()['services']['web']['build_digest']}}}
                saves = []
                def execute(command,**_kwargs):
                    argv = shlex.split(command)
                    if 'save' in argv:
                        saves.append(argv)
                        shutil.copyfile(fixture,argv[argv.index('-o')+1])
                    return 0,''
                with patch.object(local_images,'_require_v2_builder') as capability, \
                     patch.object(local_images,'_probe_local',return_value=json.dumps(observation)), \
                     patch.object(local_images,'_inspect_local',return_value={'Id':image['manifest_digest'],
                         'Os':'linux','Architecture':'amd64','RootFS':{'Layers':layers}}), \
                     patch.object(local_images,'_run_local',side_effect=execute), \
                     patch.object(local_images,'_builder_identity',return_value=_receipt()['builder']):
                    value = local_images.build_local_images(validated={'project':'app','environment':'development',
                        'compose':{'service':'web'}},commit='a'*40,source_revision='a'*40,config_command='unused',
                        build_command=lambda _: 'synthetic-build',compose_project='sandbox-host-app-development',
                        source_dir=directory,runtime_dir=directory,output_dir=output,platform='linux/amd64',
                        environment=synthetic_environment(),timeout=1,receipt_version=version)
                self.assertEqual(len(saves),1)
                self.assertEqual(value['artifacts']['image-1']['config_digest'],image['config_digest'])
                self.assertEqual(value['artifacts']['image-1']['builder_image_id'],image['manifest_digest'])
                self.assertEqual(stale.exists(),version=='v2')
                if version=='v2':
                    capability.assert_called_once()
                    self.assertEqual(value['bundles']['bundle-1']['members'],['image-1'])
                    self.assertNotIn('archive',value['artifacts']['image-1'])
                else:
                    capability.assert_not_called()
                    self.assertEqual(value['schema'],local_images.RECEIPT_SCHEMA)
                self.assertEqual(local_images.load_receipt(output/'receipt.json')[0],value)


class BuildFingerprintReceiptModelTests(unittest.TestCase):
    def test_recomputed_fingerprint_participates_in_receipt_model_identity_without_raw_inputs(self):
        from sandbox.core import _hosting as hosting
        def observe(dsn, token):
            values = {"DSN": dsn, "TOKEN": token, "ORG": "synthetic-org", "PROJECT": "synthetic-project"}
            validated = {"secrets": {"values": values, "required": {}, "generated": {}},
                         "deploy": {"derived_environment": {"BUILD_FP": {"provider": "hmac_sha256_v1", "inputs": {
                             "DSN": "value", "TOKEN": "presence", "ORG": "value", "PROJECT": "value"}}}}}
            resolved = hosting.resolve_environment(validated, {})
            config = {"services": {"web": {"image": "app:test", "build": {"context": ".", "args": {"BUILD_FP": resolved["BUILD_FP"]}}}}}
            return local_images.observe_local_model(
                config_command="printf %s " + shlex.quote(json.dumps(config)), services=["web"], roots={},
                environment=synthetic_environment(resolved), symbolic_secrets={"DSN", "TOKEN"})
        initial = observe("synthetic-browser-dsn-one", "synthetic-token-one")
        changed = observe("synthetic-browser-dsn-two", "synthetic-token-one")
        rotated = observe("synthetic-browser-dsn-one", "synthetic-token-two")
        absent = observe("synthetic-browser-dsn-one", "")
        self.assertIsNone(initial["config_error"])
        digest = initial["services"]["web"]["build_digest"]
        receipt = {"services": {"web": {"image": "app:test", "build_digest": digest}}}
        self.assertEqual(local_images.compare_compose_model(receipt, initial), [])
        self.assertEqual(local_images.compare_compose_model(receipt, rotated), [])
        self.assertTrue(local_images.compare_compose_model(receipt, changed))
        self.assertTrue(local_images.compare_compose_model(receipt, absent))
        for raw in ["synthetic-browser-dsn-one", "synthetic-token-one", "synthetic-org", "synthetic-project"]:
            self.assertNotIn(raw, json.dumps(initial))

    def test_short_secret_substrings_do_not_refuse_or_normalize_fingerprint_args(self):
        fingerprint = "0123456789abcdef" * 2
        config = {"services": {"web": {"image": "app:test", "build": {
            "context": ".", "args": {"BUILD_FP": fingerprint}}}}}
        observations = []
        for secret in ("0", "1a", "0123456", "synthetic-long-token"):
            observation = local_images.observe_local_model(
                config_command="printf %s " + shlex.quote(json.dumps(config)),
                services=["web"], roots={}, environment=synthetic_environment({"TOKEN": secret}),
                symbolic_secrets={"TOKEN"})
            self.assertIsNone(observation["config_error"])
            observations.append(observation["services"]["web"]["build_digest"])
        self.assertEqual(len(set(observations)), 1)

    def test_short_declared_secret_arguments_are_still_rejected(self):
        for args in ({"TOKEN": "0"}, ["TOKEN=0"]):
            config = {"services": {"web": {"image": "app:test", "build": {"context": ".", "args": args}}}}
            observation = local_images.observe_local_model(
                config_command="printf %s " + shlex.quote(json.dumps(config)),
                services=["web"], roots={}, environment=synthetic_environment({"TOKEN": "0"}),
                symbolic_secrets={"TOKEN"})
            self.assertEqual(observation["config_error"], "secret_exposed")

    def test_apply_recomputes_current_inputs_before_accepting_the_receipt_model(self):
        from sandbox.core import _hosting as hosting
        from sandbox.transports import remote_local_images
        revision = "a" * 40
        validated = {"project": "app", "environment": "development", "source_root": "/synthetic/source",
                     "compose": {"build": False, "files": ["compose.yml"], "service": "web", "background_services": [], "init_services": []},
                     "secrets": {"values": {"DSN": "synthetic-old-dsn"}, "required": {}, "generated": {}},
                     "deploy": {"derived_environment": {"BUILD_FP": {"provider": "hmac_sha256_v1", "inputs": {"DSN": "value"}}}}}
        original = hosting.resolve_environment(validated, {})["BUILD_FP"]
        validated["secrets"]["values"]["DSN"] = "synthetic-new-dsn"
        current = hosting.resolve_environment(validated, {})["BUILD_FP"]
        captured = {}
        def model(**kwargs):
            captured.update(kwargs)
            self.assertEqual(kwargs["environment"]["BUILD_FP"], current)
            self.assertNotEqual(kwargs["environment"]["BUILD_FP"], original)
            env_file = shlex.split(kwargs["config_command"])[3]
            self.assertIn("BUILD_FP=" + current, Path(env_file).read_text())
            return {"config_error": None, "services": {"web": {"present": True, "image": "app:test", "build_digest": "sha256:" + "b" * 64}}}
        receipt = {"commit": revision, "source_revision": revision,
                   "services": {"web": {"image": "app:test", "build_digest": "sha256:" + "c" * 64}}}
        with patch.object(remote_local_images, "read_receipt", return_value={"local_receipt": receipt}), \
             patch.object(local_images, "require_receipt_target"), \
             patch.object(hosting, "compose_project_name", return_value="sandbox-host-app-development"), \
             patch.object(local_images, "observe_local_model", side_effect=model):
            with self.assertRaisesRegex(hosting.HostingError, "Compose model changed"):
                hosting_cmd._verify_receipt_bound_local_images(
                    validated, {}, "synthetic-remote", "sha256:" + "d" * 64, revision, revision,
                    "synthetic-machine", {},
                    source_dir="/synthetic/source", runtime={})
        self.assertTrue(captured)


if __name__ == "__main__":
    unittest.main()

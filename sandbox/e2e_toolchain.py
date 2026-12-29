"""Fallback Playwright toolchain for an isolated, durable E2E shard."""
from __future__ import annotations

import csv
import io
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from sandbox.core._docker import exec_docker
from sandbox.jobs.labelled_containers import LABEL


# The release image supplies Node, npm and browser system libraries. The
# checkout's own lockfile still selects the Playwright package and Chromium.
IMAGE = "mcr.microsoft.com/playwright:v1.57.0-noble"
_COREPACK = "corepack@0.34.1"
_TRUST_HOME = "/sandbox-e2e-home"


def _bind(source: Path, target: str) -> str:
    bind = io.StringIO()
    csv.writer(bind, lineterminator="\n").writerow(("type=bind", f"source={source}", f"target={target}"))
    return bind.getvalue().removesuffix("\n")


def _install_command(root: Path) -> tuple[str, ...]:
    if (root / "pnpm-lock.yaml").is_file():
        return ("npm", "exec", "--yes", f"--package={_COREPACK}", "--",
                "corepack", "pnpm", "install", "--frozen-lockfile")
    if any((root / name).is_file() for name in ("npm-shrinkwrap.json", "package-lock.json")):
        return ("npm", "ci", "--include=dev", "--no-audit", "--no-fund")
    raise ValueError("Managed remote E2E requires a root npm or pnpm lockfile."
                     " No WordPress worker was provisioned.")


class ManagedPlaywright:
    def __init__(self, root: Path, scratch: Path, job_id: str, timeout: int, *, sandbox_caddy: bool):
        self.root = root
        self.home = "/work/" + scratch.name
        self.sandbox_caddy = sandbox_caddy
        self.deadline = time.monotonic() + timeout
        self.options = (
            "run", "--rm", "--init", "--label", f"{LABEL}={job_id}",
            "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--shm-size", "1g",
            "--mount", _bind(root, "/work"), "--workdir", "/work",
            "--env", f"PLAYWRIGHT_BROWSERS_PATH={self.home}/browsers",
            "--env", "CI=1",
        )

    def _run(self, command, *, environment=None, trust_home=None):
        args = list(self.options)
        if trust_home is None:
            args += ["--env", f"HOME={self.home}"]
        else:
            args += ["--mount", _bind(trust_home, _TRUST_HOME), "--env", f"HOME={_TRUST_HOME}",
                     "--env", f"NODE_EXTRA_CA_CERTS={_TRUST_HOME}/rootCA.pem"]
        if environment is not None:
            # The shard must reach the same loopback port and canonical DNS
            # name as the controller. These containers publish no ports.
            args += ["--network=host"]
            for key, value in environment.items():
                args += ["--env", f"{key}={value}"]
        return exec_docker(*args, IMAGE, *command, timeout=self.deadline - time.monotonic(),
                           max_output=16_384)

    def _certificate_tool(self, *argv: str) -> str:
        timeout = min(10.0, self.deadline - time.monotonic())
        if timeout <= 0:
            raise subprocess.TimeoutExpired(argv[0], timeout)
        return subprocess.run(argv, capture_output=True, text=True, check=True, timeout=timeout).stdout

    def _prepare_trust(self, home: Path) -> None:
        try:
            caroot = Path(self._certificate_tool("mkcert", "-CAROOT").strip())
            if not caroot.is_absolute():
                raise ValueError("mkcert did not report an absolute CA directory")
            with open(caroot / "rootCA.pem", "rb", opener=lambda path, flags: os.open(
                    path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as public_ca:
                certificate = public_ca.read(16_384)
            if not re.fullmatch(rb"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+"
                                rb"-----END CERTIFICATE-----\s*", certificate):
                raise ValueError("mkcert did not provide a public certificate")
            pem = home / "rootCA.pem"
            pem.write_bytes(certificate)
            # Chromium honors the legacy NSS path even in versions that default
            # to ~/.local/share/pki/nssdb. Start with an empty, shard-owned DB.
            db = home / ".pki/nssdb"
            db.mkdir(parents=True)
            nss = f"sql:{db}"
            self._certificate_tool("certutil", "-N", "-d", nss, "--empty-password")
            self._certificate_tool("certutil", "-A", "-d", nss, "-n", "Sandbox local CA",
                                   "-t", "C,,", "-a", "-i", str(pem))
        except (OSError, subprocess.SubprocessError, ValueError):
            raise RuntimeError("managed Playwright could not load the Sandbox HTTPS CA. "
                               "Check mkcert's public rootCA.pem and NSS certutil on the server "
                               "(libnss3-tools on Debian/Ubuntu).") from None

    def prepare(self) -> dict | None:
        try:
            install = _install_command(self.root)
        except ValueError as exc:
            return {"code": "playwright_lockfile_missing", "message": str(exc)}
        result = self._run(("sh", "-ec", '"$@" && npx --no-install playwright install chromium',
                            "sandbox-e2e", *install))
        if result is None or result.termination_reason or result.returncode != 0:
            problem = {"code": "playwright_runner_setup_failed", "message": (
                "The managed Playwright runner could not prepare project dependencies and Chromium."
                " No WordPress worker was provisioned.")}
            if result is not None:
                detail = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
                if detail:
                    problem["detail"] = detail[-4000:]
            return problem
        return None

    def run(self, command: list[str], environment: dict[str, str], *, instance: dict):
        argv = ["npx", "--no-install", *command[1:]]
        domain = instance.get("domain")
        if (self.sandbox_caddy and domain and instance.get("server") != "herd"
                and environment["SANDBOX_E2E_BASE_URL"] == f"https://{domain}"):
            with tempfile.TemporaryDirectory(prefix="sandbox-e2e-trust-") as directory:
                home = Path(directory).resolve()
                self._prepare_trust(home)
                return self._run(argv, environment=environment, trust_home=home)
        return self._run(argv, environment=environment)

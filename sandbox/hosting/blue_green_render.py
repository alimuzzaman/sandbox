"""Host-side rendering of the private blue-green Compose model."""
from __future__ import annotations

import json
import shlex
from pathlib import Path

from sandbox.hosting import runtime_file_writer


_PROGRAM = r'''
from contextlib import nullcontext
import json
import os
from pathlib import Path
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import time


def resolve(argv, environment):
    end = time.monotonic() + 75
    raw = bytearray()
    with subprocess.Popen([*argv, 'config', '--format', 'json'], env=environment,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc, selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        try:
            while True:
                remaining = end - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError()
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > 4 * 1024 * 1024:
                    raise ValueError()
            if proc.wait(timeout=max(0, end - time.monotonic())):
                raise ValueError()
        finally:
            if proc.poll() is None:
                proc.kill()
    return json.loads(raw)


def publish_side(side, path):
    payload = json.dumps(side, sort_keys=True).encode()
    frame = len(payload).to_bytes(8, 'big') + payload
    try:
        result = subprocess.run([sys.executable, '-c', _writer, path, '0600'],
                                input=frame, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=30)
        receipt = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'publication_unknown'
    if result.returncode == 1 and receipt == {'ok': False, 'status': 'not_published'}:
        return 'publication_refused'
    if (result.returncode == 0 and isinstance(receipt, dict) and receipt.get('ok') is True
            and receipt.get('status') in {'published', 'already_current'}):
        return 'ready'
    return 'publication_unknown'


def render():
    prefix, target, base, gate, port, publication = sys.argv[1:]
    argv = shlex.split(prefix)[1:]
    env_index = argv.index('--env-file') + 1
    # The final -f argument is the generated override.
    candidate = not publication
    with tempfile.TemporaryDirectory(prefix='sandbox-host-side-') if candidate else nullcontext() as staging:
        if candidate:
            inputs = json.load(sys.stdin)
            env_path = Path(staging, 'environment.env')
            override_path = Path(staging, 'compose.override.yml')
            env_path.write_bytes(inputs['environment'].encode())
            override_path.write_bytes(inputs['override'].encode())
            argv[env_index], argv[-1] = str(env_path), str(override_path)
        model = resolve(argv, dict(os.environ, SANDBOX_HOST_ENV_FILE=argv[env_index]))
    declaration = json.loads(target)
    selection = split(model, declaration, gate_service=gate)
    side = render_side(model, declaration, base_project=base, port=int(port), **selection)
    if publication:
        path, expected = json.loads(publication)
        if selection != expected:
            return {'status': 'changed'}
        return {'status': publish_side(side, path)}
    return {'status': 'ready', **selection}


def interrupted(signum, frame):
    raise InterruptedError()


if __name__ == '__main__':
    os.umask(0o077)
    signal.signal(signal.SIGHUP, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    try:
        result = render()
    except Ineligible as exc:
        result = {'status': 'ineligible', 'reason': exc.safe_reason}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError, RecursionError):
        result = {'status': 'unavailable'}
    print(json.dumps(result, separators=(',', ':')))
'''


def command(prefix: str, validated: dict, *, base: str, gate: str, port: int,
            publication: tuple[str, dict] | None) -> str:
    # Reuse the stdlib-only rules on the host. Only the manifest topology goes
    # into argv, and only eligibility metadata comes back from the process.
    compose = validated["compose"]
    declaration = {
        "project": validated["project"], "environment": validated["environment"],
        "compose": {key: compose[key] for key in
                    ("service", "container_port", "background_services", "init_services") if key in compose},
        "deploy": {"blue_green_plan": validated["deploy"]["blue_green_plan"]},
    }
    rules = Path(__file__).with_name("blue_green.py").read_text(encoding="utf-8")
    program = rules + f"\n_writer = {runtime_file_writer.PROGRAM!r}\n" + _PROGRAM
    return shlex.join(["python3", "-c", program, prefix, json.dumps(declaration),
                       base, gate, str(port), json.dumps(publication) if publication else ""])

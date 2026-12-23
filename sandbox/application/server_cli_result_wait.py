"""Read one exec job's result in fewer round trips, with the existing commands.

Nothing here decides a result: ``read_server_cli_exec_result`` and
``read_server_cli_capture`` still check every reply. No command, flag or reply
field is new, so a server of any supported protocol answers these reads.
"""
from __future__ import annotations

import base64
import contextvars
import json
import threading


def read_beside(call):
    """Start one read-only call now; the returned function waits for its answer.

    It waits at most ``limit`` seconds when given, then raises TimeoutError. A
    daemon thread, so an answer nobody needs any more never delays the exit.
    """
    box = {}

    def run():
        try:
            box['value'] = call()
        except BaseException as error:  # noqa: BLE001 - raised again for the waiter
            box['error'] = error

    thread = threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True)
    thread.start()

    def answer(limit=None):
        thread.join(limit)
        if thread.is_alive():
            raise TimeoutError('the read did not answer in time')
        if 'error' in box:
            raise box['error']
        return box['value']

    return answer


# What a held read may take on top of the hold: connecting and the server's work.
HELD_READ_SECONDS = 15


class EarlyResult:
    """The result a job has already printed, and its manifest read ahead of time.

    The job prints its result last, so the server can hold ``job-output`` until
    then. The manifest is read while the caller asks for the job's status; if
    that was before the job had ended, the caller's own read asks again.

    Neither read may take more than half of the time that is left. A lost
    connection can make one read run longer than its own timeout, so the wait
    for it is limited here too.
    """

    def __init__(self, control, job_id, output_argv, wait_seconds, remaining):
        from sandbox.jobs.output import _cursor
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        self._failure, self._manifest, self._manifest_argv, self._control = (
            (RemoteJobTransportError, TimeoutError), None, None, control)
        self._remaining, self.page = remaining, None
        limit = min(wait_seconds + HELD_READ_SECONDS, remaining() / 2)
        held = [*output_argv, '--cursor', _cursor(job_id, 'stdout', 0),
                '--wait-seconds', str(min(wait_seconds, int(limit / 2)))]
        try:
            page = read_beside(lambda: control(held, limit))(limit)
            outcome = json.loads(base64.b64decode(page['data'], validate=True))
            if page['has_more'] is not False or not isinstance(outcome, dict):
                return
        except (*self._failure, ValueError, TypeError, KeyError):
            return  # Nothing printed yet, or only a part: the job's status decides.
        self.page = page
        from sandbox.application.server_cli_capture import MAX_MANIFEST_BYTES, artifact_id
        capture = outcome.get('capture')
        size = capture.get('size_bytes') if isinstance(capture, dict) else None
        if type(size) is int and 1 <= size <= MAX_MANIFEST_BYTES:
            argv = ['job-artifact-get', job_id, artifact_id(job_id, 'manifest'),
                    '--offset', '0', '--max-bytes', str(size)]
            self._manifest_argv, self._manifest = argv, read_beside(lambda: control(argv))

    def control(self, argv):
        if self._manifest is not None and argv == self._manifest_argv:
            manifest, self._manifest = self._manifest, None
            try:
                return manifest(self._remaining() / 2)
            except self._failure:
                pass  # It was asked before the job had ended, or is stuck.
        return self._control(argv)

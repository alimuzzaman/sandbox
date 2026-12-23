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

    A daemon thread, so an answer nobody needs any more never delays the exit.
    """
    box = {}

    def run():
        try:
            box['value'] = call()
        except BaseException as error:  # noqa: BLE001 - raised again for the waiter
            box['error'] = error

    thread = threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True)
    thread.start()

    def answer():
        thread.join()
        if 'error' in box:
            raise box['error']
        return box['value']

    return answer


class EarlyResult:
    """The result a job has already printed, and its manifest read ahead of time.

    The job prints its result last, so the server can hold ``job-output`` until
    then. The manifest is read while the caller asks for the job's status; if
    that was before the job had ended, the caller's own read asks again.
    """

    def __init__(self, control, job_id, output_argv, wait_seconds):
        from sandbox.jobs.output import _cursor
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        self._failure, self._manifest, self._manifest_argv, self._control = (
            RemoteJobTransportError, None, None, control)
        self.page = None
        try:
            page = control([*output_argv, '--cursor', _cursor(job_id, 'stdout', 0),
                            '--wait-seconds', str(wait_seconds)])
            outcome = json.loads(base64.b64decode(page['data'], validate=True))
            if page['has_more'] is not False or not isinstance(outcome, dict):
                return
        except (RemoteJobTransportError, ValueError, TypeError, KeyError):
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
                return manifest()
            except self._failure:
                pass  # It was asked before the job had ended.
        return self._control(argv)

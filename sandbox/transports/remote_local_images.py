"""Fixed registered-remote transport for locally built hosted images."""
from __future__ import annotations

import json
import os
import posixpath
import re
import selectors
import shlex
import stat
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from sandbox.core import _remote
from sandbox.hosting import local_images, resumable_upload, chunk_upload
from sandbox.resources.storage_floor import RESERVATION_RELEASE_PROGRAM

_REMOTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")


class RemoteLocalImageError(RuntimeError):
    def __init__(self, code: str, message: str = "local image transport failed", *, failure=None):
        self.code = code
        self.failure = failure
        super().__init__(f"{code}: {message}")


def _entry(remote_name: str) -> dict:
    if not isinstance(remote_name, str) or _REMOTE.fullmatch(remote_name) is None:
        raise RemoteLocalImageError("local_images_remote_invalid")
    from sandbox.hosting.server_cli_target import selected_owner_target
    owner = selected_owner_target(remote_name)
    if owner is not None:
        return owner
    entry = _remote.get_remote(remote_name)
    if not isinstance(entry, dict) or entry.get("provisioned") is not True:
        raise RemoteLocalImageError("local_images_remote_unavailable")
    return entry


def _checked(entry: dict, command: str, *, timeout: int) -> str:
    result = _remote.ssh_run(entry, command, timeout=timeout)
    if result.returncode != 0:
        diagnostic = _remote._safe_remote_diagnostic(result, entry, limit=350)
        message = f"remote command exited {result.returncode}"
        if diagnostic:
            message += f": {diagnostic}"
        raise RemoteLocalImageError("local_images_remote_failed", message)
    output = result.stdout or ""
    if len(output.encode("utf-8")) > local_images.MAX_CONFIG_BYTES:
        raise RemoteLocalImageError("local_images_remote_output_too_large")
    return output


def _receipt_root(entry: dict) -> str:
    home = _remote.resolve_sandbox_home(entry)
    if not isinstance(home, str) or not home.startswith("/"):
        raise RemoteLocalImageError("local_images_remote_unavailable")
    return f"{home}/runtime/host-local-images/receipts"


def _local_image_root(entry: dict) -> str:
    home = _remote.resolve_sandbox_home(entry)
    if not isinstance(home, str) or not home.startswith("/"):
        raise RemoteLocalImageError("local_images_remote_unavailable")
    return f"{home}/runtime/host-local-images"


def receipt_path(entry: dict, digest: str) -> str:
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        raise RemoteLocalImageError("local_images_receipt_invalid")
    return f"{_receipt_root(entry)}/{digest.split(':', 1)[1]}.json"


def read_receipt(remote_name: str, digest: str, *, timeout: int = 60,
                 entry: dict | None = None) -> dict:
    entry = _entry(remote_name) if entry is None else entry
    path = receipt_path(entry, digest)
    program = r'''import json,os,stat,sys
p=sys.argv[1]
try:
 fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW); info=os.fstat(fd)
 if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)!=0o600 or info.st_nlink!=1 or info.st_size>262144: sys.exit(51)
 raw=os.read(fd,262145);os.close(fd)
 if len(raw)>262144: sys.exit(52)
 def closed(pairs):
  result={}
  for key,value in pairs:
   if key in result: raise ValueError('duplicate')
   result[key]=value
  return result
 doc=json.loads(raw,object_pairs_hook=closed);print(json.dumps(doc,sort_keys=True,separators=(',',':')))
except Exception: sys.exit(53)
'''
    output = _checked(entry, shlex.join(["python3", "-c", program, path]), timeout=timeout)
    try:
        document = json.loads(output)
    except ValueError:
        raise RemoteLocalImageError("local_images_receipt_invalid") from None
    if not isinstance(document, dict):
        raise RemoteLocalImageError("local_images_receipt_invalid")
    expected = {"schema", "receipt_digest", "project", "environment", "commit",
                "source_revision", "platform", "verified_at", "local_receipt",
                "images", "machine_identity", "registered_host_digest",
                "daemon_identity", "remote_receipt_digest"}
    if set(document) != expected:
        raise RemoteLocalImageError("local_images_receipt_invalid")
    local_images.validate_receipt(document.get("local_receipt"))
    body = {key: value for key, value in document.items()
            if key != "remote_receipt_digest"}
    if document.get("remote_receipt_digest") != digest \
            or local_images.canonical_digest(body) != digest \
            or document.get("schema") != local_images.remote_schema(document.get("local_receipt") or {}):
        raise RemoteLocalImageError("local_images_receipt_invalid")
    local_images.validate_remote_v2(document)
    return document


def observe(remote_name: str, receipt: dict, *, remote_receipt_digest: str | None = None,
            timeout: int = 120, entry: dict | None = None) -> dict:
    """Observe engine, exact references, and optionally one remote receipt."""
    entry = _entry(remote_name) if entry is None else entry
    refs = sorted({artifact_ref for artifact in receipt["artifacts"].values()
                   for artifact_ref in artifact["refs"]} | set(local_images.pinned_refs(receipt)))
    path = receipt_path(entry, remote_receipt_digest) if remote_receipt_digest else None
    argv = local_images.probe_argv(refs=refs, engine=True, receipt_path=path)
    output = _checked(entry, shlex.join(argv), timeout=timeout)
    return local_images.parse_probe_output(output)


_STAGE_PROGRAM = RESERVATION_RELEASE_PROGRAM + r'''import fcntl,hashlib,json,os,stat,subprocess,sys,tempfile
root,name,want,size=sys.argv[1:5]; size=int(size)
bundle_load=len(sys.argv)>=6
reservation_id=sys.argv[6] if len(sys.argv)==7 else None
load_may_run=False
load_timeout=int(sys.argv[5]) if bundle_load else 1800
fd=-1;path=None;fence=None
try:
 quarantine=os.path.dirname(root)+'/load-unverified'
 if os.path.lexists(quarantine): sys.exit(75)
 if not root.startswith('/') or '/' in name or name in {'.','..'}: sys.exit(31)
 os.makedirs(root,mode=0o700,exist_ok=True)
 ri=os.lstat(root)
 if not stat.S_ISDIR(ri.st_mode) or ri.st_uid!=os.geteuid() or stat.S_IMODE(ri.st_mode)&0o002: sys.exit(31)
 os.chmod(root,0o700)
 # The worker owns this fence even if its controller's SSH lease disappears.
 fence=os.open(os.path.dirname(root)+'/load-fence.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
 fi=os.fstat(fence)
 if not stat.S_ISREG(fi.st_mode) or fi.st_uid!=os.geteuid() or stat.S_IMODE(fi.st_mode)!=0o600 or fi.st_nlink!=1: sys.exit(31)
 try: fcntl.flock(fence,fcntl.LOCK_EX|fcntl.LOCK_NB)
 except BlockingIOError: sys.exit(75)
 fd,path=tempfile.mkstemp(prefix='.upload-',suffix='.tar',dir=root); h=hashlib.sha256(); count=0
 if reservation_id is not None:
  release_storage_reservation(os.path.dirname(os.path.dirname(root))+'/storage',reservation_id,verify_only=True)
  print(json.dumps({'schema':1,'state':'ready','reservation_id':reservation_id},separators=(',',':')),flush=True)
 os.fchmod(fd,0o600)
 while count<=size:
  chunk=os.read(0,min(1048576,size+1-count))
  if not chunk: break
  os.write(fd,chunk);h.update(chunk);count+=len(chunk)
 os.fsync(fd);os.close(fd);fd=-1
 if count!=size or 'sha256:'+h.hexdigest()!=want: sys.exit(32)
 if bundle_load:
  # Persist refusal before starting Docker: even SIGKILL cannot reopen admission.
  marker=os.open(quarantine,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
  os.write(marker,json.dumps({'reservation_id':reservation_id}).encode());os.fsync(marker);os.close(marker)
  os.fchmod(fence,0o400);os.fsync(fence)
  directory=os.open(os.path.dirname(root),os.O_RDONLY|os.O_DIRECTORY)
  os.fsync(directory);os.close(directory)
 load_may_run=True
 try:
  q=subprocess.run(['docker','image','load','-i',path],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=load_timeout,check=False,pass_fds=(fence,))
 except (subprocess.TimeoutExpired,OSError):
  if bundle_load: sys.exit(34)
  raise
 if q.returncode: sys.exit(34 if bundle_load else 33)
 if bundle_load:
  if reservation_id is not None:
   try: release_storage_reservation(os.path.dirname(os.path.dirname(root))+'/storage',reservation_id)
   except Exception: sys.exit(34)
  os.fchmod(fence,0o600);os.fsync(fence);os.unlink(quarantine)
 print(json.dumps({'schema':1,'state':'loaded','bytes':count},separators=(',',':')))
finally:
 if fd>=0: os.close(fd)
 if path is not None:
  try: os.unlink(path)
  except OSError: pass
 if reservation_id is not None and not load_may_run and root.startswith('/'):
  release_storage_reservation(os.path.dirname(os.path.dirname(root))+'/storage',reservation_id)
'''


_RESUMABLE_STAGE_PROGRAM = RESERVATION_RELEASE_PROGRAM + resumable_upload.STAGE_PROGRAM


def load_archive(remote_name: str, archive: Path, artifact: dict, *, timeout: int,
                 progress=None, cancelled=None, entry: dict | None = None,
                 reservation_id: str | None = None, on_started=None,
                 resume_context: dict | None = None, upload_streams: int = 8) -> dict:
    """V2 uses independent chunks; the legacy path remains for unbound callers."""
    if type(upload_streams) is not int or not 1 <= upload_streams <= 8:
        raise RemoteLocalImageError("local_images_upload_streams_invalid", "--upload-streams must be 1–8; default 8, explicit serial fallback 1.")
    if resume_context is None:
        return _prefix_load_archive(remote_name, archive, artifact, timeout=timeout, progress=progress,
            cancelled=cancelled, entry=entry, reservation_id=reservation_id, on_started=on_started)
    archive = Path(archive)
    try: info = archive.lstat()
    except OSError: raise RemoteLocalImageError("local_images_archive_unavailable") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077):
        raise RemoteLocalImageError("local_images_archive_unsafe")
    if ("members" not in artifact or reservation_id is None or resume_context.get("bundle_digest") != artifact["archive_sha256"]
            or resume_context.get("archive_bytes") != artifact["archive_bytes"]):
        raise RemoteLocalImageError("local_images_receipt_invalid")
    from sandbox.transports.chunk_local_images import load_chunks
    return load_chunks(_entry(remote_name) if entry is None else entry, archive, resume_context, reservation_id,
        timeout=timeout, streams=upload_streams, progress=progress, cancelled=cancelled, on_started=on_started)


def _prefix_load_archive(remote_name: str, archive: Path, artifact: dict, *, timeout: int,
                 progress=None, cancelled=None, entry: dict | None = None,
                 reservation_id: str | None = None, on_started=None, resume_context: dict | None = None) -> dict:
    """Verify the complete staged bytes before invoking the fixed Docker load."""
    started = time.monotonic()
    entry = _entry(remote_name) if entry is None else entry
    archive = Path(archive)
    try:
        info = archive.lstat()
    except OSError:
        raise RemoteLocalImageError("local_images_archive_unavailable") from None
    if archive.is_symlink() or not stat.S_ISREG(info.st_mode) \
            or info.st_uid != os.geteuid() or info.st_nlink != 1 \
            or stat.S_IMODE(info.st_mode) & 0o077:
        raise RemoteLocalImageError("local_images_archive_unsafe")
    digest, size = local_images.file_sha256(archive)
    if digest != artifact["archive_sha256"] or size != artifact["archive_bytes"]:
        raise RemoteLocalImageError("local_images_archive_changed")
    root = f"{_local_image_root(entry)}/uploads"
    argv = ["python3", "-c", _STAGE_PROGRAM, root, artifact["archive"], digest, str(size)]
    if "members" in artifact:
        # One MiB/s allowance plus 30 minutes for import setup and unpacking.
        # Controller deadlines may expire first; quarantine then survives it.
        argv.append(str(1800 + (size + 1048575) // 1048576))
        if reservation_id is not None:
            argv.append(reservation_id)
    if resume_context is not None:
        if ("members" not in artifact or reservation_id is None
                or resume_context.get("bundle_digest") != digest or resume_context.get("archive_bytes") != size):
            raise RemoteLocalImageError("local_images_receipt_invalid")
        argv = ["python3", "-c", _RESUMABLE_STAGE_PROGRAM, root,
                json.dumps(resume_context, sort_keys=True, separators=(",", ":")), reservation_id,
                str(1800 + (size + 1048575) // 1048576)]
    timeout -= time.monotonic() - started
    if timeout <= 0:
        raise RemoteLocalImageError("local_images_transfer_unknown")
    handshake = {}
    if resume_context is not None:
        handshake["resume_frame"] = {"schema": 2, "state": "resume", "reservation_id": reservation_id,
            "upload_id": local_images.canonical_digest(resume_context).split(":", 1)[1], "size": size}
        handshake["on_started"] = on_started
    elif reservation_id is not None:
        handshake["ready_frame"] = {"schema": 1, "state": "ready", "reservation_id": reservation_id}
        handshake["on_started"] = on_started
    result = local_images.stream_archive(
        _remote.ssh_command_args(entry, shlex.join(argv), multiplex=False),
        archive, timeout=timeout, progress=progress, cancelled=cancelled, **handshake)
    if resume_context is not None:
        preparation_errors = {
            31: ("local_images_receipt_invalid", "Resume binding refused; use the original sealed v2 receipt and matching archives."),
            36: ("local_images_partial_cache_full", "Retained upload cache is full; owner must inspect space/partials, then retry the same receipt; no cleanup bypass."),
            37: ("local_images_partial_metadata_invalid", "Partial metadata was rejected; no archive bytes sent. Retry the same receipt to recreate its partial; no fallback."),
            75: ("local_images_target_busy", "A worker fence or load quarantine blocks this upload; inspect the existing operation, then retry the same receipt; never delete its fence."),
        }
        if result["returncode"] in preparation_errors:
            code, message = preparation_errors[result["returncode"]]
            raise RemoteLocalImageError(code, message)
    if result.get("resume_protocol_error"):
        raise RemoteLocalImageError("local_images_resume_protocol_unsupported",
            "worker did not offer upload protocol 2; no archive bytes sent, no automatic fallback; use a matching reviewed controller/runtime")
    if result["timed_out"] or result["cancelled"] or result["broken_pipe"]:
        raise RemoteLocalImageError("local_images_transfer_unknown")
    if result["returncode"] == 34 or ("members" in artifact and result["returncode"] != 0):
        raise RemoteLocalImageError("local_images_transfer_unknown")
    if result["returncode"] != 0 or result["sha256"] != digest:
        raise RemoteLocalImageError("local_images_transfer_failed")
    try:
        frame = json.loads(result["output_tail"].splitlines()[-1])
    except (ValueError, IndexError):
        raise RemoteLocalImageError("local_images_transfer_unknown") from None
    if frame != {"schema": 1, "state": "loaded", "bytes": size}:
        raise RemoteLocalImageError("local_images_transfer_unknown")
    return {**frame, "resumed_bytes": result["resumed_bytes"]} if resume_context is not None else frame


_PUBLISH_PROGRAM = r'''import hashlib,json,os,stat,sys,tempfile
root,digest=sys.argv[1:]
if not root.startswith('/'): sys.exit(41)
raw=sys.stdin.buffer.read(262145)
if len(raw)>262144: sys.exit(41)
def closed(pairs):
 result={}
 for key,value in pairs:
  if key in result: raise ValueError('duplicate')
  result[key]=value
 return result
doc=json.loads(raw,object_pairs_hook=closed)
if 'sha256:'+hashlib.sha256(json.dumps({k:v for k,v in doc.items() if k!='remote_receipt_digest'},sort_keys=True,separators=(',',':')).encode()).hexdigest()!=digest: sys.exit(42)
os.makedirs(root,mode=0o700,exist_ok=True)
ri=os.lstat(root)
if not stat.S_ISDIR(ri.st_mode) or ri.st_uid!=os.geteuid() or stat.S_IMODE(ri.st_mode)&0o002: sys.exit(44)
os.chmod(root,0o700)
target=root+'/'+digest.split(':',1)[1]+'.json'
if os.path.lexists(target):
 ti=os.lstat(target)
 if not stat.S_ISREG(ti.st_mode) or ti.st_uid!=os.geteuid() or stat.S_IMODE(ti.st_mode)!=0o600 or ti.st_nlink!=1: sys.exit(45)
 with open(target,'rb') as h: old=h.read()
 if old!=raw: sys.exit(43)
else:
 fd,tmp=tempfile.mkstemp(prefix='.receipt-',dir=root)
 try:
  os.fchmod(fd,0o600);os.write(fd,raw);os.fsync(fd);os.close(fd);fd=-1;os.replace(tmp,target)
 finally:
  if fd>=0: os.close(fd)
  try: os.unlink(tmp)
  except OSError: pass
print(json.dumps({'schema':1,'remote_receipt_digest':digest},separators=(',',':')))
'''


def publish(remote_name: str, document: dict, *, timeout: int = 60,
            entry: dict | None = None) -> str:
    entry = _entry(remote_name) if entry is None else entry
    body = {key: value for key, value in document.items() if key != "remote_receipt_digest"}
    digest = local_images.canonical_digest(body)
    document = {**body, "remote_receipt_digest": digest}
    raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    if len(raw) > local_images.MAX_RECEIPT_BYTES:
        raise RemoteLocalImageError("local_images_receipt_invalid")
    command = shlex.join([
        "python3", "-c", _PUBLISH_PROGRAM, _receipt_root(entry), digest])
    try:
        result = _remote.ssh_run(entry, command, timeout=timeout, input_data=raw)
    except (OSError, subprocess.SubprocessError):
        # Losing the controller's reply does not prove publication failed.
        raise RemoteLocalImageError("local_images_receipt_publish_unknown") from None
    if result.returncode != 0:
        raise RemoteLocalImageError("local_images_receipt_publish_unknown")

    def closed(pairs):
        frame = {}
        for key, value in pairs:
            if key in frame:
                raise ValueError("duplicate acknowledgement key")
            if key == "schema" and type(value) is not int:
                raise ValueError("invalid acknowledgement schema type")
            frame[key] = value
        return frame

    try:
        # ssh_process returns binary stdout when stdin is bytes. Bound the
        # encoded reply before parsing without changing that shared contract.
        output = result.stdout or b""
        if isinstance(output, str):
            output = output.encode("utf-8")
        if not isinstance(output, bytes) or len(output) > local_images.MAX_CONFIG_BYTES:
            raise RemoteLocalImageError("local_images_receipt_publish_unknown")
        output = output.decode("utf-8")
        frame = json.loads(output, object_pairs_hook=closed)
    except (ValueError, RecursionError):
        raise RemoteLocalImageError("local_images_receipt_publish_unknown") from None
    if frame != {"schema": 1, "remote_receipt_digest": digest}:
        raise RemoteLocalImageError("local_images_receipt_publish_unknown")
    return digest


_ENGINE_LOCK_PROGRAM = r'''import fcntl,json,os,stat,sys
root=sys.argv[1]
if not root.startswith('/'): sys.exit(61)
os.makedirs(root,mode=0o700,exist_ok=True)
ri=os.lstat(root)
if not stat.S_ISDIR(ri.st_mode) or ri.st_uid!=os.geteuid() or stat.S_IMODE(ri.st_mode)&0o002: sys.exit(62)
os.chmod(root,0o700)
if os.path.lexists(root+'/load-unverified'):
 print(json.dumps({'schema':1,'acquired':False},separators=(',',':')),flush=True);sys.exit(75)
# The worker fence survives loss of the engine lock's SSH owner. Test both
# without waiting; contention is a bounded busy refusal. Keep engine.lock held.
for name in ('engine.lock','load-fence.lock'):
 path=root+'/'+name
 fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
 fi=os.fstat(fd)
 if not stat.S_ISREG(fi.st_mode) or fi.st_uid!=os.geteuid() or stat.S_IMODE(fi.st_mode)!=0o600 or fi.st_nlink!=1: sys.exit(63)
 try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
 except BlockingIOError:
  print(json.dumps({'schema':1,'acquired':False},separators=(',',':')),flush=True);sys.exit(75)
 if name=='engine.lock': engine_fd=fd
 else: fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)
print(json.dumps({'schema':1,'acquired':True},separators=(',',':')),flush=True)
while os.read(0,4096): pass
'''


class _TransferLease:
    """Hold one remote-engine lock for the lifetime of the SSH connection."""

    def __init__(self, entry: dict, *, timeout: float = 30):
        self.entry = entry
        self.timeout = timeout
        self.process = None

    def __enter__(self):
        try:
            from sandbox.hosting.server_cli_target import is_owner_target
            argv = ["python3", "-c", _ENGINE_LOCK_PROGRAM,
                    _local_image_root(self.entry)]
            if is_owner_target(self.entry):
                self.entry.require_current()
                command_args = argv
            else:
                command_args = _remote.ssh_command_args(
                    self.entry, shlex.join(argv), multiplex=False)
            self.process = subprocess.Popen(
                command_args,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
            selector = selectors.DefaultSelector()
            selector.register(self.process.stdout, selectors.EVENT_READ)
            ready = selector.select(min(30, self.timeout))
            selector.close()
            if not ready:
                self._stop()
                raise RemoteLocalImageError("local_images_coordination_unavailable")
            line = self.process.stdout.readline(local_images.MAX_CONFIG_BYTES + 1)
            if len(line) > local_images.MAX_CONFIG_BYTES:
                self._stop()
                raise RemoteLocalImageError("local_images_coordination_unavailable")
            result = json.loads(line)
        except RemoteLocalImageError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError):
            self._stop()
            raise RemoteLocalImageError("local_images_coordination_unavailable") from None
        if result == {"schema": 1, "acquired": False}:
            self._stop()
            raise RemoteLocalImageError("local_images_target_busy")
        if result != {"schema": 1, "acquired": True} or self.process.poll() is not None:
            self._stop()
            raise RemoteLocalImageError("local_images_coordination_unavailable")
        return self

    def lost(self) -> bool:
        return self.process is None or self.process.poll() is not None

    def require(self) -> None:
        if self.lost():
            raise RemoteLocalImageError("local_images_coordination_unknown")

    def _stop(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()

    def __exit__(self, exc_type, _exc, _traceback):
        lost = self.lost()
        self._stop()
        if exc_type is None and lost:
            raise RemoteLocalImageError("local_images_coordination_unknown")
        return False


def target_image_lease(remote_name: str, project: str, environment: str,
                       receipt_digest: str, *, entry: dict | None = None,
                       timeout: float = 30) -> _TransferLease:
    """Return the remote-engine lock used by transfer and receipt-bound apply."""
    entry = _entry(remote_name) if entry is None else entry
    if not project or not environment or _DIGEST.fullmatch(receipt_digest) is None:
        raise RemoteLocalImageError("local_images_receipt_invalid")
    return _TransferLease(entry, timeout=timeout)


_RECONCILE_PROGRAM = RESERVATION_RELEASE_PROGRAM + resumable_upload.UPLOAD_HELPERS_PROGRAM + chunk_upload.CLEANUP_PROGRAM + r"""
import fcntl,json,os,stat,sys
root,target=sys.argv[1:3]
keep=sys.argv[3] if len(sys.argv)>3 and sys.argv[3]!='-' else None
def done(safe): print(json.dumps({'safe':safe},separators=(',',':')))
if os.path.lexists(root+'/load-unverified'):
 done(False);sys.exit(0)
fd=os.open(root+'/load-fence.lock',os.O_RDWR|os.O_NOFOLLOW)
try:
 info=os.fstat(fd)
 if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)!=0o600 or info.st_nlink!=1:
  done(False);sys.exit(0)
 try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
 except BlockingIOError: done(False);sys.exit(0)
 if os.path.lexists(root+'/load-unverified'): done(False);sys.exit(0)
 cleanup_partials(root+'/uploads')
 store=os.path.dirname(root)+'/storage'
 def release(project):
  # Foreign pins are released only for reclaimed canonical plans, before
  # their manifest (the attribution) is deleted. A peer reservation without
  # an attributable cache remains untouched.
  if os.path.exists(store):release_storage_reservation(store,None,orphan_target=os.path.normpath(os.path.join(os.path.dirname(os.path.dirname(root)),'deploy-src',project)))
 cleanup_chunk_plans(root+'/chunks',keep_receipt=keep,evict_other=True,release=release)
 if os.path.exists(store):release_storage_reservation(store,None,orphan_target=target)
 done(True)
finally: os.close(fd)
"""


def _reconcile_reservations(entry: dict, receipt: dict, *, timeout: float = 30) -> bool:
    """Caller holds the engine lease; worker fence + marker prove orphans."""
    root = _local_image_root(entry)
    target = posixpath.normpath(posixpath.join(_remote.resolve_sandbox_home(entry), "deploy-src", receipt["project"]))
    output = _checked(entry, shlex.join(["python3", "-c", _RECONCILE_PROGRAM, root, target, receipt["receipt_digest"] if receipt.get("schema") == local_images.RECEIPT_SCHEMA_V2 else "-"]), timeout=timeout)
    return json.loads(output) == {"safe": True}


def inspect_storage(remote_name: str, *, receipt_path_value=None, project=None, environment=None) -> dict:
    """Read storage admission without leases, reservations, or Docker mutations."""
    from sandbox.resources.storage_floor import remote_storage_floor_inspection
    entry = _entry(remote_name)
    archive_bytes = None
    multiplier = 3
    if receipt_path_value is not None:
        receipt, _ = local_images.load_receipt(receipt_path_value)
        if ((project is not None and project != receipt["project"])
                or (environment is not None and environment != receipt["environment"])):
            raise RemoteLocalImageError("local_images_target_mismatch")
        project = receipt["project"]
        bundle = receipt["schema"] == local_images.RECEIPT_SCHEMA_V2
        archive_bytes = sum(item["archive_bytes"] for item in
                            receipt["bundles" if bundle else "artifacts"].values())
        multiplier = 3 if bundle else 2
    if not isinstance(project, str) or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project) is None:
        raise RemoteLocalImageError("local_images_receipt_invalid")
    if multiplier == 2 and entry.get("storage_floor_gb") in (None, 0):
        return remote_storage_floor_inspection(entry, "", archive_bytes=archive_bytes, multiplier=multiplier)
    try:
        home = _remote.resolve_sandbox_home(entry)
    except (RuntimeError, FileNotFoundError, _remote.RemoteHomeResolutionTimeout, ValueError):
        raise RemoteLocalImageError("local_images_remote_unavailable") from None
    if not isinstance(home, str) or not home.startswith("/"):
        raise RemoteLocalImageError("local_images_remote_unavailable")
    return remote_storage_floor_inspection(entry, posixpath.join(home, "deploy-src", project),
                                           archive_bytes=archive_bytes, multiplier=multiplier)


def _storage_admission(entry: dict, receipt: dict, observation: dict, *,
                       timeout: float = 60, before_write=None) -> str | None:
    """Reserve remote storage before image upload."""
    local_images.validate_receipt(receipt)
    bundle = receipt["schema"] == local_images.RECEIPT_SCHEMA_V2
    if not bundle and entry.get("storage_floor_gb") in (None, 0):
        return
    effective_entry = entry.copy()
    if bundle and entry.get("storage_floor_gb") in (None, 0):
        effective_entry["storage_floor_gb"] = 1
    from sandbox.resources.storage_floor import describe, remote_storage_floor_admission

    home = _remote.resolve_sandbox_home(entry)
    if not isinstance(home, str) or not home.startswith("/"):
        raise RemoteLocalImageError("local_images_remote_unavailable")
    base = posixpath.join(posixpath.normpath(home), "deploy-src")
    target = posixpath.normpath(posixpath.join(base, receipt["project"]))
    if posixpath.commonpath((base, target)) != base or target == base:
        raise RemoteLocalImageError("local_images_receipt_invalid")
    missing_bytes = 0
    for key, artifact in receipt["artifacts"].items():
        mismatches, _verified = local_images.compare_images(
            receipt, observation, artifacts={key})
        if mismatches:
            missing_bytes += artifact.get("archive_bytes", 0)
    if receipt["schema"] == local_images.RECEIPT_SCHEMA_V2:
        # Reserve the complete immutable transport under the engine lease:
        # a later locked observation can discover a changed tag.
        missing_bytes = sum(b["archive_bytes"] for b in receipt["bundles"].values())
    # The upload file and Docker's content-store import can coexist.
    estimate = max((3 if bundle else 2) * missing_bytes, local_images.MAX_RECEIPT_BYTES)
    if before_write is not None:
        before_write()
    reservation_id = uuid.uuid4().hex if bundle else None
    if bundle:
        decision = remote_storage_floor_admission(
            effective_entry, target, minimum_estimate_bytes=estimate, timeout=timeout,
            reservation_id=reservation_id)
    else:
        decision = remote_storage_floor_admission(
            effective_entry, target, minimum_estimate_bytes=estimate, timeout=timeout)
    if bundle and decision is None:
        raise RemoteLocalImageError("remote_storage_floor", "v2 storage admission unavailable")
    if decision is not None and decision.get("ok") is not True:
        message = describe(decision)
        if bundle:
            message = "image push blocked by storage floor (full 3x bundle reservation): " + message.split(": ", 1)[-1] + "; export/select v1 for per-image storage admission"
        raise RemoteLocalImageError("remote_storage_floor", message)
    return reservation_id


def _release_reservation(entry: dict, receipt: dict, reservation_id: str) -> None:
    from sandbox.resources.storage_floor import remote_storage_floor_release
    home = _remote.resolve_sandbox_home(entry)
    target = posixpath.normpath(posixpath.join(home, "deploy-src", receipt["project"]))
    if not remote_storage_floor_release(entry, target, reservation_id, timeout=30):
        raise RemoteLocalImageError("local_images_transfer_unknown", "storage reservation release unverified")


def push_receipt(remote_name: str, receipt_path_value: str | Path, *, timeout: int,
                 artifact_timeout: int, machine_identity: str,
                 registered_host_digest: str, progress=None, upload_streams: int | None = None,
                 entry: dict | None = None) -> dict:
    deadline = time.monotonic() + timeout
    wrote = False
    reservation_id = None
    worker_may_run = False
    cleanup_pending = False
    bundle_receipt = False

    def mark_write():
        nonlocal wrote
        wrote = True

    def remaining(cap):
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise RemoteLocalImageError(
                "local_images_transfer_unknown" if wrote else "local_images_transfer_timeout")
        return min(cap, budget)

    def worker_started():
        nonlocal worker_may_run
        worker_may_run = True

    receipt, path = local_images.load_receipt(receipt_path_value)
    bundle_receipt = receipt["schema"] == local_images.RECEIPT_SCHEMA_V2
    streams = (8 if bundle_receipt else 1) if upload_streams is None else upload_streams
    if type(streams) is not int or not 1 <= streams <= 8 or (not bundle_receipt and streams != 1):
        raise RemoteLocalImageError("local_images_upload_streams_invalid", "v2 --upload-streams must be 1–8 (default 8); v1 uses 1. Retry explicitly with --upload-streams 1.")
    entry = _entry(remote_name) if entry is None else entry
    try:
        observation = observe(remote_name, receipt, timeout=remaining(120), entry=entry)
        remaining(120)
        mismatches = local_images.compare_engine(receipt, observation)
        if mismatches:
            raise RemoteLocalImageError("local_images_platform_mismatch")
        budget = remaining(30)
        wrote = True  # The lease creates remote lock files.
        loaded, skipped = [], []
        with target_image_lease(
                remote_name, receipt["project"], receipt["environment"],
                receipt["receipt_digest"], entry=entry, timeout=budget) as lease:
            # Both formats reclaim unrelated idle chunks before admission. The
            # engine lease and EX worker fence exclude active DEV/PROD writers.
            if not _reconcile_reservations(entry, receipt, timeout=remaining(30)):
                raise RemoteLocalImageError("local_images_target_busy")
            reservation_id = _storage_admission(entry, receipt, observation,
                timeout=remaining(60), before_write=mark_write)
            observation = observe(remote_name, receipt, timeout=remaining(120), entry=entry)
            remaining(30)
            lease.require()
            daemon_id_before = _checked(
                entry, "docker info --format '{{.ID}}'", timeout=remaining(30)).strip()
            remaining(30)
            if not daemon_id_before or len(daemon_id_before) > 256:
                raise RemoteLocalImageError("local_images_daemon_unavailable")
            transferred_bundles, transferred_bytes = [], 0
            upload_stats = None
            if receipt["schema"] == local_images.RECEIPT_SCHEMA_V2:
                for key in sorted(receipt["artifacts"]):
                    mismatch, _ = local_images.compare_images(receipt, observation, artifacts={key})
                    (loaded if mismatch else skipped).append(key)
                if loaded:
                    for key, bundle in receipt["bundles"].items():
                        local_images.bundle_identities(path.parent / bundle["archive"], receipt["artifacts"])
                        try:
                            upload_stats = load_archive(remote_name, path.parent / bundle["archive"], bundle,
                                         timeout=remaining(artifact_timeout), progress=progress,
                                         cancelled=lease.lost, entry=entry, reservation_id=reservation_id,
                                         on_started=worker_started, upload_streams=streams, resume_context={
                                             "schema": 1, "machine_identity": machine_identity,
                                             "registered_host_digest": registered_host_digest,
                                             "project": receipt["project"], "environment": receipt["environment"],
                                             "receipt_digest": receipt["receipt_digest"],
                                             "bundle_digest": bundle["archive_sha256"], "archive_bytes": bundle["archive_bytes"]})
                        except Exception as error:
                            # Once the acknowledged worker exits before quarantine,
                            # a free fence proves these reservations are orphans.
                            if worker_may_run:
                                try:
                                    if _reconcile_reservations(entry, receipt, timeout=30):
                                        reservation_id = None
                                        if isinstance(error,RemoteLocalImageError) and error.failure:
                                            error.failure['effects']['reservation']='released'
                                except Exception:
                                    pass  # Keep the original error and the pin.
                            raise
                        reservation_id = None  # Worker acknowledged load and durable release.
                        transferred_bundles.append(key)
                        transferred_bytes += bundle["archive_bytes"]
                    remaining(120)
                    lease.require()
                    observation = observe(remote_name, receipt, timeout=remaining(120), entry=entry)
                    remaining(120)
                    lease.require()
            else:
                for key, artifact in sorted(receipt["artifacts"].items()):
                    remaining(artifact_timeout)
                    mismatches, _ = local_images.compare_images(receipt, observation, artifacts={key})
                    if not mismatches:
                        skipped.append(key)
                        continue
                    load_archive(remote_name, path.parent / artifact["archive"], artifact,
                                 timeout=remaining(artifact_timeout), progress=progress,
                                 cancelled=lease.lost, entry=entry)
                    remaining(120)
                    lease.require()
                    observation = observe(remote_name, receipt, timeout=remaining(120), entry=entry)
                    remaining(120)
                    lease.require()
                    mismatches, _ = local_images.compare_images(receipt, observation, artifacts={key})
                    if mismatches:
                        raise RemoteLocalImageError("local_images_image_mismatch")
                    loaded.append(key)
                    transferred_bytes += artifact["archive_bytes"]
            mismatches, verified = local_images.compare_images(receipt, observation)
            if mismatches:
                raise RemoteLocalImageError("local_images_image_mismatch")
            engine_id = _checked(entry, "docker info --format '{{.ID}}'",
                                 timeout=remaining(30)).strip()
            remaining(60)
            lease.require()
            if not engine_id or len(engine_id) > 256 or engine_id != daemon_id_before:
                raise RemoteLocalImageError("local_images_daemon_unavailable")
            document = local_images.remote_receipt_document(
                receipt, verified, verified_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            document.update({"machine_identity": machine_identity,
                             "registered_host_digest": registered_host_digest,
                             "daemon_identity": engine_id})
            digest = publish(remote_name, document, timeout=remaining(60), entry=entry)
            remaining(60)
            lease.require()
    except (RemoteLocalImageError, subprocess.TimeoutExpired) as exc:
        # Reclassify timeouts using the aggregate clock, including a step that
        # returns late or an admission helper that converts timeout to refusal.
        remaining(1)
        if isinstance(exc, subprocess.TimeoutExpired):
            raise RemoteLocalImageError(
                "local_images_transfer_unknown" if wrote else "local_images_transfer_timeout") from None
        raise
    finally:
        if reservation_id is not None and not worker_may_run:
            # No load could have started. Cleanup is bounded independently of
            # an exhausted controller deadline; failure retains the reservation.
            try:
                _release_reservation(entry, receipt, reservation_id)
            except Exception:
                cleanup_pending = True
                if progress is not None:
                    try: progress("Storage cleanup pending; the next v2 attempt will reconcile under the engine lease")
                    except Exception: pass
    return {"receipt": receipt, "remote_receipt_digest": digest,
            "loaded": loaded, "skipped": skipped, "daemon_identity": engine_id,
            "transferred_bundles": transferred_bundles, "transferred_bytes": transferred_bytes,
            "reservation_cleanup_pending": cleanup_pending, "upload": upload_stats}

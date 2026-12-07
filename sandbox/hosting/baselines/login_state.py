"""Private current-login preservation for the fixed single-site WordPress driver.

The caller owns writer exclusion, held authority, tracked exec cessation and the
failure fence. Nothing here discovers a target, grants authority or releases it.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import json
import hashlib
import os
import re
import stat
from typing import Callable

from . import BaselineError
from .targets import LoginDeclaration
from sandbox.core._hosting import render_autologin_mu_plugin


Execute = Callable[[tuple[str, ...], bytes | None], bytes]
Authority = Callable[[], None]
_MAX_RECORDS = 512
_MAX_PLUGIN = 16384
_MAX_PAYLOAD = 131072
_MAX_TIMESTAMP = 9223372036854775807
_OPTION = re.compile(r"sandbox_host_autologin_[0-9a-f]{40}\Z")
_BASENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.php\Z")
_WP = ("wp", "--allow-root", "--path=/var/www/html", "--skip-plugins", "--skip-themes", "eval")


def _refuse():
    raise BaselineError("baseline_login_state_unavailable", "current login safety state is unavailable") from None


@dataclass(frozen=True, repr=False, slots=True)
class LoginState:
    """Private payload; never serialize into status, logs or job evidence."""

    declaration: LoginDeclaration
    plugin: bytes | None
    consumed: tuple[tuple[str, int], ...]
    pool: tuple[tuple[str, str, int, int], ...] | None = None


def _declaration(value):
    # Without a recorded filename, absence of current login authority is unknown.
    if type(value) is not LoginDeclaration:
        _refuse()
    try:
        LoginDeclaration.parse(value.as_mapping())
    except Exception:
        _refuse()
    basename = value.container_path.rsplit("/", 1)[-1]
    if not _BASENAME.fullmatch(basename):
        _refuse()
    return basename


def _pool_plugin():
    try:
        from sandbox.hosting.autologin import render_plugin
    except ModuleNotFoundError as error:
        if error.name != 'sandbox.hosting.autologin':
            raise
        return None
    return render_plugin().encode('utf-8')


def _plugin(value, declaration):
    if value is None:
        return
    if type(value) is not bytes or not 1 <= len(value) <= _MAX_PLUGIN:
        _refuse()
    pooled = _pool_plugin()
    if pooled is not None and value == pooled:
        return
    token = re.search(rb"^define\( 'SANDBOX_HOST_AUTOLOGIN_HASH', '([0-9a-f]{64})' \);$", value, re.M)
    expiry = re.search(rb"^define\( 'SANDBOX_HOST_AUTOLOGIN_EXPIRES_AT', (0|[1-9][0-9]{0,18}) \);$", value, re.M)
    if token is None or expiry is None or int(expiry[1]) > _MAX_TIMESTAMP:
        _refuse()
    # The renderer requires a future expiry. Replace only its exact generated
    # integer constant so an expired current file can still match completely.
    try:
        template = render_autologin_mu_plugin(token[1].decode("ascii"), declaration.user, _MAX_TIMESTAMP)
        expected = template.replace(
            f"'SANDBOX_HOST_AUTOLOGIN_EXPIRES_AT', {_MAX_TIMESTAMP}",
            "'SANDBOX_HOST_AUTOLOGIN_EXPIRES_AT', " + expiry[1].decode("ascii"), 1).encode("utf-8")
    except Exception:
        _refuse()
    if value != expected:
        _refuse()


def _records(value):
    if type(value) not in {list, tuple} or len(value) > _MAX_RECORDS:
        _refuse()
    seen = set()
    result = []
    for record in value:
        if type(record) not in {list, tuple} or len(record) != 2:
            _refuse()
        name, timestamp = record
        if (type(name) is not str or not _OPTION.fullmatch(name) or name in seen
                or type(timestamp) is not int or not 0 <= timestamp <= _MAX_TIMESTAMP):
            _refuse()
        seen.add(name)
        result.append((name, timestamp))
    return tuple(sorted(result))


def _state(state):
    if type(state) is not LoginState or type(state.consumed) is not tuple:
        _refuse()
    _declaration(state.declaration)
    _plugin(state.plugin, state.declaration)
    pooled = _pool_plugin()
    if pooled is not None and state.plugin in (None, pooled) and state.pool is None:
        _refuse()
    if _records(state.consumed) != state.consumed:
        _refuse()
    if state.pool is not None:
        if state.consumed or (state.plugin is not None and state.plugin != _pool_plugin()):
            _refuse()
        if _pool_records(state.pool, state.declaration) != state.pool:
            _refuse()


def _pool_records(value, declaration):
    if type(value) not in {list, tuple} or len(value) > 8:
        _refuse()
    result, seen = [], set()
    for entry in value:
        if type(entry) not in {list, tuple} or len(entry) != 4:
            _refuse()
        token_hash, user, issued, expires = entry
        if (type(token_hash) is not str or not re.fullmatch(r'[0-9a-f]{64}', token_hash)
                or token_hash in seen or user != declaration.user or type(user) is not str
                or type(issued) is not int or type(expires) is not int
                or not 0 <= issued < expires <= _MAX_TIMESTAMP or expires - issued > 3600):
            _refuse()
        seen.add(token_hash)
        result.append((token_hash, user, issued, expires))
    return tuple(sorted(result))


def _pairs(items):
    result = {}
    for name, value in items:
        if name in result:
            _refuse()
        result[name] = value
    return result


def _json(payload):
    if type(payload) is not bytes or not 1 <= len(payload) <= _MAX_PAYLOAD:
        _refuse()
    try:
        return json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _value: _refuse())
    except Exception:
        _refuse()


def _encoded(value):
    return None if value is None else base64.b64encode(value).decode("ascii")


def _decoded(value):
    if value is None:
        return None
    if type(value) is not str or len(value) > 4 * ((_MAX_PLUGIN + 2) // 3):
        _refuse()
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        _refuse()
    if _encoded(data) != value:
        _refuse()
    return data


def _dump(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _execute(argv, stdin, *, execute, require_authority):
    require_authority()
    try:
        result = execute(argv, stdin)
    except Exception:
        _refuse()
    if type(result) is not bytes or len(result) > _MAX_PAYLOAD:
        _refuse()
    return result


# Every path and operation is fixed except the strictly declared basename.
# All errors are static, including failures before a file descriptor is opened.
_FILE_SCRIPT = r"""import base64,json,os,re,stat,sys
def main():
 mode,name=sys.argv[1:]
 if mode not in ('read','overlay') or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.php',name): raise ValueError()
 flags=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC
 root=os.open('/var/www/html',flags)
 content=os.open('wp-content',flags,dir_fd=root)
 try: directory=os.open('mu-plugins',flags,dir_fd=content)
 except FileNotFoundError: directory=None
 def read():
  if directory is None: return None
  try: fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=directory)
  except FileNotFoundError: return None
  try:
   info=os.fstat(fd)
   if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>16384: raise ValueError()
   data=os.read(fd,16385)
   if len(data)!=info.st_size or len(data)>16384 or os.read(fd,1): raise ValueError()
   return base64.b64encode(data).decode('ascii')
  finally: os.close(fd)
 if mode=='overlay':
  raw=sys.stdin.buffer.read(131073)
  if len(raw)>131072: raise ValueError()
  value=json.loads(raw)
  if type(value) is not dict or set(value)!={'plugin'}: raise ValueError()
  value=value['plugin']
  if value is not None:
   if type(value) is not str: raise ValueError()
   data=base64.b64decode(value,validate=True)
   if not 1<=len(data)<=16384 or base64.b64encode(data).decode('ascii')!=value: raise ValueError()
   if directory is None:
    os.mkdir('mu-plugins',0o755,dir_fd=content)
    os.fsync(content)
    directory=os.open('mu-plugins',flags,dir_fd=content)
  read()
  if value is None:
   if directory is not None:
    try: os.unlink(name,dir_fd=directory)
    except FileNotFoundError: pass
    os.fsync(directory)
  else:
   temporary='.sandbox-login-'+os.urandom(16).hex()
   fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o644,dir_fd=directory)
   try:
    os.fchmod(fd,0o644)
    offset=0
    while offset<len(data):
     count=os.write(fd,data[offset:])
     if count<=0: raise ValueError()
     offset+=count
    os.fsync(fd)
   finally: os.close(fd)
   os.replace(temporary,name,src_dir_fd=directory,dst_dir_fd=directory)
   os.fsync(directory)
 print(json.dumps({'plugin':read()},separators=(',',':')))
try: main()
except BaseException:
 os.write(2,b'login state file operation failed\n')
 os._exit(1)
"""

_PHP_COMMON = r"""
$fail = static function () { fwrite(STDERR, "login state database operation failed\n"); exit(1); };
if (is_multisite() || PHP_INT_SIZE !== 8) { $fail(); }
global $wpdb;
$wpdb->suppress_errors(true);
if (!is_string($wpdb->prefix) || preg_match('/\A[A-Za-z0-9_]+\z/D', $wpdb->prefix) !== 1
    || $wpdb->options !== $wpdb->prefix . 'options') { $fail(); }
$valid = static function ($row) {
    return is_array($row) && count($row) === 2
        && isset($row[0]) && is_string($row[0])
        && preg_match('/\Asandbox_host_autologin_[0-9a-f]{40}\z/D', $row[0]) === 1
        && isset($row[1]) && is_int($row[1]) && $row[1] >= 0;
};
$read = static function () use ($wpdb, $fail) {
    $prefix = $wpdb->esc_like('sandbox_host_autologin_') . '%';
    $rows = $wpdb->get_results($wpdb->prepare(
        "SELECT option_name, option_value FROM {$wpdb->options} WHERE option_name LIKE %s ORDER BY option_name LIMIT 513", $prefix), ARRAY_A);
    if (!is_array($rows) || count($rows) > 512 || $wpdb->last_error !== '') { $fail(); }
    $result = array(); $seen = array();
    foreach ($rows as $row) {
        $name = $row['option_name']; $value = $row['option_value'];
        if (!is_string($name) || preg_match('/\Asandbox_host_autologin_[0-9a-f]{40}\z/D', $name) !== 1
            || isset($seen[$name]) || !is_string($value) || preg_match('/\A(?:0|[1-9][0-9]{0,18})\z/D', $value) !== 1
            || (string)(int)$value !== $value || (int)$value < 0) { $fail(); }
        $seen[$name] = true; $result[] = array($name, (int)$value);
    }
    return $result;
};
"""
_PHP_CAPTURE = _PHP_COMMON + "echo json_encode(array('consumed' => $read()), JSON_THROW_ON_ERROR);"
_PHP_OVERLAY = _PHP_COMMON + r"""
$raw = stream_get_contents(STDIN, 131073);
if (!is_string($raw) || strlen($raw) > 131072) { $fail(); }
$input = json_decode($raw, true, 16, JSON_THROW_ON_ERROR);
if (!is_array($input) || array_keys($input) !== array('consumed') || !is_array($input['consumed'])
    || count($input['consumed']) > 512 || array_values($input['consumed']) !== $input['consumed']) { $fail(); }
$seen = array();
foreach ($read() as $row) { $seen[$row[0]] = true; }
$incoming = array();
foreach ($input['consumed'] as $row) {
    if (!$valid($row) || array_keys($row) !== array(0, 1) || isset($incoming[$row[0]])) { $fail(); }
    $incoming[$row[0]] = true; $seen[$row[0]] = true;
}
if (count($seen) > 512) { $fail(); }
foreach ($input['consumed'] as $row) {
    // Preserve every existing consumed marker. Current timestamps take priority.
    update_site_option($row[0], $row[1]);
    if ($wpdb->last_error !== '') { $fail(); }
}
echo json_encode(array('consumed' => $read()), JSON_THROW_ON_ERROR);
"""

# Current 088 handlers keep remaining hashes in one path-bound pool. Under the
# caller's full writer exclusion, replace restored authority, never union it:
# absence of a hash is its consumption/revocation evidence. No raw tokens.
_PHP_POOL = r"""
// baseline pooled login safety
$fail = static function () { fwrite(STDERR, "login pool unavailable\n"); exit(1); };
if (is_multisite() || PHP_INT_SIZE !== 8) { $fail(); }
global $wpdb;
$wpdb->suppress_errors(true);
if (!is_string($wpdb->prefix) || preg_match('/\A[A-Za-z0-9_]+\z/D', $wpdb->prefix) !== 1
    || $wpdb->options !== $wpdb->prefix . 'options') { $fail(); }
$key = __KEY__;
$lock = 'sb-autologin-' . sha1(DB_NAME . $wpdb->base_prefix . $key);
if ('1' !== (string)$wpdb->get_var($wpdb->prepare('SELECT GET_LOCK(%s, 10)', $lock))) { $fail(); }
try {
    $names = $wpdb->get_col($wpdb->prepare(
        "SELECT option_name FROM {$wpdb->options} WHERE option_name LIKE %s ORDER BY option_name LIMIT 513",
        $wpdb->esc_like('sandbox_host_autologin_pool_') . '%'));
    if (!is_array($names) || count($names) > 512 || $wpdb->last_error !== '') { $fail(); }
    foreach ($names as $name) {
        if (!is_string($name) || preg_match('/\Asandbox_host_autologin_pool_[0-9a-f]{16}\z/D', $name) !== 1) { $fail(); }
    }
    $raw = stream_get_contents(STDIN, 131073);
    if (!is_string($raw) || strlen($raw) > 131072) { $fail(); }
    $incoming = null;
    if ($raw !== '') {
        $input = json_decode($raw, true, 16, JSON_THROW_ON_ERROR);
        if (!is_array($input) || array_keys($input) !== array('pool') || !is_array($input['pool'])
            || array_values($input['pool']) !== $input['pool'] || count($input['pool']) > 8) { $fail(); }
        $incoming = array();
        foreach ($input['pool'] as $row) {
            if (!is_array($row) || array_keys($row) !== array(0,1,2,3)
                || !is_string($row[0]) || preg_match('/\A[0-9a-f]{64}\z/D', $row[0]) !== 1
                || isset($incoming[$row[0]]) || $row[1] !== __USER__
                || !is_int($row[2]) || !is_int($row[3]) || $row[2] < 0
                || $row[3] <= $row[2] || $row[3] - $row[2] > 3600) { $fail(); }
            $incoming[$row[0]] = array('user'=>$row[1], 'issued_at'=>$row[2], 'expires_at'=>$row[3]);
        }
        foreach ($names as $name) {
            delete_site_option($name);
            if ($wpdb->last_error !== '') { $fail(); }
        }
        if ($incoming && !update_site_option($key, $incoming)) { $fail(); }
    } elseif (count($names) > 1 || ($names && $names[0] !== $key)) {
        // Multiple current handler paths have no accepted preservation scope.
        $fail();
    }
    wp_cache_delete($key, 'options'); wp_cache_delete('alloptions', 'options'); wp_cache_delete('notoptions', 'options');
    $pool = get_site_option($key, array());
    if (!is_array($pool) || count($pool) > 8 || $wpdb->last_error !== '') { $fail(); }
    $result = array();
    foreach ($pool as $hash => $entry) {
        if (!is_string($hash) || preg_match('/\A[0-9a-f]{64}\z/D', $hash) !== 1
            || !is_array($entry) || count($entry) !== 3 || !isset($entry['user'], $entry['issued_at'], $entry['expires_at'])
            || $entry['user'] !== __USER__ || !is_int($entry['issued_at']) || !is_int($entry['expires_at'])
            || $entry['issued_at'] < 0 || $entry['expires_at'] <= $entry['issued_at']
            || $entry['expires_at'] - $entry['issued_at'] > 3600) { $fail(); }
        $result[] = array($hash, $entry['user'], $entry['issued_at'], $entry['expires_at']);
    }
    echo json_encode(array('pool' => $result), JSON_THROW_ON_ERROR);
} finally { $wpdb->get_var($wpdb->prepare('SELECT RELEASE_LOCK(%s)', $lock)); }
"""


def _database_pool(declaration, pool=None, *, execute, require_authority):
    key = 'sandbox_host_autologin_pool_' + hashlib.sha256(declaration.container_path.encode('utf-8')).hexdigest()[:16]
    def quote(value):
        return "'" + value.replace('\\', '\\\\').replace("'", "\\'") + "'"
    script = _PHP_POOL.replace('__KEY__', quote(key)).replace('__USER__', quote(declaration.user))
    stdin = None if pool is None else _dump({'pool': pool})
    result = _json(_execute((*_WP, script), stdin, execute=execute, require_authority=require_authority))
    if type(result) is not dict or set(result) != {'pool'}:
        _refuse()
    return _pool_records(result['pool'], declaration)


def _file(declaration, mode, plugin=None, *, execute, require_authority):
    name = _declaration(declaration)
    payload = None if mode == "read" else _dump({"plugin": _encoded(plugin)})
    result = _json(_execute(("/usr/bin/python3", "-I", "-c", _FILE_SCRIPT, mode, name), payload,
                            execute=execute, require_authority=require_authority))
    if type(result) is not dict or set(result) != {"plugin"}:
        _refuse()
    value = _decoded(result["plugin"])
    _plugin(value, declaration)
    return value


def _database(script, stdin=None, *, execute, require_authority):
    result = _json(_execute((*_WP, script), stdin, execute=execute, require_authority=require_authority))
    if type(result) is not dict or set(result) != {"consumed"}:
        _refuse()
    return _records(result["consumed"])


def capture_current(declaration: LoginDeclaration | None, *, execute: Execute,
                    require_authority: Authority) -> LoginState:
    """Capture under the caller's full ingress and writer exclusion."""
    require_authority()
    _declaration(declaration)
    plugin = _file(declaration, "read", execute=execute, require_authority=require_authority)
    if _pool_plugin() is not None and plugin in (None, _pool_plugin()):
        pool = _database_pool(declaration, execute=execute, require_authority=require_authority)
        return LoginState(declaration, plugin, (), pool if plugin is not None else ())
    consumed = _database(_PHP_CAPTURE, execute=execute, require_authority=require_authority)
    return LoginState(declaration, plugin, consumed)


def _bundle(bundle_fd, *, require_authority):
    require_authority()
    try:
        info = os.fstat(bundle_fd)
    except Exception:
        _refuse()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        _refuse()


def _private_file(fd, *, require_authority):
    require_authority()
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
            or not 1 <= info.st_size <= _MAX_PAYLOAD):
        _refuse()


def persist(state: LoginState, bundle_fd: int, *, require_authority: Authority) -> None:
    """Create and fsync private login.json before the caller destroys anything."""
    require_authority()
    _state(state)
    payload = _dump({"schema_version": 2, "declaration": state.declaration.as_mapping(),
                     "plugin": _encoded(state.plugin), "consumed": state.consumed, "pool": state.pool})
    if len(payload) > _MAX_PAYLOAD:
        _refuse()
    _bundle(bundle_fd, require_authority=require_authority)
    fd = None
    try:
        require_authority()
        fd = os.open("login.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=bundle_fd)
        require_authority()
        os.fchmod(fd, 0o600)
        offset = 0
        while offset < len(payload):
            require_authority()
            count = os.write(fd, payload[offset:])
            if count <= 0:
                _refuse()
            offset += count
        _private_file(fd, require_authority=require_authority)
        if os.fstat(fd).st_size != len(payload):
            _refuse()
        require_authority()
        os.fsync(fd)
        require_authority()
        os.fsync(bundle_fd)
    except Exception:
        # A partial create remains private and cannot be mistaken for a replay.
        _refuse()
    finally:
        if fd is not None:
            os.close(fd)


def load(bundle_fd: int, *, require_authority: Authority) -> LoginState:
    """Read only the fixed private preservation record from an admitted bundle."""
    _bundle(bundle_fd, require_authority=require_authority)
    fd = None
    try:
        require_authority()
        fd = os.open("login.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=bundle_fd)
        _private_file(fd, require_authority=require_authority)
        require_authority()
        payload = os.read(fd, _MAX_PAYLOAD + 1)
        require_authority()
        if os.read(fd, 1):
            _refuse()
        _private_file(fd, require_authority=require_authority)
        value = _json(payload)
        if os.fstat(fd).st_size != len(payload):
            _refuse()
        if (type(value) is not dict or set(value) != {"schema_version", "declaration", "plugin", "consumed", "pool"}
                or type(value["schema_version"]) is not int or value["schema_version"] != 2):
            _refuse()
        state = LoginState(LoginDeclaration.parse(value["declaration"]), _decoded(value["plugin"]),
                           _records(value["consumed"]), None if value['pool'] is None else
                           _pool_records(value['pool'], LoginDeclaration.parse(value['declaration'])))
        _state(state)
        return state
    except Exception:
        _refuse()
    finally:
        if fd is not None:
            os.close(fd)


def overlay_current(declaration: LoginDeclaration | None, state: LoginState, *, execute: Execute,
                    require_authority: Authority) -> None:
    """Restore current authority first, union consumption, then independently read."""
    require_authority()
    _declaration(declaration)
    _state(state)
    if declaration != state.declaration:
        _refuse()
    if _file(declaration, "overlay", state.plugin, execute=execute,
             require_authority=require_authority) != state.plugin:
        _refuse()
    if state.pool is None:
        _database(_PHP_OVERLAY, _dump({"consumed": state.consumed}),
                  execute=execute, require_authority=require_authority)
    elif _database_pool(declaration, state.pool, execute=execute, require_authority=require_authority) != state.pool:
        _refuse()
    observed = capture_current(declaration, execute=execute, require_authority=require_authority)
    if (observed.plugin != state.plugin or not set(state.consumed) <= set(observed.consumed)
            or observed.pool != state.pool):
        _refuse()

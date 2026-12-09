"""Bounded WordPress sign-ins using a database pool and connection-scoped lock.

A Compose target installs the mu-plugin through ``docker compose exec`` (the
caller in ``sandbox.commands.hosting``). A native ``rexenv-site`` target
(docs/research/rexenv-runtime.md section 7) has no container: ``native_install``
writes the plugin into the site's ``wp_dir`` and registers a sign-in through
``RexClient.run``, inside the RexEnv instance.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import struct
from pathlib import Path

NATIVE_PLUGIN_PATH = "wp-content/mu-plugins/sandbox-host-autologin.php"
NATIVE_MEMORY_LIMIT = "1024M"
NATIVE_TIMEOUT_SECONDS = 120
KEY_SUBDIR = ".sandbox-autologin-keys"
KEY_TTL_SECONDS = 86400
TOKEN_V2_VERSION = 2
TOKEN_V2_DOMAIN = "sandbox-host-autologin.v2"
_RELATIVE_PHP = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)*\.php\Z")
_KID_RE = re.compile(r"[0-9a-f]{24}\Z")
_KEY_RE = re.compile(r"[0-9a-f]{64}\Z")
_USER_RE = re.compile(r"[\x21-\x7e]{1,60}\Z")
_REQUEST_PATH_RE = re.compile(r"/[A-Za-z0-9._~/-]*\Z")


class AutologinError(RuntimeError):
    """A native install or registration failed; ``code`` is stable for callers."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


_STYLE = (
    'body{margin:0;min-height:100vh;display:grid;place-items:center;'
    'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;'
    'background:#fafafa;color:#171717}'
    '.card{width:min(420px,calc(100vw - 32px));padding:22px 24px;border-radius:12px;'
    'border:1px solid #e5e5e5;background:#fff;box-sizing:border-box}'
    '.head{display:flex;align-items:center;gap:10px}'
    '.title{font-size:15px;font-weight:600}'
    '.spin{width:16px;height:16px;border-radius:9999px;border:2px solid rgba(127,127,127,.3);'
    'border-top-color:#2563eb;animation:s .7s linear infinite;flex:none}'
    '@keyframes s{to{transform:rotate(360deg)}}'
    '.steps{margin:16px 0 0;padding:0;list-style:none;display:grid;gap:8px;font-size:13px}'
    '.step{display:flex;align-items:center;gap:8px;opacity:.55}'
    '.step[data-state=active],.step[data-state=done]{opacity:1}'
    '.dot{width:8px;height:8px;border-radius:9999px;background:currentColor;opacity:.4;flex:none}'
    '.step[data-state=active] .dot{background:#2563eb;opacity:1}'
    '.step[data-state=done] .dot{background:#16a34a;opacity:1}'
    '.step[data-state=error] .dot{background:#dc2626;opacity:1}'
    '.note{margin:14px 0 0;font-size:13px;opacity:.75}'
    '.sr,[hidden]{display:none}'
    '@media(prefers-color-scheme:dark){body{background:#0a0a0a;color:#f5f5f5}'
    '.card{background:#111;border-color:#262626}.spin{border-top-color:#60a5fa}'
    '.step[data-state=active] .dot{background:#60a5fa}.step[data-state=done] .dot{background:#4ade80}}'
)
_SCRIPT = (
    "(function(){"
    "var token=location.hash.slice(1);"
    "history.replaceState(null,'',location.pathname+location.search);"
    "var s2=document.getElementById('s2'),s3=document.getElementById('s3'),"
    "note=document.getElementById('note'),spin=document.getElementById('spin');"
    "var ok=(token.length===43||token.length===87)&&!/[^A-Za-z0-9_-]/.test(token);"
    "if(ok){"
    "if(s2)s2.setAttribute('data-state','done');"
    "if(s3)s3.setAttribute('data-state','active');"
    "if(note)note.textContent='Signed-in request sent. Opening WordPress dashboard\\u2026';"
    "var f=document.forms[0];f.elements.sandbox_autologin.value=token;f.submit();"
    "}else{"
    "if(spin)spin.hidden=true;"
    "if(s2)s2.setAttribute('data-state','error');"
    "if(note)note.textContent='Open a fresh sign-in link from the stack page.';"
    "}})();"
)


def _php_literal(value: str) -> str:
    """A single-quoted PHP string literal (only backslash and quote are special there)."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _validate_request_path(request_path: str) -> str:
    if (not isinstance(request_path, str) or not _REQUEST_PATH_RE.fullmatch(request_path)
            or ".." in Path(request_path).parts):
        raise ValueError("autologin.request_path must be a clean absolute URL path")
    return request_path


def signed_token(kid: str, key_hex: str, user: str, expires_at: int, *,
                 nonce: bytes | None = None) -> str:
    """Build a short-lived HMAC-SHA256 v2 autologin token (87 base64url chars)."""
    if not isinstance(kid, str) or not _KID_RE.fullmatch(kid):
        raise ValueError("autologin kid must be 24 lowercase hex chars")
    if not isinstance(key_hex, str) or not _KEY_RE.fullmatch(key_hex):
        raise ValueError("autologin key must be 64 lowercase hex chars")
    if not isinstance(user, str) or not _USER_RE.fullmatch(user):
        raise ValueError("autologin user must be printable ASCII")
    if type(expires_at) is not int or not 0 < expires_at < (1 << 32):
        raise ValueError("autologin expires_at must fit in uint32")
    if nonce is None:
        nonce_bytes = secrets.token_bytes(16)
    elif isinstance(nonce, (bytes, bytearray)) and len(nonce) == 16:
        nonce_bytes = bytes(nonce)
    else:
        raise ValueError("autologin nonce must be 16 bytes")
    msg = f"{TOKEN_V2_DOMAIN}|{kid}|{expires_at}|{nonce_bytes.hex()}|{user}".encode("ascii")
    mac = hmac.new(bytes.fromhex(key_hex), msg, hashlib.sha256).digest()
    raw = bytes([TOKEN_V2_VERSION]) + bytes.fromhex(kid) + struct.pack(">I", expires_at) + nonce_bytes + mac
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def render_key_file(kid: str, key_hex: str, user: str, expires_at: int) -> str:
    """Render the per-copy WordPress PHP verification key module."""
    if not isinstance(kid, str) or not _KID_RE.fullmatch(kid):
        raise ValueError("autologin kid must be 24 lowercase hex chars")
    if not isinstance(key_hex, str) or not _KEY_RE.fullmatch(key_hex):
        raise ValueError("autologin key must be 64 lowercase hex chars")
    if not isinstance(user, str) or not _USER_RE.fullmatch(user):
        raise ValueError("autologin user must be printable ASCII")
    if type(expires_at) is not int or expires_at <= 0:
        raise ValueError("autologin key expires_at must be a positive integer")
    lit = _php_literal
    return (
        "<?php\n"
        "if (!defined('ABSPATH')) { http_response_code(404); exit; }\n"
        f"return array('kid' => {lit(kid)}, 'key' => {lit(key_hex)}, "
        f"'user' => {lit(user)}, 'expires_at' => {int(expires_at)});\n"
    )


def opener_response() -> tuple[str, str]:
    """Return ``(html_body, csp_value)`` shared by PHP, Caddy, and Nginx openers."""
    style_hash = base64.b64encode(hashlib.sha256(_STYLE.encode()).digest()).decode()
    script_hash = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    page = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="color-scheme" content="light dark">'
        '<meta name="robots" content="noindex,nofollow"><title>Signing into WordPress…</title>'
        f'<style>{_STYLE}</style></head>'
        '<body><main class="card">'
        '<div class="head"><span id="spin" class="spin" aria-hidden="true"></span>'
        '<div class="title">Signing into WordPress…</div></div>'
        '<ol class="steps">'
        '<li class="step" data-state="done"><span class="dot" aria-hidden="true"></span><span>One-time login link ready.</span></li>'
        '<li id="s2" class="step" data-state="active"><span class="dot" aria-hidden="true"></span><span>Signing into WordPress.</span></li>'
        '<li id="s3" class="step" data-state="pending"><span class="dot" aria-hidden="true"></span><span>Opening WordPress dashboard.</span></li>'
        '</ol>'
        '<p id="note" class="note">Verifying one-time login…</p>'
        '<form method="post" class="sr"><input type="hidden" name="sandbox_autologin">'
        '<button type="submit">Continue</button></form>'
        '<noscript><p class="note">Enable JavaScript to finish signing in.</p></noscript>'
        f'<script>{_SCRIPT}</script></main></body></html>'
    )
    csp = (
        f"default-src 'none'; style-src 'sha256-{style_hash}'; "
        f"script-src 'sha256-{script_hash}'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    return page, csp


def caddy_opener_parts(request_path: str) -> tuple[str, str]:
    """Return ``(site_level_matcher, handle_block)`` for zero-PHP GET autologin opener."""
    path = _validate_request_path(request_path)
    page, csp = opener_response()
    if "`" in page or "\n" in page or "\r" in page:
        raise ValueError("opener HTML contains unsupported characters for Caddyfile")
    escaped_page = page.replace("{", "\\{").replace("}", "\\}")
    matcher = (
        "    @sandbox_autologin_opener {\n"
        "        method GET HEAD\n"
        f"        path {path}\n"
        "        query sandbox_autologin=1\n"
        "    }\n"
    )
    handler = (
        "    handle @sandbox_autologin_opener {\n"
        "        header Content-Type \"text/html; charset=utf-8\"\n"
        "        header Cache-Control \"no-store\"\n"
        "        header Referrer-Policy \"same-origin\"\n"
        f"        header Content-Security-Policy \"{csp}\"\n"
        f"        respond `{escaped_page}` 200\n"
        "    }\n"
    )
    return matcher, handler


def caddy_opener_block(request_path: str) -> str:
    matcher, handler = caddy_opener_parts(request_path)
    return matcher + handler


def nginx_opener_config(prefix: str, request_path: str, *,
                        ni_loc: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Return ``(map_lines, location_lines, dispatch_lines)`` for zero-PHP GET opener."""
    path = _validate_request_path(request_path)
    page, csp = opener_response()
    if "$" in page or "\n" in page or "\r" in page:
        raise ValueError("opener HTML contains unsupported characters for Nginx")
    escaped_page = page.replace("\\", "\\\\").replace("'", "\\'")
    if len(escaped_page) > 3800:
        raise ValueError("opener HTML exceeds Nginx parameter bound")
    escaped_rx = re.escape(path)
    map_lines = [
        f'map "$request_method:$uri:$arg_sandbox_autologin" ${prefix}_autologin_opener {{',
        "    default 0;",
        f'    "~^GET:{escaped_rx}:1$" 1;',
        f'    "~^HEAD:{escaped_rx}:1$" 1;',
        "}",
    ]
    location_lines = [
        "    location @sandbox_autologin_opener {",
        '        default_type "text/html; charset=utf-8";',
        '        add_header Cache-Control "no-store" always;',
        '        add_header Referrer-Policy "same-origin" always;',
        f'        add_header Content-Security-Policy "{csp}" always;',
        *ni_loc,
        f"        return 200 '{escaped_page}';",
        "    }",
    ]
    dispatch_lines = [
        "        error_page 418 =200 @sandbox_autologin_opener;",
        f"        if (${prefix}_autologin_opener) {{",
        "            return 418;",
        "        }",
    ]
    return map_lines, location_lines, dispatch_lines


def render_plugin() -> str:
    """Keep hashes and signed-key verification in WordPress across plugin installs."""
    page, csp = opener_response()
    return (
        _PLUGIN
        .replace('__PAGE__', _php_literal(page))
        .replace('__CSP__', _php_literal(csp))
    )


def register_script(container_path: str, token_hash: str, user: str, issued_at: int, expires_at: int) -> str:
    """PHP CLI program; bootstrap WordPress with SHORTINIT, then register only a hash."""
    if not re.fullmatch(r"[0-9a-f]{64}", token_hash):
        raise ValueError("autologin hash must be SHA-256 hex")
    literal = _php_literal
    return (f"$directory = dirname({literal(container_path)}); "
            "while (!is_file($directory . '/wp-load.php')) { "
            "$parent = dirname($directory); if ($parent === $directory) { exit(71); } $directory = $parent; } "
            "if (!defined('SHORTINIT')) { define('SHORTINIT', true); } "
            "require $directory . '/wp-load.php'; "
            f"if (!function_exists('sandbox_host_autologin_register')) {{ require_once {literal(container_path)}; }} "
            "if (!function_exists('sandbox_host_autologin_register')) { exit(72); } "
            f"sandbox_host_autologin_register({literal(token_hash)}, {literal(user)}, "
            f"{int(issued_at)}, {int(expires_at)});")


_PLUGIN = r'''<?php
/** Generated Sandbox WordPress sign-in handler. Raw tokens are never stored. */
defined('ABSPATH') || exit;

function sandbox_host_autologin_pool_key() {
    return 'sandbox_host_autologin_pool_' . substr(hash('sha256', __FILE__), 0, 16);
}

function sandbox_host_autologin_with_pool($operation) {
    global $wpdb;
    $key = sandbox_host_autologin_pool_key();
    $lock = 'sb-autologin-' . sha1(DB_NAME . $wpdb->base_prefix . $key);
    if ('1' !== (string) $wpdb->get_var($wpdb->prepare('SELECT GET_LOCK(%s, 10)', $lock))) {
        throw new RuntimeException('Sandbox sign-in is busy. Click again.');
    }
    try {
        // Other workers can update this option while this process waits for the lock.
        if (is_multisite()) {
            $network = get_current_network_id();
            wp_cache_delete($network . ':' . $key, 'site-options');
            wp_cache_delete($network . ':notoptions', 'site-options');
        } else {
            wp_cache_delete($key, 'options');
            wp_cache_delete('alloptions', 'options');
            wp_cache_delete('notoptions', 'options');
        }
        $pool = get_site_option($key, array());
        if (!is_array($pool)) {
            throw new RuntimeException('Sandbox sign-in state is unavailable.');
        }
        $before = $pool;
        foreach ($pool as $hash => $entry) {
            if (!is_array($entry) || !isset($entry['expires_at']) || $entry['expires_at'] <= time()) {
                unset($pool[$hash]);
            }
        }
        $result = $operation($pool);
        if ($pool !== $before && !update_site_option($key, $pool)) {
            throw new RuntimeException('Sandbox sign-in state could not be saved.');
        }
        return $result;
    } finally {
        $wpdb->get_var($wpdb->prepare('SELECT RELEASE_LOCK(%s)', $lock));
    }
}

function sandbox_host_autologin_register($hash, $user, $issued_at, $expires_at) {
    if (!preg_match('/^[0-9a-f]{64}$/D', $hash) || $expires_at <= time() || $expires_at - $issued_at > 3600) {
        throw new RuntimeException('Invalid Sandbox sign-in registration.');
    }
    sandbox_host_autologin_with_pool(static function (&$pool) use ($hash, $user, $issued_at, $expires_at) {
        uasort($pool, static function ($a, $b) { return $a['issued_at'] <=> $b['issued_at']; });
        while (count($pool) >= 8) { array_shift($pool); }
        $pool[$hash] = array('user' => $user, 'issued_at' => $issued_at, 'expires_at' => $expires_at);
    });
}

function sandbox_host_autologin_consume($token) {
    $hash = hash('sha256', $token);
    return sandbox_host_autologin_with_pool(static function (&$pool) use ($hash) {
        if (!isset($pool[$hash])) { return false; }
        $user = $pool[$hash]['user'];
        unset($pool[$hash]);
        return $user;
    });
}

function sandbox_host_autologin_consume_signed($token) {
    if (!is_string($token) || strlen($token) !== 87 || preg_match('/[^A-Za-z0-9_-]/', $token)) {
        return false;
    }
    $raw = base64_decode(strtr($token, '-_', '+/') . '=', true);
    if (!is_string($raw) || strlen($raw) !== 65 || ord($raw[0]) !== 2) {
        return false;
    }
    $kid = bin2hex(substr($raw, 1, 12));
    if (!preg_match('/^[0-9a-f]{24}$/D', $kid)) {
        return false;
    }
    $exp_parts = unpack('N', substr($raw, 13, 4));
    if (!is_array($exp_parts) || !isset($exp_parts[1])) {
        return false;
    }
    $exp = (int) $exp_parts[1];
    $now = time();
    if ($exp <= $now || $exp > $now + 3600) {
        return false;
    }
    $nonce_hex = bin2hex(substr($raw, 17, 16));
    $mac = substr($raw, 33, 32);
    $key_file = dirname(__FILE__) . '/.sandbox-autologin-keys/' . $kid . '.php';
    if (!is_file($key_file)) {
        return false;
    }
    $meta = include $key_file;
    if (!is_array($meta) || ($meta['kid'] ?? null) !== $kid
            || !is_string($meta['key'] ?? null) || !preg_match('/^[0-9a-f]{64}$/D', $meta['key'])
            || !is_string($meta['user'] ?? null) || $meta['user'] === ''
            || !is_int($meta['expires_at'] ?? null) || $now >= $meta['expires_at'] || $exp > $meta['expires_at']) {
        return false;
    }
    $key_bin = hex2bin($meta['key']);
    if ($key_bin === false) {
        return false;
    }
    $msg = 'sandbox-host-autologin.v2|' . $kid . '|' . $exp . '|' . $nonce_hex . '|' . $meta['user'];
    $expected = hash_hmac('sha256', $msg, $key_bin, true);
    if (!hash_equals($expected, $mac)) {
        return false;
    }
    global $wpdb;
    if (!isset($wpdb) || !is_object($wpdb)) {
        return false;
    }
    $used = 'sb_al_n_' . substr(hash('sha256', $kid . '|' . $nonce_hex), 0, 40);
    $claimed = $wpdb->query($wpdb->prepare(
        "INSERT IGNORE INTO {$wpdb->base_prefix}options (option_name, option_value, autoload) VALUES (%s, %s, 'no')",
        $used, (string) $exp
    ));
    if ((int) $claimed !== 1) {
        return false;
    }
    $wpdb->query($wpdb->prepare(
        "DELETE FROM {$wpdb->base_prefix}options WHERE option_name LIKE %s AND CAST(option_value AS UNSIGNED) < %d LIMIT 32",
        'sb\\_al\\_n\\_%',
        $now
    ));
    return $meta['user'];
}

function sandbox_host_autologin_emit_opener() {
    header('Cache-Control: no-store');
    header('Referrer-Policy: same-origin');
    header('X-Robots-Tag: noindex, nofollow');
    header('Content-Type: text/html; charset=utf-8');
    header('Content-Security-Policy: ' . __CSP__);
    echo __PAGE__;
    exit;
}

function sandbox_host_autologin_same_origin($origin) {
    if (!is_string($origin)) { return false; }
    $source = parse_url($origin);
    $site = parse_url(home_url('/'));
    if (!is_array($source) || !is_array($site) || isset($source['user']) || isset($source['pass']) ||
        isset($source['path']) || isset($source['query']) || isset($source['fragment'])) { return false; }
    foreach (array($source, $site) as $parts) {
        if (!isset($parts['scheme'], $parts['host']) ||
            !in_array(strtolower($parts['scheme']), array('http', 'https'), true)) { return false; }
    }
    $source_port = $source['port'] ?? (strtolower($source['scheme']) === 'https' ? 443 : 80);
    $site_port = $site['port'] ?? (strtolower($site['scheme']) === 'https' ? 443 : 80);
    return strtolower($source['scheme']) === strtolower($site['scheme']) &&
           strtolower($source['host']) === strtolower($site['host']) && $source_port === $site_port;
}

$sandbox_host_autologin_handle = static function () {
    if (!isset($_GET['sandbox_autologin']) && !isset($_POST['sandbox_autologin'])) { return; }
    if (($_SERVER['REQUEST_METHOD'] ?? 'GET') !== 'POST') {
        sandbox_host_autologin_emit_opener();
    }
    header('Cache-Control: no-store');
    header('Referrer-Policy: same-origin');
    header('X-Robots-Tag: noindex, nofollow');
    if (is_multisite() && function_exists('ms_cookie_constants')) {
        ms_cookie_constants();
    }
    if (function_exists('wp_cookie_constants')) {
        wp_cookie_constants();
    }
    if (function_exists('wp_ssl_constants')) {
        wp_ssl_constants();
    }
    if (defined('WPINC')) {
        if (is_file(ABSPATH . WPINC . '/vars.php')) {
            require_once ABSPATH . WPINC . '/vars.php';
        }
        if (!function_exists('wp_set_auth_cookie') && is_file(ABSPATH . WPINC . '/pluggable.php')) {
            require_once ABSPATH . WPINC . '/pluggable.php';
        }
    }
    if (!sandbox_host_autologin_same_origin($_SERVER['HTTP_ORIGIN'] ?? null) ||
        (isset($_SERVER['HTTP_SEC_FETCH_SITE']) && $_SERVER['HTTP_SEC_FETCH_SITE'] !== 'same-origin')) {
        status_header(403);
        wp_die('This sign-in must be opened in a browser from the stack page.', '', array('response' => 403));
    }
    $token = $_POST['sandbox_autologin'] ?? null;
    if (!is_string($token) || (strlen($token) !== 43 && strlen($token) !== 87) || preg_match('/[^A-Za-z0-9_-]/', $token)) {
        status_header(403);
        wp_die('Open a fresh sign-in link from the stack page.', '', array('response' => 403));
    }
    try {
        $unslashed = wp_unslash($token);
        $login = strlen($unslashed) === 87
            ? sandbox_host_autologin_consume_signed($unslashed)
            : sandbox_host_autologin_consume($unslashed);
    } catch (Throwable $error) {
        $login = false;
    }
    if (!$login || !($user = get_user_by('login', $login))) {
        status_header(403);
        wp_die('This Sandbox sign-in was used or expired. Click sign-in again on the stack page.', '',
               array('response' => 403));
    }
    wp_set_current_user($user->ID);
    wp_set_auth_cookie($user->ID, false, is_ssl());
    wp_safe_redirect(is_multisite() ? network_admin_url() : admin_url());
    exit;
};
if (PHP_SAPI !== 'cli' && isset($_GET['sandbox_autologin'])
        && is_string($_GET['sandbox_autologin'])
        && $_GET['sandbox_autologin'] === '1'
        && ($_SERVER['REQUEST_METHOD'] ?? 'GET') !== 'POST') {
    sandbox_host_autologin_emit_opener();
}
if (PHP_SAPI !== 'cli') {
    add_action('muplugins_loaded', $sandbox_host_autologin_handle, 1);
}
add_action('init', $sandbox_host_autologin_handle, 1);
'''


def native_plugin_path(wp_dir: str, relative: str = NATIVE_PLUGIN_PATH) -> str:
    """The plugin's absolute path inside a native site's ``wp_dir``; never outside it."""
    from sandbox.hosting.native.models import validate_wp_dir
    root = validate_wp_dir(wp_dir)
    if not isinstance(relative, str) or not _RELATIVE_PHP.fullmatch(relative) \
            or any(part in (".", "..") for part in relative.split("/")):
        raise AutologinError("autologin_path_invalid", "the plugin path must be a relative .php path")
    return f"{root}/{relative}"


def native_install_script(target: str, plugin: str) -> str:
    """PHP CLI program: write ``plugin`` to ``target`` atomically, then prove it landed."""
    digest = hashlib.sha256(plugin.encode()).hexdigest()
    payload = base64.b64encode(plugin.encode()).decode()
    return ("umask(0022); "
            f"$t={_php_literal(target)}; $d=dirname($t); "
            "if (!is_dir($d) && !mkdir($d,0755,true)) exit(74); "
            f"$bytes=base64_decode({_php_literal(payload)}, true); if ($bytes===false) exit(76); "
            "$tmp=$t.'.tmp.'.getmypid(); "
            "if (file_put_contents($tmp,$bytes)!==strlen($bytes) || !chmod($tmp,0644) || !rename($tmp,$t)) "
            "{ @unlink($tmp); exit(75); } "
            f"if (!is_file($t) || hash_file('sha256',$t)!=={_php_literal(digest)}) exit(77);")


def native_install(service, *, rex_client, key: str, registration: dict | None = None,
                   relative: str = NATIVE_PLUGIN_PATH,
                   timeout: int = NATIVE_TIMEOUT_SECONDS) -> dict:
    """Install the autologin mu-plugin into a native ``rexenv-site`` and optionally register a sign-in.

    ``registration`` is ``{"token_hash", "user", "issued_at", "expires_at"}``; only
    the hash reaches the site. Both steps run as PHP through ``rex_client.run``
    with ``cwd`` set to the site's ``wp_dir``; nothing runs ``docker``.
    """
    from sandbox.hosting.native.models import KIND_REXENV_SITE
    if getattr(service, "kind", None) != KIND_REXENV_SITE:
        raise AutologinError("autologin_unsupported_service",
                             "autologin installs only into a Sandbox-owned rexenv-site")
    if rex_client is None:
        raise AutologinError("autologin_runtime_unavailable", "a RexEnv client is required")
    target = native_plugin_path(service.wp_dir, relative)
    steps = [("install", native_install_script(target, render_plugin()))]
    if registration is not None:
        steps.append(("register", register_script(
            target, registration["token_hash"], registration["user"],
            registration["issued_at"], registration["expires_at"])))
    from sandbox.hosting.native.models import NativeHostingError
    from sandbox.hosting.native.services import site_php_paths
    try:
        paths = site_php_paths(service)
    except NativeHostingError as exc:
        raise AutologinError(exc.code, str(exc)) from exc
    done = []
    for step, program in steps:
        result = rex_client.run(f"{key}-autologin-{step}",
                                ["php", "-d", f"memory_limit={NATIVE_MEMORY_LIMIT}", "-r", program],
                                cwd=service.wp_dir, timeout=timeout, paths=paths)
        if result.returncode != 0:
            raise AutologinError(f"autologin_{step}_failed",
                                 f"{service.native_name}: {step} exited {result.returncode}")
        done.append(step)
    return {"ok": True, "service": service.name, "native_name": service.native_name,
            "plugin": target, "steps": done}

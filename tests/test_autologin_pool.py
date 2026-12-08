"""Exercise the bounded WordPress hash pool with PHP and a small WP API fixture."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from sandbox.hosting import autologin
from tests.subprocess_support import run_test_process, synthetic_environment


@unittest.skipUnless(shutil.which("php"), "PHP CLI is unavailable")
class AutologinPoolTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.plugin = self.root / "plugin.php"
        self.plugin.write_text(autologin.render_plugin())
        self.runner = self.root / "run.php"
        self.runner.write_text('''<?php
const ABSPATH = '/fixture/';
const DB_NAME = 'fixture';
class FakeDB {
    public $base_prefix = 'wp_';
    function prepare($sql, ...$args) { return $sql; }
    function get_var($sql) { return '1'; }
}
$wpdb = new FakeDB();
function get_site_option($key, $default) {
    $path = __DIR__ . '/options.json';
    return file_exists($path) ? json_decode(file_get_contents($path), true) : $default;
}
function update_site_option($key, $value) {
    return file_put_contents(__DIR__ . '/options.json', json_encode($value)) !== false;
}
function add_action($name, $callback, ...$args) { $GLOBALS['action'] = $callback; }
function wp_cache_delete(...$args) {}
function is_multisite() { return false; }
function home_url($path) { return 'https://wp.example.test' . $path; }
function status_header($status) {}
function wp_die($message, $title = '', $args = array()) {
    // WordPress answers 500 unless the args name another response code.
    $response = is_array($args) && isset($args['response']) ? $args['response'] : 500;
    file_put_contents(__DIR__ . '/refusal.json', json_encode(array('message' => $message, 'response' => $response)));
    echo 'refused'; exit;
}
function wp_unslash($value) { return $value; }
function get_user_by($field, $value) { return (object) array('ID' => 1); }
function wp_set_current_user($id) {}
function wp_set_auth_cookie(...$args) {}
function is_ssl() { return true; }
function admin_url() { return 'https://wp.example.test/wp-admin/'; }
function wp_safe_redirect($url) { echo 'signed-in'; }
require __DIR__ . '/plugin.php';
$input = json_decode($argv[1], true);
if ($input['op'] === 'request') {
    $_GET = array(); $_POST = array('sandbox_autologin' => $input['token']);
    $_SERVER['REQUEST_METHOD'] = 'POST';
    if (isset($input['origin'])) { $_SERVER['HTTP_ORIGIN'] = $input['origin']; }
    if (isset($input['site'])) { $_SERVER['HTTP_SEC_FETCH_SITE'] = $input['site']; }
    ($GLOBALS['action'])();
} elseif ($input['op'] === 'mint') {
    sandbox_host_autologin_register($input['hash'], 'admin', $input['issued'], $input['expires']);
    echo 'minted';
} else {
    echo json_encode(sandbox_host_autologin_consume($input['token']));
}
''')

    def run_php(self, payload):
        result = run_test_process([shutil.which("php"), str(self.runner), json.dumps(payload)],
                                  capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def mint(self, token, issued=None, expires=None):
        now = int(time.time())
        self.run_php({"op": "mint", "hash": hashlib.sha256(token.encode()).hexdigest(),
                      "issued": now if issued is None else issued,
                      "expires": now + 120 if expires is None else expires})

    def consume(self, token):
        return json.loads(self.run_php({"op": "consume", "token": token}))

    def test_two_clicks_work_in_either_order_and_replay_is_refused(self):
        self.mint("first-token")
        self.mint("second-token")
        self.assertEqual(self.consume("second-token"), "admin")
        self.assertEqual(self.consume("first-token"), "admin")
        self.assertFalse(self.consume("first-token"))

    def test_eight_unused_bound_drops_oldest_and_spent_slots_are_reusable(self):
        for i in range(8):
            self.mint(f"token-{i}", issued=int(time.time()) - 10 + i)
        self.assertEqual(self.consume("token-7"), "admin")
        self.mint("new-token")
        self.assertEqual(self.consume("token-0"), "admin")
        self.mint("overflow-one")
        self.mint("overflow-two")
        self.assertFalse(self.consume("token-1"))
        self.assertEqual(self.consume("overflow-two"), "admin")

    def test_expired_pool_entry_cannot_sign_in(self):
        self.mint("expired-token")
        pool = json.loads((self.root / "options.json").read_text())
        pool[hashlib.sha256(b"expired-token").hexdigest()]["expires_at"] = int(time.time()) - 1
        (self.root / "options.json").write_text(json.dumps(pool))
        self.assertFalse(self.consume("expired-token"))

    def test_invalid_token_never_consumes_a_valid_one(self):
        self.mint("valid-token")
        self.assertFalse(self.consume("invalid-token"))
        self.assertEqual(self.consume("valid-token"), "admin")

    def test_foreign_or_missing_origin_cannot_consume_from_own_page(self):
        token = 'a' * 43
        self.mint(token)
        for headers in ({'origin': 'https://foreign.example.test'}, {},
                        {'origin': 'null'}, {'origin': 'https://wp.example.test:444'},
                        {'origin': 'https://wp.example.test', 'site': 'cross-site'}):
            self.assertEqual(self.run_php({'op': 'request', 'token': token, **headers}), 'refused')
        self.assertEqual(self.run_php({'op': 'request', 'token': token,
                                      'origin': 'https://wp.example.test', 'site': 'same-origin'}), 'signed-in')
        self.assertFalse(self.consume(token))

    def refusal(self, payload):
        self.assertEqual(self.run_php({'op': 'request', **payload}), 'refused')
        return json.loads((self.root / 'refusal.json').read_text())

    def test_every_refusal_answers_403_and_origin_has_its_own_message(self):
        token = 'b' * 43
        self.mint(token)
        origin = self.refusal({'token': token})
        bad_format = self.refusal({'token': 'short', 'origin': 'https://wp.example.test',
                                   'site': 'same-origin'})
        unknown = self.refusal({'token': 'c' * 43, 'origin': 'https://wp.example.test',
                                'site': 'same-origin'})
        self.assertEqual([item['response'] for item in (origin, bad_format, unknown)], [403, 403, 403])
        self.assertEqual(origin['message'], 'This sign-in must be opened in a browser from the stack page.')
        self.assertEqual(bad_format['message'], 'Open a fresh sign-in link from the stack page.')
        self.assertIn('used or expired', unknown['message'])
        self.assertEqual(len({origin['message'], bad_format['message'], unknown['message']}), 3)
        self.assertEqual(self.consume(token), 'admin')

    def test_register_script_works_under_shortinit_without_auto_loaded_muplugins(self):
        wp_root = self.root / "wp"
        mu_plugin = wp_root / "wp-content" / "mu-plugins" / "sandbox-host-autologin.php"
        mu_plugin.parent.mkdir(parents=True)
        mu_plugin.write_text(autologin.render_plugin())
        runner_head = self.runner.read_text().split("require __DIR__")[0]
        # Emulate WordPress SHORTINIT: requires SHORTINIT=true and does NOT auto-load mu-plugins.
        (wp_root / "wp-load.php").write_text(
            "<?php\nif (!defined('SHORTINIT') || SHORTINIT !== true) { exit(80); }\n"
        )
        token = "d" * 43
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        now = int(time.time())
        script = autologin.register_script(str(mu_plugin), token_hash, "admin", now, now + 120)
        harness = self.root / "shortinit-register.php"
        harness.write_text(
            "<?php\n"
            + runner_head.replace("<?php\n", "")
            + "\n"
            + script + "\n"
        )
        result = run_test_process([shutil.which("php"), str(harness)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(self.consume(token), "admin")
        self.assertFalse(self.consume(token))


class AutologinRefusalTextTest(unittest.TestCase):
    """Runs without PHP: every refusal in the plugin passes the 403 response arg."""

    def test_rendered_plugin_refusals_pass_response_403(self):
        plugin = autologin.render_plugin()
        self.assertEqual(plugin.count('wp_die('), 3)
        self.assertEqual(plugin.count("array('response' => 403)"), 3)
        self.assertIn('This sign-in must be opened in a browser from the stack page.', plugin)
        # The same-origin guard itself is unchanged.
        self.assertIn('sandbox_host_autologin_same_origin($_SERVER', plugin)
        self.assertIn("$_SERVER['HTTP_SEC_FETCH_SITE'] !== 'same-origin'", plugin)

    def test_register_script_bootstraps_shortinit_and_loads_plugin_directly(self):
        path = "/var/www/html/wp-content/mu-plugins/x.php"
        script = autologin.register_script(path, "0" * 64, "admin", 100, 200)
        shortinit_idx = script.find("define('SHORTINIT', true)")
        load_idx = script.find("require $directory . '/wp-load.php'")
        req_idx = script.find(f"require_once '{path}'")
        self.assertGreater(shortinit_idx, 0)
        self.assertGreater(load_idx, shortinit_idx)
        self.assertGreater(req_idx, load_idx)

    def test_rendered_plugin_registers_early_muplugins_loaded_hook(self):
        plugin = autologin.render_plugin()
        self.assertIn("add_action('muplugins_loaded', $sandbox_host_autologin_handle, 1)", plugin)
        for symbol in ("ms_cookie_constants()", "wp_cookie_constants()", "wp_ssl_constants()", "pluggable.php"):
            self.assertIn(symbol, plugin)

    def test_rendered_plugin_csp_matches_inline_style_and_script_hashes(self):
        plugin = autologin.render_plugin()
        self.assertIn("header('Content-Type: text/html; charset=utf-8');", plugin)
        self.assertNotIn("unsafe-inline", plugin)
        runner = (
            "<?php\n"
            "const ABSPATH = '/fixture/';\n"
            "function add_action($name, $cb, ...$args) { $GLOBALS['h'] = $cb; }\n"
            + plugin.replace("<?php", "", 1) + "\n"
            "$_GET['sandbox_autologin'] = '1';\n"
            "$_SERVER['REQUEST_METHOD'] = 'GET';\n"
            "($GLOBALS['h'])();\n"
        )
        php = shutil.which("php")
        if not php:
            self.skipTest("PHP CLI is unavailable")
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "get.php"
            script.write_text(runner)
            res = run_test_process([php, str(script)], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr)
            html = res.stdout
        style_m = re.search(r"<style>(.*?)</style>", html, re.S)
        script_m = re.search(r"<script>(.*?)</script>", html, re.S)
        self.assertIsNotNone(style_m)
        self.assertIsNotNone(script_m)
        style_hash = base64.b64encode(hashlib.sha256(style_m.group(1).encode("utf-8")).digest()).decode()
        script_hash = base64.b64encode(hashlib.sha256(script_m.group(1).encode("utf-8")).digest()).decode()
        _page, csp = autologin.opener_response()
        self.assertIn(f"style-src 'sha256-{style_hash}'", csp)
        self.assertIn(f"script-src 'sha256-{script_hash}'", csp)
        self.assertIn(f"style-src \\'sha256-{style_hash}\\'", plugin)
        self.assertIn(f"script-src \\'sha256-{script_hash}\\'", plugin)

    def test_caddy_and_nginx_openers_unescape_to_exact_opener_html(self):
        page, csp = autologin.opener_response()
        caddy = autologin.caddy_opener_block("/wp-login.php")
        match = re.search(r"respond `([^`]*)` 200", caddy)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1).replace("\\{", "{").replace("\\}", "}"), page)
        self.assertIn(f'Content-Security-Policy "{csp}"', caddy)

        maps, loc, dispatch = autologin.nginx_opener_config("p", "/wp-login.php", ni_loc=[])
        self.assertIn('"~^GET:/wp\\-login\\.php:1$" 1;', "\n".join(maps))
        self.assertIn("if ($p_autologin_opener) {", "\n".join(dispatch))
        nx_match = re.search(r"return 200 '(.*)';$", "\n".join(loc), re.M)
        self.assertIsNotNone(nx_match)
        self.assertEqual(re.sub(r"\\(.)", r"\1", nx_match.group(1)), page)

    def test_unsafe_request_paths_are_refused_across_openers_and_manifest_validation(self):
        import sandbox.core._hosting as hosting

        for bad in ("/}", "/{http.request.uri}", "/*", "/a;b", "/a\x00b", "/../wp-login.php"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    autologin.caddy_opener_parts(bad)
                with self.assertRaises(ValueError):
                    autologin.nginx_opener_config("p", bad, ni_loc=[])
                with self.assertRaisesRegex(hosting.HostingError, "autologin.request_path"):
                    hosting._autologin({
                        "autologin": {
                            "user": "admin",
                            "container_path": "/var/www/html/wp-content/mu-plugins/x.php",
                            "request_path": bad,
                        },
                    })


@unittest.skipUnless(shutil.which("php"), "PHP CLI is unavailable")
class AutologinSignedV2Test(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "plugin.php").write_text(autologin.render_plugin())
        self.kid = "a1b2c3d4e5f60718293a4b5c"
        self.key_hex = "0f" * 32
        self.expires = int(time.time()) + 600
        self.key_dir = self.root / autologin.KEY_SUBDIR
        self.key_dir.mkdir()
        (self.key_dir / f"{self.kid}.php").write_text(
            autologin.render_key_file(self.kid, self.key_hex, "admin", self.expires + 3600)
        )
        self.runner = self.root / "run_v2.php"
        self.runner.write_text('''<?php
const ABSPATH = '/fixture/';
class JsonDB {
    public $base_prefix = 'wp_';
    private $path;
    function __construct($path) { $this->path = $path; }
    function prepare($sql, ...$args) { return array($sql, $args); }
    function query($prepared) {
        [$sql, $args] = $prepared;
        $rows = file_exists($this->path) ? json_decode(file_get_contents($this->path), true) : array();
        if (str_contains($sql, 'INSERT IGNORE INTO')) {
            if (isset($rows[$args[0]])) return 0;
            $rows[$args[0]] = (int) $args[1];
            file_put_contents($this->path, json_encode($rows));
            return 1;
        }
        if (str_contains($sql, 'DELETE FROM')) {
            $cutoff = (int) $args[1];
            $removed = 0;
            foreach ($rows as $name => $exp) {
                if (str_starts_with($name, 'sb_al_n_') && (int) $exp < $cutoff) {
                    unset($rows[$name]);
                    $removed++;
                }
            }
            file_put_contents($this->path, json_encode($rows));
            return $removed;
        }
        return 0;
    }
    function get_var($prepared) { return '1'; }
}
$wpdb = new JsonDB(__DIR__ . '/options_db.json');
function get_site_option($k, $d) { return $d; }
function update_site_option($k, $v) { return true; }
function add_action($name, $cb, ...$args) { $GLOBALS['action'] = $cb; }
function wp_cache_delete(...$a) {}
function is_multisite() { return false; }
function home_url($p) { return 'https://wp.example.test' . $p; }
function status_header($s) {}
function wp_die($m, $t='', $a=array()) { echo 'refused:' . ($a['response'] ?? 500); exit; }
function wp_unslash($v) { return $v; }
function get_user_by($f, $v) { return $v === 'admin' ? (object) array('ID' => 1) : false; }
function wp_set_current_user($id) {}
function wp_set_auth_cookie(...$a) {}
function is_ssl() { return true; }
function admin_url() { return 'https://wp.example.test/wp-admin/'; }
function wp_safe_redirect($u) { echo 'signed-in'; }
require __DIR__ . '/plugin.php';
$in = json_decode($argv[1], true);
$_GET = array();
$_POST = array('sandbox_autologin' => $in['token']);
$_SERVER['REQUEST_METHOD'] = 'POST';
if (isset($in['origin'])) $_SERVER['HTTP_ORIGIN'] = $in['origin'];
if (isset($in['site'])) $_SERVER['HTTP_SEC_FETCH_SITE'] = $in['site'];
($GLOBALS['action'])();
''')

    def post(self, token, *, origin="https://wp.example.test", site="same-origin"):
        payload = {"token": token, **({"origin": origin} if origin is not None else {}),
                   **({"site": site} if site is not None else {})}
        res = run_test_process([shutil.which("php"), str(self.runner), json.dumps(payload)],
                               capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout

    def test_v2_signed_token_enforces_origin_single_use_expiry_mac_and_kid(self):
        token = autologin.signed_token(self.kid, self.key_hex, "admin", self.expires)
        self.assertEqual(len(token), 87)
        # Foreign origin is refused BEFORE consuming the nonce, so valid click still succeeds.
        self.assertEqual(self.post(token, origin="https://evil.example.test"), "refused:403")
        self.assertEqual(self.post(token), "signed-in")
        self.assertEqual(self.post(token), "refused:403")

        tampered = token[:-1] + ("B" if token[-1] != "B" else "C")
        self.assertEqual(self.post(tampered), "refused:403")
        expired = autologin.signed_token(self.kid, self.key_hex, "admin", int(time.time()) - 5)
        self.assertEqual(self.post(expired), "refused:403")
        unknown_kid = autologin.signed_token("ff" * 12, self.key_hex, "admin", self.expires)
        self.assertEqual(self.post(unknown_kid), "refused:403")

        # Key file refuses direct non-WordPress includes cleanly.
        direct = run_test_process([shutil.which("php"), str(self.key_dir / f"{self.kid}.php")],
                                  capture_output=True, text=True, timeout=15)
        self.assertEqual(direct.stdout, "")

    def test_v2_consume_prunes_stale_nonce_options(self):
        db = self.root / "options_db.json"
        db.write_text(json.dumps({"sb_al_n_stale001": int(time.time()) - 10, "unrelated": 1}))
        token = autologin.signed_token(self.kid, self.key_hex, "admin", self.expires)
        self.assertEqual(self.post(token), "signed-in")
        stored = json.loads(db.read_text())
        self.assertNotIn("sb_al_n_stale001", stored)
        self.assertIn("unrelated", stored)
        self.assertTrue(any(k.startswith("sb_al_n_") for k in stored))


@unittest.skipUnless(shutil.which('php') and shutil.which('node') and
                     os.environ.get('SANDBOX_TEST_PLAYWRIGHT_MODULE'),
                     'set SANDBOX_TEST_PLAYWRIGHT_MODULE to an installed Playwright module for browser fixture proof')
class AutologinBrowserTest(unittest.TestCase):
    """Exercise browser-built Origin headers against the generated PHP handler."""
    setUp = AutologinPoolTest.setUp
    run_php = AutologinPoolTest.run_php
    mint = AutologinPoolTest.mint

    def test_fragment_opener_preserves_origin_and_never_sends_token_in_urls(self):
        token = 'b' * 43
        self.mint(token)
        (self.root / 'plugin-control.php').write_text(autologin.render_plugin().replace(
            "Referrer-Policy: same-origin", "Referrer-Policy: no-referrer"))
        fixture = self.runner.read_text().split('$input = json_decode')[0]
        fixture = fixture.replace("return 'https://wp.example.test' . $path;",
                                  "return 'http://' . $_SERVER['HTTP_HOST'] . $path;")
        fixture = fixture.replace("require __DIR__ . '/plugin.php';",
            "require __DIR__ . (isset($_GET['control']) ? '/plugin-control.php' : '/plugin.php');")
        (self.root / 'serve.php').write_text(fixture + "($GLOBALS['action'])();\n")
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        address = f'http://127.0.0.1:{port}'
        log = (self.root / 'server.log').open('w')
        self.addCleanup(log.close)
        server = subprocess.Popen([shutil.which('php'), '-S', f'127.0.0.1:{port}', str(self.root / 'serve.php')],
                                  cwd=self.root, env=synthetic_environment(), stdout=log, stderr=log)
        def stop():
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
        self.addCleanup(stop)
        deadline = time.monotonic() + 5
        while True:
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.2):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    self.fail('PHP browser fixture did not start')
                time.sleep(0.05)
        script = self.root / 'browser.cjs'
        script.write_text('''
const {chromium} = require(process.argv[2]);
(async () => {
  const browser = await chromium.launch({headless:true});
  const page = await browser.newPage();
  const requests = [], errors = [], responses = [];
  const base = process.argv[3], token = 'b'.repeat(43);
  let stage = 'negative-control';
  try {
    page.on('pageerror', error => errors.push(error.message));
    page.on('console', msg => { if (msg.type() === 'error') errors.push(msg.text()); });
    page.on('response', r => responses.push({status:r.status(), policy:r.headers()['referrer-policy'],
      csp:r.headers()['content-security-policy']}));
    page.on('request', r => requests.push({method:r.method(), url:r.url(),
      origin:r.headers()['origin'] || null, referer:r.headers()['referer'] || null}));
    await page.goto(base + '/?sandbox_autologin=1&control=1#' + token);
    await page.waitForFunction(() => document.body.textContent === 'refused', null, {timeout:5000});
    stage = 'same-origin';
    await page.goto(base + '/?sandbox_autologin=1#' + token);
    await page.waitForFunction(() => document.body.textContent === 'signed-in', null, {timeout:5000});
    stage = 'replay';
    // A fragment-only navigation would reuse the signed-in document without running the opener.
    await page.goto('about:blank');
    await page.goto(base + '/?sandbox_autologin=1#' + token);
    await page.waitForFunction(() => document.body.textContent === 'refused', null, {timeout:5000});
    console.log(JSON.stringify(requests));
  } catch (error) {
    console.error(JSON.stringify({stage, message:error.message, requests, responses, errors,
      body:await page.locator('body').innerText()}).split(token).join('<fixture-token>'));
    process.exitCode = 1;
  } finally { await browser.close(); }
})().catch(e => { console.error(e.message); process.exitCode=1; });
''')
        result = run_test_process([shutil.which('node'), str(script),
                                   os.environ['SANDBOX_TEST_PLAYWRIGHT_MODULE'], address],
                                  timeout=40, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        requests = json.loads(result.stdout)
        posts = [row for row in requests if row['method'] == 'POST']
        self.assertEqual(len(posts), 3)
        self.assertEqual(posts[0]['origin'], 'null')
        self.assertEqual(posts[1]['origin'], address)
        self.assertEqual(posts[2]['origin'], address)
        for row in requests:
            self.assertNotIn(token, row['url'])
            self.assertNotIn(token, row['referer'] or '')

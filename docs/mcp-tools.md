# MCP tools (`mcp__sandbox__*`)

Every tool takes `project_dir`. Call `ensure_instance` first — other tools error until then. One directory ↔ one-or-more instances per worktree (multi-instance-per-root: pass `label=` to target/mint an additional instance, e.g. `qa` or `php81`; omit it for the default/sole instance — unchanged behavior). Never invent an instance name; instance names are derived, only `label` is user-chosen.

| Tool | Purpose |
|---|---|
| `ensure_instance` | Boot instance; returns URL. Call FIRST. |
| `instance_status` / `instance_logs` / `instance_exec` | Runtime-neutral status, bounded logs, and argv execution for generic Compose instances. |
| `destroy_instance` | Permanent delete (irreversible). |
| `recreate_instance` | Destroy + clean WP install. |
| `apply_config` | Reconcile config in place (no DB drop). |
| `run_tests` | PHPUnit → `{ok, passed, summary}`. `label=` targets a specific instance of a multi-instance root (e.g. a CI matrix cell). |
| `run_e2e` | Playwright with N workers, EACH on its own fresh instance (multi-instance-per-root) — see `docs/ci-e2e-runner-spec.md` §2. |
| `ci_plan` / `ci_run` | Interpret + (optionally) run a bounded subset of a project's GitHub Actions workflow locally, matrix cells fanned out to concurrent instances; deploy/publish steps skipped by default (`allow_deploy=true` to opt in) — see `docs/ci-e2e-runner-spec.md` §3. |
| `wp_cli` | Any `wp` command. |
| `wp_cli_async` / `wp_cli_job` / `wp_cli_job_kill` | Detached long-running wp commands. |
| `wp_exec` | Shell in container (composer, npm, php). |
| `wp_eval_live` | PHP in live WP runtime (full env). |
| `wp_rest` | WordPress REST API. |
| `http_fetch` | Anonymous HTTP probe (lighter than `visit`). |
| `visit` | Headless Chromium; auto-login on `/wp-admin/`. |
| `pixelmatch_diff` | Diff two PNGs (reference vs build) → mismatch % + per-band locator (`worstBands`). |
| `db_query` | SQL (`mutate: true` for writes). |
| `snapshot` / `wp_reset` | Capture a named snapshot (`db_only: true` skips uploads) / reset DB to `@install` (`confirm: true` required). |
| `qm_capture` | Query Monitor data for a URL. |
| `xdebug` | Toggle step-debugging. |
| `tail_log` | Tail debug.log / php / fpm / nginx. |
| `fs_read` / `fs_write` / `fs_list` | Files under instance WP dir. |
| `mail_list` / `mail_get` | Mailpit inbox. |
| `focus_get` | Focused plugin + its `CLAUDE.md`. |
| `activate_plugin` / `deactivate_plugin` | Toggle plugins. |
| `import_content` | WXR import from `runtime/seeds/`. |
| `cache_info` / `cache_clear` | Download cache (global; no `project_dir`). |
| `remote_readiness` | Read-only readiness rows for the project's remote; same envelope as `./sb remote readiness --json`. |
| `secure_instance` / `setup_domains` | HTTPS proxy / `.tst` domains. |
| `load_context` / `load_skill` / `load_workflow` | Pull deep guide / skill / workflow. |
| `list_skills` / `skill_write` / `skill_edit` / `skill_delete` | Author sandbox skills. |

The MCP startup instructions contain a static snapshot of enabled built-in skill
slugs, sources, and one-line descriptions only; skill bodies are not embedded. Use
`list_skills(project_dir=...)` for the live project/personal/sandbox catalog, then
`load_skill(name, project_dir=...)` only after a description matches the task.

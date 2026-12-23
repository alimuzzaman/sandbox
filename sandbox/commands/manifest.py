"""Explicit, deterministic built-in command-module manifest.

The CLI parser still contains a bounded compatibility bridge for old argument
definitions. New feature modules own a CommandSpec and need only be listed here.
"""

from __future__ import annotations

import importlib


BUILTIN_COMMAND_MODULES = (
    "sandbox.commands.lifecycle",
    "sandbox.commands.instances_cmd",
    "sandbox.commands.config_setup",
    "sandbox.commands.data",
    "sandbox.commands.wp",
    "sandbox.commands.domains",
    # Native owns the managed-runtime support/preflight surface, including the
    # secret-free Credential Vault capability/binding status report.
    "sandbox.commands.native",
    "sandbox.commands.server",
    "sandbox.commands.net",
    "sandbox.commands.debug",
    "sandbox.commands.abilities",
    "sandbox.commands.jobs",
    "sandbox.commands.jobs_runtime",
    "sandbox.commands.job_policy",
    "sandbox.commands.workspaces",
    "sandbox.commands.skill",
    "sandbox.commands.runtime",
    "sandbox.commands.integ",
    "sandbox.commands.ui_dash",
    "sandbox.commands.cache",
    "sandbox.commands.resources",
    "sandbox.commands.activation",
    "sandbox.commands.feedback",
    "sandbox.commands.license",
    "sandbox.commands.migrate",
    "sandbox.commands.uninstall",
    "sandbox.commands.e2e",
    "sandbox.commands.ci",
    "sandbox.commands.plugin_check",
    "sandbox.commands.zip",
    "sandbox.commands.remote",
    "sandbox.commands.deploy",
    "sandbox.commands.delivery",
    "sandbox.commands.publisher_proof",
    "sandbox.commands.hosting",
    "sandbox.commands.preview",
    "sandbox.commands.secrets",
    "sandbox.commands.hermes",
    "sandbox.commands.recovery",
    "sandbox.commands.sync",
    "sandbox.commands.owned_storage",
    "sandbox.commands.notes",
    "sandbox.commands.run",
)

# Every currently shipped parser still defined in ``sandbox.cli`` is named here
# as an explicit compatibility bridge. Feature modules can replace one of these
# entries with a CommandSpec/configure callback without changing the CLI
# composition root or a command handler.
LEGACY_BRIDGE_COMMANDS = {
    "up": "lifecycle", "down": "lifecycle", "status": "lifecycle",
    "logs": "lifecycle", "shell": "lifecycle", "install": "lifecycle",
    "smoke": "lifecycle", "doctor": "lifecycle", "update": "lifecycle",
    "open": "lifecycle",
    "ensure": "instances_cmd",
    "instances": "instances_cmd", "instance": "instances_cmd", "focus": "instances_cmd",
    "setup": "config_setup", "apply": "config_setup", "onboard": "config_setup",
    "global": "config_setup", "connect": "config_setup",
    "snapshot": "data", "restore": "data", "snapshots": "data", "reset": "data",
    "clean": "data", "wp": "wp", "seed": "wp", "visit": "wp",
    "domains": "domains", "secure": "net", "pxdiff": "net",
    "native": "native",
    "vrdiff": "net", "specextract": "net", "specdiff": "net", "specgate": "net",
    "xdebug": "debug", "dump": "debug", "qm": "debug", "introspect": "debug",
    "test": "debug", "selftest": "debug",
    "abilities": "abilities", "job": "jobs", "jobs": "jobs", "async-job": "jobs",
    "job-start": "jobs_runtime", "job-status": "jobs_runtime", "job-output": "jobs_runtime", "job-list": "jobs_runtime", "job-cancel": "jobs_runtime", "job-retry": "jobs_runtime", "job-cleanup": "jobs_runtime", "job-metrics": "jobs_runtime", "job-artifacts": "jobs_runtime", "job-artifact-get": "jobs_runtime", "job-reconcile": "jobs_runtime", "job-retention": "jobs_runtime", "job-matrix": "jobs_runtime",
    "workspace": "workspaces",
    "skill": "skill", "mcp": "integ", "claude": "integ", "mcp-install": "integ",
    "exec": "runtime", "guide": "runtime",
    "dashboard": "ui_dash", "ui": "ui_dash", "web": "ui_dash", "cache": "cache",
    "resources": "resources",
    "feedback": "feedback",
    "license": "license", "migrate": "migrate", "home": "migrate", "uninstall": "uninstall",
    "e2e": "e2e", "ci": "ci", "plugin-check": "plugin_check", "zip": "zip",
    "remote": "remote",
    "deploy": "deploy", "host": "hosting", "preview": "preview",
    "hermes": "hermes", "recovery": "recovery",
}


def load_builtin_commands() -> tuple[str, ...]:
    for module_name in BUILTIN_COMMAND_MODULES:
        importlib.import_module(module_name)
    return BUILTIN_COMMAND_MODULES


def validate_builtin_command_coverage() -> tuple[str, ...]:
    """Return unbridged registered command names, if a manifest was missed."""
    from sandbox.registry import COMMANDS, COMMAND_SPECS
    feature_owned = {
        spec.name for spec in COMMAND_SPECS.specs() if spec.configure is not None
    }
    return tuple(sorted(set(COMMANDS) - set(LEGACY_BRIDGE_COMMANDS) - feature_owned))

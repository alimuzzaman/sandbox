"""Sandbox's own RexEnv instance as the owned-native WordPress runtime.

See docs/research/rexenv-runtime.md. ``client`` talks to the root helper,
``binding`` keeps the instance-to-site link, ``execution`` runs wp-cli, PHP,
composer and PHPUnit inside the instance, and ``adapter.RexEnvBackend`` is the
lifecycle backend that ``registry.register_rexenv_backend`` makes resolvable
for ``owned_native``. The manifest keeps it ``implemented_unproven`` until the
live suite passes.
"""

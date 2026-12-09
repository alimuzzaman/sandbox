"""Sandbox's own RexEnv instance as the owned-native WordPress runtime.

See docs/research/rexenv-runtime.md. ``client`` talks to the root helper,
``binding`` keeps the instance-to-site link, ``execution`` runs wp-cli, PHP,
composer and PHPUnit inside the instance, and ``adapter.RexEnvBackend`` is the
lifecycle backend that ``registry.register_rexenv_backend`` makes resolvable
for ``owned_native``. The manifest marks it ``adoptable`` on the evidence of
the live suite (tests/live_rexenv_acceptance.py, job d333f849, 2026-12-09).
"""

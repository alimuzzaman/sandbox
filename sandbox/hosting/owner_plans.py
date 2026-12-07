"""Registered recipe metadata before actor/preflight, then receipt-bound target.

Neither metadata selection nor preparation evidence is a grant. Only the actual
committed credential receipt authorizes the prepared writer/claim composition.
No reader claims a lifetime, port, capacity, container or deployment directory.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import re

from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.models import validate_request_id, validate_stack_name
from sandbox.hosting.endpoints.authority import CanonicalTarget
from sandbox.hosting.endpoints.local import require_current as require_owner
from sandbox.hosting.endpoints.models import OwnerLocal
try:
    from sandbox.hosting.shared_credentials.resolver import RegisteredCredentialRecipe, RegisteredCredentialResolver
except ModuleNotFoundError as exc:
    if exc.name is None or not exc.name.startswith('sandbox.hosting.shared_credentials'):
        raise

    # Integration seam: until the shared-credential package is present, no
    # resolver or recipe can exist, so every plan read refuses (fail closed).
    class RegisteredCredentialRecipe:
        def __new__(cls, *args, **kwargs):
            raise TypeError('shared credential recipes are not installed in this revision')

    class RegisteredCredentialResolver:
        def __new__(cls, *args, **kwargs):
            raise TypeError('shared credential resolver is not installed in this revision')

_KEY = object()


def _refuse(code='host_recipe_registration_unavailable'):
    raise BaselineError(code, 'registered original owner recipe is unavailable')


@dataclass(frozen=True)
class OwnerRecipeSelection:
    project_ref: str
    profile_ref: str
    environment: str
    source_commit: str
    name: str
    registration_revision: str

    def __post_init__(self):
        validate_stack_name(self.name)
        if type(self.registration_revision) is not str or re.fullmatch(r'[0-9a-f]{64}', self.registration_revision) is None:
            _refuse()
        for value in (self.project_ref, self.profile_ref, self.environment):
            if type(value) is not str or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value) is None:
                _refuse()
        if type(self.source_commit) is not str or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', self.source_commit) is None:
            _refuse()

    def as_mapping(self):
        return {name: getattr(self, name) for name in self.__dataclass_fields__ if name != 'registration_revision'}


@dataclass(frozen=True)
class OwnerPreparationRequest:
    """Original metadata invocation scope. It cannot enter a writer factory."""
    name: str
    project: str
    environment: str
    request_id: str

    def __post_init__(self):
        validate_stack_name(self.name)
        validate_request_id(self.request_id)
        for value in (self.project, self.environment):
            if type(value) is not str or re.fullmatch(r'[a-z0-9][a-z0-9-]*', value) is None:
                _refuse()


def _snapshot(recipe):
    if (type(recipe) is not RegisteredCredentialRecipe or type(recipe.owner) is not OwnerLocal
            or type(recipe.canonical) is not CanonicalTarget
            or recipe.canonical != CanonicalTarget.for_owner(recipe.owner, recipe.project, recipe.environment)):
        _refuse()
    require_owner(recipe.owner)
    if (type(recipe.manifest_bytes) is not bytes or not 0 < len(recipe.manifest_bytes) <= 1 << 20
            or hashlib.sha256(recipe.manifest_bytes).hexdigest() != recipe.manifest_digest):
        _refuse('host_recipe_manifest_changed')
    values = {name: str(getattr(recipe, name)) for name in
              ('name', 'project_identity', 'project', 'environment', 'source_commit',
               'source_root', 'checkout_root', 'manifest_path', 'manifest_digest',
               'source_tree', 'artifact_digest', 'artifact_path', 'registration_digest')}
    values['canonical_key'] = recipe.canonical.key
    values['manifest_bytes_digest'] = hashlib.sha256(recipe.manifest_bytes).hexdigest()
    values['template_path'] = str(recipe.template_path) if recipe.template_path is not None else None
    values['template_digest'] = recipe.template_digest
    values['rendered_ports'] = recipe.rendered_ports
    values['native_ports'] = sorted((str(repository.state_path.resolve()), str(repository.lock_dir.resolve()), key)
                                   for repository, key in recipe.native_ports)
    return json.dumps(values, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


@dataclass(frozen=True, repr=False)
class PlannedOwnerTarget:
    selection: OwnerRecipeSelection
    _resolver: RegisteredCredentialResolver = field(repr=False, compare=False)
    _recipe: RegisteredCredentialRecipe = field(repr=False, compare=False)
    _snapshot: bytes = field(repr=False)
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    @property
    def owner(self):
        return self._recipe.owner

    @property
    def canonical(self):
        return self._recipe.canonical

    @property
    def name(self):
        return self.selection.name

    @property
    def project(self):
        return self._recipe.project

    @property
    def environment(self):
        return self._recipe.environment

    @property
    def source_revision(self):
        return self._recipe.source_commit

    @property
    def source_root(self):
        return self._recipe.source_root

    @property
    def checkout_root(self):
        return self._recipe.checkout_root

    def require_current(self):
        if self._key is not _KEY or type(self._resolver) is not RegisteredCredentialResolver:
            _refuse()
        current = self._resolver.read_invocation_recipe(**self.selection.as_mapping())
        if (current.registration_digest != self.selection.registration_revision
                or _snapshot(current) != self._snapshot):
            _refuse('host_recipe_registration_changed')
        return current

    def __reduce__(self):
        raise TypeError('registered owner recipe is supervisor-local metadata')


def read_planned_owner_target(resolver, *, selection: OwnerRecipeSelection) -> PlannedOwnerTarget:
    if type(resolver) is not RegisteredCredentialResolver or type(selection) is not OwnerRecipeSelection:
        _refuse()
    recipe = resolver.read_invocation_recipe(**selection.as_mapping())
    snapshot = _snapshot(recipe)
    if recipe.registration_digest != selection.registration_revision:
        _refuse('host_recipe_registration_changed')
    if (recipe.name, recipe.environment, recipe.source_commit) != (
            selection.name, selection.environment, selection.source_commit):
        _refuse()
    return PlannedOwnerTarget(selection, resolver, recipe, snapshot, _KEY)


@dataclass(frozen=True, repr=False)
class PreparedOwnerTarget:
    plan: PlannedOwnerTarget
    copy_id: str
    incarnation: str
    _receipt: object = field(repr=False, compare=False)
    _intent: object = field(repr=False, compare=False)
    _operation_id: str
    _intent_digest: str
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    def require_current(self):
        from sandbox.hosting.shared_credentials.admission import require_committed, require_target_preparation
        if self._key is not _KEY:
            _refuse()
        recipe = self.plan.require_current()
        row = require_committed(self._receipt, intent_digest=self._intent_digest)
        if (row.operation_id != self._operation_id or row.canonical_intent != self._intent.canonical_json()
                or recipe.registration_digest != self.plan._recipe.registration_digest):
            _refuse('host_target_preparation_changed')
        require_target_preparation(self._receipt, name=recipe.name, project=recipe.project,
            environment=recipe.environment, copy_id=self.copy_id, incarnation=self.incarnation,
            source_commit=recipe.source_commit)
        return recipe

    def __getattr__(self, name):
        if name in {'owner', 'canonical', 'name', 'project', 'environment', 'source_revision',
                    'source_root', 'checkout_root'}:
            return getattr(self.plan, name)
        raise AttributeError(name)

    @property
    def canonical_key(self):
        return self.plan.canonical.key

    @property
    def source_commit(self):
        return self.plan.source_revision

    @property
    def manifest_path(self):
        return self.plan._recipe.manifest_path

    @property
    def owner_native_mutation(self):
        return self.plan._recipe.owner_native_mutation

    def __reduce__(self):
        raise TypeError('prepared owner target cannot cross a process boundary')


def read_prepared_owner_target(receipt, *, intent, plan: PlannedOwnerTarget) -> PreparedOwnerTarget:
    from sandbox.hosting.shared_credentials.admission import require_committed, require_target_preparation
    from sandbox.hosting.shared_credentials.models import CredentialIntent
    if type(plan) is not PlannedOwnerTarget or type(intent) is not CredentialIntent:
        _refuse()
    recipe = plan.require_current()
    row = require_committed(receipt, intent_digest=intent.intent_digest())
    if (intent.action != 'stack_up' or row.canonical_intent != intent.canonical_json()
            or intent.registration_revision != recipe.registration_digest
            or (intent.project_ref, intent.profile_ref, intent.environment, intent.source_commit,
                intent.target_ref.target_id, intent.manifest_digest, intent.artifact_digest) !=
               (plan.selection.project_ref, plan.selection.profile_ref, recipe.environment,
                recipe.source_commit, recipe.name, recipe.manifest_digest, recipe.artifact_digest)):
        _refuse('host_target_preparation_changed')
    evidence = require_target_preparation(receipt, name=recipe.name, project=recipe.project,
        environment=recipe.environment, copy_id=intent.target_ref.copy_id,
        incarnation=intent.target_ref.incarnation, source_commit=recipe.source_commit)
    target = PreparedOwnerTarget(plan, evidence.copy_id, evidence.incarnation, receipt, intent,
                                row.operation_id, intent.intent_digest(), _KEY)
    target.require_current()
    return target

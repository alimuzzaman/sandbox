"""Authenticate the installed original-job peer without inventing a tailnet actor.

This bridge consumes the concrete sealed supervisor admission. UID fields, job
JSON, environment/context frames and arbitrary sockets cannot call the issuer.
An owner receipt is truthful service identity, distinct from a human gate actor.
It is usable only while the exact original kernel peer/job remain current.
"""
from __future__ import annotations

from .authentication import (
    AuthenticatedControlReceipt, AuthenticationError, _ControlReceiptIssuer,
    require_authenticated,
)
from .models import InstallationBinding

def authenticate_owner_operation(admission) -> AuthenticatedControlReceipt:
    """Source-v1 supervisor port. Never expose it as a wire proof parser.

    A genuine initiating ControlGate receipt is preserved if the supervisor has
    retained one in process. Otherwise owner-peer provenance uses the actual
    installation and UID, and cannot resume an operation under a tailnet actor.
    """
    failed = False
    receipt = None
    try:
        from .ports import load_installation_binding_port, load_owner_peer_admission_port
        peer_port = load_owner_peer_admission_port()
        installation_port = load_installation_binding_port()
        if type(admission) is not peer_port.OriginalPeerAdmission:
            raise AuthenticationError("owner_peer_admission_invalid")
        admission.require_current()
        peer = admission.peer
        if type(peer) is not peer_port.AuthenticatedOwnerPeer:
            raise AuthenticationError("owner_peer_admission_invalid")
        owner = peer.owner
        binding = InstallationBinding.parse(admission.installation_binding)
        if binding.machine_identity != owner.machine_identity:
            raise AuthenticationError("owner_peer_installation_changed")
        # The genuine installation owner validates its broad owner/sudo policy.
        # Do not turn its revision label into a second operator allowlist.
        installation_port.validate_current(binding.as_dict(), home=owner.home)
        initiating = admission.initiating_control_receipt
        if initiating is not None:
            require_authenticated(initiating)
            return initiating
        principal = "owner:" + binding.installation_id + ":" + str(owner.uid)

        def current(candidate):
            # Concrete supervisor and installation checks, not caller-selected
            # callbacks or cached JSON evidence. Neither step creates state.
            admission.require_current()
            if (admission.peer is not peer or peer.owner != owner
                    or InstallationBinding.parse(admission.installation_binding) != binding
                    or candidate.via != "owner-peer" or candidate.service_principal != principal
                    or candidate.policy_epoch != binding.policy_digest):
                return False
            installation_port.validate_current(binding.as_dict(), home=owner.home)
            return True

        issuer = _ControlReceiptIssuer(current)
        receipt = issuer._issue(via="owner-peer", policy_epoch=binding.policy_digest,
                                service_principal=principal)
        require_authenticated(receipt)
    except Exception:
        failed = True
    if failed:
        raise AuthenticationError("owner_peer_admission_unavailable") from None
    return receipt


__all__ = ["authenticate_owner_operation"]

from __future__ import annotations

from app.db.models import CodexSessionRoutingClass


def account_satisfies_established_routing_class(
    routing_class: CodexSessionRoutingClass | str,
    *,
    account_kyc_enabled: bool,
) -> bool:
    """Return whether an account may serve an established session policy."""

    normalized = CodexSessionRoutingClass(routing_class)
    if normalized == CodexSessionRoutingClass.UNESTABLISHED:
        raise ValueError("An unestablished Codex session has no reusable account policy.")
    if normalized == CodexSessionRoutingClass.KYC:
        return account_kyc_enabled
    return True

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace

from app.core.exceptions import ProxyInvalidRequest
from app.core.plan_types import (
    PAID_TARGETABLE_PLAN_TYPES,
    account_supports_service_tier,
    canonicalize_account_plan_type,
    canonicalize_service_tier,
    is_free_account_plan,
)
from app.db.models import ACCOUNT_PROVIDER_API_KEY, Account
from app.modules.api_keys.service import ApiKeyData
from app.modules.proxy._service.upstream_account import (
    _api_key_allows_account,
    bind_request_account_scope,
    current_request_scoped_account_ids,
)

__all__ = [
    "HEADER_TARGET_ACCOUNT",
    "HEADER_TARGET_PLAN",
    "RequestRoutingResolution",
    "apply_scope_to_api_key",
    "bind_request_account_scope",
    "current_request_scoped_account_ids",
    "resolve_request_routing",
    "selector_alias_for_account",
]

HEADER_TARGET_ACCOUNT = "x-codex-lb-account"
HEADER_TARGET_PLAN = "x-codex-lb-plan"


@dataclass(frozen=True, slots=True)
class RequestRoutingResolution:
    api_key: ApiKeyData | None
    scoped_account_ids: frozenset[str] | None


def apply_scope_to_api_key(
    api_key: ApiKeyData | None,
    scoped_account_ids: frozenset[str] | None,
) -> ApiKeyData | None:
    if api_key is None or scoped_account_ids is None:
        return api_key
    narrowed = sorted(scoped_account_ids)
    return replace(
        api_key,
        account_assignment_scope_enabled=True,
        assigned_account_ids=narrowed,
    )


def _header_tokens(headers: Mapping[str, str], header_name: str) -> list[str]:
    target = header_name.lower()
    tokens: list[str] = []
    for raw_name, raw_value in headers.items():
        if raw_name.lower() != target:
            continue
        for part in raw_value.split(","):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)
    return tokens


def _email_local_part(email: str) -> str:
    cleaned = email.strip().lower()
    if "@" not in cleaned:
        return cleaned
    return cleaned.partition("@")[0]


def _matches_account_token(account: Account, token_lower: str) -> bool:
    if account.id.strip().lower() == token_lower:
        return True
    email_lower = (account.email or "").strip().lower()
    if not email_lower:
        return False
    if email_lower == token_lower:
        return True
    return _email_local_part(email_lower) == token_lower


def selector_alias_for_account(account: Account, *, non_free_accounts: Collection[Account]) -> str:
    email = (account.email or "").strip()
    if not email:
        return account.id
    local = _email_local_part(email)
    if not local:
        return email
    collisions = sum(1 for candidate in non_free_accounts if _email_local_part(candidate.email or "") == local)
    return local if collisions == 1 else email.lower()


def _validate_target_plan_tokens(plan_tokens: Sequence[str]) -> tuple[bool, frozenset[str]]:
    paid_wildcard = False
    canonical_plans: set[str] = set()
    for raw_token in plan_tokens:
        lowered = raw_token.strip().lower()
        if is_free_account_plan(lowered):
            raise ProxyInvalidRequest(
                "Free accounts cannot be targeted or selected via X-Codex-Lb-Plan",
                code="free_account_forbidden",
            )
        if lowered == "paid":
            paid_wildcard = True
            continue
        if lowered not in PAID_TARGETABLE_PLAN_TYPES:
            valid = ", ".join(["paid", *sorted(PAID_TARGETABLE_PLAN_TYPES)])
            raise ProxyInvalidRequest(
                f"Unsupported target plan '{raw_token}'. Expected one of: {valid}",
                code="invalid_target_plan",
            )
        canonical_plans.add(lowered)
    return paid_wildcard, frozenset(canonical_plans)


def resolve_request_routing(
    headers: Mapping[str, str],
    *,
    accounts: Sequence[Account],
    api_key: ApiKeyData | None,
    service_tier: str | None = None,
) -> RequestRoutingResolution:
    account_tokens = _header_tokens(headers, HEADER_TARGET_ACCOUNT)
    plan_tokens = _header_tokens(headers, HEADER_TARGET_PLAN)
    canonical_tier = canonicalize_service_tier(service_tier)

    has_explicit_headers = bool(account_tokens or plan_tokens)
    needs_tier_narrowing = canonical_tier in {"ultrafast", "priority"}
    if not has_explicit_headers and not needs_tier_narrowing:
        return RequestRoutingResolution(api_key=api_key, scoped_account_ids=None)

    authorized_accounts = [account for account in accounts if _api_key_allows_account(api_key, account)]

    if not has_explicit_headers:
        tier_candidates = [
            account
            for account in authorized_accounts
            if account_supports_service_tier(
                account.plan_type,
                canonical_tier,
                provider_kind=account.provider_kind,
            )
        ]
        if (
            not tier_candidates
            and authorized_accounts
            and api_key is not None
            and api_key.account_assignment_scope_enabled
        ):
            observed_plans = sorted(
                {canonicalize_account_plan_type(a.plan_type) or a.plan_type for a in authorized_accounts}
            )
            plans_label = ", ".join(observed_plans) if observed_plans else "none"
            raise ProxyInvalidRequest(
                f"Service tier '{canonical_tier}' is not supported by the assigned account plan(s): {plans_label}",
                code="service_tier_not_supported_for_plan",
            )
        return RequestRoutingResolution(api_key=api_key, scoped_account_ids=None)

    paid_wildcard, target_plans = _validate_target_plan_tokens(plan_tokens)

    non_free_authorized = [
        account
        for account in authorized_accounts
        if account.provider_kind == ACCOUNT_PROVIDER_API_KEY or not is_free_account_plan(account.plan_type)
    ]

    candidates = list(non_free_authorized)

    if account_tokens:
        matched_by_selector: dict[str, Account] = {}
        for raw_token in account_tokens:
            token_lower = raw_token.strip().lower()
            exact_id_or_email = [
                account
                for account in non_free_authorized
                if account.id.strip().lower() == token_lower or (account.email or "").strip().lower() == token_lower
            ]
            if exact_id_or_email:
                token_matches = exact_id_or_email
            else:
                local_matches = [
                    account for account in non_free_authorized if _email_local_part(account.email or "") == token_lower
                ]
                if len(local_matches) > 1:
                    emails = ", ".join(sorted(a.email for a in local_matches))
                    raise ProxyInvalidRequest(
                        f"Ambiguous target account selector '{raw_token}' matches multiple accounts ({emails}); "
                        "specify full email or account ID",
                        code="ambiguous_target_account",
                    )
                token_matches = local_matches

            if not token_matches:
                free_matches = [
                    account
                    for account in accounts
                    if is_free_account_plan(account.plan_type) and _matches_account_token(account, token_lower)
                ]
                if free_matches:
                    raise ProxyInvalidRequest(
                        f"Target account '{raw_token}' is a free account; free accounts cannot be targeted",
                        code="free_account_forbidden",
                    )
                raise ProxyInvalidRequest(
                    f"No authorized paid account matched selector '{raw_token}'",
                    code="target_account_not_found",
                )
            for matched in token_matches:
                matched_by_selector[matched.id] = matched
        candidates = list(matched_by_selector.values())

    if target_plans and not paid_wildcard:
        candidates = [
            account
            for account in candidates
            if (canonicalize_account_plan_type(account.plan_type) or "") in target_plans
        ]

    if not candidates:
        raise ProxyInvalidRequest(
            "No authorized non-free accounts matched the requested account/plan selector",
            code="target_account_not_found",
        )

    tier_compatible = [
        account
        for account in candidates
        if account_supports_service_tier(
            account.plan_type,
            canonical_tier,
            provider_kind=account.provider_kind,
        )
    ]
    if not tier_compatible:
        observed_plans = sorted({canonicalize_account_plan_type(a.plan_type) or a.plan_type for a in candidates})
        plans_label = ", ".join(observed_plans) if observed_plans else "unknown"
        if canonical_tier == "ultrafast":
            raise ProxyInvalidRequest(
                f"Service tier 'ultrafast' is only supported on 'promax' accounts (matched plan(s): {plans_label})",
                code="service_tier_not_supported_for_plan",
            )
        raise ProxyInvalidRequest(
            f"Service tier '{canonical_tier}' is not supported on matched account plan(s): {plans_label}",
            code="service_tier_not_supported_for_plan",
        )

    scoped_ids = frozenset(account.id for account in tier_compatible)
    return RequestRoutingResolution(
        api_key=apply_scope_to_api_key(api_key, scoped_ids),
        scoped_account_ids=scoped_ids,
    )

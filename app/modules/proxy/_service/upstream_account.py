from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy.orm import object_session

from app.core.account_groups import account_group_names
from app.db.models import (
    ACCOUNT_PROVIDER_API_KEY,
    ACCOUNT_PROVIDER_OPENAI_OAUTH,
    Account,
    AccountGroupMembership,
)
from app.modules.api_keys.service import ApiKeyData
from app.modules.proxy.helpers import _header_account_id

_REQUEST_SCOPED_ACCOUNT_IDS: ContextVar[frozenset[str] | None] = ContextVar(
    "codex_lb_request_scoped_account_ids",
    default=None,
)


def current_request_scoped_account_ids() -> frozenset[str] | None:
    return _REQUEST_SCOPED_ACCOUNT_IDS.get()


@contextmanager
def bind_request_account_scope(scoped_account_ids: frozenset[str] | None) -> Iterator[None]:
    if scoped_account_ids is None:
        yield
        return
    token = _REQUEST_SCOPED_ACCOUNT_IDS.set(scoped_account_ids)
    try:
        yield
    finally:
        _REQUEST_SCOPED_ACCOUNT_IDS.reset(token)


def effective_scoped_account_ids(api_key: ApiKeyData | None) -> set[str] | None:
    key_ids = (
        set(api_key.assigned_account_ids) if api_key is not None and api_key.account_assignment_scope_enabled else None
    )
    request_ids = current_request_scoped_account_ids()
    if request_ids is None:
        return key_ids
    if key_ids is None:
        return set(request_ids)
    return key_ids & set(request_ids)


def _account_upstream_base_url(account: Account) -> str | None:
    if account.provider_kind != ACCOUNT_PROVIDER_API_KEY:
        return None
    return account.upstream_base_url


def _clone_account_snapshot(account: Account) -> Account:
    """Freeze loaded account state before its repository session is closed."""

    data = {column.name: getattr(account, column.name) for column in Account.__table__.columns}
    clone = Account(**data)
    clone.group_memberships = [
        AccountGroupMembership(account_id=membership.account_id, group_name=membership.group_name)
        for membership in account.__dict__.get("group_memberships", [])
    ]
    return clone


def _freeze_account_snapshot(account: Account) -> Account:
    """Clone only ORM-bound accounts that would expire when their session exits."""

    if object_session(account) is None:
        return account
    return _clone_account_snapshot(account)


def _account_upstream_wire_api(account: Account) -> str:
    if account.provider_kind != ACCOUNT_PROVIDER_API_KEY:
        return "codex"
    return account.upstream_wire_api or "codex"


def _upstream_account_header_value(account: Account) -> str | None:
    if account.provider_kind == ACCOUNT_PROVIDER_API_KEY:
        return None
    return _header_account_id(account.chatgpt_account_id)


def _account_codex_installation_id(account: Account) -> str | None:
    if getattr(account, "provider_kind", ACCOUNT_PROVIDER_OPENAI_OAUTH) == ACCOUNT_PROVIDER_API_KEY:
        return None
    raw = getattr(account, "codex_installation_id", None)
    if isinstance(raw, str):
        normalized = raw.strip()
        if normalized:
            return normalized
    return None


def _websocket_disabled_for_account(account: Account) -> bool:
    return account.provider_kind == ACCOUNT_PROVIDER_API_KEY and _account_upstream_wire_api(account) == "codex"


def _account_supports_required_upstream_wire_api(
    account: Account,
    required_wire_api: str | None,
) -> bool:
    if required_wire_api is None:
        return True
    if required_wire_api == "responses":
        return account.provider_kind == ACCOUNT_PROVIDER_API_KEY and _account_upstream_wire_api(account) in {
            "responses",
            "v1",
        }
    if required_wire_api == "codex":
        return account.provider_kind == ACCOUNT_PROVIDER_OPENAI_OAUTH or (
            account.provider_kind == ACCOUNT_PROVIDER_API_KEY and _account_upstream_wire_api(account) == "codex"
        )
    return (
        account.provider_kind == ACCOUNT_PROVIDER_API_KEY and _account_upstream_wire_api(account) == required_wire_api
    )


def _api_key_allows_account(api_key: ApiKeyData | None, account: Account) -> bool:
    scoped_ids = effective_scoped_account_ids(api_key)
    if scoped_ids is not None and account.id not in scoped_ids:
        return False
    if api_key is None:
        return True
    if not api_key.allowed_groups:
        return True
    return bool(account_group_names(account) & set(api_key.allowed_groups))


def _supported_models_for_account(account: Account, *, logger: logging.Logger) -> set[str] | None:
    raw = account.supported_models_json
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Invalid supported_models_json for account_id=%s", account.id)
        return None
    if not isinstance(payload, list):
        return None
    supported = {item.strip() for item in payload if isinstance(item, str) and item.strip()}
    return supported or set()

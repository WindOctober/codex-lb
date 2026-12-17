from __future__ import annotations

import contextvars
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TypedDict

import aiohttp
from pydantic import ValidationError

from app.core.auth import OpenAIAuthClaims, extract_id_token_claims
from app.core.auth.models import OAuthTokenPayload, oauth_error_code, oauth_error_message
from app.core.balancer import PERMANENT_FAILURE_CODES
from app.core.clients.http import get_http_client, read_json_object_or_error
from app.core.config.settings import get_settings
from app.core.egress import select_upstream_egress
from app.core.utils.request_id import get_request_id
from app.core.utils.time import to_utc_naive, utcnow

TOKEN_REFRESH_INTERVAL_DAYS = 8

logger = logging.getLogger(__name__)
_TOKEN_REFRESH_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "token_refresh_timeout_override",
    default=None,
)


@dataclass(frozen=True)
class TokenRefreshResult:
    access_token: str
    refresh_token: str
    id_token: str
    account_id: str | None
    plan_type: str | None
    email: str | None


class RefreshError(Exception):
    def __init__(self, code: str, message: str, is_permanent: bool) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.is_permanent = is_permanent


def should_refresh(last_refresh: datetime, now: datetime | None = None) -> bool:
    current = to_utc_naive(now) if now is not None else utcnow()
    last = to_utc_naive(last_refresh)
    interval_days = get_settings().token_refresh_interval_days or TOKEN_REFRESH_INTERVAL_DAYS
    return current - last > timedelta(days=interval_days)


def classify_refresh_error(code: str | None) -> bool:
    if not code:
        return False
    return code in PERMANENT_FAILURE_CODES


class _EgressProxyOptions(TypedDict, total=False):
    proxy: str


def _egress_proxy_kwargs(proxy_url: str | None) -> _EgressProxyOptions:
    if proxy_url is None:
        return {}
    return {"proxy": proxy_url}


async def refresh_access_token(
    refresh_token: str,
    *,
    account_id: str | None = None,
    session: aiohttp.ClientSession | None = None,
) -> TokenRefreshResult:
    settings = get_settings()
    url = f"{settings.auth_base_url.rstrip('/')}/oauth/token"
    payload = {
        "grant_type": "refresh_token",
        "client_id": settings.oauth_client_id,
        "refresh_token": refresh_token,
        "scope": settings.oauth_scope,
    }
    timeout = aiohttp.ClientTimeout(total=_effective_token_refresh_timeout(settings.token_refresh_timeout_seconds))

    client_session = session or get_http_client().session
    egress = select_upstream_egress(account_id) if session is None else None
    headers: dict[str, str] = {}
    request_id = get_request_id()
    if request_id:
        headers["x-request-id"] = request_id
    async with client_session.post(
        url,
        json=payload,
        headers=headers,
        timeout=timeout,
        **_egress_proxy_kwargs(egress.proxy_url if egress is not None else None),
    ) as resp:
        data = await read_json_object_or_error(resp)
        try:
            payload_data = OAuthTokenPayload.model_validate(data)
        except ValidationError as exc:
            logger.warning(
                "Token refresh response invalid request_id=%s",
                get_request_id(),
            )
            raise RefreshError("invalid_response", "Refresh response invalid", False) from exc
        if resp.status >= 400:
            logger.warning(
                "Token refresh failed request_id=%s status=%s",
                get_request_id(),
                resp.status,
            )
            raise _refresh_error_from_payload(payload_data, resp.status)

    if not payload_data.access_token or not payload_data.refresh_token or not payload_data.id_token:
        raise RefreshError("invalid_response", "Refresh response missing tokens", False)

    claims = extract_id_token_claims(payload_data.id_token)
    auth_claims = claims.auth or OpenAIAuthClaims()
    account_id = auth_claims.chatgpt_account_id or claims.chatgpt_account_id
    plan_type = auth_claims.chatgpt_plan_type or claims.chatgpt_plan_type
    email = claims.email

    return TokenRefreshResult(
        access_token=payload_data.access_token,
        refresh_token=payload_data.refresh_token,
        id_token=payload_data.id_token,
        account_id=account_id,
        plan_type=plan_type,
        email=email,
    )


def push_token_refresh_timeout_override(timeout_seconds: float | None) -> contextvars.Token[float | None]:
    return _TOKEN_REFRESH_TIMEOUT_OVERRIDE.set(timeout_seconds)


def pop_token_refresh_timeout_override(token: contextvars.Token[float | None]) -> None:
    _TOKEN_REFRESH_TIMEOUT_OVERRIDE.reset(token)


def _refresh_error_from_payload(payload: OAuthTokenPayload, status_code: int) -> RefreshError:
    code = oauth_error_code(payload) or f"http_{status_code}"
    message = oauth_error_message(payload) or f"Token refresh failed ({status_code})"
    return RefreshError(code, message, classify_refresh_error(code))


def _effective_token_refresh_timeout(configured_timeout_seconds: float) -> float:
    override = _TOKEN_REFRESH_TIMEOUT_OVERRIDE.get()
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))

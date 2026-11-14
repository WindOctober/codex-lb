from __future__ import annotations

from collections.abc import Mapping

from app.core.clients.proxy import _is_native_codex_request
from app.core.config.settings import Settings
from app.db.models import DashboardSettings


def _http_upstream_transport_override(
    headers: Mapping[str, str], dashboard_settings: DashboardSettings, base_settings: Settings
) -> str | None:
    """Preserve first-party HTTP fallback before sticky/model auto-selection."""
    configured = dashboard_settings.upstream_stream_transport
    if configured == "default":
        configured = base_settings.upstream_stream_transport
    if configured in {"http", "websocket"}:
        return configured
    if _is_native_codex_request(headers):
        return "http"
    return None

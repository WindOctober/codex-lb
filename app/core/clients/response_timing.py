from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from types import SimpleNamespace

import aiohttp
from aiohttp.abc import AbstractStreamWriter

from app.core.clients.response_diagnostics import trace_id
from app.core.utils.request_id import get_request_id

logger = logging.getLogger(__name__)


def elapsed(start: float | None, end: float | None) -> int | None:
    return None if start is None or end is None else round((end - start) * 1000)


@dataclass(slots=True)
class ResponseTiming:
    started: float
    route: str
    pinned_port: int | None = None
    queued: float | None = None
    acquired: float | None = None
    connecting: float | None = None
    connected: float | None = None
    reused: bool | None = None
    headers_sent: float | None = None
    body_submitted: float | None = None
    body_bytes: int = 0
    upload_finished: float | None = None
    headers_received: float | None = None
    logged: bool = False

    def pinned_connect_pending(self) -> bool:
        return (
            self.pinned_port is not None
            and self.connecting is not None
            and self.reused is False
            and self.connected is None
            and self.headers_sent is None
            and self.body_submitted is None
            and self.body_bytes == 0
            and self.upload_finished is None
            and self.headers_received is None
        )

    def report_connect_retry(self, now: float) -> None:
        logger.info(
            "responses_pinned_connect_retry request_id=%s pinned_port=%s reason=reset elapsed_ms=%s",
            trace_id(get_request_id()),
            self.pinned_port,
            elapsed(self.started, now),
        )

    def report(self, status: int | None, first_chunk: float | None, first_event: float | None) -> None:
        if self.logged:
            return
        self.logged = True
        logger.info(
            "responses_http_timing request_id=%s egress=%s status=%s reused=%s pool_wait_ms=%s "
            "connect_ms=%s body_bytes=%s body_submit_ms=%s upload_ms=%s headers_ms=%s first_chunk_ms=%s "
            "first_event_ms=%s observed_ms=%s pinned_port=%s",
            trace_id(get_request_id()),
            self.route,
            status,
            self.reused,
            elapsed(self.queued, self.acquired),
            elapsed(self.connecting, self.connected),
            self.body_bytes,
            elapsed(self.headers_sent, self.body_submitted),
            elapsed(self.headers_sent, self.upload_finished),
            elapsed(self.started, self.headers_received),
            elapsed(self.started, first_chunk),
            elapsed(self.started, first_event),
            elapsed(self.started, time.monotonic()),
            self.pinned_port,
        )


class TimedJSONBody(aiohttp.BytesPayload):
    """Measure the local write including flow control, without retaining the body in diagnostics."""

    def __init__(self, data: bytes, timing: ResponseTiming) -> None:
        super().__init__(data, content_type="application/json")
        self.timing = timing

    async def write_with_length(self, writer: AbstractStreamWriter, content_length: int | None) -> None:
        await super().write_with_length(writer, content_length)
        self.timing.upload_finished = time.monotonic()


def response_trace_config() -> aiohttp.TraceConfig:
    trace = aiohttp.TraceConfig()

    async def mark(_session: aiohttp.ClientSession, ctx: SimpleNamespace, event: object) -> None:
        timing = ctx.trace_request_ctx
        if not isinstance(timing, ResponseTiming):
            return
        now = time.monotonic()
        match event:
            case aiohttp.TraceConnectionQueuedStartParams():
                timing.queued = now
            case aiohttp.TraceConnectionQueuedEndParams():
                timing.acquired = now
            case aiohttp.TraceConnectionCreateStartParams():
                timing.connecting = now
                timing.reused = False
            case aiohttp.TraceConnectionCreateEndParams():
                timing.connected = now
            case aiohttp.TraceConnectionReuseconnParams():
                timing.reused = True
            case aiohttp.TraceRequestHeadersSentParams():
                timing.headers_sent = now
            case aiohttp.TraceRequestChunkSentParams():
                # aiohttp reports submission to its writer, not remote acknowledgement.
                timing.body_submitted = now
                timing.body_bytes += len(event.chunk)

    trace.on_connection_queued_start.append(mark)
    trace.on_connection_queued_end.append(mark)
    trace.on_connection_create_start.append(mark)
    trace.on_connection_create_end.append(mark)
    trace.on_connection_reuseconn.append(mark)
    trace.on_request_headers_sent.append(mark)
    trace.on_request_chunk_sent.append(mark)
    return trace

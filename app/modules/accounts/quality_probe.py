from __future__ import annotations

import asyncio
import importlib.util
import logging
import math
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from pathlib import Path
from typing import Literal, Protocol, TypedDict, cast
from uuid import uuid4

from pydantic import BaseModel, Field

from app.core.auth.refresh import RefreshError
from app.core.clients.proxy import ProxyResponseError, stream_responses
from app.core.crypto import TokenEncryptor
from app.core.openai.requests import ResponsesRequest
from app.core.types import JsonObject
from app.core.utils.sse import parse_sse_data_json
from app.core.utils.time import utcnow
from app.db.models import Account
from app.db.session import get_background_session
from app.modules.accounts.auth_manager import AuthManager
from app.modules.accounts.quality import FingerprintResult, QualityObservation, QualityState, fingerprint_needed
from app.modules.accounts.repository import AccountsRepository

CANDY_PROMPT = """不使用任何外部工具回答以下问题：
在一个黑色的袋子里放有三种口味的糖果，每种糖果有两种不同的形状（圆形和五角星形，不同的形状靠手感可以分辨）。现已知不同口味的糖和不同形状的数量统计如下表。参赛者需要在活动前决定摸出的糖果数目，那么，最少取出多少个糖果才能保证手中同时拥有不同形状的苹果味和桃子味的糖？（同时手中有圆形苹果味匹配五角星桃子味糖果，或者有圆形桃子味匹配五角星苹果味糖果都满足要求）

        苹果味  桃子味  西瓜味
圆形       7      9      8
五角星形   7      6      4

最后一行只写最终答案整数。
"""


def candy_answer(text: str) -> Literal[21, 29] | None:
    lines = text.strip().splitlines()
    if not lines:
        return None
    # Never classify an intermediate occurrence of 21 inside a 29 explanation.
    final = re.sub(r"[*`$\\{}]", "", lines[-1]).strip()
    if final == "21":
        return 21
    if final == "29":
        return 29
    return None


class _Challenge(TypedDict):
    prompt: str
    expected_count: int


class _FingerprintLibrary(Protocol):
    def decode_detector(self, data: bytes) -> JsonObject: ...
    def generate_challenges(self, templates: list[JsonObject]) -> list[_Challenge]: ...
    def parse_numbers(self, text: str) -> list[int]: ...
    def model_like(self, replies: list[list[int]]) -> bool: ...
    def analyze(self, replies: list[list[int]], detector: JsonObject) -> tuple[list[float], list[float] | None]: ...


class _ReferenceModel(BaseModel):
    id: str


class _Bundle(BaseModel):
    models: list[_ReferenceModel]


class _Templates(BaseModel):
    languages: list[JsonObject]


class FingerprintDetector:
    """Adapter to the trusted operator-provided offline detector; never its CLI/downloader."""

    def __init__(self, directory: Path) -> None:
        paths = [
            directory / "codex_fingerprint.py",
            *(
                directory / "data" / name
                for name in (
                    "bundle.json",
                    "shared_detector.bin",
                    "templates.json",
                )
            ),
        ]
        if not all(path.is_file() for path in paths):
            raise ValueError("Quality monitor requires the local fingerprint script and all three data files")
        spec = importlib.util.spec_from_file_location("_account_quality_fingerprint", paths[0])
        if spec is None or spec.loader is None:
            raise ValueError("Cannot load configured fingerprint detector")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.library = cast(_FingerprintLibrary, module)
        self.models = _Bundle.model_validate_json(paths[1].read_bytes()).models
        self.detector = self.library.decode_detector(paths[2].read_bytes())
        self.templates = _Templates.model_validate_json(paths[3].read_bytes()).languages
        if [model.id for model in self.models] != self.detector.get("model_ids"):
            raise ValueError("Fingerprint reference versions do not match")

    def classify(self, challenges: list[_Challenge], texts: list[str]) -> FingerprintResult:
        if len(challenges) != 3 or len(texts) != 3:
            return FingerprintResult()
        replies = []
        for challenge, text in zip(challenges, texts, strict=True):
            numbers = self.library.parse_numbers(text)
            if len(numbers) >= max(80, math.ceil(challenge["expected_count"] * 0.55)):
                replies.append(numbers[: challenge["expected_count"]])
        if len(replies) != 3 or not self.library.model_like(replies):
            return FingerprintResult(valid_samples=len(replies))
        ranking, probabilities = self.library.analyze(replies, self.detector)
        if not probabilities or not ranking or not all(math.isfinite(n) for n in [*ranking, *probabilities]):
            return FingerprintResult(valid_samples=3)
        winner = max(range(len(ranking)), key=lambda index: ranking[index])
        return FingerprintResult(model=self.models[winner].id, confidence=probabilities[winner], valid_samples=3)


class _TextPart(BaseModel):
    type: str = ""
    text: str = ""


class _OutputItem(BaseModel):
    type: str = ""
    content: list[_TextPart] = Field(default_factory=list)


class _ErrorDetail(BaseModel):
    code: str | None = None
    type: str | None = None


class _IncompleteDetails(BaseModel):
    reason: str | None = None


class _Response(BaseModel):
    status: str | None = None
    output: list[_OutputItem] = Field(default_factory=list)
    error: _ErrorDetail | None = None
    incomplete_details: _IncompleteDetails | None = None


class _ProbeEvent(BaseModel):
    type: str
    delta: str = ""
    response: _Response | None = None
    error: _ErrorDetail | None = None


logger = logging.getLogger(__name__)
_SAFE_DIAGNOSTIC_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{1,48}$")


class _ProbeStreamError(RuntimeError):
    def __init__(self, message: str, *, diagnostic: str) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic


def _safe_token(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip()
    return cleaned if _SAFE_DIAGNOSTIC_TOKEN.fullmatch(cleaned) else None


def _event_diagnostic(event: _ProbeEvent) -> str:
    event_name = _safe_token(event.type) or "stream_error"
    detail: str | None = None
    if event.response is not None:
        if event.response.incomplete_details is not None:
            detail = _safe_token(event.response.incomplete_details.reason)
        if detail is None and event.response.error is not None:
            detail = _safe_token(event.response.error.code) or _safe_token(event.response.error.type)
        if detail is None and event.type == "response.completed":
            detail = _safe_token(event.response.status)
    if detail is None and event.error is not None:
        detail = _safe_token(event.error.code) or _safe_token(event.error.type)
    return f"{event_name}: {detail}" if detail else event_name


def _format_probe_exception(exc: Exception, *, stage: str) -> str:
    if isinstance(exc, _ProbeStreamError):
        return f"Probe failed ({exc.diagnostic})"
    if isinstance(exc, ProxyResponseError):
        code: str | None = None
        err = exc.payload.get("error") if isinstance(exc.payload, dict) else None
        if isinstance(err, dict):
            raw_code = err.get("code") or err.get("type")
            if isinstance(raw_code, str):
                code = _safe_token(raw_code)
        suffix = f"HTTP {exc.status_code}: {code}" if code else f"HTTP {exc.status_code}"
        return f"Probe failed ({suffix})"
    if isinstance(exc, RefreshError):
        code = _safe_token(exc.code)
        return f"Probe failed (refresh: {code})" if code else "Probe failed (RefreshError)"
    if stage != "candy":
        return f"Probe failed ({stage} {type(exc).__name__})"
    return f"Probe failed ({type(exc).__name__})"


async def probe_text(account: Account, prompt: str, effort: str) -> str:
    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-6-astra",
            "stream": True,
            "store": False,
            "reasoning": {"effort": effort},
            "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
        }
    )
    async with asyncio.timeout(240):
        stream = stream_responses(
            payload,
            {"session_id": str(uuid4()), "originator": "codex_cli_rs"},
            TokenEncryptor().decrypt(account.access_token_encrypted),
            account.chatgpt_account_id,
            raise_for_status=True,
            upstream_stream_transport_override="http",
            codex_installation_id=account.codex_installation_id,
        )
        async with aclosing(cast(AsyncGenerator[str, None], stream)):
            return await _read_probe_stream(stream)


async def _read_probe_stream(stream: AsyncIterator[str]) -> str:
    text = ""
    async for block in stream:
        data = parse_sse_data_json(block)
        if data is None:
            continue
        event = _ProbeEvent.model_validate(data)
        if event.type in {"response.failed", "response.incomplete", "error"}:
            raise _ProbeStreamError(
                "Upstream probe did not complete",
                diagnostic=_event_diagnostic(event),
            )
        if event.type == "response.output_text.delta":
            text += event.delta
            if len(text) > 65536:
                raise _ProbeStreamError("Probe output exceeded limit", diagnostic="output_limit_exceeded")
        if event.type == "response.completed" and event.response is not None:
            if event.response.status not in {None, "completed"}:
                raise _ProbeStreamError(
                    "Upstream probe terminal status was not completed",
                    diagnostic=_event_diagnostic(event),
                )
            output = "\n".join(
                part.text
                for item in event.response.output
                if item.type == "message"
                for part in item.content
                if part.type == "output_text"
            )
            if len(output) > 65536:
                raise _ProbeStreamError("Probe output exceeded limit", diagnostic="output_limit_exceeded")
            return output or text
    raise _ProbeStreamError("Probe stream ended without a completed response", diagnostic="stream_eof")


class AccountQualityProbe:
    def __init__(self, detector: FingerprintDetector) -> None:
        self.detector = detector

    async def run(self, account: Account, state: QualityState) -> QualityObservation:
        result = QualityObservation(checked_at=utcnow())
        stage = "refresh"
        try:
            async with asyncio.timeout(540):
                async with get_background_session() as session:
                    account = await AuthManager(AccountsRepository(session)).ensure_fresh(
                        account,
                        deactivate_on_permanent_error=False,
                    )
                stage = "candy"
                result.candy_answer = candy_answer(await probe_text(account, CANDY_PROMPT, "high")) or "invalid"
                if fingerprint_needed(state, account.status, result.candy_answer):
                    stage = "fingerprint"
                    challenges = self.detector.library.generate_challenges(self.detector.templates)
                    async with asyncio.TaskGroup() as group:
                        calls = [
                            group.create_task(probe_text(account, challenge["prompt"], "low"))
                            for challenge in challenges
                        ]
                    result.fingerprint = await asyncio.to_thread(
                        self.detector.classify,
                        challenges,
                        [call.result() for call in calls],
                    )
                    if result.fingerprint.valid_samples != 3 or result.fingerprint.model is None:
                        result.error = "Fingerprint samples were incomplete or invalid"
        except Exception as exc:
            # Provider exceptions may contain credentials or arbitrary response bodies.
            result.error = _format_probe_exception(exc, stage=stage)
            logger.warning(
                "Account quality probe failed account_id=%s stage=%s error=%s",
                account.id,
                stage,
                result.error,
            )
        result.checked_at = utcnow()
        return result

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.crypto import TokenEncryptor
from app.db.models import Account, AccountStatus
from app.modules.accounts.quality import (
    FingerprintResult,
    QualityObservation,
    QualityState,
    fingerprint_needed,
    transition_quality,
)
from app.modules.accounts.quality_probe import AccountQualityProbe, candy_answer, probe_text

pytestmark = pytest.mark.unit
NOW = datetime(2026, 11, 14, 12)
ASTRA = FingerprintResult(model="gpt-6-astra", confidence=0.99, valid_samples=3)
LUNA = FingerprintResult(model="gpt-5.6-luna", confidence=0.99, valid_samples=3)


@pytest.mark.parametrize("model", ["gpt-6.1-sol", "gpt-6-luna", "unknown"])
def test_unapproved_fingerprint_models_do_not_authorize_switches(model):
    fingerprint = FingerprintResult(model=model, confidence=1.0, valid_samples=3)
    assert not fingerprint.confirms("astra")
    assert not fingerprint.confirms("luna")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("排除 29。\n21", 21),
        ("讨论 21，但最终\n29", 29),
        ("**21**", 21),
        ("21 或 29", None),
        ("", None),
        ("121", None),
        ("答案是其他值\n30", None),
    ],
)
def test_candy_only_accepts_final_unambiguous_answer(text, expected):
    assert candy_answer(text) == expected


@pytest.mark.parametrize(
    ("fingerprint", "status", "label"),
    [
        (LUNA, AccountStatus.PAUSED, "degraded"),
        (ASTRA, AccountStatus.ACTIVE, "degraded"),
        (None, AccountStatus.ACTIVE, "degraded"),
        (LUNA.model_copy(update={"valid_samples": 2}), AccountStatus.ACTIVE, "degraded"),
        (LUNA.model_copy(update={"confidence": 0.89}), AccountStatus.ACTIVE, "degraded"),
    ],
)
@pytest.mark.parametrize("answer", [29, "invalid"])
def test_only_auto_pause_requires_complete_confident_luna(fingerprint, status, label, answer):
    previous = QualityState(label="smart", last_candy_answer=21)
    assert fingerprint_needed(previous, AccountStatus.ACTIVE, answer)
    result = transition_quality(
        previous,
        AccountStatus.ACTIVE,
        QualityObservation(
            checked_at=NOW,
            candy_answer=answer,
            fingerprint=fingerprint,
        ),
    )
    assert result.status == status
    assert result.state.label == label
    assert result.state.last.candy_answer == answer
    assert result.next_check_at == NOW + timedelta(minutes=30 if status == AccountStatus.PAUSED else 60)


def test_full_recovery_has_three_additional_samples_and_final_fingerprint():
    state = QualityState(label="degraded", last_candy_answer=29)
    for index in range(4):
        assert fingerprint_needed(state, AccountStatus.PAUSED, 21) is (index == 3)
        result = transition_quality(
            state,
            AccountStatus.PAUSED,
            QualityObservation(
                checked_at=NOW + timedelta(minutes=10 * index),
                candy_answer=21,
                fingerprint=ASTRA if index == 3 else None,
            ),
        )
        # Simulate restart: only persisted JSON survives each check.
        state = QualityState.model_validate_json(result.state.model_dump_json())
        assert result.status == (AccountStatus.ACTIVE if index == 3 else AccountStatus.PAUSED)
        if index < 3:
            assert state.label == "smart"
            assert state.recovery_passes == index
    assert result.state.label == "smart"
    assert result.state.last.action == "activated"
    assert result.next_check_at == NOW + timedelta(minutes=90)


@pytest.mark.parametrize("failure", ["timeout", "29", "invalid", "low_confidence", "luna"])
def test_unsuccessful_recovery_does_not_activate(failure):
    state = QualityState(
        label="recovering",
        last_candy_answer=21,
        recovery_started_at=NOW,
        recovery_passes=2,
        last=QualityObservation(checked_at=NOW + timedelta(minutes=20), candy_answer=21),
    )
    observation = QualityObservation(checked_at=NOW + timedelta(minutes=30), candy_answer=21)
    if failure == "timeout":
        observation.error = "TimeoutError"
    elif failure == "29":
        observation.candy_answer = 29
        observation.fingerprint = LUNA
    elif failure == "invalid":
        observation.candy_answer = "invalid"
        assert not fingerprint_needed(state, AccountStatus.PAUSED, "invalid")
    else:
        observation.fingerprint = LUNA if failure == "luna" else ASTRA.model_copy(update={"confidence": 0.8})
    result = transition_quality(state, AccountStatus.PAUSED, observation)
    assert result.status == AccountStatus.PAUSED
    assert result.state.recovery_passes == 0
    assert result.state.recovery_started_at is None
    assert result.next_check_at == observation.checked_at + timedelta(minutes=30)
    assert result.state.label == ("degraded" if failure in {"29", "invalid"} else "smart")


@pytest.mark.parametrize("label", ["unknown", "smart", "degraded", "suspect", "recovering"])
def test_routine_results_never_fingerprint_and_active_21_does_not_start_recovery(label):
    state = QualityState(label=label, last_candy_answer=29)
    assert not fingerprint_needed(state, AccountStatus.ACTIVE, 21)
    assert not fingerprint_needed(state, AccountStatus.PAUSED, 29)
    result = transition_quality(state, AccountStatus.ACTIVE, QualityObservation(checked_at=NOW, candy_answer=21))
    assert result.state.label == "smart"
    assert result.state.recovery_started_at is None
    assert result.next_check_at == NOW + timedelta(hours=1)


@pytest.mark.parametrize("answer", [21, 29, "invalid"])
def test_fingerprint_error_preserves_candy_verdict_without_switching(answer):
    status = AccountStatus.PAUSED if answer == 21 else AccountStatus.ACTIVE
    state = QualityState(
        recovery_started_at=NOW - timedelta(minutes=30) if answer == 21 else None,
        recovery_passes=2 if answer == 21 else 0,
        last=QualityObservation(checked_at=NOW - timedelta(minutes=10), candy_answer=21),
    )
    result = transition_quality(
        state,
        status,
        QualityObservation(
            checked_at=NOW,
            candy_answer=answer,
            fingerprint=ASTRA if answer == 21 else LUNA,
            error="Fingerprint failed",
        ),
    )
    assert result.state.label == ("smart" if answer == 21 else "degraded")
    assert result.state.last_candy_answer == answer
    assert result.status == status
    assert result.state.last.action is None
    assert result.state.recovery_started_at is None


def test_late_check_is_one_sample_not_backfilled_successes():
    state = transition_quality(
        QualityState(), AccountStatus.PAUSED, QualityObservation(checked_at=NOW, candy_answer=21)
    ).state
    result = transition_quality(
        state, AccountStatus.PAUSED, QualityObservation(checked_at=NOW + timedelta(hours=8), candy_answer=21)
    )
    assert result.status == AccountStatus.PAUSED
    assert result.state.recovery_passes == 1
    with pytest.raises(ValueError, match="ten minutes"):
        transition_quality(
            result.state,
            AccountStatus.PAUSED,
            QualityObservation(checked_at=NOW + timedelta(hours=8, minutes=1), candy_answer=21),
        )


def test_network_error_does_not_invent_a_quality_verdict():
    result = transition_quality(
        QualityState(label="smart"), AccountStatus.ACTIVE, QualityObservation(checked_at=NOW, error="TimeoutError")
    )
    assert result.state.label == "smart"
    assert result.status == AccountStatus.ACTIVE
    assert result.state.last.error == "TimeoutError"
    assert result.next_check_at == NOW + timedelta(hours=1)

    paused_result = transition_quality(
        QualityState(label="degraded"), AccountStatus.PAUSED, QualityObservation(checked_at=NOW, error="TimeoutError")
    )
    assert paused_result.state.label == "degraded"
    assert paused_result.status == AccountStatus.PAUSED
    assert paused_result.next_check_at == NOW + timedelta(minutes=30)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["completed", "failed", "incomplete", "missing"])
async def test_direct_probe_requires_terminal_success_and_closes_stream(monkeypatch, terminal):
    closed = []
    captured = []

    async def stream(payload, headers, token, account_id, **kwargs):
        captured.append((payload, headers, token, account_id, kwargs))
        try:
            yield 'data: {"type":"response.output_text.delta","delta":"21"}\n\n'
            if terminal != "missing":
                yield "data: " + json.dumps({"type": f"response.{terminal}", "response": {"status": terminal}}) + "\n\n"
        finally:
            closed.append(True)

    monkeypatch.setattr("app.modules.accounts.quality_probe.stream_responses", stream)
    account = Account(
        id="paused-local",
        chatgpt_account_id="exact-upstream-account",
        status=AccountStatus.PAUSED,
        access_token_encrypted=TokenEncryptor().encrypt("test-only-secret"),
    )
    if terminal == "completed":
        assert await probe_text(account, "test", "high") == "21"
    else:
        with pytest.raises(RuntimeError):
            await probe_text(account, "test", "high")
    assert closed == [True]
    payload, headers, token, account_id, kwargs = captured[0]
    assert account_id == "exact-upstream-account"
    assert token == "test-only-secret"
    assert payload.model == "gpt-6-astra"
    assert kwargs["upstream_stream_transport_override"] == "http"
    assert account.status == AccountStatus.PAUSED
    assert "session_id" in headers


@pytest.mark.asyncio
async def test_probe_records_sanitized_diagnostic_without_raw_message(monkeypatch):
    async def fake_ensure_fresh(self, account, *, deactivate_on_permanent_error=True):
        return account

    async def fake_stream(payload, headers, token, account_id, **kwargs):
        yield (
            'data: {"type":"response.incomplete","response":{"status":"incomplete",'
            '"incomplete_details":{"reason":"max_output_tokens"}}}\n\n'
        )

    monkeypatch.setattr("app.modules.accounts.quality_probe.AuthManager.ensure_fresh", fake_ensure_fresh)
    monkeypatch.setattr("app.modules.accounts.quality_probe.stream_responses", fake_stream)
    account = Account(
        id="paused-diag",
        chatgpt_account_id="exact-upstream-account",
        status=AccountStatus.PAUSED,
        access_token_encrypted=TokenEncryptor().encrypt("secret-token-value"),
    )
    obs = await AccountQualityProbe(SimpleNamespace()).run(account, QualityState())
    assert obs.candy_answer is None
    assert obs.error == "Probe failed (response.incomplete: max_output_tokens)"
    assert "secret-token-value" not in (obs.error or "")

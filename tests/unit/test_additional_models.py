from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.usage.models import AdditionalRateLimitPayload, RateLimitPayload, UsagePayload
from app.modules.usage.additional_quota_keys import (
    canonicalize_additional_quota_key,
    clear_additional_quota_registry_cache,
    get_additional_display_label_for_quota_key,
    get_additional_quota_definition,
    get_additional_quota_key_for_model,
    reload_additional_quota_registry,
)

pytestmark = pytest.mark.unit


def test_additional_rate_limit_parses_valid():
    data = {
        "limit_name": "codex_other",
        "metered_feature": "codex_other",
        "rate_limit": {"primary_window": {"used_percent": 70}},
    }
    payload = AdditionalRateLimitPayload.model_validate(data)
    assert payload.limit_name == "codex_other"
    assert payload.metered_feature == "codex_other"
    assert payload.rate_limit is not None
    assert payload.rate_limit.primary_window is not None
    assert payload.rate_limit.primary_window.used_percent == 70


def test_additional_rate_limit_with_null_rate_limit():
    data = {
        "limit_name": "codex_other",
        "metered_feature": "codex_other",
        "rate_limit": None,
    }
    payload = AdditionalRateLimitPayload.model_validate(data)
    assert payload.rate_limit is None


def test_additional_rate_limit_extra_fields_ignored():
    data = {
        "limit_name": "foo",
        "metered_feature": "foo",
        "rate_limit": None,
        "unknown_field": "bar",
    }
    payload = AdditionalRateLimitPayload.model_validate(data)
    assert not hasattr(payload, "unknown_field")


def test_usage_payload_with_additional_rate_limits():
    data = {
        "plan_type": "pro",
        "rate_limit": {"primary_window": {"used_percent": 45}},
        "additional_rate_limits": [
            {
                "limit_name": "codex_other",
                "metered_feature": "codex_other",
                "rate_limit": {
                    "primary_window": {"used_percent": 70},
                    "secondary_window": None,
                },
            }
        ],
    }
    payload = UsagePayload.model_validate(data)
    assert payload.additional_rate_limits is not None
    assert len(payload.additional_rate_limits) == 1
    assert payload.additional_rate_limits[0].limit_name == "codex_other"


def test_usage_payload_additional_rate_limits_null():
    data = {
        "plan_type": "pro",
        "rate_limit": {"primary_window": {"used_percent": 45}},
        "additional_rate_limits": None,
    }
    payload = UsagePayload.model_validate(data)
    assert payload.additional_rate_limits is None


def test_usage_payload_additional_rate_limits_empty_list():
    data = {
        "plan_type": "pro",
        "rate_limit": {"primary_window": {"used_percent": 45}},
        "additional_rate_limits": [],
    }
    payload = UsagePayload.model_validate(data)
    assert payload.additional_rate_limits == []


def test_usage_payload_without_additional_rate_limits_key():
    # Backward compat: field absent entirely — should default to None
    data = {"plan_type": "pro", "rate_limit": {"primary_window": {"used_percent": 45}}}
    payload = UsagePayload.model_validate(data)
    assert payload.additional_rate_limits is None


def test_usage_payload_additional_reuses_rate_limit_payload():
    """Each additional limit's rate_limit should be a RateLimitPayload instance"""
    data = {
        "plan_type": "pro",
        "additional_rate_limits": [
            {
                "limit_name": "codex_other",
                "metered_feature": "codex_other",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 55,
                        "reset_at": 1741500000,
                    }
                },
            }
        ],
    }
    payload = UsagePayload.model_validate(data)
    assert payload.additional_rate_limits is not None
    assert isinstance(payload.additional_rate_limits[0].rate_limit, RateLimitPayload)
    assert payload.additional_rate_limits[0].rate_limit.primary_window is not None
    assert payload.additional_rate_limits[0].rate_limit.primary_window.reset_at == 1741500000


def test_usage_payload_parses_fixture():
    """Parse the real fixture file captured from Task 0"""
    fixture_path = Path(__file__).parents[1] / "fixtures" / "upstream_usage_with_additional.json"
    data = json.loads(fixture_path.read_text())
    # Strip the _fixture_notes meta key (not part of API response)
    data.pop("_fixture_notes", None)
    payload = UsagePayload.model_validate(data)
    assert payload.plan_type is not None
    assert payload.additional_rate_limits is not None
    assert len(payload.additional_rate_limits) >= 1
    assert payload.additional_rate_limits[0].limit_name == "codex_other"


def test_model_quota_lookup_returns_seeded_mapping() -> None:
    resolved = get_additional_quota_definition(get_additional_quota_key_for_model("gpt-5.3-codex-spark"))

    assert resolved is not None
    assert "gpt_5_3_codex_spark" in resolved.model_ids
    assert resolved.quota_key == "codex_spark"
    assert resolved.display_label == "GPT-5.3-Codex-Spark"


def test_model_quota_lookup_normalizes_case_and_whitespace() -> None:
    resolved = get_additional_quota_definition(get_additional_quota_key_for_model("  GPT-5.3-CODEX-SPARK  "))

    assert resolved is not None
    assert resolved.quota_key == "codex_spark"
    assert resolved.display_label == "GPT-5.3-Codex-Spark"


def test_get_additional_quota_key_for_model_returns_none_for_unmapped_model() -> None:
    assert get_additional_quota_key_for_model("gpt-5.3-codex") is None
    assert get_additional_quota_key_for_model(None) is None


def test_get_additional_display_label_returns_seeded_label() -> None:
    assert (
        get_additional_display_label_for_quota_key(get_additional_quota_key_for_model("gpt-5.3-codex-spark"))
        == "GPT-5.3-Codex-Spark"
    )
    assert get_additional_display_label_for_quota_key(get_additional_quota_key_for_model("gpt-5.3-codex")) is None


def test_canonicalize_additional_quota_key_accepts_known_upstream_aliases() -> None:
    assert canonicalize_additional_quota_key(limit_name="codex_other") == "codex_spark"
    assert canonicalize_additional_quota_key(limit_name="GPT-5.3-Codex-Spark") == "codex_spark"
    assert canonicalize_additional_quota_key(metered_feature="codex_bengalfox") == "codex_spark"


def test_canonicalize_additional_quota_key_normalizes_unknown_aliases() -> None:
    assert canonicalize_additional_quota_key(limit_name="O-Pro") == "o_pro"
    assert canonicalize_additional_quota_key(metered_feature="Deep Research") == "deep_research"


def test_registry_normalizes_configured_quota_key(monkeypatch, tmp_path: Path) -> None:
    registry = tmp_path / "additional_quota_registry.json"
    registry.write_text(
        json.dumps(
            [
                {
                    "quota_key": " Spark-Enterprise ",
                    "display_label": "Spark Enterprise",
                    "model_ids": ["gpt-5.3-codex-spark"],
                    "limit_name_aliases": ["codex_other"],
                    "metered_feature_aliases": ["codex_bengalfox"],
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_LB_ADDITIONAL_QUOTA_REGISTRY_FILE", str(registry))
    clear_additional_quota_registry_cache()

    resolved = get_additional_quota_definition(get_additional_quota_key_for_model("gpt-5.3-codex-spark"))

    assert resolved is not None
    assert resolved.quota_key == "spark_enterprise"
    assert canonicalize_additional_quota_key(limit_name="codex_other") == "spark_enterprise"
    assert (
        get_additional_display_label_for_quota_key(get_additional_quota_key_for_model("gpt-5.3-codex-spark"))
        == "Spark Enterprise"
    )


def test_registry_resolves_legacy_quota_key_alias(monkeypatch, tmp_path: Path) -> None:
    registry = tmp_path / "additional_quota_registry.json"
    registry.write_text(
        json.dumps(
            [
                {
                    "quota_key": "spark_enterprise",
                    "quota_key_aliases": ["codex_spark"],
                    "display_label": "Spark Enterprise",
                    "model_ids": ["gpt-5.3-codex-spark"],
                    "limit_name_aliases": ["codex_other"],
                    "metered_feature_aliases": ["codex_bengalfox"],
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_LB_ADDITIONAL_QUOTA_REGISTRY_FILE", str(registry))
    clear_additional_quota_registry_cache()

    assert canonicalize_additional_quota_key(quota_key="codex_spark") == "spark_enterprise"
    assert canonicalize_additional_quota_key(limit_name="codex_other") == "spark_enterprise"


def test_registry_reloads_when_config_file_changes(monkeypatch, tmp_path: Path) -> None:
    registry = tmp_path / "additional_quota_registry.json"
    registry.write_text(
        json.dumps(
            [
                {
                    "quota_key": "codex_spark",
                    "display_label": "GPT-5.3-Codex-Spark",
                    "model_ids": ["gpt-5.3-codex-spark"],
                    "limit_name_aliases": ["codex_other"],
                    "metered_feature_aliases": ["codex_bengalfox"],
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_LB_ADDITIONAL_QUOTA_REGISTRY_FILE", str(registry))
    clear_additional_quota_registry_cache()

    assert canonicalize_additional_quota_key(limit_name="codex_other") == "codex_spark"

    registry.write_text(
        json.dumps(
            [
                {
                    "quota_key": "codex_spark_v2",
                    "display_label": "GPT-5.3-Codex-Spark",
                    "model_ids": ["gpt-5.3-codex-spark"],
                    "limit_name_aliases": ["codex_other"],
                    "metered_feature_aliases": ["codex_bengalfox"],
                }
            ]
        ),
        encoding="utf-8",
    )

    assert canonicalize_additional_quota_key(limit_name="codex_other") == "codex_spark"

    status = reload_additional_quota_registry()

    assert status.definition_count == 1
    assert canonicalize_additional_quota_key(limit_name="codex_other") == "codex_spark_v2"


def test_registry_rejects_duplicate_aliases(monkeypatch, tmp_path: Path) -> None:
    registry = tmp_path / "additional_quota_registry.json"
    registry.write_text(
        json.dumps(
            [
                {
                    "quota_key": "first_quota",
                    "display_label": "First",
                    "limit_name_aliases": ["shared-alias"],
                },
                {
                    "quota_key": "second_quota",
                    "display_label": "Second",
                    "limit_name_aliases": ["shared-alias"],
                },
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_LB_ADDITIONAL_QUOTA_REGISTRY_FILE", str(registry))
    clear_additional_quota_registry_cache()

    with pytest.raises(ValueError, match="duplicate additional quota alias"):
        canonicalize_additional_quota_key(limit_name="shared-alias")


def test_reload_additional_quota_registry_returns_status(monkeypatch, tmp_path: Path) -> None:
    registry = tmp_path / "additional_quota_registry.json"
    registry.write_text(
        json.dumps(
            [
                {
                    "quota_key": "codex_spark",
                    "display_label": "GPT-5.3-Codex-Spark",
                    "model_ids": ["gpt-5.3-codex-spark"],
                    "limit_name_aliases": ["codex_other"],
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_LB_ADDITIONAL_QUOTA_REGISTRY_FILE", str(registry))

    status = reload_additional_quota_registry()

    assert status.path == registry.resolve()
    assert status.definition_count == 1

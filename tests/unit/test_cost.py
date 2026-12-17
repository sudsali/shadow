"""Cost computation for the Shadow/CostPerPR CloudWatch metric, checked against the pricing table in main.py."""
import pytest

from shadow.main import (
    _MODEL_PRICING_PER_M_TOKENS,
    _compute_cost_usd,
    _stage_cost,
)


def test_zero_tokens_zero_cost():
    stage = {
        "skipped": False, "model_id": "us.anthropic.claude-opus-5-5",
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 0,
    }
    assert _stage_cost(stage) == 0.0


def test_skipped_stage_costs_zero():
    stage = {
        "skipped": True, "model_id": "us.anthropic.claude-opus-5-5",
        "input_tokens": 100_000, "output_tokens": 100_000,
    }
    assert _stage_cost(stage) == 0.0


def test_opus_input_pricing_per_million():
    stage = {
        "skipped": False, "model_id": "us.anthropic.claude-opus-5-5",
        "input_tokens": 1_000_000, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 0,
    }
    assert _stage_cost(stage) == 4.40


def test_opus_output_pricing_per_million():
    stage = {
        "skipped": False, "model_id": "us.anthropic.claude-opus-5-5",
        "input_tokens": 0, "output_tokens": 1_000_000,
        "cache_read_tokens": 0, "cache_write_tokens": 0,
    }
    assert _stage_cost(stage) == 22.00


def test_haiku_pricing_40x_cheaper_than_opus():
    haiku = {
        "skipped": False,
        "model_id": "us.anthropic.claude-haiku-5-5",
        "input_tokens": 1_000_000, "output_tokens": 1_000_000,
        "cache_read_tokens": 0, "cache_write_tokens": 0,
    }
    opus = dict(haiku); opus["model_id"] = "us.anthropic.claude-opus-5-5"
    assert _stage_cost(opus) / _stage_cost(haiku) == pytest.approx(40.0, rel=0.001)


def test_cache_reads_use_the_model_cache_read_rate():
    stage = {
        "skipped": False, "model_id": "us.anthropic.claude-opus-5-5",
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 1_000_000, "cache_write_tokens": 0,
    }
    assert _stage_cost(stage) == 0.22


def test_cache_writes_are_one_point_two_five_input_price():
    stage = {
        "skipped": False, "model_id": "us.anthropic.claude-opus-5-5",
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 1_000_000,
    }
    assert _stage_cost(stage) == 5.50


def test_unknown_model_falls_back_to_opus_pricing():
    """An unrecognized BEDROCK_MODEL_ID still gets a cost, priced as the default model (Opus 5.5, $4.40/1M input)."""
    stage = {
        "skipped": False, "model_id": "anthropic.claude-9000-not-yet",
        "input_tokens": 1_000_000, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 0,
    }
    assert _stage_cost(stage) == 4.40


def test_compute_cost_usd_aggregates_three_stages():
    metrics = {
        "investigator": {
            "skipped": False, "model_id": "us.anthropic.claude-opus-5-5",
            "input_tokens": 100_000, "output_tokens": 10_000,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
        },
        "critic": {
            "skipped": False, "model_id": "us.anthropic.claude-opus-5-5",
            "input_tokens": 50_000, "output_tokens": 5_000,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
        },
        "reporter": {
            "skipped": False,
            "model_id": "us.anthropic.claude-haiku-5-5",
            "input_tokens": 20_000, "output_tokens": 2_000,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
        },
    }
    cost = _compute_cost_usd(metrics)
    assert "by_stage" in cost
    assert "total" in cost
    assert cost["total"] == round(
        cost["by_stage"]["investigator"]
        + cost["by_stage"]["critic"]
        + cost["by_stage"]["reporter"],
        4,
    )


def test_pricing_table_covers_default_model():
    """The pricing table covers the default model; the id comes from shadow.config so the test is not tautological."""
    from shadow.config import _DEFAULT_MODEL
    assert _DEFAULT_MODEL in _MODEL_PRICING_PER_M_TOKENS


def test_pricing_table_covers_haiku_reporter():
    """The pricing table keeps the Reporter model so Haiku tokens are not priced as Opus."""
    from shadow.config import _DEFAULT_REPORTER_MODEL
    assert _DEFAULT_REPORTER_MODEL in _MODEL_PRICING_PER_M_TOKENS


def test_the_critic_fallback_default_has_a_price():
    from shadow.config import _DEFAULT_CRITIC_FALLBACK_MODEL
    assert _DEFAULT_CRITIC_FALLBACK_MODEL in _MODEL_PRICING_PER_M_TOKENS

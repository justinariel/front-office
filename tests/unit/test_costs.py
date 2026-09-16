"""Cost accounting: cache-aware pricing and model-name resolution."""

from __future__ import annotations

from decimal import Decimal

from front_office.agents.base import PRICES, cost_usd


def test_uncached_pricing_unchanged():
    # 1M in / 1M out on opus-5 = $5 + $25
    assert cost_usd("claude-opus-5", 1_000_000, 1_000_000) == Decimal("30.0")


def test_cache_read_bills_at_a_tenth():
    # input_tokens includes the cached portion (pydantic-ai convention)
    pin, _ = PRICES["claude-opus-5"]
    full = cost_usd("claude-opus-5", 1_000_000, 0)
    cached = cost_usd("claude-opus-5", 1_000_000, 0, cache_read=1_000_000)
    assert cached == Decimal(str(round(pin * 0.10, 5)))
    assert cached < full


def test_fable_reads_at_quarter_percent():
    got = cost_usd("claude-fable-5-1", 1_000_000, 0, cache_read=1_000_000)
    assert got == Decimal("0.25")  # $10/M * 0.025


def test_cache_write_bills_premium():
    got = cost_usd("claude-opus-5", 1_000_000, 0, cache_write=1_000_000)
    assert got == Decimal("6.25")  # $5/M * 1.25


def test_mixed_buckets_sum():
    # 100k total input: 60k cached read, 20k written, 20k fresh, on sonnet-5 ($2/M in)
    got = cost_usd("claude-sonnet-5", 100_000, 0, cache_read=60_000, cache_write=20_000)
    expect = (20_000 * 2.0 + 60_000 * 2.0 * 0.10 + 20_000 * 2.0 * 1.25) / 1_000_000
    assert got == Decimal(str(round(expect, 5)))


def test_date_suffixed_model_ids_still_price():
    assert cost_usd("claude-opus-5-20260401", 1_000_000, 0) == Decimal("5.0")


def test_unknown_model_is_zero_not_crash():
    assert cost_usd("mystery-model", 1_000_000, 1_000_000) == Decimal("0")


def _result(messages, details):
    from types import SimpleNamespace

    return SimpleNamespace(
        new_messages=lambda: messages,
        all_messages=lambda: messages,
        usage=lambda: SimpleNamespace(details=details),
    )


def test_web_search_count_matches_the_sdk_part_shape():
    # pydantic-ai builds web-search parts with tool_name set and tool_kind left None.
    from pydantic_ai.messages import ModelResponse, NativeToolCallPart, TextPart

    from front_office.agents.base import web_search_count

    msg = ModelResponse(
        parts=[
            NativeToolCallPart(tool_name="web_search"),
            TextPart("thinking about it"),
            NativeToolCallPart(tool_name="web_search"),
        ]
    )
    assert web_search_count(_result([msg], {})) == 2


def test_web_search_count_trusts_usage_details_when_higher():
    from front_office.agents.base import web_search_count

    assert web_search_count(_result([], {"web_search_requests": 3})) == 3

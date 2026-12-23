"""v3.7.12 — AI rate limiter recommends specific IP blocks."""

from __future__ import annotations

import pytest

from app.monitoring.ai_rate_limiter import (
    _resolve_review,
    _verdict_to_action,
    build_prompt,
    compute_stats,
)


def _event(severity="info", ip="1.1.1.1"):
    return {
        "timestamp": "2026-05-10T12:00:00Z",
        "event_type": "llm_request",
        "severity": severity,
        "message": "",
        "metadata": {
            "in_tok": 100,
            "out_tok": 50,
            "latency_ms": 500,
            "client_ip": ip,
            "model": "m1",
            "cost_class": "subscription",
            "request_preview": "hi",
        },
    }


# ── top_source_ips computation ────────────────────────────────────


def test_top_source_ips_counts_correctly():
    """Top 5 IPs by request count, sorted desc."""
    events = (
        [_event(ip="1.1.1.1")] * 10
        + [_event(ip="2.2.2.2")] * 5
        + [_event(ip="3.3.3.3")] * 3
        + [_event(ip="4.4.4.4")] * 1
    )
    s = compute_stats(events)
    top = s["top_source_ips"]
    assert top["1.1.1.1"] == 10
    assert top["2.2.2.2"] == 5
    assert list(top.keys())[0] == "1.1.1.1"  # highest first


def test_top_source_ips_capped_at_five():
    """6 distinct IPs → top_source_ips has only 5 entries."""
    events = []
    for i in range(6):
        events.extend([_event(ip=f"10.0.0.{i}")] * (10 - i))
    s = compute_stats(events)
    assert len(s["top_source_ips"]) == 5


def test_top_source_ips_empty_for_no_ips():
    events = []
    s = compute_stats(events)
    assert s["top_source_ips"] == {}


def test_labels_are_new_for_each_call():
    events = [_event(ip="192.0.2.1")] * 3 + [_event(ip="2001:db8::2")]
    first, labels = build_prompt(compute_stats(events))
    second, later = build_prompt(compute_stats(events))
    assert len(labels) == 2 and not labels.keys() & later.keys()
    assert all(ip not in first + second for ip in labels.values())
    assert all(label in first and label not in second for label in labels)
    label = next(iter(labels))
    answer = {"verdict": "block_ip", "source": label, "reasoning": label}
    resolved = _resolve_review(answer, labels)
    assert resolved["ip"] == "192.0.2.1" and label not in resolved["reasoning"]
    assert _resolve_review(answer, later)["verdict"] == "watch"


def test_empty_sources_cannot_produce_a_block():
    prompt, labels = build_prompt(compute_stats([]))
    assert not labels
    assert '"sources":{}' in prompt
    assert _resolve_review({"verdict": "block_ip"}, labels)["verdict"] == "watch"


@pytest.mark.parametrize("source", ["192.0.2.1", "source 1", None, {}, [], True])
def test_unrecognized_sources_cannot_produce_a_block(source):
    _, labels = build_prompt(compute_stats([_event(ip="192.0.2.1")]))
    result = _resolve_review({"verdict": "block_ip", "source": source}, labels)
    assert result["verdict"] == "watch" and result["ip"] is None


def test_reviewer_cannot_substitute_an_address_for_a_label():
    _, labels = build_prompt(compute_stats([_event()]))
    result = _resolve_review(
        {"verdict": "block_ip", "ip": "192.0.2.1", "source": next(iter(labels))}, labels
    )
    assert result["verdict"] == "watch" and result["ip"] is None


# ── verdict→action mapping ────────────────────────────────────────


def test_block_ip_maps_to_block_ip_action():
    assert _verdict_to_action("block_ip") == "block_ip"


def test_other_verdicts_unchanged():
    assert _verdict_to_action("normal") == "none"
    assert _verdict_to_action("watch") == "none"
    assert _verdict_to_action("throttle") == "throttle_rpm"
    assert _verdict_to_action("block") == "disable"


# ── source-level wiring regression ────────────────────────────────


def test_review_row_has_suggested_block_ip():
    from app.models.db import ApiKeyAiReview

    cols = {c.name for c in ApiKeyAiReview.__table__.columns}
    assert "suggested_block_ip" in cols


def test_serialize_includes_suggested_block_ip():
    from pathlib import Path

    src = Path("app/api/ai_rate_limiter.py").read_text()
    assert '"suggested_block_ip": r.suggested_block_ip' in src


def test_db_migration_adds_suggested_block_ip_column():
    from pathlib import Path

    src = Path("app/models/database.py").read_text()
    assert "ALTER TABLE api_key_ai_review ADD COLUMN suggested_block_ip TEXT" in src

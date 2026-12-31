"""Tests for CodexBar 0.88.3 provider mapping, scoping, billing, and guards."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aiuse.analysis.pace import independent_pool_key
from aiuse.analysis.selfdescribe import pool_family_id, window_family
from aiuse.collectors import codexbar as cb
from aiuse.models import (
    BillingKind,
    Snapshot,
    canonical_provider,
    provider_display_name,
    provider_pool_id,
    provider_vendor,
)
from aiuse.report import render_clock_matrix


def _now() -> datetime:
    return datetime(2026, 12, 31, 15, 0, tzinfo=UTC)


def test_gemini_app_and_antigravity_stay_distinct_live_and_cached(tmp_path: Path, monkeypatch) -> None:
    now = _now()
    gemini_usage: dict[str, Any] = {
        "primary": {"usedPercent": 0, "resetsAt": (now + timedelta(minutes=32)).isoformat(), "windowMinutes": 300},
        "secondary": {
            "usedPercent": 0.01,
            "resetsAt": (now + timedelta(days=4, hours=19)).isoformat(),
            "windowMinutes": 10080,
        },
        "updatedAt": now.isoformat(),
    }
    gemini_row: dict[str, Any] = {
        "provider": "gemini",
        "source": "Gemini app",
        "rateWindowLabels": {"primary": "5-hour", "secondary": "Weekly"},
        "usage": gemini_usage,
    }
    agy_row = {
        "provider": "antigravity",
        "source": "cli",
        "usage": {
            "extraRateWindows": [
                {
                    "id": "antigravity-quota-summary-gemini-5h",
                    "title": "Gemini 5-hour",
                    "window": {"usedPercent": 0, "windowMinutes": 300},
                },
                {
                    "id": "antigravity-quota-summary-gemini-weekly",
                    "title": "Gemini weekly",
                    "window": {
                        "usedPercent": 24,
                        "resetsAt": (now + timedelta(days=2, hours=9)).isoformat(),
                        "windowMinutes": 10080,
                    },
                },
                {
                    "id": "antigravity-quota-summary-3p-5h",
                    "title": "Claude 5-hour",
                    "window": {"usedPercent": 0, "windowMinutes": 300},
                },
                {
                    "id": "antigravity-quota-summary-3p-weekly",
                    "title": "Claude weekly",
                    "window": {
                        "usedPercent": 50,
                        "resetsAt": (now + timedelta(days=3, hours=2)).isoformat(),
                        "windowMinutes": 10080,
                    },
                },
            ],
            "updatedAt": now.isoformat(),
        },
    }

    parsed_gem = cb._from_row(gemini_row)
    parsed_agy = cb._from_row(agy_row)
    assert parsed_gem.provider == "gemini-app"
    assert parsed_agy.provider == "antigravity"
    assert [w.label for w in parsed_gem.windows] == ["Gemini app 5-hour", "Gemini app weekly"]
    assert all(
        independent_pool_key(w.label, window_id=w.window_id, provider="gemini-app") is None for w in parsed_gem.windows
    )

    # Keep [plans.gemini] round-tripping intact.
    assert canonical_provider("gemini") == "antigravity"
    assert canonical_provider("gemini-app") == "gemini-app"
    assert provider_display_name("gemini-app") == "gemini-app"
    assert provider_vendor("gemini-app") == "google"
    assert provider_pool_id("gemini-app") == "google:gemini_app"

    # Skip flags stay independent between gemini-app and antigravity.
    assert cb._codexbar_query_skipped("gemini", frozenset({"gemini-app"})) is True
    assert cb._codexbar_query_skipped("gemini", frozenset({"antigravity"})) is False
    assert cb._codexbar_query_skipped("antigravity", frozenset({"gemini-app"})) is False

    # Widget-snapshot filtering keeps them separate too.
    snap_path = tmp_path / "widget-snapshot.json"
    snap_path.write_text(
        json.dumps(
            {
                "generatedAt": now.isoformat(),
                "entries": [
                    {
                        "provider": "gemini",
                        "updatedAt": now.isoformat(),
                        "primary": gemini_usage["primary"],
                        "secondary": gemini_usage["secondary"],
                    },
                    {
                        "provider": "antigravity",
                        "updatedAt": now.isoformat(),
                        "primary": {
                            "usedPercent": 24,
                            "resetsAt": (now + timedelta(days=2)).isoformat(),
                            "windowMinutes": 10080,
                        },
                        "secondary": {
                            "usedPercent": 50,
                            "resetsAt": (now + timedelta(days=3)).isoformat(),
                            "windowMinutes": 10080,
                        },
                        "usageRows": [
                            {
                                "id": "antigravity-quota-summary-gemini-weekly",
                                "title": "Gemini weekly",
                                "percentLeft": 76,
                            },
                            {"id": "antigravity-quota-summary-3p-weekly", "title": "Claude weekly", "percentLeft": 50},
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cb, "utcnow", lambda: now)
    only_gem = cb._read_widget_snapshot(snap_path, 300.0, ["gemini-app"], None)
    only_agy = cb._read_widget_snapshot(snap_path, 300.0, ["antigravity"], None)
    assert only_gem is not None and [a.provider for a in only_gem] == ["gemini-app"]
    assert only_agy is not None and [a.provider for a in only_agy] == ["antigravity"]
    skip_agy = cb._read_widget_snapshot(snap_path, 300.0, [None], frozenset({"antigravity"}))
    assert skip_agy is not None and [a.provider for a in skip_agy] == ["gemini-app"]

    # Matrix shows gemini-app with SCOPE=— and antigravity with gemini and claude/gpt scopes.
    text = render_clock_matrix(
        [], snapshot=Snapshot(collected_at=now, accounts=[parsed_gem, parsed_agy]), color=False, width=160
    )
    lines = [line for line in text.splitlines() if "gemini-app" in line or "antigravity" in line]
    assert len(lines) == 3
    assert any("gemini-app" in line and " — " in line for line in lines)
    assert any("antigravity" in line and "claude/gpt" in line for line in lines)
    assert any("antigravity" in line and "gemini" in line for line in lines)


def test_antigravity_codexbar_0883_claude_labels_and_3p_ids_map_to_claude_gpt() -> None:
    assert (
        independent_pool_key("Claude 5-hour", window_id="antigravity-quota-summary-3p-5h", provider="antigravity")
        == "claude_gpt"
    )
    assert (
        independent_pool_key("Claude weekly", window_id="antigravity-quota-summary-3p-weekly", provider="antigravity")
        == "claude_gpt"
    )
    assert (
        independent_pool_key("", window_id="antigravity-quota-summary-3p-weekly", provider="antigravity")
        == "claude_gpt"
    )
    assert window_family("antigravity", "Claude weekly", "antigravity-quota-summary-3p-weekly")[0] == "claude_gpt"
    assert pool_family_id("antigravity", "Claude weekly", "antigravity-quota-summary-3p-weekly") == "claude_gpt"

    # Widget-snapshot slot candidate borrowing keeps Claude/-3p- on slot 1, never Gemini's slot 0.
    slot0 = {"usedPercent": 50, "resetsAt": "2027-01-02T00:00:00Z", "windowMinutes": 10080}
    slot1 = {"usedPercent": 50, "resetsAt": "2027-01-03T00:00:00Z", "windowMinutes": 10080}
    assert cb._row_slot_candidates(
        "antigravity", "claude weekly", (slot0, slot1), rid="antigravity-quota-summary-3p-weekly"
    ) == [slot1]
    assert cb._row_slot_candidates("antigravity", "unknown", (slot0, slot1), rid="antigravity-quota-summary-3p-5h") == [
        slot1
    ]
    assert cb._row_slot_candidates(
        "antigravity", "gemini weekly", (slot0, slot1), rid="antigravity-quota-summary-gemini-weekly"
    ) == [slot0]


def test_xai_management_api_live_widget_and_error_rows(tmp_path: Path, monkeypatch) -> None:
    now = _now()
    assert provider_display_name("xai") == "xai-api"
    assert provider_vendor("xai") == "xai"
    assert provider_pool_id("xai") == "xai:xai_api"
    assert canonical_provider("xai-api") == "xai"

    # Postpaid / overdrawn live row (exact shape from CodexBar 0.88.3 xai.js).
    postpaid = cb._from_row(
        {
            "provider": "xai",
            "source": "api",
            "usage": {
                "loginMethod": "Management API",
                "primary": None,
                "secondary": None,
                "updatedAt": now.isoformat(),
                "providerCost": {"used": 0, "limit": 0, "period": "Prepaid credits", "currencyCode": "USD"},
                "details": [
                    {
                        "title": "Billing summary",
                        "rows": [
                            {"label": "Prepaid balance", "value": "$0.00"},
                            {"label": "Live remaining (est.)", "value": "$-5.00"},
                            {"label": "Last 30 days", "value": "$206.16"},
                        ],
                    }
                ],
            },
        }
    )
    assert postpaid.provider == "xai"
    assert postpaid.error is None
    assert postpaid.billing_kind == BillingKind.PAYG_API
    assert postpaid.balance_usd is None
    assert postpaid.spent_usd == 206.16
    assert postpaid.usage_credits is not None and postpaid.usage_credits.used == 206.16
    assert postpaid.raw["xai_billing"] == {"prepaid_usd": 0.0, "live_remaining_usd": -5.0, "last_30d_usd": 206.16}

    matrix = render_clock_matrix([], snapshot=Snapshot(collected_at=now, accounts=[postpaid]), color=False, width=160)
    xai_line = next(line for line in matrix.splitlines() if "xai-api" in line)
    assert "↑ $206.16 last 30d" in xai_line
    assert "$0.00 prepaid" in xai_line
    assert "$5.00 postpaid est." in xai_line
    assert "no usage data" not in xai_line

    # Funded prepaid balance.
    funded = cb._from_row(
        {
            "provider": "xai",
            "source": "api",
            "usage": {
                "updatedAt": now.isoformat(),
                "details": [
                    {
                        "title": "Billing summary",
                        "rows": [
                            {"label": "Prepaid balance", "value": "$25.00"},
                            {"label": "Live remaining (est.)", "value": "$20.00"},
                            {"label": "Last 30 days", "value": "$12.00"},
                        ],
                    }
                ],
            },
        }
    )
    assert funded.billing_kind == BillingKind.PREPAID_BALANCE
    assert funded.balance_usd == 20.0
    assert funded.spent_usd == 12.0
    funded_matrix = render_clock_matrix(
        [], snapshot=Snapshot(collected_at=now, accounts=[funded]), color=False, width=160
    )
    assert "↓ $20.00 prepaid · ↑ $12.00 last 30d" in funded_matrix

    # Depleted prepaid balance with no spend.
    depleted = cb._from_row(
        {
            "provider": "xai",
            "source": "api",
            "usage": {
                "updatedAt": now.isoformat(),
                "details": [{"title": "Billing summary", "rows": [{"label": "Prepaid balance", "value": "$0.00"}]}],
            },
        }
    )
    assert depleted.billing_kind == BillingKind.PREPAID_BALANCE
    assert depleted.balance_usd == 0.0

    # Empty payload reports an explicit error rather than blank usage.
    empty = cb._from_row({"provider": "xai", "source": "api", "usage": {"updatedAt": now.isoformat()}})
    assert empty.error == "xAI Management API returned no billing data"

    # Error row from CodexBar stays an error row.
    errored = cb._from_row(
        {"provider": "xai", "source": "api", "error": {"message": "xAI rejected the Management API key."}}
    )
    assert errored.error == "xAI rejected the Management API key."

    # Widget-snapshot preserves details and tokenUsage.last30DaysCostUSD for xai.
    snap_path = tmp_path / "widget.json"
    snap_path.write_text(
        json.dumps(
            {
                "generatedAt": now.isoformat(),
                "entries": [
                    {
                        "provider": "xai",
                        "updatedAt": now.isoformat(),
                        "tokenUsage": {"currencyCode": "USD", "last30DaysCostUSD": 42.5, "updatedAt": now.isoformat()},
                        "details": [
                            {
                                "title": "Billing summary",
                                "rows": [
                                    {"label": "Prepaid balance", "value": "$0.00"},
                                    {"label": "Live remaining (est.)", "value": "$-5.00"},
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cb, "utcnow", lambda: now)
    cached = cb._read_widget_snapshot(snap_path, 300.0, [None], None)
    assert cached is not None and len(cached) == 1
    assert cached[0].provider == "xai"
    assert cached[0].spent_usd == 42.5


def test_googleaiultra_venice_display_and_local_pi_guard(monkeypatch) -> None:
    now = _now()
    assert provider_display_name("googleaiultra") == "google-ai-ultra"
    assert provider_vendor("googleaiultra") == "google"
    assert provider_pool_id("googleaiultra") == "google:google_ai_ultra"
    assert canonical_provider("google-ai-ultra") == "googleaiultra"
    assert provider_display_name("venice") == "venice"
    assert provider_vendor("venice") == "venice"
    assert provider_pool_id("venice") == "venice:default"

    ultra = cb._from_row(
        {
            "provider": "googleaiultra",
            "source": "auto",
            "error": {
                "message": "Hermes usage unavailable. Check your Google AI Ultra sign-in and update the Hermes Google plugin."
            },
        }
    )
    assert ultra.provider == "googleaiultra"
    assert ultra.error == "Sign in with `hermes auth add google-ai-ultra` (or disable Google AI Ultra in CodexBar)."
    assert any("Hermes usage unavailable" in note for note in ultra.notes)

    venice = cb._from_row(
        {
            "provider": "venice",
            "source": "api",
            "account": "codexbar",
            "usage": {"primary": {"usedPercent": 100, "resetDescription": "$0.08"}, "updatedAt": now.isoformat()},
        }
    )
    text = render_clock_matrix(
        [], snapshot=Snapshot(collected_at=now, accounts=[ultra, venice]), color=False, width=160
    )
    venice_line = next(line for line in text.splitlines() if "venice" in line)
    assert "Venice" not in text
    assert "codexbar" not in venice_line
    assert "google-ai-ultra" in text

    # CodexBar's local pi harness tracker (no providerCost) is skipped during live collect.
    monkeypatch.setattr(
        cb,
        "_query_providers",
        lambda *_args, **_kwargs: [
            (
                None,
                [
                    {
                        "provider": "pi",
                        "source": "local",
                        "usage": {"dataConfidence": "estimated", "updatedAt": now.isoformat()},
                    },
                    {
                        "provider": "openai",
                        "source": "admin-api",
                        "account": "CodexBar",
                        "usage": {
                            "updatedAt": now.isoformat(),
                            "providerCost": {"used": 12.5, "limit": 0, "currencyCode": "USD", "period": "Last 30 days"},
                        },
                    },
                ],
            )
        ],
    )
    accounts, errors = cb._collect_live([None], timeout=5, min_intervals=None, provider_timeouts=None, backoff=None)
    assert errors == []
    assert [(a.provider, a.spent_usd) for a in accounts] == [("pi", 12.5)]

    # Discovery drops CodexBar's local pi when openai Admin API is also enabled.
    monkeypatch.setattr(cb, "which", lambda _name: "/bin/codexbar")
    monkeypatch.setattr(
        cb,
        "_load_provider_catalog",
        lambda **_kwargs: [
            {"provider": "openai", "enabled": True},
            {"provider": "pi", "enabled": True},
        ],
    )
    seen_providers: list[str | None] = []

    def fake_live(providers, **_kwargs):
        seen_providers.extend(providers)
        return [], []

    monkeypatch.setattr(cb, "_collect_live", fake_live)
    cb.collect_codexbar(providers="enabled", timeout_backoff=None)
    assert seen_providers == ["openai"]


def test_widget_snapshot_recovers_openai_30d_cost_and_skips_local_pi(tmp_path: Path, monkeypatch) -> None:
    now = _now()
    snap_path = tmp_path / "widget.json"
    snap_path.write_text(
        json.dumps(
            {
                "generatedAt": now.isoformat(),
                "entries": [
                    {
                        "provider": "openai",
                        "updatedAt": now.isoformat(),
                        "tokenUsage": {
                            "currencyCode": "USD",
                            "last30DaysCostUSD": 200.17,
                            "updatedAt": now.isoformat(),
                        },
                        "usageRows": [],
                    },
                    {
                        "provider": "pi",
                        "updatedAt": now.isoformat(),
                        "tokenUsage": {
                            "currencyCode": "USD",
                            "last30DaysCostUSD": 50.49,
                            "updatedAt": now.isoformat(),
                        },
                        "usageRows": [],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cb, "utcnow", lambda: now)
    cached = cb._read_widget_snapshot(snap_path, 300.0, [None], None)
    assert cached is not None
    assert [(a.provider, a.spent_usd, a.error) for a in cached] == [("pi", 200.17, None)]

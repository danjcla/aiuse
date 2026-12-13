"""Test CodexBar widget snapshot cache reading, staleness handling, and CLI overrides."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from aiuse.cli import build_parser
from aiuse.collectors.codexbar import (
    _parse_widget_snapshot_entry,
    _read_widget_snapshot,
    collect_codexbar,
)
from aiuse.models import BillingKind

SAMPLE_SNAPSHOT = {
    "usageBarsShowUsed": False,
    "generatedAt": "2026-10-13T12:00:00Z",
    "enabledProviders": ["codex", "claude", "antigravity", "opencodego"],
    "entries": [
        {
            "provider": "codex",
            "updatedAt": "2026-10-13T11:58:00Z",
            "primary": {
                "usedPercent": 25.0,
                "resetDescription": "1:47 PM",
                "windowMinutes": 300,
                "resetsAt": "2026-10-13T17:47:40Z",
            },
            "secondary": {
                "usedPercent": 20.0,
                "resetDescription": "Oct 20 at 3:34 AM",
                "windowMinutes": 10080,
                "resetsAt": "2026-10-20T07:34:14Z",
            },
            "creditsRemaining": 0.0,
            "usageRows": [
                {
                    "id": "session",
                    "title": "Session",
                    "percentLeft": 75.0,
                    "window": {
                        "windowMinutes": 300,
                        "usedPercent": 25.0,
                        "resetsAt": "2026-10-13T17:47:40Z",
                    },
                },
                {
                    "id": "weekly",
                    "title": "Weekly",
                    "percentLeft": 80.0,
                    "window": {
                        "windowMinutes": 10080,
                        "usedPercent": 20.0,
                        "resetsAt": "2026-10-20T07:34:14Z",
                    },
                },
            ],
        },
        {
            "provider": "claude",
            "updatedAt": "2026-10-13T11:59:00Z",
            "quotaOwnerKey": "claude/swap:2:0e9924b7c9",
            "primary": {
                "usedPercent": 2.0,
                "windowMinutes": 300,
                "resetsAt": "2026-10-13T16:50:00Z",
            },
            "secondary": {
                "usedPercent": 91.0,
                "windowMinutes": 10080,
                "resetsAt": "2026-10-16T10:00:00Z",
            },
            "usageRows": [
                {"id": "primary", "title": "Session", "percentLeft": 98.0},
                {"id": "secondary", "title": "Weekly", "percentLeft": 9.0},
            ],
        },
        {
            "provider": "antigravity",
            "updatedAt": "2026-10-13T11:57:00Z",
            "primary": {
                "usedPercent": 92.62,
                "windowMinutes": 10080,
                "resetsAt": "2026-10-15T19:09:49Z",
            },
            "secondary": {
                "usedPercent": 100.0,
                "windowMinutes": 10080,
                "resetsAt": "2026-10-17T18:18:05Z",
            },
            "usageRows": [
                {"id": "antigravity-quota-summary-gemini-5h", "title": "Gemini 5-hour", "percentLeft": 99.0},
                {"id": "antigravity-quota-summary-gemini-weekly", "title": "Gemini weekly", "percentLeft": 7.38},
                {"id": "antigravity-quota-summary-3p-5h", "title": "Claude/GPT 5-hour", "percentLeft": None},
                {"id": "antigravity-quota-summary-3p-weekly", "title": "Claude/GPT weekly", "percentLeft": 0.0},
            ],
        },
        {
            "provider": "opencodego",
            "updatedAt": "2026-10-13T11:55:00Z",
            "providerCost": {
                "used": 15.5,
                "limit": 0.0,
                "period": "Zen balance",
            },
            "primary": {
                "usedPercent": 10.0,
                "windowMinutes": 300,
            },
        },
    ],
}


def test_parse_widget_snapshot_entry():
    entry = SAMPLE_SNAPSHOT["entries"][0]
    accounts = _parse_widget_snapshot_entry(entry, age_seconds=42.0)
    assert len(accounts) == 1
    acc = accounts[0]
    assert acc.provider == "codex"
    assert acc.source == "codexbar"
    assert len(acc.windows) == 3
    assert acc.windows[0].label == "Codex 5-hour quota (1)"
    assert acc.windows[0].used_percent == 25.0
    credits = next(w for w in acc.windows if w.window_id == "codex-api-credits")
    assert credits.label == "OpenAI API credits"
    assert credits.remaining_percent == 0.0  # creditsRemaining 0.0 is exhausted
    assert any("Cached widget snapshot age: 42s" in note for note in acc.notes)


def test_read_widget_snapshot_fresh(tmp_path: Path):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snap = dict(SAMPLE_SNAPSHOT)
    snap["generatedAt"] = now_iso
    file_path = tmp_path / "widget-snapshot.json"
    file_path.write_text(json.dumps(snap), encoding="utf-8")

    accounts = _read_widget_snapshot(
        cache_path=file_path,
        max_age=300.0,
        provider_list=[None],
        skip_providers=None,
    )
    assert accounts is not None
    # codex, claude, antigravity, opencodego, plus opencode-zen
    providers = [a.provider for a in accounts]
    assert "codex" in providers
    assert "claude" in providers
    assert "antigravity" in providers
    assert "opencodego" in providers
    assert "opencode-zen" in providers

    # Check antigravity has 4 windows
    ag = next(a for a in accounts if a.provider == "antigravity")
    assert len(ag.windows) == 4
    ag_labels = [w.label for w in ag.windows]
    assert "Gemini 5-hour" in ag_labels
    assert "Gemini weekly" in ag_labels
    assert "Claude/GPT 5-hour" in ag_labels
    assert "Claude/GPT weekly" in ag_labels

    # Check zen has PREPAID_BALANCE
    zen = next(a for a in accounts if a.provider == "opencode-zen")
    assert zen.billing_kind == BillingKind.PREPAID_BALANCE
    assert zen.balance_usd == 15.5


def test_read_widget_snapshot_stale(tmp_path: Path):
    file_path = tmp_path / "widget-snapshot.json"
    # Older timestamp (2026-10-10)
    file_path.write_text(json.dumps(SAMPLE_SNAPSHOT), encoding="utf-8")

    accounts = _read_widget_snapshot(
        cache_path=file_path,
        max_age=300.0,
        provider_list=[None],
        skip_providers=None,
    )
    assert accounts is None


def test_read_widget_snapshot_missing_file(tmp_path: Path):
    missing_path = tmp_path / "nonexistent.json"
    assert (
        _read_widget_snapshot(cache_path=missing_path, max_age=300.0, provider_list=[None], skip_providers=None) is None
    )


def test_read_widget_snapshot_corrupted_json(tmp_path: Path):
    corrupted_path = tmp_path / "bad.json"
    corrupted_path.write_text("not json", encoding="utf-8")
    assert (
        _read_widget_snapshot(cache_path=corrupted_path, max_age=300.0, provider_list=[None], skip_providers=None)
        is None
    )


def test_read_widget_snapshot_provider_filter(tmp_path: Path):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snap = dict(SAMPLE_SNAPSHOT)
    snap["generatedAt"] = now_iso
    file_path = tmp_path / "widget-snapshot.json"
    file_path.write_text(json.dumps(snap), encoding="utf-8")

    # Only codex requested
    accounts = _read_widget_snapshot(
        cache_path=file_path,
        max_age=300.0,
        provider_list=["codex"],
        skip_providers=None,
    )
    assert accounts is not None
    assert len(accounts) == 1
    assert accounts[0].provider == "codex"

    # Missing provider requested -> falls back to None so live query can handle it
    accounts_missing = _read_widget_snapshot(
        cache_path=file_path,
        max_age=300.0,
        provider_list=["deepseek"],
        skip_providers=None,
    )
    assert accounts_missing is None


def test_collect_codexbar_with_cache(tmp_path: Path):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snap = dict(SAMPLE_SNAPSHOT)
    snap["generatedAt"] = now_iso
    file_path = tmp_path / "widget-snapshot.json"
    file_path.write_text(json.dumps(snap), encoding="utf-8")

    # With use_cache=True, reads from snapshot without calling CLI
    accounts = collect_codexbar(
        cache_path=file_path,
        use_cache=True,
        max_cache_age=300.0,
        providers=["codex"],
    )
    assert len(accounts) == 1
    assert accounts[0].provider == "codex"


def test_widget_claudeplatform_details_supply_omp_without_live_usage(monkeypatch, tmp_path: Path):
    now = datetime.now(timezone.utc).isoformat()
    entry = {
        "provider": "claudeplatform",
        "updatedAt": "2026-11-04T13:00:00Z",
        "details": [
            {"title": "Other credit grants", "rows": 1},
            {
                "title": "Other credit grants",
                "rows": [
                    {
                        "label": "API credit (Ultra)",
                        "value": "$0.00 of $200.00 left",
                        "secondaryValue": "Expires Nov 6 (UTC)",
                    }
                ],
            },
        ],
    }
    file_path = tmp_path / "widget-snapshot.json"
    file_path.write_text(json.dumps({"generatedAt": now, "entries": [entry]}), encoding="utf-8")

    def refuse_query(*_args, **_kwargs):
        raise AssertionError("a parsed widget grant should satisfy the cache-only request")

    monkeypatch.setattr("aiuse.collectors.codexbar._query_providers", refuse_query)
    (account,) = collect_codexbar(cache_path=file_path, use_cache=True, providers=["omp"])
    assert account.provider == "omp"
    assert account.balance_usd == 0.0
    assert account.windows[0].refill_capacity == 200.0
    assert account.expires_at == datetime(2026, 11, 6, tzinfo=timezone.utc)
    assert account.collected_at == datetime(2026, 11, 4, 13, tzinfo=timezone.utc)


def test_explicit_cache_provider_list_skips_catalog_discovery(monkeypatch, tmp_path: Path):
    """``codexbar config providers`` must not run for a narrow cache-only request."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snap = {
        "generatedAt": now_iso,
        "entries": [
            {
                "provider": "codex",
                "updatedAt": now_iso,
                "primary": {
                    "usedPercent": 10.0,
                    "windowMinutes": 300,
                    "resetsAt": "2099-01-01T00:00:00Z",
                },
            }
        ],
    }
    file_path = tmp_path / "widget-snapshot.json"
    file_path.write_text(json.dumps(snap), encoding="utf-8")

    def refuse_catalog(argv, **_kwargs):
        if "config" in argv and "providers" in argv:
            raise AssertionError("catalog should not load for explicit providers=codex cache path")
        return []

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", refuse_catalog)
    accounts = collect_codexbar(
        cache_path=file_path,
        use_cache=True,
        max_cache_age=300.0,
        providers=["codex"],
        timeout_backoff=None,
    )
    assert len(accounts) == 1
    assert accounts[0].provider == "codex"


def test_include_disabled_live_queries_opencodego_missing_from_the_cache(tmp_path: Path, monkeypatch):
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snap = {
        "generatedAt": now_iso,
        "entries": [
            {
                "provider": "codex",
                "updatedAt": now_iso,
                "primary": {
                    "usedPercent": 10.0,
                    "windowMinutes": 300,
                    "resetsAt": "2099-01-01T00:00:00Z",
                },
            }
        ],
    }
    file_path = tmp_path / "widget-snapshot.json"
    file_path.write_text(json.dumps(snap), encoding="utf-8")
    queried: list[str] = []

    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        if "config" in argv:
            return [
                {"provider": "codex", "enabled": True},
                {"provider": "opencode", "enabled": False},
                {"provider": "opencodego", "enabled": False},
                {"provider": "gemini", "enabled": False},
            ]
        provider = argv[argv.index("--provider") + 1]
        queried.append(provider)
        assert "--source" in argv and argv[argv.index("--source") + 1] == "web"
        return [
            {
                "provider": "opencodego",
                "usage": {"primary": {"usedPercent": 12, "windowMinutes": 300, "resetsAt": "2099-01-01T00:00:00Z"}},
            }
        ]

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)
    accounts = collect_codexbar(
        cache_path=file_path,
        use_cache=True,
        max_cache_age=300.0,
        providers="all",
        include_disabled=True,
        timeout_backoff=None,
    )
    assert queried == ["claudeplatform", "opencodego"]
    assert {account.provider for account in accounts} == {"codex", "opencodego"}


def test_cli_codexbar_live_flag():
    parser = build_parser()
    args = parser.parse_args(["--codexbar-live"])
    assert args.codexbar_live is True

    args_default = parser.parse_args([])
    assert args_default.codexbar_live is False


def _antigravity_rows(percent_left: float) -> list[dict[str, object]]:
    return [
        {"id": "antigravity-quota-summary-gemini-5h", "title": "Gemini 5-hour", "percentLeft": percent_left},
        {"id": "antigravity-quota-summary-gemini-weekly", "title": "Gemini weekly", "percentLeft": percent_left},
        {"id": "antigravity-quota-summary-3p-5h", "title": "Claude/GPT 5-hour", "percentLeft": percent_left},
        {"id": "antigravity-quota-summary-3p-weekly", "title": "Claude/GPT weekly", "percentLeft": percent_left},
    ]


def test_widget_rows_keep_their_own_clock_when_every_pool_is_unused():
    # Both slots are 5-hour blocks and every pool sits at 0%: a weekly row must
    # not borrow the 5-hour slot's clock just because the percents agree.
    # 4.5 h after updatedAt: a real clock. A reset of exactly updatedAt + 300 min on a
    # 0% window is CodexBar's placeholder and is dropped (test_codexbar_parse).
    five_hour = {"usedPercent": 0, "windowMinutes": 300, "resetsAt": "2026-10-18T06:54:46Z"}
    entry = {
        "provider": "antigravity",
        "updatedAt": "2026-10-18T02:24:48Z",
        "primary": dict(five_hour),
        "secondary": dict(five_hour),
        "usageRows": _antigravity_rows(100),
    }
    acc = _parse_widget_snapshot_entry(entry, age_seconds=1.0)[0]
    by_id = {w.window_id: w for w in acc.windows}
    assert len(acc.windows) == 4
    for weekly in ("antigravity-quota-summary-gemini-weekly", "antigravity-quota-summary-3p-weekly"):
        assert by_id[weekly].window_minutes == 10080
        assert by_id[weekly].resets_at is None
    for short in ("antigravity-quota-summary-gemini-5h", "antigravity-quota-summary-3p-5h"):
        assert by_id[short].window_minutes == 300
        assert by_id[short].resets_at == datetime(2026, 10, 18, 6, 54, 46, tzinfo=timezone.utc)


def test_widget_rows_borrow_only_their_own_pool_slot():
    # Both slots are weekly blocks at the same percent with different resets:
    # each weekly row takes its pool's slot, and the 5-hour rows take neither.
    entry = {
        "provider": "antigravity",
        "updatedAt": "2026-10-13T11:57:00Z",
        "primary": {"usedPercent": 100.0, "windowMinutes": 10080, "resetsAt": "2026-10-15T19:09:49Z"},
        "secondary": {"usedPercent": 100.0, "windowMinutes": 10080, "resetsAt": "2026-10-17T18:18:05Z"},
        "usageRows": _antigravity_rows(0.0),
    }
    acc = _parse_widget_snapshot_entry(entry, age_seconds=1.0)[0]
    by_id = {w.window_id: w for w in acc.windows}
    gemini_weekly = by_id["antigravity-quota-summary-gemini-weekly"]
    claude_weekly = by_id["antigravity-quota-summary-3p-weekly"]
    assert gemini_weekly.resets_at == datetime(2026, 10, 15, 19, 9, 49, tzinfo=timezone.utc)
    assert claude_weekly.resets_at == datetime(2026, 10, 17, 18, 18, 5, tzinfo=timezone.utc)
    assert gemini_weekly.window_minutes == claude_weekly.window_minutes == 10080
    for short in ("antigravity-quota-summary-gemini-5h", "antigravity-quota-summary-3p-5h"):
        assert by_id[short].window_minutes == 300
        assert by_id[short].resets_at is None

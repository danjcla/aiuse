from copy import deepcopy
from datetime import datetime, timedelta, timezone

from aiuse.analysis.ranking import _BAND_USE, _Pricing
from aiuse.analysis.use_or_lose import analyze_use_or_lose
from aiuse.config import DEFAULT_CONFIG
from aiuse.models import AccountUsage, QuotaWindow, Snapshot
from aiuse.report import _build_matrix_rows

NOW = datetime(2026, 12, 19, 16, tzinfo=timezone.utc)


def _window(label: str, used: float, minutes: int, hours_left: float) -> QuotaWindow:
    return QuotaWindow(label, used_percent=used, window_minutes=minutes, resets_at=NOW + timedelta(hours=hours_left))


def test_expiring_ultra_weekly_quota_outranks_cheaper_plans_with_days_left(monkeypatch):
    monkeypatch.setattr("aiuse.analysis.use_or_lose.utcnow", lambda: NOW)
    config = deepcopy(DEFAULT_CONFIG)
    config["analysis"]["learn_from_history"] = False
    config["plans"]["gemini"]["monthly_price"] = 199.99
    antigravity = AccountUsage(
        source="codexbar",
        provider="antigravity",
        windows=[_window("Gemini 5-hour", 2, 300, 4.25), _window("Gemini weekly", 80, 10080, 5 + 14 / 60)],
    )
    opencode = AccountUsage(
        source="opencode_go",
        provider="opencode-go",
        windows=[
            _window("OpenCode Go 5-hour", 0, 300, 5),
            _window("OpenCode Go weekly", 41, 10080, 30),
            _window("OpenCode Go monthly", 40, 43200, 307),
        ],
    )
    grok = AccountUsage(source="codexbar", provider="grok", windows=[_window("Grok weekly", 12, 10080, 108)])
    snapshot = Snapshot(NOW, [antigravity, opencode, grok])
    alerts = analyze_use_or_lose(snapshot, config)
    gemini_alerts = [(alert.kind, alert.window_label) for alert in alerts if alert.provider == "antigravity"]
    assert gemini_alerts == [("burn", "Gemini weekly")]
    rows = {row.service: row for row in _build_matrix_rows(alerts, snapshot, config)}
    gemini = rows["antigravity"]
    assert gemini.band == _BAND_USE
    assert gemini.queue_score is not None and 90 <= gemini.queue_score <= 94
    assert gemini.sort_key > rows["opencode-go"].sort_key
    assert gemini.sort_key > rows["grok"].sort_key

    antigravity.windows[-1].resets_at = NOW + timedelta(hours=12)
    assert any(alert.kind == "burn" for alert in analyze_use_or_lose(Snapshot(NOW, [antigravity]), config))
    antigravity.windows[-1].resets_at = NOW + timedelta(hours=18)
    assert not any(alert.kind == "burn" for alert in analyze_use_or_lose(Snapshot(NOW, [antigravity]), config))

    antigravity.windows[-1].resets_at = NOW + timedelta(hours=5, minutes=14)
    config["plans"]["gemini"]["monthly_price"] = 1
    assert not any(alert.kind == "burn" for alert in analyze_use_or_lose(Snapshot(NOW, [antigravity]), config))


def test_same_unused_value_accelerates_as_the_last_18_hours_run_down():
    pricing = _Pricing.from_config(DEFAULT_CONFIG)
    hours = (24, 18, 12, 6, 3, 0.1)
    values = [pricing.at_risk_usd("grok", None, 25, 10080, "Grok weekly", 0.2, h / 24) for h in hours]
    assert values[0] == values[1]
    slopes = [
        (right - left) / (before - after) for left, right, before, after in zip(values, values[1:], hours, hours[1:])
    ]
    assert 0.0 == slopes[0] < slopes[1] < slopes[2] < slopes[3] < slopes[4]

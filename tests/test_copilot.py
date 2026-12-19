from datetime import datetime, timezone
from typing import Any

import pytest

from aiuse.analysis.history import window_series_key
from aiuse.analysis.ranking import _Pricing
from aiuse.analysis.selfdescribe import available_pools, enrich_snapshot
from aiuse.collectors import copilot
from aiuse.collectors.base import CollectorError
from aiuse.collectors.runner import _select_and_cross_check
from aiuse.models import AccountUsage, QuotaWindow, Snapshot
from aiuse.report import render_clock_matrix

NOW = datetime(2026, 12, 19, 16, tzinfo=timezone.utc)
RESET = "2027-01-01T00:00:00+00:00"


def _collect(monkeypatch, usage: dict[str, Any], *, sku: str = "free_limited_copilot") -> list[AccountUsage]:
    monkeypatch.setattr(copilot, "which", lambda _: "gh")
    monkeypatch.setattr(copilot, "utcnow", lambda: NOW)

    def run(argv: list[str], *, timeout: float) -> dict[str, Any]:
        assert argv == ["gh", "api", "--hostname", "github.com", "copilot_internal/user"]
        assert timeout == 15
        return {
            "login": "example-user",
            "copilot_plan": "individual",
            "access_type_sku": sku,
            "quota_reset_date_utc": RESET,
            "quota_snapshots": usage,
        }

    monkeypatch.setattr(copilot, "run_json", run)
    return copilot.collect_copilot()


def test_free_chat_and_exhausted_completions_are_separate(monkeypatch):
    (account,) = _collect(
        monkeypatch,
        {
            "chat": {"token_based_billing": True, "entitlement": 200, "percent_remaining": 75},
            "completions": {"entitlement": 2000, "quota_remaining": 0},
            "premium_interactions": {"entitlement": 0, "has_quota": False, "percent_remaining": 0},
        },
    )
    assert account.plan == "Free"
    assert account.collected_at == NOW
    chat, completions = account.windows
    assert (chat.remaining_percent, chat.refill_capacity, chat.refill_capacity_unit) == (75, 200, "credits")
    assert (completions.remaining_percent, completions.refill_capacity) == (0, 2000)
    assert chat.resets_at == completions.resets_at == datetime.fromisoformat(RESET)
    series = {window_series_key("copilot", w.label, w.window_minutes, w.window_id) for w in account.windows}
    assert len(series) == 2

    snapshot = Snapshot(NOW, [account])
    cfg = {"plans": {"copilot": {"monthly_price": 10}}}
    assert (
        _Pricing.from_config(cfg).window_at_risk_usd("copilot", account.account, chat, NOW, reported_plan="Free") == 0
    )
    data = enrich_snapshot(snapshot.to_dict(), now=NOW, config=cfg)
    (reported,) = data["accounts"]
    assert reported["usable_now"] is True
    assert reported["monthly_price"] == 0
    assert reported["windows"][1]["quota_scope"] == "informational"
    (pool,) = available_pools(data)
    assert pool["binding_window"] == "GitHub Copilot Free chat credits"
    assert pool["headroom_percent"] == 75
    assert "0/2000 completions left" in render_clock_matrix([], snapshot=snapshot, width=140)


def test_completion_only_reading_is_visible_without_an_agent_pool(monkeypatch):
    accounts = _collect(
        monkeypatch,
        {
            "chat": {"entitlement": 0, "has_quota": False},
            "completions": {"entitlement": 2000, "remaining": 1500},
        },
    )
    snapshot = Snapshot(NOW, accounts)
    data = enrich_snapshot(snapshot.to_dict(), now=NOW)
    assert data["accounts"][0]["usable_now"] is False
    assert available_pools(data) == []
    assert "1500/2000 completions left" in render_clock_matrix([], snapshot=snapshot, width=140)


def test_free_collector_takes_precedence_over_a_monthly_premium_placeholder(monkeypatch):
    (free,) = _collect(monkeypatch, {"chat": {"entitlement": 50, "remaining": 30}})
    monkeypatch.setattr("aiuse.collectors.runner.utcnow", lambda: NOW)
    other = AccountUsage(
        provider="copilot",
        source="tokscale",
        account=free.account,
        windows=[QuotaWindow("GitHub Copilot premium requests", remaining_percent=0, window_minutes=43200)],
    )
    selected, checks = _select_and_cross_check([free, other], cswap_authoritative=False)
    assert selected == [free]
    assert selected[0].windows[0].label == "GitHub Copilot Free chat messages"
    assert selected[0].windows[0].remaining_percent == 60
    assert not any("differs by" in check.message for check in checks)


@pytest.mark.parametrize("meter", [{"unlimited": True}, {"has_quota": False}, {"entitlement": 0}])
def test_free_without_a_measurable_allowance_stays_quiet(monkeypatch, meter):
    assert _collect(monkeypatch, {"chat": meter, "completions": meter}) == []


def test_paid_plan_keeps_its_existing_sources(monkeypatch):
    assert _collect(monkeypatch, {"premium_interactions": {"percent_remaining": 70}}, sku="paid") == []


@pytest.mark.parametrize(
    "message",
    [
        "To get started with GitHub CLI, please run: gh auth login",
        "To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN environment variable.",
    ],
)
def test_missing_or_signed_out_cli_stays_quiet(monkeypatch, message):
    monkeypatch.setattr(copilot, "which", lambda _: None)
    assert copilot.collect_copilot() == []
    monkeypatch.setattr(copilot, "which", lambda _: "gh")

    def unauthenticated(*_args, **_kwargs):
        raise CollectorError(message)

    monkeypatch.setattr(copilot, "run_json", unauthenticated)
    assert copilot.collect_copilot() == []

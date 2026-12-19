"""Parse codexbar-shaped JSON without calling the binary."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aiuse.collectors.base import CollectorError
from aiuse.collectors.codexbar import (
    _apply_codex_credits_expiry,
    _from_row,
    _normalize_providers,
    _parse_enabled_providers,
    _query_providers,
)
from aiuse.models import BillingKind, QuotaWindow, infer_window_clock, utcnow

_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


def test_parse_clinepass_named_windows():
    acc = _from_row(
        {
            "provider": "clinepass",
            "source": "api",
            "usage": {
                "loginMethod": "API key",
                "primary": {"usedPercent": 4, "windowMinutes": 300, "resetsAt": "2026-08-19T22:00:00Z"},
                "secondary": {"usedPercent": 32, "windowMinutes": 10080, "resetsAt": "2026-08-23T22:00:00Z"},
                "tertiary": {"usedPercent": 16, "windowMinutes": 43200, "resetsAt": "2026-09-15T22:00:00Z"},
            },
        }
    )
    assert [window.label for window in acc.windows] == [
        "ClinePass 5-hour",
        "ClinePass weekly",
        "ClinePass monthly",
    ]
    assert acc.billing_kind == BillingKind.SUBSCRIPTION_WINDOW


def test_zai_no_coding_plan_error_reads_in_english_and_keeps_the_original():
    message = "Provider plugin script failed: z.ai quota API error: 当前用户不存在coding plan"
    acc = _from_row({"provider": "zai", "source": "api", "error": {"kind": "provider", "message": message}})
    assert acc.error == "z.ai: this account has no coding plan"
    assert acc.windows == []
    assert acc.notes == [f"provider message: {message}"]  # the provider's own text is kept
    assert acc.raw["error"]["message"] == message


def test_other_provider_errors_pass_through_unchanged():
    acc = _from_row({"provider": "zai", "source": "api", "error": {"kind": "provider", "message": "HTTP 500"}})
    assert acc.error == "HTTP 500"
    assert acc.notes == []
    other = _from_row({"provider": "grok", "error": {"message": "当前用户不存在coding plan"}})
    assert other.error == "当前用户不存在coding plan"  # the table is per provider


def test_parse_devin_daily_and_weekly_windows():
    acc = _from_row(
        {
            "provider": "devin",
            "source": "web",
            "usage": {
                "primary": {
                    "usedPercent": 0,
                    "windowMinutes": 1440,
                    "resetsAt": "2026-08-20T08:00:00Z",
                    "resetDescription": "Daily",
                },
                "secondary": {
                    "usedPercent": 0,
                    "windowMinutes": 10080,
                    "resetsAt": "2026-08-23T08:00:00Z",
                    "resetDescription": "Weekly",
                },
            },
        }
    )
    assert [window.label for window in acc.windows] == ["Devin daily", "Devin weekly"]
    assert acc.plan is None
    assert infer_window_clock(acc.windows[0]) == ("5h", False)
    assert infer_window_clock(acc.windows[1]) == ("weekly", False)
    assert infer_window_clock(QuotaWindow(label="Devin daily")) == ("5h", False)


def test_parse_zai_named_windows_drops_synthetic_account():
    acc = _from_row(
        {
            "provider": "zai",
            "source": "api",
            "account": "zai-codexbar-api-key",
            "usage": {
                "loginMethod": "lite",
                "primary": {"usedPercent": 0, "windowMinutes": 300, "resetDescription": "5-hour"},
                "secondary": {
                    "usedPercent": 0,
                    "windowMinutes": 10080,
                    "resetsAt": "2026-08-26T14:56:01Z",
                    "resetDescription": "1 week window",
                },
            },
        }
    )
    assert acc.account is None
    assert acc.plan == "lite"
    assert [window.label for window in acc.windows] == ["z.ai 5-hour", "z.ai weekly"]


def test_parse_copilot_style():
    row = {
        "provider": "copilot",
        "source": "api",
        "account": "example-user (Individual)",
        "usage": {
            "primary": {
                "usedPercent": 100,
                "resetsAt": "2026-08-01T00:00:00Z",
                "windowMinutes": 44640,
            },
            "secondary": {
                "usedPercent": 18.6,
                "resetsAt": "2026-08-01T00:00:00Z",
                "windowMinutes": 44640,
            },
            "loginMethod": "Individual",
            "accountEmail": "example-user (Individual)",
        },
    }
    acc = _from_row(row)
    assert acc.provider == "copilot"
    assert acc.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    # Completions/chat are dropped; CodexBar primary is premium requests.
    assert len(acc.windows) == 1
    assert acc.windows[0].remaining_percent == 0
    assert acc.windows[0].label == "GitHub Copilot premium requests"


def test_parse_error_row():
    row = {
        "provider": "claude",
        "source": "auto",
        "error": {"kind": "provider", "message": "No Claude session key"},
    }
    acc = _from_row(row)
    assert acc.error
    assert "Claude" in acc.error or "session" in acc.error


def test_parse_openrouter_prepaid():
    row = {
        "provider": "openrouter",
        "source": "api",
        "usage": {
            "loginMethod": "Balance: $18.90",
            "openRouterUsage": {
                "balance": 18.903002,
                "totalCredits": 20,
                "totalUsage": 1.096998,
                "usedPercent": 5.48,
            },
        },
    }
    acc = _from_row(row)
    assert acc.billing_kind == BillingKind.PREPAID_BALANCE
    assert acc.balance_usd is not None
    assert acc.balance_usd > 18


def test_parse_openrouter_balance_from_login_method_alone():
    """CodexBar API often ships only `Balance: $N` in loginMethod — no openRouterUsage."""
    row = {
        "provider": "openrouter",
        "source": "api",
        "usage": {
            "loginMethod": "Balance: $2.51",
            "primary": {"usedPercent": 0},
        },
    }
    acc = _from_row(row)
    assert acc.billing_kind == BillingKind.PREPAID_BALANCE
    assert acc.balance_usd == 2.51
    assert acc.plan == "Balance: $2.51"


def test_parse_openrouter_balance_from_credits_minus_usage():
    row = {
        "provider": "openrouter",
        "source": "api",
        "usage": {
            "openRouterUsage": {
                "totalCredits": 20,
                "totalUsage": 1.5,
            },
        },
    }
    acc = _from_row(row)
    assert acc.balance_usd == 18.5


def test_parse_named_extra_rate_windows_without_generic_duplicates():
    row = {
        "provider": "antigravity",
        "source": "app",
        "usage": {
            "extraRateWindows": [
                {
                    "title": "Gemini weekly",
                    "window": {
                        "usedPercent": 0,
                        "resetsAt": "2026-08-01T00:00:00Z",
                        "windowMinutes": 10080,
                    },
                },
                {
                    "title": "Claude/GPT weekly",
                    "window": {
                        "usedPercent": 75,
                        "resetsAt": "2026-07-25T00:00:00Z",
                        "windowMinutes": 10080,
                    },
                },
            ],
            # These are duplicate projections of the named windows above.
            "primary": {
                "usedPercent": 0,
                "resetsAt": "2026-08-01T00:00:00Z",
                "windowMinutes": 10080,
            },
            "secondary": {
                "usedPercent": 75,
                "resetsAt": "2026-07-25T00:00:00Z",
                "windowMinutes": 10080,
            },
        },
    }
    acc = _from_row(row)
    assert [window.label for window in acc.windows] == [
        "Gemini weekly",
        "Claude/GPT weekly",
    ]


def test_unknown_duration_is_not_guessed_from_reset_time():
    acc = _from_row(
        {
            "provider": "grok",
            "usage": {
                "primary": {
                    "usedPercent": 25,
                    "resetsAt": "2099-01-01T00:00:00Z",
                }
            },
        }
    )
    assert acc.windows[0].label == "Grok usage limit"


def test_zero_of_zero_is_not_reported_as_fully_unused():
    acc = _from_row(
        {
            "provider": "warp",
            "usage": {
                "primary": {
                    "usedPercent": 0,
                    "resetDescription": "0/0 credits",
                    "resetsAt": "2099-01-01T00:00:00Z",
                }
            },
        }
    )
    assert acc.windows[0].label == "Warp credits"
    assert acc.windows[0].remaining() == 0


def test_provider_selection_defaults_to_enabled_and_splits_csv():
    assert _normalize_providers("enabled") == [None]
    assert _normalize_providers("all") == [None]
    assert _normalize_providers(["all"]) == [None]
    assert _normalize_providers("both") == ["codex", "claude"]
    assert _normalize_providers(["both"]) == ["codex", "claude"]
    assert _normalize_providers("codex,copilot") == ["codex", "copilot"]


def test_openai_api_usage_is_payg_not_prepaid():
    # "openai" is in PREPAID_HINTS, but an explicit openAIAPIUsage blob means this
    # account is billed pay-as-you-go, not a prepaid balance that rolls over.
    acc = _from_row(
        {
            "provider": "openai",
            "usage": {"openAIAPIUsage": {"usedPercent": 12}},
        }
    )
    assert acc.billing_kind == BillingKind.PAYG_API


def test_prepaid_hint_provider_with_real_window_is_subscription_window():
    # A PREPAID_HINTS provider (e.g. "together") that reports a genuine rate-limit
    # window with a real reset time must still be flagged as use-or-lose eligible,
    # not silently treated as a non-urgent prepaid balance.
    acc = _from_row(
        {
            "provider": "together",
            "usage": {
                "primary": {
                    "usedPercent": 5,
                    "resetsAt": "2026-08-01T00:00:00Z",
                    "windowMinutes": 10080,
                }
            },
        }
    )
    assert acc.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert acc.windows[0].remaining() == 95


def test_idle_clinepass_plan_without_reset_times_is_subscription_window():
    # ClinePass omits resetsAt while a window is at 0%, so a fresh or idle plan has
    # no reset time on any window. It is still a subscription, not 'unknown'.
    acc = _from_row(
        {
            "provider": "clinepass",
            "usage": {
                "primary": {"usedPercent": 0, "windowMinutes": 300},
                "secondary": {"usedPercent": 0, "windowMinutes": 10080},
                "tertiary": {"usedPercent": 0, "windowMinutes": 43200},
            },
        }
    )
    assert acc.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert len(acc.windows) == 3


def test_unknown_provider_without_reset_times_stays_unknown():
    acc = _from_row(
        {
            "provider": "glama",
            "usage": {"primary": {"usedPercent": 0, "windowMinutes": 300}},
        }
    )
    assert acc.billing_kind == BillingKind.UNKNOWN


def test_dollar_rate_in_description_is_not_mistaken_for_a_balance():
    acc = _from_row(
        {
            "provider": "glama",
            "usage": {
                "primary": {
                    "usedPercent": 10,
                    "resetDescription": "Overage billed at $0.002/1K tokens, no fixed reset",
                }
            },
        }
    )
    assert acc.balance_usd is None


def test_unmapped_provider_windowminutes_bucketing_boundaries():
    weekly = _from_row({"provider": "codex", "usage": {"primary": {"usedPercent": 10, "windowMinutes": 500}}})
    assert weekly.windows[0].label == "Codex weekly quota (1)"

    monthly = _from_row({"provider": "codex", "usage": {"primary": {"usedPercent": 10, "windowMinutes": 44640}}})
    assert monthly.windows[0].label == "Codex monthly quota (1)"


def _codex_credits_window(acc):
    return next(w for w in acc.windows if w.window_id == "codex-api-credits")


def test_codex_openai_api_credits_window_exhausted_at_zero():
    acc = _from_row(
        {
            "provider": "codex",
            "source": "oauth",
            "usage": {"primary": {"usedPercent": 4, "windowMinutes": 10080}},
            "credits": {"remaining": 0.0},
        }
    )
    credits = _codex_credits_window(acc)
    assert credits.label == "OpenAI API credits"
    assert credits.remaining_percent == 0.0
    assert credits.reset_description == "↓ 0 credits · prepaid (no reset)"


def test_codex_api_credits_on_a_pro_plan_refill_monthly_not_no_reset():
    # ChatGPT Pro's "API subscription benefit" refills at plan renewal
    # (2026-12-19: a spent $200 Pro grant read as "prepaid (no reset)").
    acc = _from_row(
        {
            "provider": "codex",
            "source": "oauth",
            "usage": {"primary": {"usedPercent": 4, "windowMinutes": 10080}, "loginMethod": "Pro"},
            "credits": {"remaining": 0.0},
        }
    )
    assert _codex_credits_window(acc).reset_description == "↓ 0 credits · monthly grant, date unset"


def test_codex_limit_reset_count_is_not_called_credits():
    acc = _from_row(
        {
            "provider": "codex",
            "source": "oauth",
            "usage": {
                "primary": {"usedPercent": 4, "windowMinutes": 10080},
                "codexResetCredits": {"availableCount": 1},
            },
        }
    )
    assert "Codex limit resets: 1 available." in acc.notes


def test_codex_openai_api_credits_window_exhausted_when_negative():
    acc = _from_row(
        {
            "provider": "codex",
            "source": "oauth",
            "usage": {"primary": {"usedPercent": 4, "windowMinutes": 10080}},
            "credits": {"remaining": -0.10},
        }
    )
    credits = _codex_credits_window(acc)
    assert credits.remaining_percent == 0.0


def test_codex_openai_api_credits_window_unknown_without_balance():
    acc = _from_row(
        {
            "provider": "codex",
            "source": "oauth",
            "usage": {"primary": {"usedPercent": 4, "windowMinutes": 10080}},
            "credits": {"remaining": None},
        }
    )
    assert not any(w.window_id == "codex-api-credits" for w in acc.windows)
    assert len(acc.windows) == 1  # only the subscription window


def test_codex_openai_api_credits_window_unknown_percent_when_positive():
    acc = _from_row(
        {
            "provider": "codex",
            "source": "oauth",
            "usage": {"primary": {"usedPercent": 4, "windowMinutes": 10080}},
            "credits": {"remaining": 62.55},
        }
    )
    credits = _codex_credits_window(acc)
    assert credits.remaining_percent is None


def _codex_with_credits(remaining=62.55):
    return _from_row(
        {
            "provider": "codex",
            "source": "oauth",
            "account": "me@example.com",
            "usage": {"primary": {"usedPercent": 4, "windowMinutes": 10080}},
            "credits": {"remaining": remaining},
        }
    )


def test_codex_credits_expiry_from_config_gives_countdown():
    acc = _codex_with_credits()
    now = datetime(2026, 12, 5, tzinfo=UTC)
    config = {"credits": {"codex": {"expires_at": "2027-08-14"}}}
    _apply_codex_credits_expiry([acc], config, now=now)
    credits = _codex_credits_window(acc)
    assert credits.resets_at == datetime(2027, 8, 14, tzinfo=UTC)
    assert credits.reset_description == "↓ 62.55 credits · expire 2027-08-14"
    assert credits.reset_time_is_precise() is False  # date only: an estimate


def test_codex_credits_expiry_per_account_wins_over_shared():
    acc = _codex_with_credits()
    config = {
        "credits": {"codex": {"expires_at": "2027-08-14", "ME@example.com": {"expires_at": "2027-03-02T12:00:00Z"}}}
    }
    _apply_codex_credits_expiry([acc], config, now=datetime(2026, 12, 5, tzinfo=UTC))
    assert _codex_credits_window(acc).resets_at == datetime(2027, 3, 2, 12, tzinfo=UTC)


def test_codex_credits_expiry_ignored_when_unset_or_invalid():
    now = datetime(2026, 12, 5, tzinfo=UTC)
    for config in (None, {}, {"credits": {"codex": {"expires_at": "not a date"}}}):
        acc = _codex_with_credits()
        _apply_codex_credits_expiry([acc], config, now=now)
        assert _codex_credits_window(acc).resets_at is None


def test_codex_credits_past_expires_at_rolls_forward_by_months():
    # The configured date is a static anchor; once it passes, whole months are added.
    config = {"credits": {"codex": {"expires_at": "2026-12-16"}}}
    for now, want in (
        (datetime(2026, 12, 5, tzinfo=UTC), datetime(2026, 12, 16, tzinfo=UTC)),
        (datetime(2026, 12, 16, tzinfo=UTC), datetime(2027, 1, 16, tzinfo=UTC)),  # the instant itself is past
        (datetime(2027, 3, 20, 9, tzinfo=UTC), datetime(2027, 4, 16, tzinfo=UTC)),
        (datetime(2028, 1, 1, tzinfo=UTC), datetime(2028, 1, 16, tzinfo=UTC)),
    ):
        acc = _codex_with_credits()
        _apply_codex_credits_expiry([acc], config, now=now)
        credits = _codex_credits_window(acc)
        assert credits.resets_at == want
        assert credits.reset_description == f"↓ 62.55 credits · expire {want.date().isoformat()}"


def test_codex_credits_roll_forward_counts_from_the_anchor_not_the_clamped_day():
    config = {"credits": {"codex": {"expires_at": "2027-01-31"}}}
    acc = _codex_with_credits()
    _apply_codex_credits_expiry([acc], config, now=datetime(2027, 2, 1, tzinfo=UTC))
    assert _codex_credits_window(acc).resets_at == datetime(2027, 2, 28, tzinfo=UTC)
    acc = _codex_with_credits()
    _apply_codex_credits_expiry([acc], config, now=datetime(2027, 3, 1, tzinfo=UTC))
    assert _codex_credits_window(acc).resets_at == datetime(2027, 3, 31, tzinfo=UTC)


def test_codex_credits_roll_forward_keeps_time_of_day_and_honors_repeat_months():
    acc = _codex_with_credits()
    config = {"credits": {"codex": {"expires_at": "2026-12-16T14:30:00Z"}}}
    _apply_codex_credits_expiry([acc], config, now=datetime(2027, 1, 20, tzinfo=UTC))
    assert _codex_credits_window(acc).resets_at == datetime(2027, 2, 16, 14, 30, tzinfo=UTC)
    acc = _codex_with_credits()
    yearly = {"credits": {"codex": {"expires_at": "2026-08-14", "repeat_months": 12}}}
    _apply_codex_credits_expiry([acc], yearly, now=datetime(2026, 12, 5, tzinfo=UTC))
    assert _codex_credits_window(acc).resets_at == datetime(2027, 8, 14, tzinfo=UTC)


def test_codex_credits_one_off_past_date_is_noted_not_shown():
    now = datetime(2026, 12, 5, tzinfo=UTC)
    acc = _codex_with_credits()
    one_off = {"credits": {"codex": {"expires_at": "2026-01-01", "repeat_months": 0}}}
    _apply_codex_credits_expiry([acc], one_off, now=now)
    credits = _codex_credits_window(acc)
    assert credits.resets_at is None
    assert credits.reset_description is not None and credits.reset_description.endswith("prepaid (no reset)")
    assert any("has passed" in n for n in acc.notes)


def test_codex_credits_monthly_day_rolls_to_next_occurrence():
    config = {"credits": {"codex": {"monthly_day": 16}}}
    acc = _codex_with_credits()
    _apply_codex_credits_expiry([acc], config, now=datetime(2026, 12, 5, 15, tzinfo=UTC))
    assert _codex_credits_window(acc).resets_at == datetime(2026, 12, 16, tzinfo=UTC)
    # On and after the day itself it moves to next month, across the year end too.
    acc = _codex_with_credits()
    _apply_codex_credits_expiry([acc], config, now=datetime(2026, 12, 16, 0, 0, 1, tzinfo=UTC))
    assert _codex_credits_window(acc).resets_at == datetime(2027, 1, 16, tzinfo=UTC)


def test_codex_credits_monthly_day_clamps_to_short_month_and_rejects_bad_values():
    acc = _codex_with_credits()
    _apply_codex_credits_expiry(
        [acc], {"credits": {"codex": {"monthly_day": 31}}}, now=datetime(2027, 2, 5, tzinfo=UTC)
    )
    assert _codex_credits_window(acc).resets_at == datetime(2027, 2, 28, tzinfo=UTC)
    for bad in (0, 32, "16", True, 1.5):
        acc = _codex_with_credits()
        _apply_codex_credits_expiry(
            [acc], {"credits": {"codex": {"monthly_day": bad}}}, now=datetime(2026, 12, 5, tzinfo=UTC)
        )
        assert _codex_credits_window(acc).resets_at is None


def test_codex_credits_future_expires_at_beats_monthly_day():
    acc = _codex_with_credits()
    both = {"credits": {"codex": {"expires_at": "2027-08-14", "monthly_day": 16}}}
    _apply_codex_credits_expiry([acc], both, now=datetime(2026, 12, 5, tzinfo=UTC))
    assert _codex_credits_window(acc).resets_at == datetime(2027, 8, 14, tzinfo=UTC)


def test_parse_enabled_providers_filters_to_enabled_true():
    # Shape matches `codexbar config providers --format json`.
    payload = [
        {"provider": "codex", "enabled": True, "defaultEnabled": True, "displayName": "Codex"},
        {"provider": "openai", "enabled": False, "defaultEnabled": False, "displayName": "OpenAI"},
        {"provider": "claude", "enabled": True, "defaultEnabled": False, "displayName": "Claude"},
    ]
    assert _parse_enabled_providers(payload) == ["codex", "claude"]


def test_parse_enabled_providers_returns_none_for_unexpected_shapes():
    assert _parse_enabled_providers({"not": "a list"}) is None
    assert _parse_enabled_providers([]) is None
    assert _parse_enabled_providers([{"provider": "codex", "enabled": False}]) is None


def test_disabled_known_query_ids_pick_one_spelling_per_aiuse_provider():
    from aiuse.collectors.codexbar import _disabled_known_query_ids

    payload = [
        {"provider": "codex", "enabled": True},
        {"provider": "opencode", "enabled": False},
        {"provider": "opencodego", "enabled": False},
        {"provider": "gemini", "enabled": False},
        {"provider": "openai", "enabled": False},
        {"provider": "deepseek", "enabled": False},
        {"provider": "alibaba", "enabled": False},
        {"provider": "alibabatokenplan", "enabled": False},
    ]
    assert _disabled_known_query_ids(payload, already=set(), skip=frozenset()) == [
        "alibaba",
        "deepseek",
        "opencodego",
        "openai",  # Pi API billing is now a supported independent service.
    ]
    assert _disabled_known_query_ids(payload, already={"opencode-go"}, skip=frozenset({"deepseek"})) == [
        "alibaba",
        "openai",
    ]


def test_providers_all_does_not_query_codexbar_disabled_providers(monkeypatch):
    usage_providers: list[str] = []

    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        if "config" in argv:
            return [
                {"provider": "codex", "enabled": True},
                {"provider": "opencodego", "enabled": False},
            ]
        provider = argv[argv.index("--provider") + 1]
        usage_providers.append(provider)
        return [{"provider": provider, "usage": {"primary": {"usedPercent": 1, "windowMinutes": 300}}}]

    monkeypatch.setattr("aiuse.collectors.codexbar.which", lambda _cmd: "/usr/bin/codexbar")
    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)
    from aiuse.collectors.codexbar import collect_codexbar

    accounts = collect_codexbar(providers="all", timeout_backoff=None)
    assert usage_providers == ["codex"]
    assert {account.provider for account in accounts} == {"codex"}


def test_query_providers_merges_results_in_deterministic_order(monkeypatch):
    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        provider = argv[argv.index("--provider") + 1]
        if provider == "cursor":
            raise CollectorError("session expired")
        return [{"provider": provider, "usage": {"primary": {"usedPercent": 1}}}]

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    results = _query_providers(["codex", "cursor", "claude"])

    assert [provider for provider, _ in results] == ["codex", "cursor", "claude"]
    codex_outcome = results[0][1]
    assert isinstance(codex_outcome, list)
    assert codex_outcome[0]["provider"] == "codex"
    cursor_outcome = results[1][1]
    assert isinstance(cursor_outcome, CollectorError)
    assert "session expired" in str(cursor_outcome)


def test_collect_codexbar_discovers_and_queries_enabled_providers_individually(monkeypatch):
    calls = []

    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        calls.append(list(argv))
        if "config" in argv:
            return [
                {"provider": "codex", "enabled": True},
                {"provider": "claude", "enabled": True},
                {"provider": "openai", "enabled": False},
            ]
        provider = argv[argv.index("--provider") + 1]
        return [{"provider": provider, "usage": {"primary": {"usedPercent": 1}}}]

    monkeypatch.setattr("aiuse.collectors.codexbar.which", lambda _cmd: "/usr/bin/codexbar")
    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    from aiuse.collectors.codexbar import collect_codexbar

    accounts = collect_codexbar()

    assert {account.provider for account in accounts} == {"codex", "claude"}
    # The bundled no-`--provider` call is never made once discovery succeeds.
    assert all("--provider" in call for call in calls if call[:2] == ["codexbar", "usage"])


def test_one_slow_or_hanging_provider_does_not_delay_the_others(monkeypatch):
    all_queries_started = threading.Barrier(4)

    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        provider = argv[argv.index("--provider") + 1]
        # A sequential implementation cannot get all four calls to this point;
        # the barrier tests actual overlap without relying on scheduler timing.
        all_queries_started.wait(timeout=1.0)
        return [{"provider": provider, "usage": {}}]

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    results = _query_providers(["codex", "claude", "grok", "cursor"])

    assert all_queries_started.n_waiting == 0
    assert all_queries_started.broken is False
    outcomes = dict(results)
    assert outcomes["codex"][0]["provider"] == "codex"
    assert outcomes["claude"][0]["provider"] == "claude"
    assert outcomes["grok"][0]["provider"] == "grok"
    assert outcomes["cursor"][0]["provider"] == "cursor"


def test_duplicate_providers_are_queried_once_not_raced(monkeypatch):
    call_count = {"codex": 0}

    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        provider = argv[argv.index("--provider") + 1]
        if provider == "codex":
            call_count["codex"] += 1
        return [{"provider": provider, "usage": {}}]

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    results = _query_providers(["codex", "codex", "claude"])

    assert [provider for provider, _ in results] == ["codex", "claude"]
    assert call_count["codex"] == 1


def test_non_collector_error_from_one_provider_does_not_abort_the_batch(monkeypatch):
    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        provider = argv[argv.index("--provider") + 1]
        if provider == "claude":
            raise ValueError("unexpected non-CollectorError failure")
        return [{"provider": provider, "usage": {}}]

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    results = _query_providers(["codex", "claude", "grok"])

    outcomes = dict(results)
    assert outcomes["codex"][0]["provider"] == "codex"
    assert outcomes["grok"][0]["provider"] == "grok"
    assert isinstance(outcomes["claude"], CollectorError)
    assert "unexpected non-CollectorError failure" in str(outcomes["claude"])


def test_discovery_failure_via_non_collector_error_falls_back_gracefully(monkeypatch):
    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        if "config" in argv:
            raise ValueError("codexbar config providers exploded")
        return [{"provider": "codex", "usage": {}}]

    monkeypatch.setattr("aiuse.collectors.codexbar.which", lambda _cmd: "/usr/bin/codexbar")
    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    from aiuse.collectors.codexbar import collect_codexbar

    accounts = collect_codexbar()

    # Falls back to the bundled no-`--provider` call instead of raising.
    assert {account.provider for account in accounts} == {"codex"}


def test_single_discovered_provider_uses_configured_timeout(monkeypatch):
    captured_timeouts = []

    def fake_run_json(argv, *, timeout=45.0, allow_empty=False):
        if "config" in argv:
            return [{"provider": "openrouter", "enabled": True}]
        captured_timeouts.append(timeout)
        return [{"provider": "openrouter", "usage": {}}]

    monkeypatch.setattr("aiuse.collectors.codexbar.which", lambda _cmd: "/usr/bin/codexbar")
    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    from aiuse.collectors.codexbar import collect_codexbar

    collect_codexbar(timeout=45.0, discovery_timeout=45.0)

    assert captured_timeouts == [45.0]


def test_unnamed_same_duration_slots_keep_distinct_labels():
    from aiuse.collectors.codexbar import _from_row

    row = {
        "provider": "mystery",
        "enabled": True,
        "usage": {
            "primary": {
                "usedPercent": 10,
                "windowMinutes": 300,
                "resetsAt": "2099-01-01T00:00:00Z",
            },
            "secondary": {
                "usedPercent": 40,
                "windowMinutes": 300,
                "resetsAt": "2099-01-01T01:00:00Z",
            },
        },
    }
    account = _from_row(row)
    assert len(account.windows) == 2
    labels = [w.label for w in account.windows]
    assert labels[0] != labels[1]
    assert "(1)" in labels[0]
    assert "(2)" in labels[1]


def test_opencodego_prefers_web_source(monkeypatch):
    calls: list[list[str]] = []

    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        calls.append(list(argv))
        assert "--source" in argv and argv[argv.index("--source") + 1] == "web"
        return [
            {
                "provider": "opencodego",
                "source": "web",
                "usage": {
                    "primary": {"usedPercent": 0, "windowMinutes": 300, "resetsAt": "2099-01-01T00:00:00Z"},
                    "secondary": {"usedPercent": 16, "windowMinutes": 10080, "resetsAt": "2099-01-08T00:00:00Z"},
                    "tertiary": {"usedPercent": 100, "windowMinutes": 43200, "resetsAt": "2099-02-01T00:00:00Z"},
                    "providerCost": {
                        "used": 1.25,
                        "limit": 0,
                        "period": "Zen balance",
                        "currencyCode": "USD",
                    },
                },
            }
        ]

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    from aiuse.collectors.codexbar import _from_row, _opencode_zen_from_row, _query_provider

    outcome = _query_provider("opencodego")
    assert isinstance(outcome, list)
    assert outcome[0]["source"] == "web"
    assert len(calls) == 1
    assert calls[0][-2:] == ["--source", "web"]

    account = _from_row(outcome[0])
    monthly = next(w for w in account.windows if "monthly" in w.label.lower())
    assert monthly.remaining_percent == 0.0
    assert account.balance_usd is None
    zen = _opencode_zen_from_row(outcome[0])
    assert zen is not None
    assert zen.provider == "opencode-zen"
    assert zen.billing_kind == BillingKind.PREPAID_BALANCE
    assert zen.balance_usd == 1.25


def test_opencodego_web_miss_does_not_rescan_local(monkeypatch):
    calls: list[list[str]] = []

    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        calls.append(list(argv))
        return [
            {
                "provider": "opencodego",
                "source": "web",
                "error": {"kind": "provider", "message": "missing cookie"},
            }
        ]

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    from aiuse.collectors.codexbar import _query_provider

    assert _query_provider("opencodego") == []
    assert len(calls) == 1
    assert calls[0][-2:] == ["--source", "web"]


def test_opencodego_web_timeout_does_not_start_a_second_scan(monkeypatch):
    calls: list[list[str]] = []

    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        calls.append((list(argv), timeout))
        raise CollectorTimeout(f"timed out after {timeout}s")

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    from aiuse.collectors.base import CollectorTimeout
    from aiuse.collectors.codexbar import _query_provider

    outcome = _query_provider("opencodego", timeout=60)
    assert isinstance(outcome, CollectorTimeout)
    assert len(calls) == 1
    assert calls[0][0][-2:] == ["--source", "web"]
    assert calls[0][1] == 60


def test_opencodego_local_plus_web_source_is_still_a_local_estimate():
    from aiuse.collectors.codexbar import _from_row

    account = _from_row(
        {
            "provider": "opencodego",
            "source": "local+web",
            "usage": {
                "tertiary": {"usedPercent": 1.9, "windowMinutes": 43200, "resetsAt": "2099-02-01T00:00:00Z"},
            },
        }
    )
    assert any("local estimate" in note for note in account.notes)


def test_usable_usage_payload_rejects_error_only_rows():
    from aiuse.collectors.base import CollectorError
    from aiuse.collectors.codexbar import _usable_usage_payload

    assert _usable_usage_payload(CollectorError("boom")) is False
    assert _usable_usage_payload([{"provider": "opencodego", "error": {"message": "x"}}]) is False
    assert _usable_usage_payload([{"provider": "opencodego", "usage": {"primary": {"usedPercent": 1}}}]) is True


def test_dollar_in_reset_description_does_not_flip_subscription_billing():
    from aiuse.collectors.codexbar import _from_row
    from aiuse.models import BillingKind

    row = {
        "provider": "codex",
        "enabled": True,
        "usage": {
            "primary": {
                "usedPercent": 10,
                "windowMinutes": 10080,
                "resetsAt": "2099-01-01T00:00:00Z",
                "resetDescription": "Resets soon — plan was $20/mo",
            }
        },
    }
    account = _from_row(row)
    assert account.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert len(account.windows) == 1


def test_parse_cursor_included_auto_other_models_and_ondemand():
    row = {
        "provider": "cursor",
        "source": "web",
        "usage": {
            "primary": {
                "usedPercent": 61.35942028985507,
                "resetsAt": "2026-08-02T23:22:27Z",
                "windowMinutes": 44640,
                "resetDescription": "Resets Aug 2 at 7:22PM",
            },
            "secondary": {
                "usedPercent": 54.89333333333334,
                "resetsAt": "2026-08-02T23:22:27Z",
                "windowMinutes": 44640,
            },
            "tertiary": {
                "usedPercent": 100,
                "resetsAt": "2026-08-02T23:22:27Z",
                "windowMinutes": 44640,
            },
            "providerCost": {
                "period": "Monthly",
                "resetsAt": "2026-08-02T23:22:27Z",
                "limit": 2,
                "currencyCode": "USD",
                "used": 1.47,
            },
            "loginMethod": "Cursor Pro",
            "accountEmail": "djbclark@gmail.com",
        },
    }
    acc = _from_row(row)
    assert acc.provider == "cursor"
    assert acc.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert [w.label for w in acc.windows] == [
        "total",
        "auto",
        "third-party",
        "on-demand",
    ]
    assert all(w.resets_at is not None for w in acc.windows)
    assert abs((acc.windows[0].remaining_percent or 0) - (100 - 61.35942028985507)) < 0.01
    assert acc.windows[2].remaining_percent == 0
    assert acc.usage_credits is not None
    assert acc.usage_credits.used == 1.47
    assert acc.usage_credits.limit == 2
    assert abs((acc.usage_credits.remaining or 0) - 0.53) < 0.001
    assert any("On-demand" in n for n in acc.notes)

    # Parse → use-or-lose: monthly windows, not prepaid inventory.
    from aiuse.analysis.use_or_lose import analyze_use_or_lose
    from aiuse.models import Snapshot

    future = datetime.now(UTC) + timedelta(days=9)
    for window in acc.windows:
        window.resets_at = future
    snap = Snapshot(collected_at=datetime.now(UTC), accounts=[acc])
    cfg = {
        "analysis": {
            "scoring_mode": "pace",
            "learn_from_history": False,
            "provider_overrides": {"cursor": {"shared_allotment": True}},
            "pace": {"waste_alert_fraction": 0.30, "min_elapsed_fraction": 0.15},
        },
        "plans": {},
    }
    alerts = analyze_use_or_lose(snap, cfg)
    # Third Party is a breakdown row (window_id tertiary), not its own scored pool.
    assert not [a for a in alerts if a.window_label == "third-party"]
    assert all(a.kind != "prepaid" for a in alerts)
    on_demand = [w for w in acc.windows if w.window_id == "on-demand"]
    assert len(on_demand) == 1
    assert on_demand[0].label == "on-demand"
    assert all(w.window_id in ("primary", "secondary", "tertiary", "on-demand") for w in acc.windows[:4])


def test_antigravity_unnamed_slots_get_the_same_pool_names_as_titled_windows():
    """CodexBar reports antigravity two ways; both must land on one identity.

    With `extraRateWindows` the windows arrive titled ("Gemini 5-hour"). With
    only primary/secondary they used to arrive as "quota 1/2 (name not supplied
    by CodexBar)", which forked the same subscription: pool splitting saw no
    Gemini/Claude-GPT pools and history keyed a second, unmatchable series.
    """
    from datetime import timedelta

    from aiuse.models import utcnow

    now = utcnow()
    row = {
        "provider": "antigravity",
        "source": "cli",
        "account": "user@example.com",
        "usage": {
            # No windowMinutes and no titles — the shape that used to break.
            "primary": {"usedPercent": 1.0, "resetsAt": (now + timedelta(hours=4)).isoformat()},
            "secondary": {"usedPercent": 0.0, "resetsAt": (now + timedelta(hours=5)).isoformat()},
        },
    }
    acc = _from_row(row)
    assert acc is not None
    labels = [w.label for w in acc.windows]
    assert labels == ["Gemini 5-hour", "Claude/GPT 5-hour"]


def test_antigravity_named_and_unnamed_shapes_split_into_the_same_pools():
    from datetime import timedelta

    from aiuse.analysis.pace import independent_pool_key, partition_independent_pools
    from aiuse.models import utcnow

    now = utcnow()
    unnamed = _from_row(
        {
            "provider": "antigravity",
            "source": "cli",
            "account": "user@example.com",
            "usage": {
                "primary": {"usedPercent": 1.0, "resetsAt": (now + timedelta(hours=4)).isoformat()},
                "secondary": {"usedPercent": 0.0, "resetsAt": (now + timedelta(hours=5)).isoformat()},
            },
        }
    )
    assert unnamed is not None
    # Two hard-separated pools, exactly as the titled shape produces.
    assert [independent_pool_key(w.label) for w in unnamed.windows] == ["gemini", "claude_gpt"]
    assert len(partition_independent_pools(unnamed.windows)) == 2


def test_antigravity_slot_label_falls_back_when_reset_is_absent():
    """No duration and no reset: keep the pool name, drop the invented suffix."""
    from aiuse.collectors.codexbar import _slot_label

    assert _slot_label("antigravity", 1, {}) == "Gemini"
    # A slot beyond the known pools keeps the generic fallback. Antigravity is a
    # subscription, so an empty slot is unnamed data — never a "prepaid balance".
    assert _slot_label("antigravity", 3, {}) == "Google AI / Antigravity quota 3"


def test_prepaid_providers_report_a_balance_not_an_unnamed_quota():
    """deepseek/openrouter send credit, not a window — say so, and stop blaming CodexBar.

    These arrive every collection with no windowMinutes, no resetsAt, a balance
    in `reset_description` and a meaningless used=0/remaining=100, and used to
    render as `Deepseek quota 1 (name not supplied by CodexBar)` in `ai --json`.
    """
    from aiuse.collectors.codexbar import _slot_label

    assert _slot_label("deepseek", 1, {}) == "DeepSeek prepaid balance"
    assert _slot_label("openrouter", 1, {}) == "OpenRouter prepaid balance"
    # The old label is gone entirely, for every provider.
    assert "name not supplied" not in _slot_label("deepseek", 1, {})
    assert "name not supplied" not in _slot_label("somevendor", 2, {})

    # A prepaid provider that *does* report a real recurring window is still
    # named by its period — the balance wording is only for the no-window case.
    assert _slot_label("deepseek", 1, {"windowMinutes": 300}) == "DeepSeek 5-hour quota (1)"


def test_slot_label_names_a_window_by_its_reset_when_duration_is_missing():
    """CodexBar routinely omits windowMinutes; the reset distance still names the period."""
    from datetime import timedelta

    from aiuse.collectors.codexbar import _slot_label
    from aiuse.models import utcnow

    in_three_hours = (utcnow() + timedelta(hours=3)).isoformat()
    in_five_days = (utcnow() + timedelta(days=5)).isoformat()
    assert _slot_label("somevendor", 1, {"resetsAt": in_three_hours}) == "Somevendor 5-hour quota (1)"
    assert _slot_label("somevendor", 1, {"resetsAt": in_five_days}) == "Somevendor weekly quota (1)"


def test_collect_codexbar_never_queries_disabled_services(monkeypatch):
    queried = []

    def fake_run_json(argv, *, timeout=90.0, allow_empty=False):
        if "config" in argv:
            return [
                {"provider": "codex", "enabled": True},
                {"provider": "alibaba", "enabled": True},
                {"provider": "alibabatokenplan", "enabled": True},
            ]
        provider = argv[argv.index("--provider") + 1]
        queried.append(provider)
        return [{"provider": provider, "usage": {"primary": {"usedPercent": 1}}}]

    monkeypatch.setattr("aiuse.collectors.codexbar.which", lambda _cmd: "/usr/bin/codexbar")
    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", fake_run_json)

    from aiuse.collectors.codexbar import collect_codexbar

    accounts = collect_codexbar(skip_providers=frozenset({"alibaba", "alibabatokenplan"}))

    assert queried == ["codex"]
    assert {account.provider for account in accounts} == {"codex"}


def test_parse_cursor_web_fixture_pools_and_ondemand():
    from aiuse.analysis.pace import CURSOR_GROK_BOT_WINDOW_ID, partition_independent_pools, pool_key_for_window

    row = json.loads((_FIXTURE_DIR / "codexbar_cursor_web.json").read_text(encoding="utf-8"))[0]
    acc = _from_row(row)
    assert acc.provider == "cursor"
    by_id = {w.window_id: w for w in acc.windows}
    assert by_id["primary"].label == "total"
    assert abs(by_id["primary"].used_percent - 9.331160896130346) < 0.001
    assert by_id["primary"].resets_at == datetime.fromisoformat("2026-11-10T00:46:08+00:00")
    assert by_id["secondary"].label == "auto"
    assert abs(by_id["secondary"].used_percent - 9.270833333333334) < 0.001
    assert by_id["tertiary"].label == "third-party"
    assert abs(by_id["tertiary"].used_percent - 11.963636363636363) < 0.001
    grok = next(w for w in acc.windows if w.window_id == CURSOR_GROK_BOT_WINDOW_ID)
    assert grok.label == "grok-bot"
    assert abs(grok.used_percent - 28.458438) < 0.001
    assert grok.window_minutes == 10080
    assert grok.resets_at == datetime.fromisoformat("2026-10-17T21:57:39+00:00")
    assert pool_key_for_window(grok) == "cursor_grok_bot"
    pools = partition_independent_pools(acc.windows)
    pool_keys = {pool_key_for_window(w) for pool in pools for w in pool}
    assert "cursor_grok_bot" in pool_keys
    assert pool_key_for_window(by_id["primary"]) == "cursor_total"
    assert pool_key_for_window(by_id["secondary"]) == "cursor_auto"
    assert pool_key_for_window(by_id["tertiary"]) == "cursor_third_party"
    assert acc.usage_credits is not None
    assert acc.usage_credits.used == 0
    assert acc.usage_credits.limit == 2
    on_demand = by_id["on-demand"]
    assert on_demand.label == "on-demand"
    assert on_demand.used_percent == 0.0


def test_cursor_grok_bot_matches_on_id_not_title():
    from aiuse.analysis.pace import CURSOR_GROK_BOT_WINDOW_ID, pool_key_for_window

    row = json.loads((_FIXTURE_DIR / "codexbar_cursor_web.json").read_text(encoding="utf-8"))[0]
    row["usage"]["extraRateWindows"][0]["title"] = "Renamed By Cursor UI"
    acc = _from_row(row)
    grok = next(w for w in acc.windows if w.window_id == CURSOR_GROK_BOT_WINDOW_ID)
    assert grok.label == "grok-bot"
    assert pool_key_for_window(grok) == "cursor_grok_bot"


def test_providers_filter_skips_clinepass_collector(monkeypatch):
    from aiuse.collectors.runner import run_collectors

    clinepass_ran: list[bool] = []

    def fake_clinepass(**_kw):
        clinepass_ran.append(True)
        return []

    monkeypatch.setattr("aiuse.collectors.runner.collect_clinepass", fake_clinepass)
    monkeypatch.setattr("aiuse.collectors.runner.collect_codexbar", lambda **_kw: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_caut", lambda **_kw: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_caam", lambda **_kw: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_openusage_ai", lambda **_kw: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_openusage_sh", lambda **_kw: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_tokscale", lambda **_kw: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_acp", lambda **_kw: [])

    rfab_ran: list[bool] = []

    def fake_rfab(**_kw):
        rfab_ran.append(True)
        return []

    monkeypatch.setattr("aiuse.collectors.runner.collect_rfab", fake_rfab)
    monkeypatch.setattr("aiuse.collectors.runner.collect_hermes", lambda **_kw: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_paseo", lambda **_kw: [])

    run_collectors({"collectors": {"codexbar": {"providers": "cursor"}, "clinepass": {"enabled": True}}})
    assert clinepass_ran == []
    assert rfab_ran == []


def test_generate_config_includes_collectors_section(monkeypatch, tmp_path):
    from aiuse.config import KNOWN_COLLECTOR_KEYS, generate_user_config

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    result = generate_user_config()
    path = Path(result["created"][0])
    text = path.read_text(encoding="utf-8")
    assert "[collectors]\n" not in text
    for name in KNOWN_COLLECTOR_KEYS:
        assert f"[collectors.{name}]" in text, name
    codexbar = text.split("[collectors.codexbar]", 1)[1].split("[collectors.", 1)[0]
    assert "enabled = true" in codexbar
    assert 'providers = "enabled"' in codexbar
    clinepass = text.split("[collectors.clinepass]", 1)[1].split("[collectors.", 1)[0]
    assert "enabled = true" in clinepass
    grok_billing = text.split("[collectors.grok_billing]", 1)[1].split("[collectors.", 1)[0]
    assert "enabled = false" in grok_billing


def test_cursor_matrix_total_scope_label():
    from aiuse.models import Snapshot
    from aiuse.report import render_clock_matrix

    row = json.loads((_FIXTURE_DIR / "codexbar_cursor_web.json").read_text(encoding="utf-8"))[0]
    acc = _from_row(row)
    snap = Snapshot(collected_at=datetime.now(UTC), accounts=[acc])
    hidden = render_clock_matrix([], snapshot=snap, color=False, width=160)
    hidden_rows = [line for line in hidden.splitlines() if line.split() and line.split()[0] in {"slow", "mid", "use"}]
    assert not any(" total " in f" {line} " for line in hidden_rows)
    shown = render_clock_matrix(
        [],
        snapshot=snap,
        color=False,
        width=160,
        config={"analysis": {"show_total_rows": True}},
    )
    total_line = next(line for line in shown.splitlines() if " total " in f" {line} ")
    assert " total " in total_line


def test_cursor_json_ondemand_usd_and_window_ids():
    from aiuse.analysis.selfdescribe import enrich_snapshot

    row = json.loads((_FIXTURE_DIR / "codexbar_cursor_web.json").read_text(encoding="utf-8"))[0]
    acc = _from_row(row)
    payload = enrich_snapshot(
        {
            "collected_at": datetime.now(UTC).isoformat(),
            "accounts": [acc.to_dict()],
        }
    )
    account = payload["accounts"][0]
    uc = account["usage_credits"]
    assert uc["used"] == 0
    assert uc["limit"] == 2
    assert uc["currency"] == "USD"
    assert uc["resets_at"] == "2026-11-10T00:46:08+00:00"
    by_id = {w["window_id"]: w for w in account["windows"]}
    assert set(by_id) >= {"primary", "secondary", "tertiary", "on-demand"}
    for window in account["windows"]:
        assert window.get("window_id")
        assert window.get("resets_at")
    on_demand = by_id["on-demand"]
    assert on_demand["used"] == 0
    assert on_demand["limit"] == 2
    assert on_demand["currency"] == "USD"
    assert on_demand["refill_capacity"] == 2
    assert on_demand["refill_capacity_unit"] == "usd"


def _codex_usage_body() -> bytes:
    return json.dumps(
        [
            {
                "provider": "codex",
                "source": "oauth",
                "usage": {
                    "primary": {
                        "usedPercent": 10,
                        "windowMinutes": 10080,
                        "resetsAt": "2026-11-04T15:00:00Z",
                    }
                },
            }
        ]
    ).encode()


def test_usage_query_params_map_cli_flags_onto_the_http_server():
    from aiuse.collectors.codexbar import _usage_query_params

    argv = ["codexbar", "usage", "--format", "json", "--provider", "opencodego", "--source", "web", "--all-accounts"]
    assert _usage_query_params(argv) == [("provider", "opencodego"), ("source", "web"), ("allAccounts", "true")]


def test_http_server_supplies_usage_and_sends_the_bearer_token(monkeypatch):
    from aiuse.collectors.codexbar import collect_codexbar

    def run_json(argv, timeout):  # noqa: ARG001
        raise AssertionError(argv)

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", run_json)
    monkeypatch.setattr("aiuse.collectors.codexbar.which", lambda _name: "/usr/bin/codexbar")

    seen: list[tuple[str, list[tuple[str, str]] | None, str | None]] = []

    def http_get(client, path, *, timeout, params=None):  # noqa: ARG001
        seen.append((path, params, client.token))
        if path == "/health":
            return 200, b'{"status":"ok","version":"0.82.0"}'
        return 200, _codex_usage_body()

    monkeypatch.setattr("aiuse.collectors.codexbar._http_get", http_get)

    def snapshot(*_args, **_kwargs):
        raise AssertionError("widget snapshot")

    monkeypatch.setattr("aiuse.collectors.codexbar._read_widget_snapshot", snapshot)
    rows = collect_codexbar(
        providers=["codex"],
        use_cache=True,
        timeout_backoff=None,
        http_url="http://127.0.0.1:10546/",
        http_token="server-token",
    )

    assert [row.provider for row in rows] == ["codex"]
    usage = [item for item in seen if item[0] == "/usage"]
    assert usage == [("/usage", [("provider", "codex")], "server-token")]


def test_http_server_error_row_falls_back_to_widget_snapshot(monkeypatch):
    from aiuse.collectors.codexbar import collect_codexbar
    from aiuse.models import AccountUsage, BillingKind, QuotaWindow

    monkeypatch.setattr("aiuse.collectors.codexbar.which", lambda _name: "/usr/bin/codexbar")

    def http_get(client, path, *, timeout, params=None):  # noqa: ARG001
        if path == "/health":
            return 200, b'{"status":"ok","version":"0.84.1"}'
        return 200, json.dumps(
            [
                {
                    "provider": "grok",
                    "source": "auto",
                    "error": {
                        "code": 1,
                        "kind": "provider",
                        "message": "Grok web billing requires a signed-in grok.com browser session or `grok login`.",
                    },
                }
            ]
        ).encode()

    monkeypatch.setattr("aiuse.collectors.codexbar._http_get", http_get)

    snapshot_row = AccountUsage(
        source="codexbar",
        provider="grok",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok usage limit", used_percent=42.0, window_id="primary")],
    )
    monkeypatch.setattr("aiuse.collectors.codexbar._read_widget_snapshot", lambda **_kw: [snapshot_row])

    rows = collect_codexbar(
        providers=["grok"],
        use_cache=True,
        timeout_backoff=None,
        http_url="http://127.0.0.1:10546/",
        http_token="server-token",
    )

    assert len(rows) == 1
    assert rows[0].provider == "grok"
    assert rows[0].error is None
    assert rows[0].windows[0].used_percent == 42.0


def test_http_server_down_falls_back_to_the_cli(monkeypatch):
    from urllib.error import URLError

    from aiuse.collectors.codexbar import collect_codexbar

    def http_get(client, path, *, timeout, params=None):  # noqa: ARG001
        raise URLError("connection refused")

    monkeypatch.setattr("aiuse.collectors.codexbar._http_get", http_get)
    monkeypatch.setattr("aiuse.collectors.codexbar.which", lambda _name: "/usr/bin/codexbar")
    cli: list[list[str]] = []

    def run_json(argv, timeout):  # noqa: ARG001
        cli.append(argv)
        return json.loads(_codex_usage_body())

    monkeypatch.setattr("aiuse.collectors.codexbar.run_json", run_json)
    rows = collect_codexbar(
        providers=["codex"],
        use_cache=False,
        timeout_backoff=None,
        http_url="http://127.0.0.1:9/",
        http_token="server-token",
    )

    assert [row.provider for row in rows] == ["codex"]
    assert cli and "usage" in cli[0]
    assert "server-token" not in " ".join(cli[0])


def _antigravity_http_body(updated_at: str) -> bytes:
    return json.dumps(
        [
            {
                "provider": "antigravity",
                "source": "cli",
                "usage": {"updatedAt": updated_at, "primary": {"usedPercent": 1}},
            }
        ]
    ).encode()


def _stale_http_harness(monkeypatch, bodies):
    """Serve ``bodies`` in order (the last repeats); return (requests, sleeps, cli_argvs, client)."""
    from aiuse.collectors import codexbar

    requests: list[str] = []
    sleeps: list[float] = []
    cli: list[list[str]] = []

    def http_get(client, path, *, timeout, params=None):  # noqa: ARG001
        requests.append(path)
        return 200, bodies[min(len(requests) - 1, len(bodies) - 1)]

    def run_json(argv, timeout):  # noqa: ARG001
        cli.append(argv)
        return json.loads(_antigravity_http_body(utcnow().isoformat()))

    monkeypatch.setattr(codexbar, "_http_get", http_get)
    monkeypatch.setattr(codexbar, "run_json", run_json)
    monkeypatch.setattr(codexbar.time, "sleep", sleeps.append)
    return requests, sleeps, cli, codexbar._CodexbarHttp("http://127.0.0.1:10546", None)


def test_http_stale_snapshot_is_requested_again_until_it_advances(monkeypatch):
    from aiuse.collectors import codexbar

    old = (utcnow() - timedelta(minutes=28)).isoformat()
    new = utcnow().isoformat()
    requests, sleeps, cli, client = _stale_http_harness(
        monkeypatch, [_antigravity_http_body(old), _antigravity_http_body(old), _antigravity_http_body(new)]
    )

    fetched = codexbar._fetch_codexbar_http_usage(
        client, ["codexbar", "usage", "--provider", "antigravity"], timeout=45
    )

    assert fetched[0]["usage"]["updatedAt"] == new
    assert requests == ["/usage"] * 3
    assert len(sleeps) == 2
    assert cli == []


def test_http_snapshot_that_never_advances_falls_back_to_the_live_cli(monkeypatch):
    from aiuse.collectors import codexbar

    old = (utcnow() - timedelta(minutes=28)).isoformat()
    requests, sleeps, cli, client = _stale_http_harness(monkeypatch, [_antigravity_http_body(old)])
    token = codexbar._CODEXBAR_HTTP.set(client)
    try:
        outcome = codexbar._run_codexbar_usage(["codexbar", "usage", "--provider", "antigravity"], timeout=45)
    finally:
        codexbar._CODEXBAR_HTTP.reset(token)

    assert len(cli) == 1
    assert outcome[0]["usage"]["updatedAt"] > old
    assert len(sleeps) == int(codexbar.HTTP_REVALIDATE_WAIT_SECONDS / codexbar.HTTP_REVALIDATE_STEP_SECONDS)


def test_http_fresh_snapshot_is_one_request(monkeypatch):
    from aiuse.collectors import codexbar

    fresh = (utcnow() - timedelta(minutes=2)).isoformat()
    requests, sleeps, cli, client = _stale_http_harness(monkeypatch, [_antigravity_http_body(fresh)])

    fetched = codexbar._fetch_codexbar_http_usage(
        client, ["codexbar", "usage", "--provider", "antigravity"], timeout=45
    )

    assert fetched[0]["usage"]["updatedAt"] == fresh
    assert requests == ["/usage"]
    assert sleeps == [] and cli == []


def test_copilot_slot_label_with_rate_labels_and_window_kinds():
    from aiuse.collectors.codexbar import _slot_label

    assert _slot_label("copilot", 1, {}, rate_labels={"primary": "Premium"}) == "GitHub Copilot premium requests"
    assert _slot_label("copilot", 2, {}, rate_labels={"secondary": "Weekly"}) == "GitHub Copilot weekly quota"
    assert _slot_label("copilot", 3, {}, rate_labels={"tertiary": "Session"}) == "GitHub Copilot session quota"
    assert _slot_label("copilot", 2, {"windowMinutes": 10080}) == "GitHub Copilot weekly quota"
    assert _slot_label("copilot", 3, {"windowMinutes": 300}) == "GitHub Copilot session quota"


def _antigravity_entry(secondary_reset_offset_minutes: float, *, secondary_used: float = 0.0) -> dict:
    """A widget-snapshot antigravity entry updated at 12:02:22Z (2026-11-21 shape)."""
    from datetime import datetime, timedelta, timezone

    updated = datetime(2026, 11, 21, 12, 2, 22, tzinfo=timezone.utc)

    def stamp(moment: datetime) -> str:
        return moment.isoformat().replace("+00:00", "Z")

    return {
        "provider": "antigravity",
        "updatedAt": stamp(updated),
        "primary": {
            "usedPercent": 8.3,
            "windowMinutes": 300,
            "resetsAt": stamp(updated + timedelta(hours=2, minutes=11)),
        },
        "secondary": {
            "usedPercent": secondary_used,
            "windowMinutes": 300,
            "resetsAt": stamp(updated + timedelta(minutes=secondary_reset_offset_minutes)),
        },
    }


def test_antigravity_placeholder_reset_on_an_unused_window_is_dropped():
    """CodexBar sets an unused window's reset to updatedAt + window length.

    2026-11-21: Claude/GPT 5-hour read 0% with a reset exactly 300 minutes after
    the snapshot, sliding forward at every refresh; shown as `4h56m` it counted
    down to nothing. The stamp is dropped so the cell reads `5h↻` (clock not
    started); a used window keeps its real reset.
    """
    from aiuse.collectors.codexbar import _parse_widget_snapshot_entry

    (account,) = _parse_widget_snapshot_entry(_antigravity_entry(300), age_seconds=5)
    by_label = {w.label: w for w in account.windows}
    unused = by_label["Claude/GPT 5-hour"]
    assert unused.resets_at is None
    assert unused.window_minutes == 300
    assert unused.used_percent == 0.0
    assert by_label["Gemini 5-hour"].resets_at is not None


def test_antigravity_real_reset_on_an_unused_window_is_kept():
    """A reset that is not snapshot time + window length is a real clock: keep it."""
    from aiuse.collectors.codexbar import _parse_widget_snapshot_entry

    (account,) = _parse_widget_snapshot_entry(_antigravity_entry(212), age_seconds=5)
    by_label = {w.label: w for w in account.windows}
    assert by_label["Claude/GPT 5-hour"].resets_at is not None


def test_antigravity_used_window_with_placeholder_shaped_reset_is_kept():
    """Only a 0%-used window can have a placeholder clock: a started window is real."""
    from aiuse.collectors.codexbar import _parse_widget_snapshot_entry

    entry = _antigravity_entry(300, secondary_used=5.2)
    (account,) = _parse_widget_snapshot_entry(entry, age_seconds=5)
    by_label = {w.label: w for w in account.windows}
    assert by_label["Claude/GPT 5-hour"].resets_at is not None


def _live_antigravity_row(*, gemini_used: float, third_party_used: float, updated: datetime) -> dict:
    """A `codexbar usage --provider antigravity` row as read live on 2026-11-21.

    Unused windows carry resetsAt = updatedAt + window length - 1 s (the 5-hour
    one 14:47:13Z for updatedAt 14:47:14Z, the weekly one a week out), which is
    not a real clock: the clock starts on first use.
    """

    def stamp(value: datetime) -> str:
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")

    def block(used: float, minutes: int, resets: datetime) -> dict:
        return {"usedPercent": used, "windowMinutes": minutes, "resetsAt": stamp(resets)}

    placeholder_5h = updated + timedelta(minutes=300) - timedelta(seconds=1)
    placeholder_week = updated + timedelta(minutes=10080) - timedelta(seconds=1)
    gem_5h = block(gemini_used, 300, updated + timedelta(hours=4, minutes=30))
    third_5h = block(third_party_used, 300, placeholder_5h if third_party_used == 0 else updated + timedelta(hours=2))
    return {
        "provider": "antigravity",
        "source": "cli",
        "usage": {
            "updatedAt": stamp(updated),
            "primary": gem_5h,
            "secondary": third_5h,
            "extraRateWindows": [
                {"id": "antigravity-quota-summary-gemini-5h", "title": "Gemini 5-hour", "window": gem_5h},
                {
                    "id": "antigravity-quota-summary-gemini-weekly",
                    "title": "Gemini weekly",
                    "window": block(0.7, 10080, updated + timedelta(days=6, hours=23)),
                },
                {"id": "antigravity-quota-summary-3p-5h", "title": "Claude/GPT 5-hour", "window": third_5h},
                {
                    "id": "antigravity-quota-summary-3p-weekly",
                    "title": "Claude/GPT weekly",
                    "window": block(third_party_used, 10080, placeholder_week),
                },
            ],
        },
    }


def test_live_cli_placeholder_reset_on_unused_windows_is_dropped():
    """The live `codexbar usage` path drops the invented reset too (5.3.2).

    5.3.0 fixed only the widget-snapshot path; the live read still showed
    Claude/GPT 5-hour counting down to 19:32Z for a window nobody had started.
    """
    updated = datetime(2026, 11, 21, 14, 47, 14, tzinfo=UTC)
    acc = _from_row(_live_antigravity_row(gemini_used=2.03, third_party_used=0.0, updated=updated))
    by_label = {w.label: w for w in acc.windows}
    assert by_label["Claude/GPT 5-hour"].resets_at is None
    assert by_label["Claude/GPT weekly"].resets_at is None
    assert by_label["Claude/GPT 5-hour"].window_minutes == 300
    assert by_label["Claude/GPT weekly"].window_minutes == 10080
    assert by_label["Claude/GPT 5-hour"].rolling is True
    assert by_label["Claude/GPT weekly"].rolling is True
    # the slot copy of the same measurement is not left behind with a clock
    assert all(w.resets_at is None for w in acc.windows if w.label.startswith("Claude/GPT"))
    # a used window keeps its real reset
    assert by_label["Gemini 5-hour"].resets_at is not None
    assert by_label["Gemini weekly"].resets_at is not None


def test_unused_rolling_weekly_windows_render_7d_unstarted_marker():
    """Antigravity and Codex weekly windows are rolling (start on first use).

    When CodexBar emits a sliding placeholder reset (`updatedAt + 7d`) at 0%
    used, stripping the placeholder must leave the window marked `rolling=True`
    so the board renders `0u/100l/7d↻` instead of bare `0u/100l`, and an
    all-unused Codex account stays `SUBSCRIPTION_WINDOW`.
    """
    from aiuse.models import BillingKind, Snapshot
    from aiuse.report import render_clock_matrix

    updated = datetime(2026, 11, 24, 10, 45, 36, tzinfo=UTC)
    agy = _from_row(_live_antigravity_row(gemini_used=3.2, third_party_used=0.0, updated=updated))
    codex_row = {
        "provider": "codex",
        "source": "oauth",
        "account": "user@gmail.com",
        "usage": {
            "updatedAt": updated.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "secondary": {
                "usedPercent": 0.0,
                "windowMinutes": 10080,
                "resetsAt": (updated + timedelta(minutes=10080)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resetDescription": "Dec 1 at 5:45 AM",
            },
        },
    }
    codex = _from_row(codex_row)
    assert codex.billing_kind is BillingKind.SUBSCRIPTION_WINDOW
    assert len(codex.windows) == 1
    assert codex.windows[0].resets_at is None
    assert codex.windows[0].rolling is True

    board = render_clock_matrix(
        [], snapshot=Snapshot(collected_at=updated, accounts=[agy, codex]), color=False, width=200
    )
    agy_3p_line = next(line for line in board.splitlines() if "claude/gpt" in line)
    codex_line = next(line for line in board.splitlines() if "openai" in line)
    assert "0u/100l/5h↻" in agy_3p_line
    assert "0u/100l/7d↻" in agy_3p_line
    assert "0u/100l/7d↻" in codex_line
    assert "↻ = starts on first use" in board


def test_live_cli_used_window_with_placeholder_shaped_reset_is_kept():
    """Only a 0%-used window can carry a placeholder: a started one is real."""
    updated = datetime(2026, 11, 21, 14, 47, 14, tzinfo=UTC)
    row = _live_antigravity_row(gemini_used=2.03, third_party_used=0.0, updated=updated)
    for extra in row["usage"]["extraRateWindows"]:
        if extra["title"] == "Claude/GPT 5-hour":
            extra["window"]["usedPercent"] = 4.0
    acc = _from_row(row)
    assert {w.label: w for w in acc.windows}["Claude/GPT 5-hour"].resets_at is not None


def test_live_cli_row_without_updated_at_keeps_every_reset():
    """No snapshot time, nothing to compare a reset against: leave it alone."""
    updated = datetime(2026, 11, 21, 14, 47, 14, tzinfo=UTC)
    row = _live_antigravity_row(gemini_used=2.03, third_party_used=0.0, updated=updated)
    del row["usage"]["updatedAt"]
    acc = _from_row(row)
    assert {w.label: w for w in acc.windows}["Claude/GPT 5-hour"].resets_at is not None

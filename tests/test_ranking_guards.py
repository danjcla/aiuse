"""Hardening tests for non-finite numbers, invalid config, naive datetimes, and iterable guards in ranking."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from aiuse.analysis import ranking
from aiuse.analysis.ranking import (
    _BAND_CONSERVE,
    _BAND_EMPTY,
    _BAND_ERROR,
    _BAND_MID,
    _BAND_NA,
    _BAND_USE,
    _DEFAULT_MIN_ELAPSED_FRACTION,
    _FALLBACK_PRICE_USD,
    _alert_queue_priority,
    _as_utc,
    _conserve_use_readiness,
    _finite_float,
    _gated_waste_fraction,
    _known_reset_priority,
    _ladder_coverage_key,
    _ladder_sort_key,
    _lowest_plan_price,
    _plans_or_default,
    _pool_id_for_label,
    _Pricing,
    _safe_str,
    _valid_window_minutes,
    alert_priority_band,
    alert_sort_key,
    alert_use_urgency,
    pool_masked,
)
from aiuse.analysis.use_or_lose import _DEFAULT_WAKING_HOURS
from aiuse.models import FlexibilityClass, FlexibilityProfile, PaceProfile, QuotaWindow, Urgency, UseOrLoseAlert, utcnow

_BAD_NUMBERS: list[Any] = [float("nan"), float("inf"), float("-inf"), 10**400, True, False]


def _make_pace(
    *,
    elapsed_fraction: Any = 0.5,
    projected_waste_fraction: Any = 0.4,
    projected_exhaust_at: Any = None,
) -> PaceProfile:
    return PaceProfile(
        elapsed_fraction=elapsed_fraction,
        used_fraction=0.5,
        pace_ratio=1.0,
        projected_used_fraction=0.6,
        projected_waste_fraction=projected_waste_fraction,
        projected_waste_usd=None,
        projected_exhaust_at=projected_exhaust_at,
    )


def _make_alert(
    *,
    urgency: Urgency = Urgency.HIGH,
    provider: Any = "claude",
    account: Any = "a@example.com",
    window_label: Any = "5h",
    remaining_percent: Any = 60.0,
    days_until_reset: Any = 2.0,
    plan: str | None = "Pro",
    score: Any = 50.0,
    kind: str = "burn",
    window_minutes: Any = 300,
    pace: PaceProfile | None = None,
    flexibility_profile: FlexibilityProfile | None = None,
) -> UseOrLoseAlert:
    return UseOrLoseAlert(
        urgency=urgency,
        provider=provider,
        account=account,
        window_label=window_label,
        remaining_percent=remaining_percent,
        days_until_reset=days_until_reset,
        plan=plan,
        message="msg",
        source="src",
        score=score,
        flexibility_profile=flexibility_profile,
        window_minutes=window_minutes,
        kind=kind,
        pace=pace,
    )


def _assert_clean_float(value: float, *, non_negative: bool = False) -> None:
    assert isinstance(value, float)
    assert math.isfinite(value)
    if value == 0.0:
        assert math.copysign(1.0, value) == 1.0
    if non_negative:
        assert value >= 0.0


def _assert_clean_priority(priority: tuple[float, ...]) -> None:
    for item in priority:
        _assert_clean_float(item)


class TestPrimitives:
    @pytest.mark.parametrize("bad", _BAD_NUMBERS + ["1.5", None, object()])
    def test_finite_float_rejects_invalid_values(self, bad: Any) -> None:
        assert _finite_float(bad) is None

    def test_finite_float_normalizes_negative_zero(self) -> None:
        res = _finite_float(-0.0)
        assert res == 0.0
        assert res is not None
        assert math.copysign(1.0, res) == 1.0
        assert _finite_float(5) == 5.0
        assert _finite_float(-2.5) == -2.5

    def test_as_utc_normalizes_naive_and_offset_datetimes(self) -> None:
        naive = datetime(2026, 6, 1, 12, 0)
        norm = _as_utc(naive)
        assert norm == datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

        plus_two = datetime(2026, 6, 1, 14, 0, tzinfo=timezone(timedelta(hours=2)))
        assert _as_utc(plus_two) == datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

        overflow_dt = datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=2)))
        assert _as_utc(overflow_dt) is None
        assert _as_utc("2026-06-01T12:00:00Z") is None
        assert _as_utc(None) is None

    def test_safe_str_and_valid_window_minutes(self) -> None:
        assert _safe_str("ok") == "ok"
        assert _safe_str(123) == ""
        assert _safe_str(None) == ""
        assert _valid_window_minutes(300) == 300
        for bad in [True, False, 0, -5, 10**400, 300.0, "300", None]:
            assert _valid_window_minutes(bad) is None


class TestPriorityBandAndReset:
    @pytest.mark.parametrize("bad", _BAD_NUMBERS + [-0.0, "bad", None])
    def test_alert_priority_band_corrupt_remaining_never_promoted_to_use(self, bad: Any) -> None:
        burn = _make_alert(kind="burn", urgency=Urgency.CRITICAL, remaining_percent=bad, days_until_reset=1.0)
        assert alert_priority_band(burn) == _BAND_EMPTY

        conserve = _make_alert(kind="conserve", urgency=Urgency.HIGH, remaining_percent=bad, days_until_reset=1.0)
        assert alert_priority_band(conserve) == _BAND_EMPTY

        prepaid = _make_alert(kind="prepaid", urgency=Urgency.HIGH, remaining_percent=bad, days_until_reset=None)
        assert alert_priority_band(prepaid) == _BAND_NA

    @pytest.mark.parametrize("bad", _BAD_NUMBERS + ["bad"])
    def test_alert_priority_band_corrupt_days_demotes_burn_to_mid(self, bad: Any) -> None:
        burn = _make_alert(kind="burn", urgency=Urgency.HIGH, remaining_percent=50.0, days_until_reset=bad)
        assert alert_priority_band(burn) == _BAND_MID

    def test_alert_priority_band_none_days_stays_use(self) -> None:
        burn = _make_alert(kind="burn", urgency=Urgency.HIGH, remaining_percent=50.0, days_until_reset=None)
        assert alert_priority_band(burn) == _BAND_USE

    @pytest.mark.parametrize("bad", _BAD_NUMBERS + [None, "bad"])
    def test_known_reset_priority_rejects_invalid_values(self, bad: Any) -> None:
        assert _known_reset_priority(bad) == (0.0, 0.0)

    def test_known_reset_priority_normalizes_zero_sign(self) -> None:
        for zero in (0.0, -0.0):
            known, sooner = _known_reset_priority(zero)
            assert known == 1.0
            assert sooner == 0.0
            assert math.copysign(1.0, sooner) == 1.0

    def test_conserve_use_readiness_handles_naive_and_corrupt_values(self) -> None:
        naive_future = (utcnow() + timedelta(days=3)).replace(tzinfo=None)
        alert = _make_alert(
            kind="conserve",
            days_until_reset=5.0,
            score=float("nan"),
            pace=_make_pace(projected_exhaust_at=naive_future),
        )
        readiness = _conserve_use_readiness(alert)
        _assert_clean_float(readiness, non_negative=True)
        assert 0.0 < readiness < 100.0

        for bad_days in _BAD_NUMBERS + [None]:
            for bad_score in _BAD_NUMBERS + [100.0, 200.0, -0.0]:
                corrupt = _make_alert(
                    kind="conserve",
                    days_until_reset=bad_days,
                    score=bad_score,
                    pace=_make_pace(projected_exhaust_at=naive_future),
                )
                _assert_clean_float(_conserve_use_readiness(corrupt), non_negative=True)

        overflow_exhaust = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=5)))
        overflow_alert = _make_alert(
            kind="conserve",
            days_until_reset=1e308,
            score=0.0,
            pace=_make_pace(projected_exhaust_at=overflow_exhaust),
        )
        _assert_clean_float(_conserve_use_readiness(overflow_alert), non_negative=True)

        huge_days = _make_alert(
            kind="conserve",
            days_until_reset=1e308,
            score=0.0,
            pace=_make_pace(projected_exhaust_at=utcnow()),
        )
        assert _conserve_use_readiness(huge_days) == 0.0


class TestConfigAndPricingGuards:
    def test_plans_or_default_and_lowest_price_support_mapping_proxy(self) -> None:
        nested: Any = MappingProxyType(
            {
                "claude": MappingProxyType(
                    {
                        "monthly_price": 20,
                        "value_multiplier": MappingProxyType({"5h": 1.5}),
                        "me@example.com": MappingProxyType({"monthly_price": 200}),
                    }
                ),
                "bad_nan": MappingProxyType({"monthly_price": float("nan")}),
                "bad_inf": MappingProxyType({"monthly_price": float("inf")}),
                "bad_huge": MappingProxyType({"monthly_price": 10**400}),
                "bad_bool": MappingProxyType({"monthly_price": True}),
                "bad_zero": MappingProxyType({"monthly_price": -0.0}),
                "bad_neg": MappingProxyType({"monthly_price": -10}),
            }
        )
        copied = _plans_or_default(nested)
        assert isinstance(copied, dict)
        assert isinstance(copied["claude"], dict)
        assert isinstance(copied["claude"]["value_multiplier"], dict)
        assert isinstance(copied["claude"]["me@example.com"], dict)
        assert _lowest_plan_price(nested) == 20.0

        only_bad: Any = MappingProxyType({"a": MappingProxyType({"monthly_price": float("nan")})})
        assert _lowest_plan_price(only_bad) == _FALLBACK_PRICE_USD
        non_map: Any = "not-a-mapping"
        assert _lowest_plan_price(non_map) == _FALLBACK_PRICE_USD

    @pytest.mark.parametrize("bad", _BAD_NUMBERS + ["bad"])
    def test_gated_waste_fraction_guards_nonfinite(self, bad: Any) -> None:
        assert _gated_waste_fraction(_make_pace(elapsed_fraction=bad, projected_waste_fraction=0.5), 0.15) is None
        assert _gated_waste_fraction(_make_pace(elapsed_fraction=0.5, projected_waste_fraction=bad), 0.15) is None
        assert (
            _gated_waste_fraction(_make_pace(elapsed_fraction=0.05, projected_waste_fraction=0.5), float("nan")) is None
        )

    def test_gated_waste_fraction_handles_none_and_negative_zero(self) -> None:
        assert _gated_waste_fraction(_make_pace(elapsed_fraction=None, projected_waste_fraction=0.5), 0.15) == 0.5
        assert _gated_waste_fraction(_make_pace(elapsed_fraction=-0.0, projected_waste_fraction=0.5), 0.15) is None
        assert _gated_waste_fraction(_make_pace(elapsed_fraction=0.5, projected_waste_fraction=None), 0.15) is None
        zero_waste = _gated_waste_fraction(_make_pace(elapsed_fraction=0.5, projected_waste_fraction=-0.0), 0.15)
        assert zero_waste is not None
        _assert_clean_float(zero_waste, non_negative=True)
        assert zero_waste == 0.0

    def test_from_config_handles_mapping_proxy_and_invalid_values(self) -> None:
        cfg = MappingProxyType(
            {
                "plans": MappingProxyType(
                    {
                        "claude": MappingProxyType(
                            {
                                "monthly_price": 20,
                                "value_multiplier": MappingProxyType({"5h": 1.4}),
                                "vip@example.com": MappingProxyType({"monthly_price": 200}),
                            }
                        )
                    }
                ),
                "analysis": MappingProxyType(
                    {
                        "waking_hours_per_day": 12,
                        "pace": MappingProxyType({"min_elapsed_fraction": 0.25}),
                    }
                ),
            }
        )
        pricing = _Pricing.from_config(cfg)
        assert pricing.waking_hours == 12.0
        assert pricing.min_elapsed_fraction == 0.25
        assert pricing.fallback_price == 20.0
        vip_cap = pricing.capacity_usd("claude", "vip@example.com", 100.0, 300)
        std_cap = pricing.capacity_usd("claude", "other@example.com", 100.0, 300)
        assert vip_cap == pytest.approx(std_cap * 10.0)

        non_mapping_cfg: Any = "invalid"
        default_pricing = _Pricing.from_config(non_mapping_cfg)
        assert default_pricing.waking_hours == float(_DEFAULT_WAKING_HOURS)
        assert default_pricing.min_elapsed_fraction == _DEFAULT_MIN_ELAPSED_FRACTION

        for bad_waking in _BAD_NUMBERS + [0.0, -4.0, 24.1, "16"]:
            p = _Pricing.from_config({"analysis": {"waking_hours_per_day": bad_waking}})
            assert p.waking_hours == float(_DEFAULT_WAKING_HOURS)

        for bad_min in _BAD_NUMBERS + [-0.01, 1.01, "0.2"]:
            p = _Pricing.from_config({"analysis": {"pace": {"min_elapsed_fraction": bad_min}}})
            assert p.min_elapsed_fraction == _DEFAULT_MIN_ELAPSED_FRACTION

        boundary = _Pricing.from_config(
            {"analysis": {"waking_hours_per_day": 24, "pace": {"min_elapsed_fraction": -0.0}}}
        )
        assert boundary.waking_hours == 24.0
        assert boundary.min_elapsed_fraction == 0.0
        assert math.copysign(1.0, boundary.min_elapsed_fraction) == 1.0

    def test_capacity_usd_guards_corrupt_inputs(self) -> None:
        pricing = _Pricing.from_config({"plans": {"claude": {"monthly_price": 200}}})
        for bad_rem in _BAD_NUMBERS + [-0.0, -5.0, "50"]:
            val = pricing.capacity_usd("claude", "a@x", bad_rem, 300)
            assert val == 0.0
            _assert_clean_float(val, non_negative=True)

        assert pricing.capacity_usd("claude", "a@x", 50.0, True, "5h") > 0.0
        assert pricing.capacity_usd("claude", "a@x", 50.0, -30, "5h") > 0.0
        bad_label: Any = 123
        assert pricing.capacity_usd("claude", "a@x", 50.0, True, bad_label) == 0.0
        bad_prov: Any = 456
        bad_acct: Any = 789
        _assert_clean_float(pricing.capacity_usd(bad_prov, bad_acct, 50.0, 300), non_negative=True)

        free_copilot = pricing.capacity_usd("copilot", "a@x", 50.0, 300, reported_plan="Free")
        assert free_copilot == 0.0

        corrupt_pricing = _Pricing(
            plans={"claude": {"monthly_price": float("nan"), "value_multiplier": {"5h": float("inf")}}},
            waking_hours=float("nan"),
            fallback_price=float("inf"),
        )
        _assert_clean_float(corrupt_pricing.capacity_usd("claude", "a@x", 50.0, 300), non_negative=True)

    def test_at_risk_usd_guards_waste_days_and_reset_pressure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pricing = _Pricing.from_config({"plans": {"claude": {"monthly_price": 200}}})
        cap = pricing.capacity_usd("claude", "a@x", 50.0, 300)
        for bad_waste in _BAD_NUMBERS:
            got = pricing.at_risk_usd("claude", "a@x", 50.0, 300, "5h", bad_waste, 1.0)
            assert got == pytest.approx(cap)
            _assert_clean_float(got, non_negative=True)

        for bad_days in _BAD_NUMBERS + [-0.0, -5.0, None]:
            got = pricing.at_risk_usd("claude", "a@x", 50.0, 300, "5h", 0.5, bad_days)
            _assert_clean_float(got, non_negative=True)

        monkeypatch.setattr(ranking, "reset_pressure", lambda _days: float("nan"))
        got_nan = pricing.at_risk_usd("claude", "a@x", 50.0, 300, "5h", 0.5, 0.25)
        _assert_clean_float(got_nan, non_negative=True)
        assert got_nan > 0.0

        monkeypatch.setattr(ranking, "reset_pressure", lambda _days: float("inf"))
        got_inf = pricing.at_risk_usd("claude", "a@x", 50.0, 300, "5h", 0.5, 0.25)
        _assert_clean_float(got_inf, non_negative=True)

    def test_window_at_risk_usd_normalizes_now_and_guards_remaining(self) -> None:
        pricing = _Pricing.from_config({"plans": {"claude": {"monthly_price": 200}}})
        now_naive = datetime(2026, 6, 1, 12, 0)
        window = QuotaWindow(
            label="5h",
            remaining_percent=80.0,
            resets_at=datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc),
            window_minutes=300,
        )
        got_naive = pricing.window_at_risk_usd("claude", "a@x", window, now=now_naive)
        _assert_clean_float(got_naive, non_negative=True)
        assert got_naive > 0.0

        bad_now: Any = "not-a-datetime"
        _assert_clean_float(pricing.window_at_risk_usd("claude", "a@x", window, now=bad_now), non_negative=True)

        for bad_rem in _BAD_NUMBERS:
            bad_window = QuotaWindow(
                label="5h",
                remaining_percent=bad_rem,
                resets_at=datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc),
                window_minutes=300,
            )
            assert pricing.window_at_risk_usd("claude", "a@x", bad_window, now=now_naive) == 0.0


class TestPoolMaskedAndSortKeys:
    @pytest.mark.parametrize(
        "bad_alerts",
        [None, 42, "abc", b"abc", bytearray(b"abc"), memoryview(b"abc"), {}, MappingProxyType({})],
    )
    def test_pool_masked_rejects_non_alert_iterables(self, bad_alerts: Any) -> None:
        burn = _make_alert(kind="burn", urgency=Urgency.HIGH)
        assert pool_masked(burn, bad_alerts) is False

    def test_pool_masked_guards_missing_attributes_and_accepts_generator(self) -> None:
        burn = _make_alert(kind="burn", urgency=Urgency.HIGH, window_label="5h")
        empty = _make_alert(kind="burn", urgency=Urgency.HIGH, window_label="weekly", remaining_percent=0.0)
        partial: Any = SimpleNamespace(urgency=Urgency.HIGH)
        assert pool_masked(partial, [empty]) is False
        assert pool_masked(burn, (item for item in [partial, empty])) is True

    def test_sort_key_helpers_handle_non_strings(self) -> None:
        non_str: Any = 12345
        assert _ladder_coverage_key(non_str, non_str, non_str) == ("", "", "")
        assert _pool_id_for_label(non_str, non_str) == ""
        assert _ladder_sort_key(_BAND_MID, (1.0, 2.0), non_str, non_str) == (_BAND_MID, 1.0, 2.0, "", "")

    def test_queue_priority_never_emits_nonfinite_or_negative_zero(self) -> None:
        pricing = _Pricing.from_config({"plans": {"claude": {"monthly_price": 200}}})
        bands = [_BAND_ERROR, _BAND_EMPTY, _BAND_NA, _BAND_CONSERVE, _BAND_MID, _BAND_USE]
        for bad in _BAD_NUMBERS + [-0.0, None]:
            alert = _make_alert(
                provider=bad,
                account=bad,
                window_label=bad,
                remaining_percent=bad,
                days_until_reset=bad,
                score=bad,
                window_minutes=bad,
                pace=_make_pace(
                    elapsed_fraction=bad,
                    projected_waste_fraction=bad,
                    projected_exhaust_at=bad,
                ),
                flexibility_profile=FlexibilityProfile(
                    flexibility_class=FlexibilityClass.BURSTABLE,
                    consumption_flexibility=0.5,
                    value_at_risk_usd=bad,
                ),
            )
            for band in bands:
                _assert_clean_priority(_alert_queue_priority(alert, band=band, pricing=pricing))
            _assert_clean_float(alert_use_urgency(alert), non_negative=True)

    def test_sorted_total_order_stability_on_mixed_corrupt_alerts(self) -> None:
        pricing = _Pricing.from_config({"plans": {"claude": {"monthly_price": 200}}})
        alerts: list[UseOrLoseAlert] = [
            _make_alert(
                kind="prepaid",
                remaining_percent=float("nan"),
                flexibility_profile=FlexibilityProfile(FlexibilityClass.BURSTABLE, 0.5, float("inf")),
            ),
            _make_alert(
                kind="burn",
                urgency=Urgency.CRITICAL,
                remaining_percent=float("nan"),
                days_until_reset=1.0,
                provider=123,
            ),
            _make_alert(
                kind="burn",
                urgency=Urgency.HIGH,
                remaining_percent=50.0,
                days_until_reset=float("nan"),
                score=float("inf"),
            ),
            _make_alert(
                kind="burn",
                urgency=Urgency.HIGH,
                remaining_percent=50.0,
                days_until_reset=-0.0,
                score=-0.0,
                pace=_make_pace(projected_waste_fraction=float("nan")),
            ),
            _make_alert(
                kind="conserve",
                urgency=Urgency.HIGH,
                remaining_percent=40.0,
                days_until_reset=3.0,
                score=10**400,
                pace=_make_pace(projected_exhaust_at=datetime(2026, 6, 2, 12, 0)),
            ),
            _make_alert(
                kind="burn",
                urgency=Urgency.HIGH,
                remaining_percent=10**400,
                days_until_reset=float("-inf"),
                account=object(),
            ),
        ]
        expected = [alert_sort_key(a, pricing) for a in sorted(alerts, key=lambda a: alert_sort_key(a, pricing))]
        rev_expected = [
            alert_sort_key(a, pricing) for a in sorted(reversed(alerts), key=lambda a: alert_sort_key(a, pricing))
        ]
        assert expected == rev_expected
        for key in expected:
            assert isinstance(key[0], int)
            assert isinstance(key[-2], str)
            assert isinstance(key[-1], str)
            for num in key[1:-2]:
                _assert_clean_float(num)

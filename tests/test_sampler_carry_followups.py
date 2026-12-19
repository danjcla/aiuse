"""Follow-up regression tests for PR #96 cadence-skip carry-forward (aiuse-5x2).

Covers:
1. P1: ``config_fingerprint`` recomputed from caller config after stripping
   ``CADENCE_SKIP_REASON`` so ``snapshot_matches_policy`` holds on both
   ``latest.json`` and timestamped history files.
2. P1: Operator-disabled providers (``[disabled_services]``, aliases, and
   disabled collectors) excluded from ``decide()`` cadence skips and never
   carried forward into ``latest.json`` or ``summary_lines``.
3. P2: ``watch._frame_from_disk`` and ``serve._from_disk_if_fresh`` prefer
   ``latest.json`` (retaining carried-forward rows on disk reuse) and fall back
   to ``load_recent_snapshots(max_count=1)`` when ``latest.json`` is absent.
4. P2: Timestamped history file ``summary_lines`` computed from measured rows
   only (no phantom carried-forward entries).
5. P2/P3: ``_carried_accounts`` deduplicates account names case-insensitively
   and scans burst partials from the earliest carried reading timestamp (or the
   carry cutoff when ``previous["collected_at"]`` is missing).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from aiuse import sampler, serve, watch
from aiuse.analysis import history
from aiuse.config import (
    canonical_disabled_services,
    collection_policy_fingerprint,
    snapshot_matches_policy,
)
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot, utcnow


def _go(at: datetime, used: float = 20.0, *, account: str = "t-e", source: str = "opencode_go") -> AccountUsage:
    return AccountUsage(
        source=source,
        provider="opencode-go",
        account=account,
        collected_at=at,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="OpenCode Go 5-hour",
                used_percent=used,
                remaining_percent=100.0 - used,
                window_minutes=300,
                resets_at=at + timedelta(hours=4),
            )
        ],
    )


def _cline(at: datetime, used: float = 35.0) -> AccountUsage:
    return AccountUsage(
        source="clinepass",
        provider="clinepass",
        account="t-e",
        collected_at=at,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="ClinePass 5-hour",
                used_percent=used,
                remaining_percent=100.0 - used,
                window_minutes=300,
                resets_at=at + timedelta(hours=4),
            )
        ],
    )


def _claude(at: datetime, used: float = 10.0) -> AccountUsage:
    return AccountUsage(
        source="cswap",
        provider="claude",
        account="default",
        collected_at=at,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="Claude Code weekly",
                used_percent=used,
                remaining_percent=100.0 - used,
                window_minutes=10080,
                resets_at=at + timedelta(days=4),
            )
        ],
    )


def _runner_like_collect(now: datetime, accounts: list[AccountUsage]):
    """Fake collector that stamps ``disabled_services`` and ``config_fingerprint`` like ``run_collectors``."""

    def _collect(cfg: dict[str, Any]) -> Snapshot:
        disabled = canonical_disabled_services(cfg)
        kept = [a for a in accounts if a.provider not in disabled]
        return Snapshot(
            collected_at=now,
            accounts=kept,
            disabled_services=disabled,
            config_fingerprint=collection_policy_fingerprint(cfg),
        )

    return _collect


# ── P1 #1 & P2 #2: policy fingerprint + measured-only history summary_lines ──


def test_cadence_skipped_snapshot_matches_caller_policy_and_strips_history_summary_lines(tmp_path, monkeypatch):
    snapdir = tmp_path / "snapshots"
    monkeypatch.setattr(history, "snapshot_dir", lambda: snapdir)
    monkeypatch.setattr(sampler, "state_path", lambda: tmp_path / "sampler-state.json")

    now = datetime.now(timezone.utc).replace(microsecond=0)
    t0 = now - timedelta(minutes=20)
    config: dict[str, Any] = {
        "analysis": {"persist_snapshots": True, "learn_from_history": False},
        "disabled_services": {"hermes": "operator off"},
        "attribution": {"ledger": False},
    }
    initial = Snapshot(
        collected_at=t0,
        accounts=[_go(t0, 20.0), _claude(t0, 10.0)],
        disabled_services=canonical_disabled_services(config),
        config_fingerprint=collection_policy_fingerprint(config),
    )
    history.save_snapshot(initial, [], config=config)
    sampler.save_state(
        {
            "tier": "idle",
            "last_sample_at": (now - timedelta(hours=2)).isoformat(),
            "last_full_at": (now - timedelta(hours=2)).isoformat(),
            "provider_state": {
                "opencode-go": {"last_sample_at": (now - timedelta(minutes=10)).isoformat(), "empty_probes": 3},
            },
        }
    )

    seen_cfgs: list[dict[str, Any]] = []

    def fake_collect(cfg: dict[str, Any]) -> Snapshot:
        seen_cfgs.append(cfg)
        return _runner_like_collect(now, [_claude(now, 15.0), _go(now, 99.0)])(cfg)

    assert sampler.run_sample(config, now=now, collect=fake_collect, quiet=True) == 0
    assert seen_cfgs and seen_cfgs[0]["disabled_services"]["opencode-go"] == sampler.CADENCE_SKIP_REASON

    expected_fp = collection_policy_fingerprint(config)
    latest = json.loads((snapdir / "latest.json").read_text(encoding="utf-8"))
    newest_hist = history.load_recent_snapshots(max_count=1)[0]

    # P1 #1: Both latest.json and the timestamped history file match caller policy.
    assert latest["config_fingerprint"] == expected_fp
    assert latest["snapshot"]["config_fingerprint"] == expected_fp
    assert newest_hist["config_fingerprint"] == expected_fp
    assert newest_hist["snapshot"]["config_fingerprint"] == expected_fp
    assert snapshot_matches_policy(latest, config) is True
    assert snapshot_matches_policy(newest_hist, config) is True
    assert latest["disabled_services"] == {"hermes": "operator off"}
    assert newest_hist["disabled_services"] == {"hermes": "operator off"}

    # latest.json retains carried-forward opencode-go in accounts and summary_lines.
    assert {a["provider"] for a in latest["accounts"]} == {"claude", "opencode-go"}
    assert any("opencode-go" in line for line in latest["summary_lines"])

    # Coupled P2 #2: Timestamped history file omits carried rows from accounts AND summary_lines.
    assert [a["provider"] for a in newest_hist["accounts"]] == ["claude"]
    assert newest_hist["account_count"] == 1
    assert any("claude" in line for line in newest_hist["summary_lines"])
    assert not any("opencode-go" in line for line in newest_hist["summary_lines"])


# ── P1 #2: operator-disabled services & disabled collectors never carry ──────


@pytest.mark.parametrize("disable_key", ["opencode-go", "oc-go"])
def test_operator_disabled_provider_is_never_skipped_for_cadence_or_carried_forward(tmp_path, monkeypatch, disable_key):
    snapdir = tmp_path / "snapshots"
    monkeypatch.setattr(history, "snapshot_dir", lambda: snapdir)
    monkeypatch.setattr(sampler, "state_path", lambda: tmp_path / "sampler-state.json")

    now = datetime.now(timezone.utc).replace(microsecond=0)
    t0 = now - timedelta(minutes=25)
    history.save_snapshot(Snapshot(collected_at=t0, accounts=[_go(t0, 20.0), _claude(t0, 10.0)]), [])

    prev_probe_at = (now - timedelta(minutes=10)).isoformat()
    state = {
        "tier": "idle",
        "last_sample_at": (now - timedelta(hours=2)).isoformat(),
        "last_full_at": (now - timedelta(hours=2)).isoformat(),
        "provider_state": {
            "opencode-go": {"last_sample_at": prev_probe_at, "empty_probes": 2},
        },
    }
    sampler.save_state(state)

    config: dict[str, Any] = {
        "disabled_services": {disable_key: "operator paused"},
        "attribution": {"ledger": False},
    }
    decision = sampler.decide(state, sampler.sampling_settings(config), now, config=config)
    assert "opencode-go" not in decision.skip_providers

    # Even if config_excluding_providers is called directly with an alias key,
    # the operator's disable reason must never be overwritten by CADENCE_SKIP_REASON.
    excluded_cfg = sampler.config_excluding_providers(config, ["opencode-go"])
    assert canonical_disabled_services(excluded_cfg) == {"opencode-go": "operator paused"}

    assert (
        sampler.run_sample(
            config,
            now=now,
            collect=_runner_like_collect(now, [_claude(now, 12.0), _go(now, 50.0)]),
            quiet=True,
        )
        == 0
    )

    latest = json.loads((snapdir / "latest.json").read_text(encoding="utf-8"))
    assert latest["disabled_services"] == {"opencode-go": "operator paused"}
    assert [a["provider"] for a in latest["accounts"]] == ["claude"]
    assert not any("opencode-go" in line for line in latest["summary_lines"])
    assert snapshot_matches_policy(latest, config) is True

    # Operator-disabled pass must not inflate empty_probes on the disabled provider.
    updated_state = sampler.load_state()
    assert updated_state["provider_state"]["opencode-go"]["empty_probes"] == 2
    assert updated_state["provider_state"]["opencode-go"]["last_sample_at"] == prev_probe_at


def test_single_provider_collector_disabled_is_not_carried_forward(tmp_path, monkeypatch):
    snapdir = tmp_path / "snapshots"
    monkeypatch.setattr(history, "snapshot_dir", lambda: snapdir)
    monkeypatch.setattr(sampler, "state_path", lambda: tmp_path / "sampler-state.json")

    now = datetime.now(timezone.utc).replace(microsecond=0)
    t0 = now - timedelta(minutes=20)
    history.save_snapshot(Snapshot(collected_at=t0, accounts=[_cline(t0, 35.0), _claude(t0, 10.0)]), [])
    state = {
        "tier": "idle",
        "last_sample_at": (now - timedelta(hours=2)).isoformat(),
        "last_full_at": (now - timedelta(hours=2)).isoformat(),
        "provider_state": {
            "clinepass": {"last_sample_at": (now - timedelta(minutes=5)).isoformat(), "empty_probes": 3},
        },
    }
    sampler.save_state(state)

    config: dict[str, Any] = {
        "collectors": {"clinepass": {"enabled": False}},
        "attribution": {"ledger": False},
    }
    decision = sampler.decide(state, sampler.sampling_settings(config), now, config=config)
    assert "clinepass" not in decision.skip_providers

    assert (
        sampler.run_sample(
            config,
            now=now,
            collect=_runner_like_collect(now, [_claude(now, 14.0)]),
            quiet=True,
        )
        == 0
    )
    latest = json.loads((snapdir / "latest.json").read_text(encoding="utf-8"))
    assert [a["provider"] for a in latest["accounts"]] == ["claude"]
    assert not any("clinepass" in line.lower() for line in latest["summary_lines"])
    assert snapshot_matches_policy(latest, config) is True


def test_multi_provider_disabled_source_collector_row_is_not_carried_forward(tmp_path, monkeypatch):
    """Disabling collectors.opencode_go drops stored opencode_go rows even when codexbar remains enabled."""
    snapdir = tmp_path / "snapshots"
    monkeypatch.setattr(history, "snapshot_dir", lambda: snapdir)
    monkeypatch.setattr(sampler, "state_path", lambda: tmp_path / "sampler-state.json")

    now = datetime.now(timezone.utc).replace(microsecond=0)
    t0 = now - timedelta(minutes=20)
    history.save_snapshot(
        Snapshot(collected_at=t0, accounts=[_go(t0, 20.0, source="opencode_go"), _claude(t0, 10.0)]),
        [],
    )
    # State without last_values exercises the _carried_accounts collector check;
    # state with last_values exercises decide() un-skipping for fallback collectors.
    state_no_last = {
        "tier": "idle",
        "last_sample_at": (now - timedelta(hours=2)).isoformat(),
        "last_full_at": (now - timedelta(hours=2)).isoformat(),
        "provider_state": {
            "opencode-go": {"last_sample_at": (now - timedelta(minutes=5)).isoformat(), "empty_probes": 3},
        },
    }
    config: dict[str, Any] = {
        "collectors": {"opencode_go": {"enabled": False}, "codexbar": {"enabled": True}},
        "attribution": {"ledger": False},
    }
    state_with_last = {
        **state_no_last,
        "last_values": {
            "opencode-go|t-e|OpenCode Go 5-hour": {
                "used": 20.0,
                "at": t0.isoformat(),
                "provider": "opencode-go",
                "source": "opencode_go",
                "label": "OpenCode Go 5-hour",
                "window_minutes": 300,
                "resets": (t0 + timedelta(hours=4)).isoformat(),
            }
        },
    }
    assert (
        "opencode-go"
        not in sampler.decide(state_with_last, sampler.sampling_settings(config), now, config=config).skip_providers
    )

    sampler.save_state(state_no_last)
    assert (
        sampler.run_sample(
            config,
            now=now,
            collect=_runner_like_collect(now, [_claude(now, 14.0)]),
            quiet=True,
        )
        == 0
    )
    latest = json.loads((snapdir / "latest.json").read_text(encoding="utf-8"))
    assert [a["provider"] for a in latest["accounts"]] == ["claude"]
    assert not any("opencode-go" in line for line in latest["summary_lines"])


# ── Coupled P2 #1: watch & serve reuse latest.json with carried rows ─────────


def test_watch_and_serve_disk_reuse_keep_carried_rows_from_latest_json(tmp_path, monkeypatch):
    snapdir = tmp_path / "snapshots"
    monkeypatch.setattr(history, "snapshot_dir", lambda: snapdir)
    monkeypatch.setattr(sampler, "state_path", lambda: tmp_path / "sampler-state.json")

    now = utcnow().replace(microsecond=0)
    go_at = now - timedelta(minutes=12)
    config: dict[str, Any] = {
        "analysis": {"persist_snapshots": True, "learn_from_history": False},
        "attribution": {"ledger": False},
    }
    history.save_snapshot(
        Snapshot(
            collected_at=go_at,
            accounts=[_go(go_at, 25.0), _claude(go_at, 10.0)],
            config_fingerprint=collection_policy_fingerprint(config),
        ),
        [],
        config=config,
    )
    sampler.save_state(
        {
            "tier": "idle",
            "last_sample_at": (now - timedelta(hours=2)).isoformat(),
            "last_full_at": (now - timedelta(hours=2)).isoformat(),
            "provider_state": {
                "opencode-go": {"last_sample_at": (now - timedelta(minutes=5)).isoformat(), "empty_probes": 3},
            },
        }
    )

    assert (
        sampler.run_sample(
            config,
            now=now,
            collect=_runner_like_collect(now, [_claude(now, 18.0)]),
            quiet=True,
        )
        == 0
    )

    # Confirm the timestamped history file stripped opencode-go, so only reading
    # latest.json can surface the carried row.
    assert [a["provider"] for a in history.load_recent_snapshots(max_count=1)[0]["accounts"]] == ["claude"]

    monkeypatch.setattr(watch, "run_collectors", lambda _c: pytest.fail("watch must reuse latest.json"))
    watch_snap, _alerts = watch.collect_watch_frame(config, max_age=600)
    by_prov = {a.provider: a for a in watch_snap.accounts}
    assert set(by_prov) == {"claude", "opencode-go"}
    assert by_prov["opencode-go"].windows[0].used_percent == 25.0
    assert by_prov["opencode-go"].collected_at == go_at

    monkeypatch.setattr(serve, "run_collectors", lambda _c: pytest.fail("serve must reuse latest.json"))
    state = serve._ServeState(config=config, max_age_seconds=600)
    payload = state.get_payload(refresh=False)
    assert payload["source"] == "cache"
    serve_by_prov = {a["provider"]: a for a in payload["snapshot"]["accounts"]}
    assert set(serve_by_prov) == {"claude", "opencode-go"}
    assert serve_by_prov["opencode-go"]["carried_forward"] is True
    assert any("opencode-go" in line for line in payload["snapshot"]["summary_lines"])


def test_watch_and_serve_fall_back_to_timestamped_snapshot_when_latest_json_is_absent(tmp_path, monkeypatch):
    snapdir = tmp_path / "snapshots"
    monkeypatch.setattr(history, "snapshot_dir", lambda: snapdir)

    now = utcnow().replace(microsecond=0)
    config: dict[str, Any] = {"analysis": {"persist_snapshots": True, "learn_from_history": False}}
    history.save_snapshot(
        Snapshot(
            collected_at=now,
            accounts=[_claude(now, 15.0)],
            config_fingerprint=collection_policy_fingerprint(config),
        ),
        [],
        config=config,
    )
    (snapdir / "latest.json").unlink()

    monkeypatch.setattr(watch, "run_collectors", lambda _c: pytest.fail("watch must fall back to history file"))
    watch_snap, _ = watch.collect_watch_frame(config, max_age=600)
    assert [a.provider for a in watch_snap.accounts] == ["claude"]

    monkeypatch.setattr(serve, "run_collectors", lambda _c: pytest.fail("serve must fall back to history file"))
    payload = serve._ServeState(config=config, max_age_seconds=600).get_payload(refresh=False)
    assert payload["source"] == "cache"
    assert [a["provider"] for a in payload["snapshot"]["accounts"]] == ["claude"]


# ── P2/P3 bonuses in _carried_accounts ───────────────────────────────────────


def test_carried_accounts_deduplicates_case_and_star_variants(tmp_path, monkeypatch):
    snapdir = tmp_path / "snapshots"
    monkeypatch.setattr(history, "snapshot_dir", lambda: snapdir)

    now = datetime(2026, 12, 19, 15, 0, 0, tzinfo=timezone.utc)
    t0 = now - timedelta(minutes=30)
    t_burst = now - timedelta(minutes=5)
    history.save_snapshot(Snapshot(collected_at=t0, accounts=[_go(t0, 20.0, account="Alice")]), [])
    history.save_snapshot(
        Snapshot(collected_at=t_burst, accounts=[_go(t_burst, 80.0, account="*alice")]),
        [],
        partial_providers=["opencode-go"],
    )

    carried = history._carried_accounts({"opencode-go"}, now=now, max_age=14400.0)
    assert len(carried) == 1
    assert carried[0]["windows"][0]["used_percent"] == 80.0
    assert carried[0]["carried_forward"] is True


def test_carried_accounts_finds_partial_newer_than_carried_row_but_older_than_latest_json(tmp_path, monkeypatch):
    """Audit Case J: T0=T-30m (20%), partial at T-16m (95%), T1=T-15m carried T0 -> T2 sees 95%."""
    snapdir = tmp_path / "snapshots"
    monkeypatch.setattr(history, "snapshot_dir", lambda: snapdir)

    now = datetime(2026, 12, 19, 15, 0, 0, tzinfo=timezone.utc)
    t0 = now - timedelta(minutes=30)
    t_partial = now - timedelta(minutes=16)
    t1 = now - timedelta(minutes=15)

    # T0 measured opencode-go at 20%, then T1 carried that T0 reading forward before
    # the T-16m partial landed on disk (e.g. concurrent burst write).
    history.save_snapshot(Snapshot(collected_at=t0, accounts=[_go(t0, 20.0)]), [])
    history.save_snapshot(
        Snapshot(collected_at=t1, accounts=[_claude(t1, 10.0)]),
        [],
        carry_providers=["opencode-go"],
    )
    history.save_snapshot(
        Snapshot(collected_at=t_partial, accounts=[_go(t_partial, 95.0)]),
        [],
        partial_providers=["opencode-go"],
    )

    carried = history._carried_accounts({"opencode-go"}, now=now, max_age=14400.0)
    assert len(carried) == 1
    assert carried[0]["windows"][0]["used_percent"] == 95.0
    assert carried[0]["collected_at"] == t_partial.isoformat()


def test_carried_accounts_recovers_from_partial_when_latest_json_collected_at_is_null(tmp_path, monkeypatch):
    """Audit Case D3: damaged/legacy latest.json with collected_at=null still scans recent partials."""
    snapdir = tmp_path / "snapshots"
    snapdir.mkdir(parents=True)
    monkeypatch.setattr(history, "snapshot_dir", lambda: snapdir)

    now = datetime(2026, 12, 19, 15, 0, 0, tzinfo=timezone.utc)
    t_partial = now - timedelta(minutes=8)
    (snapdir / "latest.json").write_text(json.dumps({"collected_at": None, "accounts": []}), encoding="utf-8")
    history.save_snapshot(
        Snapshot(collected_at=t_partial, accounts=[_go(t_partial, 75.0)]),
        [],
        partial_providers=["opencode-go"],
    )

    carried = history._carried_accounts({"opencode-go"}, now=now, max_age=14400.0)
    assert len(carried) == 1
    assert carried[0]["windows"][0]["used_percent"] == 75.0
    assert carried[0]["collected_at"] == t_partial.isoformat()

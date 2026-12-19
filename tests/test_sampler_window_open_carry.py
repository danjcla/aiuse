"""Sampler gaps behind two 2026-12-19 misses (aiuse-5ad, aiuse-5x2).

aiuse-5ad: ClinePass t-e read 0% at 13:57:22Z, five minutes into a fresh
5-hour window, and hit its cap by about 14:16Z. Nothing had moved, so the
provider stayed on the idle cadence and the next reading came at 14:17Z.

aiuse-5x2: a full sample that skipped opencode-go for cadence backoff wrote a
latest.json without its rows and with it under disabled_services, so
`aiuse --available` showed no OpenCode Go pool at all for about an hour.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from aiuse import cli, sampler
from aiuse.analysis import history
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot

T0 = datetime(2026, 12, 19, 13, 49, 20, tzinfo=timezone.utc)
OPENED = datetime(2026, 12, 19, 13, 51, 55, tzinfo=timezone.utc)
SETTINGS = sampler.sampling_settings({})


def _cline(at: datetime, used: float, resets: datetime | None, *, minutes: int = 300) -> Snapshot:
    return Snapshot(
        collected_at=at,
        accounts=[
            AccountUsage(
                source="clinepass",
                provider="clinepass",
                account="t-e",
                windows=[
                    QuotaWindow(label="ClinePass 5-hour", used_percent=used, window_minutes=minutes, resets_at=resets),
                    QuotaWindow(
                        label="ClinePass weekly",
                        used_percent=2.0,
                        window_minutes=10080,
                        resets_at=datetime(2026, 12, 20, 13, 35, 34, tzinfo=timezone.utc),
                    ),
                ],
            )
        ],
    )


def _advance(*snaps: Snapshot) -> dict[str, Any]:
    state: dict[str, Any] = {}
    for snap in snaps:
        state = sampler.advance_state(state, snap, SETTINGS, partial=False)
    return state


# ── aiuse-5ad: a short window that just opened is hot ──────────────────────


def test_a_five_hour_window_that_gains_a_reset_puts_the_provider_on_burst():
    state = _advance(
        _cline(T0, 0.0, None),
        _cline(datetime(2026, 12, 19, 13, 57, 22, tzinfo=timezone.utc), 0.0, OPENED + timedelta(hours=5)),
    )
    assert state["tier"] == "burst"
    assert state["hot"] == [{"provider": "clinepass", "source": "clinepass"}]
    assert any("opened" in m for m in state["moved"])


def test_a_new_cycle_after_the_old_window_ran_out_counts_as_opened():
    old_reset = T0 - timedelta(minutes=30)
    state = _advance(
        _cline(T0, 0.0, old_reset),
        _cline(T0 + timedelta(minutes=10), 3.0, T0 + timedelta(minutes=5, hours=5)),
    )
    assert state["tier"] == "burst"


def test_an_idle_rolling_reset_that_slides_forward_is_not_opened():
    # Some meters show an idle window as "resets 5 hours from now" every read.
    t1 = T0 + timedelta(minutes=20)
    state = _advance(_cline(T0, 0.0, T0 + timedelta(hours=5)), _cline(t1, 0.0, t1 + timedelta(hours=5)))
    assert state["tier"] == "idle"
    assert state["hot"] == []


def test_a_window_already_open_at_the_previous_reading_or_a_long_window_is_not_opened():
    resets = OPENED + timedelta(hours=5)
    steady = _advance(_cline(T0 + timedelta(minutes=5), 0.0, resets), _cline(T0 + timedelta(minutes=20), 0.0, resets))
    assert steady["tier"] == "idle"
    weekly = _advance(
        _cline(T0, 0.0, None, minutes=10080),
        _cline(T0 + timedelta(minutes=8), 0.0, OPENED + timedelta(days=7), minutes=10080),
    )
    assert weekly["tier"] == "idle"


def test_state_written_before_resets_were_tracked_does_not_fire():
    state = _advance(_cline(T0, 0.0, None))
    for value in state["last_values"].values():
        value.pop("resets")
    state = sampler.advance_state(
        state, _cline(T0 + timedelta(minutes=8), 0.0, OPENED + timedelta(hours=5)), SETTINGS, partial=False
    )
    assert state["tier"] == "idle"


# ── aiuse-5x2: a cadence-skipped provider keeps its rows ────────────────────


def _go(at: datetime, used: float) -> AccountUsage:
    return AccountUsage(
        source="opencode_go",
        provider="opencode-go",
        account="t-e",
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


def _claude(at: datetime) -> AccountUsage:
    return AccountUsage(
        source="cswap",
        provider="claude",
        account="a",
        windows=[QuotaWindow(label="weekly", used_percent=10.0, window_minutes=10080)],
    )


def _run_skipping_go(
    tmp_path, monkeypatch, *, go_age: timedelta, burst: tuple[timedelta, float] | None = None
) -> dict[str, Any]:
    snapdir = tmp_path / "snapshots"
    monkeypatch.setattr(sampler.history, "snapshot_dir", lambda: snapdir)
    monkeypatch.setattr(sampler, "state_path", lambda: tmp_path / "sampler-state.json")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    go_at = now - go_age
    history.save_snapshot(Snapshot(collected_at=go_at, accounts=[_go(go_at, 20.0), _claude(go_at)]), [])
    if burst is not None:
        burst_at = now - burst[0]
        history.save_snapshot(
            Snapshot(collected_at=burst_at, accounts=[_go(burst_at, burst[1])]), [], partial_providers=["opencode-go"]
        )
    sampler.save_state(
        {
            "tier": "idle",
            "last_sample_at": (now - timedelta(hours=2)).isoformat(),
            "last_full_at": (now - timedelta(hours=2)).isoformat(),
            # Probed 10 minutes ago and backed off; its stored rows are go_age old.
            "provider_state": {
                "opencode-go": {"last_sample_at": (now - timedelta(minutes=10)).isoformat(), "empty_probes": 3}
            },
        }
    )

    def fake_collect(cfg: dict[str, Any]) -> Snapshot:
        disabled = dict(cfg.get("disabled_services") or {})
        assert "opencode-go" in disabled, "the decision should skip opencode-go for cadence"
        snap = Snapshot(collected_at=now, accounts=[_claude(now)])
        snap.disabled_services = disabled  # what the runner records
        return snap

    config = {"attribution": {"ledger": False}}
    assert sampler.run_sample(config, now=now, collect=fake_collect, quiet=True) == 0
    return json.loads((snapdir / "latest.json").read_text())


def test_a_cadence_skip_keeps_the_providers_rows_and_is_not_recorded_as_disabled(tmp_path, monkeypatch):
    latest = _run_skipping_go(tmp_path, monkeypatch, go_age=timedelta(minutes=40))
    go = [a for a in latest["accounts"] if a["provider"] == "opencode-go"]
    assert len(go) == 1
    assert go[0]["carried_forward"] is True
    assert go[0]["windows"][0]["used_percent"] == 20.0
    assert datetime.fromisoformat(go[0]["collected_at"]) < datetime.fromisoformat(latest["collected_at"])
    assert "opencode-go" not in latest["disabled_services"]
    assert {a["provider"] for a in latest["accounts"]} == {"opencode-go", "claude"}


def test_carried_rows_reach_available_as_a_stale_pool(tmp_path, monkeypatch, capsys):
    _run_skipping_go(tmp_path, monkeypatch, go_age=timedelta(minutes=40))
    config = tmp_path / "config.toml"
    config.write_text("")
    cli.main(["--available", "--json", "-q", "--config", str(config)])
    payload = json.loads(capsys.readouterr().out)
    go = [p for p in payload["available"] + payload["unavailable"] if p["provider"] == "opencode-go"]
    assert len(go) == 1
    assert go[0]["age_seconds"] >= 40 * 60 - 5


def test_rows_older_than_the_carry_limit_are_not_carried(tmp_path, monkeypatch):
    latest = _run_skipping_go(tmp_path, monkeypatch, go_age=timedelta(hours=5))
    assert [a for a in latest["accounts"] if a["provider"] == "opencode-go"] == []
    assert "opencode-go" not in latest["disabled_services"]


def test_a_newer_burst_reading_is_carried_instead_of_the_older_full_one(tmp_path, monkeypatch):
    # Codex review on #96: full 20% at T-40m, burst 100% at T-5m, cadence skip at T.
    latest = _run_skipping_go(tmp_path, monkeypatch, go_age=timedelta(minutes=40), burst=(timedelta(minutes=5), 100.0))
    (go,) = [a for a in latest["accounts"] if a["provider"] == "opencode-go"]
    assert go["windows"][0]["used_percent"] == 100.0
    assert go["carried_forward"] is True
    age = datetime.fromisoformat(latest["collected_at"]) - datetime.fromisoformat(go["collected_at"])
    assert timedelta(minutes=4) < age < timedelta(minutes=6)


def test_carried_copies_are_not_evidence_of_a_frozen_meter(tmp_path):
    # Codex review on #96: one real reading plus carried copies across a span
    # with activity must not mark the meter frozen. Same setup as
    # test_incident_flat_with_agy_claude_turn_is_frozen, which freezes.
    from test_agy_claude_gpt_weekly_misread import NOW, _snap_at, _write_agy_turn

    from aiuse.analysis.selfdescribe import enrich_snapshot

    t0 = datetime(2026, 10, 18, 12, 1, 57, tzinfo=timezone.utc)
    t1 = datetime(2026, 10, 18, 13, 14, 20, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 18, 13, 34, 20, tzinfo=timezone.utc)
    log_dir = tmp_path / "acp-run"
    log_dir.mkdir()
    _write_agy_turn(log_dir, when=datetime(2026, 10, 18, 13, 0, 0, tzinfo=timezone.utc), model="claude-opus-5-5")

    def enriched(history: list[dict[str, Any]]) -> dict[str, Any]:
        return enrich_snapshot(
            json.loads(json.dumps(_snap_at(t2, used=59.0))),
            now=NOW,
            history=history,
            check_frozen=True,
            min_frozen_seconds=2700,
            acp_log_dir=str(log_dir),
        )

    real = [_snap_at(t, used=59.0) for t in (t0, t1, t2)]
    assert enriched(real)["accounts"][0].get("measurement_frozen") is True  # the control
    carried = [_snap_at(t0, used=59.0)]
    for t in (t1, t2):
        copy_snap = _snap_at(t, used=59.0)
        copy_snap["accounts"][0]["carried_forward"] = True
        carried.append(copy_snap)
    snap = enriched(carried)
    assert snap["accounts"][0].get("measurement_frozen") is not True
    assert snap["accounts"][0]["usable_now"] is True


def test_carried_rows_stay_out_of_the_timestamped_history_file(tmp_path, monkeypatch):
    # Codex review on #96: history analyses date rows by the file's
    # collected_at, so a carried copy there would be a phantom reading.
    latest = _run_skipping_go(tmp_path, monkeypatch, go_age=timedelta(minutes=40))
    assert any(a.get("carried_forward") for a in latest["accounts"])
    newest = history.load_recent_snapshots(max_count=1)[0]
    assert newest["collected_at"] == latest["collected_at"]
    assert [a["provider"] for a in newest["accounts"]] == ["claude"]
    assert [a["provider"] for a in newest["snapshot"]["accounts"]] == ["claude"]
    assert newest["account_count"] == 1

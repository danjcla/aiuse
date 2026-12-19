import json

import pytest

from aiuse import cli
from aiuse.collectors import openusage_sh, tokscale
from aiuse.collectors.base import CollectorError, CollectorNotInstalled
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot, utcnow
from aiuse.report import render_stderr_meta


def test_missing_optional_tool_raises_not_installed(monkeypatch):
    monkeypatch.setattr(tokscale, "which", lambda name: None)
    with pytest.raises(CollectorNotInstalled):
        tokscale.collect_tokscale()


def test_not_installed_is_a_collector_error():
    # Callers that catch CollectorError keep working unchanged.
    assert issubclass(CollectorNotInstalled, CollectorError)


def test_watch_footer_shows_uninstalled_tools_quietly_not_as_errors():
    snapshot = Snapshot(collected_at=utcnow(), uninstalled_tools=["tokscale", "caut"])
    footer = render_stderr_meta(snapshot, [], color=False, ai_note=False)
    assert "Optional, not installed (expected): tokscale, caut" in footer
    assert "Collector errors" not in footer


def test_real_collector_errors_still_listed_in_footer():
    snapshot = Snapshot(
        collected_at=utcnow(),
        collector_errors=["cswap: boom"],
        uninstalled_tools=["tokscale"],
    )
    footer = render_stderr_meta(snapshot, [], color=False, ai_note=False)
    assert "Collector errors:" in footer
    assert "  - cswap: boom" in footer


def test_openusage_sh_missing_is_optional(monkeypatch):
    monkeypatch.setattr(openusage_sh, "which", lambda _name: None)
    with pytest.raises(CollectorNotInstalled):
        openusage_sh.collect_openusage_sh()


@pytest.mark.parametrize("route", [False, True])
def test_cli_collects_with_only_supported_tools_on_path(monkeypatch, tmp_path, capsys, route):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for cmd in ("cswap", "codexbar", "tokscale"):
        path = bin_dir / cmd
        path.touch()
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    now = utcnow()
    account = AccountUsage(
        provider="codex",
        source="codexbar",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow("Codex weekly", remaining_percent=60, window_minutes=10080)],
    )
    snapshot = Snapshot(now, [account], uninstalled_tools=["caam", "openusage_sh"])
    monkeypatch.setattr(cli, "run_collectors", lambda _config: snapshot)
    args = ["--available", "--live"] if route else []
    assert cli.main([*args, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    if route:
        assert [pool["provider"] for pool in data["available"]] == ["codex"]
    else:
        assert [row["provider"] for row in data["snapshot"]["accounts"]] == ["codex"]
        assert data["snapshot"]["uninstalled_tools"] == ["caam", "openusage_sh"]


def test_doctor_only_counts_missing_supported_tools_as_problems(monkeypatch):
    monkeypatch.setattr(cli, "_openusage_http_ok", lambda **_kwargs: False)
    installed = {"cswap", "codexbar", "tokscale"}

    def lookup(name: str) -> str | None:
        return name if name in installed else None

    code, report = cli.diagnose({}, which_fn=lookup, probe=False)
    assert code == 0
    assert any("optional collector" in line for line in report)
    installed.remove("tokscale")
    assert cli.diagnose({}, which_fn=lookup, probe=False)[0] == 1

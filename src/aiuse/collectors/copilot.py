"""Read GitHub Copilot quota using the active GitHub CLI login."""

from __future__ import annotations

from typing import Any

from aiuse.analysis.floors import finite_number
from aiuse.models import (
    COPILOT_COMPLETIONS_WINDOW_ID,
    COPILOT_FREE_CHAT_WINDOW_ID,
    AccountUsage,
    BillingKind,
    QuotaWindow,
    parse_dt,
    utcnow,
)

from .base import CollectorError, run_json, which

_ENDPOINT = "copilot_internal/user"


def collect_copilot(*, timeout: float = 15.0) -> list[AccountUsage]:
    gh = which("gh")
    if not gh:
        return []
    try:
        payload = run_json([gh, "api", "--hostname", "github.com", _ENDPOINT], timeout=timeout)
    except CollectorError as exc:
        if any(instruction in str(exc) for instruction in ("gh auth login", "set the GH_TOKEN environment variable")):
            return []
        raise
    if not isinstance(payload, dict):
        raise CollectorError("GitHub Copilot quota response is not an object")

    snapshots = payload.get("quota_snapshots")
    if not isinstance(snapshots, dict):
        return []
    plan = _text(payload.get("copilot_plan"))
    is_free = payload.get("access_type_sku") == "free_limited_copilot" or (plan or "").casefold() == "free"
    reset_text = _text(payload.get("quota_reset_date_utc")) or _text(payload.get("quota_reset_date"))
    if not is_free:
        return []
    chat = snapshots.get("chat")
    credits = isinstance(chat, dict) and chat.get("token_based_billing") is True
    metrics = (
        (
            "chat",
            "GitHub Copilot Free chat credits" if credits else "GitHub Copilot Free chat messages",
            "credits" if credits else "requests",
        ),
        ("completions", "GitHub Copilot Free completions", "completions"),
    )
    windows = [
        window
        for key, label, unit in metrics
        if (window := _quota_window(key, label, unit, snapshots.get(key), reset_text)) is not None
    ]
    if not windows:
        return []
    return [
        AccountUsage(
            source="copilot",
            provider="copilot",
            account=_text(payload.get("login")),
            plan="Free",
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            windows=windows,
            collected_at=utcnow(),
        )
    ]


def _text(value: object) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _quota_window(key: str, label: str, unit: str, snapshot: Any, reset_text: str | None) -> QuotaWindow | None:
    if not isinstance(snapshot, dict) or snapshot.get("unlimited") is True or snapshot.get("has_quota") is False:
        return None

    entitlement = finite_number(snapshot.get("entitlement"))
    if entitlement is not None and entitlement <= 0:
        return None
    remaining = finite_number(snapshot.get("percent_remaining"))
    if remaining is None:
        count = finite_number(snapshot.get("quota_remaining"))
        if count is None:
            count = finite_number(snapshot.get("remaining"))
        if entitlement is None or count is None:
            return None
        remaining = count / entitlement * 100.0
    remaining = max(0.0, min(100.0, remaining))
    return QuotaWindow(
        label=label,
        used_percent=100.0 - remaining,
        remaining_percent=remaining,
        window_minutes=43200,
        window_id=COPILOT_COMPLETIONS_WINDOW_ID if key == "completions" else COPILOT_FREE_CHAT_WINDOW_ID,
        resets_at=parse_dt(reset_text),
        refill_capacity=entitlement,
        refill_capacity_unit=unit if entitlement is not None else None,
        raw={"resets_at": reset_text},
    )

"""Passive Paseo-agent-error scan: a provider refusal marks its pool exhausted.

Paseo agents are often the FIRST thing to hit a drained pool: their vendor
stream refuses while aiuse still reports the cached percentages (2026-11-12:
agents saw ``Individual quota reached. ... Resets in 141h24m34s.`` for the
antigravity pools while the quota endpoint still served yesterday's numbers).
The daemon keeps one state file per agent under
``~/.paseo/agents/<cwd-slug>/<uuid>.json`` carrying ``lastStatus``,
``lastError``, ``provider`` and ``runtimeInfo.model``; this module reads those
files only (no paseo call, no probe) and turns multi-day quota refusals into
the same exhaustion notes the acp-log scan (:mod:`aiuse.quota_refusals`)
produces, so ``--available`` fails closed after the first refusal. The reset
is parsed from the refusal text (``Resets in XhYmZs``) and anchored to the
file's ``updatedAt`` — the moment the daemon recorded the error — never to the
scan time.

A short vendor rate limit is NOT an exhaustion: the Pi z.ai 429
``{"code":"1302","message":"Rate limit reached for requests"}`` clears in
minutes. It is surfaced as a ``client_limits`` entry with a short cooldown
(state ``limited``; quota numbers and ``usable_now`` stay untouched — the
pi/z.ai route may already work again) and is never turned into an exhausted
pool note.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiuse.models import parse_dt, utcnow
from aiuse.quota_refusals import nominal_pool_family_for_acp_model

# How far back an error still counts as evidence for its pool. The note itself
# expires at its own reset time, so the lookback only bounds scan cost and
# staleness of the *evidence*, not the flip.
DEFAULT_LOOKBACK_HOURS = 24.0
_MAX_FILES = 200
# Multi-day reset threshold, same rationale as quota_refusals._MIN_RESET_HORIZON:
# shorter resets are burst/5h windows that client_limits surfaces without
# flipping the pool. The observed refusals are 141h (Gemini Argon weekly) and
# 42h (Claude/GPT weekly), both far above it.
_MIN_RESET_HORIZON = timedelta(hours=20)
# A vendor 429 without a multi-day reset is a short rate limit: bounded
# cooldown, never an exhausted pool.
THROTTLE_COOLDOWN_MINUTES = 10.0
_THROTTLE_COOLDOWN = timedelta(minutes=THROTTLE_COOLDOWN_MINUTES)
# How long an unknown-reset exhaustion (the OpenAI enforced spend limit) keeps
# the pool flipped: notes are advisory and expire, so the block re-opens after
# a day even if the operator never touches the limit — a fresh refusal (or the
# operator's own note-exhausted) re-closes it.
_UNKNOWN_RESET_FALLBACK = timedelta(hours=24)
# z.ai stamps its reset in its own local time with no offset ("Your limit will
# reset at 2026-11-13 06:14:11"): China Standard Time, UTC+8. The same reset
# aiuse reads from CodexBar as 22:14Z (2026-11-12 evidence).
ZAI_RESET_OFFSET = timedelta(hours=8)
_ZAI_USAGE_LIMIT = re.compile(
    r"usage limit reached for (?P<span>5 hour|5-hour|weekly).*?"
    r"reset at (?P<stamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})",
    re.IGNORECASE | re.DOTALL,
)

_EXHAUSTED_MARKERS = (
    "individual quota reached",
    "quota_exhausted",
    "resource_exhausted",
)
# Pi on the metered OpenAI API platform: "[System Error] Your organization has
# reached its configured enforced spend limit. Update your limit at
# https://platform.openai.com/settings/organization/limits." — an exhaustion
# with NO reset time: the block stands until the operator raises the limit, so
# the note carries a bounded fallback reset (see _UNKNOWN_RESET_FALLBACK).
_SPEND_LIMIT_MARKER = "enforced spend limit"
# Anthropic Console monthly API spend cap (HTTP 400 invalid_request_error):
# "You have reached your specified API usage limits. You will regain access on
# 2027-01-01 at 00:00 UTC." (or "specified workspace API usage limits").
_ANTHROPIC_SPEND_LIMIT = re.compile(
    r"you have reached your specified\s+(?:(?P<workspace>workspace)\s+)?api usage limits\.\s*"
    r"you will regain access on\s+(?P<date>\d{4}-\d{2}-\d{2})\s+at\s+"
    r"(?P<time>\d{2}:\d{2}(?::\d{2})?)\s+utc\b",
    re.IGNORECASE,
)
# Pi z.ai: `429: {"code":"1302","message":"Rate limit reached for requests"}`.
_THROTTLE_MARKERS = (
    "rate limit reached for requests",
    "1302",
)
_RESETS_IN = re.compile(r"resets in\s+((?:\d+\s*[dhms])+)", re.IGNORECASE)
_UNIT = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_UNIT_SECONDS = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}


def refusal_target(provider: str, model: str | None) -> tuple[str, str | None]:
    """The aiuse (provider, pool_family) a Paseo agent's refusal flips.

    Pi is a transport across several billing pools (same idea as
    route_agent.map_agent_to_provider): its model namespace decides.
    ``openai/*`` is the metered OpenAI API platform -> ``(pi, openai_api)``
    (never codex — the lead's ruling of 2026-11-12). ``zai/*``, ``cursor/*``,
    ``antigravity/*`` and ``xai-oauth/*`` flip that vendor's own pool, not
    pi's. A Claude Fable model is its own sublimit family, so a Fable refusal
    never marks the shared Claude pool exhausted (review finding F1).
    """
    if provider == "pi" and model and "/" in model:
        namespace, _, rest = model.partition("/")
        namespace = namespace.casefold()
        if namespace == "anthropic":
            return "omp", "claude"
        if namespace == "openai":
            return "pi", "openai_api"
        if namespace in ("zai", "cursor", "antigravity", "xai-oauth"):
            return namespace, nominal_pool_family_for_acp_model(namespace, rest or None)
    if provider == "claude" and model and "fable" in model.casefold():
        return provider, "fable"
    return provider, nominal_pool_family_for_acp_model(provider, model)


def paseo_agents_dir() -> Path:
    """The Paseo daemon's per-agent state files (read-only for this module)."""
    return Path.home() / ".paseo" / "agents"


def parse_resets_in_horizon(text: str) -> timedelta | None:
    """``Resets in 141h25m15s.`` -> the duration; None when the text has none."""
    match = _RESETS_IN.search(text)
    if match is None:
        return None
    total = 0.0
    for unit in _UNIT.finditer(match.group(1)):
        total += float(unit.group(1)) * _UNIT_SECONDS[unit.group(2).lower()]
    return timedelta(seconds=total)


def parse_zai_usage_limit(text: str) -> tuple[str, datetime] | None:
    """z.ai 429 code 1308: quota exhaustion with an absolute local reset time.

    ``Usage limit reached for 5 hour. Your limit will reset at YYYY-MM-DD
    HH:MM:SS`` (the span can also be weekly) -> ``(pool_family, reset)``. The
    stamp carries no timezone and is z.ai local time (UTC+8); unlike code 1302
    this is QUOTA, not a rate limit.
    """
    match = _ZAI_USAGE_LIMIT.search(text)
    if match is None:
        return None
    try:
        naive = datetime.strptime(match.group("stamp"), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    span = match.group("span").casefold()
    family = "weekly" if "week" in span else "5h"
    return family, naive.replace(tzinfo=timezone.utc) - ZAI_RESET_OFFSET


def parse_anthropic_spend_limit(text: str) -> tuple[str, datetime] | None:
    """Anthropic HTTP 400 spend-limit refusal -> ``(scope, resets_at_utc)``.

    ``scope`` is ``"workspace"`` for ``specified workspace API usage limits``
    and ``"organization"`` otherwise. Returns ``None`` when the wording or the
    UTC reset timestamp is absent or invalid (for example ``2027-02-30``).
    """
    match = _ANTHROPIC_SPEND_LIMIT.search(text)
    if match is None:
        return None
    stamp = f"{match.group('date')} {match.group('time')}"
    fmt = "%Y-%m-%d %H:%M:%S" if len(match.group("time")) == 8 else "%Y-%m-%d %H:%M"
    try:
        naive = datetime.strptime(stamp, fmt)
    except ValueError:
        return None
    scope = "workspace" if match.group("workspace") else "organization"
    return scope, naive.replace(tzinfo=timezone.utc)


def _pi_model_namespace(model: str | None) -> str | None:
    if not model or "/" not in model:
        return None
    namespace = model.partition("/")[0].strip().casefold()
    return namespace or None


def _anthropic_org_of(doc: Mapping[str, Any]) -> str | None:
    """Optional non-secret organization label recorded on a Paseo agent doc."""
    metadata = doc.get("metadata")
    if isinstance(metadata, Mapping):
        for key in ("anthropic_organization", "organization"):
            raw = metadata.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    runtime = doc.get("runtimeInfo")
    if isinstance(runtime, Mapping):
        for key in ("anthropicOrganization", "organization"):
            raw = runtime.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    labels = doc.get("labels")
    if isinstance(labels, Mapping):
        for key in ("anthropic.organization", "anthropic_organization"):
            raw = labels.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


def _same_refused_route(doc: Mapping[str, Any], note: Mapping[str, Any]) -> bool:
    """True when ``doc`` still reflects the same transport/pool that recorded ``note``."""
    doc_provider = _provider_of(dict(doc))
    doc_model = _model_of(dict(doc))
    ev_provider = str(note.get("evidence_provider") or "").strip().lower()
    raw_ev_model = note.get("evidence_model")
    ev_model = raw_ev_model.strip() if isinstance(raw_ev_model, str) and raw_ev_model.strip() else None
    if ev_provider:
        if doc_provider != ev_provider:
            return False
        if ev_provider == "pi":
            ev_ns = _pi_model_namespace(ev_model)
            if ev_ns is not None and _pi_model_namespace(doc_model) != ev_ns:
                return False
    if not doc_provider:
        return False
    target_provider, target_family = refusal_target(doc_provider, doc_model)
    note_provider = str(note.get("provider") or "").strip().lower()
    note_family = note.get("pool_family")
    if note_provider and target_provider != note_provider:
        return False
    if note_family and target_family and target_family != note_family:
        return False
    return True


def _recent_files(root: Path, since: datetime, limit: int) -> list[Path]:
    # The daemon nests state files one level deep: agents/<cwd-slug>/<uuid>.json.
    try:
        paths = [path for path in root.rglob("*.json") if path.is_file()]
    except OSError:
        return []
    recent: list[tuple[float, Path]] = []
    for path in paths:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime >= since.timestamp():
            recent.append((mtime, path))
    recent.sort(reverse=True)
    return [path for _mtime, path in recent[:limit]]


def _iter_error_docs(
    agents_dir: Path,
    *,
    lookback: timedelta,
    now: datetime,
    limit: int = _MAX_FILES,
    any_status: bool = False,
) -> list[tuple[Path, dict[str, Any]]]:
    """``(path, doc)`` per recent Paseo agent state file whose last run errored.

    ``any_status`` also takes a file whose ``lastError`` is set but whose
    ``lastStatus`` has moved on (a Pi agent that hit the Antigravity capacity
    error reads ``closed``, never ``error``: 2026-11-19 and 2026-11-21 files).
    """
    docs: list[tuple[Path, dict[str, Any]]] = []
    for path in _recent_files(agents_dir, now - lookback, limit):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            continue
        if not isinstance(doc, dict):
            continue
        if not any_status and str(doc.get("lastStatus") or "") != "error":
            continue
        error = doc.get("lastError")
        if not isinstance(error, str) or not error.strip():
            continue
        docs.append((path, doc))
    return docs


def _provider_of(doc: dict[str, Any]) -> str:
    raw_runtime = doc.get("runtimeInfo")
    runtime = raw_runtime if isinstance(raw_runtime, dict) else {}
    return str(doc.get("provider") or runtime.get("provider") or "").strip().lower()


def _model_of(doc: dict[str, Any]) -> str | None:
    raw_runtime = doc.get("runtimeInfo")
    runtime = raw_runtime if isinstance(raw_runtime, dict) else {}
    raw_config = doc.get("config")
    config = raw_config if isinstance(raw_config, dict) else {}
    model = runtime.get("model") or config.get("model")
    return str(model).strip() if isinstance(model, str) and model.strip() else None


def _event_time(doc: dict[str, Any]) -> datetime | None:
    return parse_dt(doc.get("updatedAt") or doc.get("lastActivityAt"))


def scan_paseo_quota_refusals(
    *,
    agents_dir: str | Path | None = None,
    lookback: timedelta = timedelta(hours=DEFAULT_LOOKBACK_HOURS),
    now: datetime | None = None,
    config: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Multi-day quota refusals seen by Paseo agents, newest first per pool.

    Shaped like :func:`aiuse.quota_refusals.scan_acp_quota_refusals` so
    ``load_active_notes`` can persist both into the same exhaustion-note store.
    """
    from aiuse.config import pi_anthropic_organization_name

    now = now or utcnow()
    root = Path(agents_dir).expanduser() if agents_dir else paseo_agents_dir()
    if not root.is_dir() or lookback.total_seconds() <= 0:
        return []
    found: dict[tuple[str, str | None], tuple[datetime, dict[str, Any]]] = {}
    for path, doc in _iter_error_docs(root, lookback=lookback, now=now):
        text = str(doc.get("lastError") or "")
        low = text.casefold()
        raw_provider = _provider_of(doc)
        raw_model = _model_of(doc)
        anthropic_limit = parse_anthropic_spend_limit(text)
        if anthropic_limit is not None:
            scope, resets_at = anthropic_limit
            if resets_at <= now:
                continue  # already reset; a fresh collector reading wins
            namespace = _pi_model_namespace(raw_model)
            if raw_provider != "pi" or namespace != "anthropic":
                continue  # keep claude subscriptions, OpenAI, and other Pi vendors unaffected
            if scope != "organization":
                continue  # workspace refusals must not block org-level claude-api pools without a verified binding
            org = _anthropic_org_of(doc) or pi_anthropic_organization_name(config)
            if org is None:
                continue  # fail closed without shared-organization evidence
            event = _event_time(doc) or now
            key = ("omp", "claude")
            if key in found and found[key][0] >= event:
                continue
            reason = (
                f"paseo agent error ({path.name}): Anthropic organization API spend limit reached"
                + (f" ({org})" if org else "")
                + f"; resets {resets_at.isoformat()}"
            )
            entry: dict[str, Any] = {
                "schema_version": "1.0",
                "provider": "omp",
                "pool_family": "claude",
                "resets_at": resets_at.isoformat(),
                "reason": reason,
                "created_at": now.isoformat(),
                "source": "agent-reported",
                "evidence": str(path),
                "evidence_provider": raw_provider,
                "evidence_model": raw_model,
                "refusal_kind": "monthly_spend_limit",
                "scope": "organization",
            }
            if org:
                entry["organization"] = org
            found[key] = (event, entry)
            continue
        if not any(marker in low for marker in _EXHAUSTED_MARKERS) and _SPEND_LIMIT_MARKER not in low:
            zai_limit = parse_zai_usage_limit(text)
            if zai_limit is None:
                continue
            span_family, resets_at = zai_limit
            if resets_at <= now:
                continue  # already reset; a fresh collector reading wins
            # Pi is a transport: pi + zai/glm-* must exhaust zai's 5h window,
            # not a residual pi pool (review F1, 2026-11-12).
            provider, _mapped = refusal_target(raw_provider or "zai", raw_model)
            family = span_family
            event = _event_time(doc) or now
            key = (provider, family)
            if key in found and found[key][0] >= event:
                continue
            found[key] = (
                event,
                {
                    "schema_version": "1.0",
                    "provider": provider,
                    "pool_family": family,
                    "resets_at": resets_at.isoformat(),
                    "reason": (
                        f"paseo agent error ({path.name}): z.ai usage limit reached "
                        f"({family} pool, code 1308); resets {resets_at.isoformat()}"
                    ),
                    "created_at": now.isoformat(),
                    "source": "agent-reported",
                    "evidence": str(path),
                    "evidence_provider": raw_provider,
                    "evidence_model": raw_model,
                },
            )
            continue
        if any(marker in low for marker in _THROTTLE_MARKERS):
            continue  # a short rate limit is never an exhausted pool
        provider = raw_provider
        if not provider:
            continue
        mapped_provider, mapped_family = refusal_target(provider, raw_model)
        if _SPEND_LIMIT_MARKER in low:
            # OpenAI platform enforced spend limit: no reset in the text — the
            # block stands until the operator raises the limit. Flip the
            # openai_api pool (never codex) with a bounded fallback reset.
            event = _event_time(doc) or now
            resets_at = now + _UNKNOWN_RESET_FALLBACK
            reason = (
                f"paseo agent error ({path.name}): enforced spend limit reached "
                "(metered OpenAI API platform; reset unknown until the operator raises the limit; "
                "note expires after 24h)"
            )
        else:
            delta = parse_resets_in_horizon(text)
            if delta is None or delta < _MIN_RESET_HORIZON:
                continue
            event = _event_time(doc)
            if event is None:
                continue
            resets_at = event + delta
            if resets_at <= now:
                continue  # already reset; a fresh collector reading wins anyway
            reason = f"paseo agent error ({path.name}): {text[:160]}"
        mapped_key = (mapped_provider, mapped_family)
        if mapped_key in found and found[mapped_key][0] >= event:
            continue
        found[mapped_key] = (
            event,
            {
                "schema_version": "1.0",
                "provider": mapped_provider,
                "pool_family": mapped_family,
                "resets_at": resets_at.astimezone().isoformat(),
                "reason": reason,
                "created_at": now.isoformat(),
                "source": "agent-reported",
                "evidence": str(path),
                "evidence_provider": raw_provider,
                "evidence_model": raw_model,
            },
        )
    ordered = sorted(found.values(), key=lambda pair: pair[0], reverse=True)
    return [refusal for _event, refusal in ordered]


# Antigravity's transient per-model capacity error, seen by Pi agents on
# 2026-11-21 at about 12:06Z while every quota window showed headroom and the
# same models answered 7 minutes later: "Antigravity API error (request-failed,
# endpoint=https://cloudcode-pa.googleapis.com, ...): This model is unavailable
# right now (Resource has been exhausted (e.g. check quota).) ... This is not
# necessarily an account quota wall." It has no reset time and is never a pool
# exhaustion; it is a short cooldown like the z.ai 1302 rate limit.
CAPACITY_COOLDOWN_MINUTES = 10.0
_CAPACITY_COOLDOWN = timedelta(minutes=CAPACITY_COOLDOWN_MINUTES)
_CAPACITY_MARKER = "resource has been exhausted"
_CAPACITY_CONTEXT = ("unavailable right now", "antigravity api error", "not necessarily an account quota wall")
_ERROR_MODEL = re.compile(r"model=(?P<model>[A-Za-z0-9._/+-]+)")


def scan_antigravity_capacity(
    *,
    agents_dir: str | Path | None = None,
    cooldown: timedelta = _CAPACITY_COOLDOWN,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """A recent Antigravity per-model capacity error as one ``client_limits`` entry.

    ``Resource has been exhausted (e.g. check quota)`` from cloudcode-pa with
    "This model is unavailable right now" is a service-side capacity signal,
    not the account's quota: the windows keep their numbers and ``usable_now``
    stays quota-based, so the entry only warns that a client failed lately and
    ages out after the cooldown. A real quota refusal (``Individual quota
    reached``, ``QUOTA_EXHAUSTED``) is the refusal scan's job and is skipped.
    """
    now = now or utcnow()
    root = Path(agents_dir).expanduser() if agents_dir else paseo_agents_dir()
    if not root.is_dir() or cooldown.total_seconds() <= 0:
        return None
    best: tuple[datetime, Path, dict[str, Any]] | None = None
    failed = 0
    models: dict[str, None] = {}
    for path, doc in _iter_error_docs(root, lookback=cooldown, now=now, any_status=True):
        text = str(doc.get("lastError") or "")
        low = text.casefold()
        if _CAPACITY_MARKER not in low or not any(ctx in low for ctx in _CAPACITY_CONTEXT):
            continue
        if any(marker in low for marker in _EXHAUSTED_MARKERS):
            continue
        event = _event_time(doc)
        if event is None or event < now - cooldown:
            continue
        failed += 1
        named = _ERROR_MODEL.search(text)
        model = named["model"] if named else _model_of(doc)
        if model:
            models[model.removeprefix("antigravity/")] = None
        if best is None or event > best[0]:
            best = (event, path, doc)
    if best is None:
        return None
    event, path, doc = best
    cooldown_until = event + cooldown
    minutes_ago = max(0, int((now - event).total_seconds() // 60))
    model_text = ", ".join(models) if models else "an antigravity model"
    return {
        "client": "paseo-agent",
        "kind": "capacity",
        "state": "limited",
        "source": "paseo-agent-error",
        "provider_hint": "antigravity",
        "last_limited_at": event.astimezone().isoformat(),
        "cooldown_until": cooldown_until.astimezone().isoformat(),
        "cooldown_minutes": round(cooldown.total_seconds() / 60, 1),
        "failed_attempts": failed,
        "models": list(models),
        "error": str(doc.get("lastError"))[:240],
        "evidence": str(path),
        "message": (
            f"a paseo agent got Antigravity's 'Resource has been exhausted' capacity error on {model_text} "
            f"{minutes_ago}m ago (limited until {cooldown_until.astimezone().isoformat()}); the service said "
            "this is not necessarily an account quota wall: the pool's quota numbers and usable_now are untouched; "
            "retry a different model or wait for the cooldown"
        ),
    }


def paseo_note_evidence_gone(evidence: str, *, note: Mapping[str, Any] | None = None) -> bool:
    """True when a note's Paseo evidence file no longer shows the refusal.

    The evidence file is the daemon's per-agent state: when the agent's next
    run succeeds (or the daemon clears the error), ``lastError`` is gone and
    the refusal is superseded by a fresh successful probe — the exhaustion
    note must stop holding the pool out before its reset (2026-11-12 goal).
    Non-Paseo evidence paths (acp logs) are never "gone" here: their notes
    expire by reset only.
    """
    try:
        path = Path(evidence).expanduser()
    except (OSError, ValueError):
        return False
    if paseo_agents_dir() not in path.parents and paseo_agents_dir() != path.parent:
        return False
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        if (
            note is not None
            and note.get("refusal_kind") == "monthly_spend_limit"
            and parse_dt(note.get("resets_at")) is not None
        ):
            return False  # deleting/archiving a tab does not prove a dated spend limit reset
        return True  # evidence deleted or unreadable: the refusal no longer stands
    if not isinstance(doc, dict):
        return True
    if note is not None and not _same_refused_route(doc, note):
        return False  # moving the agent to another provider/model is not recovery
    status = str(doc.get("lastStatus") or "")
    if status == "closed" and note is not None and note.get("refusal_kind") == "monthly_spend_limit":
        return False
    if status != "error":
        return True
    raw_text = str(doc.get("lastError") or "")
    text = raw_text.casefold()
    if not text:
        return True
    # 1308 is quota ("usage limit reached ... reset at"), not the 1302
    # rate limit. A live 1308 must keep its note until the stated reset
    # (review F2); a later 1302 on the same file does not.
    refusal_standing = (
        any(marker in text for marker in _EXHAUSTED_MARKERS)
        or _SPEND_LIMIT_MARKER in text
        or parse_zai_usage_limit(raw_text) is not None
        or parse_anthropic_spend_limit(raw_text) is not None
    ) and not any(marker in text for marker in _THROTTLE_MARKERS)
    return not refusal_standing


def scan_paseo_throttle(
    *,
    agents_dir: str | Path | None = None,
    cooldown: timedelta = _THROTTLE_COOLDOWN,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """A recent short Paseo-agent rate limit as one ``client_limits`` entry.

    The Pi z.ai 429 (``code 1302``, "Rate limit reached for requests") clears
    in minutes, so the entry ages out of the cooldown window exactly like the
    agy CLI lockout ages out of its lookback — and never flips the pool.
    """
    now = now or utcnow()
    root = Path(agents_dir).expanduser() if agents_dir else paseo_agents_dir()
    if not root.is_dir() or cooldown.total_seconds() <= 0:
        return None
    best: tuple[datetime, Path, dict[str, Any]] | None = None
    for path, doc in _iter_error_docs(root, lookback=cooldown, now=now):
        text = str(doc.get("lastError") or "")
        low = text.casefold()
        if not any(marker in low for marker in _THROTTLE_MARKERS):
            continue
        if any(marker in low for marker in _EXHAUSTED_MARKERS):
            continue  # an exhaustion is the refusal scan's job, not a cooldown
        event = _event_time(doc)
        if event is None or event < now - cooldown:
            continue
        if best is None or event > best[0]:
            best = (event, path, doc)
    if best is None:
        return None
    event, path, doc = best
    provider = _provider_of(doc) or "pi"
    model = _model_of(doc)
    cooldown_until = event + cooldown
    label = f"{provider}" + (f"/{model}" if model else "")
    minutes_ago = max(0, int((now - event).total_seconds() // 60))
    return {
        "client": "paseo-agent",
        "state": "limited",
        "source": "paseo-agent-error",
        "provider_hint": provider,
        "last_limited_at": event.astimezone().isoformat(),
        "cooldown_until": cooldown_until.astimezone().isoformat(),
        "cooldown_minutes": round(cooldown.total_seconds() / 60, 1),
        "error": str(doc.get("lastError"))[:240],
        "evidence": str(path),
        "message": (
            f"a paseo agent on {label} got a 429 rate limit {minutes_ago}m ago "
            f"(limited until {cooldown_until.astimezone().isoformat()}); a short rate limit, "
            "not quota exhaustion — the pool's quota numbers and usable_now are untouched; "
            "retry after fresh quota and client-availability checks, or wait for the cooldown"
        ),
    }

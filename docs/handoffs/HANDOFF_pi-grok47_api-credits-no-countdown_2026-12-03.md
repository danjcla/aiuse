# Handoff: api-credits row has no day countdown

File only. Do not dispatch another agent from this note.

## Session

- Harness: Pi (`PI_CODING_AGENT=true`)
- Model: `grok-4.7` via `xai-oauth`, reasoning `low`
- Session: `01a23b5c-d6dd-7094-b006-4e9245272473`
- Repo: `/Users/djbclark/src/aiuse`
- Branch: `main` at `91bd6d9`, tracking `origin/main`
- Dirty at write time: untracked `error.log` only. No code change.

## Question

The clock matrix line below has no day countdown:

```
empty  0 openai        gmail     api-credits             * [↓ 0 credits · prepaid (no reset)]
```

## Answer

Expected. That row is the Codex/OpenAI prepaid API-credit balance. CodexBar
sends a remaining-credit figure and no `resetsAt`. A countdown needs a reset
or expiry. With neither, the note is hard-coded.

- Collector string: `src/aiuse/collectors/codexbar.py` around the
  `codex-api-credits` window (`↓ {n} credits · prepaid (no reset)`).
- Matrix fallback when that pool has no clocks:
  `src/aiuse/report.py` inside `_build_matrix_rows`, pool id
  `codex_openai_api`.
- Locked by `test_codex_openai_api_row_hides_reset_credits_and_explains_no_reset`
  in `tests/test_report_layout.py`. The assertion includes
  `* [↓ 0 credits · prepaid (no reset)]`.

The `*` is the unknown-percent marker (no limit, so no used %). Credits do
not refill on a clock; they stay until spent. Inventing `And` would be wrong.
Subscription windows that do carry `resets_at` still get countdowns such as
`5d 3h` from `_countdown_from_reset`.

## Next step

None, unless a real expiry timestamp appears in the CodexBar credits payload.
Then thread that into `resets_at` and stop using the "(no reset)" phrase.

## Update 2026-12-22 (lead edge0ab3b)

Superseded in part: #79 ("Show expiry on empty OpenAI API credits row") added the
expiry countdown once `[credits.codex] expires_at` is configured, so that row
now reads `· expires in ~And Nh`. The "(no reset)" wording still applies when no
expiry is configured. Branch/commit facts above are as of 2026-12-03.

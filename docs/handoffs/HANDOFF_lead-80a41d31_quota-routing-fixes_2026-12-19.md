# Handoff: quota-routing fixes and 5.11.2/5.11.3 (lead 80a41d31, 2026-12-19)

Session: aiuse lead on bigmac (Paseo agent `80a41d31`). No open work is left
from this session; this file records what shipped and the lessons.

## A. What shipped

| Bead      | Fix                                                                                                                                               | PR       | Release |
| --------- | ------------------------------------------------------------------------------------------------------------------------------------------------- | -------- | ------- |
| aiuse-9ok | CodexBar's narrowed provider list no longer filters out the OpenCode Go collector job                                                             | #93      | 5.11.2  |
| aiuse-o7n | `--available` routes on burst readings and projects 5-hour-or-shorter windows to read time (`projected_*`, `projected_empty`)                     | #94      | 5.11.2  |
| aiuse-5ad | The sampler goes to its burst tier as soon as a short window opens                                                                                | #96      | 5.11.3  |
| aiuse-5x2 | Cadence-skipped providers are carried in `latest.json` (`carried_forward`), never into history                                                    | #96      | 5.11.3  |
| aiuse-120 | Pro API credits read "monthly grant"; "N limit resets"; OpenAI wallet rows renamed `api-balance` / `api-spend` and paired under POOL `openai-api` | #97, #98 | 5.11.3  |

## B. Verified live

1. The ClinePass t-e 5-hour cap at about 14:16Z was not a misreading. The
   window opened at 13:51:55Z, and it was read at 0% at 13:57:22Z. The cap was
   spent in the roughly 20-minute idle-cadence gap. That is aiuse-5ad.
2. The window-opened trigger fired live on vps-hub on 5.11.3:
   `2026-12-19T22:58:32Z full tier=burst … moved: antigravity Gemini 5-hour opened`.
   Before release, a replay of 215 real full samples gave 16 triggers, every one
   a real window start.

## C. Lessons

1. Gitleaks' `generic-api-key` rule flags documentation prose of the form
   a POOL/SCOPE pair written as two key=value assignments. CI scans every commit in the PR, so
   rewording in a follow-up commit is not enough: squash the branch, or allowlist
   the pattern. A `.gitleaks.toml` allowlist is cloud task 14 below.
2. `brew upgrade` on mac picked up the new formula only after `brew update`.

## D. Operator config on mac (not in the repo)

`[plans.pi] monthly_spend_limit = 200`, to match the ChatGPT Pro $200/month API
grant, and `[credits.codex] expires_at = "2027-01-16"`. Backups:
`config.toml.bak-20261219` and `config.toml.bak-20261219b`.

## E. Cloud-agent task list (WATCH all, 2026-12-19)

Fifteen copy-and-paste tasks were handed to WATCH all. Since then, PR #95 merged
(`17e5c08`), so task 1 (review #95) is obsolete. The "do not touch #95" limits
in the other tasks no longer apply. Open issues in scope: 68, 61, 30, 16, 14, 13, 11, 12 and 10, plus bead aiuse-dkq.

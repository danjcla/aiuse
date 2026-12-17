# Packaging `aiuse`

Distribution name / CLI: **`aiuse`**. Compatibility console script **`ai`**
calls the same entrypoint (`aiuse.ai_stub:main`).

External data sources stay separate installs (this package only ships the
aggregator CLI). Install all seven with:

```bash
./packaging/install-deps.sh
# or: just -f ~/ops/site-djbclark/justfile install-aiuse-deps
```

| Tool             | Typical install                                                                                                                                |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| **cswap**        | `uv tool install claude-swap`                                                                                                                  |
| **codexbar**     | `brew install --cask codexbar`                                                                                                                 |
| **caut**         | `cargo install --locked --git https://github.com/Dicklesworthstone/coding_agent_usage_tracker`                                                 |
| **caam**         | checksum-verified v0.1.23 tarball via `packaging/install-deps.sh` (https://github.com/Dicklesworthstone/coding_agent_account_manager/releases) |
| **openusage**    | `brew install --cask openusage` (+ optional CLI from app Settings; or leave app running for `:6736`)                                           |
| **openusage-sh** | `brew install janekbaraniewski/tap/openusage`; `install-deps.sh` creates the collision-safe `~/.local/bin/openusage-sh` wrapper                |
| **tokscale**     | PATH shim via `npx tokscale@latest` (created by `install-deps.sh`)                                                                             |

## Status

| Channel                              | Status                                                                            |
| ------------------------------------ | --------------------------------------------------------------------------------- |
| Editable / venv (`pip install -e .`) | Supported (dev)                                                                   |
| **pipx** from PyPI                   | Live: `pipx install aiuse` → https://pypi.org/project/aiuse/                      |
| **pipx** from GitHub                 | `pipx install 'git+https://github.com/frdminc/aiuse.git'`                         |
| **PyPI Trusted Publishing (OIDC)**   | **Live and verified** — see below                                                 |
| **Homebrew** personal tap            | Live: `brew install frdminc/aiuse/aiuse`                                          |
| homebrew-core                        | Not submitted                                                                     |
| **Nix flake**                        | Live: `nix run github:frdminc/aiuse` / `nix profile install github:frdminc/aiuse` |
| **Debian/Ubuntu `.deb`**             | Live: `aiuse_<version>_all.deb` on each GitHub release (`publish.yml` `deb` job)  |
| nixpkgs                              | Not submitted                                                                     |

## Version note

Git tag **`v2.0.0`** is historical (pre-rename `src/ai/`). First renamed PyPI
release was **`2.1.0`** (API token). **`2.1.1`** was the first release uploaded
by GitHub Actions via Trusted Publishing. See the [latest published release](https://github.com/frdminc/aiuse/releases/latest).

## Install (end users)

```bash
# preferred
pipx install aiuse

# Homebrew
brew install frdminc/aiuse/aiuse
```

For pipx upgrades, run `pipx upgrade aiuse`. On Homebrew 6, a fresh install
using the full formula name grants trust for that formula. For existing
installs that Homebrew reports as untrusted, grant formula-level trust before
upgrading:

```bash
brew trust --formula frdminc/aiuse/aiuse
brew upgrade frdminc/aiuse/aiuse
```

[Homebrew tap trust documentation](https://docs.brew.sh/Tap-Trust)

The caam collector (`aiuse.collectors.caam`) is part of the package, not a
separate extra. It shipped in **3.3.8** (PyPI and the Homebrew formula).
`aiuse.homebrew_formula` delegates to the Homebrew install when that install
contains `collectors/caam.py`. It does not call `brew`.

On this machine `~/.local/bin/aiuse` and `ai` are symlinks to the Homebrew
formula (`/opt/homebrew/bin/aiuse` and `ai`). The LaunchAgent uses the
`~/.local/bin` path. An older pipx copy must not own those names: it would
shadow the formula this machine uses to test a release.

## PyPI Trusted Publishing (OIDC) — how releases publish

**Preferred path for every release.** No PyPI token in GitHub Actions secrets.

| Piece              | Value                                                               |
| ------------------ | ------------------------------------------------------------------- |
| Workflow           | [`.github/workflows/publish.yml`](../.github/workflows/publish.yml) |
| Trigger            | GitHub Release `published`, or `workflow_dispatch`                  |
| GitHub Environment | `pypi` (repo Settings → Environments)                               |
| PyPI project       | [`aiuse`](https://pypi.org/project/aiuse/)                          |
| Publisher settings | https://pypi.org/manage/project/aiuse/settings/publishing/          |
| Owner              | `djbclark`                                                          |
| Repository         | `aiuse`                                                             |
| Workflow name      | `publish.yml`                                                       |
| Environment name   | `pypi`                                                              |

**Verified:** [Actions run for `v2.1.1`](https://github.com/frdminc/aiuse/actions/runs/30099193664)
uploaded https://pypi.org/project/aiuse/2.1.1/ with OIDC (no token).

If the publisher is ever removed, re-add it on the PyPI publishing settings page
with the table above (must match exactly). Keep the PyPI project name **`aiuse`**
(not `ai` — taken by Vercel’s AI SDK).

### Maintainer release flow (OIDC)

**Preferred:** one command (Python under the hood):

```bash
just release 2.1.16
# preview only:
just release 2.1.16 --dry-run
# or:
just release-dry 2.1.16
```

[`packaging/release.py`](../packaging/release.py) performs the full cut:

1. Bump `version` in `pyproject.toml` / `__version__` / `uv.lock`
2. Run pytest
3. Commit + push `main`
4. Annotated tag `vX.Y.Z` + push
5. `python -m build` and `gh release create` (triggers OIDC publish)
6. Wait for PyPI / `publish.yml`
7. Refresh in-repo Homebrew formula sha256, commit, push
8. Sync `~/src/homebrew-aiuse` tap when that clone exists
9. Trust the aiuse formula, force-refresh Homebrew and its just-pushed tap, and verify the tap formula is
   the requested version, upgrade this Mac, confirm its version, and run
   `brew test frdminc/aiuse/aiuse`
10. Confirm both `aiuse --version` and `ai --version` on PATH report the
    released version. The script does not run `pipx upgrade`, because a pipx
    copy in `~/.local/bin` would shadow the Homebrew formula. On this machine
    those names are symlinks to the Homebrew binaries. The Homebrew check above
    uses the formula prefix directly.

**Try the unreleased code first:** `./aiuse-test.sh [aiuse args]` runs `aiuse`
from this source tree (not the installed pipx/Homebrew copy), from any directory.

Useful flags: `--notes-file PATH`, `--notes '…'`, `--skip-tests`,
`--skip-pypi-wait`, `--skip-homebrew`, `--allow-dirty`,
`--tap-path PATH`.

**Changelog:** before `just release X.Y.Z`, add that version's entry to
[`CHANGELOG.md`](../CHANGELOG.md) (newest first, `Added` / `Changed` /
`Fixed`, plus the compare link at the bottom) and commit it. Pass the entry
as the GitHub release notes with `--notes-file`.

Release identifiers are always plain numeric `X.Y.Z`. The script accepts only
one deterministic step from the current version: the next patch (the usual
choice), the next minor with patch reset to zero, or the next major with minor
and patch reset to zero. A same-version run is allowed only to resume an
interrupted release. Major bumps require explicit operator approval plus
`--allow-major`. Pre-release suffixes, underscores, version skips, and Homebrew
`revision` suffixes are rejected or removed; fixes ship by incrementing the
package version instead.

Manual equivalent (historical):

1. Bump `version` in [`pyproject.toml`](../pyproject.toml) and `__version__` in
   [`src/aiuse/__init__.py`](../src/aiuse/__init__.py); `uv lock`.
2. `.venv/bin/python -m pytest -q` — green.
3. Commit, push `main` (use SSH if HTTPS lacks `workflow` scope for
   `.github/workflows/*` changes).
4. `git tag -a vX.Y.Z -m "…"` && `git push origin vX.Y.Z` (SSH ok).
5. Build and attach artifacts (optional but nice):

   ```bash
   uv run --with build python -m build
   gh release create vX.Y.Z dist/* --title "aiuse X.Y.Z" --notes "…"
   ```

6. The **publish** workflow runs on that Release and uploads to PyPI via OIDC.
   Confirm: `gh run list --workflow=publish.yml -L 1` and
   https://pypi.org/project/aiuse/.
7. Refresh Homebrew (below) and push the tap.

Do **not** re-run an old publish job for a version already on PyPI — uploads
will fail with “file already exists” even when OIDC is fine.

## Manual upload via secretspec (optional fallback)

Only for local/emergency publishes. Declarations:
[`secretspec.toml`](../secretspec.toml). Value in gitignored `.env` (dotenv).

```bash
secretspec set PYPI_TOKEN          # prompts if omitted
secretspec check -n --explain
uv run --with build python -m build
secretspec run --reason "publish aiuse to PyPI" -- \
  bash -lc 'uv publish --token "$PYPI_TOKEN" dist/*'
```

OIDC is the normal path; keep or revoke the API token as you prefer.

## Homebrew

Canonical formula in this repo:
[`packaging/homebrew/aiuse.rb`](../packaging/homebrew/aiuse.rb).

Tap: https://github.com/frdminc/homebrew-aiuse → `brew tap frdminc/aiuse`.

```bash
brew install frdminc/aiuse/aiuse
```

After each tagged release, update `url` / `sha256` in the in-repo formula and
sync `Formula/aiuse.rb` in the tap:

```bash
curl -sL "https://github.com/frdminc/aiuse/archive/refs/tags/vX.Y.Z.tar.gz" \
  | shasum -a 256
```

## Nix flake

[`flake.nix`](../flake.nix) builds aiuse with
`python3Packages.buildPythonApplication` from nixpkgs-unstable (pinned in
`flake.lock`; refresh with `nix flake update`). The version is read from
`pyproject.toml`, so `just release` needs no Nix edits. The build runs pytest
(three tests that execute repo shell scripts are deselected because the
sandbox has no `/usr/bin/env bash`) and checks `aiuse --version` and
`ai --version`. Bash and zsh completions are installed.

```bash
nix build .#aiuse && ./result/bin/aiuse --version
nix flake check
nix develop            # Python + uv + just + bun
```

CI (`test.yml` `nix` job) runs `nix flake check` on every push and PR. A
nixpkgs submission would reuse the same derivation with a `fetchFromGitHub`
source; it has not been submitted.

## Debian package

[`packaging/build_deb.py`](../packaging/build_deb.py) turns the pure-Python
wheel into `aiuse_<version>_all.deb`: the package goes to
`/usr/lib/python3/dist-packages`, `aiuse` and `ai` to `/usr/bin`, completions
to the bash-completion and zsh vendor directories. Dependencies come from the
distro (`python3 (>= 3.11)`, `python3-yaml`, `python3-requests`,
`python3-rich (>= 13)`), so Debian 12+ and Ubuntu 24.04+ are supported. The
`.deb` is byte-for-byte reproducible for a given wheel and
`SOURCE_DATE_EPOCH` (default: the wheel's newest member timestamp).

```bash
just deb                                     # wheel from this tree -> dist-deb/
python3 packaging/build_deb.py --wheel dist/aiuse-X.Y.Z-py3-none-any.whl
```

On every published release the `publish.yml` `deb` job builds the `.deb` from
the release's own wheel and uploads it with `gh release upload`. `test.yml`
builds, installs and runs the `.deb` on `ubuntu-latest`. For an older release
without a `.deb`, download its wheel and run the script with `--wheel`, then
`gh release upload vX.Y.Z dist-deb/aiuse_X.Y.Z_all.deb`.

## Config paths

- Config: `~/.config/aiuse/config.toml` (legacy `services.yaml` must not coexist)
- Snapshots: `~/.cache/aiuse/snapshots`

The old `~/.config/ai/` path is no longer read. If you still have files there:

```bash
mkdir -p ~/.config/aiuse
cp -n ~/.config/ai/* ~/.config/aiuse/
```

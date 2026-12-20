"""Unit tests for packaging/release.py helpers (no network / no git push)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
RELEASE_PY = ROOT / "packaging" / "release.py"


def _load_release():
    spec = importlib.util.spec_from_file_location("aiuse_release", RELEASE_PY)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aiuse_release"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def release():
    return _load_release()


def test_validate_version(release):
    release._validate_version("2.1.16")
    for invalid in ("v2.1.16", "2.1.16_1", "2.1.16-rc1", "not-a-version"):
        with pytest.raises(release.ReleaseError):
            release._validate_version(invalid)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("3.0.31", "3.0.31"),
        ("3.0.31", "3.0.32"),
        ("3.0.31", "3.1.0"),
    ],
)
def test_validate_version_increment_accepts_resume_patch_and_minor(current, target, release):
    release._validate_version_increment(current, target, allow_major=False)


@pytest.mark.parametrize(
    "target",
    ["3.0.30", "3.0.33", "3.1.1", "3.2.0", "4.0.1"],
)
def test_validate_version_increment_rejects_non_deterministic_target(target, release):
    with pytest.raises(release.ReleaseError):
        release._validate_version_increment("3.0.31", target, allow_major=False)


def test_validate_version_increment_requires_major_approval(release):
    with pytest.raises(release.ReleaseError, match="--allow-major"):
        release._validate_version_increment("3.0.31", "4.0.0", allow_major=False)
    release._validate_version_increment("3.0.31", "4.0.0", allow_major=True)


def test_open_release_https_url_rejects_non_release_urls(release):
    with pytest.raises(release.ReleaseError), release._open_release_https_url("file:///tmp/aiuse", timeout=1):
        pass
    with pytest.raises(release.ReleaseError), release._open_release_https_url("https://example.com/aiuse", timeout=1):
        pass


def test_rewrite_project_version(tmp_path: Path, release):
    (tmp_path / "src" / "aiuse").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text('name = "aiuse"\nversion = "1.0.0"\n', encoding="utf-8")
    (tmp_path / "src" / "aiuse" / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (tmp_path / "uv.lock").write_text('name = "aiuse"\nversion = "1.0.0"\n', encoding="utf-8")

    release._rewrite_project_version(tmp_path, "9.9.9")
    assert 'version = "9.9.9"' in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert '__version__ = "9.9.9"' in (tmp_path / "src" / "aiuse" / "__init__.py").read_text(encoding="utf-8")
    assert 'version = "9.9.9"' in (tmp_path / "uv.lock").read_text(encoding="utf-8")


def test_rewrite_homebrew_formula(tmp_path: Path, release):
    formula = tmp_path / "aiuse.rb"
    formula.write_text(
        'url "https://github.com/frdminc/aiuse/archive/refs/tags/v1.0.0.tar.gz"\n'
        "  revision 7\n"
        'sha256 "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n',
        encoding="utf-8",
    )
    release._rewrite_homebrew_formula(formula, "2.3.4", "b" * 64)
    text = formula.read_text(encoding="utf-8")
    assert 'url "https://github.com/frdminc/aiuse/archive/refs/tags/v2.3.4.tar.gz"' in text
    assert ("b" * 64) in text
    assert "revision" not in text

    # Legacy djbclark URLs are also rewritten to frdminc cleanly.
    formula.write_text(
        'url "https://github.com/djbclark/aiuse/archive/refs/tags/v1.0.0.tar.gz"\n'
        'sha256 "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n',
        encoding="utf-8",
    )
    release._rewrite_homebrew_formula(formula, "2.3.5", "c" * 64)
    legacy_text = formula.read_text(encoding="utf-8")
    assert 'url "https://github.com/frdminc/aiuse/archive/refs/tags/v2.3.5.tar.gz"' in legacy_text
    assert ("c" * 64) in legacy_text


def test_rewrite_packaging_version(tmp_path: Path, release):
    packaging = tmp_path / "docs" / "packaging.md"
    packaging.parent.mkdir()
    packaging.write_text(
        "by GitHub Actions via Trusted Publishing. Current published release: **`1.0.0`**.\n",
        encoding="utf-8",
    )

    release._rewrite_packaging_version(tmp_path, "2.1.20")

    assert "Current published release: **`2.1.20`**." in packaging.read_text(encoding="utf-8")


def test_find_publish_run_matches_tag(monkeypatch, release):
    import json

    payload = [
        {
            "databaseId": 1,
            "status": "completed",
            "conclusion": "success",
            "headBranch": "v2.1.15",
            "displayTitle": "aiuse 2.1.15",
            "event": "release",
        },
        {
            "databaseId": 2,
            "status": "in_progress",
            "conclusion": None,
            "headBranch": "v2.1.16",
            "displayTitle": "aiuse 2.1.16",
            "event": "release",
        },
    ]

    def fake_run(argv, **kwargs):  # noqa: ARG001
        from subprocess import CompletedProcess

        if argv[:3] == ["gh", "run", "list"]:
            return CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        return CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(release, "_run", fake_run)
    run = release._find_publish_run("2.1.16")
    assert run is not None
    assert run["databaseId"] == 2
    assert release._find_publish_run("9.9.9") is None


def test_upgrade_and_test_homebrew_uses_published_formula(monkeypatch, release, tmp_path: Path):
    calls: list[tuple[list[str], dict]] = []
    tap = tmp_path / "homebrew-aiuse"
    (tap / "Formula").mkdir(parents=True)
    (tap / "Formula" / "aiuse.rb").write_text(
        'url "https://github.com/frdminc/aiuse/archive/refs/tags/v2.1.18.tar.gz"\n',
        encoding="utf-8",
    )

    def fake_run(argv, **kwargs):
        from subprocess import CompletedProcess

        calls.append((argv, kwargs))
        stdout = ""
        if argv[:3] == ["brew", "--prefix", "frdminc/aiuse/aiuse"]:
            stdout = "/opt/homebrew/opt/aiuse\n"
        elif argv[:3] == ["brew", "--repository", "frdminc/aiuse"]:
            stdout = f"{tap}\n"
        if argv[-1:] == ["--version"]:
            stdout = "aiuse 2.1.18\n"
        return CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(release, "_run", fake_run)

    release._upgrade_and_test_homebrew("2.1.18", dry_run=False)

    assert [argv for argv, _kwargs in calls] == [
        ["brew", "trust", "--formula", "frdminc/aiuse/aiuse"],
        ["brew", "update", "--force"],
        ["brew", "--repository", "frdminc/aiuse"],
        ["git", "fetch", "origin", "main"],
        ["git", "merge", "--ff-only", "origin/main"],
        ["brew", "upgrade", "frdminc/aiuse/aiuse"],
        ["brew", "--prefix", "frdminc/aiuse/aiuse"],
        ["/opt/homebrew/opt/aiuse/bin/aiuse", "watch", "--once", "--no-color", "-q"],
        ["/opt/homebrew/opt/aiuse/bin/aiuse", "--version"],
        ["brew", "test", "frdminc/aiuse/aiuse"],
    ]


def test_sync_tap_fast_forwards_before_commit(monkeypatch, release, tmp_path: Path):
    calls: list[list[str]] = []
    tap = tmp_path / "homebrew-aiuse"
    tap.mkdir()
    formula = tmp_path / "aiuse.rb"
    formula.write_text("formula\n", encoding="utf-8")

    def fake_run(argv, **kwargs):
        from subprocess import CompletedProcess

        calls.append(argv)
        stdout = "M  Formula/aiuse.rb\n" if argv[:3] == ["git", "status", "--porcelain"] else ""
        return CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(release, "_run", fake_run)
    monkeypatch.setattr(release, "HOMEBREW_FORMULA", formula)

    release._sync_tap("3.6.1", tap_path=tap, dry_run=False)

    assert calls == [
        ["git", "fetch", "origin", "main"],
        ["git", "merge", "--ff-only", "origin/main"],
        ["git", "add", "Formula/aiuse.rb"],
        ["git", "status", "--porcelain"],
        ["git", "commit", "-m", "aiuse 3.6.1"],
        ["git", "push", "origin", "HEAD"],
    ]
    assert (tap / "Formula" / "aiuse.rb").read_text(encoding="utf-8") == "formula\n"


def test_verify_default_path_does_not_upgrade_pipx(monkeypatch, release):
    calls: list[tuple[list[str], dict]] = []

    def fake_run(argv, **kwargs):
        from subprocess import CompletedProcess

        calls.append((argv, kwargs))
        stdout = "aiuse 2.1.21\n" if argv[-1:] == ["--version"] else ""
        return CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(release, "_run", fake_run)

    release._verify_default_path("2.1.21", dry_run=False)

    assert [argv for argv, _kwargs in calls] == [
        ["aiuse", "--version"],
        ["ai", "--version"],
    ]


def test_main_resume_pushes_main_before_tag(monkeypatch, release):
    calls: list[str] = []
    args = SimpleNamespace(
        version="3.0.4",
        dry_run=False,
        allow_dirty=False,
        allow_major=False,
        skip_tests=False,
        notes=None,
        notes_file=None,
        skip_pypi_wait=True,
        skip_homebrew=True,
        tap_path=Path("/unused"),
        pypi_timeout=600,
    )
    monkeypatch.setattr(release, "parse_args", lambda argv: args)
    monkeypatch.setattr(release, "_validate_version", lambda version: None)
    monkeypatch.setattr(release, "_ensure_on_main", lambda: calls.append("ensure-main"))
    monkeypatch.setattr(release, "_ensure_clean_tree", lambda **kwargs: calls.append("ensure-clean"))
    monkeypatch.setattr(release, "_current_version", lambda: "3.0.4")
    monkeypatch.setattr(release, "_push_main", lambda **kwargs: calls.append("push-main"))
    monkeypatch.setattr(release, "_create_tag", lambda *args, **kwargs: calls.append("create-tag") or "v3.0.4")
    monkeypatch.setattr(release, "_default_notes", lambda version: "notes")
    monkeypatch.setattr(release, "_build_and_release", lambda *args, **kwargs: calls.append("release"))
    monkeypatch.setattr(release, "_verify_default_path", lambda *args, **kwargs: calls.append("verify"))

    assert release.main([]) == 0
    assert calls.index("push-main") < calls.index("create-tag")


def test_cleanup_interrupted_bump_restores_only_version_files(monkeypatch, release, tmp_path: Path):
    root = tmp_path / "repo"
    (root / "src" / "aiuse").mkdir(parents=True)
    (root / "docs").mkdir()
    files = {
        "pyproject.toml": 'version = "1.0.0"\n',
        "src/aiuse/__init__.py": '__version__ = "1.0.0"\n',
        "docs/packaging.md": "Current published release: 1.0.0\n",
        "uv.lock": 'name = "aiuse"\nversion = "1.0.0"\n',
        "other-staged.txt": "original\n",
        "other-dirty.txt": "original\n",
    }
    for name, content in files.items():
        (root / name).write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "initial",
        ],
        cwd=root,
        check=True,
    )
    for name in ("pyproject.toml", "src/aiuse/__init__.py", "docs/packaging.md", "uv.lock"):
        (root / name).write_text("interrupted bump\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "pyproject.toml", "src/aiuse/__init__.py", "docs/packaging.md", "uv.lock"],
        cwd=root,
        check=True,
    )
    (root / "other-staged.txt").write_text("keep staged\n", encoding="utf-8")
    subprocess.run(["git", "add", "other-staged.txt"], cwd=root, check=True)
    (root / "other-dirty.txt").write_text("keep dirty\n", encoding="utf-8")

    monkeypatch.setattr(release, "REPO_ROOT", root)
    monkeypatch.setattr(release, "PYPROJECT", root / "pyproject.toml")
    monkeypatch.setattr(release, "INIT_PY", root / "src" / "aiuse" / "__init__.py")
    monkeypatch.setattr(release, "UV_LOCK", root / "uv.lock")
    monkeypatch.setattr(release, "PACKAGING_DOC", root / "docs" / "packaging.md")
    release._cleanup_interrupted_bump()

    assert all(
        (root / name).read_text(encoding="utf-8") == files[name]
        for name in files
        if name not in {"other-staged.txt", "other-dirty.txt"}
    )
    assert (root / "other-staged.txt").read_text(encoding="utf-8") == "keep staged\n"
    assert (root / "other-dirty.txt").read_text(encoding="utf-8") == "keep dirty\n"
    assert (
        subprocess.run(
            ["git", "diff", "--cached", "--name-only"], cwd=root, check=True, text=True, capture_output=True
        ).stdout
        == "other-staged.txt\n"
    )
    assert (
        subprocess.run(["git", "diff", "--name-only"], cwd=root, check=True, text=True, capture_output=True).stdout
        == "other-dirty.txt\n"
    )


def test_run_tests_uses_uv_dev_extra_even_with_runtime_only_venv(monkeypatch, release, tmp_path: Path):
    venv_python = tmp_path / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("#!/bin/sh\necho 'No module named pytest' >&2\nexit 1\n", encoding="utf-8")
    venv_python.chmod(0o755)
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):  # noqa: ARG001
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(release, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(release, "_run", fake_run)

    release._run_tests(skip_tests=False, dry_run=False)

    assert calls == [["uv", "run", "--extra", "dev", "pytest", "-q"]]


def test_cleanup_bump_on_interrupt_restores_only_when_active(monkeypatch, release):
    cleaned: list[tuple[str, object]] = []
    monkeypatch.setattr(
        release,
        "_cleanup_interrupted_bump",
        lambda reason="", *, snapshot=None: cleaned.append((reason, snapshot)),
    )

    with pytest.raises(RuntimeError, match="before"):
        with release._cleanup_bump_on_interrupt(dry_run=True):
            raise RuntimeError("before")
    assert cleaned == []

    with pytest.raises(RuntimeError, match="after"):
        with release._cleanup_bump_on_interrupt(dry_run=True) as state:
            state["active"] = True
            raise RuntimeError("after")
    assert cleaned == [("failed before version commit", None)]

    cleaned.clear()
    with release._cleanup_bump_on_interrupt(dry_run=True) as state:
        state["active"] = True
        state["active"] = False
    assert cleaned == []


def test_main_restores_version_files_on_test_failure_and_allows_retry(monkeypatch, release, tmp_path: Path):
    root = tmp_path / "repo"
    (root / "src" / "aiuse").mkdir(parents=True)
    (root / "docs").mkdir()
    files = {
        "pyproject.toml": 'name = "aiuse"\nversion = "1.0.0"\n',
        "src/aiuse/__init__.py": '__version__ = "1.0.0"\n',
        "docs/packaging.md": "by GitHub Actions via Trusted Publishing. Current published release: **`1.0.0`**.\n",
        "uv.lock": 'name = "aiuse"\nversion = "1.0.0"\n',
    }
    for name, content in files.items():
        (root / name).write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=root, check=True)

    monkeypatch.setattr(release, "REPO_ROOT", root)
    monkeypatch.setattr(release, "PYPROJECT", root / "pyproject.toml")
    monkeypatch.setattr(release, "INIT_PY", root / "src" / "aiuse" / "__init__.py")
    monkeypatch.setattr(release, "UV_LOCK", root / "uv.lock")
    monkeypatch.setattr(release, "PACKAGING_DOC", root / "docs" / "packaging.md")

    venv_python = root / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("#!/bin/sh\necho 'No module named pytest' >&2\nexit 1\n", encoding="utf-8")
    venv_python.chmod(0o755)
    (root / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "ignore venv"], cwd=root, check=True)

    real_run = release._run
    attempts = 0
    seen_commands: list[list[str]] = []

    def fake_run(argv, **kwargs):
        nonlocal attempts
        seen_commands.append(list(argv))
        if argv == ["uv", "run", "--extra", "dev", "pytest", "-q"]:
            attempts += 1
            if attempts == 1:
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(release, "_run", fake_run)
    monkeypatch.setattr(release, "_push_main", lambda **kwargs: None)
    monkeypatch.setattr(release, "_create_tag", lambda version, **kwargs: f"v{version}")
    monkeypatch.setattr(release, "_default_notes", lambda version: "notes")
    monkeypatch.setattr(release, "_build_and_release", lambda *args, **kwargs: None)
    monkeypatch.setattr(release, "_verify_default_path", lambda *args, **kwargs: None)

    argv = ["1.0.1", "--skip-pypi-wait", "--skip-homebrew"]
    with pytest.raises(subprocess.CalledProcessError):
        release.main(argv)

    assert attempts == 1
    assert all((root / name).read_text(encoding="utf-8") == content for name, content in files.items())
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=root,
        check=True,
        text=True,
        capture_output=True,
    ).stdout
    assert status == ""
    assert not any(cmd[0] == str(venv_python) for cmd in seen_commands)

    # Retrying without --allow-dirty succeeds cleanly after the rollback.
    assert release.main(argv) == 0
    assert attempts == 2
    assert 'version = "1.0.1"' in (root / "pyproject.toml").read_text(encoding="utf-8")
    assert '__version__ = "1.0.1"' in (root / "src" / "aiuse" / "__init__.py").read_text(encoding="utf-8")
    assert "Current published release: **`1.0.1`**." in (root / "docs" / "packaging.md").read_text(encoding="utf-8")
    assert 'version = "1.0.1"' in (root / "uv.lock").read_text(encoding="utf-8")
    log_head = subprocess.run(
        ["git", "log", "-n", "1", "--pretty=%s"],
        cwd=root,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    assert log_head == "Bump version to 1.0.1"


def _init_release_repo(tmp_path: Path, monkeypatch, release) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "repo"
    (root / "src" / "aiuse").mkdir(parents=True)
    (root / "docs").mkdir()
    files = {
        "pyproject.toml": 'name = "aiuse"\nversion = "1.0.0"\n',
        "src/aiuse/__init__.py": '__version__ = "1.0.0"\n',
        "docs/packaging.md": "by GitHub Actions via Trusted Publishing. Current published release: **`1.0.0`**.\n",
        "uv.lock": 'name = "aiuse"\nversion = "1.0.0"\n',
    }
    for name, content in files.items():
        (root / name).write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=root, check=True)

    monkeypatch.setattr(release, "REPO_ROOT", root)
    monkeypatch.setattr(release, "PYPROJECT", root / "pyproject.toml")
    monkeypatch.setattr(release, "INIT_PY", root / "src" / "aiuse" / "__init__.py")
    monkeypatch.setattr(release, "UV_LOCK", root / "uv.lock")
    monkeypatch.setattr(release, "PACKAGING_DOC", root / "docs" / "packaging.md")
    return root, files


def test_allow_dirty_preserves_preexisting_version_file_edits_and_index(monkeypatch, release, tmp_path: Path):
    root, _files = _init_release_repo(tmp_path, monkeypatch, release)

    # Mixed staged + unstaged edit in pyproject.toml
    py_staged = 'name = "aiuse"\nversion = "1.0.0"\n# staged note\n'
    py_worktree = 'name = "aiuse"\nversion = "1.0.0"\n# staged note\n# unstaged note\n'
    (root / "pyproject.toml").write_text(py_staged, encoding="utf-8")
    subprocess.run(["git", "add", "pyproject.toml"], cwd=root, check=True)
    (root / "pyproject.toml").write_text(py_worktree, encoding="utf-8")

    # Unstaged-only edit in docs/packaging.md
    doc_worktree = (
        "by GitHub Actions via Trusted Publishing. Current published release: **`1.0.0`**.\nkeep unstaged doc note\n"
    )
    (root / "docs" / "packaging.md").write_text(doc_worktree, encoding="utf-8")

    # Staged-only edit in uv.lock
    lock_staged = 'name = "aiuse"\nversion = "1.0.0"\n# keep staged lock note\n'
    (root / "uv.lock").write_text(lock_staged, encoding="utf-8")
    subprocess.run(["git", "add", "uv.lock"], cwd=root, check=True)

    real_run = release._run

    def fake_run(argv, **kwargs):
        if argv == ["uv", "run", "--extra", "dev", "pytest", "-q"]:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[:2] == ["git", "commit"]:
            raise subprocess.CalledProcessError(1, argv)
        return real_run(argv, **kwargs)

    monkeypatch.setattr(release, "_run", fake_run)

    with pytest.raises(subprocess.CalledProcessError):
        release.main(["1.0.1", "--allow-dirty", "--skip-pypi-wait", "--skip-homebrew"])

    assert (root / "pyproject.toml").read_text(encoding="utf-8") == py_worktree
    assert (root / "docs" / "packaging.md").read_text(encoding="utf-8") == doc_worktree
    assert (root / "uv.lock").read_text(encoding="utf-8") == lock_staged
    assert (root / "src" / "aiuse" / "__init__.py").read_text(encoding="utf-8") == '__version__ = "1.0.0"\n'

    staged_py = subprocess.run(
        ["git", "show", ":pyproject.toml"], cwd=root, check=True, text=True, capture_output=True
    ).stdout
    staged_lock = subprocess.run(
        ["git", "show", ":uv.lock"], cwd=root, check=True, text=True, capture_output=True
    ).stdout
    staged_names = subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=root, check=True, text=True, capture_output=True
    ).stdout.splitlines()
    unstaged_names = subprocess.run(
        ["git", "diff", "--name-only"], cwd=root, check=True, text=True, capture_output=True
    ).stdout.splitlines()

    assert staged_py == py_staged
    assert staged_lock == lock_staged
    assert sorted(staged_names) == ["pyproject.toml", "uv.lock"]
    assert sorted(unstaged_names) == ["docs/packaging.md", "pyproject.toml"]


def test_main_rolls_back_partial_mid_bump_failure(monkeypatch, release, tmp_path: Path):
    root, files = _init_release_repo(tmp_path, monkeypatch, release)

    # Break docs/packaging.md marker so _rewrite_packaging_version fails after
    # _rewrite_project_version has already written pyproject.toml, __init__.py, and uv.lock.
    broken_doc = "missing published release line\n"
    (root / "docs" / "packaging.md").write_text(broken_doc, encoding="utf-8")
    subprocess.run(["git", "add", "docs/packaging.md"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "break doc marker"], cwd=root, check=True)

    with pytest.raises(release.ReleaseError, match="docs/packaging.md"):
        release.main(["1.0.1", "--skip-tests", "--skip-pypi-wait", "--skip-homebrew"])

    for name in ("pyproject.toml", "src/aiuse/__init__.py", "uv.lock"):
        assert (root / name).read_text(encoding="utf-8") == files[name]
    assert (root / "docs" / "packaging.md").read_text(encoding="utf-8") == broken_doc
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=root, check=True, text=True, capture_output=True
    ).stdout
    assert status == ""


def test_interrupt_handler_is_signal_safe_and_masks_signals_during_restore(monkeypatch, release, tmp_path: Path):
    import inspect
    import os
    import signal

    root, files = _init_release_repo(tmp_path, monkeypatch, release)
    original_handler = signal.getsignal(signal.SIGTERM)
    observed: list[tuple[str, object, bool]] = []
    real_cleanup = release._cleanup_interrupted_bump

    def spy_cleanup(reason="", *, snapshot=None):
        in_handler = any(frame.function == "handle_interrupt" for frame in inspect.stack())
        observed.append((reason, signal.getsignal(signal.SIGTERM), in_handler))
        real_cleanup(reason, snapshot=snapshot)

    monkeypatch.setattr(release, "_cleanup_interrupted_bump", spy_cleanup)

    with pytest.raises(release.ReleaseError, match="interrupted by SIGTERM"):
        with release._cleanup_bump_on_interrupt() as state:
            state["active"] = True
            release._bump_version("1.0.1", dry_run=False)
            os.kill(os.getpid(), signal.SIGTERM)

    assert observed == [("interrupted during version bump", signal.SIG_IGN, False)]
    assert signal.getsignal(signal.SIGTERM) is original_handler
    assert all((root / name).read_text(encoding="utf-8") == content for name, content in files.items())

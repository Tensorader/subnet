"""Fast-forward the checkout to origin/main and reinstall it.

The running validator restarts itself after a successful fast-forward so the
new ``neurons/validator.py`` is the code that continues.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys

_INIT_REL = "Tensorader/__init__.py"
_VERSION_RE = re.compile(r"""^__version__\s*=\s*['"]([^'"]+)['"]""", re.M)

# Tensorader/etc.py sits one directory under the subnet git root.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def _read_version(text: str) -> str:
    match = _VERSION_RE.search(text)
    if not match:
        raise ValueError("__version__ not found")
    return match.group(1)


def _try_version(text: str) -> str:
    try:
        return _read_version(text)
    except ValueError:
        return "?"


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_EDITOR"] = "true"
    return env


def _git(repo: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=True,
        env=_git_env(),
    )


def _pip_install(repo: str) -> int:
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "install", "-e", "."],
        cwd=repo,
        env={**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1"},
    )
    return int(proc.returncode)


def _emit(message: str) -> None:
    print(message, flush=True)


def _manual_command(repo: str) -> str:
    root = shlex.quote(repo)
    python = shlex.quote(sys.executable)
    return (
        f"cd {root} && GIT_TERMINAL_PROMPT=0 git pull --ff-only origin main"
        f" && {python} -m pip install -e ."
    )


def update() -> int | None:
    """Fast-forward to ``origin/main`` when this checkout is behind it.

    Returns ``None`` when this process already contains ``origin/main`` (or
    auto-update is disabled). Returns ``0`` when new commits were fast-forwarded
    into the worktree — the caller must restart so it runs the new validator.
    Any other integer is a failed update; the current process keeps running.
    """
    flag = os.environ.get("TENSORADER_AUTO_UPDATE", "1").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return None

    repo = _REPO_ROOT
    cmd = _manual_command(repo)
    fetched = _git(repo, "fetch", "origin", "main")
    if fetched.returncode != 0:
        _emit(f"Update failed. Please manually update using command:\n{cmd}")
        return fetched.returncode

    # Equal, or we already have every commit on origin/main (local is ahead).
    if _git(repo, "merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD").returncode == 0:
        return None

    local_version = "?"
    init_path = os.path.join(repo, _INIT_REL)
    try:
        with open(init_path, encoding="utf-8") as handle:
            local_version = _try_version(handle.read())
    except OSError:
        pass
    shown = _git(repo, "show", f"FETCH_HEAD:{_INIT_REL}")
    remote_version = _try_version(shown.stdout) if shown.returncode == 0 else "?"
    local_sha = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip() or "?"
    remote_sha = _git(repo, "rev-parse", "--short", "FETCH_HEAD").stdout.strip() or "?"
    _emit(f"Updating... {local_version} ({local_sha}) -> {remote_version} ({remote_sha})")

    merged = _git(repo, "merge", "--ff-only", "FETCH_HEAD")
    if merged.returncode != 0:
        _emit(f"Update failed. Please manually update using command:\n{cmd}")
        return merged.returncode

    pip_status = _pip_install(repo)
    if pip_status != 0:
        _emit(
            "Code updated, but pip install failed. Restarting onto the new "
            f"validator code anyway.\n{cmd}"
        )
    else:
        _emit("Update succeeded")
    # The worktree now has the new neurons/validator.py. Always restart so
    # this process does not keep running the pre-pull code in memory.
    return 0


def isnew(_ss58: str) -> bool:
    """Deprecated Investing strat-file watcher."""
    return False

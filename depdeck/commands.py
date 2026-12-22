"""Run the `gh` and `git` command-line tools."""

import json
import os
import subprocess


class GhError(Exception):
    """A user-facing error from GitHub, git, the cache or the configuration."""


def run_gh(*args, cwd=None):
    env = {**os.environ, "GH_PROMPT_DISABLED": "1"}
    if cwd is not None:
        env.pop("GH_REPO", None)
    try:
        result = subprocess.run(
            ["gh", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env=env, cwd=cwd, timeout=120, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GhError(f"Could not run gh: {exc}") from exc
    if result.returncode:
        raise GhError((result.stderr or result.stdout or "gh failed").strip())
    return result.stdout


def run_git(*args, ok=(0,), cwd=None):
    try:
        result = subprocess.run(
            ["git", "--no-pager", *args], capture_output=True, text=True,
            errors="surrogateescape", stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, cwd=cwd, timeout=120, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GhError(f"Could not run git: {exc}") from exc
    if result.returncode not in ok:
        raise GhError((result.stderr or result.stdout or "git failed").strip())
    return result.stdout


def api_json(*args, cwd=None):
    output = run_gh(*args, cwd=cwd) if cwd is not None else run_gh(*args)
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise GhError("GitHub returned invalid JSON") from exc

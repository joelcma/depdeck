"""The `depdeck` command."""

import argparse
import curses
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from .commands import GhError
from .config import load_config, resolve_repository
from .dashboard import Dashboard
from .github import MultiRepository
from .storage import Cache, IgnoredPulls, cache_scope


def main():
    parser = argparse.ArgumentParser(
        prog="depdeck",
        description="A terminal dashboard for Dependabot and other bot pull requests.",
    )
    parser.add_argument("--config", help="YAML configuration file (default: ./.depdeck.yml if it exists)")
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("DepDeck requires an interactive terminal.", file=sys.stderr)
        return 1
    try:
        cache_dir = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        cache, scopes, cache_errors = None, [], []
        try:
            cache = Cache(cache_dir / "depdeck" / "cache.sqlite3")
        except GhError as exc:
            cache_errors.append(str(exc))
        default_config = Path.cwd() / ".depdeck.yml"
        filename = args.config if args.config is not None else (
            str(default_config) if default_config.exists() else None
        )
        if filename is not None:
            paths, view, usernames, merge_method = load_config(filename)
            repositories = []
            for path in paths:
                try:
                    repository, warnings = resolve_repository(path, cache, True)
                    repositories.append(replace(repository, usernames=usernames))
                    cache_errors.extend(warnings)
                except GhError as exc:
                    raise GhError(f"{path}: {exc}") from exc
            repo = MultiRepository(repositories, view, merge_method)
        else:
            repo, warnings = resolve_repository(None, cache, False)
            cache_errors.extend(warnings)
        state_dir = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        ignored = IgnoredPulls(state_dir / "depdeck" / "ignored.json")
        if cache:
            repositories = repo.repositories if isinstance(repo, MultiRepository) else [repo]
            for repository in repositories:
                try:
                    scopes.append(cache_scope(repository))
                except GhError as exc:
                    scopes.append(None)
                    cache_errors.append(f"{repository.name}: {exc}")
        with ThreadPoolExecutor(max_workers=2) as executor:
            curses.wrapper(lambda screen: Dashboard(
                screen, repo, executor, ignored, cache, scopes, "; ".join(cache_errors) or None
            ).run())
    except (GhError, curses.error) as exc:
        print(f"DepDeck: {exc}", file=sys.stderr)
        return 1
    return 0

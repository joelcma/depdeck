"""Load the YAML config and find the GitHub repository behind a folder."""

import hashlib
import json
import os
from pathlib import Path

from . import commands
from .commands import GhError
from .github import Repository


def load_config(filename):
    """Validate a YAML config; return (paths, view, usernames, merge_method)."""
    try:
        import yaml
    except ImportError as exc:
        raise GhError("YAML configuration requires PyYAML; install requirements.txt") from exc
    path = Path(filename).expanduser().resolve()
    try:
        with path.open(encoding="utf-8") as file:
            config = yaml.safe_load(file)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise GhError(f"Could not read config {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise GhError("Config must be a mapping with repositories and view")
    unknown = set(config) - {"repositories", "view", "usernames", "merge_method"}
    if unknown:
        raise GhError("Unknown config keys: " + ", ".join(sorted(map(str, unknown))))
    paths = config.get("repositories")
    if not isinstance(paths, list) or not paths or any(
        not isinstance(item, str) or not item.strip() for item in paths
    ):
        raise GhError("Config repositories must be a non-empty list of folder paths")
    view = config.get("view", "grouped")
    if view not in ("grouped", "tabs"):
        raise GhError("Config view must be 'grouped' or 'tabs'")
    usernames = config.get("usernames")
    if "usernames" in config:
        if not isinstance(usernames, list) or not usernames or any(
            not isinstance(name, str) or not name.strip() for name in usernames
        ):
            raise GhError("Config usernames must be a non-empty list of usernames")
        usernames = tuple(name.strip() for name in usernames)
    merge_method = config.get("merge_method")
    if "merge_method" in config and merge_method not in ("merge", "squash", "rebase"):
        raise GhError("Config merge_method must be 'merge', 'squash', or 'rebase'")
    resolved = []
    for item in paths:
        directory = Path(item).expanduser()
        directory = (path.parent / directory).resolve()
        if not directory.is_dir():
            raise GhError(f"Repository folder does not exist: {directory}")
        if directory in resolved:
            raise GhError(f"Duplicate repository folder: {directory}")
        resolved.append(directory)
    return [str(directory) for directory in resolved], view, usernames, merge_method


def workspace_key(path, configured):
    """Fingerprint the local git setup that decides which GitHub repo `gh` targets."""
    directory = str(Path(path or Path.cwd()).resolve())
    override = None if configured else os.environ.get("GH_REPO")
    root = commands.run_git("rev-parse", "--show-toplevel", cwd=directory, ok=(0, 128)).strip()
    if not root and not override:
        return None
    git_config, remotes, upstream = [], "", ""
    if root:
        config = commands.run_git("config", "--list", "--show-origin", cwd=directory)
        git_config = [line for line in config.splitlines()
                      if line.partition("\t")[2].lower().startswith(("remote.", "url.", "gh."))]
        remotes = commands.run_git("remote", "-v", cwd=directory)
        branch = commands.run_git("branch", "--show-current", cwd=directory).strip()
        if branch:
            upstream = commands.run_git("config", "--get", f"branch.{branch}.remote",
                                        cwd=directory, ok=(0, 1)).strip()
    parts = [directory, root, git_config, remotes, upstream, override,
             os.environ.get("GH_HOST"), os.environ.get("GH_CONFIG_DIR")]
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def resolve_repository(path, cache, configured):
    """Return the Repository for a folder, using the cache to skip `gh repo view`."""
    warnings = []
    try:
        key = workspace_key(path, configured) if cache else None
    except GhError as exc:
        key = None
        warnings.append(str(exc))
    if key:
        try:
            entry = cache.get(key, "repository")
        except GhError as exc:
            entry = None
            warnings.append(str(exc))
        if entry:
            _, data = entry
            if (isinstance(data, dict) and isinstance(data.get("name"), str)
                    and "/" in data["name"] and isinstance(data.get("host"), str)
                    and data["host"]):
                return Repository(data["name"], data["host"], path), warnings
            warnings.append("Invalid cached repository identity")
    repo = Repository.current(path) if path is not None else Repository.current()
    if key:
        try:
            cache.put(key, "repository", "", {"name": repo.name, "host": repo.host})
        except GhError as exc:
            warnings.append(str(exc))
    return repo, warnings

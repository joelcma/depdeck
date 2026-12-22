#!/usr/bin/env python3
"""DepDeck: a curses dashboard for Dependabot and other bot pull requests.

DepDeck talks to GitHub through the `gh` CLI, so it uses whatever account and
host `gh` is authenticated with. The module is organised top to bottom as:

- constants and GraphQL queries
- local state: ignored PRs and the SQLite cache
- configuration loading and repository resolution
- PR description rendering (GitHub HTML to plain text)
- `gh`/`git` subprocess helpers
- `Repository` (one GitHub repository) and `MultiRepository` (several)
- drawing helpers and the curses `Dashboard`
- `main()`
"""

import argparse
import curses
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import quote, urlsplit


POLL_SECONDS = 30
MAX_POLL_SECONDS = 10 * 60
CACHE_RETENTION_SECONDS = 7 * 24 * 60 * 60
# Terminals at least this many usable columns wide show the list and details side by side.
SPLIT_WIDTH = 80
# Pull requests compared against their base branch per GraphQL request.
COMPARE_BATCH_SIZE = 40
ESCAPE = 27

QUERY = """
query($owner: String!, $name: String!, $state: PullRequestState!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    mergeCommitAllowed
    squashMergeAllowed
    rebaseMergeAllowed
    pullRequests(first: 100, after: $endCursor, states: [$state],
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url state mergedAt headRefName headRefOid baseRefName baseRefOid
        headRepository { nameWithOwner }
        author { login __typename }
        mergeable mergeStateStatus reviewDecision
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      }
    }
  }
}
"""

DETAIL_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      bodyHTML headRefOid
      commits(last: 1) {
        nodes { commit { statusCheckRollup {
          contexts(first: 100, after: $endCursor) {
            pageInfo { hasNextPage endCursor }
            nodes {
              __typename
              ... on CheckRun { name status conclusion detailsUrl }
              ... on StatusContext { context state targetUrl }
            }
          }
        } } }
      }
    }
  }
}
"""

REVIEW_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      state headRefOid reviewDecision
      viewerLatestReview { state }
      latestOpinionatedReviews(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { state }
      }
    }
  }
}
"""

FAILED_CHECKS = {"FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE",
                 "ACTION_REQUIRED", "STALE", "CANCELLED"}


class GhError(Exception):
    """A user-facing error from GitHub, git, the cache or the configuration."""


def raise_graphql_errors(response):
    if response.get("errors"):
        raise GhError("; ".join(error["message"] for error in response["errors"]))


class IgnoredPulls:
    """PRs the user has chosen to dim, persisted as JSON (host, repo, number) triples."""

    def __init__(self, path=None):
        self.path = path
        self.keys = set()
        if path is not None:
            try:
                with path.open(encoding="utf-8") as file:
                    entries = json.load(file)
            except FileNotFoundError:
                return
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise GhError(f"Could not read ignored PRs {path}: {exc}") from exc
            if not isinstance(entries, list) or any(
                not isinstance(entry, list) or len(entry) != 3
                or not all(isinstance(value, str) and value for value in entry[:2])
                or type(entry[2]) is not int or entry[2] <= 0
                for entry in entries
            ):
                raise GhError(f"Invalid ignored PRs file: {path}")
            self.keys = {tuple(entry) for entry in entries}

    def toggle(self, key):
        keys = self.keys.copy()
        if key in keys:
            keys.remove(key)
        else:
            keys.add(key)
        if self.path is not None:
            temporary = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.path.parent, delete=False
                ) as file:
                    temporary = file.name
                    json.dump(sorted(keys), file)
                    file.write("\n")
                os.replace(temporary, self.path)
            except OSError as exc:
                raise GhError(f"Could not save ignored PRs {self.path}: {exc}") from exc
            finally:
                if temporary is not None and os.path.exists(temporary):
                    os.unlink(temporary)
        self.keys = keys
        return key in keys


class Cache:
    """A small SQLite key-value store for snapshots, details and diffs.

    Entries are keyed by a scope (see `cache_scope`), a kind and an item, and
    expire after CACHE_RETENTION_SECONDS.
    """

    def __init__(self, path):
        self.path = path
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            with closing(self.connect()) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS entries "
                    "(scope TEXT, kind TEXT, item TEXT, saved REAL, data TEXT, "
                    "PRIMARY KEY (scope, kind, item))"
                )
                db.execute("DELETE FROM entries WHERE saved < ?",
                           (time.time() - CACHE_RETENTION_SECONDS,))
        except (OSError, sqlite3.Error) as exc:
            raise GhError(f"Could not initialize cache: {exc}") from exc

    def connect(self):
        return sqlite3.connect(self.path, timeout=1)

    def get(self, scope, kind, item=""):
        try:
            with closing(self.connect()) as db:
                row = db.execute(
                    "SELECT saved, data FROM entries WHERE scope = ? AND kind = ? AND item = ?",
                    (scope, kind, str(item)),
                ).fetchone()
            if not row:
                return None
            if type(row[0]) not in (int, float) or not math.isfinite(row[0]):
                raise GhError("Invalid cache entry timestamp")
            return row[0], json.loads(row[1])
        except (OSError, sqlite3.Error, UnicodeError, TypeError, json.JSONDecodeError) as exc:
            raise GhError(f"Could not read cache: {exc}") from exc

    def put(self, scope, kind, item, data, saved=None):
        try:
            with closing(self.connect()) as db, db:
                db.execute(
                    "INSERT OR REPLACE INTO entries (scope, kind, item, saved, data) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (scope, kind, str(item), time.time() if saved is None else saved, json.dumps(data)),
                )
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            raise GhError(f"Could not write cache: {exc}") from exc

    def delete(self, scope, kind, item=""):
        try:
            with closing(self.connect()) as db, db:
                db.execute("DELETE FROM entries WHERE scope = ? AND kind = ? AND item = ?",
                           (scope, kind, str(item)))
        except (OSError, sqlite3.Error) as exc:
            raise GhError(f"Could not invalidate cache: {exc}") from exc


def cache_scope(repo):
    """Hash host, repository, author filter and credential so caches never mix."""
    token = repo.gh("auth", "token", "--hostname", repo.host).strip()
    if not token:
        raise GhError(f"Could not identify credentials for {repo.host}")
    parts = [repo.host.lower(), repo.name.lower(), token,
             sorted(name.casefold() for name in repo.usernames) if repo.usernames else None]
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def workspace_key(path, configured):
    """Fingerprint the local git setup that decides which GitHub repo `gh` targets."""
    directory = str(Path(path or Path.cwd()).resolve())
    override = None if configured else os.environ.get("GH_REPO")
    root = run_git("rev-parse", "--show-toplevel", cwd=directory, ok=(0, 128)).strip()
    if not root and not override:
        return None
    git_config, remotes, upstream = [], "", ""
    if root:
        config = run_git("config", "--list", "--show-origin", cwd=directory)
        git_config = [line for line in config.splitlines()
                      if line.partition("\t")[2].lower().startswith(("remote.", "url.", "gh."))]
        remotes = run_git("remote", "-v", cwd=directory)
        branch = run_git("branch", "--show-current", cwd=directory).strip()
        if branch:
            upstream = run_git("config", "--get", f"branch.{branch}.remote",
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


class DescriptionText(HTMLParser):
    """Convert GitHub's rendered PR description HTML into readable plain text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.lists = []
        self.links = []
        self.preformatted = False
        self.hidden = 0
        self.cells = 0

    def write(self, text):
        if text:
            self.parts.append(text)

    def newline(self, blank=False):
        if not self.parts:
            return
        trailing = 0
        for part in reversed(self.parts):
            trailing += len(part) - len(part.rstrip("\n"))
            if part.strip("\n"):
                break
        self.write("\n" * max(0, (2 if blank else 1) - trailing))

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            if tag in ("script", "style"):
                self.hidden += 1
            return
        if tag in ("script", "style"):
            self.hidden = 1
        elif tag in ("p", "blockquote", "details", "summary", "div",
                     "h1", "h2", "h3", "h4", "h5", "h6"):
            self.newline(blank=tag in ("p", "h1", "h2", "h3", "h4", "h5", "h6"))
        elif tag == "pre":
            self.newline(blank=True)
            self.preformatted = True
        elif tag in ("ul", "ol"):
            self.newline()
            self.lists.append([tag, 0])
        elif tag == "li":
            self.newline()
            indent = "  " * max(0, len(self.lists) - 1)
            if self.lists and self.lists[-1][0] == "ol":
                self.lists[-1][1] += 1
                marker = f"{self.lists[-1][1]}. "
            else:
                marker = "- "
            self.write(indent + marker)
        elif tag == "a":
            self.links.append((dict(attrs).get("href"), len(self.parts)))
        elif tag == "img":
            self.write(dict(attrs).get("alt") or "")
        elif tag == "br":
            self.newline()
        elif tag == "hr":
            self.newline(blank=True)
            self.write("---")
            self.newline(blank=True)
        elif tag == "tr":
            self.newline()
            self.cells = 0
        elif tag in ("td", "th"):
            if self.cells:
                self.write(" | ")
            self.cells += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.hidden:
            if tag in ("script", "style"):
                self.hidden -= 1
            return
        if tag == "a" and self.links:
            href, start = self.links.pop()
            label = "".join(self.parts[start:]).strip()
            if href and label and href != label and not href.startswith("#"):
                self.write(f" ({href})")
        elif tag == "pre":
            self.preformatted = False
            self.newline(blank=True)
        elif tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
            self.newline()
        elif tag in ("li", "p", "blockquote", "details", "summary", "div", "tr",
                     "h1", "h2", "h3", "h4", "h5", "h6"):
            self.newline()

    def handle_data(self, data):
        if self.hidden:
            return
        if self.preformatted:
            self.write(data)
            return
        text = re.sub(r"\s+", " ", data)
        if not self.parts or self.parts[-1].endswith(("\n", " ")):
            text = text.lstrip()
        self.write(text)

    def text(self):
        return "".join(self.parts).strip("\n")


def format_description(html):
    parser = DescriptionText()
    parser.feed(html)
    parser.close()
    return parser.text()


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


@dataclass(frozen=True)
class Repository:
    """One GitHub repository, reached through `gh` from an optional local folder.

    `update`, `merge` and `delete_branch` are tied to the PR head SHA they are
    given. `close` and `checkout` are not, so call `verify_open` before them.
    """

    name: str
    host: str
    path: Optional[str] = None
    usernames: Optional[Tuple[str, ...]] = None

    @classmethod
    def current(cls, path=None):
        args = ("repo", "view", "--json", "nameWithOwner,url")
        data = api_json(*args, cwd=path) if path is not None else api_json(*args)
        host = urlsplit(data["url"]).hostname
        if not host or "/" not in data["nameWithOwner"]:
            raise GhError("Could not determine the current GitHub repository")
        return cls(data["nameWithOwner"], host, path)

    def gh(self, *args):
        return run_gh(*args, cwd=self.path) if self.path is not None else run_gh(*args)

    def graphql(self, *args):
        return api_json(*args, cwd=self.path) if self.path is not None else api_json(*args)

    def api(self, endpoint, *args):
        return self.gh("api", "--hostname", self.host, endpoint, *args)

    def worktree_changes(self, pr=None):
        root = run_git("rev-parse", "--show-toplevel", cwd=self.path).rstrip("\n")
        status = run_git("-C", root, "status", "--porcelain=v1", "--untracked-files=all")
        if not status:
            return root, ""
        staged = run_git("-C", root, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-color")
        unstaged = run_git("-C", root, "diff", "--no-ext-diff", "--no-textconv", "--no-color")
        untracked = run_git("-C", root, "ls-files", "--others", "--exclude-standard", "-z")
        previews = []
        for path in filter(None, untracked.split("\0")):
            previews.append(run_git(
                "-C", root, "diff", "--no-index", "--no-ext-diff", "--no-textconv",
                "--no-color", "--", "/dev/null", path, ok=(0, 1),
            ))
        parts = ["WORKTREE STATUS\n" + status]
        if staged:
            parts.append("STAGED CHANGES\n" + staged)
        if unstaged:
            parts.append("UNSTAGED CHANGES\n" + unstaged)
        if previews:
            parts.append("UNTRACKED CHANGES\n" + "\n".join(previews))
        return root, "\n".join(parts)

    def checkout(self, pr, root, expected_changes):
        current_root, changes = self.worktree_changes()
        if current_root != root or changes != expected_changes:
            raise GhError("Local changes changed; check out again to review them")
        stashed = False
        if changes:
            before = run_git("-C", root, "rev-parse", "--verify", "--quiet", "refs/stash", ok=(0, 1))
            try:
                run_git("-C", root, "stash", "push", "--include-untracked",
                        "-m", f"DepDeck before checkout PR #{pr['number']}")
                stashed = True
                after = run_git("-C", root, "rev-parse", "--verify", "--quiet", "refs/stash", ok=(0, 1))
                if not after or after == before:
                    raise GhError("Git did not confirm a new stash")
                if run_git("-C", root, "status", "--porcelain=v1", "--untracked-files=all"):
                    raise GhError("The working tree still has changes")
            except GhError as exc:
                raise GhError(f"Stash may have changed the working tree; checkout aborted: {exc}") from exc
        try:
            self.gh("pr", "checkout", str(pr["number"]), "--repo", f"{self.host}/{self.name}")
        except GhError as exc:
            if stashed:
                raise GhError(f"Changes were stashed, but checkout failed: {exc}") from exc
            raise

    def matches_author(self, author):
        author = author or {}
        login = (author.get("login") or "").casefold()
        if not login:
            return False
        is_bot = author.get("__typename") == "Bot"
        if self.usernames is None:
            return is_bot and login in ("dependabot", "dependabot[bot]")
        for username in self.usernames:
            name = username.casefold()
            if login == name:
                return True
            bot_login = login[:-5] if login.endswith("[bot]") else login
            bot_name = name[:-5] if name.endswith("[bot]") else name
            if is_bot and bot_login == bot_name:
                return True
        return False

    def pulls(self, state):
        owner, name = self.name.split("/", 1)
        args = [
            "api", "graphql", "--hostname", self.host, "-f", f"query={QUERY}",
            "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"state={state}",
        ]
        if state == "OPEN":
            args += ["--paginate", "--slurp"]
        response = self.graphql(*args)
        pages = response if state == "OPEN" else [response]
        pulls = []
        methods = []
        for page in pages:
            raise_graphql_errors(page)
            repo = page.get("data", {}).get("repository")
            if not repo:
                raise GhError(f"GitHub could not access repository {self.name}")
            methods = [
                method for field, method in (
                    ("mergeCommitAllowed", "merge"),
                    ("squashMergeAllowed", "squash"),
                    ("rebaseMergeAllowed", "rebase"),
                ) if repo[field]
            ]
            pulls.extend(
                pr for pr in repo["pullRequests"]["nodes"]
                if self.matches_author(pr.get("author"))
            )
        return pulls, methods

    def refresh(self):
        opened, methods = self.pulls("OPEN")
        merged, _ = self.pulls("MERGED")
        comparison_errors = self.compare_branches(opened)
        return opened, merged, methods, comparison_errors

    def compare_branches(self, pulls):
        errors = []
        for start in range(0, len(pulls), COMPARE_BATCH_SIZE):
            batch = pulls[start:start + COMPARE_BATCH_SIZE]
            fields = []
            for pr in batch:
                pr["behind_by"] = None
                fields.append(
                    f"pr{pr['number']}: pullRequest(number: {pr['number']}) "
                    f"{{ headRefOid baseRef {{ compare(headRef: {json.dumps(pr['headRefOid'])}) "
                    "{ behindBy } } }"
                )
            query = ("query($owner: String!, $name: String!) { "
                     "repository(owner: $owner, name: $name) { " + " ".join(fields) + " } }")
            owner, name = self.name.split("/", 1)
            try:
                response = self.graphql("api", "graphql", "--hostname", self.host,
                                    "-f", f"query={query}", "-f", f"owner={owner}",
                                    "-f", f"name={name}")
                raise_graphql_errors(response)
                repo = response.get("data", {}).get("repository")
                if repo is None:
                    raise GhError(f"GitHub could not access repository {self.name}")
            except GhError as exc:
                errors.append(f"Could not compare PR branches: {exc}")
                continue
            unavailable = []
            for pr in batch:
                result = repo.get(f"pr{pr['number']}") or {}
                comparison = (result.get("baseRef") or {}).get("compare") or {}
                behind = comparison.get("behindBy")
                if result.get("headRefOid") == pr["headRefOid"] and type(behind) is int and behind >= 0:
                    pr["behind_by"] = behind
                else:
                    unavailable.append(f"#{pr['number']}")
            if unavailable:
                errors.append("Branch comparison unavailable for " + ", ".join(unavailable))
        return errors

    def details(self, pr):
        owner, name = self.name.split("/", 1)
        pages = self.graphql(
            "api", "graphql", "--hostname", self.host, "-f", f"query={DETAIL_QUERY}",
            "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={pr['number']}",
            "--paginate", "--slurp",
        )
        if not pages:
            raise GhError("GitHub returned no PR details")
        failures = []
        body = ""
        for page in pages:
            raise_graphql_errors(page)
            repo = page.get("data", {}).get("repository")
            pull = repo.get("pullRequest") if repo else None
            if not pull:
                raise GhError(f"GitHub could not access PR #{pr['number']}")
            if pull["headRefOid"] != pr["headRefOid"]:
                raise GhError("PR head changed; refresh to load its current checks")
            body = pull["bodyHTML"]
            commits = pull["commits"]["nodes"]
            rollup = commits[-1]["commit"]["statusCheckRollup"] if commits else None
            for check in rollup["contexts"]["nodes"] if rollup else []:
                if check["__typename"] == "CheckRun":
                    state = check["conclusion"] or check["status"]
                    name, url = check["name"], check["detailsUrl"]
                elif check["__typename"] == "StatusContext":
                    state = check["state"]
                    name, url = check["context"], check["targetUrl"]
                else:
                    raise GhError(f"Unknown check type: {check['__typename']}")
                if state in FAILED_CHECKS:
                    failures.append((name, state, url))
        return {"body": format_description(body), "failures": failures}

    def diff(self, pr):
        endpoint = f"repos/{self.name}/pulls/{pr['number']}"
        diff = self.api(endpoint, "-H", "Accept: application/vnd.github.v3.diff")
        try:
            current = json.loads(self.api(endpoint))
        except json.JSONDecodeError as exc:
            raise GhError("GitHub returned an invalid PR response") from exc
        if (not isinstance(current, dict) or not isinstance(current.get("head"), dict)
                or current["head"].get("sha") != pr["headRefOid"]):
            raise GhError("PR head changed; refresh to load its current changes")
        if (pr.get("baseRefOid") and
                (not isinstance(current.get("base"), dict)
                 or current["base"].get("sha") != pr["baseRefOid"])):
            raise GhError("PR base changed; refresh to load its current changes")
        return diff

    def verify_open(self, pr):
        try:
            current = json.loads(self.api(f"repos/{self.name}/pulls/{pr['number']}"))
        except json.JSONDecodeError as exc:
            raise GhError("GitHub returned an invalid PR response") from exc
        if not isinstance(current, dict) or current.get("state") != "open":
            raise GhError("PR is no longer open; refresh before continuing")
        if (not isinstance(current.get("head"), dict)
                or current["head"].get("sha") != pr["headRefOid"]):
            raise GhError("PR head changed; refresh before continuing")

    def update(self, pr):
        self.api(
            f"repos/{self.name}/pulls/{pr['number']}/update-branch",
            "--method", "PUT", "-f", f"expected_head_sha={pr['headRefOid']}",
        )

    def close(self, pr):
        output = self.api(
            f"repos/{self.name}/pulls/{pr['number']}",
            "--method", "PATCH", "-f", "state=closed",
        )
        try:
            result = json.loads(output)
        except json.JSONDecodeError as exc:
            raise GhError("Invalid close response; the PR may already be closed") from exc
        if (not isinstance(result, dict) or result.get("state") != "closed"
                or "merged_at" not in result or result["merged_at"] is not None):
            raise GhError("GitHub did not confirm the PR was closed without merging; refresh to check")

    def pull_state(self, pr):
        try:
            result = json.loads(self.api(f"repos/{self.name}/pulls/{pr['number']}"))
        except json.JSONDecodeError as exc:
            raise GhError(f"GitHub returned an invalid state for PR #{pr['number']}") from exc
        if not isinstance(result, dict) or result.get("state") not in ("open", "closed"):
            raise GhError(f"GitHub did not confirm the state of PR #{pr['number']}")
        return result["state"]

    def approve_if_needed(self, pr):
        owner, name = self.name.split("/", 1)
        pages = self.graphql(
            "api", "graphql", "--hostname", self.host, "-f", f"query={REVIEW_QUERY}",
            "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={pr['number']}",
            "--paginate", "--slurp",
        )
        if not isinstance(pages, list) or not pages:
            raise GhError("GitHub returned no PR review information")
        has_approval = False
        for page in pages:
            raise_graphql_errors(page)
            repo = (page.get("data") or {}).get("repository")
            current = repo.get("pullRequest") if repo else None
            if not current:
                raise GhError(f"GitHub could not access PR #{pr['number']}")
            if current.get("state") != "OPEN":
                raise GhError("PR is no longer open; refresh before merging")
            if current.get("headRefOid") != pr["headRefOid"]:
                raise GhError("PR head changed; refresh before approving or merging")
            latest = current.get("latestOpinionatedReviews")
            if latest is None or not isinstance(latest.get("nodes"), list):
                raise GhError("Could not determine whether the PR already has an approval")
            if any(not isinstance(review, dict) for review in latest["nodes"]):
                raise GhError("GitHub returned incomplete PR review information")
            has_approval |= (
                current.get("reviewDecision") == "APPROVED" or
                (current.get("viewerLatestReview") or {}).get("state") == "APPROVED" or
                any(review.get("state") == "APPROVED" for review in latest["nodes"])
            )
        if has_approval:
            return False
        output = self.api(
            f"repos/{self.name}/pulls/{pr['number']}/reviews", "--method", "POST",
            "-f", "event=APPROVE", "-f", f"commit_id={pr['headRefOid']}",
        )
        try:
            review = json.loads(output)
        except json.JSONDecodeError as exc:
            raise GhError("Invalid approval response; the PR may already have been approved") from exc
        if not isinstance(review, dict) or review.get("state") != "APPROVED":
            raise GhError("GitHub did not confirm the approval; the PR was not merged")
        return True

    def merge(self, pr, method):
        approved = self.approve_if_needed(pr)
        try:
            output = self.api(
                f"repos/{self.name}/pulls/{pr['number']}/merge", "--method", "PUT",
                "-f", f"sha={pr['headRefOid']}", "-f", f"merge_method={method}",
            )
            try:
                result = json.loads(output)
            except json.JSONDecodeError as exc:
                raise GhError("GitHub returned an invalid merge response") from exc
            if not result.get("merged"):
                raise GhError(result.get("message") or "GitHub did not merge the pull request")
        except GhError as exc:
            if approved:
                raise GhError(f"PR was approved, but merge failed: {exc}") from exc
            raise

    def delete_branch(self, pr):
        if (pr.get("headRepository") or {}).get("nameWithOwner", "").lower() != self.name.lower():
            raise GhError("The head repository is unavailable or is not this repository")
        branch = quote(pr["headRefName"], safe="/")
        endpoint = f"repos/{self.name}/git/ref/heads/{branch}"
        try:
            ref = json.loads(self.api(endpoint))
        except json.JSONDecodeError as exc:
            raise GhError("GitHub returned an invalid branch reference") from exc
        if ref.get("object", {}).get("sha") != pr["headRefOid"]:
            raise GhError("The branch has changed since this PR was merged; refusing to delete it")
        self.api(f"repos/{self.name}/git/refs/heads/{branch}", "--method", "DELETE")


class MultiRepository:
    """Several configured repositories behind the same interface as Repository.

    PRs it returns carry `_repo_index` and `_methods`, which route each action
    to the repository the PR came from.
    """

    def __init__(self, repositories, view, merge_method=None):
        self.repositories = repositories
        self.view = view
        self.merge_method = merge_method
        self.name = "Repositories"
        names = [repo.name for repo in repositories]
        self.labels = [
            f"{repo.name} ({repo.path})" if names.count(repo.name) > 1 else repo.name
            for repo in repositories
        ]
        self.snapshots = [None] * len(repositories)
        self.failures = {}

    def refresh(self):
        def fetch(index):
            try:
                return self.repositories[index].refresh(), None
            except GhError as exc:
                return None, str(exc)

        with ThreadPoolExecutor(max_workers=min(4, len(self.repositories))) as executor:
            results = list(executor.map(fetch, range(len(self.repositories))))
        opened, merged, errors, failures = [], [], [], {}
        for index, (snapshot, error) in enumerate(results):
            if error is not None:
                failures[index] = error
                errors.append(f"{self.labels[index]}: {error}")
                snapshot = self.snapshots[index]
            else:
                self.snapshots[index] = snapshot
            if snapshot is None:
                continue
            repo_opened, repo_merged, methods, comparison_errors = snapshot
            opened.extend({**pr, "_repo_index": index, "_methods": methods} for pr in repo_opened)
            merged.extend({**pr, "_repo_index": index, "_methods": methods} for pr in repo_merged)
            errors.extend(f"{self.labels[index]}: {error}" for error in comparison_errors)
        self.failures = failures
        return opened, merged, [], errors

    def repository(self, pr):
        return self.repositories[pr["_repo_index"]]

    def details(self, pr):
        return self.repository(pr).details(pr)

    def diff(self, pr):
        return self.repository(pr).diff(pr)

    def verify_open(self, pr):
        return self.repository(pr).verify_open(pr)

    def update(self, pr):
        return self.repository(pr).update(pr)

    def merge(self, pr, method):
        return self.repository(pr).merge(pr, method)

    def close(self, pr):
        return self.repository(pr).close(pr)

    def pull_state(self, pr):
        return self.repository(pr).pull_state(pr)

    def delete_branch(self, pr):
        return self.repository(pr).delete_branch(pr)

    def worktree_changes(self, pr):
        return self.repository(pr).worktree_changes()

    def checkout(self, pr, root, changes):
        return self.repository(pr).checkout(pr, root, changes)


def pr_key(pr):
    number = pr["number"]
    return (pr["_repo_index"], number) if "_repo_index" in pr else number


def ci_status(pr):
    commits = pr.get("commits", {}).get("nodes", [])
    if not commits:
        return "NONE"
    rollup = commits[-1]["commit"].get("statusCheckRollup")
    return rollup["state"] if rollup else "NONE"


def branch_status(pr):
    behind = pr.get("behind_by")
    if behind is None:
        return "UNKNOWN"
    return "UP TO DATE" if behind == 0 else f"BEHIND {behind}"


def update_states(pending, opened, merged):
    """Only a changed head is evidence that an asynchronous update took effect."""
    changed = []
    for pr in opened + merged:
        number = pr_key(pr)
        if number in pending and pr["headRefOid"] != pending[number]:
            del pending[number]
            changed.append(number)
    open_numbers = {pr_key(pr) for pr in opened}
    for number in list(pending):
        if number not in open_numbers:
            del pending[number]
    return changed


def safe_text(value):
    return "".join(char if char.isprintable() else " " for char in str(value))


def draw_line(screen, y, x, text, width, attr=0):
    if width <= 0:
        return
    try:
        screen.addnstr(y, x, safe_text(text), width, attr)
    except curses.error:
        pass


def monochrome_styles():
    return {"accent": curses.A_BOLD, "muted": curses.A_DIM,
            "good": curses.A_BOLD, "warn": curses.A_BOLD,
            "bad": curses.A_BOLD}


def color_styles():
    styles = monochrome_styles()
    if os.environ.get("NO_COLOR") or not curses.has_colors():
        return styles
    try:
        curses.start_color()
        curses.use_default_colors()
        for index, (name, color) in enumerate((
            ("accent", curses.COLOR_CYAN), ("good", curses.COLOR_GREEN),
            ("warn", curses.COLOR_YELLOW), ("bad", curses.COLOR_RED),
        ), 1):
            curses.init_pair(index, color, -1)
            styles[name] = curses.color_pair(index) | curses.A_BOLD
    except curses.error:
        return monochrome_styles()
    return styles


def status_style(status):
    if status in ("SUCCESS", "APPROVED", "CLEAN", "MERGEABLE"):
        return "good"
    if status in ("FAILURE", "ERROR", "CHANGES_REQUESTED", "DIRTY", "CONFLICTING"):
        return "bad"
    if status in ("PENDING", "EXPECTED", "REVIEW_REQUIRED", "BLOCKED",
                  "BEHIND", "UNSTABLE", "DRAFT"):
        return "warn"
    return "muted"


def cell_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def wrap_cells(text, width):
    lines = []
    for line in text.split("\n"):
        chunks = textwrap.wrap(safe_text(line), width, replace_whitespace=False,
                               drop_whitespace=False) or [""]
        for chunk in chunks:
            current = ""
            cells = 0
            for char in chunk:
                size = cell_width(char)
                if cells + size > width and current:
                    lines.append(current)
                    current, cells = "", 0
                if size > width:
                    char, size = "?", 1
                current += char
                cells += size
            lines.append(current)
    return lines


def draw_parts(screen, y, parts, width, start_x=0):
    x = 0
    for text, attr in parts:
        fitted = []
        cells = 0
        for char in safe_text(text):
            char_width = cell_width(char)
            if x + cells + char_width > width:
                break
            fitted.append(char)
            cells += char_width
        if fitted and x < width:
            draw_line(screen, y, start_x + x, "".join(fitted), len(fitted), attr)
        x += cells
        if x >= width:
            break


class Dashboard:
    """The curses UI: a PR list, a details pane and confirmation prompts.

    GitHub work runs on `executor` so the UI stays responsive; `run()` polls
    the futures once per loop and applies their results on the main thread.
    """

    def __init__(self, screen, repo, executor, ignored=None, cache=None, scopes=None,
                 cache_error=None):
        self.screen = screen
        self.repo = repo
        self.executor = executor
        self.ignored = ignored if ignored is not None else IgnoredPulls()
        self.cache = cache
        self.scopes = scopes or []
        self.cache_error = cache_error
        self.stale_repos = set()
        self.snapshot_times = {}
        self.active_repo = 0
        self.opened = []
        self.merged = []
        self.methods = []
        self.pending = {}
        self.last_merged = None
        self.closed_prs = set()
        self.merged_prs = set()
        self.selected = 0
        self.message = "Loading pull requests..."
        self.busy = False
        self.future = None
        self.refreshing = False
        self.last_refresh = 0
        self.poll_interval = POLL_SECONDS
        self.refresh_started = False
        self.activity_since_refresh = False
        self.prompt = None
        self.checkout_changes = ""
        self.checkout_scroll = 0
        self.checkout_width = None
        self.checkout_lines = []
        self.notice = ""
        self.details_future = None
        self.details_requested = None
        self.details_key = None
        self.details_data = None
        self.details_error = None
        self.details_cached = False
        self.details_cache_checked = None
        self.details_generation = 0
        self.details_scroll = 0
        self.diff_future = None
        self.diff_requested = None
        self.diff_key = None
        self.diff_data = None
        self.diff_error = None
        self.diff_cached = False
        self.diff_force = False
        self.diff_cache_checked = None
        self.details_render_key = None
        self.details_lines = []
        self.changes_index = None
        self.jump_to_changes = False
        self.show_details = False
        self.details_focus = False
        self.styles = monochrome_styles()

    @property
    def view(self):
        """'tabs' or 'grouped' for several repositories, None for a single one."""
        return self.repo.view if isinstance(self.repo, MultiRepository) else None

    def repositories(self):
        return self.repo.repositories if isinstance(self.repo, MultiRepository) else [self.repo]

    def is_narrow(self):
        return self.screen.getmaxyx()[1] - 1 < SPLIT_WIDTH

    def cache_get(self, index, kind, item=""):
        if not self.cache or index >= len(self.scopes) or not self.scopes[index]:
            return None
        try:
            return self.cache.get(self.scopes[index], kind, item)
        except GhError as exc:
            self.cache_error = str(exc)
            return None

    def cache_put(self, index, kind, item, data):
        if not self.cache or index >= len(self.scopes) or not self.scopes[index]:
            return
        try:
            self.cache.put(self.scopes[index], kind, item, data)
        except GhError as exc:
            self.cache_error = str(exc)

    def invalidate_snapshot(self, pr):
        index = self.repo_index(pr)
        self.stale_repos.add(index)
        if isinstance(self.repo, MultiRepository) and self.repo.snapshots[index] is not None:
            opened, merged, methods, errors = self.repo.snapshots[index]
            self.repo.snapshots[index] = (
                [item for item in opened if item["number"] != pr["number"]],
                merged, methods, errors,
            )
        if self.cache and index < len(self.scopes) and self.scopes[index]:
            try:
                entry = self.cache.get(self.scopes[index], "snapshot")
                if entry:
                    saved, snapshot = entry
                    if (not isinstance(snapshot, list) or len(snapshot) != 4 or
                            not isinstance(snapshot[0], list) or
                            any(not isinstance(item, dict) or "number" not in item
                                for item in snapshot[0])):
                        self.cache.delete(self.scopes[index], "snapshot")
                        raise GhError("Invalid cached snapshot was removed")
                    snapshot[0] = [item for item in snapshot[0] if item["number"] != pr["number"]]
                    self.cache.put(self.scopes[index], "snapshot", "", snapshot, saved=saved)
            except GhError as exc:
                self.cache_error = str(exc)

    def load_cached(self):
        opened, merged = [], []
        for index, repo in enumerate(self.repositories()):
            entry = self.cache_get(index, "snapshot")
            if not entry:
                continue
            saved, snapshot = entry
            if (not isinstance(snapshot, list) or len(snapshot) != 4 or
                not all(isinstance(part, list) for part in snapshot) or
                any(not isinstance(pr, dict) or
                    type(pr.get("number")) is not int or pr["number"] <= 0 or
                    any(not isinstance(pr.get(field), str) or not pr[field]
                        for field in ("title", "url", "headRefName", "headRefOid")) or
                    not isinstance(pr.get("commits", {}), dict)
                    for pr in snapshot[0] + snapshot[1])):
                self.cache_error = f"Invalid cached snapshot for {repo.name}"
                continue
            self.stale_repos.add(index)
            self.snapshot_times[index] = saved
            if isinstance(self.repo, MultiRepository):
                self.repo.snapshots[index] = snapshot
                opened.extend({**pr, "_repo_index": index, "_methods": snapshot[2]}
                              for pr in snapshot[0])
                merged.extend({**pr, "_repo_index": index, "_methods": snapshot[2]}
                              for pr in snapshot[1])
            else:
                opened, merged, self.methods, _ = snapshot
        self.merged = merged
        self.set_opened(opened)

    def save_snapshots(self):
        now = time.time()
        if isinstance(self.repo, MultiRepository):
            for index, snapshot in enumerate(self.repo.snapshots):
                if index in self.repo.failures:
                    self.stale_repos.add(index)
                elif snapshot is not None:
                    visible = {pr["number"] for pr in self.opened if pr["_repo_index"] == index}
                    snapshot = ([pr for pr in snapshot[0] if pr["number"] in visible],
                                snapshot[1], snapshot[2], snapshot[3])
                    self.repo.snapshots[index] = snapshot
                    self.stale_repos.discard(index)
                    self.snapshot_times[index] = now
                    self.cache_put(index, "snapshot", "", snapshot)
        else:
            self.stale_repos.discard(0)
            self.snapshot_times[0] = now
            self.cache_put(0, "snapshot", "", [self.opened, self.merged, self.methods, []])

    def repo_index(self, pr):
        return pr.get("_repo_index", 0)

    def cache_age(self, index):
        age = max(0, int(time.time() - self.snapshot_times[index]))
        return f"{age}s" if age < 60 else f"{age // 60}m"

    def start(self, label, operation, is_refresh=False):
        if self.busy:
            return
        self.busy = True
        self.message = label
        self.refreshing = is_refresh
        self.future = self.executor.submit(operation)

    def refresh(self):
        if self.busy:
            return
        if self.refresh_started and not self.activity_since_refresh:
            self.poll_interval = min(self.poll_interval * 2, MAX_POLL_SECONDS)
        else:
            self.poll_interval = POLL_SECONDS
        self.refresh_started = True
        self.activity_since_refresh = False
        closed_prs = self.closed_prs.copy()

        def fetch():
            opened, merged, methods, errors = self.repo.refresh()
            visible = []
            for pr in opened:
                number = pr_key(pr)
                if number in self.merged_prs:
                    continue
                if number in closed_prs:
                    if self.repo.pull_state(pr) == "closed":
                        continue
                    closed_prs.remove(number)
                visible.append(pr)
            return "refresh", (visible, merged, methods, errors, closed_prs)

        self.start("Refreshing...", fetch, is_refresh=True)

    def record_activity(self):
        self.activity_since_refresh = True
        self.poll_interval = POLL_SECONDS

    def refresh_label(self):
        if self.busy and self.refreshing:
            return "Refreshing..."
        remaining = max(0, math.ceil(self.last_refresh + self.poll_interval - time.monotonic()))
        if not remaining:
            return "Refresh due"
        minutes, seconds = divmod(remaining, 60)
        return f"Refresh {minutes}:{seconds:02d}"

    def process_result(self):
        if not self.future or not self.future.done():
            return
        self.busy = False
        try:
            kind, data = self.future.result()
        except GhError as exc:
            self.message = f"Error: {exc}"
            if self.refreshing and (self.opened or self.snapshot_times):
                self.stale_repos.update(self.snapshot_times)
            self.last_refresh = time.monotonic()
            self.future = None
            return
        self.future = None
        if kind == "refresh":
            opened, self.merged, self.methods, comparison_errors, self.closed_prs = data
            self.set_opened(opened)
            self.save_snapshots()
            self.details_generation += 1
            changed = update_states(self.pending, self.opened, self.merged)
            self.last_refresh = time.monotonic()
            if changed:
                self.notice = "Head changed after update request: " + ", ".join(
                    self.key_label(number) for number in changed
                )
            self.message = " | ".join(filter(None, [self.notice, *comparison_errors])) or "Refreshed."
            self.notice = ""
        elif kind == "update":
            self.pending[pr_key(data)] = data["headRefOid"]
            self.notice = f"Update requested for {self.pr_label(data)}; waiting for head change."
            self.refresh()
        elif kind == "checkout_check":
            pr, root, changes = data
            if changes:
                self.prompt = ("stash", pr, (root, changes))
                self.checkout_changes = changes
                self.checkout_scroll = 0
                self.checkout_width = None
                self.message = f"Local changes found. Stash and check out {self.pr_label(pr)}? [y/N]"
            else:
                self.start_checkout(pr, root, changes)
        elif kind == "checkout":
            pr, stashed = data
            self.last_refresh = time.monotonic()
            self.message = (f"Checked out {self.pr_label(pr)}. "
                            f"{'Changes stashed. ' if stashed else ''}Run npm install.")
        else:
            if kind == "merge":
                self.last_merged = data
                self.merged_prs.add(pr_key(data))
                self.invalidate_snapshot(data)
                self.set_opened([pr for pr in self.opened if pr_key(pr) != pr_key(data)])
                self.notice = f"Merged {self.pr_label(data)}. Press d to delete its branch."
            elif kind == "close":
                self.pending.pop(pr_key(data), None)
                self.closed_prs.add(pr_key(data))
                self.invalidate_snapshot(data)
                self.set_opened([pr for pr in self.opened if pr_key(pr) != pr_key(data)])
                self.notice = f"Closed {self.pr_label(data)} without merging."
            else:
                self.last_merged = None
                self.notice = f"Deleted branch {data['headRefName']}."
            self.refresh()

    def items(self):
        if self.view == "tabs":
            return [pr for pr in self.opened if pr["_repo_index"] == self.active_repo]
        return self.opened

    def key_label(self, key):
        if isinstance(key, tuple):
            return f"{self.repo.labels[key[0]]} #{key[1]}"
        return f"#{key}"

    def pr_label(self, pr):
        return self.key_label(pr_key(pr))

    def ignored_key(self, pr):
        repo = self.repo.repository(pr) if isinstance(self.repo, MultiRepository) else self.repo
        return (repo.host.lower(), repo.name.lower(), pr["number"])

    def selected_pr(self):
        items = self.items()
        return items[self.selected] if items else None

    def set_opened(self, opened):
        previous = self.selected_pr()
        previous_number = pr_key(previous) if previous else None
        self.opened = opened
        items = self.items()
        self.selected = next(
            (index for index, pr in enumerate(items) if pr_key(pr) == previous_number),
            min(self.selected, max(0, len(items) - 1)),
        )
        current = self.selected_pr()
        if (pr_key(current) if current else None) != previous_number:
            self.details_scroll = 0
            self.jump_to_changes = False

    def select(self, index):
        index = max(0, min(index, len(self.items()) - 1))
        if index != self.selected:
            self.selected = index
            self.details_scroll = 0
            self.jump_to_changes = False

    def current_details_key(self):
        pr = self.selected_pr()
        return (pr_key(pr), pr["headRefOid"], self.details_generation) if pr else None

    def current_diff_key(self):
        pr = self.selected_pr()
        return (pr_key(pr), pr["headRefOid"], pr.get("baseRefOid"),
                self.details_generation) if pr else None

    def update_details(self):
        if self.details_future and self.details_future.done():
            try:
                data = self.details_future.result()
            except GhError as exc:
                data, error = None, str(exc)
            else:
                error = None
            if self.details_requested == self.current_details_key():
                self.details_key = self.details_requested
                self.details_error = error
                if error is None:
                    self.details_data = data
                    self.details_cached = False
                    pr = self.selected_pr()
                    self.cache_put(self.repo_index(pr), "details", pr["number"],
                                   {"head": pr["headRefOid"], "data": data})
                elif self.details_data is not None:
                    self.details_cached = True
            self.details_future = None
        key = self.current_details_key()
        _, width = self.screen.getmaxyx()
        visible = width - 1 >= SPLIT_WIDTH or self.show_details
        if (visible and key and self.details_cache_checked != key[:2] and
                (not self.details_key or self.details_key[:2] != key[:2])):
            self.details_cache_checked = key[:2]
            self.details_data = None
            self.details_error = None
            self.details_key = None
            pr = self.selected_pr()
            entry = self.cache_get(self.repo_index(pr), "details", pr["number"])
            if entry:
                _, cached = entry
                valid = (isinstance(cached, dict) and isinstance(cached.get("head"), str)
                         and isinstance(cached.get("data"), dict)
                         and isinstance(cached["data"].get("body"), str)
                         and isinstance(cached["data"].get("failures"), list)
                         and all(isinstance(failure, (list, tuple)) and len(failure) == 3
                                 for failure in cached["data"]["failures"]))
                if not valid:
                    self.cache_error = f"Invalid cached details for {self.pr_label(pr)}"
                elif cached["head"] == pr["headRefOid"]:
                    self.details_key = (*key[:2], -1)
                    self.details_data = cached["data"]
                    self.details_cached = True
        if visible and key and key != self.details_key and not self.details_future:
            pr = self.selected_pr()
            self.details_requested = key
            if self.details_data is not None:
                self.details_cached = True
            self.details_future = self.executor.submit(self.repo.details, pr)

    def update_diff(self):
        if self.diff_future and self.diff_future.done():
            try:
                data = self.diff_future.result()
            except GhError as exc:
                data, error = None, str(exc)
            else:
                error = None
            if self.diff_requested == self.current_diff_key():
                self.diff_key = self.diff_requested
                self.diff_error = error
                if error is None:
                    self.diff_data = data
                    self.diff_cached = False
                    pr = self.selected_pr()
                    if pr.get("baseRefOid"):
                        self.cache_put(self.repo_index(pr), "diff", pr["number"],
                                       {"head": pr["headRefOid"], "base": pr["baseRefOid"],
                                        "data": data})
                elif self.diff_data is not None:
                    self.diff_cached = True
            self.diff_future = None
        key = self.current_diff_key()
        _, width = self.screen.getmaxyx()
        visible = width - 1 >= SPLIT_WIDTH or self.show_details
        if (visible and key and self.diff_cache_checked != key[:3] and
                (not self.diff_key or self.diff_key[:3] != key[:3])):
            self.diff_cache_checked = key[:3]
            self.diff_key = None
            self.diff_data = None
            self.diff_error = None
            pr = self.selected_pr()
            entry = self.cache_get(self.repo_index(pr), "diff", pr["number"])
            if entry:
                _, cached = entry
                valid = (isinstance(cached, dict) and isinstance(cached.get("head"), str)
                         and isinstance(cached.get("base"), str)
                         and isinstance(cached.get("data"), str))
                if not valid:
                    self.cache_error = f"Invalid cached diff for {self.pr_label(pr)}"
                elif key[2] and cached["head"] == key[1] and cached["base"] == key[2]:
                    self.diff_key = (*key[:3], -1)
                    self.diff_data = cached["data"]
                    self.diff_cached = True
        if visible and key and not self.diff_future:
            pr = self.selected_pr()
            if self.repo_index(pr) in self.stale_repos:
                return
            if self.diff_force and self.busy and self.refreshing:
                return
            reusable = (key[2] and self.diff_key and self.diff_key[:3] == key[:3]
                        and self.diff_data is not None and not self.diff_error and not self.diff_force)
            if reusable:
                self.diff_key = key
                self.diff_cached = False
                return
            if key == self.diff_key and not self.diff_force:
                return
            self.diff_force = False
            self.diff_requested = key
            self.diff_future = self.executor.submit(self.repo.diff, pr)

    def body_layout(self, height, list_width):
        body_height = max(0, height - 8)
        if body_height >= 4 and list_width < 65:
            card_height = 4
        else:
            card_height = 3 if body_height >= 3 else 1
        available = body_height // card_height
        start = max(0, self.selected - available + 1)
        return body_height, card_height, available, start

    def select_action(self, key):
        if key == ord("d"):
            if not self.last_merged:
                self.message = "No PR has been merged in this session."
                return
            pr = self.last_merged
            self.prompt = ("delete", pr, None)
            self.message = (
                f"Delete branch {pr['headRefName']} from PR {self.pr_label(pr)}? "
                "Other PRs may use it. [y/N]"
            )
            return
        items = self.items()
        if not items:
            self.message = "No pull request selected."
            return
        pr = items[self.selected]
        if key == ord("i"):
            try:
                ignored = self.ignored.toggle(self.ignored_key(pr))
            except GhError as exc:
                self.message = f"Error: {exc}"
                return
            self.message = f"{'Ignored' if ignored else 'Unignored'} {self.pr_label(pr)}."
            return
        if self.repo_index(pr) in self.stale_repos:
            self.message = "PR data is stale; refresh successfully before taking this action."
            return
        if key == ord("u"):
            if pr_key(pr) in self.pending:
                self.message = "An update is already pending for this PR."
                return
            if pr.get("behind_by") is None:
                self.message = "Branch status is unknown; press r to retry the comparison."
                return
            if pr["behind_by"] == 0:
                self.message = f"PR {self.pr_label(pr)} is already up to date with its base branch."
                return
            self.prompt = ("update", pr, None)
            self.message = f"Update {self.pr_label(pr)} from its base branch? [y/N]"
        elif key == ord("m"):
            methods = pr.get("_methods", self.methods)
            if not methods:
                self.message = "No merge methods are enabled for this repository."
                return
            configured = self.repo.merge_method if isinstance(self.repo, MultiRepository) else None
            if configured:
                if configured not in methods:
                    self.message = f"Configured merge method '{configured}' is not enabled for {self.pr_label(pr)}."
                    return
                self.prompt = ("merge", pr, configured)
                self.message = f"Approve if needed and merge {self.pr_label(pr)} using {configured}? [y/N]"
                return
            self.prompt = ("method", pr, methods)
            self.message = "Choose merge method: " + "  ".join(
                f"{i + 1}={method}" for i, method in enumerate(methods)
            ) + "  Esc=cancel"
        elif key == ord("x"):
            self.prompt = ("close", pr, None)
            self.message = f"Close PR {self.pr_label(pr)} without merging? [y/N]"
        elif key == ord("o"):
            def check_worktree():
                self.repo.verify_open(pr)
                return "checkout_check", (pr, *self.repo.worktree_changes(pr))

            self.start("Checking local changes...", check_worktree)

    def start_checkout(self, pr, root, changes):
        def checkout():
            self.repo.verify_open(pr)
            self.repo.checkout(pr, root, changes)
            return "checkout", (pr, bool(changes))

        self.start(f"Checking out {self.pr_label(pr)}...", checkout)

    def handle_prompt(self, key):
        action, pr, method = self.prompt
        if action == "stash":
            if key in (curses.KEY_DOWN, ord("j")):
                self.checkout_scroll += 1
            elif key in (curses.KEY_UP, ord("k")):
                self.checkout_scroll = max(0, self.checkout_scroll - 1)
            elif key == curses.KEY_NPAGE:
                self.checkout_scroll += max(1, self.screen.getmaxyx()[0] - 3)
            elif key == curses.KEY_PPAGE:
                self.checkout_scroll = max(0, self.checkout_scroll - max(1, self.screen.getmaxyx()[0] - 3))
            elif key in (ord("g"), curses.KEY_HOME):
                self.checkout_scroll = 0
            elif key in (ord("G"), curses.KEY_END):
                self.checkout_scroll = sys.maxsize
            elif key in (ord("y"), ord("Y")):
                self.prompt = None
                self.checkout_changes = ""
                self.start_checkout(pr, *method)
            elif key in (ord("n"), ord("N"), ord("q"), ESCAPE):
                self.prompt = None
                self.checkout_changes = ""
                self.message = "Checkout cancelled."
            return
        if action == "method":
            index = key - ord("1")
            if 0 <= index < len(method):
                method = method[index]
                self.prompt = ("merge", pr, method)
                self.message = f"Approve if needed and merge {self.pr_label(pr)} using {method}? [y/N]"
            elif key in (ESCAPE, ord("q")):
                self.prompt = None
                self.message = "Cancelled."
            return
        self.prompt = None
        if key not in (ord("y"), ord("Y")):
            self.message = "Cancelled."
            return
        def update():
            self.repo.verify_open(pr)
            self.repo.update(pr)
            return "update", pr

        def merge():
            self.repo.merge(pr, method)
            return "merge", pr

        def close():
            self.repo.verify_open(pr)
            self.repo.close(pr)
            return "close", pr

        def delete():
            self.repo.delete_branch(pr)
            return "delete", pr

        if action == "update":
            self.start(f"Requesting update for {self.pr_label(pr)}...", update)
        elif action == "merge":
            self.start(f"Checking approval and merging {self.pr_label(pr)}...", merge)
        elif action == "close":
            self.start(f"Closing {self.pr_label(pr)}...", close)
        else:
            self.start(f"Deleting {pr['headRefName']}...", delete)

    def render_details(self, pr, width):
        lines = []

        def add(text, style=0):
            lines.extend((part, style) for part in wrap_cells(text, max(1, width - 2)))

        add(pr["url"], self.styles["accent"])
        add("")
        key = self.current_details_key()
        if not self.details_key or self.details_key[:2] != key[:2]:
            add("Loading PR details...", self.styles["muted"])
        elif self.details_error and self.details_data is None:
            add(f"Error loading details: {self.details_error}", self.styles["bad"])
            add("Press r to retry.", self.styles["muted"])
        else:
            if self.details_cached:
                add("Cached details (may be stale)", self.styles["warn"])
            if self.details_error:
                add(f"Error loading details: {self.details_error}", self.styles["bad"])
            status = branch_status(pr)
            style = "good" if pr.get("behind_by") == 0 else (
                "warn" if pr.get("behind_by") is not None else "muted"
            )
            add(f"BASE: {status}", self.styles[style])
            add("")
            add("CI ISSUES", self.styles["accent"])
            failures = self.details_data["failures"]
            if not failures:
                add("No failing checks reported.", self.styles["muted"])
            for name, state, url in failures:
                add(f"{state}: {name}", self.styles["bad"])
                if url:
                    add(url, self.styles["muted"])
            add("")
            add("DESCRIPTION", self.styles["accent"])
            add(self.details_data["body"] or "No description.", 0)
            add("")
            changes_index = len(lines)
            add("CHANGES", self.styles["accent"])
            diff_key = self.current_diff_key()
            if not self.diff_key or self.diff_key[:3] != diff_key[:3]:
                add("Loading changes...", self.styles["muted"])
            elif self.diff_error and self.diff_data is None:
                add(f"Error loading changes: {self.diff_error}", self.styles["bad"])
                add("Press r to retry.", self.styles["muted"])
            else:
                if self.diff_cached:
                    add("Cached changes (may be stale)", self.styles["warn"])
                if self.diff_error:
                    add(f"Error loading changes: {self.diff_error}", self.styles["bad"])
                if not self.diff_data:
                    add("No changes.", self.styles["muted"])
                for line in (self.diff_data or "").splitlines():
                    if line.startswith(("diff --git ", "@@")):
                        style = self.styles["accent"]
                    elif line.startswith("+"):
                        style = self.styles["good"]
                    elif line.startswith("-"):
                        style = self.styles["bad"]
                    else:
                        style = 0
                    add(line, style)
            return lines, changes_index
        return lines, None

    def draw_details(self, x, width, body_height):
        if body_height < 1:
            return
        pr = self.selected_pr()
        if not pr or body_height < 2:
            draw_parts(self.screen, 3, [(" DETAILS", self.styles["accent"])], width, x)
            return
        key = (self.current_details_key(), self.details_key, id(self.details_data),
               self.details_error, self.details_cached, self.diff_key, id(self.diff_data),
               self.diff_error, self.diff_cached,
               pr.get("behind_by"), width, id(self.styles))
        if key != self.details_render_key:
            self.details_lines, self.changes_index = self.render_details(pr, width)
            self.details_render_key = key
        lines = self.details_lines
        if self.jump_to_changes and self.changes_index is not None:
            self.details_scroll = self.changes_index
            self.jump_to_changes = False
        visible = body_height - 1
        self.details_scroll = min(self.details_scroll, max(0, len(lines) - visible))
        position = f" {self.details_scroll + 1}/{len(lines)}" if lines else ""
        focus = "SCROLL" if self.details_focus else "Tab:scroll"
        header = f" DETAILS {self.pr_label(pr)} {focus} c:diff{position}"
        draw_parts(self.screen, 3, [(header, self.styles["accent"])], width, x)
        for index, (text, attr) in enumerate(lines[self.details_scroll:self.details_scroll + visible]):
            draw_parts(self.screen, 4 + index, [(" " + text, attr)], width, x)

    def draw(self):
        if self.prompt and self.prompt[0] == "stash":
            self.draw_checkout_changes()
            return
        self.screen.erase()
        height, width = self.screen.getmaxyx()
        width = max(0, width - 1)
        styles = self.styles
        pr = self.selected_pr()
        index = self.repo_index(pr) if pr else self.active_repo
        freshness = ""
        if index in self.snapshot_times:
            freshness = (f"  [{'STALE' if index in self.stale_repos else 'updated'} "
                         f"{self.cache_age(index)} ago]")
        title = " DEPDECK "
        label = self.refresh_label()
        countdown = f"  {label}"
        if len(title) + len(countdown) > width:
            short_label = label[8:] if label.startswith("Refresh ") else "Updating"
            countdown = f" {short_label}"
        if len(title) + len(freshness) + len(countdown) > width:
            freshness = ""
        name_width = max(0, width - len(title) - len(freshness) - len(countdown))
        name = safe_text(f"  {self.repo.name}") if name_width >= 3 else ""
        while sum(cell_width(char) for char in name) > name_width:
            name = name[:-1]
        draw_parts(self.screen, 0, [
            (title, styles["accent"] | curses.A_REVERSE),
            (name, curses.A_BOLD),
            (freshness, styles["warn"] if index in self.stale_repos else styles["muted"]),
            (countdown, styles["muted"]),
            ("  [CACHE ERROR]" if self.cache_error else "", styles["bad"]),
            ("  |  working..." if self.busy and not self.refreshing else "", styles["warn"]),
        ], width)
        if height > 1:
            if self.view == "tabs":
                tabs = []
                for index, label in enumerate(self.repo.labels):
                    count = sum(pr["_repo_index"] == index for pr in self.opened)
                    failed = " !" if index in self.repo.failures or index in self.stale_repos else ""
                    tabs.append((f" {index + 1}:{label} ({count}){failed} ",
                                 curses.A_REVERSE if index == self.active_repo else styles["muted"]))
                start = 0
                while start < self.active_repo and sum(
                    sum(cell_width(char) for char in text)
                    for text, _ in tabs[start:self.active_repo + 1]
                ) > width:
                    start += 1
                draw_parts(self.screen, 1, tabs[start:], width)
            else:
                draw_parts(self.screen, 1, [(f" OPEN {len(self.opened)} ", curses.A_REVERSE)], width)
        items = self.items()
        split = width >= SPLIT_WIDTH
        separator = width // 2
        list_width = separator - 1 if split else width
        if height > 2:
            draw_line(self.screen, 2, 0, "-" * width, width, styles["muted"])
            panels = (
                [("PR LIST", not self.details_focus, 0, list_width),
                 ("DETAILS", self.details_focus, separator + 1, width - separator - 1)]
                if split else
                [("DETAILS" if self.show_details else "PR LIST", True, 0, width)]
            )
            for name, active, x, panel_width in panels:
                label = f" {name}{' [ACTIVE]' if active else ''} "
                attr = styles["accent"] | curses.A_REVERSE if active else styles["muted"]
                draw_parts(self.screen, 2, [(label, attr)], panel_width, x)
        body_height, card_height, available, start = self.body_layout(height, list_width)
        show_list = split or not self.show_details
        grouped = self.view == "grouped"
        if show_list and grouped:
            self.draw_grouped_items(items, list_width, body_height, card_height)
        elif show_list:
            for index, pr in enumerate(items[start:start + available]):
                for part in range(card_height):
                    self.draw_pr_row(pr, start + index == self.selected, part,
                                     3 + index * card_height + part, list_width, card_height)
        if not items and available and show_list and not grouped:
            draw_line(self.screen, 3, 0, "  Loading..." if self.busy else
                      "  No matching open PRs.", list_width, styles["muted"])
        if split:
            for row in range(3, 3 + body_height):
                draw_line(self.screen, row, separator, "|", 1, styles["muted"])
            self.draw_details(separator + 1, width - separator - 1, body_height)
        elif self.show_details:
            self.draw_details(0, width, body_height)
        if height >= 8:
            draw_line(self.screen, height - 5, 0, "-" * width, width, styles["muted"])
            hints = [
                (" j/k", " scroll" if self.details_focus else " select"),
                ("Tab", " PR list" if self.details_focus else " details"),
            ]
            if self.view == "tabs":
                hints.append(("1-9 ,/.", " repos"))
            hints += [("o", " checkout"), ("i", " ignore"), ("c", " changes"),
                      ("r", " refresh"), ("u", " update"), ("m", " merge"), ("x", " close"),
                      ("d", " delete"), ("v", " details"), ("q", " quit")]
            parts = []
            for index, (key, action) in enumerate(hints):
                parts += [(key, styles["accent"]),
                          (action + ("  " if index < len(hints) - 1 else ""), 0)]
            draw_parts(self.screen, height - 4, parts, width)
        if height >= 4 and width > 0:
            message = self.message
            if self.cache_error:
                message += f" | Cache error: {self.cache_error}"
            lines = textwrap.wrap(safe_text(message), width) or [""]
            message_style = styles["bad"] if self.message.startswith("Error:") else (
                styles["warn"] if self.prompt else 0
            )
            for index, line in enumerate(lines[:3]):
                draw_line(self.screen, height - 3 + index, 0, line, width, message_style)
        self.screen.refresh()

    def draw_pr_row(self, pr, selected, part, row, list_width, card_height):
        styles = self.styles
        ignored = self.ignored_key(pr) in self.ignored.keys
        if part == 0:
            parts = [
                ("> " if selected else "  ", styles["accent"] if selected else 0),
                ("[IGNORED] " if ignored else "", styles["muted"]),
                ("[UPDATE PENDING] " if pr_key(pr) in self.pending else "", styles["warn"]),
                (f"#{pr['number']}  {pr['title']}", curses.A_BOLD | (curses.A_REVERSE if selected else 0)),
            ]
        elif part in (1, 2):
            ci = ci_status(pr)
            review = pr.get("reviewDecision") or "NONE"
            merge = pr.get("mergeStateStatus") or "UNKNOWN"
            freshness = branch_status(pr)
            freshness_style = ("good" if pr.get("behind_by") == 0 else
                               "warn" if pr.get("behind_by") is not None else "muted")
            parts = [("    CI ", styles["muted"]), (ci, styles[status_style(ci)]),
                     ("   Review ", styles["muted"]), (review, styles[status_style(review)])]
            branch_parts = [("    Base ", styles["muted"]), (freshness, styles[freshness_style]),
                            ("   Merge ", styles["muted"]), (merge, styles[status_style(merge)])]
            if card_height == 3:
                branch_parts.append((f"   branch: {pr['headRefName']}", styles["muted"]))
            parts = parts if part == 1 else branch_parts
        else:
            parts = [(f"    branch: {pr['headRefName']}", styles["muted"])]
        if ignored:
            parts = [(text, curses.A_DIM | (attr & curses.A_REVERSE)) for text, attr in parts]
        draw_parts(self.screen, row, parts, list_width)

    def draw_grouped_items(self, items, width, height, card_height):
        rows = []
        selected_end = None
        for repo_index, label in enumerate(self.repo.labels):
            if repo_index:
                rows.append(("spacer", None, None))
            if repo_index in self.repo.failures:
                label += " [STALE]" if self.repo.snapshots[repo_index] is not None else " [ERROR]"
            elif repo_index in self.stale_repos:
                label += f" [STALE {self.cache_age(repo_index)}]"
            rows.append(("header", label, None))
            matching = [(index, pr) for index, pr in enumerate(items) if pr["_repo_index"] == repo_index]
            if not matching:
                rows.append(("empty", None, None))
            for index, pr in matching:
                for part in range(card_height):
                    rows.append(("pr", index, part))
                if index == self.selected:
                    selected_end = len(rows)
        start = max(0, selected_end - height) if selected_end is not None else 0
        for offset, (kind, value, part) in enumerate(rows[start:start + height]):
            row = 3 + offset
            if kind == "header":
                draw_line(self.screen, row, 0, f" {value}", width, self.styles["accent"])
            elif kind == "empty":
                draw_line(self.screen, row, 0, "  No matching open PRs.", width, self.styles["muted"])
            elif kind == "pr":
                self.draw_pr_row(items[value], value == self.selected, part, row, width, card_height)

    def draw_checkout_changes(self):
        self.screen.erase()
        height, width = self.screen.getmaxyx()
        width = max(0, width - 1)
        if height > 0:
            draw_parts(self.screen, 0, [
                (f" {self.refresh_label()}", self.styles["muted"]),
                ("  LOCAL CHANGES", self.styles["accent"]),
            ], width)
        if self.checkout_width != width:
            self.checkout_lines = wrap_cells(self.checkout_changes, max(1, width - 1))
            self.checkout_width = width
        visible = max(0, height - 3)
        self.checkout_scroll = min(self.checkout_scroll, max(0, len(self.checkout_lines) - visible))
        for index, line in enumerate(self.checkout_lines[self.checkout_scroll:self.checkout_scroll + visible]):
            draw_line(self.screen, index + 1, 0, line, width)
        if height >= 2:
            draw_line(self.screen, height - 2, 0, " y: stash  n/Esc: abort  j/k: scroll",
                      width, self.styles["muted"])
        if height >= 1:
            draw_line(self.screen, height - 1, 0, self.message, width, self.styles["warn"])
        self.screen.refresh()

    def run(self):
        self.screen.keypad(True)
        self.screen.timeout(250)
        self.styles = color_styles()
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if self.cache:
            self.load_cached()
        self.refresh()
        while True:
            self.process_result()
            if (not self.busy and not self.prompt and
                    time.monotonic() - self.last_refresh >= self.poll_interval):
                self.refresh()
            self.update_details()
            self.update_diff()
            self.draw()
            key = self.screen.getch()
            if key in (-1, curses.KEY_MOUSE):
                continue
            if key == curses.KEY_RESIZE:
                if self.is_narrow():
                    self.show_details = self.details_focus
                continue
            self.record_activity()
            if self.prompt:
                self.handle_prompt(key)
            elif key == ord("q"):
                if self.busy:
                    self.message = "Wait for the current GitHub request to finish."
                else:
                    return
            elif (self.view == "tabs"
                  and (ord("1") <= key <= ord("9") or key in (ord(","), ord(".")))):
                if key == ord(","):
                    index = (self.active_repo - 1) % len(self.repo.repositories)
                elif key == ord("."):
                    index = (self.active_repo + 1) % len(self.repo.repositories)
                else:
                    index = key - ord("1")
                if index < len(self.repo.repositories) and index != self.active_repo:
                    self.active_repo = index
                    self.selected = 0
                    self.details_scroll = 0
                    self.jump_to_changes = False
            elif key in (curses.KEY_DOWN, ord("j")) and self.details_focus:
                self.details_scroll += 1
            elif key in (curses.KEY_UP, ord("k")) and self.details_focus:
                self.details_scroll = max(0, self.details_scroll - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                self.select(self.selected + 1)
            elif key in (curses.KEY_UP, ord("k")):
                self.select(self.selected - 1)
            elif key == ord("\t"):
                self.details_focus = not self.details_focus
                if self.is_narrow():
                    self.show_details = self.details_focus
            elif key == ord("v"):
                if self.is_narrow():
                    self.show_details = not self.show_details
                    self.details_focus = self.show_details
            elif key in (ord("["), curses.KEY_LEFT, ord("h")):
                self.details_scroll = max(0, self.details_scroll - 3)
            elif key in (ord("]"), curses.KEY_RIGHT, ord("l")):
                self.details_scroll += 3
            elif key == curses.KEY_PPAGE:
                self.details_scroll = max(0, self.details_scroll - max(1, self.screen.getmaxyx()[0] - 9))
            elif key == curses.KEY_NPAGE:
                self.details_scroll += max(1, self.screen.getmaxyx()[0] - 9)
            elif key in (ord("g"), curses.KEY_HOME):
                self.details_scroll = 0
            elif key in (ord("G"), curses.KEY_END):
                self.details_scroll = sys.maxsize
            elif key == ord("c"):
                self.show_details = True
                self.details_focus = True
                self.jump_to_changes = True
            elif key == ord("i"):
                self.select_action(key)
            elif key in (ord("r"), ord("u"), ord("m"), ord("x"), ord("d"), ord("o")):
                if self.busy:
                    self.message = "Wait for the current GitHub request to finish."
                elif key == ord("r"):
                    self.diff_force = True
                    self.refresh()
                else:
                    self.select_action(key)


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


if __name__ == "__main__":
    sys.exit(main())

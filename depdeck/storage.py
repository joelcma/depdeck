"""Data kept on disk between runs: ignored PRs and the SQLite cache."""

import hashlib
import json
import math
import os
import sqlite3
import tempfile
import time
from contextlib import closing

from .commands import GhError


CACHE_RETENTION_SECONDS = 7 * 24 * 60 * 60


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

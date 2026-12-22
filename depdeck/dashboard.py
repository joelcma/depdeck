"""The interactive dashboard."""

import curses
import math
import sys
import textwrap
import time

from .commands import GhError
from .github import MultiRepository
from .storage import IgnoredPulls
from .terminal import (cell_width, color_styles, draw_line, draw_parts, monochrome_styles,
                       safe_text, status_style, wrap_cells)


POLL_SECONDS = 30
MAX_POLL_SECONDS = 10 * 60
# Terminals at least this many usable columns wide show the list and details side by side.
SPLIT_WIDTH = 80
ESCAPE = 27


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

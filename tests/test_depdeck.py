import concurrent.futures
import curses
import dataclasses
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import depdeck.cli


def pull(number=1, sha="before", author="dependabot", author_type="Bot"):
    return {
        "number": number,
        "url": f"https://github.com/owner/repo/pull/{number}",
        "title": "Bump a package",
        "headRefName": "dependabot/pip/example",
        "headRefOid": sha,
        "baseRefOid": "base",
        "behind_by": 1,
        "headRepository": {"nameWithOwner": "owner/repo"},
        "author": {"login": author, "__typename": author_type},
        "commits": {"nodes": []},
    }


def page(prs):
    return {"data": {"repository": {
        "mergeCommitAllowed": True,
        "squashMergeAllowed": True,
        "rebaseMergeAllowed": False,
        "pullRequests": {"nodes": prs},
    }}}


def detail_page(sha="before", contexts=None, body="Description"):
    rollup = {"contexts": {"nodes": contexts}} if contexts is not None else None
    return {"data": {"repository": {"pullRequest": {
        "bodyHTML": body, "headRefOid": sha,
        "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]},
    }}}}


def review_page(decision=None, viewer=None, reviews=None, sha="before", state="OPEN"):
    return [{"data": {"repository": {"pullRequest": {
        "state": state, "headRefOid": sha, "reviewDecision": decision,
        "viewerLatestReview": {"state": viewer} if viewer else None,
        "latestOpinionatedReviews": {
            "nodes": [{"state": state} for state in (reviews or [])],
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        },
    }}}}]


class ImmediateExecutor:
    def submit(self, operation, *args):
        future = concurrent.futures.Future()
        try:
            future.set_result(operation(*args))
        except Exception as exc:
            future.set_exception(exc)
        return future


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "cache" / "data.sqlite3"
        self.cache = depdeck.storage.Cache(self.path)
        self.repo = Mock()
        self.repo.host = "github.com"
        self.repo.name = "owner/repo"
        self.repo.refresh.return_value = ([pull()], [], ["merge"], [])
        self.repo.details.return_value = {"body": "Cached notes", "failures": []}
        self.repo.diff.return_value = "diff --git a/x b/x\n+cached"
        self.screen = Mock()
        self.screen.getmaxyx.return_value = (24, 120)

    def dashboard(self):
        return depdeck.dashboard.Dashboard(self.screen, self.repo, ImmediateExecutor(),
                                           cache=self.cache, scopes=["account-repo"])

    def populate(self):
        app = self.dashboard()
        app.refresh()
        app.process_result()
        app.update_details()
        app.update_details()
        app.update_diff()
        app.update_diff()
        return app

    def test_scopes_isolate_credentials_hosts_repositories_and_authors(self):
        repo = depdeck.github.Repository("owner/repo", "github.com")
        with patch.object(depdeck.github.Repository, "gh", return_value="secret-token") as gh:
            scope = depdeck.storage.cache_scope(repo)
            self.cache.put(scope, "snapshot", "", ["private content"])
            self.assertNotIn(b"secret-token", self.path.read_bytes())
            self.assertNotEqual(scope, depdeck.storage.cache_scope(dataclasses.replace(repo, name="owner/other")))
            self.assertNotEqual(scope, depdeck.storage.cache_scope(dataclasses.replace(repo, host="other.example")))
            self.assertNotEqual(scope, depdeck.storage.cache_scope(dataclasses.replace(repo, usernames=("renovate",))))
            gh.return_value = "other-token"
            self.assertIsNone(self.cache.get(depdeck.storage.cache_scope(repo), "snapshot"))

    def test_retains_data_for_an_hour_and_expires_after_a_week(self):
        with patch("time.time", return_value=1000):
            cache = depdeck.storage.Cache(self.path)
            cache.put("scope", "snapshot", "", ["data"])
        with patch("time.time", return_value=1000 + 3601):
            self.assertEqual(depdeck.storage.Cache(self.path).get("scope", "snapshot")[1], ["data"])
        with patch("time.time", return_value=1001 + depdeck.storage.CACHE_RETENTION_SECONDS):
            self.assertIsNone(depdeck.storage.Cache(self.path).get("scope", "snapshot"))

    def test_restart_shows_cached_data_and_keeps_it_on_refresh_failure(self):
        self.populate()
        self.repo.refresh.side_effect = depdeck.commands.GhError("Network unavailable")
        self.repo.details.side_effect = depdeck.commands.GhError("No details")
        self.repo.diff.reset_mock()
        app = self.dashboard()
        app.load_cached()
        self.assertEqual(app.selected_pr()["number"], 1)
        self.assertEqual(app.stale_repos, {0})
        app.refresh()
        app.update_details()
        app.update_details()
        app.update_diff()
        app.process_result()
        app.draw()
        rendered = [call.args[2] for call in self.screen.addnstr.call_args_list]
        self.assertTrue(any("STALE" in text for text in rendered))
        self.assertTrue(any("Cached notes" in text for text in rendered))
        self.assertTrue(any("Cached changes" in text for text in rendered))
        self.assertIn("Network unavailable", app.message)
        self.repo.diff.assert_not_called()
        app.select_action(ord("x"))
        self.assertIn("stale", app.message)
        self.repo.close.assert_not_called()

    def test_diff_reused_only_for_matching_live_heads_and_forced_refresh(self):
        self.populate()
        self.repo.diff.reset_mock()
        app = self.dashboard()
        app.load_cached()
        app.update_diff()
        self.assertTrue(app.diff_cached)
        self.repo.diff.assert_not_called()
        app.refresh()
        app.process_result()
        app.update_diff()
        self.assertFalse(app.diff_cached)
        self.repo.diff.assert_not_called()
        app.diff_force = True
        app.update_diff()
        app.update_diff()
        self.assertEqual(self.repo.diff.call_count, 1)
        self.repo.refresh.return_value = ([dict(pull(), baseRefOid="new-base")], [], ["merge"], [])
        app.refresh()
        app.process_result()
        app.update_diff()
        app.update_diff()
        self.assertEqual(self.repo.diff.call_count, 2)
        self.assertEqual(self.repo.diff.call_args.args[0]["baseRefOid"], "new-base")
        self.repo.refresh.return_value = ([dict(pull(sha="new-head"),
                                                baseRefOid="new-base")], [], ["merge"], [])
        app.refresh()
        app.process_result()
        app.update_diff()
        app.update_diff()
        self.assertEqual(self.repo.diff.call_count, 3)
        self.assertEqual(self.repo.diff.call_args.args[0]["headRefOid"], "new-head")

    def test_multi_repository_failure_only_stales_the_failed_snapshot(self):
        first = Mock(name="first")
        first.name, first.host, first.path = "owner/first", "github.com", "/first"
        second = Mock(name="second")
        second.name, second.host, second.path = "owner/second", "github.com", "/second"
        first.refresh.return_value = ([dict(pull(), title="First")], [], ["merge"], [])
        second.refresh.return_value = ([dict(pull(), title="Second")], [], ["merge"], [])
        multi = depdeck.github.MultiRepository([first, second], "grouped")
        app = depdeck.dashboard.Dashboard(self.screen, multi, ImmediateExecutor(),
                                          cache=self.cache, scopes=["first", "second"])
        app.refresh()
        app.process_result()
        second.refresh.side_effect = depdeck.commands.GhError("Second unavailable")
        restarted = depdeck.dashboard.Dashboard(self.screen, multi, ImmediateExecutor(),
                                                cache=self.cache, scopes=["first", "second"])
        restarted.load_cached()
        restarted.refresh()
        restarted.process_result()
        self.assertEqual(restarted.stale_repos, {1})
        self.assertEqual([pr["title"] for pr in restarted.opened], ["First", "Second"])
        restarted.select(1)
        restarted.select_action(ord("x"))
        self.assertIn("stale", restarted.message)
        second.close.assert_not_called()
        restarted.select(0)
        restarted.select_action(ord("x"))
        self.assertEqual(restarted.prompt[0], "close")

    def test_confirmed_close_updates_disk_snapshot_even_if_refresh_fails(self):
        self.repo.refresh.return_value = ([pull(), pull(2)], [], ["merge"], [])
        app = self.dashboard()
        app.refresh()
        app.process_result()
        original_time = self.cache.get("account-repo", "snapshot")[0]
        app.select_action(ord("x"))
        app.handle_prompt(ord("y"))
        self.repo.refresh.side_effect = depdeck.commands.GhError("Network unavailable")
        app.process_result()
        app.process_result()
        restarted = self.dashboard()
        restarted.load_cached()
        self.assertEqual([pr["number"] for pr in restarted.opened], [2])
        self.assertEqual(self.cache.get("account-repo", "snapshot")[0], original_time)
        self.assertIn(0, restarted.stale_repos)

    def test_force_diff_waits_for_the_inflight_refresh(self):
        app = self.populate()
        self.repo.diff.reset_mock()
        app.busy = True
        app.refreshing = True
        app.diff_force = True
        app.update_diff()
        self.repo.diff.assert_not_called()
        self.assertTrue(app.diff_force)
        app.busy = False
        app.refreshing = False
        app.update_diff()
        app.update_diff()
        self.repo.diff.assert_called_once()

    def test_cached_repository_resolution_survives_offline_restart(self):
        root = Path(self.temp.name) / "repo"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
        repo = depdeck.github.Repository("owner/repo", "github.com", str(root))
        with patch.object(depdeck.github.Repository, "current", return_value=repo) as current:
            resolved, warnings = depdeck.config.resolve_repository(str(root), self.cache, True)
            self.assertEqual(resolved, repo)
            self.assertEqual(warnings, [])
            current.side_effect = depdeck.commands.GhError("Network unavailable")
            resolved, warnings = depdeck.config.resolve_repository(str(root), self.cache, True)
            self.assertEqual(resolved, repo)
            self.assertEqual(warnings, [])
            self.assertEqual(current.call_count, 1)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Test User"],
                           check=True, capture_output=True)
            resolved, warnings = depdeck.config.resolve_repository(str(root), self.cache, True)
            self.assertEqual(resolved, repo)
            self.assertEqual(current.call_count, 1)
            subprocess.run(["git", "-C", str(root), "remote", "add",
                            "origin", "https://github.com/owner/other.git"],
                           check=True, capture_output=True)
            with self.assertRaisesRegex(depdeck.commands.GhError, "Network unavailable"):
                depdeck.config.resolve_repository(str(root), self.cache, True)

    def test_live_validation_failure_prevents_update_close_and_checkout(self):
        app = self.dashboard()
        app.refresh()
        app.process_result()
        self.repo.verify_open.side_effect = depdeck.commands.GhError("PR head changed")
        for key in ("u", "x", "o"):
            with self.subTest(key=key):
                app.select_action(ord(key))
                if key != "o":
                    app.handle_prompt(ord("y"))
                app.process_result()
                self.assertIn("PR head changed", app.message)
        self.repo.update.assert_not_called()
        self.repo.close.assert_not_called()
        self.repo.worktree_changes.assert_not_called()

    def test_cache_error_is_visible(self):
        app = self.dashboard()
        app.cache = Mock()
        app.cache.get.side_effect = depdeck.commands.GhError("Cache unreadable")
        app.load_cached()
        app.draw()
        rendered = [call.args[2] for call in self.screen.addnstr.call_args_list]
        self.assertTrue(any("CACHE ERROR" in text for text in rendered))
        self.assertTrue(any("Cache unreadable" in text for text in rendered))

    def test_invalid_cached_data_is_reported_without_hiding_live_data(self):
        self.cache.put("account-repo", "snapshot", "", [[{"number": 1}], [], [], []])
        app = self.dashboard()
        app.load_cached()
        self.assertIn("Invalid cached snapshot", app.cache_error)
        self.assertEqual(app.opened, [])
        app.refresh()
        app.process_result()
        self.assertEqual(app.selected_pr()["number"], 1)
        self.cache.put("account-repo", "details", 1, {"head": "before", "data": {}})
        app.update_details()
        app.update_details()
        self.assertIn("Invalid cached details", app.cache_error)
        self.assertEqual(app.details_data["body"], "Cached notes")


class IgnoredPullsTests(unittest.TestCase):
    def test_persistence_and_unignore_across_restarts(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state" / "ignored.json"
            key = ("github.com", "owner/repo", 7)
            store = depdeck.storage.IgnoredPulls(path)
            self.assertTrue(store.toggle(key))
            store = depdeck.storage.IgnoredPulls(path)
            self.assertIn(key, store.keys)
            self.assertFalse(store.toggle(key))
            self.assertNotIn(key, depdeck.storage.IgnoredPulls(path).keys)

    def test_invalid_file_is_reported(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "ignored.json"
            for content in ("{", '[["github.com", "owner/repo", true]]'):
                path.write_text(content)
                with self.subTest(content=content), self.assertRaises(depdeck.commands.GhError):
                    depdeck.storage.IgnoredPulls(path)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        environment = patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.root / "cache"),
                                              "XDG_STATE_HOME": str(self.root / "state")})
        environment.start()
        self.addCleanup(environment.stop)
        scope = patch("depdeck.cli.cache_scope", return_value="test-scope")
        scope.start()
        self.addCleanup(scope.stop)
        (self.root / "one repo").mkdir()
        (self.root / "two").mkdir()

    def test_loads_relative_and_absolute_paths_from_config_directory(self):
        config = self.root / "custom.yml"
        config.write_text(f"repositories:\n  - 'one repo'\n  - '{self.root / 'two'}'\nview: tabs\n")
        paths, view, usernames, merge_method = depdeck.config.load_config(config)
        self.assertEqual(paths, [str((self.root / "one repo").resolve()),
                                 str((self.root / "two").resolve())])
        self.assertEqual(view, "tabs")
        self.assertIsNone(usernames)
        self.assertIsNone(merge_method)

    def test_loads_author_names_and_merge_method(self):
        config = self.root / "custom.yml"
        config.write_text(
            "repositories: [two]\nusernames: [dependabot, ' renovate[bot] ']\n"
            "merge_method: squash\n"
        )
        _, _, usernames, merge_method = depdeck.config.load_config(config)
        self.assertEqual(usernames, ("dependabot", "renovate[bot]"))
        self.assertEqual(merge_method, "squash")

    def test_invalid_configuration_reports_errors(self):
        config = self.root / "bad.yml"
        for content in ("repositories: []", "repositories: [two]\nview: other",
                        "repositories: [missing]", "repositories: [two, two]",
                        "repositories: [two]\nlayuot: tabs", "repositories: [",
                        "repositories: [two]\nusernames: []",
                        "repositories: [two]\nusernames: null",
                        "repositories: [two]\nusernames: [123]",
                        "repositories: [two]\nmerge_method: invalid",
                        "repositories: [two]\nmerge_method: null",
                        "repositories: [two]\nmerge_method: [merge]"):
            with self.subTest(content=content):
                config.write_text(content)
                with self.assertRaises(depdeck.commands.GhError):
                    depdeck.config.load_config(config)

    def test_default_and_explicit_config_selection(self):
        default = self.root / ".depdeck.yml"
        explicit = self.root / "other.yml"
        default.write_text("repositories: [two]\n")
        explicit.write_text("repositories: ['one repo']\nview: tabs\n")
        repo = depdeck.github.Repository("owner/repo", "github.com")
        with patch("pathlib.Path.cwd", return_value=self.root), \
                patch("depdeck.github.Repository.current", return_value=repo) as current, \
                patch("curses.wrapper"), \
                patch("sys.stdin.isatty", return_value=True), \
                patch("sys.stdout.isatty", return_value=True):
            with patch("sys.argv", ["depdeck"]):
                self.assertEqual(depdeck.cli.main(), 0)
            current.assert_called_once_with(str((self.root / "two").resolve()))
            current.reset_mock()
            with patch("sys.argv", ["depdeck", "--config", str(explicit)]):
                self.assertEqual(depdeck.cli.main(), 0)
            current.assert_called_once_with(str((self.root / "one repo").resolve()))

    def test_no_config_keeps_current_repository_behavior(self):
        repo = depdeck.github.Repository("owner/repo", "github.com")
        with patch("pathlib.Path.cwd", return_value=self.root), \
                patch("depdeck.github.Repository.current", return_value=repo) as current, \
                patch("curses.wrapper"), \
                patch("sys.stdin.isatty", return_value=True), \
                patch("sys.stdout.isatty", return_value=True), \
                patch("sys.argv", ["depdeck"]):
            self.assertEqual(depdeck.cli.main(), 0)
        current.assert_called_once_with()

    def test_settings_are_applied_to_configured_repositories(self):
        config = self.root / "custom.yml"
        config.write_text("repositories: [two]\nusernames: [renovate]\nmerge_method: rebase\n")
        repo = depdeck.github.Repository("owner/repo", "github.com")
        with patch("depdeck.github.Repository.current", return_value=repo), \
                patch("depdeck.cli.Dashboard") as dashboard, \
                patch("curses.wrapper", side_effect=lambda callback: callback(Mock())), \
                patch("sys.stdin.isatty", return_value=True), \
                patch("sys.stdout.isatty", return_value=True), \
                patch("sys.argv", ["depdeck", "--config", str(config)]):
            self.assertEqual(depdeck.cli.main(), 0)
        configured = dashboard.call_args.args[1]
        self.assertEqual(configured.repositories[0].usernames, ("renovate",))
        self.assertEqual(configured.merge_method, "rebase")

    @patch.dict(os.environ, {"GH_REPO": "wrong/repo"})
    @patch("subprocess.run")
    def test_configured_repository_does_not_inherit_gh_repo_override(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        depdeck.commands.run_gh("repo", "view", cwd="/configured/repo")
        self.assertEqual(run.call_args.kwargs["cwd"], "/configured/repo")
        self.assertNotIn("GH_REPO", run.call_args.kwargs["env"])


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {
            "GIT_AUTHOR_NAME": "DepDeck Test", "GIT_AUTHOR_EMAIL": "test@example.test",
            "GIT_COMMITTER_NAME": "DepDeck Test", "GIT_COMMITTER_EMAIL": "test@example.test",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        original_dir = os.getcwd()
        self.addCleanup(os.chdir, original_dir)
        os.chdir(self.temp.name)
        self.git("init", "-q")
        Path("tracked.txt").write_text("base\n")
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=DepDeck Test", "-c", "user.email=test@example.test",
                 "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                 "commit", "-qm", "base")
        self.git("branch", "pr-branch")
        self.repo = depdeck.github.Repository("owner/repo", "github.com")

    def git(self, *args):
        return subprocess.run(
            ["git", "--no-pager", *args], check=True, capture_output=True, text=True
        ).stdout

    def switch_pr(self, *args):
        self.assertEqual(args, ("pr", "checkout", "1", "--repo", "github.com/owner/repo"))
        self.git("switch", "pr-branch")
        return ""

    @patch("depdeck.commands.run_gh")
    def test_clean_worktree_checks_out_without_stash(self, gh):
        gh.side_effect = self.switch_pr
        root, changes = self.repo.worktree_changes()
        self.assertEqual(changes, "")
        self.repo.checkout(pull(), root, changes)
        self.assertEqual(self.git("branch", "--show-current").strip(), "pr-branch")
        self.assertEqual(self.git("stash", "list"), "")

    @patch("depdeck.commands.run_gh")
    def test_preview_and_stash_staged_unstaged_and_untracked_changes(self, gh):
        Path("tracked.txt").write_text("staged\n")
        self.git("add", "tracked.txt")
        Path("tracked.txt").write_text("unstaged\n")
        Path("new.txt").write_text("untracked content\n")
        gh.side_effect = self.switch_pr
        root, changes = self.repo.worktree_changes()
        self.assertIn("+staged", changes)
        self.assertIn("+unstaged", changes)
        self.assertIn("+untracked content", changes)
        self.repo.checkout(pull(), root, changes)
        self.assertEqual(self.git("branch", "--show-current").strip(), "pr-branch")
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
        self.assertEqual(self.git("show", "stash@{0}:tracked.txt"), "unstaged\n")
        self.assertEqual(self.git("show", "stash@{0}^2:tracked.txt"), "staged\n")
        self.assertEqual(self.git("show", "stash@{0}^3:new.txt"), "untracked content\n")

    @patch("depdeck.commands.run_gh")
    def test_changed_preview_aborts_before_stashing_or_checkout(self, gh):
        Path("new.txt").write_text("first\n")
        root, changes = self.repo.worktree_changes()
        Path("new.txt").write_text("changed\n")
        with self.assertRaisesRegex(depdeck.commands.GhError, "Local changes changed"):
            self.repo.checkout(pull(), root, changes)
        gh.assert_not_called()
        self.assertEqual(Path("new.txt").read_text(), "changed\n")
        self.assertEqual(self.git("stash", "list"), "")

    @patch("depdeck.commands.run_gh")
    def test_new_changes_after_clean_check_abort_checkout(self, gh):
        root, changes = self.repo.worktree_changes()
        Path("new.txt").write_text("new work\n")
        with self.assertRaisesRegex(depdeck.commands.GhError, "Local changes changed"):
            self.repo.checkout(pull(), root, changes)
        gh.assert_not_called()
        self.assertEqual(Path("new.txt").read_text(), "new work\n")

    @patch("depdeck.commands.run_gh")
    def test_untracked_filename_starting_with_dash_is_stashed(self, gh):
        Path("--draft file.txt").write_text("draft content\n")
        gh.side_effect = self.switch_pr
        root, changes = self.repo.worktree_changes()
        self.assertIn("+draft content", changes)
        self.repo.checkout(pull(), root, changes)
        self.assertEqual(self.git("show", "stash@{0}^3:--draft file.txt"), "draft content\n")

    @patch("depdeck.commands.run_gh", side_effect=depdeck.commands.GhError("checkout failed"))
    def test_checkout_failure_reports_that_changes_were_stashed(self, gh):
        Path("new.txt").write_text("keep me\n")
        root, changes = self.repo.worktree_changes()
        with self.assertRaisesRegex(depdeck.commands.GhError, "Changes were stashed, but checkout failed"):
            self.repo.checkout(pull(), root, changes)
        self.assertEqual(self.git("show", "stash@{0}^3:new.txt"), "keep me\n")

    def test_preview_in_subdirectory_includes_root_changes(self):
        Path("outside.txt").write_text("outside change\n")
        Path("subdir").mkdir()
        os.chdir("subdir")
        root, changes = self.repo.worktree_changes()
        self.assertTrue(os.path.samefile(root, self.temp.name))
        self.assertIn("+outside change", changes)

    @patch("depdeck.commands.run_gh", return_value="")
    def test_configured_checkout_uses_its_own_worktree(self, gh):
        self.repo = depdeck.github.Repository("owner/repo", "github.com", self.temp.name)
        with tempfile.TemporaryDirectory() as elsewhere:
            os.chdir(elsewhere)
            try:
                root, changes = self.repo.worktree_changes()
                self.assertTrue(os.path.samefile(root, self.temp.name))
                self.repo.checkout(pull(), root, changes)
            finally:
                os.chdir(self.temp.name)
        gh.assert_called_once_with("pr", "checkout", "1", "--repo", "github.com/owner/repo",
                                   cwd=self.temp.name)


class MultiRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.first = Mock()
        self.first.name = "owner/first"
        self.first.host = "github.com"
        self.first.path = "/first"
        self.first.refresh.return_value = ([dict(pull(), title="First",
            url="https://github.com/owner/first/pull/1")], [], ["merge"], [])
        self.second = Mock()
        self.second.name = "owner/second"
        self.second.host = "github.com"
        self.second.path = "/second"
        self.second.refresh.return_value = ([dict(pull(), title="Second",
            url="https://github.example.com/owner/second/pull/1")], [], ["squash"], [])
        self.repo = depdeck.github.MultiRepository([self.first, self.second], "grouped")
        self.app = depdeck.dashboard.Dashboard(Mock(), self.repo, ImmediateExecutor())
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.refresh()
        self.app.process_result()

    def test_ignore_distinguishes_repositories_and_survives_refresh(self):
        self.app.select_action(ord("i"))
        first, second = self.app.opened
        self.assertIn(self.app.ignored_key(first), self.app.ignored.keys)
        self.assertNotIn(self.app.ignored_key(second), self.app.ignored.keys)
        self.app.refresh()
        self.app.process_result()
        self.assertIn(self.app.ignored_key(self.app.opened[0]), self.app.ignored.keys)
        self.assertNotIn(self.app.ignored_key(self.app.opened[1]), self.app.ignored.keys)

    def test_grouped_view_has_repository_headers_and_distinct_prs(self):
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertIn(" owner/first", rendered)
        self.assertIn(" owner/second", rendered)
        self.assertIn("#1  First", rendered)
        self.assertIn("#1  Second", rendered)
        first_header = next(call.args[0] for call in self.app.screen.addnstr.call_args_list
                            if call.args[2] == " owner/first")
        second_header = next(call.args[0] for call in self.app.screen.addnstr.call_args_list
                             if call.args[2] == " owner/second")
        last_first_row = max(call.args[0] for call in self.app.screen.addnstr.call_args_list
                             if first_header < call.args[0] < second_header and call.args[1] < 59)
        self.assertEqual(second_header - last_first_row, 2)
        self.assertNotEqual(depdeck.dashboard.pr_key(self.app.opened[0]), depdeck.dashboard.pr_key(self.app.opened[1]))

    def test_merge_and_checkout_use_the_selected_repository(self):
        self.app.select(1)
        self.app.select_action(ord("m"))
        self.assertIn("1=squash", self.app.message)
        self.app.handle_prompt(ord("1"))
        self.assertIn("owner/second #1", self.app.message)
        self.app.handle_prompt(ord("y"))
        self.second.merge.assert_called_once_with(self.app.opened[1], "squash")
        self.first.merge.assert_not_called()
        self.second.refresh.return_value = ([dict(pull(2), title="Another")], [], ["squash"], [])
        self.app.process_result()
        self.app.process_result()
        self.app.select(1)
        self.second.worktree_changes.return_value = ("/second", "")
        self.app.select_action(ord("o"))
        self.app.process_result()
        self.second.checkout.assert_called_once_with(self.app.opened[1], "/second", "")
        self.first.checkout.assert_not_called()

    def test_configured_merge_method_requires_confirmation(self):
        self.repo.merge_method = "squash"
        self.app.select(1)
        self.app.select_action(ord("m"))
        self.assertIn("Approve if needed and merge owner/second #1 using squash", self.app.message)
        self.assertEqual(self.app.prompt[0], "merge")
        self.app.handle_prompt(ord("n"))
        self.second.merge.assert_not_called()
        self.app.select_action(ord("m"))
        self.app.handle_prompt(ord("y"))
        self.second.merge.assert_called_once_with(self.app.opened[1], "squash")

    def test_unavailable_configured_merge_method_does_not_merge(self):
        self.repo.merge_method = "squash"
        self.app.select_action(ord("m"))
        self.assertIsNone(self.app.prompt)
        self.assertIn("not enabled", self.app.message)
        self.first.merge.assert_not_called()

    def test_close_only_removes_matching_repository_pr(self):
        self.app.pending[(0, 1)] = "before"
        self.app.pending[(1, 1)] = "before"
        self.app.select(1)
        self.app.select_action(ord("x"))
        self.app.handle_prompt(ord("y"))
        self.app.process_result()
        self.assertEqual([depdeck.dashboard.pr_key(pr) for pr in self.app.opened], [(0, 1)])
        self.assertIn((0, 1), self.app.pending)
        self.assertNotIn((1, 1), self.app.pending)
        self.assertEqual(self.app.closed_prs, {(1, 1)})
        self.second.close.assert_called_once()
        self.first.close.assert_not_called()

    def test_failed_repository_refresh_keeps_its_snapshot_and_reports_error(self):
        self.second.refresh.side_effect = depdeck.commands.GhError("No access")
        opened, _, _, errors = self.repo.refresh()
        self.assertEqual([pr["title"] for pr in opened], ["First", "Second"])
        self.assertTrue(any("owner/second: No access" in error for error in errors))
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertIn(" owner/second [STALE]", rendered)

    def test_details_cache_distinguishes_identical_numbers_and_heads(self):
        self.first.details.return_value = {"body": "first details", "failures": []}
        self.second.details.return_value = {"body": "second details", "failures": []}
        self.app.update_details()
        self.app.update_details()
        self.assertEqual(self.app.details_data["body"], "first details")
        self.app.select(1)
        self.app.update_details()
        self.app.update_details()
        self.assertEqual(self.app.details_data["body"], "second details")

    def test_details_link_follows_selected_repository_while_loading(self):
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertIn(" https://github.com/owner/first/pull/1", rendered)
        self.app.select(1)
        self.app.screen.reset_mock()
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertIn(" https://github.example.com/owner/second/pull/1", rendered)
        self.assertNotIn(" https://github.com/owner/first/pull/1", rendered)

    def test_grouped_view_scrolls_to_selected_repository(self):
        self.app.screen.getmaxyx.return_value = (14, 120)
        self.app.select(1)
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertIn(" owner/second", rendered)
        self.assertIn("#1  Second", rendered)

    def test_tab_header_keeps_later_active_repository_visible(self):
        repositories = []
        for index in range(12):
            repo = Mock()
            repo.name = f"owner/repo-{index + 1}"
            repo.path = f"/repo-{index + 1}"
            repositories.append(repo)
        self.app.repo = depdeck.github.MultiRepository(repositories, "tabs")
        self.app.active_repo = 11
        self.app.opened = [dict(pull(), _repo_index=11)]
        self.app.screen.getmaxyx.return_value = (24, 50)
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertTrue(any("12:owner/repo-12" in text for text in rendered))

    @patch("curses.curs_set")
    @patch("depdeck.dashboard.color_styles")
    def test_numbered_tabs_switch_repositories(self, colors, cursor):
        self.repo.view = "tabs"
        self.app.refresh = Mock()
        self.app.process_result = Mock()
        self.app.update_details = Mock()
        self.app.update_diff = Mock()
        self.app.draw = Mock()
        observed = []
        keys = iter([ord("2"), ord(","), ord("."), ord("q")])

        def getch():
            observed.append(self.app.selected_pr()["title"])
            return next(keys)

        self.app.screen.getch.side_effect = getch
        self.app.run()
        self.assertEqual(observed, ["First", "Second", "First", "Second"])


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.repo = depdeck.github.Repository("owner/repo", "github.com")
        patcher = patch.object(depdeck.github.Repository, "api")
        self.api = patcher.start()
        self.addCleanup(patcher.stop)

    @patch("depdeck.commands.api_json")
    def test_graphql_dependabot_author_appears_in_open_prs(self, api):
        pr = pull(author="dependabot")
        api.return_value = [page([pr])]
        prs, _ = self.repo.pulls("OPEN")
        self.assertEqual([item["number"] for item in prs], [1])
        self.assertIn("author { login __typename }", depdeck.github.QUERY)

    @patch("depdeck.commands.api_json")
    def test_open_prs_paginate_and_filter_dependabot(self, api):
        api.return_value = [
            page([pull(), pull(2, author="other"), pull(4, author_type="User")]),
            page([pull(3, author="dependabot[bot]")]),
        ]
        prs, methods = self.repo.pulls("OPEN")
        self.assertEqual([pr["number"] for pr in prs], [1, 3])
        self.assertEqual(methods, ["merge", "squash"])
        self.assertIn("--paginate", api.call_args.args)
        self.assertIn("--slurp", api.call_args.args)

    @patch("depdeck.commands.api_json")
    def test_configured_author_names_filter_bots_and_users(self, api):
        repo = depdeck.github.Repository("owner/repo", "github.com", usernames=("Renovate[bot]", "Alice"))
        api.return_value = [page([
            pull(1, author="renovate"),
            pull(2, author="renovate[bot]"),
            pull(3, author="ALICE", author_type="User"),
            pull(4, author="renovate", author_type="User"),
            pull(5, author="dependabot"),
            {**pull(6), "author": None},
        ])]
        prs, _ = repo.pulls("OPEN")
        self.assertEqual([pr["number"] for pr in prs], [1, 2, 3])
        api.return_value = page([pull(7, author="renovate[bot]"), pull(8)])
        self.assertEqual([pr["number"] for pr in repo.pulls("MERGED")[0]], [7])

    @patch("depdeck.commands.api_json")
    def test_recent_merged_prs_are_bounded(self, api):
        api.return_value = page([pull()])
        self.repo.pulls("MERGED")
        self.assertNotIn("--paginate", api.call_args.args)

    @patch("depdeck.commands.api_json")
    def test_compare_branches_distinguishes_current_behind_and_stale(self, api):
        prs = [pull(1), pull(2), pull(3)]
        api.return_value = {"data": {"repository": {
            "pr1": {"headRefOid": "before", "baseRef": {"compare": {"behindBy": 0}}},
            "pr2": {"headRefOid": "before", "baseRef": {"compare": {"behindBy": 4}}},
            "pr3": {"headRefOid": "changed", "baseRef": {"compare": {"behindBy": 0}}},
        }}}
        errors = self.repo.compare_branches(prs)
        self.assertEqual([pr["behind_by"] for pr in prs], [0, 4, None])
        self.assertIn("#3", errors[0])
        query = next(arg for arg in api.call_args.args if arg.startswith("query="))
        self.assertIn('compare(headRef: "before")', query)

    @patch("depdeck.commands.api_json", side_effect=depdeck.commands.GhError("No access"))
    def test_failed_comparison_is_reported_as_unknown(self, api):
        prs = [pull()]
        errors = self.repo.compare_branches(prs)
        self.assertIsNone(prs[0]["behind_by"])
        self.assertIn("No access", errors[0])

    @patch("depdeck.commands.api_json")
    def test_compare_branches_batches_all_prs(self, api):
        prs = [pull(number) for number in range(1, 42)]
        api.side_effect = [
            {"data": {"repository": {
                f"pr{pr['number']}": {
                    "headRefOid": "before", "baseRef": {"compare": {"behindBy": 0}}
                } for pr in batch
            }}} for batch in (prs[:40], prs[40:])
        ]
        self.assertEqual(self.repo.compare_branches(prs), [])
        self.assertEqual(api.call_count, 2)
        self.assertTrue(all(pr["behind_by"] == 0 for pr in prs))

    @patch("depdeck.commands.api_json")
    def test_details_collect_failed_checks_from_all_pages(self, api):
        api.return_value = [
            detail_page(contexts=[
                {"__typename": "CheckRun", "name": "tests / linux", "conclusion": "FAILURE",
                 "status": "COMPLETED", "detailsUrl": "https://example.test/run"},
                {"__typename": "CheckRun", "name": "build", "conclusion": "SUCCESS",
                 "status": "COMPLETED", "detailsUrl": None},
            ]),
            detail_page(contexts=[
                {"__typename": "StatusContext", "context": "external/ci",
                 "state": "ERROR", "targetUrl": "https://example.test/status"},
            ]),
        ]
        details = self.repo.details(pull())
        self.assertEqual(details["body"], "Description")
        self.assertEqual(details["failures"], [
            ("tests / linux", "FAILURE", "https://example.test/run"),
            ("external/ci", "ERROR", "https://example.test/status"),
        ])
        self.assertIn("--paginate", api.call_args.args)

    @patch("depdeck.commands.api_json")
    def test_details_without_checks_and_changed_head(self, api):
        api.return_value = [detail_page()]
        self.assertEqual(self.repo.details(pull())["failures"], [])
        api.return_value = [detail_page(sha="new")]
        with self.assertRaisesRegex(depdeck.commands.GhError, "head changed"):
            self.repo.details(pull())

    @patch("depdeck.commands.api_json")
    def test_details_convert_github_html_to_readable_text(self, api):
        body = (
            '<p>Bumps <a href="https://example.test/qs">qs</a>.</p>'
            '<details><summary>Changelog</summary><blockquote>'
            '<h2>6.17.2</h2><ul><li>[Fix] <code>parse</code>: '
            'handle A &amp; B (<a href="https://example.test/651">#651</a>)'
            '</li><li>Second fix<ul><li>Nested change</li></ul></li></ul>'
            '</blockquote></details><!-- ignored -->'
        )
        api.return_value = [detail_page(body=body)]
        description = self.repo.details(pull())["body"]
        self.assertIn("qs (https://example.test/qs)", description)
        self.assertIn("Changelog\n", description)
        self.assertIn("- [Fix] parse: handle A & B (#651 (https://example.test/651))", description)
        self.assertIn("  - Nested change", description)
        self.assertNotIn("<", description)
        self.assertIn("bodyHTML", depdeck.github.DETAIL_QUERY)

    def test_description_keeps_preformatted_code_and_decodes_entities(self):
        text = depdeck.description.format_description(
            "<p>Example:</p><pre><code>  a &lt; b\n  x &amp;&amp; y\n</code></pre>"
            "<script>ignored</script><ol><li>first</li><li>second</li></ol>"
        )
        self.assertIn("  a < b\n  x && y\n", text)
        self.assertIn("1. first\n2. second", text)
        self.assertNotIn("ignored", text)

    @patch("depdeck.commands.api_json", return_value=review_page(decision="APPROVED"))
    def test_update_and_merge_guard_the_expected_head(self, api):
        self.api.return_value = '{"merged": true}'
        self.repo.update(pull())
        self.assertIn("expected_head_sha=before", self.api.call_args.args)
        self.repo.merge(pull(), "squash")
        self.assertIn("sha=before", self.api.call_args.args)
        self.assertIn("merge_method=squash", self.api.call_args.args)

    def test_diff_is_checked_against_selected_head(self):
        diff = "diff --git a/file b/file\n-old\n+new\n"
        self.api.side_effect = [diff, '{"head": {"sha": "before"}, "base": {"sha": "base"}}']
        self.assertEqual(self.repo.diff(pull()), diff)
        self.assertIn("Accept: application/vnd.github.v3.diff", self.api.call_args_list[0].args)
        self.api.side_effect = [diff, '{"head": {"sha": "changed"}, "base": {"sha": "base"}}']
        with self.assertRaisesRegex(depdeck.commands.GhError, "head changed"):
            self.repo.diff(pull())
        self.api.side_effect = [diff, '{"head": {"sha": "before"}, "base": {"sha": "new"}}']
        with self.assertRaisesRegex(depdeck.commands.GhError, "base changed"):
            self.repo.diff(pull())

    def test_live_action_validation_requires_open_pr_and_matching_head(self):
        self.api.return_value = '{"state": "open", "head": {"sha": "before"}}'
        self.repo.verify_open(pull())
        for response, error in (
            ('{"state": "closed", "head": {"sha": "before"}}', "no longer open"),
            ('{"state": "open", "head": {"sha": "changed"}}', "head changed"),
            ('not json', "invalid PR response"),
        ):
            with self.subTest(response=response):
                self.api.return_value = response
                with self.assertRaisesRegex(depdeck.commands.GhError, error):
                    self.repo.verify_open(pull())

    def test_close_changes_pr_state_without_merging(self):
        self.api.return_value = '{"state": "closed", "merged_at": null}'
        self.repo.close(pull(2))
        self.api.assert_called_once_with(
            "repos/owner/repo/pulls/2", "--method", "PATCH", "-f", "state=closed"
        )

    def test_close_rejects_unconfirmed_or_merged_response(self):
        for response in ('{"state": "open", "merged_at": null}',
                         '{"state": "closed", "merged_at": "2026-01-01"}',
                         '{"state": "closed"}', 'not json'):
            with self.subTest(response=response):
                self.api.return_value = response
                with self.assertRaises(depdeck.commands.GhError):
                    self.repo.close(pull())

    def test_pull_state_requires_a_recognized_github_state(self):
        self.api.return_value = '{"state": "closed"}'
        self.assertEqual(self.repo.pull_state(pull(2)), "closed")
        self.api.assert_called_once_with("repos/owner/repo/pulls/2")
        for response in ('{}', 'not json'):
            with self.subTest(response=response):
                self.api.return_value = response
                with self.assertRaises(depdeck.commands.GhError):
                    self.repo.pull_state(pull())

    @patch("depdeck.commands.api_json", return_value=review_page(decision="APPROVED"))
    def test_unsuccessful_merge_is_not_reported_as_success(self, api):
        self.api.return_value = '{"merged": false, "message": "Blocked"}'
        with self.assertRaisesRegex(depdeck.commands.GhError, "Blocked"):
            self.repo.merge(pull(), "merge")

    @patch("depdeck.commands.api_json", return_value=review_page())
    def test_merge_approves_selected_head_before_merging(self, api):
        self.api.side_effect = ['{"state": "APPROVED"}', '{"merged": true}']
        self.repo.merge(pull(), "squash")
        approve, merge = self.api.call_args_list
        self.assertIn("/pulls/1/reviews", approve.args[0])
        self.assertIn("event=APPROVE", approve.args)
        self.assertIn("commit_id=before", approve.args)
        self.assertIn("/pulls/1/merge", merge.args[0])
        self.assertIn("sha=before", merge.args)

    @patch("depdeck.commands.api_json")
    def test_existing_approvals_do_not_create_another_review(self, api):
        for data in (review_page(decision="APPROVED"), review_page(viewer="APPROVED"),
                     review_page(reviews=["APPROVED"]),
                     review_page(reviews=["CHANGES_REQUESTED"]) + review_page(reviews=["APPROVED"])):
            with self.subTest(data=data):
                api.return_value = data
                self.api.reset_mock()
                self.api.return_value = '{"merged": true}'
                self.repo.merge(pull(), "merge")
                self.assertEqual(self.api.call_count, 1)
                self.assertIn("/pulls/1/merge", self.api.call_args.args[0])

    @patch("depdeck.commands.api_json", return_value=review_page())
    def test_approval_failure_prevents_merge(self, api):
        self.api.side_effect = depdeck.commands.GhError("Cannot approve")
        with self.assertRaisesRegex(depdeck.commands.GhError, "Cannot approve"):
            self.repo.merge(pull(), "merge")
        self.assertEqual(self.api.call_count, 1)
        self.assertIn("/reviews", self.api.call_args.args[0])

    @patch("depdeck.commands.api_json", return_value=review_page())
    def test_unconfirmed_approval_prevents_merge(self, api):
        self.api.return_value = '{"state": "PENDING"}'
        with self.assertRaisesRegex(depdeck.commands.GhError, "did not confirm the approval"):
            self.repo.merge(pull(), "merge")
        self.assertEqual(self.api.call_count, 1)

    @patch("depdeck.commands.api_json", side_effect=depdeck.commands.GhError("Review lookup failed"))
    def test_review_lookup_failure_prevents_approval_and_merge(self, api):
        with self.assertRaisesRegex(depdeck.commands.GhError, "Review lookup failed"):
            self.repo.merge(pull(), "merge")
        self.api.assert_not_called()

    @patch("depdeck.commands.api_json", return_value=review_page())
    def test_merge_failure_reports_successful_approval(self, api):
        self.api.side_effect = ['{"state": "APPROVED"}', depdeck.commands.GhError("Checks pending")]
        with self.assertRaisesRegex(depdeck.commands.GhError, "PR was approved, but merge failed: Checks pending"):
            self.repo.merge(pull(), "merge")

    @patch("depdeck.commands.api_json")
    def test_changed_head_or_unknown_review_state_prevents_merge(self, api):
        stale = review_page(sha="changed")
        unknown = review_page()
        unknown[0]["data"]["repository"]["pullRequest"]["latestOpinionatedReviews"] = None
        for data in (stale, unknown, review_page(reviews=["APPROVED"]) + stale):
            with self.subTest(data=data):
                api.return_value = data
                self.api.reset_mock()
                with self.assertRaises(depdeck.commands.GhError):
                    self.repo.merge(pull(), "merge")
                self.api.assert_not_called()

    def test_delete_requires_unchanged_branch_in_same_repository(self):
        self.api.return_value = json.dumps({"object": {"sha": "before"}})
        self.repo.delete_branch(pull())
        self.assertEqual(self.api.call_count, 2)
        self.assertEqual(self.api.call_args.args[-2:], ("--method", "DELETE"))
        self.api.reset_mock()
        self.api.return_value = json.dumps({"object": {"sha": "new"}})
        with self.assertRaisesRegex(depdeck.commands.GhError, "changed"):
            self.repo.delete_branch(pull())
        self.assertEqual(self.api.call_count, 1)
        foreign = pull()
        foreign["headRepository"] = {"nameWithOwner": "someone/fork"}
        self.api.reset_mock()
        with self.assertRaisesRegex(depdeck.commands.GhError, "not this repository"):
            self.repo.delete_branch(foreign)
        self.api.assert_not_called()

    def test_delete_encodes_branch_name(self):
        self.api.return_value = '{"object": {"sha": "before"}}'
        pr = pull()
        pr["headRefName"] = "dependabot/a#b"
        self.repo.delete_branch(pr)
        self.assertIn("dependabot/a%23b", self.api.call_args.args[0])


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.repo = Mock()
        self.repo.host = "github.com"
        self.repo.name = "owner/repo"
        self.repo.refresh.return_value = ([pull()], [], ["merge", "squash"], [])
        self.app = depdeck.dashboard.Dashboard(Mock(), self.repo, ImmediateExecutor())
        self.app.refresh()
        self.app.process_result()

    @patch("time.monotonic", return_value=100)
    def test_idle_refreshes_back_off_to_cap_and_activity_restores_interval(self, clock):
        app = depdeck.dashboard.Dashboard(Mock(), self.repo, ImmediateExecutor())
        app.refresh()
        app.process_result()
        self.assertEqual(app.poll_interval, 30)
        for expected in (60, 120, 240, 480, 600, 600):
            app.refresh()
            app.process_result()
            self.assertEqual(app.poll_interval, expected)
        app.record_activity()
        self.assertEqual(app.poll_interval, 30)
        app.refresh()
        app.process_result()
        self.assertEqual(app.poll_interval, 30)
        app.refresh()
        app.process_result()
        self.assertEqual(app.poll_interval, 60)

    @patch("time.monotonic", return_value=100)
    def test_failed_refresh_still_schedules_a_backed_off_retry(self, clock):
        self.repo.refresh.side_effect = depdeck.commands.GhError("Network unavailable")
        self.app.refresh()
        self.app.process_result()
        self.assertIn("Network unavailable", self.app.message)
        self.assertEqual(self.app.poll_interval, 60)
        self.assertEqual(self.app.refresh_label(), "Refresh 1:00")

    @patch("time.monotonic", return_value=110.1)
    def test_countdown_shows_in_dashboard_and_checkout_prompt(self, clock):
        self.app.last_refresh = 100
        self.app.screen.getmaxyx.return_value = (24, 20)
        self.app.draw()
        self.assertIn(" 0:20", [call.args[2] for call in
                                self.app.screen.addnstr.call_args_list])
        self.app.screen.reset_mock()
        self.app.screen.getmaxyx.return_value = (24, 20)
        self.app.prompt = ("stash", pull(), ("root", "changes"))
        self.app.draw()
        self.assertIn(" Refresh 0:20", [call.args[2] for call in
                                       self.app.screen.addnstr.call_args_list])
        clock.return_value = 131
        self.assertEqual(self.app.refresh_label(), "Refresh due")
        self.app.busy = self.app.refreshing = True
        self.assertEqual(self.app.refresh_label(), "Refreshing...")

    @patch("time.time", return_value=160)
    @patch("time.monotonic", return_value=110)
    def test_header_puts_countdown_after_freshness_even_with_long_repository(self, clock, wall):
        self.app.last_refresh = 100
        self.app.snapshot_times[0] = 100
        self.repo.name = "owner/" + "long-name" * 20
        self.app.screen.getmaxyx.return_value = (24, 80)
        self.app.draw()
        header = [call.args[2] for call in self.app.screen.addnstr.call_args_list
                  if call.args[0] == 0]
        self.assertEqual(header[0], " DEPDECK ")
        self.assertIn("  [updated 1m ago]", header)
        self.assertEqual(header[header.index("  [updated 1m ago]") + 1], "  Refresh 0:20")

    def test_header_shows_only_one_status_while_refreshing(self):
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.busy = self.app.refreshing = True
        self.app.draw()
        header = "".join(call.args[2] for call in self.app.screen.addnstr.call_args_list
                         if call.args[0] == 0)
        self.assertIn("Refreshing...", header)
        self.assertNotIn("working...", header)

        self.app.screen.reset_mock()
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.refreshing = False
        self.app.draw()
        header = "".join(call.args[2] for call in self.app.screen.addnstr.call_args_list
                         if call.args[0] == 0)
        self.assertIn("working...", header)

    @patch("curses.curs_set")
    @patch("depdeck.dashboard.color_styles")
    @patch("time.monotonic")
    def test_polling_backs_off_and_keyboard_activity_reschedules(self, clock, colors, cursor):
        now = [100]
        clock.side_effect = lambda: now[0]
        times = []
        self.repo.refresh.side_effect = lambda: (
            times.append(now[0]) or ([pull()], [], ["merge"], [])
        )
        app = depdeck.dashboard.Dashboard(Mock(), self.repo, ImmediateExecutor())
        app.screen.getmaxyx.return_value = (24, 120)
        app.update_details = Mock()
        app.update_diff = Mock()
        app.draw = Mock()
        events = iter([(130, -1), (130, -1), (135, curses.KEY_RESIZE),
                       (189, -1), (190, -1), (190, -1), (195, ord("j")),
                       (221, -1), (221, -1), (222, ord("q"))])

        def getch():
            now[0], key = next(events)
            return key

        app.screen.getch.side_effect = getch
        app.run()
        self.assertEqual(times, [100, 130, 190, 221])

    def test_ignore_toggle_dims_entire_row_and_keeps_selection_visible(self):
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.select_action(ord("i"))
        self.app.draw()
        calls = self.app.screen.addnstr.call_args_list
        marker = next(call for call in calls if "[IGNORED]" in call.args[2])
        title = next(call for call in calls if "#1  Bump a package" in call.args[2])
        ci = next(call for call in calls if call.args[2] == "NONE")
        for call in (marker, title, ci):
            self.assertTrue(call.args[4] & curses.A_DIM)
        self.assertTrue(title.args[4] & curses.A_REVERSE)
        self.app.select_action(ord("i"))
        self.assertFalse(self.app.ignored.keys)
        self.assertIn("Unignored", self.app.message)

    def test_ignore_write_failure_is_visible_and_does_not_change_state(self):
        self.app.ignored.toggle = Mock(side_effect=depdeck.commands.GhError("permission denied"))
        self.app.select_action(ord("i"))
        self.assertIn("Error: permission denied", self.app.message)
        self.assertFalse(self.app.ignored.keys)

    def test_up_to_date_pr_cannot_request_branch_update(self):
        self.app.opened[0]["behind_by"] = 0
        self.app.select_action(ord("u"))
        self.assertIsNone(self.app.prompt)
        self.assertIn("up to date", self.app.message.lower())
        self.repo.update.assert_not_called()

    def test_unknown_branch_freshness_does_not_trigger_update(self):
        self.app.opened[0]["behind_by"] = None
        self.app.select_action(ord("u"))
        self.assertIsNone(self.app.prompt)
        self.assertIn("unknown", self.app.message)
        self.repo.update.assert_not_called()

    def test_comparison_error_is_shown_after_refresh(self):
        pr = pull()
        pr["behind_by"] = None
        self.repo.refresh.return_value = ([pr], [], ["merge"], ["Comparison failed: no access"])
        self.app.refresh()
        self.app.process_result()
        self.assertIn("Comparison failed: no access", self.app.message)

    def test_update_stays_pending_until_head_changes(self):
        self.app.select_action(ord("u"))
        self.app.handle_prompt(ord("y"))
        self.app.process_result()
        self.app.process_result()
        self.assertIn(1, self.app.pending)
        self.assertIn("waiting", self.app.message)
        self.repo.refresh.return_value = ([pull(sha="after")], [], ["merge"], [])
        self.app.refresh()
        self.app.process_result()
        self.assertNotIn(1, self.app.pending)
        self.assertIn("Head changed", self.app.message)

    def test_merge_requires_method_and_confirmation(self):
        self.app.select_action(ord("m"))
        self.app.handle_prompt(ord("2"))
        self.assertIn("Approve if needed and merge", self.app.message)
        self.repo.merge.assert_not_called()
        self.app.handle_prompt(ord("n"))
        self.repo.merge.assert_not_called()
        self.app.select_action(ord("m"))
        self.app.handle_prompt(ord("2"))
        self.app.handle_prompt(ord("y"))
        self.repo.merge.assert_called_once_with(self.app.opened[0], "squash")
        self.app.process_result()
        self.app.process_result()
        self.assertIn("Merged #1", self.app.message)
        self.assertEqual(self.app.last_merged["number"], 1)

    def test_delete_targets_last_session_merge_and_requires_confirmation(self):
        self.app.select_action(ord("d"))
        self.assertIsNone(self.app.prompt)
        self.assertIn("No PR has been merged", self.app.message)
        merged = pull(2)
        self.app.last_merged = merged
        self.app.opened = []
        self.app.select_action(ord("d"))
        self.assertIn("#2", self.app.message)
        self.app.handle_prompt(ord("n"))
        self.repo.delete_branch.assert_not_called()
        self.app.select_action(ord("d"))
        self.app.handle_prompt(ord("y"))
        self.repo.delete_branch.assert_called_once_with(merged)
        self.app.process_result()
        self.assertIsNone(self.app.last_merged)

    def test_close_requires_confirmation_and_refreshes_selected_pr(self):
        self.app.opened.append(pull(2))
        self.app.selected = 1
        self.app.pending[2] = "before"
        self.app.last_merged = pull(3)
        selected = self.app.opened[1]
        self.app.select_action(ord("x"))
        self.assertIn("Close PR #2 without merging?", self.app.message)
        self.app.handle_prompt(ord("n"))
        self.repo.close.assert_not_called()
        self.app.select_action(ord("x"))
        self.app.handle_prompt(ord("y"))
        self.repo.close.assert_called_once_with(selected)
        self.repo.refresh.return_value = ([pull()], [], ["merge"], [])
        self.app.process_result()
        self.app.process_result()
        self.assertEqual([pr["number"] for pr in self.app.opened], [1])
        self.assertNotIn(2, self.app.pending)
        self.assertEqual(self.app.last_merged["number"], 3)
        self.assertIn("Closed #2 without merging", self.app.message)

    def test_close_failure_is_displayed_without_refresh(self):
        self.repo.close.side_effect = depdeck.commands.GhError("Permission denied")
        self.app.select_action(ord("x"))
        self.app.handle_prompt(ord("y"))
        self.app.process_result()
        self.assertIn("Permission denied", self.app.message)
        self.assertEqual(self.repo.refresh.call_count, 1)

    def test_clean_checkout_runs_and_shows_install_reminder(self):
        self.repo.worktree_changes.return_value = ("/work", "")
        self.app.select_action(ord("o"))
        self.app.process_result()
        self.repo.checkout.assert_called_once_with(self.app.opened[0], "/work", "")
        self.app.process_result()
        self.assertIn("Checked out #1", self.app.message)
        self.assertIn("npm install", self.app.message)
        self.assertIsNone(self.app.prompt)

    def test_dirty_checkout_previews_changes_and_requires_stash_confirmation(self):
        changes = " M tracked.txt\n" + "\n".join(f"+change {i}" for i in range(20))
        self.repo.worktree_changes.return_value = ("/work", changes)
        self.app.screen.getmaxyx.return_value = (8, 60)
        self.app.select_action(ord("o"))
        self.app.process_result()
        self.assertEqual(self.app.prompt[0], "stash")
        self.repo.checkout.assert_not_called()
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertIn(" M tracked.txt", rendered)
        self.assertTrue(any("Stash and check out #1" in line for line in rendered))
        self.app.handle_prompt(ord("G"))
        self.app.screen.reset_mock()
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertIn("+change 19", rendered)
        self.app.handle_prompt(ord("n"))
        self.repo.checkout.assert_not_called()
        self.assertIn("cancelled", self.app.message)
        self.app.select_action(ord("o"))
        self.app.process_result()
        self.app.handle_prompt(ord("y"))
        self.repo.checkout.assert_called_once_with(self.app.opened[0], "/work", changes)
        self.app.process_result()
        self.assertIn("Changes stashed", self.app.message)
        self.assertIn("npm install", self.app.message)

    def test_close_keeps_new_selection_if_user_navigated_while_closing(self):
        self.app.opened = [pull(1), pull(2), pull(3)]
        self.app.select_action(ord("x"))
        self.app.handle_prompt(ord("y"))
        self.app.select(1)
        self.app.details_scroll = 5
        self.app.process_result()
        self.assertEqual(self.app.selected_pr()["number"], 2)
        self.assertEqual(self.app.details_scroll, 5)

    def test_refresh_preserves_selected_pr_when_results_are_reordered(self):
        self.app.opened = [pull(1), pull(2)]
        self.repo.refresh.return_value = ([pull(2), pull(1)], [], ["merge"], [])
        self.app.refresh()
        self.app.select(1)
        self.app.details_scroll = 5
        self.app.process_result()
        self.assertEqual(self.app.selected_pr()["number"], 2)
        self.assertEqual(self.app.details_scroll, 5)

    def test_closed_pr_disappears_even_if_next_refresh_is_stale(self):
        self.app.opened.append(pull(2))
        self.app.repo.refresh.return_value = ([pull(), pull(2)], [], ["merge"], [])
        self.repo.pull_state.return_value = "closed"
        self.app.select_action(ord("x"))
        self.app.handle_prompt(ord("y"))
        self.app.process_result()
        self.assertEqual([pr["number"] for pr in self.app.opened], [2])
        self.app.process_result()
        self.assertEqual([pr["number"] for pr in self.app.opened], [2])
        self.repo.pull_state.assert_called_once()

        self.repo.pull_state.return_value = "open"
        self.app.refresh()
        self.app.process_result()
        self.assertEqual([pr["number"] for pr in self.app.opened], [1, 2])
        self.assertNotIn(1, self.app.closed_prs)

    def test_refresh_failure_does_not_restore_confirmed_closed_pr(self):
        self.repo.refresh.side_effect = depdeck.commands.GhError("Refresh failed")
        self.app.select_action(ord("x"))
        self.app.handle_prompt(ord("y"))
        self.app.process_result()
        self.app.process_result()
        self.assertEqual(self.app.opened, [])
        self.assertIn("Refresh failed", self.app.message)

    def test_stale_pr_state_lookup_failure_is_reported(self):
        self.repo.pull_state.side_effect = depdeck.commands.GhError("State lookup failed")
        self.app.select_action(ord("x"))
        self.app.handle_prompt(ord("y"))
        self.app.process_result()
        self.app.process_result()
        self.assertEqual(self.app.opened, [])
        self.assertIn("State lookup failed", self.app.message)

    def test_github_errors_are_displayed(self):
        self.repo.update.side_effect = depdeck.commands.GhError("Conflict")
        self.app.select_action(ord("u"))
        self.app.handle_prompt(ord("y"))
        self.app.process_result()
        self.assertIn("Conflict", self.app.message)
        self.assertFalse(self.app.busy)

    def test_draw_highlights_status_and_pending_update(self):
        screen = self.app.screen
        screen.getmaxyx.return_value = (24, 160)
        pr = self.app.opened[0]
        pr["commits"] = {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}
        pr["reviewDecision"] = "REVIEW_REQUIRED"
        pr["mergeStateStatus"] = "CLEAN"
        self.app.pending[1] = "before"
        self.app.styles = {"accent": 1, "muted": 2, "good": 3, "warn": 4, "bad": 5}
        self.app.draw()
        rendered = [(call.args[2], call.args[4]) for call in screen.addnstr.call_args_list]
        self.assertIn(("[UPDATE PENDING] ", 4), rendered)
        self.assertIn(("FAILURE", 5), rendered)
        self.assertIn(("REVIEW_REQUIRED", 4), rendered)
        self.assertIn(("CLEAN", 3), rendered)
        self.assertTrue(any("branch: dependabot/pip/example" in text for text, _ in rendered))

    def test_branch_statuses_visible_alongside_review_and_merge(self):
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.opened = [pull(1), pull(2), pull(3)]
        self.app.opened[0].update(behind_by=0, reviewDecision="APPROVED", mergeStateStatus="CLEAN")
        self.app.opened[1]["behind_by"] = 2
        self.app.opened[2]["behind_by"] = None
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        for expected in ("UP TO DATE", "BEHIND 2", "UNKNOWN", "APPROVED", "CLEAN"):
            self.assertIn(expected, rendered)
        self.assertTrue(any("branch: dependabot/pip/example" in text for text in rendered))

    def test_small_terminal_draws_within_bounds(self):
        self.app.screen.getmaxyx.return_value = (9, 20)
        self.app.draw()
        for call in self.app.screen.addnstr.call_args_list:
            row, column = call.args[:2]
            self.assertLess(row, 9)
            self.assertLess(column, 19)

    def test_active_panel_is_labeled_and_highlighted(self):
        screen = self.app.screen
        screen.getmaxyx.return_value = (24, 120)
        self.app.draw()
        headers = [(call.args[2], call.args[4]) for call in screen.addnstr.call_args_list
                   if call.args[0] == 2]
        self.assertIn((" PR LIST [ACTIVE] ", self.app.styles["accent"] | curses.A_REVERSE),
                      headers)
        self.assertIn((" DETAILS ", self.app.styles["muted"]), headers)
        screen.reset_mock()
        self.app.details_focus = True
        self.app.draw()
        headers = [(call.args[2], call.args[4]) for call in screen.addnstr.call_args_list
                   if call.args[0] == 2]
        self.assertIn((" DETAILS [ACTIVE] ", self.app.styles["accent"] | curses.A_REVERSE),
                      headers)
        self.assertIn((" PR LIST ", self.app.styles["muted"]), headers)
        screen.reset_mock()
        screen.getmaxyx.return_value = (24, 60)
        self.app.show_details = True
        self.app.draw()
        headers = [call.args[2] for call in screen.addnstr.call_args_list if call.args[0] == 2]
        self.assertIn(" DETAILS [ACTIVE] ", headers)
        self.assertNotIn(" PR LIST ", headers)

    @patch.dict("os.environ", {"NO_COLOR": "1"})
    @patch("curses.has_colors")
    def test_no_color_skips_terminal_color_setup(self, has_colors):
        styles = depdeck.terminal.color_styles()
        has_colors.assert_not_called()
        self.assertEqual(styles["good"], curses.A_BOLD)

    def test_details_show_failures_and_description(self):
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.details_key = self.app.current_details_key()
        self.app.details_data = {
            "body": "Release notes\nImportant change",
            "failures": [("test / linux", "FAILURE", "https://example.test/check")],
        }
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertTrue(any("FAILURE: test / linux" in text for text in rendered))
        self.assertTrue(any("https://example.test/check" in text for text in rendered))
        self.assertTrue(any("Release notes" in text for text in rendered))
        self.assertTrue(any("Important change" in text for text in rendered))

    def test_details_link_remains_visible_on_error(self):
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.details_key = self.app.current_details_key()
        self.app.details_error = "No access"
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertIn(" https://github.com/owner/repo/pull/1", rendered)
        self.assertTrue(any("Error loading details: No access" in text for text in rendered))

    def test_details_scroll_in_narrow_view(self):
        self.app.screen.getmaxyx.return_value = (14, 70)
        self.app.show_details = True
        self.app.details_key = self.app.current_details_key()
        self.app.details_data = {
            "body": "\n".join(f"description line {i}" for i in range(20)),
            "failures": [],
        }
        self.app.details_scroll = 100
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertTrue(any("description line 19" in text for text in rendered))
        self.assertFalse(any("#1  Bump a package" in text for text in rendered))

    def test_description_wrap_preserves_wide_characters(self):
        text = "\u6f22" * 17
        lines = depdeck.terminal.wrap_cells(text, 10)
        self.assertEqual("".join(lines), text)
        self.assertTrue(all(sum(depdeck.terminal.cell_width(char) for char in line) <= 10
                            for line in lines))

    def test_jump_to_changes_and_keep_scroll_during_refresh(self):
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.details_key = self.app.current_details_key()
        self.app.details_data = {"body": "\n".join(f"note {i}" for i in range(40)),
                                 "failures": []}
        self.app.diff_key = self.app.current_diff_key()
        self.app.diff_data = "diff --git a/x b/x\n-old\n+new"
        self.app.jump_to_changes = True
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertTrue(any("CHANGES" in text for text in rendered))
        self.assertTrue(any("+new" in text for text in rendered))
        previous_scroll = self.app.details_scroll
        self.assertGreater(previous_scroll, 0)
        self.app.details_generation += 1
        self.app.draw()
        self.assertEqual(self.app.details_scroll, previous_scroll)

    def test_diff_errors_are_visible_without_hiding_description(self):
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.details_key = self.app.current_details_key()
        self.app.details_data = {"body": "Release notes", "failures": []}
        self.app.diff_key = self.app.current_diff_key()
        self.app.diff_error = "Diff too large"
        self.app.draw()
        rendered = [call.args[2] for call in self.app.screen.addnstr.call_args_list]
        self.assertTrue(any("Release notes" in text for text in rendered))
        self.assertTrue(any("Diff too large" in text for text in rendered))

    def test_selection_change_discards_stale_diff(self):
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.opened.append(pull(2, sha="other"))
        first = concurrent.futures.Future()
        second = concurrent.futures.Future()
        self.app.executor = Mock()
        self.app.executor.submit.side_effect = [first, second]
        self.app.update_diff()
        self.app.select(1)
        first.set_result("old PR changes")
        self.app.update_diff()
        self.assertIsNone(self.app.diff_data)
        second.set_result("selected PR changes")
        self.app.update_diff()
        self.assertEqual(self.app.diff_data, "selected PR changes")

    @patch("curses.curs_set")
    @patch("depdeck.dashboard.color_styles")
    def test_navigation_remains_responsive_while_refresh_is_pending(self, colors, cursor):
        self.app.opened.append(pull(2))
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.refresh = Mock()
        self.app.update_details = Mock()
        self.app.update_diff = Mock()
        self.app.draw = Mock()
        self.app.busy = True
        self.app.future = concurrent.futures.Future()
        keys = iter([curses.KEY_DOWN, ord("i"), ord("\t"), curses.KEY_DOWN,
                     ord("x"), ord("q")])

        def getch():
            key = next(keys)
            if key == ord("q"):
                self.app.busy = False
            return key

        self.app.screen.getch.side_effect = getch
        self.app.run()
        self.assertEqual(self.app.selected, 1)
        self.assertIn(self.app.ignored_key(self.app.opened[1]), self.app.ignored.keys)
        self.assertTrue(self.app.details_focus)
        self.assertEqual(self.app.details_scroll, 1)
        self.assertIsNone(self.app.prompt)
        self.assertIn("Wait for the current GitHub request", self.app.message)
        self.repo.close.assert_not_called()

    @patch("curses.curs_set")
    @patch("depdeck.dashboard.color_styles")
    def test_details_focus_uses_arrow_keys_for_scrolling(self, colors, cursor):
        self.app.opened.append(pull(2))
        self.app.selected = 1
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.refresh = Mock()
        self.app.process_result = Mock()
        self.app.update_details = Mock()
        self.app.update_diff = Mock()
        self.app.draw = Mock()
        keys = iter([ord(" "), ord("\t"), curses.KEY_DOWN, curses.KEY_DOWN,
                     ord("\t"), curses.KEY_UP, ord("q")])
        states = []

        def getch():
            states.append((self.app.selected, self.app.details_scroll, self.app.details_focus))
            return next(keys)

        self.app.screen.getch.side_effect = getch
        self.app.run()
        self.assertEqual(states[1], (1, 0, False))
        self.assertEqual(states[4], (1, 2, True))
        self.assertEqual(states[6], (0, 0, False))

    @patch("curses.curs_set")
    @patch("depdeck.dashboard.color_styles")
    def test_resize_keeps_focused_panel_visible(self, colors, cursor):
        self.app.screen.getmaxyx.side_effect = [(24, 120), (24, 60)]
        self.app.refresh = Mock()
        self.app.process_result = Mock()
        self.app.update_details = Mock()
        self.app.update_diff = Mock()
        self.app.draw = Mock()
        self.app.screen.getch.side_effect = [ord("\t"), curses.KEY_RESIZE, ord("q")]
        self.app.run()
        self.assertTrue(self.app.details_focus)
        self.assertTrue(self.app.show_details)

    @patch("curses.curs_set")
    @patch("depdeck.dashboard.color_styles")
    def test_tab_switches_visible_panel_on_narrow_terminal(self, colors, cursor):
        self.app.screen.getmaxyx.return_value = (24, 60)
        self.app.refresh = Mock()
        self.app.process_result = Mock()
        self.app.update_details = Mock()
        self.app.update_diff = Mock()
        self.app.draw = Mock()
        states = []
        keys = iter([ord("\t"), ord("\t"), ord("q")])

        def getch():
            states.append((self.app.details_focus, self.app.show_details))
            return next(keys)

        self.app.screen.getch.side_effect = getch
        self.app.run()
        self.assertEqual(states, [(False, False), (True, True), (False, False)])

    def test_selection_change_discards_stale_details(self):
        self.app.screen.getmaxyx.return_value = (24, 120)
        self.app.opened.append(pull(2, sha="other"))
        first = concurrent.futures.Future()
        second = concurrent.futures.Future()
        self.app.executor = Mock()
        self.app.executor.submit.side_effect = [first, second]
        self.app.update_details()
        self.app.select(1)
        first.set_result({"body": "wrong PR", "failures": []})
        self.app.update_details()
        self.assertIsNone(self.app.details_data)
        second.set_result({"body": "selected PR", "failures": []})
        self.app.update_details()
        self.assertEqual(self.app.details_data["body"], "selected PR")

    @patch("curses.getmouse")
    @patch("curses.mousemask")
    @patch("curses.curs_set")
    @patch("depdeck.dashboard.color_styles")
    def test_mouse_events_do_not_change_selection(self, colors, cursor, mousemask, getmouse):
        self.app.opened.append(pull(2))
        self.app.screen.getch.side_effect = [curses.KEY_MOUSE, ord("q")]
        self.app.refresh = Mock()
        self.app.process_result = Mock()
        self.app.update_details = Mock()
        self.app.update_diff = Mock()
        self.app.draw = Mock()
        self.app.run()
        self.assertEqual(self.app.selected, 0)
        mousemask.assert_not_called()
        getmouse.assert_not_called()


if __name__ == "__main__":
    unittest.main()

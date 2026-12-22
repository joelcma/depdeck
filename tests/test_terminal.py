import fcntl
import os
import pty
import select
import struct
import subprocess
import sys
import termios
import tempfile
import time
import unittest


FAKE_GITHUB = r"""
import json
import os
import depdeck.cli

sha = "before"
merged = False
deleted = False
approved = False
closed = False
stale_close_refresh = False
local_changes = "WORKTREE STATUS\n M tracked.txt\n" + "\n".join(
    "+local change %d" % number for number in range(30)
)

def worktree_changes(self, pr=None):
    return "/fake/worktree", local_changes

def checkout(self, pr, root, changes):
    if pr["number"] != 7 or root != "/fake/worktree" or changes != local_changes:
        raise depdeck.commands.GhError("Unexpected checkout")

depdeck.github.Repository.worktree_changes = worktree_changes
depdeck.github.Repository.checkout = checkout

def run_gh(*args):
    global sha, merged, deleted, approved, closed, stale_close_refresh
    if args[:2] == ("auth", "token"):
        return "test-token"
    if os.environ.get("DEPDECK_TEST_OFFLINE"):
        raise depdeck.commands.GhError("Network unavailable")
    if args[:2] == ("repo", "view"):
        return json.dumps({"nameWithOwner": "owner/repo", "url": "https://github.com/owner/repo"})
    if "graphql" in args:
        if any("compare(headRef:" in arg for arg in args):
            repo = {
                "pr7": {"headRefOid": sha, "baseRef": {"compare": {"behindBy": 1 if sha == "before" else 0}}},
                "pr8": {"headRefOid": sha, "baseRef": {"compare": {"behindBy": 0}}},
            }
            return json.dumps({"data": {"repository": repo}})
        if any("viewerLatestReview" in arg for arg in args):
            review = {"state": "OPEN", "headRefOid": sha, "reviewDecision": None,
                      "viewerLatestReview": None,
                      "latestOpinionatedReviews": {
                          "nodes": [{"state": "APPROVED"}] if approved else [],
                          "pageInfo": {"hasNextPage": False, "endCursor": None},
                      }}
            return json.dumps([{"data": {"repository": {"pullRequest": review}}}])
        if "number=7" in args or "number=8" in args:
            description = ("Release notes for example" if "number=7" in args
                           else "Details about a different dependency")
            body = ("<p>" + description + "</p>"
                    "<details><summary>Changelog</summary><ul>"
                    "<li>Readable change &amp; more</li></ul></details>"
                    + "".join("<p>Extra release note %d</p>" % n for n in range(30)))
            details = {"bodyHTML": body, "headRefOid": sha,
                "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": [
                    {"__typename": "CheckRun", "name": "tests / linux", "conclusion": "FAILURE",
                     "status": "COMPLETED", "detailsUrl": None}
                ]}}}}]}}
            return json.dumps([{"data": {"repository": {"pullRequest": details}}}])
        pr = {"number": 7, "url": "https://github.com/owner/repo/pull/7",
              "title": "Bump example", "headRefName": "dependabot/example",
              "headRefOid": sha, "baseRefOid": "base",
              "headRepository": {"nameWithOwner": "owner/repo"},
              "author": {"login": "dependabot", "__typename": "Bot"}, "commits": {"nodes": []},
              "reviewDecision": None, "mergeStateStatus": "CLEAN",
              "mergedAt": "2026-01-01T00:00:00Z"}
        pr2 = dict(pr, number=8, url="https://github.com/owner/repo/pull/8",
                   title="Second dependency", headRefName="dependabot/second")
        nodes = ([pr] if merged else []) if "state=MERGED" in args else (
            ([] if merged else [pr]) + ([pr2] if not closed or stale_close_refresh else []))
        if "state=OPEN" in args:
            stale_close_refresh = False
        page = {"data": {"repository": {"mergeCommitAllowed": True, "squashMergeAllowed": True,
            "rebaseMergeAllowed": False, "pullRequests": {"nodes": nodes}}}}
        return json.dumps([page] if "--slurp" in args else page)
    if any(arg.endswith(("/pulls/7", "/pulls/8")) for arg in args):
        if "--method" in args and "PATCH" in args and "state=closed" in args:
            closed = True
            stale_close_refresh = True
            return '{"state": "closed", "merged_at": null}'
        if "Accept: application/vnd.github.v3.diff" in args:
            return "diff --git a/example.txt b/example.txt\n--- a/example.txt\n+++ b/example.txt\n-old dependency\n+new dependency\n"
        return json.dumps({"head": {"sha": sha}, "base": {"sha": "base"},
                           "state": "closed" if closed else "open"})
    if any("update-branch" in arg for arg in args):
        sha = "after"
        return "{}"
    if any("/pulls/7/reviews" in arg for arg in args):
        if "event=APPROVE" not in args or "commit_id=" + sha not in args:
            raise depdeck.commands.GhError("Incorrect approval request")
        approved = True
        return '{"state": "APPROVED"}'
    if any("/pulls/7/merge" in arg for arg in args):
        if not approved:
            raise depdeck.commands.GhError("PR was not approved")
        merged = True
        return '{"merged": true}'
    if "--method" in args and "DELETE" in args:
        deleted = True
        return ""
    if any("/git/ref/heads/" in arg for arg in args):
        return json.dumps({"object": {"sha": sha}})
    raise depdeck.commands.GhError("Unexpected gh request: " + repr(args))

depdeck.commands.run_gh = run_gh
raise SystemExit(depdeck.cli.main())
"""

MULTI_FAKE = r"""
import json
import os
import depdeck.cli

closed = set()

def run_gh(*args, cwd=None):
    if args[:2] == ("auth", "token"):
        return "test-token"
    repo = os.path.basename(cwd)
    if args[:2] == ("repo", "view"):
        return json.dumps({"nameWithOwner": "owner/" + repo, "url": "https://github.com/owner/" + repo})
    if "graphql" in args:
        if any("compare(headRef:" in arg for arg in args):
            return json.dumps({"data": {"repository": {"pr7": {
                "headRefOid": "sha", "baseRef": {"compare": {"behindBy": 0}}}}}})
        if any("viewerLatestReview" in arg for arg in args):
            return json.dumps([{"data": {"repository": {"pullRequest": {
                "state": "OPEN", "headRefOid": "sha", "reviewDecision": "APPROVED",
                "viewerLatestReview": None, "latestOpinionatedReviews": {
                    "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None},
                }}}}}])
        if any("bodyHTML" in arg for arg in args):
            return json.dumps([{"data": {"repository": {"pullRequest": {
                "bodyHTML": "<p>Details for " + repo + "</p>", "headRefOid": "sha",
                "commits": {"nodes": []}}}}}])
        pr = {"number": 7, "url": "https://github.com/owner/" + repo + "/pull/7",
              "title": "Bump " + repo, "headRefName": "dependabot/pkg",
              "headRefOid": "sha", "baseRefOid": "base",
              "headRepository": {"nameWithOwner": "owner/" + repo},
              "author": {"login": "renovate" if repo == "second" and
                         os.environ.get("DEPDECK_TEST_RENOVATE") else "dependabot",
                         "__typename": "Bot"}, "commits": {"nodes": []},
              "reviewDecision": None, "mergeStateStatus": "CLEAN"}
        nodes = [] if "state=MERGED" in args or repo in closed else [pr]
        page = {"data": {"repository": {"mergeCommitAllowed": True, "squashMergeAllowed": True,
            "rebaseMergeAllowed": False, "pullRequests": {"nodes": nodes}}}}
        return json.dumps([page] if "--slurp" in args else page)
    if any(arg.endswith("/pulls/7/merge") for arg in args):
        if repo != "second" or "merge_method=squash" not in args:
            raise depdeck.commands.GhError("Wrong merge target or method")
        closed.add(repo)
        return '{"merged": true}'
    if any(arg.endswith("/pulls/7") for arg in args):
        if "PATCH" in args:
            if repo != "second":
                raise depdeck.commands.GhError("Closed the wrong repository")
            closed.add(repo)
            return '{"state": "closed", "merged_at": null}'
        if "Accept: application/vnd.github.v3.diff" in args:
            return "diff --git a/example b/example\n+change"
        return '{"state": "open", "head": {"sha": "sha"}, "base": {"sha": "base"}}'
    raise depdeck.commands.GhError("Unexpected gh request: " + repr(args))

depdeck.commands.run_gh = run_gh
raise SystemExit(depdeck.cli.main())
"""


class TerminalTests(unittest.TestCase):
    def test_cached_startup_works_when_github_is_unavailable(self):
        with tempfile.TemporaryDirectory() as root:
            repo = os.path.join(root, "repo")
            os.mkdir(repo)
            subprocess.run(["git", "init", "-q", repo], check=True, capture_output=True)
            project = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            for offline in (False, True):
                master, slave = pty.openpty()
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 120, 0, 0))
                env = {key: value for key, value in os.environ.items()
                       if key not in ("GH_REPO", "NO_COLOR", "DEPDECK_TEST_OFFLINE")}
                env.update(TERM="xterm", XDG_CACHE_HOME=root, XDG_STATE_HOME=root,
                           PYTHONPATH=project)
                if offline:
                    env["DEPDECK_TEST_OFFLINE"] = "1"
                process = subprocess.Popen(
                    [sys.executable, "-c", FAKE_GITHUB], cwd=repo,
                    stdin=slave, stdout=slave, stderr=slave, env=env,
                )
                os.close(slave)
                output = bytearray()

                def wait_for(text):
                    deadline = time.monotonic() + 8
                    while text.encode() not in output and time.monotonic() < deadline:
                        ready, _, _ = select.select([master], [], [], 0.2)
                        if ready:
                            output.extend(os.read(master, 8192))
                    self.assertIn(text.encode(), output, output.decode(errors="replace"))
                    end = output.index(text.encode()) + len(text.encode())
                    captured = bytes(output[:end])
                    del output[:end]
                    return captured

                try:
                    initial = wait_for("Bump example")
                    if offline:
                        self.assertIn(b"STALE", initial)
                        wait_for("Network unavailable")
                        os.write(master, b"x")
                        wait_for("PR data is stale")
                    else:
                        wait_for("Readable change & more")
                    os.write(master, b"c")
                    wait_for("diff --git a/example.txt")
                    os.write(master, b"q")
                    deadline = time.monotonic() + 5
                    while process.poll() is None and time.monotonic() < deadline:
                        ready, _, _ = select.select([master], [], [], 0.2)
                        if ready:
                            output.extend(os.read(master, 8192))
                    self.assertEqual(process.poll(), 0, output.decode(errors="replace"))
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                    os.close(master)

    def test_multi_repository_layouts_and_action_routing(self):
        for view in ("grouped", "tabs", "configured"):
            with self.subTest(view=view), tempfile.TemporaryDirectory() as root:
                os.mkdir(os.path.join(root, "first"))
                os.mkdir(os.path.join(root, "second"))
                config = os.path.join(root, "config.yml")
                with open(config, "w", encoding="utf-8") as file:
                    file.write("repositories: [first, second]\nview: " +
                               ("tabs" if view == "configured" else view) + "\n")
                    if view == "configured":
                        file.write("usernames: ['renovate[bot]']\nmerge_method: squash\n")
                master, slave = pty.openpty()
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 160, 0, 0))
                process = subprocess.Popen(
                    [sys.executable, "-c", MULTI_FAKE, "--config", config],
                    stdin=slave, stdout=slave, stderr=slave,
                    env={**os.environ, "TERM": "xterm",
                         "XDG_STATE_HOME": root, "XDG_CACHE_HOME": root,
                         "DEPDECK_TEST_RENOVATE": "1" if view == "configured" else ""},
                )
                os.close(slave)
                output = bytearray()

                def wait_for(text):
                    deadline = time.monotonic() + 8
                    while text.encode() not in output and time.monotonic() < deadline:
                        ready, _, _ = select.select([master], [], [], 0.2)
                        if ready:
                            output.extend(os.read(master, 8192))
                    self.assertIn(text.encode(), output, output.decode(errors="replace"))
                    end = output.index(text.encode()) + len(text.encode())
                    del output[:end]

                try:
                    wait_for("owner/first")
                    wait_for("owner/second")
                    if view == "configured":
                        os.write(master, b"2")
                    elif view == "tabs":
                        wait_for("Bump first")
                        os.write(master, b"2")
                    else:
                        wait_for("Bump second")
                        os.write(master, b"j")
                    wait_for("Details for second")
                    if view == "configured":
                        os.write(master, b"m")
                        wait_for("Approve if needed and merge owner/second #7 using squash?")
                    else:
                        os.write(master, b"x")
                        wait_for("Close PR owner/second #7")
                    os.write(master, b"y")
                    wait_for("Merged owner/second #7" if view == "configured" else
                             "Closed owner/second #7")
                    os.write(master, b"q")
                    deadline = time.monotonic() + 5
                    while process.poll() is None and time.monotonic() < deadline:
                        ready, _, _ = select.select([master], [], [], 0.2)
                        if ready:
                            output.extend(os.read(master, 8192))
                    self.assertEqual(process.poll(), 0, output.decode(errors="replace"))
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                    os.close(master)

    def test_update_merge_and_delete_through_terminal(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state_dir = temp.name
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 120, 0, 0))
        process = subprocess.Popen(
            [sys.executable, "-c", FAKE_GITHUB],
            stdin=slave, stdout=slave, stderr=slave,
            env={**{key: value for key, value in os.environ.items() if key != "NO_COLOR"},
                 "TERM": "xterm", "XDG_STATE_HOME": state_dir, "XDG_CACHE_HOME": state_dir},
        )
        os.close(slave)
        output = bytearray()

        def wait_for(text):
            deadline = time.monotonic() + 8
            while text.encode() not in output and time.monotonic() < deadline:
                ready, _, _ = select.select([master], [], [], 0.2)
                if ready:
                    output.extend(os.read(master, 8192))
            self.assertIn(text.encode(), output, output.decode(errors="replace"))
            end = output.index(text.encode()) + len(text.encode())
            captured = bytes(output[:end])
            del output[:end]
            return captured

        try:
            initial = wait_for("Bump example")
            self.assertRegex(initial, rb"\x1b\[3[1-7]m")
            self.assertNotIn(b"\x1b[?1003h", initial)
            wait_for("https://github.com/owner/repo/pull/7")
            wait_for("FAILURE: tests / linux")
            wait_for("Release notes for example")
            formatted = wait_for("Readable change & more")
            self.assertIn(b"Changelog", formatted)
            self.assertNotIn(b"<summary>", formatted)
            os.write(master, b"i")
            wait_for("[IGNORED]")
            wait_for("Ignored #7.")
            os.write(master, b"i")
            wait_for("Unignored #7.")
            os.write(master, b"o")
            wait_for("LOCAL CHANGES")
            wait_for("Stash and check out #7?")
            os.write(master, b"G")
            wait_for("+local change 29")
            os.write(master, b"n")
            wait_for("Checkout cancelled.")
            os.write(master, b"o")
            wait_for("LOCAL CHANGES")
            wait_for("Stash and check out #7?")
            os.write(master, b"y")
            wait_for("Changes stashed. Run npm install.")
            os.write(master, b"c")
            wait_for("diff --git a/example.txt")
            wait_for("+new dependency")
            os.write(master, b"\t")
            os.write(master, b"j")
            wait_for("Details about a different dependency")
            os.write(master, b"k")
            wait_for("Release notes for example")
            os.write(master, b"u")
            wait_for("Update #7")
            os.write(master, b"y")
            wait_for("Head changed after update request: #7")
            os.write(master, b"u")
            wait_for("already up to date")
            os.write(master, b"m")
            wait_for("Choose merge method")
            os.write(master, b"1")
            wait_for("Approve if needed and merge #7 using merge")
            os.write(master, b"y")
            wait_for("Merged #7")
            os.write(master, b"d")
            wait_for("Delete branch dependabot/example from PR #7?")
            os.write(master, b"y")
            wait_for("Deleted branch dependabot/example")
            os.write(master, b"x")
            wait_for("Close PR #8 without merging?")
            os.write(master, b"n")
            wait_for("Cancelled.")
            os.write(master, b"x")
            wait_for("Close PR #8 without merging?")
            os.write(master, b"y")
            wait_for("Closed #8 without merging.")
            os.write(master, b"x")
            wait_for("No pull request selected.")
            os.write(master, b"q")
            deadline = time.monotonic() + 5
            while process.poll() is None and time.monotonic() < deadline:
                ready, _, _ = select.select([master], [], [], 0.2)
                if ready:
                    output.extend(os.read(master, 8192))
            self.assertEqual(process.poll(), 0, output.decode(errors="replace"))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            os.close(master)


if __name__ == "__main__":
    unittest.main()

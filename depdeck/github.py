"""Read and change pull requests in one or several GitHub repositories."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional, Tuple
from urllib.parse import quote, urlsplit

from . import commands
from .commands import GhError
from .description import format_description


# Pull requests compared against their base branch per GraphQL request.
COMPARE_BATCH_SIZE = 40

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


def raise_graphql_errors(response):
    if response.get("errors"):
        raise GhError("; ".join(error["message"] for error in response["errors"]))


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
        data = commands.api_json(*args, cwd=path) if path is not None else commands.api_json(*args)
        host = urlsplit(data["url"]).hostname
        if not host or "/" not in data["nameWithOwner"]:
            raise GhError("Could not determine the current GitHub repository")
        return cls(data["nameWithOwner"], host, path)

    def gh(self, *args):
        return commands.run_gh(*args, cwd=self.path) if self.path is not None else commands.run_gh(*args)

    def graphql(self, *args):
        return commands.api_json(*args, cwd=self.path) if self.path is not None else commands.api_json(*args)

    def api(self, endpoint, *args):
        return self.gh("api", "--hostname", self.host, endpoint, *args)

    def worktree_changes(self, pr=None):
        root = commands.run_git("rev-parse", "--show-toplevel", cwd=self.path).rstrip("\n")
        status = commands.run_git("-C", root, "status", "--porcelain=v1", "--untracked-files=all")
        if not status:
            return root, ""
        staged = commands.run_git("-C", root, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-color")
        unstaged = commands.run_git("-C", root, "diff", "--no-ext-diff", "--no-textconv", "--no-color")
        untracked = commands.run_git("-C", root, "ls-files", "--others", "--exclude-standard", "-z")
        previews = []
        for path in filter(None, untracked.split("\0")):
            previews.append(commands.run_git(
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
            before = commands.run_git("-C", root, "rev-parse", "--verify", "--quiet", "refs/stash", ok=(0, 1))
            try:
                commands.run_git("-C", root, "stash", "push", "--include-untracked",
                                 "-m", f"DepDeck before checkout PR #{pr['number']}")
                stashed = True
                after = commands.run_git("-C", root, "rev-parse", "--verify", "--quiet", "refs/stash", ok=(0, 1))
                if not after or after == before:
                    raise GhError("Git did not confirm a new stash")
                if commands.run_git("-C", root, "status", "--porcelain=v1", "--untracked-files=all"):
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

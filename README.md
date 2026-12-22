# DepDeck

A terminal dashboard for working through Dependabot (and other bot or author)
pull requests. See every open dependency PR with its CI, review, merge and
base-branch status, read the description, failing checks and diff, and update,
merge, close or check out a PR without leaving the terminal.

DepDeck uses the [GitHub CLI](https://cli.github.com/) for all GitHub access,
so it works with whichever account and host `gh` is signed in to.

## Features

- **One list for many repositories:** watch one repository, or several, grouped
  under headers or in tabs.
- **Details pane:** the PR URL, failing or action-needed checks with their
  links, the description as readable text, and the colored unified diff.
- **Actions:** update the branch from its base, approve and merge, close
  without merging, check out locally, and delete the branch of a PR you just
  merged. Updating, merging, closing and deleting ask for confirmation first;
  checking out asks only if you have local changes.
- **Fast startup:** cached data shows immediately and refreshes in the
  background.
- **Ignore list:** dim PRs you don't want to deal with yet; DepDeck remembers
  them across restarts.

## Requirements

- Python 3.9 or newer
- A macOS or Linux terminal (DepDeck uses `curses`)
- The [GitHub CLI](https://cli.github.com/), signed in with `gh auth login`

## Installation

Install it as a command with [pipx](https://pipx.pypa.io/):

```sh
pipx install git+https://github.com/joelcma/depdeck.git
```

Or install it from a clone:

```sh
git clone https://github.com/joelcma/depdeck.git
pipx install ./depdeck
```

## Usage

Run `depdeck` from inside a clone of a GitHub repository. It shows that
repository's open Dependabot PRs. `GH_REPO` can select another repository,
using the GitHub CLI's usual format.

```sh
cd ~/code/my-app
depdeck
```

Statuses are color-coded where the terminal supports color; set `NO_COLOR=1`
for a monochrome display.

### Keys

| Key                                     | Action                                                  |
| --------------------------------------- | ------------------------------------------------------- |
| Tab                                     | Focus the details pane, or return to PR selection       |
| Up/Down or j/k, in the PR list          | Select a PR                                             |
| Up/Down or j/k, while focused           | Scroll the details pane                                 |
| Left/Right, h/l, [ / ], or Page Up/Down | Scroll the details without switching focus              |
| g / G or Home/End                       | Jump to the top or bottom of the details                |
| c                                       | Jump to the PR's changes                                |
| v                                       | Toggle PR list and details on narrow terminals          |
| 1–9, `,` / `.`                          | Switch repository (tabs view)                           |
| r                                       | Refresh now, including the selected PR's changes        |
| i                                       | Toggle ignore for the selected PR                       |
| o                                       | Check out the selected PR's branch                      |
| u                                       | Update the selected PR's branch from its base           |
| m                                       | Approve if needed, then merge the selected PR           |
| x                                       | Close the selected PR without merging                   |
| d                                       | Delete the branch of the last PR merged in this session |
| q                                       | Quit                                                    |

The details pane appears beside the list in terminals at least 81 columns
wide; on narrower terminals, use `v` to switch between them. You can navigate
and scroll while GitHub requests run, but actions (except the local ignore
toggle) wait for the current request to finish.

## Configuration

To watch several repositories, or to change which authors are shown, create a
`.depdeck.yml` in the folder you run DepDeck from, or pass a file with
`--config path/to/config.yml`. See
[`depdeck.example.yml`](depdeck.example.yml):

```yaml
repositories:
  - ./frontend
  - ../backend
  - /absolute/path/to/another-repo
view: grouped # grouped (default) or tabs
usernames: [dependabot, "renovate[bot]"]
merge_method: squash # merge, squash, or rebase
```

| Key            | Meaning                                                                                                                                                                                                                             |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `repositories` | Required. Local folders, each a Git repository known to `gh`. Relative paths are resolved against the config file's folder.                                                                                                         |
| `view`         | `grouped` lists PRs under a header per repository. `tabs` shows one repository at a time.                                                                                                                                           |
| `usernames`    | Case-insensitive GitHub logins whose PRs to show, users or bots. Bot logins match with or without the `[bot]` suffix. Defaults to Dependabot only.                                                                                  |
| `merge_method` | Skips the merge method picker (merging still asks for confirmation). If the method is disabled in a repository, DepDeck says so rather than choosing another. Defaults to asking each time, from the methods the repository allows. |

Configured folders are resolved independently of `GH_REPO`. If refreshing one
repository fails, DepDeck reports the error and keeps showing its last known
data, marked `[STALE]` (or `!` on its tab).

## How actions behave

DepDeck checks GitHub's live state before acting, and refuses to act on stale
data: a PR action needs a successful refresh first. GitHub still enforces
branch protection and required checks.

- **Update (`u`)** asks GitHub to merge the base branch into the PR branch.
  GitHub does this asynchronously, so the PR is marked `UPDATE PENDING` until
  its head commit changes. It may stay unconfirmed if GitHub makes no new
  commit or the update fails on GitHub's side. Updating is only offered when
  the branch is known to be behind its base; press `r` to retry an unavailable
  comparison.
- **Merge (`m`)** approves the current head commit first if it has no approval
  yet, then merges that exact commit. If approval fails, nothing is merged. If
  the merge fails after approving, DepDeck tells you the approval was
  submitted. Whether existing approvals satisfy branch protection is up to
  GitHub.
- **Close (`x`)** closes the PR without merging and leaves its branch alone.
- **Check out (`o`)** runs `gh pr checkout` in the repository's folder. If
  the worktree has local changes, DepDeck shows them and asks whether to stash
  them or abort; stashes are not reapplied automatically. After checkout it
  reminds you to run `npm install`.
- **Delete branch (`d`)** only works for the last PR merged in this session,
  only for branches in the same repository, and only if the branch still
  points at the merged commit. Other PRs may use the same branch, so check
  before confirming. GitHub's automatic branch deletion may already have
  removed it.

## Refreshing and caching

DepDeck refreshes 30 seconds after the previous refresh finishes. Each refresh
with no keyboard activity since the last one doubles the interval, up to 10
minutes; any key press brings it back to 30 seconds. The countdown is shown at
the top of the screen. Press `r` to refresh immediately.

Repository snapshots, PR details and diffs are cached for seven days, so a
restart shows the last known data at once, marked `STALE` with its age, while
a refresh runs in the background. Cached diffs are reused only when both the
head and base commits still match; `r` always fetches a fresh diff.

## Local files

| File                                                                       | Contents                                    |
| -------------------------------------------------------------------------- | ------------------------------------------- |
| `$XDG_CACHE_HOME/depdeck/cache.sqlite3` (default `~/.cache/depdeck/`)      | Cached snapshots, PR descriptions and diffs |
| `$XDG_STATE_HOME/depdeck/ignored.json` (default `~/.local/state/depdeck/`) | Ignored PRs                                 |

The cache may contain private PR descriptions and diffs. Entries are kept apart
by GitHub host, repository, author filter and a fingerprint of the active
credential (the credential itself is not stored), so switching tokens starts a
separate cache even for the same account. To clear it, delete the file while
DepDeck is closed.

## Development

| Module                                     | Contents                                                    |
| ------------------------------------------ | ----------------------------------------------------------- |
| [`cli.py`](depdeck/cli.py)                 | The `depdeck` command: arguments and startup                |
| [`dashboard.py`](depdeck/dashboard.py)     | The interactive dashboard: state, keys, prompts and layout  |
| [`terminal.py`](depdeck/terminal.py)       | Colors, text width and drawing helpers                      |
| [`github.py`](depdeck/github.py)           | Reading and changing pull requests                          |
| [`description.py`](depdeck/description.py) | PR description HTML to plain text                           |
| [`config.py`](depdeck/config.py)           | The YAML config, and finding the repository behind a folder |
| [`storage.py`](depdeck/storage.py)         | The cache and the ignore list                               |
| [`commands.py`](depdeck/commands.py)       | Running `gh` and `git`                                      |

The tests use `unittest` and fake the `gh` CLI, so they need no network or
GitHub account. They do need Git and PyYAML.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests
```

From the root of the clone, `.venv/bin/python -m depdeck` runs DepDeck without
installing it.

## License

[MIT](LICENSE)

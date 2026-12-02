# Changelog

All notable changes are listed here. The project follows [Semantic Versioning](https://semver.org/).

## 0.3.2

### Fixed

- **Installing the git hook failed on Python 3.9.** It used a `write_text` option that only exists from 3.10. Worse, the user's existing `pre-push` hook had already been moved to `pre-push.local` when the write failed, so the repo was left with no `pre-push` hook. The new hook is now written first and swapped in afterwards, so a failure leaves the old one in place.

## 0.3.1

### Fixed

- **The git hook survives hook managers.** Tools such as husky rewrite the hooks directory on every package install, which removed jira-flow's `pre-push` hook. A new Claude Code PreToolUse hook (`ensure-hook`) puts it back just before Claude runs `git push`, including `cd <repo> && git push` and `git -C <repo> push`. Commands that are not pushes never start Python.
- The SessionStart hook now hands its input to the `python` fallback when `python3` is missing or is the Windows Store placeholder, so it sees the session's real folder.

## 0.3.0

### Added

- **Three kinds of issue, each with its own shape** (`kind` in the spec):
  - `report`: a problem for someone else to fix. It gives the symptom and where it shows, how to reproduce it (test account, record, steps), expected and actual, and one or two screenshots. It does not propose a solution.
  - `handoff`: new work for someone else, as a short summary plus the attached spec.
  - `record`: work done in the session.

  The default comes from the type and the assignee.
- **Writing checks** in `create` and `update`. The dry run prints `warnings` for:
  - a description over ~120 words;
  - too many acceptance criteria;
  - a long summary;
  - a report without a screenshot;
  - a report that names source files.
- **Secrets are refused.** `create`, `update`, `attach` and `comment` stop when the text or a text attachment holds something that looks like a password, token, API key or credential in a link. The message never repeats the value.

## 0.2.1

### Fixed

- **A reopened issue is no longer closed again by its old commits.** When someone moves an issue back to an earlier column (QA reopens it), the hook and `sync` only count commits made after that move. Branches that held the issue's commits before the reopen are ignored, so a later sync or back-merge cannot send it straight back to Done. A new commit with the key moves it forward as usual. Such issues show up as `left at <status> (reopened …)` in `sync` and in the log.

## 0.2.0

### Added

- **Several repos on one board.** `repoSurfaces` tells each repo which surfaces it holds, and `init --from <repo> --surfaces <name>` connects another repo with the same board settings. The commit trailer from `create` carries only this repo's issues. `trailersForOtherRepos` gives the others.
- **Existing issues:** `show` (description, attachments, links, comments, `--save-attachments`), `update` (only the given fields; same-named attachments are replaced), `attach` and `comment`.
- **Work pushed before its issue existed:** `create --commits <sha|range>` starts the issue in the column those commits reached, and `track KEY --commits …` does the same for an existing issue. Links are kept in `.git/jira-flow-links.json` and read by the hook and `sync`.
- `release-notes [range]`: issues and unkeyed commits between two branches (default: what would reach production).
- `wait`: returns when the background move of the last push has finished and prints the result.
- Optional `commentOnMove`: each automatic move adds a comment naming the branch and the commits.
- Unit tests (standard library only) and CI on Windows, macOS and Linux.

### Changed

- `create` prints `issues` in both dry-run and real runs (real runs used `created`).
- `create` rejects a surface that is not in the config instead of ignoring it.
- Plain-text rendering of descriptions and comments keeps list bullets, mentions and links.

### Fixed

- Reads are retried after gateway errors and the HTML 403 pages a CDN returns. Writes are retried only when Jira cannot have received them, so a retry never creates a second issue.
- HTML error pages are logged by their title instead of in full.
- A failed background move is logged with the repo name and is caught up at the next session start.

## 0.1.0

First release: setup from a board URL, a one-line Jira proposal in every plan, issue creation with sprint, assignee, column, attachments and links, forward-only moves from a git `pre-push` hook, and a SessionStart catch-up sync.

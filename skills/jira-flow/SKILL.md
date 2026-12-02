---
name: jira-flow
description: Keeps Jira in step with coding work. Use whenever a code change is planned or finished in a repo that has `.claude/jira-flow.json` (add a one-line Jira proposal to the plan, create the approved issues when the work is done, put the key in the commit), when the user mentions Jira, an issue key, a board, a sprint or ticket status, and for `/jira-flow setup <board-url>` to connect a repo to any Jira Cloud board. Issues then move forward on their own as commits reach each long-lived branch.
---

# jira-flow

Work happens in chat; Jira follows. The user approves one `Jira:` line per plan. Everything after that is automatic:

```
plan + "Jira:" line ──approve──> implement ──> create issue(s) ──> commit with "Jira: KEY" trailer
                                                │
push to a mapped branch (git pre-push hook) ────┴──> issue moves forward, one column per branch
```

The script lives next to this file: `scripts/jira_flow.py` (Python 3, standard library only). Call it with the absolute path of this skill's directory, from inside the user's repo:

```bash
python "<skill-dir>/scripts/jira_flow.py" <command>
```

On macOS/Linux use `python3` if `python` is missing.

## 0. Is this repo connected?

`.claude/jira-flow.json` exists in the repo root → go to section 2. Otherwise only offer setup when the user brings up Jira. Never set it up unasked.

## 1. Setup: `/jira-flow setup <board-url | PROJECT-KEY>`

1. **Credentials.** Run `whoami`. If it fails, tell the user to create an API token at <https://id.atlassian.com/manage-profile/security/api-tokens> and save it themselves in `~/.claude/jira/credentials.env`:
   ```
   JIRA_SITE=https://<site>.atlassian.net
   JIRA_EMAIL=<their Atlassian email>
   JIRA_API_TOKEN=<token>
   ```
   **Never ask for the token in chat and never print it.** A second site goes in `credentials.<host>.env`.
2. **Discover.** Run `discover "<board-url>" > <tmp>/discover.json` and read it. It reports the board columns in order, sprints, issue types, link types, permissions, recent issues, per-person stats, `styleExamples`, the repo's long-lived branches, `notes` and a `proposedConfig`.
3. **Infer before you ask.** Fill in from the data:
   - **Branch → column map.** `proposedConfig.branches` maps integration branches (develop → … → staging) onto the columns between "in progress" and "done", and the production branch onto the last column. Check it against `notes`.
   - **Surfaces and owners.** Look at `people`. Whoever gets issues with `.md` attachments or UI-flavoured titles is usually the frontend owner; the people who report backend-flavoured issues are usually backend. Propose surfaces from what the team actually splits, typically `backend`, `frontend`, or `dashboard` / `app` / `web` / `mobile`, each with a `titlePrefix` and an `owner` (`accountId` + `displayName`). The user decides; owners stay editable in the config.
   - **Defaults.** Default `priority` comes from `priorityUsage`, issue types from `issueTypes`, and `link` from `linkTypes`.
4. **Gaps.** A long-lived branch with no column, or a column with no branch feeding it: show the user the exact column to add (Board → ⋯ → Configure board → Columns), or leave it unmapped. Do **not** edit the Jira workflow or board yourself; it affects the whole team. Without `ADMINISTER_PROJECTS`, say an admin has to do it.
5. **Confirm once.** Show one compact summary: the column order, the branch map, the surfaces and owners, the label(s), the sprint rule and priority, plus a proposed answer for every open point. Apply the user's edits.
6. **Write.** Save the final config to a temp file and run `init <file> --local` while the user is trialling it alone. `--local` keeps the config out of git. Without the flag, the config is meant to be committed so the whole team shares it. `init` also installs the git `pre-push` hook. Config reference: `references/config.md`.
7. **One board, several repos.** When the product's surfaces live in separate repos (an API, a web dashboard, a mobile app), connect each repo and tell it which surfaces it holds. Otherwise an issue for another repo moves when this repo ships. In the first repo, set `repoSurfaces` in the config (for example `["backend"]`). In each other repo, run `init --from <first repo> --surfaces <name> --local`. It reuses the board settings and only changes `repoSurfaces`. Show the user the surface for each repo before you write it.

**Branch naming** follows git flow unless the repo already uses something else: `feature/KEY-123-short-slug`, `bugfix/…`, `hotfix/KEY-123-…` (cut from production), `release/x.y`. Small changes may be committed straight to the integration branch.

## 2. In every coding task (repo connected)

The SessionStart hook has already put the user's open issues into context and moved forward any issues whose commits reached a branch since the last session.

**At the plan stage**, end the plan with exactly one line:

```
Jira: [BE] Title In Title Case → me · In Progress · attach docs/x.md | [Dashboard] Title → <owner> · To Do · attach docs/y.md | Relates
```

Decide what goes on that line:

- **Reuse before creating.** If the user named a key, the branch name contains one, or an open issue clearly matches, write `Jira: reuse KEY-12 (In Progress)`.
- **Who.** Work done in this session is assigned to `me`, the token owner. Nobody needs to tell you who they are. A surface handed to someone else is assigned to that surface's `owner` and starts in the handoff column (To Do). If the user says "assign to X", use `name:X`, start in To Do, and say so on the line.
- **How many issues.** One issue per surface that actually has work. A backend-only change gets one issue. When frontend work is needed, add a handoff issue. Split dashboard/app only when their work is really separate. One frontend spec covering both means one `frontend` issue.
- **Hotfix.** If the work goes straight to the production branch, say so: `→ me · In Progress → Done on push to main`.
- **Bugs.** A fix of broken behaviour gets `"type": "bug"`. A problem the user wants someone else to fix is a `report` (see "Writing the issue"): symptom, where, how to reproduce, one or two screenshots, and no solution.

The user's approval of the plan covers the Jira line. If they edit the line, follow the edit. If the plan changes materially later, re-show the line before creating anything.

**When the work is done**, before committing:

1. Write the issues to a temp JSON spec (format below). Run `create <spec> --dry-run` and check it against the approved line.
2. Run `create <spec>`. Report one line per issue: `KEY · title · assignee · status · URL`.
3. Commit with the trailer the command printed (`commitTrailer`) as the last line of the commit message body, e.g. `Jira: KEY-123`. If the user commits by hand, give them the trailer. `commitTrailer` holds only the issues whose surface lives in this repo. `trailersForOtherRepos` gives the trailer for each other surface; use it when you commit that surface's work in its own repo.

**Work that is already pushed.** Sometimes the user asks for the issue after the commits were pushed ("push it, then make the Jira task"). Those commits carry no key, so later merges would never move the issue. Pass the commits to `create`: `create <spec> --commits <sha>` or `--commits <from>..<to>`. The issue then starts in the column of the furthest branch those commits reached, and they are tracked from then on. For an issue that already exists, run `track KEY --commits <sha|range>`. Run `--dry-run` first in both cases.

**After a push**, the hook prints `jira-flow: after push to <branch> -> <status>: KEY…`. Run `wait`. It returns once the background move has finished and prints what happened. Repeat that result to the user. Do not loop `sleep` and `log`.

## Existing issues

- **Read** with `show KEY` (status, description, attachments, links, recent comments). To read an attached spec, run `show KEY --save-attachments <temp dir>`, then open the file. Use `show` whenever the user names an issue to work on, before you plan.
- **Change** with `update KEY <spec> --dry-run`, then `update KEY <spec>`. The spec is one issue in the format below, with only the fields to change. `summary` keeps the surface prefix. `description` replaces the whole description, acceptance included. An attachment replaces the older one with the same file name. Do not create a second issue to fix the first.
- **Attach** a new or revised md with `attach KEY <file>…`. A file with the same name replaces the old one.
- **Comment** with `comment KEY "text"` or `comment KEY --file <md>`.
- Updating, attaching and commenting all need the user's approval in chat. Show the change or the comment text first.

## Release notes

When the user asks what goes to production, or wants a report on a release, run `release-notes`. With no range it covers the last-but-one mapped branch against production, e.g. `origin/main..origin/staging`. You can also pass a range. The output lists each issue with its surface, status and commits, plus the commits that carry no issue. Write the report from that output in the user's terms and language. Name the commits without an issue rather than dropping them.

## Writing the issue

An issue is read by a busy person who will open the code anyway. It says **what** and **where**, and it leaves **how** to them. Write it in English, in the tone of the team's own issues (`styleExamples` from discover).

Every issue has one of three kinds, set with `kind` in the spec. Pick the kind first; it decides the shape.

**`report`: a problem for someone else to fix** (default for a `bug` assigned to someone else)

- **summary** names the symptom where it shows, e.g. `Invoice Total Ignores The Discount On The Billing Page`.
- **description**, in this order:
  1. One or two sentences: what is wrong and where (page, screen, menu path or endpoint).
  2. **To reproduce:** which test account (by role or name, never its password), which record (a class, an order, a customer), and the steps.
  3. **Expected:** one line. **Actual:** one line.
- **attachments**: one or two screenshots of the problem. If the user has none, ask for them. When the problem shows on a test environment you can open, offer to capture it with the browser. Skip images only when the problem cannot be seen (an email, a job, a wrong number in an export); say so in the description.
- **No solution.** Leave out file paths, component and function names, field mappings and fix steps. If you already know the cause, add one sentence at most ("Likely the card reads the group role instead of the workspace type.").
- **acceptance**: optional, at most three, from the user's point of view.

**`handoff`: new work for someone else** (default for any other issue assigned to someone else)

- **description**: two to four sentences on what is now possible or needed and why, ending with "Follow the attached <file>." when there is a spec.
- **attachments**: the spec `.md` written for that surface. Endpoint paths, field lists, states and step-by-step detail live in the md, never in the issue.
- **acceptance**: three to five statements a tester can check in the product.

**`record`: work done in this session** (default for issues assigned to `me`)

- **description**: two to four sentences: what changed and why. It is a record, not instructions.
- **attachments**: the plan or design `.md`, if one was written.
- **acceptance**: three to five testable statements.

**For every kind:**

- **summary**: Title Case, at most ~80 characters. The script adds the surface prefix itself.
- **description**: at most ~120 words, not counting acceptance. Blank lines separate paragraphs, `- ` lines form a list, and `**bold**` and `` `code` `` are supported.
- Leave out "out of scope" paragraphs, who it is handed to (the assignee says that), and the history of how you got there.
- **Never put a secret in an issue, a comment or an attachment:** no password, token, API key or private link with a key in it. Name the test account and where its password is kept (e.g. "the team's password manager"). `create`, `update` and `comment` refuse text that looks like a secret.
- `create --dry-run` and `update --dry-run` print `warnings` when an issue breaks these rules (too long, too many criteria, a report without an image, a report that names files). Fix the spec before you create, or tell the user why a warning is fine.

Spec format (paths relative to the repo root):

```json
{
  "issues": [
    {"ref": "be", "surface": "backend", "kind": "record", "type": "task", "summary": "...", "description": "...",
     "acceptance": ["...", "..."], "attachments": ["docs/plan.md"]},
    {"ref": "fe", "surface": "frontend", "kind": "handoff", "assignee": "owner", "summary": "...",
     "description": "...", "acceptance": ["..."], "attachments": ["docs/frontend/handoff.md"]},
    {"ref": "bug", "surface": "frontend", "kind": "report", "type": "bug", "assignee": "owner", "summary": "...",
     "description": "...", "attachments": ["screenshots/total.png", "screenshots/detail.png"]}
  ],
  "links": [["be", "fe"]]
}
```

| Field | Values |
|---|---|
| `kind` | `report`, `handoff` or `record`. Default: `report` for a bug assigned to someone else, `handoff` for anything else assigned to someone else, `record` for the user's own work |
| `assignee` | `me` (default), `owner` (the surface's owner), `name:Display Name`, or an accountId |
| `status` | optional. Default is `statuses.start` when the assignee is the user and `statuses.handoff` otherwise |
| `type` | `task`/`bug` map through `issueTypes`. Any other value is taken as the Jira issue type name |
| `priority`, `labels` | optional per-issue overrides |

When `links` is omitted, every later issue is linked to the first one with the configured link type.

## Commands

| Command | What it does |
|---|---|
| `whoami` | the Jira user behind the token |
| `discover <board>` | board, workflow, people, branches and a proposed config (JSON) |
| `init <config> [--local]` | write `.claude/jira-flow.json` and install the pre-push hook |
| `init --from <repo> --surfaces a,b [--local]` | connect another repo of the same board, holding the given surfaces |
| `create <spec> [--commits <sha\|range>] [--dry-run]` | create issues: sprint, assignee, column, attachments, links |
| `show KEY [--comments N] [--save-attachments DIR]` | read an issue |
| `update KEY <spec> [--dry-run]` | change the given fields of an issue |
| `attach KEY <file>…` | attach files, replacing same-named ones |
| `comment KEY "text"` / `--file <md>` | add a comment |
| `track KEY… --commits <sha\|range> [--dry-run]` | tie pushed commits to issues and move them to where the commits are |
| `release-notes [range]` | issues and commits in a range (JSON) |
| `wait [--timeout S]` | wait for the last push's moves and print them |
| `move <status> KEY… [--force]` | move forward. `--force` moves backward and is used only when the user asks |
| `sync [--dry-run] [--days N]` | move issues to match the furthest branch their commits reached |
| `mine` | the user's open issues in the project |
| `log [-n N]` | recent automatic activity |
| `install-hook` / `uninstall-hook` | manage the git hook |

Set `JIRA_FLOW_DRY_RUN=1` to make the hook and `sync` report moves without making them.

## Rules

- Nothing is created, updated, commented on, reassigned or moved backward without the user's approval in chat. The only exception: forward moves that follow from git facts (pushes, session-start sync, `track`) are automatic, and so is the comment on such a move when the config turns on `commentOnMove`.
- Issues only ever move forward. Back-merges (production → staging → develop) never pull a finished issue back.
- A reopened issue stays where the person put it. Commits made before the reopen do not move it again, only new ones do. When `sync` reports `left at … (reopened …)`, tell the user the issue is waiting for a new fix. Never push it forward with `move` unless they ask.
- `syncScope: "mine"` (default) touches only the user's own issues; `"all"` also moves teammates' issues whose commits went through.
- Never ask for, print or store tokens anywhere except the user's own credentials file.
- If Jira is unreachable, carry on with the coding task and say what was not recorded. `sync` catches up later.

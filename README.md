<p align="center">
  <img src="assets/logo.svg" width="112" alt="jira-flow logo: a branch line climbing through three board columns to a check mark">
</p>

<h1 align="center">jira-flow</h1>

<p align="center">
  <a href="https://github.com/aryanfard/jira-flow/actions/workflows/tests.yml"><img src="https://github.com/aryanfard/jira-flow/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT license"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-informational.svg" alt="Python 3.9+">
</p>

A Claude Code plugin that keeps **Jira Cloud** in step with your **git branches**, with no manual board shuffling.

You describe a change. Claude's plan ends with one line, and you approve it:

```
Jira: [BE] Rate-Limit Password Reset Requests → me · In Progress | [FE] Show A Retry Timer On The Reset Form → Sam · To Do · attach docs/reset-limits.md
```

From there it runs on its own:

| When | What happens in Jira |
|---|---|
| work is done | the issues are created in the current sprint, assigned (to you, or to the surface owner for handed-off work), with spec `.md` files attached, linked to each other |
| you commit | the key goes in the commit trailer (`Jira: ACME-123`) |
| push to `develop` | → *In Review* |
| push to `staging` | → *In QA* |
| push to `main` | → *Done* (a hotfix pushed straight to `main` jumps there from *In Progress*) |
| you open Claude | anything that reached a branch while you were away is caught up, and your open issues are in context |

The branch → column map is **discovered from your own board and repo**, and works with any workflow. Issues only ever move forward, so back-merges never pull finished work back. If someone sends an issue back (QA reopens it), the commits it already had cannot close it again. Only a new commit moves it on.

Also in chat, each one after your approval:

- **Read and fix existing issues.** Claude can read an issue's description, attachments and comments, change its fields, replace an attached spec, or add a comment. A mistake gets fixed in the same issue, not in a second one.
- **Several repos, one board.** Connect the API, the dashboard and the app repos to the same board. Each issue then moves when *its own* repo ships.
- **Issues for work that is already pushed.** Claude can create an issue for commits that are already out. The issue starts in the column those commits reached, and they are followed from then on.
- **Short, useful issues.** A problem for someone else reads like a good bug report: what is wrong, where, how to reproduce it, and a screenshot. It leaves the fix to whoever takes it. A dry run warns when an issue grows too long, and passwords or tokens are refused before anything reaches Jira.
- **Release notes.** Ask what goes to production. The answer comes from the issues and commits between your branches, including the commits that have no issue.

## Install

```text
/plugin marketplace add aryanfard/jira-flow
/plugin install jira-flow@jira-flow
```

To update later: `/plugin marketplace update jira-flow`, then restart Claude Code.

You can also copy `skills/jira-flow/` into `~/.claude/skills/`. If you do, add the SessionStart hook from `hooks/hooks.json` to `~/.claude/settings.json` yourself, with the script path filled in.

Needs Python 3.9+ (standard library only) and git. Works on Windows, macOS and Linux.

## Connect a repo

1. Create a Jira API token at <https://id.atlassian.com/manage-profile/security/api-tokens>, then save it, **not in chat**, to `~/.claude/jira/credentials.env`:
   ```
   JIRA_SITE=https://your-site.atlassian.net
   JIRA_EMAIL=you@example.com
   JIRA_API_TOKEN=...
   ```
2. In the repo, ask Claude:
   ```
   /jira-flow setup https://your-site.atlassian.net/jira/software/projects/ACME/boards/12
   ```
   Claude reads the board's columns, sprints and recent issues and the repo's long-lived branches. It then proposes:
   - the branch → column map
   - who owns which surface (backend, frontend, …), inferred from who usually gets which kind of issue
   - default labels, priority and sprint rule

   You confirm or edit once. If a column is missing (say, nothing matches `staging`), Claude tells you exactly what to add; it never edits your workflow.
3. Try it alone first: setup writes `.claude/jira-flow.json` with `--local`, so it stays out of git. To roll it out to the team, commit that file. Each teammate only needs their own token, and "me" always means whoever is running Claude.
4. Other repos on the same board: ask Claude to connect them too. Each one gets the same board settings plus the surfaces it holds (`init --from <first repo> --surfaces dashboard`).

## How it works

- **`skills/jira-flow/SKILL.md`**: when to propose, how to write issues, what needs approval.
- **`scripts/jira_flow.py`**: a single-file CLI over the Jira REST and Agile APIs.
- **git `pre-push` hook** (installed by setup): reads the keys in the commits being pushed. Once the push is confirmed, it moves those issues to the branch's column in the background. It never blocks or fails a push, and it catches pushes from any terminal or IDE, not just Claude.
- **SessionStart hook**: catches up merges made elsewhere (e.g. someone else released `staging` → `main`) and lists your open issues for Claude. It also reinstalls the git hook if something removed it.
- **PreToolUse hook**: just before Claude runs `git push`, it checks that the git hook is still there and puts it back if not. Hook managers such as husky rewrite the hooks directory on every `npm`/`pnpm install`. Other commands only pay for a shell start.

`JIRA_FLOW_DRY_RUN=1` makes every automatic move report instead of act. `jira_flow.py log` shows what was done.

## Your data

- **The token** stays in `~/.claude/jira/credentials.env` on your machine. Claude is told never to ask for it or print it.
- **Network:** the script talks only to the Jira site in your config. Downloading an attachment follows Jira's redirect to Atlassian's media host. Nothing goes to any other service.
- **Claude's context:** at session start, the keys, statuses and titles of your open issues are added to the conversation. When you ask about an issue, Claude also reads its description and comments.
- **Local files:**

  | Where | What |
  |---|---|
  | `~/.claude/jira/` | credentials, `jira-flow.log` (what was created and moved), a copy of the script for the git hook, and short-lived `pending-*.json` files while a push settles |
  | `<repo>/.claude/jira-flow.json` | the board config (kept out of git with `--local`) |
  | `<repo>/.git/hooks/pre-push` | the hook. An existing hook is kept as `pre-push.local` and still runs |
  | `<repo>/.git/jira-flow-links.json` | commits tied to issues with `track` or `create --commits` |

## Troubleshooting

| Symptom | Check |
|---|---|
| Nothing moved after a push | `jira_flow.py wait`, then `jira_flow.py log -n 20`. The issue may not be yours (`syncScope: "mine"`), may already be further along, or the branch may not be in `branches`. |
| `authentication failed` | The API token expired or the email is wrong in `credentials.env`. |
| `no transition path` | Your workflow does not allow that move, even step by step. Ask a Jira admin, or move the issue once by hand. |
| A push from the GitHub web UI did not move anything | Expected. It is picked up at the next session start (`sync`). |
| You want to see what would happen | Set `JIRA_FLOW_DRY_RUN=1`, or use `--dry-run` on `create`, `update`, `track` and `sync`. |

## Uninstall

In each connected repo, run `python <plugin>/skills/jira-flow/scripts/jira_flow.py uninstall-hook` and delete `.claude/jira-flow.json`. Then run `/plugin uninstall jira-flow@jira-flow`, and delete `~/.claude/jira/` if you no longer need the token.

## Limits

- Jira Cloud with API tokens. Data Center / Server is untested.
- A push that never touches a machine with the hook (e.g. merging a PR in the GitHub UI) is only picked up at the next session start. For a fully server-side setup, run `jira_flow.py sync` from CI with a service-account token.
- In a repo whose hooks belong to a hook manager (husky, lefthook, …), a reinstall of that manager removes the git hook. Claude's own pushes put it back first. A push from another terminal or IDE before Claude's next session start is picked up at that session start.
- Workflows that forbid a direct transition are walked one column at a time. A transition that needs extra screen fields will fail with a clear message.

## Contributing

Bug reports and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md), and [SECURITY.md](SECURITY.md) for anything security-related. Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE).

jira-flow is an independent project. It is not affiliated with, endorsed by or sponsored by Atlassian or Anthropic. Jira is a trademark of Atlassian. Claude and Claude Code are trademarks of Anthropic.

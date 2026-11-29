# `.claude/jira-flow.json`

Written by `jira_flow.py init`, which starts from the `proposedConfig` that `discover` prints. Commit the file to share it with the team. Each person keeps their own token in `~/.claude/jira/credentials.env`, so "me" always means whoever is running Claude.

```json
{
  "site": "https://your-site.atlassian.net",
  "project": "ACME",
  "board": 12,
  "remote": "origin",
  "columns": [
    {"name": "To Do",        "statuses": ["To Do"]},
    {"name": "In Progress",  "statuses": ["In Progress"]},
    {"name": "In Review",    "statuses": ["In Review"]},
    {"name": "In QA",        "statuses": ["In QA"]},
    {"name": "Done",         "statuses": ["Done"]}
  ],
  "statuses": {"start": "In Progress", "handoff": "To Do"},
  "branches": {"develop": "In Review", "staging": "In QA", "main": "Done"},
  "branchPrefixes": {"feature": "feature/", "bugfix": "bugfix/", "hotfix": "hotfix/", "release": "release/"},
  "issueTypes": {"default": "Task", "bug": "Bug"},
  "priority": "Medium",
  "labels": ["from-claude"],
  "sprint": "active-or-next",
  "link": "Relates",
  "syncScope": "mine",
  "syncDays": 14,
  "surfaces": {
    "backend":  {"titlePrefix": "[BE]",  "owner": {"accountId": "…", "displayName": "Backend Dev"}},
    "frontend": {"titlePrefix": "[FE]",  "owner": {"accountId": "…", "displayName": "Frontend Dev"}}
  }
}
```

| Key | Meaning |
|---|---|
| `columns` | Board columns in order. Their order is the "forward" direction: an issue never moves to an earlier column automatically. A column may hold several statuses. |
| `statuses.start` | Column for new issues assigned to the person running Claude, since they did the work. |
| `statuses.handoff` | Column for new issues assigned to someone else. |
| `branches` | Long-lived branch → status an issue reaches once a commit carrying its key lands there. Branches not listed are ignored. |
| `branchPrefixes` | Branch naming used when Claude creates branches. Git flow by default. |
| `issueTypes` | Jira type names behind `task` / `bug` in a spec. |
| `priority` | Default priority, or `null` to use Jira's default. |
| `labels` | Added to every created issue. |
| `sprint` | `active-or-next`: the active sprint, otherwise the next future one. `active`: the active sprint or the backlog. `none`: always the backlog. |
| `link` | Link type between issues created together (`null` = no links). |
| `syncScope` | `mine`: automatic moves touch only your own issues. `all`: any issue whose commits went through. |
| `syncDays` | How far back the session-start sync reads branch history. |
| `surfaces` | The parts of the product that get their own issues. `owner` is who receives handed-off work. |
| `repoSurfaces` | Optional. The surfaces whose code lives in this repo, e.g. `["backend"]`. When set, the commit trailer from `create` carries only these issues, and the others get a trailer to use in their own repo. When omitted, every surface counts as local. |
| `commentOnMove` | Optional, default `false`. When `true`, every automatic forward move also adds a comment naming the branch and the commits that carried the issue. |

## Several repos, one board

Each repo has its own config. Write the first one with `init`. Connect the others with `init --from <first repo> --surfaces <name>`, which copies the board settings and sets `repoSurfaces`:

```text
api repo        "repoSurfaces": ["backend"]
dashboard repo  "repoSurfaces": ["dashboard"]
mobile repo     "repoSurfaces": ["app"]
```

An issue then moves when its own repo's commits reach a branch. Shipping the API does not finish the dashboard issue.

## How keys are found

Keys are read from every commit message that reaches a mapped branch: the `Jira: KEY-1` trailer, a key in the subject, or a merge message such as `Merge branch 'feature/KEY-1-…'`. Only keys of the configured `project` count.

Commits that were pushed before their issue existed can be tied to it with `create --commits` or `track`. That link is stored in `jira-flow-links.json` inside the repo's git directory, never in the working tree, and the hook and `sync` read it alongside the messages.

## Several Jira sites

Put each extra site's credentials in `~/.claude/jira/credentials.<host>.env`, e.g. `credentials.acme.atlassian.net.env`. The config's `site` selects the right file.

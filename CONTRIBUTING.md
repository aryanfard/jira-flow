# Contributing

Thanks for helping. jira-flow is small on purpose: one skill, one standard-library Python script, two hooks.

## Ground rules

- **Standard library only.** The script must keep running anywhere Python 3.9+ and git are installed, with nothing to `pip install`.
- **Never break a push.** Anything the `pre-push` hook calls must swallow its own errors.
- **Forward only.** Automatic moves never send an issue to an earlier column. Only `move --force`, run at the user's request, may.
- **Ask before writing to Jira.** Creating, updating and commenting happen only after approval in chat. The single exception is forward moves that follow from git facts. If you add a write, add the matching rule to `SKILL.md`.
- **No real data.** Tests and examples use `ACME`, `example.atlassian.net` and invented names.

## Running the tests

```bash
python -m unittest discover -s tests -v
```

The tests use a fake Jira client and throwaway git repositories, so they need git but no Jira account and no network.

To try a change against a real board without touching it, run the read-only commands (`show`, `mine`, `release-notes`), or the writing ones with `--dry-run` or `JIRA_FLOW_DRY_RUN=1`.

## Pull requests

- Keep one change per pull request, with a test that fails without it.
- Update `SKILL.md`, `references/config.md` or `README.md` when a command, option or config key changes.
- Add a line under a new version heading in `CHANGELOG.md`.

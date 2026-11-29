# Security

## Reporting a vulnerability

Please do not open a public issue. Use GitHub's private reporting instead: **Security → Report a vulnerability** on this repository. Say what you found and how to reproduce it. You will get an answer within a week.

## How jira-flow handles your credentials

- The Jira API token lives only in `~/.claude/jira/credentials.env` (or `credentials.<host>.env`), which you write yourself. jira-flow reads it and never writes, prints or logs it.
- The skill tells Claude never to ask for the token in chat and never to print it.
- Requests go only to the Jira site in your config, over HTTPS with basic auth. Attachment downloads follow Jira's redirect to Atlassian's media host.
- The activity log (`~/.claude/jira/jira-flow.log`) records issue keys, titles and moves. It contains no credentials.

If you think a token was exposed, revoke it at <https://id.atlassian.com/manage-profile/security/api-tokens> and create a new one.

## Scope

The git `pre-push` hook never blocks a push, and runs the script from a fixed copy in `~/.claude/jira/bin/`. Anything that lets another user or repository run code through that hook, read the credentials file, or send Jira requests to another host is in scope.

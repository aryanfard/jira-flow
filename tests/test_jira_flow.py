"""Tests for jira_flow.py. Standard library only: `python -m unittest discover -s tests`.

Nothing here talks to Jira: commands get a FakeJira through `make_jira`, and git work happens in
throwaway repositories under a temp directory.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "jira-flow" / "scripts"))
import jira_flow as jf  # noqa: E402

COLUMNS = [
    {"name": "To Do", "statuses": ["To Do"]},
    {"name": "In Progress", "statuses": ["In Progress"]},
    {"name": "In Review", "statuses": ["In Review"]},
    {"name": "In QA", "statuses": ["In QA"]},
    {"name": "Done", "statuses": ["Done"]},
]


def make_cfg(**over) -> dict:
    cfg = {
        "site": "https://example.atlassian.net", "project": "ACME", "board": 7, "remote": "origin",
        "columns": COLUMNS, "statuses": {"start": "In Progress", "handoff": "To Do"},
        "branches": {"develop": "In Review", "staging": "In QA", "main": "Done"},
        "issueTypes": {"default": "Task", "bug": "Bug"}, "priority": "Medium", "labels": [],
        "sprint": "none", "link": "Relates", "syncScope": "mine", "syncDays": 14,
        "surfaces": {
            "backend": {"titlePrefix": "[BE]", "owner": {"accountId": "be-owner", "displayName": "Backend Owner"}},
            "web": {"titlePrefix": "[Web]", "owner": {"accountId": "web-owner", "displayName": "Web Owner"}},
        },
    }
    cfg.update(over)
    return cfg


class FakeJira:
    """Just enough of Jira for the commands: issues, an open workflow, comments and attachments."""

    site = "https://example.atlassian.net"

    def __init__(self, issues=None, me="me-id", allowed=None):
        self.issues = issues or {}  # key -> {status, assignee, summary, attachment}
        self.me = {"accountId": me, "displayName": "Me"}
        self.allowed = allowed  # status -> statuses reachable in one transition (None = any)
        self.comments, self.calls, self.next_id = [], [], 100
        self.changelog = {}  # key -> [{"created": ISO, "items": [{"field": "status", ...}]}], oldest first

    def reopen(self, key, from_status, to_status, when: float):
        stamp = dt.datetime.fromtimestamp(when, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+0000")
        self.changelog.setdefault(key, []).append(
            {"created": stamp, "items": [{"field": "status", "fromString": from_status, "toString": to_status}]})

    # -- REST surface used by jira_flow
    def get(self, path, **kw):
        self.calls.append(("GET", path))
        if "/changelog" in path:
            values = self.changelog.get(path.split("/")[-2], [])
            return {"startAt": 0, "total": len(values), "values": values}
        if path.endswith("/transitions"):
            key = path.split("/")[-2]
            cur = self.issues[key]["status"]
            names = self.allowed.get(cur, []) if self.allowed is not None else [s for c in COLUMNS for s in c["statuses"]]
            return {"transitions": [{"id": n, "to": {"name": n}} for n in names if n != cur]}
        if "/rest/api/3/issue/" in path:
            key = path.split("/rest/api/3/issue/")[1].split("?")[0]
            i = self.issues[key]
            return {"fields": {"summary": i["summary"], "status": {"name": i["status"]},
                               "attachment": i.get("attachment", [])}}
        if "/sprint" in path:
            return {"values": []}
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path, body=None, **kw):
        self.calls.append(("POST", path, body))
        if path.endswith("/transitions"):
            self.issues[path.split("/")[-2]]["status"] = body["transition"]["id"]
            return None
        if path == "/rest/api/3/issue":
            self.next_id += 1
            key = f"ACME-{self.next_id}"
            f = body["fields"]
            self.issues[key] = {"status": "To Do", "assignee": f["assignee"]["accountId"], "summary": f["summary"]}
            return {"key": key}
        return None

    def put(self, path, body=None, **kw):
        self.calls.append(("PUT", path, body))

    def delete(self, path, **kw):
        self.calls.append(("DELETE", path))

    def comment(self, key, text):
        self.comments.append((key, text))

    def attach(self, key, path):
        self.calls.append(("ATTACH", key, path.name))

    def replace_attachments(self, key, files, existing):
        return jf.Jira.replace_attachments(self, key, files, existing)

    def bulk_issues(self, keys, fields):
        return {k: {"key": k, "fields": {"status": {"name": v["status"]}, "summary": v["summary"],
                                         "assignee": {"accountId": v["assignee"], "displayName": v["assignee"]},
                                         "issuetype": {"name": "Task"}}}
                for k, v in self.issues.items() if k in keys}

    def find_user(self, query):
        return {"accountId": f"id-{query}", "displayName": query}


def run_cmd(fn, **kwargs) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(SimpleNamespace(**kwargs))
    return buf.getvalue()


def sh(*args, cwd):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)


class TempHome(unittest.TestCase):
    """Points jira-flow's home (log, shim, pending jobs) at a temp dir for every test."""

    def setUp(self):
        # resolve(): on macOS the temp dir is a symlink, and git reports the real path.
        self.tmp = Path(tempfile.mkdtemp(prefix="jira-flow-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        patches = {"HOME": self.home, "LOG_FILE": self.home / "jira-flow.log", "SHIM": self.home / "bin" / "jira_flow.py"}
        for name, value in patches.items():
            p = mock.patch.object(jf, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.cwd = os.getcwd()
        self.addCleanup(os.chdir, self.cwd)


class GitRepo(TempHome):
    """A clone with develop/staging/main pushed to a bare origin."""

    def setUp(self):
        super().setUp()
        env = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.origin = self.tmp / "origin.git"
        self.repo = self.tmp / "repo"
        sh("git", "init", "--bare", "-q", str(self.origin), cwd=self.tmp)
        sh("git", "init", "-q", "-b", "main", str(self.repo), cwd=self.tmp)
        sh("git", "config", "core.hooksPath", str(self.tmp / "no-hooks"), cwd=self.repo)
        sh("git", "remote", "add", "origin", str(self.origin), cwd=self.repo)
        self.commit("chore: start")
        self.push("main")
        for b in ("staging", "develop"):
            sh("git", "branch", b, cwd=self.repo)
            self.push(b)
        sh("git", "checkout", "-q", "develop", cwd=self.repo)
        os.chdir(self.repo)

    def commit(self, message, when: float | None = None) -> str:
        env = {"GIT_COMMITTER_DATE": f"@{int(when)} +0000", "GIT_AUTHOR_DATE": f"@{int(when)} +0000"} if when else {}
        with mock.patch.dict(os.environ, env):
            sh("git", "commit", "-q", "--allow-empty", "-m", message, cwd=self.repo)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True,
                              text=True).stdout.strip()

    def push(self, branch, src=None):
        sh("git", "push", "-q", "origin", f"{src or branch}:refs/heads/{branch}", cwd=self.repo)
        sh("git", "fetch", "-q", "origin", cwd=self.repo)

    def write_cfg(self, **over) -> dict:
        cfg = make_cfg(**over)
        (self.repo / ".claude").mkdir(exist_ok=True)
        (self.repo / ".claude" / "jira-flow.json").write_text(json.dumps(cfg), encoding="utf-8")
        return cfg


# ---------------------------------------------------------------- pure functions

class PureFunctions(unittest.TestCase):
    def test_branch_map_fills_middle_columns_and_production(self):
        cols = [{"name": c["name"], "statuses": c["statuses"],
                 "category": "new" if i == 0 else ("done" if i == 4 else "indeterminate")}
                for i, c in enumerate(COLUMNS)]
        mapping, notes = jf.propose_branch_map(cols, ["develop", "staging", "main", "feature/x"], "main")
        self.assertEqual(mapping, {"develop": "In Review", "staging": "In QA", "main": "Done"})
        self.assertEqual(notes, [])

    def test_branch_map_reports_a_branch_without_a_column(self):
        cols = [{"name": n, "statuses": [n], "category": c}
                for n, c in [("To Do", "new"), ("In Progress", "indeterminate"), ("Review", "indeterminate"),
                             ("Done", "done")]]
        mapping, notes = jf.propose_branch_map(cols, ["develop", "staging", "main"], "main")
        self.assertEqual(mapping, {"develop": "Review", "main": "Done"})
        self.assertTrue(any("staging" in n for n in notes))

    def test_adf_round_trip_keeps_paragraphs_lists_and_marks(self):
        doc = jf.to_adf("First **bold** and `code`.\n\n- one\n- two", ["it works"])
        kinds = [b["type"] for b in doc["content"]]
        self.assertEqual(kinds, ["paragraph", "bulletList", "paragraph", "bulletList"])
        self.assertEqual(doc["content"][0]["content"][1]["marks"], [{"type": "strong"}])
        text = jf._adf_text(doc)
        self.assertIn("- one", text)
        self.assertIn("Acceptance Criteria:", text)
        self.assertIn("- it works", text)

    def test_html_error_page_is_reduced_to_its_title(self):
        page = "<!DOCTYPE HTML><HTML><HEAD><TITLE>ERROR: The request could not be satisfied</TITLE></HEAD>" + "x" * 5000
        detail = jf.http_error_detail(403, page)
        self.assertEqual(detail, "HTML error page from a proxy or CDN (ERROR: The request could not be satisfied)")
        self.assertTrue(jf.is_transient_http(403, page))
        self.assertFalse(jf.is_transient_http(403, '{"errorMessages": ["no"]}'))

    def test_json_error_messages_are_joined(self):
        detail = jf.http_error_detail(400, json.dumps({"errorMessages": ["bad"], "errors": {"summary": "required"}}))
        self.assertEqual(detail, "bad; summary: required")

    def test_local_surface_rules(self):
        cfg = make_cfg()
        self.assertTrue(jf.is_local_surface(cfg, "web"))  # unscoped config: every surface is local
        cfg["repoSurfaces"] = ["backend"]
        self.assertTrue(jf.is_local_surface(cfg, "backend"))
        self.assertTrue(jf.is_local_surface(cfg, None))
        self.assertFalse(jf.is_local_surface(cfg, "web"))
        self.assertEqual(jf.surface_of_summary(cfg, "[Web] Page"), "web")

    def test_validate_config_rejects_unknown_repo_surface(self):
        self.assertTrue(any("nope" in p for p in jf.validate_config(make_cfg(repoSurfaces=["nope"]))))

    def test_keys_come_from_messages_and_links(self):
        cfg = make_cfg()
        commits = [{"sha": "a" * 40, "subject": "fix: x", "body": "fix: x\n\nJira: ACME-1, OTHER-9"},
                   {"sha": "b" * 40, "subject": "feat: y", "body": "feat: y"}]
        found = jf.keys_in_commits(cfg, commits, {"b" * 40: ["ACME-2"]})
        self.assertEqual(sorted(found), ["ACME-1", "ACME-2"])
        self.assertEqual(found["ACME-2"][0]["sha"], "b" * 40)


# ---------------------------------------------------------------- issue writing checks

class IssueChecks(unittest.TestCase):
    def test_labelled_passwords_and_tokens_are_found(self):
        for text in ["Log in with test.user / password: Winter2026!",
                     '{"api_key": "abc123def456"}',
                     "رمز: Winter2026",
                     "token = 9f8e7d6c5b4a",
                     "use https://bob:hunter22@test.example.com",
                     "https://files.example.com/x.pdf?token=abcdef123456",
                     "ghp_" + "a" * 36]:
            self.assertIsNotNone(jf.find_secret(text), text)

    def test_an_account_email_followed_by_a_bare_password_line_is_found(self):
        self.assertIsNotNone(jf.find_secret("User:\nteacher.one@example.com\nSpring#42\napi: /x"))

    def test_placeholders_and_plain_mentions_pass(self):
        for text in ["password: string", '"token": "<jwt>"', "password: ***",
                     "The test account's password is in the team's password manager.",
                     "Log in as teacher.one@example.com\nthen open the class page"]:
            self.assertIsNone(jf.find_secret(text), text)

    def test_the_secret_itself_is_never_in_the_message(self):
        what = jf.find_secret("password: Winter2026!")
        self.assertNotIn("Winter2026", what)
        with self.assertRaises(jf.FlowError) as ctx:
            jf.check_issue({"summary": "X", "description": "password: Winter2026!"}, "report")
        self.assertNotIn("Winter2026", str(ctx.exception))

    def test_default_kinds(self):
        self.assertEqual(jf.issue_kind({"type": "bug"}, mine=True), "record")
        self.assertEqual(jf.issue_kind({"type": "bug"}, mine=False), "report")
        self.assertEqual(jf.issue_kind({"type": "task"}, mine=False), "handoff")
        self.assertEqual(jf.issue_kind({"kind": "report"}, mine=True), "report")
        with self.assertRaises(jf.FlowError):
            jf.issue_kind({"kind": "essay"}, mine=True)

    def test_a_report_without_images_that_names_code_gets_warnings(self):
        item = {"summary": "Invoice Total Ignores The Discount",
                "description": "Fix it in billing/invoice_total.py and InvoiceCard.tsx by reading the discount.",
                "attachments": ["docs/notes.md"]}
        warnings = jf.check_issue(item, "report")
        self.assertTrue(any("screenshot" in w for w in warnings))
        self.assertTrue(any("invoice_total.py" in w and "InvoiceCard.tsx" in w for w in warnings))

    def test_a_good_report_has_no_warnings(self):
        item = {"summary": "Invoice Total Ignores The Discount On The Billing Page",
                "description": "On Billing → Invoices the total ignores the customer discount.\n\n"
                               "To reproduce: log in as the test accountant, open invoice INV-1 of the demo "
                               "customer.\n\nExpected: 90.00. Actual: 100.00.",
                "attachments": ["shots/total.png"]}
        self.assertEqual(jf.check_issue(item, "report"), [])

    def test_long_descriptions_and_too_many_criteria_are_flagged(self):
        item = {"summary": "S", "description": "word " * 150, "acceptance": ["a", "b", "c", "d", "e", "f"]}
        warnings = jf.check_issue(item, "handoff")
        self.assertTrue(any("150 words" in w for w in warnings))
        self.assertTrue(any("6 acceptance criteria" in w for w in warnings))


# ---------------------------------------------------------------- HTTP retries

class Retries(unittest.TestCase):
    def setUp(self):
        with mock.patch.object(jf, "load_credentials", return_value={
                "JIRA_SITE": "https://example.atlassian.net", "JIRA_EMAIL": "a@b.c", "JIRA_API_TOKEN": "t"}):
            self.jira = jf.Jira()
        p = mock.patch.object(jf.time, "sleep")
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def ok(payload=b'{"ok": true}'):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = payload
        return resp

    def http_error(self, code, body=b"<html><title>Bad Gateway</title></html>"):
        err = urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(body))
        self.addCleanup(err.close)
        return err

    def test_read_is_retried_after_a_gateway_error(self):
        with mock.patch.object(jf.urllib.request, "urlopen", side_effect=[self.http_error(502), self.ok()]) as op:
            self.assertEqual(self.jira.get("/rest/api/3/myself"), {"ok": True})
        self.assertEqual(op.call_count, 2)

    def test_issue_create_is_not_repeated_after_a_gateway_error(self):
        with mock.patch.object(jf.urllib.request, "urlopen", side_effect=[self.http_error(502), self.ok()]) as op:
            with self.assertRaises(jf.FlowError) as ctx:
                self.jira.post("/rest/api/3/issue", {"fields": {}})
        self.assertEqual(op.call_count, 1)
        self.assertIn("Bad Gateway", str(ctx.exception))

    def test_write_is_retried_when_dns_failed(self):
        dns = urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed"))
        with mock.patch.object(jf.urllib.request, "urlopen", side_effect=[dns, self.ok()]) as op:
            self.jira.post("/rest/api/3/issue", {"fields": {}})
        self.assertEqual(op.call_count, 2)

    def test_bulkfetch_post_counts_as_a_read(self):
        with mock.patch.object(jf.urllib.request, "urlopen",
                               side_effect=[self.http_error(403), self.ok(b'{"issues": []}')]) as op:
            self.assertEqual(self.jira.bulk_issues(["ACME-1"], ["status"]), {})
        self.assertEqual(op.call_count, 2)


# ---------------------------------------------------------------- moving issues

class Moves(unittest.TestCase):
    def test_issues_only_move_forward(self):
        jira = FakeJira({"ACME-1": {"status": "Done", "assignee": "me-id", "summary": "a"},
                         "ACME-2": {"status": "In Progress", "assignee": "me-id", "summary": "b"}})
        lines = jf.apply_targets(jira, make_cfg(), {"ACME-1": "In Review", "ACME-2": "In Review"})
        self.assertEqual(lines, ["ACME-2: In Progress -> In Review"])
        self.assertEqual(jira.issues["ACME-1"]["status"], "Done")

    def test_sync_scope_mine_leaves_teammates_alone(self):
        jira = FakeJira({"ACME-1": {"status": "In Progress", "assignee": "someone", "summary": "a"}})
        self.assertEqual(jf.apply_targets(jira, make_cfg(), {"ACME-1": "Done"}), [])
        self.assertEqual(jf.apply_targets(jira, make_cfg(syncScope="all"), {"ACME-1": "Done"}),
                         ["ACME-1: In Progress -> Done"])

    def test_restricted_workflow_is_walked_one_column_at_a_time(self):
        allowed = {"In Progress": ["In Review"], "In Review": ["In QA"], "In QA": ["Done"]}
        jira = FakeJira({"ACME-1": {"status": "In Progress", "assignee": "me-id", "summary": "a"}}, allowed=allowed)
        self.assertEqual(jf.move(jira, make_cfg(), "ACME-1", "Done"), "ACME-1: In Progress -> Done")
        self.assertEqual(jira.issues["ACME-1"]["status"], "Done")

    def test_comment_on_move_quotes_the_commits_only_when_enabled(self):
        def issues():
            return {"ACME-1": {"status": "In Progress", "assignee": "me-id", "summary": "a"}}
        ev = {"ACME-1": [{"sha": "abcdef1234567", "subject": "fix: thing"}]}
        jira = FakeJira(issues())
        jf.apply_targets(jira, make_cfg(), {"ACME-1": "In QA"}, evidence=ev)
        self.assertEqual(jira.comments, [])
        jira = FakeJira(issues())
        jf.apply_targets(jira, make_cfg(commentOnMove=True), {"ACME-1": "In QA"}, evidence=ev)
        self.assertEqual(len(jira.comments), 1)
        self.assertIn("`staging`", jira.comments[0][1])
        self.assertIn("abcdef12", jira.comments[0][1])

    def test_dry_run_moves_nothing(self):
        jira = FakeJira({"ACME-1": {"status": "In Progress", "assignee": "me-id", "summary": "a"}})
        lines = jf.apply_targets(jira, make_cfg(), {"ACME-1": "Done"}, dry_run=True)
        self.assertIn("(dry run)", lines[0])
        self.assertEqual(jira.issues["ACME-1"]["status"], "In Progress")


# ---------------------------------------------------------------- git-backed commands

class GitCommands(GitRepo):
    def test_scan_commits_reads_subject_and_body(self):
        self.commit("feat: thing\n\nJira: ACME-5")
        commits = jf.scan_commits(self.repo, "-n", "1")
        self.assertEqual(commits[0]["subject"], "feat: thing")
        self.assertIn("ACME-5", commits[0]["body"])

    def test_furthest_branch_is_the_most_advanced_branch_holding_every_commit(self):
        sha = self.commit("feat: a")
        self.push("develop")
        self.push("staging", "develop")
        self.assertEqual(jf.furthest_branch(make_cfg(), self.repo, [sha]), ("staging", "In QA"))
        later = self.commit("feat: b")
        self.push("develop")
        self.assertEqual(jf.furthest_branch(make_cfg(), self.repo, [sha, later]), ("develop", "In Review"))

    def test_sync_follows_linked_commits_without_a_key(self):
        sha = self.commit("fix: no key here")
        self.push("develop")
        self.push("staging", "develop")
        jf.add_links(self.repo, [sha], ["ACME-9"])
        targets, evidence, _ = jf.collect_targets(make_cfg(), self.repo, 14)
        self.assertEqual(targets, {"ACME-9": "In QA"})
        self.assertEqual(evidence["ACME-9"][0]["sha"], sha)

    def test_a_reopened_issue_is_not_closed_again_by_the_commits_it_already_had(self):
        self.commit("fix: first attempt\n\nJira: ACME-7")
        for b in ("develop", "staging", "main"):
            self.push(b, "develop")
        jira = FakeJira({"ACME-7": {"status": "To Do", "assignee": "me-id", "summary": "a"}})
        jira.reopen("ACME-7", "In QA", "To Do", time.time() + 60)  # QA sent it back after the commit
        targets, evidence, options = jf.collect_targets(make_cfg(), self.repo, 14)
        lines = jf.apply_targets(jira, make_cfg(), targets, evidence=evidence, options=options)
        self.assertEqual(jira.issues["ACME-7"]["status"], "To Do")
        self.assertIn("ACME-7: left at To Do (reopened", lines[0])

    def test_after_a_reopen_only_new_commits_count(self):
        self.commit("fix: first attempt\n\nJira: ACME-7")
        for b in ("develop", "staging", "main"):
            self.push(b, "develop")
        reopened = time.time() + 60
        self.commit("fix: second attempt\n\nJira: ACME-7", when=reopened + 60)
        self.push("develop")
        jira = FakeJira({"ACME-7": {"status": "To Do", "assignee": "me-id", "summary": "a"}})
        jira.reopen("ACME-7", "In QA", "To Do", reopened)
        targets, evidence, options = jf.collect_targets(make_cfg(), self.repo, 14)
        self.assertEqual(targets["ACME-7"], "Done")  # without the check, main's old commit would win
        lines = jf.apply_targets(jira, make_cfg(), targets, evidence=evidence, options=options)
        self.assertEqual(lines, ["ACME-7: To Do -> In Review"])

    def test_an_issue_never_sent_back_moves_as_before(self):
        self.commit("feat: x\n\nJira: ACME-8")
        self.push("develop")
        self.push("staging", "develop")
        jira = FakeJira({"ACME-8": {"status": "In Progress", "assignee": "me-id", "summary": "a"}})
        targets, evidence, options = jf.collect_targets(make_cfg(), self.repo, 14)
        self.assertEqual(jf.apply_targets(jira, make_cfg(), targets, evidence=evidence, options=options),
                         ["ACME-8: In Progress -> In QA"])

    def test_create_puts_only_this_repos_issues_in_the_trailer(self):
        self.write_cfg(repoSurfaces=["backend"])
        spec = self.tmp / "spec.json"
        spec.write_text(json.dumps({"issues": [
            {"ref": "be", "surface": "backend", "summary": "Api Change", "description": "x"},
            {"ref": "web", "surface": "web", "summary": "Page Change", "description": "y"},
        ]}), encoding="utf-8")
        jira = FakeJira()
        with mock.patch.object(jf, "make_jira", return_value=jira):
            result = json.loads(run_cmd(jf.cmd_create, spec=str(spec), dry_run=False, commits=None))
        keys = {i["surface"]: i["key"] for i in result["issues"]}
        self.assertEqual(result["commitTrailer"], f"Jira: {keys['backend']}")
        self.assertEqual(result["trailersForOtherRepos"], {"web": f"Jira: {keys['web']}"})
        self.assertEqual(jira.issues[keys["web"]]["summary"], "[Web] Page Change")
        self.assertEqual(jira.issues[keys["backend"]]["status"], "In Progress")

    def test_create_with_pushed_commits_starts_where_they_are_and_tracks_them(self):
        self.write_cfg()
        sha = self.commit("fix: shipped before the issue existed")
        self.push("develop")
        self.push("staging", "develop")
        spec = self.tmp / "spec.json"
        spec.write_text(json.dumps([{"surface": "backend", "summary": "Shipped Fix"}]), encoding="utf-8")
        jira = FakeJira()
        with mock.patch.object(jf, "make_jira", return_value=jira):
            dry = json.loads(run_cmd(jf.cmd_create, spec=str(spec), dry_run=True, commits=sha))
            self.assertEqual(dry["issues"][0]["status"], "In QA")
            self.assertEqual(dry["commits"], {"count": 1, "reached": "staging"})
            result = json.loads(run_cmd(jf.cmd_create, spec=str(spec), dry_run=False, commits=sha))
        key = result["issues"][0]["key"]
        self.assertEqual(jira.issues[key]["status"], "In QA")
        self.assertEqual(jf.load_links(self.repo), {sha: [key]})

    def test_create_dry_run_shows_kind_and_warnings_and_refuses_secrets(self):
        self.write_cfg()
        spec = self.tmp / "spec.json"
        spec.write_text(json.dumps([{"surface": "web", "type": "bug", "assignee": "owner",
                                     "summary": "Totals Ignore Discounts", "description": "Totals are wrong."}]),
                        encoding="utf-8")
        with mock.patch.object(jf, "make_jira", return_value=FakeJira()):
            dry = json.loads(run_cmd(jf.cmd_create, spec=str(spec), dry_run=True, commits=None))
        self.assertEqual(dry["issues"][0]["kind"], "report")
        self.assertTrue(any("screenshot" in w for w in dry["issues"][0]["warnings"]))
        handoff = self.repo / "handoff.md"
        handoff.write_text("Log in with password: Winter2026!", encoding="utf-8")
        spec.write_text(json.dumps([{"surface": "web", "assignee": "owner", "summary": "New Page",
                                     "description": "Follow the attached handoff.md.",
                                     "attachments": ["handoff.md"]}]), encoding="utf-8")
        with mock.patch.object(jf, "make_jira", return_value=FakeJira()), self.assertRaises(jf.FlowError):
            run_cmd(jf.cmd_create, spec=str(spec), dry_run=True, commits=None)

    def test_comment_refuses_a_secret(self):
        self.write_cfg()
        jira = FakeJira()
        with mock.patch.object(jf, "make_jira", return_value=jira), self.assertRaises(jf.FlowError):
            run_cmd(jf.cmd_comment, key="ACME-1", text="try password: Winter2026!", file=None)
        self.assertEqual(jira.comments, [])

    def run_ensure_hook(self, command, cwd):
        payload = json.dumps({"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}})
        with mock.patch.object(sys, "stdin", io.StringIO(payload)):
            run_cmd(jf.cmd_ensure_hook)

    def hook_text(self):
        hook = jf.hooks_dir(self.repo) / "pre-push"
        return hook.read_text(encoding="utf-8") if hook.exists() else ""

    def test_ensure_hook_puts_back_a_hook_another_tool_replaced(self):
        self.write_cfg()
        hdir = jf.hooks_dir(self.repo)
        hdir.mkdir(parents=True, exist_ok=True)
        (hdir / "pre-push").write_text("#!/bin/sh\n# written by another hook manager\n", encoding="utf-8")
        self.run_ensure_hook("git status", self.repo)
        self.assertNotIn(jf.HOOK_MARKER, self.hook_text())  # not a push: untouched
        self.run_ensure_hook(f'cd "{self.repo}" && git push origin develop', self.tmp)
        self.assertIn(jf.HOOK_MARKER, self.hook_text())
        self.assertIn("another hook manager", (hdir / "pre-push.local").read_text(encoding="utf-8"))

    def test_ensure_hook_ignores_repos_without_a_config(self):
        self.run_ensure_hook("git push", self.repo)
        self.assertNotIn(jf.HOOK_MARKER, self.hook_text())

    def test_ensure_hook_reads_git_dash_c(self):
        self.write_cfg()
        self.run_ensure_hook(f"git -C {self.repo.as_posix()} push", self.tmp)
        self.assertIn(jf.HOOK_MARKER, self.hook_text())

    def test_create_rejects_an_unknown_surface(self):
        self.write_cfg()
        spec = self.tmp / "spec.json"
        spec.write_text(json.dumps([{"surface": "mobile", "summary": "X"}]), encoding="utf-8")
        with mock.patch.object(jf, "make_jira", return_value=FakeJira()), self.assertRaises(jf.FlowError):
            run_cmd(jf.cmd_create, spec=str(spec), dry_run=True, commits=None)

    def test_track_links_commits_and_moves_the_issue(self):
        self.write_cfg()
        sha = self.commit("fix: forgot the key")
        self.push("develop")
        jira = FakeJira({"ACME-3": {"status": "In Progress", "assignee": "me-id", "summary": "a"}})
        with mock.patch.object(jf, "make_jira", return_value=jira):
            text = run_cmd(jf.cmd_track, keys=["acme-3"], commits=sha, dry_run=False, no_fetch=True)
        self.assertIn("ACME-3: In Progress -> In Review", text)
        self.assertEqual(jf.load_links(self.repo), {sha: ["ACME-3"]})

    def test_release_notes_lists_issues_and_unkeyed_commits_between_staging_and_main(self):
        self.write_cfg()
        self.commit("feat: one\n\nJira: ACME-11")
        self.commit("chore: housekeeping")
        self.push("develop")
        self.push("staging", "develop")
        jira = FakeJira({"ACME-11": {"status": "In QA", "assignee": "me-id", "summary": "[BE] One"}})
        with mock.patch.object(jf, "make_jira", return_value=jira):
            notes = json.loads(run_cmd(jf.cmd_release_notes, range=None, no_fetch=True))
        self.assertEqual(notes["range"], "origin/main..origin/staging")
        self.assertEqual([i["key"] for i in notes["issues"]], ["ACME-11"])
        self.assertEqual(notes["issues"][0]["surface"], "backend")
        self.assertEqual(len(notes["commitsWithoutIssue"]), 1)

    def test_update_keeps_the_surface_prefix_and_replaces_same_name_attachments(self):
        self.write_cfg()
        doc = self.repo / "handoff.md"
        doc.write_text("# handoff", encoding="utf-8")
        jira = FakeJira({"ACME-4": {"status": "To Do", "assignee": "x", "summary": "[Web] Old Title",
                                    "attachment": [{"id": "55", "filename": "handoff.md"}]}})
        spec = self.tmp / "u.json"
        spec.write_text(json.dumps({"summary": "New Title", "attachments": ["handoff.md"]}), encoding="utf-8")
        with mock.patch.object(jf, "make_jira", return_value=jira):
            dry = json.loads(run_cmd(jf.cmd_update, key="ACME-4", spec=str(spec), dry_run=True))
            self.assertEqual(dry["changes"], ["summary: [Web] Old Title -> [Web] New Title",
                                              "attachment handoff.md: replace"])
            run_cmd(jf.cmd_update, key="ACME-4", spec=str(spec), dry_run=False)
        self.assertIn(("PUT", "/rest/api/3/issue/ACME-4", {"fields": {"summary": "[Web] New Title"}}), jira.calls)
        self.assertIn(("ATTACH", "ACME-4", "handoff.md"), jira.calls)
        self.assertIn(("DELETE", "/rest/api/3/attachment/55"), jira.calls)

    def test_init_from_another_repo_scopes_the_surfaces(self):
        source = self.tmp / "other.json"
        source.write_text(json.dumps(make_cfg(repoSurfaces=["backend"])), encoding="utf-8")
        with mock.patch.object(jf, "install_hook", return_value="(hook)"):
            with self.assertRaises(jf.FlowError):
                run_cmd(jf.cmd_init, config=None, from_=str(source), surfaces=None, local=True)
            text = run_cmd(jf.cmd_init, config=None, from_=str(source), surfaces="web", local=True)
        written = json.loads((self.repo / ".claude" / "jira-flow.json").read_text(encoding="utf-8"))
        self.assertEqual(written["repoSurfaces"], ["web"])
        self.assertIn("surfaces in this repo: web", text)

    def test_wait_prints_this_repos_recent_activity(self):
        jf.log(f"push {self.repo.name}: ACME-1: In Progress -> In Review")
        jf.log("push another-repo: ACME-2: In Progress -> In Review")
        text = run_cmd(jf.cmd_wait, timeout=1, recent=60)
        self.assertIn("ACME-1", text)
        self.assertNotIn("ACME-2", text)

    def test_wait_returns_once_the_pending_job_is_gone(self):
        job = self.home / "pending-test.json"
        job.write_text(json.dumps({"root": str(self.repo)}), encoding="utf-8")
        start = time.time()
        with mock.patch.object(jf.time, "sleep", side_effect=lambda s: job.unlink(missing_ok=True)):
            text = run_cmd(jf.cmd_wait, timeout=30, recent=60)
        self.assertLess(time.time() - start, 5)
        self.assertNotIn("still settling", text)


if __name__ == "__main__":
    unittest.main()

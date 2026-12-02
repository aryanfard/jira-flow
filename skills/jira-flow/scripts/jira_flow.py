#!/usr/bin/env python3
"""jira-flow: keep Jira issues in step with the git branches your work reaches.

Standard library only. Works on Windows, macOS and Linux.

Per-user credentials : ~/.claude/jira/credentials.env  (JIRA_SITE, JIRA_EMAIL, JIRA_API_TOKEN)
Per-repo config      : <repo>/.claude/jira-flow.json   (written by `init`)

Run `jira_flow.py --help` for the command list.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter, defaultdict
from pathlib import Path

VERSION = "0.3.2"
HOME = Path(os.environ.get("JIRA_FLOW_HOME") or Path.home() / ".claude" / "jira")
CONFIG_REL = Path(".claude") / "jira-flow.json"
LOG_FILE = HOME / "jira-flow.log"
SHIM = HOME / "bin" / "jira_flow.py"
HOOK_MARKER = "# managed-by: jira-flow"
ZERO_SHA = "0" * 40
# In the git common dir: commit sha -> issue keys, for work that was pushed before its issue existed.
LINKS_FILE = "jira-flow-links.json"
RETRY_DELAYS = (2, 5)

# Long-lived branch names in the order work usually travels through them.
PIPELINE_ORDER = [
    "develop", "development", "dev", "integration", "qa", "test", "testing",
    "staging", "stage", "uat", "preprod", "pre-production",
]
PRODUCTION_NAMES = ["main", "master", "production", "prod"]


class FlowError(Exception):
    pass


# ---------------------------------------------------------------- utilities

def log(msg: str) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {msg}\n")


def out(obj) -> None:
    if isinstance(obj, str):
        print(obj)
    else:
        print(json.dumps(obj, indent=2, ensure_ascii=False))


def norm(s: str | None) -> str:
    return (s or "").strip().casefold()


# ---------------------------------------------------------------- git

def git(*args: str, cwd: Path | None = None, check: bool = True, timeout: int = 60, stdin: str | None = None) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, input=stdin, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise FlowError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout.strip() if proc.returncode == 0 else ""


def git_ok(*args: str, cwd: Path | None = None) -> bool:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=60).returncode == 0


def repo_root(cwd: Path | None = None) -> Path | None:
    try:
        top = git("rev-parse", "--show-toplevel", cwd=cwd)
    except (FlowError, FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return Path(top) if top else None


def hooks_dir(root: Path) -> Path:
    custom = git("config", "core.hooksPath", cwd=root, check=False)
    if custom:
        p = Path(custom)
        return p if p.is_absolute() else root / p
    common = Path(git("rev-parse", "--git-common-dir", cwd=root))
    if not common.is_absolute():
        common = root / common
    return common / "hooks"


def remote_branches(root: Path, remote: str) -> list[str]:
    raw = git("for-each-ref", "--format=%(refname:short)", f"refs/remotes/{remote}", cwd=root, check=False)
    names = []
    for line in raw.splitlines():
        name = line.split("/", 1)[1] if "/" in line else line
        if name and name != "HEAD":
            names.append(name)
    return names


def default_branch(root: Path, remote: str) -> str | None:
    ref = git("symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD", cwd=root, check=False)
    return ref.split("/", 1)[1] if "/" in ref else None


# ---------------------------------------------------------------- credentials & http

def _read_env(path: Path) -> dict:
    env = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def load_credentials(site: str | None = None) -> dict:
    """Env vars win; otherwise credentials.<host>.env for the requested site, then credentials.env."""
    candidates = []
    if site:
        host = urllib.parse.urlparse(site).netloc or site
        candidates.append(HOME / f"credentials.{host}.env")
    candidates.append(HOME / "credentials.env")
    env: dict = {}
    for path in candidates:
        env = _read_env(path)
        if env and (not site or norm(env.get("JIRA_SITE", "")).rstrip("/") == norm(site).rstrip("/")):
            break
    for key in ("JIRA_SITE", "JIRA_EMAIL", "JIRA_API_TOKEN"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    missing = [k for k in ("JIRA_SITE", "JIRA_EMAIL", "JIRA_API_TOKEN") if not env.get(k)]
    if missing:
        raise FlowError(
            f"Missing Jira credentials ({', '.join(missing)}). Create an API token at "
            "https://id.atlassian.com/manage-profile/security/api-tokens and put JIRA_SITE, "
            f"JIRA_EMAIL and JIRA_API_TOKEN in {HOME / 'credentials.env'} (never paste the token into chat)."
        )
    if site and norm(env["JIRA_SITE"]).rstrip("/") != norm(site).rstrip("/"):
        host = urllib.parse.urlparse(site).netloc or site
        raise FlowError(f"No credentials for {site}. Add them to {HOME / f'credentials.{host}.env'}.")
    env["JIRA_SITE"] = env["JIRA_SITE"].rstrip("/")
    return env


def _is_html(text: str) -> bool:
    return text.lstrip()[:15].lower().startswith(("<!doctype", "<html"))


def is_transient_http(code: int, text: str) -> bool:
    """Gateway errors, and the HTML 403 a CDN in front of Jira returns while it is unhappy."""
    return code in (502, 503, 504) or (code == 403 and _is_html(text))


def never_connected(err: urllib.error.URLError) -> bool:
    """True when the request cannot have reached Jira (DNS failure, refused connection)."""
    return isinstance(getattr(err, "reason", None), (socket.gaierror, ConnectionRefusedError))


def http_error_detail(code: int, text: str) -> str:
    if code == 401:
        return "authentication failed - check JIRA_EMAIL / JIRA_API_TOKEN (tokens expire)"
    if _is_html(text):
        m = re.search(r"<title>(.*?)</title>", text, re.I | re.S)
        return f"HTML error page from a proxy or CDN ({m.group(1).strip() if m else 'no title'})"
    try:
        parsed = json.loads(text)
        msgs = parsed.get("errorMessages", []) + [f"{k}: {v}" for k, v in (parsed.get("errors") or {}).items()]
        text = "; ".join(msgs) or text
    except (ValueError, AttributeError):
        pass
    return text[:400]


class Jira:
    def __init__(self, site: str | None = None):
        cred = load_credentials(site)
        self.site = cred["JIRA_SITE"]
        token = base64.b64encode(f"{cred['JIRA_EMAIL']}:{cred['JIRA_API_TOKEN']}".encode()).decode()
        self.auth = f"Basic {token}"
        self._me = None

    def request(self, method: str, path: str, body=None, raw: bytes | None = None,
                headers: dict | None = None, timeout: int = 30, parse: bool = True):
        url = path if path.startswith("http") else self.site + path
        hdrs = {"Authorization": self.auth, "Accept": "application/json"}
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        # A read can always be repeated. A write is repeated only when Jira cannot have acted on it
        # (429, or a connection that never opened), so a retry never creates a second issue.
        safe = method in ("GET", "PUT", "DELETE") or path.endswith(("/bulkfetch", "/search/jql"))
        for attempt in range(3):
            last = attempt == 2
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    payload = resp.read()
                    if not parse:
                        return payload
                    return json.loads(payload) if payload else None
            except urllib.error.HTTPError as err:
                text = err.read().decode("utf-8", "replace")
                if not last and (err.code == 429 or (safe and is_transient_http(err.code, text))):
                    time.sleep(float(err.headers.get("Retry-After") or RETRY_DELAYS[attempt]))
                    continue
                raise FlowError(f"{method} {path} -> HTTP {err.code}: {http_error_detail(err.code, text)}") from None
            except urllib.error.URLError as err:
                if not last and (safe or never_connected(err)):
                    time.sleep(RETRY_DELAYS[attempt])
                    continue
                raise FlowError(f"{method} {path}: {err.reason}") from None
            except TimeoutError:
                if not last and safe:
                    time.sleep(RETRY_DELAYS[attempt])
                    continue
                raise FlowError(f"{method} {path}: timed out") from None

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body=body, **kw)

    def put(self, path, body=None, **kw):
        return self.request("PUT", path, body=body, **kw)

    def delete(self, path, **kw):
        return self.request("DELETE", path, **kw)

    def comment(self, key: str, text: str) -> None:
        self.post(f"/rest/api/3/issue/{key}/comment", {"body": to_adf(text, None)})

    @property
    def me(self) -> dict:
        if self._me is None:
            self._me = self.get("/rest/api/3/myself")
        return self._me

    def search(self, jql: str, fields: list[str], limit: int = 50) -> list[dict]:
        q = urllib.parse.urlencode({"jql": jql, "maxResults": limit, "fields": ",".join(fields)})
        return (self.get(f"/rest/api/3/search/jql?{q}") or {}).get("issues", [])

    def bulk_issues(self, keys: list[str], fields: list[str]) -> dict[str, dict]:
        found: dict[str, dict] = {}
        for i in range(0, len(keys), 100):
            res = self.post("/rest/api/3/issue/bulkfetch", {"issueIdsOrKeys": keys[i:i + 100], "fields": fields}) or {}
            for issue in res.get("issues", []):
                found[issue["key"]] = issue
        return found

    def attach(self, key: str, path: Path) -> None:
        boundary = uuid.uuid4().hex
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
                f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")
        body = head + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        self.request("POST", f"/rest/api/3/issue/{key}/attachments", raw=body, timeout=120, headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}", "X-Atlassian-Token": "no-check"})

    def find_user(self, query: str) -> dict:
        users = [u for u in (self.get(f"/rest/api/3/user/search?query={urllib.parse.quote(query)}") or [])
                 if u.get("accountType") == "atlassian" and u.get("active", True)]
        exact = [u for u in users if norm(u.get("displayName")) == norm(query)]
        pick = exact or users
        if len(pick) != 1:
            names = ", ".join(u.get("displayName", "?") for u in users) or "nobody"
            raise FlowError(f"User '{query}' is ambiguous or unknown (matches: {names}). Use the accountId.")
        return pick[0]

    def replace_attachments(self, key: str, files: list[Path], existing: list[dict]) -> list[str]:
        """Upload `files`; then remove older attachments with the same file name."""
        lines = []
        for f in files:
            old = [a["id"] for a in existing if a.get("filename") == f.name]
            self.attach(key, f)
            for att_id in old:
                self.delete(f"/rest/api/3/attachment/{att_id}")
            lines.append(f"{f.name}: {'replaced' if old else 'added'}")
        return lines


def make_jira(site: str | None = None) -> Jira:
    """Every command gets its client here, so tests can swap in a fake."""
    return Jira(site)


# ---------------------------------------------------------------- config

def config_path(root: Path) -> Path:
    return root / CONFIG_REL


def load_config(root: Path | None = None, required: bool = True) -> dict | None:
    root = root or repo_root()
    if root is None:
        if required:
            raise FlowError("Not inside a git repository.")
        return None
    path = Path(os.environ["JIRA_FLOW_CONFIG"]) if os.environ.get("JIRA_FLOW_CONFIG") else config_path(root)
    if not path.is_file():
        if required:
            raise FlowError(f"No jira-flow config at {path}. Run setup first (discover, then init).")
        return None
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg["_root"] = str(root)
    return cfg


def validate_config(cfg: dict) -> list[str]:
    problems = []
    for key in ("site", "project", "columns", "branches", "statuses"):
        if key not in cfg:
            problems.append(f"missing '{key}'")
    if problems:
        return problems
    for name in cfg.get("repoSurfaces") or []:
        if name not in (cfg.get("surfaces") or {}):
            problems.append(f"repoSurfaces names '{name}', which is not in surfaces")
    known = {norm(s) for col in cfg["columns"] for s in col.get("statuses", [])}
    for branch, status in cfg["branches"].items():
        if norm(status) not in known:
            problems.append(f"branch '{branch}' maps to '{status}', which is not on the board")
    for role in ("start", "handoff"):
        if norm(cfg["statuses"].get(role)) not in known:
            problems.append(f"statuses.{role} '{cfg['statuses'].get(role)}' is not on the board")
    return problems


def rank_of(cfg: dict, status: str | None) -> int | None:
    for i, col in enumerate(cfg["columns"]):
        if norm(status) in {norm(s) for s in col.get("statuses", [])}:
            return i
    return None


def key_regex(cfg: dict) -> re.Pattern:
    return re.compile(rf"\b{re.escape(cfg['project'])}-\d+\b")


def is_local_surface(cfg: dict, surface: str | None) -> bool:
    """Whether a surface's code lives in this repo. Without `repoSurfaces`, every surface does."""
    scoped = cfg.get("repoSurfaces")
    return not scoped or not surface or surface in scoped


def surface_of_summary(cfg: dict, summary: str) -> str | None:
    for name, surface in (cfg.get("surfaces") or {}).items():
        prefix = surface.get("titlePrefix")
        if prefix and (summary or "").startswith(prefix):
            return name
    return None


def branch_for_status(cfg: dict, status: str) -> str | None:
    return next((b for b, s in cfg["branches"].items() if norm(s) == norm(status)), None)


# ---------------------------------------------------------------- commits & links

def scan_commits(root: Path, *revs: str, limit: int | None = None) -> list[dict]:
    """Commits selected by `git log <revs>` as {sha, time (committer, epoch seconds), subject, body}."""
    args = ["log", "--format=%H%x1f%ct%x1f%s%x1f%B%x1e"]
    if limit:
        args += ["-n", str(limit)]
    raw = git(*args, *revs, cwd=root, check=False)
    commits = []
    for rec in raw.split("\x1e"):
        parts = rec.strip("\r\n").split("\x1f")
        if len(parts) >= 4 and parts[0].strip():
            commits.append({"sha": parts[0].strip(), "time": int(parts[1] or 0), "subject": parts[2], "body": parts[3]})
    return commits


def links_path(root: Path) -> Path:
    common = Path(git("rev-parse", "--git-common-dir", cwd=root))
    return (common if common.is_absolute() else root / common) / LINKS_FILE


def load_links(root: Path) -> dict[str, list[str]]:
    try:
        path = links_path(root)
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (FlowError, OSError, ValueError):
        return {}


def add_links(root: Path, shas: list[str], keys: list[str]) -> None:
    links = load_links(root)
    for sha in shas:
        links[sha] = sorted(set(links.get(sha, [])) | set(keys))
    links_path(root).write_text(json.dumps(links, indent=1) + "\n", encoding="utf-8")


def keys_in_commits(cfg: dict, commits: list[dict], links: dict | None = None) -> dict[str, list[dict]]:
    """Issue key -> the commits that carry it, in the message or through a recorded link."""
    rx, links = key_regex(cfg), links or {}
    found: dict[str, list[dict]] = defaultdict(list)
    for c in commits:
        for key in sorted(set(rx.findall(c["body"] or c["subject"])) | set(links.get(c["sha"], []))):
            found[key].append(c)
    return dict(found)


def resolve_commits(root: Path, spec: str) -> list[str]:
    """`A..B` (a range) or `sha[,sha...]` -> full shas."""
    if ".." in spec:
        shas = git("rev-list", spec, cwd=root).split()
    else:
        shas = [git("rev-parse", "--verify", f"{s.strip()}^{{commit}}", cwd=root) for s in spec.split(",") if s.strip()]
    if not shas:
        raise FlowError(f"No commits in '{spec}'.")
    return shas


def furthest_branch(cfg: dict, root: Path, shas: list[str]) -> tuple[str, str] | None:
    """The mapped branch furthest along the board that already contains every one of `shas`."""
    remote, best = cfg.get("remote", "origin"), None
    for branch, status in cfg["branches"].items():
        ref = f"refs/remotes/{remote}/{branch}"
        if not git("rev-parse", "--verify", "--quiet", ref, cwd=root, check=False):
            continue
        if all(git_ok("merge-base", "--is-ancestor", sha, ref, cwd=root) for sha in shas):
            if best is None or (rank_of(cfg, status) or 0) > (rank_of(cfg, best[1]) or 0):
                best = (branch, status)
    return best


# ---------------------------------------------------------------- transitions

def move(jira: Jira, cfg: dict, key: str, target: str, force: bool = False, current: str | None = None) -> str:
    """Move an issue toward `target`. Never moves backwards unless force=True."""
    if current is None:
        current = jira.get(f"/rest/api/3/issue/{key}?fields=status")["fields"]["status"]["name"]
    t_rank, c_rank = rank_of(cfg, target), rank_of(cfg, current)
    if t_rank is None:
        raise FlowError(f"'{target}' is not a column on the configured board.")
    if norm(current) == norm(target):
        return f"{key}: already {current}"
    if not force and c_rank is not None and c_rank >= t_rank:
        return f"{key}: left at {current} (already at or past {target})"
    start = current
    for _ in range(8):
        options = jira.get(f"/rest/api/3/issue/{key}/transitions").get("transitions", [])
        direct = [t for t in options if norm(t["to"]["name"]) == norm(target)]
        if direct:
            jira.post(f"/rest/api/3/issue/{key}/transitions", {"transition": {"id": direct[0]["id"]}})
            return f"{key}: {start} -> {target}"
        # Restricted workflow: step through the furthest column that does not overshoot.
        cur_rank = rank_of(cfg, current)
        steps = [(rank_of(cfg, t["to"]["name"]), t) for t in options]
        steps = [(r, t) for r, t in steps if r is not None and r <= t_rank and (cur_rank is None or r > cur_rank)]
        if not steps:
            raise FlowError(f"{key}: no transition path from {current} to {target}")
        _, step = max(steps, key=lambda x: x[0])
        jira.post(f"/rest/api/3/issue/{key}/transitions", {"transition": {"id": step["id"]}})
        current = step["to"]["name"]
    raise FlowError(f"{key}: gave up walking the workflow toward {target}")


def move_comment(cfg: dict, status: str, commits: list[dict] | None) -> str:
    branch = branch_for_status(cfg, status)
    head = f"Reached `{branch}`, moved to **{status}**." if branch else f"Moved to **{status}**."
    if not commits:
        return head
    return head + "\n\n" + "\n".join(f"- `{c['sha'][:8]}` {c['subject']}" for c in commits[:10])


def _jira_time(stamp: str) -> float:
    return dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()


def last_reopen(jira: Jira, cfg: dict, key: str) -> tuple[float, str] | None:
    """When the issue was last moved to an earlier column (someone reopened it), as (epoch, ISO), or None."""
    path = f"/rest/api/3/issue/{key}/changelog"
    page = jira.get(f"{path}?startAt=0&maxResults=100") or {}
    total = page.get("total") or 0
    if total > 100:  # the endpoint lists oldest first; read the newest page
        page = jira.get(f"{path}?startAt={total - 100}&maxResults=100") or {}
    for entry in reversed(page.get("values") or []):
        for item in entry.get("items") or []:
            if item.get("field") != "status":
                continue
            before, after = rank_of(cfg, item.get("fromString")), rank_of(cfg, item.get("toString"))
            if before is not None and after is not None and after < before:
                return _jira_time(entry["created"]), entry["created"]
    return None


def apply_targets(jira: Jira, cfg: dict, targets: dict[str, str], dry_run: bool = False,
                  evidence: dict[str, list[dict]] | None = None,
                  options: dict[str, list[tuple[str, list[dict]]]] | None = None) -> list[str]:
    """targets: issue key -> desired status. Respects forward-only and syncScope.
    evidence: issue key -> commits that carried it, quoted in the comment when `commentOnMove` is on.
    options: issue key -> (status, commits) for every mapped branch holding the key. When given, a
    branch counts only if it has a commit made after the issue was last reopened, so commits that
    were already there when someone sent the issue back cannot close it again."""
    dry_run = dry_run or os.environ.get("JIRA_FLOW_DRY_RUN") == "1"
    if not targets:
        return []
    issues = jira.bulk_issues(sorted(targets), ["status", "assignee", "summary"])
    mine_only = cfg.get("syncScope", "mine") == "mine"
    me = jira.me["accountId"] if mine_only else None
    lines = []
    for key in sorted(targets):
        issue = issues.get(key)
        if not issue:
            continue
        fields = issue["fields"]
        if mine_only and (fields.get("assignee") or {}).get("accountId") != me:
            continue
        current = fields["status"]["name"]
        target, commits = targets[key], (evidence or {}).get(key)
        c_rank, t_rank = rank_of(cfg, current), rank_of(cfg, target)
        if c_rank is not None and t_rank is not None and c_rank >= t_rank:
            continue
        if options and key in options:
            try:
                reopened = last_reopen(jira, cfg, key)
            except FlowError as err:
                lines.append(f"{key}: FAILED reading its history ({err})")
                continue
            if reopened:
                usable = [(s, cs) for s, cs in options[key]
                          if any((c.get("time") or 0) > reopened[0] for c in cs)
                          and (rank_of(cfg, s) or 0) > (c_rank if c_rank is not None else -1)]
                if not usable:
                    lines.append(f"{key}: left at {current} (reopened {reopened[1][:10]}; "
                                 "no commit since then has reached a further branch)")
                    continue
                target, commits = max(usable, key=lambda o: rank_of(cfg, o[0]) or 0)
        if dry_run:
            lines.append(f"{key}: {current} -> {target} (dry run)  {fields.get('summary', '')[:60]}")
            continue
        try:
            line = move(jira, cfg, key, target, current=current)
        except FlowError as err:
            lines.append(f"{key}: FAILED {err}")
            continue
        lines.append(line)
        if cfg.get("commentOnMove") and " -> " in line:
            try:
                jira.comment(key, move_comment(cfg, target, commits))
            except FlowError as err:
                lines.append(f"{key}: comment FAILED {err}")
    return lines


# ---------------------------------------------------------------- description -> ADF

_INLINE = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`)")


def _inline(text: str) -> list[dict]:
    nodes = []
    for part in _INLINE.split(text):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**"):
            nodes.append({"type": "text", "text": part[2:-2], "marks": [{"type": "strong"}]})
        elif part.startswith("`") and part.endswith("`"):
            nodes.append({"type": "text", "text": part[1:-1], "marks": [{"type": "code"}]})
        else:
            nodes.append({"type": "text", "text": part})
    return nodes


def _bullets(items: list[str]) -> dict:
    return {"type": "bulletList", "content": [
        {"type": "listItem", "content": [{"type": "paragraph", "content": _inline(i)}]} for i in items]}


def to_adf(description: str, acceptance: list[str] | None) -> dict:
    blocks = []
    for chunk in re.split(r"\n\s*\n", (description or "").strip()):
        lines = [l.rstrip() for l in chunk.strip().splitlines() if l.strip()]
        if not lines:
            continue
        if all(re.match(r"^\s*[-*] ", l) for l in lines):
            blocks.append(_bullets([re.sub(r"^\s*[-*] ", "", l) for l in lines]))
        else:
            blocks.append({"type": "paragraph", "content": _inline(" ".join(l.strip() for l in lines))})
    if acceptance:
        blocks.append({"type": "paragraph", "content": [
            {"type": "text", "text": "Acceptance Criteria:", "marks": [{"type": "strong"}]}]})
        blocks.append(_bullets(acceptance))
    return {"type": "doc", "version": 1, "content": blocks}


# ---------------------------------------------------------------- issue checks

KINDS = ("report", "handoff", "record")
MAX_WORDS = 120
MAX_ACCEPTANCE = {"report": 3, "handoff": 5, "record": 5}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
TEXT_EXT = {".md", ".txt", ".json", ".yaml", ".yml", ".csv"}
# A labelled secret: `password: x`, `"api_key": "x"`, `رمز: x`. Placeholders such as `password: string` pass.
_LABELLED = [
    re.compile(r"(?i)\b(?:password|passwd|pwd|secret|token|api[_ -]?key|access[_ -]?key)\b[\"']?\s*[:=]\s*[\"'`]?([^\s\"'`,;|)]+)"),
    re.compile(r"(?:رمز(?:\s*عبور)?|گذرواژه)\s*[:=]\s*([^\s,;]+)"),
]
_PLACEHOLDERS = {"string", "str", "number", "int", "integer", "bool", "boolean", "true", "false", "null", "none",
                 "required", "optional", "redacted", "hidden", "...", "…", "xxx", "n/a", "-", "—", "see", "in"}
# Known token shapes, credentials inside a URL, and an account email followed by a bare password line.
_SHAPES = [
    re.compile(r"\b(?:ATATT[A-Za-z0-9_\-=]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"
               r"|sk-[A-Za-z0-9_\-]{20,}|AKIA[0-9A-Z]{16}|xox[abpr]-[A-Za-z0-9-]{10,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,})"),
    re.compile(r"(?i)https?://[^\s/:@]+:[^\s/@]+@"),
    re.compile(r"(?i)https?://\S*[?&](?:token|key|sig|signature|access_token|api_key)=[^\s&]{8,}"),
    re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+[ \t]*\r?\n[ \t]*(?=[^\s]*\d)(?=[^\s]*[A-Za-z])[^\s@/]{6,40}[ \t]*(?:\r?\n|$)"),
]
CODE_REF = re.compile(r"\b[\w.-]+\.(?:py|tsx?|jsx?|vue|svelte|java|kt|swift|go|rb|php|cs|rs|dart|scss)\b")


def find_secret(text: str) -> str | None:
    """A short description of the first thing in `text` that looks like a secret (never the secret itself)."""
    text = text or ""
    for rx in _LABELLED:
        for m in rx.finditer(text):
            value = m.group(1).strip().lower()
            if value in _PLACEHOLDERS or value[:1] in "<{[$*" or len(value) < 4:
                continue
            label = re.split(r"[:=\"']", m.group(0))[0].strip()[:20]
            return f"a value after '{label}'"
    for rx in _SHAPES:
        if rx.search(text):
            return "a token, a credential in a link, or a password under an account email"
    return None


def refuse_secrets(where: str, *texts: str) -> None:
    for text in texts:
        what = find_secret(text)
        if what:
            raise FlowError(f"{where} contains what looks like a secret ({what}). Remove it: name the account "
                            "and where its password is kept instead.")


def refuse_secret_files(files: list[Path]) -> None:
    for f in files:
        if f.suffix.lower() in TEXT_EXT:
            refuse_secrets(f"Attachment {f.name}", f.read_text(encoding="utf-8", errors="replace"))


def issue_kind(item: dict, mine: bool) -> str:
    kind = item.get("kind")
    if kind:
        if kind not in KINDS:
            raise FlowError(f"Unknown kind '{kind}'. Use one of: {', '.join(KINDS)}.")
        return kind
    if mine:
        return "record"
    return "report" if norm(item.get("type")) == "bug" else "handoff"


def check_issue(item: dict, kind: str | None) -> list[str]:
    """Raise on anything that looks like a secret; return warnings where the issue breaks the writing rules."""
    acceptance = list(item.get("acceptance") or [])
    refuse_secrets("The issue", item.get("summary", ""), item.get("description", ""), *acceptance)
    warnings = []
    if len(item.get("summary", "")) > 90:
        warnings.append(f"summary has {len(item['summary'])} characters; keep it under ~80")
    words = len((item.get("description") or "").split())
    if words > MAX_WORDS:
        warnings.append(f"description has {words} words; keep it under {MAX_WORDS} and move detail to an attached md")
    if kind and len(acceptance) > MAX_ACCEPTANCE[kind]:
        warnings.append(f"{len(acceptance)} acceptance criteria; a {kind} has at most {MAX_ACCEPTANCE[kind]}")
    if kind == "report":
        if not any(Path(a).suffix.lower() in IMAGE_EXT for a in item.get("attachments", [])):
            warnings.append("a report without a screenshot: attach one or two, or say why the problem cannot be seen")
        named = sorted(set(CODE_REF.findall(" ".join([item.get("description", ""), *acceptance]))))
        if named:
            warnings.append(f"a report that names code ({', '.join(named[:4])}): describe the symptom and leave the "
                            "fix to whoever takes it")
    return warnings


# ---------------------------------------------------------------- sprint

def pick_sprint(jira: Jira, cfg: dict) -> dict | None:
    mode = cfg.get("sprint", "active-or-next")
    board = cfg.get("board")
    if mode == "none" or not board:
        return None
    res = jira.get(f"/rest/agile/1.0/board/{board}/sprint?state=active,future&maxResults=50") or {}
    sprints = res.get("values", [])
    active = [s for s in sprints if s["state"] == "active"]
    if active:
        return active[0]
    if mode == "active":
        return None
    future = sorted((s for s in sprints if s["state"] == "future"), key=lambda s: (s.get("startDate") or "9", s["id"]))
    return future[0] if future else None


# ---------------------------------------------------------------- commands: identity & discovery

def cmd_whoami(args) -> None:
    jira = make_jira()
    me = jira.me
    out({"site": jira.site, "displayName": me.get("displayName"), "accountId": me.get("accountId"),
         "email": me.get("emailAddress"), "timeZone": me.get("timeZone")})


def parse_board_ref(ref: str) -> dict:
    """Accepts a board URL, a project key, or 'KEY/BOARD_ID'."""
    info: dict = {}
    if ref.startswith("http"):
        u = urllib.parse.urlparse(ref)
        info["site"] = f"{u.scheme}://{u.netloc}"
        m = re.search(r"/projects/([A-Z][A-Z0-9_]+)", u.path)
        if m:
            info["project"] = m.group(1)
        m = re.search(r"/boards/(\d+)", u.path)
        if m:
            info["board"] = int(m.group(1))
    else:
        parts = ref.split("/")
        info["project"] = parts[0].upper()
        if len(parts) > 1 and parts[1].isdigit():
            info["board"] = int(parts[1])
    if "project" not in info:
        raise FlowError(f"Could not find a project key in '{ref}'.")
    return info


def _status_lookup(jira: Jira, project: str) -> dict:
    lookup = {}
    for itype in jira.get(f"/rest/api/3/project/{project}/statuses") or []:
        for s in itype.get("statuses", []):
            lookup[s["id"]] = {"name": s["name"], "category": s["statusCategory"]["key"]}
    return lookup


def _adf_text(node) -> str:
    parts: list[str] = []

    def walk(n):
        if isinstance(n, dict):
            kind, attrs = n.get("type"), n.get("attrs") or {}
            if kind == "text":
                parts.append(n.get("text", ""))
            elif kind == "hardBreak":
                parts.append("\n")
            elif kind == "mention":
                parts.append(attrs.get("text") or "@someone")
            elif kind in ("inlineCard", "blockCard"):
                parts.append(attrs.get("url", ""))
            elif kind == "listItem":
                parts.append("- ")
            for c in n.get("content") or []:
                walk(c)
            if kind in ("paragraph", "heading", "codeBlock"):
                parts.append("\n")
    walk(node)
    text = re.sub(r"- \n", "- ", "".join(parts))
    return re.sub(r"\n{2,}", "\n", text).strip()


def propose_branch_map(columns: list[dict], branches: list[str], production: str | None) -> tuple[dict, list[str]]:
    notes = []
    names = {norm(b): b for b in branches}
    integration = [names[b] for b in PIPELINE_ORDER if b in names]
    prod = production if production and norm(production) in PRODUCTION_NAMES else None
    prod = prod or next((names[b] for b in PRODUCTION_NAMES if b in names), None)
    start_i = next((i for i, c in enumerate(columns) if c["category"] == "indeterminate"), 1)
    done_i = len(columns) - 1
    middle = columns[start_i + 1:done_i]
    mapping = {}
    for branch, col in zip(integration, middle):
        mapping[branch] = col["statuses"][0]
    if prod:
        mapping[prod] = columns[done_i]["statuses"][0]
    else:
        notes.append("No production branch (main/master) found on the remote.")
    if len(integration) > len(middle):
        extra = integration[len(middle):]
        notes.append(f"No board column left for branch(es) {extra}; add a column or leave them unmapped.")
    if len(middle) > len(integration):
        unused = [c["name"] for c in middle[len(integration):]]
        notes.append(f"Column(s) {unused} have no branch feeding them; issues will skip them.")
    return mapping, notes


def cmd_discover(args) -> None:
    ref = parse_board_ref(args.board)
    jira = make_jira(ref.get("site"))
    project_key = ref["project"]
    project = jira.get(f"/rest/api/3/project/{project_key}")
    boards = (jira.get(f"/rest/agile/1.0/board?projectKeyOrId={project_key}&maxResults=50") or {}).get("values", [])
    board_id = ref.get("board") or (boards[0]["id"] if boards else None)
    statuses = _status_lookup(jira, project_key)

    columns = []
    if board_id:
        conf = jira.get(f"/rest/agile/1.0/board/{board_id}/configuration")
        for col in conf.get("columnConfig", {}).get("columns", []):
            names, cats = [], []
            for s in col.get("statuses", []):
                meta = statuses.get(s["id"]) or {}
                if not meta:
                    st = jira.get(f"/rest/api/3/status/{s['id']}")
                    meta = {"name": st["name"], "category": st["statusCategory"]["key"]}
                names.append(meta["name"])
                cats.append(meta["category"])
            if names:
                columns.append({"name": col["name"], "statuses": names,
                                "category": "done" if "done" in cats else ("new" if cats == ["new"] * len(cats) else "indeterminate")})

    sprints = []
    if board_id:
        try:
            res = jira.get(f"/rest/agile/1.0/board/{board_id}/sprint?state=active,future&maxResults=20") or {}
            sprints = [{"id": s["id"], "name": s["name"], "state": s["state"]} for s in res.get("values", [])]
        except FlowError:
            sprints = []  # kanban boards have no sprints

    recent = jira.search(f"project = {project_key} ORDER BY created DESC",
                         ["summary", "issuetype", "status", "assignee", "reporter", "priority", "labels", "attachment",
                          "description", "issuelinks", "parent"], limit=args.recent)
    people: dict[str, dict] = defaultdict(lambda: {"issues": 0, "withMdAttachment": 0, "types": Counter(), "titles": []})
    sample = []
    for issue in recent:
        f = issue["fields"]
        who = (f.get("assignee") or {})
        name = who.get("displayName", "(unassigned)")
        md = [a["filename"] for a in f.get("attachment", []) if a["filename"].lower().endswith(".md")]
        p = people[name]
        p["accountId"] = who.get("accountId")
        p["issues"] += 1
        p["withMdAttachment"] += bool(md)
        p["types"][f["issuetype"]["name"]] += 1
        if len(p["titles"]) < 6:
            p["titles"].append(f["summary"])
        sample.append({"key": issue["key"], "type": f["issuetype"]["name"], "status": f["status"]["name"],
                       "assignee": name, "reporter": (f.get("reporter") or {}).get("displayName"),
                       "priority": (f.get("priority") or {}).get("name"), "labels": f.get("labels", []),
                       "mdAttachments": md, "links": len(f.get("issuelinks", [])),
                       "summary": f["summary"]})
    style_examples = [{"key": i["key"], "summary": i["fields"]["summary"],
                       "description": _adf_text(i["fields"].get("description"))[:900]}
                      for i in recent if i["fields"].get("description")][:4]

    root = repo_root()
    remote = args.remote
    git_info, branch_map, notes = {}, {}, []
    if root:
        branches = remote_branches(root, remote)
        prod = default_branch(root, remote)
        long_lived = [b for b in branches if norm(b) in PIPELINE_ORDER + PRODUCTION_NAMES]
        prefixes = Counter(b.split("/", 1)[0] + "/" for b in branches if "/" in b)
        git_info = {"root": str(root), "remote": remote, "defaultBranch": prod, "longLivedBranches": long_lived,
                    "branchPrefixesInUse": dict(prefixes.most_common(8))}
        if columns:
            branch_map, notes = propose_branch_map(columns, long_lived, prod)
    else:
        notes.append("Not inside a git repository; branch mapping skipped.")

    priorities = Counter(s["priority"] for s in sample if s["priority"])
    link_types = [t["name"] for t in (jira.get("/rest/api/3/issueLinkType") or {}).get("issueLinkTypes", [])]
    types = [t["name"] for t in project.get("issueTypes", []) if not t.get("subtask")]
    perms = (jira.get(f"/rest/api/3/mypermissions?projectKey={project_key}&permissions="
                      "CREATE_ISSUES,TRANSITION_ISSUES,ASSIGN_ISSUES,CREATE_ATTACHMENTS,ADMINISTER_PROJECTS") or {})
    perms = {k: v["havePermission"] for k, v in perms.get("permissions", {}).items()}
    if columns and not any(c["category"] == "indeterminate" for c in columns):
        notes.append("Board has no in-progress column; work would jump straight from To Do to Done.")
    if perms and not perms.get("ADMINISTER_PROJECTS"):
        notes.append("You are not a project admin: missing columns must be added by an admin.")

    start = next((c["statuses"][0] for c in columns if c["category"] == "indeterminate"), None)
    handoff = next((c["statuses"][0] for c in columns if c["category"] == "new"), columns[0]["statuses"][0] if columns else None)
    proposed = {
        "site": jira.site,
        "project": project_key,
        "board": board_id,
        "remote": remote,
        "columns": [{"name": c["name"], "statuses": c["statuses"]} for c in columns],
        "statuses": {"start": start, "handoff": handoff},
        "branches": branch_map,
        "branchPrefixes": {"feature": "feature/", "bugfix": "bugfix/", "hotfix": "hotfix/", "release": "release/"},
        "issueTypes": {"default": "Task" if "Task" in types else (types[0] if types else "Task"),
                       "bug": "Bug" if "Bug" in types else None},
        "priority": priorities.most_common(1)[0][0] if priorities else None,
        "labels": [],
        "sprint": "active-or-next" if sprints else "none",
        "link": "Relates" if "Relates" in link_types else (link_types[0] if link_types else None),
        "syncScope": "mine",
        "syncDays": 14,
        "surfaces": {},
    }
    report = {
        "me": {"displayName": jira.me.get("displayName"), "accountId": jira.me.get("accountId")},
        "project": {"key": project_key, "name": project.get("name"), "style": project.get("style")},
        "boards": [{"id": b["id"], "name": b["name"], "type": b["type"]} for b in boards],
        "board": board_id,
        "columns": columns,
        "sprints": sprints,
        "issueTypes": types,
        "linkTypes": link_types,
        "priorityUsage": dict(priorities),
        "permissions": perms,
        "people": {k: {**v, "types": dict(v["types"])} for k, v in people.items()},
        "styleExamples": style_examples,
        "recent": sample[:25],
        "git": git_info,
        "notes": notes,
        "proposedConfig": proposed,
    }
    out(report)


# ---------------------------------------------------------------- commands: init & hooks

def ensure_shim() -> Path:
    """Copy this script to a stable path so git hooks survive plugin/skill updates."""
    src = Path(__file__).resolve()
    SHIM.parent.mkdir(parents=True, exist_ok=True)
    if not SHIM.exists() or SHIM.read_bytes() != src.read_bytes():
        shutil.copyfile(src, SHIM)
    return SHIM


def install_hook(root: Path) -> str:
    shim = ensure_shim()
    hdir = hooks_dir(root)
    hdir.mkdir(parents=True, exist_ok=True)
    hook = hdir / "pre-push"
    py = Path(sys.executable).as_posix()
    # Write the new hook beside the old one first, so a failure never leaves the repo without either.
    staged = hdir / "pre-push.jira-flow-new"
    with open(staged, "w", encoding="utf-8", newline="\n") as fh:  # LF endings: sh rejects CRLF
        fh.write(
            "#!/bin/sh\n"
            f"{HOOK_MARKER}\n"
            "# Moves Jira issues forward after a successful push. Never blocks the push.\n"
            'input=$(cat)\n'
            'local_hook="$(dirname "$0")/pre-push.local"\n'
            'if [ -x "$local_hook" ]; then printf \'%s\\n\' "$input" | "$local_hook" "$@" || exit $?; fi\n'
            f'printf \'%s\\n\' "$input" | "{py}" "{shim.as_posix()}" pre-push "$@" || true\n'
            "exit 0\n")
    try:
        staged.chmod(0o755)
    except OSError:
        pass
    if hook.exists() and HOOK_MARKER not in hook.read_text(encoding="utf-8", errors="replace"):
        hook.replace(hdir / "pre-push.local")
    staged.replace(hook)
    return str(hook)


def cmd_install_hook(args) -> None:
    root = repo_root()
    if not root:
        raise FlowError("Not inside a git repository.")
    out(f"pre-push hook installed: {install_hook(root)}")


def cmd_uninstall_hook(args) -> None:
    root = repo_root()
    hdir = hooks_dir(root)
    hook = hdir / "pre-push"
    if hook.exists() and HOOK_MARKER in hook.read_text(encoding="utf-8", errors="replace"):
        hook.unlink()
        if (hdir / "pre-push.local").exists():
            (hdir / "pre-push.local").replace(hook)
        out("pre-push hook removed.")
    else:
        out("No jira-flow pre-push hook found.")


def cmd_init(args) -> None:
    root = repo_root()
    if not root:
        raise FlowError("Not inside a git repository.")
    if args.from_:
        src = Path(args.from_)
        src = config_path(src) if src.is_dir() else src
        if not src.is_file():
            raise FlowError(f"No jira-flow config at {src}.")
        cfg = json.loads(src.read_text(encoding="utf-8"))
    elif args.config:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    else:
        raise FlowError("Give a reviewed config file, or --from <another connected repo or its config>.")
    cfg.pop("_root", None)
    if args.surfaces is not None:
        cfg["repoSurfaces"] = [s.strip() for s in args.surfaces.split(",") if s.strip()]
    elif args.from_ and cfg.get("repoSurfaces"):
        raise FlowError(f"The source config is scoped to {cfg['repoSurfaces']}. "
                        "Pass --surfaces with the surface(s) whose code lives in this repo.")
    problems = validate_config(cfg)
    if problems:
        raise FlowError("Config rejected: " + "; ".join(problems))
    path = config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    lines = [f"config written: {path}"]
    if args.local:
        exclude = Path(git("rev-parse", "--git-common-dir", cwd=root))
        exclude = (exclude if exclude.is_absolute() else root / exclude) / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        entry = CONFIG_REL.as_posix()
        if entry not in current.splitlines():
            exclude.write_text(current.rstrip("\n") + ("\n" if current else "") + entry + "\n", encoding="utf-8")
        lines.append(f"kept out of git via {exclude}")
    remote = cfg.get("remote", "origin")
    for branch in cfg["branches"]:
        if not git("rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}", cwd=root, check=False):
            lines.append(f"warning: no {remote}/{branch} in this repo; pushes to it will not move issues")
    if cfg.get("repoSurfaces"):
        lines.append(f"surfaces in this repo: {', '.join(cfg['repoSurfaces'])}")
    lines.append(f"pre-push hook installed: {install_hook(root)}")
    out("\n".join(lines))


# ---------------------------------------------------------------- commands: create

def resolve_assignee(jira: Jira, cfg: dict, spec: dict) -> dict:
    who = spec.get("assignee", "me")
    surface = (cfg.get("surfaces") or {}).get(spec.get("surface") or "", {})
    if who == "owner":
        owner = surface.get("owner")
        if not owner:
            raise FlowError(f"Surface '{spec.get('surface')}' has no owner configured.")
        who = owner
    if who == "me":
        return {"accountId": jira.me["accountId"], "displayName": jira.me.get("displayName")}
    if isinstance(who, dict) and who.get("accountId"):
        return who
    if isinstance(who, str) and who.startswith("name:"):
        u = jira.find_user(who[5:])
        return {"accountId": u["accountId"], "displayName": u["displayName"]}
    if isinstance(who, str):
        return {"accountId": who, "displayName": who}
    raise FlowError(f"Cannot resolve assignee {who!r}.")


def resolve_files(root: Path, paths: list[str]) -> list[Path]:
    files = []
    for a in paths:
        p = Path(a) if Path(a).is_absolute() else root / a
        if not p.is_file():
            raise FlowError(f"Attachment not found: {a}")
        files.append(p)
    return files


def prefixed_summary(cfg: dict, surface_name: str | None, summary: str) -> str:
    summary = summary.strip()
    prefix = ((cfg.get("surfaces") or {}).get(surface_name or "", {})).get("titlePrefix")
    return f"{prefix} {summary}" if prefix and not summary.startswith(prefix) else summary


def cmd_create(args) -> None:
    cfg = load_config()
    jira = make_jira(cfg["site"])
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    items = spec["issues"] if isinstance(spec, dict) else spec
    root = Path(cfg["_root"])
    sprint = pick_sprint(jira, cfg)
    me_id = jira.me["accountId"]
    surfaces = cfg.get("surfaces") or {}
    shas = resolve_commits(root, args.commits) if args.commits else []
    reached = furthest_branch(cfg, root, shas) if shas else None

    plan = []
    for item in items:
        sname = item.get("surface") or ""
        if sname and sname not in surfaces:
            raise FlowError(f"Unknown surface '{sname}'. Configured: {', '.join(surfaces) or 'none'}.")
        assignee = resolve_assignee(jira, cfg, item)
        mine = assignee["accountId"] == me_id
        local = is_local_surface(cfg, sname)
        status = item.get("status")
        if not status:
            status = cfg["statuses"]["start" if mine else "handoff"]
            # Work that already reached a branch starts in that branch's column.
            if reached and mine and local and (rank_of(cfg, reached[1]) or 0) > (rank_of(cfg, status) or 0):
                status = reached[1]
        if rank_of(cfg, status) is None:
            raise FlowError(f"Status '{status}' is not on the board.")
        itype = item.get("type") or cfg["issueTypes"]["default"]
        if itype == "bug":
            itype = cfg["issueTypes"].get("bug") or cfg["issueTypes"]["default"]
        kind = issue_kind(item, mine)
        warnings = check_issue(item, kind)
        files = resolve_files(root, item.get("attachments", []))
        refuse_secret_files(files)
        plan.append({"ref": item.get("ref") or f"#{len(plan) + 1}", "surface": sname or None,
                     "summary": prefixed_summary(cfg, sname, item["summary"]), "type": itype,
                     "kind": kind, "warnings": warnings,
                     "assignee": assignee, "mine": mine, "local": local, "status": status,
                     "files": files,
                     "priority": item.get("priority", cfg.get("priority")),
                     "labels": item.get("labels", cfg.get("labels", [])),
                     "description": to_adf(item.get("description", ""), item.get("acceptance"))})

    links = spec.get("links") if isinstance(spec, dict) else None
    if links is None and len(plan) > 1 and cfg.get("link"):
        links = [[plan[0]["ref"], p["ref"]] for p in plan[1:]]
    commits = {"count": len(shas), "reached": reached[0] if reached else None} if shas else None

    if args.dry_run:
        out({"dryRun": True, "sprint": sprint["name"] if sprint else None, "links": links or [], "commits": commits,
             "issues": [{"ref": p["ref"], "surface": p["surface"], "kind": p["kind"], "summary": p["summary"],
                         "type": p["type"], "assignee": p["assignee"]["displayName"], "status": p["status"],
                         "priority": p["priority"], "labels": p["labels"], "inThisRepo": p["local"],
                         "attachments": [f.name for f in p["files"]], "warnings": p["warnings"]} for p in plan]})
        return

    created, report = {}, []
    for p in plan:
        fields = {"project": {"key": cfg["project"]}, "summary": p["summary"], "issuetype": {"name": p["type"]},
                  "description": p["description"], "assignee": {"accountId": p["assignee"]["accountId"]}}
        if p["priority"]:
            fields["priority"] = {"name": p["priority"]}
        if p["labels"]:
            fields["labels"] = p["labels"]
        key = jira.post("/rest/api/3/issue", {"fields": fields})["key"]
        created[p["ref"]] = key
        if sprint:
            jira.post(f"/rest/agile/1.0/sprint/{sprint['id']}/issue", {"issues": [key]})
        for f in p["files"]:
            jira.attach(key, f)
        move(jira, cfg, key, p["status"], force=True)
        log(f"created {key} [{p['status']}] {p['summary']}")
        report.append({"key": key, "url": f"{jira.site}/browse/{key}", "surface": p["surface"], "kind": p["kind"],
                       "summary": p["summary"], "assignee": p["assignee"]["displayName"], "status": p["status"],
                       "sprint": sprint["name"] if sprint else None, "attachments": [f.name for f in p["files"]],
                       **({"warnings": p["warnings"]} if p["warnings"] else {})})
    for a, b in links or []:
        if a in created and b in created:
            jira.post("/rest/api/3/issueLink", {"type": {"name": cfg["link"]},
                                                 "inwardIssue": {"key": created[a]}, "outwardIssue": {"key": created[b]}})
    # The trailer carries only the issues whose code is in this repo; the others move with their own repo.
    here = [created[p["ref"]] for p in plan if p["mine"] and p["local"]]
    elsewhere: dict[str, list[str]] = defaultdict(list)
    for p in plan:
        if p["mine"] and not p["local"]:
            elsewhere[p["surface"]].append(created[p["ref"]])
    if shas:
        tracked = [created[p["ref"]] for p in plan if p["local"]]
        if tracked:
            add_links(Path(cfg["_root"]), shas, tracked)
            log(f"linked {len(shas)} commit(s) in {Path(cfg['_root']).name} to {', '.join(tracked)}")
    out({"issues": report, "commitTrailer": f"Jira: {', '.join(here)}" if here else None,
         "trailersForOtherRepos": {s: f"Jira: {', '.join(k)}" for s, k in elsewhere.items()} or None,
         "commits": commits})


# ---------------------------------------------------------------- commands: move / sync / mine / log

def cmd_move(args) -> None:
    cfg = load_config()
    jira = make_jira(cfg["site"])
    for key in args.keys:
        out(move(jira, cfg, key.upper(), args.status, force=args.force))


def collect_targets(cfg: dict, root: Path, days: int):
    """Issue key -> furthest mapped status its commits reached, the commits themselves, and every
    (status, commits) option per branch for the reopen check."""
    remote = cfg.get("remote", "origin")
    links = load_links(root)
    targets: dict[str, str] = {}
    evidence: dict[str, list[dict]] = {}
    options: dict[str, list[tuple[str, list[dict]]]] = defaultdict(list)
    for branch, status in cfg["branches"].items():
        ref = f"{remote}/{branch}"
        if not git("rev-parse", "--verify", "--quiet", ref, cwd=root, check=False):
            continue
        for key, commits in keys_in_commits(cfg, scan_commits(root, ref, f"--since={days}.days"), links).items():
            options[key].append((status, commits))
            if key not in targets or (rank_of(cfg, status) or 0) > (rank_of(cfg, targets[key]) or 0):
                targets[key] = status
                evidence[key] = commits
    return targets, evidence, dict(options)


def fetch_quietly(cfg: dict, root: Path) -> None:
    try:
        git("fetch", "--quiet", cfg.get("remote", "origin"), cwd=root, timeout=25)
    except (FlowError, subprocess.TimeoutExpired):
        pass


def run_sync(cfg: dict, fetch: bool, dry_run: bool, days: int | None = None) -> list[str]:
    root = Path(cfg["_root"])
    if fetch:
        fetch_quietly(cfg, root)
    targets, evidence, options = collect_targets(cfg, root, days or cfg.get("syncDays", 14))
    jira = make_jira(cfg["site"])
    lines = apply_targets(jira, cfg, targets, dry_run=dry_run, evidence=evidence, options=options)
    for line in lines:
        if not dry_run:
            log(f"sync {Path(cfg['_root']).name}: {line}")
    return lines


def cmd_sync(args) -> None:
    cfg = load_config()
    lines = run_sync(cfg, fetch=not args.no_fetch, dry_run=args.dry_run, days=args.days)
    out("\n".join(lines) if lines else "Everything is in step.")


def my_open_issues(jira: Jira, cfg: dict, limit: int = 15) -> list[dict]:
    jql = (f"project = {cfg['project']} AND assignee = currentUser() AND statusCategory != Done "
           "ORDER BY updated DESC")
    return [{"key": i["key"], "status": i["fields"]["status"]["name"], "summary": i["fields"]["summary"]}
            for i in jira.search(jql, ["summary", "status"], limit=limit)]


def cmd_mine(args) -> None:
    cfg = load_config()
    out(my_open_issues(make_jira(cfg["site"]), cfg, args.limit))


def cmd_log(args) -> None:
    if not LOG_FILE.exists():
        out("(no activity yet)")
        return
    lines = LOG_FILE.read_text(encoding="utf-8").splitlines()
    out("\n".join(lines[-args.n:]))


def log_lines_since(since: float, repo_name: str) -> list[str]:
    if not LOG_FILE.exists():
        return []
    picked = []
    name = re.compile(rf"(?<![\w.-]){re.escape(repo_name)}(?![\w.-])")
    for line in LOG_FILE.read_text(encoding="utf-8").splitlines():
        try:
            stamp = dt.datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            continue
        if stamp >= since and name.search(line[19:]):
            picked.append(line)
    return picked


def pending_jobs(root: Path) -> list[Path]:
    found = []
    for path in HOME.glob("pending-*.json"):
        try:
            if Path(json.loads(path.read_text(encoding="utf-8"))["root"]) == root:
                found.append(path)
        except (OSError, ValueError, KeyError):
            continue
    return found


def cmd_wait(args) -> None:
    """Wait for the background Jira moves of this repo's last push, then print what they did."""
    root = repo_root()
    if not root:
        raise FlowError("Not inside a git repository.")
    jobs = pending_jobs(root)
    stamps = []
    for path in jobs:
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            pass
    since = (min(stamps) if stamps else time.time() - args.recent) - 2
    deadline = time.time() + args.timeout
    while jobs and time.time() < deadline:
        time.sleep(1)
        jobs = [p for p in jobs if p.exists()]
    lines = log_lines_since(since, root.name)
    if jobs:
        lines.append(f"(still settling after {args.timeout}s; run `wait` again or check `log`)")
    out("\n".join(lines) if lines else "No Jira activity for this repo since the last push.")


# ---------------------------------------------------------------- commands: read & edit existing issues

ISSUE_FIELDS = ["summary", "status", "issuetype", "assignee", "reporter", "priority", "labels", "description",
                "attachment", "comment", "issuelinks", "created", "updated"]


def issue_view(jira: Jira, key: str, comments: int = 5) -> dict:
    f = jira.get(f"/rest/api/3/issue/{key}?fields={','.join(ISSUE_FIELDS)}")["fields"]
    links = []
    for link in f.get("issuelinks", []):
        outward = "outwardIssue" in link
        other = link.get("outwardIssue") or link.get("inwardIssue") or {}
        ofields = other.get("fields") or {}
        links.append({"relation": link["type"]["outward" if outward else "inward"], "key": other.get("key"),
                      "summary": ofields.get("summary"), "status": (ofields.get("status") or {}).get("name")})
    all_comments = (f.get("comment") or {}).get("comments", [])
    return {
        "key": key, "url": f"{jira.site}/browse/{key}", "summary": f["summary"], "type": f["issuetype"]["name"],
        "status": f["status"]["name"], "assignee": (f.get("assignee") or {}).get("displayName"),
        "reporter": (f.get("reporter") or {}).get("displayName"), "priority": (f.get("priority") or {}).get("name"),
        "labels": f.get("labels", []), "created": f.get("created"), "updated": f.get("updated"),
        "description": _adf_text(f.get("description")),
        "attachments": [{"id": a["id"], "filename": a["filename"], "size": a.get("size"), "created": a.get("created")}
                        for a in f.get("attachment", [])],
        "links": links,
        "commentCount": len(all_comments),
        "comments": [{"author": (c.get("author") or {}).get("displayName"), "created": c.get("created"),
                      "text": _adf_text(c.get("body"))} for c in (all_comments[-comments:] if comments else [])],
    }


def cmd_show(args) -> None:
    cfg = load_config()
    jira = make_jira(cfg["site"])
    view = issue_view(jira, args.key.upper(), args.comments)
    if args.save_attachments:
        target = Path(args.save_attachments)
        target.mkdir(parents=True, exist_ok=True)
        for att in view["attachments"]:
            path = target / Path(att["filename"]).name
            path.write_bytes(jira.get(f"/rest/api/3/attachment/content/{att['id']}", parse=False, timeout=120))
            att["savedTo"] = str(path)
    out(view)


def cmd_update(args) -> None:
    """Change an existing issue. Only the fields present in the spec are touched."""
    cfg = load_config()
    jira = make_jira(cfg["site"])
    root, key = Path(cfg["_root"]), args.key.upper()
    item = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    if isinstance(item, dict) and "issues" in item:
        if len(item["issues"]) != 1:
            raise FlowError("update takes one issue; the spec lists several.")
        item = item["issues"][0]
    if item.get("kind") and item["kind"] not in KINDS:
        raise FlowError(f"Unknown kind '{item['kind']}'. Use one of: {', '.join(KINDS)}.")
    warnings = check_issue(item, item.get("kind"))
    current = jira.get(f"/rest/api/3/issue/{key}?fields=summary,attachment")["fields"]
    fields, changes = {}, []
    if "summary" in item:
        sname = item.get("surface") or surface_of_summary(cfg, current["summary"])
        summary = prefixed_summary(cfg, sname, item["summary"])
        if summary != current["summary"]:
            fields["summary"] = summary
            changes.append(f"summary: {current['summary']} -> {summary}")
    if "acceptance" in item and "description" not in item:
        raise FlowError("The description is replaced as a whole: give `description` together with `acceptance`.")
    if "description" in item:
        fields["description"] = to_adf(item["description"], item.get("acceptance"))
        changes.append("description replaced")
    if "priority" in item:
        fields["priority"] = {"name": item["priority"]}
        changes.append(f"priority: {item['priority']}")
    if "labels" in item:
        fields["labels"] = item["labels"]
        changes.append(f"labels: {', '.join(item['labels']) or '(none)'}")
    files = resolve_files(root, item.get("attachments", []))
    refuse_secret_files(files)
    names = {a.get("filename") for a in current.get("attachment", [])}
    changes += [f"attachment {f.name}: {'replace' if f.name in names else 'add'}" for f in files]
    extra = {"warnings": warnings} if warnings else {}
    if args.dry_run or not changes:
        out({"key": key, "dryRun": bool(args.dry_run), "changes": changes or ["nothing to change"], **extra})
        return
    if fields:
        jira.put(f"/rest/api/3/issue/{key}", {"fields": fields})
    jira.replace_attachments(key, files, current.get("attachment", []))
    log(f"updated {key}: {'; '.join(changes)}")
    out({"key": key, "url": f"{jira.site}/browse/{key}", "changes": changes, **extra})


def cmd_attach(args) -> None:
    cfg = load_config()
    jira = make_jira(cfg["site"])
    key = args.key.upper()
    files = resolve_files(Path(cfg["_root"]), args.files)
    refuse_secret_files(files)
    existing = jira.get(f"/rest/api/3/issue/{key}?fields=attachment")["fields"].get("attachment", [])
    lines = jira.replace_attachments(key, files, existing)
    log(f"attached to {key}: {'; '.join(lines)}")
    out("\n".join(f"{key}: {line}" for line in lines))


def cmd_comment(args) -> None:
    cfg = load_config()
    jira = make_jira(cfg["site"])
    text = Path(args.file).read_text(encoding="utf-8") if args.file else args.text
    if not (text or "").strip():
        raise FlowError("Nothing to say: give the comment text or --file.")
    refuse_secrets("The comment", text)
    key = args.key.upper()
    jira.comment(key, text)
    log(f"commented on {key}")
    out(f"{key}: comment added ({jira.site}/browse/{key})")


# ---------------------------------------------------------------- commands: commits without keys, release notes

def cmd_track(args) -> None:
    """Tie commits that are already pushed to issues, then move those issues to where the commits are."""
    cfg = load_config()
    root = Path(cfg["_root"])
    keys = [k.upper() for k in args.keys]
    if not args.no_fetch:
        fetch_quietly(cfg, root)
    shas = resolve_commits(root, args.commits)
    reached = furthest_branch(cfg, root, shas)
    lines = []
    if args.dry_run:
        lines.append(f"would link {len(shas)} commit(s) to {', '.join(keys)} (dry run)")
    else:
        add_links(root, shas, keys)
        log(f"linked {len(shas)} commit(s) in {root.name} to {', '.join(keys)}")
        lines.append(f"linked {len(shas)} commit(s) to {', '.join(keys)}")
    if reached:
        moved = apply_targets(make_jira(cfg["site"]), cfg, {k: reached[1] for k in keys}, dry_run=args.dry_run)
        lines += moved or [f"commits are on {reached[0]}; issues already at or past {reached[1]}, or not yours"]
    else:
        lines.append("commits are on no mapped branch yet; they move with the next push")
    out("\n".join(lines))


def default_release_range(cfg: dict) -> str:
    ordered = sorted(cfg["branches"].items(), key=lambda kv: rank_of(cfg, kv[1]) or 0)
    if len(ordered) < 2:
        raise FlowError("Only one mapped branch: pass a range such as origin/main..origin/develop.")
    remote = cfg.get("remote", "origin")
    return f"{remote}/{ordered[-1][0]}..{remote}/{ordered[-2][0]}"


def cmd_release_notes(args) -> None:
    """Issues and commits in a range, by default what the last-but-one branch would bring to production."""
    cfg = load_config()
    root = Path(cfg["_root"])
    if not args.no_fetch:
        fetch_quietly(cfg, root)
    rng = args.range or default_release_range(cfg)
    commits = scan_commits(root, "--no-merges", rng)
    found = keys_in_commits(cfg, commits, load_links(root))
    issues = make_jira(cfg["site"]).bulk_issues(sorted(found), ["summary", "status", "assignee", "issuetype"]) \
        if found else {}
    site = cfg["site"].rstrip("/")
    rows = []
    for key in sorted(found, key=lambda k: int(k.rsplit("-", 1)[1])):
        f = (issues.get(key) or {}).get("fields") or {}
        summary = f.get("summary")
        rows.append({"key": key, "url": f"{site}/browse/{key}", "surface": surface_of_summary(cfg, summary or ""),
                     "summary": summary, "type": (f.get("issuetype") or {}).get("name"),
                     "status": (f.get("status") or {}).get("name"),
                     "assignee": (f.get("assignee") or {}).get("displayName"), "found": bool(f),
                     "commits": [f"{c['sha'][:8]} {c['subject']}" for c in found[key]]})
    keyed = {c["sha"] for cs in found.values() for c in cs}
    out({"range": rng, "commits": len(commits), "issues": rows,
         "commitsWithoutIssue": [f"{c['sha'][:8]} {c['subject']}" for c in commits if c["sha"] not in keyed]})


# ---------------------------------------------------------------- git hook: pre-push + settle

def cmd_pre_push(args) -> None:
    """Called by .git/hooks/pre-push. Must never fail the push."""
    try:
        root = repo_root()
        cfg = load_config(root, required=False)
        if not cfg:
            return
        links = load_links(root)
        remote = args.remote
        jobs = []
        for line in sys.stdin.read().splitlines():
            parts = line.split()
            if len(parts) != 4:
                continue
            _local_ref, local_sha, remote_ref, remote_sha = parts
            branch = remote_ref.replace("refs/heads/", "", 1)
            if local_sha == ZERO_SHA or branch not in cfg["branches"]:
                continue
            if remote_sha != ZERO_SHA and git("cat-file", "-e", remote_sha, cwd=root, check=False) is not None \
                    and git("rev-parse", "--verify", "--quiet", remote_sha, cwd=root, check=False):
                rng = [f"{remote_sha}..{local_sha}"]
            else:
                rng = [local_sha, "--not", f"--remotes={remote}"]
            found = keys_in_commits(cfg, scan_commits(root, *rng, limit=500), links)
            if found:
                jobs.append({"branch": branch, "sha": local_sha, "status": cfg["branches"][branch],
                             "keys": sorted(found),
                             "evidence": {k: [{"sha": c["sha"], "time": c["time"], "subject": c["subject"]}
                                              for c in sorted(cs, key=lambda c: -c["time"])[:10]]
                                          for k, cs in found.items()}})
        if not jobs:
            return
        HOME.mkdir(parents=True, exist_ok=True)
        job_file = HOME / f"pending-{uuid.uuid4().hex[:10]}.json"
        job_file.write_text(json.dumps({"root": str(root), "remote": remote, "jobs": jobs}), encoding="utf-8")
        for j in jobs:
            sys.stderr.write(f"jira-flow: after push to {j['branch']} -> {j['status']}: {', '.join(j['keys'])}\n")
        kwargs = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                  "close_fds": True, "cwd": str(root)}
        if os.name == "nt":
            kwargs["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # detached, new group, no window
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_settle", str(job_file)], **kwargs)
    except Exception as err:  # noqa: BLE001 - a hook must never break a push
        log(f"pre-push error: {err}")


def _pushed(root: Path, remote: str, branch: str, sha: str) -> bool:
    return git("rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}", cwd=root, check=False) == sha


def cmd_settle(args) -> None:
    job_file = Path(args.job)
    name = "?"
    try:
        job = json.loads(job_file.read_text(encoding="utf-8"))
        name = Path(job["root"]).name
        root, remote = Path(job["root"]), job["remote"]
        cfg = load_config(root)
        pending = list(job["jobs"])
        deadline = time.time() + 180
        done = []
        while pending and time.time() < deadline:
            for j in list(pending):
                if _pushed(root, remote, j["branch"], j["sha"]):
                    done.append(j)
                    pending.remove(j)
            if pending:
                time.sleep(2)
        for j in pending:  # tracking ref not updated (e.g. pushed to a URL): ask the remote
            line = git("ls-remote", remote, f"refs/heads/{j['branch']}", cwd=root, check=False, timeout=30)
            if line.split()[:1] == [j["sha"]]:
                done.append(j)
            else:
                log(f"push to {j['branch']} not confirmed; Jira left untouched for {', '.join(j['keys'])}")
        targets: dict[str, str] = {}
        evidence: dict[str, list[dict]] = {}
        options: dict[str, list[tuple[str, list[dict]]]] = defaultdict(list)
        for j in done:
            for key in j["keys"]:
                commits = (j.get("evidence") or {}).get(key, [])
                if all("time" in c for c in commits) and commits:
                    options[key].append((j["status"], commits))
                if key not in targets or (rank_of(cfg, j["status"]) or 0) > (rank_of(cfg, targets[key]) or 0):
                    targets[key] = j["status"]
                    evidence[key] = commits
        for j in done:
            log(f"push {root.name} -> {j['branch']} confirmed: {', '.join(j['keys'])}")
        if targets:
            lines = apply_targets(make_jira(cfg["site"]), cfg, targets, evidence=evidence, options=dict(options))
            for line in lines:
                log(f"push {root.name}: {line}")
            if not lines:
                log(f"push {root.name}: nothing to move (issues already there, or not yours)")
    except Exception as err:  # noqa: BLE001
        log(f"settle error ({name}): {' '.join(str(err).split())[:300]}. "
            "The next session start catches up from git history.")
    finally:
        job_file.unlink(missing_ok=True)


# ---------------------------------------------------------------- Claude Code hooks

_PUSH = re.compile(r"\bgit\b[^\n;&|]*\bpush\b")
_DIRS = re.compile(r"(?:\bcd\s+|\bSet-Location\s+|\bgit\s+-C\s+)(\"[^\"]+\"|'[^']+'|[^\s;&|]+)", re.I)


def _shell_path(text: str, base: Path) -> Path:
    text = os.path.expanduser(text.strip("\"'"))
    m = re.match(r"^/([a-zA-Z])(/.*)?$", text)
    if os.name == "nt" and m:  # Git Bash style /e/dir -> E:/dir
        text = f"{m.group(1)}:{m.group(2) or '/'}"
    path = Path(text)
    return path if path.is_absolute() else base / path


def cmd_ensure_hook(args) -> None:
    """PreToolUse hook: before Claude runs `git push`, put the pre-push hook back if something removed it.
    Tools that own the hooks directory (husky, lefthook, ...) rewrite it on every install. Never blocks."""
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        command = (payload.get("tool_input") or {}).get("command") or ""
        if not _PUSH.search(command):
            return
        base = Path(payload.get("cwd") or os.getcwd())
        seen = set()
        for place in [base, *(_shell_path(m.group(1), base) for m in _DIRS.finditer(command))]:
            root = repo_root(place) if place.is_dir() else None
            if not root or root in seen or not load_config(root, required=False):
                continue
            seen.add(root)
            hook = hooks_dir(root) / "pre-push"
            if not hook.exists() or HOOK_MARKER not in hook.read_text(encoding="utf-8", errors="replace"):
                install_hook(root)
                log(f"hook restored in {root.name} before a push (something had replaced it)")
    except Exception as err:  # noqa: BLE001 - a hook must never stop the command
        log(f"ensure-hook error: {err}")


def cmd_session_start(args) -> None:
    """Prints context for Claude when the session's repo has a jira-flow config. Silent otherwise."""
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    try:
        root = repo_root(Path(payload.get("cwd") or os.getcwd()))
        cfg = load_config(root, required=False) if root else None
        if not cfg:
            return
        ensure_shim()
        hook = hooks_dir(root) / "pre-push"
        if not hook.exists() or HOOK_MARKER not in hook.read_text(encoding="utf-8", errors="replace"):
            install_hook(root)
        lines = [f"jira-flow is active in this repo (Jira project {cfg['project']}, board {cfg.get('board')}). "
                 "Use the jira-flow skill: every plan for a code change ends with one `Jira:` line, and "
                 "nothing is created in Jira before the user approves it."]
        try:
            results = run_sync(cfg, fetch=True, dry_run=False)
            moved = [r for r in results if " -> " in r and "FAILED" not in r]
            other = [r for r in results if r not in moved]
            if moved:
                lines.append("Moved forward from git history since last session: " + "; ".join(moved))
            if other:
                lines.append("Not moved: " + "; ".join(other))
            mine = my_open_issues(make_jira(cfg["site"]), cfg, limit=12)
            if mine:
                lines.append("User's open issues: " + "; ".join(f"{i['key']} [{i['status']}] {i['summary']}" for i in mine))
        except FlowError as err:
            lines.append(f"(Jira unreachable at session start: {err})")
        print("\n".join(lines))
    except Exception as err:  # noqa: BLE001
        log(f"session-start error: {err}")


# ---------------------------------------------------------------- cli

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="jira_flow.py", description="Keep Jira issues in step with git.")
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("whoami", help="show the Jira user behind the stored token").set_defaults(fn=cmd_whoami)

    p = sub.add_parser("discover", help="read a board, its workflow, recent issues and the repo's branches")
    p.add_argument("board", help="board URL, project key, or KEY/BOARD_ID")
    p.add_argument("--recent", type=int, default=40)
    p.add_argument("--remote", default="origin")
    p.set_defaults(fn=cmd_discover)

    p = sub.add_parser("init", help="write .claude/jira-flow.json from a reviewed config and install the git hook")
    p.add_argument("config", nargs="?", help="path to the reviewed config JSON")
    p.add_argument("--from", dest="from_", metavar="REPO_OR_CONFIG",
                   help="reuse the config of another connected repo (same board, another part of the product)")
    p.add_argument("--surfaces", help="comma-separated surfaces whose code lives in this repo (sets repoSurfaces)")
    p.add_argument("--local", action="store_true", help="keep the config out of git (.git/info/exclude)")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("create", help="create issues from a spec JSON")
    p.add_argument("spec")
    p.add_argument("--commits", metavar="RANGE_OR_SHAS",
                   help="the work is already committed (A..B or sha,sha): start where it is and track those commits")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_create)

    p = sub.add_parser("show", help="read an issue: description, attachments, links and recent comments")
    p.add_argument("key")
    p.add_argument("--comments", type=int, default=5, help="how many recent comments to include (default 5)")
    p.add_argument("--save-attachments", metavar="DIR", help="download the attachments into DIR")
    p.set_defaults(fn=cmd_show)

    p = sub.add_parser("update", help="change an existing issue from a one-issue spec (only the given fields)")
    p.add_argument("key")
    p.add_argument("spec")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_update)

    p = sub.add_parser("attach", help="attach files, replacing older attachments with the same name")
    p.add_argument("key")
    p.add_argument("files", nargs="+")
    p.set_defaults(fn=cmd_attach)

    p = sub.add_parser("comment", help="add a comment (same light markdown as descriptions)")
    p.add_argument("key")
    p.add_argument("text", nargs="?")
    p.add_argument("--file")
    p.set_defaults(fn=cmd_comment)

    p = sub.add_parser("track", help="tie already-pushed commits to issues and move them to where the commits are")
    p.add_argument("keys", nargs="+")
    p.add_argument("--commits", required=True, metavar="RANGE_OR_SHAS")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-fetch", action="store_true")
    p.set_defaults(fn=cmd_track)

    p = sub.add_parser("release-notes", help="issues and commits in a range (default: what would reach production)")
    p.add_argument("range", nargs="?", help="e.g. origin/main..origin/staging")
    p.add_argument("--no-fetch", action="store_true")
    p.set_defaults(fn=cmd_release_notes)

    p = sub.add_parser("wait", help="wait for the Jira moves of this repo's last push and print them")
    p.add_argument("--timeout", type=int, default=60)
    p.add_argument("--recent", type=int, default=300, help="with nothing pending, show activity of the last N seconds")
    p.set_defaults(fn=cmd_wait)

    p = sub.add_parser("move", help="move issues forward to a status (use --force to move back)")
    p.add_argument("status")
    p.add_argument("keys", nargs="+")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_move)

    p = sub.add_parser("sync", help="move issues forward to match the branches their commits reached")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-fetch", action="store_true")
    p.add_argument("--days", type=int)
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("mine", help="list your open issues in the configured project")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(fn=cmd_mine)

    p = sub.add_parser("log", help="show recent automatic activity")
    p.add_argument("-n", type=int, default=20)
    p.set_defaults(fn=cmd_log)

    sub.add_parser("install-hook", help="install the git pre-push hook").set_defaults(fn=cmd_install_hook)
    sub.add_parser("uninstall-hook", help="remove the git pre-push hook").set_defaults(fn=cmd_uninstall_hook)
    sub.add_parser("session-start", help="Claude Code SessionStart hook entry").set_defaults(fn=cmd_session_start)
    sub.add_parser("ensure-hook", help="Claude Code PreToolUse hook: restore the git hook before a push"
                   ).set_defaults(fn=cmd_ensure_hook)

    p = sub.add_parser("pre-push", help=argparse.SUPPRESS)
    p.add_argument("remote")
    p.add_argument("url", nargs="?")
    p.set_defaults(fn=cmd_pre_push)
    p = sub.add_parser("_settle", help=argparse.SUPPRESS)
    p.add_argument("job")
    p.set_defaults(fn=cmd_settle)

    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        args.fn(args)
    except FlowError as err:
        print(f"jira-flow: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

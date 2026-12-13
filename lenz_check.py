#!/usr/bin/env python3
"""Fact-check changed Markdown in a pull request with the Lenz API.

Only the paragraphs touched by the PR are sent, so a one-line fix in a long
document costs a few checks, not the whole file. Findings come back as a
single (updated) PR comment and as inline annotations on the changed lines.

Standard library only, so the action needs no install step.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

API = os.environ.get("LENZ_API_URL", "https://lenz.io/api/v1")
MARKER = "<!-- lenz-docs-check -->"
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
FENCE = re.compile(r"^\s*(```|~~~)")
TRIAGE_ORDER = {"fix": 0, "review": 1, "not_checked": 2, "ok": 3}


# --------------------------------------------------------------------------- diff


def added_lines(diff: str) -> set[int]:
    """1-based line numbers added or changed in the new file, from `git diff -U0`."""
    lines: set[int] = set()
    for row in diff.splitlines():
        m = HUNK.match(row)
        if m:
            start, count = int(m.group(1)), int(m.group(2) or 1)
            lines.update(range(start, start + count))
    return lines


@dataclass
class Excerpt:
    """Text sent to Lenz plus a map from character offsets back to file lines."""

    path: str
    text: str = ""
    # (offset in text where a line starts, 1-based line number in the file)
    line_starts: list[tuple[int, int]] = field(default_factory=list)

    def line_at(self, offset: int | None) -> int | None:
        if offset is None or not self.line_starts:
            return None
        line = self.line_starts[0][1]
        for start, number in self.line_starts:
            if start > offset:
                break
            line = number
        return line


def build_excerpt(path: str, content: str, changed: set[int] | None) -> Excerpt:
    """Paragraphs of `content` that contain a changed line (all of them if `changed` is None).

    A paragraph is a run of non-blank lines. Fenced code blocks are skipped:
    Lenz checks facts, not how code behaves.
    """
    lines = content.splitlines()
    blocks: list[list[int]] = []  # each block is a list of 0-based line indexes
    current: list[int] = []
    in_fence = False
    for i, line in enumerate(lines):
        if FENCE.match(line):
            in_fence = not in_fence
            if current:
                blocks.append(current)
                current = []
            continue
        if in_fence or not line.strip():
            if current:
                blocks.append(current)
                current = []
            continue
        current.append(i)
    if current:
        blocks.append(current)

    ex = Excerpt(path=path)
    parts: list[str] = []
    offset = 0
    for block in blocks:
        if changed is not None and not any(i + 1 in changed for i in block):
            continue
        if parts:
            parts.append("\n\n")
            offset += 2
        for j, i in enumerate(block):
            if j:
                parts.append("\n")
                offset += 1
            ex.line_starts.append((offset, i + 1))
            parts.append(lines[i])
            offset += len(lines[i])
    ex.text = "".join(parts)
    return ex


def glob_match(path: str, pattern: str) -> bool:
    """Match a repo path against a glob the way GitHub's `paths:` filter does.

    `*` stays inside one folder, `**/` spans zero or more folders, so
    `docs/**/*.md` matches both `docs/a.md` and `docs/x/y/a.md`.
    """
    rx, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            rx, i = rx + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            rx, i = rx + ".*", i + 2
        elif pattern[i] == "*":
            rx, i = rx + "[^/]*", i + 1
        elif pattern[i] == "?":
            rx, i = rx + "[^/]", i + 1
        else:
            rx, i = rx + re.escape(pattern[i]), i + 1
    return re.fullmatch(rx, path) is not None


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def changed_markdown(base: str, head: str, patterns: list[str]) -> list[str]:
    out = git("diff", "--name-only", "--diff-filter=AM", f"{base}...{head}")
    return [p for p in out.splitlines() if any(glob_match(p, pat) for pat in patterns)]


# --------------------------------------------------------------------------- Lenz


def lenz(method: str, path: str, key: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "lenz-docs-check",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        raise SystemExit(f"Lenz API {method} {path} failed: HTTP {e.code} {detail}") from None


def review(text: str, key: str, max_checks: int, timeout: int) -> dict:
    job = lenz("POST", "/review", key, {"text": text, "max_checks": max_checks, "suggest_edits": True})
    review_id = job.get("review_id") or job.get("id")
    if not review_id:
        raise SystemExit(f"Lenz API POST /review returned no review_id; keys: {sorted(job)}")
    if job.get("status") in ("completed", "failed"):
        return job
    deadline = time.time() + timeout
    wait = 5
    while time.time() < deadline:
        time.sleep(wait)
        res = lenz("GET", f"/reviews/{review_id}", key)
        if res.get("status") == "failed":
            print(f"::warning::Lenz review {review_id} failed: {res.get('error') or res.get('message') or 'no reason given'}")
            return res
        if res.get("status") == "completed":
            return res
        wait = max(3, int(res.get("poll_after_seconds") or 5))
    raise SystemExit(f"Lenz review {review_id} did not finish in {timeout}s")


# --------------------------------------------------------------------------- report


@dataclass
class Row:
    path: str
    line: int | None
    triage: str
    verdict: str
    confidence: str
    statement: str
    rationale: str
    suggestion: str
    url: str


def triage_of(f: dict) -> str:
    """Use Lenz's triage when it sends one, else derive it from the verdict label."""
    t = (f.get("triage") or "").lower()
    if t in TRIAGE_ORDER:
        return t
    if f.get("is_issue") is False and f.get("verdict"):
        v = f["verdict"].lower()
        return "not_checked" if ("no public" in v or "not checked" in v) else "ok"
    v = (f.get("verdict") or f.get("finding_label") or "").lower()
    if not v or "not checked" in v or "no public source" in v or "unverifiable" in v:
        return "not_checked"
    if "mostly" in v or "partly" in v or "mixed" in v or "misleading" in v or "unclear" in v:
        return "review"
    if "false" in v or "inaccurate" in v or "incorrect" in v or "wrong" in v:
        return "fix"
    if "true" in v or "accurate" in v or "correct" in v or "supported" in v:
        return "ok"
    return "review"


def describe_shape(value, depth: int = 0) -> str:
    """Field names and types only (never content), to diagnose a format mismatch from the log."""
    if isinstance(value, dict):
        if depth >= 4:
            return "{…}"
        return "{" + ", ".join(f"{k}: {describe_shape(v, depth + 1)}" for k, v in sorted(value.items())) + "}"
    if isinstance(value, list):
        return f"[{len(value)} x {describe_shape(value[0], depth + 1)}]" if value else "[]"
    return type(value).__name__


def findings_of(result: dict) -> list[dict]:
    """One flat dict per checked claim, from either response format.

    The MCP tool returns `findings`. The REST API returns `claims` (each with
    nested `result`, `assessment` and `verification` objects) plus `issues`,
    the claims with a problem, keyed by `claim_index`. Nested values are
    layered so the most specific one wins: verification < assessment <
    result < the claim itself < its issue entry.
    """
    if result.get("findings"):
        return list(result["findings"])
    issues = {i.get("claim_index"): i for i in result.get("issues") or [] if isinstance(i, dict)}
    out = []
    for c in result.get("claims") or []:
        if not isinstance(c, dict):
            continue
        flat: dict = {}
        for layer in ("verification", "assessment", "result"):
            if isinstance(c.get(layer), dict):
                flat.update({k: v for k, v in c[layer].items() if v not in (None, "", [], {})})
        flat.update({k: v for k, v in c.items() if v not in (None, "", [], {})})
        issue = issues.get(c.get("index"))
        if issue:
            flat.update({k: v for k, v in issue.items() if v not in (None, "", [], {})})
            flat.setdefault("is_issue", True)
        flat.setdefault("statement", flat.get("claim") if isinstance(flat.get("claim"), str) else "")
        if "suggestion" not in flat:
            edits = flat.get("suggested_edits")
            rewrite = flat.get("suggested_rewrite") or (edits.get("rewrite") if isinstance(edits, dict) else None)
            if rewrite:
                flat["suggestion"] = {"rewrite": rewrite}
        out.append(flat)
    return out


def rows_from(result: dict, ex: Excerpt) -> list[Row]:
    rows = []
    for f in findings_of(result):
        pos = (f.get("positions") or [{}])[0]
        sug = f.get("suggestion") or {}
        fact = f.get("fact") if isinstance(f.get("fact"), dict) else {}
        statement = (f.get("statement") or pos.get("text") or f.get("reference") or "").strip()
        start = pos.get("start")
        if start is None and statement:
            found = ex.text.find(statement[:60])
            start = found if found >= 0 else None
        rows.append(
            Row(
                path=ex.path,
                line=ex.line_at(start),
                triage=triage_of(f),
                verdict=f.get("verdict") or f.get("finding_label") or "",
                confidence=f.get("confidence") or "",
                statement=statement,
                rationale=(f.get("rationale") or f.get("reason") or "").strip(),
                suggestion=(sug.get("rewrite") or "").strip() if isinstance(sug, dict) else str(sug).strip(),
                url=f.get("lenz_url") or f.get("url") or f.get("verification_url") or fact.get("url") or "",
            )
        )
    return rows


def _cell(s: str, limit: int = 300) -> str:
    s = " ".join(s.split()).replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def render(rows: list[Row], files: int, checks: int) -> str:
    rows = sorted(rows, key=lambda r: (TRIAGE_ORDER.get(r.triage, 9), r.path, r.line or 0))
    count = {t: sum(r.triage == t for r in rows) for t in TRIAGE_ORDER}
    out = [
        MARKER,
        "### Lenz fact check",
        "",
        f"{len(rows)} findings in the changed paragraphs of {files} file(s): "
        f"**{count['fix']} to fix**, {count['review']} to review, {count['ok']} ok"
        + (f", {count['not_checked']} not checked" if count["not_checked"] else "")
        + f". Checks used: {checks}.",
        "",
    ]
    need = [r for r in rows if r.triage in ("fix", "review")]
    if need:
        out += ["| | Where | Verdict | Statement | Why |", "|---|---|---|---|---|"]
        for r in need:
            icon = "🔴" if r.triage == "fix" else "🟡"
            where = f"`{r.path}:{r.line}`" if r.line else f"`{r.path}`"
            verdict = r.verdict + (f" ({r.confidence})" if r.confidence else "")
            if r.url:
                verdict = f"[{verdict}]({r.url})"
            why = _cell(r.rationale)
            if r.suggestion:
                why += f"<br>**Suggestion:** {_cell(r.suggestion, 200)}"
            out.append(f"| {icon} | {where} | {verdict} | {_cell(r.statement, 200)} | {why} |")
        out.append("")
    ok = [r for r in rows if r.triage not in ("fix", "review")]
    if ok:
        out += ["<details><summary>Checked and fine, or not checked</summary>", ""]
        for r in ok:
            where = f"{r.path}:{r.line}" if r.line else r.path
            out.append(f"- `{where}` {r.verdict}: {_cell(r.statement, 160)}")
        out += ["", "</details>", ""]
    out.append(
        "<sub>Verdicts are a second pair of eyes, not a ruling: read the reason before you change the text. "
        "Powered by [Lenz](https://lenz.io).</sub>"
    )
    return "\n".join(out)


def annotate(rows: list[Row]) -> None:
    for r in rows:
        if r.triage not in ("fix", "review"):
            continue
        level = "error" if r.triage == "fix" else "warning"
        loc = f"file={r.path}" + (f",line={r.line}" if r.line else "")
        msg = f"{r.verdict} ({r.confidence}): {r.rationale}".replace("\n", " ").replace("%", "%25")
        print(f"::{level} {loc},title=Lenz fact check::{msg}")


# --------------------------------------------------------------------------- GitHub


def gh(method: str, url: str, token: str, body: dict | None = None):
    req = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read() or b"null")


def upsert_comment(body: str, token: str, repo: str, pr: int) -> None:
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    base = f"{api}/repos/{repo}/issues"
    for page in range(1, 11):
        comments = gh("GET", f"{base}/{pr}/comments?per_page=100&page={page}", token) or []
        for c in comments:
            if MARKER in (c.get("body") or ""):
                gh("PATCH", f"{base}/comments/{c['id']}", token, {"body": body})
                return
        if len(comments) < 100:
            break
    gh("POST", f"{base}/{pr}/comments", token, {"body": body})


# --------------------------------------------------------------------------- main


def env(name: str, default: str = "") -> str:
    return os.environ.get(f"INPUT_{name}", default).strip() or default


def main() -> int:
    key = env("LENZ_API_KEY")
    if not key:
        print("::error::lenz-api-key is empty. Add a LENZ_API_KEY secret (lenz.io/api-credentials).")
        return 1
    patterns = env("FILES", "**/*.md,*.md").replace("\n", ",").split(",")
    patterns = [p.strip() for p in patterns if p.strip()]
    scope = env("SCOPE", "changed")
    max_checks = int(env("MAX_CHECKS", "15"))
    max_files = int(env("MAX_FILES", "10"))
    fail_on = env("FAIL_ON", "none")
    timeout = int(env("TIMEOUT", "600"))

    event = json.load(open(os.environ["GITHUB_EVENT_PATH"])) if os.environ.get("GITHUB_EVENT_PATH") else {}
    pr = event.get("pull_request") or {}
    base = env("BASE", pr.get("base", {}).get("sha") or event.get("before") or "HEAD~1")
    head = env("HEAD", pr.get("head", {}).get("sha") or "HEAD")

    files = changed_markdown(base, head, patterns)
    if not files:
        print("No changed Markdown files match.")
        return 0
    if len(files) > max_files:
        print(f"::warning::{len(files)} files changed; checking the first {max_files} (max-files).")
        files = files[:max_files]

    rows: list[Row] = []
    checks = 0
    for path in files:
        content = git("show", f"{head}:{path}")
        changed = None if scope == "full" else added_lines(git("diff", "-U0", f"{base}...{head}", "--", path))
        ex = build_excerpt(path, content, changed)
        if len(ex.text) < 40:
            print(f"{path}: nothing checkable changed, skipped.")
            continue
        print(f"{path}: sending {len(ex.text)} characters to Lenz…")
        result = review(ex.text, key, max_checks, timeout)
        checks += int(result.get("credits_charged") or (result.get("credits") or {}).get("charged") or 0)
        found = rows_from(result, ex)
        print(f"{path}: Lenz review {result.get('review_id')}: {len(found)} claims checked.")
        if not found and result.get("status") == "completed":
            # Most likely a response format this version does not know; field names help a bug report.
            print(f"::warning::Lenz returned no claims for {path}. Response shape: {describe_shape(result)}")
        rows += found

    annotate(rows)
    body = render(rows, len(files), checks)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(body + "\n")
    token = env("GITHUB_TOKEN")
    if pr and token and env("COMMENT", "true") == "true":
        try:
            upsert_comment(body, token, os.environ["GITHUB_REPOSITORY"], pr["number"])
        except urllib.error.HTTPError as e:
            print(f"::warning::Could not comment on the PR (HTTP {e.code}). Grant `pull-requests: write`.")

    fixes = sum(r.triage == "fix" for r in rows)
    reviews = sum(r.triage == "review" for r in rows)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as fh:
            fh.write(f"fix={fixes}\nreview={reviews}\nok={len(rows) - fixes - reviews}\nchecks={checks}\n")
    if (fail_on == "fix" and fixes) or (fail_on == "review" and fixes + reviews):
        print(f"::error::Lenz found {fixes} to fix and {reviews} to review (fail-on: {fail_on}).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

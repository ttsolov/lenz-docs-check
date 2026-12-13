#!/usr/bin/env python3
"""Fact-check changed Markdown in a pull request with the Lenz API.

Only the paragraphs touched by the PR are sent, so a one-line fix in a long
document costs a few checks, not the whole file. Citations whose source sits
at the end of the document (footnotes, reference-style links, a numbered
References list) are paired with their sentence and checked against the
source itself. Findings come back as a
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
# /check exists only from this API version on. /review keeps the account's
# default version, whose response format the parser was tested against.
CHECK_API_VERSION = "2026-10-11"
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
FENCE = re.compile(r"^\s*(```|~~~)")
TRIAGE_ORDER = {"fix": 0, "review": 1, "not_checked": 2, "ok": 3}
# Verdicts of Lenz's citation verifier: does the cited source back the sentence?
CITATION_TRIAGE = {
    "supported": "ok",
    "partly supported": "review",
    "contradicted": "fix",
    "unsupported": "fix",  # not in the source, quote missing, page or DOI not found
    "not checked": "not_checked",  # paywalled or unreadable: no verdict either way
}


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


def paragraphs(lines: list[str], skip: set[int] = frozenset()) -> list[list[int]]:
    """Runs of non-blank lines, as lists of 0-based line indexes.

    Fenced code blocks are left out (Lenz checks facts, not how code behaves),
    and so are the lines in `skip`, which end a paragraph like a blank line.
    """
    blocks: list[list[int]] = []
    current: list[int] = []
    in_fence = False
    for i, line in enumerate(lines):
        if FENCE.match(line):
            in_fence = not in_fence
            if current:
                blocks.append(current)
                current = []
            continue
        if in_fence or not line.strip() or i in skip:
            if current:
                blocks.append(current)
                current = []
            continue
        current.append(i)
    if current:
        blocks.append(current)
    return blocks


def build_excerpt(path: str, content: str, changed: set[int] | None, skip: set[int] = frozenset()) -> Excerpt:
    """Paragraphs of `content` that contain a changed line (all of them if `changed` is None).

    `skip` holds 0-based indexes of lines never sent, such as a reference list
    whose citations are checked on their own (see `find_citations`).
    """
    lines = content.splitlines()
    blocks = paragraphs(lines, skip)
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


# --------------------------------------------------------------------------- citations
#
# Lenz pairs a citation with its sentence when the link sits inline. Sources
# kept at the end of a document (footnotes, reference-style links, a numbered
# "References" list) are cut off from the sentence that cites them, and only
# the changed paragraphs are sent anyway. So the action resolves those markers
# itself and asks Lenz's citation verifier whether each source supports the
# sentence that cites it: one check per (sentence, source) pair.

SOURCE_HEADINGS = {
    "references", "reference", "sources", "source", "bibliography", "works cited",
    "citations", "footnotes", "literature", "източници", "литература", "библиография",
}
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
FOOTNOTE_DEF = re.compile(r"^ {0,3}\[\^([^\]\s]+)\]:\s*(.*)$")
LINK_DEF = re.compile(r"^ {0,3}\[([^\]^][^\]]*)\]:\s*(\S.*)$")
LIST_ENTRY = re.compile(r"^\s*(?:[-*+]\s+)?(?:\[(\d+)\]|(\d+)[.)])\s+(.*)$")
URL = re.compile(r"https?://[^\s<>\"'\]]+")
DOI = re.compile(r"\b(10\.\d{4,9}/[^\s<>\"'\]]+)")
# [^note] | [text][label] or [text][] | [1], [1, 3], [2-4] | [label]
CITE_MARK = re.compile(
    r"\[\^([^\]\s]+)\]"
    r"|(?<!!)\[([^\]]+)\]\[([^\]]*)\]"
    r"|\[(\d+(?:\s*[,;–-]\s*\d+)*)\](?![(\[:])"
    r"|(?<![!\]])\[([^\]^]+)\](?![(\[:])"
)
INLINE_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
SENTENCE_END = re.compile(r"(?<=[.!?])([\"”’')]*(?:\[\^?[^\]]+\])*)\s+(?=[\"“‘(\[]?[A-ZА-Я0-9])")
QUOTED = re.compile(r"[\"“]([^\"”]{12,300})[\"”]")


def _trim_url(url: str) -> str:
    url = url.rstrip(".,;:!?>")
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1].rstrip(".,;:!?")
    return url


@dataclass
class Source:
    """One entry of a document's reference apparatus."""

    label: str  # as a reader sees it: [^1], [nature], [3]
    text: str
    lines: list[int]  # 1-based lines where it is defined
    url: str | None = None
    doi: str | None = None


def _source(label: str, text: str, lines: list[int]) -> Source:
    src = Source(label=label, text=" ".join(text.split()), lines=lines)
    doi = DOI.search(text)
    url = URL.search(text)
    if url:
        src.url = _trim_url(url.group(0))
        if "doi.org/" in src.url:
            src.doi, src.url = src.url.split("doi.org/", 1)[1], None
    if not src.url and not src.doi and doi:
        src.doi = doi.group(1).rstrip(".,;:)")
    return src


def find_sources(lines: list[str]) -> tuple[dict[str, Source], set[int]]:
    """Footnote definitions, reference-style link definitions and numbered
    entries under a References/Sources heading, keyed the way markers name them
    (`^id`, lower-cased label, or the number). Also returns the 0-based indexes
    of every line that belongs to them, so they are not sent as prose."""
    sources: dict[str, Source] = {}
    skip: set[int] = set()
    in_fence = False
    section_level = 0  # >0 while inside a sources section
    position = 0  # list position inside the section, for lists numbered 1. 1. 1.
    last: Source | None = None
    for i, line in enumerate(lines):
        if FENCE.match(line):
            in_fence = not in_fence
        if in_fence:
            last = None
            continue
        h = HEADING.match(line)
        if h:
            level, title = len(h.group(1)), h.group(2).strip().strip("*_:").strip().lower()
            if title in SOURCE_HEADINGS:
                section_level, position = level, 0
                skip.add(i)
            elif section_level and level <= section_level:
                section_level = 0
            last = None
            continue
        if not line.strip():
            continue
        if last and line[:1] in (" ", "\t") and not LIST_ENTRY.match(line):
            last.text += " " + line.strip()  # continuation of a footnote or entry
            last.lines.append(i + 1)
            refreshed = _source(last.label, last.text, last.lines)
            last.url, last.doi = last.url or refreshed.url, last.doi or refreshed.doi
            skip.add(i)
            continue
        last = None
        m = FOOTNOTE_DEF.match(line)
        if m:
            last = sources.setdefault("^" + m.group(1).lower(), _source(f"[^{m.group(1)}]", m.group(2), [i + 1]))
            skip.add(i)
            continue
        m = LINK_DEF.match(line)
        if m:
            last = sources.setdefault(m.group(1).strip().lower(), _source(f"[{m.group(1).strip()}]", m.group(2), [i + 1]))
            skip.add(i)
            continue
        if section_level:
            skip.add(i)
            m = LIST_ENTRY.match(line)
            position += 1
            if m:
                number = m.group(1) or m.group(2)
                key = number if number not in sources else str(position)
                last = sources.setdefault(key, _source(f"[{key}]", m.group(3), [i + 1]))
    return sources, skip


def _keys(m: re.Match) -> list[str]:
    if m.group(1):
        return ["^" + m.group(1).lower()]
    if m.group(2) is not None:
        return [(m.group(3) or m.group(2)).strip().lower()]
    if m.group(4):
        keys: list[str] = []
        for part in re.split(r"\s*[,;]\s*", m.group(4)):
            span = re.fullmatch(r"(\d+)\s*[–-]\s*(\d+)", part.strip())
            if span and 0 <= int(span[2]) - int(span[1]) <= 10:
                keys += [str(n) for n in range(int(span[1]), int(span[2]) + 1)]
            else:
                keys.append(part.strip())
        return keys
    return [m.group(5).strip().lower()]


def _plain(sentence: str) -> str:
    """The sentence as a reader sees it: markers dropped, link text kept."""
    def keep(m: re.Match) -> str:
        if m.group(2) is not None:
            return m.group(2)
        if m.group(5) is not None and not re.fullmatch(r"\d+", m.group(5)):
            return m.group(5)
        return ""

    s = INLINE_LINK.sub(lambda m: m.group(1), sentence)
    s = CITE_MARK.sub(keep, s)
    s = re.sub(r"^\s*(?:>\s*)*(?:[-*+]|\d+[.)])\s+", "", s)
    s = s.replace("**", "").replace("__", "").replace("`", "")
    s = re.sub(r"\s+([.,;:!?])", r"\1", " ".join(s.split()))
    return s.strip()


@dataclass
class Citation:
    path: str
    line: int
    statement: str
    source: Source
    quotes: list[str] = field(default_factory=list)

    def item(self) -> dict:
        item: dict = {"statement": self.statement[:2000]}
        if self.source.url:
            item["url"] = self.source.url
        else:
            item["doi"] = self.source.doi
        if self.quotes:
            item["quotes"] = self.quotes[:3]
        return item


def find_citations(path: str, content: str, changed: set[int] | None) -> tuple[list[Citation], set[int], list[str]]:
    """Sentences in changed paragraphs that cite a source defined elsewhere in
    the document, paired with that source. A sentence anywhere in the file is
    also included when the definition of a source it cites changed (a fixed
    or replaced link). Returns the pairs, the reference lines to keep out of
    the prose review, and the labels of cited sources with no URL or DOI."""
    lines = content.splitlines()
    sources, skip = find_sources(lines)
    if not sources:
        return [], set(), []
    changed_keys = {k for k, s in sources.items() if changed is not None and any(n in changed for n in s.lines)}
    out: list[Citation] = []
    seen: set[tuple] = set()
    no_link: list[str] = []
    for block in paragraphs(lines, skip):
        block_changed = changed is None or any(i + 1 in changed for i in block)
        if not block_changed and not changed_keys:
            continue
        text = " ".join(lines[i] for i in block)  # same length per line + 1, so offsets map to lines
        starts, offset = [], 0
        for i in block:
            starts.append((offset, i + 1))
            offset += len(lines[i]) + 1
        cut = [0] + [m.end(1) for m in SENTENCE_END.finditer(text)] + [len(text)]
        for a, b in zip(cut, cut[1:]):
            sentence = text[a:b]
            statement = _plain(sentence)
            if len(statement) < 20:
                continue
            line = next((n for o, n in reversed(starts) if o <= a + len(sentence) - len(sentence.lstrip())), block[0] + 1)
            quotes = [q.strip() for q in QUOTED.findall(statement)]
            for m in CITE_MARK.finditer(sentence):
                for key in _keys(m):
                    src = sources.get(key)
                    if not src or not (block_changed or key in changed_keys):
                        continue
                    if not src.url and not src.doi:
                        if src.label not in no_link:
                            no_link.append(src.label)
                        continue
                    sig = (statement, src.url, src.doi)
                    if sig not in seen:
                        seen.add(sig)
                        out.append(Citation(path, line, statement, src, quotes))
    return out, skip, no_link


# --------------------------------------------------------------------------- Lenz


def lenz(method: str, path: str, key: str, body: dict | None = None, version: str | None = None) -> dict:
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "User-Agent": "lenz-docs-check",
    }
    if version:
        headers["X-Lenz-API-Version"] = version
    req = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        raise SystemExit(f"Lenz API {method} {path} failed: HTTP {e.code} {detail}") from None


def _wait(job: dict, kind: str, poll_path: str, key: str, timeout: int, version: str | None = None) -> dict:
    """Poll a queued review or check until it ends, at the pace Lenz asks for."""
    job_id = job.get(f"{kind}_id") or job.get("id")
    if job.get("status") in ("completed", "failed", "cancelled"):
        return job
    if not job_id:
        raise SystemExit(f"Lenz API returned no {kind}_id; keys: {sorted(job)}")
    deadline = time.time() + timeout
    wait = int(job.get("poll_after_seconds") or 5)
    while time.time() < deadline:
        time.sleep(max(3, wait))
        res = lenz("GET", f"{poll_path}/{job_id}", key, version=version)
        if res.get("status") in ("failed", "cancelled"):
            reason = res.get("failure") or res.get("error") or res.get("message") or "no reason given"
            print(f"::warning::Lenz {kind} {job_id} {res['status']}: {reason}")
            return res
        if res.get("status") == "completed":
            return res
        wait = int(res.get("poll_after_seconds") or 5)
    raise SystemExit(f"Lenz {kind} {job_id} did not finish in {timeout}s")


def review(text: str, key: str, max_checks: int, timeout: int) -> dict:
    job = lenz("POST", "/review", key, {"text": text, "max_checks": max_checks, "suggest_edits": True})
    return _wait(job, "review", "/reviews", key, timeout)


def check_citations(cites: list[Citation], key: str, timeout: int) -> tuple[list[tuple[Citation, dict]], int]:
    """Ask the citation verifier whether each source supports its sentence.

    `POST /check` takes up to 20 items per call and costs one check per
    citation it reads. Findings come back in item order with a 0-based `index`.
    """
    pairs: list[tuple[Citation, dict]] = []
    charged = 0
    for n in range(0, len(cites), 20):
        batch = cites[n : n + 20]
        body = {"verifier": "citation", "items": [c.item() for c in batch]}
        job = lenz("POST", "/check", key, body, version=CHECK_API_VERSION)
        res = _wait(job, "check", "/checks", key, timeout, version=CHECK_API_VERSION)
        charged += credits_of(res)
        findings = [f for f in res.get("findings") or [] if isinstance(f, dict)]
        by_index = {f.get("index"): f for f in findings if isinstance(f.get("index"), int)}
        for i, c in enumerate(batch):
            f = by_index.get(i) or (findings[i] if i < len(findings) and "index" not in findings[i] else None)
            if f is None:
                f = {"verdict": "Not checked", "rationale": "Lenz returned no finding for this citation."}
            pairs.append((c, f))
    return pairs, charged


def credits_of(result: dict) -> int:
    credits = result.get("credits")
    return int(result.get("credits_charged") or (credits.get("charged") if isinstance(credits, dict) else 0) or 0)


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
    source: str = ""  # Markdown link to the cited source, for citation checks


def triage_of(f: dict) -> str:
    """Use Lenz's triage when it sends one, else derive it from the verdict label."""
    t = (f.get("triage") or "").lower()
    if t in TRIAGE_ORDER:
        return t
    v = (f.get("verdict") or f.get("finding_label") or "").strip().lower()
    if v in CITATION_TRIAGE:  # before the substring rules: "unsupported" contains "supported"
        return CITATION_TRIAGE[v]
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


def citation_rows(pairs: list[tuple[Citation, dict]]) -> list[Row]:
    rows = []
    for c, f in pairs:
        detail = f.get("citation") if isinstance(f.get("citation"), dict) else {}
        reason = (detail.get("reason") or "").replace("_", " ")
        rationale = (f.get("rationale") or detail.get("hint") or reason or "").strip()
        if reason and reason not in rationale.lower():
            rationale = f"{rationale} ({reason})" if rationale else reason
        target = c.source.url or f"https://doi.org/{c.source.doi}"
        rows.append(
            Row(
                path=c.path,
                line=c.line,
                triage=triage_of(f),
                verdict=f.get("verdict") or f.get("finding_label") or "Not checked",
                confidence=f.get("confidence") or "",
                statement=c.statement,
                rationale=rationale,
                suggestion=(detail.get("snippet") or "").strip() if triage_of(f) != "ok" else "",
                url=f.get("lenz_url") or f.get("url") or "",
                source=f"[{c.source.label}]({target})",
            )
        )
    return rows


def _cell(s: str, limit: int = 300) -> str:
    s = " ".join(s.split()).replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def render(rows: list[Row], files: int, checks: int, notes: list[str] | None = None) -> str:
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
    cited = sum(bool(r.source) for r in rows)
    if cited:
        out += [
            f"{cited} of these are citations to sources listed at the end of a document "
            "(footnotes, reference links, a numbered list): Lenz read each source to see if it backs its sentence.",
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
            if r.source:
                why = f"Cites {r.source}. {why}"
                if r.suggestion:
                    why += f"<br>**Source says:** {_cell(r.suggestion, 200)}"
            elif r.suggestion:
                why += f"<br>**Suggestion:** {_cell(r.suggestion, 200)}"
            out.append(f"| {icon} | {where} | {verdict} | {_cell(r.statement, 200)} | {why} |")
        out.append("")
    ok = [r for r in rows if r.triage not in ("fix", "review")]
    if ok:
        out += ["<details><summary>Checked and fine, or not checked</summary>", ""]
        for r in ok:
            where = f"{r.path}:{r.line}" if r.line else r.path
            cites = f" (cites {r.source})" if r.source else ""
            why = f" Why: {_cell(r.rationale, 200)}" if r.triage == "not_checked" and r.rationale else ""
            out.append(f"- `{where}` {r.verdict}: {_cell(r.statement, 160)}{cites}{why}")
        out += ["", "</details>", ""]
    for note in notes or []:
        out += [f"<sub>{note}</sub>", ""]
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
        conf = f" ({r.confidence})" if r.confidence else ""
        cites = f" Cites {r.source}." if r.source else ""
        msg = f"{r.verdict}{conf}:{cites} {r.rationale}".replace("\n", " ").replace("%", "%25")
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
    max_citations = int(env("MAX_CITATIONS", "10"))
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
    notes: list[str] = []
    checks = 0
    for path in files:
        content = git("show", f"{head}:{path}")
        changed = None if scope == "full" else added_lines(git("diff", "-U0", f"{base}...{head}", "--", path))
        cites: list[Citation] = []
        skip: set[int] = set()
        if max_citations > 0:
            cites, skip, no_link = find_citations(path, content, changed)
            if no_link:
                notes.append(f"`{path}`: cited without a URL or DOI, so not checked: {', '.join(no_link[:10])}.")
            if len(cites) > max_citations:
                print(f"::warning::{path}: {len(cites)} citations to check; checking the first {max_citations} (max-citations).")
                notes.append(f"`{path}`: {len(cites) - max_citations} more citations not checked (max-citations: {max_citations}).")
                cites = cites[:max_citations]
        ex = build_excerpt(path, content, changed, skip)
        if len(ex.text) >= 40:
            print(f"{path}: sending {len(ex.text)} characters to Lenz…")
            result = review(ex.text, key, max_checks, timeout)
            checks += credits_of(result)
            found = rows_from(result, ex)
            print(f"{path}: Lenz review {result.get('review_id')}: {len(found)} claims checked.")
            if not found and result.get("status") == "completed":
                # Most likely a response format this version does not know; field names help a bug report.
                print(f"::warning::Lenz returned no claims for {path}. Response shape: {describe_shape(result)}")
            rows += found
        elif not cites:
            print(f"{path}: nothing checkable changed, skipped.")
            continue
        if cites:
            print(f"{path}: checking {len(cites)} citation(s) to sources at the end of the document…")
            try:
                pairs, charged = check_citations(cites, key, timeout)
            except SystemExit as e:  # the prose review already ran: report it rather than lose it
                print(f"::warning::{path}: citation check failed: {e}")
                notes.append(f"`{path}`: citations could not be checked ({_cell(str(e), 160)}).")
                continue
            checks += charged
            rows += citation_rows(pairs)

    annotate(rows)
    body = render(rows, len(files), checks, notes)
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

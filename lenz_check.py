#!/usr/bin/env python3
"""Fact-check changed Markdown with the Lenz API: in a pull request, on a
push, or from the command line (`lenz_check.py --help`).

Only the paragraphs touched by the PR are sent, so a one-line fix in a long
document costs a few checks, not the whole file. Citations whose source sits
at the end of the document (footnotes, reference-style links, a numbered
References list) are paired with their sentence and checked against the
source itself. Findings come back as a
single (updated) PR comment and as inline annotations on the changed lines.
On a push they go to one open issue per branch instead.

Spending is capped per run (`max-credits`), rate limits and outages are
retried with backoff, and verdicts of paragraphs that did not change since the
last push are reused from the PR comment instead of being paid for again.

Standard library only, so the action needs no install step.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zlib
from dataclasses import dataclass, field

API = os.environ.get("LENZ_API_URL", "https://lenz.io/api/v1")
MARKER = "<!-- lenz-docs-check -->"
CACHE_TAG = re.compile(r"<!-- lenz-cache v1 sig=([0-9a-f]{64}) data=([A-Za-z0-9+/=]+) -->")
# Comments the action may read its cache from, or update: its own (the default
# token posts as github-actions[bot]) or those of people with write access.
TRUSTED_AUTHORS = {"github-actions[bot]"}
TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
GITHUB_COMMENT_LIMIT = 65536
# Lenz says to retry these after Retry-After: rate limit / review already in
# flight (429) and providers down or no capacity (503). 500 and 504 are taken
# as transient too. 402 (out of credits) never succeeds on retry.
RETRY_STATUS = {429, 500, 503, 504}
# Sent on every request, as Lenz asks. Without it Lenz answers in the
# account's default version, which it removes on 2027-02-01; /check and
# supplied_sources exist only from this version on.
API_VERSION = "2026-10-11"
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
FENCE_OPEN = re.compile(r"^\s*(`{3,}(?=[^`]*$)|~{3,})")
YAML_LINE = re.compile(r"^(\s|-|#|[\w\"'.-]+\s*:(\s|$))")
FRONT_MATTER_END = re.compile(r"^(---|\.\.\.)\s*$")
TRIAGE_ORDER = {"fix": 0, "review": 1, "not_checked": 2, "ok": 3}
# Verdicts of Lenz's citation verifier: does the cited source back the sentence?
CITATION_TRIAGE = {
    "supported": "ok",
    "partly supported": "review",
    "contradicted": "fix",
    "unsupported": "fix",  # not in the source, quote missing, page or DOI not found
    "not checked": "not_checked",  # paywalled or unreadable: no verdict either way
}
# Why Lenz could not check a cited source, or why it found it unsupported
# (`citation.reason`). Unknown reasons are shown as Lenz sends them.
CITATION_REASONS = {
    "blocked": "the site blocked Lenz's reader (bot protection); open the link yourself",
    "no_text": "Lenz found no readable text on the page",
    "partial_text": "Lenz could read only part of the page",
    "login_required": "the page needs a login or a subscription",
    "unsupported_site": "Lenz cannot read this site",
    "no_statement": "no sentence cites this source",
    "invalid_url": "the link is not a valid URL",
    "page_not_found": "the page was not found",
    "doi_not_found": "the DOI was not found",
    "not_in_source": "the source does not say this",
    "quote_not_in_source": "the quoted words are not in the source",
    "metadata_mismatch": "the title, authors or date do not match the source",
}


def warn(message: str) -> None:
    """A warning: a workflow annotation in GitHub Actions, plain text elsewhere."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::{message}")
    else:
        print(f"warning: {message}", file=sys.stderr)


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


def code_lines(lines: list[str]) -> set[int]:
    """0-based indexes of lines that are not prose: fenced code blocks, fence lines
    included, and YAML front matter at the top of the file.

    A fence may be indented (inside a list item). It closes only on the same character, at least as long and with nothing
    after it (CommonMark), so ```` can hold ``` inside it; an unclosed fence runs to the end.
    """
    out: set[int] = set()
    start = 0
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if FRONT_MATTER_END.match(lines[i])), None)
        # Only YAML-looking lines: a `---` rule above prose is not front matter.
        if end is not None and all(YAML_LINE.match(x) for x in lines[1:end] if x.strip()):
            out.update(range(end + 1))
            start = end + 1
    fence = ""
    for i in range(start, len(lines)):
        line = lines[i]
        if fence:
            out.add(i)
            if re.fullmatch(rf"\s*{re.escape(fence[0])}{{{len(fence)},}}\s*", line):
                fence = ""
            continue
        m = FENCE_OPEN.match(line)
        if m:
            fence = m.group(1)
            out.add(i)
    return out


def paragraphs(lines: list[str], skip: set[int] = frozenset()) -> list[list[int]]:
    """Runs of non-blank lines, as lists of 0-based line indexes.

    Fenced code blocks and front matter are left out (Lenz checks facts, not how
    code behaves), and so are the lines in `skip`, which end a paragraph like a blank line.
    """
    blocks: list[list[int]] = []
    current: list[int] = []
    code = code_lines(lines)
    for i, line in enumerate(lines):
        if i in code or not line.strip() or i in skip:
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
    return excerpt_of(path, lines, selected_blocks(lines, changed, skip))


def selected_blocks(lines: list[str], changed: set[int] | None, skip: set[int] = frozenset()) -> list[list[int]]:
    """Paragraphs (as 0-based line indexes) that contain a changed line, or all of them."""
    return [b for b in paragraphs(lines, skip) if changed is None or any(i + 1 in changed for i in b)]


def excerpt_of(path: str, lines: list[str], blocks: list[list[int]]) -> Excerpt:
    ex = Excerpt(path=path)
    parts: list[str] = []
    offset = 0
    for block in blocks:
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
    # core.quotePath=false: a path like docs/кула.md comes back as itself, not "docs/\\320\\272…".
    return subprocess.run(["git", "-c", "core.quotePath=false", *args], check=True, capture_output=True,
                          text=True, encoding="utf-8", errors="replace").stdout


def changed_markdown(revs: list[str], patterns: list[str], exclude: list[str] = ()) -> list[str]:
    """Added or modified files matching `patterns` in `git diff <revs>`.

    `revs` is `[base...head]` for a PR (what the branch changed since it left
    its base), `[before, after]` for a push and `[ref]` for the working tree.
    """
    # Renamed files count too (status R): moved and edited, they were skipped before.
    RENAMED.clear()
    fields = git("diff", "--name-status", "-z", "--find-renames", "--diff-filter=AMR", *revs).split("\0")
    names, i = [], 0
    while i < len(fields) and fields[i]:
        if fields[i].startswith("R"):
            RENAMED[fields[i + 2]] = fields[i + 1]
            names.append(fields[i + 2])
            i += 3
        else:
            names.append(fields[i + 1])
            i += 2
    return matching(names, patterns, exclude)


RENAMED: dict[str, str] = {}  # new path -> old path, from the last changed_markdown()


def diff_of(revs: list[str], path: str) -> str:
    """`git diff -U0` of one file; for a renamed file, against its old path, so
    only the lines it changed count as changed."""
    return git("diff", "-U0", "--find-renames", *revs, "--", *([RENAMED[path]] if path in RENAMED else []), path)


def matching(paths: list[str], patterns: list[str], exclude: list[str] = ()) -> list[str]:
    """Paths that match a pattern of `files` and none of `exclude`."""
    return [p for p in paths if any(glob_match(p, pat) for pat in patterns)
            and not any(glob_match(p, pat) for pat in exclude)]


def skip_pattern(value: str) -> re.Pattern | None:
    """The `skip-lines` regular expression, or None when it is empty."""
    return re.compile(value) if value else None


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
UNNUMBERED = re.compile(r"^\s*[-*+]\s+\S")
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
    code = code_lines(lines)
    section_level = 0  # >0 while inside a sources section
    position = 0  # list position inside the section, for lists numbered 1. 1. 1.
    last: Source | None = None
    for i, line in enumerate(lines):
        if i in code:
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
            m = LIST_ENTRY.match(line)
            if not m and not UNNUMBERED.match(line):
                continue  # prose under a Sources heading is sent like any paragraph
            skip.add(i)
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


def cited_keys(lines: list[str], block: list[int], sources: dict[str, Source]) -> set[str]:
    """Keys of the end-of-document sources that a paragraph cites."""
    if not sources:
        return set()
    text = " ".join(lines[i] for i in block)
    return {k for m in CITE_MARK.finditer(text) for k in _keys(m) if k in sources}


def citation_count(lines: list[str], block: list[int], sources: dict[str, Source]) -> int:
    """How many citations to end-of-document sources a paragraph makes; Lenz
    checks each occurrence, so `[1]` cited by two sentences counts twice."""
    text = " ".join(lines[i] for i in block)
    return sum(k in sources for m in CITE_MARK.finditer(text) for k in _keys(m)) if sources else 0


def reference_blocks(lines: list[str], sources: dict[str, Source], keys: set[str]) -> list[list[int]]:
    """The definitions of `keys` as blocks of 0-based line indexes, in document
    order, so Lenz can read `[^1]: https://...` or `1. Title. https://...` as the
    source a marker names. Entries under a References heading stay together under
    it, as a list; every footnote or link definition gets a block of its own,
    since Lenz reads definitions on consecutive lines as one reference."""
    blocks: list[list[int]] = []
    headings: dict[int, list[int]] = {}  # heading line -> its block
    for key in sorted(keys, key=lambda k: sources[k].lines[0]):
        own = [n - 1 for n in sources[key].lines]
        heading = None
        for j in range(own[0] - 1, -1, -1):
            h = HEADING.match(lines[j])
            if h:
                if h.group(2).strip().strip("*_:").strip().lower() in SOURCE_HEADINGS:
                    heading = j
                break
        if heading is None:
            blocks.append(own)
        elif heading in headings:
            headings[heading] += own
        else:
            headings[heading] = [heading] + own
            blocks.append(headings[heading])
    return blocks


# --------------------------------------------------------------------------- Lenz


class LenzError(Exception):
    """A Lenz call that did not succeed, after any retries."""

    def __init__(self, message: str, status: int | None = None, code: str = "", body: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.body = status, code, body or {}

    @property
    def out_of_credits(self) -> bool:
        return self.status == 402 or self.code in ("no_credits", "insufficient_credits")

    @property
    def fatal(self) -> bool:
        """No later call in this run can succeed either."""
        return self.out_of_credits or self.status in (401, 403)


def _retry_after(e: urllib.error.HTTPError, body: dict, attempt: int) -> float:
    for value in (e.headers.get("Retry-After") if e.headers else None, body.get("retry_after")):
        try:
            if value is not None:
                return min(float(value), 120.0)
        except (TypeError, ValueError):
            pass
    return min(2.0 * 2**attempt, 60.0) + random.uniform(0, 1)


def lenz(method: str, path: str, key: str, body: dict | None = None) -> dict:
    """Call the Lenz API, retrying rate limits and outages with backoff.

    A POST carries one Idempotency-Key for all its attempts, so a retry after a
    dropped connection cannot start (and bill) the same review twice.
    """
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "User-Agent": "lenz-docs-check",
        "X-Lenz-API-Version": API_VERSION,
    }
    if method == "POST":
        headers["Idempotency-Key"] = uuid.uuid4().hex
    data = json.dumps(body).encode() if body is not None else None
    retries = int(os.environ.get("LENZ_RETRIES", "4"))
    for attempt in range(retries + 1):
        req = urllib.request.Request(API + path, method=method, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                err = json.loads(raw) if raw else {}
            except ValueError:
                err = {}
            err = err if isinstance(err, dict) else {}
            if e.code in RETRY_STATUS and attempt < retries:
                wait = _retry_after(e, err, attempt)
                print(f"Lenz API {method} {path}: HTTP {e.code}, retrying in {wait:.0f}s ({attempt + 1}/{retries})…")
                time.sleep(wait)
                continue
            detail = str(err.get("detail") or raw[:300] or e.reason)
            raise LenzError(f"Lenz API {method} {path} failed: HTTP {e.code} {detail}", e.code, str(err.get("code") or ""), err) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt < retries:
                wait = min(2.0 * 2**attempt, 60.0)
                print(f"Lenz API {method} {path}: {e}, retrying in {wait:.0f}s ({attempt + 1}/{retries})…")
                time.sleep(wait)
                continue
            raise LenzError(f"Lenz API {method} {path} failed: {e}") from None
    raise AssertionError("unreachable")


def _wait(job: dict, kind: str, poll_path: str, key: str, timeout: int) -> dict:
    """Poll a queued review or check until it ends, at the pace Lenz asks for."""
    job_id = job.get(f"{kind}_id") or job.get("id")
    if job.get("status") in ("completed", "failed", "cancelled"):
        return job
    if not job_id:
        raise LenzError(f"Lenz API returned no {kind}_id; keys: {sorted(job)}")
    deadline = time.time() + timeout
    wait = int(job.get("poll_after_seconds") or 5)
    while time.time() < deadline:
        time.sleep(max(3, wait))
        res = lenz("GET", f"{poll_path}/{job_id}", key)
        if res.get("status") in ("failed", "cancelled"):
            failure = res.get("failure") if isinstance(res.get("failure"), dict) else {}
            if failure.get("code") == "insufficient_credits":
                raise LenzError(f"Lenz {kind} {job_id} failed: not enough credits", 402, "insufficient_credits", failure)
            reason = failure.get("detail") or failure.get("code") or res.get("error") or res.get("message") or "no reason given"
            warn(f"Lenz {kind} {job_id} {res['status']}: {reason}")
            return res
        if res.get("status") == "completed":
            return res
        wait = int(res.get("poll_after_seconds") or 5)
    raise LenzError(f"Lenz {kind} {job_id} did not finish in {timeout}s", code="timeout")


def review(text: str, key: str, max_checks: int, timeout: int, sources: list[dict] | None = None,
           language: str = "auto") -> dict:
    body: dict = {"text": text, "max_checks": max_checks, "suggest_edits": True}
    if language:  # omitted, Lenz answers in English whatever the draft's language
        body["language"] = language
    if sources:
        body["supplied_sources"] = sources
    job = lenz("POST", "/review", key, body)
    return _wait(job, "review", "/reviews", key, timeout)


def credits_of(result: dict) -> int | None:
    """Credits Lenz says a call charged, or None when the response does not say."""
    credits = result.get("credits")
    value = result.get("credits_charged")
    if value is None and isinstance(credits, dict):
        value = credits.get("charged")
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def out_of_credits_message(e: LenzError) -> str:
    left = e.body.get("credits_remaining")
    cost = e.body.get("cost")
    parts = ["**The Lenz account is out of credits**, so the rest was not checked."]
    if left is not None:
        parts.append(f"Credits left: {left}" + (f", this call needed {cost}." if cost is not None else "."))
    url = e.body.get("upgrade_url")
    parts.append(f"[Add credits]({url})." if isinstance(url, str) and url.startswith("https://") else "Add credits at [lenz.io](https://lenz.io).")
    return " ".join(parts)


# --------------------------------------------------------------------------- supplied sources


def load_supplied_sources(patterns: list[str], ref: str) -> tuple[list[dict], list[str]]:
    """Files matching `patterns`, read at `ref`, as Lenz `supplied_sources`.

    Read from the PR base, not its head, so a pull request cannot vouch for
    its own claims by adding a source that agrees with them. Lenz takes up to
    50 sources and 500,000 characters in all.
    """
    if not patterns:
        return [], []
    try:
        names = git("ls-tree", "-r", "--name-only", ref).splitlines()
    except subprocess.CalledProcessError:
        return [], [f"Supplied sources not read: `{ref}` is not in the checkout (use `fetch-depth: 0`)."]
    sources: list[dict] = []
    notes: list[str] = []
    total = 0
    for name in names:
        if not any(glob_match(name, p) for p in patterns):
            continue
        if len(sources) == 50:
            notes.append("Only the first 50 supplied sources were sent (Lenz's limit).")
            break
        try:
            text = git("show", f"{ref}:{name}")
        except (subprocess.CalledProcessError, UnicodeDecodeError):
            continue
        if not text.strip():
            continue
        if total + len(text) > 500_000:
            notes.append(f"Supplied sources were cut at 500,000 characters (Lenz's limit); `{name}` and later files left out.")
            break
        total += len(text)
        sources.append({"text": text, "title": name})
    if not sources and not notes:
        notes.append(f"No supplied sources match `{', '.join(patterns)}` on the PR base.")
    return sources, notes


# --------------------------------------------------------------------------- cache
#
# Verdicts are kept per paragraph (and per citation) in the PR comment itself,
# as signed, compressed JSON in an HTML comment. A push that leaves a paragraph
# as it was reuses its verdicts instead of paying Lenz again. The signature is
# an HMAC keyed with the Lenz API key, so nobody without the secret can plant
# "all fine" verdicts in a comment. Only the entries still in use are written
# back, so the cache never outgrows the PR.


def cache_key(kind: str, text: str, salt: str) -> str:
    return hashlib.sha256(f"{kind}\0{salt}\0{' '.join(text.split())}".encode()).hexdigest()[:24]


def _sign(secret: str, data: str) -> str:
    return hmac.new(secret.encode(), data.encode(), hashlib.sha256).hexdigest()


def encode_cache(entries: dict, secret: str) -> str:
    data = base64.b64encode(zlib.compress(json.dumps({"v": 1, "e": entries}, separators=(",", ":")).encode(), 9)).decode()
    return f"<!-- lenz-cache v1 sig={_sign(secret, data)} data={data} -->"


def decode_cache(body: str, secret: str) -> dict:
    m = CACHE_TAG.search(body or "")
    if not m or not hmac.compare_digest(m.group(1), _sign(secret, m.group(2))):
        return {}
    try:
        doc = json.loads(zlib.decompress(base64.b64decode(m.group(2))))
    except (ValueError, zlib.error):
        return {}
    entries = doc.get("e") if isinstance(doc, dict) and doc.get("v") == 1 else None
    return entries if isinstance(entries, dict) else {}


def row_to_cache(r: "Row", first_line: int, budget: list[int] | None = None) -> dict:
    d = {"t": r.triage, "v": r.verdict, "c": r.confidence, "s": r.statement[:300], "r": r.rationale[:400],
         "g": r.suggestion[:300], "u": r.url, "o": r.source}
    d = {k: v for k, v in d.items() if v}
    if r.over_budget and budget:
        d["b"] = budget  # [max-checks, max-citations] of the run that left it unchecked
    if r.line is not None:
        d["d"] = r.line - first_line
    return d


def row_from_cache(path: str, d: dict, first_line: int) -> "Row":
    return Row(path=path, line=first_line + d["d"] if isinstance(d.get("d"), int) else None,
               triage=d.get("t", "review"), verdict=d.get("v", ""), confidence=d.get("c", ""),
               statement=d.get("s", ""), rationale=d.get("r", ""), suggestion=d.get("g", ""),
               url=d.get("u", ""), source=d.get("o", ""), cached=True,
               over_budget="b" in d or d.get("r") == OVER_BUDGET)


def budget_of(entry: list) -> list[int] | None:
    """The budget a cached paragraph was checked with, when Lenz left part of it
    unchecked past that budget; None when everything in it was checked."""
    for d in entry:
        if isinstance(d, dict) and ("b" in d or d.get("r") == OVER_BUDGET):
            b = d.get("b")
            ok = isinstance(b, list) and len(b) == 2 and all(isinstance(x, int) for x in b)
            return b if ok else [0, 0]  # an entry from before budgets were kept: retry it once
    return None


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
    over_budget: bool = False  # Lenz found it past the review's budget and did not check it
    cached: bool = False  # reused from an earlier run on this PR, not charged again
    failed: bool = False  # Lenz could not finish this check and refunded it; never cached


FAILED_NOTE = "Lenz could not finish this check and refunded its credit; it is tried again on the next run"


def failure_of(f: dict) -> str | None:
    """Why Lenz could not finish a finding (status `failed`), or None when it did."""
    failure = f.get("failure") if isinstance(f.get("failure"), dict) else {}
    if f.get("status") != "failed" and not failure:
        return None
    why = (failure.get("detail") or failure.get("code") or "").strip().rstrip(".")
    return f"{FAILED_NOTE}: {why}." if why else f"{FAILED_NOTE}."


def citation_reason(f: dict) -> str:
    """Lenz's citation reason in words, or "" when it gives none."""
    detail = f.get("citation") if isinstance(f.get("citation"), dict) else {}
    code = str(detail.get("reason") or f.get("unchecked_reason") or "").strip()
    return CITATION_REASONS.get(code, code.replace("_", " "))


def with_reason(rationale: str, reason: str) -> str:
    if reason and reason.lower() not in rationale.lower():
        return f"{rationale} ({reason})" if rationale else reason[:1].upper() + reason[1:] + "."
    return rationale


def triage_of(f: dict) -> str:
    """Use Lenz's triage when it sends one, else derive it from the verdict label."""
    if failure_of(f):
        return "not_checked"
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


def suggestion_of(sug) -> str:
    """Lenz's suggested fix. The span edits come first: they quote the draft and
    stay in its language. The rewrite restates the claim on its own."""
    if not isinstance(sug, dict):
        return str(sug or "").strip()
    edits = [e for e in sug.get("edits") or [] if isinstance(e, dict) and (e.get("text") or "").strip()]
    if edits:
        return "; ".join(f"\u201c{e['text'].strip()}\u201d \u2192 \u201c{(e.get('replacement') or '').strip()}\u201d"
                         for e in edits[:3])
    return (sug.get("rewrite") or "").strip()


def rows_from(result: dict, ex: Excerpt, labels: dict[str, list[str]] | None = None) -> list[Row]:
    """Rows for the findings of a review. `labels` maps a source URL (or
    https://doi.org/ link) to the markers the document uses for it, like [^1]."""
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
        failure = failure_of(f)
        rationale = (f.get("rationale") or f.get("reason") or "").strip()
        if failure:
            rationale = failure
        suggestion = suggestion_of(sug)
        source = ""
        if f.get("verifier") == "citation":
            detail = f.get("citation") if isinstance(f.get("citation"), dict) else {}
            cited = detail.get("cited") if isinstance(detail.get("cited"), dict) else {}
            if not failure:
                rationale = with_reason(rationale or (detail.get("hint") or "").strip(), citation_reason(f))
            read = detail.get("source") if isinstance(detail.get("source"), dict) else {}
            doi_link = f"https://doi.org/{cited['doi']}" if cited.get("doi") else ""
            # The page Lenz read, when it is one of ours; else what it says the sentence cites.
            target = next((u for u in (read.get("url"), doi_link, cited.get("url")) if u and u in (labels or {})),
                          "") or read.get("url") or doi_link or cited.get("url") or ""
            if target:
                # Two markers can name one page ([1] and [^d]): take the one the sentence uses.
                marks = (labels or {}).get(target) or ["source"]
                mark = next((m for m in marks if m in statement), marks[0])
                source = f"[{mark}]({target})"
            statement = _plain(statement)
            # What the source says, where it does not back the sentence.
            suggestion = (detail.get("snippet") or "").strip() if triage_of(f) != "ok" else ""
        rows.append(
            Row(
                path=ex.path,
                line=ex.line_at(start),
                triage=triage_of(f),
                verdict=f.get("verdict") or f.get("finding_label")
                or ("Check failed" if failure else "Not checked" if f.get("verifier") == "citation" else ""),
                confidence=f.get("confidence") or "",
                statement=statement,
                rationale=rationale,
                suggestion=suggestion,
                url=f.get("lenz_url") or f.get("url") or f.get("verification_url") or fact.get("url") or "",
                source=source,
                failed=bool(failure),
            )
        )
    return rows


def _cell(s: str, limit: int = 300) -> str:
    s = " ".join(s.split()).replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def render(rows: list[Row], files: int, checks: int, notes: list[str] | None = None,
           alerts: list[str] | None = None, where: str = "the changed paragraphs",
           reused_from: str = "earlier runs on this PR") -> str:
    rows = sorted(rows, key=lambda r: (TRIAGE_ORDER.get(r.triage, 9), r.path, r.line or 0))
    count = {t: sum(r.triage == t for r in rows) for t in TRIAGE_ORDER}
    reused = sum(r.cached for r in rows)
    out = [MARKER, "### Lenz fact check", ""]
    for alert in alerts or []:
        out += ["> [!WARNING]", f"> {alert}", ""]
    out += [
        f"{len(rows)} findings in {where} of {files} file(s): "
        f"**{count['fix']} to fix**, {count['review']} to review, {count['ok']} ok"
        + (f", {count['not_checked']} not checked" if count["not_checked"] else "")
        + f". Checks used: {checks}"
        + (f" ({reused} findings reused from {reused_from}, not charged again)" if reused else "")
        + ".",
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


def _trusted(c: dict) -> bool:
    login = (c.get("user") or {}).get("login", "")
    return login in TRUSTED_AUTHORS or c.get("author_association") in TRUSTED_ASSOCIATIONS


def find_comment(token: str, repo: str, pr: int) -> dict | None:
    """This action's comment on the PR. Comments by anyone without write
    access are ignored, so a PR author cannot pose as the action."""
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    return _find_marked(token, f"{api}/repos/{repo}/issues/{pr}/comments", MARKER)


def _find_marked(token: str, url: str, marker: str) -> dict | None:
    """The first trusted comment under `url` that holds `marker`, preferring the action's own."""
    found = None
    for page in range(1, 11):
        comments = gh("GET", f"{url}?per_page=100&page={page}", token) or []
        for c in comments:
            if marker in (c.get("body") or "") and _trusted(c):
                if (c.get("user") or {}).get("login") in TRUSTED_AUTHORS:
                    return c
                found = found or c
        if len(comments) < 100:
            break
    return found


def upsert_comment(body: str, token: str, repo: str, pr: int, existing: dict | None = None) -> None:
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    if existing:
        gh("PATCH", f"{api}/repos/{repo}/issues/comments/{existing['id']}", token, {"body": body})
    else:
        gh("POST", f"{api}/repos/{repo}/issues/{pr}/comments", token, {"body": body})


# --------------------------------------------------------------------------- push reports
#
# On a push there is no PR to comment on. Findings go to one open issue per
# branch instead: each push with something to fix or review adds a comment
# to it, and the issue body keeps the signed verdict cache. Close the issue
# once the findings are dealt with; the next finding opens a new one.

ZERO_SHA = "0" * 40
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git's empty tree, the base of a first commit


def push_marker(ref: str) -> str:
    return f"<!-- lenz-docs-check push {ref} -->"


def find_push_issue(token: str, repo: str, ref: str, label: str) -> dict | None:
    """The open issue this action keeps for pushes to `ref`, written by itself
    or by someone with write access (so an outsider's issue cannot pose as it)."""
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    marker = push_marker(ref)
    queries = [f"labels={label}&"] if label else []
    queries.append("")  # the label may have been removed by hand
    for q in queries:
        for page in range(1, 6):
            issues = gh("GET", f"{api}/repos/{repo}/issues?state=open&{q}per_page=100&page={page}", token) or []
            for i in issues:
                if "pull_request" not in i and marker in (i.get("body") or "") and _trusted(i):
                    return i
            if len(issues) < 100:
                break
    return None


def fit_cache(entries: dict, secret: str, limit: int) -> str:
    """The cache tag, dropping the oldest entries until it fits in `limit` characters."""
    items = list(entries.items())
    while items:
        tag = encode_cache(dict(items), secret)
        if len(tag) <= limit:
            return tag
        items = items[: len(items) // 2]
    return ""


def push_sha_marker(sha: str) -> str:
    """Marks the report of one push, so a re-run updates it instead of adding another."""
    return f"<!-- lenz-docs-check push-sha {sha} -->"


def push_issue_body(branch: str, ref: str, cache_tag: str) -> str:
    return "\n".join([
        push_marker(ref),
        f"Fact-check findings for pushes to `{branch}`, from [lenz-docs-check](https://github.com/ttsolov/lenz-docs-check).",
        "",
        "Each push that changes Markdown with something to fix or review adds a comment below. "
        "Close this issue once the findings are dealt with; the next finding opens a new one.",
        "",
        "<sub>Verdicts are a second pair of eyes, not a ruling. Powered by [Lenz](https://lenz.io).</sub>",
        cache_tag,
    ]).rstrip() + "\n"


def report_push(mode: str, report: str, needs_attention: bool, token: str, repo: str, ref: str, sha: str,
                label: str, existing: dict | None, cache: dict, key: str) -> None:
    """Post a push's findings as an issue comment (`issue`) or a commit comment (`commit`)."""
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    branch = ref.removeprefix("refs/heads/")
    marker = push_sha_marker(sha)
    report = report.rstrip() + "\n" + marker
    if mode == "commit":
        if needs_attention:
            try:
                prev = _find_marked(token, f"{api}/repos/{repo}/commits/{sha}/comments", marker)
                if prev:
                    gh("PATCH", f"{api}/repos/{repo}/comments/{prev['id']}", token, {"body": report})
                else:
                    gh("POST", f"{api}/repos/{repo}/commits/{sha}/comments", token, {"body": report})
            except urllib.error.HTTPError as e:
                warn(f"Could not comment on the commit (HTTP {e.code}). Grant `contents: write`.")
        return
    tag = fit_cache(cache, key, GITHUB_COMMENT_LIMIT - 4000) if cache else ""
    body = push_issue_body(branch, ref, tag)
    try:
        if existing:
            if (existing.get("body") or "") != body:
                gh("PATCH", f"{api}/repos/{repo}/issues/{existing['number']}", token, {"body": body})
        elif needs_attention:
            new = {"title": f"Lenz fact check: findings on {branch}", "body": body}
            if label:
                new["labels"] = [label]
            existing = gh("POST", f"{api}/repos/{repo}/issues", token, new)
        if needs_attention and existing:
            comments = f"{api}/repos/{repo}/issues/{existing['number']}/comments"
            prev = _find_marked(token, comments, marker)  # a re-run of the same push
            if prev:
                gh("PATCH", f"{api}/repos/{repo}/issues/comments/{prev['id']}", token, {"body": report})
                print(f"Findings of this push updated in issue #{existing['number']}.")
            else:
                gh("POST", comments, token, {"body": report})
                print(f"Findings posted to issue #{existing['number']}.")
    except urllib.error.HTTPError as e:
        warn(f"Could not write the findings issue (HTTP {e.code}). Grant `issues: write`.")


def push_range(event: dict) -> tuple[str, str] | None:
    """(base, head) of a push, or None when there is nothing to check (a
    deleted branch, a tag). The base commit is fetched if the checkout is
    shallow; a new branch is compared with its first parent."""
    after = event.get("after") or ""
    ref = event.get("ref") or ""
    if not after or after == ZERO_SHA or event.get("deleted") or not ref.startswith("refs/heads/"):
        return None
    before = event.get("before") or ""
    if before and before != ZERO_SHA and not event.get("created"):
        if not _has_commit(before):
            try:
                git("fetch", "--no-tags", "--depth=1", "origin", before)
            except subprocess.CalledProcessError:
                pass
        if _has_commit(before):
            return before, after
        warn(f"The push's base commit {before[:7]} is not in the checkout and could not be fetched "
             "(a force push?). Comparing with the parent of the last commit only.")
    if not _has_commit(f"{after}~1"):
        try:
            git("fetch", "--no-tags", "--depth=2", "origin", after)
        except subprocess.CalledProcessError:
            pass
    return (f"{after}~1" if _has_commit(f"{after}~1") else EMPTY_TREE), after


def merged_pr_of(token: str, repo: str, sha: str, branch: str) -> int | None:
    """The number of the merged PR into `branch` that `sha` came from, if any.

    A PR's merge commit (or squash) is pushed to its base branch: the PR run
    already checked it, so the push run would pay for the same paragraphs twice.
    """
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    for p in gh("GET", f"{api}/repos/{repo}/commits/{sha}/pulls", token) or []:
        if p.get("merged_at") and (p.get("base") or {}).get("ref") == branch:
            return p.get("number")
    return None


def _has_commit(rev: str) -> bool:
    try:
        git("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
        return True
    except subprocess.CalledProcessError:
        return False


# --------------------------------------------------------------------------- the check


def env(name: str, default: str = "") -> str:
    return os.environ.get(f"INPUT_{name}", default).strip() or default


def split_list(value: str) -> list[str]:
    return [p.strip() for p in value.replace("\n", ",").split(",") if p.strip()]


def _block_for(row: Row, fresh: list[tuple[list[int], str]], lines: list[str]) -> tuple[list[int], str]:
    """The paragraph a new finding belongs to, so it is cached with it."""
    if row.line is not None:
        for b, h in fresh:
            if row.line - 1 in b:
                return b, h
    probe = " ".join(row.statement.split())[:60]
    for b, h in fresh:
        if probe and probe in " ".join(" ".join(lines[i] for i in b).split()):
            return b, h
    return fresh[0]


@dataclass
class Settings:
    key: str
    max_checks: int = 15
    max_citations: int = 10
    max_credits: int = 100
    timeout: int = 600
    language: str = "auto"  # Lenz's answer language: auto (the draft's), a code like de, or "" for English
    sources: list[dict] = field(default_factory=list)
    skip_lines: re.Pattern | None = None  # lines never sent; a change only to them checks nothing


@dataclass
class Target:
    """One file to check: its text, and the 1-based lines that changed (None: all of it)."""

    path: str
    content: str
    changed: set[int] | None


@dataclass
class Outcome:
    rows: list[Row] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    checks: int = 0
    incomplete: bool = False  # an API error or a cap left something unchecked
    cache: dict = field(default_factory=dict)  # verdicts still in use, to keep for the next run

    @property
    def fixes(self) -> int:
        return sum(r.triage == "fix" for r in self.rows)

    @property
    def reviews(self) -> int:
        return sum(r.triage == "review" for r in self.rows)


TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")


def visible_blocks(lines: list[str], blocks: list[list[int]], hidden: set[int]) -> list[list[int]]:
    """Paragraphs without their `skip-lines`. A table keeps its other rows in one
    piece; a table left with only its header row has nothing to check and is dropped."""
    out = []
    for b in blocks:
        rest = [i for i in b if i not in hidden]
        # A table needs a pipe in its separator or header row; a bare `---` under a
        # paragraph makes it a setext heading, which is sent like any paragraph.
        seps = [n for n, i in enumerate(rest) if TABLE_SEPARATOR.match(lines[i])
                and ("|" in lines[i] or (n and "|" in lines[rest[n - 1]]))]
        if not rest or (seps and seps[-1] == len(rest) - 1):
            continue
        out.append(rest)
    return out


OVER_BUDGET = ("Lenz found this past the review's budget and did not check it. "
               "Raise `max-checks` (or `max-citations`), or split the paragraph.")
NO_VERDICT = "Lenz returned no verdict for this citation, so it was not checked. Open the link yourself."


def unchecked_rows(result: dict, ex: Excerpt) -> list[Row]:
    """What Lenz found but left unchecked (`unchecked[]`, past `max_checks`), so a
    silent omission does not read as a pass."""
    rows = []
    for u in result.get("unchecked") or []:
        if not isinstance(u, dict) or u.get("verifier") not in ("fact", "citation"):
            continue
        pos = (u.get("positions") or [{}])[0]
        start = pos.get("start")
        statement = (u.get("statement") or "").strip()
        if start is None and statement:
            found = ex.text.find(statement[:60])
            start = found if found >= 0 else None
        cite = u.get("citation") if u.get("verifier") == "citation" else None
        rows.append(Row(path=ex.path, line=ex.line_at(start), triage="not_checked", verdict="Not checked",
                        confidence="", statement=_plain(statement), rationale=OVER_BUDGET, suggestion="", url="",
                        source=f"[source]({cite})" if cite and str(cite).startswith(("http://", "https://")) else "",
                        over_budget=True))
    return rows


def missing_citation_rows(path: str, lines: list[str], fresh: list[list[int]], sources: dict[str, Source],
                          content: str, found: list[Row]) -> list[Row]:
    """A row for each citation the action sent that Lenz gave no verdict for
    (seen live: a reference-style link skipped in a longer document)."""
    if not sources:
        return []
    in_fresh = {i for b in fresh for i in b}
    block_of = {i: tuple(b) for b in fresh for i in b}
    cites, _, _ = find_citations(path, content, None)
    pool = [r for r in found if r.source]  # citation rows, checked or left past the budget
    rows = []
    for c in cites:
        if c.line - 1 not in in_fresh:
            continue
        block = block_of[c.line - 1]
        target = c.source.url or f"https://doi.org/{c.source.doi}"
        hit = next((r for r in pool if r.line is not None and r.line - 1 in block
                    and (f"[{c.source.label}]" in r.source or f"({target})" in r.source)), None)
        if hit:
            pool.remove(hit)
            continue
        rows.append(Row(path=path, line=c.line, triage="not_checked", verdict="No verdict", confidence="",
                        statement=c.statement, rationale=NO_VERDICT, suggestion="", url="",
                        source=f"[{c.source.label}]({target})"))
    return rows


def language_of(value: str) -> str:
    """The `language` input as Lenz takes it: `auto`, a lowercase code, or "" (English)."""
    value = value.strip().lower()
    return "" if value in ("", "en", "english") else value


def check_targets(targets: list[Target], cfg: Settings, old_cache: dict) -> Outcome:
    """Send what changed in each file to Lenz, reusing cached verdicts, within
    the credit cap. Shared by pull requests, pushes and the command line."""
    out = Outcome()
    rows, notes, alerts, new_cache = out.rows, out.notes, out.alerts, out.cache
    key, max_checks, max_citations, max_credits = cfg.key, cfg.max_checks, cfg.max_citations, cfg.max_credits
    # Verdicts depend on the sources Lenz was given, so a change to them is a cache miss.
    salt = hashlib.sha256(json.dumps(cfg.sources, sort_keys=True).encode()).hexdigest()[:16] if cfg.sources else ""
    stopped = ""  # why no more calls are made this run
    not_reached: list[str] = []

    def room() -> int | None:
        return None if max_credits <= 0 else max_credits - out.checks

    def failed(e: LenzError, path: str) -> None:
        nonlocal stopped
        out.incomplete = True
        warn(f"{path}: {e}")
        if e.out_of_credits:
            stopped = "the Lenz account is out of credits"
            alerts.append(out_of_credits_message(e))
        elif e.code == "unsupported_language":
            stopped = f"Lenz does not answer in the language `{cfg.language}`"
            alerts.append(f"**Lenz does not answer in the language `{cfg.language}`.** Set the `language` input "
                          "to `auto`, to another ISO 639-1 code, or leave it empty for English.")
        elif e.fatal:
            stopped = f"Lenz refused the API key (HTTP {e.status})"
            alerts.append(f"**Lenz refused the API key (HTTP {e.status}).** Check the `LENZ_API_KEY` secret.")
        else:
            if e.status == 429 and not any("rate limit" in a for a in alerts):
                alerts.append("Lenz kept answering *429 Too Many Requests* (rate limit, or too many reviews "
                              "running on the account) after several retries with backoff. Re-run the job later.")
            notes.append(f"`{path}`: could not be checked ({_cell(str(e), 160)}).")

    for t in targets:
        path, content, changed = t.path, t.content, t.changed
        if stopped:
            not_reached.append(path)
            continue
        lines = content.splitlines()
        hidden = {i for i, line in enumerate(lines) if cfg.skip_lines.search(line)} if cfg.skip_lines else set()
        if hidden and changed is not None:
            changed = {n for n in changed if n - 1 not in hidden}
        # End-of-document sources (footnotes, link definitions, a References list) are
        # sent with the paragraphs that cite them, and Lenz's review checks the citations.
        sources: dict[str, Source] = {}
        skip: set[int] = set()
        changed_keys: set[str] = set()
        if max_citations > 0:
            sources, skip = find_sources(lines)
            changed_keys = {k for k, src in sources.items()
                            if changed is not None and any(n in changed for n in src.lines)}
            if changed_keys:
                cited_anywhere = set().union(*(cited_keys(lines, b, sources) for b in paragraphs(lines, skip)))
                orphans = sorted(sources[k].label for k in changed_keys - cited_anywhere)
                if orphans:
                    notes.append(f"`{path}`: changed source(s) that nothing in the text cites, so not checked: "
                                 f"{', '.join(orphans[:10])}.")
            # Bullets under a Sources heading with no number: nothing can cite them.
            listed = {n for src in sources.values() for n in src.lines}
            loose = [i for i in sorted(skip) if i + 1 not in listed and UNNUMBERED.match(lines[i])
                     and (changed is None or i + 1 in changed)]
            if loose:
                notes.append(f"`{path}`: {len(loose)} unnumbered line(s) under a Sources heading (from line "
                             f"{loose[0] + 1}) are not checked: nothing in the text cites them. Number them "
                             "and cite them as [1], or move prose out of the list.")
            _, _, no_link = find_citations(path, content, changed)
            if no_link:
                notes.append(f"`{path}`: cited without a URL or DOI, so Lenz may not be able to check: "
                             f"{', '.join(no_link[:10])}.")

        fresh: list[tuple[list[int], str]] = []
        fresh_keys: set[str] = set()
        reused = left_over = retried = 0
        for b in visible_blocks(lines, paragraphs(lines, skip), hidden):
            keys = cited_keys(lines, b, sources)
            if not (changed is None or any(i + 1 in changed for i in b) or keys & changed_keys):
                continue
            # A paragraph's verdicts also depend on the sources it cites: a changed link re-checks it.
            defs = "\0".join(sources[k].text for k in sorted(keys))
            h = cache_key("p", "\n".join(lines[i] for i in b) + ("\0" + defs if defs else ""), salt)
            budget = budget_of(old_cache[h]) if h in old_cache else None
            # Left partly unchecked past the budget: sent again only once the budget is raised,
            # so the same limit does not re-bill the whole paragraph on every run.
            if budget is not None and (max_checks > budget[0] or max_citations > budget[1]):
                retried += 1
            elif h in old_cache:
                new_cache[h] = old_cache[h]
                cached = [row_from_cache(path, d, b[0] + 1) for d in old_cache[h]]
                left_over += sum(r.over_budget for r in cached)
                rows += cached
                reused += 1
                continue
            fresh.append((b, h))
            fresh_keys |= keys
        if reused:
            print(f"{path}: {reused} paragraph(s) unchanged since the last run, verdicts reused.")
        if left_over:
            notes.append(f"`{path}`: {left_over} claim(s) or citation(s) in unchanged paragraphs were left unchecked "
                         "past the budget on an earlier run. Raise `max-checks` (or `max-citations`) to check them.")
        if retried:
            print(f"{path}: {retried} paragraph(s) left partly unchecked on an earlier run, sent again "
                  "with the raised budget.")

        ex = excerpt_of(path, lines, [b for b, _ in fresh])
        if len(ex.text) < 40:
            if any(lines[i].strip() and not HEADING.match(lines[i]) for b, _ in fresh for i in b):
                notes.append(f"`{path}`: the change is too short to check on its own (under 40 characters, "
                             f"line {fresh[0][0][0] + 1}); it was not sent.")
            elif not reused:
                print(f"{path}: nothing checkable changed, skipped.")
            continue
        citing = 0
        if fresh_keys:
            citing = min(sum(citation_count(lines, b, sources) for b, _ in fresh), max_citations)
            ex = excerpt_of(path, lines, [b for b, _ in fresh] + reference_blocks(lines, sources, fresh_keys))
        left = room()
        if left is not None and left <= 0:
            stopped = f"max-credits ({max_credits}) reached"
            not_reached.append(path)
            continue
        cap = max_checks + citing if left is None else min(max_checks + citing, left)
        with_sources = f", with {len(fresh_keys)} cited source(s)" if fresh_keys else ""
        print(f"{path}: sending {len(ex.text)} characters to Lenz{with_sources} (max {cap} checks)…")
        try:
            result = review(ex.text, key, cap, cfg.timeout, cfg.sources, cfg.language)
        except LenzError as e:
            failed(e, path)
            continue
        labels: dict[str, list[str]] = {}
        for src in sources.values():
            if src.url or src.doi:
                labels.setdefault(src.url or f"https://doi.org/{src.doi}", []).append(src.label)
        found = rows_from(result, ex, labels)
        reported = credits_of(result)
        checked = len(found)
        billed = checked if reported is None else reported  # the rows added below were not checked or billed
        skipped = unchecked_rows(result, ex)
        if skipped:
            notes.append(f"`{path}`: Lenz found {len(skipped)} more claim(s) or citation(s) past the budget of "
                         f"{cap} checks and did not check them; they are listed as not checked.")
        found += skipped
        if result.get("status") == "completed":
            found += missing_citation_rows(path, lines, [b for b, _ in fresh], sources, content, found)
        out.checks += billed
        print(f"{path}: Lenz review {result.get('review_id')}: {checked} claims and citations checked"
              + (f", {len(skipped)} left unchecked past the budget." if skipped else "."))
        if result.get("status") == "completed":
            if not found:
                # Most likely a response format this version does not know; field names help a bug report.
                warn(f"Lenz returned no claims for {path}. Response shape: {describe_shape(result)}")
            for _, h in fresh:
                new_cache[h] = []
            # Paragraphs with a check Lenz could not finish (and refunded) are sent again next run.
            # A source Lenz could not read is cached like any verdict: retrying it would re-bill
            # the whole paragraph, and a blocked site rarely opens up. `cache: false` retries it.
            retry: set[str] = set()
            for r in found:
                b, h = _block_for(r, fresh, lines)
                new_cache[h].append(row_to_cache(r, b[0] + 1, [max_checks, max_citations]))
                if r.failed:
                    retry.add(h)
            for h in retry:
                new_cache.pop(h, None)
        else:
            out.incomplete = True
            notes.append(f"`{path}`: the Lenz review ended as `{result.get('status')}`; not every claim was checked. "
                         "Lenz refunds the checks it could not finish.")
        rows += found

    if not_reached:
        notes.append(f"Not checked because {stopped}: {', '.join(f'`{p}`' for p in not_reached)}.")
        warn(f"Not checked because {stopped}: {', '.join(not_reached)}")
    return out


def gate(out: Outcome, fail_on: str) -> int:
    """Exit code: 1 when `fail-on` is hit, or when it is set and not everything could be checked."""
    message = ""
    if (fail_on == "fix" and out.fixes) or (fail_on == "review" and out.fixes + out.reviews):
        message = f"Lenz found {out.fixes} to fix and {out.reviews} to review (fail-on: {fail_on})."
    elif out.incomplete and fail_on != "none":
        message = f"Lenz could not check everything (fail-on: {fail_on}), so this run cannot pass the gate."
    if not message:
        return 0
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::error::{message}")
    else:
        print(f"error: {message}", file=sys.stderr)
    return 1


# --------------------------------------------------------------------------- GitHub Action


def main() -> int:
    """The GitHub Action: a pull request (one PR comment) or a push (one issue per branch)."""
    key = env("LENZ_API_KEY")
    if not key:
        event = json.load(open(os.environ["GITHUB_EVENT_PATH"])) if os.environ.get("GITHUB_EVENT_PATH") else {}
        head_repo = ((event.get("pull_request") or {}).get("head") or {}).get("repo") or {}
        if head_repo and head_repo.get("full_name") != os.environ.get("GITHUB_REPOSITORY"):
            # GitHub passes no secrets to a PR from a fork: that is expected, not a failure.
            print("::notice::Skipped: this pull request comes from a fork, and GitHub passes it no secrets "
                  "(LENZ_API_KEY). Run the check from a branch in this repository instead.")
            return 0
        print("::error::lenz-api-key is empty. Add a LENZ_API_KEY secret (lenz.io/api-credentials).")
        return 1
    patterns = split_list(env("FILES", "**/*.md,*.md"))
    scope = env("SCOPE", "changed")
    max_files = int(env("MAX_FILES", "10"))
    use_cache = env("CACHE", "true") == "true"
    fail_on = env("FAIL_ON", "none")
    push_report = env("PUSH_REPORT", "issue")
    label = env("ISSUE_LABEL", "lenz-docs-check")
    exclude = split_list(env("EXCLUDE", ""))
    try:
        skip_lines = skip_pattern(env("SKIP_LINES", ""))
    except re.error as e:
        print(f"::error::skip-lines is not a valid regular expression: {e}")
        return 1
    cfg = Settings(key=key, max_checks=int(env("MAX_CHECKS", "15")), max_citations=int(env("MAX_CITATIONS", "10")),
                   max_credits=int(env("MAX_CREDITS", "100")), timeout=int(env("TIMEOUT", "600")),
                   language=language_of(env("LANGUAGE", "auto")), skip_lines=skip_lines)

    event = json.load(open(os.environ["GITHUB_EVENT_PATH"])) if os.environ.get("GITHUB_EVENT_PATH") else {}
    pr = event.get("pull_request") or {}
    is_push = not pr and os.environ.get("GITHUB_EVENT_NAME") == "push" and "after" in event
    is_manual = not pr and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    if is_manual:  # a manual run checks every matching file in full
        base = head = env("HEAD", "HEAD")
        revs = []
        scope = "full"
    elif is_push:
        span = push_range(event)
        if span is None:
            print("Nothing to check: a deleted branch or a tag.")
            return 0
        token, repo = env("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY", "")
        if env("SKIP_PR_MERGES", "true") == "true" and token and repo:
            try:
                number = merged_pr_of(token, repo, span[1], event["ref"].removeprefix("refs/heads/"))
            except (urllib.error.URLError, ValueError) as e:
                number = None
                warn(f"Could not look up the PR of the pushed commit ({e}); checking it.")
            if number:
                print(f"This push merges PR #{number}, which was checked there; skipped (skip-pr-merges).")
                return 0
        base, head = env("BASE", span[0]), env("HEAD", span[1])
        revs = [base, head]
    else:
        base = env("BASE", pr.get("base", {}).get("sha") or event.get("before") or "HEAD~1")
        head = env("HEAD", pr.get("head", {}).get("sha") or "HEAD")
        revs = [f"{base}...{head}"]

    try:
        if is_manual:
            files = matching(git("ls-tree", "-r", "--name-only", head).splitlines(), patterns, exclude)
        else:
            files = changed_markdown(revs, patterns, exclude)
    except subprocess.CalledProcessError as e:
        print(f"::error::Could not diff {' '.join(revs) or head}: {(e.stderr or '').strip()[:300]} "
              "The commits are not in the checkout: use `fetch-depth: 0` with actions/checkout.")
        return 1
    if not files:
        print("No changed Markdown files match.")
        return 0
    if len(files) > max_files:
        warn(f"{len(files)} files changed; checking the first {max_files} (max-files).")
        files, over_files = files[:max_files], files[max_files:]
    else:
        over_files = []

    token = env("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    ref = event.get("ref", "")
    report_to = bool(token and repo and env("COMMENT", "true") == "true" and not is_manual)
    existing = None
    try:
        if pr and token and repo:
            existing = find_comment(token, repo, pr["number"])
        elif is_push and report_to and push_report == "issue":
            existing = find_push_issue(token, repo, ref, label)
    except (urllib.error.URLError, ValueError) as e:
        warn(f"Could not read the earlier report ({e}); no cache this run.")
    old_cache = decode_cache(existing.get("body", ""), key) if use_cache and existing else {}

    # Supplied sources come from the base: the PR base, or the state before the push.
    cfg.sources, source_notes = load_supplied_sources(split_list(env("SUPPLIED_SOURCES", "")),
                                                      base if base != EMPTY_TREE else head)
    if cfg.sources:
        print(f"Sending {len(cfg.sources)} supplied source(s) with each review.")
    targets = [
        Target(path, git("show", f"{head}:{path}"),
               None if scope == "full" else added_lines(diff_of(revs, path)))
        for path in files
    ]
    out = check_targets(targets, cfg, old_cache)
    out.notes[:0] = source_notes
    if over_files:
        out.notes.append(f"Not checked because of `max-files` ({max_files}): "
                         + ", ".join(f"`{p}`" for p in over_files[:20]) + (" …" if len(over_files) > 20 else "") + ".")
    rows = out.rows

    annotate(rows)
    where = "the whole text" if is_manual or scope == "full" else "the changed paragraphs"
    if is_push and scope != "full":
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        shown = git("rev-parse", base).strip() if base != EMPTY_TREE else base  # `sha~1` as a commit
        short = f"{shown[:7]}..{head[:7]}" if base != EMPTY_TREE else head[:7]
        where = f"the paragraphs changed by the push [{short}]({server}/{repo}/compare/{shown}...{head})" \
            if base != EMPTY_TREE and repo else f"the paragraphs changed by the push `{short}`"
    reused_from = "earlier runs on this PR" if pr else "earlier pushes to this branch" if is_push else "earlier runs"
    body = render(rows, len(files), out.checks, out.notes, out.alerts, where, reused_from)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(body + "\n")
    if pr and report_to:
        comment = body
        if use_cache and out.cache:
            tagged = body + "\n" + encode_cache(out.cache, key)
            if len(tagged) < GITHUB_COMMENT_LIMIT - 1000:
                comment = tagged
            else:
                warn("The verdict cache does not fit in the PR comment; the next run checks everything again.")
        try:
            upsert_comment(comment, token, repo, pr["number"], existing)
        except urllib.error.HTTPError as e:
            warn(f"Could not comment on the PR (HTTP {e.code}). Grant `pull-requests: write`.")
    elif is_push and report_to and push_report in ("issue", "commit"):
        # Keep earlier verdicts too: a revert or a re-run of an old push is then free.
        cache = {**out.cache, **{k: v for k, v in old_cache.items() if k not in out.cache}} if use_cache else {}
        report_push(push_report, body, bool(out.fixes + out.reviews or out.alerts), token, repo, ref, head,
                    label, existing, cache, key)

    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as fh:
            fh.write(f"fix={out.fixes}\nreview={out.reviews}\nok={len(rows) - out.fixes - out.reviews}\n"
                     f"checks={out.checks}\ncached={sum(r.cached for r in rows)}\n")
    return gate(out, fail_on)


# --------------------------------------------------------------------------- command line

CLI_HELP = """\
Fact-check Markdown files with the Lenz API, from your terminal or a git hook.

examples:
  lenz_check.py README.md docs/guide.md     check whole files
  lenz_check.py --diff main                 check the paragraphs changed since main
  lenz_check.py --staged --fail-on fix      a commit hook: block a commit with a claim to fix

The Lenz API key is read from the LENZ_API_KEY environment variable.
Verdicts are cached in .git/lenz-docs-check-cache, so an unchanged paragraph
is not paid for twice.
"""


def _plain_md(s: str) -> str:
    """A note or alert from the Markdown report, readable in a terminal."""
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", s)
    return s.replace("**", "").replace("`", "").replace("*", "")


def print_text(out: Outcome, files: int) -> None:
    labels = {"fix": "FIX", "review": "REVIEW", "ok": "ok", "not_checked": "not checked"}
    for r in sorted(out.rows, key=lambda r: (TRIAGE_ORDER.get(r.triage, 9), r.path, r.line or 0)):
        where = f"{r.path}:{r.line}" if r.line else r.path
        verdict = r.verdict + (f" ({r.confidence})" if r.confidence else "")
        print(f"{where}: {labels.get(r.triage, r.triage)}: {verdict}: {' '.join(r.statement.split())}")
        if r.triage in ("fix", "review", "not_checked"):
            if r.source:
                print(f"    cites {_plain_md(r.source)}")
            if r.rationale:
                print(f"    why: {' '.join(r.rationale.split())}")
            if r.suggestion:
                print(f"    {'source says' if r.source else 'suggestion'}: {' '.join(r.suggestion.split())}")
            if r.url:
                print(f"    {r.url}")
    for alert in out.alerts:
        print(f"warning: {_plain_md(alert)}")
    for note in out.notes:
        print(f"note: {_plain_md(note)}")
    ok = len(out.rows) - out.fixes - out.reviews
    reused = sum(r.cached for r in out.rows)
    print(f"Lenz: {out.fixes} to fix, {out.reviews} to review, {ok} ok or not checked, in {files} file(s). "
          f"Checks used: {out.checks}" + (f" ({reused} findings reused from the cache)." if reused else "."))


def cli(argv: list[str]) -> int:
    import argparse
    import contextlib

    ap = argparse.ArgumentParser(prog="lenz_check.py", description=CLI_HELP,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*", help="Markdown files to check (default with --diff: every changed file matching --files)")
    ap.add_argument("--diff", metavar="REF", help="check only the paragraphs changed since REF (a branch, tag or commit; HEAD for a commit hook)")
    ap.add_argument("--staged", action="store_true", help="check what is staged for commit (the index against HEAD), for a git hook")
    ap.add_argument("--files", dest="patterns", default="**/*.md,*.md", help="globs of files to check with --diff and no files given (default: %(default)s)")
    ap.add_argument("--exclude", default="", help="globs of files never checked, even when named or matching --files")
    ap.add_argument("--skip-lines", default="", metavar="REGEX", help="lines matching REGEX are never sent; a change only to them checks nothing")
    ap.add_argument("--fail-on", choices=("none", "fix", "review"), default="none", help="exit 1 on a finding to fix, or to fix or review (default: none)")
    ap.add_argument("--max-checks", type=int, default=15, help="most Lenz checks per file (default: %(default)s)")
    ap.add_argument("--max-citations", type=int, default=10, help="extra checks per file for citations to end-of-document sources, 0 for none (default: %(default)s)")
    ap.add_argument("--max-credits", type=int, default=30, help="most credits this run may spend, 0 for no cap (default: %(default)s)")
    ap.add_argument("--sources", default="", help="globs of files sent to Lenz as supplied sources, read from --diff REF (or HEAD)")
    ap.add_argument("--language", default="auto", help="language of Lenz's verdicts and suggestions: auto (the "
                    "draft's own), a code like de, or en (default: %(default)s)")
    ap.add_argument("--timeout", type=int, default=600, help="seconds to wait for each review (default: %(default)s)")
    ap.add_argument("--no-cache", action="store_true", help="do not reuse or keep verdicts")
    ap.add_argument("--json", action="store_true", help="print the findings as JSON")
    args = ap.parse_args(argv)
    try:
        skip_lines = skip_pattern(args.skip_lines)
    except re.error as e:
        ap.error(f"--skip-lines is not a valid regular expression: {e}")
    exclude = split_list(args.exclude)

    key = os.environ.get("LENZ_API_KEY", "").strip()
    if not key:
        print("error: set LENZ_API_KEY to your Lenz API key (lenz.io/api-credentials).", file=sys.stderr)
        return 2
    if args.staged and args.diff:
        ap.error("use --staged or --diff, not both")
    if not args.files and not args.diff and not args.staged:
        ap.print_usage(sys.stderr)
        print("error: name the files to check, or use --diff REF or --staged.", file=sys.stderr)
        return 2

    in_git = True
    try:
        git_dir = git("rev-parse", "--git-dir").strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        in_git, git_dir = False, ""
    if (args.diff or args.staged) and not in_git:
        print("error: --diff and --staged need a git repository.", file=sys.stderr)
        return 2
    if not args.files and in_git:
        # Paths from git are relative to the top of the repository.
        os.chdir(git("rev-parse", "--show-toplevel").strip())
        git_dir = git("rev-parse", "--git-dir").strip()

    ref = "HEAD" if args.staged else args.diff
    revs: list[str] | None = None  # None: every line counts as changed
    if ref:
        if _has_commit(ref):
            revs = ["--cached", ref] if args.staged else [ref]
        elif ref != "HEAD":
            print(f"error: {ref} is not a commit in this repository.", file=sys.stderr)
            return 2
        elif args.staged:
            revs = ["--cached", EMPTY_TREE]  # the first commit of a new repository: every staged line is new
    if args.files:
        paths = [p for p in args.files if not any(glob_match(os.path.normpath(p), pat) for pat in exclude)]
    elif revs:
        paths = changed_markdown(revs, split_list(args.patterns), exclude)
    else:
        paths = matching(git("ls-files").splitlines(), split_list(args.patterns), exclude)
    targets: list[Target] = []
    for path in paths:
        try:
            if args.staged:
                content = git("show", f":{path}" if os.path.isabs(path) else f":./{path}")  # the staged text, not unstaged edits in the working tree
            else:
                with open(path, encoding="utf-8") as fh:
                    content = fh.read()
        except (OSError, UnicodeDecodeError, subprocess.CalledProcessError) as e:
            print(f"error: cannot read {path}: {e}", file=sys.stderr)
            return 2
        changed = None
        if revs:
            changed = added_lines(diff_of(revs, path))
            if not changed and not args.staged and path in git("ls-files", "--others", "--exclude-standard", "--", path).splitlines():
                changed = None  # a new file git does not track yet: all of it is new
        targets.append(Target(path, content, changed))
    if not targets:
        print("No changed Markdown files match.")
        return 0

    cfg = Settings(key=key, max_checks=args.max_checks, max_citations=args.max_citations,
                   max_credits=args.max_credits, timeout=args.timeout, language=language_of(args.language),
                   skip_lines=skip_lines)
    notes: list[str] = []
    if args.sources:
        cfg.sources, notes = load_supplied_sources(split_list(args.sources), ref if revs and ref else "HEAD")

    cache_file = os.path.join(git_dir, "lenz-docs-check-cache") if in_git and not args.no_cache else ""
    old_cache: dict = {}
    if cache_file and os.path.exists(cache_file):
        with open(cache_file, encoding="utf-8") as fh:
            old_cache = decode_cache(fh.read(), key)

    # Progress lines go to stderr, so stdout holds only the report.
    with contextlib.redirect_stdout(sys.stderr):
        out = check_targets(targets, cfg, old_cache)
    out.notes[:0] = notes

    if cache_file:
        merged = {**out.cache, **{k: v for k, v in old_cache.items() if k not in out.cache}}
        try:
            with open(cache_file, "w", encoding="utf-8") as fh:
                fh.write(fit_cache(merged, key, 2_000_000))
        except OSError as e:
            warn(f"Could not write the cache ({e}).")

    if args.json:
        print(json.dumps({
            "fix": out.fixes, "review": out.reviews, "checks": out.checks, "incomplete": out.incomplete,
            "findings": [{k: v for k, v in r.__dict__.items()} for r in out.rows],
            "notes": out.notes, "alerts": out.alerts,
        }, indent=2, ensure_ascii=False))
    else:
        print_text(out, len(targets))
    return gate(out, args.fail_on)


def entry(argv: list[str]) -> int:
    """The Action runs this file with no arguments inside GitHub Actions; anything else is the command line."""
    if argv or os.environ.get("GITHUB_ACTIONS") != "true":
        return cli(argv)
    return main()


if __name__ == "__main__":
    sys.exit(entry(sys.argv[1:]))

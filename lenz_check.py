#!/usr/bin/env python3
"""Fact-check changed Markdown in a pull request with the Lenz API.

Only the paragraphs touched by the PR are sent, so a one-line fix in a long
document costs a few checks, not the whole file. Citations whose source sits
at the end of the document (footnotes, reference-style links, a numbered
References list) are paired with their sentence and checked against the
source itself. Findings come back as a
single (updated) PR comment and as inline annotations on the changed lines.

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
            print(f"::warning::Lenz {kind} {job_id} {res['status']}: {reason}")
            return res
        if res.get("status") == "completed":
            return res
        wait = int(res.get("poll_after_seconds") or 5)
    raise LenzError(f"Lenz {kind} {job_id} did not finish in {timeout}s", code="timeout")


def review(text: str, key: str, max_checks: int, timeout: int, sources: list[dict] | None = None) -> dict:
    body: dict = {"text": text, "max_checks": max_checks, "suggest_edits": True}
    if sources:
        body["supplied_sources"] = sources
    job = lenz("POST", "/review", key, body)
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
        job = lenz("POST", "/check", key, body)
        res = _wait(job, "check", "/checks", key, timeout)
        reported = credits_of(res)
        charged += len(batch) if reported is None else reported
        findings = [f for f in res.get("findings") or [] if isinstance(f, dict)]
        by_index = {f.get("index"): f for f in findings if isinstance(f.get("index"), int)}
        for i, c in enumerate(batch):
            f = by_index.get(i) or (findings[i] if i < len(findings) and "index" not in findings[i] else None)
            if f is None:
                f = {"verdict": "Not checked", "rationale": "Lenz returned no finding for this citation."}
            pairs.append((c, f))
    return pairs, charged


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


def row_to_cache(r: "Row", first_line: int) -> dict:
    d = {"t": r.triage, "v": r.verdict, "c": r.confidence, "s": r.statement[:300], "r": r.rationale[:400],
         "g": r.suggestion[:300], "u": r.url, "o": r.source}
    d = {k: v for k, v in d.items() if v}
    if r.line is not None:
        d["d"] = r.line - first_line
    return d


def row_from_cache(path: str, d: dict, first_line: int) -> "Row":
    return Row(path=path, line=first_line + d["d"] if isinstance(d.get("d"), int) else None,
               triage=d.get("t", "review"), verdict=d.get("v", ""), confidence=d.get("c", ""),
               statement=d.get("s", ""), rationale=d.get("r", ""), suggestion=d.get("g", ""),
               url=d.get("u", ""), source=d.get("o", ""), cached=True)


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
        failure = failure_of(f)
        rationale = (f.get("rationale") or f.get("reason") or "").strip()
        if failure:
            rationale = failure
        elif f.get("verifier") == "citation":
            rationale = with_reason(rationale, citation_reason(f))
        rows.append(
            Row(
                path=ex.path,
                line=ex.line_at(start),
                triage=triage_of(f),
                verdict=f.get("verdict") or f.get("finding_label") or ("Check failed" if failure else ""),
                confidence=f.get("confidence") or "",
                statement=statement,
                rationale=rationale,
                suggestion=(sug.get("rewrite") or "").strip() if isinstance(sug, dict) else str(sug).strip(),
                url=f.get("lenz_url") or f.get("url") or f.get("verification_url") or fact.get("url") or "",
                failed=bool(failure),
            )
        )
    return rows


def citation_rows(pairs: list[tuple[Citation, dict]]) -> list[Row]:
    rows = []
    for c, f in pairs:
        detail = f.get("citation") if isinstance(f.get("citation"), dict) else {}
        failure = failure_of(f)
        rationale = failure or with_reason((f.get("rationale") or detail.get("hint") or "").strip(), citation_reason(f))
        target = c.source.url or f"https://doi.org/{c.source.doi}"
        rows.append(
            Row(
                path=c.path,
                line=c.line,
                triage=triage_of(f),
                verdict=f.get("verdict") or f.get("finding_label") or ("Check failed" if failure else "Not checked"),
                confidence=f.get("confidence") or "",
                statement=c.statement,
                rationale=rationale,
                suggestion=(detail.get("snippet") or "").strip() if triage_of(f) != "ok" else "",
                url=f.get("lenz_url") or f.get("url") or "",
                source=f"[{c.source.label}]({target})",
                failed=bool(failure),
            )
        )
    return rows


def _cell(s: str, limit: int = 300) -> str:
    s = " ".join(s.split()).replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def render(rows: list[Row], files: int, checks: int, notes: list[str] | None = None,
           alerts: list[str] | None = None) -> str:
    rows = sorted(rows, key=lambda r: (TRIAGE_ORDER.get(r.triage, 9), r.path, r.line or 0))
    count = {t: sum(r.triage == t for r in rows) for t in TRIAGE_ORDER}
    reused = sum(r.cached for r in rows)
    out = [MARKER, "### Lenz fact check", ""]
    for alert in alerts or []:
        out += ["> [!WARNING]", f"> {alert}", ""]
    out += [
        f"{len(rows)} findings in the changed paragraphs of {files} file(s): "
        f"**{count['fix']} to fix**, {count['review']} to review, {count['ok']} ok"
        + (f", {count['not_checked']} not checked" if count["not_checked"] else "")
        + f". Checks used: {checks}"
        + (f" ({reused} findings reused from earlier runs on this PR, not charged again)" if reused else "")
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
    found = None
    for page in range(1, 11):
        comments = gh("GET", f"{api}/repos/{repo}/issues/{pr}/comments?per_page=100&page={page}", token) or []
        for c in comments:
            if MARKER in (c.get("body") or "") and _trusted(c):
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


# --------------------------------------------------------------------------- main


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


def main() -> int:
    key = env("LENZ_API_KEY")
    if not key:
        print("::error::lenz-api-key is empty. Add a LENZ_API_KEY secret (lenz.io/api-credentials).")
        return 1
    patterns = split_list(env("FILES", "**/*.md,*.md"))
    scope = env("SCOPE", "changed")
    max_checks = int(env("MAX_CHECKS", "15"))
    max_files = int(env("MAX_FILES", "10"))
    max_citations = int(env("MAX_CITATIONS", "10"))
    max_credits = int(env("MAX_CREDITS", "100"))
    use_cache = env("CACHE", "true") == "true"
    source_patterns = split_list(env("SUPPLIED_SOURCES", ""))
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

    token = env("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    existing = None
    if pr and token and repo:
        try:
            existing = find_comment(token, repo, pr["number"])
        except (urllib.error.URLError, ValueError) as e:
            print(f"::warning::Could not read the PR comments ({e}); no cache this run.")
    old_cache = decode_cache(existing.get("body", ""), key) if use_cache and existing else {}
    new_cache: dict[str, list[dict]] = {}

    rows: list[Row] = []
    notes: list[str] = []
    alerts: list[str] = []
    sources, source_notes = load_supplied_sources(source_patterns, base)
    notes += source_notes
    if sources:
        print(f"Sending {len(sources)} supplied source(s) with each review.")
    # Verdicts depend on the sources Lenz was given, so a change to them is a cache miss.
    salt = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()[:16] if sources else ""
    checks = 0
    incomplete = False  # an API error left something unchecked
    stopped = ""  # why no more calls are made this run
    not_reached: list[str] = []

    def room() -> int | None:
        return None if max_credits <= 0 else max_credits - checks

    def failed(e: LenzError, path: str) -> None:
        nonlocal incomplete, stopped
        incomplete = True
        print(f"::warning::{path}: {e}")
        if e.out_of_credits:
            stopped = "the Lenz account is out of credits"
            alerts.append(out_of_credits_message(e))
        elif e.fatal:
            stopped = f"Lenz refused the API key (HTTP {e.status})"
            alerts.append(f"**Lenz refused the API key (HTTP {e.status}).** Check the `LENZ_API_KEY` secret.")
        else:
            if e.status == 429 and not any("rate limit" in a for a in alerts):
                alerts.append("Lenz kept answering *429 Too Many Requests* (rate limit, or too many reviews "
                              "running on the account) after several retries with backoff. Re-run the job later.")
            notes.append(f"`{path}`: could not be checked ({_cell(str(e), 160)}).")

    for path in files:
        if stopped:
            not_reached.append(path)
            continue
        content = git("show", f"{head}:{path}")
        lines = content.splitlines()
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

        fresh: list[tuple[list[int], str]] = []
        reused = 0
        for b in selected_blocks(lines, changed, skip):
            h = cache_key("p", "\n".join(lines[i] for i in b), salt)
            if h in old_cache:
                new_cache[h] = old_cache[h]
                rows += [row_from_cache(path, d, b[0] + 1) for d in old_cache[h]]
                reused += 1
            else:
                fresh.append((b, h))
        fresh_cites: list[tuple[Citation, str]] = []
        for c in cites:
            h = cache_key("c", f"{c.statement}\0{c.source.url or c.source.doi}", "")
            if h in old_cache:
                new_cache[h] = old_cache[h]
                rows += [row_from_cache(path, d, c.line) for d in old_cache[h]]
                reused += 1
            else:
                fresh_cites.append((c, h))
        if reused:
            print(f"{path}: {reused} paragraph(s) or citation(s) unchanged since the last run, verdicts reused.")

        ex = excerpt_of(path, lines, [b for b, _ in fresh])
        if len(ex.text) >= 40:
            left = room()
            if left is not None and left <= 0:
                stopped = f"max-credits ({max_credits}) reached"
                not_reached.append(path)
                continue
            cap = max_checks if left is None else min(max_checks, left)
            print(f"{path}: sending {len(ex.text)} characters to Lenz (max {cap} checks)…")
            try:
                result = review(ex.text, key, cap, timeout, sources)
            except LenzError as e:
                failed(e, path)
                continue
            found = rows_from(result, ex)
            reported = credits_of(result)
            checks += len(found) if reported is None else reported
            print(f"{path}: Lenz review {result.get('review_id')}: {len(found)} claims checked.")
            if result.get("status") == "completed":
                if not found:
                    # Most likely a response format this version does not know; field names help a bug report.
                    print(f"::warning::Lenz returned no claims for {path}. Response shape: {describe_shape(result)}")
                for _, h in fresh:
                    new_cache[h] = []
                retry: set[str] = set()  # paragraphs with a failed check are sent again next run
                for r in found:
                    b, h = _block_for(r, fresh, lines)
                    new_cache[h].append(row_to_cache(r, b[0] + 1))
                    if r.failed:
                        retry.add(h)
                for h in retry:
                    new_cache.pop(h, None)
            else:
                incomplete = True
                notes.append(f"`{path}`: the Lenz review ended as `{result.get('status')}`; not every claim was checked. "
                             "Lenz refunds the checks it could not finish.")
            rows += found
        elif not fresh_cites and not reused:
            print(f"{path}: nothing checkable changed, skipped.")
            continue

        if fresh_cites:
            left = room()
            if left is not None and len(fresh_cites) > left:
                dropped = len(fresh_cites) - max(left, 0)
                notes.append(f"`{path}`: {dropped} citation(s) not checked (max-credits: {max_credits}).")
                fresh_cites = fresh_cites[: max(left, 0)]
            if not fresh_cites:
                continue
            print(f"{path}: checking {len(fresh_cites)} citation(s) to sources at the end of the document…")
            try:
                pairs, charged = check_citations([c for c, _ in fresh_cites], key, timeout)
            except LenzError as e:  # the prose review already ran: report it rather than lose it
                failed(e, path)
                continue
            checks += charged
            new_rows = citation_rows(pairs)
            rows += new_rows
            for (c, h), r in zip(fresh_cites, new_rows):
                if r.triage != "not_checked":  # an unreadable page may read fine next time
                    new_cache[h] = [row_to_cache(r, c.line)]

    if not_reached:
        notes.append(f"Not checked because {stopped}: {', '.join(f'`{p}`' for p in not_reached)}.")
        print(f"::warning::Not checked because {stopped}: {', '.join(not_reached)}")

    annotate(rows)
    body = render(rows, len(files), checks, notes, alerts)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(body + "\n")
    if pr and token and repo and env("COMMENT", "true") == "true":
        comment = body
        if use_cache and new_cache:
            tagged = body + "\n" + encode_cache(new_cache, key)
            if len(tagged) < GITHUB_COMMENT_LIMIT - 1000:
                comment = tagged
            else:
                print("::warning::The verdict cache does not fit in the PR comment; the next run checks everything again.")
        try:
            upsert_comment(comment, token, repo, pr["number"], existing)
        except urllib.error.HTTPError as e:
            print(f"::warning::Could not comment on the PR (HTTP {e.code}). Grant `pull-requests: write`.")

    fixes = sum(r.triage == "fix" for r in rows)
    reviews = sum(r.triage == "review" for r in rows)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as fh:
            fh.write(f"fix={fixes}\nreview={reviews}\nok={len(rows) - fixes - reviews}\nchecks={checks}\n"
                     f"cached={sum(r.cached for r in rows)}\n")
    if (fail_on == "fix" and fixes) or (fail_on == "review" and fixes + reviews):
        print(f"::error::Lenz found {fixes} to fix and {reviews} to review (fail-on: {fail_on}).")
        return 1
    if incomplete and fail_on != "none":
        print(f"::error::Lenz could not check everything (fail-on: {fail_on}), so this run cannot pass the gate.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import lenz_check as lc  # noqa: E402

DOC = """# Printers

Intro paragraph that did not change.

The HP 3002dw uses 139A and 139X cartridges in Europe.
The 139X yields about 4,000 pages.

```bash
echo "code is skipped"
```

Last paragraph, unchanged.
"""


def test_added_lines_parses_hunks():
    diff = "@@ -0,0 +1,3 @@\n+a\n+b\n+c\n@@ -10 +12 @@\n-x\n+y\n@@ -20,2 +22,0 @@\n"
    assert lc.added_lines(diff) == {1, 2, 3, 12}


def test_excerpt_keeps_only_changed_paragraphs_and_maps_lines():
    ex = lc.build_excerpt("docs/p.md", DOC, changed={6})
    assert ex.text == (
        "The HP 3002dw uses 139A and 139X cartridges in Europe.\nThe 139X yields about 4,000 pages."
    )
    assert ex.line_at(0) == 5
    assert ex.line_at(ex.text.index("The 139X")) == 6


def test_excerpt_full_scope_skips_code_fences():
    ex = lc.build_excerpt("p.md", DOC, changed=None)
    assert "echo" not in ex.text
    assert "Last paragraph" in ex.text
    assert ex.line_at(ex.text.index("Last")) == 12


def test_render_orders_fix_first_and_escapes_pipes():
    rows = [
        lc.Row("a.md", 3, "ok", "True", "high", "Fine claim", "", "", ""),
        lc.Row("a.md", 9, "fix", "False", "high", "A | B", "Wrong year", "Say 2022", "https://lenz.io/x"),
        lc.Row("a.md", 5, "review", "Mixed", "low", "Maybe", "Thin evidence", "", ""),
    ]
    body = lc.render(rows, files=1, checks=3)
    assert body.startswith(lc.MARKER)
    assert "**1 to fix**, 1 to review, 1 ok" in body
    assert body.index("`a.md:9`") < body.index("`a.md:5`")
    assert "A \\| B" in body and "**Suggestion:** Say 2022" in body
    assert "[False (high)](https://lenz.io/x)" in body


# ------------------------------------------------------------------ end to end


class FakeLenz(BaseHTTPRequestHandler):
    sent = []

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    checks = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.headers["Authorization"] == "Bearer lenz_test"
        if self.path.endswith("/check"):
            assert self.headers["X-Lenz-API-Version"] == "2026-10-11"
            FakeLenz.checks.append(body)
            self._json(202, {"check_id": "c1", "status": "queued", "poll_after_seconds": 3})
            return
        assert self.headers["X-Lenz-API-Version"] == "2026-10-11"
        FakeLenz.sent.append(body)
        self._json(202, {"review_id": "r1", "status": "queued"})

    def do_GET(self):
        if "/checks/" in self.path:
            assert self.headers["X-Lenz-API-Version"] == "2026-10-11"
            findings = []
            for i, item in enumerate(FakeLenz.checks[-1]["items"]):
                wrong = "1995" in item["statement"]
                findings.append({
                    "index": i, "verifier": "citation", "status": "completed", "is_issue": wrong,
                    "statement": item["statement"], "verdict": "Contradicted" if wrong else "Supported",
                    "confidence": None, "rationale": "The source says 1991." if wrong else "The source says so.",
                    "citation": {"cited": {"url": item.get("url")}, "source": {"read": "full"},
                                 "snippet": "first released it in 1991" if wrong else "completed in 1889"},
                })
            self._json(200, {"check_id": "c1", "verifier": "citation", "status": "completed",
                             "credits": {"charged": len(findings)}, "findings": findings})
            return
        assert self.headers["X-Lenz-API-Version"] == "2026-10-11"
        text = FakeLenz.sent[-1]["text"]
        if "[^py]:" in text:  # sources sent along: Lenz checks the citations in the same review
            py, eiffel = text.index("Python was first"), text.index("The Eiffel Tower")
            self._json(200, {"review_id": "r1", "status": "completed", "credits": {"charged": 3}, "findings": [
                {"verifier": "fact", "statement": "Python was first released in 1995 by Guido van Rossum.",
                 "verdict": "Inaccurate", "confidence": "high", "triage": "fix",
                 "positions": [{"start": py, "end": py + 20, "text": "Python was first"}]},
                {"verifier": "citation", "statement": "Python was first released in 1995 by Guido van Rossum.[^py]",
                 "verdict": "Contradicted", "confidence": None, "triage": "fix", "rationale": "The source says 1991.",
                 "positions": [{"start": py, "end": py + 20, "text": None}],
                 "citation": {"cited": {"url": "https://en.wikipedia.org/wiki/Python_(programming_language)"},
                              "snippet": "first released it in 1991"}},
                {"verifier": "citation", "statement": "The Eiffel Tower was completed in 1889 for the World's Fair [1].",
                 "verdict": "Supported", "triage": "ok", "rationale": "The source says so.",
                 "positions": [{"start": eiffel, "end": eiffel + 10, "text": None}],
                 "citation": {"cited": {"url": "https://en.wikipedia.org/wiki/Eiffel_Tower"}, "snippet": "1889"}},
            ]})
            return
        if "4,000" not in text:
            self._json(200, {"review_id": "r1", "status": "completed", "credits": {"charged": 1},
                             "findings": [{"verifier": "fact", "statement": "Python was first released in 1995.",
                                           "verdict": "Inaccurate", "confidence": "high", "triage": "fix"}]})
            return
        start = text.index("4,000")
        self._json(
            200,
            {
                "status": "completed",
                "credits_charged": 2,
                "findings": [
                    {
                        "verifier": "fact",
                        "statement": "The 139X yields about 4,000 pages.",
                        "verdict": "Mostly False",
                        "confidence": "high",
                        "triage": "fix",
                        "rationale": "HP lists 4,000 pages for 139X.",
                        "suggestion": {"rewrite": "The 139X yields about 4,000 pages (ISO)."},
                        "positions": [{"start": start, "end": start + 5, "text": "4,000"}],
                        "lenz_url": "https://lenz.io/workbench/abc",
                    },
                    {
                        "verifier": "fact",
                        "statement": "The HP 3002dw uses 139A and 139X cartridges in Europe.",
                        "verdict": "True",
                        "confidence": "high",
                        "triage": "ok",
                        "positions": [{"start": 0, "end": 10, "text": "The HP"}],
                    },
                ],
            },
        )


def run(cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


def test_end_to_end(tmp_path, monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), FakeLenz)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    repo = tmp_path / "repo"
    repo.mkdir()
    run(["git", "init", "-q", "-b", "main"], repo)
    run(["git", "config", "user.email", "t@t"], repo)
    run(["git", "config", "user.name", "t"], repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "p.md").write_text(DOC.replace("about 4,000", "about 3,000"))
    (repo / "notes.txt").write_text("not markdown")
    run(["git", "add", "."], repo)
    run(["git", "commit", "-qm", "base"], repo)
    base = run(["git", "rev-parse", "HEAD"], repo).strip()
    (repo / "docs" / "p.md").write_text(DOC)
    run(["git", "commit", "-qam", "change"], repo)

    summary = tmp_path / "summary.md"
    outputs = tmp_path / "outputs"
    monkeypatch.chdir(repo)
    monkeypatch.setattr(lc, "API", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)
    for k, v in {
        "INPUT_LENZ_API_KEY": "lenz_test",
        "INPUT_BASE": base,
        "INPUT_HEAD": "HEAD",
        "INPUT_FAIL_ON": "fix",
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_OUTPUT": str(outputs),
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)

    code = lc.main()
    server.shutdown()

    sent = FakeLenz.sent[-1]
    assert "Intro paragraph" not in sent["text"]  # unchanged paragraph not sent
    assert sent["max_checks"] == 15
    out = summary.read_text()
    assert "`docs/p.md:6`" in out  # finding mapped back to the changed line
    assert "Checks used: 2" in out
    assert code == 1  # fail-on: fix
    assert "fix=1\n" in outputs.read_text() and "checks=2\n" in outputs.read_text()


def test_triage_falls_back_to_verdict_and_fact_url():
    ex = lc.build_excerpt("a.md", "Paris is the capital of Germany.", None)
    rows = lc.rows_from(
        {"findings": [
            {"statement": "Paris is the capital of Germany.", "verdict": "False", "confidence": "high",
             "rationale": "It is France.", "fact": {"url": "https://lenz.io/f/1"}},
            {"statement": "x", "verdict": "Mostly true"},
            {"statement": "y", "verdict": "No public source"},
            {"statement": "z", "verdict": "Accurate"},
        ]},
        ex,
    )
    assert [r.triage for r in rows] == ["fix", "review", "not_checked", "ok"]
    assert rows[0].url == "https://lenz.io/f/1"
    assert rows[0].line == 1


def test_yaml_files_parse():
    yaml = __import__("pytest").importorskip("yaml")
    root = Path(__file__).resolve().parent.parent
    for f in [root / "action.yml", *root.glob(".github/workflows/*.yml"), *root.glob("examples/*.yml")]:
        assert isinstance(yaml.safe_load(f.read_text()), dict), f


def test_glob_match_double_star_spans_zero_or_more_folders():
    assert lc.glob_match("docs/a.md", "docs/**/*.md")
    assert lc.glob_match("docs/x/y/a.md", "docs/**/*.md")
    assert lc.glob_match("README.md", "**/*.md")
    assert lc.glob_match("README.md", "*.md")
    assert not lc.glob_match("docs/a.md", "*.md")
    assert not lc.glob_match("src/a.md", "docs/**/*.md")


def test_rest_format_claims_and_issues():
    text = "Python was first released in 1991. The Great Wall is visible from the Moon."
    ex = lc.build_excerpt("a.md", text, None)
    result = {
        "credits": {"charged": 2},
        "claims": [
            {"index": 0, "claim": "Python was first released in 1991.",
             "positions": [{"start": 0, "end": 34, "text": "Python was first released in 1991."}],
             "result": {"verdict": "True", "confidence": "high", "is_issue": False}},
            {"index": 1, "claim": "The Great Wall is visible from the Moon.",
             "positions": [{"start": 35, "end": 75}], "result": {}},
        ],
        "issues": [
            {"claim_index": 1, "claim": "The Great Wall is visible from the Moon.", "verdict": "False",
             "confidence": "high", "rationale": "Too narrow.", "suggested_rewrite": "It is not visible.",
             "verification_url": "https://lenz.io/workbench/x"},
        ],
    }
    rows = lc.rows_from(result, ex)
    assert [r.triage for r in rows] == ["ok", "fix"]
    assert rows[1].suggestion == "It is not visible."
    assert rows[1].url == "https://lenz.io/workbench/x"
    assert rows[1].rationale == "Too narrow."


# ------------------------------------------------------------------ citations

CITED = """# History

Intro paragraph that did not change [1].

Python was first released in 1995 by Guido van Rossum.[^py] The Eiffel Tower
was completed in 1889 for the World's Fair [1]. Several later studies agree on this [2-3].
See the [official page][moon] for more about the Moon and its orbit.

[^py]: Python history, https://en.wikipedia.org/wiki/Python_(programming_language).
[moon]: https://en.wikipedia.org/wiki/Moon "Moon"

## References

1. Eiffel Tower, https://en.wikipedia.org/wiki/Eiffel_Tower
2. A printed book with no link.
3. A paper,
   https://doi.org/10.1038/nature12373
"""


def test_find_sources_reads_footnotes_link_definitions_and_reference_list():
    sources, skip = lc.find_sources(CITED.splitlines())
    assert sources["^py"].url == "https://en.wikipedia.org/wiki/Python_(programming_language)"
    assert sources["moon"].url == "https://en.wikipedia.org/wiki/Moon"
    assert sources["1"].url == "https://en.wikipedia.org/wiki/Eiffel_Tower"
    assert sources["2"].url is None and sources["2"].doi is None
    assert sources["3"].doi == "10.1038/nature12373"  # from a continuation line
    lines = CITED.splitlines()
    assert {lines[i] for i in skip} >= {"## References", "2. A printed book with no link."}
    assert not any(lines[i].startswith("Python") for i in skip)


def test_find_citations_pairs_changed_sentences_with_their_sources():
    cites, skip, no_link = lc.find_citations("h.md", CITED, changed={6})
    got = [(c.line, c.source.label, c.statement) for c in cites]
    assert got == [
        (5, "[^py]", "Python was first released in 1995 by Guido van Rossum."),
        (5, "[1]", "The Eiffel Tower was completed in 1889 for the World's Fair."),
        (6, "[3]", "Several later studies agree on this."),
        (7, "[moon]", "See the official page for more about the Moon and its orbit."),
    ]
    assert no_link == ["[2]"]
    assert cites[0].source.url == "https://en.wikipedia.org/wiki/Python_(programming_language)"
    assert cites[2].source.doi == "10.1038/nature12373"
    # the reference list is not a paragraph of prose: it goes to Lenz only as the sources of what cites it
    text = lc.build_excerpt("h.md", CITED, None, skip).text
    assert "Eiffel Tower, https" not in text and "[^py]:" not in text
    assert "Python was first released" in text


def test_reference_block_holds_the_cited_definitions_under_their_heading():
    lines = CITED.splitlines()
    sources, skip = lc.find_sources(lines)
    block = [b for b in lc.paragraphs(lines, skip) if "Python" in lines[b[0]]][0]
    keys = lc.cited_keys(lines, block, sources)
    assert keys == {"^py", "1", "2", "3", "moon"}
    assert lc.cited_keys(lines, [2], sources) == {"1"}  # "Intro paragraph that did not change [1]."
    ref = lc.reference_blocks(lines, sources, {"^py", "1", "3"})
    assert [[lines[i] for i in b] for b in ref] == [
        ["[^py]: Python history, https://en.wikipedia.org/wiki/Python_(programming_language)."],
        ["## References",
         "1. Eiffel Tower, https://en.wikipedia.org/wiki/Eiffel_Tower",
         "3. A paper,",
         "   https://doi.org/10.1038/nature12373"],
    ]
    assert [[lines[i] for i in b] for b in lc.reference_blocks(lines, sources, {"1"})] == [[
        "## References", "1. Eiffel Tower, https://en.wikipedia.org/wiki/Eiffel_Tower"]]


def test_changed_source_rechecks_every_sentence_that_cites_it():
    line = CITED.splitlines().index("1. Eiffel Tower, https://en.wikipedia.org/wiki/Eiffel_Tower") + 1
    cites, _, _ = lc.find_citations("h.md", CITED, changed={line})
    assert [(c.line, c.source.label) for c in cites] == [(3, "[1]"), (5, "[1]")]


def test_no_reference_apparatus_means_no_citations():
    assert lc.find_citations("p.md", DOC, None) == ([], set(), [])


def cite_rows(*findings):
    ex = lc.build_excerpt("a.md", "A sentence that cites a source [1].", None)
    return lc.rows_from({"findings": [
        {"verifier": "citation", "statement": "A sentence that cites a source [1].",
         "positions": [{"start": 0, "end": 10, "text": None}],
         "citation": {"cited": {"url": "https://x"}, **f.pop("citation", {})}, **f}
        for f in findings
    ]}, ex, {"https://x": ["[1]"]})


def test_citation_verdicts_triage():
    rows = cite_rows(*({"verdict": v} for v in ("Supported", "Partly supported", "Contradicted", "Unsupported", "Not checked")))
    assert [r.triage for r in rows] == ["ok", "review", "fix", "fix", "not_checked"]
    assert rows[0].source == "[[1]](https://x)"
    assert rows[0].statement == "A sentence that cites a source." and rows[0].line == 1
    rows[4].rationale = "The page could not be read (bot blocked)."
    assert "Why: The page could not be read (bot blocked)." in lc.render(rows, files=1, checks=5)


def test_end_to_end_checks_citations_to_end_of_document_sources(tmp_path, monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), FakeLenz)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    repo = tmp_path / "repo"
    repo.mkdir()
    run(["git", "init", "-q", "-b", "main"], repo)
    run(["git", "config", "user.email", "t@t"], repo)
    run(["git", "config", "user.name", "t"], repo)
    (repo / "h.md").write_text(CITED.replace("in 1995", "in 1991"))
    run(["git", "add", "."], repo)
    run(["git", "commit", "-qm", "base"], repo)
    base = run(["git", "rev-parse", "HEAD"], repo).strip()
    (repo / "h.md").write_text(CITED)
    run(["git", "commit", "-qam", "change"], repo)

    summary = tmp_path / "summary.md"
    monkeypatch.chdir(repo)
    monkeypatch.setattr(lc, "API", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)
    for k, v in {
        "INPUT_LENZ_API_KEY": "lenz_test",
        "INPUT_BASE": base,
        "INPUT_HEAD": "HEAD",
        "INPUT_FAIL_ON": "fix",
        "INPUT_MAX_CITATIONS": "3",
        "GITHUB_STEP_SUMMARY": str(summary),
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    FakeLenz.checks.clear()

    code = lc.main()
    server.shutdown()

    assert FakeLenz.checks == []  # no separate /check: the review checks the citations
    text = FakeLenz.sent[-1]["text"]
    # the changed paragraph, then the definitions of the sources it cites, under their heading
    assert text.index("Python was first released") < text.index("[^py]: Python history") < text.index("## References")
    assert "1. Eiffel Tower, https" in text and "https://doi.org/10.1038/nature12373" in text
    assert "Intro paragraph" not in text  # unchanged, even though it cites [1] too
    assert FakeLenz.sent[-1]["max_checks"] == 15 + 3  # max-citations: 3 added for the 5 cited sources
    out = summary.read_text()
    assert "Cites [[^py]](https://en.wikipedia.org/wiki/Python_(programming_language))" in out
    assert "**Source says:** first released it in 1991" in out
    assert "`h.md:5`" in out
    assert "cited without a URL or DOI, so Lenz may not be able to check: [2]" in out
    assert code == 1  # the contradicted citation is a fix


def test_citation_reasons_are_spelled_out():
    src = lc.Source("[1]", "", [9], url="https://x")
    rows = cite_rows(
        {"verdict": "Not checked", "citation": {"reason": "blocked"}},
        {"verdict": "Not checked", "citation": {"reason": "no_text"}},
        {"verdict": "Unsupported", "rationale": "Not there.", "citation": {"reason": "quote_not_in_source"}},
        {"verdict": "Not checked", "citation": {"reason": "brand_new_reason"}},
    )
    assert rows[0].triage == "not_checked" and "blocked Lenz's reader" in rows[0].rationale
    assert "no readable text" in rows[1].rationale
    assert rows[2].rationale == "Not there. (the quoted words are not in the source)"
    assert rows[3].rationale == "Brand new reason."


def test_failed_checks_are_not_checked_and_say_the_credit_was_refunded():
    ex = lc.build_excerpt("a.md", "Paris is the capital of France.", None)
    rows = lc.rows_from({"findings": [
        {"statement": "Paris is the capital of France.", "status": "failed", "verdict": None, "triage": "fix",
         "failure": {"code": "upstream_unavailable", "detail": "The research providers were unavailable."}},
    ]}, ex)
    assert rows[0].triage == "not_checked" and rows[0].failed
    assert rows[0].verdict == "Check failed"
    assert "refunded" in rows[0].rationale and "research providers were unavailable" in rows[0].rationale
    row = cite_rows({"status": "failed", "failure": {"code": "internal"}})[0]
    assert row.failed and row.verdict == "Check failed" and "refunded" in row.rationale


# ------------------------------------------------------------------ citations through /review


def fake_review(sent, findings=lambda text: []):
    def review(text, key, max_checks, timeout, sources=None, language="auto"):
        sent.append({"text": text, "max_checks": max_checks})
        return {"review_id": f"r{len(sent)}", "status": "completed", "credits": {"charged": 1},
                "findings": findings(text)}
    return review


def test_a_changed_link_resends_every_paragraph_that_cites_it(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "review", fake_review(sent))
    line = CITED.splitlines().index("1. Eiffel Tower, https://en.wikipedia.org/wiki/Eiffel_Tower") + 1
    lc.check_targets([lc.Target("h.md", CITED, {line})], lc.Settings(key="k"), {})
    text = sent[0]["text"]
    assert "Intro paragraph that did not change [1]." in text and "The Eiffel Tower" in text
    assert "## References\n1. Eiffel Tower, https" in text
    assert "A printed book" in text  # [2-3] in the same paragraph cites it


def test_a_source_definition_is_part_of_the_cache_key(monkeypatch):
    sent = []
    cite = lambda text: [{"verifier": "citation", "statement": "Intro paragraph that did not change [1].",
                          "verdict": "Supported", "triage": "ok",
                          "positions": [{"start": text.index("Intro"), "end": text.index("Intro") + 5}],
                          "citation": {"cited": {"url": "https://en.wikipedia.org/wiki/Eiffel_Tower"}}}]
    monkeypatch.setattr(lc, "review", fake_review(sent, cite))
    cfg = lc.Settings(key="k")
    first = lc.check_targets([lc.Target("h.md", CITED, None)], cfg, {})
    assert len(sent) == 1 and first.rows[0].source == "[[1]](https://en.wikipedia.org/wiki/Eiffel_Tower)"
    again = lc.check_targets([lc.Target("h.md", CITED, None)], cfg, first.cache)
    assert len(sent) == 1 and again.rows[0].cached  # nothing changed: nothing sent
    moved = CITED.replace("wiki/Eiffel_Tower", "wiki/Tour_Eiffel")
    lc.check_targets([lc.Target("h.md", moved, None)], cfg, first.cache)
    assert len(sent) == 2  # the link moved: the paragraphs citing [1] go again


def test_an_unreadable_source_is_cached_so_its_paragraph_is_not_billed_again(monkeypatch):
    sent = []
    blocked = lambda text: [{"verifier": "citation", "statement": "Intro paragraph that did not change [1].",
                             "verdict": "Not checked", "positions": [{"start": text.index("Intro"), "end": text.index("Intro") + 5}],
                             "citation": {"cited": {"url": "https://en.wikipedia.org/wiki/Eiffel_Tower"},
                                          "reason": "blocked"}}]
    monkeypatch.setattr(lc, "review", fake_review(sent, blocked))
    cfg = lc.Settings(key="k")
    out = lc.check_targets([lc.Target("h.md", CITED, None)], cfg, {})
    assert out.rows[0].triage == "not_checked" and "blocked" in out.rows[0].rationale
    assert out.rows[0].line == 3 and len(out.cache) == 3
    again = lc.check_targets([lc.Target("h.md", CITED, None)], cfg, out.cache)
    assert len(sent) == 1 and "blocked" in again.rows[0].rationale


def test_a_failed_citation_check_is_sent_again(monkeypatch):
    sent = []
    failed = lambda text: [{"verifier": "citation", "statement": "Intro paragraph that did not change [1].",
                            "status": "failed", "failure": {"code": "upstream_unavailable"},
                            "positions": [{"start": text.index("Intro"), "end": text.index("Intro") + 5}],
                            "citation": {"cited": {"url": "https://en.wikipedia.org/wiki/Eiffel_Tower"}}}]
    monkeypatch.setattr(lc, "review", fake_review(sent, failed))
    out = lc.check_targets([lc.Target("h.md", CITED, None)], lc.Settings(key="k"), {})
    assert out.rows[0].failed and len(out.cache) == 2


SHARED = """# Shared source

The Eiffel Tower was completed in 1889 [1].

It is about 330 metres tall [1]. It was built for the 1889 World's Fair [1].

A paragraph with no citation at all, long enough to be checked.

## References

1. Eiffel Tower. https://en.wikipedia.org/wiki/Eiffel_Tower
2. Never cited. https://example.com/unused
"""


def test_paragraphs_sharing_a_source_send_its_definition_once(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "review", fake_review(sent))
    lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k"), {})
    text = sent[0]["text"]
    assert text.count("1. Eiffel Tower. https") == 1 and text.count("## References") == 1
    assert "Never cited" not in text and "example.com/unused" not in text  # a source nobody cites is not sent
    assert text.endswith("## References\n1. Eiffel Tower. https://en.wikipedia.org/wiki/Eiffel_Tower")
    assert sent[0]["max_checks"] == 15 + 3  # [1] is cited three times, each checked


def test_only_the_changed_paragraph_and_the_sources_it_cites_are_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "review", fake_review(sent))
    line = SHARED.splitlines().index("It is about 330 metres tall [1]. It was built for the 1889 World's Fair [1].") + 1
    lc.check_targets([lc.Target("s.md", SHARED, {line})], lc.Settings(key="k"), {})
    text = sent[0]["text"]
    assert text.startswith("It is about 330 metres tall") and "completed in 1889" not in text
    assert "no citation at all" not in text and "1. Eiffel Tower" in text


def test_a_changed_source_nobody_cites_checks_nothing(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "review", fake_review(sent))
    line = SHARED.splitlines().index("2. Never cited. https://example.com/unused") + 1
    out = lc.check_targets([lc.Target("s.md", SHARED, {line})], lc.Settings(key="k"), {})
    assert sent == [] and out.rows == []


def test_unsupported_and_contradicted_citations_show_what_the_source_says(monkeypatch):
    sent = []
    def two(text):
        a, b = text.index("It is about"), text.index("It was built")
        return [
            {"verifier": "citation", "statement": "It is about 330 metres tall [1].", "verdict": "Unsupported",
             "triage": "fix", "rationale": "The page gives no height.", "positions": [{"start": a, "end": a + 5}],
             "citation": {"cited": {"url": "https://en.wikipedia.org/wiki/Eiffel_Tower"}, "snippet": "",
                          "reason": "claim_not_in_source"}},
            {"verifier": "citation", "statement": "It was built for the 1889 World's Fair [1].", "verdict": "Contradicted",
             "triage": "fix", "rationale": "The source says 1900.", "positions": [{"start": b, "end": b + 5}],
             "citation": {"cited": {"url": "https://en.wikipedia.org/wiki/Eiffel_Tower"}, "snippet": "for the 1900 fair"}},
        ]
    monkeypatch.setattr(lc, "review", fake_review(sent, two))
    out = lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k"), {})
    assert [(r.line, r.triage, r.verdict) for r in out.rows] == [
        (5, "fix", "Unsupported"), (5, "fix", "Contradicted"),
        (3, "not_checked", "No verdict"),  # "completed in 1889 [1]" was sent, and Lenz said nothing about it
    ]
    assert all(r.source == "[[1]](https://en.wikipedia.org/wiki/Eiffel_Tower)" for r in out.rows)
    body = lc.render(out.rows, files=1, checks=2)
    assert "**Source says:** for the 1900 fair" in body and "The page gives no height." in body
    assert out.fixes == 2


def test_max_citations_zero_sends_no_sources(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "review", fake_review(sent))
    lc.check_targets([lc.Target("h.md", CITED, None)], lc.Settings(key="k", max_citations=0), {})
    assert all(s["max_checks"] == 15 for s in sent)
    assert "[^py]:" not in sent[0]["text"].split("[moon]")[0]  # only as prose, never appended as sources


def test_each_footnote_and_link_definition_is_its_own_block():
    # Lenz reads definitions on consecutive lines as one reference (seen live on 2026-12-23).
    lines = CITED.splitlines()
    sources, _ = lc.find_sources(lines)
    ex = lc.excerpt_of("h.md", lines, lc.reference_blocks(lines, sources, {"^py", "moon"}))
    assert ex.text == ("[^py]: Python history, https://en.wikipedia.org/wiki/Python_(programming_language).\n\n"
                       "[moon]: https://en.wikipedia.org/wiki/Moon \"Moon\"")


def test_the_link_shown_is_the_source_lenz_read():
    # Live on 2026-12-23 Lenz glued "[moon]: url" onto the footnote above it and reported that url as
    # cited, while it read the DOI. The row must link the DOI, under the document's own marker.
    ex = lc.build_excerpt("a.md", "Nanodiamonds measure temperature inside living cells.[^nv]", None)
    rows = lc.rows_from({"findings": [{
        "verifier": "citation", "verdict": "Supported", "triage": "ok",
        "statement": "Nanodiamonds measure temperature inside living cells.[^nv]",
        "positions": [{"start": 0, "end": 10, "text": None}],
        "citation": {"cited": {"url": "https://en.wikipedia.org/wiki/Moon", "doi": "10.1038/nature12373"},
                     "source": {"url": "https://doi.org/10.1038/nature12373", "read": "full"}},
    }]}, ex, {"https://doi.org/10.1038/nature12373": ["[^nv]"], "https://en.wikipedia.org/wiki/Moon": ["[moon]"]})
    assert rows[0].source == "[[^nv]](https://doi.org/10.1038/nature12373)"


def test_a_dead_link_is_a_fix_with_its_reason():
    # Live on 2026-12-23: a 404 came back as Unsupported, triage fix, no rationale, reason page_not_found.
    rows = cite_rows({"verdict": "Unsupported", "triage": "fix", "rationale": None,
                      "citation": {"reason": "page_not_found", "snippet": "", "source": {"read": "not_found"}}})
    assert rows[0].triage == "fix" and rows[0].rationale == "The page was not found."


def test_what_lenz_left_unchecked_past_the_budget_is_shown_not_dropped(monkeypatch):
    sent = []
    def over(text):
        a = text.index("It was built")
        return [{"verifier": "fact", "statement": "The Eiffel Tower was completed in 1889.", "verdict": "Accurate",
                 "triage": "ok", "positions": [{"start": text.index("The Eiffel"), "end": 10}]}]
    def review(text, key, max_checks, timeout, sources=None, language="auto"):
        sent.append(text)
        a = text.index("It was built")
        return {"status": "completed", "credits": {"charged": 1}, "findings": over(text), "unchecked": [
            {"verifier": "fact", "index": 3, "statement": "It was built for the 1889 World's Fair.",
             "positions": [{"start": a, "end": a + 10}]},
            {"verifier": "citation", "index": 2, "statement": "It was built for the 1889 World's Fair [1].",
             "citation": "https://en.wikipedia.org/wiki/Eiffel_Tower", "positions": [{"start": a, "end": a + 10}]},
        ]}
    monkeypatch.setattr(lc, "review", review)
    out = lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k"), {})
    assert out.checks == 1  # only what Lenz checked is counted
    over_budget = [r for r in out.rows if r.rationale == lc.OVER_BUDGET]
    assert [(r.line, r.statement) for r in over_budget] == [
        (5, "It was built for the 1889 World's Fair."), (5, "It was built for the 1889 World's Fair.")]
    assert any("2 more claim(s) or citation(s) past the budget" in n for n in out.notes)
    no_verdict = [r for r in out.rows if r.verdict == "No verdict"]
    # line 3 and the first sentence of line 5 cite [1] too, and got nothing; the over-budget citation is accounted for
    assert [r.line for r in no_verdict] == [3, 5]
    body = lc.render(out.rows, files=1, checks=out.checks, notes=out.notes)
    assert "past the budget" in body and "4 not checked" in body
    assert all(r.triage == "not_checked" for r in over_budget + no_verdict)


def test_a_citation_with_a_verdict_is_not_reported_missing(monkeypatch):
    ex_doc = "# T\n\nThe Eiffel Tower was completed in 1889 [1].\n\n## References\n\n1. Eiffel. https://e.org/eiffel\n"
    def review(text, key, max_checks, timeout, sources=None, language="auto"):
        a = text.index("The Eiffel")
        return {"status": "completed", "findings": [
            {"verifier": "citation", "statement": "The Eiffel Tower was completed in 1889 [1].", "verdict": "Supported",
             "triage": "ok", "positions": [{"start": a, "end": a + 5}], "citation": {"cited": {"url": "https://e.org/eiffel"}}}]}
    monkeypatch.setattr(lc, "review", review)
    out = lc.check_targets([lc.Target("t.md", ex_doc, None)], lc.Settings(key="k"), {})
    assert [r.verdict for r in out.rows] == ["Supported"]


def test_a_fork_pr_without_the_secret_is_skipped_not_failed(tmp_path, monkeypatch, capsys):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 3, "head": {"repo": {"full_name": "someone/fork"}}}}))
    for k in list(os.environ):
        if k.startswith(("INPUT_", "GITHUB_")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    assert lc.main() == 0
    assert "comes from a fork" in capsys.readouterr().out


def test_a_missing_key_on_our_own_pr_still_fails(tmp_path, monkeypatch, capsys):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 3, "head": {"repo": {"full_name": "o/r"}}}}))
    for k in list(os.environ):
        if k.startswith(("INPUT_", "GITHUB_")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    assert lc.main() == 1
    assert "lenz-api-key is empty" in capsys.readouterr().out


def test_fail_on_fix_blocks_a_dead_link_but_not_a_refunded_failed_check():
    dead = cite_rows({"verdict": "Unsupported", "triage": "fix", "citation": {"reason": "page_not_found"}})
    assert lc.gate(lc.Outcome(rows=dead), "fix") == 1
    failed = cite_rows({"status": "failed", "failure": {"code": "upstream_unavailable"}})
    assert lc.gate(lc.Outcome(rows=failed), "fix") == 0  # shown as "Check failed", retried next run
    assert lc.gate(lc.Outcome(rows=failed), "none") == 0


BG = """# Дунав

Дунав е втората по дължина река в Европа след Волга [1]. Реката се влива в Черно море чрез делта в Румъния и Украйна.[^d]

[^d]: https://bg.wikipedia.org/wiki/Дунав

## Източници

1. Дунав. Уикипедия. https://bg.wikipedia.org/wiki/Дунав
"""


def test_a_bulgarian_document_with_two_markers_for_one_page(monkeypatch):
    # Shape of Lenz review aa021699 (2026-12-23): Cyrillic URLs come back as written, not percent-encoded.
    url = "https://bg.wikipedia.org/wiki/Дунав"
    def review(text, key, max_checks, timeout, sources=None, language="auto"):
        assert "## Източници\n1. Дунав. Уикипедия." in text and "[^d]: " + url in text
        out = []
        for st in ("Дунав е втората по дължина река в Европа след Волга [1].",
                   "Реката се влива в Черно море чрез делта в Румъния и Украйна.[^d]"):
            a = text.index(st)
            out.append({"verifier": "citation", "statement": st, "verdict": "Supported", "triage": "ok",
                        "positions": [{"start": a, "end": a + len(st), "text": None}],
                        "citation": {"cited": {"url": url}, "source": {"url": url, "language": "bg"}}})
        return {"status": "completed", "findings": out}
    monkeypatch.setattr(lc, "review", review)
    out = lc.check_targets([lc.Target("bg.md", BG, None)], lc.Settings(key="k"), {})
    assert [(r.line, r.source, r.statement) for r in out.rows] == [
        (3, f"[[1]]({url})", "Дунав е втората по дължина река в Европа след Волга."),
        (3, f"[[^d]]({url})", "Реката се влива в Черно море чрез делта в Румъния и Украйна."),
    ]


# ------------------------------------------------------------------ budget kept in the cache, answer language


def _over_budget_review(sent):
    def review(text, key, max_checks, timeout, sources=None, language="auto"):
        sent.append({"text": text, "max_checks": max_checks, "language": language})
        a = text.index("It was built")
        found = [{"verifier": "fact", "statement": "The Eiffel Tower was completed in 1889.", "verdict": "Accurate",
                  "triage": "ok", "positions": [{"start": text.index("The Eiffel"), "end": 10}]}] if "The Eiffel" in text else []
        return {"status": "completed", "credits": {"charged": len(found)}, "findings": found,
            "unchecked": [{"verifier": "fact", "statement": "It was built for the 1889 World's Fair.",
                           "positions": [{"start": a, "end": a + 10}]}]}
    return review


def test_an_over_budget_paragraph_is_not_billed_again_at_the_same_budget(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "review", _over_budget_review(sent))
    first = lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k", max_checks=5), {})
    assert any(d.get("b") == [5, 10] for e in first.cache.values() for d in e)
    n = len(sent)
    again = lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k", max_checks=5), first.cache)
    assert len(sent) == n and again.checks == 0  # same budget: nothing sent, nothing billed
    assert [r.statement for r in again.rows if r.over_budget] == ["It was built for the 1889 World's Fair."]
    assert any("left unchecked past the budget on an earlier run" in x for x in again.notes)
    assert again.cache == first.cache  # kept for the run after


def test_a_raised_budget_sends_an_over_budget_paragraph_once_more(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "review", _over_budget_review(sent))
    first = lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k", max_checks=5), {})
    n = len(sent)
    raised = lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k", max_checks=20), first.cache)
    assert len(sent) == n + 1 and "It was built" in sent[-1]["text"]
    assert any(d.get("b") == [20, 10] for e in raised.cache.values() for d in e)
    # Lenz still left it past the raised budget: the next run at 20 sends nothing
    lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k", max_checks=20), raised.cache)
    assert len(sent) == n + 1
    # a lower budget never re-sends
    lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k", max_checks=3), raised.cache)
    assert len(sent) == n + 1


def test_an_over_budget_entry_cached_without_its_budget_is_retried_once(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "review", _over_budget_review(sent))
    first = lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k"), {})
    old = {h: [{k: v for k, v in d.items() if k != "b"} for d in e] for h, e in first.cache.items()}
    n = len(sent)
    again = lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k"), old)
    assert len(sent) == n + 1  # cached by a build that kept no budget: sent once
    lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k"), again.cache)
    assert len(sent) == n + 1


def test_a_fully_checked_paragraph_keeps_no_budget(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "review", fake_review(sent, lambda text: [
        {"verifier": "fact", "statement": "x", "verdict": "Accurate", "triage": "ok",
         "positions": [{"start": text.index("The Eiffel"), "end": 10}]}]))
    out = lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k", max_checks=5), {})
    assert all("b" not in d for e in out.cache.values() for d in e)
    lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k", max_checks=50), out.cache)
    assert len(sent) == 1  # a raised budget re-sends only what was left unchecked


def test_language_is_sent_and_defaults_to_the_drafts_own(monkeypatch):
    bodies = []
    monkeypatch.setattr(lc, "lenz", lambda method, path, key, body=None: bodies.append(body) or {
        "status": "completed", "review_id": "r"})
    lc.review("text", "k", 5, 10)
    lc.review("text", "k", 5, 10, None, "de")
    lc.review("text", "k", 5, 10, None, "")
    assert [b.get("language") for b in bodies] == ["auto", "de", None]
    assert [lc.language_of(v) for v in ("", "auto", "BG", " en ", "English")] == ["", "auto", "bg", "", ""]
    sent = []
    monkeypatch.setattr(lc, "review", _over_budget_review(sent))
    lc.check_targets([lc.Target("s.md", SHARED, None)], lc.Settings(key="k", language="bg"), {})
    assert sent[-1]["language"] == "bg"


def test_span_edits_are_shown_in_the_drafts_language_before_the_rewrite():
    sug = {"rewrite": "Musala is in the Rila mountains.",
           "edits": [{"text": "Той се намира в планината Пирин", "replacement": "Той се намира в планината Рила"}]}
    assert lc.suggestion_of(sug) == "\u201cТой се намира в планината Пирин\u201d \u2192 \u201cТой се намира в планината Рила\u201d"
    assert lc.suggestion_of({"rewrite": "Fixed.", "edits": []}) == "Fixed."
    assert lc.suggestion_of({"rewrite": None, "edits": [{"text": "", "replacement": "x"}]}) == ""
    assert lc.suggestion_of(None) == "" and lc.suggestion_of("plain") == "plain"
    ex = lc.excerpt_of("b.md", ["Мусала е в Пирин."], [[0]])
    rows = lc.rows_from({"findings": [{"verifier": "fact", "statement": "Мусала е в Пирин.", "verdict": "Inaccurate",
                                       "triage": "fix", "positions": [{"start": 0, "end": 5}],
                                       "suggestion": {"rewrite": "Мусала е в Рила.",
                                                      "edits": [{"text": "в Пирин", "replacement": "в Рила"}]}}]}, ex)
    body = lc.render(rows, files=1, checks=1, notes=[])
    assert "**Suggestion:** \u201cв Пирин\u201d \u2192 \u201cв Рила\u201d" in body


def test_an_unsupported_language_stops_the_run_with_one_alert(monkeypatch):
    calls = []
    def review(text, key, max_checks, timeout, sources=None, language="auto"):
        calls.append(text)
        raise lc.LenzError("HTTP 422", 422, "unsupported_language", {})
    monkeypatch.setattr(lc, "review", review)
    out = lc.check_targets([lc.Target("a.md", SHARED, None), lc.Target("b.md", SHARED, None)],
                           lc.Settings(key="k", language="xx"), {})
    assert len(calls) == 1 and out.incomplete
    assert out.alerts == ["**Lenz does not answer in the language `xx`.** Set the `language` input "
                          "to `auto`, to another ISO 639-1 code, or leave it empty for English."]
    assert any("`b.md`" in n for n in out.notes)


# ------------------------------------------------------------------ text that must not vanish silently


def _sent_texts(monkeypatch, doc, changed=None, **cfg):
    sent = []
    monkeypatch.setattr(lc, "review", fake_review(sent))
    out = lc.check_targets([lc.Target("d.md", doc, changed)], lc.Settings(key="k", **cfg), {})
    return [s["text"] for s in sent], out


def test_front_matter_is_not_sent_even_without_a_blank_line(monkeypatch):
    texts, _ = _sent_texts(monkeypatch, "---\ntitle: Tower\ndate: 2024-01-01\n---\n"
                                        "The tower is 330 metres tall and was finished in 1889.\n")
    assert texts == ["The tower is 330 metres tall and was finished in 1889."]
    # a thematic break at the top with no closing line is not front matter
    texts, _ = _sent_texts(monkeypatch, "---\nThe tower is 330 metres tall and was finished in 1889.\n")
    assert "330 metres" in texts[0]
    texts, _ = _sent_texts(monkeypatch, "---\nThe tower is 330 metres tall and was finished in 1889.\n\n---\n\nMore text.\n")
    assert "330 metres" in texts[0]


def test_a_paragraph_over_a_setext_underline_is_sent(monkeypatch):
    texts, _ = _sent_texts(monkeypatch, "The tower is 330 metres tall and was finished in 1889.\n---\n\nMore.\n")
    assert "330 metres" in texts[0]
    # a real table with only its header row is still dropped
    texts, _ = _sent_texts(monkeypatch, "| Height | Year |\n|---|---|\n\nThe tower is 330 metres tall and was finished in 1889.\n")
    assert texts == ["The tower is 330 metres tall and was finished in 1889."]


def test_a_four_backtick_fence_hides_the_fence_inside_it(monkeypatch):
    doc = ("# T\n\n````md\n```\nThe moon is made of cheese, said nobody in 1900.\n```\n````\n\n"
           "  ~~~\n  indented code in a list item, 1900\n  ~~~\n\n"
           "The tower is 330 metres tall and was finished in 1889.\n")
    texts, _ = _sent_texts(monkeypatch, doc)
    assert texts == ["# T\n\nThe tower is 330 metres tall and was finished in 1889."]
    assert lc.code_lines(["```", "a", "```` ", "b"]) == {0, 1, 2}  # longer closing fence closes it


def test_prose_under_a_sources_heading_is_sent_and_loose_bullets_are_named(monkeypatch):
    doc = ("# T\n\nThe tower is 330 metres tall and was finished in 1889 [1].\n\n## Sources\n\n"
           "Most facts here come from the city archive, opened in 1901.\n\n"
           "1. Tower page, https://example.org/tower\n- City archive, https://example.org/archive\n")
    texts, out = _sent_texts(monkeypatch, doc)
    assert "opened in 1901" in texts[0] and "1. Tower page" in texts[0]
    assert "City archive" not in texts[0]
    assert any("1 unnumbered line(s) under a Sources heading (from line 10)" in n for n in out.notes)


def test_a_changed_source_nothing_cites_is_named(monkeypatch):
    doc = ("# T\n\nThe tower is 330 metres tall and was finished in 1889 [1].\n\n## References\n\n"
           "1. Tower page, https://example.org/tower\n2. Unused page, https://example.org/unused\n")
    texts, out = _sent_texts(monkeypatch, doc, {8})
    assert texts == []
    assert any("nothing in the text cites, so not checked: [2]" in n for n in out.notes)


def test_a_change_too_short_to_check_is_named_unless_it_is_a_heading(monkeypatch):
    texts, out = _sent_texts(monkeypatch, "# T\n\nBuilt in 1889.\n", {3})
    assert texts == [] and any("too short to check on its own" in n and "line 3" in n for n in out.notes)
    texts, out = _sent_texts(monkeypatch, "# A new title\n\nBuilt in 1889.\n", {1})
    assert texts == [] and out.notes == []

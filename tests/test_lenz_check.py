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
    assert cites[0].item() == {
        "statement": "Python was first released in 1995 by Guido van Rossum.",
        "url": "https://en.wikipedia.org/wiki/Python_(programming_language)",
    }
    assert cites[2].item()["doi"] == "10.1038/nature12373"
    # the reference list is not sent to the prose review, the cited sentences are
    text = lc.build_excerpt("h.md", CITED, None, skip).text
    assert "Eiffel Tower, https" not in text and "[^py]:" not in text
    assert "Python was first released" in text


def test_changed_source_rechecks_every_sentence_that_cites_it():
    line = CITED.splitlines().index("1. Eiffel Tower, https://en.wikipedia.org/wiki/Eiffel_Tower") + 1
    cites, _, _ = lc.find_citations("h.md", CITED, changed={line})
    assert [(c.line, c.source.label) for c in cites] == [(3, "[1]"), (5, "[1]")]


def test_no_reference_apparatus_means_no_citations():
    assert lc.find_citations("p.md", DOC, None) == ([], set(), [])


def test_citation_verdicts_triage():
    rows = lc.citation_rows([
        (lc.Citation("a.md", 1, "s", lc.Source("[1]", "", [9], url="https://x")), {"verdict": v})
        for v in ("Supported", "Partly supported", "Contradicted", "Unsupported", "Not checked")
    ])
    assert [r.triage for r in rows] == ["ok", "review", "fix", "fix", "not_checked"]
    assert rows[0].source == "[[1]](https://x)"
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

    check = FakeLenz.checks[-1]
    assert check["verifier"] == "citation"
    assert [i.get("url") or i.get("doi") for i in check["items"]] == [
        "https://en.wikipedia.org/wiki/Python_(programming_language)",
        "https://en.wikipedia.org/wiki/Eiffel_Tower",
        "10.1038/nature12373",
    ]  # capped at max-citations: 3
    assert "Eiffel Tower, https" not in FakeLenz.sent[-1]["text"]
    out = summary.read_text()
    assert "Cites [[^py]](https://en.wikipedia.org/wiki/Python_(programming_language))" in out
    assert "**Source says:** first released it in 1991" in out
    assert "`h.md:5`" in out
    assert "1 more citations not checked (max-citations: 3)" in out
    assert "cited without a URL or DOI, so not checked: [2]" in out
    assert code == 1  # the contradicted citation is a fix


def test_citation_reasons_are_spelled_out():
    src = lc.Source("[1]", "", [9], url="https://x")
    rows = lc.citation_rows([
        (lc.Citation("a.md", 1, "s", src), {"verdict": "Not checked", "citation": {"reason": "blocked"}}),
        (lc.Citation("a.md", 2, "s", src), {"verdict": "Not checked", "citation": {"reason": "no_text"}}),
        (lc.Citation("a.md", 3, "s", src), {"verdict": "Unsupported", "rationale": "Not there.",
                                            "citation": {"reason": "quote_not_in_source"}}),
        (lc.Citation("a.md", 4, "s", src), {"verdict": "Not checked", "citation": {"reason": "brand_new_reason"}}),
    ])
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
    pairs = [(lc.Citation("a.md", 1, "s", lc.Source("[1]", "", [9], url="https://x")),
              {"status": "failed", "failure": {"code": "internal"}})]
    assert lc.citation_rows(pairs)[0].failed

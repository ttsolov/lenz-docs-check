"""Push mode (one issue per branch) and the command line (1.3.0)."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import lenz_check as lc  # noqa: E402

DOC = """# Facts

The Eiffel Tower was completed in 1889.
"""


class Fake(BaseHTTPRequestHandler):
    """A fake Lenz API plus the GitHub issue and commit-comment endpoints.

    A review answers one finding per line of its text: False when the line
    mentions 1995, else True, one credit each.
    """

    reviews: list = []
    issues: list = []
    issue_comments: list = []
    commit_comments: list = []
    pulls: list = []  # what GET /commits/{sha}/pulls answers

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None

    def do_POST(self):
        body = self._body()
        path = urlparse(self.path).path
        if path == "/repos/o/r/issues":
            issue = {"number": len(Fake.issues) + 1, "title": body["title"], "body": body["body"],
                     "labels": [{"name": n} for n in body.get("labels", [])], "state": "open",
                     "user": {"login": "github-actions[bot]"}, "author_association": "NONE"}
            Fake.issues.append(issue)
            return self._json(201, issue)
        if path.startswith("/repos/o/r/issues/") and path.endswith("/comments"):
            Fake.issue_comments.append((int(path.split("/")[5]), body["body"]))
            return self._json(201, {"id": len(Fake.issue_comments)})
        if path.startswith("/repos/o/r/commits/"):
            Fake.commit_comments.append((path.split("/")[5], body["body"]))
            return self._json(201, {"id": len(Fake.commit_comments)})
        Fake.reviews.append(body)
        self._json(202, {"review_id": f"r{len(Fake.reviews)}", "status": "queued"})

    def do_PATCH(self):
        body = self._body()
        path = urlparse(self.path).path
        number = int(path.rsplit("/", 1)[1])
        if "/issues/comments/" in path:  # comment ids are positions in the list, from 1
            Fake.issue_comments[number - 1] = (Fake.issue_comments[number - 1][0], body["body"])
            return self._json(200, {})
        if path.startswith("/repos/o/r/comments/"):
            Fake.commit_comments[number - 1] = (Fake.commit_comments[number - 1][0], body["body"])
            return self._json(200, {})
        for i in Fake.issues:
            if i["number"] == number:
                i.update(body)
        self._json(200, {})

    @staticmethod
    def _listed(pairs, owner):
        return [{"id": n + 1, "body": b, "user": {"login": "github-actions[bot]"}, "author_association": "NONE"}
                for n, (o, b) in enumerate(pairs) if str(o) == owner]

    def do_GET(self):
        url = urlparse(self.path)
        parts = url.path.split("/")
        if url.path.startswith("/repos/o/r/issues/") and url.path.endswith("/comments"):
            return self._json(200, Fake._listed(Fake.issue_comments, parts[5]) if "page=1" in url.query else [])
        if url.path.startswith("/repos/o/r/commits/") and url.path.endswith("/comments"):
            return self._json(200, Fake._listed(Fake.commit_comments, parts[5]) if "page=1" in url.query else [])
        if url.path.startswith("/repos/o/r/commits/") and url.path.endswith("/pulls"):
            return self._json(200, Fake.pulls)
        if url.path == "/repos/o/r/issues":
            open_issues = [i for i in Fake.issues if i["state"] == "open"]
            if "labels=" in url.query:
                label = url.query.split("labels=")[1].split("&")[0]
                open_issues = [i for i in open_issues if any(l["name"] == label for l in i["labels"])]
            return self._json(200, open_issues)
        text = Fake.reviews[-1]["text"]
        findings = []
        for line in text.splitlines():
            if line.strip():
                wrong = "1995" in line
                findings.append({"statement": line, "verdict": "False" if wrong else "True", "confidence": "high",
                                 "triage": "fix" if wrong else "ok", "rationale": "It was 1991." if wrong else "",
                                 "positions": [{"start": text.index(line)}]})
        self._json(200, {"review_id": "r", "status": "completed", "credits": {"charged": len(findings)},
                         "findings": findings})


def run(cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def server(monkeypatch):
    Fake.reviews, Fake.issues, Fake.issue_comments, Fake.commit_comments, Fake.pulls = [], [], [], [], []
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setattr(lc, "API", url)
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)
    for k in list(os.environ):
        if k.startswith(("INPUT_", "GITHUB_")) or k == "LENZ_API_KEY":
            monkeypatch.delenv(k)
    yield url
    srv.shutdown()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    run(["git", "init", "-q", "-b", "main"], r)
    run(["git", "config", "user.email", "t@t"], r)
    run(["git", "config", "user.name", "t"], r)
    commit(r, {"a.md": DOC})
    return r


def commit(repo, files):
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    run(["git", "add", "."], repo)
    run(["git", "commit", "-qm", "change"], repo)
    return run(["git", "rev-parse", "HEAD"], repo).strip()


def push(monkeypatch, tmp_path, repo, url, before, after, **inputs):
    """Run the action on a push event from `before` to `after`; returns the summary path."""
    summary = tmp_path / "summary.md"
    summary.write_text("")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"ref": inputs.pop("ref", "refs/heads/main"), "before": before, "after": after,
                                 "created": inputs.pop("created", False), "deleted": inputs.pop("deleted", False)}))
    monkeypatch.chdir(repo)
    env = {"INPUT_LENZ_API_KEY": "lenz_test", "INPUT_GITHUB_TOKEN": "ghs_test", "GITHUB_EVENT_NAME": "push",
           "GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "o/r", "GITHUB_API_URL": url,
           "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(tmp_path / "out")}
    env.update({f"INPUT_{k.upper()}": str(v) for k, v in inputs.items()})
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return summary


# ------------------------------------------------------------------ push mode


def test_push_checks_every_commit_in_it_and_opens_one_issue(server, repo, tmp_path, monkeypatch):
    before = run(["git", "rev-parse", "HEAD"], repo).strip()
    commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    after = commit(repo, {"b.md": "# B\n\nThe Moon orbits the Earth about every 27 days.\n"})
    push(monkeypatch, tmp_path, repo, server, before, after, fail_on="fix")
    assert lc.main() == 1
    sent = " ".join(r["text"] for r in Fake.reviews)
    assert "1995" in sent and "Moon" in sent  # both commits of the push
    assert "Eiffel" not in sent  # unchanged paragraph
    assert len(Fake.issues) == 1
    issue = Fake.issues[0]
    assert issue["title"] == "Lenz fact check: findings on main"
    assert issue["labels"] == [{"name": "lenz-docs-check"}]
    assert lc.push_marker("refs/heads/main") in issue["body"] and "lenz-cache v1" in issue["body"]
    assert len(Fake.issue_comments) == 1
    number, report = Fake.issue_comments[0]
    assert number == 1 and "**1 to fix**" in report and "`a.md:5`" in report
    assert f"compare/{before}...{after}" in report


def test_later_pushes_reuse_the_issue_and_stay_quiet_when_clean(server, repo, tmp_path, monkeypatch):
    base = run(["git", "rev-parse", "HEAD"], repo).strip()
    first = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    push(monkeypatch, tmp_path, repo, server, base, first)
    assert lc.main() == 0  # report only by default
    second = commit(repo, {"b.md": "# B\n\nThe Moon orbits the Earth about every 27 days.\n"})
    push(monkeypatch, tmp_path, repo, server, first, second)
    lc.main()
    assert len(Fake.issue_comments) == 1  # nothing to fix or review: no new comment
    third = commit(repo, {"c.md": "# C\n\nJava, the programming language, was first released in 1995 too.\n"})
    push(monkeypatch, tmp_path, repo, server, second, third)
    lc.main()
    assert len(Fake.issues) == 1 and len(Fake.issue_comments) == 2  # same issue, one more comment


def test_rerun_of_a_push_is_free(server, repo, tmp_path, monkeypatch):
    before = run(["git", "rev-parse", "HEAD"], repo).strip()
    after = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    push(monkeypatch, tmp_path, repo, server, before, after)
    lc.main()
    calls = len(Fake.reviews)
    summary = push(monkeypatch, tmp_path, repo, server, before, after)
    lc.main()
    assert len(Fake.reviews) == calls  # verdicts came from the issue body
    assert "Checks used: 0" in summary.read_text()


def test_closed_issue_means_a_new_one(server, repo, tmp_path, monkeypatch):
    base = run(["git", "rev-parse", "HEAD"], repo).strip()
    first = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    push(monkeypatch, tmp_path, repo, server, base, first)
    lc.main()
    Fake.issues[0]["state"] = "closed"
    second = commit(repo, {"c.md": "# C\n\nJava, the programming language, was first released in 1995 too.\n"})
    push(monkeypatch, tmp_path, repo, server, first, second)
    lc.main()
    assert len(Fake.issues) == 2 and Fake.issue_comments[-1][0] == 2


def test_an_outsiders_issue_with_the_marker_is_ignored(server, repo, tmp_path, monkeypatch):
    Fake.issues.append({"number": 1, "title": "x", "state": "open", "labels": [{"name": "lenz-docs-check"}],
                        "body": lc.push_marker("refs/heads/main"), "user": {"login": "mallory"},
                        "author_association": "NONE"})
    before = run(["git", "rev-parse", "HEAD"], repo).strip()
    after = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    push(monkeypatch, tmp_path, repo, server, before, after)
    lc.main()
    assert len(Fake.issues) == 2 and Fake.issue_comments[0][0] == 2


def test_new_branch_is_compared_with_its_parent(server, repo, tmp_path, monkeypatch):
    commit(repo, {"b.md": "# B\n\nThe Moon orbits the Earth about every 27 days.\n"})
    after = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    push(monkeypatch, tmp_path, repo, server, lc.ZERO_SHA, after, created=True, ref="refs/heads/docs")
    lc.main()
    sent = " ".join(r["text"] for r in Fake.reviews)
    assert "1995" in sent and "Moon" not in sent
    assert Fake.issues[0]["title"] == "Lenz fact check: findings on docs"


def test_deleted_branches_and_tags_are_skipped(server, repo, tmp_path, monkeypatch):
    head = run(["git", "rev-parse", "HEAD"], repo).strip()
    push(monkeypatch, tmp_path, repo, server, head, lc.ZERO_SHA, deleted=True)
    assert lc.main() == 0
    push(monkeypatch, tmp_path, repo, server, lc.ZERO_SHA, head, ref="refs/tags/v1")
    assert lc.main() == 0
    assert Fake.reviews == [] and Fake.issues == []


def test_push_report_commit_comments_on_the_commit(server, repo, tmp_path, monkeypatch):
    before = run(["git", "rev-parse", "HEAD"], repo).strip()
    after = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    push(monkeypatch, tmp_path, repo, server, before, after, push_report="commit")
    lc.main()
    assert Fake.issues == [] and len(Fake.commit_comments) == 1
    assert Fake.commit_comments[0][0] == after and "**1 to fix**" in Fake.commit_comments[0][1]


def test_push_report_none_writes_only_the_summary(server, repo, tmp_path, monkeypatch):
    before = run(["git", "rev-parse", "HEAD"], repo).strip()
    after = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    summary = push(monkeypatch, tmp_path, repo, server, before, after, push_report="none")
    lc.main()
    assert Fake.issues == [] and Fake.commit_comments == []
    assert "**1 to fix**" in summary.read_text()


def test_push_that_merges_a_pr_is_skipped(server, repo, tmp_path, monkeypatch):
    before = run(["git", "rev-parse", "HEAD"], repo).strip()
    after = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    Fake.pulls = [{"number": 7, "merged_at": "2026-12-19T00:00:00Z", "base": {"ref": "main"}}]
    push(monkeypatch, tmp_path, repo, server, before, after)
    assert lc.main() == 0 and Fake.reviews == []
    push(monkeypatch, tmp_path, repo, server, before, after, skip_pr_merges="false")
    lc.main()
    assert len(Fake.reviews) == 1
    Fake.pulls = [{"number": 8, "merged_at": None, "base": {"ref": "main"}}]  # an open PR from the same commit
    push(monkeypatch, tmp_path, repo, server, before, after, cache="false")
    lc.main()
    assert len(Fake.reviews) == 2


def test_fit_cache_drops_the_oldest_entries():
    entries = {f"k{i}": [{"t": "ok", "s": "x" * 200 + str(i)}] for i in range(400)}
    tag = lc.fit_cache(entries, "s", 3000)
    kept = lc.decode_cache(tag, "s")
    assert 0 < len(kept) < 400 and "k0" in kept and "k399" not in kept


# ------------------------------------------------------------------ command line


def cli(monkeypatch, repo, *args):
    monkeypatch.chdir(repo)
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test")
    return lc.entry(list(args))


def test_cli_checks_whole_files_and_gates(server, repo, monkeypatch, capsys):
    (repo / "a.md").write_text(DOC + "\nPython, the programming language, was first released in 1995.\n")
    assert cli(monkeypatch, repo, "a.md", "--fail-on", "fix") == 1
    out = capsys.readouterr()
    assert "Eiffel" in Fake.reviews[0]["text"]  # the whole file
    assert "a.md:5: FIX: False (high): Python, the programming language, was first released in 1995." in out.out
    assert "why: It was 1991." in out.out
    assert "Lenz: 1 to fix, 0 to review" in out.out
    assert "sending" in out.err and "sending" not in out.out  # progress on stderr
    assert "error: Lenz found 1 to fix" in out.err


def test_cli_diff_sends_only_changed_paragraphs_and_caches(server, repo, monkeypatch, capsys):
    (repo / "a.md").write_text(DOC + "\nPython, the programming language, was first released in 1995.\n")
    (repo / "new.md").write_text("# New\n\nThe Moon orbits the Earth about every 27 days.\n")  # untracked
    assert cli(monkeypatch, repo, "--diff", "main", "a.md", "new.md") == 0
    sent = " ".join(r["text"] for r in Fake.reviews)
    assert "1995" in sent and "Moon" in sent and "Eiffel" not in sent
    capsys.readouterr()
    assert cli(monkeypatch, repo, "--diff", "main", "a.md", "new.md") == 0
    assert len(Fake.reviews) == 2  # second run: everything from the cache
    assert "Checks used: 0 (3 findings reused from the cache)." in capsys.readouterr().out
    assert (repo / ".git" / "lenz-docs-check-cache").exists()


def test_cli_diff_without_files_finds_changed_markdown(server, repo, monkeypatch):
    commit(repo, {"b.md": "# B\n\nThe Moon orbits the Earth about every 27 days.\n", "notes.txt": "x"})
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test")
    assert lc.entry(["--diff", "HEAD~1", "--no-cache"]) == 0
    assert len(Fake.reviews) == 1 and "Moon" in Fake.reviews[0]["text"]
    assert not (repo / ".git" / "lenz-docs-check-cache").exists()


def test_cli_staged_ignores_unstaged_edits(server, repo, monkeypatch):
    (repo / "a.md").write_text(DOC + "\nThe Moon orbits the Earth about every 27 days.\n")
    run(["git", "add", "a.md"], repo)
    (repo / "a.md").write_text(DOC + "\nThe Moon orbits the Earth about every 27 days.\n\nPython, the programming language, was first released in 1995.\n")
    assert cli(monkeypatch, repo, "--staged", "--fail-on", "fix", "a.md") == 0
    assert "Moon" in Fake.reviews[0]["text"] and "1995" not in Fake.reviews[0]["text"]


def test_cli_json(server, repo, monkeypatch, capsys):
    (repo / "a.md").write_text(DOC + "\nPython, the programming language, was first released in 1995.\n")
    cli(monkeypatch, repo, "--diff", "HEAD", "--json", "a.md")
    data = json.loads(capsys.readouterr().out)
    assert data["fix"] == 1 and data["checks"] == 1
    assert data["findings"][0]["line"] == 5 and data["findings"][0]["verdict"] == "False"


def test_cli_usage_errors(server, repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    assert lc.entry(["a.md"]) == 2  # no LENZ_API_KEY
    assert "LENZ_API_KEY" in capsys.readouterr().err
    assert cli(monkeypatch, repo) == 2  # nothing to check
    assert cli(monkeypatch, repo, "--diff", "nope", "a.md") == 2
    assert Fake.reviews == []


def test_entry_runs_the_action_inside_github_actions(monkeypatch):
    called = []
    monkeypatch.setattr(lc, "main", lambda: called.append("action") or 0)
    monkeypatch.setattr(lc, "cli", lambda argv: called.append("cli") or 0)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    lc.entry([])
    lc.entry(["a.md"])
    monkeypatch.delenv("GITHUB_ACTIONS")
    lc.entry([])
    assert called == ["action", "cli", "cli"]


def test_pre_commit_hook_definition():
    yaml = pytest.importorskip("yaml")
    hooks = yaml.safe_load((ROOT / ".pre-commit-hooks.yaml").read_text())
    hook = hooks[0]
    assert hook["id"] == "lenz-docs-check" and hook["language"] == "script" and hook["require_serial"] is True
    assert hook["entry"].split()[0] == "lenz_check.py"
    assert os.access(ROOT / "lenz_check.py", os.X_OK)


# ------------------------------------------------------------------ exclude, skip-lines, manual runs

TABLE = """# Specs

| Item | Value |
|---|---|
| Eiffel Tower height | about 330 metres tall |
| Measured | our bench result 41.7 s |
"""


def test_exclude_keeps_matching_files_out(server, repo, tmp_path, monkeypatch):
    before = run(["git", "rev-parse", "HEAD"], repo).strip()
    after = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n",
                          "drafts/b.md": "# B\n\nThe Moon orbits the Earth about every 27 days.\n"})
    push(monkeypatch, tmp_path, repo, server, before, after, exclude="drafts/**")
    lc.main()
    sent = " ".join(r["text"] for r in Fake.reviews)
    assert "1995" in sent and "Moon" not in sent


def test_skip_lines_keeps_the_table_whole_and_ignores_changes_to_skipped_rows(server, repo, tmp_path, monkeypatch):
    before = commit(repo, {"t.md": TABLE})
    after = commit(repo, {"t.md": TABLE.replace("41.7", "39.2")})  # only the skipped row changed
    push(monkeypatch, tmp_path, repo, server, before, after, skip_lines=r"^\| *Measured ")
    lc.main()
    assert Fake.reviews == []  # nothing to check
    third = commit(repo, {"t.md": TABLE.replace("41.7", "39.2").replace("330", "324")})
    push(monkeypatch, tmp_path, repo, server, after, third, skip_lines=r"^\| *Measured ")
    lc.main()
    text = Fake.reviews[0]["text"]
    assert "| Item | Value |" in text and "324" in text  # the rest of the table goes as one piece
    assert "Measured" not in text


def test_a_table_left_with_only_its_header_is_not_sent():
    lines = TABLE.splitlines()
    hidden = {i for i, l in enumerate(lines) if l.startswith("| Eiffel") or l.startswith("| Measured")}
    assert lc.visible_blocks(lines, lc.paragraphs(lines), hidden) == [[0]]  # only the heading


def test_skip_lines_also_drops_citations_on_those_lines(server, repo, monkeypatch):
    doc = ("# S\n\nThe Moon orbits the Earth about every 27 days.[^m]\n\n"
           "[^m]: https://en.wikipedia.org/wiki/Moon\n")
    (repo / "s.md").write_text(doc)
    cli(monkeypatch, repo, "s.md", "--skip-lines", "Moon orbits", "--no-cache")
    assert Fake.reviews == []  # no prose left, and the citation's sentence is skipped too


def test_manual_run_checks_every_matching_file_in_full(server, repo, tmp_path, monkeypatch):
    commit(repo, {"b.md": "# B\n\nThe Moon orbits the Earth about every 27 days.\n", "x/skip.md": "# X\n\nSkipped file text here.\n"})
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {}}))
    monkeypatch.chdir(repo)
    for k, v in {"INPUT_LENZ_API_KEY": "lenz_test", "INPUT_GITHUB_TOKEN": "ghs_test", "INPUT_EXCLUDE": "x/**",
                 "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_EVENT_PATH": str(event),
                 "GITHUB_REPOSITORY": "o/r", "GITHUB_API_URL": server,
                 "GITHUB_STEP_SUMMARY": str(tmp_path / "s.md")}.items():
        monkeypatch.setenv(k, v)
    assert lc.main() == 0
    sent = " ".join(r["text"] for r in Fake.reviews)
    assert "Eiffel" in sent and "Moon" in sent and "Skipped" not in sent
    assert Fake.issues == [] and Fake.commit_comments == []  # summary only
    assert "the whole text" in (tmp_path / "s.md").read_text()


def test_an_impossible_diff_is_one_clear_error(server, repo, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    for k, v in {"INPUT_LENZ_API_KEY": "lenz_test", "INPUT_BASE": "f" * 40, "INPUT_HEAD": "HEAD"}.items():
        monkeypatch.setenv(k, v)
    assert lc.main() == 1
    assert "fetch-depth: 0" in capsys.readouterr().out


def test_bad_skip_lines_regex_is_reported(server, repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    monkeypatch.setenv("INPUT_LENZ_API_KEY", "lenz_test")
    monkeypatch.setenv("INPUT_SKIP_LINES", "(")
    assert lc.main() == 1 and "skip-lines" in capsys.readouterr().out


def test_rerun_of_a_push_updates_its_comment_instead_of_adding_one(server, repo, tmp_path, monkeypatch):
    # Seen live on 2026-12-23: "Re-run all jobs" added a second, near-identical comment.
    before = run(["git", "rev-parse", "HEAD"], repo).strip()
    after = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    push(monkeypatch, tmp_path, repo, server, before, after)
    lc.main()
    assert len(Fake.issue_comments) == 1 and "Checks used: 1" in Fake.issue_comments[0][1]
    push(monkeypatch, tmp_path, repo, server, before, after)
    lc.main()
    assert len(Fake.issue_comments) == 1  # the same push: its comment is updated
    report = Fake.issue_comments[0][1]
    assert "Checks used: 0" in report and lc.push_sha_marker(after) in report
    assert "reused from earlier pushes to this branch" in report and "on this PR" not in report
    later = commit(repo, {"c.md": "# C\n\nJava, the programming language, was first released in 1995 too.\n"})
    push(monkeypatch, tmp_path, repo, server, after, later)
    lc.main()
    assert len(Fake.issue_comments) == 2  # a new push still gets its own comment


def test_rerun_in_commit_mode_updates_the_commit_comment(server, repo, tmp_path, monkeypatch):
    before = run(["git", "rev-parse", "HEAD"], repo).strip()
    after = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    for _ in range(2):
        push(monkeypatch, tmp_path, repo, server, before, after, push_report="commit")
        lc.main()
    assert len(Fake.commit_comments) == 1 and Fake.commit_comments[0][0] == after


def test_new_branch_shows_the_range_from_its_parent(server, repo, tmp_path, monkeypatch):
    # Seen live on 2026-12-23: a new branch's report read "792abe5..792abe5".
    parent = commit(repo, {"b.md": "# B\n\nThe Moon orbits the Earth about every 27 days.\n"})
    after = commit(repo, {"a.md": DOC + "\nPython, the programming language, was first released in 1995.\n"})
    push(monkeypatch, tmp_path, repo, server, lc.ZERO_SHA, after, created=True, ref="refs/heads/docs")
    lc.main()
    report = Fake.issue_comments[0][1]
    assert f"[{parent[:7]}..{after[:7]}](https://github.com/o/r/compare/{parent}...{after})" in report


def test_a_non_ascii_file_name_is_checked(server, repo, monkeypatch):
    # git quotes such names ("docs/\320\272…") unless core.quotePath is off
    commit(repo, {"docs/кула.md": "# Кула\n\nThe Moon orbits the Earth about every 27 days.\n"})
    monkeypatch.chdir(repo)
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test")
    assert lc.entry(["--diff", "HEAD~1", "--no-cache"]) == 0
    assert len(Fake.reviews) == 1 and "Moon" in Fake.reviews[0]["text"]
    run(["git", "add", "."], repo)
    (repo / "docs" / "кула.md").write_text("# Кула\n\nThe Moon orbits the Earth about every 27 days.\n\n"
                                           "Python, the programming language, was first released in 1995.\n")
    run(["git", "add", "."], repo)
    assert cli(monkeypatch, repo, "--staged") == 0
    assert "1995" in Fake.reviews[-1]["text"] and "Moon" not in Fake.reviews[-1]["text"]


def test_a_moved_and_edited_file_is_checked_for_its_edits_only(server, repo, monkeypatch):
    long = "".join(f"Paragraph {n} says nothing much, on purpose, to keep the file similar.\n\n" for n in range(12))
    commit(repo, {"old.md": "# Old\n\n" + long})
    run(["git", "mv", "old.md", "new.md"], repo)
    (repo / "new.md").write_text("# Old\n\n" + long + "The Moon orbits the Earth about every 27 days.\n")
    run(["git", "add", "."], repo)
    run(["git", "commit", "-qm", "move"], repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test")
    assert lc.entry(["--diff", "HEAD~1", "--no-cache"]) == 0
    assert len(Fake.reviews) == 1
    assert "Moon" in Fake.reviews[0]["text"] and "Paragraph 3" not in Fake.reviews[0]["text"]

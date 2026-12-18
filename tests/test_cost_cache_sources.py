"""Credit cap, retries, the verdict cache and supplied sources (1.2.0)."""
import json
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import lenz_check as lc  # noqa: E402

DOC_A = """# Facts

The Eiffel Tower was completed in 1889.

Python was first released in 1995.
"""


class Fake(BaseHTTPRequestHandler):
    """A fake Lenz API and a fake GitHub issue-comments API in one server.

    A review answers one finding per line of the text it was sent: False when
    the line mentions 1995, else True, and charges one credit per finding.
    """

    reviews: list = []  # (body, headers) of every POST /review
    polls: list = []  # headers of every GET /reviews/{id}
    fail_with: list = []  # status codes to answer POST /review with, in order, before succeeding
    comments: list = []

    def log_message(self, *a):
        pass

    def _json(self, code, obj, headers=None):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None

    def do_POST(self):
        body = self._body()
        if self.path.startswith("/repos/"):
            c = {"id": len(Fake.comments) + 1, "body": body["body"],
                 "user": {"login": "github-actions[bot]"}, "author_association": "NONE"}
            Fake.comments.append(c)
            return self._json(201, c)
        Fake.reviews.append((body, dict(self.headers)))
        if Fake.fail_with:
            code = Fake.fail_with.pop(0)
            if code == 429:
                return self._json(429, {"detail": "A review is already running.", "code": "review_in_flight",
                                        "retry_after": 0}, {"Retry-After": "0"})
            if code == 402:
                return self._json(402, {"detail": "Out of credits.", "code": "no_credits", "credits_remaining": 0,
                                        "cost": 5, "upgrade_url": "https://lenz.io/pricing?wall=w1"})
            return self._json(code, {"detail": "boom", "code": "x"})
        self._json(202, {"review_id": f"r{len(Fake.reviews)}", "status": "queued"})

    def do_PATCH(self):
        body = self._body()
        cid = int(self.path.rsplit("/", 1)[1])
        for c in Fake.comments:
            if c["id"] == cid:
                c["body"] = body["body"]
        self._json(200, {})

    def do_GET(self):
        if self.path.startswith("/repos/"):
            return self._json(200, Fake.comments)
        Fake.polls.append(dict(self.headers))
        text = Fake.reviews[-1][0]["text"]
        findings = []
        for line in text.splitlines():
            if not line.strip():
                continue
            if "FAILS" in line:  # Lenz could not finish this check and refunds it
                findings.append({"statement": line, "status": "failed", "verdict": None, "confidence": None,
                                 "failure": {"code": "upstream_unavailable", "detail": "Out of time."},
                                 "positions": [{"start": text.index(line)}]})
                continue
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
    Fake.reviews, Fake.polls, Fake.fail_with, Fake.comments = [], [], [], []
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setattr(lc, "API", url)
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)
    yield url
    srv.shutdown()


def make_repo(tmp_path, base_files, head_files):
    repo = tmp_path / "repo"
    repo.mkdir()
    run(["git", "init", "-q", "-b", "main"], repo)
    run(["git", "config", "user.email", "t@t"], repo)
    run(["git", "config", "user.name", "t"], repo)
    for name, text in base_files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    run(["git", "add", "."], repo)
    run(["git", "commit", "-qm", "base"], repo)
    base = run(["git", "rev-parse", "HEAD"], repo).strip()
    commit(repo, head_files)
    return repo, base


def commit(repo, files):
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    run(["git", "add", "."], repo)
    run(["git", "commit", "-qm", "change"], repo)


def start(monkeypatch, tmp_path, repo, base, url=None, **inputs):
    """Point the action at `repo`, as a PR from `base` to HEAD; returns the summary path."""
    summary = tmp_path / "summary.md"
    summary.write_text("")
    monkeypatch.chdir(repo)
    env = {"INPUT_LENZ_API_KEY": "lenz_test", "INPUT_BASE": base, "INPUT_HEAD": "HEAD",
           "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(tmp_path / "out")}
    env.update({f"INPUT_{k.upper()}": str(v) for k, v in inputs.items()})
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    if url:  # a PR, so the action reads and writes its comment
        event = tmp_path / "event.json"
        event.write_text(json.dumps({"pull_request": {"number": 1, "base": {"sha": base}, "head": {"sha": "HEAD"}}}))
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
        monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
        monkeypatch.setenv("GITHUB_API_URL", url)
        monkeypatch.setenv("INPUT_GITHUB_TOKEN", "ghs_test")
    else:
        monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    return summary


# ------------------------------------------------------------------ retries and errors


def test_rate_limit_is_retried_with_the_same_idempotency_key(server):
    Fake.fail_with = [429, 503]
    res = lc.review("Python was first released in 1995.", "lenz_test", 5, 60)
    assert res["status"] == "completed"
    keys = {h["Idempotency-Key"] for _, h in Fake.reviews}
    assert len(Fake.reviews) == 3 and len(keys) == 1  # one review, three attempts, one key


def test_retries_give_up_with_a_lenz_error(server, monkeypatch):
    monkeypatch.setenv("LENZ_RETRIES", "2")
    Fake.fail_with = [429, 429, 429]
    with pytest.raises(lc.LenzError) as e:
        lc.review("Python was first released in 1995.", "lenz_test", 5, 60)
    assert e.value.status == 429 and not e.value.fatal
    assert len(Fake.reviews) == 3


def test_out_of_credits_is_not_retried_and_is_reported(server, tmp_path, monkeypatch):
    repo, base = make_repo(tmp_path, {"a.md": "# A\n", "b.md": "# B\n"},
                           {"a.md": DOC_A, "b.md": DOC_A.replace("Facts", "More facts")})
    summary = start(monkeypatch, tmp_path, repo, base, fail_on="fix")
    Fake.fail_with = [402]
    code = lc.main()
    out = summary.read_text()
    assert len(Fake.reviews) == 1  # no retry, and the second file is not tried
    assert "> [!WARNING]" in out and "out of credits" in out
    assert "[Add credits](https://lenz.io/pricing?wall=w1)" in out
    assert "Not checked because the Lenz account is out of credits: `b.md`" in out
    assert code == 1  # fail-on is set and the run could not check everything


def test_out_of_credits_in_report_only_mode_does_not_fail_the_job(server, tmp_path, monkeypatch):
    repo, base = make_repo(tmp_path, {"a.md": "# A\n"}, {"a.md": DOC_A})
    start(monkeypatch, tmp_path, repo, base)
    Fake.fail_with = [402]
    assert lc.main() == 0


def test_max_credits_caps_the_review_and_stops_the_run(server, tmp_path, monkeypatch):
    repo, base = make_repo(tmp_path, {"a.md": "# A\n", "b.md": "# B\n"},
                           {"a.md": DOC_A, "b.md": DOC_A.replace("Facts", "More facts")})
    summary = start(monkeypatch, tmp_path, repo, base, max_credits=3, max_checks=15)
    lc.main()
    assert Fake.reviews[0][0]["max_checks"] == 3  # capped at what is left of the budget
    assert len(Fake.reviews) == 1  # the review charged 3, so b.md is not sent
    assert "Not checked because max-credits (3) reached: `b.md`" in summary.read_text()


# ------------------------------------------------------------------ cache


def test_cache_round_trip_and_signature():
    entries = {"abc": [{"t": "fix", "v": "False", "s": "x", "d": 0}]}
    tag = lc.encode_cache(entries, "lenz_secret")
    assert lc.decode_cache("text\n" + tag, "lenz_secret") == entries
    assert lc.decode_cache(tag, "another_key") == {}  # forged with another key
    tampered = re.sub(r"data=(.)", lambda m: "data=" + ("B" if m.group(1) != "B" else "C"), tag)
    assert lc.decode_cache(tampered, "lenz_secret") == {}


def test_unchanged_paragraphs_are_not_checked_again(server, tmp_path, monkeypatch):
    repo, base = make_repo(tmp_path, {"a.md": "# A\n"}, {"a.md": DOC_A})
    summary = start(monkeypatch, tmp_path, repo, base, url=server)

    lc.main()  # first push: everything is new
    assert len(Fake.reviews) == 1
    assert len(Fake.comments) == 1 and "<!-- lenz-cache v1 sig=" in Fake.comments[0]["body"]

    lc.main()  # a re-run with nothing changed: no Lenz call, same verdicts
    assert len(Fake.reviews) == 1
    out = summary.read_text().split(lc.MARKER)[-1]
    assert "**1 to fix**" in out and "Checks used: 0 (3 findings reused" in out
    assert "`a.md:5`" in out  # the cached finding still points at its line
    assert len(Fake.comments) == 1  # updated, not a new comment

    # a new push edits one paragraph and moves the other down two lines
    commit(repo, {"a.md": DOC_A.replace("# Facts\n", "# Facts\n\nIntro.\n").replace("1889", "1887")})
    lc.main()
    assert len(Fake.reviews) == 2
    sent = Fake.reviews[-1][0]["text"]
    assert "1887" in sent and "1995" not in sent  # only the edited paragraph is sent
    out = summary.read_text().split(lc.MARKER)[-1]
    assert "`a.md:7`" in out  # the reused finding follows its paragraph


def test_cache_off_checks_everything(server, tmp_path, monkeypatch):
    repo, base = make_repo(tmp_path, {"a.md": "# A\n"}, {"a.md": DOC_A})
    start(monkeypatch, tmp_path, repo, base, url=server, cache="false")
    lc.main()
    lc.main()
    assert len(Fake.reviews) == 2
    assert "lenz-cache" not in Fake.comments[0]["body"]


def test_comments_by_people_without_write_access_are_ignored(server, monkeypatch):
    forged = lc.MARKER + "\n" + lc.encode_cache({"x": []}, "lenz_test")
    Fake.comments = [{"id": 1, "body": forged, "user": {"login": "drive-by"}, "author_association": "CONTRIBUTOR"}]
    monkeypatch.setenv("GITHUB_API_URL", server)
    assert lc.find_comment("t", "o/r", 1) is None
    Fake.comments.append({"id": 2, "body": lc.MARKER, "user": {"login": "github-actions[bot]"},
                          "author_association": "NONE"})
    assert lc.find_comment("t", "o/r", 1)["id"] == 2


# ------------------------------------------------------------------ supplied sources


def test_supplied_sources_are_read_from_the_pr_base(server, tmp_path, monkeypatch):
    repo, base = make_repo(
        tmp_path,
        {"a.md": "# A\n", "refs/spec.txt": "The widget supports 50 users.\n"},
        {"a.md": DOC_A, "refs/spec.txt": "The widget supports 5000 users.\n", "refs/new.txt": "Planted by the PR.\n"},
    )
    start(monkeypatch, tmp_path, repo, base, supplied_sources="refs/*.txt")
    lc.main()
    sent = Fake.reviews[-1][0]["supplied_sources"]
    assert sent == [{"text": "The widget supports 50 users.\n", "title": "refs/spec.txt"}]
    assert {k.lower(): v for k, v in Fake.reviews[-1][1].items()}.get("x-lenz-api-version") == lc.API_VERSION


def test_no_supplied_sources_by_default(server, tmp_path, monkeypatch):
    repo, base = make_repo(tmp_path, {"a.md": "# A\n"}, {"a.md": DOC_A})
    start(monkeypatch, tmp_path, repo, base)
    lc.main()
    assert "supplied_sources" not in Fake.reviews[-1][0]


def test_every_request_sends_the_api_version(server, tmp_path, monkeypatch):
    repo, base = make_repo(tmp_path, {"a.md": "# A\n"}, {"a.md": DOC_A})
    start(monkeypatch, tmp_path, repo, base)
    lc.main()
    for headers in [h for _, h in Fake.reviews] + Fake.polls:
        assert {k.lower(): v for k, v in headers.items()}.get("x-lenz-api-version") == "2026-10-11"


def test_a_failed_check_is_reported_not_cached_and_does_not_fail_the_job(server, tmp_path, monkeypatch):
    doc = DOC_A.replace("Python was first released in 1995.", "This sentence FAILS to finish in the time Lenz has.")
    repo, base = make_repo(tmp_path, {"a.md": "# A\n"}, {"a.md": doc})
    summary = start(monkeypatch, tmp_path, repo, base, url=server, fail_on="fix")
    assert lc.main() == 0
    out = summary.read_text().split(lc.MARKER)[-1]
    assert "Check failed" in out and "refunded its credit" in out and "Out of time." in out
    lc.main()  # the paragraph with the failed check is sent again; the other one is reused
    sent = Fake.reviews[-1][0]["text"]
    assert len(Fake.reviews) == 2 and "FAILS" in sent and "1889" not in sent


def test_supplied_sources_respect_lenz_limits(tmp_path, monkeypatch):
    repo, base = make_repo(tmp_path, {f"s/{i}.txt": f"source {i}\n" for i in range(55)}, {"x.md": "x\n"})
    monkeypatch.chdir(repo)
    sources, notes = lc.load_supplied_sources(["s/*.txt"], base)
    assert len(sources) == 50 and "first 50" in notes[0]

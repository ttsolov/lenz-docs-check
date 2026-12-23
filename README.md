# Lenz docs fact check

[![test](https://github.com/ttsolov/lenz-docs-check/actions/workflows/test.yml/badge.svg)](https://github.com/ttsolov/lenz-docs-check/actions/workflows/test.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**A second pair of eyes on the facts in your docs.** This GitHub Action sends the Markdown paragraphs a pull request changes to the [Lenz](https://lenz.io) fact-checking API and reports what it finds as one PR comment plus inline notes on the lines. It also runs on [pushes and manual runs](#pushes-and-manual-runs) (findings go to an issue), [in your terminal](#from-your-terminal) and [before you commit](#before-you-commit).

> **Unofficial.** A community project, not made, endorsed or supported by Lenz. You need your own Lenz API key, and Lenz bills your account for the checks.

![A PR comment from this action: one claim marked False with high confidence, with the reason, a suggested rewrite and three statements checked as true](.github/assets/pr-comment.png)

<sub>Real output from this repository's own test run on [PR #1](https://github.com/ttsolov/lenz-docs-check/pull/1): Lenz caught the planted false claim about the Great Wall and passed the three true ones. 4 checks used.</sub>

## Why

Code has tests and linters. The facts in docs, READMEs, runbooks and AI-drafted pages usually have nothing: a wrong model year, a price, a spec or a "supported since" claim slips through review because reviewers read for style, not for truth. This action checks those statements on every PR, at the point where a fix costs one edit.

## Quick start

1. Get an API key at [lenz.io/api-credentials](https://lenz.io/api-credentials) and save it as a repository secret named `LENZ_API_KEY`.
2. Add `.github/workflows/lenz.yml`:

```yaml
name: Fact check docs
on:
  pull_request:
    paths: ["**/*.md"]
permissions:
  contents: read
  pull-requests: write
jobs:
  lenz:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0 # the action diffs the PR against its base
      - uses: ttsolov/lenz-docs-check@v1
        with:
          lenz-api-key: ${{ secrets.LENZ_API_KEY }}
          files: "docs/**/*.md,README.md"
```

3. Open a PR that changes a Markdown file.

## Pushes and manual runs

Teams that commit docs straight to `main` (a wiki-style docs repo, a solo project) get no PR to comment on. Add `push` to the triggers and the action checks the paragraphs each push changed, across all its commits:

```yaml
on:
  pull_request:
    paths: ["**/*.md"]
  push:
    branches: [main]
    paths: ["**/*.md"]
  workflow_dispatch: # a manual run checks every matching file in full
permissions:
  contents: read
  pull-requests: write
  issues: write # for pushes
```

Findings go to **one open issue per branch** ("Lenz fact check: findings on main"): each push with something to fix or review adds a comment with the report, and pushes with nothing to report stay quiet. Close the issue when the findings are dealt with; the next finding opens a new one. `push-report: commit` comments on the pushed commit instead (needs `contents: write`), and `push-report: none` keeps the report to the job summary and line notes. `fail-on` works as on PRs and marks the commit red.

A push that merges a pull request (a merge or squash commit) is skipped, since the PR run already checked and paid for those paragraphs; set `skip-pr-merges: false` to check it again. The action needs the commit before the push. It fetches it if the checkout is shallow; `fetch-depth: 0` avoids the extra fetch. A new branch is compared with the parent of its last commit. If the commits to compare are not in the checkout at all, the run stops with one error that says to use `fetch-depth: 0`.

A **manual run** (`workflow_dispatch`, the "Run workflow" button) checks every file that matches `files` in full, within `max-files` and `max-credits`, and writes the report to the job summary only. Use it for a first audit of existing docs.

## Leaving things out

- `exclude` takes globs of files never checked, even when they match `files`: `exclude: "docs/drafts/**,CHANGELOG.md"`.
- `skip-lines` takes a regular expression. Matching lines are never sent to Lenz, and a change only to such lines checks nothing. The rest of the paragraph is still sent as one piece, so a table keeps its header and other rows. Use it for rows Lenz cannot check, such as your own measurements, which come back "to review" for lack of a public source and still cost a check each: `skip-lines: '^\| *(Measured|Internal) '`. A table left with only its header row is not sent, and citations on skipped lines are not checked either.

The command line takes the same as `--exclude` and `--skip-lines`.

## From your terminal

The same file is a command-line tool. Download [`lenz_check.py`](lenz_check.py) (Python 3.9 or newer, nothing to install) and set `LENZ_API_KEY`:

```bash
curl -fsSLO https://raw.githubusercontent.com/ttsolov/lenz-docs-check/v1/lenz_check.py
export LENZ_API_KEY=lenz_...

python3 lenz_check.py README.md docs/guide.md     # whole files
python3 lenz_check.py --diff main                 # only paragraphs changed since main
python3 lenz_check.py --diff main --json          # findings as JSON
```

The output looks like this:

```
docs/guide.md:12: FIX: False (high): Python was first released in 1995.
    why: Python 0.9.0 was released in February 1991.
    suggestion: Python was first released in 1991.
Lenz: 1 to fix, 0 to review, 4 ok or not checked, in 1 file(s). Checks used: 5.
```

`--fail-on fix` exits with 1 when there is a claim to fix. `--max-credits` (30 by default on the command line), `--max-checks`, `--max-citations`, `--language` and `--sources` work like the action's inputs. Verdicts are cached in `.git/lenz-docs-check-cache`, so running it again on unchanged paragraphs costs nothing; `--no-cache` turns that off. Run `python3 lenz_check.py --help` for the rest.

## Before you commit

With [pre-commit](https://pre-commit.com), add to `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/ttsolov/lenz-docs-check
    rev: v1.4.0
    hooks:
      - id: lenz-docs-check
```

It checks the Markdown paragraphs staged for commit and blocks the commit when Lenz finds a claim to fix. `LENZ_API_KEY` must be set in the shell you commit from. Without pre-commit, a plain git hook does the same (`.git/hooks/pre-commit`, made executable):

```sh
#!/bin/sh
exec python3 path/to/lenz_check.py --staged --fail-on fix
```

Mind the cost: every commit that touches Markdown spends checks. The cache keeps a re-commit of the same paragraphs free, and `git commit --no-verify` skips the hook when you need to.

## What it does

- **Checks only what changed.** It sends the paragraphs a PR touches, not whole files, so a one-line fix in a long page costs a few checks. Use `scope: full` to check whole files.
- **Checks sources kept at the end of a document.** When a changed paragraph cites a footnote (`[^1]`), a reference-style link (`[text][label]`) or a numbered References list (`[1]`, `[2-4]`), the definitions of those sources are sent along with it, and Lenz's review reads each source to see whether it backs the sentence: Supported, Partly supported, Contradicted, Unsupported or Not checked, with the passage it found. Claims and citations are checked in one review: a cited sentence still costs one check for its claim and one for its citation, but Lenz reads the citation with the paragraph around it. Changing a link in the reference list re-checks every paragraph that cites it.
- **Skips code.** Fenced code blocks are left out: Lenz checks facts, not how code behaves.
- **Points at the line.** Each finding is mapped back to its file and line, with the verdict, confidence, reason, a suggested rewrite and a link to the full Lenz report.
- **One comment per PR.** The comment is updated on every push instead of piling up. The same report goes to the job summary.
- **Does not pay twice.** Verdicts are kept in the PR comment, per paragraph (with the sources it cites). On the next push, paragraphs that did not change keep their verdicts and only edited ones are sent again, so pushing a typo fix to a long PR costs one paragraph, not the whole diff.
- **Spends what you allow.** `max-credits` caps what one run may spend across all files (100 by default). Rate limits and outages are retried with backoff, and an empty Lenz balance stops the run with a clear note in the comment instead of a red stack trace.
- **Checks against your own sources.** `supplied-sources` sends files from your repository (a spec, a price list, release notes) to Lenz with each review, so internal facts that no public page records can still be checked.
- **Report or gate.** By default it only reports. `fail-on: fix` fails the check when Lenz finds a claim to fix. That is the setting Lenz itself recommends for CI: let *fix* block a merge and treat *review* as information, since *review* is often a low-confidence verdict on a mostly accurate claim.
- **No dependencies.** One Python file, standard library only. Nothing to install, nothing to audit beyond [`lenz_check.py`](lenz_check.py).

## Inputs

| Input | Default | What it does |
|---|---|---|
| `lenz-api-key` | (required) | Lenz API key. Store it as a secret. |
| `files` | `**/*.md,*.md` | Comma-separated globs of files to check. |
| `exclude` | (none) | Comma-separated globs of files never checked. |
| `skip-lines` | (none) | Regular expression of lines never sent; a change only to them checks nothing. |
| `scope` | `changed` | `changed`: only touched paragraphs. `full`: whole files. |
| `max-checks` | `15` | Most Lenz checks per file. Caps the cost of a run. |
| `max-files` | `10` | Most files per run. |
| `max-citations` | `10` | Extra review checks per file for citations to end-of-document sources, one check each. `0` sends no sources and checks no citations. |
| `language` | `auto` | Language of Lenz's verdicts and suggestions. `auto`: the draft's own, but English for a short excerpt, so name it (`bg`, `de`, …) for a repository in one language. Empty or `en`: English. |
| `max-credits` | `100` | Most Lenz credits one run may spend, across all files. `0`: no cap. |
| `cache` | `true` | Reuse verdicts of paragraphs (and the sources they cite) unchanged since the last run on this PR (or, on pushes, kept in the branch's issue). |
| `supplied-sources` | (none) | Comma-separated globs of repository files sent to Lenz as sources. Read from the PR base, or the commit before a push. |
| `fail-on` | `none` | `none` (report only), `fix`, or `review` (fail on fix or review). With `fix` or `review`, a run that could not check everything also fails. |
| `comment` | `true` | Post the report: the PR comment, or on a push the issue or commit comment. |
| `push-report` | `issue` | On a push: `issue` (one open issue per branch), `commit` (a comment on the pushed commit) or `none`. |
| `skip-pr-merges` | `true` | On a push, skip a commit that merges a PR (merge or squash): the PR run already checked it. |
| `issue-label` | `lenz-docs-check` | Label of the push issue. |
| `github-token` | `github.token` | Needs `pull-requests: write` on PRs, `issues: write` on pushes. |
| `timeout` | `600` | Seconds to wait for each Lenz review. |

## Outputs

| Output | What it holds |
|---|---|
| `fix` | Findings to fix. |
| `review` | Findings to review. |
| `ok` | Statements checked and found fine. |
| `checks` | Lenz checks charged for the run. |
| `cached` | Findings reused from earlier runs on this PR, not charged again. |

```yaml
      - uses: ttsolov/lenz-docs-check@v1
        id: lenz
        with:
          lenz-api-key: ${{ secrets.LENZ_API_KEY }}
      - if: steps.lenz.outputs.fix != '0'
        run: echo "Lenz found ${{ steps.lenz.outputs.fix }} claim(s) to fix"
```

## Your own sources

Docs often state facts that only your team can confirm: your product's limits, your prices, what shipped in which release. With no public record, Lenz can only say "to review". Point it at the files that hold the truth:

```yaml
      - uses: ttsolov/lenz-docs-check@v1
        with:
          lenz-api-key: ${{ secrets.LENZ_API_KEY }}
          files: "docs/**/*.md"
          supplied-sources: "specs/*.md,pricing/plans.yml"
```

The matching files are sent with every review as Lenz `supplied_sources` (up to 50 files and 500,000 characters, Lenz's limits), and Lenz weighs them next to what it finds on the web.

They are read **from the PR base, not from the PR**, so a pull request cannot vouch for its own claims by adding a source that agrees with them. A source that a PR changes takes effect once it is merged. Keep source files out of `files`, or they are fact-checked as docs too. Supplied sources are sent to Lenz like the docs are: see [Privacy](#privacy).

## How to read the results

- 🔴 **to fix**: Lenz found the claim wrong, with enough evidence.
- 🟡 **to review**: mixed or thin evidence, or no public record either way.
- Fine and unchecked statements are folded under "Checked and fine".

Treat a verdict as a reviewer's note, not a ruling. Read the reason and the sources before you change the text.

## Cost

Lenz bills by checks. A review spends roughly one check per factual claim or citation it looks at, so cost follows how much factual text a PR changes, not how long the files are. Each citation to an end-of-document source costs one more check, in the same review. Per file, the defaults allow a review of 15 checks plus up to 10 more for the citations it holds, and `max-credits` caps the whole run at 100 credits. Each review is capped at what is left of that budget, and no new call starts once it is spent; files that were not checked are listed in the comment, and Lenz lists what did not fit in a review.

A review's `max_checks` caps what it is billed for: Lenz charges one check per uncached factual statement and one per checked citation, and its automatic deeper research costs nothing extra. The run total stops new calls; it cannot claw back a call already made. And the action counts what Lenz reports as charged (`credits.charged`); if a response does not say, it counts one per finding.

Re-runs are cheap. Unchanged paragraphs keep their verdicts from the PR comment (`cache: true`), and Lenz itself does not charge again for a statement it checked recently (its verdict cache keeps answers for 24 hours, 1 hour for time-sensitive statements). The PR comment and the job summary show how many checks a run used and how many findings were reused; the `checks` and `cached` outputs carry the numbers. Prices are on [Lenz's site](https://lenz.io/plans).

## Limitations

Known, so you are not surprised:

- **Lenz restates claims before it checks them.** In the example above, "about 330 metres tall today" became "about 330 metres tall as of December 13, 2026". Usually harmless, but a verdict can be about Lenz's wording rather than yours. The comment shows the statement Lenz checked, so you can tell.
- **Context is the changed paragraph.** A claim that only makes sense with the section around it may be misread. Use `scope: full` for pages where that matters.
- **A check Lenz cannot finish is shown, not hidden.** It appears as "Check failed" among the not-checked findings, with Lenz's reason. Lenz refunds its credit, it does not fail the job, and its paragraph is sent again on the next run.
- **No public source is not the same as false.** Internal facts (your own product's limits, private prices) come back as "to review". `fail-on: review` will be noisy on such docs.
- **A changed link costs its paragraphs.** The verdicts of a paragraph are cached together with the sources it cites, so editing one link sends every paragraph that cites it again, claims included. Lenz does not charge a statement it checked within the last hour, but older ones are billed again.
- **An unreadable source is not retried.** A citation Lenz could not read (blocked site, page read only in part, page not found) keeps its verdict until the paragraph or the link changes, because a retry bills the whole paragraph again. Run once with `cache: false` to retry it. A dead link comes back as *to fix* (Unsupported, page not found).
- **Reference-style links are checked unevenly.** A sentence that cites through link text (`the [Moon article][moon]`) was checked as a citation in short documents, but skipped in a longer one with other citations, the same way on every run (seen live on 2026-12-23). Footnotes and numbered references were checked every time. A citation the action sent and Lenz gave no verdict for is listed as *No verdict*, so the gap is visible.
- **Lenz decides what fits the budget.** A review's checks cover claims and citations together; when a file holds more of both than `max-checks` plus `max-citations`, Lenz checks what fits and lists the rest as unchecked. The comment shows those as *Not checked* with the reason and a note, so nothing is dropped silently, but `fail-on` does not count them. The next run at the same budget reuses them without billing; raising `max-checks` (or `max-citations`) sends only those paragraphs once more, and the whole paragraph is billed again. That happens on a pull request, whose runs cover everything it changed; a push checks only its own commits, so a paragraph left over by an earlier push is checked again only when it changes.
- **Answers follow the `language` input.** With `auto`, Lenz detects the language of the excerpt and answers in English when it is short, so a one-sentence change to a Bulgarian page may get English reasons. The suggested fix is shown as Lenz's edit of your own text, which stays in its language either way. Verdicts cached before a language change keep their old language until their paragraph changes.
- **Repeated sentences can get the wrong line.** When Lenz returns a finding without a position, the action finds its line by the text, and a sentence that appears twice in the excerpt is placed at the first one.
- **Indented code blocks are sent as text.** Code indented by four spaces, without a fence, is not recognised as code; fence it with ``` to keep it out.
- **Citation pairing is heuristic.** Sentences are split on punctuation, so an abbreviation like "e.g." can cut one short. Author-year citations (`(Smith, 2020)`) and `<sup>` markers are not resolved, and a source with no URL or DOI is named in the comment, since Lenz may not be able to find it. Long pages may come back "Not checked" when Lenz reads only part of them, and sites behind bot protection come back "Not checked" with the reason that the site blocked Lenz's reader: open those links yourself.
- **A push issue is a log, not a to-do list.** Each push adds the findings in what it changed; a later push that fixes a claim does not tick off the earlier comment. Close the issue by hand. The issue only gets a comment when there is something to fix or review, so a clean push leaves no trace outside the job summary.
- **The command line and the hook spend real credits.** A hook runs on every commit that touches Markdown. The command line caps a run at 30 credits by default; raise `--max-credits` on purpose.
- **Markdown only.** Other formats (reST, AsciiDoc, MDX components) are not parsed.
- **Fork PRs get no secrets.** GitHub does not pass `LENZ_API_KEY` to workflows triggered from forks, so the action skips the check there with a notice instead of failing the job. Do not work around it with `pull_request_target`: that runs untrusted PR content with your secrets.
- **Rate limits are retried, not planned for.** A 429, 500, 503 or 504 is retried up to 4 times (502 is not, as Lenz advises), waiting as long as Lenz's `Retry-After` asks (or 2, 4, 8, 16 seconds), with one idempotency key so a retry cannot start the same review twice. Lenz documents one limit that matters here, three reviews running at once per account (a 429 `review_in_flight`), and no per-plan rate limits, so many PRs at once on one account may still run out of retries. The comment then says what was not checked.
- **The cache lives in the PR comment.** Deleting the comment, or editing a paragraph in any way, means it is checked (and charged) again. The cached data is signed with your Lenz API key, so nobody without the secret can plant "all fine" verdicts; rotating the key starts the cache afresh. Verdicts are reused for the life of the PR, so a fact that changes in the world while a PR is open keeps its first verdict until the paragraph is edited.
- **Unofficial client.** It is built on Lenz's public REST API (`POST /review` and `GET /reviews/{id}`), API version `2026-10-11`, which it sends on every request. If that API changes, this action may break until it is updated.

## Privacy

The changed paragraphs of matching files, and the files named in `supplied-sources`, are sent to Lenz's servers for checking. Do not enable it on files you cannot share with a third party, and read [Lenz's terms](https://lenz.io) before you use it on a private repository. Nothing else from the repository leaves the runner. The only thing the action keeps is its verdict cache, compressed inside its own PR comment (on pushes, in the body of its issue): the verdicts and statements it shows in its reports, nothing more. The command line keeps the same cache in `.git/lenz-docs-check-cache`.

## Development

```bash
python3 -m pytest -q
```

The tests run the full flow against a local fake Lenz server and a throwaway git repository, so they need no API key. PRs that change files in [`docs/`](docs/) also run the action for real on this repository.

## Roadmap

- Show the account's remaining Lenz credits in the comment (`GET /me/usage`).
- A cache shared across PRs (for example in `actions/cache`), so a paragraph checked on one branch is not paid for again on another.

Ideas and bug reports are welcome in [issues](https://github.com/ttsolov/lenz-docs-check/issues).

## License

[MIT](LICENSE). "Lenz" is the name of a third-party service and is used here only to say what the action connects to.

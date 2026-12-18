# Lenz docs fact check

[![test](https://github.com/ttsolov/lenz-docs-check/actions/workflows/test.yml/badge.svg)](https://github.com/ttsolov/lenz-docs-check/actions/workflows/test.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**A second pair of eyes on the facts in your docs.** This GitHub Action sends the Markdown paragraphs a pull request changes to the [Lenz](https://lenz.io) fact-checking API and reports what it finds as one PR comment plus inline notes on the lines.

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

## What it does

- **Checks only what changed.** It sends the paragraphs a PR touches, not whole files, so a one-line fix in a long page costs a few checks. Use `scope: full` to check whole files.
- **Checks sources kept at the end of a document.** A sentence that cites a footnote (`[^1]`), a reference-style link (`[text][label]`) or a numbered References list (`[1]`, `[2-4]`) is paired with that source, and Lenz reads the source to see whether it backs the sentence: Supported, Partly supported, Contradicted, Unsupported or Not checked, with the passage it found. Changing a link in the reference list re-checks every sentence that cites it.
- **Skips code.** Fenced code blocks are left out: Lenz checks facts, not how code behaves.
- **Points at the line.** Each finding is mapped back to its file and line, with the verdict, confidence, reason, a suggested rewrite and a link to the full Lenz report.
- **One comment per PR.** The comment is updated on every push instead of piling up. The same report goes to the job summary.
- **Does not pay twice.** Verdicts are kept in the PR comment, per paragraph and per citation. On the next push, paragraphs that did not change keep their verdicts and only edited ones are sent again, so pushing a typo fix to a long PR costs one paragraph, not the whole diff.
- **Spends what you allow.** `max-credits` caps what one run may spend across all files (100 by default). Rate limits and outages are retried with backoff, and an empty Lenz balance stops the run with a clear note in the comment instead of a red stack trace.
- **Checks against your own sources.** `supplied-sources` sends files from your repository (a spec, a price list, release notes) to Lenz with each review, so internal facts that no public page records can still be checked.
- **Report or gate.** By default it only reports. `fail-on: fix` fails the check when Lenz finds a claim to fix. That is the setting Lenz itself recommends for CI: let *fix* block a merge and treat *review* as information, since *review* is often a low-confidence verdict on a mostly accurate claim.
- **No dependencies.** One Python file, standard library only. Nothing to install, nothing to audit beyond [`lenz_check.py`](lenz_check.py).

## Inputs

| Input | Default | What it does |
|---|---|---|
| `lenz-api-key` | (required) | Lenz API key. Store it as a secret. |
| `files` | `**/*.md,*.md` | Comma-separated globs of files to check. |
| `scope` | `changed` | `changed`: only touched paragraphs. `full`: whole files. |
| `max-checks` | `15` | Most Lenz checks per file. Caps the cost of a run. |
| `max-files` | `10` | Most files per run. |
| `max-citations` | `10` | Most citations to end-of-document sources checked per file, one check each. `0` turns it off. |
| `max-credits` | `100` | Most Lenz credits one run may spend, across all files. `0`: no cap. |
| `cache` | `true` | Reuse verdicts of paragraphs and citations unchanged since the last run on this PR. |
| `supplied-sources` | (none) | Comma-separated globs of repository files sent to Lenz as sources. Read from the PR base. |
| `fail-on` | `none` | `none` (report only), `fix`, or `review` (fail on fix or review). With `fix` or `review`, a run that could not check everything also fails. |
| `comment` | `true` | Post or update the PR comment. |
| `github-token` | `github.token` | Needs `pull-requests: write` to comment. |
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

Lenz bills by checks. A review spends roughly one check per factual claim or citation it looks at, so cost follows how much factual text a PR changes, not how long the files are. Each citation to an end-of-document source costs one more check. Per file, the defaults allow 15 review checks plus 10 citation checks, and `max-credits` caps the whole run at 100 credits. Each review is capped at what is left of that budget, and no new call starts once it is spent; files and citations that were not checked are listed in the comment.

A review's `max_checks` caps what it is billed for: Lenz charges one check per uncached factual statement and one per checked citation, and its automatic deeper research costs nothing extra. The run total stops new calls; it cannot claw back a call already made. And the action counts what Lenz reports as charged (`credits.charged`); if a response does not say, it counts one per finding.

Re-runs are cheap. Unchanged paragraphs keep their verdicts from the PR comment (`cache: true`), and Lenz itself does not charge again for a statement it checked recently (its verdict cache keeps answers for 24 hours, 1 hour for time-sensitive statements). The PR comment and the job summary show how many checks a run used and how many findings were reused; the `checks` and `cached` outputs carry the numbers. Prices are on [Lenz's site](https://lenz.io/plans).

## Limitations

Known, so you are not surprised:

- **Lenz restates claims before it checks them.** In the example above, "about 330 metres tall today" became "about 330 metres tall as of December 13, 2026". Usually harmless, but a verdict can be about Lenz's wording rather than yours. The comment shows the statement Lenz checked, so you can tell.
- **Context is the changed paragraph.** A claim that only makes sense with the section around it may be misread. Use `scope: full` for pages where that matters.
- **A check Lenz cannot finish is shown, not hidden.** It appears as "Check failed" among the not-checked findings, with Lenz's reason. Lenz refunds its credit, it does not fail the job, and its paragraph is sent again on the next run.
- **No public source is not the same as false.** Internal facts (your own product's limits, private prices) come back as "to review". `fail-on: review` will be noisy on such docs.
- **Citation pairing is heuristic.** Sentences are split on punctuation, so an abbreviation like "e.g." can cut one short. Author-year citations (`(Smith, 2020)`) and `<sup>` markers are not resolved, and a source with no URL or DOI is listed as not checked. Long pages may come back "Not checked" when Lenz reads only part of them, and sites behind bot protection come back "Not checked" with the reason that the site blocked Lenz's reader: open those links yourself.
- **Markdown only.** Other formats (reST, AsciiDoc, MDX components) are not parsed.
- **Fork PRs get no secrets.** GitHub does not pass `LENZ_API_KEY` to workflows triggered from forks, so the check is skipped there. Do not work around it with `pull_request_target`: that runs untrusted PR content with your secrets.
- **Rate limits are retried, not planned for.** A 429, 500, 503 or 504 is retried up to 4 times (502 is not, as Lenz advises), waiting as long as Lenz's `Retry-After` asks (or 2, 4, 8, 16 seconds), with one idempotency key so a retry cannot start the same review twice. Lenz documents one limit that matters here, three reviews running at once per account (a 429 `review_in_flight`), and no per-plan rate limits, so many PRs at once on one account may still run out of retries. The comment then says what was not checked.
- **The cache lives in the PR comment.** Deleting the comment, or editing a paragraph in any way, means it is checked (and charged) again. The cached data is signed with your Lenz API key, so nobody without the secret can plant "all fine" verdicts; rotating the key starts the cache afresh. Verdicts are reused for the life of the PR, so a fact that changes in the world while a PR is open keeps its first verdict until the paragraph is edited.
- **Unofficial client.** It is built on Lenz's public REST API (`POST /review`, `GET /reviews/{id}`, and `POST /check` for citations), API version `2026-10-11`, which it sends on every request. If that API changes, this action may break until it is updated.

## Privacy

The changed paragraphs of matching files, and the files named in `supplied-sources`, are sent to Lenz's servers for checking. Do not enable it on files you cannot share with a third party, and read [Lenz's terms](https://lenz.io) before you use it on a private repository. Nothing else from the repository leaves the runner. The only thing the action keeps is its verdict cache, compressed inside its own PR comment: the verdicts and statements it already shows there, nothing more.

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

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
- **Report or gate.** By default it only reports. `fail-on: fix` fails the check when Lenz finds a claim to fix.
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
| `fail-on` | `none` | `none` (report only), `fix`, or `review` (fail on fix or review). |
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

```yaml
      - uses: ttsolov/lenz-docs-check@v1
        id: lenz
        with:
          lenz-api-key: ${{ secrets.LENZ_API_KEY }}
      - if: steps.lenz.outputs.fix != '0'
        run: echo "Lenz found ${{ steps.lenz.outputs.fix }} claim(s) to fix"
```

## How to read the results

- 🔴 **to fix**: Lenz found the claim wrong, with enough evidence.
- 🟡 **to review**: mixed or thin evidence, or no public record either way.
- Fine and unchecked statements are folded under "Checked and fine".

Treat a verdict as a reviewer's note, not a ruling. Read the reason and the sources before you change the text.

## Cost

Lenz bills by checks. A review spends roughly one check per factual claim or citation it looks at, so cost follows how much factual text a PR changes, not how long the files are. Each citation to an end-of-document source costs one more check. The defaults cap a run at 15 review checks plus 10 citation checks per file and 10 files, so at most 250 checks. The PR comment and the job summary show how many checks a run used, and the `checks` output carries the number. Prices are on [Lenz's site](https://lenz.io/product).

## Limitations

Known, so you are not surprised:

- **Lenz restates claims before it checks them.** In the example above, "about 330 metres tall today" became "about 330 metres tall as of December 13, 2026". Usually harmless, but a verdict can be about Lenz's wording rather than yours. The comment shows the statement Lenz checked, so you can tell.
- **Context is the changed paragraph.** A claim that only makes sense with the section around it may be misread. Use `scope: full` for pages where that matters.
- **No public source is not the same as false.** Internal facts (your own product's limits, private prices) come back as "to review". `fail-on: review` will be noisy on such docs.
- **Citation pairing is heuristic.** Sentences are split on punctuation, so an abbreviation like "e.g." can cut one short. Author-year citations (`(Smith, 2020)`) and `<sup>` markers are not resolved, and a source with no URL or DOI is listed as not checked. Long pages may come back "Not checked" when Lenz reads only part of them.
- **Markdown only.** Other formats (reST, AsciiDoc, MDX components) are not parsed.
- **Fork PRs get no secrets.** GitHub does not pass `LENZ_API_KEY` to workflows triggered from forks, so the check is skipped there. Do not work around it with `pull_request_target`: that runs untrusted PR content with your secrets.
- **Rate limits are not handled yet.** A 429 from the API fails the run. Lenz has not published rate limits that this action can plan around.
- **Unofficial client.** It is built on Lenz's public REST API (`POST /review`, `GET /reviews/{id}`, and `POST /check` for citations). If that API changes, this action may break until it is updated.

## Privacy

The changed paragraphs of matching files are sent to Lenz's servers for checking. Do not enable it on files you cannot share with a third party, and read [Lenz's terms](https://lenz.io) before you use it on a private repository. Nothing else from the repository leaves the runner, and the action stores nothing.

## Development

```bash
python3 -m pytest -q
```

The tests run the full flow against a local fake Lenz server and a throwaway git repository, so they need no API key. PRs that change files in [`docs/`](docs/) also run the action for real on this repository.

## Roadmap

- Cache verdicts by claim, so re-runs do not pay again for unchanged statements.
- Optional `supplied_sources`, to check docs against your own references.
- Back off and retry on rate limits.

Ideas and bug reports are welcome in [issues](https://github.com/ttsolov/lenz-docs-check/issues).

## License

[MIT](LICENSE). "Lenz" is the name of a third-party service and is used here only to say what the action connects to.

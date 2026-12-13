# Lenz docs fact check

A GitHub Action that fact-checks the Markdown you change in a pull request, using the [Lenz](https://lenz.io) API, and posts what it finds as one PR comment plus inline annotations.

Docs, READMEs, runbooks and AI-drafted pages go stale or get things wrong quietly: a model year, a price, a spec, a "supported since" claim. This action gives each PR a second pair of eyes on the facts.

> Unofficial community action. Not made or endorsed by Lenz.

## What it does

- Sends **only the paragraphs touched by the PR** (or whole files with `scope: full`), so a one-line fix in a long doc costs a few checks.
- Skips fenced code blocks: Lenz checks facts, not how code behaves.
- Maps every finding back to the **file and line**, and shows a verdict, confidence, the reason, a suggested rewrite and a link to the full Lenz report.
- Keeps **one comment per PR** and updates it on each push, instead of piling up comments.
- Can fail the check on findings to fix (`fail-on: fix`), or just report (default).
- No dependencies: Python standard library only.

## Usage

1. Get an API key at [lenz.io/api-credentials](https://lenz.io/api-credentials) and add it as a repository secret named `LENZ_API_KEY`.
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
          fetch-depth: 0
      - uses: ttsolov/lenz-docs-check@v1
        with:
          lenz-api-key: ${{ secrets.LENZ_API_KEY }}
          files: "docs/**/*.md,README.md"
```

`fetch-depth: 0` matters: the action diffs the PR against its base.

## Inputs

| Input | Default | What it does |
|---|---|---|
| `lenz-api-key` | (required) | Lenz API key. |
| `files` | `**/*.md,*.md` | Comma-separated globs of files to check. |
| `scope` | `changed` | `changed`: only touched paragraphs. `full`: whole files. |
| `max-checks` | `15` | Most Lenz checks per file. Caps the cost of a run. |
| `max-files` | `10` | Most files per run. |
| `fail-on` | `none` | `none`, `fix` or `review`. |
| `comment` | `true` | Post or update the PR comment. |
| `github-token` | `github.token` | Needs `pull-requests: write` to comment. |
| `timeout` | `600` | Seconds to wait for each review. |

## Cost

Lenz charges per check. A review spends about one check per factual claim or citation it checks, so cost follows how much text the PR changes. `scope: changed` and `max-checks` keep it predictable. See [Lenz pricing](https://lenz.io/product).

## How to read the results

🔴 **to fix**: Lenz found the claim wrong with enough evidence. 🟡 **to review**: mixed or thin evidence, or no public record. Treat verdicts as a reviewer's note, not a ruling: read the reason and the sources before you change the text.

## Development

```bash
python3 -m pytest -q
```

The tests run the full flow against a local fake Lenz server and a throwaway git repo.

## Roadmap

- Cache verdicts by claim, so re-runs don't pay again for unchanged statements.
- Check the citations in a reference list at the end of a document.
- Optional `supplied_sources` for docs checked against your own references.

## License

MIT

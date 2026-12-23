# Changelog

All notable changes to this action. Versions follow [semantic versioning](https://semver.org); the `v1` tag always points to the latest `v1.x.y` release.

## [Unreleased]

## [1.4.0] - 2026-12-23

### Added
- `language` (default `auto`): the language of Lenz's verdicts and suggestions. Lenz answers in English when no language is sent, so a Bulgarian document got English reasons (seen live). `auto` lets Lenz detect the language of the excerpt, but it falls back to English for a short one: name the language (for example `bg`) when a repository is written in one. An unsupported code stops the run with one alert. Verdicts already cached keep their language until their paragraph changes, or with `cache: false`. Command line: `--language`.

### Changed
- A suggested fix shows Lenz's span edits of the draft (`"old text" → "new text"`), which are in the draft's own language, and falls back to the rewritten claim.
- Citations to end-of-document sources are checked inside the prose review. The definitions of the sources a changed paragraph cites (footnotes, reference-style links, entries of a numbered References list, with that list's heading) are sent to `POST /review` after the paragraph, and the citation findings are read from the review. The separate `POST /check` call is gone: one call per file, and the citation is checked with the paragraph around it. Cost is unchanged, one check for a sentence's claim and one for its citation.
- `max-citations` now adds checks for citations to a file's review (one per citation, at most 10 by default, so a review with citations may use up to 25 checks); `0` still turns citation checks off.
- The verdict cache is per paragraph together with the sources it cites: changing a link re-checks every paragraph that cites it, claims included. A citation Lenz could not read (blocked, partly read, not found) is cached like any verdict, since retrying it would bill the whole paragraph again; set `cache: false` to retry. A check Lenz could not finish is still sent again.
- Sources with no URL or DOI are still sent; the comment names them, since Lenz may not find them.
- Each footnote or link definition is sent as its own paragraph. On consecutive lines Lenz read two definitions as one reference (seen live): the footnote's DOI was checked, but the link definition below it was not, and the reported URL was the wrong one. A References list stays one list under its heading.
- The link shown for a citation is the page Lenz read.

### Removed
- The standalone citation check (`POST /check`, verifier `citation`).

### Fixed
- Push mode: re-running the same push updated nothing and added a second, near-identical comment to the branch's issue (or the commit). Each push's report now carries the pushed commit, and a re-run edits that comment.
- Push mode: the report said its cached verdicts were reused "from earlier runs on this PR"; it now says "from earlier pushes to this branch".
- What Lenz found past a review's budget (`unchecked[]`) was dropped without a word, which read as a pass. It is now listed as *Not checked*, with a note on the budget. The cache keeps the budget it was found under: the next run at the same `max-checks` and `max-citations` reuses the paragraph and repeats the note, without billing it again, and a raised budget sends that paragraph once more (and only that paragraph). A budget cut by `max-credits` is not retried by raising `max-credits`; raise `max-checks` or set `cache: false`.
- A citation the action sent that Lenz returned no verdict for is listed as *No verdict* (seen live with a reference-style link in a longer document).
- When two markers name the same page (`[1]` and `[^d]`), the row shows the marker the sentence uses.
- A pull request from a fork, which GitHub runs without secrets, failed the job with "lenz-api-key is empty". It is now skipped with a notice.
- A file with a non-ASCII name (`docs/кула.md`) was skipped, and the run passed with "No changed Markdown files match": git quoted the name. Paths are now read with `core.quotePath=false`.
- A file that was moved and edited (git status `R`) was skipped. It is now checked, for the lines it changed against its old path.
- YAML front matter was sent to Lenz when the text started right under its closing `---`.
- A paragraph with `---` directly under it (a setext heading) was taken for a table with only a header row and dropped. A table now needs a pipe in its header or separator row.
- A code block in a fence of four backticks (or tildes) that held a three-backtick fence was partly sent as text. Fences now close only on the same character, at least as long.
- Text under a Sources or Източници heading that was not a numbered entry was dropped silently. Prose there is now sent like any paragraph; unnumbered bullets, which nothing can cite, are named in a note.
- A changed source that nothing in the text cites, a change too short to check on its own (under 40 characters, headings aside) and files past `max-files` were only mentioned in the job log, if at all. The comment now names them.
- Push mode: the first push of a new branch showed its range as `abc1234..abc1234` (the parent was written as `abc1234~1`). The range and its compare link now name the parent commit.

## [1.3.0] - 2026-12-19

### Added
- Push mode: on a `push` event the action checks the paragraphs changed across all commits of the push (`before..after`) and reports to one open issue per branch, adding a comment for each push with something to fix or review. A push whose last commit merges a pull request is skipped, since the PR run already checked it (`skip-pr-merges`, default on). New inputs `push-report` (`issue`, `commit` or `none`), `skip-pr-merges` and `issue-label`. The verdict cache is kept signed in the issue body, so re-running a push costs nothing. A shallow checkout fetches the base commit itself; a new branch is compared with the parent of its last commit; deleted branches and tags are skipped.
- Command line: `python3 lenz_check.py FILE...` checks whole files, `--diff REF` only the paragraphs changed since a ref, `--staged` what is staged for commit. Findings print to the terminal (or as `--json`), `--fail-on fix` sets the exit code, and verdicts are cached in `.git/lenz-docs-check-cache`. The command line caps a run at 30 credits by default.
- `exclude`: glob patterns of files never checked, even when they match `files`.
- `skip-lines`: a regular expression of lines never sent to Lenz. The rest of the paragraph or table is sent as one piece, a change only to skipped lines checks nothing, citations on them are not checked, and a table left with only its header is dropped.
- Manual runs (`workflow_dispatch`) check every matching file in full and report to the job summary.
- A [pre-commit](https://pre-commit.com) hook (`.pre-commit-hooks.yaml`, id `lenz-docs-check`) that blocks a commit with a claim to fix.

### Changed
- The check itself is one function shared by pull requests, pushes and the command line. Pull request behaviour is unchanged.
- Outside GitHub Actions, warnings print as plain text instead of workflow commands.

### Fixed
- A diff that cannot be made (a shallow checkout, a force push past the fetched history) stops with one error that says to use `fetch-depth: 0`, instead of a stack trace. A branch's first push (`before` all zeros) is compared with the previous commit instead of failing.

## [1.2.2] - 2026-12-18

### Changed
- Every Lenz request now sends `X-Lenz-API-Version: 2026-10-11`, as Lenz asks, not only citation checks and reviews with supplied sources. Without the header Lenz answers in the account's default version, which it removes on 2027-02-01.
- The reason Lenz gives for a citation it could not check, or found unsupported, is spelled out in the comment. A site that blocks Lenz's reader (the new reason `blocked`) now reads as such, not as a page with no text.
- README: `fail-on: fix` is the setting Lenz recommends for CI (fix blocks, review is information). The default stays `none`.

### Fixed
- A check Lenz could not finish (`status: failed`) was shown as "to review" or "to fix" from its leftover fields. It is now "Check failed" among the not-checked findings, with Lenz's reason and a note that Lenz refunded its credit. It does not fail the job, and its paragraph is not cached, so the next run checks it again.

## [1.2.1] - 2026-12-14

### Fixed
- `supplied-sources` no longer makes every review fail with HTTP 422: reviews that carry supplied sources now send the `X-Lenz-API-Version: 2026-10-11` header that Lenz requires for them. Reviews without supplied sources are unchanged.

## [1.2.0] - 2026-12-14

### Added
- `max-credits` (default 100): a cap on the Lenz credits one run may spend across all files. Each review is capped at what is left, no new call starts once it is spent, and the comment lists what was not checked.
- Verdict cache (`cache`, default on): verdicts are kept per paragraph and per citation in the PR comment, signed with an HMAC of the Lenz API key. Paragraphs unchanged since the last run reuse their verdicts and are not sent again. New output `cached`.
- `supplied-sources`: glob patterns of repository files sent to Lenz as `supplied_sources` with each review (up to 50 files, 500,000 characters). They are read from the PR base, so a PR cannot vouch for its own claims.
- Rate limits and outages (HTTP 429, 500, 503, 504, dropped connections) are retried up to 4 times, honouring `Retry-After`, with one `Idempotency-Key` per call so a retry cannot start the same review twice.
- An empty Lenz balance (HTTP 402, or a review that failed with `insufficient_credits`) stops the run and says so at the top of the PR comment, with Lenz's link to add credits. A rejected API key does the same.
- A worked demo: `examples/sources/` holds facts about this action, which the self-check sends as supplied sources.

### Changed
- One failing file no longer aborts the run: the error is noted in the comment and the other files are still checked. With `fail-on: fix` or `review`, a run that could not check everything fails.
- The action only reads and updates PR comments written by itself or by people with write access, so a comment that copies its marker cannot hijack it.


## [1.1.0] - 2026-12-13

### Added
- Citations to sources listed at the end of a document (footnotes, reference-style links, numbered References / Sources / Bibliography lists) are paired with the sentence that cites them and checked by Lenz's citation verifier (`POST /check`). A changed source definition re-checks every sentence that cites it. New input `max-citations` (default 10 per file, `0` turns it off).
- The comment shows the cited source, the passage the source actually says, and why a citation could not be checked.

### Fixed
- The citation verdict `Unsupported` was read as ok.

## [1.0.1] - 2026-12-13

First release that works against the real Lenz API. Use this instead of 1.0.0.

### Fixed
- `action.yml` failed to parse, so the action could not start (unquoted colon in the `github-token` description).
- Read the Lenz REST response as it really is: `claims[]` with nested result, assessment and verification, plus `issues[]` keyed by claim index. 1.0.0 assumed the shape of the MCP output and found no claims.
- Charged checks are read from `credits.charged`.
- `docs/**/*.md` now also matches files directly under `docs/`.

### Added
- Outputs `fix`, `review`, `ok` and `checks`, for follow-up steps.
- Triage falls back to the verdict label when Lenz sends no triage, and links use `fact.url`.
- When a completed review yields no claims, the log shows the response's field names, to help a bug report.
- Marketplace branding, a README with a real example, and this changelog.
- The action fact-checks its own `docs/` on pull requests.

## [1.0.0] - 2026-12-13

Broken: `action.yml` does not parse. Do not use.

- First version: checks changed Markdown paragraphs, skips code blocks, maps findings to lines, one updatable PR comment, optional `fail-on`.

[Unreleased]: https://github.com/ttsolov/lenz-docs-check/compare/v1.4.0...HEAD
[1.4.0]: https://github.com/ttsolov/lenz-docs-check/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/ttsolov/lenz-docs-check/compare/v1.2.2...v1.3.0
[1.2.2]: https://github.com/ttsolov/lenz-docs-check/compare/v1.2.1...v1.2.2
[1.2.1]: https://github.com/ttsolov/lenz-docs-check/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/ttsolov/lenz-docs-check/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/ttsolov/lenz-docs-check/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/ttsolov/lenz-docs-check/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/ttsolov/lenz-docs-check/releases/tag/v1.0.0

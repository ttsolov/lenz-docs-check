# Facts about lenz-docs-check

This file is the source of truth for facts about the action itself. The
self-check workflow (`.github/workflows/lenz.yml`) sends it to Lenz as a
supplied source, so docs that describe the action are checked against it.

- lenz-docs-check is released under the MIT License.
- It is written in Python and uses only the standard library.
- By default it checks at most 10 files per run (`max-files`).
- By default it runs at most 15 Lenz checks per file (`max-checks`).
- By default one run may spend at most 100 Lenz credits (`max-credits`).
- By default it checks at most 10 citations to end-of-document sources per file (`max-citations`).
- It is an unofficial community project. It is not made, endorsed or supported by Lenz.

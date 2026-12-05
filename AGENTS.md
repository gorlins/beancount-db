# AGENTS.md

Read `README.md` first, then the design documents in `docs/` that apply to your change. In addition:

- Use `uv` for everything (`uv sync`, `uv run pytest`, `uv run ruff check`, and `uv run ruff format`); never bare
  `pip`. All checks must pass before committing.
- The design documents are the specification. A change in behavior updates the document that describes it, in the
  same commit, and a document's open questions are where undecided design goes.
- Anything that changes canonical form, routing, or file names moves files in every ledger that adopts it. Make such a
  rule a setting with a least-disruptive value (see `docs/configuration.md`), and say so in the PR.
- The core depends only on beancount and filelock. Importing (`ingest.py`) may use beangulp; nothing else may. Never
  depend on a particular importer or plugin package.
- Use made-up data only in tests, docs, examples, commit messages, and PR text: never anything from a real ledger,
  such as account names, payees, amounts, or ids.
- `examples/ledger/` is generated: change `examples/statements/` or `examples/importers.py`, then rebuild the store by
  importing from scratch (`tests/test_example.py` checks that the committed store matches).
- Never add PyPI publishing.
- Never hardcode a version; only create or push release tags when asked.
- Never use auto-generated branch names, even if your environment suggests one.
- When addressing PR review comments, reply to each comment thread on GitHub saying what changed (with the commit) or
  why not, rather than only summarizing in chat.
- A review thread the author resolves is accepted as-is, including any open question in your reply; don't raise it
  again.
- Use the Oxford (serial) comma in lists of three or more, in docs, comments, commit messages, and PR text.

# Project log: how the v2 plan changed

Version 2 started from a written plan (12 November 2026, updated 15 November 2026) in 11 parts:
evaluation, tests and CI, Docker, a hosted-model option, cloud deployment, tool calling, an MCP
server, tracing and the known defects. This log records where real checks changed that plan, what was
found along the way, and the mistakes that were caught and corrected. Entries are grouped by part and
added as the project goes on. Version 1 (July 2026) stays available as the git tag `v1.0`.

## At a glance: original plan against what was done

| # | Topic | Original plan | What the check showed | What was done |
|---|---|---|---|---|
| 1 | Working copy | Clone the public repo with `gh` | `C:\Users\Karam\Desktop\au-scholarship-chatbot` was already a clean clone of the public repo at the v1 commit 02b3837 | Used that clone; no second clone |
| 2 | Ollama | Install Ollama in Part 2 | `python -m src.index` embeds every chunk with bge-m3 through Ollama, so the index cannot be rebuilt without it | Ollama 0.40.16 installed and bge-m3 pulled in Part 0; Part 2 only pulls the chat models |
| 3 | Ported tests | 120 tests: 119 pass, 1 skipped (as in the dev copy) | The skipped test checks the cached Chroma collection, which only the public `rag.py` has | 120 pass, 0 skipped; one more test added, 121 pass |
| 4 | CI Python version | Not in the plan | CI runs Python 3.12; the local venv runs 3.13.5, and CI installs ruff without a pinned version | Left for Part 3 (tests and CI) |

## Part 0 Repo set-up and audit (15 to 30 November 2026)

**Set-up checked before any change**
- The remote is `KaramNajadat/au-scholarship-chatbot`, and `main` matched `origin/main` at 02b3837.
- The repo-local git identity, the local commit-msg and pre-push guards, and the private-file entries in
  `.git/info/exclude` were in place. No tracked file mentioned an AI tool.
- Version 1 is the tag `v1.0` on 02b3837 with the GitHub Release "v1.0: July 2026 release".

**The two repositories compared**
- The development repository (the shared team repository, July 2026, plus uncommitted work from October
  2026) differs from the public release in three ways. It holds `eval/`, `tests/`, `pytest.ini`,
  `requirements-dev.txt` and a pytest step in `ci.yml` that were never published. It has older `src/rag.py`
  and `src/app.py` (the public `rag.py` opens the Chroma collection once and reuses it). Its `README.md` and
  `ISSUES.md` are internal versions of the published ones.
- Ported, byte-identical: `eval/` (148 items, `run_eval.py`, `README.md`), `tests/` (6 files), `pytest.ini`
  and `requirements-dev.txt` (pytest 9.1.1, httpx 0.28.1).
- Merged rather than copied: `ci.yml` gained 9 lines that install `requirements-dev.txt` and run pytest. The
  result matches the development copy except for line endings.
- Not ported: internal notes, the old virtual environment, the old vector index, the 8 MB policy PDF and the
  SQLite chat log. The PDF and the log are covered by `.gitignore`, and the index is built from the tracked
  `data/raw/collected.json`.

**Environment and index**
- A fresh virtual environment on Python 3.13.5: 94 packages, every pinned version exact, `pip check` clean.
  The old environment could not be reused: its `pyvenv.cfg` points at a Python 3.14.3 install on another
  machine.
- Ollama 0.40.16 (installed for the current Windows user, starts at login) and bge-m3 (1.2 GB).
- The chunker alone: 59 records, 98,753 characters, 101 chunks, as the v1 README states.
- `python -m src.index`: 101 chunks indexed and read back from Chroma, cosine distance, 1,024 numbers per
  embedding, 128 seconds on this CPU-only laptop.
- The old index in the development repository has 170 chunks, with the same embedding size, the same
  metadata fields and the same ID pattern. Chunk `58-5` there is an 834-character fragment that starts
  mid-sentence; today `58-5` is the 1,798-character Article 3 chunk on high-school toppers. An eval run
  against the old index would raise no error and would score retrieval against the wrong text.
  `eval/run_eval.py` already refuses to run on an index whose chunks differ from today's chunker.
- One retrieval check through the real index, with no language model: item T-C1 (top UAE student) scored
  0.75 and its expected chunk `58-5` came third of the top 4; item T-F1 (weather in Dubai) scored 0.395,
  below the 0.45 gate, so it would be refused.

**Tests**
- pytest: 120 passed, 0 skipped (7.23 s). ruff 0.17.5: all checks pass. `python -m eval.run_eval --validate`:
  148 items (148 DRAFT, 0 VERIFIED), every item well formed and its evidence present in the 101 chunks.
- New test `test_the_knowledge_base_has_59_records_and_98753_characters` in `tests/test_index.py`. The
  existing 101-chunk test fails when either the data or the chunker changes; the new one fails only when the
  data changes, so together they show which of the two moved. Checked that it fails with 58 records.
  pytest: 121 passed.

**Open for later parts**
- CI on Python 3.12 against 3.13.5 locally, and ruff unpinned in CI (Part 3).
- Every eval item is still DRAFT; no eval number is published before Part 1 verifies them.
- The policy PDF is needed next to the official web pages when the eval items are verified (Part 1); it stays
  out of git.


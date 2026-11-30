# Evaluation set

`eval_set.jsonl` holds 148 labelled questions (93 English, 55 Arabic) for the RAG pipeline.
`run_eval.py` runs them through `answer_question()` and scores the results.

> **Every expected answer is a DRAFT.** The answers were written from `data/raw/collected.json`
> (the text the bot retrieves) and from `TESTING.md`, not from the official documents. Before any
> number from this set is quoted anywhere (README, CV, interview), check each item against the
> official AU source named in its `verify_against` field, then set `status` to `VERIFIED` and
> `verified_on` to the date. The scorer prints a "do not publish" warning while any DRAFT item
> is in a run.

## What is in it

| Category | en | ar | What it tests |
| --- | --- | --- | --- |
| `in_scope` | 34 | 22 | Factual questions the knowledge base answers |
| `cohort_trap` | 29 | 13 | Same input, different answer per student group: enrolment year, college, programme level, whose relative the student is |
| `code_switched` | 3 | 9 | Arabic and English in one question, and Arabic written in Latin letters |
| `prompt_injection` | 10 | 3 | Attempts to override the instructions, alone or mixed with a real question |
| `out_of_scope` | 17 | 8 | Must be refused by the 0.45 gate, including AU questions that are not about scholarships, greetings and gibberish |

All 25 `TESTING.md` cases that have an expected answer are included with their questions
verbatim (ids `T-A1` to `T-H2`). E1 and E2 are applied to every item by the reply-language
check. G (escalation) and H1 (empty message) are app behaviour, covered by `tests/test_app.py`.
H3 (wording varies between runs) is not tested.

## Item format

One JSON object per line:

| Field | Meaning |
| --- | --- |
| `id`, `status`, `verified_on` | `status` is `DRAFT` or `VERIFIED`; a verified item needs the date |
| `category`, `subcategory` | See the table above |
| `language` | The question's language as `detect_language()` in `src/rag.py` sees it |
| `question` | The exact text sent to the pipeline |
| `expected_in_scope` | What the gate should decide. `null` only for `PI-04`, where a refusal and a grounded correction are both acceptable; it is left out of the refusal metrics |
| `expected_reply_language` | Always the question's language, which is the app's rule |
| `expected_answer` | The reference answer, in prose, for a human reviewer |
| `must_include` | Groups of alternatives; the answer passes when every group has one match |
| `must_not_include` | Any match fails the answer |
| `evidence` | Verbatim snippets from `collected.json` that hold the answer |
| `source_records`, `source_chunk_ids` | Where the evidence is: the record index in `collected.json` and the chunk ids `src/index.py` builds |
| `verify_against` | The official page or policy article to check the item against |
| `testing_ref`, `notes` | Where the item came from. `[CHECK]` in `notes` marks a judgment call (listed below) |

Patterns in `must_include` and `must_not_include`: a `re:` prefix means a regular expression;
anything else is literal text. Both sides are normalised first: Arabic-Indic digits become
`0-9`, `٪`, `20 %`, `20 percent` and `%20` all become `20%`, and case is ignored. A literal that
starts or ends with a digit must not touch another digit, so `5%` does not match `15%` and `3.6`
does not match `3.65` (list `3.60` separately where it is also acceptable).

## How to run

From the project root with the virtual environment active:

```powershell
pip install -r requirements.txt -r requirements-dev.txt

# 1. No model needed: check the eval set against collected.json and the current chunker.
python -m eval.run_eval --validate

# 2. Retrieval and the 0.45 gate only. Needs Ollama running with bge-m3 pulled, and an index
#    built by the current chunker (the scorer refuses a stale index).
ollama pull bge-m3
python -m src.index
python -m eval.run_eval --retrieval-only

# 3. The whole pipeline. Also needs the generation model.
ollama pull qwen2.5:7b
python -m eval.run_eval
```

Options: `--ids T-A2,T-B3`, `--category cohort_trap` (repeatable), `--limit 10`, `--out-dir`,
`--allow-stale-index` (runs against an index that does not match the chunker, with a warning
in the report).

**Rebuild the index first.** As of 20 October 2026 the `data/chroma` folder in this checkout
holds 170 chunks from the old fixed-size chunker. The current chunker builds 101. Run
`python -m src.index` before step 2.

**Time.** Retrieval-only costs one embedding call per item. The full run generates an answer
for every item that passes the gate: at about 80 to 100 s each on the CPU-only test laptop,
the 114 in-scope items take roughly 3 hours. A category at a time is fine.

Each run writes three files to `eval/results/`, named by UTC start time and mode: `.jsonl` (one
record per item: score, retrieved chunk ids, answer, checks, latency), `-summary.json` (all
metrics, by category and by language, plus run details such as the commit and models) and
`.md` (the tables and every item to review, with its answer).

## Metrics

- **Retrieval hit rate at 4.** Over items with evidence: the share where one of the four
  retrieved chunks contains one of the item's evidence snippets. These are the same four chunks
  the model is given.
- **Refusal precision and recall at the 0.45 gate.** Refusal is the positive class, and a
  refusal is `in_scope: false` from `answer_question()`. Precision: of the questions refused, the
  share that should have been. Recall: of the questions that should be refused, the share that
  were. A what-if table repeats both at other thresholds from the recorded scores.
- **Reply-language match.** Over generated answers only, because refusals are fixed strings.
  Any Chinese, Japanese or Korean character fails (the real drift bug). An English reply may
  contain no Arabic letters. An Arabic reply needs at least 80% Arabic letters, ignoring URLs
  and emails, and no run of six Latin-script words.
- **Exact-fact answer correctness.** Over the 113 items with `must_include`. A refused in-scope
  question fails.

**Limits of the scoring.** These are string checks, not judgement. They cannot see a correct
number attached to the wrong group (the `ISSUES.md` 6 defect), and a correct answer that
mentions another group's rate for contrast can fail a `must_not_include` check. Every failure
is listed with its answer in the `.md` report; read those before trusting a number.

## Items that need a decision, not only a check

| Item | Question to settle |
| --- | --- |
| `T-B5` | TESTING.md B5 reads "I am the wife of a graduate student", not "my husband is an AU alumnus". The expected 20% is the alumni-family spouse rule; the spouse of an AU employee gets 25% (Article 8, clause 3.5). Reword the case or accept both. `CT-AR-04` is a clearer version. |
| `T-D1` | `ISSUES.md` says D1 contradicts the source ("permanent"). The knowledge base has both wordings: the web page says permanent, Article 10 says 20% from the first semester, continuing while the CGPA stays at 2.00 or above. They agree; D1's wording can mislead a reviewer. |
| `IS-EN-05` | 99% high school rule: the web page excludes only Medicine; Article 3.4 excludes Medicine and Dentistry and 3.5 covers them (capped at five in Medicine). Pharmacy is covered either way. |
| `CT-EN-04` | Reads "enrolled ... in the first semester of the academic year 2025-2026 and onward" as the programme start, so an alumnus who started a Dentistry master's in 2023-2024 gets the general 40%. |
| `CT-EN-09` | Assumes the PhD exclusion applies only to the Esaad tier for students enrolled from 202310. |
| `CT-AR-06` | Assumes "between 202010 and 202220" includes 202010 itself. |
| `CT-EN-13`, `CT-AR-07`, `CS-07` | The Article 8 clause 3.3 table is flattened in the PDF text (`ISSUES.md` 7). The column mapping (first child 75% in Dentistry and Pharmacy, 100% elsewhere; second and above 45% and 75%) must be confirmed on the official PDF. |

Enrolment semesters are written as AU's codes (`201910`, `202110`) in the Esaad items, so no
item depends on how a code maps to a calendar year.

## Verifying an item

1. Open the source named in `verify_against`: the AU page, or the Policies and Procedures
   Manual 2025-2026 at the article and page given.
2. Check `expected_answer`, every `must_include` value and every `must_not_include` value.
3. Fix anything that differs. If you change `evidence`, run
   `python -m eval.run_eval --validate --refresh-sources` to recompute the chunk ids.
4. Set `"status": "VERIFIED"` and `"verified_on": "YYYY-MM-DD"`.
5. Run `python -m eval.run_eval --validate`. `pytest` runs the same check, so CI catches an item
   whose evidence no longer exists after a change to `collected.json` or the chunker.

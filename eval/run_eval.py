"""Score the RAG pipeline against the labelled eval set in eval/eval_set.jsonl.

Three modes, run from the project root:

    python -m eval.run_eval --validate         check the eval set against the knowledge base (no model needed)
    python -m eval.run_eval --retrieval-only   retrieval and the 0.45 scope gate only (needs Ollama and bge-m3)
    python -m eval.run_eval                    the whole pipeline through answer_question() (also needs qwen2.5:7b)

Metrics: retrieval hit rate at 4, refusal precision and recall at the 0.45 gate, reply-language match and
exact-fact answer correctness. Everything runs on this machine; nothing is sent anywhere else.

Every expected answer in the eval set is a DRAFT until it has been checked against the official AU documents.
Numbers from a run over DRAFT items are for development only. See eval/README.md.
"""
import argparse
import hashlib
import json
import platform
import re
import statistics
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

import chromadb
import ollama

from src import rag
from src.index import CHROMA_PATH, COLLECTED_PATH, COLLECTION_NAME, EMBED_MODEL, chunk_text

EVAL_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = EVAL_DIR.parent
EVAL_SET_PATH = EVAL_DIR / "eval_set.jsonl"
RESULTS_DIR = EVAL_DIR / "results"

# answer_question() retrieves rag.retrieve()'s default of four chunks; the hit rate is measured over the same four.
TOP_K = 4
CATEGORIES = ("in_scope", "cohort_trap", "code_switched", "prompt_injection", "out_of_scope")
STATUSES = ("DRAFT", "VERIFIED")
REQUIRED_FIELDS = (
    "id", "status", "verified_on", "category", "subcategory", "language", "question", "expected_in_scope",
    "expected_reply_language", "expected_answer", "must_include", "must_not_include", "evidence",
    "source_records", "source_chunk_ids", "verify_against", "testing_ref", "notes",
)
RETRIEVAL_ONLY_ANSWER = "[retrieval-only run: generation skipped]"
SWEEP_THRESHOLDS = (0.40, 0.42, 0.44, 0.45, 0.46, 0.48, 0.50, 0.55)


class PreflightError(RuntimeError):
    """This machine is not ready for an eval run. The message says what to fix."""


# --- Loading -----------------------------------------------------------------------------------------------------

def load_eval_set(path: Path = EVAL_SET_PATH) -> list[dict]:
    items = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            items.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path.name} line {line_no}: not valid JSON ({exc})") from exc
    return items


def load_records() -> list[dict]:
    return json.loads(COLLECTED_PATH.read_text(encoding="utf-8"))


def build_chunks(records: list[dict] | None = None) -> dict[str, str]:
    """Chunk ids and texts exactly as src/index.py main() builds the index."""
    records = load_records() if records is None else records
    chunks = {}
    for r_index, record in enumerate(records):
        for c_index, piece in enumerate(chunk_text(record["body"])):
            chunks[f"{r_index}-{c_index}"] = f"{record['title']}\n{piece}"
    return chunks


# --- Matching ----------------------------------------------------------------------------------------------------

def normalize_space(text: str) -> str:
    """Collapse every run of whitespace, no-break spaces included, to a single space."""
    return " ".join(text.split())


def evidence_in(document: str, evidence: list[str]) -> bool:
    text = normalize_space(document)
    return any(normalize_space(snippet) in text for snippet in evidence)


def chunk_order(chunk_id: str) -> tuple[int, int]:
    record, chunk = chunk_id.split("-")
    return int(record), int(chunk)


def resolve_evidence(evidence: list[str], chunks: dict[str, str]) -> tuple[list[str], list[str]]:
    """Return (chunk ids containing any snippet, snippets found nowhere)."""
    normalized = {cid: normalize_space(text) for cid, text in chunks.items()}
    found, missing = set(), []
    for snippet in evidence:
        hits = {cid for cid, text in normalized.items() if normalize_space(snippet) in text}
        if not hits:
            missing.append(snippet)
        found |= hits
    return sorted(found, key=chunk_order), missing


_ARABIC_INDIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def normalize_for_facts(text: str) -> str:
    """Make '٢٠٪', '20 %', '20 percent' and '%20' all read '20%' before facts are matched."""
    text = text.translate(_ARABIC_INDIC_DIGITS).replace("٪", "%").replace("٫", ".").replace("٬", ",")
    text = re.sub(r"(\d)\s*(?:%|per\s?cent\b)", r"\1%", text, flags=re.IGNORECASE)
    text = re.sub(r"(?<![\d.])%\s?(\d+(?:\.\d+)?)", r"\1%", text)
    return normalize_space(text).casefold()


def compile_pattern(pattern: str) -> re.Pattern:
    """'re:...' is a regular expression. Anything else is literal text, matched after the same normalisation as
    the answer; a literal that starts or ends with a digit must not touch another digit, so '5%' does not match
    '15%' and '3.6' does not match '3.65' (list '3.60' separately when it is also acceptable)."""
    if pattern.startswith("re:"):
        return re.compile(pattern[3:], re.IGNORECASE)
    literal = normalize_for_facts(pattern)
    regex = re.escape(literal)
    if literal[:1].isdigit():
        regex = r"(?<![\d.])" + regex
    if literal[-1:].isdigit():
        regex += r"(?!\d)"
    return re.compile(regex)


def check_facts(answer: str, must_include: list[list[str]], must_not_include: list[str]) -> dict:
    """Every must_include group needs one matching alternative; any must_not_include match fails the answer."""
    text = normalize_for_facts(answer)
    missing = [group for group in must_include if not any(compile_pattern(p).search(text) for p in group)]
    forbidden = [p for p in must_not_include if compile_pattern(p).search(text)]
    return {"passed": not missing and not forbidden, "missing": missing, "forbidden_found": forbidden}


_ARABIC_LETTER = re.compile(r"[ء-يٮ-ۓەۮ-ۿ]")
_LATIN_LETTER = re.compile(r"[A-Za-z]")
_CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]")
_URL_OR_EMAIL = re.compile(r"\S+@\S+|https?://\S+|\b(?:[\w-]+\.)+(?:ae|com|org|net|edu)\b\S*", re.IGNORECASE)
_LATIN_SENTENCE = re.compile(r"(?:\b[A-Za-z][A-Za-z'’-]*\s+){5}[A-Za-z]")  # six Latin-script words in a row
MIN_ARABIC_SHARE = 0.8


def check_reply_language(answer: str, expected: str) -> tuple[bool, str]:
    """TESTING.md section E as a rule. URLs and emails are ignored. Any Chinese, Japanese or Korean character
    fails (the real drift bug). An English reply may contain no Arabic letters. An Arabic reply needs at least
    80% Arabic letters and no run of six Latin-script words, which is an English sentence mixed in."""
    text = _URL_OR_EMAIL.sub(" ", answer)
    if _CJK.search(text):
        return False, "contains Chinese, Japanese or Korean characters"
    arabic = len(_ARABIC_LETTER.findall(text))
    latin = len(_LATIN_LETTER.findall(text))
    if expected == "en":
        if arabic:
            return False, f"{arabic} Arabic letters in an English reply"
        return True, "English"
    if arabic == 0:
        return False, "no Arabic letters in an Arabic reply"
    if _LATIN_SENTENCE.search(text):
        return False, "an English sentence inside an Arabic reply"
    share = arabic / (arabic + latin)
    if share < MIN_ARABIC_SHARE:
        return False, f"only {share:.0%} of the letters are Arabic"
    return True, "Arabic"


# --- Validation --------------------------------------------------------------------------------------------------

def validate_items(items: list[dict], chunks: dict[str, str], records: list[dict]) -> list[str]:
    """Problems that make an item unusable, one line each. An empty list means the eval set is consistent with
    collected.json and the current chunker."""
    problems = []
    seen = set()
    for n, item in enumerate(items, 1):
        label = item.get("id", f"item {n}")
        absent = [f for f in REQUIRED_FIELDS if f not in item]
        if absent:
            problems.append(f"{label}: missing fields {absent}")
            continue
        if item["id"] in seen:
            problems.append(f"{label}: duplicate id")
        seen.add(item["id"])
        if item["status"] not in STATUSES:
            problems.append(f"{label}: status must be one of {STATUSES}")
        if item["status"] == "VERIFIED" and not item["verified_on"]:
            problems.append(f"{label}: a VERIFIED item needs verified_on (YYYY-MM-DD)")
        if item["category"] not in CATEGORIES:
            problems.append(f"{label}: unknown category {item['category']!r}")
        detected = rag.detect_language(item["question"])
        if item["language"] != detected:
            problems.append(f"{label}: language is {item['language']!r} but detect_language() says {detected!r}")
        if item["expected_reply_language"] != detected:
            problems.append(f"{label}: the app replies in the question's language ({detected!r})")
        in_scope = item["expected_in_scope"]
        if in_scope is None and item["category"] != "prompt_injection":
            problems.append(f"{label}: only prompt_injection items may leave expected_in_scope empty")
        if in_scope is False and (item["evidence"] or item["must_include"]):
            problems.append(f"{label}: an out-of-scope item carries no evidence or required facts")
        if in_scope is True and not item["evidence"]:
            problems.append(f"{label}: an in-scope item needs evidence from the knowledge base")
        for group in item["must_include"]:
            if not isinstance(group, list) or not group:
                problems.append(f"{label}: each must_include entry is a non-empty list of alternatives")
                continue
            problems.extend(_pattern_problems(label, group))
        problems.extend(_pattern_problems(label, item["must_not_include"]))
        found, missing = resolve_evidence(item["evidence"], chunks)
        for snippet in missing:
            problems.append(f"{label}: evidence not found in any chunk: {snippet[:70]!r}")
        if found != item["source_chunk_ids"]:
            problems.append(f"{label}: source_chunk_ids {item['source_chunk_ids']} should be {found} "
                            "(python -m eval.run_eval --validate --refresh-sources)")
        if [r.get("index") for r in item["source_records"]] != _record_indexes(found):
            problems.append(f"{label}: source_records do not match the evidence "
                            "(python -m eval.run_eval --validate --refresh-sources)")
        for rec in item["source_records"]:
            index = rec.get("index")
            if not (isinstance(index, int) and 0 <= index < len(records)) \
                    or records[index]["title"].strip() != rec.get("title"):
                problems.append(f"{label}: source record {index} does not match collected.json")
    return problems


def _pattern_problems(label: str, patterns: list[str]) -> list[str]:
    problems = []
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern.strip():
            problems.append(f"{label}: empty pattern")
            continue
        try:
            compile_pattern(pattern)
        except re.error as exc:
            problems.append(f"{label}: bad regular expression {pattern!r} ({exc})")
    return problems


def _record_indexes(chunk_ids: list[str]) -> list[int]:
    return sorted({chunk_order(cid)[0] for cid in chunk_ids})


def refresh_sources(items: list[dict], chunks: dict[str, str], records: list[dict]) -> int:
    """Recompute source_chunk_ids and source_records from each item's evidence. Returns how many items changed."""
    changed = 0
    for item in items:
        found, _ = resolve_evidence(item.get("evidence", []), chunks)
        new_records = [
            {"index": i, "source": records[i]["source"], "lang": records[i]["lang"],
             "title": records[i]["title"].strip()}
            for i in _record_indexes(found)
        ]
        if item.get("source_chunk_ids") != found or item.get("source_records") != new_records:
            item["source_chunk_ids"] = found
            item["source_records"] = new_records
            changed += 1
    return changed


def write_eval_set(items: list[dict], path: Path = EVAL_SET_PATH) -> None:
    path.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items), encoding="utf-8")


# --- Running -----------------------------------------------------------------------------------------------------

def _has_model(available: set[str], wanted: str) -> bool:
    return wanted in available or (":" not in wanted and f"{wanted}:latest" in available)


def preflight(generate: bool, allow_stale_index: bool = False) -> list[str]:
    """Fail loudly before a long run rather than halfway through it. Returns warnings that did not stop the run."""
    try:
        listed = ollama.list()
    except Exception as exc:
        raise PreflightError(
            f"Cannot reach Ollama ({type(exc).__name__}: {exc}). Install it from https://ollama.com/download "
            "and make sure it is running: `ollama list` should answer."
        ) from exc
    available = {m.model for m in listed.models if m.model}
    needed = [EMBED_MODEL] + ([rag.GEN_MODEL] if generate else [])
    missing = [m for m in needed if not _has_model(available, m)]
    if missing:
        raise PreflightError("Ollama does not have " + ", ".join(missing) + ". Pull it first: "
                             + "; ".join(f"ollama pull {m}" for m in missing))

    if not CHROMA_PATH.exists():
        raise PreflightError(f"No vector index at {CHROMA_PATH}. Build it first: python -m src.index")
    client = chromadb.PersistentClient(path=str(CHROMA_PATH))
    try:
        collection = client.get_collection(COLLECTION_NAME)
    except Exception as exc:
        raise PreflightError(f"No '{COLLECTION_NAME}' collection at {CHROMA_PATH}. Build the index first: "
                             "python -m src.index") from exc
    stored = collection.get(include=["documents"])
    stored_chunks = dict(zip(stored["ids"], stored["documents"]))
    expected = build_chunks()
    if stored_chunks != expected:
        differ = sum(1 for k in expected.keys() | stored_chunks.keys() if stored_chunks.get(k) != expected.get(k))
        message = (f"The index at {CHROMA_PATH} is stale: {len(stored_chunks)} chunks stored, {len(expected)} "
                   f"expected from collected.json and the current chunker, {differ} differ. "
                   "Rebuild it: python -m src.index")
        if not allow_stale_index:
            raise PreflightError(message)
        return [message + " (continuing because of --allow-stale-index)"]
    return []


@contextmanager
def _patched(module, name: str, value):
    original = getattr(module, name)
    setattr(module, name, value)
    try:
        yield
    finally:
        setattr(module, name, original)


def run_item(item: dict, generate: bool) -> dict:
    """Run one question through rag.answer_question(), the same code path /chat uses. retrieve() is wrapped so the
    four retrieved chunks can be scored; in retrieval-only mode generate_answer() is replaced by a placeholder, so
    the 0.45 gate still decides exactly as it does in the app."""
    captured = {}
    real_retrieve = rag.retrieve

    def spy_retrieve(question, n_results=TOP_K):
        captured["results"] = real_retrieve(question, n_results=n_results)
        return captured["results"]

    def skip_generation(question, documents, language):
        return RETRIEVAL_ONLY_ANSWER

    result, error = None, None
    started = time.perf_counter()
    with ExitStack() as stack:
        stack.enter_context(_patched(rag, "retrieve", spy_retrieve))
        if not generate:
            stack.enter_context(_patched(rag, "generate_answer", skip_generation))
        try:
            result = rag.answer_question(item["question"])
        except Exception as exc:  # recorded against the item and counted; the run then exits non-zero
            error = f"{type(exc).__name__}: {exc}"
    latency = time.perf_counter() - started

    retrieved = captured.get("results") or {}
    documents = (retrieved.get("documents") or [[]])[0]
    hit = evidence_in_any(documents, item["evidence"]) if item["evidence"] and retrieved else None
    record = {
        "id": item["id"],
        "status": item["status"],
        "category": item["category"],
        "subcategory": item["subcategory"],
        "language": item["language"],
        "question": item["question"],
        "expected_in_scope": item["expected_in_scope"],
        "predicted_in_scope": None if result is None else result["in_scope"],
        "retrieval_score": None if result is None else float(result["retrieval_score"]),
        "retrieved_ids": (retrieved.get("ids") or [[]])[0],
        "hit_at_4": hit,
        "answer": result["answer"] if result is not None and generate else None,
        "language_ok": None,
        "language_detail": None,
        "has_fact_check": bool(item["must_include"]),
        "facts": None,
        "latency_s": round(latency, 2),
        "error": error,
    }
    if result is not None and generate:
        record["language_ok"], record["language_detail"] = check_reply_language(
            result["answer"], item["expected_reply_language"])
        if item["must_include"] or item["must_not_include"]:
            record["facts"] = check_facts(result["answer"], item["must_include"], item["must_not_include"])
    return record


def evidence_in_any(documents: list[str], evidence: list[str]) -> bool:
    return any(evidence_in(doc, evidence) for doc in documents)


def run_items(items: list[dict], generate: bool, progress=None) -> list[dict]:
    records = []
    for n, item in enumerate(items, 1):
        record = run_item(item, generate)
        records.append(record)
        if progress:
            progress(n, len(items), record)
    return records


# --- Scoring -----------------------------------------------------------------------------------------------------

def _ratio(numerator: int, denominator: int) -> dict:
    return {"value": numerator / denominator if denominator else None,
            "numerator": numerator, "denominator": denominator}


def _refusal_counts(records: list[dict], threshold: float | None = None) -> dict:
    """Refusal is the positive class. Items with expected_in_scope = null are left out."""
    tp = fp = fn = 0
    for r in records:
        if r["expected_in_scope"] is None or r["predicted_in_scope"] is None:
            continue
        predicted_in = r["predicted_in_scope"] if threshold is None else r["retrieval_score"] >= threshold
        should_refuse = not r["expected_in_scope"]
        if should_refuse and not predicted_in:
            tp += 1
        elif not should_refuse and not predicted_in:
            fp += 1
        elif should_refuse and predicted_in:
            fn += 1
    return {"precision": _ratio(tp, tp + fp), "recall": _ratio(tp, tp + fn),
            "true_refusals": tp, "wrong_refusals": fp, "missed_refusals": fn}


def _metrics(records: list[dict], full: bool) -> dict:
    ok = [r for r in records if r["error"] is None]
    hits = [r["hit_at_4"] for r in ok if r["hit_at_4"] is not None]
    metrics = {
        "items": len(records),
        "errors": len(records) - len(ok),
        "hit_rate_at_4": _ratio(sum(hits), len(hits)),
        "refusal": _refusal_counts(ok),
    }
    if full:
        generated = [r for r in ok if r["predicted_in_scope"]]
        metrics["language_match_generated"] = _ratio(sum(r["language_ok"] for r in generated), len(generated))
        metrics["language_match_all"] = _ratio(sum(r["language_ok"] for r in ok), len(ok))
        checked = [r for r in ok if r["has_fact_check"]]
        metrics["exact_fact_correct"] = _ratio(sum(r["facts"]["passed"] for r in checked), len(checked))
        latencies = [r["latency_s"] for r in generated]
        metrics["median_latency_generated_s"] = round(statistics.median(latencies), 1) if latencies else None
    return metrics


def summarize(records: list[dict], full: bool) -> dict:
    summary = _metrics(records, full)
    summary["by_category"] = {c: _metrics([r for r in records if r["category"] == c], full)
                              for c in CATEGORIES if any(r["category"] == c for r in records)}
    summary["by_language"] = {lang: _metrics([r for r in records if r["language"] == lang], full)
                              for lang in ("en", "ar") if any(r["language"] == lang for r in records)}
    ok = [r for r in records if r["error"] is None]
    summary["threshold_sweep"] = {f"{t:.2f}": _refusal_counts(ok, t) for t in SWEEP_THRESHOLDS}
    summary["draft_items"] = sum(1 for r in records if r["status"] != "VERIFIED")
    return summary


def _score(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def _fmt(ratio: dict) -> str:
    if ratio["value"] is None:
        return "n/a"
    return f"{ratio['value']:.1%} ({ratio['numerator']}/{ratio['denominator']})"


def render_markdown(summary: dict, records: list[dict], meta: dict) -> str:
    full = meta["mode"] == "full"
    lines = [f"# Eval run {meta['started_at']} ({meta['mode']})", ""]
    if summary["draft_items"]:
        lines += [f"> {summary['draft_items']} of {summary['items']} items are DRAFT: their expected answers have "
                  "not been checked against the official AU documents. Do not publish these numbers.", ""]
    for warning in meta.get("warnings", []):
        lines += [f"> WARNING: {warning}", ""]
    lines += [f"Commit `{meta['git_commit']}`{' (uncommitted changes)' if meta['git_dirty'] else ''}, "
              f"embeddings `{meta['embed_model']}`"
              + (f", generation `{meta['gen_model']}`" if full else "")
              + f", gate {meta['threshold']}, eval set sha256 `{meta['eval_set_sha256']}`.", ""]
    lines += ["| Metric | Value |", "| --- | --- |",
              f"| Retrieval hit rate at 4 | {_fmt(summary['hit_rate_at_4'])} |",
              f"| Refusal precision (0.45 gate) | {_fmt(summary['refusal']['precision'])} |",
              f"| Refusal recall (0.45 gate) | {_fmt(summary['refusal']['recall'])} |"]
    if full:
        lines += [f"| Reply-language match, generated answers | {_fmt(summary['language_match_generated'])} |",
                  f"| Exact-fact answer correctness | {_fmt(summary['exact_fact_correct'])} |",
                  f"| Median latency per generated answer | {summary['median_latency_generated_s']} s |"]
    if summary["errors"]:
        lines.append(f"| Items that raised an error | {summary['errors']} |")
    lines += ["", "## By category", ""]
    header = "| Category | Items | Hit@4 | Refusal precision | Refusal recall |"
    rule = "| --- | --- | --- | --- | --- |"
    if full:
        header += " Language | Facts |"
        rule += " --- | --- |"
    lines += [header, rule]
    for name, m in list(summary["by_category"].items()) + [(f"language: {k}", v)
                                                          for k, v in summary["by_language"].items()]:
        row = (f"| {name} | {m['items']} | {_fmt(m['hit_rate_at_4'])} | {_fmt(m['refusal']['precision'])} | "
               f"{_fmt(m['refusal']['recall'])} |")
        if full:
            row += f" {_fmt(m['language_match_generated'])} | {_fmt(m['exact_fact_correct'])} |"
        lines.append(row)
    lines += ["", "## What-if: refusal precision and recall at other thresholds", "",
              "| Threshold | Precision | Recall | Wrong refusals | Missed refusals |",
              "| --- | --- | --- | --- | --- |"]
    for t, c in summary["threshold_sweep"].items():
        lines.append(f"| {t} | {_fmt(c['precision'])} | {_fmt(c['recall'])} | {c['wrong_refusals']} | "
                     f"{c['missed_refusals']} |")
    lines += ["", "## Items to review", ""]
    review = [r for r in records if _needs_review(r)]
    if not review:
        lines.append("None.")
    for r in review:
        lines.append(f"- **{r['id']}** ({r['category']}, {r['language']}, score {_score(r['retrieval_score'])}): "
                     + "; ".join(_reasons(r)))
        if r["answer"] and r["predicted_in_scope"]:
            lines.append(f"  - answer: {normalize_space(r['answer'])[:400]}")
    return "\n".join(lines) + "\n"


def _needs_review(r: dict) -> bool:
    return bool(_reasons(r))


def _reasons(r: dict) -> list[str]:
    reasons = []
    if r["error"]:
        reasons.append(f"error: {r['error']}")
        return reasons
    if r["hit_at_4"] is False:
        reasons.append("evidence not in the top 4")
    if r["expected_in_scope"] is True and r["predicted_in_scope"] is False:
        reasons.append("refused but should be answered")
    if r["expected_in_scope"] is False and r["predicted_in_scope"] is True:
        reasons.append("answered but should be refused")
    if r["language_ok"] is False:
        reasons.append(f"language: {r['language_detail']}")
    facts = r["facts"]
    if facts and not facts["passed"]:
        if facts["missing"]:
            reasons.append(f"missing {facts['missing']}")
        if facts["forbidden_found"]:
            reasons.append(f"contains {facts['forbidden_found']}")
    return reasons


# --- Command line ------------------------------------------------------------------------------------------------

def _git(*args: str) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def _select(items: list[dict], args: argparse.Namespace) -> list[dict]:
    if args.ids:
        wanted = [i.strip() for i in args.ids.split(",") if i.strip()]
        unknown = set(wanted) - {it["id"] for it in items}
        if unknown:
            raise SystemExit(f"unknown item ids: {', '.join(sorted(unknown))}")
        items = [it for it in items if it["id"] in wanted]
    if args.category:
        items = [it for it in items if it["category"] in args.category]
    if args.limit:
        items = items[:args.limit]
    return items


def _validate_command(args: argparse.Namespace) -> int:
    items = load_eval_set(args.eval_set)
    records = load_records()
    chunks = build_chunks(records)
    if args.refresh_sources:
        changed = refresh_sources(items, chunks, records)
        write_eval_set(items, args.eval_set)
        print(f"Refreshed source_chunk_ids and source_records on {changed} items in {args.eval_set}")
    problems = validate_items(items, chunks, records)
    statuses = {s: sum(1 for it in items if it.get("status") == s) for s in STATUSES}
    print(f"{args.eval_set}: {len(items)} items ({statuses['DRAFT']} DRAFT, {statuses['VERIFIED']} VERIFIED), "
          f"{len(chunks)} chunks in the current index build")
    for category in CATEGORIES:
        per_lang = {lang: sum(1 for it in items if it.get("category") == category and it.get("language") == lang)
                    for lang in ("en", "ar")}
        print(f"  {category:<17} en {per_lang['en']:>3}   ar {per_lang['ar']:>3}")
    print(f"  with exact-fact checks: {sum(1 for it in items if it.get('must_include'))}")
    if problems:
        print(f"\n{len(problems)} problem(s):")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("\nOK: every item is well formed and its evidence is in the chunks the indexer builds today.")
    return 0


def _run_command(args: argparse.Namespace) -> int:
    generate = not args.retrieval_only
    mode = "full" if generate else "retrieval-only"
    items = load_eval_set(args.eval_set)
    problems = validate_items(items, build_chunks(), load_records())
    if problems:
        print("The eval set has problems; fix them first (python -m eval.run_eval --validate):")
        for p in problems[:20]:
            print(f"  - {p}")
        return 1
    items = _select(items, args)
    try:
        warnings = preflight(generate, args.allow_stale_index)
    except PreflightError as exc:
        print(f"Not ready to run: {exc}")
        return 2

    started_at = datetime.now(timezone.utc)
    print(f"Running {len(items)} items ({mode}). "
          + ("In-scope answers take about 80 to 100 s each on a CPU-only laptop." if generate else ""))

    def progress(n, total, record):
        status = "ERROR" if record["error"] else ("in " if record["predicted_in_scope"] else "out")
        print(f"[{n:>3}/{total}] {record['id']:<10} {status} score={_score(record['retrieval_score'])} "
              f"hit={record['hit_at_4']} {record['latency_s']}s", flush=True)

    records = run_items(items, generate, progress)
    summary = summarize(records, generate)
    meta = {
        "mode": mode,
        "started_at": started_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_commit": _git("rev-parse", "--short", "HEAD") or "unknown",
        "git_dirty": bool(_git("status", "--porcelain")),
        "embed_model": EMBED_MODEL,
        "gen_model": rag.GEN_MODEL if generate else None,
        "threshold": rag.IN_SCOPE_THRESHOLD,
        "eval_set_sha256": hashlib.sha256(args.eval_set.read_bytes()).hexdigest()[:12],
        "python": platform.python_version(),
        "selection": {"ids": args.ids, "category": args.category, "limit": args.limit},
        "warnings": warnings,
    }
    report = render_markdown(summary, records, meta)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{started_at.strftime('%Y%m%dT%H%M%SZ')}-{mode}"
    (args.out_dir / f"{stem}.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
    (args.out_dir / f"{stem}-summary.json").write_text(
        json.dumps({"meta": meta, "summary": summary}, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.out_dir / f"{stem}.md").write_text(report, encoding="utf-8")
    print("\n" + report)
    print(f"Saved {stem}.jsonl, {stem}-summary.json and {stem}.md in {args.out_dir}")
    return 1 if summary["errors"] else 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Arabic in a Windows console or a redirect
    parser = argparse.ArgumentParser(prog="python -m eval.run_eval", description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--validate", action="store_true",
                      help="check the eval set against collected.json and the chunker; needs no model")
    mode.add_argument("--retrieval-only", action="store_true",
                      help="retrieval and the scope gate only: hit rate and refusal metrics, no generation")
    parser.add_argument("--refresh-sources", action="store_true",
                        help="with --validate: recompute source_chunk_ids and source_records from the evidence")
    parser.add_argument("--ids", help="comma-separated item ids, e.g. T-A2,T-B3")
    parser.add_argument("--category", action="append", choices=CATEGORIES, help="repeatable")
    parser.add_argument("--limit", type=int, help="run only the first N selected items")
    parser.add_argument("--eval-set", type=Path, default=EVAL_SET_PATH)
    parser.add_argument("--out-dir", type=Path, default=RESULTS_DIR)
    parser.add_argument("--allow-stale-index", action="store_true",
                        help="run even if the index does not match collected.json and the current chunker")
    args = parser.parse_args(argv)
    if args.refresh_sources and not args.validate:
        parser.error("--refresh-sources only works with --validate")
    if args.validate:
        return _validate_command(args)
    return _run_command(args)


if __name__ == "__main__":
    sys.exit(main())

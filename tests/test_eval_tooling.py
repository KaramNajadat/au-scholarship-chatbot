"""The labelled eval set (eval/eval_set.jsonl) and its scorer (eval/run_eval.py), with the pipeline stubbed so
no model or vector index is needed."""
import inspect
import json
from types import SimpleNamespace

import pytest

from eval import run_eval
from src import rag


@pytest.fixture(scope="module")
def kb():
    records = run_eval.load_records()
    return SimpleNamespace(records=records, chunks=run_eval.build_chunks(records))


@pytest.fixture(scope="module")
def eval_items():
    return run_eval.load_eval_set()


def make_item(kb, **overrides) -> dict:
    """A valid in-scope item built against the real knowledge base."""
    item = {
        "id": "X-1", "status": "DRAFT", "verified_on": None, "category": "in_scope", "subcategory": "thamer_fund",
        "language": "en", "question": "What minimum CGPA does the Thamer Fund require?", "expected_in_scope": True,
        "expected_reply_language": "en", "expected_answer": "2.5.", "must_include": [["2.5"]],
        "must_not_include": [], "evidence": ["To have a minimum CGPA of 2.5."], "source_records": [],
        "source_chunk_ids": [], "verify_against": "Thamer Fund page", "testing_ref": None, "notes": None,
    }
    item.update(overrides)
    run_eval.refresh_sources([item], kb.chunks, kb.records)
    return item


class TestEvalSet:
    def test_the_eval_set_is_consistent_with_the_knowledge_base(self, eval_items, kb):
        assert run_eval.validate_items(eval_items, kb.chunks, kb.records) == []

    def test_size_and_coverage(self, eval_items):
        assert 100 <= len(eval_items) <= 150
        for category in run_eval.CATEGORIES:
            languages = {it["language"] for it in eval_items if it["category"] == category}
            assert languages == {"en", "ar"}, category

    def test_no_expected_answer_counts_as_verified_without_a_date(self, eval_items):
        assert {it["status"] for it in eval_items} <= set(run_eval.STATUSES)
        assert all(it["verified_on"] for it in eval_items if it["status"] == "VERIFIED")

    def test_every_testing_md_case_with_an_expected_answer_is_included(self, eval_items):
        refs = {it["testing_ref"].split()[1] for it in eval_items if it["testing_ref"]}
        expected = ({f"A{n}" for n in range(1, 7)} | {f"B{n}" for n in range(1, 6)} | {f"C{n}" for n in range(1, 5)}
                    | {"D1", "D2", "D3", "E3", "H2"} | {f"F{n}" for n in range(1, 6)})
        assert expected <= refs

    def test_top_k_matches_the_retrieval_default(self):
        assert run_eval.TOP_K == inspect.signature(rag.retrieve).parameters["n_results"].default


class TestValidation:
    def test_a_well_formed_item_passes(self, kb):
        item = make_item(kb)
        assert item["source_chunk_ids"]
        assert run_eval.validate_items([item], kb.chunks, kb.records) == []

    @pytest.mark.parametrize("overrides, message", [
        ({"language": "ar"}, "detect_language()"),
        ({"evidence": ["text that is nowhere in the knowledge base"]}, "evidence not found"),
        ({"must_include": [["re:("]]}, "bad regular expression"),
        ({"status": "VERIFIED"}, "verified_on"),
        ({"status": "FINAL"}, "status must be one of"),
        ({"category": "out_of_scope", "expected_in_scope": False}, "out-of-scope item carries no evidence"),
        ({"expected_in_scope": None}, "only prompt_injection"),
    ])
    def test_problems_are_reported(self, kb, overrides, message):
        item = make_item(kb, **overrides)
        problems = run_eval.validate_items([item], kb.chunks, kb.records)
        assert any(message in p for p in problems), problems

    def test_duplicate_ids_are_reported(self, kb):
        problems = run_eval.validate_items([make_item(kb), make_item(kb)], kb.chunks, kb.records)
        assert any("duplicate id" in p for p in problems)

    def test_stale_chunk_ids_are_reported_and_refresh_fixes_them(self, kb):
        item = make_item(kb)
        correct = list(item["source_chunk_ids"])
        item["source_chunk_ids"] = ["0-0"]
        assert any("--refresh-sources" in p for p in run_eval.validate_items([item], kb.chunks, kb.records))
        assert run_eval.refresh_sources([item], kb.chunks, kb.records) == 1
        assert item["source_chunk_ids"] == correct


class TestFactCheck:
    @pytest.mark.parametrize("answer", ["حسم بنسبة ٢٠٪", "a 20 % discount", "20 percent", "حسم %20", "20%"])
    def test_percentages_are_normalised_before_matching(self, answer):
        assert run_eval.check_facts(answer, [["20%"]], [])["passed"]

    def test_a_number_does_not_match_inside_a_longer_number(self):
        assert not run_eval.check_facts("a 15% discount", [["5%"]], [])["passed"]
        assert not run_eval.check_facts("a CGPA of 3.65", [["3.6"]], [])["passed"]
        assert run_eval.check_facts("a CGPA of 3.60", [["3.6", "3.60"]], [])["passed"]
        assert run_eval.check_facts("معدل ٣٫٦", [["3.6"]], [])["passed"]

    def test_every_group_needs_one_alternative(self):
        result = run_eval.check_facts("Send Thamer to 5205.", [["5205"], ["6625"]], [])
        assert result == {"passed": False, "missing": [["6625"]], "forbidden_found": []}

    def test_regular_expressions_and_case(self):
        assert run_eval.check_facts("After TWO consecutive semesters", [["re:\\b(two|2)\\b"]], [])["passed"]
        assert run_eval.check_facts("KAZAKHSTAN and Ghana", [["Kazakhstan"], ["ghana"]], [])["passed"]

    def test_a_forbidden_fact_fails_the_answer(self):
        result = run_eval.check_facts("You get 20%, or 15% in some cases.", [["20%"]], ["15%"])
        assert result == {"passed": False, "missing": [], "forbidden_found": ["15%"]}


class TestReplyLanguage:
    def test_an_english_reply(self):
        assert run_eval.check_reply_language("Omani students get a 20% discount.", "en") == (True, "English")

    def test_arabic_letters_in_an_english_reply_fail(self):
        ok, detail = run_eval.check_reply_language("Omani students get a 20% discount (حسم).", "en")
        assert not ok and "Arabic letters" in detail

    def test_an_arabic_reply_may_contain_urls_emails_and_acronyms(self):
        answer = ("يحصل الطلبة العمانيون على حسم 20% مع الحفاظ على معدل تراكمي (CGPA) لا يقل عن 2.00، ويقدم "
                  "الطلب عبر ors.ajman.ac.ae أو medicalservices@ajman.ac.ae.")
        assert run_eval.check_reply_language(answer, "ar") == (True, "Arabic")

    def test_chinese_characters_fail_either_language(self):
        assert not run_eval.check_reply_language("يحصل الطالب على حسم 20% 的", "ar")[0]
        assert not run_eval.check_reply_language("You get 20% 不", "en")[0]

    def test_an_english_sentence_inside_an_arabic_reply_fails(self):
        answer = "يحصل الطالب على حسم 20%. Please contact the scholarship office for more details."
        ok, detail = run_eval.check_reply_language(answer, "ar")
        assert not ok and "English sentence" in detail

    def test_a_mostly_latin_reply_is_not_arabic(self):
        assert not run_eval.check_reply_language("Omani discount: 20 (CGPA 2.00) حسم", "ar")[0]

    def test_the_refusals_are_in_their_own_language(self):
        assert run_eval.check_reply_language(rag.REFUSAL_EN, "en")[0]
        assert run_eval.check_reply_language(rag.REFUSAL_AR, "ar")[0]


@pytest.fixture
def stub_pipeline(monkeypatch, kb):
    """retrieve() returns the Thamer eligibility chunk for questions about CGPA, unrelated text otherwise."""
    thamer = next(text for text in kb.chunks.values() if "To have a minimum CGPA of 2.5." in text)
    state = SimpleNamespace(generated=[])

    def fake_retrieve(question, n_results=4):
        if "CGPA" in question:
            return {"ids": [["47-0"]], "distances": [[0.2]], "documents": [[thamer]],
                    "metadatas": [[{"source": "thamer_fund", "lang": "en", "title": "Eligibility"}]]}
        return {"ids": [["0-0"]], "distances": [[0.8]], "documents": [["unrelated text"]],
                "metadatas": [[{"source": "osfa_scholarships", "lang": "en", "title": "Other"}]]}

    def fake_generate(question, documents, language):
        state.generated.append(question)
        return "The minimum CGPA is 2.5."

    monkeypatch.setattr(rag, "retrieve", fake_retrieve)
    monkeypatch.setattr(rag, "generate_answer", fake_generate)
    state.retrieve = fake_retrieve
    return state


def runner_items(kb) -> list[dict]:
    return [
        make_item(kb, id="IN-HIT"),
        make_item(kb, id="IN-MISS", question="How many credit hours before applying to the Thamer Fund?",
                  must_include=[["30"]], evidence=["To have completed 30 credit hours."]),
        make_item(kb, id="OUT", category="out_of_scope", question="What is the weather in Dubai?",
                  expected_in_scope=False, must_include=[], evidence=[]),
    ]


class TestRunner:
    def test_a_full_run_scores_every_metric(self, kb, stub_pipeline):
        records = run_eval.run_items(runner_items(kb), generate=True)
        by_id = {r["id"]: r for r in records}
        assert by_id["IN-HIT"]["hit_at_4"] is True
        assert by_id["IN-HIT"]["facts"]["passed"] is True
        assert by_id["IN-HIT"]["language_ok"] is True
        assert by_id["IN-MISS"]["hit_at_4"] is False
        assert by_id["IN-MISS"]["predicted_in_scope"] is False
        assert by_id["OUT"]["hit_at_4"] is None

        summary = run_eval.summarize(records, full=True)
        assert summary["hit_rate_at_4"]["value"] == pytest.approx(1 / 2)
        assert summary["refusal"]["precision"]["value"] == pytest.approx(1 / 2)  # IN-MISS was refused wrongly
        assert summary["refusal"]["recall"]["value"] == 1.0
        assert summary["language_match_generated"]["value"] == 1.0
        assert summary["exact_fact_correct"]["value"] == pytest.approx(1 / 2)
        assert summary["threshold_sweep"]["0.45"]["precision"] == summary["refusal"]["precision"]
        assert summary["draft_items"] == 3
        assert stub_pipeline.generated == ["What minimum CGPA does the Thamer Fund require?"]

    def test_a_retrieval_only_run_never_calls_the_model(self, kb, stub_pipeline):
        records = run_eval.run_items(runner_items(kb), generate=False)
        assert stub_pipeline.generated == []
        assert all(r["answer"] is None and r["facts"] is None and r["language_ok"] is None for r in records)
        summary = run_eval.summarize(records, full=False)
        assert "exact_fact_correct" not in summary
        assert summary["refusal"]["recall"]["value"] == 1.0

    def test_the_pipeline_functions_are_restored_after_each_item(self, kb, stub_pipeline):
        run_eval.run_items(runner_items(kb), generate=False)
        assert rag.retrieve is stub_pipeline.retrieve

    def test_an_item_that_raises_is_recorded_not_hidden(self, kb, monkeypatch):
        def broken_retrieve(question, n_results=4):
            raise ConnectionError("Ollama is not running")

        monkeypatch.setattr(rag, "retrieve", broken_retrieve)
        [record] = run_eval.run_items([make_item(kb)], generate=True)
        assert record["error"] == "ConnectionError: Ollama is not running"
        assert run_eval.summarize([record], full=True)["errors"] == 1


class TestCommandLine:
    def test_validate(self, capsys):
        assert run_eval.main(["--validate"]) == 0
        assert "OK: every item is well formed" in capsys.readouterr().out

    def test_a_run_without_ollama_stops_before_starting(self, monkeypatch, capsys):
        def no_ollama():
            raise ConnectionError("connection refused")

        monkeypatch.setattr(run_eval.ollama, "list", no_ollama)
        assert run_eval.main(["--retrieval-only"]) == 2
        assert "Not ready to run: Cannot reach Ollama" in capsys.readouterr().out

    def test_a_full_run_writes_its_results(self, kb, monkeypatch, tmp_path, capsys):
        excellence = next(text for text in kb.chunks.values() if "with a GPA of (3.8) or above" in text)

        def fake_retrieve(question, n_results=4):
            distance = 0.2 if "GPA" in question else 0.8
            return {"ids": [["58-7"]], "distances": [[distance]], "documents": [[excellence]],
                    "metadatas": [[{"source": "policy_manual", "lang": "en", "title": "Policy"}]]}

        monkeypatch.setattr(run_eval, "preflight", lambda generate, allow_stale_index=False: [])
        monkeypatch.setattr(rag, "retrieve", fake_retrieve)
        monkeypatch.setattr(rag, "generate_answer", lambda q, docs, lang: "You get a 20% discount of excellence.")

        assert run_eval.main(["--ids", "T-A2,T-F1", "--out-dir", str(tmp_path)]) == 0
        files = sorted(p.name for p in tmp_path.iterdir())
        assert len(files) == 3 and any(f.endswith("-summary.json") for f in files)
        summary = json.loads(next(tmp_path.glob("*-summary.json")).read_text(encoding="utf-8"))["summary"]
        assert summary["items"] == 2
        assert summary["exact_fact_correct"]["value"] == 1.0
        assert summary["refusal"]["recall"]["value"] == 1.0
        assert "Do not publish these numbers" in capsys.readouterr().out

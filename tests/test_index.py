"""The structure-aware chunker in src/index.py, and index.main() with Chroma and Ollama replaced by fakes."""
import json
from types import SimpleNamespace

import pytest

from eval.run_eval import build_chunks, load_records, normalize_space
from src import index
from src.index import MAX_SECTION, MIN_TAIL, chunk_text, split_article, split_on_lines, with_heading

LINE = 100  # every generated test line is 99 characters plus its newline


def make_lines(n: int, prefix: str = "line") -> list[str]:
    return [f"{prefix} {i:04d} ".ljust(LINE - 1, "x") for i in range(n)]


class TestSplitOnLines:
    def test_text_within_the_limit_is_one_chunk(self):
        text = "1. Short rule\nApplies to everyone."
        assert split_on_lines(text) == [text]

    def test_long_text_splits_between_whole_lines_and_loses_nothing(self):
        text = "\n".join(make_lines(60))
        chunks = split_on_lines(text)
        assert len(chunks) > 1
        assert "\n".join(chunks) == text
        whole_lines = set(text.split("\n"))
        for chunk in chunks:
            assert set(chunk.split("\n")) <= whole_lines
        assert all(len(c) <= MAX_SECTION for c in chunks[:-1])
        assert len(chunks[-1]) <= MAX_SECTION + MIN_TAIL

    def test_a_line_longer_than_the_limit_stays_whole(self):
        long_line = "y" * (MAX_SECTION + 500)
        text = "\n".join(["intro line", long_line, "closing line " + "z" * MIN_TAIL])
        chunks = split_on_lines(text)
        assert long_line in chunks
        assert "\n".join(chunks) == text

    def test_a_short_tail_joins_the_previous_chunk(self):
        per_chunk = (MAX_SECTION + 1) // LINE  # whole lines that fit in one chunk
        short_tail = MIN_TAIL // LINE  # this many lines stay under MIN_TAIL
        text = "\n".join(make_lines(per_chunk + short_tail))
        assert split_on_lines(text) == [text]

    def test_a_tail_of_min_tail_or_more_is_its_own_chunk(self):
        per_chunk = (MAX_SECTION + 1) // LINE
        tail = MIN_TAIL // LINE + 1
        lines = make_lines(per_chunk + tail)
        chunks = split_on_lines("\n".join(lines))
        assert chunks == ["\n".join(lines[:per_chunk]), "\n".join(lines[per_chunk:])]


class TestWithHeading:
    def test_prepends_the_article_heading(self):
        assert with_heading("2. Second clause", "Article 8  Discounts") == "Article 8  Discounts\n2. Second clause"

    def test_does_not_repeat_a_heading_already_there(self):
        piece = "Article 8  Discounts\n1. First clause"
        assert with_heading(piece, "Article 8  Discounts") == piece

    def test_strips_surrounding_whitespace(self):
        assert with_heading("\n  3. Third clause  \n", "Article 8") == "Article 8\n3. Third clause"


def oversized_article(clauses: int = 5, clause_len: int = 700) -> tuple[str, str]:
    heading = "Article 8  Discounts for Ajman University Employees"
    body = "".join(f"\n{n}. " + f"clause {n} text ".ljust(clause_len, "w") for n in range(1, clauses + 1))
    return heading + body, heading


class TestSplitArticle:
    def test_every_piece_keeps_the_heading_and_no_clause_is_cut(self):
        section, heading = oversized_article()
        pieces = split_article(section, heading)
        assert len(pieces) > 1
        assert all(p.startswith(heading + "\n") for p in pieces)
        for n in range(1, 6):
            clause = f"{n}. " + f"clause {n} text ".ljust(700, "w")
            assert sum(clause in p for p in pieces) == 1


class TestChunkText:
    def test_text_without_articles_is_split_on_lines(self):
        text = "\n".join(make_lines(30))
        assert chunk_text(text) == split_on_lines(text)

    def test_a_single_article_falls_back_to_line_splitting(self):
        text = "Article 4  Discount of Excellence\n" + "\n".join(make_lines(30))
        assert chunk_text(text) == split_on_lines(text)

    def test_each_short_article_is_its_own_chunk_and_the_preamble_is_kept(self):
        text = ("POLICY HEADER\nIntro text\n"
                "Article 1  General Definitions\n1. University: Ajman University.\n"
                "Article 2  General Provisions\n1. Tuition and laboratory fees only.\n")
        assert chunk_text(text) == [
            "POLICY HEADER\nIntro text",
            "Article 1  General Definitions\n1. University: Ajman University.",
            "Article 2  General Provisions\n1. Tuition and laboratory fees only.",
        ]

    def test_an_oversized_article_is_split_on_clauses_under_its_heading(self):
        big, heading = oversized_article()
        text = "Article 7  Short\n1. One clause.\n" + big
        chunks = chunk_text(text)
        assert chunks[0] == "Article 7  Short\n1. One clause."
        assert len(chunks) > 2
        assert all(c.startswith(heading) for c in chunks[1:])


# --- The real knowledge base (data/raw/collected.json) -------------------------------------------------------

@pytest.fixture(scope="module")
def kb_chunks() -> dict[str, str]:
    return build_chunks()


def chunks_with(kb_chunks: dict[str, str], text: str) -> list[str]:
    return [cid for cid, chunk in kb_chunks.items() if text in normalize_space(chunk)]


def test_the_knowledge_base_builds_101_chunks(kb_chunks):
    assert len(kb_chunks) == 101  # README: 59 records, 98,753 characters, indexed into 101 chunks


def test_the_knowledge_base_has_59_records_and_98753_characters():
    records = load_records()
    assert len(records) == 59
    total_chars = sum(len(r["body"]) for r in records)
    assert total_chars == 98753


def test_both_discount_of_excellence_cohorts_share_one_chunk(kb_chunks):
    """The fix in 'Keep scholarship rules attached to the students they apply to': Article 4's two enrolment
    groups reach the model together, so a GPA can be matched to the right group's tiers."""
    [chunk_id] = chunks_with(kb_chunks, "enrolled before the academic year 2020-2021")
    chunk = normalize_space(kb_chunks[chunk_id])
    assert "with a GPA between (3.6) and (3.79)" in chunk  # the 2020-2021 onward tiers
    assert "with a GPA of (4.00)" in chunk


def test_the_dentistry_alumni_exception_sits_with_the_general_alumni_scale(kb_chunks):
    assert chunks_with(kb_chunks, "50% discount for a CGPA of (4.00)") == \
        chunks_with(kb_chunks, "30% discount for a CGPA of (3.60 – 4.00)")


def test_the_employee_discount_clauses_stay_in_one_chunk(kb_chunks):
    """Article 8 clauses 1 to 3.5: who may apply, the staff member's own rates, the children table and the
    sibling/spouse rate. ISSUES.md 7 found the table flattened by PDF extraction, not split by the chunker."""
    found = {chunks_with(kb_chunks, text)[0] for text in (
        "A resident faculty member may apply",
        "eligible for a 75% discount at any college except the College of Medicine",
        "First 75% 100% Second & above 45% 75%",
        "A 25% discount is awarded to siblings or spouses",
    )}
    assert len(found) == 1


def test_every_policy_chunk_after_the_preamble_starts_with_its_article(kb_chunks):
    policy = [cid for cid in kb_chunks if cid.startswith("58-")]
    assert len(policy) > 20
    for cid in policy[1:]:
        _, piece = kb_chunks[cid].split("\n", 1)
        assert piece.lstrip().startswith("Article"), cid


# --- index.main() -----------------------------------------------------------------------------------------------

def test_main_rebuilds_the_collection_with_every_chunk(monkeypatch, capsys):
    seen = {"deleted": []}

    class FakeCollection:
        def add(self, **kwargs):
            seen["add"] = kwargs

    class FakeClient:
        def __init__(self, path):
            seen["path"] = path

        def list_collections(self):
            return [SimpleNamespace(name=index.COLLECTION_NAME)]

        def delete_collection(self, name):
            seen["deleted"].append(name)

        def create_collection(self, name, metadata=None):
            seen["created"] = (name, metadata)
            return FakeCollection()

    monkeypatch.setattr(index.chromadb, "PersistentClient", FakeClient)
    monkeypatch.setattr(index, "embed", lambda text: [float(len(text))])

    index.main()

    expected = build_chunks()  # the ids the eval set's source_chunk_ids refer to
    added = seen["add"]
    assert seen["path"] == str(index.CHROMA_PATH)
    assert seen["deleted"] == [index.COLLECTION_NAME]  # a rebuild starts from scratch
    assert seen["created"] == (index.COLLECTION_NAME, {"hnsw:space": "cosine"})
    assert added["ids"] == list(expected)
    assert added["documents"] == list(expected.values())
    assert added["embeddings"] == [[float(len(doc))] for doc in added["documents"]]
    records = json.loads(index.COLLECTED_PATH.read_text(encoding="utf-8"))
    assert added["metadatas"][0] == {"source": records[0]["source"], "lang": records[0]["lang"],
                                     "title": records[0]["title"]}
    assert {m["lang"] for m in added["metadatas"]} == {"en", "ar"}
    assert f"Indexed {len(expected)} chunks" in capsys.readouterr().out

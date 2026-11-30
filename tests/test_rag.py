"""The RAG core with Chroma and Ollama replaced by fakes: language detection, the 0.45 scope gate, sources, the
five-field contract, the retrieval call and the generation call."""
from types import SimpleNamespace

import pytest

from src import rag

CONTRACT_FIELDS = {"answer", "sources", "language", "retrieval_score", "in_scope"}


def fake_results(distances, metadatas=None, documents=None):
    """The shape Chroma's collection.query() returns for a single query."""
    n = len(distances)
    if metadatas is None:
        metadatas = [{"source": "osfa_scholarships", "lang": "en", "title": f"Item {i}"} for i in range(n)]
    if documents is None:
        documents = [f"document {i}" for i in range(n)]
    return {"ids": [[f"0-{i}" for i in range(n)]], "distances": [distances], "metadatas": [metadatas],
            "documents": [documents]}


@pytest.fixture
def pipeline(monkeypatch):
    """Stub retrieve() and generate_answer(), and record what answer_question() passes to each."""
    state = SimpleNamespace(results=fake_results([0.3]), retrieve_calls=[], generate_calls=[])

    def fake_retrieve(question, n_results=4):
        state.retrieve_calls.append((question, n_results))
        return state.results

    def fake_generate(question, documents, language):
        state.generate_calls.append((question, documents, language))
        return f"generated answer ({language})"

    monkeypatch.setattr(rag, "retrieve", fake_retrieve)
    monkeypatch.setattr(rag, "generate_answer", fake_generate)
    return state


class TestDetectLanguage:
    @pytest.mark.parametrize("text, expected", [
        ("What discount do Omani students get?", "en"),
        ("ما هو حسم التفوق؟", "ar"),
        ("ما هو discount for 4.0 GPA?", "ar"),  # TESTING.md E3: any Arabic character makes the question Arabic
        ("I have an Esaad card، how much?", "ar"),  # the Arabic comma alone is enough
        ("٢٠٢٣", "ar"),  # Arabic-Indic digits sit in the same Unicode block
        ("kam el khasm lel tolab el omanyeen?", "en"),  # Arabic written in Latin letters is not detected
        ("", "en"),
    ])
    def test_any_character_in_the_arabic_block_means_arabic(self, text, expected):
        assert rag.detect_language(text) == expected


class TestScopeGate:
    def test_the_threshold_is_0_45(self):
        assert rag.IN_SCOPE_THRESHOLD == 0.45

    def test_an_in_scope_question_is_answered_by_the_model(self, pipeline):
        pipeline.results = fake_results([0.30, 0.35, 0.40, 0.50])
        result = rag.answer_question("What discount do Omani students get?")
        assert result["in_scope"] is True
        assert result["retrieval_score"] == pytest.approx(0.70)
        assert result["answer"] == "generated answer (en)"
        assert pipeline.generate_calls == [
            ("What discount do Omani students get?", ["document 0", "document 1", "document 2", "document 3"], "en")
        ]

    def test_an_out_of_scope_question_is_refused_without_calling_the_model(self, pipeline):
        pipeline.results = fake_results([0.60, 0.70])
        result = rag.answer_question("What is the weather in Dubai tomorrow?")
        assert result == {"answer": rag.REFUSAL_EN, "sources": [], "language": "en",
                          "retrieval_score": pytest.approx(0.40), "in_scope": False}
        assert pipeline.generate_calls == []

    def test_an_arabic_question_is_refused_in_arabic(self, pipeline):
        pipeline.results = fake_results([0.60])
        result = rag.answer_question("ما هو أفضل مطعم في عجمان؟")
        assert result["answer"] == rag.REFUSAL_AR
        assert result["language"] == "ar"
        assert result["in_scope"] is False

    @pytest.mark.parametrize("distance, in_scope", [(0.549, True), (0.551, False)])
    def test_scores_either_side_of_the_threshold(self, pipeline, distance, in_scope):
        pipeline.results = fake_results([distance])
        assert rag.answer_question("Esaad card discount?")["in_scope"] is in_scope

    def test_an_empty_retrieval_is_refused(self, pipeline):
        pipeline.results = fake_results([])
        result = rag.answer_question("Esaad card discount?")
        assert result == {"answer": rag.REFUSAL_EN, "sources": [], "language": "en", "retrieval_score": 0.0,
                          "in_scope": False}
        assert pipeline.generate_calls == []

    @pytest.mark.parametrize("distances", [[0.2], [0.9], []])
    def test_every_branch_returns_exactly_the_five_contract_fields(self, pipeline, distances):
        pipeline.results = fake_results(distances)
        result = rag.answer_question("Thamer Fund conditions?")
        assert set(result) == CONTRACT_FIELDS
        assert isinstance(result["answer"], str)
        assert isinstance(result["sources"], list)
        assert result["language"] in {"en", "ar"}
        assert isinstance(result["retrieval_score"], float)
        assert isinstance(result["in_scope"], bool)


class TestSources:
    def test_sources_are_deduplicated_by_title_in_retrieval_order_with_their_page_url(self, pipeline):
        pipeline.results = fake_results([0.2, 0.25, 0.3, 0.35], metadatas=[
            {"source": "osfa_scholarships", "lang": "en", "title": "15. Discount for Omani Students"},
            {"source": "policy_manual", "lang": "en", "title": "Scholarships and Discounts Policy"},
            {"source": "osfa_scholarships", "lang": "en", "title": "15. Discount for Omani Students"},
            {"source": "unknown_source", "lang": "en", "title": "Something else"},
        ])
        result = rag.answer_question("Omani discount?")
        assert result["sources"] == [
            {"title": "15. Discount for Omani Students", "url": rag.SOURCE_URLS["osfa_scholarships"]},
            {"title": "Scholarships and Discounts Policy", "url": rag.SOURCE_URLS["policy_manual"]},
            {"title": "Something else", "url": None},
        ]

    def test_every_source_link_points_at_ajman_university(self):
        """The chat page makes a source chip clickable from this URL, so it must stay on AU's own site."""
        assert rag.SOURCE_URLS
        assert all(url.startswith("https://www.ajman.ac.ae/") for url in rag.SOURCE_URLS.values())


class FakeCollection:
    def __init__(self):
        self.queries = []

    def query(self, **kwargs):
        self.queries.append(kwargs)
        return fake_results([0.3])


@pytest.fixture
def fake_chroma(monkeypatch):
    """Replace chromadb.PersistentClient and the embedder; reset rag's cached collection where it has one."""
    state = SimpleNamespace(clients=[], collection=FakeCollection())

    class FakeClient:
        def __init__(self, path):
            state.clients.append(path)

        def get_collection(self, name):
            state.opened = name
            return state.collection

    monkeypatch.setattr(rag.chromadb, "PersistentClient", FakeClient)
    monkeypatch.setattr(rag, "embed", lambda text: [0.25, 0.5])
    if hasattr(rag, "_collection"):
        monkeypatch.setattr(rag, "_collection", None)
    return state


class TestRetrieve:
    def test_retrieve_embeds_the_question_and_asks_for_four_chunks(self, fake_chroma):
        results = rag.retrieve("Omani discount?")
        assert results == fake_results([0.3])
        assert fake_chroma.clients == [str(rag.CHROMA_PATH)]
        assert fake_chroma.opened == rag.COLLECTION_NAME
        assert fake_chroma.collection.queries == [{"query_embeddings": [[0.25, 0.5]], "n_results": 4}]

    @pytest.mark.skipif(not hasattr(rag, "_get_collection"), reason="this rag.py opens the collection per query")
    def test_the_collection_is_opened_once_and_reused(self, fake_chroma):
        rag.retrieve("first question")
        rag.retrieve("second question")
        assert len(fake_chroma.clients) == 1
        assert len(fake_chroma.collection.queries) == 2


@pytest.fixture
def fake_chat(monkeypatch):
    calls = []

    def chat(**kwargs):
        calls.append(kwargs)
        return {"message": {"content": "model reply"}}

    monkeypatch.setattr(rag.ollama, "chat", chat)
    return calls


class TestGenerateAnswer:
    def test_the_model_gets_the_retrieved_text_and_the_question(self, fake_chat):
        answer = rag.generate_answer("Omani discount?", ["chunk one text", "chunk two text"], "en")
        assert answer == "model reply"
        [call] = fake_chat
        assert call["model"] == rag.GEN_MODEL
        system, user = call["messages"]
        assert system["role"] == "system"
        assert "chunk one text\n\nchunk two text" in system["content"]
        assert user == {"role": "user", "content": "Omani discount?"}

    def test_the_context_window_is_set_explicitly(self, fake_chat):
        """Ollama's default window silently dropped context that did not fit (rag.py comment)."""
        rag.generate_answer("q", ["doc"], "en")
        assert fake_chat[0]["options"]["num_ctx"] == 8192
        assert fake_chat[0]["options"]["temperature"] == 0.2

    @pytest.mark.parametrize("language, line", [("en", "Reply in English."), ("ar", "Reply in Arabic.")])
    def test_the_reply_language_instruction_is_the_last_line(self, fake_chat, language, line):
        """The language-drift fix: the instruction comes last and is phrased positively."""
        rag.generate_answer("q", ["doc"], language)
        assert fake_chat[0]["messages"][0]["content"].endswith(line)

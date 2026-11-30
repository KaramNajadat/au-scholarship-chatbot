"""The FastAPI routes in src/app.py through TestClient, with answer_question() stubbed and a throwaway database."""
import logging

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

OMANI_SOURCE = {"title": "15. Discount for Omani Students",
                "url": "https://www.ajman.ac.ae/en/outreach/office-of-scholarship-financial-aid.html"}


def contract_reply(answer: str = "Omani students get a 20% discount.", **overrides) -> dict:
    reply = {"answer": answer, "sources": [OMANI_SOURCE], "language": "en", "retrieval_score": 0.61,
             "in_scope": True}
    reply.update(overrides)
    return reply


@pytest.fixture
def app_module(temp_db):
    # Imported after temp_db has pointed the database at a temporary file: src/app.py calls init_db() at import.
    from src import app as app_module
    return app_module


@pytest.fixture
def rag_calls(app_module, monkeypatch):
    """Replace the RAG call the app makes. Tests can change `reply` or set `error`."""
    calls = {"questions": [], "reply": contract_reply(), "error": None}

    def fake_answer_question(question, history=None):
        calls["questions"].append(question)
        if calls["error"]:
            raise calls["error"]
        return dict(calls["reply"])

    monkeypatch.setattr(app_module, "answer_question", fake_answer_question)
    return calls


@pytest.fixture
def client(app_module, rag_calls):
    return TestClient(app_module.app)


def ask(client, question="What discount do Omani students get?", session_id="session-1"):
    return client.post("/chat", json={"question": question, "session_id": session_id})


def test_the_app_exposes_exactly_the_six_documented_routes(app_module):
    routes = {(method, route.path) for route in app_module.app.routes if isinstance(route, APIRoute)
              for method in route.methods}
    assert routes == {("GET", "/"), ("GET", "/health"), ("POST", "/chat"), ("GET", "/admin"),
                      ("GET", "/admin/api/sessions"), ("GET", "/admin/api/sessions/{session_id}")}


class TestPages:
    def test_health(self, client):
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    def test_the_chat_page(self, client):
        response = client.get("/")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert 'id="chat-form"' in response.text

    def test_the_admin_page(self, client):
        response = client.get("/admin")
        assert response.status_code == 200
        assert "Logged Sessions" in response.text

    def test_static_files_are_served(self, client):
        response = client.get("/static/chat.js")
        assert response.status_code == 200
        assert "session_id" in response.text


class TestChat:
    def test_returns_the_contract_fields_plus_escalated(self, client):
        response = ask(client)
        assert response.status_code == 200
        assert response.json() == {**contract_reply(), "escalated": False}

    def test_the_question_is_stripped_before_it_reaches_the_rag_and_the_log(self, client, rag_calls):
        ask(client, question="   What is the Omani discount?  \n")
        assert rag_calls["questions"] == ["What is the Omani discount?"]
        [turn] = client.get("/admin/api/sessions/session-1").json()["turns"]
        assert turn["question"] == "What is the Omani discount?"

    @pytest.mark.parametrize("question", ["", "   ", "\n\t"])
    def test_an_empty_question_is_rejected_with_422_and_nothing_is_logged(self, client, rag_calls, question):
        response = ask(client, question=question)
        assert response.status_code == 422
        assert response.json() == {"detail": "Question must not be empty."}
        assert rag_calls["questions"] == []
        assert client.get("/admin/api/sessions").json() == []

    @pytest.mark.parametrize("body", [{"question": "Omani discount?"}, {"session_id": "s1"}, {}])
    def test_a_missing_field_is_rejected_with_422(self, client, body):
        assert client.post("/chat", json=body).status_code == 422

    def test_a_rag_failure_returns_500_with_a_clear_message_and_is_not_logged(self, client, rag_calls):
        rag_calls["error"] = RuntimeError("Ollama is not running")
        response = ask(client)
        assert response.status_code == 500
        assert response.json() == {
            "detail": "The answer engine failed. The error has been logged; please try again."}
        assert client.get("/admin/api/sessions").json() == []

    def test_a_reply_missing_a_contract_field_fails_loudly(self, app_module, rag_calls):
        reply = contract_reply()
        del reply["in_scope"]
        rag_calls["reply"] = reply
        response = ask(TestClient(app_module.app, raise_server_exceptions=False))
        assert response.status_code == 500

    def test_a_logging_failure_still_returns_the_answer(self, client, app_module, monkeypatch, caplog):
        def broken_log_turn(**kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(app_module, "log_turn", broken_log_turn)
        with caplog.at_level(logging.ERROR, logger="chatbot"):
            response = ask(client)
        assert response.status_code == 200
        assert response.json()["answer"] == contract_reply()["answer"]
        assert response.json()["escalated"] is False
        assert "Failed to log/check turn" in caplog.text


class TestLoggingAndAdmin:
    def test_every_answered_turn_is_logged_with_its_metadata(self, client):
        ask(client, question="Omani discount?", session_id="s1")
        [session] = client.get("/admin/api/sessions").json()
        assert session["id"] == "s1"
        assert session["turn_count"] == 1
        assert session["escalated"] == 0
        detail = client.get("/admin/api/sessions/s1").json()
        assert detail["session_id"] == "s1"
        [turn] = detail["turns"]
        assert turn["answer"] == contract_reply()["answer"]
        assert turn["sources"] == [OMANI_SOURCE]
        assert turn["language"] == "en"
        assert turn["retrieval_score"] == pytest.approx(0.61)

    def test_an_unknown_session_has_no_turns(self, client):
        assert client.get("/admin/api/sessions/nobody").json() == {"session_id": "nobody", "turns": []}


class TestEscalation:
    def test_the_third_identical_answer_in_a_row_escalates(self, client):
        flags = [ask(client, session_id="s1").json()["escalated"] for _ in range(3)]
        assert flags == [False, False, True]
        assert client.get("/admin/api/sessions").json()[0]["escalated"] == 1

    def test_different_answers_do_not_escalate(self, client, rag_calls):
        flags = []
        for n in range(3):
            rag_calls["reply"] = contract_reply(answer=f"answer {n}")
            flags.append(ask(client, session_id="s1").json()["escalated"])
        assert flags == [False, False, False]

    def test_identical_answers_in_different_sessions_do_not_escalate(self, client):
        flags = [ask(client, session_id=f"s{n}").json()["escalated"] for n in range(3)]
        assert flags == [False, False, False]

    def test_repeated_refusals_escalate_as_testing_md_section_g_expects(self, client, rag_calls):
        rag_calls["reply"] = contract_reply(answer="I can only answer questions about Ajman University "
                                                   "scholarships.", sources=[], in_scope=False, retrieval_score=0.3)
        flags = [ask(client, question="What is the weather in Dubai tomorrow?").json()["escalated"]
                 for _ in range(3)]
        assert flags == [False, False, True]

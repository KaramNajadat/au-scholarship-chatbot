"""The SQLite session log in src/db.py, against a throwaway database file."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from src import db

SOURCES = [{"title": "15. الحسم الدراسي للطلبة العُمانيين",
            "url": "https://www.ajman.ac.ae/en/outreach/office-of-scholarship-financial-aid.html"}]


def log(session_id: str, answer: str = "20%", question: str = "Omani discount?", **overrides) -> None:
    fields = {"session_id": session_id, "question": question, "answer": answer, "sources": SOURCES,
              "language": "en", "retrieval_score": 0.61}
    fields.update(overrides)
    db.log_turn(**fields)


@pytest.fixture
def clock(monkeypatch):
    """Advance db's clock one second per call, so ordering by timestamp is deterministic."""
    class Clock:
        current = datetime(2026, 10, 20, 9, 0, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            cls.current += timedelta(seconds=1)
            return cls.current

    monkeypatch.setattr(db, "datetime", Clock)
    return Clock


def table_names(path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_init_db_creates_both_tables_and_is_safe_to_repeat(temp_db):
    db.init_db()
    assert {"sessions", "turns"} <= table_names(temp_db)


def test_connect_creates_the_data_folder(tmp_path, monkeypatch):
    path = tmp_path / "not-yet" / "chatbot.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db()
    assert path.exists()


def test_the_first_turn_creates_the_session_with_a_utc_start_time(temp_db, clock):
    log("s1")
    log("s1", answer="second answer")
    [session] = db.list_sessions()
    assert session["id"] == "s1"
    assert session["turn_count"] == 2
    assert session["escalated"] == 0
    started = datetime.fromisoformat(session["started_at"])
    assert started.utcoffset() == timedelta(0)
    assert started == datetime(2026, 10, 20, 9, 0, 1, tzinfo=timezone.utc)  # the first turn's time, not the last


def test_turns_come_back_oldest_first_with_sources_parsed(temp_db, clock):
    log("s1", answer="first", question="q1")
    log("s1", answer="second", question="q2", language="ar", retrieval_score=0.4)
    turns = db.get_session_turns("s1")
    assert [t["question"] for t in turns] == ["q1", "q2"]
    assert turns[0]["sources"] == SOURCES
    assert turns[1]["language"] == "ar"
    assert turns[1]["retrieval_score"] == pytest.approx(0.4)
    assert set(turns[0]) == {"question", "answer", "sources", "language", "retrieval_score", "created_at"}


def test_arabic_sources_are_stored_as_readable_json(temp_db):
    log("s1")
    with sqlite3.connect(temp_db) as conn:
        [(raw,)] = conn.execute("SELECT sources FROM turns").fetchall()
    assert "العُمانيين" in raw  # ensure_ascii=False: no \\u escapes in the stored text
    assert json.loads(raw) == SOURCES


def test_a_sources_value_that_is_not_json_is_returned_wrapped_in_a_list(temp_db):
    log("s1")
    with sqlite3.connect(temp_db) as conn:
        conn.execute("UPDATE turns SET sources = 'not json'")
    assert db.get_session_turns("s1")[0]["sources"] == ["not json"]


def test_unknown_session_has_no_turns(temp_db):
    assert db.get_session_turns("nobody") == []


def test_sessions_are_listed_newest_first(temp_db, clock):
    log("older")
    log("newer")
    log("older", answer="a later turn does not change when the session started")
    assert [s["id"] for s in db.list_sessions()] == ["newer", "older"]


def test_foreign_keys_are_enforced_on_every_connection(temp_db):
    with pytest.raises(sqlite3.IntegrityError):
        with db._connect() as conn:
            conn.execute(
                """INSERT INTO turns (session_id, question, answer, sources, language, retrieval_score, created_at)
                   VALUES ('no-such-session', 'q', 'a', '[]', 'en', 0.5, 'now')"""
            )


class TestEscalation:
    def test_fewer_than_three_turns_never_escalate(self, temp_db):
        log("s1", answer="same")
        log("s1", answer="same")
        assert db.check_and_flag_escalation("s1") is False

    def test_three_identical_answers_in_a_row_flag_the_session(self, temp_db):
        for _ in range(3):
            log("s1", answer="same")
        assert db.check_and_flag_escalation("s1") is True
        assert db.list_sessions()[0]["escalated"] == 1

    def test_one_different_answer_among_the_last_three_does_not_escalate(self, temp_db):
        for answer in ("same", "different", "same"):
            log("s1", answer=answer)
        assert db.check_and_flag_escalation("s1") is False
        assert db.list_sessions()[0]["escalated"] == 0

    def test_only_the_last_three_answers_count(self, temp_db):
        for answer in ("other", "same", "same", "same"):
            log("s1", answer=answer)
        assert db.check_and_flag_escalation("s1") is True

    def test_a_streak_broken_by_the_latest_answer_does_not_escalate(self, temp_db):
        for answer in ("same", "same", "same", "other"):
            log("s1", answer=answer)
        assert db.check_and_flag_escalation("s1") is False

    def test_a_flagged_session_stays_flagged(self, temp_db):
        for _ in range(3):
            log("s1", answer="same")
        db.check_and_flag_escalation("s1")
        log("s1", answer="a new answer")
        assert db.check_and_flag_escalation("s1") is False  # the rule looks at the last three answers...
        assert db.list_sessions()[0]["escalated"] == 1  # ...but never clears the flag

    def test_sessions_are_counted_separately(self, temp_db):
        for session in ("a", "b", "a", "b", "a"):
            log(session, answer="same")
        assert db.check_and_flag_escalation("a") is True
        assert db.check_and_flag_escalation("b") is False

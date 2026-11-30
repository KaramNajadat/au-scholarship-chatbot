"""Shared fixtures. No test starts Ollama, opens the real vector index or writes to data/chatbot.db."""
import pytest

from src import db


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """Point the SQLite layer at a fresh file for one test, with the tables already created."""
    path = tmp_path / "chatbot.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db()
    return path

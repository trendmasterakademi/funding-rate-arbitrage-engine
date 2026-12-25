import os
import pytest

# Ensure tests use a temp SQLite DB
os.environ.setdefault("DATABASE_URL", "sqlite:///test_funding_arb.db")
os.environ.setdefault("BINANCE_API_KEY", "test_key")
os.environ.setdefault("BINANCE_SECRET", "test_secret")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")
os.environ.setdefault("TELEGRAM_CHAT_ID", "")


@pytest.fixture
def config():
    from config import Config
    return Config()


@pytest.fixture
def db(tmp_path):
    from storage.db import Database
    db_path = tmp_path / "test.db"
    return Database(f"sqlite:///{db_path}")

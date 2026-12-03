from pathlib import Path

import pytest

from secretary.config import Settings


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        app_env="test",
        auth_bearer_token="s" * 36,
        app_content_dir=Path(__file__).resolve().parents[1] / "profile",
        memory_db_path=tmp_path / "memory.sqlite3",
        checkpoint_db_path=tmp_path / "checkpoint.sqlite3",
        audit_db_path=tmp_path / "audit.sqlite3",
        control_db_path=tmp_path / "control.sqlite3",
        gmail_enabled=False,
        calendar_enabled=False,
        llm_max_tool_calls=4,
    )

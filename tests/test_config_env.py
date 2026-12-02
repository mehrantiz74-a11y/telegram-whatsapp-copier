import os
from pathlib import Path

from app import config


def test_unreadable_env_candidate_is_skipped(tmp_path, monkeypatch):
    bad = tmp_path / "bad.env"
    bad.write_text("COPIER_TEST_KEY=wrong\n")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    good = cwd / ".env"
    good.write_text("COPIER_TEST_KEY=ok\n")
    monkeypatch.delenv("COPIER_TEST_KEY", raising=False)
    monkeypatch.setattr(config, "_env_candidates", lambda: [bad, good])
    real_read = Path.read_text

    def fake_read(self, *args, **kwargs):
        if self == bad:
            raise PermissionError(13, "Permission denied")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read)
    config._load_env_file()
    assert os.environ["COPIER_TEST_KEY"] == "ok"
    monkeypatch.delenv("COPIER_TEST_KEY", raising=False)

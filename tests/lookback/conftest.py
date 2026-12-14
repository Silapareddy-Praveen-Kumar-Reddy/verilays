import pytest


@pytest.fixture(autouse=True)
def _in_a_temp_folder(tmp_path, monkeypatch):
    """verilays lookback writes its report file in the current folder: keep it out of the repository."""
    monkeypatch.chdir(tmp_path)

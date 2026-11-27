"""测试夹具：每个测试使用独立的牌号核定台账，避免落盘状态串扰。"""

import pytest

from foundrychem import pipeline


@pytest.fixture(autouse=True)
def isolated_ruling_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRYCHEM_LEDGER", str(tmp_path / "rulings.json"))
    yield
    # pipeline 在调用时才读取环境变量，这里无需额外清理。
    _ = pipeline

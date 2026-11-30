"""
移动端测试公共 pytest 夹具与标记配置。
"""

import tempfile
from pathlib import Path
from typing import Generator

import pytest


@pytest.fixture
def temp_dir() -> Generator[Path, None, None]:
    """创建临时测试目录。"""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


@pytest.fixture
def mock_time(monkeypatch):
    """为确定性测试提供可控时间与 sleep 模拟。"""
    import time

    current_time = 1704067200.0

    def mock_time_func():
        return current_time

    def mock_sleep(seconds):
        nonlocal current_time
        current_time += seconds

    monkeypatch.setattr(time, "time", mock_time_func)
    monkeypatch.setattr(time, "sleep", mock_sleep)
    return mock_time_func


@pytest.fixture
def mock_file_operations(tmp_path):
    """提供临时文件写入辅助方法。"""

    def create_test_file(filename: str, content: str = "") -> Path:
        file_path = tmp_path / filename
        file_path.write_text(content, encoding="utf-8")
        return file_path

    return create_test_file


def pytest_configure(config):
    """注册自定义 pytest 标记。"""
    config.addinivalue_line("markers", "unit: mark test as a unit test")
    config.addinivalue_line("markers", "slow: mark test as slow running")


def pytest_collection_modifyitems(config, items):
    """按目录自动附带 unit 标记。"""
    for item in items:
        if "unit" in str(item.fspath):
            item.add_marker(pytest.mark.unit)

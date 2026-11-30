"""
项目精简后结构与测试基础设施校验。
"""

from pathlib import Path

import pytest


class TestInfrastructureSetup:
    """校验当前仅保留手机端核心包、AI 文档与测试配置。"""

    def test_project_structure_exists(self):
        assert Path("damai_appium").exists(), "damai_appium package should exist"
        assert Path("tests").exists(), "tests directory should exist"
        assert Path("tests/unit").exists(), "tests/unit directory should exist"
        assert Path("README.md").exists(), "README.md should exist"
        assert Path("AGENTS.md").exists(), "AGENTS.md should exist"
        assert not Path("damai").exists(), "legacy PC damai package should be removed"

    def test_pyproject_toml_configured(self):
        pyproject_path = Path("pyproject.toml")
        assert pyproject_path.exists()
        content = pyproject_path.read_text(encoding="utf-8")
        assert "[project]" in content
        assert "[project.scripts]" in content
        assert "--cov=damai_appium" in content
        assert "--cov-fail-under=80" in content

    def test_packages_importable(self):
        import damai_appium

        assert damai_appium.__version__

    @pytest.mark.unit
    def test_unit_marker_works(self):
        assert True

    @pytest.mark.slow
    def test_slow_marker_works(self):
        assert True

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NODE_TEST = ROOT / "tests" / "test_auto_screenshot_ui.test.cjs"
APP_JS = ROOT / "mrec" / "web" / "static" / "app.js"
AUTO_SCREENSHOT_JS = ROOT / "mrec" / "web" / "static" / "auto-screenshot.js"


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过前端脚本检查")
    return node


def test_frontend_auto_screenshot_behavior_node():
    result = subprocess.run(
        [_node(), "--test", str(NODE_TEST)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr


def test_frontend_auto_screenshot_scripts_syntax_check():
    node = _node()
    for path in (APP_JS, AUTO_SCREENSHOT_JS):
        result = subprocess.run(
            [node, "--check", str(path)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert result.returncode == 0, f"{path}: {result.stdout}\n{result.stderr}"

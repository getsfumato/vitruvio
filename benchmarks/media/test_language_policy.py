"""Check provider calls and worker images without filtering Unicode content."""

import ast
import re
from pathlib import Path


def test_workers_do_not_pin_language_resources():
    root = Path(__file__).resolve().parents[2] / "packages/ingest/workers"
    for file in root.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.keyword) and node.arg in {"lang", "language"}:
                assert not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)), file
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "extract" and len(node.args) > 1:
                assert not (isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)), file
    for file in root.rglob("Dockerfile"):
        assert not re.search(r"\btesseract-ocr-[a-z]{3}\b", file.read_text()), file

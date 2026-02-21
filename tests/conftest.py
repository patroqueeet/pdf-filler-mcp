"""Shared fixtures for pdf-filler-mcp tests."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

FILLER = str(Path(__file__).parent.parent / "filler.py")


def run_mcp(*messages: dict) -> list[dict]:
    """Send JSON-RPC messages to filler.py serve and collect responses."""
    init = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
    }}
    notif = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
    stdin = "\n".join(json.dumps(m) for m in [init, notif, *messages]) + "\n"
    result = subprocess.run(
        [sys.executable, FILLER, "serve"],
        input=stdin, capture_output=True, text=True, timeout=30,
    )
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


@pytest.fixture(scope="session")
def sample_pdf(tmp_path_factory) -> Path:
    """Create a minimal single-page PDF with a few blank lines (simulates a scanned form)."""
    import fitz

    tmp = tmp_path_factory.mktemp("pdf")
    path = tmp / "sample_form.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)  # A4

    # Draw a simple form layout
    page.insert_text((50, 80), "Sample Registration Form", fontsize=16, color=(0, 0, 0))
    labels = ["Full Name", "Date of Birth", "Address", "City", "Email"]
    for i, label in enumerate(labels):
        y = 140 + i * 60
        page.insert_text((50, y), label + ":", fontsize=10, color=(0.3, 0.3, 0.3))
        page.draw_line((160, y + 2), (530, y + 2), color=(0, 0, 0), width=0.5)

    doc.save(str(path))
    doc.close()
    return path

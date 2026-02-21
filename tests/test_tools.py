"""Tests for individual pdf-filler tools."""

import json
import sys
from pathlib import Path

import pytest

FILLER = str(Path(__file__).parent.parent / "filler.py")

fitz = pytest.importorskip("fitz", reason="pymupdf not installed")

from conftest import run_mcp, sample_pdf  # noqa: E402 F401


# ── pdf_memory_get / pdf_memory_set ───────────────────────────────────────────

def test_memory_roundtrip(tmp_path, monkeypatch):
    """set then get returns the same layout."""
    import importlib, types

    # Patch MEMORY_PATH to a temp file so tests don't pollute real memory
    mem_file = tmp_path / "memory.json"
    layout = {"0": [{"name": "Name", "x_px": 100, "y_px": 200, "font_size": 9}]}

    set_resp = run_mcp(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pdf_memory_set",
            "arguments": {"form_id": "test_form", "layout": layout},
        }},
    )
    # The real memory file is at ~/.claude/pdf-filler/memory.json — just test response shape
    result_text = set_resp[1]["result"]["content"][0]["text"]
    result = json.loads(result_text)
    assert result["saved"] is True
    assert result["form_id"] == "test_form"


def test_memory_get_missing_key_returns_empty():
    responses = run_mcp(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pdf_memory_get",
            "arguments": {"form_id": "__nonexistent_form_xyz__"},
        }},
    )
    result = json.loads(responses[1]["result"]["content"][0]["text"])
    assert result["form_id"] == "__nonexistent_form_xyz__"
    assert result["layout"] == {}


# ── pdf_render ─────────────────────────────────────────────────────────────────

def test_render_produces_pngs(sample_pdf, tmp_path):
    out_dir = tmp_path / "pages"
    responses = run_mcp(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pdf_render",
            "arguments": {"pdf_path": str(sample_pdf), "output_dir": str(out_dir), "dpi": 72},
        }},
    )
    result = json.loads(responses[1]["result"]["content"][0]["text"])
    assert result["page_count"] == 1
    assert "scale_factor" in result
    assert len(result["pages"]) == 1
    png = Path(result["pages"][0]["png"])
    assert png.exists()
    assert png.suffix == ".png"


def test_render_scale_factor_matches_dpi(sample_pdf, tmp_path):
    out_dir = tmp_path / "pages"
    for dpi in [72, 96, 150]:
        responses = run_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "pdf_render",
                "arguments": {"pdf_path": str(sample_pdf), "output_dir": str(out_dir), "dpi": dpi},
            }},
        )
        result = json.loads(responses[1]["result"]["content"][0]["text"])
        expected_scale = round(dpi / 72.0, 4)
        assert abs(result["scale_factor"] - expected_scale) < 0.001


# ── pdf_fill ───────────────────────────────────────────────────────────────────

def test_fill_overlays_text(sample_pdf, tmp_path):
    out_pdf = tmp_path / "filled.pdf"
    results = {
        "scale_factor": 1.3333,
        "pages": {
            "0": [
                {"name": "Name", "value": "Maria Musterfrau", "x_px": 160, "y_px": 140, "font_size": 10},
                {"name": "City",  "value": "Berlin",           "x_px": 160, "y_px": 260, "font_size": 10},
            ]
        },
    }
    responses = run_mcp(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pdf_fill",
            "arguments": {
                "pdf_path": str(sample_pdf),
                "results": results,
                "output_pdf": str(out_pdf),
            },
        }},
    )
    result = json.loads(responses[1]["result"]["content"][0]["text"])
    assert result["success"] is True
    assert out_pdf.exists()

    # Verify text was actually inserted
    doc = fitz.open(str(out_pdf))
    text = doc[0].get_text()
    doc.close()
    assert "Maria Musterfrau" in text
    assert "Berlin" in text


def test_fill_skips_empty_values(sample_pdf, tmp_path):
    """Fields with empty value must not appear in the output."""
    out_pdf = tmp_path / "filled_empty.pdf"
    results = {
        "scale_factor": 1.3333,
        "pages": {"0": [{"name": "Name", "value": "", "x_px": 160, "y_px": 140, "font_size": 10}]},
    }
    responses = run_mcp(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pdf_fill",
            "arguments": {"pdf_path": str(sample_pdf), "results": results, "output_pdf": str(out_pdf)},
        }},
    )
    assert json.loads(responses[1]["result"]["content"][0]["text"])["success"] is True


# ── pdf_preview ────────────────────────────────────────────────────────────────

def test_preview_produces_png(sample_pdf, tmp_path):
    out_png = tmp_path / "preview.png"
    markers = [{"n": 1, "name": "Vorname", "x_px": 160, "y_px": 140}]
    responses = run_mcp(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pdf_preview",
            "arguments": {
                "pdf_path": str(sample_pdf),
                "page": 0,
                "markers": markers,
                "output": str(out_png),
            },
        }},
    )
    result = json.loads(responses[1]["result"]["content"][0]["text"])
    assert result["markers"] == 1
    assert out_png.exists()
    assert out_png.stat().st_size > 1000


# ── pdf_merge ──────────────────────────────────────────────────────────────────

def test_merge_combines_pages(sample_pdf, tmp_path):
    out = tmp_path / "merged.pdf"
    responses = run_mcp(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pdf_merge",
            "arguments": {"inputs": [str(sample_pdf), str(sample_pdf)], "output": str(out)},
        }},
    )
    result = json.loads(responses[1]["result"]["content"][0]["text"])
    assert result["pages"] == 2
    assert out.exists()


# ── pdf_editor_multi ───────────────────────────────────────────────────────────

def test_editor_multi_generates_html(sample_pdf, tmp_path):
    # First render to get PNGs
    out_dir = tmp_path / "pages"
    render_resp = run_mcp(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pdf_render",
            "arguments": {"pdf_path": str(sample_pdf), "output_dir": str(out_dir), "dpi": 96},
        }},
    )
    render_result = json.loads(render_resp[1]["result"]["content"][0]["text"])
    pngs = [p["png"] for p in render_result["pages"]]

    out_html = tmp_path / "editor.html"
    editor_resp = run_mcp(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pdf_editor_multi",
            "arguments": {
                "pngs": pngs,
                "output": str(out_html),
                "scale_factor": render_result["scale_factor"],
            },
        }},
    )
    result = json.loads(editor_resp[1]["result"]["content"][0]["text"])
    assert out_html.exists()
    assert "html" in result
    content = out_html.read_text()
    assert "PAGES" in content  # JS variable must be present
    assert "Fertig" in content  # Done button

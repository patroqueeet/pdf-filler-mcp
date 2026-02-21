"""Tests for the MCP stdio JSON-RPC server layer."""

import json

from conftest import run_mcp

EXPECTED_TOOLS = {
    "pdf_render",
    "pdf_preview",
    "pdf_editor_multi",
    "pdf_fill",
    "pdf_merge",
    "pdf_memory_get",
    "pdf_memory_set",
    "pdf_receiver_start",
    "pdf_receiver_wait",
}


def test_initialize_returns_server_info():
    responses = run_mcp()
    assert len(responses) == 1
    init_resp = responses[0]
    assert init_resp["id"] == 0
    result = init_resp["result"]
    assert result["protocolVersion"] == "2024-11-05"
    assert result["serverInfo"]["name"] == "pdf-filler"
    assert "tools" in result["capabilities"]


def test_tools_list_returns_all_tools():
    responses = run_mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    # responses[0] = initialize reply, responses[1] = tools/list reply
    tools_resp = responses[1]
    assert tools_resp["id"] == 1
    names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert names == EXPECTED_TOOLS


def test_every_tool_has_required_schema_fields():
    responses = run_mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    for tool in responses[1]["result"]["tools"]:
        assert "name" in tool
        assert "description" in tool
        assert "inputSchema" in tool
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert "properties" in schema


def test_unknown_method_returns_error():
    responses = run_mcp({"jsonrpc": "2.0", "id": 99, "method": "unknown/method", "params": {}})
    error_resp = responses[1]
    assert error_resp["id"] == 99
    assert "error" in error_resp
    assert error_resp["error"]["code"] == -32601


def test_notification_produces_no_response():
    # notifications/initialized has no id → no response expected
    responses = run_mcp()
    # Only the initialize response should be present (notification has no response)
    assert len(responses) == 1

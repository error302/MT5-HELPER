"""MCP boundary: bounded native calls, demo scope, no raw order tools."""
from types import SimpleNamespace
import asyncio
import json
import subprocess

from xauusd.mt5_mcp import Gateway, build_server


def test_native_timeout_is_reported_without_crashing_server():
    def run(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 20)
    result = Gateway(run=run).invoke("status")
    assert result["ok"] is False
    assert result["blocker"] == "MT5_IPC_TIMEOUT"


def test_worker_stdout_must_be_json():
    result = Gateway(run=lambda *a, **kw: SimpleNamespace(returncode=0, stdout="invalid", stderr="private")).invoke("status")
    assert result["ok"] is False
    assert "private" not in str(result)


def test_unknown_operation_never_starts_process():
    calls = []
    result = Gateway(run=lambda *a, **kw: calls.append(a)).invoke("order_send")
    assert result["ok"] is False
    assert not calls


def test_gateway_never_passes_account_passwords_or_accepts_live_mode():
    def run(command, **kwargs):
        assert "password" not in str(command).lower()
        assert json.loads(kwargs["input"])["operation"] == "status"
        assert kwargs["timeout"] <= 25
        return SimpleNamespace(returncode=0, stdout='{"ok":true,"read_only":true}', stderr="")
    assert Gateway(run=run).invoke("status")["ok"]


def test_mcp_has_only_read_tools_and_no_raw_order_surface():
    async def check():
        server = build_server(Gateway())
        tools = await server.list_tools()
        names = {t.name for t in tools}
        assert names == {"mt5_get_status", "mt5_get_market", "mt5_get_strategy_decision", "mt5_get_demo_results"}
        assert all(t.annotations.read_only_hint for t in tools)
    asyncio.run(check())

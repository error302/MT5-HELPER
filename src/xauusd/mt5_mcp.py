"""Local demo-scoped MCP. Native IPC lives in a bounded subprocess.

The MCP exposes observations only. It cannot accept prices, lots, orders,
credentials, code, file paths, or a mode override from an assistant.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
OPERATIONS = {"status", "market", "decision", "results"}


class Gateway:
    def __init__(self, *, run: Callable = subprocess.run):
        self._run = run

    def invoke(self, operation: str) -> dict:
        if operation not in OPERATIONS:
            return {"ok": False, "blocker": "UNSUPPORTED_OPERATION"}
        try:
            result = self._run(
                [sys.executable, str(ROOT / "scripts" / "mt5_worker.py")],
                input=json.dumps({"operation": operation}),
                capture_output=True, text=True, timeout=25, cwd=str(ROOT),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            payload = json.loads(result.stdout)
            if not isinstance(payload, dict):
                raise ValueError("worker response must be an object")
            return payload
        except subprocess.TimeoutExpired:
            return {"ok": False, "read_only": True, "blocker": "MT5_IPC_TIMEOUT",
                    "detail": "MT5 did not answer within 25 seconds. Finish terminal login and check its connection; no order was sent."}
        except (OSError, ValueError, TypeError):
            return {"ok": False, "read_only": True, "blocker": "MT5_WORKER_ERROR",
                    "detail": "Native worker failed or returned invalid JSON. Inspect the local terminal; no order was sent."}


def build_server(gateway: Gateway | None = None):
    from mcp.server import MCPServer
    from mcp.types import ToolAnnotations

    bridge = gateway or Gateway()
    server = MCPServer("mt5_mcp", instructions="Demo account observations only. No raw order tools. A WAIT or NO_TRADE is a valid strategy result; never fabricate missing calendar coverage or override risk gates.")
    annotation = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)

    @server.tool(annotations=annotation, structured_output=True)
    def mt5_get_status() -> dict[str, Any]:
        """Read masked demo-account identity, permissions and terminal connectivity. Refuses live/wrong accounts. A failure includes the blocker and next action."""
        return bridge.invoke("status")

    @server.tool(annotations=annotation, structured_output=True)
    def mt5_get_market() -> dict[str, Any]:
        """Read current XAUUSD bid/ask, tick time and recent closed M15/H1/H4 candles from the configured demo account. No orders or configuration changes."""
        return bridge.invoke("market")

    @server.tool(annotations=annotation, structured_output=True)
    def mt5_get_strategy_decision() -> dict[str, Any]:
        """Evaluate the frozen EMA pullback strategy in advisory mode with current demo data, calendar coverage and risk gates. Returns BUY/SELL/WAIT/NO_TRADE advice; never submits an order."""
        return bridge.invoke("decision")

    @server.tool(annotations=annotation, structured_output=True)
    def mt5_get_demo_results() -> dict[str, Any]:
        """Read recorded prospective demo results and sample limitations. Reports missing evidence explicitly; synthetic tests never count as demo profits."""
        return bridge.invoke("results")

    return server

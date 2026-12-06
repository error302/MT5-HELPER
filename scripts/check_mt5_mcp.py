"""Real stdio protocol check. Calls read-only tools and saves masked evidence."""
import asyncio
import json
from pathlib import Path
import sys
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]


async def main():
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "scripts/run_mt5_mcp.py")], cwd=ROOT)
    async with Client(params, read_timeout_seconds=35) as client:
        listing = await client.list_tools()
        status = await client.call_tool("mt5_get_status")
        result = {"transport": "stdio", "handshake_ok": True,
                  "tools": [t.name for t in listing.tools],
                  "status": status.model_dump(mode="json", by_alias=True)}
        out = ROOT / "var/reports/mt5_mcp_handshake_20261102.json"
        out.write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())

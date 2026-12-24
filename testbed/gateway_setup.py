"""Set up the MCP gateway for the local testbed. Run after seed.py.

    uv run python testbed/gateway_setup.py

Makes one key for each of three agents (in-house-ai, tetra, nightly-report),
writes config/gateway/policy.yaml with their hashes and config/dev-gateway-keys.json
with the keys (dev only), and puts the gateway's kb-mcp key (made by seed.py) into
.env as KB_MCP_KEY so the gateway container can read it."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
mcp_keys = json.loads((ROOT / "config/dev-mcp-keys.json").read_text())
if "gateway" not in mcp_keys:
    raise SystemExit("config/dev-mcp-keys.json has no gateway key: run testbed/seed.py first")

agents = {
    "in-house-ai": '["kb_*"]',
    "tetra": "[kb_search, kb_browse, kb_read_page, kb_view_image, kb_page_history]",
    "nightly-report": "[kb_search, kb_read_page]",
}
keys = {name: "gw_" + secrets.token_urlsafe(24) for name in agents}
lines = ["# Written by testbed/gateway_setup.py for the local testbed.",
         "servers:",
         "  kb:",
         "    url: http://kb-mcp:8080/mcp",
         "    credential: env:KB_MCP_KEY",
         "    forward_user_header: X-KB-User",
         "agents:"]
for name, tools in agents.items():
    lines += [f"  {name}:",
              f'    key_sha256: "{hashlib.sha256(keys[name].encode()).hexdigest()}"',
              f"    tools: {tools}"]
(ROOT / "config/gateway").mkdir(parents=True, exist_ok=True)
(ROOT / "config/gateway/policy.yaml").write_text("\n".join(lines) + "\n")
(ROOT / "config/dev-gateway-keys.json").write_text(json.dumps(keys, indent=2))

env = ROOT / ".env"
text = env.read_text() if env.exists() else ""
line = f"KB_MCP_KEY={mcp_keys['gateway']}"
text = re.sub(r"(?m)^KB_MCP_KEY=.*$", line, text) if re.search(r"(?m)^KB_MCP_KEY=", text) else text.rstrip("\n") + f"\n{line}\n"
env.write_text(text)
print("Wrote config/gateway/policy.yaml, config/dev-gateway-keys.json and KB_MCP_KEY in .env (dev only)")

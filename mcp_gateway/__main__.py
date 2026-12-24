"""python -m mcp_gateway serve | new-key"""
from __future__ import annotations

import argparse
import hashlib
import logging
import secrets


def main() -> None:
    ap = argparse.ArgumentParser(prog="mcp_gateway")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the gateway (Streamable HTTP on /mcp)")
    sub.add_parser("new-key", help="print a new agent key and its sha256 for the policy file")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if args.cmd == "new-key":
        key = "gw_" + secrets.token_urlsafe(32)
        print(f"key:        {key}\nkey_sha256: {hashlib.sha256(key.encode()).hexdigest()}")
        return
    import uvicorn
    from .server import build_app, from_env
    policy, audit, host, port = from_env()
    uvicorn.run(build_app(policy, audit, host), host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()

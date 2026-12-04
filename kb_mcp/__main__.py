"""python -m kb_mcp serve | reindex | new-key"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import secrets


def main() -> None:
    ap = argparse.ArgumentParser(prog="kb_mcp")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the MCP server (Streamable HTTP on /mcp)")
    sub.add_parser("reindex", help="reconcile the whole index with BookStack once")
    sub.add_parser("new-key", help="print a new MCP API key and its sha256 for keys.json")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    if args.cmd == "new-key":
        key = "kb_" + secrets.token_urlsafe(32)
        print(f"key:        {key}\nkey_sha256: {hashlib.sha256(key.encode()).hexdigest()}")
        return

    from .config import Settings
    settings = Settings.from_env()
    if args.cmd == "serve":
        import uvicorn
        from .server import build_app
        uvicorn.run(build_app(settings), host=settings.host, port=settings.port, log_level="info")
    elif args.cmd == "reindex":
        from .server import State
        async def run():
            s = State(settings)
            await s.db.open()
            try:
                print(await s.indexer.reconcile())
            finally:
                await s.db.close()
        asyncio.run(run())


if __name__ == "__main__":
    main()

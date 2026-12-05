"""Settings from environment variables and the API key file."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass, field


DEFAULT_EMBED_SOURCES = ("https://*.draw.io https://*.youtube.com https://*.youtube-nocookie.com "
                         "https://*.vimeo.com")

@dataclass(frozen=True)
class BookStackCredential:
    name: str
    token_id: str
    token_secret: str
    client_approval: bool = False   # the client asks the person before every tool call

    @property
    def auth_header(self) -> str:
        return f"Token {self.token_id}:{self.token_secret}"


@dataclass
class Settings:
    database_url: str
    bookstack_url: str
    bookstack_public_url: str
    keys_file: str
    webhook_secret: str
    ts_config: str = "english"
    embedding_provider: str = "hash"        # hash | openai | none
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_model: str = ""
    embedding_dim: int = 384
    reconcile_seconds: int = 300
    confirm_minutes: float = 30              # how long an edit waits for the person's answer
    visible_cache_seconds: int = 60
    # where embedded video/iframe blocks may point; same format and default as BookStack's own setting
    embed_sources: list[str] = field(default_factory=lambda: DEFAULT_EMBED_SOURCES.split())
    host: str = "0.0.0.0"
    port: int = 8080
    indexer: BookStackCredential | None = None
    clients: dict[str, BookStackCredential] = field(default_factory=dict)  # sha256(key) -> cred

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get
        s = cls(
            database_url=e("KB_DATABASE_URL", "postgresql://kb:kb-dev-pass@localhost:5433/kb"),
            bookstack_url=e("BOOKSTACK_URL", "http://localhost:6875").rstrip("/"),
            bookstack_public_url=(e("BOOKSTACK_PUBLIC_URL") or e("BOOKSTACK_URL", "http://localhost:6875")).rstrip("/"),
            keys_file=e("KB_KEYS_FILE", "config/keys.json"),
            webhook_secret=e("WEBHOOK_SECRET", ""),
            ts_config=e("KB_TS_CONFIG", "english"),
            embedding_provider=e("EMBEDDING_PROVIDER", "hash"),
            embedding_base_url=e("EMBEDDING_BASE_URL", "").rstrip("/"),
            embedding_api_key=e("EMBEDDING_API_KEY", ""),
            embedding_model=e("EMBEDDING_MODEL", ""),
            embedding_dim=int(e("EMBEDDING_DIM", "384") or 384),
            reconcile_seconds=int(e("RECONCILE_SECONDS", "300") or 300),
            confirm_minutes=float(e("KB_CONFIRM_MINUTES", "30") or 30),
            embed_sources=(e("ALLOWED_IFRAME_SOURCES") or DEFAULT_EMBED_SOURCES).split(),
            host=e("KB_HOST", "0.0.0.0"),
            port=int(e("KB_PORT", "8080") or 8080),
        )
        if not re.fullmatch(r"[a-z_]+", s.ts_config):
            raise ValueError("KB_TS_CONFIG must be a Postgres text search config name")
        s.load_keys()
        return s

    def load_keys(self) -> None:
        """keys.json:
        {"indexer": {"token_id": "...", "token_secret": "..."},
         "clients": [{"name": "agent-a", "key_sha256": "<sha256 of the MCP key>",
                      "token_id": "...", "token_secret": "...",
                      "client_approval": false}]}
        Each MCP key maps to one BookStack API token, so every agent sees
        exactly what that BookStack account may see. client_approval=true marks
        a client that cannot show a confirmation box but asks the person before
        every tool call itself (LibreChat toolApproval); edits from it are
        saved without the server's own confirmation."""
        with open(self.keys_file, encoding="utf-8") as f:
            data = json.load(f)
        ix = data["indexer"]
        self.indexer = BookStackCredential("indexer", ix["token_id"], ix["token_secret"])
        self.clients = {
            c["key_sha256"].lower(): BookStackCredential(c["name"], c["token_id"], c["token_secret"],
                                                     bool(c.get("client_approval", False)))
            for c in data.get("clients", [])
        }

    def credential_for_key(self, api_key: str) -> BookStackCredential | None:
        digest = hashlib.sha256(api_key.encode()).hexdigest()
        for known, cred in self.clients.items():
            if hmac.compare_digest(known, digest):
                return cred
        return None


def bearer_from_headers(headers) -> str | None:
    if not headers:
        return None
    value = headers.get("authorization") or headers.get("Authorization") or ""
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    return None

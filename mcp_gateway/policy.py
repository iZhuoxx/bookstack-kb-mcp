"""The policy file: downstream servers and, per agent, its key hash and tool list.

    servers:
      kb:
        url: http://kb-mcp:8080/mcp
        credential: env:KB_MCP_KEY
        forward_user_header: X-KB-User
    agents:
      in-house-ai:
        key_sha256: "<sha256 of the agent's key>"
        tools: ["kb_*"]

The file holds no secrets: agent keys are stored as SHA-256 and downstream
credentials are read from environment variables. It is reloaded when it changes."""
from __future__ import annotations

import fnmatch
import hashlib
import hmac
import logging
import os
import re
from dataclasses import dataclass, field

import yaml

log = logging.getLogger("gateway.policy")

NAME_RE = re.compile(r"[A-Za-z0-9_]+")


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class Downstream:
    name: str                       # also the prefix of its tools
    url: str
    credential: str                 # the gateway's own key at that server
    forward_user_header: str | None


@dataclass(frozen=True)
class Agent:
    name: str
    key_sha256: str
    tools: tuple[str, ...]          # tool names or glob patterns such as kb_*

    def allows(self, tool: str) -> bool:
        return any(fnmatch.fnmatchcase(tool, pattern) for pattern in self.tools)


@dataclass
class Policy:
    servers: dict[str, Downstream] = field(default_factory=dict)
    agents: dict[str, Agent] = field(default_factory=dict)

    def agent_for_key(self, key: str) -> Agent | None:
        digest = hashlib.sha256(key.encode()).hexdigest()
        found = None
        for agent in self.agents.values():
            if hmac.compare_digest(agent.key_sha256, digest):
                found = agent
        return found


def _credential(value: str, server: str) -> str:
    if not isinstance(value, str) or not value.startswith("env:"):
        raise PolicyError(f"servers.{server}.credential must be env:VARIABLE (no secrets in the policy file)")
    var = value[4:]
    secret = os.environ.get(var, "")
    if not secret:
        raise PolicyError(f"servers.{server}.credential: environment variable {var} is not set")
    return secret


def parse(text: str) -> Policy:
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise PolicyError("the policy file must be a mapping with servers and agents")
    servers = {}
    for name, cfg in (data.get("servers") or {}).items():
        if not NAME_RE.fullmatch(str(name)):
            raise PolicyError(f"server name {name!r}: use letters, digits and underscores only")
        if not isinstance(cfg, dict) or not cfg.get("url"):
            raise PolicyError(f"servers.{name}: url is required")
        servers[name] = Downstream(name, str(cfg["url"]), _credential(cfg.get("credential"), name),
                                   cfg.get("forward_user_header") or None)
    agents = {}
    seen = set()
    for name, cfg in (data.get("agents") or {}).items():
        if not isinstance(cfg, dict):
            raise PolicyError(f"agents.{name}: must be a mapping")
        digest = str(cfg.get("key_sha256", "")).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise PolicyError(f"agents.{name}.key_sha256 must be 64 hex characters")
        if digest in seen:
            raise PolicyError(f"agents.{name}: the same key is used by another agent")
        seen.add(digest)
        tools = cfg.get("tools") or []
        if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
            raise PolicyError(f"agents.{name}.tools must be a list of tool names or patterns")
        agents[name] = Agent(str(name), digest, tuple(tools))
    if not servers:
        raise PolicyError("the policy file names no servers")
    return Policy(servers, agents)


class PolicyFile:
    """The current policy, reloaded when the file's modification time changes.
    A file that fails to parse is logged and the last good policy stays in force."""

    def __init__(self, path: str):
        self.path = path
        self._mtime: float | None = None
        self.policy = Policy()
        self.version = 0
        self.reload(force=True)

    def reload(self, force: bool = False) -> bool:
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError as e:
            if force:
                raise PolicyError(f"cannot read the policy file {self.path}: {e}") from e
            log.error("policy file %s is gone; keeping the last policy", self.path)
            return False
        if not force and mtime == self._mtime:
            return False
        try:
            with open(self.path, encoding="utf-8") as f:
                policy = parse(f.read())
        except (OSError, yaml.YAMLError, PolicyError) as e:
            if force:
                raise PolicyError(f"policy file {self.path}: {e}") from e
            log.error("policy file %s not loaded, keeping the last policy: %s", self.path, e)
            self._mtime = mtime
            return False
        self.policy, self._mtime = policy, mtime
        self.version += 1
        log.info("policy loaded: %d servers, %d agents", len(policy.servers), len(policy.agents))
        return True

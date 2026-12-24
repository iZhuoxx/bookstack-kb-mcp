"""MCP gateway: one endpoint in front of the company's MCP servers.

Authenticates each agent by its key, shows it only the tools on its list,
forwards allowed calls to the downstream server with the gateway's own
credential and the employee's identity, and writes one audit line per call."""

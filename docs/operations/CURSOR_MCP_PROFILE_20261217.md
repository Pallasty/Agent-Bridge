# Cursor MCP profile switch (2026-12-17)

`~/.cursor/mcp.json` was updated from Codex (`codex-essential` / `essential`) to
the official Cursor profile from `agent-bridge setup --frontend cursor`:

| Variable | Value |
|---|---|
| `AGENT_BRIDGE_CLIENT` | `cursor` |
| `AGENT_BRIDGE_TOOLSET` | `claude-standard` |
| `AGENT_BRIDGE_TOOL_PROFILE` | `standard` |

Codex-only keys (`AGENT_BRIDGE_CODEX_HOST`, etc.) were removed from this server
entry. Other MCP servers in `mcp.json` were left unchanged.

**Required:** In Cursor, run **Developer → Reload Window** so MCP `tools/list`
refreshes (~98 tools). See `docs/CURSOR-MCP-SETUP.md`.
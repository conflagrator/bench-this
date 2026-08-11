# MCP servers in Claude Code treatments

First apply the shared [MCP treatment policy](../../treatments/mcp.md). This reference owns only the
Claude Code-native representation.

After the user approves a named MCP server and its command, network, and data-access behavior,
create `workspace/.mcp.json` using its project-scoped `mcpServers` schema:

```json
{
  "mcpServers": {
    "compact": {
      "type": "stdio",
      "command": "compact-mcp",
      "args": [],
      "env": {}
    }
  }
}
```

Claude Code's `harness/` directory is staged as `~/.claude`, which holds its settings rather than
its project MCP configuration, so an MCP treatment for this harness belongs in the workspace overlay
instead. Confirm the exact schema and scope against current Claude Code documentation before staging
it.

# Reasoning effort in Claude Code treatments

First apply the shared [reasoning-effort treatment policy](../../treatments/reasoning-effort.md).
This reference owns only the native Claude Code controls.

Pass Claude Code's native flag through `arguments` in `configuration.yaml`:

```yaml
id: claude-code-claude-sonnet-4-6-high
harness: claude-code
model: claude-sonnet-4-6
harness_config: harness
workspace_config: workspace
auth_profile: claude
arguments:
  - --effort
  - high
```

Claude Code 2.1.138 documents `--effort <level>` with `low`, `medium`, `high`, `xhigh`, and `max`.
Confirm the levels against the installed CLI rather than this list, and note that the pinned model
determines which of them it actually honors. The runner rejects `--model`, `--fallback-model`, and
`--output-format` here, so an effort treatment changes only the effort.

Check the installed CLI's help because accepted levels can change:

```bash
claude --help
```

# Claude Code treatment configuration

Read this reference after the general [treatment configuration](../../../configuration.md) reference
when the selected harness is Claude Code. Treat Claude Code as `harness: claude-code`; it takes no
provider and no agent argument.

## Generate the baseline

Omit the provider and select the Claude Code harness explicitly:

```bash
python <skill-directory>/scripts/configure.py <repository> \
  --harness claude-code \
  --model claude-sonnet-4-6 \
  --auth-profile claude
```

The generator creates Claude Code manifests without a provider or OpenCode configuration file.
Provider is valid only with `--harness opencode`. The command refuses to overwrite an existing
configuration.

Pin the full Claude model name. An alias such as `opus` or `sonnet` resolves to whatever that alias
currently points at, which breaks reproducibility and fails the identity preflight.

The runner owns `--model`, `--fallback-model`, and `--output-format`; a treatment that lists any of
them in `arguments` is rejected at load time.

## Authentication

Claude Code authenticates against a first-party Anthropic account. For manual setup, give the user
the runner command without a provider argument:

```bash
./benchmarks/run.py auth login --harness claude-code --profile claude
```

The login writes project state, transcripts, and caches beside its credential file; the runner keeps
only the credential file and discards the rest.

In an agent-assisted flow, start the runner command, relay any device URL and one-time code, and
wait for the user to finish authorization. Never ask for or handle a password. If the flow requests
an API key rather than browser or device authorization, have the user execute the command directly.

After a newly completed login, verify only the matching profile and harness:

```bash
./benchmarks/run.py auth verify --harness claude-code --profile claude
```

Claude Code always bills a small auxiliary Haiku model beside the pinned one, so the source-free
identity preflight accepts that pair and rejects every other model. Reject an authentication or
subscription combination that cannot explicitly select the configured pinned model.

## Optional native integrations

For an MCP treatment, apply the shared [MCP treatment policy](../../treatments/mcp.md) and then the
[Claude Code MCP configuration](mcp.md).

For a reasoning-effort treatment, apply the shared
[reasoning-effort treatment policy](../../treatments/reasoning-effort.md) and then
[Claude Code reasoning effort](reasoning-effort.md).

Claude Code discovers skills in `workspace/.claude/skills/<name>` rather than the
`workspace/.agents/skills/<name>` path the other harnesses read; see
[skills](../../treatments/skills.md).

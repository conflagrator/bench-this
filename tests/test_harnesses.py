import pytest

from agent_bench.errors import IdentityMismatch
from agent_bench.harnesses import ClaudeCodeAdapter, CopilotAdapter, OpenCodeAdapter
from agent_bench.models import HarnessConfig


def config(tmp_path, harness="copilot", model="gpt-fixed", arguments=()):
    return HarnessConfig(
        root=tmp_path,
        id=f"{harness}-fixture",
        harness=harness,
        model=model,
        provider="github-copilot" if harness == "opencode" else None,
        agent="build" if harness == "opencode" else None,
        harness_config=tmp_path / "harness",
        workspace_config=tmp_path / "workspace",
        auth_profile="work",
        arguments=list(arguments),
    )


def claude_config(tmp_path, arguments=()):
    return config(
        tmp_path,
        harness="claude-code",
        model="claude-sonnet-4-6",
        arguments=arguments,
    )


def claude_result(*models):
    entries = ",".join(f'"{model}":{{"costUSD":0.1}}' for model in models)
    return '{"type":"result","modelUsage":{' + entries + "}}"


def test_copilot_command_pins_model_and_disables_remote(tmp_path):
    command = CopilotAdapter(config(tmp_path)).command("fix it")
    assert command[command.index("--model") + 1] == "gpt-fixed"
    assert "--no-ask-user" in command
    assert "--no-remote" in command
    assert "--output-format=json" in command


def test_opencode_identity_requires_provider_and_model(tmp_path):
    adapter = OpenCodeAdapter(config(tmp_path, "opencode"))
    adapter.verify_identity('{"providerID":"github-copilot","modelID":"gpt-fixed"}')
    with pytest.raises(IdentityMismatch):
        adapter.verify_identity('{"providerID":"openai","modelID":"gpt-fixed"}')


def test_opencode_preflight_enables_identity_logs(tmp_path):
    command = OpenCodeAdapter(config(tmp_path, "opencode")).preflight_command()
    assert "--print-logs" in command
    assert command[command.index("--log-level") + 1] == "INFO"


def test_opencode_rejects_unpinned_auxiliary_model(tmp_path):
    adapter = OpenCodeAdapter(config(tmp_path, "opencode"))
    logs = """message=stream providerID=github-copilot modelID=title-model small=true
message=stream providerID=github-copilot modelID=gpt-fixed small=false
"""
    with pytest.raises(IdentityMismatch, match="title-model"):
        adapter.verify_identity(logs)


def test_model_mismatch_is_fail_closed(tmp_path):
    adapter = CopilotAdapter(config(tmp_path))
    with pytest.raises(IdentityMismatch):
        adapter.verify_identity('{"model":"fallback-model"}')


def test_opencode_openai_identity_is_accepted_when_pinned(tmp_path):
    value = config(tmp_path, "opencode")
    value = HarnessConfig(**{**value.__dict__, "provider": "openai"})
    OpenCodeAdapter(value).verify_identity(
        '{"providerID":"openai","modelID":"gpt-fixed"}'
    )


def test_claude_code_command_pins_model_and_keeps_prompt_last(tmp_path):
    command = ClaudeCodeAdapter(claude_config(tmp_path)).command("fix it")
    assert command[0] == "claude"
    assert "--print" in command
    assert command[command.index("--model") + 1] == "claude-sonnet-4-6"
    assert command[command.index("--output-format") + 1] == "json"
    assert "--dangerously-skip-permissions" in command
    assert "--no-session-persistence" in command
    # Claude Code reads the prompt as a positional argument.
    assert command[-1] == "fix it"


def test_claude_code_treatment_arguments_precede_the_prompt(tmp_path):
    adapter = ClaudeCodeAdapter(claude_config(tmp_path, ["--effort", "high"]))
    command = adapter.command("fix it")
    assert command[command.index("--effort") + 1] == "high"
    assert command[-1] == "fix it"


def test_claude_code_accepts_the_pinned_model_beside_its_auxiliary_model(tmp_path):
    adapter = ClaudeCodeAdapter(claude_config(tmp_path))
    provider, model = adapter.verify_identity(
        claude_result("claude-haiku-4-5-20251001", "claude-sonnet-4-6")
    )
    assert (provider, model) == (None, "claude-sonnet-4-6")


def test_claude_code_rejects_a_substituted_main_model(tmp_path):
    adapter = ClaudeCodeAdapter(claude_config(tmp_path))
    with pytest.raises(IdentityMismatch):
        adapter.verify_identity(claude_result("claude-opus-4-1"))


def test_claude_code_rejects_an_unnamed_extra_model(tmp_path):
    adapter = ClaudeCodeAdapter(claude_config(tmp_path))
    with pytest.raises(IdentityMismatch, match="claude-opus-4-1"):
        adapter.verify_identity(
            claude_result("claude-sonnet-4-6", "claude-opus-4-1")
        )


def test_claude_code_identity_is_fail_closed_without_a_usage_report(tmp_path):
    adapter = ClaudeCodeAdapter(claude_config(tmp_path))
    with pytest.raises(IdentityMismatch):
        adapter.verify_identity('{"type":"result","result":"done"}')

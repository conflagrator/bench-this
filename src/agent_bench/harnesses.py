"""Construct pinned non-interactive commands and verify resolved model identity."""

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import CLAUDE_CODE_HARNESS, COPILOT_HARNESS, OPENCODE_HARNESS
from .errors import ConfigurationError, IdentityMismatch
from .models import HarnessConfig, Usage
from .telemetry import (
    extract_identities,
    extract_identity,
    extract_reported_models,
    parse_usage,
)


PREFLIGHT_PROMPT = "Reply with exactly BENCH_PREFLIGHT_OK. Do not read or write files."

# Claude Code routes small internal operations through a fixed auxiliary model
# regardless of --model, so its usage report always names a second model. A real
# preflight against Claude Code 2.1.138 with `--model claude-sonnet-4-6` reported
# modelUsage keys {"claude-haiku-4-5-20251001", "claude-sonnet-4-6"}. Treating the
# auxiliary entry as a substitution would fail every run, while accepting any
# unnamed extra model would hide a genuine fallback, so only this family passes.
CLAUDE_CODE_AUXILIARY_MODEL_PREFIXES = ("claude-haiku-",)


class HarnessAdapter(ABC):
    """Shared harness contract for command construction and telemetry handling."""

    def __init__(self, config: HarnessConfig):
        self.config = config

    @abstractmethod
    def command(self, prompt: str, workspace: str = "/workspace") -> List[str]:
        raise NotImplementedError

    @abstractmethod
    def environment(self) -> Dict[str, str]:
        raise NotImplementedError

    def preflight_command(self) -> List[str]:
        """Build the source-free canary command used for identity verification."""

        return self.command(PREFLIGHT_PROMPT)

    def parse_usage(self, stdout: str, stderr: str = "", telemetry: str = "") -> Usage:
        """Normalize telemetry from both output streams because CLIs use either."""

        return parse_usage(telemetry or f"{stdout}\n{stderr}")

    def telemetry_path(self, home: Path) -> Optional[Path]:
        """Return an optional harness-owned telemetry file inside the staged home."""

        return None

    def verify_identity(self, stdout: str, stderr: str = "") -> Tuple[Optional[str], str]:
        """Abort when the resolved model is missing or differs from the pin."""

        provider, model = extract_identity(f"{stdout}\n{stderr}")
        if model != self.config.model:
            raise IdentityMismatch(
                f"expected model {self.config.model!r}, harness reported {model!r}"
            )
        return provider, model


class CopilotAdapter(HarnessAdapter):
    """GitHub Copilot CLI programmatic-mode adapter."""

    def command(self, prompt: str, workspace: str = "/workspace") -> List[str]:
        """Grant autonomous local tools while disabling GitHub MCP and remote export."""

        return [
            "copilot",
            "--prompt",
            prompt,
            "--model",
            self.config.model,
            "--no-ask-user",
            "--output-format=json",
            "--allow-all-tools",
            "--allow-all-paths",
            "--deny-tool=github",
            "--no-remote",
            "--no-auto-update",
            *self.config.arguments,
        ]

    def environment(self) -> Dict[str, str]:
        """Return an allowlist rather than inheriting host provider credentials."""

        return {
            "HOME": "/home/bench",
            "COPILOT_HOME": "/home/bench/.copilot",
            "COPILOT_MODEL": self.config.model,
            "COPILOT_ALLOW_ALL": "true",
            "COPILOT_OTEL_FILE_EXPORTER_PATH": "/home/bench/copilot-otel.jsonl",
            "NO_COLOR": "1",
        }

    def telemetry_path(self, home: Path) -> Optional[Path]:
        """Locate Copilot's file exporter output after the container exits."""

        return home / "copilot-otel.jsonl"


class OpenCodeAdapter(HarnessAdapter):
    """OpenCode JSON-event adapter for explicitly allowlisted v1 providers."""

    def command(self, prompt: str, workspace: str = "/workspace") -> List[str]:
        """Build the provider-qualified, non-interactive OpenCode command."""

        return [
            "opencode",
            "run",
            "--format=json",
            "--model",
            self.config.qualified_model,
            "--agent",
            self.config.agent or "build",
            "--dir",
            workspace,
            *self.config.arguments,
            prompt,
        ]

    def environment(self) -> Dict[str, str]:
        """Point every OpenCode state directory at the disposable run home."""

        return {
            "HOME": "/home/bench",
            "XDG_CONFIG_HOME": "/home/bench/.config",
            "XDG_DATA_HOME": "/home/bench/.local/share",
            "XDG_CACHE_HOME": "/home/bench/.cache",
            "NO_COLOR": "1",
        }

    def preflight_command(self) -> List[str]:
        """Enable INFO logs because OpenCode JSON events omit resolved identity."""

        command = self.command(PREFLIGHT_PROMPT)
        return [*command[:-1], "--print-logs", "--log-level", "INFO", command[-1]]

    def verify_identity(self, stdout: str, stderr: str = "") -> Tuple[Optional[str], str]:
        """Verify provider as well as model to detect silent provider fallback."""

        identities = extract_identities(f"{stdout}\n{stderr}")
        if not identities:
            raise IdentityMismatch("OpenCode did not report a resolved provider/model identity")
        unexpected = [
            f"{provider}/{model}"
            for provider, model in identities
            if provider != self.config.provider or model != self.config.model
        ]
        if unexpected:
            raise IdentityMismatch(
                f"expected only {self.config.qualified_model!r}, harness also resolved: "
                + ", ".join(unexpected)
            )
        return identities[-1]


class ClaudeCodeAdapter(HarnessAdapter):
    """Claude Code CLI print-mode adapter for first-party Anthropic accounts."""

    def command(self, prompt: str, workspace: str = "/workspace") -> List[str]:
        """Grant autonomous tools while keeping the run disposable and pinned.

        The prompt stays last because Claude Code reads it as a positional
        argument, and the container already starts in the mounted workspace.
        """

        return [
            "claude",
            "--print",
            "--model",
            self.config.model,
            "--output-format",
            "json",
            "--dangerously-skip-permissions",
            "--no-session-persistence",
            *self.config.arguments,
            prompt,
        ]

    def environment(self) -> Dict[str, str]:
        """Return an allowlist; Claude Code resolves its state from HOME alone."""

        return {
            "HOME": "/home/bench",
            "NO_COLOR": "1",
        }

    def verify_identity(self, stdout: str, stderr: str = "") -> Tuple[Optional[str], str]:
        """Require the pinned model and reject any non-auxiliary substitution."""

        reported = extract_reported_models(f"{stdout}\n{stderr}")
        if not reported:
            raise IdentityMismatch("Claude Code did not report a resolved model identity")
        if self.config.model not in reported:
            raise IdentityMismatch(
                f"expected model {self.config.model!r}, harness reported {reported!r}"
            )
        unexpected = [
            model
            for model in reported
            if model != self.config.model
            and not model.startswith(CLAUDE_CODE_AUXILIARY_MODEL_PREFIXES)
        ]
        if unexpected:
            raise IdentityMismatch(
                f"expected only {self.config.model!r} and an auxiliary model, "
                "harness also resolved: " + ", ".join(unexpected)
            )
        return None, self.config.model


def adapter_for(config: HarnessConfig) -> HarnessAdapter:
    """Select one of the deliberately direct v1 harness branches."""

    if config.harness == COPILOT_HARNESS:
        return CopilotAdapter(config)
    if config.harness == OPENCODE_HARNESS:
        return OpenCodeAdapter(config)
    if config.harness == CLAUDE_CODE_HARNESS:
        return ClaudeCodeAdapter(config)
    raise ConfigurationError(f"unsupported harness: {config.harness}")

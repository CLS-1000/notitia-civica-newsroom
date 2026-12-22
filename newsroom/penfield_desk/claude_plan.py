"""Claude through the editor's own Claude membership, with no API key.

Automated mode uses it by itself. In manual mode the editor chooses it on a Claude
step with [Run With My Claude Membership].

`claude -p` is Claude Code run once with no screen. It is signed in with the
editor's plan, so it needs no API key and counts against that plan's limits.

The request holds text from outside sources, so the call gets no tools, no MCP
servers, no settings files and an empty working folder: Claude can answer and do
nothing else. The request goes in on stdin, never as an argument. API credentials
are taken out of its environment, or it would bill those instead of the plan.

A reply faces the same checks as one from the API or one the editor pastes.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from typing import Any, Final

from newsroom.penfield_desk.claude_drafter import REPO_ROOT, ClaudeDrafter, DraftError
from newsroom.penfield_desk.manual_drafter import (
    REPORT,
    SYSTEM_PROMPTS,
    has_api_key,
)
from spec1_bridge import model_config

TIMEOUT_SECONDS: Final = 600
_API_CREDENTIALS: Final = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def claude_command() -> str | None:
    """Where Claude Code is on this computer, or None."""
    return shutil.which("claude")


class ClaudePlanDrafter(ClaudeDrafter):
    """The desk's drafter, with `claude -p` in place of the API."""

    def ask(self, system: str, message: str, schema: dict[str, Any]) -> str:
        executable = claude_command()
        if executable is None:
            raise DraftError("Claude Code isn't installed on this computer")
        command = [
            executable,
            "-p",
            "--output-format",
            "json",
            "--model",
            model_config.load(REPO_ROOT).claude_writer_model,
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--no-session-persistence",
            "--system-prompt",
            system,
        ]
        request = (
            "Reply with only one JSON object matching this schema: no prose before "
            f"or after it, and no code fence.\n\n{json.dumps(schema, indent=2)}\n\n"
            f"{message}\n"
        )
        environment = {
            key: value
            for key, value in os.environ.items()
            if key not in _API_CREDENTIALS
        }
        with tempfile.TemporaryDirectory(prefix="desk-claude-") as folder:
            try:
                done = subprocess.run(
                    command,
                    input=request,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=TIMEOUT_SECONDS,
                    cwd=folder,
                    env=environment,
                    check=False,
                )
            except subprocess.TimeoutExpired as error:
                raise DraftError("Claude took too long to answer") from error
            except OSError as error:
                raise DraftError("Claude Code couldn't be started") from error
        try:
            reply = json.loads(done.stdout)
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            raise DraftError("Claude Code stopped without an answer")
        text = str(reply.get("result") or "").strip()
        # Signed out or over the limit, the message arrives in "result" and the
        # subtype still says success, so only is_error and the exit code count.
        if done.returncode != 0 or reply.get("is_error") is not False:
            raise DraftError(f"Claude Code said: {text[:200] or 'nothing'}")
        if not text:
            raise DraftError("Claude Code gave an empty answer")
        return text


def automated_drafter() -> ClaudeDrafter | None:
    """The API with a real key, else the editor's plan, else None (by hand)."""
    system_prompt = SYSTEM_PROMPTS[REPORT]
    if has_api_key():
        return ClaudeDrafter(system_prompt=system_prompt)
    if claude_command() is not None:
        return ClaudePlanDrafter(system_prompt=system_prompt)
    return None

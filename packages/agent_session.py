"""Match a native agent session across the MCP connection and its shell."""

import os


def session_key(params):
    # Codex sends the native thread on each call, even when a single stdio
    # process serves multiple threads. Never guess from a PID, cwd or screen.
    meta = params.get("_meta", {})
    if not isinstance(meta, dict):
        raise TypeError("invalid MCP metadata")
    thread = meta.get("threadId")
    if thread is not None:
        if not isinstance(thread, str) or not thread:
            raise ValueError("invalid MCP thread ID")
        return "codex:" + thread
    # Match the shell's choice when a nested CLI inherits its parent's IDs.
    active = os.getenv("FLEET_AGENT")
    for provider, name in (
        ("claude", "CLAUDE_CODE_SESSION_ID"),
        ("codex", "CODEX_THREAD_ID"),
        ("t3", "T3CODE_THREAD_ID"),
    ):
        if (not active or active == provider) and (value := os.getenv(name)):
            return f"{provider}:{value}"
    return None  # anonymous clients remain scoped to their stdio connection

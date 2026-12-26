"""gemini-bridge: delegated Antigravity (Gemini) agent sessions in git worktrees for MCP clients."""

__version__ = "0.2.0"


class BridgeError(ValueError):
    """A request the bridge refuses (bad path, unknown profile, size limit, ...)."""

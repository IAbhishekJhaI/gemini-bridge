"""gemini-bridge: read-only second opinions from Gemini for Claude Code and other MCP clients."""

__version__ = "0.2.0"


class BridgeError(ValueError):
    """A request the bridge refuses (bad path, unknown profile, size limit, ...)."""

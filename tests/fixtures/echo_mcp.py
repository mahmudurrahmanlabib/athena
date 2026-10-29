"""A tiny MCP server used by the MCP bridge tests."""

from mcp.server.mcpserver import MCPServer

server = MCPServer("echo")


@server.tool()
def echo(text: str) -> str:
    """Echo the text back."""
    return f"echo: {text}"


@server.tool()
def site_status(domain: str) -> str:
    """Pretend site status."""
    return f"{domain}: healthy"


if __name__ == "__main__":
    server.run()

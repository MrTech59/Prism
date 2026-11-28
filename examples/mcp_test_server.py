"""Minimal MCP server for testing Prism's MCP integration.

Run standalone:  python examples/mcp_test_server.py
Then add it in Settings -> MCP servers as a stdio server with
command = your python and args = [path/to/this/file].
"""
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("test-tools")


@mcp.tool()
def get_weather(city: str) -> str:
    """Get current weather for a city (fake data)."""
    return f"It is sunny and 22C in {city}."


@mcp.tool()
def add_numbers(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


if __name__ == "__main__":
    mcp.run()

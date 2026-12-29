"""Entrypoint del server MCP: arranca el transporte stdio."""
from whatsapp_mcp import prompts as _prompts  # noqa: F401  # registra los @mcp.prompt en `mcp`
from whatsapp_mcp import supervisor
from whatsapp_mcp.tools import mcp


def main():
    # El bridge es un proceso aparte que sobrevive a las actualizaciones del plugin.
    supervisor.start_background_update()
    # Initialize and run the server
    mcp.run(transport="stdio")

"""wp-bulk-mcp by DotXeven — WordPress bulk publishing for AI coding agents."""

from .server import mcp

__version__ = "1.0.0"
__author__ = "DotXeven"

__all__ = ["__author__", "__version__", "main", "mcp"]


def main() -> None:
    """Console and ``python -m wp_bulk_mcp`` entry point (stdio transport)."""
    mcp.run()

"""fieldroutes_mcp MCP — public surface.

NOTE: ``__version__`` is defined BEFORE any subpackage import. ``client.py``
imports ``from . import __version__`` (for the User-Agent header) so the
version must be resolvable at the moment ``client`` is loaded.
"""
__version__ = "0.1.0"

from .client import FieldroutesClient
from .exceptions import (
    FieldroutesAPIError,
    FieldroutesAuthError,
    FieldroutesConnectionError,
    FieldroutesError,
    FieldroutesNotFoundError,
    FieldroutesRateLimitError,
)
from .server import main, mcp

__all__ = [
    "FieldroutesAPIError",
    "FieldroutesAuthError",
    "FieldroutesClient",
    "FieldroutesConnectionError",
    "FieldroutesError",
    "FieldroutesNotFoundError",
    "FieldroutesRateLimitError",
    "main",
    "mcp",
]

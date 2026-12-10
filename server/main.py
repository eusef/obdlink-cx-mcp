"""Entry point for the Claude Desktop extension: see obdlink_cx_mcp.mcpb.

The extension's uv environment holds only the dependencies (pyproject.toml sets
``[tool.uv] package = false``), so the package is imported from ``src/`` next to this file.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from obdlink_cx_mcp.mcpb import main

raise SystemExit(main())

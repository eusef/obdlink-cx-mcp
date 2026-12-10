"""Launcher for the Claude Desktop extension (MCP Bundle, ``manifest.json``).

Claude Desktop passes the extension's settings as environment variables, rendering a
boolean as ``"true"``/``"false"`` and leaving an unset optional value as the literal
``${user_config.<key>}``. This maps them onto the server's own variables, then serves
over stdio. Only the exact string ``"true"`` enables UDS reads; clearing codes and raw
commands are never enabled from the extension, even if Claude Desktop's own environment
carries their variables.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from .cli import main as cli_main
from .safety import ENV_ALLOW_CLEAR, ENV_ALLOW_RAW, ENV_ALLOW_UDS_READ

ENV_ADDRESS = "OBDCX_ADDRESS"
ENV_SIM = "OBDCX_SIM"
MCPB_ADDRESS = "OBDCX_MCPB_ADAPTER_ADDRESS"
MCPB_ALLOW_UDS_READ = "OBDCX_MCPB_ALLOW_UDS_READ"


def _setting(environ: Mapping[str, str], name: str) -> str:
    """The setting's value, or "" when it is missing or was never substituted."""
    value = (environ.get(name) or "").strip()
    return "" if value.startswith("${") else value


def server_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """The environment for the server process, derived from the extension's settings."""
    # The extension's settings decide these; inherited values never leak through.
    # The simulator is never served in place of the car.
    dropped = (MCPB_ADDRESS, MCPB_ALLOW_UDS_READ, ENV_ADDRESS, ENV_SIM, ENV_ALLOW_CLEAR,
               ENV_ALLOW_RAW)
    env = {k: v for k, v in environ.items() if k not in dropped}
    address = _setting(environ, MCPB_ADDRESS)
    if address:
        env[ENV_ADDRESS] = address
    if _setting(environ, MCPB_ALLOW_UDS_READ) == "true":
        env[ENV_ALLOW_UDS_READ] = "1"
    else:
        env.pop(ENV_ALLOW_UDS_READ, None)  # the extension's switch decides
    return env


def main() -> int:
    env = server_environment(os.environ)
    os.environ.clear()
    os.environ.update(env)
    return cli_main(["serve"])

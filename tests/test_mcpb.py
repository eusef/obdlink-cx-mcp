"""Claude Desktop extension: manifest consistency and the settings-to-environment launcher."""

import json
import re
import tomllib
from pathlib import Path

import pytest

from obdlink_cx_mcp import mcpb

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = json.loads((ROOT / "manifest.json").read_text("utf-8"))
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))


def test_manifest_matches_the_package():
    assert MANIFEST["manifest_version"] == "0.4"
    assert MANIFEST["version"] == PYPROJECT["project"]["version"]
    assert MANIFEST["compatibility"]["runtimes"]["python"] == \
        PYPROJECT["project"]["requires-python"]
    server = MANIFEST["server"]
    assert server["type"] == "uv"
    assert (ROOT / server["entry_point"]).is_file()
    assert server["mcp_config"]["args"][-1] == server["entry_point"]
    assert set(server["mcp_config"]["env"]) == {mcpb.MCPB_ADDRESS, mcpb.MCPB_ALLOW_UDS_READ}


def test_manifest_settings_default_to_safe_values():
    settings = MANIFEST["user_config"]
    assert settings["adapter_address"]["default"] == ""
    assert settings["allow_uds_read"] == {**settings["allow_uds_read"], "type": "boolean",
                                          "default": False}
    text = json.dumps(MANIFEST)
    assert "OBDCX_ALLOW_CLEAR" not in text and "OBDCX_ALLOW_RAW" not in text


def test_bundle_ignore_keeps_build_inputs_and_drops_dev_files():
    lines = (ROOT / ".mcpbignore").read_text("utf-8").splitlines()
    patterns = [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")]
    for pattern in (".venv/", "tests/", "docs/", "scripts/", "*.mcpb", "logs/", "*.jsonl",
                    ".env*", "*.pem", "*.p8", "*.p12", "*.key", ".claude/", "CLAUDE.md",
                    "AGENTS.md", "node_modules/"):
        assert pattern in patterns
    for kept in ("README.md", "LICENSE", "pyproject.toml", "uv.lock", "src/", "server/"):
        assert kept not in patterns


def test_bundle_runs_with_the_committed_lockfile_and_builds_nothing():
    args = MANIFEST["server"]["mcp_config"]["args"]
    assert "--frozen" in args and "--no-build" in args
    assert "Apple Silicon" in MANIFEST["description"]
    assert PYPROJECT["tool"]["uv"]["package"] is False
    lock = tomllib.loads((ROOT / "uv.lock").read_text("utf-8"))
    project = next(p for p in lock["package"] if p["name"] == "obdlink-cx-mcp")
    assert project["source"] == {"virtual": "."}  # not built or installed by uv
    assert all("hatchling" not in p["name"] for p in lock["package"])


def _requirement(text: str) -> tuple[str, frozenset[str]]:
    name, spec = re.fullmatch(r"([A-Za-z0-9_.-]+)\s*(.*)", text.strip()).groups()
    return name.lower(), frozenset(p.strip() for p in spec.split(",") if p.strip())


def test_lockfile_matches_pyproject_dependencies():
    lock = tomllib.loads((ROOT / "uv.lock").read_text("utf-8"))
    project = next(p for p in lock["package"] if p["name"] == "obdlink-cx-mcp")
    locked = {_requirement(d["name"] + d.get("specifier", ""))
              for d in project["metadata"]["requires-dist"] if "marker" not in d}
    assert locked == {_requirement(d) for d in PYPROJECT["project"]["dependencies"]}, \
        "pyproject.toml dependencies changed: run `uv lock` and commit uv.lock"


def test_entry_point_imports_the_package_from_src():
    text = (ROOT / "server" / "main.py").read_text("utf-8")
    assert '"src"' in text and text.index("sys.path.insert") < text.index("import main")


@pytest.mark.parametrize(("value", "enabled"), [
    ("true", True), ("false", False), ("True", False), ("1", False), ("", False),
    ("${user_config.allow_uds_read}", False),
])
def test_only_exact_true_enables_uds_reads(value, enabled):
    env = mcpb.server_environment({mcpb.MCPB_ALLOW_UDS_READ: value,
                                   "OBDCX_ALLOW_UDS_READ": "1"})
    assert (env.get("OBDCX_ALLOW_UDS_READ") == "1") is enabled
    assert mcpb.MCPB_ALLOW_UDS_READ not in env


@pytest.mark.parametrize(("value", "expected"), [
    ("  FC000000-0000-0000-0000-000000000000 ", "FC000000-0000-0000-0000-000000000000"),
    ("", None), ("${user_config.adapter_address}", None),
])
def test_adapter_address(value, expected):
    env = mcpb.server_environment({mcpb.MCPB_ADDRESS: value, "PATH": "/usr/bin",
                                   "OBDCX_ADDRESS": "inherited-from-desktop"})
    assert env.get("OBDCX_ADDRESS") == expected
    assert env["PATH"] == "/usr/bin" and mcpb.MCPB_ADDRESS not in env


def test_clear_raw_and_simulator_are_never_set_even_if_inherited():
    env = mcpb.server_environment({mcpb.MCPB_ALLOW_UDS_READ: "true", "OBDCX_SIM": "1",
                                   "OBDCX_ALLOW_CLEAR": "1", "OBDCX_ALLOW_RAW": "1"})
    assert "OBDCX_ALLOW_CLEAR" not in env and "OBDCX_ALLOW_RAW" not in env
    assert "OBDCX_SIM" not in env
    assert env["OBDCX_ALLOW_UDS_READ"] == "1"


def test_readme_download_links_match_the_manifest_version():
    version = json.loads((ROOT / "manifest.json").read_text("utf-8"))["version"]
    readme = (ROOT / "README.md").read_text("utf-8")
    links = re.findall(r"releases/download/v([^/]+)/obdlink-cx-mcp-([^/\s\")]+)\.mcpb", readme)
    assert links, "README has no download link for the extension"
    assert all(tag == version and name == version for tag, name in links)

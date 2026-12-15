"""Standalone local diagnostics script for System Operator."""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
import sys
from pathlib import Path

SUPPORTED_PLUGIN_KEYS = frozenset(
    {
        "name",
        "displayName",
        "version",
        "description",
        "logo",
        "suggestedPrompts",
        "author",
        "homepage",
        "repository",
        "disabled",
    }
)


def _validate_manifests(repo_root: Path) -> list[str]:
    errors: list[str] = []
    plugin_path = repo_root / "plugin.json"
    mcp_path = repo_root / "mcp_config.json"

    if not plugin_path.is_file():
        errors.append(f"Missing plugin manifest: {plugin_path}")
    else:
        try:
            pdata = json.loads(plugin_path.read_text(encoding="utf-8"))
            if not isinstance(pdata, dict):
                errors.append("plugin.json must be a JSON object.")
            else:
                if not pdata.get("name"):
                    errors.append("plugin.json is missing required 'name' field.")
                unknown = sorted(set(pdata.keys()) - SUPPORTED_PLUGIN_KEYS)
                if unknown:
                    errors.append(f"plugin.json contains unsupported Antigravity keys: {', '.join(unknown)}")
                logo = pdata.get("logo")
                if logo and not (repo_root / str(logo)).is_file():
                    errors.append(f"plugin.json logo path not found: {logo}")
        except Exception as exc:
            errors.append(f"Failed to parse plugin.json: {exc}")

    if not mcp_path.is_file():
        errors.append(f"Missing MCP config: {mcp_path}")
    else:
        try:
            mdata = json.loads(mcp_path.read_text(encoding="utf-8"))
            servers = mdata.get("mcpServers") if isinstance(mdata, dict) else None
            if not isinstance(servers, dict) or not servers:
                errors.append("mcp_config.json must define a non-empty 'mcpServers' object.")
            else:
                for name, cfg in servers.items():
                    if not isinstance(cfg, dict) or (not cfg.get("command") and not cfg.get("url")):
                        errors.append(f"mcpServers['{name}'] must define 'command' or 'url'.")
        except Exception as exc:
            errors.append(f"Failed to parse mcp_config.json: {exc}")

    return errors


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    server_dir = repo_root / "server"
    uv_bin = shutil.which("uv")
    installed_dir = Path.home() / ".gemini" / "config" / "plugins" / "system-operator"

    print(f"OS: {platform.system()} {platform.release()}")
    print(f"Python: {sys.version.split()[0]}")
    print(f"uv: {uv_bin or 'NOT FOUND'}")
    print(f"Plugin root: {repo_root}")
    print(f"Installed copy present: {installed_dir.is_dir()} ({installed_dir})")

    manifest_errors = _validate_manifests(repo_root)
    if manifest_errors:
        for err in manifest_errors:
            print(f"ERROR: {err}")
        return 1

    if not server_dir.is_dir() or not (server_dir / "pyproject.toml").is_file():
        print(f"ERROR: Server directory or pyproject.toml missing at {server_dir}")
        return 1

    if not uv_bin:
        print("ERROR: 'uv' is required to run the local MCP server. Install from https://docs.astral.sh/uv/")
        return 1

    try:
        proc = subprocess.run(
            [uv_bin, "run", "--frozen", "--directory", str(server_dir), "system-operator-mcp", "doctor"],
            check=False,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        print("ERROR: 'system-operator-mcp doctor' timed out after 60s.")
        return 1
    except OSError as exc:
        print(f"ERROR: Failed to invoke uv: {exc}")
        return 1
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())

<div align="center">

<img src="assets/logo.svg" alt="System Operator Logo" width="128" height="128" />

# System Operator

**A universal plugin & MCP server to control your local system cleanly.**

[![License: MIT](https://img.shields.io/badge/License-MIT-0EA5E9.svg?style=flat-square)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-2563EB.svg?style=flat-square)](#requirements)
[![MCP](https://img.shields.io/badge/MCP-Any%20Agent%20%2F%20LLM-38BDF8.svg?style=flat-square)](#install)

</div>

---

System Operator pairs hybrid task routing with a local Windows UI Automation MCP server — using shell/files and browser tools first, and stepping in with background-first desktop control (plus a pulsing Antigravity-blue overlay & cursor) only when a native app needs it. Works with **Antigravity, Claude Code, Gemini CLI, Cursor, Codex, Windsurf, Cline, VS Code**, or any MCP-compatible LLM.

## Requirements

- **OS:** Windows 10 / 11
- **Runtime:** [`uv`](https://docs.astral.sh/uv/) (manages Python 3.11+ and dependencies automatically)

## Install

<details open>
<summary><b>Option 1 — PowerShell Installer (Antigravity, Claude Code, Gemini CLI, Codex, Cursor)</b></summary>

```powershell
git clone https://github.com/lowdevco/system-operator.git
cd system-operator

# Antigravity (default)
.\scripts\install-local.ps1

# Or target another agent: claude | gemini | codex | cursor | mcp-json
.\scripts\install-local.ps1 -Agent claude
```

</details>

<details>
<summary><b>Option 2 — Any MCP Client (Zero-Clone via <code>uvx</code>)</b></summary>

Add this to your client's MCP config (`claude_desktop_config.json`, `.mcp.json`, Cursor, Windsurf, Cline, VS Code, etc.) and pair with [AGENTS.md](AGENTS.md) / [SKILL.md](skills/system-operator/SKILL.md):

```json
{
  "mcpServers": {
    "desktop": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/lowdevco/system-operator#subdirectory=server",
        "system-operator-mcp"
      ]
    }
  }
}
```

</details>

<details>
<summary><b>Option 3 — Antigravity / Claude / Gemini CLI Native Plugin Install</b></summary>

- **Antigravity:** `agy plugin install https://github.com/lowdevco/system-operator` (or copy into `.agents/plugins/system-operator/`)
- **Claude Code:** `claude --plugin-dir ./system-operator` (uses `.claude-plugin/plugin.json` + `.mcp.json`)
- **Gemini CLI:** `gemini extensions install https://github.com/lowdevco/system-operator` (uses `gemini-extension.json` + `GEMINI.md`)
- **Codex CLI (`~/.codex/config.toml`):** Set `startup_timeout_sec = 30` under `[mcp_servers.desktop]` (run `.\scripts\install-local.ps1 -Agent codex` to print the exact TOML block)

</details>

## Tools

| Category | MCP Tools |
| :--- | :--- |
| **Inspect & Wait** | `health_check`, `list_apps`, `list_windows`, `capture` (`ax` \| `som` \| `vision`, `region`, `popups`), `wait_for` (`text`, `text_gone`, `visual_change`), `focus_window`, `launch_app` |
| **Interact** | `hover`, `click`, `set_value`, `type_text`, `press_key`, `scroll` (`until_text`), `drag`, `run_steps` |

Optional environment variables: `SYSTEM_OPERATOR_OVERLAY=0` (disable glow & cursor), `SYSTEM_OPERATOR_TEXT_ONLY=1` (omit images for text-only models behind routers like OmniRoute), or `SYSTEM_OPERATOR_ALLOW_SENSITIVE=1` (opt into sensitive-window prompts).

## Diagnostics & Tests

```powershell
python .\scripts\doctor.py

uv sync --directory .\server --extra dev
uv run --directory .\server pytest -v
```

---

<div align="center">

Built by [@lowdevco](https://github.com/lowdevco) · [MIT License](LICENSE)

</div>

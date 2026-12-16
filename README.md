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

```powershell
# Install uv via WinGet
winget install --id=astral-sh.uv -e

# Or via PowerShell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

> Restart your terminal or AI client after installing `uv` so it is available on `PATH`.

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

If PowerShell blocks running `.ps1` scripts on your machine, run with `-ExecutionPolicy Bypass`:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-local.ps1

# Or with a target agent (antigravity | claude | gemini | codex | cursor | mcp-json)
powershell -ExecutionPolicy Bypass -File .\scripts\install-local.ps1 -Agent claude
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
| **Inspect & Wait** | `health_check`, `list_apps`, `list_windows`, `capture` (`ax` \| `som` \| `vision`, `query` with section expansion, `region`, `ocr`, `popups`), `wait_for` (`text`, `text_gone`, `visual_change`, `tree_change`, `abort_on`), `focus_window`, `launch_app` |
| **Interact** | `act` (`click`, `type_text`, `press_key`, `set_value`, `scroll` with `until_text`, `drag`, `hover`, `file_dialog`; returns a diff of what changed), `run_steps` (validated batches, or long `plan_file` runs with a resumable ledger) |

**Human control:** while the agent acts, a control bar (Pause / Resume / Stop) appears at the top of the screen, and pressing **Esc** stops the agent. Both are excluded from screenshots, and only the person at the desk can resume. Refused actions return `paused_by_user` / `stopped_by_user`.

**Speed log:** every call's duration and the gap before it (model time) is written locally, without any screen text, to `%LOCALAPPDATA%\system-operator\timings.jsonl`. Summarize it with `python scripts/timings.py`.

Optional environment variables:

| Variable | Effect |
| :--- | :--- |
| `SYSTEM_OPERATOR_OVERLAY=0` | Disable glow, pointer, control bar and Esc stop |
| `SYSTEM_OPERATOR_CONTROL_BAR=0` / `SYSTEM_OPERATOR_ESC_STOP=0` | Disable only the control bar / only the Esc stop |
| `SYSTEM_OPERATOR_PARK_CURSOR=0` | Leave the real pointer where foreground clicks landed (default: put it back) |
| `SYSTEM_OPERATOR_PASTE_MIN_CHARS=120` | Text at least this long is pasted via the clipboard (restored afterwards) instead of typed |
| `SYSTEM_OPERATOR_TIMINGS=0` / `SYSTEM_OPERATOR_TIMINGS_FILE=path` | Disable or relocate the local timing log |
| `SYSTEM_OPERATOR_TEXT_ONLY=1` | Omit images for text-only models behind routers like OmniRoute |
| `SYSTEM_OPERATOR_ALLOW_SENSITIVE=1` | Opt into sensitive-window prompts |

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

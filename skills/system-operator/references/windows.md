# Windows Platform Guide

Details on how `system-operator-mcp` drives Windows 10/11 desktops via UI Automation (UIA) and Win32.

## Interactive Session Requirement (Session 0 Isolation)

- Windows services and non-interactive SSH sessions run in **Session 0** without access to `WinSta0\Default`.
- Run `health_check()` (or `uv run --directory server system-operator-mcp doctor`) to verify `interactive_desktop: true` and `uia_ready: true`.
- A locked workstation switches away from `Default` to `Winlogon`—desktop automation stops until the user unlocks the screen.

## Background Delivery Mechanics

- **Observation (`PrintWindow`):** In `som` and `vision` modes, `capture()` attempts Win32 `PrintWindow(..., PW_RENDERFULLCONTENT)` so covered windows can be captured without raising them. If a GPU-accelerated surface (e.g., Steam/CEF/Electron) returns a uniform blank frame, it falls back to `screen_crop` and warns when not foreground; call `focus_window(window_id=..., raise_window=True)` before re-capturing pixels so occluding windows aren't captured. Minimized windows skip image capture until restored.
- **Action (`UIA` + child `HWND`):**
  - `click` background supports left single-clicks (`button="left", clicks=1`), trying UIA `TogglePattern`, `SelectionItemPattern`, `InvokePattern`, and `ExpandCollapsePattern` (falling through on `COMError`), then child `PostMessage` (refused on minimized or top-level `Window`/`TitleBar` HWNDs). Native Win32/WinForms push buttons skip UIA Invoke and get a posted `BM_CLICK`: Invoke runs their handler synchronously, so a button that opens a modal dialog would block UIA for that app until the dialog closed. A UIA call that times out is reported as `unverifiable` (the app is busy) and is never followed by a second click. Right/middle/double-clicks and coordinate clicks require `delivery_mode="foreground"`.
  - `set_value` tries `ValuePattern.SetValue` (checking `CurrentIsReadOnly`) with read-back, then `WM_SETTEXT` strictly on child `Edit`/`ComboBox`/`RichEdit` HWNDs. Non-password read-back mismatches return `code="verification_failed"` (`effect="suspected_noop"`); `delivery_mode="foreground"` delegates to foreground `act(action="type_text", ..., clear_first=True)`. Note Electron/WebView2/CEF inputs may ignore JS `input`/`keyup` handlers on `ValuePattern`/`WM_SETTEXT` even when read-back matches—use `act(action="type_text", ..., delivery_mode="foreground")` instead.
  - `press_key` defaults `delivery_mode=None` (auto-tries `background`, falls back to `foreground` `SendInput`).
  - `scroll` tries UIA `ScrollPattern` (checking `CurrentVerticallyScrollable`/`CurrentHorizontallyScrollable`) or `WM_MOUSEWHEEL`/`WM_MOUSEHWHEEL` on child/container/window HWNDs; CEF/Electron panes or occluded `screen_crop` (`details.occluded_screen_crop: True`) should escalate to `delivery_mode="foreground"`.
- **Foreground restoration:** When `delivery_mode="foreground"` is used with `bring_to_front=False` (default on `click`, `type_text`, `press_key`, `scroll`, `drag`), the backend records `GetForegroundWindow()` before `SendInput` and restores it afterward (except when `prev_fg` is already the target window). `hover` defaults to `bring_to_front=True` (and `act(action="hover", ..., bring_to_front=False, capture_after=True)` captures before restoring focus). `launch_app` defaults to `keep_background=True` and restores minimized reused/spawned windows with `SW_SHOWNOACTIVATE`. For multi-step foreground menus/dropdowns, pass `bring_to_front=True` on intermediate steps so restoring focus doesn't close the menu before the next step.

## UIPI (User Interface Privilege Isolation)

- A standard-integrity Antigravity / MCP server process (`server_elevated: false`) can often **read** the UIA tree of an Administrator window (`is_elevated: true`), while Windows blocks input (`SendInput` / `PostMessage` / UIA patterns).
- The server checks target process elevation (on elements, screen points via `WindowFromPoint` + `GetAncestor(GA_ROOT)`, and both `drag` endpoints) and returns `code: "uipi_denied"` so you fail fast rather than looping. Note that Protected Process Light (PPL) and anti-cheat game processes return `ERROR_ACCESS_DENIED (5)` on `OpenProcess`/`OpenProcessToken` and are also flagged as elevated (`uipi_denied`). Ask the user to perform elevated/anti-cheat actions directly or launch Antigravity with matching privileges if appropriate.
- Sensitive apps (`1password.exe`, `bitwarden.exe`, `keepass*.exe`, `credentialuibroker.exe`, `consent.exe`, etc.) are hard-blocked (`blocked_sensitive_app`) unless `SYSTEM_OPERATOR_ALLOW_SENSITIVE=1` is set; even then, Secure Desktop (`Winlogon` for UAC/credential prompts) leaves `interactive_desktop: false` and causes `focus_failed` / `uipi_denied`.

## Multi-DPI and Multi-Window Apps

- The server enables per-monitor DPI awareness (`SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)` with `SetProcessDpiAwareness(2)` fallback) so UIA rectangles, `GetWindowRect`, and virtual-desktop `SendInput` coordinates share the same physical pixel space.
- If a screenshot is downscaled (width > 1280px), `capture` reports a scaling warning with image and `capture_bounds` dimensions. Pass `coordinate_space="image"` (with `snapshot_id`, or auto-resolved per window) to auto-scale coordinates cleanly, or prefer element handles (`s1:4`) whenever available.
- If an app owns multiple windows (or UWP `ApplicationFrameHost.exe` hosts multiple views), call `list_windows(app=..., include_minimized=True)` and pass the exact `window_id` (`0x...`) to `capture` and actions. Floating popup surfaces (`#32768`, `#32770`, `PopupHost`, `Chrome_WidgetWin_2`)—even titleless ones—can be captured directly via `capture(window_id=popup_id)`.

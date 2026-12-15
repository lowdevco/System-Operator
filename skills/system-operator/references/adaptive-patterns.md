# Adaptive UI Analysis & Recovery Patterns

Guidelines synthesized from desktop automation agent research (`microsoft/UFO`, `trycua/cua`, `anthropic-quickstarts`, `vercel-labs/agent-desktop`) tailored for `system-operator`.

## 1. Observe → Reflect → Act → Verify Loop

Never treat an unfamiliar desktop workflow as an open-loop sequence of coordinates or fixed steps. On every turn where UI state can branch:

1. **Observe the actual state:** Pass explicit `app="..."` or `window_id="..."` to `capture(mode="ax")` (or `capture(mode="som")` when custom canvases lack UIA names)—omitting both captures the current foreground window. Use `since="latest"` for incremental diffs after an initial full capture (`since="latest"` forwards handle aliases for unchanged controls while returning only changed/added elements).
2. **Reflect before picking an action:**
   - Check `popups` in the `capture` payload first. Floating dialogs, autocomplete menus, and native prompts (`#32770`, `#32768`, `PopupHost`, `Chrome_WidgetWin_2`) render in separate `HWND`s outside the main window tree and block clicks underneath; pass that popup `window_id` to `capture()` directly (titled and titleless visible popups are supported). In-DOM Electron/CEF overlays live inside the main window tree rather than `popups`.
   - Check whether `truncated: true` or empty names indicate BFS limits, a virtualized list, or a custom Electron/Qt/GPU canvas.
3. **Act with the narrowest deterministic mechanism.**
4. **Verify outcome explicitly:** Read `effect`, `verified`, `details.at_end`, and the `capture_after` diff every `act` returns (an empty diff after a click usually means it did nothing).

## 2. Handling Search Aliasing & Input Normalization

Messaging apps, launchers, libraries, and settings panels transform typed queries before displaying results:

- **Contact & Account Aliases:** Entering a raw phone number, handle, or email address often displays a saved contact display name instead of echoing your digits/email. After typing into search:
  - In Electron/WebView2/CEF apps (WhatsApp, Steam, Discord), `set_value` may fail with `verification_failed` on controlled inputs or report `confirmed` read-back without firing JS `input`/`keyup` search handlers—use `act(action="type_text", ..., clear_first=True, delivery_mode="foreground")` when live search/buttons fail to update.
  - Do **not** press `Enter` blindly unless the UX guarantees selecting the right item.
  - Capture the surfaced results (`capture(window_id=..., mode="ax")` or `mode="som"`), inspect matched items and subtitle/secondary text, and verify you have the intended candidate.
  - After selecting an item, **confirm the opened pane header** before composing or sending a message.
- **Ambiguity Stop Rule:** If zero matches appear (check spelling, clear search box first) or multiple distinct candidates match, capture and ask the user rather than guessing.

## 3. Multi-Vector Action Pivoting (Max 2 Attempts Per Vector)

When a control fails to respond, climb the unified escalation ladder rather than repeating the same call:

1. **Vector A — Background UIA Handle:** `act(action="click", element="s1:4")` or `act(action="set_value", ...)`.
2. **Vector B — Foreground Element, Typing, or Keyboard Selection:** Escalate the element to `act(action="click", element="s1:4", delivery_mode="foreground")` / `act(action="type_text", ..., delivery_mode="foreground")`, or use keyboard selection on Electron/React/WinUI dropdowns (`act(action="press_key", "down", window_id=..., bring_to_front=True)` -> `act(action="press_key", "enter", window_id=..., bring_to_front=False)`) and app shortcuts (`ctrl+f`, `ctrl+k`, `alt`, `tab`, `escape`). Pass `bring_to_front=True` on intermediate foreground steps so `restore_foreground` doesn't close dropdowns or blur search boxes before the next step!
3. **Vector C — Foreground Pixel Click + `som` Cross-Check:** If `capture` reports `capture_source == "screen_crop"` on a covered GPU window, call `focus_window(window_id=..., raise_window=True)` first so overlapping windows aren't captured. Then capture with `mode="som"` (or cropped `region=[x,y,w,h]`), verify the visual hit area, and click with `coordinate=[x, y], coordinate_space="image", snapshot_id=..., delivery_mode="foreground"`.
4. **Vector D — Native I/O / User Handoff:** On `escalation.recommended == "native_io"` (swallowed keystrokes) or `code == "uipi_denied"` (elevated/PPL window), stop GUI retries immediately and fall back to CLI/files or ask the user directly.

Never retry the exact same failing vector more than twice (the server stops at `max_consecutive_noops=3` with `loop_detected`); diagnose why the surface didn't change (popup blocking, stale snapshot, focus outside pane, or wrong `window_id`).

## 4. Virtualized & Infinite Lists

Desktop libraries (Steam, Spotify, file managers, Slack/Discord, Settings) frequently virtualize off-screen rows so UIA only exposes visible items:

- **Filter/Sort First:** Toggle built-in filters (e.g., `"Installed"`, `"Ready to Play"`, `"Unread"`) or use the in-app search bar (`ctrl+f`) before scrolling.
- **Anchored Scroll Over Blind Scroll:** Pass `until_text="<target>"` and `amount=10..15` (default `3` is too small for long lists; clamped at `15` steps) to `act(action="scroll", ...)`:
  - Matches visible (`not offscreen`), non-role UIA text up to depth `32`, returning immediately once `<target>` appears (`details.found == True`).
  - Stops early when `details.at_end == True` (scrollable UIA `ScrollPattern` percent hits boundary or stalls twice, or consecutive background/foreground wheel captures show no visual change).
  - On CEF/Electron lists (Steam, Spotify, Discord) lacking `ScrollPattern`—or when `details.occluded_screen_crop == True`—pass `delivery_mode="foreground"` with the list `element` or `coordinate`.
- **Respect `details.found` & `details.at_end`:** `act(action="scroll", until_text=...)` returns `ok: true` even when `<target>` wasn't found; always inspect `details.found` and `details.at_end`, and never keep scrolling past `at_end: true` expecting hidden entries to materialize—switch filters, scroll the opposite way, or capture in `som` mode.

## 5. Partial Trees & Visual-Only / Async Canvases

- **Shallow/Truncated Tree (`truncated: true` or missing inner buttons):** Re-capture with higher `max_depth` (up to `32`) **combined with** `query="..."` and/or higher `max_elements` (up to `500`), since BFS stops after `max(1800, max_elements * 15)` visited nodes (`250` children/container, `2.5s` timeout).
- **Ownerless/Custom-Painted Controls (CapCut, Figma, Electron/CEF/Games):** Switch to `capture(mode="som")` (or `mode="vision"` with a cropped `region`, raising occluded GPU windows with `focus_window(raise_window=True)` first if `screen_crop`) and pass `coordinate_space="image", snapshot_id=..., delivery_mode="foreground"` (on `click`/`type_text`/`scroll`; `hover`/`drag` already default to `foreground`).
- **Visual-Only Loading / Renders / Exports:** Use `wait_for(window_id=..., visual_change=True, timeout_ms=..., poll_interval_ms=...)` instead of blind sleep loops. All supplied conditions (`visual_change`, `text_gone`, `text`) must hold before returning; because `visual_change=True` triggers on the first visual delta (>24px) from start, pair it with `text="..."` or `text_gone="..."` whenever an animated spinner or progress bar is visible.

## 6. Batching Discipline (`run_steps`)

- **Use `run_steps` for static, predictable UIs:** Launch (+ `wait_for(text=...)` for async UWP/Electron startup) + fixed toolbar clicks + deterministic form entries (max 15 steps; `focus_window` and `capture` are not valid step tools, and step-level `capture_after` is stripped).
- **Avoid `run_steps` across dynamic transitions:** Never batch `type_text` into a search box immediately followed by clicking row 1 or typing a message body without observing which contact/item actually opened in between. Note `act(action="scroll", until_text=...)` still returns `ok: true` on miss—inspect `results[i].details.found` rather than assuming batch continuation means found.

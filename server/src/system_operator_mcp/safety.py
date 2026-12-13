"""Safety guardrails, shortcut filtering, sensitive-window blocks, and loop budgets."""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field


class SafetyViolation(Exception):
    """Raised when an operation violates a safety policy."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


SENSITIVE_PROCESSES = frozenset(
    {
        "1password.exe",
        "bitwarden.exe",
        "keepass.exe",
        "keepassxc.exe",
        "lastpass.exe",
        "dashlane.exe",
        "enpass.exe",
        "nordpass.exe",
        "roboform.exe",
        "credentialuibroker.exe",
        "consent.exe",
        "secedit.exe",
        "logonui.exe",
    }
)

SENSITIVE_TITLE_PATTERNS = (
    re.compile(r"\b1password\b", re.IGNORECASE),
    re.compile(r"\bbitwarden\b", re.IGNORECASE),
    re.compile(r"\bkeepass(xc)?\b", re.IGNORECASE),
    re.compile(r"\blastpass\b", re.IGNORECASE),
    re.compile(r"\bdashlane\b", re.IGNORECASE),
    re.compile(r"\bwindows security\b", re.IGNORECASE),
    re.compile(r"\buser account control\b", re.IGNORECASE),
    re.compile(r"\bbitlocker\b", re.IGNORECASE),
)

BLOCKED_SHORTCUTS = frozenset(
    {
        "ctrl+alt+del",
        "ctrl+alt+delete",
        "ctrl+alt+end",
        "win+l",
        "ctrl+alt+l",  # common Linux lock screen
        "ctrl+cmd+q",  # macOS lock screen
        "alt+shift+cmd+backspace",  # macOS force empty trash (canonicalized from cmd+shift+option+backspace)
    }
)

DANGEROUS_TEXT_PATTERNS = (
    (
        re.compile(
            r"\b(curl|wget)\b[^|\n]*\|\s*(?:[^\s|;&]+/)?(?:ba|z|da|a|k)?sh\b"
            r"|\b(curl|wget)\b[^|\n]*\|\s*(?:pwsh|powershell(?:\.exe)?|python[23]?)\b",
            re.IGNORECASE,
        ),
        "Piping remote download directly to a shell or interpreter is blocked.",
    ),
    (
        re.compile(
            r"\b(irm|invoke-restmethod|iwr|invoke-webrequest)\b[^|\n]*\|\s*(iex|invoke-expression)\b",
            re.IGNORECASE,
        ),
        "Piping remote script directly into Invoke-Expression is blocked.",
    ),
    (
        re.compile(
            r"\brm\s+(?:-[a-z]*(?:r[a-z]*f|f[a-z]*r)[a-z]*|"
            r"(?:-[a-z]*r[a-z]*|--recursive)\s+(?:-[a-z]*f[a-z]*|--force)|"
            r"(?:-[a-z]*f[a-z]*|--force)\s+(?:-[a-z]*r[a-z]*|--recursive))"
            r"(?:\s+--)?\s+(?:/(?:\*|\b(?:etc|usr|var|bin|boot|dev|lib|lib64|opt|root|sbin|sys|proc|home)\b|\s|$)|~(?:/|\s|$)|\$home\b|\*)",
            re.IGNORECASE,
        ),
        "Recursive destructive rm command is blocked.",
    ),
    (
        re.compile(r"\bformat(?:\.com)?\s+[a-z]:(?=\s|$)", re.IGNORECASE),
        "Disk formatting command is blocked.",
    ),
    (
        re.compile(
            r"\bshutdown(?:\.exe)?\s+[-/](?:s|r|p|h)\b|\b(?:stop-computer|restart-computer)\b",
            re.IGNORECASE,
        ),
        "System shutdown/reboot command is blocked.",
    ),
    (
        re.compile(r":\(\)\s*\{\s*:\|:&\s*\};:", re.IGNORECASE),
        "Fork bomb pattern is blocked.",
    ),
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "Typing raw private key material into GUI windows is blocked.",
    ),
)

MODIFIER_ALIASES = {
    "control": "ctrl",
    "lctrl": "ctrl",
    "rctrl": "ctrl",
    "alternate": "alt",
    "lalt": "alt",
    "ralt": "alt",
    "option": "alt",
    "windows": "win",
    "lwin": "win",
    "rwin": "win",
    "super": "win",
    "meta": "win",
    "command": "cmd",
    "lshift": "shift",
    "rshift": "shift",
}

KEY_ALIASES = {
    "return": "enter",
    "esc": "escape",
    "del": "delete",
    "spacebar": "space",
}


def normalize_shortcut(keys: str) -> str:
    """Normalize a key chord string into canonical lowercase modifier+key order."""
    raw = keys.strip()
    if not raw:
        raise SafetyViolation("invalid_args", "Shortcut key string cannot be empty.")

    if raw == "+":
        tokens = ["+"]
    else:
        has_trailing_plus_key = len(raw) >= 2 and raw.endswith("+") and raw[:-1].rstrip().endswith("+")
        body = raw[:-1].rstrip()[:-1] if has_trailing_plus_key else raw
        tokens = [t.strip().lower() for t in body.split("+") if t.strip()]
        if has_trailing_plus_key:
            tokens.append("+")
    if not tokens:
        raise SafetyViolation("invalid_args", "Shortcut key string cannot be empty.")

    modifiers: list[str] = []
    regular: list[str] = []
    for tok in tokens:
        if tok in MODIFIER_ALIASES:
            canon = MODIFIER_ALIASES[tok]
            if canon not in modifiers:
                modifiers.append(canon)
        elif tok in {"ctrl", "alt", "shift", "win", "cmd"}:
            if tok not in modifiers:
                modifiers.append(tok)
        else:
            regular.append(KEY_ALIASES.get(tok, tok))

    modifier_order = ["ctrl", "alt", "shift", "win", "cmd"]
    modifiers.sort(key=lambda m: modifier_order.index(m))
    return "+".join(modifiers + regular)


def _parse_env_int(name: str, default: int) -> int:
    """Parse an integer environment variable safely, falling back to default on blank/invalid input."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


@dataclass
class SafetyConfig:
    """Runtime safety limits and policy flags."""

    allow_sensitive_apps: bool = False
    max_mutations_without_capture: int = 20
    max_total_actions: int = 0  # 0 = unlimited
    max_consecutive_noops: int = 3

    @classmethod
    def from_env(cls) -> SafetyConfig:
        """Build safety config from environment variables."""
        allow_sensitive = os.environ.get("SYSTEM_OPERATOR_ALLOW_SENSITIVE", "").strip() == "1"
        max_without_cap = _parse_env_int("SYSTEM_OPERATOR_MAX_UNOBSERVED_ACTIONS", 20)
        max_total = _parse_env_int("SYSTEM_OPERATOR_MAX_ACTIONS", 0)
        max_noops = _parse_env_int("SYSTEM_OPERATOR_MAX_CONSECUTIVE_NOOPS", 3)
        return cls(
            allow_sensitive_apps=allow_sensitive,
            max_mutations_without_capture=max(1, max_without_cap),
            max_total_actions=max(0, max_total),
            max_consecutive_noops=max(1, max_noops),
        )


@dataclass
class SafetyGuard:
    """Stateful safety policy & anti-loop guard for the MCP session."""

    config: SafetyConfig = field(default_factory=SafetyConfig.from_env)
    total_actions: int = 0
    mutations_since_capture: int = 0
    consecutive_noops_by_target: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def check_window_allowed(self, app: str, title: str) -> None:
        """Refuse interacting with password managers, UAC, and OS security prompts."""
        if self.config.allow_sensitive_apps:
            return
        app_lower = (app or "").strip().lower()
        app_base = os.path.basename(app_lower.replace("\\", "/"))
        if app_base in SENSITIVE_PROCESSES or (
            app_base and not app_base.endswith(".exe") and f"{app_base}.exe" in SENSITIVE_PROCESSES
        ):
            raise SafetyViolation(
                "blocked_sensitive_app",
                f"Blocked access to sensitive application '{app}'. Ask the user to handle it directly.",
            )
        for pattern in SENSITIVE_TITLE_PATTERNS:
            if pattern.search(title or ""):
                raise SafetyViolation(
                    "blocked_sensitive_app",
                    f"Blocked access to sensitive window '{title}'. Ask the user to handle it directly.",
                )

    def check_shortcut(self, keys: str) -> str:
        """Validate and normalize a keyboard shortcut, blocking hazardous OS combos."""
        normalized = normalize_shortcut(keys)
        if normalized in BLOCKED_SHORTCUTS:
            raise SafetyViolation(
                "blocked_safety",
                f"Shortcut '{normalized}' is blocked by system-operator safety policy.",
            )
        return normalized

    def check_text_input(self, text: str) -> None:
        """Block dangerous shell commands and private key material from GUI typing."""
        for pattern, reason in DANGEROUS_TEXT_PATTERNS:
            if pattern.search(text):
                raise SafetyViolation("blocked_safety", reason)

    def record_capture(self) -> None:
        """Reset the unobserved-mutation counter after a fresh observation."""
        with self._lock:
            self.mutations_since_capture = 0

    def before_mutation(self, target_key: str | None = None) -> None:
        """Enforce action budgets and repeated-noop loop prevention before mutating GUI."""
        with self._lock:
            if self.config.max_total_actions > 0 and self.total_actions >= self.config.max_total_actions:
                raise SafetyViolation(
                    "budget_exceeded",
                    f"Action budget of {self.config.max_total_actions} actions reached for this session.",
                )
            if self.mutations_since_capture >= self.config.max_mutations_without_capture:
                raise SafetyViolation(
                    "observation_required",
                    f"Reached {self.mutations_since_capture} mutations without a fresh capture(). Observe current UI state before continuing.",
                )
            if target_key:
                noops = self.consecutive_noops_by_target.get(target_key, 0)
                if noops >= self.config.max_consecutive_noops:
                    raise SafetyViolation(
                        "loop_detected",
                        f"Target '{target_key}' produced {noops} consecutive suspected_noop outcomes. Stop retrying the same rung and escalate or use native I/O.",
                    )
            self.total_actions += 1
            self.mutations_since_capture += 1

    def record_effect(self, target_key: str | None, effect: str | None) -> None:
        """Track consecutive suspected_noop outcomes per target to prevent blind loops."""
        if not target_key:
            return
        with self._lock:
            if effect == "suspected_noop":
                self.consecutive_noops_by_target[target_key] = (
                    self.consecutive_noops_by_target.get(target_key, 0) + 1
                )
            elif effect == "confirmed":
                self.consecutive_noops_by_target.pop(target_key, None)

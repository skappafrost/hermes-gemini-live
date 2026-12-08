"""Voice control verbs: the registry both the model and the relay agree on.

Gemini reaches Hermes Desktop UI and gateway state only through these actions.
The relay turns a model tool call into a frame for the renderer, which executes
it with its own allowlisted handlers (`desktop/plugin.js`); this module is the
backend half of that contract — the action list offered to the model, the risk
tier of each action, and the words the confirmation overlay shows. The two sides
must never drift: `tests/test_control.py` asserts every action here has a
renderer counterpart.

Tiers:

- 0 — read-only. Answers immediately, nothing changes.
- 1 — easily reversible navigation (open, new chat, pin). On-screen confirm,
  short or no read time, voice confirmation allowed.
- 2 — changes behaviour (model of the focused session, settings, skills,
  toolsets, cron). On-screen confirm with a reading timer; voice confirmation
  allowed after the timer.
- 3 — destructive or hard to reverse (delete a session, restart the gateway).
  On-screen confirm with a reading timer and a typed phrase; voice
  confirmation is refused. The voice model hears the room, so it can never be
  the only thing that unlocks these.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Spec:
    tier: int
    description: str


SPECS: dict[str, Spec] = {
    "list_sessions": Spec(0, "List recent Hermes sessions: id, title and message count. "
                             "Optional target filters by title text."),
    "session_status": Spec(0, "Status of a session — or the one in focus when target is "
                              "omitted: whether it is running or waiting, its model, and a "
                              "/status summary. Use it to check on other sessions and to "
                              "diagnose a stuck one."),
    "current_model": Spec(0, "Get the model and profile of the chat currently in focus."),
    "list_models": Spec(0, "List available model ids grouped by provider slug."),
    "list_profiles": Spec(0, "List the Hermes profiles on this machine."),
    "gateway_status": Spec(0, "Health/status snapshot of the connected Hermes gateway."),
    "open_session": Spec(1, "Open a session in the Desktop. Target is a session id or words "
                            "from its title."),
    "new_chat": Spec(1, "Start a new chat. Optional target is a profile name; optional text "
                        "is the first prompt to send in it."),
    "pin_session": Spec(1, "Pin a session (target id or title words). Set enabled=false to "
                           "unpin it."),
    "navigate": Spec(1, "Take the Desktop to a page. Target is a path such as /kanban, "
                        "/capabilities, /cron or /settings."),
    "set_model": Spec(2, "Switch the model of the session currently in focus. Value is a "
                         "target model id or name (see list_models). Always opens the "
                         "model picker first; the user chooses the model and whether it "
                         "applies to this session only or as the profile default."),
    "set_thinking": Spec(2, "Set the reasoning/thinking effort of the session currently "
                            "in focus. Value: none, low, medium, high, xhigh, max or "
                            "ultra, or a number (0=none, 1=low, 2=medium, 3=high, "
                            "4=xhigh, 5=max, 6=ultra)."),
    "set_setting": Spec(2, "Change one allowlisted Desktop setting. Target is the setting "
                           "key, value its new value. Secrets and API keys can never be "
                           "changed by voice."),
    "toggle_skill": Spec(2, "Enable or disable a skill by name for this profile "
                            "(enabled=false disables)."),
    "toggle_toolset": Spec(2, "Enable or disable a toolset by name for this profile "
                              "(enabled=false disables)."),
    "cron_manage": Spec(0, "Cron jobs: value=list reads them; value=pause, resume or remove "
                           "acts on the job named in target."),
    "restart_gateway": Spec(3, "Restart the Hermes gateway. This voice call will drop."),
    "delete_session": Spec(3, "Permanently delete a stored session and its transcript. "
                              "Target is a session id or title words. Cannot be undone."),
}

ACTIONS: tuple[str, ...] = tuple(SPECS)

#: How long a tier>=1 confirmation waits for the user before it cancels itself.
CONFIRM_TIMEOUT_S = 90.0
#: Read-only calls should answer fast; executions may legitimately take longer
#: (opening a session hydrates its transcript).
CALL_TIMEOUT_S = 20.0
EXECUTE_TIMEOUT_S = 60.0
#: The exact phrase a tier-3 confirmation must type on screen. Voice can never
#: substitute for it.
CONFIRM_PHRASE = "I CONFIRM"
#: Pages the navigate action may go to. Everything else is refused at both ends.
NAVIGATE_PATHS = ("/kanban", "/capabilities", "/cron", "/messaging", "/settings", "/artifacts")

_CRON_ACTIONS = ("list", "pause", "resume", "remove")


def _text(params: dict, key: str) -> str:
    return str((params or {}).get(key) or "").strip()


def enabled(params: dict) -> bool:
    """The enabled flag as the model sent it: bool, or the strings for one."""
    raw = (params or {}).get("enabled")
    if isinstance(raw, str):
        return raw.strip().lower() not in ("false", "0", "no", "off")
    return raw is not False


def tier_for(action: str, params: dict) -> int | None:
    """Risk tier for one call, or None when the action is not offered."""
    spec = SPECS.get(action)
    if spec is None:
        return None
    if action == "cron_manage":
        verb = _text(params, "value").lower() or "list"
        if verb not in _CRON_ACTIONS:
            return None
        return 0 if verb == "list" else 2
    return spec.tier


def describe(action: str, params: dict) -> tuple[str, str]:
    """(Summary, detail) the confirmation overlay shows for one action."""
    target, value, text = _text(params, "target"), _text(params, "value"), _text(params, "text")
    on = enabled(params)
    if action == "open_session":
        return (f"Open session '{target}'",
                "The Desktop navigates to that conversation. Nothing is changed or deleted.")
    if action == "new_chat":
        scope = f" in profile '{target}'" if target else ""
        detail = f"First prompt: {text[:200]}" if text else "An empty new chat opens."
        return (f"Start a new chat{scope}", detail)
    if action == "pin_session":
        verb = "Pin" if on else "Unpin"
        return (f"{verb} session '{target}'",
                "Only the session list order changes; the conversation is untouched.")
    if action == "navigate":
        return (f"Go to {target}", "Only the Desktop view changes; no conversation is changed.")
    if action == "set_model":
        return (f"Switch this session's model to {value}",
                "Applies to the session in focus from its next turn; work already running "
                "keeps its model. If the new model is expensive, its own confirmation "
                "still applies.")
    if action == "set_setting":
        return (f"Change desktop setting '{target}' to {value}",
                "Only allowlisted Desktop settings can change this way. Secrets and API "
                "keys are never changed by voice.")
    if action == "toggle_skill":
        return (f"{'Enable' if on else 'Disable'} skill '{target}'",
                "Applies to new runs in this profile.")
    if action == "toggle_toolset":
        return (f"{'Enable' if on else 'Disable'} toolset '{target}'",
                "Applies to tools available to new runs in this profile.")
    if action == "cron_manage":
        return (f"{value.title() or 'List'} cron job '{target}'",
                "Cron changes apply to the stored schedule in this profile.")
    if action == "restart_gateway":
        return ("Restart the Hermes gateway",
                "This voice call disconnects while the gateway restarts, and work already "
                "running may be interrupted. Reconnect voice afterwards.")
    if action == "delete_session":
        return (f"Permanently delete session '{target}'",
                "The transcript is deleted and cannot be recovered. The session currently "
                "open cannot be deleted this way.")
    if action == "set_thinking":
        return (f"Set thinking level to {value} for this session",
                "Applies from this session's next turn. The profile default "
                "thinking level is unchanged. Higher thinking levels use more "
                "tokens and may incur provider charges.")
    return (action, "")


def _model_tokens(value: str) -> list[str]:
    return [tok for tok in re.split(r"[^a-z0-9]+", str(value or "").lower()) if tok]


def _norm_model(value: str) -> str:
    return "".join(_model_tokens(value))


def match_model(catalog: list[str], value: str) -> tuple[str | None, list[str]]:
    """Resolve a spoken or guessed model reference against the offered catalog.

    Returns ``(entry, [])`` on a confident match, else ``(None, candidates)``
    with the closest valid options to offer back. Index forms (``"#12"`` /
    ``"12"``, as numbered by list_models) resolve by position; exact
    normalised matches win next; otherwise the wanted tokens must cover a
    candidate's tokens, and a tie is ambiguity, never a guess.
    """
    wanted = str(value or "").strip()
    if not wanted or not catalog:
        return None, []
    index = re.fullmatch(r"#?(\d{1,3})", wanted) or re.fullmatch(
        r"(?:number|no|số)\s*#?\s*(\d{1,3})", wanted, re.IGNORECASE)
    if index:
        pos = int(index.group(1))
        return (catalog[pos - 1], []) if 1 <= pos <= len(catalog) else (None, list(catalog[:5]))
    norm = _norm_model(wanted)
    exact = [entry for entry in catalog if _norm_model(entry) == norm]
    if len(exact) == 1:
        return exact[0], []
    if exact:
        return None, exact[:5]
    wanted_tokens = set(_model_tokens(wanted))
    supersets = [entry for entry in catalog
                 if wanted_tokens and wanted_tokens <= set(_model_tokens(entry))]
    if supersets:
        def extra(entry: str) -> int:
            return len(set(_model_tokens(entry)) - wanted_tokens)

        supersets.sort(key=lambda e: (extra(e), e))
        best = [entry for entry in supersets if extra(entry) == extra(supersets[0])]
        if len(best) == 1:
            return best[0], []
        return None, best[:5]
    partial = [entry for entry in catalog
               if norm and (norm in _norm_model(entry) or _norm_model(entry) in norm)]
    if len(partial) == 1:
        return partial[0], []
    return None, partial[:5]


def parse_model_catalog(text: str) -> list[str]:
    """The entries of a list_models result, in the offered (numbered) order."""
    out: list[str] = []
    for line in str(text or "").splitlines():
        entry = re.sub(r"^\d+\.\s*", "", line).strip()
        if entry:
            out.append(entry)
    return out[:80]


THINKING_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
_THINKING_BY_NUMBER = {"0": "none", "1": "low", "2": "medium", "3": "high",
                       "4": "xhigh", "5": "max", "6": "ultra"}
_THINKING_ALIASES = {"off": "none", "med": "medium", "x-high": "xhigh", "maximum": "max"}


def normalize_thinking(value: object) -> str | None:
    """Canonical wire level for a spoken/numeric thinking reference, or None.

    Numbers follow the picker's scale (0=none, 1=low, 2=medium, 3=high,
    4=xhigh, 5=max, 6=ultra); names pass through the wire levels Hermes
    accepts (including minimal, which the picker does not offer as a button).
    """
    raw = str(value or "").strip().lower()
    if raw in _THINKING_BY_NUMBER:
        return _THINKING_BY_NUMBER[raw]
    if raw in THINKING_LEVELS:
        return raw
    return _THINKING_ALIASES.get(raw)


def min_read_seconds(tier: int, summary: str, detail: str) -> float:
    """Reading time before Proceed unlocks, scaled to the text actually shown."""
    if tier <= 1:
        return 0.0
    words = len(f"{summary} {detail}".split())
    base = 8.0 if tier >= 3 else 3.0
    return min(20.0, max(base, math.ceil(words / 3.0)))


_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._-]+"),
    re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|secret|password)\s*[:=]\s*)\S+"),
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{10,}"),
    re.compile(r"ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"\b[0-9a-f]{48,}\b"),
)


def redact(text: str) -> str:
    """Strip credential-shaped material before any control result is spoken."""
    out = str(text or "")
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(lambda m: (m.group(1) + "<redacted>") if m.lastindex else "<redacted>", out)
    return out


def clip(text: str, limit: int = 1800) -> str:
    """Redacted, length-capped result text safe to hand to the voice model."""
    out = redact(text)
    return out if len(out) <= limit else out[:limit] + "\n[truncated]"

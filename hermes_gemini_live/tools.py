"""The tools this voice lane offers the model.

Deliberately a small set of verbs over one delegate rather than Hermes' real tool list: the
api_server runs the whole toolset server-side, so shipping 30 JSON schemas into the setup
frame would spend tokens on every call to describe capabilities the model is not good at
using from audio. One "do this work" call plus the two that make multi-tasking honest —
``hermes_tasks`` to read the board, ``hermes_task_update`` to answer or redirect a task that
is waiting. Without those two the model can start work but never finish it: a run parked on
an approval is invisible to it, and a second request forces a duplicate run.
"""

from __future__ import annotations

from . import control as control_module

DELEGATE_NAME = "hermes_task"
BOARD_NAME = "hermes_tasks"
UPDATE_NAME = "hermes_task_update"
CONTROL_NAME = "hermes_control"
CONFIRM_NAME = "hermes_confirm_control"

TASK_TOOLS = (DELEGATE_NAME, BOARD_NAME, UPDATE_NAME, CONTROL_NAME, CONFIRM_NAME)

#: What the model may do to a task already on the board. One list on purpose: the enum the
#: declaration offers and the verbs the relay acts on must never drift apart.
#: There is no "approve": the model also reads untrusted text (room audio, run output), so it
#: must never be the one that unlocks a dangerous command. Approval is a user press on the
#: Desktop control, which reaches the relay as a renderer frame (see relay._user_approval).
ACTIONS = ("deny", "steer", "stop")

DESCRIPTION = (
    "Hand real work to Hermes: files, terminals, web, code, memory, anything the user's "
    "install can do. The call returns immediately with a short task id — Hermes keeps working "
    "in the background and the result is delivered to you later as a system note. After "
    "calling it, say in one short sentence that you are on it, then stay quiet until the "
    "result arrives. Never invent the result. Several tasks can run at once, and the user may "
    "ask about one while another is still going: check hermes_tasks before starting anything "
    "they might already have asked for."
)

#: Gemini's functionDeclarations schema uses upper-case type names; a lowercase "object"
#: is rejected by the endpoint.
PARAMETERS = {
    "type": "OBJECT",
    "properties": {
        "task": {
            "type": "STRING",
            "description": "What to do, self-contained: name files, commands, URLs and "
                           "the exact question the user asked, since Hermes does not see "
                           "this conversation.",
        },
        "context": {
            "type": "STRING",
            "description": "Optional background the worker needs: prior findings, tone, "
                           "constraints, what the user already tried.",
        },
    },
    "required": ["task"],
}


def declarations() -> list[dict]:
    """The functionDeclarations list for the setup frame.

    ``behavior: NON_BLOCKING`` goes on the declaration — not on the Tool entry, which the
    endpoint rejects ("Unknown name \"behavior\" at 'setup.tools[0]'"). Google's page for
    the extended-thinking Live model says function calling there is async-only; measured on
    this key it is also what makes it happen at all: 2/5 trials handed the work over with the
    flag, 0/5 without it. ``gemini-3.8-live`` calls either way (8/8), so the flag costs the
    non-thinking model nothing.
    """
    return [{**entry, "behavior": "NON_BLOCKING"} for entry in _DECLARATIONS]


_DECLARATIONS = [
    {"name": DELEGATE_NAME, "description": DESCRIPTION, "parameters": PARAMETERS},
    {
        "name": BOARD_NAME,
        "description": (
            "Read the task board: every task this call has started, its short id, whether it "
            "is working, waiting on the user, done or failed. Call it before starting work that "
            "might already be running, and whenever the user asks what happened to something "
            "they already requested. It answers from the call's own memory — no new work runs."
        ),
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": UPDATE_NAME,
        "description": (
            "Act on a task already on the board, by its short id. You cannot approve a task "
            "that stopped to ask permission — only the user can, with the Approve button on the "
            "Gemini Live control; 'deny' refuses it when the user says no. 'steer' sends new "
            "information to a task that is still working. 'stop' abandons one the user no "
            "longer wants."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "task": {"type": "STRING", "description": "The task id from the board, without the #."},
                "action": {"type": "STRING", "enum": list(ACTIONS),
                           "description": "What to do with it."},
                "answer": {"type": "STRING", "description": "For 'steer': what to tell it. "
                           "For deny: the user's words, if any."},
            },
            "required": ["task", "action"],
        },
    },
    {
        "name": CONTROL_NAME,
        "description": (
            "Control Hermes Desktop directly: sessions, models, settings, skills, "
            "toolsets, cron and the gateway. Read-only actions answer at once. Actions "
            "that change something show a confirmation on screen first and their "
            "outcome arrives later as a system note — never claim one is done before "
            "that note. Changing the model always opens a picker on screen: call "
            "set_model immediately whenever the user wants to switch models, even "
            "if they named no model or only said maybe/possibly — never read a "
            "model list aloud as a substitute, and use list_models only when the "
            "user asks what is available without wanting to switch. When a "
            "confirmation is pending and the user says yes or "
            "cancel, use hermes_confirm_control with its id."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": list(control_module.ACTIONS),
                           "description": "What to do."},
                "target": {"type": "STRING",
                           "description": "Session id or title words, model name, setting "
                                          "key, skill/toolset/cron name, profile name, or "
                                          "page path — whatever the action acts on."},
                "value": {"type": "STRING",
                          "description": "Model id for set_model, new value for "
                                         "set_setting, or cron action (list, pause, "
                                         "resume, remove) for cron_manage."},
                "text": {"type": "STRING",
                         "description": "First prompt for new_chat, or an extra note."},
                "enabled": {"type": "BOOLEAN",
                            "description": "For pin_session, toggle_skill and "
                                           "toggle_toolset: false disables or unpins."},
            },
            "required": ["action"],
        },
    },
    {
        "name": CONFIRM_NAME,
        "description": (
            "Answer a pending on-screen confirmation (its id came from the "
            "hermes_control receipt). Confirm only when the user clearly says yes "
            "after the details were shown; cancel when they say no. Restarting the "
            "gateway and deleting a session refuse voice confirmation — those need "
            "the on-screen button."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "confirmation_id": {"type": "STRING",
                                    "description": "The cfm- id from the receipt."},
                "decision": {"type": "STRING", "enum": ["confirm", "cancel"],
                             "description": "What the user decided."},
                "selection": {"type": "STRING",
                              "description": "When a model picker is open: the number "
                                             "or exact model name the user said. Pass a "
                                             "spoken number EXACTLY as that number "
                                             "(44, not a model name); include the "
                                             "provider when the user speaks a full "
                                             "namespaced id."},
                "scope": {"type": "STRING", "enum": ["session", "default"],
                          "description": "For a pending model change: this session "
                                         "only, or the profile default."},
                "thinking": {"type": "STRING",
                             "description": "Thinking level the user chose: none, low, "
                                            "medium, high, xhigh, max, ultra, or 0-6."},
            },
            "required": ["confirmation_id", "decision"],
        },
    },
]


#: Shaped for the reader, not for a chat window: a delegated run's final text is handed to a
#: voice model to speak. The run still writes its full report for the session record, but ends
#: with a marked spoken section — the relay's RESULT_NOTE tells the voice model to read only
#: what follows the marker, so without it the run answers the way it answers a person typing
#: (tables, paths, code) and the spoken part buries the conclusion.
OUTPUT_SHAPE = (
    "\n\nEnd with a section beginning exactly \"Read aloud to the user:\" followed by one to "
    "five plain spoken sentences: the conclusion first, then only what matters. That section "
    "is the only part that will be spoken, so write it as prose a person can hear once and "
    "understand — no markdown, tables, bullets, code, links or bare file paths, and write "
    "numbers and dates the way they sound. If the task failed or needs the user's decision, "
    "say that first and what you need from them. End that section with a question only if the "
    "user must act; otherwise end on the conclusion. Everything before the marker is the "
    "written record for this session, and the user can ask for more detail in it."
)


def compose_prompt(args: dict) -> str:
    """The run's prompt text: task, plus any context the model chose to pass."""
    task = str((args or {}).get("task") or "").strip()
    context = str((args or {}).get("context") or "").strip()
    if not task:
        return ""
    prompt = f"{task}\n\nContext from the voice call: {context}" if context else task
    return prompt + OUTPUT_SHAPE

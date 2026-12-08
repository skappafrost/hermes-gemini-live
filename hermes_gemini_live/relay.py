"""Pump one browser WebSocket against one Live socket, and hand real work to Hermes.

Two tasks own the sockets, and either side dying closes both: a call with no browser is
a metered Live session with no listener.

The agent lane obeys one rule above all others: nothing about a run may be awaited on the
loop that carries audio. A tool call therefore answers the model with a receipt
immediately and the result arrives later, from a worker thread, as a spoken-note — the
same shape the voice domain learned a waiting tool is a dead microphone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from typing import Any

from . import agent_lane, config, control as control_module, wire, tools as tools_module
from .config import ConfigError
from .live_client import LiveError, LiveSession

logger = logging.getLogger(__name__)

#: Audio frames arrive ~10/s; anything bigger than this is a bug or an attack.
MAX_BROWSER_FRAME_BYTES = 1 << 20
#: Forwarded, then the call ends — waiting for the socket to die on its own would only
#: turn an announced goodbye into a silent one.
TERMINAL_FRAME_TYPES = frozenset({"go_away"})
RESULT_NOTE = (
    "Hermes finished task #{task_id} ({state}). Result: {text}\n"
    "Tell the user what you found. If the result contains a section beginning "
    "\"Read aloud to the user:\", read only the text after that marker — never read the "
    "marker itself, and skip everything before it. Otherwise use only the answer: the "
    "conclusion in your first sentence, then at most four more short spoken sentences. "
    "The full report stays in the Hermes session, so offer to answer questions about it "
    "instead of reading everything. Do not invent details, do not add commentary, and "
    "do not start another task about it."
)
NEEDS_NOTE = (
    "Task #{task_id} has stopped and needs the user: {question}\n"
    "Tell the user about it now in one short spoken sentence: only they can approve it, with "
    "the Approve button on the Gemini Live control. You cannot approve it. If they say no, "
    "call hermes_task_update on task {task_id} with action deny. Never start a second task "
    "about this one."
)
#: How long the model must have been silent before a note reaches it. Injecting a finished
#: result into the middle of its own speech makes it stop the sentence it was saying and read
#: the report instead, which is what the user heard as being cut off.
QUIET_BEFORE_NOTE_S = 1.0
#: How long a released note blocks the next one when the model never speaks in
#: response to it. The speech-after-send check is the normal path out; this is
#: the escape hatch so a note the model ignores cannot jam the queue forever.
NOTE_RESPONSE_TIMEOUT_S = 15.0


class ControlBridge:
    """The relay side of voice control: framed requests to the Desktop renderer.

    The renderer is the only process holding the ``host.*`` doors (sessions,
    models, settings, navigation), so a control call from the voice model lands
    here, crosses the relay socket as a ``control_request`` frame, and the answer
    comes back as a ``control_result`` frame. Tier>=1 actions first open a
    confirmation (the renderer shows it full-screen and answers with
    ``control_decision``); a voice confirmation arrives as its own tool call and
    is forwarded as ``control_voice`` so the overlay can unlock — it never
    executes anything by itself, and tier 3 refuses it outright.
    """

    def __init__(self, browser: Any, clock=None) -> None:
        self._browser = browser
        self._clock = clock or time.monotonic
        self._calls: dict[str, asyncio.Future] = {}
        self._pending: dict[str, dict] = {}
        self._context: dict[str, str] = {}
        self._settle_tasks: set[asyncio.Task] = set()
        self._seq = 0
        # The last list_models result, in offered order: set_model may only
        # resolve against ids the model was actually shown this call.
        self.model_catalog: list[str] = []

    def set_context(self, value: dict) -> None:
        keep = ("profile", "focusedStoredSessionId", "focusedSessionId", "model")
        self._context = {key: str((value or {}).get(key) or "") for key in keep}

    @property
    def context(self) -> dict[str, str]:
        return dict(self._context)

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    async def call(self, action: str, params: dict, timeout: float) -> tuple[bool, str]:
        """One round trip to the renderer. Returns (ok, result-or-error)."""
        cid = self._next_id("ctl")
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._calls[cid] = fut
        try:
            await self._browser.send_text(_dump(
                {"type": "control_request", "id": cid, "action": action, "params": params}))
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._calls.pop(cid, None)

    def resolve_call(self, cid: str, ok: bool, result: str) -> None:
        fut = self._calls.get(cid)
        if fut is not None and not fut.done():
            fut.set_result((bool(ok), str(result or "")))

    async def open_confirmation(self, action: str, params: dict, tier: int,
                                summary: str, detail: str, *,
                                picker_options: list[dict] | None = None,
                                query: str = "", min_read_s: float | None = None) -> str:
        cid = self._next_id("cfm")
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[cid] = {"future": fut, "action": action, "tier": tier,
                              "expires": self._clock() + control_module.CONFIRM_TIMEOUT_S}
        await self._browser.send_text(_dump({
            "type": "control_confirm", "id": cid, "action": action, "tier": tier,
            "kind": "model_picker" if picker_options is not None else "control",
            "options": picker_options or [],
            "query": query,
            "summary": summary, "detail": detail,
            "phrase": control_module.CONFIRM_PHRASE if tier >= 3 else "",
            "text": str(params.get("text") or "") if "text" in params else None,
            "minReadS": (min_read_s if min_read_s is not None
                         else control_module.min_read_seconds(tier, summary, detail)),
            "timeoutS": control_module.CONFIRM_TIMEOUT_S}))
        return cid

    def decision_future(self, cid: str) -> asyncio.Future:
        return self._pending[cid]["future"]

    def resolve_decision(self, cid: str, decision: dict) -> None:
        entry = self._pending.get(cid)
        if entry is not None and not entry["future"].done():
            entry["future"].set_result(decision if isinstance(decision, dict) else {})

    async def voice_decision(self, cid: str, word: str, selected: str = "",
                             scope: str = "", thinking: str = "") -> str:
        """Forward a spoken confirm/cancel (and any picker choice) to the overlay."""
        entry = self._pending.get(cid)
        if entry is None or self._clock() > entry["expires"]:
            return "unknown"
        if word == "confirm" and entry["tier"] >= 3:
            return "refused_tier3"
        await self._browser.send_text(_dump(
            {"type": "control_voice", "id": cid, "decision": word, "selected": selected,
             "scope": scope, "thinking": thinking}))
        return "noted"

    def track(self, task: asyncio.Task) -> None:
        self._settle_tasks.add(task)
        task.add_done_callback(self._settle_tasks.discard)

    def fail_all(self, reason: str = "voice call ended") -> None:
        for fut in list(self._calls.values()):
            if not fut.done():
                fut.set_result((False, reason))
        for entry in list(self._pending.values()):
            if not entry["future"].done():
                entry["future"].set_result({"decision": "cancel", "via": "disconnect"})


class NoteQueue:
    """Model-facing notes, released one at a time in the gaps between utterances.

    Two tiers, FIFO within each: a note waiting on an approval is urgent and goes
    ahead of finished-task results, because the run behind it is standing still.
    One at a time is the other half of the rule: several tasks can finish during a
    single long answer, and handing the model every note at once turns the report
    into noise it answers once, partially. So a released note also arms an
    in-flight wait — the next note is held until the model has actually spoken in
    response to this one (any audio frame after the send), or the response timeout
    passes in case it never does.
    """

    def __init__(self, live: LiveSession, clock=None) -> None:
        self._live = live
        # Injectable rather than patching ``time.monotonic``: that module is the event
        # loop's own clock, so a test that freezes it freezes asyncio with it.
        self._clock = clock or time.monotonic
        self._notes: deque[str] = deque()
        self._urgent: deque[str] = deque()
        self._spoken_at = 0.0
        self._sent_at = 0.0
        # Serialised releases: several finishers land on the same tick and each calls
        # _release, so the check-send-pop sequence must be atomic or concurrent
        # releases send the head note twice and pop ones nobody sent.
        self._lock = asyncio.Lock()

    def speaking(self) -> None:
        """Stamp the model as busy; called for every audio frame forwarded."""
        self._spoken_at = self._clock()
        if self._sent_at and self._spoken_at > self._sent_at:
            # Speech after a note went out is the model answering that note.
            self._sent_at = 0.0

    def push(self, text: str, *, urgent: bool = False) -> None:
        (self._urgent if urgent else self._notes).append(text)

    def waiting(self) -> int:
        return len(self._urgent) + len(self._notes)

    async def release_quietly(self) -> bool:
        """Hand over one note if the model has stopped speaking. True when it did.

        The note is reserved (popped) before the send and put back at the head of
        its tier if the send fails, so a socket that dies mid-delivery must not eat
        the result, because the pump tries again on its next wake-up.
        """
        async with self._lock:
            now = self._clock()
            if self._sent_at and now - self._sent_at < NOTE_RESPONSE_TIMEOUT_S:
                return False
            if now - self._spoken_at < QUIET_BEFORE_NOTE_S:
                return False
            source = self._urgent or self._notes
            if not source:
                return False
            note = source.popleft()
            try:
                await self._live.send_text(note)
            except BaseException:
                source.appendleft(note)
                raise
            self._sent_at = self._clock()
            return True


async def _browser_to_live(browser: Any, live: LiveSession, note: dict,
                           book: agent_lane.RunBook | None = None,
                           session_key: str | None = None, profile: str | None = None,
                           bridge: ControlBridge | None = None) -> None:
    while True:
        message = await browser.receive_text()
        if len(message) > MAX_BROWSER_FRAME_BYTES:
            continue
        kind = _frame_type(message)
        if kind == "audio":
            await live.send_audio(_b64(message))
        elif kind == "text":
            await live.send_text(_text(message))
        elif kind in ("context", "control_result", "control_decision") and bridge is not None:
            value = _loads(message)
            if kind == "context":
                bridge.set_context(value)
            elif kind == "control_result":
                bridge.resolve_call(str(value.get("id") or ""), bool(value.get("ok")),
                                    str(value.get("result") or value.get("error") or ""))
            else:
                bridge.resolve_decision(str(value.get("id") or ""), value)
        elif kind == "approval" and book is not None:
            await _user_approval(_loads(message), live, browser, book, session_key, profile)
        elif kind == "close":
            note["reason"] = "browser closed the call"
            return


def _control_params(args: dict) -> dict:
    params: dict = {}
    for key in ("target", "text", "value", "scope"):
        value = str((args or {}).get(key) or "").strip()
        if value:
            params[key] = value
    raw_enabled = (args or {}).get("enabled")
    if isinstance(raw_enabled, bool):
        params["enabled"] = raw_enabled
    elif str(raw_enabled or "").strip():
        params["enabled"] = str(raw_enabled).strip().lower() not in ("false", "0", "no", "off")
    return params


async def _begin_confirmation(call_id: str, action: str, params: dict, tier: int,
                              live: LiveSession, bridge: ControlBridge, notes: NoteQueue,
                              browser: Any, *, picker_options: list[dict] | None = None,
                              query: str = "") -> None:
    """Open the on-screen confirmation (or model picker) and arm its settler."""
    if picker_options is not None:
        summary = "Choose a model"
        detail = ("Tap a model in the list, or say its number or name. Switching "
                  "applies from the next turn — new runs may incur provider charges.")
    else:
        summary, detail = control_module.describe(action, params)
    cid = await bridge.open_confirmation(action, params, tier, summary, detail,
                                         picker_options=picker_options, query=query,
                                         min_read_s=10.0 if picker_options is not None else None)
    hint = ("A model picker is on screen: ask the user to tap a row or say its "
            "NUMBER (pass that number exactly in the selection, never translated "
            "to a model name)." if picker_options is not None else
            "Ask the user to read the details on screen and confirm or cancel "
            "there, or say 'yes, I confirm' after reading.")
    await live.send_function_response(
        call_id,
        f"CONFIRMATION_PENDING {cid}: {summary}. {hint} Nothing has been done "
        "yet; the outcome arrives as a system note.",
        tools_module.CONTROL_NAME)
    bridge.track(asyncio.create_task(
        _settle_control(cid, action, params, tier, bridge, notes, browser)))


async def _handle_control(call_id: str, args: dict, live: LiveSession, browser: Any,
                          notes: NoteQueue, bridge: ControlBridge | None) -> None:
    """One voice-control call: read-only answers now, changes after confirmation.

    A tier>=1 action answers with a receipt and opens the on-screen
    confirmation; `_settle_control` executes it once decided and reports the
    outcome through the note queue, the same shape as a finished task.
    """
    action = str((args or {}).get("action") or "").strip().lower()
    params = _control_params(args)
    tier = control_module.tier_for(action, params)
    if tier is None or bridge is None:
        await live.send_function_response(
            call_id,
            f"BAD_REQUEST unknown control action '{action}'. "
            f"Use one of: {', '.join(control_module.ACTIONS)}.",
            tools_module.CONTROL_NAME)
        return
    if action == "navigate" and params.get("target") not in control_module.NAVIGATE_PATHS:
        await live.send_function_response(
            call_id,
            f"BAD_REQUEST page '{params.get('target', '')}' is not allowed. "
            f"Allowed: {', '.join(control_module.NAVIGATE_PATHS)}.",
            tools_module.CONTROL_NAME)
        return
    if action == "set_model":
        # Resolve against the catalog actually offered this call, fetching it
        # ourselves when the model skipped list_models. A confident match goes
        # through the normal confirmation; a vague one ("maybe gemini") opens
        # the picker instead of being guessed at or rejected outright.
        if not bridge.model_catalog:
            try:
                ok, result = await bridge.call("list_models", {},
                                               timeout=control_module.CALL_TIMEOUT_S)
            except asyncio.TimeoutError:
                await live.send_function_response(
                    call_id, "BAD_REQUEST timed out loading the model list.",
                    tools_module.CONTROL_NAME)
                return
            if not ok:
                await live.send_function_response(
                    call_id, f"BAD_REQUEST could not load the model list: {result}",
                    tools_module.CONTROL_NAME)
                return
            bridge.model_catalog = control_module.parse_model_catalog(result)
        entry, candidates = control_module.match_model(
            bridge.model_catalog, params.get("value", ""))
        # Always the picker: the user sees the table, picks a row (or says its
        # number/name), and chooses session-only vs default before anything runs.
        wanted = set(candidates) if entry is None else set()
        options = [{"n": i + 1, "id": item}
                   for i, item in enumerate(bridge.model_catalog)
                   if not wanted or item in wanted]
        await _begin_confirmation(
            call_id, action, params, tier, live, bridge, notes, browser,
            picker_options=options, query=params.get("value", ""))
        return
    if action == "set_thinking":
        level = control_module.normalize_thinking(
            params.get("value") or params.get("target", ""))
        if level is None:
            await live.send_function_response(
                call_id,
                "BAD_REQUEST thinking level must be none, low, medium, high, "
                "xhigh, max or ultra, or a number 0-6.",
                tools_module.CONTROL_NAME)
            return
        params["value"] = level
    if tier == 0:
        try:
            ok, result = await bridge.call(action, params,
                                           timeout=control_module.CALL_TIMEOUT_S)
        except asyncio.TimeoutError:
            await live.send_function_response(
                call_id, f"{action} timed out waiting for Desktop.", tools_module.CONTROL_NAME)
            return
        if ok and action == "list_models":
            bridge.model_catalog = control_module.parse_model_catalog(result)
        text = result if ok else f"{action} failed: {result}"
        if ok and action == "list_models":
            text += ("\nIf the user wants to switch models, call set_model now to "
                     "open the picker on screen instead of reading this list aloud.")
        await live.send_function_response(call_id, control_module.clip(text),
                                          tools_module.CONTROL_NAME)
        return
    await _begin_confirmation(call_id, action, params, tier, live, bridge, notes, browser)


async def _settle_control(cid: str, action: str, params: dict, tier: int,
                          bridge: ControlBridge, notes: NoteQueue, browser: Any) -> None:
    """Wait for the on-screen decision, execute if allowed, report by voice note."""
    try:
        decision = await asyncio.wait_for(
            asyncio.shield(bridge.decision_future(cid)), control_module.CONFIRM_TIMEOUT_S)
    except (asyncio.TimeoutError, KeyError):
        decision = {"decision": "cancel", "via": "timeout"}
    bridge._pending.pop(cid, None)
    state = "cancelled"
    outcome = f"cancelled ({decision.get('via') or 'user'})"
    if str(decision.get("decision")) == "proceed":
        if tier >= 3 and decision.get("via") == "voice":
            outcome = "Voice confirmation is not accepted at this risk level; nothing was done."
        else:
            exec_params = dict(params)
            edited = str(decision.get("text") or "").strip()
            if edited and "text" in exec_params:
                exec_params["text"] = edited
            selected = str(decision.get("selected") or "").strip()
            invalid = None
            ambiguous: list[str] = []
            if selected:
                entry, ambiguous = control_module.match_model(
                    bridge.model_catalog, selected)
                if entry is not None:
                    exec_params["value"] = entry
                elif selected in bridge.model_catalog:
                    exec_params["value"] = selected
                else:
                    invalid = selected
            scope = str(decision.get("scope") or "").strip().lower()
            if action == "set_model" and scope in ("session", "default"):
                exec_params["scope"] = scope
            bad_thinking = str(decision.get("thinking") or "").strip()
            thinking = control_module.normalize_thinking(bad_thinking) if bad_thinking else None
            if thinking:
                exec_params["thinking"] = thinking
            elif bad_thinking:
                invalid = invalid or f"thinking level '{bad_thinking}'"
            if invalid is not None:
                state = "failed"
                if ambiguous:
                    numbered = ", ".join(
                        f"#{bridge.model_catalog.index(c) + 1} {c}"
                        for c in ambiguous if c in bridge.model_catalog)
                    outcome = (f"Selection '{invalid}' is ambiguous. Candidates: {numbered}. "
                               "Ask the user for the picker number.")
                else:
                    outcome = f"Invalid selection '{invalid}'; nothing was done."
            else:
                try:
                    ok, result = await bridge.call(
                        action, exec_params, timeout=control_module.EXECUTE_TIMEOUT_S)
                except asyncio.TimeoutError:
                    ok, result = False, "timed out waiting for Desktop"
                state = "done" if ok else "failed"
                outcome = control_module.clip(result if ok else f"failed: {result}", 1200)
    try:
        await browser.send_text(_dump(
            {"type": "control_done", "id": cid, "action": action, "state": state,
             "detail": outcome[:200]}))
    except Exception:
        pass
    notes.push(
        f"Control action '{action}' outcome ({state}): {outcome}\n"
        f"Tell the user in one or two short spoken sentences. Confirmation {cid} "
        "is finished; do not repeat or re-ask it.")
    await _release(notes, cid, "control finished")


async def _handle_confirm_control(call_id: str, args: dict, live: LiveSession,
                                  bridge: ControlBridge | None) -> None:
    """A spoken confirm/cancel for a pending on-screen confirmation."""
    cid = str((args or {}).get("confirmation_id") or (args or {}).get("id") or "").strip()
    word = str((args or {}).get("decision") or "confirm").strip().lower()
    word = ("confirm" if word in ("confirm", "proceed", "yes")
            else "cancel" if word in ("cancel", "no") else "")
    selection = str((args or {}).get("selection") or "").strip()
    scope = str((args or {}).get("scope") or "").strip().lower()
    thinking = str((args or {}).get("thinking") or "").strip()
    if not cid or not word or bridge is None:
        await live.send_function_response(
            call_id, "BAD_REQUEST give a confirmation id and decision confirm or cancel.",
            tools_module.CONFIRM_NAME)
        return
    status = await bridge.voice_decision(cid, word, selected=selection,
                                         scope=scope, thinking=thinking)
    messages = {
        "unknown": (f"UNKNOWN_CONFIRMATION {cid}: no such pending confirmation "
                    "(it may have expired)."),
        "refused_tier3": (f"VOICE_CONFIRMATION_REFUSED {cid}: this risk level needs "
                          "the on-screen button with the typed phrase. Nothing was done."),
        "noted": (f"Voice confirmation received for {cid}; it runs once the on-screen "
                  "reading time finishes." if word == "confirm"
                  else f"Cancellation sent for {cid}."),
    }
    await live.send_function_response(call_id, messages[status], tools_module.CONFIRM_NAME)


async def _handle_tool_call(call: dict, live: LiveSession, browser: Any,
                            book: agent_lane.RunBook, session_key: str | None,
                            profile: str | None, notes: NoteQueue,
                            bridge: ControlBridge | None = None) -> None:
    """Receipt first, work in the pool. The only await here is a small local socket send.

    The rule is about not waiting on a *run* (seconds to minutes), not about never
    awaiting: a receipt frame is what lets the model keep talking, so it goes out now.
    """
    call_id = str(call.get("id") or "")
    name = call.get("name")
    args = call.get("args") or {}
    if not call_id:
        logger.warning("hermes-gemini-live: tool call with no id was dropped")
        return
    if name == tools_module.BOARD_NAME:
        await live.send_function_response(call_id, book.board(), name)
        return
    if name == tools_module.UPDATE_NAME:
        await _update_task(call_id, args, live, browser, book, session_key, profile)
        return
    if name == tools_module.CONTROL_NAME:
        await _handle_control(call_id, args, live, browser, notes, bridge)
        return
    if name == tools_module.CONFIRM_NAME:
        await _handle_confirm_control(call_id, args, live, bridge)
        return

    task = tools_module.compose_prompt(args)
    if not task:
        await live.send_function_response(call_id, "No task text was supplied.", name)
        return

    loop = asyncio.get_running_loop()
    await live.send_function_response(
        call_id,
        f"WORK_STARTED {call_id}: Hermes is running it. Do not describe any result yet.",
        name)
    # The panel shows what the user asked for, not the shaping instruction appended for the
    # worker — otherwise every task row ends with a paragraph about voice output.
    await browser.send_text(_dump({"type": "task_started", "id": call_id,
                                   "prompt": str(args.get("task") or "").strip()[:200]}))
    agent_lane.start_task(
        task,
        on_finished=_make_finisher(notes, browser, loop),
        session_key=session_key,
        book=book,
        profile=profile,
        # One name per task: the id in this receipt is the id the model addresses later.
        task_id=call_id,
        on_needs_input=_make_parker(notes, browser, loop),
    )


async def _update_task(call_id: str, args: dict, live: LiveSession, browser: Any,
                       book: agent_lane.RunBook, session_key: str | None,
                       profile: str | None) -> None:
    """Answer, redirect or abandon a task the model already started.

    These hit the api_server, so they go off-loop with ``to_thread``: the audio loop keeps
    running, only this one tool call waits — which is what the model asked for.
    """
    task = str(args.get("task") or "").strip().lstrip("#")
    action = str(args.get("action") or "").strip().lower()
    answer = str(args.get("answer") or "").strip()
    if action not in tools_module.ACTIONS:
        await live.send_function_response(
            call_id, f"BAD_REQUEST unknown action '{action}'; "
                     f"use {', '.join(tools_module.ACTIONS)}.")
        return
    run_id = book.run_id(task)
    if not run_id:
        await live.send_function_response(
            call_id, f"NO_SUCH_TASK {task}: it is not on this call's board. "
                     f"Call hermes_tasks to see what is.")
        return

    try:
        if action == "deny":
            agent_lane.approve(run_id, "deny",
                               book.request_id(task), session_key=session_key, profile=profile)
        elif action == "steer":
            agent_lane.steer(run_id, answer or "The user has no further instruction.",
                             session_key=session_key, profile=profile)
        else:
            agent_lane.stop(run_id, session_key=session_key, profile=profile)
    except agent_lane.LaneUnavailable as exc:
        # A refused control is news the model must say out loud — silently retrying would
        # leave the user believing their answer landed.
        book.set_state(task, "needs_input", question=str(exc))
        await live.send_function_response(call_id, f"UPDATE_FAILED {task}: {exc}")
        await browser.send_text(_dump({"type": "task_failed", "id": task,
                                       "detail": str(exc)[:200]}))
        return

    book.set_state(task, "running" if action == "steer" else "cancelled")
    await live.send_function_response(call_id, f"UPDATE_DONE {task} {action}.")
    await browser.send_text(_dump({"type": "task_update", "id": task, "action": action}))


async def _user_approval(value: dict, live: LiveSession, browser: Any,
                         book: agent_lane.RunBook, session_key: str | None,
                         profile: str | None) -> None:
    """The user pressed Approve or Deny on the Desktop control.

    This is the only path that can approve a parked run: it arrives on the authenticated
    relay socket from the renderer, never from a Live ``toolCall``, so nothing the model
    hears or reads can trigger it. Only ``once`` is ever granted.
    """
    task = str(value.get("id") or "").strip().lstrip("#")
    action = "approve" if value.get("choice") == "approve" else "deny"
    run_id = book.run_id(task)
    if not run_id:
        await browser.send_text(_dump({"type": "task_failed", "id": task,
                                       "detail": "that task is not on this call's board"}))
        return
    try:
        await asyncio.to_thread(agent_lane.approve, run_id,
                                "once" if action == "approve" else "deny",
                                book.request_id(task), session_key=session_key, profile=profile)
    except agent_lane.LaneUnavailable as exc:
        await browser.send_text(_dump({"type": "task_failed", "id": task,
                                       "detail": str(exc)[:200]}))
        return
    book.set_state(task, "running" if action == "approve" else "cancelled")
    await browser.send_text(_dump({"type": "task_update", "id": task, "action": action}))
    await live.send_text(f"The user pressed {action.capitalize()} on task #{task}. "
                         "Acknowledge it in a few words.")


def _hand_off(coro, loop: asyncio.AbstractEventLoop, task_id: str, why: str) -> None:
    try:
        asyncio.run_coroutine_threadsafe(coro, loop)
    except RuntimeError:
        # The loop is gone: the call ended while Hermes was still working. The run keeps
        # going and its news simply goes unspoken, which is said here rather than dying
        # quietly on a worker thread.
        logger.info("hermes-gemini-live: task %s %s after its call closed", task_id, why)


def _make_parker(notes: NoteQueue, browser: Any, loop: asyncio.AbstractEventLoop):
    """A worker-thread callback that queues the question a parked run is waiting on."""
    def on_needs_input(task_id: str, question: str, request_id: str) -> None:
        async def deliver() -> None:
            notes.push(NEEDS_NOTE.format(task_id=task_id, question=question), urgent=True)
            await browser.send_text(_dump({"type": "task_needs_input", "id": task_id,
                                           "question": question[:200]}))
            await _release(notes, task_id, "is waiting")

        _hand_off(deliver(), loop, task_id, "was waiting")

    return on_needs_input


def _make_finisher(notes: NoteQueue, browser: Any,
                   loop: asyncio.AbstractEventLoop):
    """A worker-thread callback that queues a finished result for the next gap in speech."""
    def on_finished(task_id: str, state: str, text: str) -> None:
        async def deliver() -> None:
            notes.push(RESULT_NOTE.format(task_id=task_id, state=state, text=text or "no output"))
            await browser.send_text(_dump({"type": "task_done", "id": task_id,
                                           "state": state}))
            await _release(notes, task_id, "finished")

        _hand_off(deliver(), loop, task_id, "finished")

    return on_finished


async def _release(notes: NoteQueue, task_id: str, why: str) -> None:
    """Try to speak a note straight away if the model happens to be quiet.

    A dead socket here is not a lost result: the note stays queued and the pump retries it
    on its next wake-up, so the only thing to report is that the early attempt failed.
    """
    try:
        await notes.release_quietly()
    except LiveError as exc:
        logger.info("hermes-gemini-live: task %s %s but the call is closing (%s)",
                    task_id, why, exc)


async def _live_to_browser(browser: Any, live: LiveSession, note: dict,
                           book: agent_lane.RunBook, session_key: str | None,
                           profile: str | None, notes: NoteQueue,
                           bridge: ControlBridge | None = None) -> None:
    while True:
        try:
            # The timeout is not a liveness check, it is the other half of the queue: a
            # result that landed mid-sentence has to be released once the model stops, and
            # frames only arrive while it is talking.
            raw = await asyncio.wait_for(live.recv(), timeout=QUIET_BEFORE_NOTE_S)
        except asyncio.TimeoutError:
            await notes.release_quietly()
            continue
        for frame in wire.browser_frames(raw):
            if frame["type"] == "audio":
                notes.speaking()
            await browser.send_text(_dump(frame))
            if frame["type"] == "error":
                note["reason"] = frame["detail"]
                return
            if frame["type"] in TERMINAL_FRAME_TYPES:
                note["reason"] = f"server ended the session ({frame.get('timeLeft') or 'now'})"
                return
            if frame["type"] == "tool_call":
                for call in frame["calls"]:
                    await _handle_tool_call(call, live, browser, book, session_key,
                                            profile, notes, bridge=bridge)
        await notes.release_quietly()


def _loads(message: str) -> dict:
    try:
        value = json.loads(message)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _frame_type(message: str) -> str:
    value = _loads(message)
    kind = value.get("type")
    if kind == "audio" and not str(value.get("data") or "").strip():
        return ""
    if kind == "text" and not str(value.get("text") or "").strip():
        return ""
    if kind == "approval" and not (str(value.get("id") or "").strip()
                                   and value.get("choice") in ("approve", "deny")):
        return ""
    if kind == "control_result" and not str(value.get("id") or "").strip():
        return ""
    if kind == "control_decision" and not (str(value.get("id") or "").strip()
                                           and value.get("decision") in ("proceed", "cancel")):
        return ""
    return kind if kind in ("audio", "text", "approval", "close", "context",
                            "control_result", "control_decision") else ""


def _b64(message: str) -> str:
    return str(_loads(message).get("data") or "")


def _text(message: str) -> str:
    return str(_loads(message).get("text") or "")[:4000]


def _dump(frame: dict) -> str:
    return json.dumps(frame, separators=(",", ":"))


async def run_relay(browser: Any, session_key: str | None = None,
                     profile: str | None = None) -> None:
    """Own the whole call. The caller has already accepted the upgrade."""
    note: dict = {"reason": ""}
    # The serving home decides the profile, not a query parameter a client could send:
    # an unprefixed run resumes in the DEFAULT profile's store, so this is the one place
    # that must be right for delegated work to land in the right memory.
    profile = profile or config.serving_profile()
    # Off the audio loop: a probe is a network round trip, and a slow gateway must not
    # cost the user a dropped syllable.
    lane_status, lane_detail = await asyncio.to_thread(agent_lane.probe, session_key, profile)
    offer_tools = lane_status == agent_lane.STATUS_OK
    if not offer_tools:
        logger.warning("hermes-gemini-live: agent lane unavailable (%s: %s)",
                       lane_status, lane_detail)
    try:
        live = await LiveSession.open(tools_module.declarations() if offer_tools else None)
    except (LiveError, ConfigError) as exc:
        logger.warning("hermes-gemini-live: call refused: %s", exc)
        await browser.send_text(_dump({"type": "error", "detail": str(exc)}))
        return
    if not offer_tools:
        await browser.send_text(_dump({"type": "lane", "status": lane_status,
                                       "detail": lane_detail}))

    book = agent_lane.RunBook()
    notes = NoteQueue(live)
    bridge = ControlBridge(browser)
    up = asyncio.create_task(_browser_to_live(browser, live, note, book, session_key, profile,
                                              bridge=bridge))
    down = asyncio.create_task(_live_to_browser(browser, live, note, book, session_key,
                                                profile, notes, bridge=bridge))
    try:
        done, pending = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            error = task.exception()
            if not error:
                continue
            note["reason"] = str(error)
            if task is up:
                # Which pump failed says who left. The browser pump only dies when the page
                # goes away — a navigation, not a fault — and there is nobody to tell, so
                # this is logged as an ordinary end. The panel used to receive an error
                # frame here, which read as "the system failed" every time the user clicked
                # somewhere else mid-call.
                logger.info("hermes-gemini-live: call ended (%s from the browser side)",
                            type(error).__name__)
                continue
            logger.warning("hermes-gemini-live: relay pump failed: %s: %s",
                           type(error).__name__, error)
            await browser.send_text(_dump({"type": "error", "detail": _safe(error),
                                           "ended": True}))
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        # A pump that lost the race can finish with an exception nobody asked for — the
        # cancel lands after it already raised. Retrieving it here keeps asyncio from
        # printing a bare traceback that looks like a crash in the log.
        for task in (up, down):
            if task.done() and not task.cancelled():
                task.exception()
        bridge.fail_all()
        await live.close()
        if notes.waiting():
            # Queued and never spoken: the result is real, the user simply hung up first.
            logger.info("hermes-gemini-live: call ended with %d result(s) still queued",
                        notes.waiting())
        if book.pending():
            logger.info("hermes-gemini-live: call ended with %d run(s) still going: %s",
                        len(book.pending()), ",".join(book.pending()))
        logger.info("hermes-gemini-live: call ended (%s)", note["reason"] or "ended")


def _safe(error: BaseException) -> str:
    text = str(error) or type(error).__name__
    return text if "key=" not in text else "the Gemini Live socket failed"

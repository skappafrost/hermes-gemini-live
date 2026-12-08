"""Voice control: the registry, the tiers, and the relay<->renderer bridge.

The renderer handlers themselves need a live Desktop, so what is pinned here is
the contract: every action the model is offered has a tier and a renderer
counterpart, tier 3 refuses voice confirmation, and a bridge round trip
resolves exactly what the renderer sends back.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from hermes_gemini_live import control, relay, tools

_ROOT = Path(__file__).resolve().parent.parent


def test_unknown_actions_have_no_tier_and_cron_tiers_are_dynamic():
    assert control.tier_for("nuke_everything", {}) is None
    assert control.tier_for("cron_manage", {"value": "list"}) == 0
    assert control.tier_for("cron_manage", {}) == 0
    assert control.tier_for("cron_manage", {"value": "pause"}) == 2
    assert control.tier_for("cron_manage", {"value": "explode"}) is None
    assert control.tier_for("set_model", {"value": "x"}) == 2
    assert control.tier_for("restart_gateway", {}) == 3
    assert control.tier_for("list_sessions", {}) == 0


def test_describe_and_min_read_scale_with_risk_and_text():
    summary, detail = control.describe("restart_gateway", {})
    assert "Restart" in summary and "disconnect" in detail
    assert control.min_read_seconds(1, summary, detail) == 0.0
    assert control.min_read_seconds(2, summary, detail) >= 3.0
    assert control.min_read_seconds(3, summary, detail) >= 8.0
    long_detail = "word " * 150
    assert control.min_read_seconds(2, summary, long_detail) > control.min_read_seconds(2, summary, detail)


def test_results_are_redacted_before_they_can_be_spoken():
    secret = "sk-" + "a" * 24
    text = f"Bearer abcdef123456 api_key=hunter2secret {secret} done"
    out = control.redact(text)
    assert "abcdef123456" not in out
    assert "hunter2secret" not in out
    assert secret not in out
    assert "<redacted>" in out
    clipped = control.clip("x" * 5000, limit=100)
    assert clipped.endswith("[truncated]") and len(clipped) <= 120


def test_declarations_offer_the_control_verbs_from_the_registry():
    entries = {entry["name"]: entry for entry in tools.declarations()}
    assert tools.CONTROL_NAME in entries and tools.CONFIRM_NAME in entries
    control_params = entries[tools.CONTROL_NAME]["parameters"]
    assert control_params["properties"]["action"]["enum"] == list(control.ACTIONS)
    assert control_params["required"] == ["action"]
    confirm_params = entries[tools.CONFIRM_NAME]["parameters"]
    assert confirm_params["required"] == ["confirmation_id", "decision"]


def test_every_control_action_has_a_renderer_handler():
    js = (_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")
    for action in control.ACTIONS:
        assert f"case '{action}'" in js, action
    assert "control_confirm" in js
    assert "DialogContent" in js and "backdrop-blur-md" in js
    assert "This session only" in js and "Default for new chats" in js
    assert "You are about to switch" in js and "may incur provider charges" in js
    assert "parsePickerNumber" in js and "Ambiguous — say the number" in js


class FakeBrowser:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, payload):
        self.sent.append(json.loads(payload))


@pytest.mark.asyncio
async def test_bridge_call_round_trips_through_the_renderer():
    browser = FakeBrowser()
    bridge = relay.ControlBridge(browser)
    task = asyncio.create_task(bridge.call("list_sessions", {}, timeout=5))
    while not browser.sent:
        await asyncio.sleep(0)
    frame = browser.sent[0]
    assert frame["type"] == "control_request" and frame["action"] == "list_sessions"
    bridge.resolve_call(frame["id"], True, "1. Foo")
    assert await task == (True, "1. Foo")


@pytest.mark.asyncio
async def test_voice_confirmation_is_forwarded_but_tier3_refuses_it():
    browser = FakeBrowser()
    bridge = relay.ControlBridge(browser)

    cid = await bridge.open_confirmation("set_model", {"value": "x/y"}, 2, "Switch model", "detail")
    frame = browser.sent[-1]
    assert frame["type"] == "control_confirm" and frame["tier"] == 2 and frame["phrase"] == ""
    assert await bridge.voice_decision(cid, "confirm") == "noted"
    assert browser.sent[-1] == {"type": "control_voice", "id": cid, "decision": "confirm", "selected": "", "scope": "", "thinking": ""}
    bridge.resolve_decision(cid, {"decision": "proceed", "via": "voice"})
    assert await asyncio.wait_for(bridge.decision_future(cid), 1) == {"decision": "proceed", "via": "voice"}

    cid3 = await bridge.open_confirmation("restart_gateway", {}, 3, "Restart", "detail")
    assert browser.sent[-1]["phrase"] == control.CONFIRM_PHRASE
    assert await bridge.voice_decision(cid3, "confirm") == "refused_tier3"
    assert await bridge.voice_decision(cid3, "cancel") == "noted"
    assert await bridge.voice_decision("cfm-999", "confirm") == "unknown"


def test_match_model_exact_index_unique_and_ambiguous():
    catalog = ["anthropic/claude-opus-4-8", "anthropic/claude-opus-4-7",
               "openai/gpt-5", "nous/hermes-4"]
    assert control.match_model(catalog, "openai/gpt-5") == ("openai/gpt-5", [])
    assert control.match_model(catalog, "#3") == ("openai/gpt-5", [])
    assert control.match_model(catalog, "number 3") == ("openai/gpt-5", [])
    assert control.match_model(catalog, "số 2") == ("anthropic/claude-opus-4-7", [])
    assert control.match_model(catalog, "GPT 5") == ("openai/gpt-5", [])
    entry, candidates = control.match_model(catalog, "claude opus")
    assert entry is None
    assert set(candidates) == {"anthropic/claude-opus-4-8", "anthropic/claude-opus-4-7"}
    assert control.match_model(catalog, "gpt-99") == (None, [])
    entry, candidates = control.match_model(catalog, "9")
    assert entry is None and candidates == catalog[:5]
    assert control.parse_model_catalog("1. a/b\n2. c/d\n\n") == ["a/b", "c/d"]


class FakeLive:
    def __init__(self):
        self.responses: list[tuple] = []
        self.texts: list[str] = []

    async def send_text(self, text):
        self.texts.append(text)

    async def send_function_response(self, call_id, result, name=None):
        self.responses.append((call_id, result, name))


@pytest.mark.asyncio
async def test_set_model_fetches_catalog_then_opens_picker_for_vague_names():
    # The voice model kept inventing ids from memory and being rejected by the
    # gateway. Now the relay loads the catalog itself when the model skipped
    # list_models, and a vague name opens the picker narrowed to the matches
    # instead of guessing or failing outright.
    live = FakeLive()
    browser = FakeBrowser()
    bridge = relay.ControlBridge(browser)
    notes = relay.NoteQueue(live)

    task = asyncio.create_task(relay._handle_control(
        "c1", {"action": "set_model", "value": "claude opus"}, live, browser, notes, bridge))
    for _ in range(50):
        if any(f.get("action") == "list_models" for f in browser.sent):
            break
        await asyncio.sleep(0.01)
    request = next(f for f in browser.sent if f.get("action") == "list_models")
    bridge.resolve_call(request["id"], True,
                        "1. anthropic/claude-opus-4-8\n"
                        "2. anthropic/claude-opus-4-7\n"
                        "3. openai/gpt-5")
    await task

    assert live.responses[-1][1].startswith("CONFIRMATION_PENDING")
    picker = browser.sent[-1]
    assert picker["kind"] == "model_picker" and picker["query"] == "claude opus"
    assert [o["id"] for o in picker["options"]] == [
        "anthropic/claude-opus-4-8", "anthropic/claude-opus-4-7"]
    assert [o["n"] for o in picker["options"]] == [1, 2]

    # A spoken-style selection executes with the exact chosen id.
    bridge.resolve_decision(picker["id"],
                            {"decision": "proceed", "via": "voice",
                             "selected": "anthropic/claude-opus-4-7"})
    for _ in range(50):
        if any(f.get("type") == "control_request" and f.get("action") == "set_model"
               for f in browser.sent):
            break
        await asyncio.sleep(0.01)
    exec_request = next(f for f in browser.sent
                         if f.get("type") == "control_request"
                         and f.get("action") == "set_model")
    assert exec_request["params"]["value"] == "anthropic/claude-opus-4-7"
    bridge.resolve_call(exec_request["id"], True, "Switched")
    for _ in range(50):
        if any(f["type"] == "control_done" for f in browser.sent):
            break
        await asyncio.sleep(0.01)
    done = [f for f in browser.sent if f["type"] == "control_done"]
    assert done and done[-1]["state"] == "done"


def test_normalize_thinking_numbers_and_names():
    assert control.normalize_thinking("0") == "none"
    assert control.normalize_thinking("1") == "low"
    assert control.normalize_thinking("2") == "medium"
    assert control.normalize_thinking("3") == "high"
    assert control.normalize_thinking("6") == "ultra"
    assert control.normalize_thinking("Minimal") == "minimal"
    assert control.normalize_thinking("off") == "none"
    assert control.normalize_thinking("banana") is None
    assert control.tier_for("set_thinking", {"value": "3"}) == 2


@pytest.mark.asyncio
async def test_an_exact_model_pick_still_opens_the_picker_with_scope_and_thinking():
    live = FakeLive()
    browser = FakeBrowser()
    bridge = relay.ControlBridge(browser)
    bridge.model_catalog = ["anthropic/claude-opus-4-8", "openai/gpt-5", "nous/hermes-4"]
    notes = relay.NoteQueue(live)

    await relay._handle_control("c9", {"action": "set_model", "value": "gpt-5"},
                                live, browser, notes, bridge)
    assert live.responses[-1][1].startswith("CONFIRMATION_PENDING")
    picker = browser.sent[-1]
    assert picker["kind"] == "model_picker"
    assert picker["minReadS"] == 10.0
    assert [o["id"] for o in picker["options"]] == bridge.model_catalog

    bridge.resolve_decision(picker["id"],
                            {"decision": "proceed", "via": "button",
                             "selected": "openai/gpt-5", "scope": "default",
                             "thinking": "3"})
    for _ in range(50):
        if any(f.get("type") == "control_request" and f.get("action") == "set_model"
               for f in browser.sent):
            break
        await asyncio.sleep(0.01)
    exec_request = next(f for f in browser.sent
                         if f.get("type") == "control_request"
                         and f.get("action") == "set_model")
    assert exec_request["params"]["value"] == "openai/gpt-5"
    assert exec_request["params"]["scope"] == "default"
    assert exec_request["params"]["thinking"] == "high"
    bridge.resolve_call(exec_request["id"], True, "Switched")
    for _ in range(50):
        if any(f["type"] == "control_done" for f in browser.sent):
            break
        await asyncio.sleep(0.01)
    done = [f for f in browser.sent if f["type"] == "control_done"]
    assert done and done[-1]["state"] == "done"


@pytest.mark.asyncio
async def test_set_thinking_normalizes_numbers_and_rejects_garbage():
    live = FakeLive()
    browser = FakeBrowser()
    bridge = relay.ControlBridge(browser)
    notes = relay.NoteQueue(live)

    await relay._handle_control("ct1", {"action": "set_thinking", "value": "3"},
                                live, browser, notes, bridge)
    assert live.responses[-1][1].startswith("CONFIRMATION_PENDING")
    frame = browser.sent[-1]
    assert frame["type"] == "control_confirm" and "high" in frame["summary"]
    bridge.resolve_decision(frame["id"], {"decision": "cancel", "via": "button"})
    for _ in range(50):
        if any(f["type"] == "control_done" for f in browser.sent):
            break
        await asyncio.sleep(0.01)

    await relay._handle_control("ct2", {"action": "set_thinking", "value": "banana"},
                                live, browser, notes, bridge)
    assert live.responses[-1][1].startswith("BAD_REQUEST thinking level")


@pytest.mark.asyncio
async def test_an_ambiguous_spoken_selection_reports_numbered_candidates():
    # Two providers carry the same bare model id. A bare-name selection cannot
    # decide between them, so the outcome must say so with picker numbers —
    # the user then picks by number, which always resolves.
    live = FakeLive()
    browser = FakeBrowser()
    bridge = relay.ControlBridge(browser)
    bridge.model_catalog = ["nous/stealth/tinsel-alpha",
                            "local/stealth/tinsel-alpha", "openai/gpt-5"]
    notes = relay.NoteQueue(live)

    await relay._handle_control("c1", {"action": "set_model", "value": "tinsel alpha"},
                                live, browser, notes, bridge)
    picker = browser.sent[-1]
    assert picker["kind"] == "model_picker"
    assert [o["n"] for o in picker["options"]] == [1, 2]

    bridge.resolve_decision(picker["id"],
                            {"decision": "proceed", "via": "voice",
                             "selected": "stealth/tinsel-alpha"})
    for _ in range(50):
        if any(f["type"] == "control_done" for f in browser.sent):
            break
        await asyncio.sleep(0.01)
    done = [f for f in browser.sent if f["type"] == "control_done"]
    assert done and done[-1]["state"] == "failed"
    assert "#1 nous/stealth/tinsel-alpha" in done[-1]["detail"]
    assert "#2 local/stealth/tinsel-alpha" in done[-1]["detail"]
    assert not any(f.get("type") == "control_request" and f.get("action") == "set_model"
                   for f in browser.sent)


@pytest.mark.asyncio
async def test_list_models_result_steers_the_model_to_the_picker():
    live = FakeLive()
    browser = FakeBrowser()
    bridge = relay.ControlBridge(browser)
    notes = relay.NoteQueue(live)

    task = asyncio.create_task(relay._handle_control(
        "cl1", {"action": "list_models"}, live, browser, notes, bridge))
    for _ in range(50):
        if any(f.get("action") == "list_models" for f in browser.sent):
            break
        await asyncio.sleep(0.01)
    request = next(f for f in browser.sent if f.get("action") == "list_models")
    bridge.resolve_call(request["id"], True, "1. openai/gpt-5\n2. anthropic/claude-opus-4-8")
    await task

    assert bridge.model_catalog == ["openai/gpt-5", "anthropic/claude-opus-4-8"]
    assert "call set_model now" in live.responses[-1][1]
    assert "instead of reading this list aloud" in live.responses[-1][1]

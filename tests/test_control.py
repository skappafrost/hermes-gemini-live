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
    assert browser.sent[-1] == {"type": "control_voice", "id": cid, "decision": "confirm"}
    bridge.resolve_decision(cid, {"decision": "proceed", "via": "voice"})
    assert await asyncio.wait_for(bridge.decision_future(cid), 1) == {"decision": "proceed", "via": "voice"}

    cid3 = await bridge.open_confirmation("restart_gateway", {}, 3, "Restart", "detail")
    assert browser.sent[-1]["phrase"] == control.CONFIRM_PHRASE
    assert await bridge.voice_decision(cid3, "confirm") == "refused_tier3"
    assert await bridge.voice_decision(cid3, "cancel") == "noted"
    assert await bridge.voice_decision("cfm-999", "confirm") == "unknown"

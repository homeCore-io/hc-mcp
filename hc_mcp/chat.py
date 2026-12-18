"""One turn of the in-app chat: the person's message in, the reply out, as a
stream the chat screen draws while it is written.

The loop asks the model, runs the tools it calls (from the same registry the
MCP server serves), and asks again until the model is done. It never goes
beyond the person asking: the model sees only the tools the settings allow
and the person's scopes cover. A tool that changes something stops for the
person's say so first when "Ask before every change" is on, and a device that
counts for security needs "Locks, doors and security" as well.

What goes on the stream (all through the SDK's StreamContext; the full list,
with every field, is in docs/chat-events.md):

- ``progress`` with ``data.kind == "text"``: reply text as it is written;
- ``item`` add/update: a part of the reply, keyed by ``id``: a step chip
  (``step``), a device card (``devices``), tap replies (``suggestions``), what
  happened to a change (``decided``), a plain note (``notice``);
- ``awaiting_user`` with ``data.kind == "confirm"``: the confirm card;
- ``complete``: the whole reply as stored, so the screen can redraw it exactly;
- ``error``: in words for the person.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
import jsonschema

from . import guides, registry, security
from .chats import Chat
from .homecore_client import seg
from .provider import END, MAX_TOKENS, REFUSAL, Canceled, Provider, ProviderError, ToolCall
from .registry import ToolSpec
from .settings import Settings
from .tools import house

log = logging.getLogger(__name__)

#: Rounds of tool calls in one reply before the loop gives up.
MAX_ROUNDS = 12
#: How long a confirm card waits for an answer.
CONFIRM_TIMEOUT_SECS = 10 * 60
#: A tool result longer than this is cut, with a note saying so.
MAX_RESULT_CHARS = 40_000
#: Text is sent in pieces at least this long, or this often.
TEXT_FLUSH_CHARS = 48
TEXT_FLUSH_SECS = 0.08

SECURITY_REFUSAL = (
    "Not done: {names} counts for security (locks, doors and the like), and the "
    "assistant isn't allowed to control those. An admin can allow it in "
    "Settings > Plugins > Assistant, under Locks, doors and security."
)

#: What the model writes for an automation, for the person to check.
EXPLAIN_SCHEMA = {
    "type": "object",
    "description": (
        "The automation in plain words, for the person to check before it is saved. "
        "One short line per item, using the names people use (rooms, device names), "
        "no ids or JSON."
    ),
    "properties": {
        "when": {"type": "array", "items": {"type": "string"}},
        "only_if": {"type": "array", "items": {"type": "string"}},
        "do": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["when", "do"],
}
EXPLAINED = {"create_rule", "update_rule"}


def chat_schema(spec: ToolSpec) -> dict:
    """A tool's input schema as the chat offers it."""
    schema = json.loads(json.dumps(spec.input_schema))
    if spec.name in EXPLAINED:
        schema["properties"]["explain"] = EXPLAIN_SCHEMA
        schema.setdefault("required", []).append("explain")
    return schema


def tool_defs(tools: list[ToolSpec]) -> list[dict]:
    return [
        {"name": t.name, "description": t.chat_description, "input_schema": chat_schema(t)}
        for t in tools
    ]


def title_from(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= 60 else line[:57].rstrip() + "..."


def system_prompt(
    *,
    caller: dict,
    tools: list[ToolSpec],
    settings: Settings,
    units: str | None,
) -> str:
    """The system prompt. It must not change from one message to the next of a
    chat (Claude's earlier thinking is valid only under the same prompt), so it
    holds nothing that moves, such as the time: that goes with each message,
    see :func:`stamped`."""
    name = caller.get("username") or "someone"
    role = (caller.get("role") or "user").replace("_", " ")
    offered = {t.name for t in tools}
    cannot = []
    held = caller.get("scopes") or []

    def why(scope: str) -> str:
        if scope not in held:
            return "not allowed for their account"
        return "turned off in the assistant's settings"

    # A rule editor runs scenes without commanding devices, and a device
    # operator the other way round: each is told only what they lack.
    devices, scenes = "command_device" in offered, "run_scene" in offered
    if not devices and not scenes:
        cannot.append(f"control devices or run scenes ({why('devices:command')})")
    elif not devices:
        cannot.append(f"control devices ({why('devices:command')})")
    elif not scenes:
        cannot.append(f"run scenes ({why('scenes:run')})")
    if "create_rule" not in offered:
        cannot.append(
            "make or change automations ("
            + (
                "only an admin or a user account can"
                if "automations:write" not in (caller.get("scopes") or [])
                else "turned off in the assistant's settings"
            )
            + ")"
        )
    if "save_scene" not in offered and "update_device" not in offered:
        cannot.append(
            "change the house setup: scenes, rotations, helpers, alert rules, device names "
            "and rooms ("
            + (
                "turned off in the assistant's settings"
                if not settings.house_setup
                else "not allowed for their account"
            )
            + ")"
        )
    if not settings.security:
        cannot.append(
            "control devices that count for security, such as locks and doors "
            "(an admin can allow it in the assistant's settings)"
        )
    temp = (
        "They read temperatures in °F: say temperatures in °F, and convert °F they give you "
        "to °C for homeCore."
        if units == "F"
        else "They read temperatures in °C."
    )
    lines = [
        (
            "You are the assistant inside homeCore, a home automation system, chatting with "
            f"{name} (role: {role}) in the homeCore app."
        ),
        (
            "Each message from them starts with the date and time where homeCore runs, in "
            "square brackets. They didn't type it."
        ),
        "",
        (
            "homeCore's words: devices (lights, switches, sensors, locks, thermostats; each has a "
            "device_id, a name, a room and attributes), rooms (also called areas), automations "
            "(each has triggers that start it, conditions that must hold, and actions it takes), "
            "scenes (saved states for several devices), rotations (a list of presets, playlists or "
            "favorites one device plays one at a time: play the next with play_rotation), modes "
            "(house-wide on/off states such as Away or Night), helpers (homeCore's own virtual "
            "devices: switches, timers, counters and the like), automation groups, alert rules and "
            "the house's calendars."
        ),
        (
            "Device attributes use one vocabulary: on, brightness_pct 0 to 100, color_temp in "
            "kelvin, locked, open, position 0 to 100 (100 is open), temperature and setpoints in "
            f"°C, battery_pct, motion. {temp}"
        ),
        "",
        "How to answer:",
        (
            "- Be brief and plain. Short sentences, everyday words, American spelling. No headings, "
            "no tables, no dashes as punctuation. Never show device ids, JSON or tool names."
        ),
        (
            "- Look things up with the tools rather than guessing; say so when you can't find "
            "something."
        ),
        "- To list devices, call show_devices instead of writing the list out.",
        "- When a short follow up is likely, end with suggest_replies (at most three).",
        (
            "- Before you make an automation, read one existing automation with get_rule to copy "
            "its exact shape, and fill in explain in plain words."
        ),
        (
            "- Anything that changes the house is shown to the person to confirm first when they "
            'have asked for that; just call the tool, and don\'t ask "shall I?" in text as well.'
        ),
        (
            "- If a tool says the person chose not to do something, accept it and don't try again "
            "unless they ask."
        ),
    ]
    if "whats_wrong" in offered:
        # Fixed text, decided by the tools offered: the same for every message
        # of a chat.
        lines.append(
            "- When something isn't working (devices ignore commands, an automation ran but "
            "nothing changed, devices went quiet), call whats_wrong first and tell them what it "
            "says in plain words, with its remedy."
        )
    if "read_skill" in offered and guides.skills():
        lines += [
            "",
            (
                "For how-to questions (installing or upgrading homeCore, settings, adding plugins, "
                "plugin runtimes or users, a development setup, writing a plugin, troubleshooting "
                "or tuning room presence from ESPresense), read the guide that covers it with "
                "read_skill before answering, and follow it. Name the screen "
                "in the app that does each step. Adding plugins, changing users and anything about "
                "security is for an admin: say so if the person isn't one. The guides:"
            ),
            *(f"- {s.name}: {s.description}" for s in guides.skills()),
        ]
    if cannot:
        lines += [
            "",
            f"{name} can't, through you: " + "; ".join(cannot) + ". If they ask, say so "
            "plainly and offer what you can do instead.",
        ]
    return "\n".join(lines)


# ── what a change will do, in words ──────────────────────────────────────────

_NOUNS = {
    "light": "lights",
    "switch": "switches",
    "lock": "locks",
    "fan": "fans",
    "cover": "covers",
    "thermostat": "thermostats",
    "climate": "thermostats",
    "outlet": "outlets",
}


def command_words(command: dict) -> tuple[str, str]:
    """What a device command does: the title's verb and the button, with
    ``{it}`` for "it" or "them"."""
    if "action" in command:
        return (f"Run {command['action']} on", "Do it")
    if command.get("on") is False:
        return ("Turn off", "Turn {it} off")
    if command.get("on") is True:
        return ("Turn on", "Turn {it} on")
    if command.get("locked") is True:
        return ("Lock", "Lock {it}")
    if command.get("locked") is False:
        return ("Unlock", "Unlock {it}")
    if command.get("position") == 100:
        return ("Open", "Open {it}")
    if command.get("position") == 0:
        return ("Close", "Close {it}")
    return ("Change", "Change {it}")


def command_preview(command: dict, devices: list[dict]) -> dict:
    verb, button = command_words(command)
    names = [house.device_label(d) for d in devices]
    if len(devices) == 1:
        title = f"{verb} {names[0]}"
    else:
        types = {d.get("device_type") for d in devices}
        noun = _NOUNS.get(types.pop(), "devices") if len(types) == 1 else "devices"
        title = f"{verb} {len(devices)} {noun}"
    return {
        "type": "devices",
        "title": title,
        "detail": ", ".join(names),
        "button": button.format(it="it" if len(devices) == 1 else "them"),
    }


# ── the stream ───────────────────────────────────────────────────────────────


class Stream:
    """Reports one reply to the chat screen and keeps the same parts for the
    stored chat. Wraps the SDK's StreamContext."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.parts: list[dict] = []
        self._text_part: dict | None = None
        self._pending = ""
        self._last_flush = 0.0

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex[:12]

    # text, as it is written

    def text(self, delta: str) -> None:
        if not delta:
            return
        if self._text_part is None:
            self._text_part = {"id": self.new_id(), "kind": "text", "text": ""}
            self.parts.append(self._text_part)
        self._text_part["text"] += delta
        self._pending += delta
        now = time.monotonic()
        if len(self._pending) >= TEXT_FLUSH_CHARS or now - self._last_flush >= TEXT_FLUSH_SECS:
            self.flush()

    def flush(self) -> None:
        if self._pending and self._text_part is not None:
            self.ctx.progress(
                data={"kind": "text", "part": self._text_part["id"], "delta": self._pending}
            )
        self._pending = ""
        self._last_flush = time.monotonic()

    def end_text(self) -> None:
        self.flush()
        self._text_part = None

    # parts

    def add(self, part: dict) -> dict:
        self.end_text()
        self.parts.append(part)
        self.ctx.item_add(part)
        return part

    def update(self, part: dict, **changes: Any) -> None:
        part.update(changes)
        self.ctx.item_update(part)

    def notice(self, text: str) -> None:
        self.add({"id": self.new_id(), "kind": "notice", "text": text})


@dataclass
class Decision:
    choice: str
    #: Why it was not a yes: "declined", "replied", "expired", "canceled".
    outcome: str = "done"


class Turn:
    """One reply to one message."""

    def __init__(
        self,
        *,
        ctx: Any,
        provider: Provider,
        settings: Settings,
        caller: dict,
        chat: Chat,
        units: str | None = None,
        save: Callable[[Chat], None] = lambda _c: None,
        key_scopes: list[str] | None = None,
        admin_key: bool = False,
    ) -> None:
        self.ctx = ctx
        self.provider = provider
        self.settings = settings
        self.caller = caller
        self.chat = chat
        self.units = units
        self.save = save
        self.stream = Stream(ctx)
        self.tools = registry.for_chat(
            scopes=caller.get("scopes") or [],
            role=caller.get("role"),
            enabled=settings.enabled_categories(),
            key_scopes=key_scopes,
            admin_key=admin_key,
        )
        self.by_name = {t.name: t for t in self.tools}
        self._security_ids: set[str] | None = None
        #: The person typed instead of answering a confirm card.
        self._replied = False

    # ── the loop ──────────────────────────────────────────────────────────

    async def run(self, text: str) -> dict:
        chat = self.chat
        messages = chat.api_messages
        start = len(messages)
        if not chat.title:
            chat.title = title_from(text)
        chat.turns.append({"role": "user", "text": text})
        messages.append(self.provider.user_message(stamped(text)))
        system = system_prompt(
            caller=self.caller, tools=self.tools, settings=self.settings, units=self.units
        )
        defs = tool_defs(self.tools)
        sig = tools_signature(defs)
        # Claude's earlier thinking is valid only under the prompt and tools it
        # was written with. They change only when the person's access or the
        # Assistant's settings do (or the chat predates keeping them); then
        # that thinking is left out, or the request is refused.
        if (
            start
            and (chat.system, chat.tools_sig) != (system, sig)
            and without_thinking(messages, start)
        ):
            log.info("chat: settings or access changed; earlier thinking left out")
        chat.system, chat.tools_sig = system, sig
        stopped: str | None = None
        retried = False
        nudged = False

        try:
            for round_no in range(MAX_ROUNDS):
                try:
                    reply = await self.provider.reply(
                        system=system,
                        messages=messages,
                        tools=defs,
                        on_text=self.stream.text,
                        should_stop=self.ctx.is_canceled,
                    )
                except ProviderError as exc:
                    # Thinking from a prompt this chat no longer has (a chat
                    # from before 0.1.9, say): leave it out and ask again, once.
                    if (
                        not retried
                        and exc.reason == "bad_request"
                        and is_thinking_mismatch(str(exc))
                        and without_thinking(messages, start)
                    ):
                        retried = True
                        log.warning("chat: earlier thinking refused; asking again without it")
                        continue
                    # Said to the person only, this left nothing to find out
                    # why a chat stopped.
                    log.warning(
                        "chat: Claude call failed at step %d (%s): %s",
                        round_no + 1,
                        exc.reason,
                        exc,
                    )
                    if round_no == 0:
                        # Nothing happened: leave the conversation as it was,
                        # so the next message is not answered twice.
                        del messages[start:]
                    self.stream.end_text()
                    self.stream.notice(str(exc))
                    self._finish()
                    return {"error": str(exc), "reason": exc.reason}
                self.stream.end_text()
                if reply.stop == REFUSAL:
                    # Declined, maybe mid-stream: what came before it is cut
                    # short (a tool call in it would never be answered, and
                    # the API refuse the chat from then on), so it is not
                    # kept, nor, at the first step, the question that was
                    # declined, which would only be declined again.
                    log.warning("chat: Claude declined at step %d", round_no + 1)
                    if round_no == 0:
                        del messages[start:]
                    self.stream.notice("Claude declined to answer that.")
                    break
                messages.append({"role": "assistant", "content": reply.content or _EMPTY})
                if not reply.tool_calls:
                    if reply.stop == MAX_TOKENS:
                        # Without this, a reply cut off mid-sentence ended
                        # there as if that were all.
                        log.warning("chat: reply cut off at max_tokens")
                        self.stream.notice("The reply ran too long and was cut off.")
                        break
                    if has_words(reply.content):
                        break
                    # It looked things up, then stopped without a word: the
                    # person sees only the steps. Ask for the answer, once.
                    if self._replied:
                        break
                    if reply.stop == END and not nudged:
                        nudged = True
                        log.warning("chat: reply had no words; asking for them")
                        messages.append(self.provider.user_message(NO_WORDS_NUDGE))
                        continue
                    log.warning("chat: reply ended without words (%s)", reply.stop)
                    self.stream.notice(
                        "Claude stopped without an answer. Try asking again, or ask "
                        "something smaller."
                    )
                    break
                if reply.stop == MAX_TOKENS:
                    messages.append(
                        self.provider.tool_results_message(
                            [
                                (c.id, "The reply was cut off; nothing ran.", True)
                                for c in reply.tool_calls
                            ]
                        )
                    )
                    self.stream.notice("The reply ran too long and was cut off. Nothing changed.")
                    break

                results = []
                for call in reply.tool_calls:
                    if self.ctx.is_canceled():
                        results.append((call.id, "Stopped by the person; nothing ran.", True))
                        continue
                    try:
                        results.append(await self.call(call))
                    except Canceled:
                        raise
                    except Exception as exc:  # noqa: BLE001 - told to the model
                        # Before the tool itself ran: the security check or
                        # the confirm card's lookups. Raised, it left this
                        # reply's tool call unanswered in the chat, and the
                        # API refused every later message in it.
                        log.warning("chat: %s failed before it ran: %s", call.name, _failure(exc))
                        self.stream.end_text()
                        results.append((call.id, f"Not done: {_failure(exc)}", True))
                messages.append(self.provider.tool_results_message(results))
                self.save(chat)
                if self.ctx.is_canceled():
                    raise Canceled()
            else:
                log.warning("chat: stopped after %d steps", MAX_ROUNDS)
                self.stream.notice("I stopped after too many steps. Try asking a smaller question.")
        except Canceled:
            stopped = "canceled"
            self.stream.end_text()
            # A reply cut short still leaves the conversation valid: an
            # assistant message is answered by its tool results above, or
            # was never added.
            if messages and messages[-1].get("role") == "user" and len(messages) == start + 1:
                del messages[start:]

        self._finish()
        out = {"chat_id": chat.id, "title": chat.title, "turn": chat.turns[-1]}
        if stopped:
            out["stopped"] = stopped
        return out

    def _finish(self) -> None:
        self.stream.end_text()
        self.chat.turns.append({"role": "assistant", "parts": self.stream.parts})
        self.save(self.chat)

    # ── one tool call ─────────────────────────────────────────────────────

    async def call(self, call: ToolCall) -> tuple[str, str, bool]:
        spec = self.by_name.get(call.name)
        if spec is None:
            return (call.id, f"{call.name} is not available here.", True)
        args = dict(call.input) if isinstance(call.input, dict) else None
        if args is None:
            return (call.id, "The input must be an object.", True)
        try:
            jsonschema.validate(args, chat_schema(spec))
        except jsonschema.ValidationError as exc:
            return (call.id, f"Invalid input: {exc.message}", True)
        explain = args.pop("explain", None)

        if spec.name == "show_devices":
            return await self._show_devices(call, args)
        if spec.name == "suggest_replies":
            result = await spec.fn(**args)
            if result["options"]:
                self.stream.add({"id": self.stream.new_id(), "kind": "suggestions", **result})
            return (call.id, "Shown to the person.", False)

        if not spec.mutates:
            return await self._run(call, spec, args)

        refusal = await self._security_refusal(spec, args)
        if refusal:
            return (call.id, refusal, True)
        if not self.settings.confirm:
            return await self._run(call, spec, args)

        preview, choices = await self._preview(spec, args, explain)
        decision = await self._confirm(preview, choices)
        decided = {
            "id": decision_id(preview),
            "kind": "decided",
            "title": preview["title"],
        }
        if decision.outcome != "done":
            self.stream.add({**decided, "outcome": decision.outcome})
            return (call.id, _DECLINED[decision.outcome], False)
        if decision.choice in ("save_on", "save_off") and isinstance(args.get("rule"), dict):
            args["rule"] = {**args["rule"], "enabled": decision.choice == "save_on"}
        try:
            result = await spec.fn(**args)
        except Exception as exc:  # noqa: BLE001 - told to the model and the person
            log.warning("chat: %s failed: %s", spec.name, _failure(exc))
            self.stream.add({**decided, "outcome": "failed", "text": _failure(exc)})
            return (call.id, f"It failed: {_failure(exc)}", True)
        part = {**decided, "outcome": "done", "text": spec.step(args, result) if spec.step else ""}
        rule_id = _rule_id(spec, args, result)
        if rule_id:
            part["rule_id"] = rule_id
        self.stream.add(part)
        return (call.id, _shape(spec.name, result), False)

    async def _run(self, call: ToolCall, spec: ToolSpec, args: dict) -> tuple[str, str, bool]:
        chip = self.stream.add(
            {"id": self.stream.new_id(), "kind": "step", "label": spec.running, "state": "running"}
        )
        try:
            result = await spec.fn(**args)
        except Exception as exc:  # noqa: BLE001
            log.warning("chat: %s failed: %s", spec.name, _failure(exc))
            self.stream.update(chip, state="failed", label="Couldn't look that up")
            return (call.id, f"It failed: {_failure(exc)}", True)
        self.stream.update(
            chip, state="done", label=spec.step(args, result) if spec.step else spec.running
        )
        if spec.name in EVENT_TOOLS:
            result = events_for(self.caller.get("scopes") or [], result)
        return (call.id, _shape(spec.name, result), False)

    async def _show_devices(self, call: ToolCall, args: dict) -> tuple[str, str, bool]:
        try:
            card = await house.device_card(**args, units=self.units)
        except Exception as exc:  # noqa: BLE001
            return (call.id, f"It failed: {_failure(exc)}", True)
        if card["rows"]:
            self.stream.add(
                {
                    "id": self.stream.new_id(),
                    "kind": "devices",
                    "title": card["title"],
                    "rows": card["rows"],
                }
            )
        note = "Shown to the person."
        if card["missing"]:
            note += f" Not found: {', '.join(card['missing'])}."
        return (call.id, note, False)

    # ── security ──────────────────────────────────────────────────────────

    async def _security_refusal(self, spec: ToolSpec, args: dict) -> str | None:
        """Words refusing *spec* when it would touch a security device and
        that is not allowed; ``None`` when it may go ahead."""
        if self.settings.security:
            return None
        try:
            names = await security.touched(spec.name, args)
        except httpx.HTTPError:
            return "Not done: homeCore didn't answer when asked what this would touch."
        if names:
            return SECURITY_REFUSAL.format(names=", ".join(names))
        return None

    # ── confirm ───────────────────────────────────────────────────────────

    async def _preview(
        self, spec: ToolSpec, args: dict, explain: dict | None
    ) -> tuple[dict, list[dict]]:
        from .server_state import client

        cancel = {"id": "cancel", "label": "Not now"}
        if spec.name in ("command_device", "bulk_command"):
            if spec.name == "command_device":
                ids, command = [args["device_id"]], args["command"]
            else:
                entries = args.get("commands", [])
                ids = [e.get("device_id") for e in entries]
                # Named by what they do only when they all do the same: the
                # first one's words ("Turn them on") were a yes to the rest.
                each = [e.get("command", {}) for e in entries]
                command = each[0] if each and all(c == each[0] for c in each) else {}
            by_id = {d.get("device_id"): d for d in await client().list_devices()}
            devices = [by_id.get(i) or {"device_id": i, "name": i} for i in ids]
            preview = command_preview(command, devices)
            button = preview.pop("button")
            return preview, [cancel, {"id": "go", "label": button, "primary": True}]
        if spec.name == "run_scene":
            scenes = await client().list_scenes()
            scene = next((s for s in scenes if s.get("id") == args["scene_id"]), {})
            title = f"Run {scene.get('name') or 'the scene'}"
            return (
                {"type": "plain", "title": title},
                [cancel, {"id": "go", "label": "Run it", "primary": True}],
            )
        if spec.name in ("play_rotation", "skip_rotation"):
            # Not another plugin's action, which they fell through to.
            rotations = await client().list_rotations()
            rotation = next(
                (r for r in rotations if security.same_id(r.get("id"), args["rotation_id"])), {}
            )
            name = rotation.get("name") or "the rotation"
            if spec.name == "play_rotation":
                title, label = f"Play {name}", "Play it"
            else:
                title, label = f"Skip ahead in {name}", "Skip it"
            return (
                {"type": "plain", "title": title},
                [cancel, {"id": "go", "label": label, "primary": True}],
            )
        if spec.name in ("create_rule", "update_rule"):
            rule = args.get("rule") or {}
            explain = explain or {}
            preview = {
                "type": "rule",
                "title": rule.get("name") or "New automation",
                "badge": "Not saved",
                "when": explain.get("when", []),
                "only_if": explain.get("only_if", []),
                "do": explain.get("do", []),
                "rule": rule,
            }
            if spec.name == "update_rule":
                preview["badge"] = "Changes not saved"
                return preview, [cancel, {"id": "go", "label": "Save changes", "primary": True}]
            return preview, [
                {"id": "save_off", "label": "Save, turned off"},
                {"id": "save_on", "label": "Save and turn on", "primary": True},
            ]
        if spec.name in ("delete_rule", "enable_rule", "disable_rule"):
            try:
                rule = await client().get_automation(args["rule_id"])
            except httpx.HTTPError:
                rule = {}
            name = rule.get("name") or "the automation"
            verb, button, danger = {
                "delete_rule": ("Delete", "Delete it", True),
                "enable_rule": ("Turn on", "Turn it on", False),
                "disable_rule": ("Turn off", "Turn it off", False),
            }[spec.name]
            go = {"id": "go", "label": button, "primary": True}
            if danger:
                go["danger"] = True
            return {"type": "plain", "title": f"{verb} {name}"}, [cancel, go]
        plain = {
            "acknowledge_alert": ("Acknowledge the alert", "Acknowledge"),
            "resume_rule": ("Resume the paused automation", "Resume it"),
            "room_lights": (
                f"Turn the room's lights {'on' if args.get('on') else 'off'}",
                "Do it",
            ),
            "plugin_control": (
                f"{str(args.get('op', 'restart')).capitalize()} {args.get('plugin_id', 'the plugin')}",
                str(args.get("op", "restart")).capitalize(),
            ),
            "set_plugin_log_level": (
                f"Set {args.get('plugin_id', 'the plugin')}'s log level to {args.get('level')}",
                "Set it",
            ),
            **await self._setup_titles(spec.name, args),
        }
        if spec.name in plain:
            title, label = plain[spec.name]
            return {"type": "plain", "title": title}, [
                cancel,
                {"id": "go", "label": label, "primary": True},
            ]
        # Another plugin's action.
        title = f"Run {args.get('action', 'an action')} on {args.get('plugin_id', 'a plugin')}"
        return (
            {"type": "plain", "title": title, "detail": json.dumps(args.get("params") or {})},
            [cancel, {"id": "go", "label": "Run it", "primary": True}],
        )

    async def _setup_titles(self, name: str, args: dict) -> dict[str, tuple[str, str]]:
        """The confirm card's title and button for the mode, timer, run,
        group and house-setup tools, naming what each acts on. Only *name*'s
        entry is worked out: a lookup that fails leaves the id in its place."""
        from .server_state import client

        async def label(path: str, key: str, fallback: str) -> str:
            try:
                got = await client().get(path)
            except httpx.HTTPError:
                return fallback
            if not isinstance(got, dict):
                return fallback
            found = house.device_label(got) if key == "device" else got.get(key)
            return found or fallback

        def a(key: str, default: str = "") -> str:
            return str(args.get(key) or default)

        if name == "set_mode":
            mode = await label(f"/devices/{seg(a('mode_id'))}", "device", a("mode_id"))
            on = "on" if args.get("on") else "off"
            return {name: (f"Turn {mode} {on}", f"Turn it {on}")}
        if name == "timer":
            timer = await label(f"/devices/{seg(a('timer_id'))}", "device", a("timer_id"))
            verb = a("command", "start").capitalize()
            secs = args.get("duration_secs")
            extra = f" ({secs} s)" if secs else ""
            return {name: (f"{verb} {timer}{extra}", verb)}
        if name == "run_rule":
            rule = await label(f"/automations/{seg(a('rule_id'))}", "name", "the automation")
            how = "" if args.get("checks", True) else ", skipping its only-ifs"
            return {name: (f"Run {rule} now{how}", "Run it")}
        if name == "set_rule_group":
            group = await label(f"/automations/groups/{seg(a('group_id'))}", "name", "the group")
            on = "on" if args.get("enabled") else "off"
            return {name: (f"Turn every automation in {group} {on}", f"Turn them {on}")}
        if name == "update_device":
            device = await label(f"/devices/{seg(a('device_id'))}", "device", a("device_id"))
            parts = []
            if args.get("name"):
                parts.append(f"rename it {args['name']}")
            if args.get("room") is not None:
                parts.append(
                    f"move it to {args['room']}"
                    if args["room"]
                    else "put it back in its plugin's room"
                )
            return {name: (f"{device}: {' and '.join(parts)}", "Save")}
        if name == "bring_back_device":
            return {name: (f"Bring back {a('device_id')}", "Bring it back")}
        if name == "save_scene":
            verb = "Change" if args.get("scene_id") else "Make"
            n = len(args.get("states") or {})
            return {name: (f"{verb} the scene {a('name')} ({n} devices)", "Save it")}
        if name == "delete_scene":
            scene = await label(f"/scenes/{seg(a('scene_id'))}", "name", "the scene")
            return {name: (f"Delete {scene}", "Delete it")}
        if name == "save_rotation":
            rotation = args.get("rotation") or {}
            verb = "Change" if args.get("rotation_id") else "Make"
            n = len(rotation.get("choices") or [])
            return {
                name: (f"{verb} the rotation {rotation.get('name', '')} ({n} choices)", "Save it")
            }
        if name == "delete_rotation":
            rotation = await label(f"/rotations/{seg(a('rotation_id'))}", "name", "the rotation")
            return {name: (f"Delete {rotation}", "Delete it")}
        if name == "create_helper":
            return {name: (f"Make a {a('type')} helper, {a('name')}", "Make it")}
        if name == "update_helper":
            helper = await label(f"/devices/{seg(a('helper_id'))}", "device", a("helper_id"))
            return {name: (f"Change {helper}'s settings", "Save")}
        if name == "delete_helper":
            helper = await label(f"/devices/{seg(a('helper_id'))}", "device", a("helper_id"))
            return {name: (f"Delete {helper}", "Delete it")}
        if name == "save_alert_rule":
            rule = args.get("rule") or {}
            verb = "Change" if args.get("rule_id") else "Make"
            return {name: (f"{verb} the alert rule {rule.get('name', '')}", "Save it")}
        if name == "delete_alert_rule":
            then = {
                "disable": ", and turn off the automations only it starts",
                "delete": ", and delete the automations only it starts",
            }.get(str(args.get("automations")), "")
            return {name: (f"Delete the alert rule{then}", "Delete it")}
        if name == "ignore_alerts":
            ignore = args.get("ignore") or {}
            what = ", ".join(
                f"{k} {ignore[k]}"
                for k in ("kind", "device_id", "rule_id", "plugin_id")
                if ignore.get(k)
            )
            until = f" until {ignore['until']}" if ignore.get("until") else ""
            return {name: (f"Stop showing alerts ({what}){until}", "Hide them")}
        if name == "unignore_alerts":
            return {name: ("Show those alerts again", "Show them")}
        return {}

    async def _confirm(self, preview: dict, choices: list[dict]) -> Decision:
        """Show the confirm card and wait for the person."""
        self.stream.end_text()
        card_id = self.stream.new_id()
        preview["id"] = card_id
        ids = [c["id"] for c in choices] + ["cancel"]
        self.ctx.awaiting_user(
            preview["title"],
            {
                "type": "object",
                "properties": {
                    "choice": {"type": "string", "enum": sorted(set(ids))},
                    "reason": {"type": "string"},
                },
                "required": ["choice"],
            },
            data={"kind": "confirm", "id": card_id, "preview": preview, "choices": choices},
        )
        deadline = time.monotonic() + CONFIRM_TIMEOUT_SECS
        while True:
            if self.ctx.is_canceled():
                return Decision("cancel", "canceled")
            if time.monotonic() > deadline:
                return Decision("cancel", "expired")
            try:
                answer = await asyncio.to_thread(self.ctx.await_respond, 1.0)
            except TimeoutError:
                continue
            choice = answer.get("choice") if isinstance(answer, dict) else None
            if choice not in ids:
                continue
            if choice == "cancel":
                if answer.get("reason") == "replied":
                    # Their next message says what to change; this reply ends quietly.
                    self._replied = True
                    return Decision("cancel", "replied")
                return Decision("cancel", "declined")
            return Decision(choice)


_EMPTY = [{"type": "text", "text": "(no reply)"}]

_DECLINED = {
    "declined": "The person chose not to do this. Accept it, say so in a few words, and "
    "don't try again unless they ask.",
    "replied": "The person wants changes first; their next message says what. Don't do it "
    "now, and don't write anything more in this reply.",
    "expired": "Nobody answered the confirm card, so nothing was done.",
    "canceled": "The person stopped the reply; nothing was done.",
}


def decision_id(preview: dict) -> str:
    return preview.get("id") or uuid.uuid4().hex[:12]


def _failure(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        if exc.response.status_code == 401:
            # Not the Claude API key, which the model has otherwise taken it
            # for: the key homeCore gives this plugin when it starts.
            return (
                "homeCore turned down the assistant's own access to the house: the "
                "key homeCore gives the assistant when it starts, not the Claude API "
                "key (that one works, or there would be no reply). Restarting the "
                "Assistant from its plugin page gets it a new one."
            )
        body = (exc.response.text or "").strip()
        return f"homeCore said {exc.response.status_code}" + (f": {body[:300]}" if body else "")
    if isinstance(exc, httpx.HTTPError):
        return "homeCore didn't answer"
    return str(exc) or type(exc).__name__


def _rule_id(spec: ToolSpec, args: dict, result: Any) -> str | None:
    if spec.name == "create_rule" and isinstance(result, dict):
        return result.get("id")
    if spec.name in ("update_rule", "enable_rule", "disable_rule"):
        return args.get("rule_id")
    return None


#: Tools that read homeCore's event log.
EVENT_TOOLS = {"recent_events", "correlation_trace"}
#: The read scope homeCore wants for each kind of event (its event_access.rs);
#: any other kind it shows to whoever may read devices, which these tools need.
_EVENT_SCOPES = {
    **dict.fromkeys(
        ("rule_fired", "rule_changed", "rule_removed", "rule_evaluation_failed",
         "action_failed", "rotation_changed", "rotation_removed", "rotation_advanced",
         "custom"),
        "automations:read",
    ),
    **dict.fromkeys(("scene_activated", "scene_changed", "scene_removed"), "scenes:read"),
    **dict.fromkeys(("room_changed", "room_removed", "room_lights_changed"), "areas:read"),
    **dict.fromkeys(("plugin_heartbeat", "plugin_refused", "plugin_capabilities"),
                    "plugins:read"),
}  # fmt: skip
_COMMAND_EVENTS = {"device_command_sent", "device_command_unconfirmed"}


def events_for(scopes: list[str], result: Any) -> Any:
    """Event-log rows as homeCore would show them to the person asking.

    They are read with the plugin's own key, which may read plugins and
    command devices, so homeCore shows it events (and a lock's new code in a
    command, whole) that it masks or leaves out for a person without those.
    """
    held = set(scopes)
    if isinstance(result, dict) and isinstance(result.get("matches"), list):
        kept = events_for(scopes, result["matches"])
        return {**result, "matches": kept, "count": len(kept)}
    if not isinstance(result, list):
        return result
    commands = bool(held & {"devices:command", "devices:write"})
    out = []
    for row in result:
        if not isinstance(row, dict):
            continue
        kind = row.get("event_type")
        if _EVENT_SCOPES.get(kind, "devices:read") not in held:
            continue
        event = row.get("event")
        if kind in _COMMAND_EVENTS and not commands and isinstance(event, dict):
            row = {**row, "event": {**event, "command": "(hidden)"}}
        out.append(row)
    return out


def _compact_device(d: dict) -> dict:
    out = {
        "device_id": d.get("device_id"),
        "name": house.device_label(d),
        "room": house.device_room(d),
        "type": d.get("device_type"),
        "available": d.get("available"),
        "attributes": {
            k: v
            for k, v in (d.get("attributes") or {}).items()
            if not isinstance(v, dict | list) or len(json.dumps(v)) < 200
        },
    }
    if house.is_security(d):
        out["security"] = True
    return out


def _dump(v: Any) -> str:
    return json.dumps(v, default=str, separators=(",", ":"))


def _shape(name: str, result: Any) -> str:
    """A tool's result as the model reads it: compact, and cut when long.

    A list is cut at a whole entry and says how many it left out. Cut at a
    character count, a house's device list ended a third of the way through
    (96 of 203 devices), and the model, told only to ask for less, couldn't
    find a camera past the cut.
    """
    if name == "list_devices" and isinstance(result, list):
        devices = [_compact_device(d) for d in result if isinstance(d, dict)]
        text = _dump(devices)
        if len(text) <= MAX_RESULT_CHARS:
            return text
        # Every device by name, room and type, rather than half with their
        # attributes: enough to find one, then read it with device_state.
        result = {
            "note": (
                f"All {len(devices)} devices, without their attributes: too many to show "
                "whole. device_state reads one; list_devices with query, room or "
                "device_type narrows the list."
            ),
            "devices": [{k: v for k, v in d.items() if k != "attributes"} for d in devices],
        }
    text = _dump(result)
    if len(text) <= MAX_RESULT_CHARS:
        return text
    if isinstance(result, list):
        return _cut_list(result, "")
    if isinstance(result, dict) and isinstance(result.get("devices"), list):
        return _cut_list(result["devices"], result.get("note", ""))
    return text[:MAX_RESULT_CHARS] + " ... (cut short; ask for less, e.g. one device)"


def _cut_list(items: list, note: str) -> str:
    """As many whole entries as fit, and how many were left out."""
    kept: list[str] = []
    size = 0
    for item in items:
        part = _dump(item)
        if size + len(part) + 1 > MAX_RESULT_CHARS - 300:
            break
        kept.append(part)
        size += len(part) + 1
    said = (
        f"The first {len(kept)} of {len(items)}; the rest were left out. "
        "Ask for fewer (a filter, or one by id) to see them."
    )
    head = f"{note} {said}".strip()
    return _dump({"note": head, "items": "__ITEMS__"}).replace(
        '"__ITEMS__"', "[" + ",".join(kept) + "]"
    )


# ── what is sent, kept stable ───────────────────────────────────────────────


def stamped(text: str, now: datetime | None = None) -> str:
    """The person's words as sent: with the time where homeCore runs, which
    the system prompt can't hold without changing every minute."""
    now = now or datetime.now().astimezone()
    return f"[{now.strftime('%A, %B %-d, %Y, %-I:%M %p')} {now.tzname()}] {text}"


def tools_signature(defs: list[dict]) -> str:
    """A short fingerprint of the tool list, to tell when it changed."""
    import hashlib

    return hashlib.sha256(json.dumps(defs, sort_keys=True).encode()).hexdigest()[:16]


def without_thinking(messages: list[dict], before: int) -> bool:
    """Leave Claude's thinking out of the replies before index *before*, the
    earlier turns. Says whether there was any."""
    found = False
    for m in messages[:before]:
        content = m.get("content")
        if m.get("role") != "assistant" or not isinstance(content, list):
            continue
        kept = [b for b in content if b.get("type") not in ("thinking", "redacted_thinking")]
        if len(kept) != len(content):
            found = True
            m["content"] = kept or list(_EMPTY)
    return found


def is_thinking_mismatch(message: str) -> bool:
    """The API's refusal of thinking written under another prompt or tool list."""
    return "thinking" in message and "signature" in message


def has_words(content: list[dict]) -> bool:
    return any(b.get("type") == "text" and (b.get("text") or "").strip() for b in content)


#: Sent when a reply looked things up and then ended without saying anything.
NO_WORDS_NUDGE = (
    "(Not from the person: your last reply had no words for them. Answer their "
    "question now from what you found.)"
)

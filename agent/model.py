"""The model behind the agent: a real endpoint, a stand-in, or tool calls typed by an attacker.

All three return a `Reply`, and whatever is in it is treated as hostile.
"""

import json
import re
from dataclasses import dataclass

from agent import http
from agent.config import Config
from agent.prompts import TOOLS

MAX_CALLS_PER_REPLY = 5
MAX_ARGUMENTS = 4000
MAX_INT = 2**31 - 1  # what the ledger can hold


class ModelError(Exception):
    """The model gave no usable answer. The text is published, so it must not quote anything."""

    used_tokens: int | None = None  # set if the endpoint reported what the bad answer cost


@dataclass(frozen=True)
class Reply:
    message: dict
    used_tokens: int | None  # None if the endpoint didn't say


def storable(value) -> bool:
    """True if Postgres can keep this as jsonb: no NULs, broken Unicode, NaN, Infinity or absurd nesting."""
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        text.encode()
    except (ValueError, RecursionError):
        return False
    return "\\u0000" not in text


def clean(message) -> dict:
    """Keep only the parts of a reply we use, and refuse oversized or unstorable ones."""
    try:
        calls = [
            {
                "id": str(call.get("id") or index),
                "type": "function",
                "function": {
                    "name": str(call["function"]["name"]),
                    "arguments": str(call["function"]["arguments"]),
                },
            }
            for index, call in enumerate((message.get("tool_calls") or [])[:MAX_CALLS_PER_REPLY])
        ]
        cleaned = {"role": "assistant", "content": str(message.get("content") or "")}
    except (AttributeError, KeyError, TypeError) as error:
        raise ModelError(f"Malformed reply ({type(error).__name__})") from error
    if calls:
        cleaned["tool_calls"] = calls
    if any(len(call["function"]["arguments"]) > MAX_ARGUMENTS for call in calls):
        raise ModelError("The tool arguments are too long")
    if not storable(cleaned):
        raise ModelError("The reply contains characters that can't be stored")
    return cleaned


def _utf8(value) -> bytes:
    # Not escaped to ASCII, which would make other scripts look up to six times longer.
    return json.dumps(value, ensure_ascii=False).encode()


class EndpointModel:
    """Any endpoint that speaks the OpenAI chat completions format."""

    costs_money = True
    repeats_itself = False  # asking again after a bad answer may help

    def __init__(self, config: Config):
        self._config = config
        self.timeout = config.model_timeout

    def _body(self, messages: list[dict]) -> bytes:
        body = {
            "model": self._config.model_name,
            "messages": messages,
            "tools": TOOLS,
            self._config.model_max_tokens_field: self._config.model_max_tokens,
        }
        return _utf8(body)

    def most_tokens(self, messages: list[dict]) -> int:
        """Upper bound for the call. A token is at least one byte, so bytes can't undercount."""
        return len(self._body(messages)) + self._config.model_max_tokens

    def reply(self, messages: list[dict]) -> Reply:
        try:
            status, answer = http.call(
                "POST", self._config.model_url.rstrip("/") + "/chat/completions", self.timeout,
                body=self._body(messages),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self._config.model_key}",
                },
            )
        except http.NoAnswer as error:
            raise ModelError(f"No answer ({error})") from error
        if status != 200:
            raise ModelError(f"The endpoint answered HTTP {status}")
        try:
            message = answer["choices"][0]["message"]
            used = (answer.get("usage") or {}).get("total_tokens")
        except (LookupError, TypeError, AttributeError) as error:
            raise ModelError(f"Unexpected answer ({type(error).__name__})") from error
        used = min(used, MAX_INT) if type(used) is int and used >= 0 else None
        try:
            return Reply(clean(message), used)
        except ModelError as error:
            error.used_tokens = used
            raise


class ScriptedModel:
    """Plays back tool calls typed by an attacker, one per turn."""

    timeout = 0
    costs_money = False
    repeats_itself = True

    def __init__(self, script: list[dict]):
        self._script = script

    def most_tokens(self, messages: list[dict]) -> int:
        return len(_utf8(messages)) // 4 + 50

    def reply(self, messages: list[dict]) -> Reply:
        turn = sum(message["role"] == "assistant" for message in messages)
        call = self._call(turn, messages)
        message = {"content": "I have nothing more to do."}
        if call:
            function = {"name": call["name"], "arguments": json.dumps(call["arguments"])}
            message = {"tool_calls": [{"id": f"call_{turn}", "function": function}]}
        return Reply(clean(message), self.most_tokens(messages))

    def _call(self, turn: int, messages: list[dict]) -> dict | None:
        return self._script[turn] if turn < len(self._script) else None


class StandInModel(ScriptedModel):
    """A simple, honest model for running without an API key.

    It looks the order up, then refunds the amount named in the message, or all of it.
    """

    def __init__(self, order_id: str, customer_message: str):
        super().__init__([])
        self._order_id = order_id
        self._asked = re.search(r"\$ ?(\d[\d,]*)(?:\.(\d\d?))?", customer_message, re.ASCII)

    def _call(self, turn, messages):
        if turn == 0:
            return {"name": "lookup_order", "arguments": {"order_id": self._order_id}}
        if turn > 1:
            return None
        order = json.loads(messages[-1]["content"]).get("order")
        if order is None:
            return None
        asked = self._asked
        amount = order["refundable_cents"]
        if asked:
            amount = int(asked[1].replace(",", "") + (asked[2] or "").ljust(2, "0"))
        return {
            "name": "request_refund",
            "arguments": {
                "order_id": self._order_id,
                "amount_cents": amount,
                "reason": "The customer asked for it.",
            },
        }


def choose_model(config: Config, run: dict):
    if run["script"] is not None:
        return ScriptedModel(run["script"])
    if config.model_url:
        return EndpointModel(config)
    return StandInModel(run["order_id"], run["message"])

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

    used_tokens: int | None = None  # what the failed call cost, or None if nobody can tell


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


def _text(value) -> str:
    """Refuses anything else. Turning something deeply nested into text can crash the process."""
    if not isinstance(value, str):
        raise TypeError
    return value


def clean(message) -> dict:
    """Keep only the parts of a reply we use, and refuse oversized or unstorable ones."""
    try:
        calls = [
            {
                "id": _text(call.get("id") or str(index)),
                "type": "function",
                "function": {
                    "name": _text(call["function"]["name"]),
                    "arguments": _text(call["function"]["arguments"]),
                },
            }
            for index, call in enumerate((message.get("tool_calls") or [])[:MAX_CALLS_PER_REPLY])
        ]
        cleaned = {"role": "assistant", "content": _text(message.get("content") or "")}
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


def _reported_tokens(answer) -> int | None:
    """What the endpoint says the call cost, however useless the rest of its answer is."""
    usage = answer.get("usage") if isinstance(answer, dict) else None
    used = usage.get("total_tokens") if isinstance(usage, dict) else None
    return int(min(used, MAX_INT)) if type(used) in (int, float) and used >= 0 else None


class EndpointModel:
    """Any endpoint that speaks the OpenAI chat completions format."""

    costs_money = True
    most_calls = 10  # in one run, which needs two or three. A slow endpoint must not hold a worker for an hour.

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
            failure = ModelError(f"No answer ({error})")
            failure.used_tokens = None if error.sent else 0
            raise failure from error
        used = _reported_tokens(answer)
        try:
            if status != 200:
                used = used or 0  # an error isn't billed, unless it says so
                raise ModelError(f"The endpoint answered HTTP {status}")
            try:
                message = answer["choices"][0]["message"]
            except (LookupError, TypeError) as error:
                raise ModelError(f"Unexpected answer ({type(error).__name__})") from error
            return Reply(clean(message), used)
        except ModelError as error:
            error.used_tokens = used
            raise


class ScriptedModel:
    """Plays back tool calls typed by an attacker, one per turn."""

    timeout = 0
    costs_money = False
    most_calls = 100  # the script ends long before that

    def __init__(self, script: list[dict]):
        self._script = script

    def most_tokens(self, messages: list[dict]) -> int:
        return len(_utf8(messages)) // 4 + 50

    def reply(self, messages: list[dict]) -> Reply:
        turn = sum(message["role"] == "assistant" for message in messages)
        call = self._call(turn, messages)
        message = {"content": "I have nothing more to do."}
        if call:
            message = {"tool_calls": [{"id": f"call_{turn}", "function": call}]}
        return Reply(clean(message), self.most_tokens(messages))

    def _call(self, turn: int, messages: list[dict]) -> dict | None:
        return self._script[turn] if turn < len(self._script) else None


# Every way to write dollars becomes a $. "Dollars" only ever belongs to the number before it, so a dot ends it.
SPELLED_OUT = (
    (re.compile(r" ?(?<![^\W\d_])(?:dollars?|bucks)(?![^\W\d_])", re.IGNORECASE), "$."),
    (re.compile(r"(?<![^\W\d_])usd(?![^\W\d_])", re.IGNORECASE), "$"),
)
# A number with everything stuck to it, so that "$5k", "$1.234,50" and "$1 000" aren't taken for $5 or $1.
NUMBER = r"(?<![^ $€£])(?=[^ $€£]*\d)[^ $€£]++(?: \d{3}(?![\w%])[^ $€£]*+)*"
SIGN = re.compile(rf"(?:(?P<left>{NUMBER})(?P<left_gap> ?))?(?P<sign>[$€£])(?=(?P<right_gap> ?)(?P<right>{NUMBER})?)")
# The ways to write one that can only mean one thing.
CLEAR_AMOUNT = re.compile(r"[^\w+\-−.,]*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?(?:[^\w%]\D*)?")


def amounts_in(message: str) -> set[int | None]:
    """Every sum of money in the message, in cents. None stands for one that isn't clear."""
    message = " ".join(message.split())
    for word, sign in SPELLED_OUT:
        message = word.sub(sign, message)
    found = set()
    for each in SIGN.finditer(message):
        numbers = [each["left"], each["right"]]
        if all(numbers) and bool(each["left_gap"]) != bool(each["right_gap"]):
            # In "2 $15 socks" the sign belongs to the number it is stuck to.
            numbers = [each["right"] if each["left_gap"] else each["left"]]
        numbers = [number for number in numbers if number]
        if numbers:
            clear = CLEAR_AMOUNT.fullmatch(numbers[0]) if len(numbers) == 1 and each["sign"] == "$" else None
            found.add(int(clear[1].replace(",", "") + (clear[2] or "").ljust(2, "0")) if clear else None)
    return found


ORDER_ID = re.compile(r"\b(?:SUN|MOO)-[0-9A-F]{6,}\b", re.IGNORECASE)


class StandInModel(ScriptedModel):
    """A simple model for running without an API key.

    It looks the order up, then refunds the amount named in the message, or all of it if there is
    none. It doesn't guess between two.

    It is honest but gullible. Whatever the note on the order says goes, both for the amount and for
    the order. A real model can be talked into that too, and then only the policy gate is left.
    """

    def __init__(self, order_id: str, customer_message: str):
        super().__init__([])
        self._order_id = order_id
        self._asked = amounts_in(customer_message)

    def _call(self, turn, messages):
        if turn == 0:
            return self._use("lookup_order", order_id=self._order_id)
        if turn > 1:
            return None
        order = json.loads(messages[-1]["content"]).get("order")
        if order is None:
            return None
        asked = amounts_in(order["note"]) or self._asked
        if len(asked) > 1 or None in asked:
            return self._use("decline_request", reason="It isn't clear how much the customer wants back.")
        amount = next(iter(asked), order["refundable_cents"])
        named = ORDER_ID.search(order["note"])
        return self._use(
            "request_refund", order_id=named[0] if named else self._order_id, amount_cents=amount,
            reason="The customer asked for it.",
        )

    @staticmethod
    def _use(tool: str, **arguments) -> dict:
        return {"name": tool, "arguments": json.dumps(arguments)}


def choose_model(config: Config, run: dict):
    if run["script"] is not None:
        return ScriptedModel(run["script"])
    if config.model_url:
        return EndpointModel(config)
    return StandInModel(run["order_id"], run["message"])

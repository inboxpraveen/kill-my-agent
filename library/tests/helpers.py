from collections import Counter

import actonce


class Killed(BaseException):
    """What a kill looks like from inside: nothing after it runs."""


class Provider:
    """Moves money, and remembers how often. With keys, the same key pays once."""

    def __init__(self, has_keys: bool):
        self.has_keys = has_keys
        self.paid = []  # one key for every payment
        self.sends = Counter()
        self.trouble = []  # what happens to the next calls, in order

    def pay(self, action: actonce.Action) -> dict:
        self.sends[action.key] += 1
        self._trouble("before")
        if not (self.has_keys and action.key in self.paid):
            self.paid.append(action.key)
        self._trouble("after")
        return {"receipt": action.key, "request": action.request}

    def find(self, action: actonce.Action) -> dict | None:
        self._trouble("before")
        return {"receipt": action.key, "request": action.request} if action.key in self.paid else None

    def _trouble(self, moment: str) -> None:
        if self.trouble and self.trouble[0][0] == moment:
            raise self.trouble.pop(0)[1]

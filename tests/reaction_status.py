"""Reactions are read through image.getInfinite by ids, one request per call, paced,
cached, and paused when Civitai refuses.
"""

import test_safety  # Fail closed before any test network request.

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from discovery import reactionstatus
from discovery.reactionstatus import ReactionStatus
from discovery.social import CivitaiHTTPError


class Clock:
    def __init__(self):
        self.now, self.slept = 1000.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(round(seconds, 3))
        self.now += seconds


class Client:
    """image.getInfinite by ids; ``failures`` fail the request holding that id, once, and
    ``unlisted`` are ids Civitai leaves out."""

    def __init__(self, failures=None, unlisted=()):
        self.calls, self.failures, self.unlisted = [], dict(failures or {}), set(unlisted)

    def query(self, procedure, payload):
        assert procedure == "image.getInfinite", procedure
        assert payload["limit"] == len(payload["ids"]) and payload["browsingLevel"] == 31, payload
        self.calls.append(list(payload["ids"]))
        for image_id in payload["ids"]:
            if image_id in self.failures:
                raise self.failures.pop(image_id)
        return {"items": [{"id": value} for value in payload["ids"]
                          if value not in self.unlisted], "nextCursor": None}


clock = Clock()
status = ReactionStatus(clock=clock, sleep=clock.sleep)
client = Client(unlisted={3})
ids = list(range(1, 131))
answer = status.read(client, ids)
# One request per call, for at most MAX_READS images; the rest wait.
assert client.calls == [ids[:100]], client.calls
assert answer["pending"] == ids[100:] and "retryAfter" not in answer, answer
assert answer["found"][3] is None and answer["found"][1] == {"id": 1}, "an unlisted image is None"

# Answers are reused: asking again reads only what was pending, a little later.
client.calls.clear()
answer = status.read(client, ids)
assert client.calls == [ids[100:]] and not answer["pending"], client.calls
assert clock.slept == [reactionstatus.SPACING_SECONDS], clock.slept
# A reaction made through the app replaces the answer; expiry rereads it.
status.forget(1)
client.calls.clear()
status.read(client, [1, 2])
assert client.calls == [[1]], client.calls
clock.now += reactionstatus.CACHE_SECONDS + 1
client.calls.clear()
status.read(client, [2])
assert client.calls == [[2]], client.calls

# 429 pauses for Civitai's Retry-After: nothing more is asked until it is over.
clock = Clock()
status = ReactionStatus(clock=clock, sleep=clock.sleep)
client = Client({21: CivitaiHTTPError(429, "Too Many Requests", "3600")})
answer = status.read(client, [20, 21])
assert answer["pending"] == [20, 21] and answer["retryAfter"] == 3600, answer
client.calls.clear()
answer = status.read(client, [20, 21])
assert client.calls == [] and answer["retryAfter"] == 3600, answer
clock.now += 3601
answer = status.read(client, [20, 21])
assert client.calls == [[20, 21]] and not answer["pending"] and "retryAfter" not in answer, answer

# 403 carries no Retry-After; it pauses for ten minutes.
clock = Clock()
status = ReactionStatus(clock=clock, sleep=clock.sleep)
answer = status.read(Client({30: CivitaiHTTPError(403, "Forbidden")}), [30])
assert answer["retryAfter"] == reactionstatus.FORBIDDEN_PAUSE_SECONDS, answer

# Any other failure with nothing to show is the caller's to report.
status = ReactionStatus(clock=Clock(), sleep=lambda _: None)
try:
    status.read(Client({40: CivitaiHTTPError(500, "Oops")}), [40])
except CivitaiHTTPError:
    pass
else:
    raise AssertionError("a failure with nothing read must be raised")

print("reaction status: ok")

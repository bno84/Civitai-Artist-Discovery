"""The account's own reactions on images, read gently from Civitai.

Measured in Dec 2026:

- ``image.get`` answers ``reactions: []`` for the signed-in account even where it has
  reacted, though Civitai's source as of Nov 2026 filled it in. ``image.getInfinite``
  still lists the reader's own reactions per row, with the live counts, and its ``ids``
  filter (up to 200) reads many images in one request. Images Civitai will not list to
  the reader are simply absent.
- Batches of ``image.get`` were answered "403 Forbidden", and a few more right after "429
  Too Many Requests" with a Retry-After of an hour. Both came as plain text, not Civitai's
  JSON errors, so from something in front of the site.

So reactions are read through ``image.getInfinite`` by ids, one request at a time, a
little apart; answers are kept a while; and after a refusal nothing more is asked until
Civitai's pause is over.
"""

from __future__ import annotations

import threading
import time

from .retry import retry_after_seconds
from .social import CivitaiHTTPError

# Answers are reused this long. A reaction made through the app replaces its answer.
CACHE_SECONDS = 600
# Images per request, and so per call; the rest are left pending.
MAX_READS = 100
# Every browsing level, so an image's state reads whatever level it is.
ALL_LEVELS = 31
# Between two reads, across every caller.
SPACING_SECONDS = 0.5
# After "429" without a usable Retry-After, and after "403", which carries none.
DEFAULT_PAUSE_SECONDS = 60
FORBIDDEN_PAUSE_SECONDS = 600
MAX_PAUSE_SECONDS = 3600


def read_images(client, image_ids: list[int]) -> dict[int, dict]:
    """The listing rows for these images, by id, with the reader's own reactions.

    An image Civitai does not list to the reader is absent.
    """
    value = client.query("image.getInfinite", {
        "ids": list(image_ids), "limit": len(image_ids), "browsingLevel": ALL_LEVELS,
        "period": "AllTime", "sort": "Newest", "withMeta": False})
    items = value.get("items") if isinstance(value, dict) else None
    wanted = set(image_ids)
    return {row["id"]: row for row in items if isinstance(row, dict)
            and row.get("id") in wanted} if isinstance(items, list) else {}


class ReactionStatus:
    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self.clock, self.sleep = clock, sleep
        self.cache: dict[int, tuple[float, object]] = {}
        self.lock = threading.Lock()
        self.read_lock = threading.Lock()
        self.paused_until = 0.0
        self.last_read = None

    def pause_left(self) -> float:
        return max(0.0, self.paused_until - self.clock())

    def remember(self, image_id: int, value: object) -> None:
        """Keep an answer read elsewhere, e.g. while reacting."""
        with self.lock:
            self.cache[int(image_id)] = (self.clock(), value)

    def forget(self, image_id: int) -> None:
        with self.lock:
            self.cache.pop(int(image_id), None)

    def _cached(self, image_id: int):
        with self.lock:
            entry = self.cache.get(image_id)
            if entry and self.clock() - entry[0] < CACHE_SECONDS:
                return True, entry[1]
            self.cache.pop(image_id, None)
            return False, None

    def _pause(self, seconds: float) -> None:
        self.paused_until = max(self.paused_until,
                                self.clock() + min(MAX_PAUSE_SECONDS, max(1.0, seconds)))

    def read(self, client, image_ids: list[int]) -> dict:
        """Listing rows by id (None for an image Civitai does not list to the reader), the
        ids not read this time, and, while Civitai has asked for a pause, its seconds left."""
        found: dict[int, object] = {}
        missing = []
        for image_id in image_ids:
            hit, value = self._cached(image_id)
            if hit:
                found[image_id] = value
            else:
                missing.append(image_id)
        pending = list(missing)
        batch = missing[:MAX_READS]
        with self.read_lock:
            if batch and not self.pause_left():
                if self.last_read is not None:
                    wait = SPACING_SECONDS - (self.clock() - self.last_read)
                    if wait > 0:
                        self.sleep(wait)
                self.last_read = self.clock()
                try:
                    rows = read_images(client, batch)
                except CivitaiHTTPError as error:
                    if error.status == 429:
                        seconds = retry_after_seconds(error.retry_after)
                        self._pause(DEFAULT_PAUSE_SECONDS if seconds is None else seconds)
                    elif error.status == 403:
                        self._pause(FORBIDDEN_PAUSE_SECONDS)
                    elif not found:
                        raise
                else:
                    for image_id in batch:
                        value = rows.get(image_id)
                        self.remember(image_id, value)
                        found[image_id] = value
                        pending.remove(image_id)
        answer = {"found": found, "pending": pending}
        if self.pause_left():
            answer["retryAfter"] = round(self.pause_left())
        return answer

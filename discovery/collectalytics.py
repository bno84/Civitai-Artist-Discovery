"""Statistics for a collection the signed-in account owns or follows.

Everything is read through the signed-in tRPC client and kept in memory: a collection's
contents are Civitai's to keep, and a read is cheap enough to repeat. The one exception is
who added each item of an owned collection, which is slow to look up and never changes for
an item; that is kept on this computer, per account, so it is looked up once.
The page does the counting, so days follow the reader's own time zone.

From Civitai's source (Oct 2026):

- ``collection.getAllUser`` with ``permissions: ["VIEW"]`` lists the account's own
  collections plus every collection it has a VIEW contributor row on. Following a
  collection writes that row, so this is "owned or followed". Rows carry ``isOwner`` and,
  for someone else's collection, ``ownerUsername``.
- ``collection.getAllCollectionItems`` pages accepted items newest added first. Each row
  is ``{id, type, createdAt, data}``, where ``createdAt`` is when the item was added and
  ``data`` is the image, post, model or article with its ``user``; a video's length is
  ``data.metadata.duration`` in seconds, when Civitai measured it. Items the viewer may
  not see are dropped after the cursor is set, so a page can be empty mid-collection.
- No call returns a follower count as such. ``collection.getInfinite`` reports
  ``_count.contributors``, every CollectionContributor row: the owner's own row, written
  when the collection is created, each follower, and each collaborator. ``getById``
  lists the collaborators other than the owner, so followers are what remains. It only
  answers for public collections.
- A collection whose ``write`` is ``Review`` takes submissions from anyone; opening one to
  submissions needs a membership. What someone without owner, manager or collaborator
  rights adds waits as ``REVIEW``. The same ``getAllCollectionItems`` with ``statuses:
  ["REVIEW"]`` and ``forReview: true`` is the queue Civitai's own review page shows, for
  owners and managers only, and its rows carry the same ``data.user``. Who submitted an
  item (``addedById``) is not in that answer.
- ``collection.getUserCollectionItemsByItem`` lists, for one image, its rows in every
  collection the account owns or may add to, whatever their status, with ``addedById``.
  That names the submitter; ``user.getCreator`` with ``id`` gives their username. "May add
  to" is any contributor row with ADD, ADD_REVIEW or MANAGE: collaborators, and also anyone
  following a collection whose ``write`` is ``Review`` or ``Public``, since following one
  grants that. A follower of any other collection gets no rows for it.
- Accepting changes the item in place: ``addedById`` and ``createdAt`` stay the submitter's
  and the submission's, ``status`` becomes ``ACCEPTED`` and ``reviewedById`` and
  ``reviewedAt`` are stamped. No read the account may make returns those stamps or the
  earlier status: the accepted listing has neither, and the lookup above selects
  ``collectionId``, ``addedById`` and ``tagId`` only. Owners, managers and collaborators add
  straight to ``ACCEPTED`` (``submissionStatus``), so an item added by someone else is not
  proof of a review either: they may have been a collaborator then, or the collection may
  have let anyone add. Who added what is therefore reported as who added it, never as
  "accepted submissions". ``getById`` lists the current collaborators as ``{userId, role}``.
- Rejecting is in place too: ``status`` becomes ``REJECTED``, with an optional
  ``rejectionReason`` (``OffTopic``, ``WrongFormat``, ``Duplicate``, ``Quality``,
  ``RulesViolation``; ``Other`` and ``Automated`` only from Civitai's automated review). The
  review read, ``statuses: ["REJECTED"]`` with ``forReview: true``, lists them with that
  reason for the owner and managers only; anyone else gets FORBIDDEN. Who rejected and when
  are not readable. A rejected item that is later removed is deleted outright, and an
  automatically featured item that is removed is kept as ``REJECTED`` with no reason.
- ``collection.updateCollectionItemsStatus`` with ``ACCEPTED`` accepts, for the owner or a
  manager, and notifies the submitter. Comments go through ``commentv2.upsert``; Civitai's
  editor writes an @mention as a ``data-type="mention"`` span with ``data-id="mention:ID"``,
  and that id is what its notifications read.
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import re
import threading
import time
import urllib.parse

from .civitai import normalize
from .social import CivitaiHTTPError
from .history import preview_url, video_playback_url, video_still_url
from .site import SITE_ORIGIN, image_url, profile_url


ITEM_PAGE_SIZE = 100
# 10,000 items. A larger collection is reported as truncated rather than read forever.
MAX_ITEM_PAGES = 100
CACHE_SECONDS = 300
# The queue changes as soon as someone reviews on Civitai, so it is kept briefly. A queue
# is read whole up to 1,000 items; a longer one is reported as truncated.
REVIEW_CACHE_SECONDS = 60
MAX_REVIEW_PAGES = 10
# Rejected submissions are read whole up to 1,000; a longer list is reported as truncated.
MAX_REJECTED_PAGES = 10
# Who added each item is looked up per image, newest added first. Civitai runs every lookup
# in a batch on its own, so each call to this app asks for one small batch, and lookups
# from the whole app are spaced out. The page asks again for each batch, up to a round.
ATTRIBUTION_CHUNK = 50
ATTRIBUTION_INTERVAL = 1.0
ATTRIBUTION_ROUND = 500
# Review stills are shown larger, at 3:4.
REVIEW_THUMB_WIDTH = 450
COMMENT_MAX = 2000
# The comment posted when accepting, written as plain text: [text] links to the collection,
# **text** is bold, {submitter} and {creator} become @mentions and {collection} its name.
# A mention is the markup Civitai's editor writes; its comment sanitizer keeps a span's
# data-type, data-id and data-label, and the new-mention notification job finds the
# recipient by matching "mention:ID" in the stored comment.
# Each line is a paragraph. The collection's standard comment comes first, the thanks after.
# A creator who submits their own work gets the standard comment alone.
THANKS = "Thanks {submitter} for the recommendation."
DEFAULT_STANDARD = "It is added to [**{collection}**]."
DEFAULT_COMMENT = f"{DEFAULT_STANDARD} {THANKS}"
STANDARD_COMMENTS = {
    # Music Focus 🎸: the comment Music Scout posts on every video it adds.
    17980935: ("Your track has [**Music Focus** 🎸] and is added to the collection! 🎧 Give it "
               "a listen and share more jams if you like."),
}
# Every level, so the counts match the collection rather than the reader's filters.
# Thumbnails are still limited to the reader's levels.
ALL_LEVELS = 31
THUMB_WIDTH = 320
# Civitai reads at most this many song covers at once.
SONG_COVER_BATCH = 100
CDN_ROOT = "https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA"
ITEM_PATHS = {"image": "images", "post": "posts", "model": "models", "article": "articles"}


class NotListed(Exception):
    """The collection or image is not one this tab has listed for the account."""


class Unavailable(Exception):
    """Civitai no longer serves the image."""


class NotReviewable(Exception):
    """Civitai shows the account no review queue for the collection."""


class NotWaiting(Exception):
    """The item is no longer in the review queue, or cannot be accepted from here."""


class CommentedNotAccepted(Exception):
    """The comment was posted but accepting failed; retrying would post it twice."""


def default_comment(collection_id: int, by_creator: bool = False) -> str:
    """The suggested comment. Thanks are for someone else's recommendation, not the creator's."""
    standard = STANDARD_COMMENTS.get(int(collection_id), DEFAULT_STANDARD)
    return standard if by_creator else f"{standard} {THANKS}"


def _mention(user_id, name) -> str:
    if not name:
        return ""
    if user_id is None:
        return html.escape(f"@{name}")
    label = html.escape(str(name), quote=True)
    return (f'<span data-type="mention" data-id="mention:{int(user_id)}" '
            f'data-label="{label}">@{html.escape(str(name))}</span>')


def comment_html(template: str, collection: dict, item: dict | None) -> str:
    """The comment as Civitai's editor would write it. Everything typed is escaped."""
    item = item or {}
    values = {
        "submitter": _mention(item.get("submitterId"), item.get("submitter")),
        "creator": _mention(item.get("creatorId"), item.get("creator")),
        "collection": html.escape(collection.get("name") or "the collection"),
    }

    def inline(text: str, bold: bool = True) -> str:
        out = []
        pattern = r"(\*\*.+?\*\*|\{\w+\})" if bold else r"(\{\w+\})"
        for part in re.split(pattern, text):
            if bold and part.startswith("**") and part.endswith("**") and len(part) > 4:
                out.append(f"<strong>{inline(part[2:-2], False)}</strong>")
            elif re.fullmatch(r"\{\w+\}", part) and part[1:-1] in values:
                out.append(values[part[1:-1]])
            else:
                out.append(html.escape(part, quote=False))
        return "".join(out)

    href = html.escape(f"{collection_url(collection['id'])}?sort=Recently+Added", quote=True)
    paragraphs = []
    for line in str(template).splitlines():
        if not line.strip():
            continue
        parts = re.split(r"\[(.+?)\]", line.strip())
        rendered = "".join(inline(part) if index % 2 == 0 else
                           f'<a target="_blank" href="{href}">{inline(part)}</a>'
                           for index, part in enumerate(parts))
        paragraphs.append(f"<p>{rendered}</p>")
    return "".join(paragraphs)


def collection_url(collection_id: int) -> str:
    return f"{SITE_ORIGIN}/collections/{int(collection_id)}"


def _text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def choice_entry(row: object, user_id: int | None) -> dict | None:
    if not isinstance(row, dict) or _int(row.get("id")) is None:
        return None
    owner_id = _int(row.get("userId"))
    owned = bool(row.get("isOwner")) or (user_id is not None and owner_id == user_id)
    return {"id": int(row["id"]), "name": _text(row.get("name")) or "Untitled collection",
            "owned": owned, "ownerId": owner_id,
            "ownerName": None if owned else (_text(row.get("ownerUsername")) or None),
            "type": row.get("type"), "read": row.get("read"), "write": row.get("write"),
            "mode": row.get("mode"), "url": collection_url(row["id"])}


def thumb_url(key: str, media_type: str, width: int = THUMB_WIDTH) -> str | None:
    """A small still from the item's CDN key; a full URL or an empty key gives none.

    Only images and videos have one. The CDN answers any other key, such as an audio
    track's, with the whole file, which no browser can show as a still.
    """
    if not key or "/" in key or media_type not in ("image", "video"):
        return None
    quoted = urllib.parse.quote(key)
    if media_type == "video":
        return (f"{CDN_ROOT}/{quoted}/anim=false,transcode=true,optimized=true,"
                f"width={int(width)}/{quoted}.jpeg")
    return f"{CDN_ROOT}/{quoted}/width={int(width)}/{quoted}.jpeg"


def video_duration(data: dict) -> float | None:
    """Seconds, from the video's ``metadata.duration``; None when Civitai has none."""
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    try:
        seconds = float(metadata.get("duration"))
    except (TypeError, ValueError):
        return None
    return seconds if 0 < seconds < 86400 else None


def image_waiting_for_review(client, collection_id: int, image_id: int) -> bool:
    """Check the live queue without fetching submitter details or song artwork."""
    payload = {"collectionId": collection_id, "statuses": ["REVIEW"], "forReview": True,
               "reviewSort": "Oldest", "limit": ITEM_PAGE_SIZE, "browsingLevel": ALL_LEVELS}
    seen = set()
    for _ in range(MAX_REVIEW_PAGES):
        page = client.query("collection.getAllCollectionItems", payload.copy())
        rows = page.get("collectionItems")
        if not isinstance(rows, list):
            break
        for row in rows:
            if row.get("type", "image") == "image":
                item_id = int(row["data"]["id"])
                if item_id == image_id:
                    return True
        cursor = page.get("nextCursor")
        if cursor is None:
            return False
        if str(cursor) in seen:
            break
        seen.add(str(cursor))
        payload["cursor"] = cursor
    raise RuntimeError("Could not check the complete review queue")


def item_entry(row: object, width: int = THUMB_WIDTH) -> dict | None:
    """One collection item, reduced to what the statistics and the lookup show."""
    if not isinstance(row, dict) or _int(row.get("id")) is None:
        return None
    kind = _text(row.get("type")) or "image"
    data = row.get("data") if isinstance(row.get("data"), dict) else {}
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    item_id = _int(data.get("id"))
    creator = _text(user.get("username"))
    media = _text(data.get("type")) if kind == "image" else kind
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    # An audio track's name is its upload's file name; the title is what Civitai shows.
    title = _text(metadata.get("title")) if media == "audio" else ""
    entry = {
        "collectionItemId": int(row["id"]), "kind": kind, "mediaType": media or kind,
        "itemId": item_id, "addedAt": row.get("createdAt") or None,
        "createdAt": data.get("publishedAt") or data.get("createdAt") or None,
        "creatorId": _int(user.get("id")), "creator": creator or None,
        "profileUrl": profile_url(creator) if creator else None,
        "name": title or _text(data.get("name") or data.get("title")) or None,
        "nsfwLevel": _int(data.get("nsfwLevel")) or 0,
        "url": f"{SITE_ORIGIN}/{ITEM_PATHS[kind]}/{item_id}" if kind in ITEM_PATHS and item_id
        else None,
        "thumbUrl": thumb_url(_text(data.get("url")), media, width) if kind == "image" else None,
        "duration": video_duration(data) if media == "video" else None,
    }
    # Only the review read carries it.
    if "rejectionReason" in row:
        entry["rejectionReason"] = _text(row.get("rejectionReason")) or None
    if kind == "image" and item_id:
        entry["url"] = image_url(item_id)
    return entry


def with_visible_thumbs(report: dict, levels, hidden_creators: set, hidden_images: set) -> dict:
    """A copy whose stills are limited to the reader's levels and hidden lists.

    Counting covers every item either way: leaving one out would misstate the collection.
    An unrated item has level 0 and shows no still.
    """
    items = []
    for item in report["items"]:
        if item["thumbUrl"] and not thumb_allowed(item, levels, hidden_creators, hidden_images):
            item = {**item, "thumbUrl": None, "thumbHidden": True}
        items.append(item)
    return {**report, "items": items}


def thumb_allowed(item: dict, levels, hidden_creators: set, hidden_images: set) -> bool:
    mask = sum(int(level) for level in levels)

    def fits(level: int) -> bool:
        return bool(level & mask) and not level & ~mask

    # A song's cover is an image of its own, rated apart from the song; both must fit.
    cover = item.get("coverLevel")
    return fits(item["nsfwLevel"]) and (cover is None or fits(cover)) and \
        (item["creator"] or "").casefold() not in hidden_creators and \
        item["itemId"] not in hidden_images


def add_song_covers(client, items: list[dict], width: int = THUMB_WIDTH) -> None:
    """Give audio items their cover image as the still, in place.

    Civitai keeps a song's cover as a separate image, read through ``getSongCovers``.
    The music section is still in testing, so a failed read leaves the placeholders.
    """
    songs = [item for item in items if item["mediaType"] == "audio" and item["itemId"]
             and not item["thumbUrl"]]
    by_id = {item["itemId"]: item for item in songs}
    ids = list(by_id)
    for start in range(0, len(ids), SONG_COVER_BATCH):
        try:
            rows = client.query("image.getSongCovers", {"ids": ids[start:start + SONG_COVER_BATCH]})
        except (CivitaiHTTPError, RuntimeError, OSError, ValueError):
            return
        for row in rows if isinstance(rows, list) else []:
            item = by_id.get(_int(row.get("songId"))) if isinstance(row, dict) else None
            url = thumb_url(_text(row.get("url")), "image", width) if item else None
            if url:
                item["thumbUrl"] = url
                item["coverLevel"] = _int(row.get("nsfwLevel")) or 0


def image_detail(raw: dict) -> dict:
    """The detail dialog's shape, as the daily archive gives it, from a public listing row."""
    item = normalize(raw)
    video = item["type"] == "video"
    url = item["url"]
    item.update({
        "thumbnailUrl": video_still_url(url) if video else preview_url(url),
        "detailImageUrl": video_still_url(url, 1280) if video else preview_url(url, 1280),
        "detailsLoaded": True,
    })
    if video:
        item["videoUrl"] = video_playback_url(url)
        item["detailVideoUrl"] = video_playback_url(url, 768)
    return item


def followers_from(contributors: int | None, collaborators: int) -> int | None:
    """Contributor rows less the owner's own row and the collaborators'."""
    if contributors is None:
        return None
    return max(0, int(contributors) - 1 - max(0, int(collaborators)))


class Collectalytics:
    def __init__(self, social, store: Path | None = None):
        # Returns a signed-in client, or raises PermissionError when there is none.
        self.social = social
        # Where who-added-what is kept between runs; None keeps it in memory only.
        self.store = Path(store) if store else None
        self.stored: dict | None = None
        self.store_lock = threading.RLock()
        self.lock = threading.Lock()
        # By account: when the list was read and the collections in it.
        self.choices: dict[int | None, tuple[float, list[dict]]] = {}
        # By account and collection id: when it was read and the answer served for it.
        # Per account, because Civitai filters items by viewer and ``owned`` is theirs.
        self.reports: dict[tuple[int | None, int], tuple[float, dict]] = {}
        self.report_locks: dict[tuple[int | None, int], threading.Lock] = {}
        # Images in any report served to an account, by account and image id. Only these
        # open in the detail dialog, so the route is not a general Civitai lookup.
        self.listed: dict[tuple[int | None, int], dict] = {}
        # Details by image id; they are public and the same for every account.
        self.details: dict[int, tuple[float, dict]] = {}
        # Review queues, by account and collection id, like the reports.
        self.queues: dict[tuple[int | None, int], tuple[float, dict]] = {}
        # Who added which item, by account and collection id: the adder by collection item
        # id (None when Civitai named nobody), how many steps were read and the last error.
        self.attributions: dict[tuple[int | None, int], dict] = {}
        # When the next lookup of who added what may go out, for the whole app.
        self.next_lookup = 0.0
        # Rejected submissions, by account and collection id, like the reports: when read
        # and the answer, which says unavailable when Civitai refused.
        self.rejected: dict[tuple[int | None, int], tuple[float, dict]] = {}
        # Usernames by user id, for submitters; a username rarely changes.
        self.usernames: dict[int, str | None] = {}

    def collections(self, user_id: int | None, refresh: bool = False) -> list[dict]:
        with self.lock:
            cached = self.choices.get(user_id)
        if cached and not refresh and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
        value = self.social().query("collection.getAllUser", {"permissions": ["VIEW"]})
        if not isinstance(value, list):
            raise RuntimeError("Civitai returned an unexpected collections response")
        found = {entry["id"]: entry for entry in (choice_entry(row, user_id) for row in value)
                 if entry}
        result = sorted(found.values(), key=lambda entry: (not entry["owned"],
                                                           entry["name"].casefold()))
        with self.lock:
            self.choices[user_id] = (time.monotonic(), result)
        return result

    def report(self, user_id: int | None, collection_id: int, refresh: bool = False) -> dict:
        collection_id = int(collection_id)
        choice = next((entry for entry in self.collections(user_id)
                       if entry["id"] == collection_id), None)
        if choice is None:
            # Only what the account owns or follows; anything else is not this tab's to read.
            raise NotListed("That collection is not one you own or follow")
        with self.lock:
            lock = self.report_locks.setdefault((user_id, collection_id), threading.Lock())
        with lock:
            cached = self.reports.get((user_id, collection_id))
            if cached and not refresh and time.monotonic() - cached[0] < CACHE_SECONDS:
                return cached[1]
            client = self.social()
            items, pages, truncated = self._items(client, collection_id)
            detail = self._detail(client, collection_id, choice)
            report = {"collection": {**choice, **detail.pop("collection")}, **detail,
                      "items": items, "pages": pages, "truncated": truncated,
                      "fetchedAt": datetime.now(timezone.utc).isoformat()}
            self.reports[(user_id, collection_id)] = (time.monotonic(), report)
            self._list(user_id, items)
            return report

    def review_queue(self, user_id: int | None, collection_id: int,
                     refresh: bool = False) -> dict:
        """Items waiting for review in a collection the account owns. Read only."""
        collection_id = int(collection_id)
        choice = next((entry for entry in self.collections(user_id)
                       if entry["id"] == collection_id), None)
        if choice is None or not choice["owned"]:
            raise NotListed("Only a collection you own shows its review queue here")
        with self.lock:
            lock = self.report_locks.setdefault((user_id, collection_id, "review"),
                                                threading.Lock())
        with lock:
            cached = self.queues.get((user_id, collection_id))
            if cached and not refresh and time.monotonic() - cached[0] < REVIEW_CACHE_SECONDS:
                return cached[1]
            client = self.social()
            try:
                items, pages, truncated = self._items(
                    client, collection_id, statuses=["REVIEW"],
                    extra={"forReview": True, "reviewSort": "Oldest"},
                    max_pages=MAX_REVIEW_PAGES, width=REVIEW_THUMB_WIDTH)
            except CivitaiHTTPError as error:
                # FORBIDDEN is Civitai's answer to anyone but the owner and its managers.
                if error.status == 403:
                    raise NotReviewable("Civitai shows this collection's review queue only "
                                        "to its owner and managers") from error
                raise
            self._submitters(client, collection_id, items)
            queue = {"collection": choice, "items": items, "pages": pages,
                     "truncated": truncated, "acceptsSubmissions": choice["write"] == "Review",
                     "defaultComment": default_comment(collection_id),
                     "creatorComment": default_comment(collection_id, by_creator=True),
                     "fetchedAt": datetime.now(timezone.utc).isoformat()}
            self.queues[(user_id, collection_id)] = (time.monotonic(), queue)
            self._list(user_id, items)
            return queue

    def accept(self, user_id: int | None, collection_id: int, collection_item_id: int,
               template: str) -> dict:
        """Post the thanks comment, then accept. An empty template accepts without one.

        The queue is reread first, so an item reviewed on Civitai meanwhile is left alone.
        The comment goes first, as Music Scout's does: an item must not land without it.
        """
        collection_id, collection_item_id = int(collection_id), int(collection_item_id)
        template = str(template or "")
        if len(template) > COMMENT_MAX:
            raise ValueError(f"Keep the comment under {COMMENT_MAX} characters")
        with self.lock:
            lock = self.report_locks.setdefault((user_id, collection_id, "accept"),
                                                threading.Lock())
        with lock:
            queue = self.review_queue(user_id, collection_id, refresh=True)
            item = next((entry for entry in queue["items"]
                         if entry["collectionItemId"] == collection_item_id), None)
            if item is None:
                raise NotWaiting("That item is no longer waiting for review")
            content = comment_html(template, queue["collection"], item) if template.strip() else ""
            if content:
                if item["kind"] != "image" or not item["itemId"]:
                    raise NotWaiting("Only images can be accepted with a comment here")
                if "{submitter}" in template and not item.get("submitter"):
                    raise NotWaiting("Civitai did not say who submitted this item, so the "
                                     "comment cannot thank them. Review it on Civitai.")
            client = self.social()
            if content:
                client.comment_on_image(item["itemId"], content)
            try:
                client.set_collection_items_status(collection_id, [collection_item_id], "ACCEPTED")
            except Exception as error:
                if content:
                    raise CommentedNotAccepted("Your comment was posted, but accepting the item "
                                               "failed. Accept it on Civitai.") from error
                raise
            with self.lock:
                cached = self.queues.get((user_id, collection_id))
                if cached:
                    kept = [entry for entry in cached[1]["items"]
                            if entry["collectionItemId"] != collection_item_id]
                    self.queues[(user_id, collection_id)] = (cached[0], {**cached[1], "items": kept})
                # The accepted count changed.
                self.reports.pop((user_id, collection_id), None)
            return {"collectionItemId": collection_item_id, "accepted": True,
                    "commented": bool(content)}

    def comment_preview(self, user_id: int | None, collection_id: int,
                        collection_item_id: int | None, template: str) -> str:
        """The comment as it would be posted, from the queue already read. Asks nothing."""
        with self.lock:
            cached = self.queues.get((user_id, int(collection_id)))
        if cached is None:
            raise NotListed("Open the review queue first")
        queue = cached[1]
        item = next((entry for entry in queue["items"]
                     if entry["collectionItemId"] == collection_item_id), None)
        return comment_html(str(template or "")[:COMMENT_MAX], queue["collection"], item)

    def rejections(self, user_id: int | None, collection_id: int,
                   refresh: bool = False) -> dict:
        """Rejected submissions with their reasons. Read only.

        Civitai lists them only to the owner and managers; for anyone else the answer is
        "unavailable", kept like a read so it is not asked again until a refresh. Who
        submitted each one comes through ``attribution``, which looks these up too.
        """
        collection_id = int(collection_id)
        choice = next((entry for entry in self.collections(user_id)
                       if entry["id"] == collection_id), None)
        if choice is None:
            raise NotListed("That collection is not one you own or follow")
        with self.lock:
            lock = self.report_locks.setdefault((user_id, collection_id, "rejected"),
                                                threading.Lock())
        with lock:
            cached = self.rejected.get((user_id, collection_id))
            if cached and not refresh and time.monotonic() - cached[0] < CACHE_SECONDS:
                return cached[1]
            client = self.social()
            try:
                items, pages, truncated = self._items(
                    client, collection_id, statuses=["REJECTED"], extra={"forReview": True},
                    max_pages=MAX_REJECTED_PAGES)
                answer = {"available": True, "items": [
                    {key: item.get(key) for key in (
                        "collectionItemId", "kind", "mediaType", "itemId", "addedAt",
                        "creatorId", "creator", "profileUrl", "name", "nsfwLevel", "url",
                        "thumbUrl", "coverLevel", "duration", "rejectionReason")}
                        for item in items],
                    "pages": pages, "truncated": truncated}
            except CivitaiHTTPError as error:
                if error.status != 403:
                    raise
                answer = {"available": False, "items": [], "pages": 0, "truncated": False}
            answer = {"collectionId": collection_id, **answer,
                      "fetchedAt": datetime.now(timezone.utc).isoformat()}
            self.rejected[(user_id, collection_id)] = (time.monotonic(), answer)
            return answer

    def attribution(self, user_id: int | None, collection_id: int, more: bool = False,
                    refresh: bool = False) -> dict:
        """Who added the accepted items of a collection the account owns or follows. Read only.

        Civitai answers for the owner, collaborators and followers of a collection that
        takes submissions or lets anyone add. For anyone else it names nobody, so once a
        lookup has named nobody at all the collection is reported unavailable and no more
        is asked until a refresh.

        Classified by who added each item, against the owner and today's collaborators:
        Civitai keeps no readable record of which items were reviewed. Images are looked
        up newest added first, one batch of ``ATTRIBUTION_CHUNK`` per call: the first call
        for a collection, then each call with ``more``. Lookups are at least
        ``ATTRIBUTION_INTERVAL`` apart across the app. Anything not looked up, or that
        Civitai named nobody for, stays unknown.
        """
        collection_id = int(collection_id)
        choice = next((entry for entry in self.collections(user_id)
                       if entry["id"] == collection_id), None)
        if choice is None:
            raise NotListed("That collection is not one you own or follow")
        with self.lock:
            lock = self.report_locks.setdefault((user_id, collection_id, "adders"),
                                                threading.Lock())
        with lock:
            report = self.report(user_id, collection_id)
            key = (user_id, collection_id)
            cached = self.attributions.get(key)
            # Who added an item never changes, so what was looked up is kept, here and on
            # disk; only the classification follows the current report. A refresh retries
            # the items Civitai named nobody for.
            if cached is None:
                cached = {"adders": self._load_adders(user_id, collection_id), "error": None,
                          "steps": 0}
            if refresh:
                cached = {**cached, "steps": 0, "error": None, "adders": {
                    item: adder for item, adder in cached["adders"].items() if adder is not None}}
            images = sorted((item for item in report["items"]
                             if item["kind"] == "image" and item["itemId"]),
                            key=lambda item: (item["addedAt"] or "", item["collectionItemId"]),
                            reverse=True)
            # Rejected submissions already read are looked up with the accepted items.
            rejected_read = self.rejected.get(key)
            rejected = [item for item in (rejected_read[1]["items"] if rejected_read else [])
                        if item["kind"] == "image" and item["itemId"]]
            pool = sorted(images + rejected,
                          key=lambda item: (item["addedAt"] or "", item["collectionItemId"]),
                          reverse=True)
            pending = [item for item in pool if item["collectionItemId"] not in cached["adders"]]
            if pending and not self._unavailable(cached) and (cached["steps"] == 0 or more):
                cached["steps"] += 1
                cached["error"] = None
                client = self.social()
                self._pace()
                found: dict[int, int | None] = {}
                try:
                    self._adders(client, collection_id, pending[:ATTRIBUTION_CHUNK], found,
                                 size=ATTRIBUTION_CHUNK)
                except Exception:
                    cached["error"] = ("Civitai stopped answering who added the items. What "
                                       "was read is shown; try again later.")
                cached["adders"].update(found)
                self._save_adders(user_id, collection_id, cached["adders"])
                try:
                    self._usernames(client, {adder for adder in found.values()
                                             if adder is not None})
                    self._save_adders(user_id, collection_id, cached["adders"])
                except Exception:
                    cached["error"] = ("Civitai stopped answering who added the items. What "
                                       "was read is shown; try again later.")
            self.attributions[key] = cached
            owner_id = choice.get("ownerId")
            if owner_id is None and choice["owned"]:
                owner_id = user_id
            return self._attribution_answer(report, cached, len(images), owner_id, rejected)

    @staticmethod
    def _unavailable(cached: dict) -> bool:
        """Looked up, and Civitai named nobody: it does not tell this account."""
        return bool(cached["adders"]) and all(adder is None for adder in cached["adders"].values())

    # -- who added what, kept on this computer ------------------------------------------

    def _stored(self) -> dict:
        """The saved lookups, read once. A missing or unreadable file starts empty."""
        if self.stored is None:
            self.stored = {"version": 1, "accounts": {}, "usernames": {}}
            if self.store and self.store.exists():
                try:
                    value = json.loads(self.store.read_text(encoding="utf-8"))
                    if isinstance(value, dict) and value.get("version") == 1:
                        self.stored = {"version": 1,
                                       "accounts": dict(value.get("accounts") or {}),
                                       "usernames": dict(value.get("usernames") or {})}
                except (OSError, ValueError):
                    pass
            with self.lock:
                for user, name in self.stored["usernames"].items():
                    if _int(user) is not None:
                        self.usernames.setdefault(int(user), name or None)
        return self.stored

    def _load_adders(self, user_id: int | None, collection_id: int) -> dict[int, int | None]:
        with self.store_lock:
            saved = self._stored()["accounts"].get(str(user_id), {}).get(str(collection_id), {})
        return {int(item): _int(adder) for item, adder in (saved.get("adders") or {}).items()
                if _int(item) is not None}

    def _save_adders(self, user_id: int | None, collection_id: int,
                     adders: dict[int, int | None]) -> None:
        with self.store_lock:
            self._write_adders(user_id, collection_id, adders)

    def _write_adders(self, user_id: int | None, collection_id: int,
                      adders: dict[int, int | None]) -> None:
        stored = self._stored()
        account = stored["accounts"].setdefault(str(user_id), {})
        if adders:
            account[str(collection_id)] = {
                "adders": {str(item): adder for item, adder in adders.items()},
                "updatedAt": datetime.now(timezone.utc).isoformat()}
        else:
            account.pop(str(collection_id), None)
        with self.lock:
            stored["usernames"] = {str(user): name for user, name in self.usernames.items()}
        if not self.store:
            return
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.store.with_suffix(self.store.suffix + ".tmp")
            temporary.write_text(json.dumps(stored, separators=(",", ":")), encoding="utf-8")
            os.replace(temporary, self.store)
        except OSError:
            # Kept in memory; the next lookup tries to save again.
            pass

    def _pace(self) -> None:
        """Wait for this lookup's turn, so lookups never come faster than the interval."""
        with self.lock:
            now = time.monotonic()
            turn = max(now, self.next_lookup)
            self.next_lookup = turn + ATTRIBUTION_INTERVAL
        if turn > now:
            time.sleep(turn - now)

    def _attribution_answer(self, report: dict, cached: dict, images: int,
                            owner_id: int | None, rejected: list[dict] | None = None) -> dict:
        collection = report["collection"]
        roles = {entry["userId"]: entry["role"] for entry in report.get("collaboratorRoles") or []}
        adders, people = [], {}
        accepted_ids = {item["collectionItemId"] for item in report["items"]}
        rejected_ids = {item["collectionItemId"] for item in rejected or []}
        current = accepted_ids | rejected_ids
        with self.lock:
            for collection_item_id, adder in cached["adders"].items():
                if collection_item_id not in current:
                    continue
                if adder is None:
                    source = "unknown"
                elif adder == owner_id:
                    source = "owner"
                elif adder in roles:
                    source = "collaborator"
                else:
                    source = "other"
                adders.append({"collectionItemId": collection_item_id, "adderId": adder,
                               "source": source})
                if adder is not None and adder not in people:
                    name = self.usernames.get(adder)
                    people[adder] = {"id": adder, "name": name,
                                     "profileUrl": profile_url(name) if name else None,
                                     "role": roles.get(adder)}
        checked = sum(1 for row in adders if row["collectionItemId"] in accepted_ids)
        rejected_checked = sum(1 for row in adders if row["collectionItemId"] in rejected_ids)
        rejected_images = sum(1 for item in rejected or [] if item["kind"] == "image" and item["itemId"])
        return {"collectionId": collection["id"], "write": collection.get("write"),
                "owned": bool(collection.get("owned")), "ownerName": collection.get("ownerName"),
                "available": not self._unavailable(cached), "ownerId": owner_id,
                "collaborators": len(roles), "items": len(report["items"]),
                "images": images, "checked": checked,
                "rejectedImages": rejected_images, "rejectedChecked": rejected_checked,
                "complete": checked >= images and rejected_checked >= rejected_images,
                "chunk": ATTRIBUTION_CHUNK,
                "round": ATTRIBUTION_ROUND,
                "adders": adders, "people": list(people.values()), "error": cached["error"],
                "reportFetchedAt": report["fetchedAt"],
                "fetchedAt": datetime.now(timezone.utc).isoformat()}

    @staticmethod
    def _adders(client, collection_id: int, images: list[dict],
                adders: dict[int, int | None] | None = None,
                size: int = 100) -> dict[int, int | None]:
        """Who added each image, by collection item id; None where Civitai names nobody.

        Batches answered before a failure stay in ``adders``.
        """
        adders = {} if adders is None else adders
        for start in range(0, len(images), size):
            chunk = images[start:start + size]
            values = client.batch_query_optional(
                "collection.getUserCollectionItemsByItem",
                [{"type": "Image", "imageId": item["itemId"]} for item in chunk])
            for item, value in zip(chunk, values):
                row = next((row for row in value or [] if isinstance(row, dict)
                            and _int(row.get("collectionId")) == collection_id), None)
                adders[item["collectionItemId"]] = _int(row.get("addedById")) if row else None
        return adders

    def _usernames(self, client, ids: set[int]) -> None:
        with self.lock:
            missing = sorted(set(ids) - set(self.usernames))
        for start in range(0, len(missing), 100):
            chunk = missing[start:start + 100]
            values = client.batch_query_optional("user.getCreator",
                                                 [{"id": value} for value in chunk])
            with self.lock:
                for adder, value in zip(chunk, values):
                    name = _text(value.get("username")) if isinstance(value, dict) else ""
                    self.usernames[adder] = name or None

    def _submitters(self, client, collection_id: int, items: list[dict]) -> None:
        """Who added each image, where Civitai says. Left unknown on any failure."""
        images = [item for item in items if item["kind"] == "image" and item["itemId"]]
        for item in items:
            item.update(submitterId=None, submitter=None, submitterProfileUrl=None)
        try:
            adders = self._adders(client, collection_id, images)
            self._usernames(client, {adder for adder in adders.values() if adder is not None})
        except Exception:
            return
        with self.lock:
            for item in images:
                adder = adders.get(item["collectionItemId"])
                name = self.usernames.get(adder) if adder is not None else None
                if adder is not None:
                    item.update(submitterId=adder, submitter=name,
                                submitterProfileUrl=profile_url(name) if name else None)

    def _list(self, user_id: int | None, items: list[dict]) -> None:
        with self.lock:
            for item in items:
                if item["kind"] == "image" and item["itemId"]:
                    self.listed[(user_id, item["itemId"])] = item

    def listed_image(self, user_id: int | None, image_id: int) -> dict:
        with self.lock:
            item = self.listed.get((user_id, int(image_id)))
        if item is None:
            raise NotListed("Only images from a collection opened here can be shown")
        return item

    def detail(self, user_id: int | None, image_id: int, request) -> dict:
        """One listed image with its generation details, read from the public API.

        ``request`` is the daily archive's paced reader. The image's own level is asked
        for, since an anonymous read otherwise answers at the public level only.
        """
        item = self.listed_image(user_id, image_id)
        with self.lock:
            cached = self.details.get(int(image_id))
        if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
        payload, _ = request({"imageId": int(image_id), "withMeta": "true",
                              "browsingLevel": item["nsfwLevel"] or ALL_LEVELS},
                             minimum_interval=1.5, request_attempts=3, request_timeout=20)
        rows = payload.get("items") if isinstance(payload, dict) else None
        raw = next((row for row in rows or [] if isinstance(row, dict)
                    and _int(row.get("id")) == int(image_id)), None)
        if raw is None:
            raise Unavailable("Civitai no longer lists this image")
        detail = image_detail(raw)
        with self.lock:
            self.details[int(image_id)] = (time.monotonic(), detail)
        return detail

    def forget(self, user_id: int | None, collection_id: int) -> None:
        with self.lock:
            self.reports.pop((user_id, int(collection_id)), None)
            self.queues.pop((user_id, int(collection_id)), None)
            self.attributions.pop((user_id, int(collection_id)), None)
            self.rejected.pop((user_id, int(collection_id)), None)
        # A read that spanned a change of account is not kept on disk either.
        if self.stored is not None or (self.store and self.store.exists()):
            self._save_adders(user_id, int(collection_id), {})

    @staticmethod
    def _items(client, collection_id: int, statuses=("ACCEPTED",), extra=None,
               max_pages: int | None = None,
               width: int = THUMB_WIDTH) -> tuple[list[dict], int, bool]:
        max_pages = max_pages or MAX_ITEM_PAGES
        items: dict[int, dict] = {}
        cursor, seen = None, set()
        for page in range(1, max_pages + 1):
            payload = {"collectionId": collection_id, "statuses": list(statuses),
                       "limit": ITEM_PAGE_SIZE, "browsingLevel": ALL_LEVELS, **(extra or {})}
            if cursor is not None:
                payload["cursor"] = cursor
            value = client.query("collection.getAllCollectionItems", payload)
            value = value if isinstance(value, dict) else {}
            rows = value.get("collectionItems")
            rows = rows if isinstance(rows, list) else []
            for entry in (item_entry(row, width) for row in rows):
                if entry:
                    items.setdefault(entry["collectionItemId"], entry)
            cursor = value.get("nextCursor")
            # Civitai sets the cursor before dropping items the viewer may not see, so an
            # empty page can still have more behind it. Only a missing or repeated cursor
            # ends the read; the page cap bounds the rest.
            if cursor is None or str(cursor) in seen:
                found = list(items.values())
                add_song_covers(client, found, width)
                return found, page, False
            seen.add(str(cursor))
        found = list(items.values())
        add_song_covers(client, found, width)
        return found, max_pages, True

    @staticmethod
    def _detail(client, collection_id: int, choice: dict) -> dict:
        """Owner name, description and followers. Missing pieces are left unknown."""
        detail = {"collection": {}, "followers": None, "contributors": None,
                  "collaborators": 0, "collaboratorRoles": []}
        owner_id = choice.get("ownerId")
        try:
            value = client.query("collection.getById", {"id": collection_id})
            value = value if isinstance(value, dict) else {}
            found = value.get("collection") if isinstance(value.get("collection"), dict) else {}
            user = found.get("user") if isinstance(found.get("user"), dict) else {}
            owner_id = _int(found.get("userId")) or owner_id
            detail["collection"] = {
                "description": _text(found.get("description")) or None,
                "ownerName": _text(user.get("username")) or choice.get("ownerName"),
            }
            collaborators = value.get("collaborators")
            detail["collaborators"] = len(collaborators) if isinstance(collaborators, list) else 0
            detail["collaboratorRoles"] = [
                {"userId": _int(row.get("userId")), "role": _text(row.get("role")) or None}
                for row in collaborators or [] if isinstance(row, dict)
                and _int(row.get("userId")) is not None]
        except Exception:
            pass
        if owner_id is None:
            return detail
        try:
            value = client.query("collection.getInfinite", {
                "userId": owner_id, "ids": [collection_id], "limit": 1})
            rows = value.get("items") if isinstance(value, dict) else None
            row = next((row for row in rows or [] if isinstance(row, dict)
                        and _int(row.get("id")) == collection_id), None)
            counts = row.get("_count") if isinstance(row, dict) else None
            if isinstance(counts, dict):
                detail["contributors"] = _int(counts.get("contributors"))
                detail["followers"] = followers_from(detail["contributors"],
                                                     detail["collaborators"])
        except Exception:
            pass
        return detail

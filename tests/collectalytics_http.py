"""Collectalytics through the real request handler, with Civitai replaced by a fake.

Covers the owned-or-followed collection list, paging every accepted item with a cursor
that misbehaves, the read cap, item and thumbnail shapes, followers worked out from the
contributor count, stills held back by content levels and hidden creators while counts
stay whole, the cache and its refresh, refusing collections outside the list, and the
signed-out answers. The review queue: read only for owned collections, as Civitai's own
review page asks for it, paged, cached briefly, with each submitter, and Civitai's refusal
passed on plainly. Accepting with thanks: the comment's markup, its preview, the write
grant, comment before accept, no second comment after a failed accept, and refusing items
that are gone. Who added the items: owned collections only, newest added first a step at a
time, owner, collaborator, other account or unknown, kept until a refresh, read only, and a
failure reported with what was read kept. No request leaves the test.
"""
import test_safety  # Fail closed before any test network request.

from http.server import ThreadingHTTPServer
import http.client
import json
import re
import threading
import time
from unittest.mock import patch

import server
from discovery import collectalytics, oauth, social
from discovery.collectalytics import (DEFAULT_COMMENT, Collectalytics, collection_url,
                                      comment_html, default_comment, followers_from, item_entry)

OWNED, FOLLOWED, PRIVATE, STRANGER = 101, 202, 303, 404


def image_row(item_id, creator_id, name, minute, kind="video", level=1, key=None):
    return {"id": 9000 + item_id, "type": "image",
            "createdAt": f"2026-10-2{minute // 60}T12:{minute % 60:02d}:00.000Z",
            "data": {"id": item_id, "type": kind, "name": f"{name}.mp4", "nsfwLevel": level,
                     "url": key or f"key-{item_id}", "createdAt": "2026-10-01T00:00:00.000Z",
                     "user": {"id": creator_id, "username": name},
                     "metadata": {"duration": 61.5} if kind == "video" else {}}}


class FakeClient:
    calls = []
    pages = {}
    review = {}
    # Rejected submissions by collection: pages, or Civitai's refusal.
    rejected = {}
    contributors = {OWNED: 31, FOLLOWED: 8}
    # Image id -> the collection rows Civitai reports for it; user id -> username.
    adders = {}
    users = {}
    batches = []
    writes = []
    fail = set()

    def batch_query_optional(self, procedure, payloads):
        FakeClient.batches.append((procedure, payloads))
        if procedure == "collection.getUserCollectionItemsByItem":
            return [FakeClient.adders.get(payload["imageId"]) for payload in payloads]
        if procedure == "user.getCreator":
            return [{"id": payload["id"], "username": FakeClient.users[payload["id"]]}
                    if payload["id"] in FakeClient.users else None for payload in payloads]
        raise AssertionError(procedure)

    def comment_on_image(self, image_id, content):
        if "comment" in FakeClient.fail:
            raise RuntimeError("Civitai mutation failed")
        FakeClient.writes.append(("comment", image_id, content))

    def set_collection_items_status(self, collection_id, collection_item_ids, status):
        if "status" in FakeClient.fail:
            raise RuntimeError("Some of the items selected have not been given a NSFW rating.")
        FakeClient.writes.append(("status", collection_id, collection_item_ids, status))
        # Civitai drops it from the queue.
        for page in FakeClient.review[collection_id]:
            page["collectionItems"] = [row for row in page["collectionItems"]
                                       if row["id"] not in collection_item_ids]

    def query(self, procedure, payload):
        FakeClient.calls.append((procedure, payload))
        if procedure == "collection.getAllUser":
            assert payload == {"permissions": ["VIEW"]}, payload
            return [{"id": FOLLOWED, "name": "Zebra picks", "userId": 55, "isOwner": False,
                     "ownerUsername": "Curator", "type": "Image", "read": "Public"},
                    {"id": OWNED, "name": "Music Focus 🎸", "userId": 7, "isOwner": True,
                     "ownerUsername": None, "type": "Image", "read": "Public",
                     "write": "Review"},
                    {"id": PRIVATE, "name": "Drafts", "userId": 7, "type": "Image",
                     "read": "Private"},
                    {"name": "No id"}]
        if procedure == "collection.getAllCollectionItems" and payload["statuses"] == ["REJECTED"]:
            assert payload["forReview"] is True and payload["browsingLevel"] == 31, payload
            pages = FakeClient.rejected.get(payload["collectionId"],
                                            server.CivitaiHTTPError(403, "You do not have permission to view review items"))
            if isinstance(pages, Exception):
                raise pages
            return pages[int(payload.get("cursor") or 0)]
        if procedure == "collection.getAllCollectionItems" and payload["statuses"] == ["REVIEW"]:
            assert payload["forReview"] is True and payload["reviewSort"] == "Oldest", payload
            assert payload["browsingLevel"] == 31 and payload["limit"] == 100, payload
            pages = FakeClient.review[payload["collectionId"]]
            if isinstance(pages, Exception):
                raise pages
            return pages[int(payload.get("cursor") or 0)]
        if procedure == "collection.getAllCollectionItems":
            assert payload["statuses"] == ["ACCEPTED"] and payload["browsingLevel"] == 31, payload
            assert payload["limit"] == 100, payload
            pages = FakeClient.pages[payload["collectionId"]]
            index = int(payload.get("cursor") or 0)
            return pages[index]
        if procedure == "collection.getById":
            if payload["id"] == PRIVATE:
                raise RuntimeError("detail failed")
            owner = {OWNED: (7, "Owner"), FOLLOWED: (55, "Curator")}[payload["id"]]
            return {"collection": {"id": payload["id"], "userId": owner[0],
                                   "description": "  Music first.  ",
                                   "user": {"username": owner[1]}},
                    "collaborators": [{"userId": 9, "role": "Manager"}] if payload["id"] == OWNED else []}
        if procedure == "collection.getInfinite":
            collection_id = payload["ids"][0]
            if collection_id not in FakeClient.contributors:
                return {"items": []}
            return {"items": [{"id": collection_id,
                               "_count": {"items": 3, "contributors": FakeClient.contributors[collection_id]}}]}
        raise AssertionError(procedure)


signed_in = {"value": False, "id": 7, "write": False}


def auth_status():
    if not signed_in["value"]:
        raise RuntimeError("Civitai is not connected")
    return {"connected": True, "id": signed_in["id"], "username": "Owner",
            "collectionsWrite": signed_in["write"], "socialWrite": signed_in["write"]}


# -- pure helpers -----------------------------------------------------------------------

assert followers_from(31, 1) == 29 and followers_from(1, 0) == 0 and followers_from(0, 3) == 0
assert followers_from(None, 0) is None
assert collection_url(5) == "https://civitai.red/collections/5"

entry = item_entry(image_row(1, 11, "Alpha", 5))
assert entry["url"] == "https://civitai.red/images/1", entry
assert entry["thumbUrl"].endswith("/key-1/anim=false,transcode=true,optimized=true,width=320/key-1.jpeg"), entry
assert entry["addedAt"] == "2026-10-20T12:05:00.000Z" and entry["mediaType"] == "video", entry
assert entry["profileUrl"] == "https://civitai.red/user/Alpha", entry
assert entry["duration"] == 61.5, entry
still = item_entry(image_row(2, 11, "Alpha", 5, kind="image"))
assert "/width=320/" in still["thumbUrl"] and "transcode" not in still["thumbUrl"], still
# Only videos have a length; a missing, zero, absurd or non-numeric one is unknown.
assert still["duration"] is None, still
for metadata in ({}, {"duration": 0}, {"duration": "x"}, {"duration": 90000}, None):
    row = image_row(4, 11, "Alpha", 5)
    row["data"]["metadata"] = metadata
    assert item_entry(row)["duration"] is None, metadata
# A full URL instead of a CDN key gives no still rather than a broken one.
assert item_entry(image_row(3, 11, "Alpha", 5, key="https://elsewhere/x.jpeg"))["thumbUrl"] is None
# The CDN serves an audio key as the whole track, so audio gets no still, and its title
# replaces the uploaded file name.
track = image_row(5, 11, "Alpha", 5, kind="audio")
track["data"].update(name="WPDRDNZR.mp3", metadata={"title": "Heartbeat", "duration": 190.0})
track = item_entry(track)
assert track["mediaType"] == "audio" and track["thumbUrl"] is None, track
assert track["name"] == "Heartbeat" and track["url"] == "https://civitai.red/images/5", track
untitled = image_row(6, 11, "Alpha", 5, kind="audio")
assert item_entry(untitled)["name"] == "Alpha.mp4", "without a title the file name stays"


class CoverClient:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def query(self, procedure, payload):
        self.calls.append((procedure, payload))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


# A song's cover is its own image, read in one batch for every song and rated apart.
songs = [item_entry(image_row(n, 11, "Alpha", 5, kind="audio")) for n in (7, 8)]
plain = item_entry(image_row(9, 11, "Alpha", 5, kind="image"))
covers = CoverClient([{"songId": 7, "id": 70, "url": "cover-7", "nsfwLevel": 2},
                      {"songId": 99, "url": "cover-99", "nsfwLevel": 1}, "junk"])
collectalytics.add_song_covers(covers, [*songs, plain], 450)
assert covers.calls == [("image.getSongCovers", {"ids": [7, 8]})], covers.calls
assert songs[0]["thumbUrl"].endswith("/cover-7/width=450/cover-7.jpeg"), songs[0]
assert songs[0]["coverLevel"] == 2 and songs[1]["thumbUrl"] is None, songs
assert "coverLevel" not in songs[1] and "cover" not in plain["thumbUrl"], plain
assert collectalytics.thumb_allowed(songs[0], [1, 2], set(), set())
assert not collectalytics.thumb_allowed(songs[0], [1], set(), set()), "the cover is rated apart"
# The music section is in testing; a refused read leaves the placeholders.
songs = [item_entry(image_row(7, 11, "Alpha", 5, kind="audio"))]
collectalytics.add_song_covers(CoverClient(RuntimeError("No such procedure")), songs)
assert songs[0]["thumbUrl"] is None, songs
idle = CoverClient(None)
collectalytics.add_song_covers(idle, [plain])
assert idle.calls == [], "no songs, no read"
model =item_entry({"id": 1, "type": "model", "createdAt": None,
                    "data": {"id": 77, "name": "Lora", "user": {"id": 3, "username": "Maker"}}})
assert model["url"] == "https://civitai.red/models/77" and model["thumbUrl"] is None, model
assert model["mediaType"] == "model" and model["addedAt"] is None, model
assert item_entry({"type": "image"}) is None and item_entry("junk") is None
# A creator-less row still counts as an item.
assert item_entry({"id": 5, "type": "image", "data": {"id": 6}})["creator"] is None

# -- the thanks comment ------------------------------------------------------------------

# Music Focus starts from the comment Music Scout posts, word for word, then the thanks.
focus = {"id": 17980935, "name": "Music Focus 🎸"}
MUSIC_FOCUS_COMMENT = ('<p>Your track has <a target="_blank" '
                       'href="https://civitai.red/collections/17980935?sort=Recently+Added"><strong>Music '
                       'Focus</strong> 🎸</a> and is added to the collection! 🎧 Give it '
                       'a listen and share more jams if you like.</p>')
rendered = comment_html(default_comment(focus["id"]), focus,
                        {"submitterId": 77, "submitter": "Friend", "creatorId": 11, "creator": "Alpha"})
assert rendered == (MUSIC_FOCUS_COMMENT[:-len("</p>")] + ' Thanks <span data-type="mention" '
                    'data-id="mention:77" data-label="Friend">@Friend</span> for the recommendation.</p>'), rendered
# The mention survives Civitai's comment sanitizer and is what its notification job reads:
# a span keeps only data-type, data-id and data-label, and "mention:ID" names the recipient.
mention = re.search(r"<span([^>]*)>@Friend</span>", rendered).group(1)
assert re.findall(r'([\w-]+)="', mention) == ["data-type", "data-id", "data-label"], mention
assert re.findall(r'"mention:(\d+)"', rendered) == ["77"], rendered
generic = comment_html(DEFAULT_COMMENT, {"id": OWNED, "name": "Picks"}, {"submitterId": 5, "submitter": "Sam"})
assert generic.startswith('<p>It is added to <a ') and generic.endswith('@Sam</span> for the recommendation.</p>'), generic
assert default_comment(OWNED) == DEFAULT_COMMENT
# A creator who submits their own work is not thanked for recommending it.
assert default_comment(OWNED, by_creator=True) == "It is added to [**{collection}**]."
assert comment_html(default_comment(focus["id"], by_creator=True), focus,
                    {"submitterId": 11, "submitter": "Alpha", "creatorId": 11, "creator": "Alpha"}) == MUSIC_FOCUS_COMMENT
# Typed markup is escaped; only the template's own syntax becomes markup.
rendered = comment_html('<b>Hi</b> {creator} [**{collection}** & co] {unknown}\n\n  second  ',
                        {"id": 5, "name": "A<B"}, {"creatorId": 3, "creator": 'x"y'})
assert rendered == ('<p>&lt;b&gt;Hi&lt;/b&gt; <span data-type="mention" data-id="mention:3" '
                    'data-label="x&quot;y">@x&quot;y</span> <a target="_blank" '
                    'href="https://civitai.red/collections/5?sort=Recently+Added"><strong>A&lt;B</strong> '
                    '&amp; co</a> {unknown}</p><p>second</p>'), rendered
# No one to mention: a name without an id is plain text, and no name is nothing.
assert comment_html("{submitter}|{creator}", {"id": 5, "name": "C"},
                    {"creator": "Plain"}) == "<p>|@Plain</p>"

# -- who added: a lookup that fails part way keeps the batches already answered ---------

class HalfClient:
    def __init__(self):
        self.batches = 0

    def batch_query_optional(self, procedure, payloads):
        self.batches += 1
        if self.batches > 1:
            raise RuntimeError("busy")
        return [[{"collectionId": OWNED, "addedById": 5}] for _ in payloads]


found = {}
images = [{"collectionItemId": n, "itemId": n} for n in range(150)]
try:
    Collectalytics._adders(HalfClient(), OWNED, images, found)
    raise AssertionError("the second batch should fail")
except RuntimeError:
    pass
assert len(found) == 100 and set(found.values()) == {5}, len(found)
# Batches of the requested size.
sizes = []


class CountingClient:
    def batch_query_optional(self, procedure, payloads):
        sizes.append(len(payloads))
        return [[] for _ in payloads]


Collectalytics._adders(CountingClient(), OWNED, images, size=50)
assert sizes == [50, 50, 50], sizes

# Lookups are spaced out across the app: three in a row take at least two intervals.
import time
paced = Collectalytics(social=lambda: None)
with patch.object(collectalytics, "ATTRIBUTION_INTERVAL", 0.15):
    started = time.monotonic()
    for _ in range(3):
        paced._pace()
    elapsed = time.monotonic() - started
assert 0.29 <= elapsed < 1, elapsed

# -- paging -----------------------------------------------------------------------------

FakeClient.pages = {
    OWNED: [
        {"collectionItems": [image_row(1, 11, "Alpha", 59), image_row(2, 12, "Beta", 58, level=4),
                             image_row(3, 13, "Hidden", 57)], "nextCursor": "1"},
        # The same item on two pages is counted once.
        {"collectionItems": [image_row(3, 13, "Hidden", 57), image_row(4, 11, "Alpha", 30),
                             image_row(5, 14, "Gamma", 20, level=0)], "nextCursor": "2"},
        {"collectionItems": [image_row(6, 11, "Alpha", 10)], "nextCursor": None},
    ],
    # A cursor that repeats ends the read.
    FOLLOWED: [{"collectionItems": [image_row(7, 15, "Delta", 1)], "nextCursor": "0"}],
    # Civitai can drop every item on a page the viewer may not see and still go on.
    PRIVATE: [{"collectionItems": [], "nextCursor": "1"},
              {"collectionItems": [image_row(8, 16, "Epsilon", 3)], "nextCursor": None}],
}

httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()


def call(path, headers=None, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=10)
    try:
        data = json.dumps(body).encode() if body is not None else None
        connection.request("GET" if body is None else "POST", path, data,
                           {"Content-Type": "application/json", **(headers or {})})
        response = connection.getresponse()
        raw = response.read()
        is_json = response.getheader("Content-Type", "").startswith("application/json")
        return response.status, json.loads(raw) if is_json else raw.decode(errors="replace")
    finally:
        connection.close()


stats = Collectalytics(social=lambda: server.collectalytics_client())
with patch.object(server, "COLLECTALYTICS", stats), \
        patch.object(server, "auth_status", auth_status), \
        patch.object(server, "SocialClient", FakeClient), \
        patch.object(server, "hidden_preferences", lambda: ({"hidden"}, {6})), \
        patch.object(server.HISTORY, "visible_levels", (1, 2)):
    try:
        # -- signed out ---------------------------------------------------------------
        status, answer = call("/api/collectalytics/collections")
        assert status == 401 and "Sign in" in answer["error"], answer
        status, answer = call(f"/api/collectalytics/collection?id={OWNED}")
        assert status == 401 and "Sign in" in answer["error"], answer
        assert FakeClient.calls == [], FakeClient.calls
        # The usual browser boundary applies.
        assert call("/api/collectalytics/collections", {"Sec-Fetch-Site": "cross-site"})[0] == 403

        signed_in["value"] = True
        # -- the list: owned first, then by name; a row without an id is dropped -----
        status, listing = call("/api/collectalytics/collections")
        assert status == 200, listing
        assert [(row["id"], row["owned"], row["ownerName"]) for row in listing["collections"]] == [
            (PRIVATE, True, None), (OWNED, True, None), (FOLLOWED, False, "Curator")], listing
        assert listing["collections"][1]["url"] == "https://civitai.red/collections/101"

        assert call("/api/collectalytics/collection?id=abc")[0] == 400
        assert call("/api/collectalytics/collection")[0] == 400
        # Only collections in the account's own list may be read.
        FakeClient.calls = []
        status, answer = call(f"/api/collectalytics/collection?id={STRANGER}")
        assert status == 404 and "own or follow" in answer["error"], answer
        assert not any(name == "collection.getAllCollectionItems" for name, _ in FakeClient.calls)

        # -- a full report ----------------------------------------------------------------
        status, report = call(f"/api/collectalytics/collection?id={OWNED}")
        assert status == 200, report
        assert [item["itemId"] for item in report["items"]] == [1, 2, 3, 4, 5, 6], report
        assert report["pages"] == 3 and report["truncated"] is False, report
        # 31 contributor rows, less the owner's own and one collaborator's.
        assert report["followers"] == 29 and report["contributors"] == 31, report
        assert report["collection"]["name"] == "Music Focus 🎸" and report["collection"]["owned"], report
        assert report["collection"]["ownerName"] == "Owner", report
        assert report["collection"]["description"] == "Music first.", report
        cursors = [payload.get("cursor") for name, payload in FakeClient.calls
                   if name == "collection.getAllCollectionItems"]
        assert cursors == [None, "1", "2"], cursors
        # Stills follow the reader's levels and hidden lists; every item still counts.
        shown = {item["itemId"]: (bool(item["thumbUrl"]), item.get("thumbHidden", False))
                 for item in report["items"]}
        assert shown == {1: (True, False), 2: (False, True), 3: (False, True), 4: (True, False),
                         5: (False, True), 6: (False, True)}, shown

        # -- the detail dialog's reader ------------------------------------------------
        public = []

        def public_listing(params, **options):
            public.append((params, options))
            return {"items": [{"id": params["imageId"], "url": "https://image.civitai.com/x/original=true/a.mp4",
                               "type": "video", "username": "Alpha", "width": 720, "height": 1280,
                               "nsfwLevel": 1, "meta": {"prompt": "a riff"}, "stats": {"heartCount": 2}}]}, 10

        with patch.object(server.HISTORY, "_request", public_listing), \
                patch.object(server.TASTE, "image_tags", lambda image_id: {"known": True, "tags": []}):
            status, detail = call("/api/collectalytics/image?id=1")
            assert status == 200 and detail["prompt"] == "a riff" and detail["type"] == "video", detail
            assert "transcode=true,width=768" in detail["detailVideoUrl"], detail
            assert detail["stats"]["reactionCount"] == 2 and detail["known"] is True, detail
            assert public[0][0] == {"imageId": 1, "withMeta": "true", "browsingLevel": 1}, public
            # Cached: a second open asks nothing.
            assert call("/api/collectalytics/image?id=1")[0] == 200 and len(public) == 1
            # Not listed by this tab, or filtered out for the reader: refused, nothing asked.
            assert call("/api/collectalytics/image?id=999")[0] == 404
            assert call("/api/collectalytics/image?id=2")[0] == 403   # R, above PG-13
            assert call("/api/collectalytics/image?id=3")[0] == 403   # hidden creator
            assert call("/api/collectalytics/image?id=6")[0] == 403   # hidden image
            assert call("/api/collectalytics/image?id=x")[0] == 400
            assert len(public) == 1, public

        # Served from memory until refreshed, and the filtering never touches the cache.
        FakeClient.calls = []
        assert call(f"/api/collectalytics/collection?id={OWNED}")[1]["items"] == report["items"]
        assert FakeClient.calls == [], FakeClient.calls
        assert stats.reports[(7, OWNED)][1]["items"][1]["thumbUrl"], "the cached copy keeps every still"
        status, again = call(f"/api/collectalytics/collection?id={OWNED}&refresh=1")
        assert status == 200 and sum(name == "collection.getAllCollectionItems"
                                     for name, _ in FakeClient.calls) == 3, FakeClient.calls

        # A followed collection; a cursor that comes back again stops the read.
        status, followed = call(f"/api/collectalytics/collection?id={FOLLOWED}")
        assert status == 200 and followed["pages"] == 2 and len(followed["items"]) == 1, followed
        assert followed["followers"] == 7 and followed["collection"]["ownerName"] == "Curator", followed

        # A private collection: details fail and no follower count is reported, yet the
        # items still read, past an empty page that still has a cursor.
        status, private = call(f"/api/collectalytics/collection?id={PRIVATE}")
        assert status == 200 and private["followers"] is None, private
        assert [item["itemId"] for item in private["items"]] == [8] and private["pages"] == 2, private

        # Another account never gets the first account's copy.
        signed_in["id"] = 8
        FakeClient.calls = []
        status, other = call(f"/api/collectalytics/collection?id={OWNED}")
        assert status == 200 and any(name == "collection.getAllCollectionItems"
                                     for name, _ in FakeClient.calls), FakeClient.calls
        assert other["collection"]["owned"], other  # the fake says isOwner for everyone
        signed_in["id"] = 7

        # A read that spans a change of account is refused and not kept.
        accounts = iter([7, 9])
        with patch.object(server, "connected_user_id", lambda: next(accounts)):
            status, answer = call(f"/api/collectalytics/collection?id={FOLLOWED}&refresh=1")
        assert status == 409 and "account changed" in answer["error"], answer
        assert (7, FOLLOWED) not in stats.reports, stats.reports.keys()

        # The read cap reports truncation instead of paging forever.
        with patch.object(collectalytics, "MAX_ITEM_PAGES", 2):
            stats.reports.clear()
            status, capped = call(f"/api/collectalytics/collection?id={OWNED}")
            assert status == 200 and capped["truncated"] and capped["pages"] == 2, capped
            assert len(capped["items"]) == 5, capped

        # -- the review queue --------------------------------------------------------------
        FakeClient.review = {
            OWNED: [{"collectionItems": [image_row(21, 31, "Newcomer", 1, level=0),
                                         image_row(22, 11, "Alpha", 2)], "nextCursor": "1"},
                    {"collectionItems": [image_row(23, 13, "Hidden", 3)], "nextCursor": None}],
            # Civitai's FORBIDDEN, as it answers anyone but the owner and managers.
            PRIVATE: server.CivitaiHTTPError(403, "You do not have permission to view review items"),
        }
        # 21 was submitted by someone else, 22 by its creator; Civitai has no row for 23.
        FakeClient.adders = {21: [{"collectionId": FOLLOWED, "addedById": 5},
                                  {"collectionId": OWNED, "addedById": 77}],
                             22: [{"collectionId": OWNED, "addedById": 11}]}
        FakeClient.users = {77: "Friend", 11: "Alpha"}
        FakeClient.calls = []
        status, queue = call(f"/api/collectalytics/review?id={OWNED}")
        assert status == 200, queue
        assert [item["itemId"] for item in queue["items"]] == [21, 22, 23], queue
        assert queue["pages"] == 2 and not queue["truncated"] and queue["acceptsSubmissions"], queue
        assert queue["collection"]["write"] == "Review", queue
        assert queue["defaultComment"] == DEFAULT_COMMENT and queue["canAccept"] is False, queue
        assert queue["creatorComment"] == "It is added to [**{collection}**].", queue
        submitters = {item["itemId"]: (item["submitterId"], item["submitter"]) for item in queue["items"]}
        assert submitters == {21: (77, "Friend"), 22: (11, "Alpha"), 23: (None, None)}, submitters
        assert queue["items"][0]["submitterProfileUrl"] == "https://civitai.red/user/Friend", queue
        # Review stills are the larger ones.
        assert ",width=450/" in queue["items"][1]["thumbUrl"], queue["items"][1]
        cursors = [payload.get("cursor") for name, payload in FakeClient.calls
                   if name == "collection.getAllCollectionItems"]
        assert cursors == [None, "1"], FakeClient.calls
        # The same still rules: an unrated item and a hidden creator show none.
        shown = {item["itemId"]: bool(item["thumbUrl"]) for item in queue["items"]}
        assert shown == {21: False, 22: True, 23: False}, shown
        # A queued image opens in the detail dialog like an accepted one.
        assert stats.listed_image(7, 22)["creator"] == "Alpha"
        # Read only: nothing but queries was sent.
        assert all(name.split(".")[1].startswith("get") for name, _ in FakeClient.calls), FakeClient.calls
        assert {name for name, _ in FakeClient.batches} == {
            "collection.getUserCollectionItemsByItem", "user.getCreator"}, FakeClient.batches
        assert FakeClient.writes == []
        # Cached briefly; refresh reads again.
        FakeClient.calls = []
        assert call(f"/api/collectalytics/review?id={OWNED}")[0] == 200 and FakeClient.calls == []
        assert call(f"/api/collectalytics/review?id={OWNED}&refresh=1")[0] == 200
        assert len(FakeClient.calls) == 2, FakeClient.calls
        # Only owned collections have a queue here; nothing is asked for the others.
        FakeClient.calls = []
        for other in (FOLLOWED, STRANGER):
            status, answer = call(f"/api/collectalytics/review?id={other}")
            assert status == 404 and "you own" in answer["error"], answer
        assert FakeClient.calls == [], FakeClient.calls
        status, answer = call(f"/api/collectalytics/review?id={PRIVATE}")
        assert status == 403 and "owner and managers" in answer["error"], answer
        assert call("/api/collectalytics/review?id=x")[0] == 400
        # -- accepting with thanks ---------------------------------------------------------
        template = "Thanks {submitter}!\nIn [**{collection}**]."
        status, preview = call("/api/collectalytics/comment-preview",
                               body={"collectionId": OWNED, "collectionItemId": 9021, "template": template})
        assert status == 200 and 'data-id="mention:77"' in preview["html"], preview
        assert "<strong>Music Focus 🎸</strong>" in preview["html"], preview
        assert FakeClient.writes == []
        # Without the write grant nothing is attempted.
        status, answer = call("/api/collectalytics/accept",
                              body={"collectionId": OWNED, "collectionItemId": 9021, "template": template})
        assert status == 403 and "Sign out and back in" in answer["error"], answer
        assert FakeClient.writes == []
        signed_in["write"] = True
        assert call(f"/api/collectalytics/review?id={OWNED}")[1]["canAccept"] is True
        # Someone else's collection, an item no longer waiting, and too long a comment.
        assert call("/api/collectalytics/accept", body={"collectionId": FOLLOWED, "collectionItemId": 1,
                                                        "template": ""})[0] == 404
        status, answer = call("/api/collectalytics/accept", body={"collectionId": OWNED,
                                                                  "collectionItemId": 9999, "template": ""})
        assert status == 409 and "no longer waiting" in answer["error"], answer
        assert call("/api/collectalytics/accept", body={"collectionId": OWNED, "collectionItemId": 9021,
                                                        "template": "x" * 2001})[0] == 400
        assert FakeClient.writes == []
        # The comment first, then the accept.
        status, answer = call("/api/collectalytics/accept",
                              body={"collectionId": OWNED, "collectionItemId": 9021, "template": template})
        assert status == 200 and answer == {"collectionItemId": 9021, "accepted": True, "commented": True}, answer
        assert [write[0] for write in FakeClient.writes] == ["comment", "status"], FakeClient.writes
        assert FakeClient.writes[0][:2] == ("comment", 21) and 'mention:77' in FakeClient.writes[0][2]
        assert FakeClient.writes[1] == ("status", OWNED, [9021], "ACCEPTED"), FakeClient.writes
        # Gone from the queue served next, and the accepted count is reread.
        assert [item["itemId"] for item in call(f"/api/collectalytics/review?id={OWNED}")[1]["items"]] == [22, 23]
        assert (7, OWNED) not in stats.reports
        # Accepting it again is refused: the queue is reread first.
        FakeClient.writes = []
        status, answer = call("/api/collectalytics/accept",
                              body={"collectionId": OWNED, "collectionItemId": 9021, "template": template})
        assert status == 409 and FakeClient.writes == [], answer
        # Nobody to thank: refused before anything is posted. Without a comment it is accepted.
        status, answer = call("/api/collectalytics/accept",
                              body={"collectionId": OWNED, "collectionItemId": 9023, "template": template})
        assert status == 409 and "who submitted" in answer["error"] and FakeClient.writes == [], answer
        status, answer = call("/api/collectalytics/accept",
                              body={"collectionId": OWNED, "collectionItemId": 9023, "template": "  "})
        assert status == 200 and answer["commented"] is False, answer
        assert FakeClient.writes == [("status", OWNED, [9023], "ACCEPTED")], FakeClient.writes
        # A failed comment accepts nothing; a failed accept after the comment says so once.
        FakeClient.writes, FakeClient.fail = [], {"comment"}
        status, answer = call("/api/collectalytics/accept",
                              body={"collectionId": OWNED, "collectionItemId": 9022, "template": template})
        assert status == 502 and FakeClient.writes == [] and not answer.get("commented"), answer
        FakeClient.fail = {"status"}
        status, answer = call("/api/collectalytics/accept",
                              body={"collectionId": OWNED, "collectionItemId": 9022, "template": template})
        assert status == 502 and answer["commented"] is True and "Accept it on Civitai" in answer["error"], answer
        assert [write[0] for write in FakeClient.writes] == ["comment"], FakeClient.writes
        FakeClient.fail = set()
        # Civitai's own refusal without a comment is passed on.
        FakeClient.writes, FakeClient.fail = [], {"status"}
        status, answer = call("/api/collectalytics/accept",
                              body={"collectionId": OWNED, "collectionItemId": 9022, "template": ""})
        assert status == 502 and "NSFW rating" in answer["error"], answer
        FakeClient.fail = set()
        signed_in["write"] = False

        # The review read is capped like the item read.
        FakeClient.review[OWNED] = [{"collectionItems": [image_row(30 + n, 11, "Alpha", n)],
                                     "nextCursor": str(n + 1)} for n in range(3)]
        with patch.object(collectalytics, "MAX_REVIEW_PAGES", 2):
            status, capped = call(f"/api/collectalytics/review?id={OWNED}&refresh=1")
            assert status == 200 and capped["truncated"] and len(capped["items"]) == 2, capped
        signed_in["value"] = False
        assert call(f"/api/collectalytics/review?id={OWNED}")[0] == 401
        signed_in["value"] = True

        # -- who added the items -------------------------------------------------------------
        # Owner 7 added 1; manager 9 (a collaborator on getById) added 2; Friend (77) added 3
        # and 5, by other creators; Alpha (11) added 4, their own work; Civitai names nobody for 6.
        FakeClient.adders = {1: [{"collectionId": OWNED, "addedById": 7}],
                             2: [{"collectionId": OWNED, "addedById": 9}],
                             3: [{"collectionId": FOLLOWED, "addedById": 5},
                                 {"collectionId": OWNED, "addedById": 77}],
                             4: [{"collectionId": OWNED, "addedById": 11}],
                             5: [{"collectionId": OWNED, "addedById": 77}],
                             6: []}
        FakeClient.users = {77: "Friend", 11: "Alpha", 9: "Helper", 7: "Owner"}
        FakeClient.calls, FakeClient.batches, FakeClient.writes = [], [], []
        stats.usernames.clear()
        # A collection the account neither owns nor follows is refused; nothing is asked.
        status, answer = call(f"/api/collectalytics/adders?id={STRANGER}")
        assert status == 404 and "own or follow" in answer["error"], answer
        assert FakeClient.batches == [], FakeClient.batches
        assert call("/api/collectalytics/adders?id=x")[0] == 400
        with patch.object(collectalytics, "ATTRIBUTION_CHUNK", 4), \
                patch.object(collectalytics, "ATTRIBUTION_INTERVAL", 0):
            status, adders = call(f"/api/collectalytics/adders?id={OWNED}")
            assert status == 200, adders
            # One batch per call: the newest four added, in one request; the rest wait.
            lookups = [payloads for name, payloads in FakeClient.batches
                       if name == "collection.getUserCollectionItemsByItem"]
            assert lookups == [[{"type": "Image", "imageId": n} for n in (1, 2, 3, 4)]], lookups
            sources = {row["collectionItemId"]: row["source"] for row in adders["adders"]}
            assert sources == {9001: "owner", 9002: "collaborator", 9003: "other", 9004: "other"}, sources
            assert (adders["checked"], adders["images"], adders["items"], adders["complete"]) == (4, 6, 6, False), adders
            assert adders["write"] == "Review" and adders["collaborators"] == 1 and adders["ownerId"] == 7, adders
            people = {person["id"]: (person["name"], person["role"]) for person in adders["people"]}
            assert people == {7: ("Owner", None), 9: ("Helper", "Manager"), 77: ("Friend", None),
                              11: ("Alpha", None)}, people
            assert adders["error"] is None and adders["chunk"] == 4 and adders["round"] == 500, adders
            # Without "more", the answer comes from memory.
            FakeClient.batches = []
            assert call(f"/api/collectalytics/adders?id={OWNED}")[1]["checked"] == 4
            assert FakeClient.batches == [], FakeClient.batches
            # "More" checks the next batch only; usernames already known are not asked again.
            status, adders = call(f"/api/collectalytics/adders?id={OWNED}&more=1")
            assert status == 200 and adders["complete"] and adders["checked"] == 6, adders
            sources = {row["collectionItemId"]: row["source"] for row in adders["adders"]}
            assert sources[9005] == "other" and sources[9006] == "unknown", sources
            assert FakeClient.batches == [("collection.getUserCollectionItemsByItem",
                                           [{"type": "Image", "imageId": 5}, {"type": "Image", "imageId": 6}])], FakeClient.batches
            # Nothing is left, so more asks nothing.
            FakeClient.batches = []
            assert call(f"/api/collectalytics/adders?id={OWNED}&more=1")[0] == 200 and FakeClient.batches == []
            # The lookup survives a reread of the items. Who added an item never changes, so a
            # refresh keeps what is known and only asks again where Civitai named nobody.
            stats.reports.pop((7, OWNED))
            assert call(f"/api/collectalytics/adders?id={OWNED}")[1]["checked"] == 6 and FakeClient.batches == []
            assert call(f"/api/collectalytics/adders?id={OWNED}&refresh=1")[1]["checked"] == 6
            retried = [payloads for name, payloads in FakeClient.batches if name == "collection.getUserCollectionItemsByItem"]
            assert retried == [[{"type": "Image", "imageId": 6}]], retried
            # Read only.
            assert all(name.split(".")[1].startswith("get") for name, _ in FakeClient.calls), FakeClient.calls
            assert FakeClient.writes == []
            # Civitai failing mid-read is reported, not fatal; nothing is made up.
            def failing(self, procedure, payloads):
                raise server.CivitaiHTTPError(500, "busy")
            with patch.object(FakeClient, "batch_query_optional", failing):
                status, adders = call(f"/api/collectalytics/adders?id={OWNED}&refresh=1")
            assert status == 200 and adders["checked"] == 5 and "stopped answering" in adders["error"], adders
            # A read that spans a change of account is refused and not kept.
            accounts = iter([7, 9])
            with patch.object(server, "connected_user_id", lambda: next(accounts)):
                status, answer = call(f"/api/collectalytics/adders?id={OWNED}&refresh=1")
            assert status == 409 and (7, OWNED) not in stats.attributions, answer
        # -- rejected submissions ---------------------------------------------------------
        def rejected_row(item_id, creator_id, name, minute, reason):
            row = image_row(item_id, creator_id, name, minute)
            row["status"], row["rejectionReason"] = "REJECTED", reason
            return row
        # 41 by Friend (a pick), 42 by its own creator, 43 with no reason and nobody named.
        FakeClient.rejected = {OWNED: [{"collectionItems": [rejected_row(41, 31, "Picked", 50, "Duplicate"),
                                                            rejected_row(42, 32, "Selfie", 40, "OffTopic")],
                                        "nextCursor": "1"},
                                       {"collectionItems": [rejected_row(43, 33, "Removed", 30, None)], "nextCursor": None}]}
        FakeClient.adders.update({41: [{"collectionId": OWNED, "addedById": 77}],
                                  42: [{"collectionId": OWNED, "addedById": 32}], 43: []})
        FakeClient.users[32] = "Selfie"
        FakeClient.calls, FakeClient.batches = [], []
        status, rejected = call(f"/api/collectalytics/rejections?id={OWNED}")
        assert status == 200 and rejected["available"] is True and rejected["truncated"] is False, rejected
        assert [(item["itemId"], item["rejectionReason"]) for item in rejected["items"]] == [
            (41, "Duplicate"), (42, "OffTopic"), (43, None)], rejected
        # With stills, held to the reader's levels and hidden lists like the accepted ones.
        assert all(item["thumbUrl"] for item in rejected["items"]), rejected
        assert rejected["items"][0]["url"] == "https://civitai.red/images/41", rejected
        assert [payload.get("cursor") for name, payload in FakeClient.calls
                if name == "collection.getAllCollectionItems"] == [None, "1"], FakeClient.calls
        # Kept like a read; refresh reads again.
        FakeClient.calls = []
        assert call(f"/api/collectalytics/rejections?id={OWNED}")[0] == 200 and FakeClient.calls == []
        # Their submitters are looked up with everything else, and counted apart.
        with patch.object(collectalytics, "ATTRIBUTION_INTERVAL", 0):
            status, adders = call(f"/api/collectalytics/adders?id={OWNED}&more=1")
        assert status == 200 and (adders["rejectedImages"], adders["rejectedChecked"]) == (3, 3), adders
        assert (adders["checked"], adders["images"]) == (6, 6) and adders["complete"], adders
        looked = {row["collectionItemId"]: (row["adderId"], row["source"]) for row in adders["adders"]}
        assert looked[9041] == (77, "other") and looked[9042] == (32, "other") and looked[9043] == (None, "unknown"), looked
        # Civitai lists rejections only to the owner and managers: anyone else is told
        # unavailable, once.
        FakeClient.calls = []
        status, refused = call(f"/api/collectalytics/rejections?id={FOLLOWED}")
        assert status == 200 and refused["available"] is False and refused["items"] == [], refused
        assert call(f"/api/collectalytics/rejections?id={FOLLOWED}")[0] == 200
        assert sum(name == "collection.getAllCollectionItems" for name, _ in FakeClient.calls) == 1, FakeClient.calls
        status, answer = call(f"/api/collectalytics/rejections?id={STRANGER}")
        assert status == 404 and "own or follow" in answer["error"], answer
        assert call("/api/collectalytics/rejections?id=x")[0] == 400
        # Read only.
        assert FakeClient.writes == []
        # The read is capped like the others.
        FakeClient.rejected[OWNED] = [{"collectionItems": [rejected_row(50 + n, 31, "Picked", n, None)],
                                       "nextCursor": str(n + 1)} for n in range(3)]
        with patch.object(collectalytics, "MAX_REJECTED_PAGES", 2):
            status, capped = call(f"/api/collectalytics/rejections?id={OWNED}&refresh=1")
        assert status == 200 and capped["truncated"] and len(capped["items"]) == 2, capped

        # A followed collection: Civitai names nobody unless following lets the account add.
        # Then it is reported unavailable once, and nothing more is asked until a refresh.
        with patch.object(collectalytics, "ATTRIBUTION_INTERVAL", 0):
            FakeClient.batches = []
            status, followed = call(f"/api/collectalytics/adders?id={FOLLOWED}")
            assert status == 200 and followed["available"] is False and followed["owned"] is False, followed
            assert followed["ownerName"] == "Curator" and followed["ownerId"] == 55, followed
            FakeClient.batches = []
            status, followed = call(f"/api/collectalytics/adders?id={FOLLOWED}&more=1")
            assert status == 200 and followed["available"] is False and FakeClient.batches == [], FakeClient.batches
            # Where it does answer, a follower sees the same split, against the owner's id.
            FakeClient.adders[7] = [{"collectionId": FOLLOWED, "addedById": 55}]
            status, followed = call(f"/api/collectalytics/adders?id={FOLLOWED}&refresh=1")
            assert status == 200 and followed["available"] is True, followed
            assert followed["adders"] == [{"collectionItemId": 9007, "adderId": 55, "source": "owner"}], followed
        signed_in["value"] = False
        assert call(f"/api/collectalytics/adders?id={OWNED}")[0] == 401
        signed_in["value"] = True

        # Kept on this computer: a new run asks Civitai nothing for what it already knows.
        import tempfile
        from pathlib import Path
        store = Path(tempfile.mkdtemp(prefix="ca-adders-")) / "collectalytics-adders.json"
        first = Collectalytics(social=lambda: server.collectalytics_client(), store=store)
        with patch.object(server, "COLLECTALYTICS", first), \
                patch.object(collectalytics, "ATTRIBUTION_CHUNK", 6), \
                patch.object(collectalytics, "ATTRIBUTION_INTERVAL", 0):
            FakeClient.batches = []
            status, saved = call(f"/api/collectalytics/adders?id={OWNED}")
            assert status == 200 and saved["checked"] == 6, saved
        kept = json.loads(store.read_text(encoding="utf-8"))
        assert kept["accounts"]["7"][str(OWNED)]["adders"] == {
            "9001": 7, "9002": 9, "9003": 77, "9004": 11, "9005": 77, "9006": None}, kept
        assert kept["usernames"]["77"] == "Friend", kept["usernames"]
        second = Collectalytics(social=lambda: server.collectalytics_client(), store=store)
        with patch.object(server, "COLLECTALYTICS", second), \
                patch.object(collectalytics, "ATTRIBUTION_INTERVAL", 0):
            FakeClient.batches = []
            status, again = call(f"/api/collectalytics/adders?id={OWNED}")
            assert status == 200 and again["checked"] == 6 and FakeClient.batches == [], FakeClient.batches
            assert {person["id"]: person["name"] for person in again["people"]}[77] == "Friend", again["people"]
            # Another account sees none of it.
            signed_in["id"] = 8
            FakeClient.batches = []
            status, other = call(f"/api/collectalytics/adders?id={OWNED}")
            assert status == 200 and any(name == "collection.getUserCollectionItemsByItem"
                                         for name, _ in FakeClient.batches), FakeClient.batches
            assert set(json.loads(store.read_text(encoding="utf-8"))["accounts"]) == {"7", "8"}
            signed_in["id"] = 7
        # An unreadable file starts empty instead of failing.
        store.write_text("{not json", encoding="utf-8")
        broken = Collectalytics(social=lambda: server.collectalytics_client(), store=store)
        assert broken._load_adders(7, OWNED) == {}

        # Civitai refusing access is the usual renew-your-connection answer.
        def refused(self, procedure, payload):
            raise server.CivitaiHTTPError(401, "nope")
        with patch.object(FakeClient, "query", refused):
            status, answer = call(f"/api/collectalytics/collections?refresh=1")
            assert status == 401 and "Sign out and back in" in answer["error"], answer

        # Exercise the shared OAuth path with a stored access-only grant.
        tokens = {"client_id": "test-client", "access_token": "test-access",
                  "scope": oauth.SOCIAL_WRITE | oauth.COLLECTIONS_READ,
                  "identity": {"id": 7, "username": "test-account"}}
        with patch.object(server, "auth_status", social.auth_status), \
                patch.object(server, "SocialClient", social.SocialClient), \
                patch.object(server.Handler, "collected_image", return_value=True), \
                patch.object(oauth, "client_id", return_value="test-client"), \
                patch.object(oauth, "_load", side_effect=lambda: dict(tokens)), \
                patch.object(oauth, "_save", side_effect=tokens.update), \
                patch.object(oauth, "_post", side_effect=AssertionError("Cannot refresh this grant")), \
                patch.object(social.SocialClient, "_send",
                             side_effect=social.CivitaiHTTPError(401, "Rejected")) as send:
            for path in ("/api/collectalytics/collections?refresh=1", "/api/reaction-status?imageId=1"):
                tokens.pop("reauth_required", None)
                tokens["expires_at"] = int(time.time()) + 60
                assert oauth.get_access_token() == "test-access"
                code, answer = call(path)
                assert code == 401 and "sign in" in answer["error"].lower(), answer
                assert tokens["reauth_required"] is True
                assert not social.auth_status()["socialWrite"]

                tokens.pop("reauth_required")
                tokens["expires_at"] = 0
                code, answer = call(path)
                assert code == 401, answer
                code, session = call("/api/auth-status")
                assert code == 200 and session["sessionState"] == "reauthentication_required", session
                assert session["needsReauthentication"] and session["cachedSession"], session
                assert session["id"] == 7 and not session["connected"], session
                assert not session["collectionsRead"] and not session["socialWrite"], session
            assert send.call_count == 2  # One upstream request per rejected grant, none when expired.
    finally:
        httpd.shutdown()
print("collectalytics_http passed")

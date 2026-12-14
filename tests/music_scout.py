"""Music Scout queues request only videos and build lazily from paged feeds.

Covers the per-creator cap, the newest-first merge of several music-model feeds, that an
image row is never served even if a listing returns one, the hidden-content filter, and
that the original file is played with the audio-keeping transcode as its fallback.
"""

import test_safety  # Fail closed before any test network request.

from pathlib import Path
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from discovery.musicscout import MOVIES_MUSEUM, HubBuilding, MUSIC_FOCUS, MUSIC_MODELS, MusicScout

CDN = "https://image.civitai.com/key"


def row(image_id, name, minute, kind="video"):
    extension = "mp4" if kind == "video" else "jpeg"
    return {"id": image_id, "postId": image_id, "username": name,
            "createdAt": f"2026-10-13T12:{minute:02d}:00.000Z",
            "url": f"{CDN}/u{image_id}/original=true/u{image_id}.{extension}",
            "thumbnail": {"url": f"{CDN}/u{image_id}/anim=false,skip=4/u{image_id}.jpeg"},
            "browsingLevel": 1, "width": 720, "height": 1280, "type": kind,
            "stats": {"likeCount": 2}, "meta": None, "baseModel": "Wan"}


class FakeArchive:
    def __init__(self, pages):
        self.pages = pages
        self.requests = []

    def _request(self, params, **_):
        self.requests.append(dict(params))
        assert params["type"] == "video", params
        assert params["sort"] == "Newest", params
        feed = params.get("modelId", "all")
        items, cursor = self.pages.get((feed, params.get("cursor")), ([], None))
        return {"items": items, "metadata": {"nextCursor": cursor}}, 100


# -- per creator: a prolific uploader is capped, the rest still appear ----------------
pages = {
    ("all", None): ([row(10 + i, "Busy", 59 - i) for i in range(6)] + [row(30, "Quiet", 40),
                     row(31, "Pic", 39, kind="image")], "c2"),
    ("all", "c2"): ([row(40, "Busy", 30), row(41, "Other", 29), row(42, "Hidden", 28)], None),
}
archive = FakeArchive(pages)
scout = MusicScout(archive)
allow = lambda entry: entry["username"] != "Hidden"
page = scout.page("per-creator", 0, 20, per_creator=2, levels=(1, 2), allow=allow)
names = [item["username"] for item in page["items"]]
assert names == ["Busy", "Busy", "Quiet", "Other"], names
assert page["exhausted"] is True, page
assert all(request["browsingLevel"] == 3 for request in archive.requests), archive.requests
first = page["items"][0]
assert "/original=true/" in first["videoUrl"], first
assert "/transcode=true,width=768,optimized=true/" in first["fallbackUrl"], first
assert first["stillUrl"].endswith(".jpeg") and "anim=false" in first["stillUrl"], first
assert first["civitaiUrl"].endswith("/images/10"), first

# Only videos actually handed to the page may be reacted to.
assert scout.served_entry(10)["username"] == "Busy"
assert scout.served_entry(42) is None and scout.served_entry(31) is None

# A later page reuses the same queue rather than starting again.
requests = len(archive.requests)
again = scout.page("per-creator", 2, 2, per_creator=2, levels=(1, 2), allow=allow)
assert [item["id"] for item in again["items"]] == [30, 41], again
assert len(archive.requests) == requests, "a loaded queue must not refetch"

# -- music models: separate feeds, merged newest first, duplicates once ---------------
yue, ace, minimax, repack, kit, acecomfy = (model["modelId"] for model in MUSIC_MODELS)
pages = {
    (yue, None): ([row(1, "A", 50), row(2, "B", 20)], None),
    (ace, None): ([row(3, "C", 40), row(1, "A", 50), row(4, "D", 10)], None),
    (minimax, None): ([row(5, "E", 30)], None),
    (repack, None): ([row(7, "G", 45), row(2, "B", 20)], None),
    (kit, None): ([row(6, "F", 35)], None),
    (acecomfy, None): ([row(8, "H", 25), row(3, "C", 40)], None),
}
archive = FakeArchive(pages)
page = MusicScout(archive).page("music-models", 0, 10, levels=(1, 2, 4))
assert [item["id"] for item in page["items"]] == [1, 7, 3, 6, 5, 8, 2, 4], page["items"]
assert {request["modelId"] for request in archive.requests} == {yue, ace, minimax, repack, kit, acecomfy}, archive.requests
assert page["items"][2]["source"] == "ACE-Step Audio Gen", page["items"][2]
assert page["items"][1]["source"] == "YuE2-3B RS-FW 4.0×0.7", page["items"][1]

# More feeds than the per-call page cap still fill the first screen.
from discovery.musicscout import MAX_PAGES_PER_CALL, Feed, Queue
archive = FakeArchive({(n, None): ([row(n, f"U{n}", n)], None)
                       for n in range(1, MAX_PAGES_PER_CALL + 3)})
queue = Queue([Feed(archive._request, {"modelId": n}) for n in range(1, MAX_PAGES_PER_CALL + 3)])
page = queue.page(0, 3)
assert [item["id"] for item in page["items"]] == [MAX_PAGES_PER_CALL + 2, MAX_PAGES_PER_CALL + 1,
                                                  MAX_PAGES_PER_CALL], page
assert len(archive.requests) == MAX_PAGES_PER_CALL + 2, archive.requests

# -- lazy: one screen costs one page --------------------------------------------------
pages = {("all", None): ([row(100 + i, f"U{i}", 59 - i) for i in range(50)], "next"),
         ("all", "next"): ([row(200, "Late", 1)], None)}
archive = FakeArchive(pages)
page = MusicScout(archive).page("latest", 0, 20)
assert len(page["items"]) == 20 and not page["exhausted"], page
assert len(archive.requests) == 1, archive.requests

try:
    MusicScout(archive).page("images", 0, 10)
except ValueError:
    pass
else:
    raise AssertionError("unknown queues must be rejected")

# -- Music Focus: the signed-in collection feed, in the order Civitai returns -------
def trpc_row(image_id, name, kind="video"):
    return {"id": image_id, "postId": image_id, "type": kind, "url": f"key-{image_id}",
            "user": {"username": name}, "createdAt": f"2025-0{image_id % 9 + 1}-01T00:00:00.000Z",
            "width": 1920, "height": 1080, "nsfwLevel": 1, "baseModel": None,
            "stats": {"likeCountAllTime": 3, "heartCountAllTime": 2}}


class FakeSocial:
    def __init__(self):
        self.calls = []

    def query(self, procedure, payload):
        self.calls.append((procedure, dict(payload)))
        assert procedure == "image.getInfinite", procedure
        assert payload["collectionId"] == MUSIC_FOCUS["collectionId"], payload
        assert payload["sort"] == "Recently Added" and payload["types"] == ["video"], payload
        if payload.get("cursor") is None:
            return {"items": [trpc_row(7, "Old"), trpc_row(3, "Older"), trpc_row(5, "Pic", "image")],
                    "nextCursor": 900}
        return {"items": [trpc_row(9, "Newer")], "nextCursor": None}


social = FakeSocial()
page = MusicScout(FakeArchive({}), social=lambda: social).page("music-focus", 0, 10)
# Added order, not upload date: the merge must not re-sort a single feed.
assert [item["id"] for item in page["items"]] == [7, 3, 9], page["items"]
assert page["exhausted"], page
entry = page["items"][0]
assert entry["username"] == "Old" and entry["stats"]["reactionCount"] == 5, entry
assert entry["videoUrl"] == ("https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA/key-7/"
                             "original=true/key-7.mp4"), entry
assert entry["fallbackUrl"] == ("https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA/key-7/"
                                "transcode=true,width=768,optimized=true/key-7.mp4"), entry
assert entry["stillUrl"].endswith("/key-7.jpeg") and "anim=false" in entry["stillUrl"], entry


def song_row(image_id, name, cover=True):
    return {"id": image_id, "postId": image_id, "type": "audio", "url": f"song-{image_id}",
            "createdAt": "2026-12-05T04:17:12.903Z", "publishedAt": "2026-12-05T04:18:46.097Z",
            "user": {"id": image_id, "username": name}, "nsfwLevel": 1, "baseModel": None,
            "metadata": {"title": f"Track {image_id}", "duration": 87.55},
            "stats": {"likeCountAllTime": 1, "laughCountAllTime": 2, "commentCountAllTime": 4}}


class SongSocial:
    """The music section: songs, a stray video, and covers read once per page."""

    def __init__(self, covers=None):
        self.calls = []
        self.covers = covers

    def query(self, procedure, payload):
        self.calls.append((procedure, dict(payload)))
        if procedure == "image.getSongCovers":
            if isinstance(self.covers, Exception):
                raise self.covers
            return [{"songId": 41, "id": 410, "url": "cover-41", "nsfwLevel": 1},
                    {"songId": 42, "id": 420, "url": "cover-42", "nsfwLevel": 4}]
        assert procedure == "image.getInfinite", procedure
        assert payload["types"] == ["audio"] and payload["sort"] == "Newest", payload
        assert "collectionId" not in payload and payload["browsingLevel"] == 3, payload
        assert payload["period"] == "AllTime", payload
        return {"items": [song_row(41, "Singer"), song_row(42, "Bard"), trpc_row(43, "Clip"),
                          song_row(44, "Hummer")], "nextCursor": None}


songs = SongSocial()
page = MusicScout(FakeArchive({}), social=lambda: songs).page("music-section", 0, 10)
# Songs only: a video row the listing returns is not served here.
assert [item["id"] for item in page["items"]] == [41, 42, 44] and page["exhausted"], page
assert songs.calls[1] == ("image.getSongCovers", {"ids": [41, 42, 44]}), songs.calls
song = page["items"][0]
assert song["kind"] == "audio" and song["title"] == "Track 41" and song["duration"] == 87.55, song
assert song["videoUrl"] == ("https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA/song-41/"
                            "original=true/song-41.mp3") == song["fallbackUrl"], song
assert song["stillUrl"] == ("https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA/cover-41/"
                            "width=450/cover-41.jpeg"), song
assert song["stats"] == {"likeCount": 1, "heartCount": 0, "laughCount": 2, "cryCount": 0,
                         "commentCount": 4, "reactionCount": 3}, song
assert song["createdAt"] == "2026-12-05T04:18:46.097Z" and song["baseModel"] == "Unknown", song
# A cover rated above the reader's levels is left out; a song without one keeps playing.
assert page["items"][1]["stillUrl"] == "" and page["items"][2]["stillUrl"] == "", page["items"]
# The music section is still in testing: refused covers leave every song coverless.
page = MusicScout(FakeArchive({}), social=lambda: SongSocial(RuntimeError("No such procedure"))
                  ).page("music-section", 0, 10)
assert [item["stillUrl"] for item in page["items"]] == ["", "", ""], page["items"]


def signed_out():
    raise PermissionError("Sign in")


try:
    MusicScout(FakeArchive({}), social=signed_out).page("music-section", 0, 10)
except PermissionError:
    pass
else:
    raise AssertionError("the music section needs a sign-in")


try:
    MusicScout(FakeArchive({}), social=signed_out).page("music-focus", 0, 10)
except PermissionError:
    pass
else:
    raise AssertionError("Music Focus must require sign-in")


# -- Movies Museum: the same collection feed, for its own collection ---------------
class MuseumSocial:
    def query(self, procedure, payload):
        assert payload["collectionId"] == MOVIES_MUSEUM["collectionId"], payload
        # The reader's own submission still waiting for review is listed too, marked.
        return {"items": [trpc_row(4, "Curated"), {**trpc_row(5, "Submitted"),
                                                    "collectionItemStatus": "REVIEW"}],
                "nextCursor": None}


page = MusicScout(FakeArchive({}), social=lambda: MuseumSocial()).page("movies-museum", 0, 10)
assert [item["id"] for item in page["items"]] == [4], "a pending submission played as collected"

# -- the default comment links to the collection, as the owner's own comments do -----
assert ('<a target="_blank" href="https://civitai.red/collections/17980935?sort=Recently+Added">'
        '<strong>Music Focus</strong> 🎸</a>') in MUSIC_FOCUS["commentHtml"], MUSIC_FOCUS["commentHtml"]


# -- membership comes from the collection itself, cached between pages -----------------
class MemberSocial:
    def __init__(self):
        self.calls = 0

    def query(self, procedure, payload):
        self.calls += 1
        if payload["collectionId"] == MOVIES_MUSEUM["collectionId"]:
            return {"items": [{"id": 2}, {"id": 8}], "nextCursor": None}
        if payload.get("cursor") is None:
            return {"items": [{"id": 1}, {"id": 2}], "nextCursor": 5}
        return {"items": [{"id": 3}], "nextCursor": None}


members = MemberSocial()
scout = MusicScout(FakeArchive({}), social=lambda: members)
focus = MUSIC_FOCUS["collectionId"]
assert scout.collection_ids(focus) == {1, 2, 3} and members.calls == 2
scout.mark_member(focus, 4)
assert scout.collection_ids(focus) == {1, 2, 3, 4} and members.calls == 2, "a fresh cache must not refetch"
# Each collection is read and cached on its own.
assert scout.collection_ids(MOVIES_MUSEUM["collectionId"]) == {2, 8} and members.calls == 3
assert scout.collection_ids(focus) == {1, 2, 3, 4} and members.calls == 3

# -- viewed videos persist and are flagged on every later answer ----------------------
import tempfile
with tempfile.TemporaryDirectory() as folder:
    pages = {("all", None): ([row(500 + i, f"V{i}", 59 - i) for i in range(4)], None)}
    first = MusicScout(FakeArchive(pages), root=Path(folder))
    page = first.page("latest", 0, 10)
    assert not any(item["viewed"] for item in page["items"]), page
    first.mark_viewed(501)
    assert "viewed" not in first.served_entry(501), "the shared entry must not carry the flag"
    again = MusicScout(FakeArchive(pages), root=Path(folder)).page("latest", 0, 10)
    assert [item["viewed"] for item in again["items"]] == [False, True, False, False], again
    first.viewed_db.close()

# -- MF hub: newest videos from Music Focus creators, capped, kept between sessions ----
class HubSocial:
    def query(self, procedure, payload):
        if payload["collectionId"] == MOVIES_MUSEUM["collectionId"]:
            return {"items": [{"id": 4, "user": {"username": "Bo"}}], "nextCursor": None}
        return {"items": [{"id": 1, "user": {"username": "Ana"}}, {"id": 2, "user": {"username": "Bo"}},
                          {"id": 3, "user": {"username": "ana"}}], "nextCursor": None}


class HubArchive:
    def __init__(self):
        self.users = []

    def _request(self, params, **_):
        assert params["type"] == "video" and params["sort"] == "Newest", params
        self.users.append(params["username"])
        videos = {"Ana": [row(901, "Ana", 50), row(902, "Ana", 40), row(903, "Ana", 10)],
                  "Bo": [row(911, "Bo", 45)]}[params["username"]]
        return {"items": videos[:params["limit"]], "metadata": {}}, 100


import time as _time
import discovery.musicscout as musicscout
with tempfile.TemporaryDirectory() as folder:
    archive = HubArchive()
    # The first build reads in parallel outside the lane; route it to the same fake.
    musicscout.public_listing = lambda params: archive._request(params)[0]
    hub = MusicScout(archive, social=lambda: HubSocial(), root=Path(folder))
    try:
        hub.page("mf-hub", 0, 10, per_creator=2)
    except HubBuilding as building:
        assert building.total == 2, building.total  # "Ana" and "ana" are one creator
    else:
        raise AssertionError("the first open must report that creators are being read")
    for _ in range(100):
        if not hub.hub_job["running"]:
            break
        _time.sleep(0.02)
    page = hub.page("mf-hub", 0, 10, per_creator=2, refresh=True)
    assert [item["id"] for item in page["items"]] == [901, 911, 902], page["items"]
    assert sorted(archive.users) == ["Ana", "Bo"], archive.users
    # Saved: a new session serves straight away, with no further requests.
    later = MusicScout(HubArchive(), social=lambda: HubSocial(), root=Path(folder))
    assert [item["id"] for item in later.page("mf-hub", 0, 10, per_creator=1)["items"]] == [901, 911]
    assert later.archive.users == [], later.archive.users
    # Lists saved when the transcode was the playback file are served as originals.
    with later.viewed_lock, later.viewed_db:
        saved = later.viewed_db.execute("SELECT username_key, entries FROM hub_latest").fetchall()
        for key, entries in saved:
            entries = [{**entry, "videoUrl": entry["fallbackUrl"]} for entry in json.loads(entries)]
            entries = [{k: v for k, v in entry.items() if k != "fallbackUrl"} for entry in entries]
            later.viewed_db.execute("UPDATE hub_latest SET entries = ? WHERE username_key = ?",
                                    (json.dumps(entries), key))
    served = later.page("mf-hub", 0, 10, per_creator=1)["items"]
    assert all("/original=true/" in item["videoUrl"] and "transcode=true" in item["fallbackUrl"]
               for item in served), served
    # Another collection's hub shares the saved lists of creators both have, and names
    # its own collection as the source.
    museum = later.page("museum-hub", 0, 10, per_creator=1)["items"]
    assert [item["id"] for item in museum] == [911], museum
    assert museum[0]["source"] == MOVIES_MUSEUM["name"], museum
    assert later.archive.users == [], "a shared creator must not be read again"
    assert later.page("mf-hub", 0, 10, per_creator=1)["items"][1]["source"] == MUSIC_FOCUS["name"]
    # Older than the freshness window: caught up from the global feed before serving.
    # Only the pages since the last read are asked for, and only Music Focus creators kept.
    with later.viewed_lock, later.viewed_db:
        later.viewed_db.execute("UPDATE hub_latest SET fetched_at = ?", (_time.time() - 3600,))
    feed_calls = []

    def feed(params):
        assert "username" not in params and params["type"] == "video", params
        feed_calls.append(params.get("cursor"))
        fresh = dict(row(950, "Ana", 59)); fresh["createdAt"] = "2099-01-01T00:00:00.000Z"
        stranger = dict(row(951, "Zed", 58)); stranger["createdAt"] = "2099-01-01T00:00:00.000Z"
        # The cursor's ordering time is two hours ago: older than the last read, so done.
        cursor = f"feed:{int((_time.time() - 7200) * 1000)}:1"
        return {"items": [fresh, stranger], "metadata": {"nextCursor": cursor}}

    musicscout.public_listing = feed
    caught = later.page("mf-hub", 0, 10, per_creator=1, refresh=True)
    assert [item["id"] for item in caught["items"]] == [950, 911], caught["items"]
    assert feed_calls == [None], feed_calls
    assert later.archive.users == [], "catching up must not reread every creator"
    # Just caught up: the next open reads nothing at all.
    later.page("mf-hub", 0, 10, per_creator=1, refresh=True)
    assert feed_calls == [None], feed_calls

    # A gap the feed cannot cover in its page budget falls back to rereading everyone.
    with later.viewed_lock, later.viewed_db:
        later.viewed_db.execute("UPDATE hub_latest SET fetched_at = ?", (_time.time() - 30 * 86400,))
    feed_calls.clear()

    def endless(params):
        if "username" in params:
            return archive._request(params)[0]
        feed_calls.append(params.get("cursor"))
        return {"items": [row(960 + len(feed_calls), "Zed", 1)],
                "metadata": {"nextCursor": f"feed:{int(_time.time() * 1000)}:{len(feed_calls)}"}}

    musicscout.public_listing = endless
    try:
        later.page("mf-hub", 0, 10, per_creator=1, refresh=True)
    except HubBuilding:
        pass
    else:
        raise AssertionError("a gap too long for the feed must reread every creator")
    assert len(feed_calls) == musicscout.HUB_CATCHUP_PAGES, len(feed_calls)
    for _ in range(100):
        if not later.hub_job["running"]:
            break
        _time.sleep(0.02)
    hub.viewed_db.close(); later.viewed_db.close()

print("music scout queues: ok")

# -- the queue description names model families once each, not every model --------------
from discovery.musicscout import QUEUES
assert next(q for q in QUEUES if q["id"] == "music-models")["models"] == ["YuE", "ACE-Step", "MiniMax"]

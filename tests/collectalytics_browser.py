"""The Collectalytics tab in the 3.0 shell, against synthetic API answers.

Only static assets are served; every API answer and still is a fixture, so no app
server, account or external connection is involved. Covers the tab's place and icon,
the owned/followed picker, the stat tiles, the per-day and per-week chart and its
selection, the recent additions with each creator's previous addition, the creator
check and its timeline, the creator bars, the snippet: its rendered preview, the
HTML put on the clipboard, edits kept per collection, and signing out. The review queue
of an owned collection: 3:4 stills, oldest first, who submitted each item, whether each
creator is new to the collection, an unrated still, accepting in a dialog that shows the
exact comment first, editing that comment there, and no queue read for a followed collection.
Who added the items: the share bar with unknown and unchecked items shown, checking more,
other accounts ranked, own work against someone else's, per month, and the caveat that
none of it is called an accepted submission.
"""
import test_safety  # Fail closed before any test network request.

from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import ThreadingHTTPServer
import json
import threading
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright
from v2_visual_baseline import ROOT, StaticHandler, install_fixture

NOW = datetime.now(timezone.utc).replace(microsecond=0)
FOCUS, FOLLOWED = 17980935, 555
COLLECTIONS = [
    {"id": FOCUS, "name": "Music Focus 🎸", "owned": True, "ownerId": 7, "ownerName": None,
     "type": "Image", "read": "Public", "write": "Review", "mode": None, "url": f"https://civitai.red/collections/{FOCUS}"},
    {"id": FOLLOWED, "name": "Museum", "owned": False, "ownerId": 9, "ownerName": "Curator",
     "type": "Image", "read": "Public", "mode": None, "url": f"https://civitai.red/collections/{FOLLOWED}"},
]


def item(index, creator, hours_ago, hidden=False):
    item_id = 5000 + index
    return {"collectionItemId": 9000 + index, "kind": "image", "mediaType": "video", "itemId": item_id,
            "addedAt": (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z"),
            "createdAt": None, "creatorId": 100 + creator, "creator": f"Composer{creator}",
            "profileUrl": f"https://civitai.red/user/Composer{creator}", "name": f"track{index}.mp4",
            "nsfwLevel": 1, "url": f"https://civitai.red/images/{item_id}",
            # Two videos have no length on Civitai; the rest run 61.5 seconds.
            "duration": None if index in (3, 4) else 61.5,
            "thumbUrl": None if hidden else f"https://image.civitai.com/ca/{item_id}.jpeg",
            **({"thumbHidden": True} if hidden else {})}


# 30 items over about three weeks by 12 creators; Composer0 is added most and most recently.
ITEMS = sorted([item(index, index % 12 if index % 3 else 0, 2 + index * 17, hidden=index == 7)
                for index in range(30)], key=lambda row: row["addedAt"], reverse=True)
CREATORS = len({row["creator"] for row in ITEMS})
REPORTS = {
    FOCUS: {"collection": {**COLLECTIONS[0], "ownerName": "Owner", "description": None},
            "followers": 30, "contributors": 31, "collaborators": 0, "items": ITEMS, "pages": 1,
            "truncated": False, "fetchedAt": NOW.isoformat()},
    FOLLOWED: {"collection": {**COLLECTIONS[1], "description": None}, "followers": None,
               "contributors": None, "collaborators": 0, "items": ITEMS[:3], "pages": 1,
               "truncated": False, "fetchedAt": NOW.isoformat()},
}

# Waiting for review: someone already collected, a newcomer, and one not rated yet.
CREATOR_COMMENT = "Your track has [**Music Focus** 🎸]."
DEFAULT_COMMENT = CREATOR_COMMENT + " Thanks {submitter} for the recommendation."
REVIEW = {"collection": COLLECTIONS[0], "pages": 1, "truncated": False, "acceptsSubmissions": True,
          "fetchedAt": NOW.isoformat(), "canAccept": True, "defaultComment": DEFAULT_COMMENT,
          "creatorComment": CREATOR_COMMENT,
          "items": [{**item(40, 0, 1), "collectionItemId": 9940, "submitterId": 100,
                     "submitter": "Composer0", "submitterProfileUrl": "https://civitai.red/user/Composer0"},
                    {**item(41, 50, 30), "collectionItemId": 9941, "submitterId": 77,
                     "submitter": "Friend", "submitterProfileUrl": "https://civitai.red/user/Friend"},
                    {**item(42, 51, 5, hidden=True), "collectionItemId": 9942, "nsfwLevel": 0,
                     "submitterId": None, "submitter": None, "submitterProfileUrl": None}]}

# Who added the items. By position: the owner, a collaborator, Friend recommending someone
# else's work, the creator adding their own, and one Civitai names nobody for. Each call
# answers a batch of 10, and a round is 20: the page reads two batches, then waits for
# "Check more".
SOURCES = ["owner", "collaborator", "other", "other", "unknown"]


def adder(index, row):
    kind = SOURCES[index % 5]
    adder_id = {"owner": 7, "collaborator": 9, "unknown": None}.get(kind)
    if adder_id is None and kind == "other":
        adder_id = 77 if index % 5 == 2 else row["creatorId"]
    return {"collectionItemId": row["collectionItemId"], "adderId": adder_id, "source": kind}


ADDERS = [adder(index, row) for index, row in enumerate(ITEMS)]
PEOPLE = [{"id": 7, "name": "Owner", "profileUrl": "https://civitai.red/user/Owner", "role": None},
          {"id": 9, "name": "Helper", "profileUrl": "https://civitai.red/user/Helper", "role": "Manager"},
          {"id": 77, "name": "Friend", "profileUrl": "https://civitai.red/user/Friend", "role": None}] + [
          {"id": row["creatorId"], "name": row["creator"], "profileUrl": row["profileUrl"], "role": None}
          for row in {row["creatorId"]: row for row in ITEMS}.values()]


adder_state = {"checked": 0}


# Rejected submissions in Music Focus: Friend's pick, Composer0's own, one the owner added,
# and one Civitai names nobody for, without a reason.
REJECTED = [{"collectionItemId": 9800 + n, "kind": "image", "mediaType": "video", "itemId": 7800 + n,
             "addedAt": (NOW - timedelta(hours=10 + n)).isoformat().replace("+00:00", "Z"),
             "creatorId": creator, "creator": f"Composer{creator - 100}", "rejectionReason": reason,
             "nsfwLevel": 1, "url": f"https://civitai.red/images/{7800 + n}",
             "thumbUrl": f"https://image.civitai.com/ca/{7800 + n}.jpeg"}
            for n, (creator, reason) in enumerate([(150, "Duplicate"), (100, "OffTopic"), (151, "Quality"), (152, None)])]
REJECTED_ADDERS = [{"collectionItemId": 9800, "adderId": 77, "source": "other"},
                   {"collectionItemId": 9801, "adderId": 100, "source": "other"},
                   {"collectionItemId": 9802, "adderId": 7, "source": "owner"},
                   {"collectionItemId": 9803, "adderId": None, "source": "unknown"}]


# A followed collection, owned by Curator (9): its owner, Friend's pick and a self-submission.
# Switched to unavailable, Civitai names nobody to this account.
FOLLOWED_ADDERS = [{"collectionItemId": ITEMS[0]["collectionItemId"], "adderId": 9, "source": "owner"},
                   {"collectionItemId": ITEMS[1]["collectionItemId"], "adderId": 77, "source": "other"},
                   {"collectionItemId": ITEMS[2]["collectionItemId"], "adderId": ITEMS[2]["creatorId"], "source": "other"}]
followed_state = {"available": True}


def adders_answer(query):
    if query["id"] == [str(FOLLOWED)]:
        available = followed_state["available"]
        return {"collectionId": FOLLOWED, "write": "Review", "owned": False, "ownerName": "Curator",
                "available": available, "ownerId": 9, "collaborators": 0, "items": 3, "images": 3,
                "checked": 3, "complete": True, "chunk": 10, "round": 20,
                "adders": FOLLOWED_ADDERS if available else [{**row, "adderId": None, "source": "unknown"} for row in FOLLOWED_ADDERS],
                "people": PEOPLE, "error": None, "fetchedAt": NOW.isoformat()}
    if query.get("refresh") == ["1"]:
        adder_state["checked"] = 0
    if query.get("more") == ["1"] or not adder_state["checked"]:
        adder_state["checked"] = min(len(ITEMS), adder_state["checked"] + 10)
    count = adder_state["checked"]
    return {"collectionId": FOCUS, "write": "Review", "owned": True, "ownerName": "Owner", "available": True,
            "rejectedImages": len(REJECTED), "rejectedChecked": len(REJECTED),
            "ownerId": 7, "collaborators": 1,
            "items": len(ITEMS), "images": len(ITEMS), "checked": count,
            "complete": count >= len(ITEMS), "chunk": 10, "round": 20, "adders": ADDERS[:count] + REJECTED_ADDERS,
            "people": PEOPLE, "error": None, "fetchedAt": NOW.isoformat()}


server = ThreadingHTTPServer(("127.0.0.1", 0), partial(StaticHandler, directory=str(ROOT / "static")))
threading.Thread(target=server.serve_forever, daemon=True).start()
base_url = f"http://127.0.0.1:{server.server_port}"
requests = {"collections": [], "collection": [], "image": [], "review": [], "preview": [], "accept": [],
            "adders": [], "rejections": []}


def routes(route):
    request = route.request
    parsed = urlparse(request.url)
    if parsed.hostname == "image.civitai.com" and parsed.path.startswith("/ca/"):
        route.fulfill(content_type="image/svg+xml",
                      body='<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96">'
                           '<rect width="96" height="96" fill="#365e4d"/></svg>')
        return
    query = parse_qs(parsed.query)
    if parsed.path == "/api/collectalytics/collections":
        requests["collections"].append(query)
        data = {"collections": COLLECTIONS}
    elif parsed.path == "/api/collectalytics/collection":
        requests["collection"].append(query)
        data = REPORTS[int(query["id"][0])]
    elif parsed.path == "/api/collectalytics/review":
        requests["review"].append(query)
        data = REVIEW
    elif parsed.path == "/api/collectalytics/rejections":
        requests["rejections"].append(query)
        listed = query["id"] == [str(FOCUS)]
        data = {"collectionId": int(query["id"][0]), "available": listed, "items": REJECTED if listed else [],
                "pages": 1 if listed else 0, "truncated": False, "fetchedAt": NOW.isoformat()}
    elif parsed.path == "/api/collectalytics/adders":
        requests["adders"].append(query)
        data = adders_answer(query)
    elif parsed.path == "/api/collectalytics/comment-preview":
        body = request.post_data_json
        requests["preview"].append(body)
        # Stands in for the server's renderer: the template, marked with the item.
        escaped = body["template"].replace("&", "&amp;").replace("<", "&lt;")
        data = {"html": f'<p data-item="{body["collectionItemId"]}">{escaped}</p>'}
    elif parsed.path == "/api/collectalytics/accept":
        body = request.post_data_json
        requests["accept"].append(body)
        data = {"collectionItemId": body["collectionItemId"], "accepted": True,
                "commented": bool(body["template"].strip())}
    elif parsed.path == "/api/collectalytics/image":
        requests["image"].append(query)
        image_id = int(query["id"][0])
        data = {"id": image_id, "type": "video", "username": "Composer0", "url": f"https://image.civitai.com/ca/{image_id}.jpeg",
                "thumbnailUrl": f"https://image.civitai.com/ca/{image_id}.jpeg", "detailImageUrl": f"https://image.civitai.com/ca/{image_id}.jpeg",
                "civitaiUrl": f"https://civitai.red/images/{image_id}", "width": 720, "height": 1280, "baseModel": "Wan",
                "createdAt": NOW.isoformat(), "stats": {"reactionCount": 4}, "prompt": "a guitar solo", "known": True, "tags": []}
    elif parsed.path == "/api/oauth/disconnect":
        data = {"disconnected": True}
    else:
        route.fallback()
        return
    route.fulfill(content_type="application/json", body=json.dumps(data))


def texts(page, selector):
    return page.eval_on_selector_all(selector, "nodes => nodes.map(node => node.textContent)")


try:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 900}, timezone_id="Europe/Amsterdam",
                                      permissions=["clipboard-read", "clipboard-write"])
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        install_fixture(page, base_url)
        page.route("**/*", routes)
        # Records the adders panel's loading states as they pass.
        page.add_init_script("""document.addEventListener('DOMContentLoaded', () => {
            window.__addersSeen = { placeholder: false, notes: [] };
            new MutationObserver(() => {
                const seen = window.__addersSeen;
                if (document.querySelector('#caAddersShare .ca-share-placeholder')) seen.placeholder = true;
                const note = document.getElementById('caAddersNote')?.textContent;
                if (note && seen.notes.at(-1) !== note) seen.notes.push(note);
            }).observe(document.getElementById('caAddersPanel'), { subtree: true, childList: true, characterData: true });
        });""")
        page.goto(base_url, wait_until="networkidle")
        page.locator(".creator-card").first.wait_for()

        # The tab sits after Music Scout and before the profile, with its icon.
        order = page.eval_on_selector_all(".view-tabs > button", "buttons => buttons.map(button => button.id)")
        assert order.index("tabMusicScout") + 1 == order.index("tabCollectalytics") == order.index("tabDiscovery") - 1, order
        assert page.locator("#tabCollectalytics svg.ui-icon").count() == 1
        # Nothing is read until the tab is opened.
        assert requests["collections"] == [], requests

        page.locator("#tabCollectalytics").click()
        page.wait_for_function("() => document.getElementById('tabCollectalytics').getAttribute('aria-pressed') === 'true'")
        assert page.locator("#collectalytics").is_visible() and page.locator("#gallery").is_hidden()
        assert page.locator(".segment-toolbar").is_hidden(), "gallery-only controls leaked onto Collectalytics"
        page.locator("#caBody:not(.hidden)").wait_for()
        assert [query["id"] for query in requests["collection"]] == [[str(FOCUS)]], requests

        # Owned and followed collections are grouped; someone else's names its owner.
        groups = page.eval_on_selector_all("#caCollection optgroup", "groups => groups.map(group => [group.label, [...group.children].map(option => option.textContent)])")
        assert groups == [["Owned", ["Music Focus 🎸"]], ["Followed", ["Museum — Curator"]]], groups

        tiles = texts(page, "#caStats .ca-stat strong")
        labels = texts(page, "#caStats .ca-stat span")
        assert tiles[:3] == ["30", str(CREATORS), "30"], tiles
        assert labels[:3] == ["videos collected", "unique creators", "followers"], labels
        # 28 timed videos of 61.5s: 28m 42s, with the two untimed ones named.
        assert tiles[3] == "28m 42s", tiles
        assert labels[3] == "of video content · 2 videos have no length on Civitai", labels
        assert labels[5].startswith("last added"), labels
        # The intro sits on one line on a wide screen.
        assert page.evaluate("() => { const note = document.querySelector('.ca-head .discovery-note'); return note.getClientRects().length && note.getBoundingClientRect().height < 24; }")
        assert page.locator("#caOpen").get_attribute("href") == COLLECTIONS[0]["url"]
        # The review queue of an owned collection: oldest first, links to Civitai's review.
        page.locator("#caReview .ca-review-row").first.wait_for()
        assert [query["id"] for query in requests["review"]] == [[str(FOCUS)]], requests["review"]
        assert page.locator("#caReviewOpen").get_attribute("href") == f"{COLLECTIONS[0]['url']}/review"
        assert texts(page, "#caReview .ca-creator-link") == ["Composer50", "Composer51", "Composer0"]
        assert page.locator("#caReviewNote").text_content().startswith("3 items waiting, oldest first."), page.locator("#caReviewNote").text_content()
        review_notes = texts(page, "#caReview .ca-review-text small")
        assert sum(note == "New to this collection" for note in review_notes) == 2, review_notes
        assert any(note.startswith(f"{len([row for row in ITEMS if row['creator'] == 'Composer0'])} already in the collection") for note in review_notes), review_notes
        assert page.locator("#caReview .ca-thumb-note", has_text="Not rated yet").count() == 1
        assert page.locator("#caReview a.ca-review-item").first.get_attribute("href") == f"https://civitai.red/images/{5041}"
        # Each item opens for review; its button stays inside its row at any width.
        assert texts(page, "#caReview .ca-accept") == ["Review item"] * 3
        for width in (1440, 1100, 820, 600, 420):
            page.set_viewport_size({"width": width, "height": 900})
            page.wait_for_timeout(50)
            assert page.evaluate("""() => [...document.querySelectorAll('#caReview .ca-review-row')].every(row => {
                const box = row.getBoundingClientRect(), button = row.querySelector('.ca-accept').getBoundingClientRect();
                return button.right <= box.right && button.left >= box.left; })"""), width
        page.set_viewport_size({"width": 1440, "height": 900})
        # Large 3:4 stills with the details beside them.
        size = page.locator("#caReview .ca-thumb").first.bounding_box()
        assert size["width"] >= 160 and abs(size["height"] / size["width"] - 4 / 3) < 0.02, size
        assert page.evaluate("() => { const row = document.querySelector('#caReview .ca-review-row'); return row.querySelector('.ca-review-text').getBoundingClientRect().left > row.querySelector('.ca-thumb').getBoundingClientRect().right; }")
        assert page.evaluate("() => new Set([...document.querySelectorAll('#caReview .ca-review-row')].map(row => Math.round(row.getBoundingClientRect().top))).size") == 1
        submitted = texts(page, "#caReview .ca-review-submitter")
        assert submitted == ["Submitted by Friend", "Submitter not reported by Civitai", "Submitted by the creator"], submitted
        assert "Length 1m 2s" in review_notes, review_notes

        # Accepting opens a dialog with the exact comment for that item, rendered by the server;
        # nothing goes out until it is confirmed.
        first = page.locator("#caReview .ca-review-row").first
        first.locator(".ca-accept").click()
        dialog = page.locator("#caAcceptDialog")
        dialog.locator("#caAcceptPreview p[data-item='9941']").wait_for()
        assert page.evaluate("() => document.getElementById('caAcceptDialog').matches(':modal')")
        assert dialog.locator("#caAcceptTitle").text_content() == "Accept with thanks?"
        assert "mentioning Friend so Civitai notifies them" in dialog.locator("#caAcceptSummary").text_content()
        assert dialog.locator("#caAcceptPreview").text_content() == DEFAULT_COMMENT
        assert texts(page, "#caAcceptDialog .update-actions button") == ["Accept and comment", "Cancel"]
        assert dialog.locator("#caAcceptOpen").count() == 0
        assert dialog.locator("#caAcceptEditor").is_hidden() and requests["accept"] == []
        dialog.locator("#caAcceptCancel").click()
        assert dialog.is_hidden() and requests["accept"] == []
        # Editing in the dialog changes the collection's comment and its preview.
        first.locator(".ca-accept").click()
        dialog.locator("#caAcceptEdit").click()
        dialog.locator("#caComment").fill("Cheers {submitter}")
        page.wait_for_function("() => document.getElementById('caAcceptPreview').textContent === 'Cheers {submitter}'")
        assert json.loads(page.evaluate("() => localStorage.getItem('civitaiCollectalyticsComment')")) == {str(FOCUS): "Cheers {submitter}"}
        page.wait_for_function("() => !document.getElementById('caAcceptConfirm').disabled")
        dialog.locator("#caAcceptConfirm").click()
        first.locator(".ca-review-done", has_text="Accepted · comment posted").wait_for()
        assert dialog.is_hidden()
        assert requests["accept"] == [{"collectionId": FOCUS, "collectionItemId": 9941, "template": "Cheers {submitter}"}], requests["accept"]
        assert page.locator("#caReviewNote").text_content().startswith("2 items waiting"), page.locator("#caReviewNote").text_content()
        # Nobody to mention: the dialog says so and will not post.
        unknown = page.locator("#caReview .ca-review-row").nth(1)
        unknown.locator(".ca-accept").click()
        dialog.locator("#caAcceptError:not(.hidden)").wait_for()
        assert "did not say who submitted" in dialog.locator("#caAcceptError").text_content()
        page.wait_for_timeout(300)
        assert dialog.locator("#caAcceptConfirm").is_disabled()
        dialog.locator("#caAcceptClose").click()
        # A creator's own submission is not thanked: it suggests the comment without thanks,
        # kept apart from the edited thanks comment.
        page.locator("#caReview .ca-review-row").nth(2).locator(".ca-accept").click()
        dialog.locator("#caAcceptPreview p[data-item='9940']").wait_for()
        assert dialog.locator("#caAcceptPreview").text_content() == CREATOR_COMMENT
        assert dialog.locator("#caAcceptTitle").text_content() == "Accept with a comment?"
        assert "mentioning" not in dialog.locator("#caAcceptSummary").text_content()
        dialog.locator("#caAcceptEdit").click()
        assert dialog.locator("#caComment").input_value() == CREATOR_COMMENT
        assert dialog.locator("#caCommentLabel").text_content() == "Comment for a creator’s own submission"
        # Resetting a self-submission's comment restores the one without thanks.
        dialog.locator("#caComment").fill("Edited")
        dialog.locator("#caCommentReset").click()
        assert dialog.locator("#caComment").input_value() == CREATOR_COMMENT
        page.wait_for_function("() => document.getElementById('caAcceptPreview').textContent === " + json.dumps(CREATOR_COMMENT))
        assert json.loads(page.evaluate("() => localStorage.getItem('civitaiCollectalyticsComment')")) == {str(FOCUS): "Cheers {submitter}"}
        # An empty comment accepts without one, and says so.
        dialog.locator("#caComment").fill("")
        page.wait_for_function("() => document.getElementById('caAcceptTitle').textContent === 'Accept without a comment?' && !document.getElementById('caAcceptConfirm').disabled")
        assert dialog.locator("#caAcceptPreview").text_content() == "No comment is posted."
        dialog.locator("#caAcceptConfirm").click()
        page.locator("#caReview .ca-review-row").nth(2).locator(".ca-review-done", has_text="Accepted").wait_for()
        assert requests["accept"][-1] == {"collectionId": FOCUS, "collectionItemId": 9940, "template": ""}, requests["accept"]
        assert page.locator("#caReview .ca-review-row").nth(1).locator(".ca-accept").text_content() == "Review item"
        page.locator("#caReview .ca-review-row").nth(1).locator(".ca-accept").click()
        dialog.locator("#caAcceptEdit").click()
        assert dialog.locator("#caComment").input_value() == "Cheers {submitter}"
        assert dialog.locator("#caCommentLabel").text_content() == "Comment for this collection"
        dialog.locator("#caCommentReset").click()
        assert dialog.locator("#caComment").input_value() == DEFAULT_COMMENT
        assert json.loads(page.evaluate("() => localStorage.getItem('civitaiCollectalyticsComment')")) == {f"{FOCUS}:creator": ""}
        dialog.locator("#caAcceptCancel").click()
        # The creator check opens on whoever was added last.
        assert page.locator("#caCreator").input_value() == ITEMS[0]["creator"]
        assert page.locator("#caCreatorReport .ca-dot").count() >= 1

        # Who added the items: every item in exactly one part, unknowns shown, not guessed.
        page.wait_for_function("() => !document.getElementById('caAddersMore').classList.contains('hidden')")
        # Batch after batch up to the round, drawing as it went: a placeholder, then progress.
        assert requests["adders"] == [{"id": [str(FOCUS)]}, {"id": [str(FOCUS)], "more": ["1"]}], requests["adders"]
        seen = page.evaluate("() => window.__addersSeen")
        assert seen["placeholder"] and any(note.startswith("Checking who added each item… 10 of 30") for note in seen["notes"]), seen
        assert page.locator("#caAddersProgress").is_hidden() and page.locator("#caAddersPanel").get_attribute("aria-busy") == "false"

        def category(row):
            if row["source"] != "other":
                return row["source"]
            return "recommended" if row["adderId"] == 77 else "self"
        CATEGORIES = ["owner", "collaborator", "recommended", "self", "unknown"]

        def share():
            return dict(page.eval_on_selector_all("#caAddersShare li", "items => items.map(item => [item.dataset.category, item.querySelector('strong').textContent])"))
        first = {name: sum(1 for row in ADDERS[:20] if category(row) == name) for name in CATEGORIES}
        assert share() == {**{key: str(value) for key, value in first.items() if value}, "unchecked": "10"}, share()
        assert "accepted" not in " ".join(texts(page, "#caAddersShare .ca-share-name")).lower()
        assert page.locator("#caAddersNote").text_content().startswith("20 of 30 items checked"), page.locator("#caAddersNote").text_content()
        # One short line under the heading says what "other accounts" can and cannot mean.
        caveat = page.locator("#caAddersCaveat").text_content()
        assert caveat == ("Items from other accounts are probably accepted submissions. Civitai doesn’t show "
                          "which items were reviewed, so this isn’t confirmed."), caveat
        caveat_box, heading_box = (page.locator(selector).bounding_box() for selector in ("#caAddersCaveat", "#caAddersPanel h3"))
        assert caveat_box["y"] - heading_box["y"] < 80, (caveat_box, heading_box)
        # The day chart above is split by the same categories as they arrive; blue also holds
        # what is not checked yet, and says so.
        days_legend = page.eval_on_selector_all("#caDaysLegend li", "items => items.map(item => [item.dataset.category, item.textContent])")
        assert days_legend[0] == ["owner", "Added by you, or not checked yet"], days_legend
        assert [entry[0] for entry in days_legend] == [name for name in CATEGORIES if first[name]], days_legend
        more = page.locator("#caAddersMore")
        assert more.is_visible() and more.text_content() == "Check 10 more"
        more.click()
        page.wait_for_function("() => document.getElementById('caAddersPanel').getAttribute('aria-busy') === 'false' && !document.querySelector('#caAddersShare li[data-category=unchecked]')")
        assert more.is_hidden()
        assert requests["adders"][2:] == [{"id": [str(FOCUS)], "more": ["1"]}], requests["adders"]
        everything = {name: sum(1 for row in ADDERS if category(row) == name) for name in CATEGORIES}
        assert share() == {key: str(value) for key, value in everything.items()}, share()
        assert page.locator("#caAddersPanel table, #caAddersPanel details, #caAddersStats, #caPeriods").count() == 0
        assert texts(page, "#caDaysLegend li") == ["Added by you", "Collaborators", "Others’ picks of someone else’s work",
                                                  "Self-submitted by the artist", "Adder not reported"], texts(page, "#caDaysLegend li")
        # Every day's parts stack from the baseline in that order; a mixed day says so on hover.
        stacks = page.eval_on_selector_all("#caDays .ca-bar", "bars => bars.map(bar => bar.dataset.category)")
        assert set(stacks) == set(CATEGORIES), stacks
        page.locator("#caDays .ca-hit").last.hover()
        lines = texts(page, "#caTooltip .ca-tooltip-part")
        assert lines and all(line.split(" ", 1)[0].isdigit() for line in lines), lines
        page.mouse.move(0, 0)
        # One palette: each category has the same colour in the share bar and the day chart.
        colours = page.evaluate("""names => names.map(name => [
            getComputedStyle(document.querySelector('#caAddersShare .ca-share-part.ca-cat-' + name)).backgroundColor,
            getComputedStyle(document.querySelector('#caDays .ca-bar.ca-cat-' + name)).fill])""", ["owner", "collaborator", "recommended", "self"])
        assert all(share_colour == fill for share_colour, fill in colours) and len({fill for _, fill in colours}) == 4, colours
        # Other accounts as a table: Account, a split bar, then Theirs and Others' with swatches.
        others = [row for row in ADDERS if row["source"] == "other"]
        assert texts(page, "#caSubmitters .ca-submitter-head .ca-split-part") == ["Theirs", "Others’", "Rejected"]
        assert page.locator("#caSubmitters .ca-submitter-head .ca-bar-name").text_content() == "Account"
        rows = page.eval_on_selector_all("#caSubmitters button.ca-submitter-row", """rows => rows.map(row => [
            row.querySelector('.ca-bar-name').textContent,
            [...row.querySelectorAll('.ca-split-track .ca-bar-fill')].map(fill => [...fill.classList].find(name => name.startsWith('ca-cat-')).slice(7)),
            [...row.querySelectorAll('.ca-split-part')].map(part => [part.dataset.category, part.textContent])])""")
        assert rows[0] == ["Friend", ["recommended", "rejected"], [["self", ""], ["recommended", "6"], ["rejected", "1"]]], rows[0]
        names_by_id = {person["id"]: person["name"] for person in PEOPLE}
        own_by_name = {}
        for row in others:
            if row["adderId"] != 77:
                own_by_name[names_by_id[row["adderId"]]] = own_by_name.get(names_by_id[row["adderId"]], 0) + 1
        # Composer0 also had one of their own rejected.
        assert {name: (fills, parts) for name, fills, parts in rows[1:]} == {
            name: (["self", "rejected"] if name == "Composer0" else ["self"],
                   [["self", str(count)], ["recommended", ""], ["rejected", "1" if name == "Composer0" else ""]])
            for name, count in own_by_name.items()}, rows
        # One line under the ranking: how many were rejected, the share of other accounts'
        # submissions accepted, and the rejections the per-account listing can't show. The
        # reasons are on each rejected item instead of a separate breakdown.
        assert requests["rejections"][0] == {"id": [str(FOCUS)]}, requests["rejections"]
        note = page.locator("#caSubmittersNote").text_content()
        others_accepted = len(others)
        assert note.endswith(f" 4 rejected; {others_accepted / (others_accepted + 3) * 100:.1f}% of submissions from other accounts were accepted. "
                             "1 rejected was added by you or a collaborator. 1 rejected has no known submitter. "
                             "Deleted rejections aren’t counted."), note
        assert page.locator("#caRejections, #caRejectionReasons").count() == 0
        # Rows choose whose items are listed beside the table, starting with the top account;
        # the profile link moved into that listing.
        detail = page.locator("#caSubmitter")
        assert detail.is_visible() and page.locator("#caSubmitters button.ca-submitter-row").first.get_attribute("aria-pressed") == "true"
        assert detail.locator(".ca-creator-head a").get_attribute("href") == "https://civitai.red/user/Friend"
        assert detail.locator(".ca-creator-head span").text_content() == "6 accepted · 1 rejected · 86% accepted"
        assert texts(page, "#caSubmitter .ca-submitter-section") == ["Accepted · 6", "Rejected · 1"]
        sections = page.eval_on_selector_all("#caSubmitter .ca-thumbs", "grids => grids.map(grid => grid.querySelectorAll('.ca-thumb').length)")
        assert sections == [6, 1], sections
        assert page.locator("#caSubmitter .ca-thumb-mark.ca-cat-recommended").count() == 6
        assert page.locator("#caSubmitter .ca-thumb-rejected .ca-thumb-caption").text_content() == "Duplicate"
        assert page.locator("#caSubmitter .ca-thumb-rejected").get_attribute("href") == "https://civitai.red/images/7800"
        # 2:1 beside the table on a wide window.
        layout = page.evaluate("""() => ['.ca-submitters-main', '#caSubmitter'].map(selector => {
            const box = document.querySelector(selector).getBoundingClientRect(); return [Math.round(box.left), Math.round(box.width), Math.round(box.top)]; })""")
        assert layout[1][0] > layout[0][0] + layout[0][1] and 1.7 < layout[0][1] / layout[1][1] < 2.3, layout
        # Choosing another account lists theirs instead, without leaving the app.
        page.locator("#caSubmitters button.ca-submitter-row", has_text="Composer0").click()
        page.wait_for_function("() => document.querySelector('#caSubmitter .ca-creator-head a')?.textContent === 'Composer0 ↗'")
        assert len(context.pages) == 1
        assert page.locator("#caSubmitters button.ca-submitter-row[aria-pressed=true] .ca-bar-name").text_content() == "Composer0"
        assert page.locator("#caSubmitter .ca-thumb-mark.ca-cat-self").count() == 2
        # The chosen row keeps its colours.
        assert page.evaluate("""() => { const row = document.querySelector('#caSubmitters button.ca-submitter-row[aria-pressed=true]');
            return getComputedStyle(row.querySelector('.ca-bar-fill.ca-cat-self')).backgroundColor ===
                   getComputedStyle(row.querySelector('.ca-swatch.ca-cat-self')).backgroundColor; }""")
        assert page.locator("#caSubmitter .ca-thumb-rejected .ca-thumb-caption").text_content() == "Off topic"
        # One swatch per count shown: each account's accepted part, plus Friend's and Composer0's rejection.
        assert page.locator("#caSubmitters .ca-split-part .ca-swatch").count() == len(rows) + 2
        # Text stays in the text colour on the panel; only the swatches and bars carry the split.
        assert page.evaluate("() => [...document.querySelectorAll('#caSubmitters .ca-split-part')].every(part => getComputedStyle(part).backgroundColor === 'rgba(0, 0, 0, 0)')")
        page.locator("#caAddersPanel").screenshot(path=str(test_safety.REPORTS / "collectalytics-adders.png"))
        page.locator(".ca-days-panel").screenshot(path=str(test_safety.REPORTS / "collectalytics-days-split.png"))

        # One bar per day with additions; empty days are kept as gaps, not dropped.
        days = page.evaluate("() => document.querySelectorAll('#caDays .ca-hit').length")
        # Days with additions, however many parts each one's bar is split into.
        bars = page.evaluate("() => [...document.querySelectorAll('#caDays .ca-hit')].filter(hit => !hit.getAttribute('aria-label').endsWith(': 0')).length")
        added_days = {datetime.fromisoformat(row["addedAt"].replace("Z", "+00:00")).astimezone(
            timezone(timedelta(hours=1))).date() for row in ITEMS}
        assert bars <= len(added_days) and days >= bars and days >= 20, (days, bars)
        page.locator("#caDays .ca-hit").last.hover()
        assert page.locator("#caTooltip").is_visible() and "item" in page.locator("#caTooltip").text_content()
        page.locator("#caDays .ca-hit").last.click()
        page.locator("#caDayItems:not(.hidden)").wait_for()
        assert page.locator("#caDayItems .ca-thumb").count() >= 1
        page.locator("#caBucket button[data-bucket=week]").click()
        page.wait_for_function("() => document.querySelectorAll('#caDays .ca-hit').length <= 5")
        assert page.locator("#caDayItems").is_hidden()

        # The newest addition is first, with how long before it the same creator went in.
        recent = page.locator("#caRecent .ca-recent-row")
        assert recent.count() == 15
        assert recent.first.locator(".ca-creator-link").text_content() == ITEMS[0]["creator"]
        notes = texts(page, "#caRecent .ca-recent-note")
        assert any(note.startswith("Previous from them") for note in notes), notes
        # Every note stays in its row; a shared class name once pulled some out of the list.
        assert page.evaluate("""() => {
            const list = document.getElementById('caRecent').getBoundingClientRect();
            return [...document.querySelectorAll('#caRecent .ca-recent-note')].every(note => {
                const box = note.getBoundingClientRect();
                return box.left >= list.left && box.right <= list.right + 1 && box.top >= list.top && box.bottom <= list.bottom + 1;
            });
        }"""), "a recent-addition note escaped its row"
        assert page.locator("#caRecent .ca-recent-note.soon").count() >= 1
        # A hidden still is a placeholder, not an image.
        assert page.locator(".ca-thumb.missing .ca-thumb-note", has_text="Hidden by your filters").count() >= 1

        # The creator check: the most collected creator, their additions and the timeline.
        page.locator("#caCreator").fill("composer0")
        page.locator("#caCreatorReport .ca-creator-head").wait_for()
        mine = [row for row in ITEMS if row["creator"] == "Composer0"]
        head = page.locator("#caCreatorReport .ca-creator-head").text_content()
        assert head.startswith("Composer0") and f"{len(mine)} items" in head and "#1 of" in head, head
        assert page.locator("#caCreatorReport .ca-verdict").text_content().startswith("Last added")
        assert page.locator("#caCreatorReport .ca-dot").count() == len(mine)
        assert page.locator("#caCreatorReport .ca-tick-mark").count() == len(ITEMS)
        assert page.locator("#caCreatorReport .ca-thumb").count() == len(mine)
        assert page.locator("#caCreatorBars .ca-bar-row.selected .ca-bar-name").text_content() == "Composer0"
        page.locator("#caCreator").fill("Nobody here")
        assert "Nothing from" in page.locator("#caCreatorReport").text_content()

        # A still opens in the app's own detail dialog, read through this tab's route.
        page.locator("#caCreator").fill("Composer0")
        page.locator("#caCreatorReport .ca-thumb").first.click()
        page.wait_for_function("() => document.getElementById('details').open && document.getElementById('detailPrompt').textContent === 'a guitar solo'")
        assert requests["image"][-1]["id"] == [str(mine[0]["itemId"])], requests["image"]
        assert page.locator("#detailCreator").text_content() == "@Composer0"
        assert len(context.pages) == 1, "the click must not open Civitai"
        page.locator("#close").click()
        page.wait_for_function("() => !document.getElementById('details').open")

        # Wide windows: the recent list down the left third; the creator check and the
        # creator bars stacked in the other two thirds; the snippet across the bottom.
        boxes = page.evaluate("""() => Object.fromEntries(['.ca-recent-panel', '.ca-creator-panel', '.ca-bars-panel', '.ca-snippet-panel', '.ca-days-panel']
            .map(selector => { const box = document.querySelector(selector).getBoundingClientRect(); return [selector, [Math.round(box.top), Math.round(box.left), Math.round(box.width)]]; }))""")
        recent, creator, bars, snippet, days = (boxes[key] for key in ('.ca-recent-panel', '.ca-creator-panel', '.ca-bars-panel', '.ca-snippet-panel', '.ca-days-panel'))
        assert recent[0] == creator[0] and creator[2] > 1.8 * recent[2], boxes
        assert bars[1] == creator[1] and bars[0] > creator[0], boxes
        gap = page.evaluate("() => document.querySelector('.ca-bars-panel').getBoundingClientRect().top - document.querySelector('.ca-creator-panel').getBoundingClientRect().bottom")
        assert 0 < gap <= 20, f"the creator bars should follow the creator check directly, not {gap}px below"
        assert snippet[2] == days[2], boxes
        # Who added the items sits low, full width, under the creators and above the snippet.
        order = page.evaluate("""() => ['.ca-bars-panel', '.ca-recent-panel', '.ca-adders-panel', '.ca-snippet-panel']
            .map(selector => { const box = document.querySelector(selector).getBoundingClientRect(); return [Math.round(box.top), Math.round(box.bottom), Math.round(box.width)]; })""")
        assert order[2][0] > max(order[0][1], order[1][1]) and order[2][1] < order[3][0] and order[2][2] == days[2], order
        review_box = page.evaluate("() => { const box = document.querySelector('.ca-review-panel').getBoundingClientRect(); return [Math.round(box.top), Math.round(box.width)]; }")
        assert review_box[1] == days[2] and review_box[0] < days[0], (review_box, days)

        # Bars, most collected first; choosing one opens it in the creator check.
        names = texts(page, "#caCreatorBars .ca-bar-name")
        assert names[0] == "Composer0" and len(names) == CREATORS, names
        page.locator("#caCreatorBars .ca-bar-row").nth(1).click()
        assert page.locator("#caCreator").input_value() == names[1]

        # The snippet: the user's own example, rendered and as markup.
        # The name is the brand: linked exactly as written, with "collection" after it.
        expected = (f'<h2>The <a href="https://civitai.red/collections/{FOCUS}">Music Focus 🎸</a> collection</h2>'
                    f'<p><strong>{CREATORS}</strong> unique creators 🎶<br><strong>30</strong> videos collected<br>'
                    '<strong>30</strong> followers</p>')
        assert page.locator("#caSource").text_content() == expected, page.locator("#caSource").text_content()
        assert page.locator("#caPreview h2 a").get_attribute("href") == f"https://civitai.red/collections/{FOCUS}"
        assert texts(page, "#caPreview strong") == [str(CREATORS), "30", "30"]
        page.locator("#caCopyRich").click()
        page.wait_for_function("() => document.getElementById('caCopyStatus').textContent.startsWith('Copied')")
        clipboard = page.evaluate("""async () => {
            const [entry] = await navigator.clipboard.read();
            return { html: await (await entry.getType('text/html')).text(),
                     text: await (await entry.getType('text/plain')).text() };
        }""")
        assert expected in clipboard["html"], clipboard
        assert clipboard["text"] == f"The Music Focus 🎸 collection\n{CREATORS} unique creators 🎶\n30 videos collected\n30 followers", clipboard
        page.locator("#caCopySource").click()
        page.wait_for_function("() => document.getElementById('caCopyStatus').textContent === 'HTML copied.'")
        assert page.evaluate("() => navigator.clipboard.readText()") == expected

        # Typed text is escaped, never markup; edits are kept for this collection only.
        page.locator("#caTitle").fill("<b>Our</b> [picks & <i>jams</i>] {items}!")
        page.locator("#caHeading").select_option("p")
        source = page.locator("#caSource").text_content()
        assert source.startswith('<p><strong>&lt;b&gt;Our&lt;/b&gt; <a href="https://civitai.red/collections/17980935">picks &amp; &lt;i&gt;jams&lt;/i&gt;</a> 30!</strong></p>'), source
        assert page.locator("#caPreview b, #caPreview i").count() == 0
        # {duration} becomes the summed video length, bold.
        page.locator("#caLines").fill("{duration} of video content")
        assert page.locator("#caSource").text_content().endswith("<p><strong>28m 42s</strong> of video content</p>"), page.locator("#caSource").text_content()
        # The same goes for the lines: only the placeholders become markup.
        page.locator("#caLines").fill('<em id="injected">Literal</em> {items} & more')
        assert page.locator("#caPreview em, #injected").count() == 0
        assert '<br>' not in page.locator("#caSource").text_content().split('</p><p>')[-1]
        assert page.locator("#caSource").text_content().endswith(
            '<p>&lt;em id=&quot;injected&quot;&gt;Literal&lt;/em&gt; <strong>30</strong> &amp; more</p>'), page.locator("#caSource").text_content()
        # While another collection loads, the editor is locked so nothing is saved under it.
        locked = page.evaluate("""() => {
            const select = document.getElementById('caCollection');
            select.value = '%d';
            select.dispatchEvent(new Event('change'));
            return ['caTitle', 'caLines', 'caHeading', 'caCopyRich'].every(id => document.getElementById(id).disabled);
        }""" % FOLLOWED)
        assert locked, "the snippet editor stayed editable during a collection change"

        # A followed collection without a follower count says so in the snippet.
        page.wait_for_function("() => document.querySelectorAll('#caStats .ca-stat').length && document.getElementById('caOpen').textContent.includes('Museum')")
        assert page.locator("#caOwner").text_content() == "By Curator"
        # Someone else's collection has no queue here, and none is read. Who added what is
        # shown for it too, with blue as its owner by name.
        assert page.locator("#caReviewPanel").is_hidden()
        page.locator("#caAddersShare li").first.wait_for()
        assert requests["adders"][-1]["id"] == [str(FOLLOWED)], requests["adders"]
        assert page.locator("#caAddersPanel").is_visible()
        followed_share = page.eval_on_selector_all("#caAddersShare li", "items => items.map(item => [item.dataset.category, item.querySelector('.ca-share-name').textContent, item.querySelector('strong').textContent])")
        assert followed_share == [["owner", "Added by Curator", "1"], ["recommended", "Others’ picks of someone else’s work", "1"],
                                  ["self", "Self-submitted by the artist", "1"]], followed_share
        page.wait_for_function("() => document.querySelector('#caDaysLegend li')?.textContent === 'Added by Curator'")
        # One item each, so by name.
        assert texts(page, "#caSubmitters button.ca-submitter-row .ca-bar-name") == sorted(["Friend", ITEMS[2]["creator"]]), texts(page, "#caSubmitters .ca-bar-name")
        # Civitai lists rejections only to the owner and managers: none here, and no column.
        assert "rejected" not in page.locator("#caSubmittersNote").text_content()
        assert texts(page, "#caSubmitters .ca-submitter-head .ca-split-part") == ["Theirs", "Others’"]
        # Where Civitai tells this account nothing, the panel says so and the chart stays blue.
        followed_state["available"] = False
        page.locator("#caRefresh").click()
        page.wait_for_function("() => document.getElementById('caAddersNote').textContent.startsWith('Civitai doesn’t tell your account')")
        assert page.locator("#caAddersShare li").count() == 0 and page.locator("#caAddersParts").is_hidden()
        assert page.locator("#caDaysLegend").is_hidden() and page.locator("#caDays .ca-bar[data-category]").count() == 0
        followed_state["available"] = True
        assert all(query["id"] == [str(FOCUS)] for query in requests["review"]), requests["review"]
        assert texts(page, "#caStats .ca-stat strong")[2] == "—"
        assert page.locator("#caFollowersNote").is_visible()
        assert "<strong>?</strong> followers" in page.locator("#caSource").text_content()
        assert page.locator("#caTitle").input_value() == "The [Museum] collection"

        assert not page.locator("#caTitle").is_disabled()
        # Music Focus's edits were not saved under Museum.
        assert "injected" not in page.evaluate("() => JSON.stringify(JSON.parse(localStorage.getItem('civitaiCollectalyticsSnippet'))['%d'] || {})" % FOLLOWED)

        # Filters changed while the tab is hidden: the report is reread on return.
        before = len(requests["collection"])
        page.locator("#tabGallery").click()
        page.evaluate("() => window.dispatchEvent(new Event('community-controls-changed'))")
        assert len(requests["collection"]) == before, "a hidden tab must not read"
        page.locator("#tabCollectalytics").click()
        page.wait_for_function("count => document.querySelectorAll('#caBody:not(.hidden)').length", arg=1)
        assert len(requests["collection"]) == before + 1, requests["collection"]

        # A reload restores the tab, the collection and the edited snippet.
        page.locator("#caCollection").select_option(str(FOCUS))
        page.wait_for_function("() => document.getElementById('caOpen').textContent.includes('Music Focus')")
        page.locator("#caCreator").fill("Composer0")
        page.screenshot(path=str(test_safety.REPORTS / "collectalytics-desktop.png"), full_page=True)
        page.reload(wait_until="networkidle")
        page.wait_for_function("() => document.getElementById('tabCollectalytics').getAttribute('aria-pressed') === 'true'")
        page.wait_for_function("() => document.getElementById('caOpen').textContent.includes('Music Focus')")
        assert page.locator("#caHeading").input_value() == "p"
        # Only edited fields are kept, so the default title still follows the name.
        page.locator("#caSnippetReset").click()
        page.locator("#caHeading").select_option("h3")
        kept = page.evaluate("() => JSON.parse(localStorage.getItem('civitaiCollectalyticsSnippet'))['%d']" % FOCUS)
        assert kept == {"heading": "h3"}, kept
        page.locator("#caSnippetReset").click()
        assert page.locator("#caSource").text_content() == expected

        # All six tabs still share one row in narrow desktop windows.
        for width in (701, 800, 899, 900, 1000, 1099, 1100):
            page.set_viewport_size({"width": width, "height": 800})
            page.wait_for_timeout(100)
            tops = page.eval_on_selector_all(".view-tabs > button", "buttons => buttons.map(button => Math.round(button.getBoundingClientRect().top))")
            assert len(set(tops[:6])) == 1, (width, tops)
        page.set_viewport_size({"width": 420, "height": 860})
        page.wait_for_timeout(200)
        overflow = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 0, overflow
        # The chart is redrawn for the narrow frame rather than kept at desktop width.
        page.wait_for_function("() => { const svg = document.getElementById('caDays'); return Number(svg.getAttribute('width')) <= svg.parentElement.clientWidth + 1 || document.querySelectorAll('#caDays .ca-hit').length > 12; }")
        page.screenshot(path=str(test_safety.REPORTS / "collectalytics-mobile.png"), full_page=True)

        # The last opened collection is remembered in a new window, not just this one.
        page.set_viewport_size({"width": 1440, "height": 900})
        page.locator("#caCollection").select_option(str(FOLLOWED))
        page.wait_for_function("() => document.getElementById('caOpen').textContent.includes('Museum')")
        second = context.new_page()
        install_fixture(second, base_url)
        second.route("**/*", routes)
        before = len(requests["collection"])
        second.goto(base_url, wait_until="networkidle")
        second.locator("#tabCollectalytics").click()
        second.wait_for_function("() => document.getElementById('caOpen').textContent.includes('Museum')")
        assert requests["collection"][before]["id"] == [str(FOLLOWED)], requests["collection"][before:]
        assert second.locator("#caCollection").input_value() == str(FOLLOWED)
        second.close()

        # Signing out leaves no collection data on screen.
        page.set_viewport_size({"width": 1440, "height": 900})
        page.locator("#disconnect").click()
        page.locator("#welcome:not(.hidden)").wait_for()
        assert page.locator("#collectalytics").is_hidden()
        assert errors == [], errors
        browser.close()
finally:
    server.shutdown()
print("collectalytics_browser passed")

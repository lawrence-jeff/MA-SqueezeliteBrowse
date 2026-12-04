"""
End-to-end test cases and media discovery.

Each case drives the player the way the device does (the same JSON-RPC requests), then checks
the server state, the artwork the client would fetch, the client log (popups arrived, no Lua
errors) and the server log. Cases are registered with @case and run by run.py.
"""

from __future__ import annotations

import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness import FAIL, Check, Ctx, Rpc, check_icon, say, wait_until  # noqa: F401

MENU_ROWS = [
    "Play Now (keep queue)",
    "Play Next (keep queue)",
    "Add to the queue",
    "Play Now (replace queue)",
    "Play Next (replace queue)",
]


@dataclass
class CaseDef:
    case_id: str
    title: str
    covers: str
    needs: tuple[str, ...]
    fn: Callable[[Ctx], None]


CASES: list[CaseDef] = []


def case(case_id: str, title: str, covers: str, needs: tuple[str, ...] = ()) -> Callable:
    def register(fn: Callable[[Ctx], None]) -> Callable[[Ctx], None]:
        CASES.append(CaseDef(case_id, title, covers, needs, fn))
        return fn

    return register


# ---------------------------------------------------------------------------------------
# Media discovery: one real item of each type, found through the browse calls
# ---------------------------------------------------------------------------------------


def _first_line(text: str) -> str:
    return (text or "").splitlines()[0] if text else ""


def _rows(rpc: Rpc, mode: str, quantity: int = 40, **tags: Any) -> list[dict[str, Any]]:
    """The rows of a browse list, without the items shown as (offline): they cannot be played."""
    rows = rpc.browse(mode, 0, quantity, **tags).get("item_loop", [])
    return [row for row in rows if not row.get("unavailable")]


def _pick(rows: list[dict[str, Any]], needle: str | None, key: str) -> list[dict[str, Any]]:
    """Rows that carry `key`, preferred ones (name contains needle) first."""
    usable = [r for r in rows if (r.get("commonParams") or {}).get(key) is not None]
    if needle:
        usable.sort(key=lambda r: needle.lower() not in (r.get("text") or "").lower())
    return usable


def _item(row: dict[str, Any], key: str) -> dict[str, Any]:
    return {"name": _first_line(row.get("text", "")), "params": {key: row["commonParams"][key]}}


def discover(rpc: Rpc, prefer: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Pick one item of each media type from the library."""
    media: dict[str, dict[str, Any]] = {}

    tracks = _pick(_rows(rpc, "tracks"), prefer.get("track"), "track_id")
    if tracks:
        media["track"] = _item(tracks[0], "track_id")
    if len(tracks) > 1:
        media["track2"] = _item(tracks[1], "track_id")

    for row in _pick(_rows(rpc, "albums", 40), prefer.get("album"), "album_id"):
        album_id = row["commonParams"]["album_id"]
        names = [
            _first_line(t.get("text", ""))
            for t in _rows(rpc, "tracks", 100, album_id=album_id)
            if t.get("text")
        ]
        if len(names) >= 2 and "album" not in media:
            media["album"] = {**_item(row, "album_id"), "tracks": names, "count": len(names)}
        if len(names) >= 4:
            media["album_big"] = {**_item(row, "album_id"), "tracks": names, "count": len(names)}
            break

    artists = _pick(_rows(rpc, "artists"), prefer.get("artist"), "artist_id")
    if artists:
        media["artist"] = _item(artists[0], "artist_id")

    radios = _pick(_rows(rpc, "radio", 60), prefer.get("radio"), "uri")
    for i, row in enumerate(radios[:3]):
        media["radio" if i == 0 else f"radio{i + 1}"] = _item(row, "uri")

    books = _pick(_rows(rpc, "audiobooks"), prefer.get("audiobook"), "uri")
    if books:
        media["audiobook"] = _item(books[0], "uri")

    for row in _pick(_rows(rpc, "podcasts"), prefer.get("podcast"), "podcast_id"):
        episodes = _pick(
            _rows(rpc, "tracks", 5, podcast_id=row["commonParams"]["podcast_id"]), None, "uri"
        )
        if episodes:
            media["podcast_episode"] = _item(episodes[0], "uri")
            break

    for row in _pick(_rows(rpc, "playlists"), prefer.get("playlist"), "playlist_id"):
        entries = _pick(
            _rows(rpc, "tracks", 5, playlist_id=row["commonParams"]["playlist_id"]), None, "uri"
        )
        if entries:
            media["playlist_track"] = _item(entries[0], "uri")
            break

    return media


# ---------------------------------------------------------------------------------------
# Playback cases: push one item of each media type and verify it
# ---------------------------------------------------------------------------------------


def _idle_add(ctx: Ctx, key: str) -> None:
    """A single tap on an idle queue: the item is added and starts playing."""
    item = ctx.media[key]
    marker = ctx.begin()
    ctx.rpc.play_control(cmd="add", **item["params"])
    ctx.verify_playing(item["name"])
    ctx.verify_queue(length=1, current=0)
    ctx.verify_clean(marker, expect_popup=True)


@case("E2E-01", "Track: a single tap on an idle queue plays it", "Single press > Tracks", ("track",))
def track_idle(ctx: Ctx) -> None:
    _idle_add(ctx, "track")


@case(
    "E2E-02",
    "Track: a single tap while playing adds to the end",
    "Single press > Tracks (queue state: playing)",
    ("track", "track2"),
)
def track_while_playing(ctx: Ctx) -> None:
    first, second = ctx.media["track"], ctx.media["track2"]
    ctx.rpc.play_control(cmd="add", **first["params"])
    ctx.verify_playing(first["name"], progress=False)
    marker = ctx.begin()
    ctx.rpc.play_control(cmd="add", **second["params"])
    time.sleep(1.5)
    rows = ctx.verify_queue(length=2, current=0)
    ctx.check("first track still playing", ctx.rpc.status().get("mode") == "play")
    ctx.check(
        "new track is last",
        len(rows) == 2 and second["name"].lower() in rows[1]["text"].lower(),
        rows[1]["text"].splitlines()[0] if len(rows) > 1 else "(missing)",
    )
    ctx.verify_clean(marker, expect_popup=True)


@case(
    "E2E-03",
    "Album: Play Album from here on the second track queues the album and starts there",
    "Single press > Album tracks > Play Album from here",
    ("album",),
)
def album_play_all(ctx: Ctx) -> None:
    album = ctx.media["album"]
    marker = ctx.begin()
    ctx.rpc.play_control(cmd="load", sort="albumtrack", play_index=1, **album["params"])
    ctx.verify_playing(album["tracks"][1], current=1)
    ctx.verify_queue(length=album["count"], current=1)
    ctx.verify_clean(marker, expect_popup=True)


@case("E2E-04", "Radio: a single tap on an idle queue plays the station", "Single press > Radio", ("radio",))
def radio_idle(ctx: Ctx) -> None:
    _idle_add(ctx, "radio")


@case(
    "E2E-05",
    "Radio: a single tap while a track plays queues the station behind it",
    "Single press > Radio (queue state: playing)",
    ("track", "radio"),
)
def radio_while_playing(ctx: Ctx) -> None:
    track, radio = ctx.media["track"], ctx.media["radio"]
    ctx.rpc.play_control(cmd="add", **track["params"])
    ctx.verify_playing(track["name"], progress=False)
    marker = ctx.begin()
    ctx.rpc.play_control(cmd="add", **radio["params"])
    time.sleep(1.5)
    rows = ctx.verify_queue(length=2, current=0)
    ctx.check(
        "station is last and named",
        len(rows) == 2 and radio["name"].lower() in rows[1]["text"].lower(),
        rows[1]["text"].splitlines()[0] if len(rows) > 1 else "(missing)",
    )
    ctx.verify_clean(marker, expect_popup=True)


@case(
    "E2E-06",
    "Radio: three taps in a row start the first and queue the rest",
    "Single press > Radio x3",
    ("radio", "radio2", "radio3"),
)
def radio_three(ctx: Ctx) -> None:
    marker = ctx.begin()
    for key in ("radio", "radio2", "radio3"):
        ctx.rpc.play_control(cmd="add", **ctx.media[key]["params"])
        time.sleep(1.0)
    ctx.verify_playing(ctx.media["radio"]["name"], progress=False)
    ctx.verify_queue(length=3, current=0)
    ctx.verify_clean(marker, expect_popup=True)


@case(
    "E2E-07",
    "Podcast episode: a single tap plays it, with a popup and art",
    "Single press > Podcast episodes",
    ("podcast_episode",),
)
def podcast_idle(ctx: Ctx) -> None:
    _idle_add(ctx, "podcast_episode")


@case("E2E-08", "Audiobook: a single tap plays it, with a popup and art", "Single press > Audiobooks", ("audiobook",))
def audiobook_idle(ctx: Ctx) -> None:
    _idle_add(ctx, "audiobook")


@case(
    "E2E-09",
    "Playlist track: a single tap plays it",
    "Single press > Playlist tracks",
    ("playlist_track",),
)
def playlist_idle(ctx: Ctx) -> None:
    _idle_add(ctx, "playlist_track")


@case("E2E-10", "Artist: Add to the queue loads their tracks and plays", "Long press > Artists", ("artist",))
def artist_add(ctx: Ctx) -> None:
    artist = ctx.media["artist"]
    marker = ctx.begin()
    ctx.rpc.play_control(cmd="add", **artist["params"])
    ctx.verify_playing()
    _, size, _ = ctx.rpc.queue()
    ctx.check("artist tracks queued", size >= 1, f"{size} track(s)")
    ctx.verify_queue()
    ctx.verify_clean(marker, expect_popup=True)


# ---------------------------------------------------------------------------------------
# Menu and queue-management cases
# ---------------------------------------------------------------------------------------


@case(
    "E2E-11",
    "Long-press menus for a track, an album and an artist have the five MA rows",
    "Long press > Tracks, Albums, Artists",
    ("track", "album", "artist"),
)
def long_press_menus(ctx: Ctx) -> None:
    ctx.check("track menu", ctx.rpc.info_menu("trackinfo", **ctx.media["track"]["params"]) == MENU_ROWS)
    ctx.check("album menu", ctx.rpc.info_menu("albuminfo", **ctx.media["album"]["params"]) == MENU_ROWS)
    ctx.check("artist menu", ctx.rpc.info_menu("artistinfo", **ctx.media["artist"]["params"]) == MENU_ROWS)
    if "radio" in ctx.media:
        ctx.check("radio menu", ctx.rpc.info_menu("trackinfo", **ctx.media["radio"]["params"]) == MENU_ROWS)


@case(
    "E2E-12",
    "One-track queue: the track menu is not blank and Delete item clears the queue",
    "Queue view > one-track queue",
    ("track",),
)
def one_track_queue(ctx: Ctx) -> None:
    item = ctx.media["track"]
    ctx.rpc.play_control(cmd="add", **item["params"])
    ctx.verify_playing(item["name"], progress=False)
    rows = ctx.rpc.context_menu(0).get("item_loop", [])
    texts = [r.get("text") for r in rows]
    ctx.check("menu is not blank", bool(rows), str(texts))
    ctx.check("Delete item is offered", "Delete item" in texts, str(texts))
    delete = next((r for r in rows if r.get("text") == "Delete item"), None)
    if delete is None:
        return
    marker = ctx.begin()
    ctx.rpc.call(*delete["actions"]["go"]["cmd"])
    cleared = wait_until(
        lambda: ctx.rpc.status().get("mode") != "play"
        and int(ctx.rpc.status().get("playlist_tracks", 0)) == 0,
        timeout=15,
    )
    ctx.check("queue cleared and playback stopped", cleared)
    ctx.verify_clean(marker, expect_popup=False)


@case(
    "E2E-13",
    "Queue menus by row position, Move to End and Delete item",
    "Queue view > long press rows",
    ("album_big",),
)
def queue_menus(ctx: Ctx) -> None:
    album = ctx.media["album_big"]
    count = album["count"]
    ctx.rpc.play_control(cmd="load", sort="albumtrack", play_index=0, **album["params"])
    ctx.verify_playing(progress=False)
    ctx.verify_queue(length=count, current=0, icons=False)

    def texts(index: int) -> list[str]:
        return [r.get("text", "") for r in ctx.rpc.context_menu(index).get("item_loop", [])]

    playing = ctx.rpc.context_menu(0).get("item_loop", [])
    ctx.check("playing row has no actions", all("actions" not in r for r in playing) and bool(playing))
    nxt = texts(1)
    ctx.check("next row: Play Now first, no Play Next", nxt[:1] == ["Play Now"] and "Play Next" not in nxt, str(nxt))
    ctx.check(
        "next row: Move to End and Delete offered",
        {"Move to End", "Delete item"} <= set(nxt),
        str(nxt),
        warn=True,  # hidden once the player has buffered the next track for gapless playback
    )
    ctx.check("middle row", texts(2) == ["Play Now", "Play Next", "Move to End", "Delete item"], str(texts(2)))
    ctx.check("last row", texts(count - 1) == ["Play Now", "Play Next", "Delete item"], str(texts(count - 1)))

    before = [_first_line(r["text"]) for r in ctx.rpc.queue()[0]]
    move = next((r for r in ctx.rpc.context_menu(2).get("item_loop", []) if r.get("text") == "Move to End"), None)
    if move:
        ctx.rpc.call(*move["actions"]["go"]["cmd"])
        time.sleep(1.5)
        after = [_first_line(r["text"]) for r in ctx.rpc.queue()[0]]
        expected = before[:2] + before[3:] + [before[2]]
        ctx.check("Move to End reorders the queue", after == expected, f"{after[-2:]} vs {expected[-2:]}")
    last = next(
        (r for r in ctx.rpc.context_menu(count - 1).get("item_loop", []) if r.get("text") == "Delete item"),
        None,
    )
    if last:
        ctx.rpc.call(*last["actions"]["go"]["cmd"])
        time.sleep(1.5)
        ctx.verify_queue(length=count - 1, icons=False)


# ---------------------------------------------------------------------------------------
# Browse and menu cases (no playback)
# ---------------------------------------------------------------------------------------


@case("E2E-14", "Every browse list returns rows with loadable icons", "Browse listings")
def browse_lists(ctx: Ctx) -> None:
    for mode in ("artists", "albums", "tracks", "playlists", "audiobooks", "podcasts", "radio"):
        result = ctx.rpc.browse(mode, 0, 8)
        rows = result.get("item_loop", [])
        if not result.get("count"):
            ctx.skip(mode, "empty in this library")
            continue
        ctx.check(f"{mode}: rows returned", bool(rows), f"count {result.get('count')}")
        for row in [r for r in rows if r.get("icon")][:4]:
            ctx.add(check_icon(ctx.rpc.base_url, row["icon"]), prefix=f"{mode}: ")


@case("E2E-34", "Every list reports as many rows as it sends, so a device can scroll to the last one", "Browse listings > counts")
def browse_list_counts(ctx: Ctx) -> None:
    """A device sizes its list from the count and waits for every row it was promised: a count above the rows that
    arrive (Music Assistant counts some items its listing leaves out) leaves it stuck on the last row it has."""
    page = 40
    for mode in ("artists", "albums", "tracks", "playlists", "audiobooks", "podcasts", "radio"):
        received = 0
        reported = 0
        while True:
            result = ctx.rpc.browse(mode, received, page)
            rows = result.get("item_loop", [])
            reported = int(result.get("count") or 0)
            received += len(rows)
            if len(rows) < page:
                break
        if not received and not reported:
            ctx.skip(mode, "empty in this library")
            continue
        ctx.check(f"{mode}: the count equals the rows sent", reported == received, f"count {reported}, {received} rows received")


@case("E2E-15", "Favorites lists All Favorites and one entry per type, with icons", "Favorites")
def favorites_menu(ctx: Ctx) -> None:
    rows = ctx.rpc.browse("favorites", 0, 40).get("item_loop", [])
    labels = [r.get("text") for r in rows]
    for needed in ("All Favorites", "Artists", "Albums", "Tracks", "Playlists", "Audiobooks", "Podcasts", "Radio"):
        ctx.check(f"category '{needed}'", needed in labels, str(labels))
    ctx.check("the presets are not listed here", not any("button" in str(r.get("actions", {}).get("go", {}).get("cmd", "")) for r in rows), str(labels))
    for row in rows[:10]:
        ctx.add(check_icon(ctx.rpc.base_url, row.get("icon")), prefix=f"'{row.get('text')}': ")


@case("E2E-16", "The home menu has Now Playing and My Music, with the presets in a Presets entry at its end", "Home & navigation")
def home_menu(ctx: Ctx) -> None:
    rows = ctx.rpc.call("menu", 0, 100).get("item_loop", [])
    by_id = {r.get("id"): r for r in rows}
    now_playing = by_id.get("appletNowPlaying")
    ctx.check("Now Playing entry present", now_playing is not None)
    ctx.check(
        "Now Playing opens the Now Playing screen",
        bool(now_playing) and now_playing.get("nextWindow") == "nowPlaying",
    )
    ctx.check("My Music present", "myMusic" in by_id)
    mine = [r for r in rows if r.get("node") == "myMusic" and r.get("id") != "myMusicPresets"]
    presets = [r for r in rows if str(r.get("id", "")).startswith("preset_")]
    if not presets:
        ctx.skip("presets", "none configured for this player")
        return
    node = by_id.get("myMusicPresets")
    ctx.check("a Presets entry in My Music", bool(node) and node.get("node") == "myMusic")
    ctx.check("presets are in the Presets entry", all(p.get("node") == "myMusicPresets" for p in presets))
    ctx.check(
        "the Presets entry lists after every other My Music entry",
        bool(node) and node.get("weight", 0) > max(m.get("weight", 0) for m in mine),
        f"Presets {node and node.get('weight')}, ours {sorted(m.get('weight', 0) for m in mine)[-3:]}",
    )
    for preset in presets:
        ctx.add(check_icon(ctx.rpc.base_url, preset.get("icon")), prefix=f"preset '{preset.get('text')}': ")


@case("E2E-17", "Keyboard navigation opens each My Music list", "Home & navigation > My Music")
def navigate_my_music(ctx: Ctx) -> None:
    if not ctx.require_ui():
        return
    if ctx.ui is None or ctx.server_log is None:
        ctx.skip("ui", "needs player_host in the config and the server log")
        return
    for label in ("Artists", "Albums", "Playlists", "Radio", "Favorites"):
        started = time.time()
        ctx.ui.open_my_music(label)
        requests = ctx.server_log.browse_requests(
            ctx.server_log.since(int(time.time() - started) + 3), ctx.rpc.player_id
        )
        ctx.check(f"{label}: the player requested that list", any(label.lower() in r for r in requests), str(requests))
        ctx.check_screen(f"list-{label.lower()}", present=(label,))
    ctx.ui.press("h")


FAVORITE_TYPES = {
    "artists": "artists",
    "albums": "albums",
    "tracks": "tracks",
    "playlists": "playlists",
    "audiobooks": "audiobooks",
    "podcasts": "podcasts",
    "radio": "radios",
}


@case("E2E-18", "Favorites of every type list what Music Assistant has favorited", "Favorites > each type")
def favorites_by_type(ctx: Ctx) -> None:
    if ctx.ma is None:
        ctx.skip("Music Assistant API", "set E2E_MA_TOKEN to compare against the server")
        return
    for mode, library_type in FAVORITE_TYPES.items():
        expected = [item["name"] for item in ctx.ma.favorites(library_type)]
        rows = ctx.rpc.browse(mode, 0, 200, favorite_only=1).get("item_loop", [])
        texts = [str(row.get("text", "")) for row in rows]
        if not expected:
            ctx.skip(mode, "no favorites of this type in Music Assistant")
            continue
        missing = [name for name in expected if not any(name in text for text in texts)]
        ctx.check(f"{mode}: every favorite is listed", not missing, f"missing {missing[:3]}; listed {texts[:5]}")
        ctx.check(f"{mode}: nothing extra is listed", len(texts) <= len(expected), f"{len(texts)} rows for {len(expected)} favorites")
        for row in rows[:3]:
            ctx.add(check_icon(ctx.rpc.base_url, row.get("icon")), prefix=f"{mode} '{str(row.get('text')).replace(chr(10), ' - ')}': ")


@case("E2E-19", "An empty queue offers no Play Now or Delete rows", "Queue > track info shortcut")
def empty_queue_menu(ctx: Ctx) -> None:
    ctx.rpc.clear()
    for index in (0, 1):
        rows = ctx.rpc.context_menu(index).get("item_loop", [])
        texts = [str(row.get("text", "")) for row in rows]
        actionable = [t for t in texts if t in ("Play Now", "Play Next", "Move to End", "Delete item")]
        ctx.check(f"row {index} of an empty queue has no actions", not actionable, str(texts))
        ctx.check(f"row {index} still shows something", bool(texts), "the menu would be an empty window")


@case("E2E-20", "Long press on the device shows the five MA rows for a track, album and artist", "Long press > menus")
def long_press_on_screen(ctx: Ctx) -> None:
    if not ctx.require_ui():
        return
    if ctx.ui is None:
        ctx.skip("ui", "needs player_host in the config")
        return
    for label in ("Tracks", "Albums", "Artists"):
        ctx.ui.open_my_music(label)
        ctx.ui.to_top()
        ctx.ui.long_press()
        time.sleep(2)
        ctx.check_screen(label.lower(), present=tuple(MENU_ROWS), absent=("Delete item", "Move to End"))
        ctx.check(f"{label}: the long press queued nothing", int(ctx.rpc.status().get("playlist_tracks", 0)) == 0)
        ctx.ui.home()


# -- E2E-21: build a queue with presses on the device, then skip around and manage it ------------------


def _queue_state(ctx: Ctx) -> tuple[list[str], int | None, str]:
    """The queue as Music Assistant holds it: item names in order, the current index and the state."""
    queue_id = ctx.rpc.player_id
    state = ctx.ma.call("player_queues/get", queue_id=queue_id)
    items = ctx.ma.call("player_queues/items", queue_id=queue_id, limit=100, offset=0) or []
    names = [(item.get("media_item") or {}).get("name") or item.get("name") for item in items]
    return names, state.get("current_index"), str(state.get("state"))


def _expect_queue(ctx: Ctx, label: str, expected: list[str], current: int | None = None) -> None:
    """Wait a few seconds for the queue to settle, then check its order (and the current index)."""
    deadline = time.time() + 12
    while True:
        names, index, state = _queue_state(ctx)
        if (names == expected and (current is None or index == current)) or time.time() > deadline:
            break
        time.sleep(1)
    ctx.check(f"{label}: queue order", names == expected, f"queue {names}, expected {expected}")
    if current is not None:
        ctx.check(f"{label}: current index {current}", index == current, f"index {index}, state {state}")


def _to_track(ctx: Ctx, grid_index: int, section: str = "Tracks") -> None:
    """Open a My Music grid (Tracks by default) and put the highlight on the item at this position."""
    ctx.ui.open_my_music(section)
    ctx.ui.to_top()
    if grid_index:
        ctx.ui.press(*["right"] * grid_index, settle=0.3)


def _tap_track(ctx: Ctx, grid_index: int, section: str = "Tracks", name: str = "") -> None:
    _to_track(ctx, grid_index, section)
    say(f"Tapping '{name or grid_index + 1}' (Enter)")
    ctx.ui.press("enter", settle=3.0)


def _long_press_track(
    ctx: Ctx, grid_index: int, label: str, choose: int, section: str = "Tracks", name: str = ""
) -> None:
    """Long press an item, check the menu, then pick the row at this position."""
    _to_track(ctx, grid_index, section)
    say(f"Long pressing '{name or grid_index + 1}', then choosing '{MENU_ROWS[choose]}'")
    ctx.ui.long_press()
    time.sleep(0.5)
    shot = ctx.snap(label)
    if choose:
        ctx.ui.press(*["down"] * choose, settle=0.3)
    ctx.ui.press("enter", settle=3.0)
    ctx.check_snap(shot, label, present=tuple(MENU_ROWS))  # read after choosing, so the menu is not kept waiting


def _open_queue(ctx: Ctx) -> None:
    ctx.ui.home()
    ctx.ui.press("]", settle=2.5)  # JiveLite's shortcut for Current Playlist
    ctx.ui.to_top()


def _queue_row_menu(ctx: Ctx, label: str, row: int, present: tuple[str, ...], absent: tuple[str, ...], choose: str) -> None:
    """Long press a row of the queue screen, check which actions it offers, and pick one."""
    _open_queue(ctx)
    if row:
        ctx.ui.press(*["down"] * row, settle=0.3)
    ctx.ui.long_press()
    time.sleep(0.5)
    shot = ctx.snap(label)
    order = [text for text in ("Play Now", "Play Next", "Move to End", "Delete item") if text in present]
    position = order.index(choose)
    if position:
        ctx.ui.press(*["down"] * position, settle=0.3)
    ctx.ui.press("enter", settle=3.0)
    ctx.check_snap(shot, label, present=present, absent=absent)


@case(
    "E2E-21",
    "Build a queue with taps and long presses on the device, skip around it and manage it",
    "Single press > Tracks, Long press > Tracks, Queue view, Now Playing",
)
def build_and_manage_queue(ctx: Ctx) -> None:
    if not ctx.require_ui():
        return
    if ctx.ui is None or ctx.ma is None or ctx.client_log is None:
        ctx.skip("setup", "needs player_host, E2E_MA_TOKEN and the client log")
        return
    rows = ctx.rpc.browse("tracks", 0, 6).get("item_loop", [])
    t = [str(row["text"]).splitlines()[0] for row in rows]
    if len(t) < 6:
        ctx.skip("setup", "the library needs at least 6 tracks")
        return
    marker = ctx.begin()

    _expect_queue(ctx, "start", [])

    # 1. A tap on an empty queue starts the track and does not open a menu.
    _tap_track(ctx, 0, name=t[0])
    _expect_queue(ctx, "tap 1 (idle)", [t[0]], current=0)
    ctx.check_screen("after-tap-1", absent=tuple(MENU_ROWS))

    # 2. A tap while playing adds to the end.
    _tap_track(ctx, 1, name=t[1])
    _expect_queue(ctx, "tap 2", [t[0], t[1]], current=0)
    ctx.check_screen("after-tap-2", absent=tuple(MENU_ROWS))

    # The menus below take minutes to drive; pause so the first track cannot end and shift the queue.
    ctx.ui.press("space", settle=2.0)
    ctx.check("paused after tap 2", wait_until(lambda: _queue_state(ctx)[2] == "paused", timeout=10), str(_queue_state(ctx)))

    # 3. Long press > Play Next (keep queue) puts the track right after the current one.
    _long_press_track(ctx, 2, "long-press-track-3", choose=1, name=t[2])
    _expect_queue(ctx, "long press 3: Play Next", [t[0], t[2], t[1]], current=0)

    # 4. Long press > Add to the queue appends.
    _long_press_track(ctx, 3, "long-press-track-4", choose=2, name=t[3])
    _expect_queue(ctx, "long press 4: Add to the queue", [t[0], t[2], t[1], t[3]], current=0)

    # 5. Two more taps.
    _tap_track(ctx, 4, name=t[4])
    _tap_track(ctx, 5, name=t[5])
    order = [t[0], t[2], t[1], t[3], t[4], t[5]]
    _expect_queue(ctx, "taps 5 and 6", order, current=0)

    # 6. The queue screen shows the same tracks, with a Clear queue row.
    _open_queue(ctx)
    ctx.check_screen("queue-screen", present=(*order[:5], "Clear queue"))

    # 7. Resume, then skip forward through every track with the Next key; each press must move exactly
    # one track and that track must play.
    ctx.ui.press("p", settle=2.0)
    ctx.verify_playing(order[0], progress=False, current=0)
    for index in range(1, len(order)):
        before = _queue_state(ctx)[1]
        ctx.ui.press("b", settle=1.0)
        wait_until(lambda: _queue_state(ctx)[1] != before, timeout=10, interval=0.5)
        names, current, state = _queue_state(ctx)
        ctx.check(f"Next {index}: moved exactly one track", current == before + 1, f"index {before} -> {current}")
        ctx.check(f"Next {index}: now on {order[index]}", names[current] == order[index], f"on {names[current]!r}")
        time.sleep(3)
        first = float(ctx.rpc.status().get("time", 0) or 0)
        time.sleep(3)
        second = float(ctx.rpc.status().get("time", 0) or 0)
        ctx.check(f"Next {index}: playing from the start", state == "playing" and second > first, f"{first:.0f}s -> {second:.0f}s, {state}")
    # 8. Jump back to the second track from the queue screen (Play Now).
    _open_queue(ctx)
    ctx.ui.press("down", settle=0.3)
    ctx.ui.long_press()
    time.sleep(2)
    ctx.check_screen("queue-row-1-menu", present=("Play Now",))
    ctx.ui.press("enter", settle=3.0)
    ctx.verify_playing(order[1], current=1)

    # 9. Manage the queue: delete, move to end, play next, delete again.
    _queue_row_menu(ctx, "queue-row-4-menu", 4, ("Play Now", "Play Next", "Move to End", "Delete item"), (), "Delete item")
    order = [order[0], order[1], order[2], order[3], order[5]]
    _expect_queue(ctx, "delete row 4", order, current=1)

    _queue_row_menu(ctx, "queue-row-3-menu", 3, ("Play Now", "Play Next", "Move to End", "Delete item"), (), "Move to End")
    order = [order[0], order[1], order[2], order[4], order[3]]
    _expect_queue(ctx, "move row 3 to the end", order, current=1)

    _queue_row_menu(ctx, "queue-row-4-menu-2", 4, ("Play Now", "Play Next", "Delete item"), ("Move to End",), "Play Next")
    order = [order[0], order[1], order[4], order[2], order[3]]
    _expect_queue(ctx, "play next on the last row", order, current=1)

    # 10. Clear the queue from the queue screen.
    _open_queue(ctx)
    ctx.ui.press(*["down"] * len(order), settle=0.3)
    ctx.ui.press("enter", settle=2.5)
    ctx.check_screen("clear-queue-confirm", present=("Cancel", "Clear queue"))
    ctx.ui.press("down", "enter", settle=3.0)  # the confirmation screen starts on Cancel
    _expect_queue(ctx, "clear queue", [])

    ctx.verify_clean(marker, expect_popup=True)


@case(
    "E2E-22",
    "Radio: build a queue with taps and long presses of every kind on the device",
    "Single press > Radio, Long press > Radio",
    ("radio",),
)
def build_radio_queue(ctx: Ctx) -> None:
    if not ctx.require_ui():
        return
    if ctx.ui is None or ctx.ma is None or ctx.client_log is None:
        ctx.skip("setup", "needs player_host, E2E_MA_TOKEN and the client log")
        return
    rows = ctx.rpc.browse("radio", 0, 6).get("item_loop", [])
    r = [str(row["text"]).splitlines()[0] for row in rows]
    if len(r) < 4:
        ctx.skip("setup", "the library needs at least 4 radio stations")
        return
    marker = ctx.begin()
    _expect_queue(ctx, "start", [])

    def act(label: str, action: Callable[[], None], title: str) -> None:
        """Run one on-device action and check that JiveLite drew a popup naming the station."""
        say(label)
        mark = ctx.client_log.mark()
        action()
        time.sleep(2.5)
        rows = ctx.client_log.since(mark)
        if not ctx.client_log.has_player_logging(rows):
            ctx.skip(f"{label}: popup", "the client's Player debug logging is off, so popups cannot be counted")
            return
        n = ctx.client_log.show_brieflys(rows)
        ctx.check(f"{label}: the client processed a popup", n >= 1, f"{n} showBriefly message(s) for '{title}'")

    def observe(label: str) -> list[str]:
        names, index, state = _queue_state(ctx)
        current = names[index] if index is not None and index < len(names) else None
        ctx.check(f"{label}: queue is {names}", True, f"current {index} ({current}), {state}")
        return names

    act("Tap station 1 on an empty queue", lambda: _tap_track(ctx, 0, "Radio", r[0]), r[0])
    _expect_queue(ctx, "tap 1 (idle)", [r[0]], current=0)
    ctx.verify_playing(r[0], progress=False, current=0)
    ctx.check_screen("after-tap-1", absent=tuple(MENU_ROWS))

    act("Tap station 2 while station 1 plays", lambda: _tap_track(ctx, 1, "Radio", r[1]), r[1])
    _expect_queue(ctx, "tap 2", [r[0], r[1]], current=0)

    act("Long press station 3: Play Now (keep queue)", lambda: _long_press_track(ctx, 2, "long-press-3", 0, "Radio", r[2]), r[2])
    time.sleep(2)
    names, index, _ = _queue_state(ctx)
    observe("Play Now (keep queue)")
    ctx.check("Play Now (keep queue): the new station is playing", index is not None and names[index] == r[2], str(names))
    ctx.check("Play Now (keep queue): the earlier stations are kept", r[0] in names and r[1] in names, str(names))

    act("Long press station 4: Play Now (replace queue)", lambda: _long_press_track(ctx, 3, "long-press-4", 3, "Radio", r[3]), r[3])
    _expect_queue(ctx, "Play Now (replace queue)", [r[3]], current=0)
    ctx.verify_playing(r[3], progress=False, current=0)

    act("Long press station 1: Add to the queue", lambda: _long_press_track(ctx, 0, "long-press-5", 2, "Radio", r[0]), r[0])
    _expect_queue(ctx, "Add to the queue", [r[3], r[0]], current=0)

    act("Long press station 2: Play Next (keep queue)", lambda: _long_press_track(ctx, 1, "long-press-6", 1, "Radio", r[1]), r[1])
    _expect_queue(ctx, "Play Next (keep queue)", [r[3], r[1], r[0]], current=0)

    act("Long press station 3: Play Next (replace queue)", lambda: _long_press_track(ctx, 2, "long-press-7", 4, "Radio", r[2]), r[2])
    time.sleep(2)
    observe("Play Next (replace queue)")

    names = _queue_state(ctx)[0]
    say("Opening the queue screen")
    _open_queue(ctx)
    ctx.check_screen("queue-screen", present=(*names[:4],))
    ctx.verify_clean(marker, expect_popup=True)


@case(
    "E2E-23",
    "A song inside an album offers Play Album from here on a long press, and it starts at that song",
    "Long press > album tracks",
)
def play_album_from_here(ctx: Ctx) -> None:
    if not ctx.require_ui():
        return
    if ctx.ui is None or ctx.ma is None:
        ctx.skip("setup", "needs player_host and E2E_MA_TOKEN")
        return
    album_id = str(ctx.media["album_big"]["params"]["album_id"])
    albums = ctx.rpc.browse("albums", 0, 500).get("item_loop", [])
    grid_index = next(
        (i for i, row in enumerate(albums) if str(row.get("commonParams", {}).get("album_id")) == album_id), None
    )
    songs = [str(r["text"]).splitlines()[0] for r in ctx.rpc.browse("tracks", 0, 200, album_id=album_id).get("item_loop", [])]
    if grid_index is None or len(songs) < 3:
        ctx.skip("setup", "the big album is not in the Albums list or has fewer than 3 songs")
        return
    pick = 2
    # An existing queue, so the position of the chosen song must be worked out after it.
    ctx.rpc.play_control(cmd="add", **ctx.media["track"]["params"])
    _expect_queue(ctx, "start", [ctx.media["track"]["name"]], current=0)

    ctx.ui.open_my_music("Albums")
    ctx.ui.to_top()
    if grid_index:
        ctx.ui.press(*["right"] * grid_index, settle=0.2)
    say(f"Opening the album '{ctx.media['album_big']['name']}'")
    ctx.ui.press("enter", settle=3.0)
    ctx.ui.to_top()
    ctx.ui.press(*["down"] * pick, settle=0.3)
    ctx.ui.long_press()
    time.sleep(0.5)
    shot = ctx.snap("album-song-long-press")
    time.sleep(1.5)
    say("Choosing 'Play Album from here' (the first row)")
    ctx.ui.press("enter", settle=3.0)
    ctx.check_snap(shot, "album-song-long-press", present=("Play Album from here", *MENU_ROWS))

    names, index, state = _queue_state(ctx)
    ctx.check("the album was queued after the existing item", names[:1] == [ctx.media["track"]["name"]] and songs[0] in names, str(names[:4]))
    ctx.check(f"playing '{songs[pick]}' (position {pick + 1} of the album)", index is not None and names[index] == songs[pick], f"index {index} on {names[index] if index is not None and index < len(names) else None!r}, state {state}")


@case(
    "E2E-24",
    "Powering the player on from the device resumes the queue when 'Automatically play' is on",
    "Power > auto play on power on",
)
def power_on_resumes(ctx: Ctx) -> None:
    if ctx.ui is None or ctx.ma is None:
        ctx.skip("setup", "needs player_host and E2E_MA_TOKEN")
        return
    player_id = ctx.rpc.player_id
    original = ctx.ma.call("config/players/get", player_id=player_id)["values"]["auto_play"]["value"]
    try:
        ctx.ma.call("config/players/save", player_id=player_id, values={"auto_play": True})
        ctx.rpc.play_control(cmd="add", **ctx.media["track"]["params"])
        _expect_queue(ctx, "start", [ctx.media["track"]["name"]], current=0)
        ctx.rpc.call("stop")
        time.sleep(2)
        say("Powering the player off from the device, then on")
        ctx.ui.power_off()
        ctx.check("the player powered off", wait_until(lambda: ctx.rpc.call("power", "?").get("_power") == 0, timeout=10))
        ctx.ui.power_on()
        ctx.check("the player powered on", wait_until(lambda: ctx.rpc.call("power", "?").get("_power") == 1, timeout=10))
        ctx.check("the queued track resumed", wait_until(lambda: ctx.rpc.status().get("mode") == "play", timeout=15), f"mode {ctx.rpc.status().get('mode')}")
    finally:
        ctx.ma.call("config/players/save", player_id=player_id, values={"auto_play": original})


@case(
    "E2E-25",
    "A rebooted player comes back powered on, and plays its queue only when 'Automatically play' is on",
    "Power > reboot with a queue",
)
def reboot_power_on(ctx: Ctx) -> None:
    if ctx.ui is None or ctx.ma is None:
        ctx.skip("setup", "needs player_host and E2E_MA_TOKEN")
        return
    player_id = ctx.rpc.player_id
    original = ctx.ma.call("config/players/get", player_id=player_id)["values"]["auto_play"]["value"]

    def connected_and_on() -> bool:
        try:
            ids = {p.get("playerid") for p in ctx.rpc.players()}
            return player_id in ids and ctx.rpc.call("power", "?").get("_power") == 1
        except Exception:  # noqa: BLE001 - the server answers oddly while the player is away
            return False

    try:
        for ticked in (False, True):
            label = "ticked" if ticked else "unticked"
            ctx.ma.call("config/players/save", player_id=player_id, values={"auto_play": ticked})
            ctx.rpc.clear()
            time.sleep(2)
            ctx.rpc.play_control(cmd="add", **ctx.media["track"]["params"])
            time.sleep(5)
            ctx.rpc.call("stop")
            say(f"Letting Music Assistant save the queue (60 s), then rebooting with 'Automatically play' {label}")
            time.sleep(60)
            ctx.ui.reboot()
            time.sleep(15)  # until the player has actually gone away
            came_back = wait_until(connected_and_on, timeout=150, interval=5)
            ctx.check(f"{label}: the player came back powered on", came_back)
            if ticked:
                playing = wait_until(lambda: ctx.rpc.status().get("mode") == "play", timeout=60, interval=3)
                ctx.check(f"{label}: it started playing its queue", playing)
            else:
                time.sleep(20)
                mode = ctx.rpc.status().get("mode")
                ctx.check(f"{label}: it did not start playing", mode != "play", f"mode {mode}")
            queued = int(ctx.rpc.status().get("playlist_tracks", 0))
            ctx.check(f"{label}: the queue is still there", queued == 1, f"{queued} item(s)")
    finally:
        ctx.ma.call("config/players/save", player_id=player_id, values={"auto_play": original})
        ctx.rpc.call("stop")


ALARM_TEXT = "Not Supported - HA can trigger alarm via automation"
SETTINGS_ALARM_INDEX = 3  # Settings grid on the piCorePlayer: Home Menu, Image Viewer, Screen, Alarm Clock, ...


@case(
    "E2E-26",
    "The Alarm Clock entry says alarms are not supported and points to Home Assistant",
    "Settings > Alarm Clock (what the alarm button opens)",
)
def alarm_not_supported(ctx: Ctx) -> None:
    if not ctx.require_ui():
        return
    menu = ctx.rpc.call("menu", 0, 100).get("item_loop", [])
    by_id = {row.get("id"): row for row in menu}
    entry = by_id.get("settingsAlarm")
    child = by_id.get("settingsAlarmNotSupported")
    ctx.check("the server lists the Alarm Clock entry under Settings", bool(entry) and entry.get("node") == "settings")
    ctx.check("its only line carries the text", bool(child) and child.get("text") == ALARM_TEXT, str(child and child.get("text")))
    if ctx.ui is None:
        ctx.skip("device", "needs player_host in the config")
        return
    marker = ctx.begin()

    def open_alarm_clock() -> None:
        say("Navigating: Home > Settings > Alarm Clock")
        ctx.ui.home()
        ctx.ui.to_top()
        ctx.ui.press("right", "right", "right", "enter", settle=3.0)  # Settings is the fourth home entry
        ctx.ui.to_top()
        ctx.ui.press(*["right"] * SETTINGS_ALARM_INDEX, settle=0.3)
        ctx.ui.press("enter", settle=3.0)

    open_alarm_clock()
    ctx.check_screen("alarm-clock", present=(ALARM_TEXT,))
    # The window must be left like any other: Escape goes back to Settings, h goes home.
    say("Pressing Escape")
    ctx.ui.press("esc", settle=2.0)
    ctx.check_screen("after-escape", present=("Alarm Clock", "Advanced"), absent=(ALARM_TEXT,))
    open_alarm_clock()
    say("Pressing h")
    ctx.ui.press("h", settle=2.0)
    ctx.check_screen("after-h", present=("My Music", "Choose Player"), absent=(ALARM_TEXT,))
    if ctx.client_log is not None and marker.client is not None:
        failed = [row for row in ctx.client_log.since(marker.client) if "error in event function" in row]
        ctx.check("no Lua event errors in the client log", not failed, f"{len(failed)} error(s) while pressing back and home")
    ctx.verify_clean(marker, expect_popup=False)


SETTINGS_HAEXTRAS_INDEX = 5  # Settings grid on the piCorePlayer: ... Advanced, then HA Extras on the second row


def _row_title(row: dict[str, Any]) -> str:
    return str(row.get("text", "")).split("\n", maxsplit=1)[0]


@case(
    "E2E-27",
    "HA Extras: the panels list the labeled Home Assistant entities, pictures arrive and the device shows them",
    "Settings > HA Extras (Cameras, Dashboards, Controls, Scenes and Scripts, Status)",
)
def ha_extras(ctx: Ctx) -> None:
    if not ctx.require_ui():
        return
    if ctx.ma is None:
        ctx.skip("setup", "needs E2E_MA_TOKEN to tick the device setting")
        return
    player_id = ctx.rpc.player_id
    values = ctx.ma.call("config/players/get", player_id=player_id)["values"]
    original = values.get("expose_ha_extras", {}).get("value", False)
    try:
        ctx.ma.call("config/players/save", player_id=player_id, values={"expose_ha_extras": False})
        menu = ctx.rpc.call("menu", 0, 100).get("item_loop", [])
        ctx.check("setting off: the entry is not in the menu", all(r.get("id") != "settingsHaExtras" for r in menu))
        reply = ctx.rpc.call("haextras", "items", 0, 100, "panel:controls")
        ctx.check("setting off: a request is refused", "not enabled" in str(reply), str(reply)[:120])
        ctx.ma.call("config/players/save", player_id=player_id, values={"expose_ha_extras": True})
        _ha_extras_enabled(ctx)
    finally:
        ctx.ma.call("config/players/save", player_id=player_id, values={"expose_ha_extras": original})


def _ha_extras_enabled(ctx: Ctx) -> None:
    menu = ctx.rpc.call("menu", 0, 100).get("item_loop", [])
    entry = next((row for row in menu if row.get("id") == "settingsHaExtras"), None)
    if entry is None:
        ctx.skip("HA Extras", "not listed: Music Assistant has no Home Assistant plugin set up")
        return
    ctx.check("the entry is an app, listed under My Apps", entry.get("isApp") == 1 and entry.get("node") == "home")
    panels = ctx.rpc.call("haextras", "items", 0, 100).get("item_loop", [])
    ctx.check(
        "the five panels are listed",
        [_row_title(row) for row in panels]
        == ["Cameras", "Dashboards", "Controls", "Scenes and Scripts", "Status"],
        str([_row_title(row) for row in panels]),
    )
    ctx.check("the panel rows ask for the list layout", all(row.get("type") == "playlist" for row in panels))

    def rows(panel: str) -> list[dict[str, Any]]:
        return ctx.rpc.call("haextras", "items", 0, 100, f"panel:{panel}").get("item_loop", [])

    entities = {panel: rows(panel) for panel in ("cameras", "dashboards", "controls", "scenes", "status")}
    for panel, found in entities.items():
        ctx.check(f"{panel}: every row has an icon that the server can serve", all(_icon_served(ctx, r) for r in found if "icon" in r))
    controls = [r for r in entities["controls"] if "icon" in r]
    for row in controls:
        ctx.check(f"{_row_title(row)}: the value is on the second line", "\n" in row["text"], row["text"])

    for row in entities["cameras"] + entities["dashboards"]:
        if "slideshow" not in row:
            continue  # the "no ... has the label" placeholder
        params = row["actions"]["go"]["params"]
        reply = ctx.rpc.call("haextraspicture", f"entity:{params['entity']}", "slideshow:1")
        image = (reply.get("data") or [{}])[0].get("image", "")
        ctx.check(f"{_row_title(row)}: the Image Viewer list names a picture", "{resizeParams}" in image, image)
        if "{resizeParams}" in image:
            url = f"{ctx.rpc.base_url}/{image.replace('{resizeParams}', '_1920x1080')}"
            with urllib.request.urlopen(url, timeout=90) as resp:
                body = resp.read()
            ctx.check(f"{_row_title(row)}: the picture is a JPEG", body[:2] == b"\xff\xd8" and len(body) > 5000, f"{len(body)} bytes")

    # Entities that do not carry the label cannot be reached, whatever the request says.
    reply = ctx.rpc.call("haextrasset", "entity:light.no_such_light_for_the_test", "state:on")
    ctx.check("an unlabeled entity is refused", any("Not available" in r.get("text", "") for r in reply.get("item_loop", [])))

    if ctx.ui is None:
        ctx.skip("device", "needs player_host in the config")
        return
    marker = ctx.begin()
    say("Navigating: Home > Settings > HA Extras")
    ctx.ui.home()
    ctx.ui.to_top()
    ctx.ui.press("right", "right", "right", "enter", settle=3.0)  # Settings is the fourth home entry
    ctx.ui.to_top()
    ctx.ui.press(*["right"] * SETTINGS_HAEXTRAS_INDEX, settle=0.3)
    ctx.ui.press("enter", settle=3.0)
    ctx.check_screen("panels", present=("Cameras", "Dashboards", "Controls", "Status"))
    if controls:
        say("Navigating: HA Extras > Controls")
        ctx.ui.to_top()
        ctx.ui.press("right", "right", "enter", settle=3.0)
        ctx.check_screen("controls", present=(_row_title(controls[0]),))
        # The choice menu: nothing is switched, it is left with Escape.
        say("Opening the choice menu of the first control")
        ctx.ui.to_top()
        ctx.ui.press("enter", settle=3.0)
        ctx.check_screen("choices", present=("Turn On", "Turn Off", "Cancel"))
        ctx.ui.press("esc", "esc", settle=2.0)
    ctx.ui.home()
    ctx.check_screen("home", present=("My Music", "Choose Player"))
    if ctx.client_log is not None and marker.client is not None:
        failed = [row for row in ctx.client_log.since(marker.client) if "error in event function" in row]
        ctx.check("no Lua event errors in the client log", not failed, f"{len(failed)} error(s)")
    ctx.verify_clean(marker, expect_popup=False)


def _icon_served(ctx: Ctx, row: dict[str, Any]) -> bool:
    """Return True if the row's icon comes back as a PNG at the size a list asks for."""
    name = row["icon"].removesuffix(".png")
    try:
        with urllib.request.urlopen(f"{ctx.rpc.base_url}/{name}_41x41_m.png", timeout=15) as resp:
            return resp.read(8) == b"\x89PNG\r\n\x1a\n"
    except OSError:
        return False


@case(
    "E2E-28",
    "Artist: the view lists albums, then tracks they appear on, then matching radio stations",
    "Browse > Artists > one artist",
)
def artist_view(ctx: Ctx) -> None:
    artists = ctx.rpc.call("browselibrary", "items", 0, 500, "menu:1", "mode:artists").get("item_loop", [])
    ctx.check("the library has artists", bool(artists))
    empty, featured_only, with_radio = [], [], []
    for artist in artists:
        artist_id = artist["commonParams"]["artist_id"]
        params = ["menu:1", "mode:albums", f"artist_id:{artist_id}", "role_id:ALBUMARTIST", "menu_roles:ALBUMARTIST", "menu_mode:artists"]
        view = ctx.rpc.call("browselibrary", "items", 0, 200, *params)
        rows = view.get("item_loop", [])
        kinds = [row.get("type") for row in rows]
        if not rows:
            empty.append(artist["text"])
        if rows and "playlist" not in kinds:
            featured_only.append(artist["text"])
        if any(row.get("goAction") == "play" for row in rows):
            with_radio.append(artist["text"])
        order = [kinds.index(k) for k in ("playlist", "audio") if k in kinds]
        ctx.check(f"{artist['text']}: albums come before tracks and stations", order == sorted(order), str(kinds))
    ctx.check("no artist view is empty", not empty, ", ".join(empty))
    if featured_only:
        ctx.check(f"a featured-only artist shows its track ({featured_only[0]})", True)
    else:
        ctx.skip("featured-only artist", "every artist in the library has an album")
    if with_radio:
        ctx.check(f"matching radio stations are listed ({with_radio[0]})", True)
    else:
        ctx.skip("radio stations", "no library station has an artist's name in it")


@case(
    "E2E-29",
    "An item Music Assistant cannot play shows a message on the device instead of doing nothing",
    "Single press > any item that cannot be played",
)
def cannot_play_message(ctx: Ctx) -> None:
    before = ctx.rpc.queue()[1]
    marker = ctx.begin()
    # the command a tap sends, for a station that is not in the library
    ctx.rpc.call("playlistcontrol", "uri:library://radio/99999", "cmd:add", "menu:1")
    ctx.check("nothing was added to the queue", ctx.rpc.queue()[1] == before, f"{before} -> {ctx.rpc.queue()[1]}")
    # the client processed a popup (it fails with a Lua error when the popup has no icon)
    ctx.verify_clean(marker, expect_popup=True)


@case(
    "E2E-30",
    "Items Music Assistant reports as unavailable are shown as (offline) and do nothing when chosen",
    "Browse lists (Radio, Playlists, Albums, Tracks)",
)
def unavailable_items(ctx: Ctx) -> None:
    if ctx.ma is None:
        ctx.skip("setup", "needs E2E_MA_TOKEN to read Music Assistant's own availability")
        return
    lists = (
        ("radio", "music/radios/library_items"),
        ("playlists", "music/playlists/library_items"),
        ("albums", "music/albums/library_items"),
        ("tracks", "music/tracks/library_items"),
    )
    for mode, api in lists:
        items = ctx.ma.call(api, limit=500) or []
        rows = ctx.rpc.call("browselibrary", "items", 0, 500, "menu:1", f"mode:{mode}").get("item_loop", [])
        offline = [row for row in rows if row.get("unavailable")]
        expected = sum(1 for item in items if not item.get("available"))
        ctx.check(f"{mode}: the rows marked offline match Music Assistant ({expected})", len(offline) == expected, f"{len(offline)} marked")
        ctx.check(f"{mode}: marked rows are prefixed", all(row["text"].startswith("(offline) ") for row in offline))
        inert = all(a["cmd"] == ["jiveblankcommand"] for row in offline for a in row["actions"].values())
        ctx.check(f"{mode}: marked rows do nothing when chosen", inert)
        if not expected:
            ctx.skip(f"{mode}: unavailable items", "every item is available right now (disable a provider to see the effect)")


@case(
    "E2E-31",
    "A music provider turned off makes its items (offline), and turning it on again makes them work",
    "Browse > Radio, with a provider disabled and enabled",
)
def provider_off_and_on(ctx: Ctx) -> None:
    if ctx.ma is None:
        ctx.skip("setup", "needs E2E_MA_TOKEN to turn a provider off and on")
        return
    domain = "radiobrowser"  # needs no sign-in, so it comes back by itself
    configs = [c for c in ctx.ma.call("config/providers") or [] if c.get("domain") == domain]
    if not configs:
        ctx.skip("provider", f"the {domain} provider is not set up")
        return
    if configs[0].get("last_error"):
        ctx.skip("provider", f"the {domain} provider is not available right now: {configs[0]['last_error']}")
        return
    instance = configs[0]["instance_id"]
    was_enabled = bool(configs[0].get("enabled", True))

    def rows() -> list[dict[str, Any]]:
        return ctx.rpc.call("browselibrary", "items", 0, 500, "menu:1", "mode:radio").get("item_loop", [])

    def offline() -> list[dict[str, Any]]:
        return [row for row in rows() if row.get("unavailable")]

    def save(enabled: bool) -> None:
        ctx.ma.call("config/providers/save", provider_domain=domain, instance_id=instance, values={"enabled": enabled})

    try:
        save(True)
        wait_until(lambda: not offline(), timeout=60, interval=2)
        ctx.check("provider on: no station is marked (offline)", not offline(), f"{len(offline())} marked")
        save(False)
        wait_until(lambda: bool(offline()), timeout=60, interval=2)
        marked = offline()
        ctx.check("provider off: its stations are marked (offline)", bool(marked), f"{len(marked)} marked")
        ctx.check("provider off: marked stations are prefixed", all(r["text"].startswith("(offline) ") for r in marked))
        ctx.check(
            "provider off: choosing one does nothing",
            all(a["cmd"] == ["jiveblankcommand"] for r in marked for a in r["actions"].values()),
        )
        save(True)
        wait_until(lambda: not offline(), timeout=60, interval=2)
        ctx.check("provider on again: the stations are no longer marked", not offline(), f"{len(offline())} marked")
        again = [r for r in rows() if r.get("goAction") == "play" or r.get("actions")]
        ctx.check("provider on again: stations can be played again", bool(again) and not any(r.get("unavailable") for r in again))
    finally:
        save(was_enabled)


@case(
    "E2E-32",
    "Pressing mute on the device silences the player without stopping the stream, and unmuting brings it back",
    "Playback > the device's mute key",
)
def mute_keeps_the_stream(ctx: Ctx) -> None:
    if ctx.ui is None or ctx.ma is None:
        ctx.skip("setup", "needs player_host and E2E_MA_TOKEN")
        return
    player_id = ctx.rpc.player_id
    original = ctx.rpc.mixer("volume")

    def player() -> dict[str, Any]:
        return ctx.ma.call("players/get", player_id=player_id)

    def position() -> float:
        return float(ctx.rpc.status().get("time") or 0)

    try:
        ctx.rpc.mixer("volume", ctx.test_volume)
        ctx.rpc.clear()
        time.sleep(2)
        ctx.rpc.play_control(cmd="load", **ctx.media["track"]["params"])
        ctx.check("the track plays", wait_until(lambda: ctx.rpc.status().get("mode") == "play", timeout=20))
        time.sleep(3)
        say("Pressing the device's mute key, twice with a pause between")
        ctx.ui.mute()
        ctx.check("muted: Music Assistant reports it", wait_until(lambda: bool(player().get("volume_muted")), timeout=10))
        ctx.check("muted: the volume it will return to is kept", player().get("volume_level") == ctx.test_volume, str(player().get("volume_level")))
        before = position()
        time.sleep(6)
        ctx.check("muted: the stream is still playing", ctx.rpc.status().get("mode") == "play", str(ctx.rpc.status().get("mode")))
        ctx.check("muted: the position keeps advancing", position() >= before + 4, f"{before} -> {position()}")
        ctx.ui.mute()
        ctx.check("unmuted: Music Assistant reports it", wait_until(lambda: not player().get("volume_muted"), timeout=10))
        ctx.check("unmuted: the volume is back", player().get("volume_level") == ctx.test_volume, str(player().get("volume_level")))
        before = position()
        time.sleep(6)
        ctx.check("unmuted: the stream is still playing", ctx.rpc.status().get("mode") == "play", str(ctx.rpc.status().get("mode")))
        ctx.check("unmuted: the position keeps advancing", position() >= before + 4, f"{before} -> {position()}")
    finally:
        ctx.rpc.call("stop")
        ctx.rpc.mixer("volume", original)


@case(
    "E2E-33",
    "The device's volume control raises and lowers the player's volume",
    "Playback > the volume keys (JiveLite) or the volume knob (Radio)",
)
def volume_control(ctx: Ctx) -> None:
    if ctx.ui is None:
        ctx.skip("setup", "needs player_host")
        return
    original = ctx.rpc.mixer("volume")

    def level() -> int:
        return int(ctx.rpc.mixer("volume"))

    try:
        ctx.rpc.mixer("volume", ctx.test_volume)  # well away from both ends
        time.sleep(1)
        base = level()
        ctx.check("the starting level is set", base == ctx.test_volume, str(base))
        say("Raising the volume on the device 3 clicks, then lowering it 3 clicks")
        ctx.ui.volume_up(3)
        time.sleep(1.5)
        raised = level()
        ctx.check("volume up raised the level", raised > base, f"{base} -> {raised}")
        ctx.ui.volume_down(3)
        time.sleep(1.5)
        lowered = level()
        ctx.check("volume down brought it back", lowered == base, f"{raised} -> {lowered}")
    finally:
        ctx.rpc.mixer("volume", original)

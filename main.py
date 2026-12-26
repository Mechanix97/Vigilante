#!/usr/bin/env python3
"""VIGILANTE -- browse and watch recordings produced by aidot-webrtc.

Read-only web UI over two directory trees:

  DAILY_DIR/<camera>/<YYYYMMDD>.mp4   one consolidated file per camera per day
  RECORD_DIR/<camera>/<ts>.mp4        today's rolling 10-min segments, not yet
                                       consolidated by aidot-webrtc's nightly
                                       job

This app never writes anywhere: it only reads, and serves.

Past days play from their one consolidated file. Today plays straight from the
segments, one after another -- deliberately, not for lack of stitching. A
stitched "today" is stale the moment it is built (it takes minutes by evening,
and the recorder keeps going), so rewinding a minute from the live edge would
land wherever the last stitch happened to stop -- an hour earlier, by evening.
Reading the segments means the most recent one is the one being written right
now, and "a minute ago" is a minute ago.

Camera reconnects mean a segment's actual recorded duration can be shorter
than the wall-clock gap to the next segment's start -- if we just assumed
`wall_clock = day_start + video_position`, that drift compounds over the day
and the scrub bar/clock end up visibly offset from the real time. Instead we
track, per segment, where it lands in the concatenated video (`cum`) and where
it lands on the wall clock (`wall`), and hand that breakpoint table to the
frontend so it can map one to the other exactly.
"""
import collections
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

DAILY_DIR = os.environ.get("DAILY_DIR", "/daily")
RECORD_DIR = os.environ.get("RECORD_DIR", "/rec")
# What centinela saw, if it is running: EVENTS_DIR/<cam>/<day>.json plus a
# snapshot per event under EVENTS_DIR/<cam>/<day>/. Mounted read-only like
# everything else here -- this app is still only a reader.
EVENTS_DIR = os.environ.get("EVENTS_DIR", "/events")
TZ = timezone(timedelta(hours=int(os.environ.get("TZ_OFFSET_HOURS", "-3"))))
# base URL for mediamtx's built-in WHEP player page, one per camera at
# <MEDIAMTX_URL>/<camera>/ -- must be reachable from the viewer's browser,
# not just from inside this container, so it can't default to 127.0.0.1.
MEDIAMTX_URL = os.environ.get("MEDIAMTX_URL", "")

# mediamtx's own recordings (record: yes) and its playback server. When
# PLAYBACK_URL is set, the days mediamtx has recorded come from its /list and
# play from its segment files in MREC_DIR (mounted read-only); downloads are
# stitched by its /get. Days only the old recorder has stay as they were,
# until they expire. PLAYBACK_URL must be reachable from this container (not
# the browser): the playback server is kept off the LAN and proxied here.
PLAYBACK_URL = os.environ.get("PLAYBACK_URL", "").rstrip("/")
MREC_DIR = os.environ.get("MREC_DIR", "/mrec")
# mediamtx names segments after its own clock -- UTC in its container unless
# TZ is set there. Only used to match a file to the stretch /list reports.
MREC_NAME_TZ = timezone(timedelta(hours=int(os.environ.get("MREC_NAME_TZ_OFFSET_HOURS", "0"))))
PLAYBACK_TIMEOUT = 5
# a stitched download is streamed straight through; past this it is cut
MAX_DOWNLOAD_SECONDS = 24 * 3600

DAY_RE = re.compile(r"^(\d{8})\.mp4$")
SEG_RE = re.compile(r"^(\d{8})-(\d{6})\.mp4$")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
DAYNUM_RE = re.compile(r"^\d{8}$")
SNAP_RE = re.compile(r"^\d{6}-[a-z_]+-\d+\.jpg$")
MREC_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)_(\d\d)-(\d\d)-(\d\d)-(\d{6})\.mp4$")
CHUNK = 1024 * 1024
# Sanity bound on a segment, used to reject nonsense when a duration is
# derived by subtracting two epochs. aidot-webrtc cuts at SEGMENT_SECONDS
# (600 here); an hour is far past anything it produces and far short of the
# day-sized differences a stale index throws up.
MAX_SEGMENT_SECONDS = 3600

# (path, size) -> probed duration; see _probe_duration. An LRU rather than a
# plain dict: the segment being written right now changes size on every poll,
# so every poll mints a key that will never be looked up again. Evicting the
# oldest keeps those from pushing out the finished segments' entries, which
# are re-read on every request and so stay at the fresh end forever. The
# previous `clear()`-at-a-threshold wiped those too, and the next request then
# re-probed the entire day.
_dur_cache = collections.OrderedDict()
DUR_CACHE_MAX = 5000

app = FastAPI(title="VIGILANTE")


def _cameras():
    names = set()
    for root in (DAILY_DIR, RECORD_DIR) + ((MREC_DIR,) if PLAYBACK_URL else ()):
        if os.path.isdir(root):
            names.update(d for d in os.listdir(root)
                        if os.path.isdir(os.path.join(root, d)))
    return sorted(names)


def _safe_cam(cam):
    if cam not in _cameras():
        raise HTTPException(404, f"unknown camera '{cam}'")
    return cam


def _hhmmss_to_seconds(hhmmss):
    return int(hhmmss[0:2]) * 3600 + int(hhmmss[2:4]) * 60 + int(hhmmss[4:6])


def _probe_duration(path, cache=True):
    """Seconds of media in `path`, or 0.0 if ffprobe can't tell (corrupt stub).

    Memoised on (path, size): a finished segment never changes, so it is only
    ever probed once. The one still being written grows, which changes the key
    and re-probes it -- which is what we want, and it is a single ffprobe.
    Without this, answering "where is 16:37?" would mean probing every segment
    of the day on every seek.
    """
    if cache:
        try:
            key = (path, os.path.getsize(path))
        except OSError:
            return 0.0
        if key in _dur_cache:
            _dur_cache.move_to_end(key)
            return _dur_cache[key]
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=15,
        )
        dur = max(0.0, float(r.stdout.strip()))
    except Exception:
        return 0.0
    if cache:
        _dur_cache[key] = dur
        _dur_cache.move_to_end(key)
        while len(_dur_cache) > DUR_CACHE_MAX:
            _dur_cache.popitem(last=False)
    return dur


def _apart(a, b):
    """Seconds between two times of day, the short way around midnight."""
    d = abs(a - b) % 86400
    return min(d, 86400 - d)


def _build_breaks(camdir, segnames, durs):
    """Map positions in a concatenation of `segnames` to wall-clock time.

    Returns [{cum, wall, dur}]: `cum` seconds into the concatenated video
    correspond to second-of-day `wall`, for `dur` seconds.

    Anchors come from the `.session-*.json` indexes aidot-webrtc's recorder
    writes -- the epoch at which it fed ffmpeg the first frame of a session,
    plus that session's ordered segment list. A segment's true start is then
    `session_start + the duration of everything recorded before it in that
    session`, all measured rather than inferred.

    The filename stamp is only a fallback: ffmpeg writes it when the muxer
    opens the file, which lags the first frame by however long the encoder
    buffered (~12s here), so anchoring to it skews the whole timeline.

    Those same epochs also give us the durations for free, which is what keeps
    this cheap. The recorder assigns a segment's epoch as "where the previous
    one ended" -- it probes the file it has just closed -- so within a session
    the gap between two consecutive epochs *is* the earlier one's duration,
    already measured, at record time, once. Only the last segment of each
    session has nothing after it to subtract from, so only those are probed
    here: ~20 files on the first call for a full day instead of ~140, and all
    but the growing one are closed, so they are probed once and memoised for
    good.
    """
    starts = {}
    epochs = {}     # name -> its raw epoch, for the subtraction below
    session = {}    # name -> which index claimed it, so we only subtract
                    # within a session (across a gap the difference is the
                    # outage, not a duration)
    try:
        indexes = sorted(f for f in os.listdir(camdir) if f.startswith(".session-"))
    except OSError:
        indexes = []
    for idx in indexes:
        try:
            with open(os.path.join(camdir, idx)) as fh:
                sess = json.load(fh)
        except (OSError, ValueError):
            continue
        tz = sess.get("tz_offset", 0)
        if sess.get("starts"):
            # newer recorders write each segment's own epoch, which a deletion
            # elsewhere in the session cannot shift
            for name, epoch in sess["starts"].items():
                starts[name] = (epoch + tz) % 86400
                epochs[name] = epoch
                session[name] = idx
            continue
        offset = 0.0
        for name in sess.get("segments", []):
            starts[name] = (sess["start_epoch"] + offset + tz) % 86400
            if name not in durs:
                durs[name] = _probe_duration(os.path.join(camdir, name))
            offset += durs[name]

    # duration of every segment that has a successor inside its own session
    by_session = {}
    for name, idx in session.items():
        by_session.setdefault(idx, []).append(name)
    for names in by_session.values():
        names.sort(key=epochs.get)
        for name, nxt in zip(names, names[1:], strict=False):
            d = epochs[nxt] - epochs[name]
            # a recorder-side probe that failed leaves two segments claiming
            # the same start, and a stale index can put them a day apart --
            # neither is a duration, so fall through to probing those
            if name not in durs and 0 < d <= MAX_SEGMENT_SECONDS:
                durs[name] = d

    breaks, cum = [], 0.0
    for name in segnames:
        wall = starts.get(name)
        stamp = _hhmmss_to_seconds(name[9:15])
        # The filename stamp lags the first frame by however long the encoder
        # buffered (~12s here), so the index is the better anchor -- but only
        # while it still describes reality. An index whose segment list was
        # rebuilt after the nightly consolidation deleted that session's older
        # files re-anchors the survivors to the session's start, which can be
        # most of a day off. The stamp is never wildly wrong, so it is the
        # referee: disagree with it by minutes and the index has gone stale.
        if wall is None or _apart(wall, stamp) > 300:
            wall = stamp
        d = durs.get(name) or _probe_duration(os.path.join(camdir, name))
        durs[name] = d
        breaks.append({"cum": round(cum, 2), "wall": round(wall, 2), "dur": round(d, 2)})
        cum += d
    return breaks


def _segment_dates(cam):
    """Dates that have any segment of the old recorder left."""
    try:
        return {m.group(1) for f in os.listdir(os.path.join(RECORD_DIR, cam))
                if (m := SEG_RE.match(f))}
    except OSError:
        return set()


def _chain_breaks(segments):
    """Breakpoints for a chain of segments played one after another."""
    out, cum = [], 0.0
    for sg in segments:
        dur = min(sg["dur"], 86400 - sg["wall"])
        out.append({"cum": round(cum, 2), "wall": sg["wall"], "dur": round(dur, 2)})
        cum += dur
    return out


def _today_segments(cam, date):
    """(time, path, size) for date's real (non-stub) segments, oldest first."""
    camdir = os.path.join(RECORD_DIR, cam)
    out = []
    if os.path.isdir(camdir):
        for f in os.listdir(camdir):
            m = SEG_RE.match(f)
            if not m or m.group(1) != date:
                continue
            p = os.path.join(camdir, f)
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            if size < 4096:  # empty stub from a just-started recorder
                continue
            out.append((m.group(2), p, size))
    out.sort()
    return out


def _mrec_epoch(name):
    """Start of a mediamtx segment, from its name; None if not one of ours."""
    m = MREC_RE.match(name)
    if not m:
        return None
    y, mo, d, h, mi, sec, us = (int(g) for g in m.groups())
    return datetime(y, mo, d, h, mi, sec, us, tzinfo=MREC_NAME_TZ).timestamp()


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _playback_list(cam, start=None, end=None):
    """mediamtx /list for one camera: [(start_epoch, end_epoch)] of each
    unbroken stretch it has recorded, oldest first. None when the playback
    server cannot be asked (not configured, down) -- callers fall back to
    the old recordings alone rather than failing the page."""
    if not PLAYBACK_URL:
        return None
    q = {"path": cam}
    if start is not None:
        q["start"] = _iso(start)
    if end is not None:
        q["end"] = _iso(end)
    url = f"{PLAYBACK_URL}/list?{urllib.parse.urlencode(q)}"
    try:
        with urllib.request.urlopen(url, timeout=PLAYBACK_TIMEOUT) as r:
            items = json.load(r)
    except urllib.error.HTTPError as ex:
        # 404: nothing recorded (in that window) -- an answer, not a failure
        return [] if ex.code == 404 else None
    except (OSError, ValueError):
        return None
    out = []
    for it in items:
        try:
            st = datetime.fromisoformat(it["start"].replace("Z", "+00:00")).timestamp()
            out.append((st, st + float(it["duration"])))
        except (KeyError, TypeError, ValueError):
            continue
    out.sort()
    return out


def _sec_of_day(epoch):
    t = datetime.fromtimestamp(epoch, TZ)
    return t.hour * 3600 + t.minute * 60 + t.second + t.microsecond / 1e6


def _mtx_days(cam):
    """{YYYYMMDD: day entry} for what mediamtx has recorded, in the same shape
    as a live day of the old recorder -- `segments` to chain through, plus
    `breaks` -- so the player needs nothing new to play it.

    The stretches come from /list (which knows where every gap is); the files
    from MREC_DIR. Each file runs until the next one in its stretch starts,
    or until the stretch ends -- no probing. A day is the local day a
    segment starts on."""
    spans = _playback_list(cam)
    if not spans:
        return {}
    camdir = os.path.join(MREC_DIR, cam)
    try:
        files = sorted((e, f) for f in os.listdir(camdir)
                       if (e := _mrec_epoch(f)) is not None)
    except OSError:
        return {}

    segs = []  # (start, dur, name)
    for i, (st, name) in enumerate(files):
        span = next((sp for sp in spans if sp[0] - 1 <= st < sp[1]), None)
        if span is None:
            continue  # being created or deleted as we look
        nxt = files[i + 1][0] if i + 1 < len(files) else None
        end = min(nxt, span[1]) if nxt is not None and nxt < span[1] else span[1]
        if end > st:
            segs.append((st, end - st, name))

    days = {}
    today = datetime.now(TZ).strftime("%Y%m%d")
    for st, dur, name in segs:
        try:
            size = os.path.getsize(os.path.join(camdir, name))
        except OSError:
            size = 0
        # A segment that runs past midnight belongs to both days: the part
        # before 00:00 to the day it started on, cut there (`clip`), and the
        # rest to the next one, as the same file played from `start` seconds
        # in. Without that, a new day began wherever its first own segment
        # did -- up to ten minutes after midnight -- with that footage only
        # reachable by playing the day before past its end.
        # Cut at the next local midnight's epoch: a whole number, so `at` lands
        # on it exactly and every pass moves forward. Cutting at the rounded
        # second of day did not: a slice starting a few ms before midnight
        # rounded to 86400.0, made a zero-length part and looped forever,
        # appending segments until the OOM killer stopped it (2026-12-23).
        at, stop = st, st + dur
        while stop - at > 0.01:
            local = datetime.fromtimestamp(at, TZ)
            date = local.strftime("%Y%m%d")
            midnight = (local.replace(hour=0, minute=0, second=0, microsecond=0)
                        + timedelta(days=1)).timestamp()
            part = min(stop, midnight) - at
            into = at - st
            wall = round(_sec_of_day(at), 2)
            d = days.setdefault(date, {"date": date, "size": 0, "url": None,
                                       "live": date == today, "source": "mediamtx",
                                       "breaks": [], "segments": []})
            seg = {"url": f"/media/mrec/{cam}/{name}", "wall": wall,
                   "dur": round(part, 2)}
            if into:
                seg["start"] = round(into, 2)
            if stop - (at + part) > 0.01:
                seg["clip"] = True
            d["segments"].append(seg)
            if not into:
                d["size"] += size
            at += part
    for d in days.values():
        d["breaks"] = _chain_breaks(d["segments"])
    return days


@app.get("/api/cameras")
def cameras():
    return {"cameras": _cameras()}


@app.get("/api/config")
def config():
    return {"mediamtx_url": MEDIAMTX_URL, "live_enabled": bool(MEDIAMTX_URL),
            "events_enabled": os.path.isdir(EVENTS_DIR),
            "download_enabled": bool(PLAYBACK_URL)}


@app.get("/api/cameras/{cam}/events")
def events(cam: str, day: str):
    """What centinela detected on that day, oldest first.

    Each event is `{id, label, start, end, conf, count, snap}` with `start`
    and `end` in seconds of day -- the same `wall` coordinate the timeline
    breakpoints use, so a mark needs no conversion to land in the right
    place. `end` is null on an event still in progress.

    Missing file means centinela is not running, or recorded nothing that
    day; neither is an error worth breaking the timeline over.
    """
    _safe_cam(cam)
    if not DAYNUM_RE.match(day):
        raise HTTPException(400, "bad day")
    try:
        with open(os.path.join(EVENTS_DIR, cam, f"{day}.json")) as fh:
            evs = json.load(fh)
    except (OSError, ValueError):
        evs = []
    for e in evs:
        if e.get("snap"):
            e["snap"] = f"/media/events/{cam}/{e['snap']}"
    evs.sort(key=lambda e: e["start"])
    return {"camera": cam, "day": day, "events": evs}


@app.get("/api/cameras/{cam}/days")
def days(cam: str):
    """One entry per day, newest first.

    A past day is one file (`url`) plus `breaks`, mapping a position in it to
    a wall-clock time-of-day; a `dur` of null there means "runs to the end of
    the file" -- the fallback for days consolidated before aidot-webrtc wrote
    timeline sidecars.

    Today has no single file: it carries `segments` instead, each with the
    second-of-day it starts at and how long it runs, for the player to chain
    through. The last one is still being written, so its `dur` is whatever has
    been recorded as of this request -- poll again for more.
    """
    _safe_cam(cam)
    out = []

    camdir = os.path.join(DAILY_DIR, cam)
    if os.path.isdir(camdir):
        for f in os.listdir(camdir):
            m = DAY_RE.match(f)
            if not m:
                continue
            p = os.path.join(camdir, f)
            # aidot-webrtc drops a <day>.json timeline next to the mp4 saying
            # where each of that day's segments landed in the file and what
            # wall-clock second it started at. Without it all we could do is
            # assume the video starts at 00:00:00, which is wrong for any day
            # that didn't record from midnight -- so fall back to that only
            # for files consolidated before the sidecar existed.
            try:
                with open(os.path.join(camdir, m.group(1) + ".json")) as fh:
                    breaks = json.load(fh)
            except (OSError, ValueError):
                breaks = [{"cum": 0, "wall": 0, "dur": None}]
            out.append({
                "date": m.group(1),
                "size": os.path.getsize(p),
                "url": f"/media/daily/{cam}/{f}",
                "live": False,
                "breaks": breaks,
            })

    today = datetime.now(TZ).strftime("%Y%m%d")
    # Segments with no daily file yet: today's, normally -- and, once
    # recording has moved to mediamtx, those of the day of the switch, which
    # the old recorder will never consolidate now. Either way they play as a
    # chain of segments.
    have = {d["date"] for d in out}
    for date in sorted(_segment_dates(cam) - have):
        segs = _today_segments(cam, date)
        if segs:
            names = [os.path.basename(p) for _, p, _ in segs]
            # cheap after the first call: every finished segment's duration is
            # memoised, so this re-probes only the one still growing
            breaks = _build_breaks(os.path.join(RECORD_DIR, cam), names, durs={})
            # The segment being written right now carries no duration of its
            # own: it is muxed fragmented (empty_moov) precisely so it plays
            # before it is closed, which is the same thing as saying its
            # header can't know how long it will be. Take it as running from
            # its start until now -- otherwise the newest few minutes, the
            # ones you actually want when you rewind from live, look absent.
            if date == today and breaks and breaks[-1]["dur"] <= 0:
                now = datetime.now(TZ)
                elapsed = (now.hour * 3600 + now.minute * 60 + now.second
                           - breaks[-1]["wall"])
                breaks[-1]["dur"] = round(max(0.0, min(elapsed, 3600.0)), 2)
            out.append({
                "date": date,
                "size": sum(sz for _, _, sz in segs),
                "url": None,
                "live": date == today,
                "breaks": breaks,
                "segments": [
                    {"url": f"/media/rec/{cam}/{name}",
                     "wall": b["wall"], "dur": b["dur"]}
                    # same length by construction: _build_breaks walks names
                    for name, b in zip(names, breaks, strict=True)
                ],
            })

    # Days mediamtx recorded come from it; the old recorder's fill in the days
    # before the switch until their retention removes them.
    # A day both recorded (the day of the switch) is one chain of segments
    # from both, when the old side is still segments; a consolidated old day
    # is one file and cannot be chained into, so mediamtx's part wins there.
    mtx = _mtx_days(cam)
    if mtx:
        merged = []
        for d in out:
            m = mtx.get(d["date"])
            if m is None:
                merged.append(d)
            elif d.get("segments"):
                m["segments"] = sorted(d["segments"] + m["segments"],
                                       key=lambda x: x["wall"])
                m["breaks"] = _chain_breaks(m["segments"])
                m["size"] += d["size"]
        out = merged + list(mtx.values())

    out.sort(key=lambda x: x["date"], reverse=True)
    return {"camera": cam, "days": out}


def _serve_video(path, request: Request):
    """Serve a local file with HTTP Range support (206 Partial Content),
    needed for the <video> seek bar. FastAPI's StaticFiles does not do this,
    so it's handled by hand here.
    """
    file_size = os.path.getsize(path)
    range_header = request.headers.get("range")
    start, end = 0, file_size - 1

    if range_header:
        m = RANGE_RE.match(range_header)
        if not m:
            raise HTTPException(416, "invalid Range header")
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else file_size - 1
        else:  # suffix range: bytes=-N
            start = max(0, file_size - int(m.group(2)))
            end = file_size - 1
        if start > end or end >= file_size:
            return Response(status_code=416,
                            headers={"Content-Range": f"bytes */{file_size}"})

    length = end - start + 1

    def stream():
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    headers = {
        "Content-Length": str(length),
        "Accept-Ranges": "bytes",
        "Content-Type": "video/mp4",
    }
    if range_header:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        return StreamingResponse(stream(), status_code=206, headers=headers)
    return StreamingResponse(stream(), status_code=200, headers=headers)


@app.get("/media/daily/{cam}/{filename}")
def media_daily(cam: str, filename: str, request: Request):
    _safe_cam(cam)
    if not DAY_RE.match(filename):
        raise HTTPException(400, "bad filename")
    path = os.path.join(DAILY_DIR, cam, filename)
    if not os.path.isfile(path):
        raise HTTPException(404, "not found")
    return _serve_video(path, request)


@app.get("/media/rec/{cam}/{filename}")
def media_rec(cam: str, filename: str, request: Request):
    """One raw segment, including the one currently being recorded -- ffmpeg
    writes these fragmented (empty_moov + frag_keyframe) precisely so they are
    playable before they are closed."""
    _safe_cam(cam)
    if not SEG_RE.match(filename):
        raise HTTPException(400, "bad filename")
    path = os.path.join(RECORD_DIR, cam, filename)
    if not os.path.isfile(path):
        raise HTTPException(404, "not found")
    return _serve_video(path, request)


@app.get("/media/mrec/{cam}/{filename}")
def media_mrec(cam: str, filename: str, request: Request):
    """One mediamtx segment, from disk with Range support so the player can
    seek in it -- including the one still being written (fMP4, playable
    as it grows)."""
    _safe_cam(cam)
    if not PLAYBACK_URL or not MREC_RE.match(filename):
        raise HTTPException(400, "bad filename")
    path = os.path.join(MREC_DIR, cam, filename)
    if not os.path.isfile(path):
        raise HTTPException(404, "not found")
    return _serve_video(path, request)


def _ffmpeg_stream(cmd, stdin_text):
    """Run ffmpeg and yield its stdout. A generator, so ffmpeg starts only
    once the response does: a download cancelled before its first byte (a
    double click, a closed tab) used to leave one running with nobody
    reading it, stuck on a full pipe for good. Closed early or finished,
    the process is always reaped."""
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
    try:
        proc.stdin.write(stdin_text.encode())
        proc.stdin.close()
        while chunk := proc.stdout.read(CHUNK):
            yield chunk
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@app.get("/api/cameras/{cam}/download")
def download(cam: str, day: str, start: float | None = None,
             duration: float | None = None):
    """One mp4 of a whole day (`day` alone) or of a stretch of it (`start`,
    seconds of day, and `duration`), from mediamtx's /get, streamed through.
    Gaps are skipped, not filled: the file holds only what was recorded."""
    _safe_cam(cam)
    if not PLAYBACK_URL:
        raise HTTPException(404, "downloads need PLAYBACK_URL")
    if not DAYNUM_RE.match(day):
        raise HTTPException(400, "bad day")
    midnight = datetime.strptime(day, "%Y%m%d").replace(tzinfo=TZ).timestamp()
    lo = midnight + (start or 0)
    hi = lo + duration if duration else midnight + 86400
    if hi <= lo or hi - lo > MAX_DOWNLOAD_SECONDS:
        raise HTTPException(400, "bad range")
    # the recorded stretches inside the window, clipped to it
    spans = [(max(a, lo), min(b, hi)) for a, b in (_playback_list(cam, lo, hi) or [])
             if b > lo and a < hi]
    if not spans:
        raise HTTPException(404, "nothing recorded in that range")
    first = spans[0][0]
    # /get serves one unbroken stretch: it stops at the first gap. So each
    # stretch is asked for on its own and ffmpeg (already in this image)
    # chains them -- video copied as recorded, the camera's G.711 (stored as
    # PCM) turned into AAC so any player takes the file -- into a fragmented
    # mp4 streamed straight out: no temp file, however long the range.
    urls = [f"{PLAYBACK_URL}/get?" + urllib.parse.urlencode(
        {"path": cam, "start": _iso(a), "duration": f"{b - a:.3f}", "format": "mp4"})
        for a, b in spans]
    listing = "ffconcat version 1.0\n" + "".join(
        f"file '{u}'\n" for u in urls)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
           "-protocol_whitelist", "file,pipe,fd,http,tcp",
           "-f", "concat", "-safe", "0", "-i", "pipe:0",
           "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac",
           "-movflags", "frag_keyframe+empty_moov+default_base_moof",
           "-f", "mp4", "pipe:1"]

    label = datetime.fromtimestamp(first, TZ).strftime("%Y%m%d-%H%M%S")
    return StreamingResponse(_ffmpeg_stream(cmd, listing), media_type="video/mp4",
                             headers={"Content-Disposition":
                                      f'attachment; filename="{cam}-{label}.mp4"'})


@app.get("/media/events/{cam}/{day}/{filename}")
def media_event_snap(cam: str, day: str, filename: str):
    """One event's snapshot. Small and immutable once its event has closed,
    so it is worth letting the browser keep it -- the ribbon asks for the
    same handful of thumbnails on every poll."""
    _safe_cam(cam)
    if not DAYNUM_RE.match(day) or not SNAP_RE.match(filename):
        raise HTTPException(400, "bad filename")
    path = os.path.join(EVENTS_DIR, cam, day, filename)
    if not os.path.isfile(path):
        raise HTTPException(404, "not found")
    with open(path, "rb") as fh:
        return Response(fh.read(), media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=3600"})


app.mount("/", StaticFiles(directory="static", html=True), name="static")

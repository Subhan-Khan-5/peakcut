"""Job pipeline: get video -> audio -> transcript -> AI picks -> rendered clips. One heavy task at a time."""
import collections
import json
import os
import math
import queue
import re
import shutil
import threading
import time
import traceback
import uuid
from pathlib import Path

from . import brain, config, creators, ctx, facecam, games, load, media, quality, render, roman, safe, stopper, streamer, transcribe, usage

STOPPED_CLIP = "Stopped by you before this clip was finished. Press Save and re-make to make it."

class _FairQueue:
    """Whose video is next. Each person has their own line and the lines take turns, so someone who adds ten
    videos does not make everyone else wait behind all ten. Small tasks (re-making one clip) go first."""

    def __init__(self):
        self.cv = threading.Condition()
        self.quick = collections.deque()
        self.lines = {}                       # user -> their waiting videos, oldest first
        self.turn = collections.deque()       # users with something waiting, in the order they will be served
        self.epoch = 0                        # goes up whenever the line moves
        self._pos = (0.0, {})
        self.running = 0                      # videos being worked on right now
        self.last_start = 0.0
        self.held = False                     # videos are waiting only because the machine is near full

    def _room(self) -> bool:
        """May one more video start? One always may. More only while the machine has room, and a few seconds
        after the last one started, so its weight is already showing in the measurements."""
        if self.running == 0:
            return True
        return self.running < config.JOB_WORKERS and time.time() - self.last_start > 6 and not load.busy()

    def done(self):
        with self.cv:
            self.running = max(0, self.running - 1)
            self.cv.notify_all()

    def put(self, item, user=None):
        with self.cv:
            if user is None:
                self.quick.append(item)
            else:
                if user not in self.lines:
                    self.lines[user] = collections.deque()
                    self.turn.append(user)
                self.lines[user].append(item)
            self.epoch += 1
            self.cv.notify()

    def get(self, quick_only=False):
        with self.cv:
            while True:
                if self.quick:
                    self.epoch += 1
                    return self.quick.popleft()
                if not quick_only and self.turn:
                    if self._room():
                        break
                    if not self.held:
                        self.held = True
                        self.epoch += 1
                elif self.held:
                    self.held = False
                    self.epoch += 1
                self.cv.wait(1.0)             # looked at again every second: the line moves the moment there is room
            self.epoch += 1
            self.held = False
            self.running += 1
            self.last_start = time.time()
            user = self.turn.popleft()
            item = self.lines[user].popleft()
            if self.lines[user]:
                self.turn.append(user)
            else:
                del self.lines[user]
            return item

    def ahead(self) -> dict:
        """job id -> how many videos will start before it. Worked out at most once a second."""
        with self.cv:
            if time.time() - self._pos[0] < 1:
                return self._pos[1]
            out, lines, order, n = {}, {u: list(q) for u, q in self.lines.items()}, list(self.turn), 0
            depth = 0
            while order:
                nxt = []
                for u in order:
                    if depth < len(lines[u]):
                        out[lines[u][depth][1]] = n
                        n += 1
                        if depth + 1 < len(lines[u]):
                            nxt.append(u)
                order, depth = nxt, depth + 1
            self._pos = (time.time(), out)
            return out


_q = _FairQueue()
_live_q: "queue.Queue" = queue.Queue()   # live clips never wait behind a long video
_jobs: dict = {}
_by_user: dict = {}                       # user -> {job id: job}: listing one person's videos never scans everyone's
_lock = threading.RLock()
on_clip_ready: list = []   # callbacks (job, clip), run once when a clip first finishes

DEFAULTS = {"max_clips": 6, "min_len": 15, "max_len": 60, "style": "bounce", "layout": "blur", "quality": 720,
            "range_start": None, "range_end": None, "captions": True, "exact": False, "caption_lang": "en", "split": None, "streamer": False,
            "streamer_target": 30, "streamer_direction": ""}
CAPTION_LANGS = {"en": "English"}      # the languages captions can be made in (more can be added here)


MAX_CLIP = 20 * 60      # the longest one clip may be, in seconds (exact times, the editor, live)
LIMITS = {"max_clips": (1, 20), "min_len": (5, 120), "max_len": (10, MAX_CLIP), "quality": (360, 1080)}


def clean_options(options) -> dict:
    """Only known settings, each inside its allowed range. Raises ValueError on nonsense."""
    out = {}
    for k, v in (options if isinstance(options, dict) else {}).items():
        if k == "streamer_target":
            if type(v) is not int or v not in streamer.TARGETS:
                raise ValueError("Choose a supported target length.")
            out[k] = v
            continue
        if k == "streamer_direction":
            if not isinstance(v, str) or len(v) > 1200:
                raise ValueError("Editing notes can be up to 1200 characters.")
            out[k] = v.strip()
            continue
        if k == "split":
            out[k] = render.clean_split(v)
            continue
        if k == "caption_lang":
            if v not in CAPTION_LANGS:
                raise ValueError("Captions can't be made in that language yet.")
            out[k] = v
            continue
        if k in ("captions", "exact", "streamer"):
            if not isinstance(v, bool):
                raise ValueError({"captions": "Captions", "exact": "Exact times", "streamer": "Streamer Edit"}[k] + " must be on or off.")
            out[k] = v
            continue
        if k not in DEFAULTS or v in ("", None):
            continue
        if k in LIMITS:
            lo, hi = LIMITS[k]
            v = max(lo, min(hi, int(float(v))))
        elif k == "style":
            v = v if v in render.STYLES else DEFAULTS["style"]
        elif k == "layout":
            v = v if v in render.LAYOUTS else DEFAULTS["layout"]
        else:                                    # range_start, range_end: seconds into the video
            v = float(v)
            if not math.isfinite(v) or v < 0:
                raise ValueError("That part of the video isn't valid.")
        out[k] = v
    if out.get("range_end") is not None and out["range_end"] <= out.get("range_start", 0):
        raise ValueError("The end of the chosen part must be after its start.")
    if out.get("streamer") and out.get("exact"):
        raise ValueError("Choose either Streamer Edit or exact times.")
    if out.get("exact"):
        # One clip cut at exactly the times given: no AI picks it. It needs both ends, and the same length
        # limits as a clip moved by hand in the editor.
        if out.get("range_end") is None:
            raise ValueError("To cut exact times, fill in both From and To.")
        if not 3 <= out["range_end"] - out.get("range_start", 0) <= MAX_CLIP:
            raise ValueError("An exact clip can be 3 seconds to 20 minutes long.")
    return out


def job_dir(jid) -> Path:
    return Path(_jobs[jid]["dir"])


HIDDEN = ("dir", "user", "source_path", "recover")


def public(job) -> dict:
    """What the browser may see: no server paths, no owner id."""
    out = {k: v for k, v in job.items() if k not in HIDDEN}
    out["source"] = {k: v for k, v in job["source"].items() if k != "path"}
    out["clips"] = [{**{k: v for k, v in c.items() if k not in ("src", "fixed_words", "fixed_for", "heard_words", "heard_for", "streamer_plan")},
                     **({"streamer_edit": True, "edit_plan": c["streamer_plan"]} if c.get("streamer_plan") else {})} for c in job["clips"]]
    ai = job.get("ai") or {}
    out["ai"] = {"tokens": ai.get("tokens", 0), "note": ai.get("note", ""), "used": bool(ai.get("model"))}   # never the model, never raw errors
    if job.get("status") == "queued":
        n = _q.ahead().get(job["id"])
        if n:
            out["stage"] = (f"High demand right now: {n} video{'s' if n != 1 else ''} ahead of yours" if _q.held else
                            f"Waiting in line: {n} video{'s' if n != 1 else ''} ahead of yours")
        elif n == 0 and _q.held:
            out["stage"] = "High demand right now: yours is next"
    return out


def save(job):
    ctx.bump(job.get("user"))
    with _lock:
        d = Path(job["dir"])
        for _ in range(5):
            try:
                text = json.dumps(job, indent=1)
                break
            except RuntimeError:  # changed mid-dump by another thread
                time.sleep(0.05)
        else:
            return
        tmp = d / "job.json.tmp"
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(d / "job.json")


def _set(job, **kw):
    with _lock:
        job.update(kw)
    save(job)


def _remap(path, folder: Path):
    """Paths saved before data moved into per-user folders (or on another machine): find the file by name."""
    if path and not Path(path).exists():
        cand = folder / Path(str(path).replace("\\", "/")).name
        if cand.exists():
            return str(cand)
    return path


def _load_file(f: Path, uid: str):
    try:
        job = json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    job.update(dir=str(f.parent), user=uid)
    job.setdefault("kind", "video")
    job.setdefault("creator", None)
    job.setdefault("options", {}).setdefault("captions", True)
    if job.get("source_path"):
        job["source_path"] = _remap(job["source_path"], f.parent)
    if job.get("source", {}).get("path"):
        job["source"]["path"] = _remap(job["source"]["path"], f.parent)
    if job.get("status") in ("queued", "running") and job.get("kind") != "live":
        # Picked up again as soon as the server is back (jobs.start), from the last finished part of the transcript.
        job.update(status="queued", stage="Picking up where it stopped", error=None, resume=True)
    if job.get("status") == "live":
        job.update(status="done", stage="Recording paused by a server update", was_live=True)
    buffered = job.get("kind") == "live" and any((f.parent / "buffer").glob("*.ts"))
    for c in job.get("clips", []):
        c.setdefault("captions", job["options"]["captions"])
        if c.get("src"):
            c["src"] = _remap(c["src"], f.parent / "clips")
        if c.get("status") in ("rendering", "queued"):
            if buffered and not c.get("src"):
                c["status"] = "queued"  # the stream is still on disk: live.recover() finishes these
                job["recover"] = True
            elif job.get("resume"):
                c["status"] = "queued"  # the video is being picked up again: this clip is made then
            elif job.get("kind") != "live" and (f.parent / "words.json").is_file():
                c["status"] = "queued"  # a single clip being re-made: jobs.start() makes it again
                job.setdefault("remake", []).append(c["id"])
            else:
                c.update(status="error", error="Interrupted by a restart. Open it and press Save and re-make.")
    _jobs[job["id"]] = job
    _by_user.setdefault(uid, {})[job["id"]] = job


def load_user(uid: str):
    d = config.USERS_DIR / uid
    for f in list((d / "jobs").glob("*/job.json")) + list((d / "creators").glob("*/*/*/job.json")):
        _load_file(f, uid)


def load_all():
    for d in config.USERS_DIR.iterdir():
        if d.is_dir():
            load_user(d.name)


def all_jobs() -> list:
    """Every user's jobs. Only for background work; never send this to a browser."""
    with _lock:
        return list(_jobs.values())


def list_jobs():
    u = ctx.uid()
    with _lock:
        return sorted((dict(j) for j in _by_user.get(u, {}).values()), key=lambda j: -j["created"])


def get(jid):
    """The job, only if it belongs to whoever this code is running for."""
    job = _jobs.get(jid)
    return job if job and job["user"] == ctx.uid() else None


def busy_count() -> int:
    u = ctx.uid()
    return sum(1 for j in list(_by_user.get(u, {}).values()) if j["kind"] == "video" and j["status"] in ("queued", "running"))


def waiting_total() -> int:
    return sum(1 for j in list(_jobs.values()) if j["kind"] == "video" and j["status"] == "queued")


def queue_epoch() -> int:
    return _q.epoch


def running_now() -> int:
    return _q.running


def create(source: dict, options: dict, enqueue=True, creator=None, kind="video") -> dict:
    jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:10]
    c = creators.get(creator) if creator else None
    if c:
        d = creators.root(c["id"]) / ("live" if kind == "live" else "videos") / jid
        base = {**DEFAULTS, **{k: c[k] for k in ("max_clips", "min_len", "max_len", "style", "layout", "captions")},
                "split": c.get("split")}         # the creator's own split screen parts, if they saved some
    else:
        d, base, creator = config.user_dir(ctx.uid()) / "jobs" / jid, dict(DEFAULTS), None
    opts = {**base, **clean_options(options)}
    if opts["streamer"] and source["type"] != "file":
        raise ValueError("Streamer Edit needs an uploaded video file.")
    if opts["min_len"] >= opts["max_len"]:
        opts["min_len"] = max(5, opts["max_len"] - 5)
    job = {"id": jid, "user": ctx.uid(), "kind": kind, "creator": creator, "dir": str(d), "created": time.time(), "source": source,
           "options": opts, "status": "queued", "stage": "Waiting", "progress": 0.0,
           "title": source.get("name", ""), "uploader": "", "duration": 0, "clips": [], "error": None, "ai": {}}
    d.mkdir(parents=True)
    with _lock:
        _jobs[jid] = job
        _by_user.setdefault(job["user"], {})[jid] = job
    save(job)
    if enqueue:
        _q.put(("job", jid, None), user=job["user"])
    return job


def enqueue(job):
    save(job)
    _q.put(("job", job["id"], None), user=job["user"])


def submit(fn):
    """Run any heavy task (a render, a cleanup) on the single worker, in order."""
    _q.put(("fn", ctx.bind(fn), None))


def submit_live(fn):
    """Live-stream renders and cleanups: their own worker, so a long video can never hold them up."""
    _live_q.put(ctx.bind(fn))


def _live_worker():
    while True:
        fn = _live_q.get()
        try:
            fn()
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def delete(jid):
    with _lock:
        job = _jobs.pop(jid, None)
        if job:
            _by_user.get(job["user"], {}).pop(jid, None)
    if job:
        stopper.stop(jid)                 # end anything still working on it before its folder goes
        stopper.clear(jid)
        ctx.bump(job["user"])
        shutil.rmtree(job["dir"], ignore_errors=True)
    return bool(job)


def stop(jid):
    """The Stop button: end the work on this video now. Clips already made are kept."""
    job = _jobs[jid]
    making = [c for c in job["clips"] if c.get("status") in ("queued", "rendering")]
    if job["status"] not in ("queued", "running") and not making:
        raise ValueError("Nothing is being made for this video right now.")
    stopper.stop(jid)
    if job["status"] == "queued":         # never started: the worker will pass it by
        _finish_stopped(job)
        stopper.clear(jid)
    elif job["status"] != "running":      # only clips being re-made: the clip already being made ends itself
        for c in making:
            if c["status"] == "queued":
                c.update(status="error", error=STOPPED_CLIP)
        save(job)


def _finish_stopped(job):
    """How a stopped video is left: the clips that were made stay; the rest say they were stopped."""
    for c in job["clips"]:
        if c.get("status") in ("queued", "rendering"):
            c.update(status="error", error=STOPPED_CLIP)
    made = sum(c.get("status") == "done" for c in job["clips"])
    if made:
        _set(job, status="done", error=None, progress=1.0,
             stage=f"Stopped by you, {made} clip{'s' if made != 1 else ''} made")
    else:
        _set(job, status="error", error="Stopped by you.", stage="Stopped")
    creators.log(job["creator"], f"Video stopped by you: {job.get('title') or job['source'].get('name') or job['id']}")


def request_render(jid, cid, changes: dict):
    job = _jobs[jid]
    clip = next(c for c in job["clips"] if c["id"] == cid)
    new = dict(clip)
    if "edit_plan" in changes and clip.get("streamer_plan"):
        plan = streamer.clean_plan(changes["edit_plan"], clip["start"], clip["end"])
        plan["has_audio"] = clip["streamer_plan"].get("has_audio", True)
        new["streamer_plan"] = plan
    if "captions" in changes:
        new.update(clean_options({"captions": changes["captions"]}))
    for k in ("start", "end"):
        if k in changes and not clip.get("streamer_plan"):
            new[k] = round(float(changes[k]), 2)
    if "src_offset" in clip:  # live clip: can only move inside the saved piece of stream
        new["start"] = max(new["start"], clip["src_offset"])
        new["end"] = min(new["end"], clip["src_end"])
    if not (math.isfinite(new["start"]) and math.isfinite(new["end"])) or new["start"] < 0:
        raise ValueError("Those times aren't valid.")
    if not clip.get("streamer_plan") and not 3 <= new["end"] - new["start"] <= MAX_CLIP:
        raise ValueError("A clip can be 3 seconds to 20 minutes long.")
    for k in ("hook", "title", "description", "style", "layout"):
        if k in changes:
            new[k] = str(changes[k])[:{"hook": 60, "title": 100, "description": 2000}.get(k, 20)]
    if new.get("style") not in render.STYLES:
        new["style"] = DEFAULTS["style"]
    if new.get("layout") not in render.LAYOUTS:
        new["layout"] = DEFAULTS["layout"]
    if "split" in changes:
        new["split"] = render.clean_split(changes["split"])
    if job.get("status") not in ("queued", "running"):
        stopper.clear(jid)                # a new request after a stop: let it run
    with _lock:
        if clip.get("status") in ("queued", "rendering"):
            raise ValueError("This clip is already queued for rendering.")
        clip.update(new, status="queued")
        if clip.get("streamer_plan"):
            job.update(status="done", stage="Rendering the streamer edit", error=None)
        save(job)
        _q.put(("clip", jid, cid))


def render_one(job, clip, words):
    d = Path(job["dir"])
    clip["status"] = "rendering"
    save(job)
    try:
        if not clip.get("src") and not job.get("source_path"):
            _piece_again(job, clip)
        off = clip.get("src_offset", 0.0)
        src = Path(clip["src"]) if clip.get("src") else Path(job["source_path"])
        if not clip.get("src"):
            clip["end"] = min(clip["end"], job["duration"])
        local = dict(clip, start=clip["start"] - off, end=clip["end"] - off, hook=roman.to_roman(clip.get("hook") or ""))
        if clip.get("streamer_plan"):
            out = streamer.render_edit(src, d / "clips", clip["id"], local,
                                       words if clip.get("captions", True) else [], job["width"], job["height"])
        else:
            near = _caption_words(job, clip, words, off, src) if clip.get("captions", True) else []
            out = render.render_clip(src, d / "clips", clip["id"], local, near, job["width"], job["height"])
        clip.update(out, status="done", version=clip.get("version", 0) + 1, error=None)
        post = {k: clip[k] for k in ("title", "description", "hashtags", "hook", "start", "end", "score")}
        (d / "clips" / f"{clip['id']}.json").write_text(json.dumps(post, indent=1), encoding="utf-8")
        if clip["version"] == 1:
            clip.setdefault("made_at", time.time())
            creators.log(job["creator"], f"Clip ready (score {clip['score']}): {clip['title'] or clip['hook']}")
            save(job)
            for fn in on_clip_ready:
                try:
                    fn(job, clip)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
    except Exception as e:  # noqa: BLE001
        if stopper.stopping(job["id"]):
            clip.update(status="error", error=STOPPED_CLIP)
        else:
            clip.update(status="error", error=safe.friendly(e, 400))
            creators.log(job["creator"], f"Clip failed: {safe.friendly(e, 200)}")
    save(job)


_EN_COMMON = set("""the a an and to of i you it is in that this we he she they was for on are with be have not do at but
so what my me your just like know get go oh yeah no all can there one up out if about now got don't it's i'm that's
gonna right okay ok here let's come see look go yes well think want did were his her them our its then when how why
who will would could""".split())


def _looks_english(words) -> bool:
    """Is this list of words (from our English speech model) really English? On speech in another language the
    model still writes "words", but almost none of them are the small words every English sentence is full of."""
    ws = [re.sub(r"[^a-z']", "", w["w"].lower()) for w in words]
    ws = [w for w in ws if w]
    return len(ws) >= 6 and sum(w in _EN_COMMON for w in ws) / len(ws) >= 0.2


def _hear_clip(job, clip, src, off):
    """Our own English speech model on just this clip's sound. Kept on the clip, so a re-make reuses it."""
    span = [round(clip["start"], 2), round(clip["end"], 2)]
    if clip.get("heard_for") == span and clip.get("heard_words") is not None:
        return clip["heard_words"]
    wav = Path(job["dir"]) / f"{clip['id']}.heard.wav"
    try:
        media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, clip['start'] - off):.2f}", "-t", f"{clip['end'] - clip['start']:.2f}",
                   "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
        heard = [dict(w, s=round(w["s"] + clip["start"], 2), e=round(w["e"] + clip["start"], 2))
                 for w in transcribe.transcribe(media.load_audio(wav))]
    finally:
        wav.unlink(missing_ok=True)
    clip.update(heard_words=heard, heard_for=span)
    return heard


def _caption_words(job, clip, words, off, src=None):
    want = clip.get("caption_lang") or (job.get("options") or {}).get("caption_lang") or "en"
    lang = job.get("lang") or ""
    span = [round(clip["start"], 2), round(clip["end"], 2), want + "3"]   # "3": captions made in the chosen language
    raw = [w for w in words if clip["start"] - 1 <= w["s"] <= clip["end"] + 1]
    if want == "en" and brain.needs_translation(lang) and src is not None:
        # The transcript came from YouTube in another language. YouTube sometimes labels an English video wrongly
        # (a GTA video once came back as Arabic), so the clip is first listened to by our own English model.
        try:
            heard = _hear_clip(job, clip, src, off)
        except Exception:  # noqa: BLE001 - not heard: go on with what YouTube gave
            heard = []
        if _looks_english(heard):
            raw, lang = heard, "en"
    if clip.get("fixed_for") == span and clip.get("fixed_words") and not any(
            roman.needs_roman(w.get("w", "")) for w in clip["fixed_words"]):
        raw = clip["fixed_words"]          # already made for this exact span: no second AI call
    elif clip.get("manual"):
        # No AI: English as heard. Speech in another language gets YouTube's English captions if there are any,
        # and otherwise none at all: that is better than its words spelled out in English letters.
        if want == "en" and brain.needs_translation(lang):
            try:
                raw = _english_part(job, clip) or []
            except Exception:  # noqa: BLE001
                raw = []
    else:
        try:
            usage.set_context(job.get("creator"), job.get("title") or "")
            raw = brain.english_captions(raw, lang, job.get("title") or "",
                                         youtube_english=lambda: _english_part(job, clip))
            clip.update(fixed_words=raw, fixed_for=span)
        except Exception:  # noqa: BLE001 - captions still render with the words as heard
            pass
    # the last word on it: whatever was said, nothing is drawn in Hindi or Urdu script
    return [dict(w, s=w["s"] - off, e=w["e"] - off) for w in roman.words(raw)]


CLIP_MINUTES = float(config.env("PEAKCUT_CLIP_MINUTES", "15"))     # the longest a short clip may take to make


def _clip_allowance(clip) -> float:
    """Seconds one clip may take to make: CLIP_MINUTES, plus time in step with its length, since a 20 minute clip
    has far more to download and encode than a 30 second one."""
    length = max(0.0, float(clip.get("end", 0)) - float(clip.get("start", 0)))
    return CLIP_MINUTES * 60 + 4 * length


def _wait_for_clips(job, futures, began, workers):
    """Wait for a video's clips, but not for ever. A clip that hangs (a download that stalls, an encoder that
    freezes) used to keep the whole video "in progress", and no other clip could be re-made. Now it is marked as
    failed after CLIP_MINUTES and the video finishes with the clips that did work."""
    left, given_up = list(futures), 0
    late = "This clip took too long and was stopped. Open it and press Save and re-make to try again."
    while left:
        stopper.check(job["id"])
        still = []
        for f, clip in left:
            if f.done():
                f.result()
                continue
            t = began.get(clip["id"])
            if (t and time.time() - t > _clip_allowance(clip)) or (not t and given_up >= workers):
                given_up += 1
                clip.update(status="error", error=late)
                creators.log(job["creator"], f"Clip stopped after {CLIP_MINUTES:g} minutes: {clip.get('title') or clip.get('hook') or clip['id']}")
                save(job)
                continue
            still.append((f, clip))
        left = still
        if left:
            time.sleep(1)


def _english_part(job, clip):
    """YouTube's English captions for just this clip, for a video in another language. Fetched once per video."""
    if (job.get("source") or {}).get("type") != "url":
        return None
    f = Path(job["dir"]) / "words_en.json"
    if f.is_file():
        en = json.loads(f.read_text(encoding="utf-8"))
    else:
        try:
            en = media.youtube_english_words(job["source"]["url"]) or []
        except Exception:  # noqa: BLE001 - YouTube often refuses its translations: the AI translates instead
            en = []
        f.write_text(json.dumps(en), encoding="utf-8")       # asked once per video, refused or not
    return [w for w in en if clip["start"] - 0.5 <= w["s"] <= clip["end"] + 0.5]


LONG_VIDEO = 40 * 60   # above this, fetch only the pieces that become clips
PAD = 8                # seconds kept either side of a fetched piece, so clips can be re-trimmed


def _piece_again(job, clip):
    """Remaking a clip whose own piece of the video was never fetched (its first try failed) and whose whole video
    is not here: fetch the piece now, cut exactly at the asked time, so no sound matching is needed."""
    src = job.get("source") or {}
    if src.get("type") != "url" or not src.get("url"):
        raise RuntimeError("The original video is no longer here, so this clip can't be made again. Add the video again.")
    d = Path(job["dir"])
    want = max(0.0, clip["start"] - PAD)
    until = clip["end"] + PAD if not job.get("duration") else min(job["duration"], clip["end"] + PAD)
    try:
        piece = media.download_section(src["url"], d / "clips", f"{clip['id']}.src", want, until,
                                       int(job["options"]["quality"]), exact=True)
        meta = media.probe(piece)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Could not fetch this part of the video: {safe.friendly(e, 250)}") from e
    clip.update(src=str(piece), src_offset=round(want, 2), src_end=round(want + meta["duration"], 2))
    clip["end"] = min(clip["end"], clip["src_end"])
    job.setdefault("width", meta["width"])
    job.setdefault("height", meta["height"])


def _fetch_piece(job, clip, full_audio):
    """Long videos: download just this clip's stretch and pin down exactly where it starts."""
    d = Path(job["dir"])
    o = job["options"]
    try:
        want = max(0.0, clip["start"] - PAD)
        piece = media.download_section(job["source"]["url"], d / "clips", f"{clip['id']}.src", want,
                                       min(job["duration"], clip["end"] + PAD), int(o["quality"]))
        wav = d / "clips" / f"{clip['id']}.wav"
        media.extract_audio(piece, wav)
        part = media.load_audio(wav)
        wav.unlink(missing_ok=True)
        meta = media.probe(piece)
        off = media.find_offset(full_audio, part, want)
        clip.update(src=str(piece), src_offset=round(off, 2), src_end=round(off + meta["duration"], 2))
        clip["start"], clip["end"] = max(clip["start"], clip["src_offset"]), min(clip["end"], clip["src_end"])
        job.setdefault("width", meta["width"])
        job.setdefault("height", meta["height"])
    except Exception as e:  # noqa: BLE001
        clip.update(status="error", error=f"Could not fetch this part of the video: {safe.friendly(e, 250)}")


BLOCK = 10 * 60         # long videos are transcribed and clipped one block at a time
PROGRESSIVE_FROM = 20 * 60


def _covers(words: list, start: float, end: float) -> bool:
    """Is a borrowed transcript good enough to find clips with? It has to reach the end of the part being clipped
    and have a normal amount of talking in it; otherwise our own model writes the transcript."""
    inside = [w for w in words if start <= w["s"] <= end]
    minutes = max(0.5, (end - start) / 60)
    return len(inside) >= 25 * minutes and inside[-1]["s"] >= start + 0.85 * (end - start)


def _facecam(job) -> list | None:
    """Where the webcam is in the source: once for the whole video, for every clip of it.

    Only a sure answer is used. A box that is a scoreboard drawn over the game would
    put a picture of a scoreboard in the corner of the clip. One frame is also shown to
    the AI, which tells a person from a game character better than any measurement can;
    what it says is measured again on the picture, so it cannot do any harm."""
    path = job.get("source_path")
    if not path or not Path(path).is_file():
        return None
    try:
        box = facecam.detect(path, ask=brain.look_for_facecam)
    except Exception:  # noqa: BLE001 - a missing facecam is not a failure
        return None
    if not box or box.get("conf") != "high":
        return None
    job["facecam"] = [box["x"], box["y"], box["w"], box["h"]]
    return job["facecam"]



def _streamer_job(job, audio, lo, hi, src, has_audio):
    d = Path(job["dir"])
    start, end = lo / 16000, hi / 16000
    options = job["options"]
    target = options.get("streamer_target", 30)
    _set(job, stage="Writing the transcript", progress=0.15)

    def progress(p):
        stopper.check()
        _set(job, progress=0.15 + 0.45 * p)

    words = [dict(w, s=w["s"] + start, e=w["e"] + start)
             for w in transcribe.transcribe(audio[lo:hi], progress)] if audio is not None else []
    (d / "words.json").write_text(json.dumps(words), encoding="utf-8")
    stopper.check()
    _set(job, stage="Planning the streamer edit", word_count=len(words), progress=0.62)
    note = ""
    try:
        plan, model, tokens = streamer.plan(words, start, end, src, target=target,
                                            direction=options.get("streamer_direction", ""))
    except RuntimeError:
        stopper.check()
        plan = streamer._single_take(start, min(end, start + (target or streamer.MAX_SOURCE)))
        model, tokens = None, 0
        note = "Automatic shot suggestions were unavailable. Preview the source and set the cuts you want."
    plan["has_audio"] = has_audio
    stopper.check()
    clip = brain._tidy({"title": job["title"], "reason": "Streamer Edit"}, start, end)
    clip.update(id="clip01", style="hype", layout="blur", captions=options["captions"],
                streamer_plan=plan, status="draft", version=0)
    _set(job, status="done", stage="Ready to review", progress=1.0, error=None,
         clips=[clip], ai={"model": model, "tokens": tokens, "note": note})


def _run_job(job):
    import math
    from concurrent.futures import ThreadPoolExecutor
    d = Path(job["dir"])
    o = job["options"]
    src = job["source"]
    # Which game this is: what the creator set, or what the title says. It decides the extra rules the AI
    # reads and the tags every post carries.
    game = job.get("game") or ""
    if not game and job.get("creator"):
        try:
            game = (creators.get(job["creator"]) or {}).get("game") or ""
        except Exception:  # noqa: BLE001
            game = ""
    if not game:
        game = games.detect(job["title"], src.get("name"))[0] or ""
    if game and job.get("game") != game:
        job["game"] = game
    t0 = time.time()
    notes = []
    face = False       # where the webcam is in the source, found once; False means not looked for yet
    usage.set_context(job["creator"], job["title"] or src.get("name"))
    resuming = bool(job.pop("resume", False)) and (d / "words.json").is_file()
    if resuming:   # after a restart: keep the transcript parts, clips and AI answers already made, and carry on
        _set(job, status="running", stage="Picking up where it stopped", error=None)
    else:
        _set(job, status="running", stage="Getting the audio", progress=0.03, error=None, clips=[], ai={}, done_blocks=0)
    streamer_info = media.probe(Path(src["path"]), allow_silent=True) if o.get("streamer") else None
    short = streamer_info is not None and streamer_info["duration"] < streamer.SHORT_SOURCE
    if streamer_info and not (streamer.MIN_SOURCE <= streamer_info["duration"] <= streamer.MAX_SOURCE):
        raise RuntimeError("Upload a video between 1 second and 10 minutes for Streamer Edit.")
    needs_transcript = not streamer_info or (streamer_info["has_audio"] and (
        o.get("captions", True) or bool(o.get("streamer_target", 30))))
    if needs_transcript and not short and not transcribe.model_ready() and not transcribe.REMOTE:
        from . import fetch_model
        _set(job, stage="Getting the speech model (one time, about 480 MB)")
        fetch_model.ensure()
        _set(job, stage="Getting the audio")
    fetch = ThreadPoolExecutor(1)
    video = None
    if src["type"] == "url":
        meta = media.info(src["url"])
        if meta["kind"] != "video":
            raise RuntimeError("That link is a channel or playlist, not a single video. Paste the link of one video.")
        if ((o["range_end"] or meta["duration"]) - (o["range_start"] or 0)) > config.MAX_VIDEO_HOURS * 3600:
            raise RuntimeError(f"That is longer than {config.MAX_VIDEO_HOURS:g} hours. Choose a shorter part of it under Options.")
        if meta["is_live"]:
            raise RuntimeError("This link is a live stream, so it would never finish downloading. Open the creator, "
                               "put this link under Setup, and press Start recording instead.")
        _set(job, title=meta["title"], uploader=meta["uploader"], duration=meta["duration"])
        if not job.get("thumb") and media.save_thumb(d, url=src["url"]):
            _set(job, thumb=True)
        usage.set_context(job["creator"], meta["title"])
        span = (o["range_end"] or meta["duration"]) - (o["range_start"] or 0)
        # A long video is fetched in pieces, one per clip, even when only a short part of it was chosen: a 75 second
        # cut from an 11 hour stream must not download all 11 hours (that once took longer than a clip is allowed).
        pieces = span > LONG_VIDEO or meta["duration"] > LONG_VIDEO or meta["duration"] <= 0
        if not pieces:  # shorter video: fetch all of it in the background while the audio is worked on
            video = fetch.submit(ctx.bind(media.download), src["url"], d, int(o["quality"]))
        stopper.check()
        audio_file = media.download_audio(src["url"], d, lambda p: _set(job, progress=0.03 + 0.1 * p))
    else:
        pieces, audio_file = False, Path(src["path"])
        info = streamer_info or media.probe(audio_file)
        if info["duration"] > config.MAX_VIDEO_HOURS * 3600:
            raise RuntimeError(f"That video is longer than {config.MAX_VIDEO_HOURS:g} hours, which is the limit.")
        _set(job, source_path=str(audio_file), width=info["width"], height=info["height"], duration=info["duration"])
        if not job.get("thumb") and media.save_thumb(d, video=audio_file):
            _set(job, thumb=True)
    stopper.check()
    wav = d / "audio.wav"
    audio = None
    if needs_transcript and (not short or transcribe.model_ready() or transcribe.REMOTE):
        media.extract_audio(audio_file, wav)
        audio = media.load_audio(wav)
        wav.unlink(missing_ok=True)
    if streamer_info:
        lo = int((o["range_start"] or 0) * 16000)
        hi = int(min(job["duration"], o["range_end"] or job["duration"]) * 16000)
        if hi - lo < streamer.MIN_SOURCE * 16000:
            raise RuntimeError("Choose at least 1 second of video for Streamer Edit.")
        _streamer_job(job, audio, lo, hi, audio_file, streamer_info["has_audio"])
        return
    if src["type"] == "url":
        audio_file.unlink(missing_ok=True)
    if not job["duration"]:
        job["duration"] = len(audio) / 16000
    lo = int((o["range_start"] or 0) * 16000)
    hi = min(len(audio), int(o["range_end"] * 16000)) if o["range_end"] else len(audio)
    span = (hi - lo) / 16000
    exact = bool(o.get("exact"))         # one clip at the times given, no AI
    if exact and span < 3:
        raise RuntimeError(f"The times you chose are past the end of the video, which is "
                           f"{int(job['duration'] // 60)}:{int(job['duration'] % 60):02d} long.")
    db = media.loudness_per_second(audio[lo:hi])

    vlock, vstate = threading.Lock(), {}

    def whole_video():
        """Wait for the background download once; retry it, or give up and use pieces."""
        with vlock:
            if "path" not in vstate:
                path = None
                try:
                    path = video.result()
                except Exception as e:  # noqa: BLE001 - sites sometimes refuse a download
                    notes.append(f"Video download refused once ({str(e)[-80:]}), retrying")
                    try:
                        path = media.download(src["url"], d, int(o["quality"]))
                    except Exception as e2:  # noqa: BLE001
                        notes.append(f"Whole-video download failed ({str(e2)[-80:]}), fetching clip parts instead")
                if path:
                    info = media.probe(path)
                    job.update(source_path=str(path), width=info["width"], height=info["height"])
                vstate["path"] = path
            return vstate["path"]

    own_words = {}  # clip id -> (from, to, words): our own model's words for just that clip

    began = {}      # clip id -> when work on it started

    def make(clip, words_now):
        if stopper.stopping(job["id"]) or clip.get("status") != "queued":
            if clip.get("status") in ("queued", "rendering"):
                clip.update(status="error", error=STOPPED_CLIP)
            return                        # the video was stopped before this clip's turn came
        began[clip["id"]] = time.time()
        if src["type"] == "url" and (pieces or not whole_video()):
            _fetch_piece(job, clip, audio)
        if clip["status"] != "error" and clip.get("captions", True) and yt and yt[1].lower().startswith("en"):
            # The clip was found with YouTube's transcript. What is shown on screen comes from our own model,
            # run on just this clip: full punctuation, nothing blanked out, timings to the word.
            a0, b0 = max(lo, int((clip["start"] - 1.5) * 16000)), min(hi, int((clip["end"] + 1.5) * 16000))
            try:
                tw = [dict(w, s=round(w["s"] + a0 / 16000, 2), e=round(w["e"] + a0 / 16000, 2)) for w in transcribe.transcribe(audio[a0:b0])]
            except Exception:  # noqa: BLE001 - the clip is still made, with YouTube's words
                tw = []
            if len(tw) >= 3:
                own_words[clip["id"]] = (a0 / 16000, b0 / 16000, tw)
                words_now = tw
        if clip["status"] != "error":
            render_one(job, clip, words_now)

    def add_clip(c, face):
        """Queue one clip (times already in seconds of the whole video) and return what is known of the webcam."""
        c.update(id=f"clip{len(job['clips']) + 1:02d}", style=o["style"], layout=o["layout"],
                 captions=o.get("captions", True), caption_lang=o.get("caption_lang", "en"), split=o.get("split"),
                 status="queued", version=0)
        # Only the gameplay layout uses a webcam, so it is only looked for then, and only once: a
        # stream with no webcam is not looked for again on every clip of it.
        if o["layout"] == "gameplay" and face is False:
            face = _facecam(job)
        if face:
            c["facecam"] = face
        job["clips"].append(c)
        futures.append((renders.submit(ctx.bind(make), c, list(words)), c))
        return face

    cpus = os.cpu_count() or 4
    renders = ThreadPoolExecutor(2 if cpus < 8 else min(6, cpus // 6))  # more clips made at once on a bigger machine
    futures = []
    step = BLOCK * 16000 if span > PROGRESSIVE_FROM else hi - lo
    blocks = [(x, min(hi, x + step)) for x in range(lo, hi, step)] or [(lo, hi)]
    words, tokens, model = [], 0, None
    done_blocks = 0
    yt = None
    if src["type"] == "url" and config.YT_TRANSCRIPT and media.is_youtube(src["url"]):
        try:
            yt = media.youtube_words(src["url"])
        except Exception:  # noqa: BLE001 - no transcript to borrow: ours is written as usual
            yt = None
        if yt and not _covers(yt[0], lo / 16000, hi / 16000):
            yt = None
        job["transcript_from"] = "youtube" if yt else "own"
        job["lang"] = yt[1] if yt else ""          # the language spoken, when YouTube says (decides the captions)
    if resuming:
        try:
            words = json.loads((d / "words.json").read_text(encoding="utf-8"))
        except ValueError:
            words = []
        done_blocks = min(int(job.get("done_blocks", 0)), len(blocks)) if words else 0
        tokens, model = int((job.get("ai") or {}).get("tokens", 0)), (job.get("ai") or {}).get("model")
        if done_blocks < len(blocks):     # words past the last finished part are transcribed again
            cut = blocks[done_blocks][0] / 16000
            words = [w for w in words if w["s"] < cut]
        for c in job["clips"]:            # clips found before the restart that were not finished yet
            if c.get("status") not in ("done", "error"):
                c["status"] = "queued"
                futures.append((renders.submit(ctx.bind(make), c, list(words)), c))
        save(job)
    # The transcript of the next part is written while the AI is still reading this one (the AI is a wait on the
    # network, the transcript is work on this machine), so neither waits for the other.
    ahead = ThreadPoolExecutor(2, thread_name_prefix="ahead")
    heard, now_on = {}, [done_blocks]

    def hear(i):
        if i < len(blocks) and i >= done_blocks and i not in heard:
            a_, b_ = blocks[i]
            last = [0.0]

            def tp(p, i=i, a_=a_, b_=b_):
                stopper.check()                                 # Stop pressed: this part's transcript ends here
                if now_on[0] == i and p - last[0] > 0.05:      # only the part being shown moves the bar
                    last[0] = p
                    _set(job, progress=max(job["progress"], 0.14 + 0.78 * ((a_ - lo) + p * (b_ - a_)) / max(1, hi - lo)))
            heard[i] = ahead.submit(ctx.bind(transcribe.transcribe), audio[a_:b_], tp)

    # The ad breaks and static screens of the whole video, found once. It reads the video end to end,
    # so it is done here rather than for each clip, and only when asked for.
    statics = quality.static_ranges(job.get("source_path") or "") if config.SKIP_STATIC else []
    for bi, (a, b) in enumerate(blocks):
        if bi < done_blocks:
            continue                      # transcribed and checked by the AI before the restart
        stopper.check()
        shift = a / 16000
        where = f" (minute {round((a - lo) / 16000 / 60)} of {round(span / 60)})" if len(blocks) > 1 else ""
        if yt:
            _set(job, stage="Reading the transcript" + where)
            bw = [dict(w, s=round(w["s"] - shift, 2), e=round(w["e"] - shift, 2)) for w in yt[0] if a / 16000 <= w["s"] < b / 16000]
        else:
            _set(job, stage="Writing the transcript" + where)
            now_on[0] = bi
            hear(bi)
            hear(bi + 1)
            bw = heard.pop(bi).result()
        _set(job, progress=max(job["progress"], 0.14 + 0.78 * (b - lo) / max(1, hi - lo)))
        words += [dict(w, s=round(w["s"] + shift, 2), e=round(w["e"] + shift, 2)) for w in bw]
        (d / "words.json").write_text(json.dumps(words), encoding="utf-8")
        _set(job, stage=("Writing the transcript" if exact else "Finding the best moments") + where, word_count=len(words))
        left = int(o["max_clips"]) - len(job["clips"])
        if exact or left <= 0 or len(bw) < 8:
            job["done_blocks"] = bi + 1
            save(job)
            continue
        stopper.check()                   # no AI question is sent once Stop was pressed
        quota = max(1, math.ceil(left / (len(blocks) - bi)))
        s0 = int((a - lo) / 16000)
        found, ai = brain.find_clips(bw, db[s0: s0 + int((b - a) / 16000) + 1], (b - a) / 16000, job["title"],
                                     job["uploader"], quota, int(o["min_len"]), int(o["max_len"]), notes.append, game=game)
        tokens += ai.get("tokens", 0)
        model = ai.get("model") or model
        if ai.get("note"):
            notes.append(ai["note"])
        if found and statics:
            # A commercial or a "be right back" slate is not a clip. Any clip that sits mostly inside one
            # is dropped.
            keep = []
            for c in found:
                a_s, b_s = c["start"] + shift, c["end"] + shift
                inside = quality.static_overlap(a_s, b_s, statics)
                if inside > 0.5 * max(1.0, b_s - a_s):
                    notes.append(f"A clip from {round(a_s)}s was left out: it sat in an ad break or a static screen.")
                else:
                    keep.append(c)
            found = keep
        for c in found:
            c.update(start=round(c["start"] + shift, 2), end=round(c["end"] + shift, 2))
            face = add_clip(c, face)
        job["ai"] = {"model": model, "tokens": tokens, "note": "", "log": notes[-5:]}
        job["done_blocks"] = bi + 1       # a restart from here on carries on with the next part
        save(job)
    if exact and not job["clips"]:
        # The clip the person asked for, cut where they said. Title from the video; hook left empty
        # (both can be written in the clip editor). No AI is asked anything.
        c = brain._tidy({"title": job.get("title") or "", "category": "other",
                         "reason": "Cut at the times you chose."}, round(lo / 16000, 2), round(hi / 16000, 2), game)
        c["manual"] = True
        face = add_clip(c, face)
        save(job)
    if futures:
        _set(job, stage="Finishing the clips", progress=max(job["progress"], 0.92))
    _wait_for_clips(job, futures, began, renders._max_workers)
    if own_words:       # keep our own words for the clips in the saved transcript, so editing a clip later uses them
        for a_s, b_s, tw in own_words.values():
            words = [w for w in words if not a_s <= w["s"] < b_s] + tw
        words.sort(key=lambda w: w["s"])
        (d / "words.json").write_text(json.dumps(words), encoding="utf-8")
    renders.shutdown(wait=False)
    ahead.shutdown(wait=False)
    fetch.shutdown(wait=False)
    del audio
    clips = job["clips"]
    job["ai"] = {"model": model, "tokens": tokens, "log": notes[-5:],
                 "note": "The AI was unavailable, so clips were picked by loudness only." if clips and not model and not exact else ""}
    stage = "Done" if clips else "Done, but nothing clip-worthy was found"
    _set(job, status="done", stage=stage, progress=1.0, took=round(time.time() - t0))
    try:
        from . import notices
        name = job.get("title") or job["source"].get("name") or "your video"
        notices.add(job.get("user"), "clips", f"{len(clips)} clip{'s' if len(clips) != 1 else ''} ready" if clips else "Nothing clip-worthy found",
                    name, f"/app/creators/{job['creator']}" if job.get("creator") else "/app/videos")
    except Exception:  # noqa: BLE001
        pass
    creators.log(job["creator"], f"Video finished with {len(clips)} clips in {round(time.time() - t0)}s: {job['title']}")


def _worker(quick_only=False):
    while True:
        kind, a, cid = _q.get(quick_only)
        if kind == "fn":
            try:
                a()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            continue
        job = _jobs.get(a)
        if not job:
            if kind == "job":
                _q.done()
            continue
        token = ctx._uid.set(job["user"])  # everything this job does runs as its owner
        jtoken = stopper._job.set(job["id"])  # and every program it starts can be ended by Stop
        try:
            if kind == "job":
                if job.get("status") != "queued":
                    continue                     # stopped while it waited in line
                _run_job(job)
                if stopper.stopping(job["id"]):  # Stop pressed right at the end
                    _finish_stopped(job)
            else:
                clip = next(c for c in job["clips"] if c["id"] == cid)
                if clip.get("status") != "queued":
                    continue                     # stopped while it waited in line
                words = []
                if clip.get("captions", True):
                    words = json.loads((Path(job["dir"]) / "words.json").read_text(encoding="utf-8"))
                render_one(job, clip, words)
                if clip.get("streamer_plan"):
                    _set(job, stage="Done" if clip["status"] == "done" else "Ready to review")
        except Exception as e:  # noqa: BLE001
            if kind == "job" and stopper.stopping(job["id"]):
                _finish_stopped(job)
                continue
            (Path(job["dir"]) / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
            if kind == "job":
                for c in job["clips"]:
                    if c.get("status") in ("queued", "rendering"):
                        c.update(status="error", error="The video stopped before this clip was made.")
                _set(job, status="error", error=safe.friendly(e), stage="Stopped")
                creators.log(job["creator"], f"Video failed: {safe.friendly(e)[:200]}")
        finally:
            stopper._job.reset(jtoken)
            ctx._uid.reset(token)
            if kind == "job":
                _q.done()
                if stopper.stopping(job["id"]):
                    stopper.clear(job["id"])


def _pick_up_after_restart():
    """Videos and single clips that were being made when the server stopped: queued again, oldest first."""
    waiting = sorted((j for j in all_jobs() if j.get("status") == "queued" and j.get("resume")), key=lambda j: j["created"])
    for j in waiting:
        _q.put(("job", j["id"], None), user=j["user"])
    for j in all_jobs():
        for cid in j.pop("remake", []):
            _q.put(("clip", j["id"], cid))
        if j.get("status") == "done":
            save(j)


def start():
    load.start()
    load_all()
    _pick_up_after_restart()
    for _ in range(max(1, config.JOB_WORKERS)):
        threading.Thread(target=_worker, daemon=True).start()
    threading.Thread(target=_worker, args=(True,), daemon=True).start()   # re-making a single clip never waits behind whole videos
    threading.Thread(target=_live_worker, daemon=True).start()

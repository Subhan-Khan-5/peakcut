"""Stopping a video while it is being made: what the Stop button does.

The work on a video happens in several threads (downloading, writing the transcript, making clips), and most of
the heavy part is in programs PeakCut starts (ffmpeg, the downloader's ffmpeg). Each thread knows which video it is
working for (a context variable, carried into new threads by ctx.bind). Every program started for a video is
remembered, so Stop can end them straight away instead of waiting for them to finish, and nothing new is started
for that video afterwards. The code also checks `check()` between steps, so it stops at the next step."""
import contextlib
import contextvars
import subprocess
import threading


class Stopped(Exception):
    """Raised inside the work on a video once someone pressed Stop."""

    def __init__(self, msg="Stopped by you."):
        super().__init__(msg)


_job = contextvars.ContextVar("peakcut_job", default=None)
_lock = threading.Lock()
_stopping = set()      # ids of videos someone asked to stop
_procs = {}            # video id -> programs started for it that may still be running


def stop(jid) -> None:
    """Ask for this video to stop, and end the programs working on it now."""
    with _lock:
        _stopping.add(jid)
        procs = list(_procs.pop(jid, ()))
    for p in procs:
        with contextlib.suppress(Exception):
            if p.poll() is None:
                p.kill()


def stopping(jid=None) -> bool:
    jid = jid if jid is not None else _job.get()
    return jid is not None and jid in _stopping


def clear(jid) -> None:
    """The stop is dealt with (or someone started this video's work again): let work for it run."""
    with _lock:
        _stopping.discard(jid)
        _procs.pop(jid, None)


def check(jid=None) -> None:
    """Raise Stopped if the video this code is working for (or `jid`) was asked to stop."""
    if stopping(jid):
        raise Stopped()


@contextlib.contextmanager
def working_on(jid):
    """Everything inside (and every thread started with ctx.bind from inside) works for this video."""
    token = _job.set(jid)
    try:
        yield
    finally:
        _job.reset(token)


# Every program started while working for a video is remembered under it. This wraps Popen itself, so it also
# covers subprocess.run and the downloader's own Popen (a subclass, which uses this same __init__).
_orig_init = subprocess.Popen.__init__


def _tracked_init(self, *a, **k):
    jid = _job.get()
    if jid is not None and jid in _stopping:
        raise Stopped()
    _orig_init(self, *a, **k)
    if jid is None:
        return
    with _lock:
        live = {p for p in _procs.get(jid, ()) if p.poll() is None}
        live.add(self)
        _procs[jid] = live
        late = jid in _stopping       # Stop was pressed while this program was starting
    if late:
        with contextlib.suppress(Exception):
            self.kill()


if not getattr(subprocess.Popen.__init__, "_peakcut", False):
    _tracked_init._peakcut = True
    subprocess.Popen.__init__ = _tracked_init

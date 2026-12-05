"""Stashify Windows runner - compute node #2.

A protocol-compatible sibling of lada_runner.py that runs on a Windows desktop
and puts BOTH GPUs to work:
  - AI lane      (NVIDIA, e.g. RTX 3080): upscale (SPAN, fp16) + decensor (Jasna)
  - Transcode lane (Intel iGPU QuickSync): distributed transcoding

The two lanes run concurrently (different hardware). The Stashify coordinator on
the NAS dispatches jobs here exactly as it does the P40 runner; this process
translates the container paths it receives (/stuff2/..., /scratch/...) to how
this machine reaches the same files (SMB/UNC), does the work as a subprocess,
and hands the output back on the shared /scratch mount.

Runs headless as a Windows service (see install.ps1); the tray app and the
served dashboard at http://localhost:<port>/ talk to it over HTTP. All API
routes require the shared token; the served page has the token injected so the
same-origin dashboard works. With no token set the listener binds 127.0.0.1.

Stdlib only (the heavy libs live in the venv the subprocesses use). psutil is
used for cross-tree suspend/resume/kill since Windows has no process groups.
"""
import os
import re
import sys
import json
import time
import uuid
import hmac
import queue
import atexit
import shutil
import logging
import subprocess
import threading
from collections import deque, OrderedDict
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from frame_preview import FramePreview, latest_pair, pair_path, watch_frames
from preview import JasnaFrames, SegmentPreview

try:
    import psutil
except ImportError:
    psutil = None

HERE = os.path.dirname(os.path.abspath(__file__))
IS_WIN = os.name == "nt"
NOWIN = subprocess.CREATE_NO_WINDOW if IS_WIN else 0
STALL_SECS = int(os.environ.get("STASHIFY_STALL_SECS", "600"))   # kill a job with no output for this long
MAX_JOBS = 60                                                    # retained terminal jobs before eviction
MAX_BODY = 64 * 1024                                             # /run body cap

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    datefmt="%H:%M:%S", stream=sys.stdout)
log = logging.getLogger("stashify-runner")
# also log to a file so it works when launched windowless (pythonw / scheduled task)
try:
    from logging.handlers import RotatingFileHandler
    _ld = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "StashifyRunner", "logs")
    os.makedirs(_ld, exist_ok=True)
    _fh = RotatingFileHandler(os.path.join(_ld, "runner.log"), maxBytes=2_000_000,
                              backupCount=3, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(_fh)
except Exception:  # noqa: BLE001
    pass


# Route any uncaught exception to the log too: the runner has no console, so a
# crash at startup - e.g. the port bind failing - would otherwise show up only
# in the supervisor's captured stderr.
def _log_uncaught(exc_type, exc, tb):
    log.critical("uncaught exception - runner exiting", exc_info=(exc_type, exc, tb))
    sys.__excepthook__(exc_type, exc, tb)


sys.excepthook = _log_uncaught
log.info("runner starting (pid %s, python %s)", os.getpid(), sys.version.split()[0])


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

def _expand(v):
    return os.path.expandvars(v) if isinstance(v, str) else v


def resolve_ffmpeg(val):
    if val and val != "auto" and os.path.isfile(_expand(val)):
        return _expand(val)
    found = shutil.which("ffmpeg")
    if found:
        return found
    import glob
    for pat in [os.path.join(os.environ.get("LOCALAPPDATA", ""),
                             "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "*", "bin", "ffmpeg.exe")]:
        hits = glob.glob(pat)
        if hits:
            return hits[0]
    return "ffmpeg"


def load_config():
    path = os.environ.get("STASHIFY_RUNNER_CONFIG") or os.path.join(
        os.environ.get("LOCALAPPDATA", HERE), "StashifyRunner", "config.json")
    cfg = {}
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8-sig") as fh:   # tolerate a BOM
                cfg = json.load(fh)
        else:
            log.warning("no config at %s - using example defaults", path)
            ex = os.path.join(HERE, "config.example.json")
            if os.path.isfile(ex):
                with open(ex, "r", encoding="utf-8-sig") as fh:
                    cfg = json.load(fh)
    except Exception as exc:  # noqa: BLE001 - degrade, don't crash-loop
        log.error("config load failed (%s); continuing with defaults", exc)
        cfg = {}
    cfg.setdefault("node_name", os.environ.get("COMPUTERNAME", "windows-runner"))
    cfg.setdefault("port", 8712)
    cfg.setdefault("token", os.environ.get("RUNNER_TOKEN") or os.environ.get("LADA_TOKEN", ""))
    cfg.setdefault("path_map", [])
    cfg.setdefault("lanes", {"ai": True, "transcode": True})
    cfg.setdefault("ai_encoder", "auto")
    cfg.setdefault("transcode_encoder", "auto")
    cfg.setdefault("ai_fp16", True)
    cfg.setdefault("ai_gpu_index", 0)
    cfg.setdefault("upscale_trt", True)      # compile SPAN to a TensorRT engine (faster + less VRAM)
    cfg.setdefault("copy_local", False)
    cfg["venv_python"] = _expand(cfg.get("venv_python") or sys.executable)
    cfg["upscale_model"] = _expand(cfg.get("upscale_model") or "")
    # decensor engine: a frozen jasna.exe (github.com/Kruk2/jasna). The op is
    # advertised only when this path exists, so config can pre-set it safely.
    cfg["jasna_exe"] = _expand(cfg.get("jasna_exe") or "")
    # RF-DETR detector: whichever the installed jasna bundles (v6 since jasna 0.9,
    # v5 before). The live-preview scan runs the same model's .onnx directly.
    _mw = os.path.join(os.path.dirname(cfg["jasna_exe"]), "model_weights")
    _det = next((n for n in ("rfdetr-v6", "rfdetr-v5")
                 if os.path.isfile(os.path.join(_mw, n + ".onnx"))), "rfdetr-v5")
    cfg.setdefault("jasna_detection_model", _det)
    cfg.setdefault("jasna_max_clip_size", 90)    # 90 fits 10GB VRAM; 180 needs 12GB+
    cfg.setdefault("jasna_encoder_settings", "")  # e.g. "cq=23,lookahead=32"
    cfg.setdefault("jasna_no_compile", False)     # skip TRT compile of BasicVSR++
    cfg.setdefault("jasna_in_place", False)        # jasna >=0.8.0: no --working-directory
    # primary spatial denoise on the restored mosaic crops (jasna --denoise: low|medium|
    # high). Independent of the RTX secondary pass; "" = jasna default (no denoise).
    cfg.setdefault("jasna_denoise", "")
    # secondary restoration (RTX Super Res etc.) - 3080-only extra-detail pass after
    # the mosaic restore. "" = off default; a job can opt in per-request.
    cfg.setdefault("jasna_secondary", "")
    cfg.setdefault("jasna_rtx_scale", 4)
    cfg.setdefault("jasna_rtx_quality", "ultra")
    cfg.setdefault("jasna_rtx_denoise", "")       # "" = jasna default
    cfg.setdefault("jasna_rtx_deblur", "")
    # live SEGMENT preview (jasna >=0.8.0 smart mode): scan mosaics -> --segments ->
    # tap the per-span fragments jasna writes -> before/after clips. Per-job opt-in.
    cfg.setdefault("jasna_preview", False)         # global default (jobs opt in per request)
    cfg.setdefault("jasna_preview_copy_local", True)   # preview reads source twice (scan+jasna): copy local once (big win over WiFi/SMB)
    cfg.setdefault("jasna_scan_provider", "trt")   # trt = direct TensorRT (~7ms/frame); dml = onnxruntime DirectML (~150ms) fallback
    cfg.setdefault("jasna_preview_stride", 0.75)   # mosaic-scan sampling sec/sample (lower = better recall; cheap on TRT)
    cfg.setdefault("jasna_preview_height", 720)    # preview clip height (downscaled)
    cfg.setdefault("jasna_preview_encoder", "libx264")  # OFF the 3080 (cpu/igpu) - no job contention
    cfg["rfdetr_onnx"] = _expand(cfg.get("rfdetr_onnx") or (
        os.path.join(_mw, cfg["jasna_detection_model"] + ".onnx")
        if cfg["jasna_exe"] else ""))
    cfg["local_temp"] = _expand(cfg.get("local_temp") or os.path.join(HERE, "tmp"))
    cfg["ffmpeg"] = resolve_ffmpeg(cfg.get("ffmpeg", "auto"))
    cfg["path_map"] = sorted(
        [{"prefix": p["prefix"].rstrip("/"), "local": _expand(p["local"])} for p in cfg["path_map"]],
        key=lambda x: len(x["prefix"]), reverse=True)
    # trust boundary: only models under this dir may be loaded (pickle RCE guard)
    cfg["models_dir"] = os.path.dirname(cfg["upscale_model"]) if cfg["upscale_model"] else \
        os.path.join(os.environ.get("LOCALAPPDATA", HERE), "StashifyRunner", "models")
    return cfg


CFG = load_config()
TOKEN = CFG["token"]
PORT = int(CFG["port"])
FFMPEG = CFG["ffmpeg"]
FFPROBE = (FFMPEG[:-len("ffmpeg.exe")] + "ffprobe.exe") if FFMPEG.lower().endswith("ffmpeg.exe") \
    else (shutil.which("ffprobe") or "ffprobe")
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".webm"}
# child processes must speak UTF-8 (Japanese filenames etc.)
CHILD_ENV = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")


# --------------------------------------------------------------------------- #
# path translation (container <-> this machine), with containment + long paths
# --------------------------------------------------------------------------- #

def _longpath(p):
    """Prefix a Windows UNC/drive path so >260-char paths work."""
    if not IS_WIN or p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p.lstrip("\\")
    if len(p) >= 3 and p[1] == ":":
        return "\\\\?\\" + p
    return p


def to_local(container_path, longpath=True):
    """/stuff2/a/b.mp4 -> \\\\192.168.1.69\\Stuff\\a\\b.mp4. Returns None if the
    path isn't under any configured prefix (containment)."""
    p = str(container_path).replace("\\", "/")
    if ".." in p.split("/"):
        return None
    for m in CFG["path_map"]:
        if p == m["prefix"] or p.startswith(m["prefix"] + "/"):
            rest = p[len(m["prefix"]):].lstrip("/")
            local = m["local"]
            if rest:
                sep = "\\" if IS_WIN else "/"
                local = local.rstrip("\\/") + sep + rest.replace("/", sep)
            return _longpath(local) if longpath else local
    return None


def to_container(local_path):
    lp = local_path.replace("\\\\?\\UNC\\", "\\\\").replace("\\\\?\\", "")
    lp = lp.replace("/", "\\") if IS_WIN else lp
    for m in sorted(CFG["path_map"], key=lambda x: len(x["local"]), reverse=True):
        base = m["local"].replace("/", "\\") if IS_WIN else m["local"]
        sep = "\\" if IS_WIN else "/"
        if lp.lower() == base.lower() or lp.lower().startswith(base.rstrip("\\/").lower() + sep):
            rest = lp[len(base.rstrip("\\/")):].lstrip("\\/")
            return (m["prefix"] + "/" + rest.replace("\\", "/")).replace("//", "/")
    return local_path


# --------------------------------------------------------------------------- #
# progress parsing - anchored to the lada-style lines our CLIs emit
#   "upscaling: 42%| |Processed: 00:12 (1234f) | Remaining: 01:23 | Speed: 12.3f/s"
# --------------------------------------------------------------------------- #

_RE_FRAME = re.compile(r"\((\d+)f\)")
_RE_ETA = re.compile(r"Remaining:\s*(\d+):(\d+)(?::(\d+))?")
_RE_FPS = re.compile(r"([\d.]+)\s*f/s", re.IGNORECASE)
_RE_SPEED = re.compile(r"(\d+\.?\d*)x(?!\d)")
_RE_PCT = re.compile(r"(\d{1,3})\s*%\s*\|")   # tqdm-bar percent only, not an incidental "GPU 27%"
_PROGRESS_PREFIX = re.compile(r"^\s*(upscaling|transcode|decensor|processing)", re.IGNORECASE)
_RE_LTX_STEP = re.compile(r"LTX step (\d+) of (\d+)(?:\s*\((\w+)\))?", re.IGNORECASE)
# what a progress line's prefix means in plain words (the dashboard's status title)
_PHASE_BY_PREFIX = {"upscaling": "Upscaling", "transcode": "Converting", "decensor": "Restoring mosaics",
                    "processing": "Processing"}


def parse_progress(line):
    # only trust our own progress lines, not incidental ratios in tool output
    if not _PROGRESS_PREFIX.match(line) and "(" not in line:
        return {}
    if not _PROGRESS_PREFIX.match(line) and not _RE_FRAME.search(line):
        return {}
    f = {}
    pm = _RE_PCT.search(line)
    if pm:
        pct = min(100, int(pm.group(1)))
        f["progress"] = pct / 100.0
        # a determinate line says what is running; step/steps/detail are cleared when it is not LTX
        pre = _PROGRESS_PREFIX.match(line)
        f["phase"] = _PHASE_BY_PREFIX[pre.group(1).lower()] if pre else "Processing"
        f["step"] = f["steps"] = f["detail"] = None
        f["estimate"] = False
        lt = _RE_LTX_STEP.search(line)
        if lt:
            f["step"], f["steps"], f["detail"] = int(lt.group(1)), int(lt.group(2)), lt.group(3)
            if (f["detail"] or "").lower() == "scan":
                f["stage"] = "scan"
                f["phase"] = "Scanning for mosaics"
                f["detail"] = f"{pct}%"
            else:
                f["phase"] = "Restoring in high detail"
                f["estimate"] = True       # later LTX steps use the clock against jasna's own "left"
    lf = _RE_FRAME.search(line)
    if lf:
        f["frame"] = int(lf.group(1))
        if f.get("progress", 0) > 0.01:
            f["total_frames"] = max(f["frame"], int(round(f["frame"] / f["progress"])))
    fp = _RE_FPS.search(line)
    if fp:
        try:
            f["fps"] = float(fp.group(1))
        except ValueError:
            pass
    sp = _RE_SPEED.search(line)
    if sp:
        try:
            f["speed"] = float(sp.group(1))
        except ValueError:
            pass
    et = _RE_ETA.search(line)
    if et:
        h, m2, s = et.group(1), et.group(2), et.group(3)
        if f.get("stage") == "scan":
            f["detail"] += " · " + ":".join(filter(None, (h, m2, s))) + " left in scan"
        else:
            f["eta"] = (int(h) * 3600 + int(m2) * 60 + int(s)) if s else (int(h) * 60 + int(m2))
    return f


# Narration/heartbeat lines carry NO tqdm % but name the current phase. We turn them
# into a live job message (+ an 'indeterminate' flag) so a long silent phase - the
# one-time TensorRT compile, model/engine load, final mux - animates with a meaningful
# label instead of sitting frozen at 0%. Determinate phases (frames flowing) clear it.
_RE_HEARTBEAT = re.compile(r"no tqdm\]:\s*(.+?)(?:\s+-\s|$)", re.IGNORECASE)
# (pattern, message, indeterminate or None, phase or None). A phase of None leaves the phase alone,
# so a milestone line that interleaves with the tqdm bar cannot flicker the title.
_NARRATION = [
    (re.compile(r"compiling (tensorrt|sub-engine)", re.I),   # a REAL first-run compile (rare)
     "Compiling TensorRT engines (first run only — this won't repeat)", True, "Compiling engines (first run only)"),
    (re.compile(r"muxing|remux", re.I), "Muxing final output (audio + metadata)", True, "Finishing the video"),
    (re.compile(r"loading (cached )?(tensorrt|models|engines)|using trt", re.I),
     "Loading models & engines", True, "Loading models"),
    (re.compile(r"restoring mosaic clip", re.I), "Restoring mosaics", None, None),   # runs with tqdm; msg only
    (re.compile(r"smart mode - restoring", re.I), "Restoring mosaic segments", None, None),
    (re.compile(r"scanning for mosaic", re.I), "Scanning for mosaics", True, "Scanning for mosaics"),
    (re.compile(r"upscaling decensored", re.I), "Upscaling decensored output", None, None),
]


def _heartbeat_msg(phase):
    p = (phase or "").lower()
    m = re.search(r"(\d{1,3})\s*%", p)           # preserve a live % from the silent final stage
    pct = (" — %s%%" % m.group(1)) if m else ""
    if "compil" in p:
        return "Compiling TensorRT engines (first run only — this won't repeat)"
    if "load" in p:
        return "Loading models & engines"
    if "mux" in p:
        return "Muxing audio into final video" + pct
    if "assembl" in p:
        return "Assembling final video" + pct
    if "restor" in p:
        return "Restoring mosaics"
    if "encod" in p:
        return "Encoding / assembling output" + pct
    return "Working"


def _heartbeat_phase(phase):
    p = (phase or "").lower()
    if "compil" in p:
        return "Compiling engines (first run only)"
    if "load" in p:
        return "Loading models"
    if any(w in p for w in ("mux", "assembl", "encod")):
        return "Finishing the video"
    return None                                  # restoring / unknown: the progress lines own the title


def parse_narration(line):
    """A no-% subprocess line that names the current phase -> {message[, indeterminate, phase]}.
    The jasna heartbeat (fires only after real silence) is ALWAYS indeterminate; milestone
    lines that interleave with tqdm set the message only so the bar doesn't flicker. {} = ignore."""
    hb = _RE_HEARTBEAT.search(line)
    if hb:
        f = {"message": _heartbeat_msg(hb.group(1)), "indeterminate": True}
        ph = _heartbeat_phase(hb.group(1))
        if ph:
            f["phase"] = ph
            m = re.search(r"(\d{1,3})\s*%", hb.group(1))
            f["detail"] = (m.group(1) + "%") if m else None
        return f
    for rx, msg, indet, phase in _NARRATION:
        if rx.search(line):
            f = {"message": msg}
            if indet is not None:
                f["indeterminate"] = indet
            if phase:
                f["phase"] = phase
            return f
    return {}


# --------------------------------------------------------------------------- #
# jobs + per-job log ring buffer (bounded)
# --------------------------------------------------------------------------- #

_jobs = OrderedDict()
_jobs_lock = threading.Lock()
LOG_MAX = 600
_logs = {}
_logseq = {}
_logs_lock = threading.Lock()


def _evict_jobs():
    # keep active jobs + the most recent terminal ones
    terminal = [jid for jid, j in _jobs.items()
                if j.get("state") in ("done", "error", "cancelled")]
    while len(_jobs) > MAX_JOBS and terminal:
        jid = terminal.pop(0)
        _jobs.pop(jid, None)
        with _logs_lock:
            _logs.pop(jid, None)
            _logseq.pop(jid, None)


def push_log(jid, text, level="proc"):
    text = str(text or "").strip()
    if not text:
        return
    if len(text) > 400:
        text = text[:400] + "..."
    with _logs_lock:
        dq = _logs.get(jid) or _logs.setdefault(jid, deque(maxlen=LOG_MAX))
        seq = _logseq.get(jid, 0) + 1
        _logseq[jid] = seq
        dq.append({"seq": seq, "t": round(time.time(), 3), "level": level, "text": text})


def log_cursor(jid):
    with _logs_lock:
        return _logseq.get(jid, 0)


def log_since(jid, after):
    with _logs_lock:
        dq = _logs.get(jid)
        return [dict(x) for x in dq if x["seq"] > after] if dq else []


def set_job(jid, **f):
    with _jobs_lock:
        j = _jobs.get(jid)
        if j:
            j.update(f)
            j["_active"] = time.time()


def touch(jid):
    """The job's process just produced output: it is alive, whether or not the status changed."""
    with _jobs_lock:
        j = _jobs.get(jid)
        if j:
            j["_active"] = time.time()


def public(job):
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    sa = job.get("started_at")
    if sa:
        out["elapsed"] = int((job.get("_ended_at") or time.time()) - sa)
    out["log_cursor"] = log_cursor(job["id"])
    if job.get("state") == "running" and job.get("_active") and not job.get("paused"):
        out["idle_s"] = max(0, int(time.time() - job["_active"]))   # silence, not a clock: no skew with the coordinator
    return out


# --------------------------------------------------------------------------- #
# compute lane: one queue + one worker thread, dedicated to one GPU
# --------------------------------------------------------------------------- #

def _newest_video(d):
    try:
        vids = [os.path.join(d, f) for f in os.listdir(d)
                if os.path.splitext(f)[1].lower() in VIDEO_EXTS and not f.endswith(".part")]
    except OSError:
        return None
    vids.sort(key=os.path.getmtime)
    return vids[-1] if vids else None


class Lane:
    def __init__(self, name, gpu_label):
        self.name = name
        self.gpu_label = gpu_label
        self.q = queue.Queue()
        self.lock = threading.Lock()
        self.proc = None
        self.cancel = False
        self.paused = False
        self.running_id = None
        threading.Thread(target=self._loop, daemon=True, name="lane-" + name).start()

    def submit(self, jid):
        self.q.put(jid)

    def busy(self):
        with self.lock:
            return self.running_id is not None

    def _tree(self):
        with self.lock:
            p = self.proc
        if not p or p.poll() is not None or not psutil:
            return None
        try:
            return psutil.Process(p.pid)
        except Exception:  # noqa: BLE001
            return None

    def do_cancel(self):
        with self.lock:
            self.cancel = True
            p = self.proc
        proc = self._tree()
        if proc:
            for c in proc.children(recursive=True):
                try:
                    c.kill()
                except Exception:  # noqa: BLE001
                    pass
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        elif p and p.poll() is None:
            try:
                p.kill()
            except Exception:  # noqa: BLE001
                pass
        return True

    def _suspend_resume(self, resume):
        proc = self._tree()
        if not proc:
            return False
        for t in [proc] + proc.children(recursive=True):
            try:
                t.resume() if resume else t.suspend()
            except Exception:  # noqa: BLE001
                pass
        self.paused = not resume
        return True

    def do_pause(self):
        return self._suspend_resume(False)

    def do_resume(self):
        return self._suspend_resume(True)

    def _loop(self):
        while True:
            jid = self.q.get()
            with self.lock:
                self.running_id = jid
                self.cancel = False
                self.paused = False
            # re-check under lock: a cancel that raced the dequeue must win
            with _jobs_lock:
                job = _jobs.get(jid)
                skip = (not job) or job.get("state") == "cancelled"
            if skip:
                with self.lock:
                    self.running_id = None
                continue
            try:
                _keep_awake(True)
                run_job(self, job)
            except Exception as exc:  # noqa: BLE001
                log.exception("job %s failed", jid)
                set_job(jid, state="error", message=str(exc), error=str(exc), _ended_at=time.time())
                push_log(jid, "ERROR: " + str(exc), "error")
            finally:
                _keep_awake(False)
                with self.lock:
                    self.running_id = None
                    self.proc = None
                    self.paused = False


_awake_lock = threading.Lock()
_awake_jobs = 0
_SLEEP_SAVED = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "StashifyRunner", "sleep-timeout.saved")


def _sleep_timeout(set_secs=None):
    """Read (or set) Windows' plugged-in idle-sleep timeout, in seconds; 0 = never."""
    base = ["powercfg", "/query", "SCHEME_CURRENT", "SUB_SLEEP", "STANDBYIDLE"]
    if set_secs is None:
        out = subprocess.run(base, capture_output=True, text=True, timeout=15,
                             creationflags=NOWIN).stdout
        vals = re.findall(r"0x([0-9a-fA-F]{8})\s*$", out, re.MULTILINE)
        return int(vals[-2], 16)      # the last two lines are the AC then the DC value
    for argv in (["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "STANDBYIDLE", str(set_secs)],
                 ["powercfg", "/setactive", "SCHEME_CURRENT"]):
        subprocess.run(argv, capture_output=True, timeout=15, creationflags=NOWIN, check=True)


def _restore_sleep():
    """Put back the idle-sleep timeout a job (or a runner that died mid-job) turned off."""
    try:
        with open(_SLEEP_SAVED, encoding="ascii") as fh:
            secs = int(fh.read().strip())
    except (OSError, ValueError):
        return
    try:
        _sleep_timeout(secs)
        os.remove(_SLEEP_SAVED)
        log.info("idle sleep restored to %ss", secs)
    except Exception as exc:  # noqa: BLE001 - keep the saved value for the next attempt
        log.warning("could not restore the idle-sleep timeout (%s)", exc)


def _keep_awake(on):
    """Keep Windows from idle-sleeping while any lane runs a job: a decensor is
    hours of GPU work with nobody at the keyboard. This turns the idle-sleep
    timeout itself off and puts the user's value back when the last job ends;
    a SetThreadExecutionState request was tried first and Windows slept through
    it (event log: "Sleep Reason: System Idle" with the request listed). The
    user's value is saved on disk first, so a runner killed mid-job restores it
    on its next start."""
    global _awake_jobs
    if not IS_WIN:
        return
    with _awake_lock:
        _awake_jobs += 1 if on else -1
        if on and _awake_jobs == 1:
            try:
                if not os.path.isfile(_SLEEP_SAVED):
                    with open(_SLEEP_SAVED, "w", encoding="ascii") as fh:
                        fh.write(str(_sleep_timeout()))
                _sleep_timeout(0)
            except Exception as exc:  # noqa: BLE001 - never fail a job over this
                log.warning("could not turn idle sleep off (%s); the PC may sleep mid-job", exc)
        elif not on and _awake_jobs == 0:
            _restore_sleep()


LANES = {}


def lane_for(op):
    return "ai" if op in ("upscale", "decensor", "decensor+upscale") else "transcode"


# --------------------------------------------------------------------------- #
# encoder capability probe - per lane, once at startup (never in a request)
# --------------------------------------------------------------------------- #

_enc_cache = {}
_enc_lock = threading.Lock()
AI_ORDER = ["hevc_nvenc", "hevc_qsv", "libx264"]         # NVENC-first (3080)
TX_ORDER = ["hevc_qsv", "hevc_nvenc", "libx264"]         # QSV-first (iGPU)


def _test_encoder(enc):
    try:
        r = subprocess.run(
            [FFMPEG, "-hide_banner", "-f", "lavfi", "-i",
             "testsrc=duration=1:size=256x256:rate=10", "-pix_fmt", "yuv420p",
             "-c:v", enc, "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=NOWIN)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def resolve_lane_encoder(lane):
    prefer = CFG["ai_encoder"] if lane == "ai" else CFG["transcode_encoder"]
    if prefer and prefer != "auto":
        return prefer
    key = "ai" if lane == "ai" else "transcode"
    with _enc_lock:
        if key in _enc_cache:
            return _enc_cache[key]
        order = AI_ORDER if lane == "ai" else TX_ORDER
        chosen = next((e for e in order if _test_encoder(e)), "libx264")
        _enc_cache[key] = chosen
        log.info("%s lane encoder: %s", lane, chosen)
        return chosen


# --------------------------------------------------------------------------- #
# the ops
# --------------------------------------------------------------------------- #

# a new pass starts clean: nothing measured by the previous one may show as this one's speed or time left
_PASS_RESET = {"step": None, "steps": None, "detail": None, "estimate": False,
               "eta": None, "fps": None, "frame": None, "total_frames": None}


def _stream_subprocess(lane, jid, argv, scale=None, *, stage=None):
    """Run a CLI, streaming lada-style progress into the job. A watchdog kills a
    stalled subprocess (no output for STALL_SECS) so a dead SMB mount can't wedge
    the lane forever. scale=(phase_idx, n_phases) maps this CLI's 0-100% into its
    slice of the whole job so a decensor+upscale chain doesn't bounce back to 0 (an older
    coordinator shows that; a newer one re-weights the passes by time from pass_progress)."""
    push_log(jid, "$ " + subprocess.list2cmdline(argv), "event")
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1,
                            env=CHILD_ENV, creationflags=NOWIN)
    with lane.lock:
        lane.proc = proc
    last = {"t": time.time()}
    stop = threading.Event()

    def watchdog():
        while not stop.wait(15):
            if lane.paused:
                last["t"] = time.time()
                continue
            if time.time() - last["t"] > STALL_SECS:
                push_log(jid, "watchdog: no output for %ss - killing stalled job" % STALL_SECS, "error")
                lane.do_cancel()
                return
    threading.Thread(target=watchdog, daemon=True).start()
    scanning = False

    try:
        for line in proc.stdout:
            last["t"] = time.time()
            touch(jid)
            line = line.rstrip("\n")
            push_log(jid, line, "proc")
            f = parse_progress(line)
            if f.get("progress") is not None:
                scan = f.get("stage") == "scan"
                if scan != scanning:
                    f = {**_PASS_RESET, **f}
                if scan or scanning:
                    f.update(stage="scan" if scan else stage, message=f["phase"])
                scanning = scan
                if scale and not scan:                     # measured scan % is local to the scan
                    idx, n = scale
                    f["pass_progress"] = f["progress"]       # this pass alone; the coordinator weights passes by time
                    f["progress"] = round((idx + f["progress"]) / n, 3)
                f["indeterminate"] = False        # real % -> solid, moving bar
                set_job(jid, **f)
            else:
                s = parse_narration(line)          # silent phase -> live label + animated bar
                if f:
                    s.update(f)                    # keep any partial stats (frame/fps)
                if s:
                    set_job(jid, **s)
        proc.wait()
    finally:
        stop.set()
    with lane.lock:
        cancelled = lane.cancel
    return proc.returncode, cancelled


def _safe_model(o):
    """Only honor a client-supplied upscale_model if it lives under models_dir
    (defense against pickle-RCE via torch.load of an arbitrary path)."""
    m = o.get("upscale_model") or ""
    if m:
        try:
            real = os.path.realpath(to_local(m, longpath=False) or m)
            root = os.path.realpath(CFG["models_dir"])
            if os.path.commonpath([real, root]) == root and os.path.isfile(real):
                return real
        except Exception:  # noqa: BLE001
            pass
        push_log(o.get("_jid", ""), "ignoring out-of-tree upscale_model", "warn")
    return CFG["upscale_model"]


def _purge(path, tries=8, delay=0.5):
    """Best-effort delete of a temp file or dir tree, resilient to Windows' post-kill
    handle lag. On cancel/stall we tree-kill jasna.exe but don't wait for it: for a
    moment the dying process still holds its multi-GB .hevc temp open, so a one-shot
    rmtree(ignore_errors=True) fails on the locked file and the dir leaks until the
    next startup sweep. Retry with backoff until the handle is released, then give up
    quietly. On a clean finish the child has already exited, so the first try wins."""
    if not path:
        return
    for _ in range(tries):
        if not os.path.exists(path):
            return
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
            return
        except OSError:
            time.sleep(delay)
    # exhausted retries - one last silent best-effort so we never raise from cleanup
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _copy_with_progress(jid, src, dst, label="Copying source local", stage="copy", hold=None,
                        phase="Copying video to the PC"):
    """Chunked copy that drives the job's progress bar + status, so a multi-GB
    copy over a slow link isn't a frozen-looking wait.

    stage/hold let a POST-op copy (e.g. the finished decensor result -> NAS) stay in the
    op's band with the bar pinned (hold=1.0): stage='copy' maps to the coordinator's early
    [0,6%] band, so using it after a ~100% phase would jump the bar backward - instead pass
    stage=op, hold=1.0 and show the % in the message only."""
    total = os.path.getsize(src) if os.path.isfile(src) else 0
    gb = total / (1 << 30)
    copied = 0
    last = 0.0

    def _set(pct, done=False):
        set_job(jid, stage=stage, indeterminate=False, phase=phase, step=None, steps=None, estimate=False,
                detail=None if done or not total else "%.1f of %.1f GB" % (copied / (1 << 30), gb),
                progress=(hold if hold is not None else (1.0 if done else round(pct, 3))),
                message=("%s - done" % label) if done else
                        ("%s - %d%% (%.1f / %.1f GB)" % (label, int(pct * 100),
                                                         copied / (1 << 30), gb) if total else
                         "%s (%.1f GB)" % (label, gb)))

    _set(0.0)
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            chunk = fi.read(8 << 20)              # 8 MB
            if not chunk:
                break
            fo.write(chunk)
            copied += len(chunk)
            now = time.time()
            if now - last >= 1.0 and total:
                last = now
                _set(copied / total)
    _set(1.0, done=True)


def run_job(lane, job):
    jid = job["id"]
    o = job["_opts"]
    o["_jid"] = jid
    op = o.get("op") or "upscale"
    out_dir = to_local(o["output_dir"])
    src = to_local(o["input"])
    if not out_dir or not src:
        raise RuntimeError("input/output_dir not within a configured path prefix")
    os.makedirs(out_dir, exist_ok=True)

    set_job(jid, state="running", message="Preparing " + op, started_at=time.time(),
            stage=op, indeterminate=True, phase="Preparing", pass_no=1, passes=2 if op == "decensor+upscale" else 1)

    tmp_copy = None
    mid_dir = None
    jasna_work = None
    seg_stop = None                     # segment-preview watcher stop event
    # Copy the source local when it will be read more than once or over a slow link.
    # A live-preview decensor reads it TWICE (mosaic scan + jasna), so one bulk
    # sequential copy beats decode-paced double-streaming - a big win over WiFi/SMB.
    _preview_req = bool(o.get("preview") or CFG.get("jasna_preview"))
    _want_copy = CFG["copy_local"] or (
        _preview_req and CFG.get("jasna_preview_copy_local", True)
        and op in ("decensor", "decensor+upscale"))
    if _want_copy and op in ("upscale", "decensor", "decensor+upscale"):
        os.makedirs(CFG["local_temp"], exist_ok=True)
        tmp_copy = os.path.join(CFG["local_temp"], "in_" + jid + os.path.splitext(src)[1])
        _gb = (os.path.getsize(src) / (1 << 30)) if os.path.isfile(src) else 0.0
        push_log(jid, "copying source local (%.1f GB, one-time bulk read)..." % _gb, "event")
        _copy_with_progress(jid, src, tmp_copy)
        push_log(jid, "source copied local; scan + decensor now read local disk", "event")
        src = tmp_copy

    preview_dir = os.path.join(out_dir, ".preview")
    frames = FramePreview(src, preview_dir, FFMPEG, FFPROBE)
    capture_output = lambda stop: frames.capture(_newest_video(out_dir), stop=stop)

    try:
        if op == "transcode":
            enc = o.get("encoder") or resolve_lane_encoder("transcode")
            argv = [CFG["venv_python"], os.path.join(HERE, "transcode_cli.py"),
                    "--input", src, "--output-dir", out_dir,
                    "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--encoder", enc]
            for k in ("codec", "height", "quality", "container"):
                if o.get(k) not in (None, ""):
                    argv += ["--" + k, str(o[k])]
            with watch_frames(capture_output):
                rc, cancelled = _stream_subprocess(lane, jid, argv)
        elif op == "upscale":
            enc = o.get("encoder") or resolve_lane_encoder("ai")
            argv = [CFG["venv_python"], os.path.join(HERE, "upscale_cli.py"),
                    "--input", src, "--output-dir", out_dir,
                    "--ffmpeg", FFMPEG, "--encoder", enc,
                    "--model", _safe_model(o),
                    "--device", "cuda:%d" % CFG["ai_gpu_index"]]
            if CFG["ai_fp16"] and not o.get("no_fp16"):
                argv.append("--fp16")
            if o.get("no_trt") or not CFG.get("upscale_trt", True):
                argv.append("--no-trt")
            # a preceding copy-local left stage=copy/progress=1.0; reset for the upscale
            # phase so its silent SPAN-model load animates instead of freezing at the copy band
            set_job(jid, stage=op, progress=0.0, indeterminate=True, message="Loading upscale model",
                    phase="Loading the upscaler", **_PASS_RESET)
            with watch_frames(capture_output):
                rc, cancelled = _stream_subprocess(lane, jid, argv)
        elif op in ("decensor", "decensor+upscale"):
            if not decensor_available():
                raise RuntimeError("decensor not available: set jasna_exe in config")
            chain = (op == "decensor+upscale")
            n_phases = 2 if chain else 1
            # Run jasna entirely on LOCAL disk (fragments + smart-render concat + mux),
            # not over SMB to the NAS scratch. jasna's silent finish reads+writes ~2 GB
            # each; local disk is far faster and the preview watcher polls a local dir.
            # decensor+upscale already used a local mid_dir (upscale writes the final to
            # the NAS); decensor now does too, and we copy only the finished file back.
            mid_dir = os.path.join(CFG["local_temp"], "mid_" + jid)
            os.makedirs(mid_dir, exist_ok=True)
            restoration, split = _jasna_restoration(o)
            # Jasna's own auto-split has the LTX/BasicVSR++ decisions. Explicit
            # --segments replaces those decisions and cannot be combined with it.
            preview_on = _preview_req and not split
            seg_string, seg_ranges, seg_codec = "", None, ""
            if preview_on and not CFG.get("jasna_in_place"):
                push_log(jid, "preview: needs jasna >=0.8.0 (in-place mode); disabled", "warn")
                preview_on = False
            if preview_on:
                seg_codec = _input_codec(src)
                if seg_codec not in ("h264", "hevc", "av1"):
                    push_log(jid, "preview: input codec '%s' can't smart-render; disabled"
                             % (seg_codec or "?"), "warn")
                    preview_on = False
            if preview_on:
                seg_string, seg_ranges = _scan_mosaics(jid, src)
                if not seg_ranges:            # no mosaics (or scan failed) -> normal full decensor
                    preview_on = False
            argv = [CFG["venv_python"], os.path.join(HERE, "decensor_cli.py"),
                    "--input", src, "--output-dir", mid_dir or out_dir,
                    "--jasna", CFG["jasna_exe"],
                    "--device", "cuda:%d" % CFG["ai_gpu_index"],
                    "--detection-model", CFG["jasna_detection_model"],
                    "--max-clip-size", str(CFG["jasna_max_clip_size"])]
            if CFG.get("jasna_in_place"):
                # jasna >=0.8.0 writes output in place; no --working-directory, so
                # there's no multi-GB temp dir for us to own/clean.
                argv.append("--in-place")
            else:
                # job-scoped so OUR finally can clean it: a cancel/stall tree-kill
                # never lets decensor_cli run its own cleanup, and jasna's temp
                # .hevc intermediate in there is multi-GB (older jasna only)
                jasna_work = os.path.join(CFG["local_temp"], "jasna_" + jid)
                argv += ["--working-dir", jasna_work]
            if CFG["jasna_encoder_settings"]:
                argv += ["--encoder-settings", str(CFG["jasna_encoder_settings"])]
            # --no-compile-basicvsrpp is rejected by jasna for LTX without an auto-split
            if CFG["jasna_no_compile"] and (not restoration or split):
                argv.append("--no-compile")
            if restoration:
                # jasna >=0.13 would save 60 fps at 30 fps with LTX; replace-original must keep the rate
                argv += ["--restoration-model", restoration, "--keep-frame-rate"]
            if split:
                argv += ["--ltx-auto-split", str(split)]
            elif not preview_on and _jasna_can_fragment(CFG["jasna_exe"]):
                argv.append("--fmp4")
            # primary spatial denoise on restored crops (jasna --denoise), independent
            # of the RTX secondary pass. Validated to jasna's accepted levels. With LTX
            # it only applies to the BasicVSR++ share of an auto-split.
            denoise_primary = str(o.get("denoise") or CFG.get("jasna_denoise") or "").lower()
            if denoise_primary in ("low", "medium", "high") and (not restoration or split):
                argv += ["--denoise", denoise_primary]
            if preview_on:
                argv += ["--segments", seg_string, "--codec", seg_codec]
            # secondary restoration (RTX Super Res etc.): per-job override, else config
            # default. All rtx params are validated against jasna's accepted choices so
            # a bad override (e.g. a hand-crafted API call) can't fail the whole job.
            secondary = str(o.get("secondary") or CFG.get("jasna_secondary") or "").strip()
            if restoration and secondary not in ("", "none", "rtx-super-res"):
                # jasna >=0.13 rejects any other secondary restoration with LTX (even with an auto-split)
                push_log(jid, "decensor: LTX supports only the RTX secondary pass; ignoring '%s'" % secondary, "warn")
                secondary = ""
            if secondary and secondary != "none":
                argv += ["--secondary-restoration", secondary]
                if secondary == "rtx-super-res":
                    _levels = {"low", "medium", "high", "ultra"}
                    quality = str(o.get("rtx_quality") or CFG.get("jasna_rtx_quality") or "ultra").lower()
                    if quality not in _levels:
                        quality = "ultra"
                    try:
                        scale = int(o.get("rtx_scale") or CFG.get("jasna_rtx_scale") or 4)
                    except (TypeError, ValueError):
                        scale = 4
                    if scale not in (2, 4):
                        scale = 4
                    argv += ["--rtx-scale", str(scale), "--rtx-quality", quality]
                    denoise = str(o.get("rtx_denoise") or CFG.get("jasna_rtx_denoise") or "").lower()
                    deblur = str(o.get("rtx_deblur") or CFG.get("jasna_rtx_deblur") or "").lower()
                    if denoise in (_levels | {"none"}):
                        argv += ["--rtx-denoise", denoise]
                    if deblur in (_levels | {"none"}):
                        argv += ["--rtx-deblur", deblur]
            out_stem = os.path.splitext(os.path.basename(src))[0] + "_decensored"
            restored = os.path.join(mid_dir, out_stem + ".mp4")
            jasna_frames = JasnaFrames(frames, restored, ranges=seg_ranges)
            seg_stop = threading.Event()
            _seg = _seg_thread = None
            if preview_on:
                _seg = SegmentPreview(
                    jasna=jasna_frames, src=src,
                    prev_dir=os.path.join(CFG["local_temp"], "preview_" + jid),
                    ffmpeg=FFMPEG, ffprobe=FFPROBE,
                    encoder=CFG.get("jasna_preview_encoder", "libx264"),
                    height=CFG.get("jasna_preview_height", 720),
                    on_update=lambda segs: set_job(jid, segments=segs),
                    log=lambda m: push_log(jid, m, "event"))
                set_job(jid, segments=[], preview_segments=True)
                _seg_thread = threading.Thread(target=_seg.run, args=(seg_stop,),
                                               kwargs={"poll": 1.0}, daemon=True)
                _seg_thread.start()
            # reset the bar for the decensor phase (copy/scan drove it to 100%); the
            # subprocess is silent while it loads/compiles engines, so show an animated
            # "loading" state until the first tqdm frame refines the message + bar.
            set_job(jid, stage=op, progress=0.0, indeterminate=True,
                    message="Loading models & engines", phase="Loading models",
                    pass_no=1, passes=n_phases, pass_progress=0.0, **_PASS_RESET)
            with watch_frames(lambda stop: jasna_frames.capture(stop=stop)):
                rc, cancelled = _stream_subprocess(lane, jid, argv, scale=(0, n_phases), stage=op)
            seg_stop.set()
            if _seg_thread:
                _seg_thread.join()
            if rc == 0 and not cancelled:
                jasna_frames.capture(finished=True)
            if _seg is not None and rc == 0 and not cancelled:
                # Use matched clips the watcher finished, or a short comparison
                # from the assembled result if Jasna removed its scratch first.
                set_job(jid, message="Building decensored sample", indeterminate=True,
                        phase="Building the preview sample", step=None, steps=None, detail=None)
                if _seg.finish():
                    set_job(jid, sample=True)
            if chain and rc == 0 and not cancelled:
                mid = restored
                if not os.path.isfile(mid):
                    rc = 1
                    push_log(jid, "chain: decensor produced no output", "error")
                else:
                    set_job(jid, stage="upscale", message="Upscaling decensored output",
                            indeterminate=True, phase="Loading the upscaler", pass_no=2, passes=n_phases,
                            pass_progress=0.0, **_PASS_RESET)
                    push_log(jid, "chain: upscaling decensored output", "event")
                    enc = o.get("encoder") or resolve_lane_encoder("ai")
                    argv = [CFG["venv_python"], os.path.join(HERE, "upscale_cli.py"),
                            "--input", mid, "--output-dir", out_dir,
                            "--ffmpeg", FFMPEG, "--encoder", enc,
                            "--model", _safe_model(o),
                            "--device", "cuda:%d" % CFG["ai_gpu_index"]]
                    if CFG["ai_fp16"] and not o.get("no_fp16"):
                        argv.append("--fp16")
                    if o.get("no_trt") or not CFG.get("upscale_trt", True):
                        argv.append("--no-trt")
                    upscale_part = os.path.join(out_dir, out_stem + ".upscaling.tmp.mp4")
                    with watch_frames(lambda stop: frames.capture(upscale_part, windows=jasna_frames.ranges, stop=stop)):
                        rc, cancelled = _stream_subprocess(lane, jid, argv, scale=(1, n_phases))
            elif not chain and rc == 0 and not cancelled:
                # decensor-only: jasna assembled locally in mid_dir; copy just the finished
                # file to the NAS scratch (out_dir) for the coordinator to import. Write to
                # a .partial name + atomic replace so _newest_video never sees a half-copy.
                produced_local = restored
                if not os.path.isfile(produced_local):
                    rc = 1
                    push_log(jid, "decensor produced no output", "error")
                else:
                    dest = os.path.join(out_dir, os.path.basename(produced_local))
                    tmp_dest = dest + ".partial"
                    push_log(jid, "assembled locally; copying result to NAS (%.1f GB)..."
                             % (os.path.getsize(produced_local) / (1 << 30)), "event")
                    try:
                        _copy_with_progress(jid, produced_local, tmp_dest,
                                            label="Copying result to NAS", stage=op, hold=1.0,
                                            phase="Saving result")
                        os.replace(tmp_dest, dest)
                    except OSError as exc:
                        rc = 1
                        push_log(jid, "copy to NAS failed: %s" % exc, "error")
                        _purge(tmp_dest)
        else:
            raise RuntimeError("unsupported op on this runner: " + op)
        if rc == 0 and not cancelled and op != "decensor":
            produced = _newest_video(out_dir)
            if produced:
                windows = jasna_frames.ranges if op == "decensor+upscale" else None
                frames.capture(produced, windows=windows, finished=True)
    finally:
        if seg_stop:
            seg_stop.set()
            if _seg_thread:
                _seg_thread.join()
        # retry-purge: on cancel/stall the tree-killed child can briefly hold these
        # locked (Windows), so a one-shot delete would silently leak multi-GB temps.
        _purge(tmp_copy)
        _purge(mid_dir)
        _purge(jasna_work)

    if cancelled:
        set_job(jid, state="cancelled", message="Cancelled", indeterminate=False, _ended_at=time.time())
        push_log(jid, "Cancelled", "warn")
        return
    if rc != 0:
        set_job(jid, state="error", message="%s exited %s" % (op, rc), indeterminate=False,
                error="%s exited %s" % (op, rc), _ended_at=time.time())
        return
    produced = _newest_video(out_dir)
    if not produced:
        set_job(jid, state="error", message="no output produced", indeterminate=False,
                error="no output produced", _ended_at=time.time())
        return
    set_job(jid, state="done", progress=1.0, message="Done", indeterminate=False, phase="Done",
            step=None, steps=None, detail=None, eta=0,
            output_path=to_container(produced), _ended_at=time.time())
    push_log(jid, "Done -> " + to_container(produced), "event")


# --------------------------------------------------------------------------- #
# live before/after preview
# --------------------------------------------------------------------------- #

def _jasna_restoration(opts):
    # An explicit choice (including BasicVSR++) overrides both runner defaults.
    if str(opts.get("restoration") or "").strip():
        restoration, split = str(opts["restoration"]).lower(), opts.get("ltx_auto_split")
    else:
        restoration = str(CFG.get("jasna_restoration") or "").lower()
        split = CFG.get("jasna_ltx_auto_split")
    if restoration not in ("ltx-basic", "ltx", "ltx-4step", "ltx-8step"):
        return "", 0
    try:
        split = int(split or 0)
    except (ValueError, TypeError):
        split = 0
    return restoration, split if 1 <= split <= 100 else 0


@lru_cache(maxsize=1)
def _jasna_can_fragment(exe):
    # Older Jasna builds do not support this flag. Probe the CLI once, not the GPU.
    try:
        result = subprocess.run([exe, "--help"], capture_output=True, timeout=15,
                                creationflags=NOWIN)
        return result.returncode == 0 and b"--fmp4" in result.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def preview_path(jid, which, pair=None):
    with _jobs_lock:
        j = _jobs.get(jid)
    if not j:
        return None
    od = to_local(j["_opts"]["output_dir"])
    if not od:
        return None
    directory = os.path.join(od, ".preview")
    return pair_path(directory, which, latest_pair(directory) if pair is None else pair)


def seg_preview_path(jid, n, which):
    """Local path to a segment-preview clip (seg<N>_before/after.mp4), or None."""
    with _jobs_lock:
        job = _jobs.get(jid)
        if not job or not any(s["n"] == int(n) for s in job.get("segments", [])):
            return None
    p = os.path.join(CFG["local_temp"], "preview_" + jid, "seg%d_%s.mp4" % (int(n), which))
    return p if os.path.isfile(p) else None


def sample_preview_path(jid):
    """Local path to the concatenated decensored-only sample clip, or None."""
    with _jobs_lock:
        job = _jobs.get(jid)
        if not job or not job.get("sample"):
            return None
    p = os.path.join(CFG["local_temp"], "preview_" + jid, "sample.mp4")
    return p if os.path.isfile(p) else None


def _input_codec(path):
    """ffprobe the input's video codec (h264|hevc|av1|...) - smart mode --segments
    requires the output codec to match the input, so we gate + pass it."""
    try:
        r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=codec_name", "-of",
                            "default=nw=1:nk=1", path],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=25, creationflags=NOWIN)
        return r.stdout.strip().lower()
    except Exception:  # noqa: BLE001
        return ""


def _scan_mosaics(jid, src):
    """Headless mosaic scan (scan_cli.py, onnxruntime DirectML) -> the --segments
    ranges for smart mode. Returns (segments_string, ranges_list); ("", None) on
    failure or no mosaics. Runs on the 3080 via DirectX BEFORE the decensor pass,
    so it never contends with the job's restoration."""
    onnx = CFG.get("rfdetr_onnx") or ""
    if not onnx or not os.path.isfile(onnx):
        push_log(jid, "preview: rfdetr onnx not found (%s); no preview" % onnx, "warn")
        return "", None
    argv = [CFG["venv_python"], os.path.join(HERE, "scan_cli.py"),
            "--input", src, "--onnx", onnx, "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE,
            "--provider", str(CFG.get("jasna_scan_provider", "trt")),
            "--stride-seconds", str(CFG.get("jasna_preview_stride", 0.75))]
    push_log(jid, "preview: scanning for mosaic segments...", "event")
    set_job(jid, stage="scan", progress=0.0, indeterminate=True,
            message="Scanning for mosaic segments", phase="Scanning for mosaics",
            step=None, steps=None, detail=None, estimate=False)
    data = None
    # stream live so the (multi-minute) scan shows progress instead of a silent wait
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                creationflags=NOWIN)
        for line in proc.stdout:
            line = line.rstrip("\n").strip()
            if not line:
                continue
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                    continue
                except ValueError:
                    pass
            m = re.match(r"scan-progress:\s*(\d+)%", line)
            if m:
                set_job(jid, stage="scan", progress=round(int(m.group(1)) / 100.0, 3),
                        indeterminate=False, message="Scanning for mosaics %s%%" % m.group(1),
                        phase="Scanning for mosaics", detail="%s%%" % m.group(1))
            else:
                push_log(jid, line, "proc")
        proc.wait()
    except Exception as exc:  # noqa: BLE001
        push_log(jid, "preview: scan failed: %r" % exc, "warn")
        return "", None
    if not data:
        push_log(jid, "preview: scan produced no ranges", "warn")
        return "", None
    # If the scan couldn't decode most of the video, DON'T trust its ranges: smart mode
    # would leave the unscanned tail censored. Fall back to a full decensor (jasna does its
    # own reliable whole-video detection) - correctness over the preview/speed.
    if data.get("incomplete") or (data.get("coverage") is not None and data.get("coverage") < 0.9):
        push_log(jid, "preview: scan only covered %.0f%% of the video - falling back to a FULL "
                 "decensor so nothing is missed (no smart-mode preview this run)"
                 % (100.0 * (data.get("coverage") or 0.0)), "warn")
        return "", None
    ranges = data.get("ranges") or []
    push_log(jid, "preview: %d mosaic range(s) via %s (%d/%d samples, %.0f%% coverage, max %.2f)" % (
        len(ranges), data.get("provider", "?"), data.get("n_hits", 0),
        data.get("n_samples", 0), 100.0 * (data.get("coverage") or 1.0),
        data.get("max_score", 0.0)), "event")
    return data.get("segments", ""), ranges


# --------------------------------------------------------------------------- #
# GPU / iGPU telemetry
# --------------------------------------------------------------------------- #

_gpu = {"nvidia": {}, "igpu": {}}
_gpu_lock = threading.Lock()


def _numf(s):
    try:
        return float(str(s).replace(",", "."))       # locale-tolerant
    except (ValueError, TypeError):
        return None


def read_nvidia():
    try:
        q = "utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw"
        out = subprocess.run(["nvidia-smi", "-i", str(CFG["ai_gpu_index"]),
                              "--query-gpu=" + q, "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=5, creationflags=NOWIN)
        v = [x.strip() for x in out.stdout.strip().splitlines()[0].split(",")]
        if len(v) >= 5:
            return {"name": "RTX (AI)", "util": _numf(v[0]), "mem_used": _numf(v[1]),
                    "mem_total": _numf(v[2]), "temp": _numf(v[3]), "power": _numf(v[4])}
    except Exception:  # noqa: BLE001
        pass
    return {}


def read_igpu():
    if not IS_WIN:
        return {}
    try:
        out = subprocess.run(
            ["typeperf", r"\GPU Engine(*engtype_Video*)\Utilization Percentage", "-sc", "2"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10, creationflags=NOWIN)
        rows = [l for l in out.stdout.splitlines() if l.startswith('"')]
        if len(rows) >= 2:
            vals = []
            for x in rows[-1].split(",")[1:]:
                n = _numf(x.strip().strip('"'))
                if n is not None:
                    vals.append(n)
            if vals:
                return {"name": "iGPU (QSV)", "util": round(min(100.0, sum(vals)), 1)}
    except Exception:  # noqa: BLE001
        pass
    return {}


def gpu_poller():
    tick = 0
    while True:
        with _gpu_lock:
            _gpu["nvidia"] = read_nvidia()
            if tick % 2 == 0:                         # iGPU counter is costly - poll half as often
                _gpu["igpu"] = read_igpu()
        tick += 1
        time.sleep(3)


def gpu_snapshot():
    with _gpu_lock:
        return {"nvidia": dict(_gpu["nvidia"]), "igpu": dict(_gpu["igpu"])}


_node = {"paused": False}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def decensor_available():
    return bool(CFG["jasna_exe"]) and os.path.isfile(CFG["jasna_exe"])


def enabled_ops():
    ops = []
    if CFG["lanes"].get("ai"):
        ops += ["upscale"]
        if decensor_available():
            ops += ["decensor", "decensor+upscale"]
    if CFG["lanes"].get("transcode"):
        ops += ["transcode"]
    return ops


def enabled_engines():
    """Per-op engine identity so the coordinator + dashboard can name what
    actually runs on this node (Jasna here, not just 'decensor'). Only enabled
    ops appear; additive - the coordinator tolerates its absence on older runners."""
    ops = enabled_ops()
    eng = {}
    if "decensor" in ops:
        eng["decensor"] = "jasna"
    if "decensor+upscale" in ops:
        eng["decensor+upscale"] = "jasna"
    if "upscale" in ops:
        eng["upscale"] = "span"
    return eng


# >>> event stream (this block is identical in lada_runner.py; tests/test_runner_stream.py keeps them in step) >>>
EVENT_TICK = 0.25            # how often the stream looks for changes (so at most ~4 job/log events a second)
EVENT_PING = 15              # a comment line this often when nothing else was sent: a dead link is noticed
EVENT_GPU_EVERY = 1.0        # GPU meters at most once a second, and only when a value changed
EVENT_LOG_BATCH = 200        # log lines per frame; the rest follow on the next tick
EVENT_WRITE_TIMEOUT = 20     # a reader that takes nothing for this long is dropped (it reconnects and resyncs)


def sse_frame(event, data, eid):
    """One Server-Sent Events frame: id, event name and one line of JSON."""
    return ("id: %d\nevent: %s\ndata: %s\n\n" % (eid, event, json.dumps(data, separators=(",", ":")))).encode()


def stream_events(write, health, gpu, jobs, log_since, stop=None, tick=EVENT_TICK,
                  ping=EVENT_PING, gpu_every=EVENT_GPU_EVERY):
    """Push this runner's state to ONE client until write() raises OSError (client gone) or `stop`
    is set. A new client first gets everything (health, gpu, every job, buffered log lines); after
    that only what changed: `health`, `gpu`, `job` (the GET /jobs/<id> dict), `log` ({id, cursor,
    lines}). Each client has its own thread and its own cursors and compares against what IT last
    saw, so a slow reader only ever delays itself: when it catches up it is sent the current
    state, not a backlog. Nothing here touches job work."""
    eid = 0
    last_write = last_gpu = 0.0
    sent = {}                              # "health" / "gpu" / job id -> JSON last sent
    cursors = {}                           # job id -> highest log seq sent

    def emit(event, data):
        nonlocal eid, last_write
        eid += 1
        write(sse_frame(event, data, eid))
        last_write = time.monotonic()

    def changed(key, event, data):
        text = json.dumps(data, sort_keys=True)
        if sent.get(key) != text:
            sent[key] = text
            emit(event, data)

    def safe(fn, *a):
        try:
            return fn(*a)
        except OSError:
            raise
        except Exception:  # noqa: BLE001 - one bad snapshot must not end the stream
            logging.debug("event stream: snapshot failed", exc_info=True)
            return None

    write(b"retry: 3000\n\n")
    last_write = time.monotonic()
    while stop is None or not stop.is_set():
        now = time.monotonic()
        h = safe(health)
        if h is not None:
            changed("health", "health", h)
        if now - last_gpu >= gpu_every:
            last_gpu = now
            g = safe(gpu)
            if g is not None:
                changed("gpu", "gpu", g)
        js = safe(jobs) or []
        live = set()
        for j in js:
            jid = j["id"]
            live.add(jid)
            # lines before state: a client that sees "done" has already been sent every line
            if j.get("log_cursor", 0) > cursors.get(jid, 0):
                cur, lines = safe(log_since, jid, cursors.get(jid, 0)) or (0, [])
                lines = lines[:EVENT_LOG_BATCH]
                if lines:
                    cursors[jid] = lines[-1]["seq"]
                    emit("log", {"id": jid, "cursor": cursors[jid], "lines": lines})
            changed(jid, "job", j)
        for gone in [k for k in sent if k not in live and k not in ("health", "gpu")]:
            sent.pop(gone, None)
            cursors.pop(gone, None)
        if time.monotonic() - last_write >= ping:
            write(b": ping\n\n")
            last_write = time.monotonic()
        if stop is not None:
            stop.wait(tick)
        else:
            time.sleep(tick)
# <<< event stream <<<


def health_payload():
    return {
        "ok": True, "node": CFG["node_name"], "kind": "windows", "events": True,
        "ops": enabled_ops(), "engines": enabled_engines(),
        "encoders": {"ai": resolve_lane_encoder("ai"),
                     "transcode": resolve_lane_encoder("transcode")},
        "lanes": {n: {"busy": l.busy(), "paused": l.paused, "gpu": l.gpu_label,
                      "job": l.running_id} for n, l in LANES.items()},
        "paused": _node["paused"], "busy": any(l.busy() for l in LANES.values())}


def _jobs_public():
    with _jobs_lock:
        return [public(j) for j in _jobs.values()]


def _gpu_nvidia():
    with _gpu_lock:
        return dict(_gpu["nvidia"])


def log_since_cursor(jid, after):
    return log_cursor(jid), log_since(jid, after)


class Handler(BaseHTTPRequestHandler):
    server_version = "stashify-winrunner/1.12.0"
    # Keep connections open between requests (every response carries its length).
    # A new connection per poll piled up thousands of lingering closed ones on
    # Windows, and new connects that collided with them were dropped.
    protocol_version = "HTTP/1.1"
    timeout = 90                     # an idle kept-open connection is closed after this

    def log_message(self, fmt, *args):
        logging.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        if not TOKEN:
            return False   # no token configured -> deny (server also binds localhost)
        got = self.headers.get("X-Runner-Token") or self.headers.get("X-Lada-Token", "")
        return hmac.compare_digest(got, TOKEN)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n <= 0 or n > MAX_BODY:
            if n > MAX_BODY:
                self.close_connection = True   # unread body: this connection can't be reused
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, TypeError):
            return {}

    def _send_file(self, path, ctype, inject_token=False):
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            return self._send(404, {"error": "not found"})
        if inject_token:
            body = body.replace(b"__RUNNER_TOKEN__", TOKEN.encode())
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _events(self):
        """GET /events: one long-lived Server-Sent Events stream (see stream_events). No
        Content-Length: the response ends when either side closes the connection."""
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def write(b):
            self.wfile.write(b)
            self.wfile.flush()
        try:
            self.connection.settimeout(EVENT_WRITE_TIMEOUT)
            stream_events(write, health_payload, _gpu_nvidia, _jobs_public, log_since_cursor)
        except OSError:
            pass                                   # the client went away

    def do_GET(self):
        raw = self.path.split("?", 1)[0].rstrip("/")
        if raw in ("", "/"):
            return self._send_file(os.path.join(HERE, "webui", "index.html"),
                                   "text/html", inject_token=True)
        if raw == "/ping":            # unauth discovery beacon (no sensitive data)
            return self._send(200, {"stashify": True, "node": CFG["node_name"],
                                    "kind": "windows", "ops": enabled_ops(),
                                    "engines": enabled_engines(), "events": True})
        if not self._authed():
            return self._send(401, {"error": "bad token"})
        if raw == "/events":
            return self._events()
        if raw == "/health":
            return self._send(200, health_payload())
        if raw == "/gpu":
            return self._send(200, _gpu_nvidia())
        if raw == "/stats":
            return self._send(200, {"gpus": gpu_snapshot(),
                                    "lanes": {n: {"busy": l.busy(), "paused": l.paused,
                                                  "job": l.running_id} for n, l in LANES.items()},
                                    "paused": _node["paused"]})
        m = re.match(r"^/jobs/([0-9a-f]+)/preview/(before|after)\.jpg$", raw)
        if m:
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            p = preview_path(m.group(1), m.group(2), query.get("pair", [None])[0])
            return self._send_file(p, "image/jpeg") if p else self._send(404, {"error": "no preview"})
        m = re.match(r"^/jobs/([0-9a-f]+)/seg/(\d+)/(before|after)\.mp4$", raw)
        if m:
            p = seg_preview_path(m.group(1), m.group(2), m.group(3))
            return self._send_file(p, "video/mp4") if p else self._send(404, {"error": "no segment"})
        m = re.match(r"^/jobs/([0-9a-f]+)/sample\.mp4$", raw)
        if m:
            p = sample_preview_path(m.group(1))
            return self._send_file(p, "video/mp4") if p else self._send(404, {"error": "no sample"})
        m = re.match(r"^/jobs/([0-9a-f]+)/segments$", raw)
        if m:
            with _jobs_lock:
                j = _jobs.get(m.group(1))
            return self._send(200, {"segments": (j.get("segments") if j else None) or []})
        if raw == "/jobs":
            with _jobs_lock:
                return self._send(200, [public(j) for j in _jobs.values()])
        m = re.match(r"^/jobs/([0-9a-f]+)/log$", raw)
        if m:
            from urllib.parse import urlparse, parse_qs
            after = int((parse_qs(urlparse(self.path).query).get("after", ["0"])[0]) or 0)
            return self._send(200, {"cursor": log_cursor(m.group(1)),
                                    "lines": log_since(m.group(1), after)})
        m = re.match(r"^/jobs/([0-9a-f]+)$", raw)
        if m:
            with _jobs_lock:
                j = _jobs.get(m.group(1))
            return self._send(200, public(j)) if j else self._send(404, {"error": "no such job"})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        raw = self.path.split("?", 1)[0].rstrip("/")
        if not self._authed():
            return self._send(401, {"error": "bad token"})
        if raw == "/run":
            b = self._body()
            op = b.get("op") or "upscale"
            if op not in enabled_ops():
                return self._send(400, {"error": "op '%s' not supported on this node" % op})
            if not b.get("input") or not b.get("output_dir"):
                return self._send(400, {"error": "input and output_dir required"})
            if to_local(b["input"]) is None or to_local(b["output_dir"]) is None:
                return self._send(400, {"error": "input/output_dir must be within a configured path prefix"})
            if _node["paused"]:
                return self._send(409, {"error": "node is paused/draining"})
            jid = uuid.uuid4().hex[:12]
            job = {"id": jid, "state": "queued", "progress": 0.0, "message": "Queued",
                   "op": op, "lane": lane_for(op), "stage": None, "frame": None,
                   "total_frames": None, "fps": None, "speed": None, "eta": None,
                   "indeterminate": True,
                   "output_path": None, "error": None, "started_at": None, "_opts": b}
            with _jobs_lock:
                _jobs[jid] = job
                _evict_jobs()
            LANES[lane_for(op)].submit(jid)
            return self._send(202, public(job))
        m = re.match(r"^/jobs/([0-9a-f]+)/(cancel|pause|resume)$", raw)
        if m:
            jid, action = m.group(1), m.group(2)
            with _jobs_lock:
                j = _jobs.get(jid)
            if not j:
                return self._send(404, {"error": "no such job"})
            lane = LANES.get(j.get("lane"))
            running = lane and lane.running_id == jid
            if action == "cancel":
                if running:
                    lane.do_cancel()
                else:
                    set_job(jid, state="cancelled", message="Cancelled", _ended_at=time.time())
                return self._send(202, {"ok": True})
            if not running:
                return self._send(409, {"error": "job not running"})
            ok = lane.do_pause() if action == "pause" else lane.do_resume()
            if ok:
                set_job(jid, paused=(action == "pause"),
                        message="Paused" if action == "pause" else "Resumed")
            return self._send(202 if ok else 409, {"ok": ok})
        m = re.match(r"^/node/(pause|resume)$", raw)
        if m:
            _node["paused"] = (m.group(1) == "pause")
            return self._send(202, {"paused": _node["paused"]})
        return self._send(404, {"error": "not found"})


def _shutdown():
    for lane in LANES.values():
        if lane.busy():
            lane.do_cancel()


def _sweep_temp():
    """Remove job leftovers (jasna_*/mid_* dirs, in_* copies) from local_temp.
    Nothing is active at startup, so anything matching is an orphan from a
    crash/power-loss - a killed runner can't run its per-job cleanup."""
    try:
        for name in os.listdir(CFG["local_temp"]):
            if name.startswith(("jasna_", "mid_", "in_", "preview_")):
                p = os.path.join(CFG["local_temp"], name)
                shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.remove(p)
    except OSError:
        pass


def main():
    global LANES
    if psutil is None:
        log.error("psutil not installed - cancel can't kill child trees and pause/resume no-op. "
                  "Install it in the venv.")
    _sweep_temp()
    _restore_sleep()
    LANES = {}
    if CFG["lanes"].get("ai"):
        LANES["ai"] = Lane("ai", "nvidia")
    if CFG["lanes"].get("transcode"):
        LANES["transcode"] = Lane("transcode", "igpu")
    atexit.register(_shutdown)
    # warm encoder probes at startup so /health never blocks on ffmpeg
    for lane in ("ai", "transcode"):
        if CFG["lanes"].get(lane):
            resolve_lane_encoder(lane)
    threading.Thread(target=gpu_poller, daemon=True).start()
    bind = "0.0.0.0" if TOKEN else "127.0.0.1"
    if not TOKEN:
        log.warning("no token set - binding 127.0.0.1 only and DENYING API calls. Set a token to accept remote jobs.")
    try:
        httpd = ThreadingHTTPServer((bind, PORT), Handler)
    except OSError as e:
        win = getattr(e, "winerror", None)
        if win == 10013:   # WSAEACCES - port is reserved, not in use
            log.critical(
                "cannot bind %s:%s - WinError 10013: the port is reserved by Windows "
                "(WinNAT/Hyper-V dynamic pool; these ranges reshuffle every reboot). "
                "Reserve it permanently in an ELEVATED shell:  net stop winnat  &&  "
                "netsh int ipv4 add excludedportrange protocol=tcp startport=%s numberofports=1 store=persistent"
                "  &&  net start winnat   (inspect with: netsh int ipv4 show excludedportrange tcp)",
                bind, PORT, PORT)
        elif win == 10048:   # WSAEADDRINUSE
            log.critical("cannot bind %s:%s - WinError 10048: another process is already using this port.", bind, PORT)
        else:
            log.critical("cannot bind %s:%s - %s", bind, PORT, e)
        raise
    log.info("stashify-winrunner '%s' on %s:%s | ops=%s | ffmpeg=%s",
             CFG["node_name"], bind, PORT, enabled_ops(), FFMPEG)
    try:
        httpd.serve_forever()
    finally:
        _shutdown()


if __name__ == "__main__":
    main()

"""Prepare Jasna's LTX model files without Jasna's terminal prompt.

Jasna >= 0.13 refuses to start an LTX job whose model files are missing or from an older
release unless it can ask "Download? [y/N]" on a terminal; the runner has none. This
downloads the files the chosen --restoration-model-name needs from the same place Jasna
does (huggingface.co/Kruk2/ltx-restore, hf-mirror.com as fallback; see model_branch for the
branch), verifies them against the sha256 Hugging Face publishes, and puts them where
Jasna looks (<jasna dir>/model_weights/ltx-restore, ".enc" names as the frozen build uses).

Stdlib only (runs inside the runner's venv next to decensor_cli.py).
"""
import hashlib
import json
import os
import shutil
import time
import urllib.error
import urllib.request

REPO = "Kruk2/ltx-restore"
SOURCES = ("https://huggingface.co/%s/resolve/{branch}" % REPO,
           "https://hf-mirror.com/%s/resolve/{branch}" % REPO)
TREE_API = "https://huggingface.co/api/models/%s/tree/{branch}" % REPO
REFS_APIS = tuple("%s/api/models/%s/refs" % (host, REPO) for host in ("https://huggingface.co", "https://hf-mirror.com"))
MARKS = ".stashify-verified.json"        # name -> {size, mtime_ns, sha256} of files we verified
CHUNK = 1 << 22
LOG_EVERY = 15.0                         # seconds between progress lines (the stall watchdog needs output)

# Jasna's published names (jasna/ltx/model_files.py), without ".safetensors.enc".
TRANSFORMERS = {
    "ltx-basic": "ltx-restore-alpha1-distill1-int8",
    "ltx": "ltx-restore-alpha2-distill2-int8",
    "ltx-4step": "ltx-restore-alpha2-distill4-int8",
    "ltx-8step": "ltx-restore-alpha1-distill8-int8",
    "ltx-undistilled": "ltx-restore-alpha1-int8",
}
# Basic Quality takes the distilled VAE pair; every other model the full one.
VAES = {"ltx-basic": ("vae", "vae-decoder-max", "vae-encoder-half")}
DEFAULT_VAES = ("vae", "vae-decoder-full")


def needed_names(model):
    """The published file names Jasna loads for ``--restoration-model-name model`` (default
    VAEs, int8 weights, current models)."""
    if model not in TRANSFORMERS:
        raise ValueError("unknown LTX model: %r" % (model,))
    return ["%s.safetensors.enc" % n for n in (TRANSFORMERS[model], *VAES.get(model, DEFAULT_VAES))]


def model_branch(version, branches=None, timeout=30):
    """The Hugging Face branch holding the LTX models of Jasna ``version`` (a tuple): the newest
    numbered branch not newer than it. Upstream adds a branch only when the models change, named
    after that release (Jasna 0.13.2 still loads branch 0.13.0), so there is none per release."""
    if branches is None:
        error = None
        for url in REFS_APIS:
            try:
                request = urllib.request.Request(url, headers={"User-Agent": "stashify-runner"})
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    branches = [b["name"] for b in json.load(response).get("branches", [])]
                break
            except (urllib.error.URLError, OSError, ValueError) as exc:
                error = exc
        else:
            raise RuntimeError("could not list the LTX model branches (%s)" % error)
    numbered = []
    for name in branches:
        try:
            numbered.append(tuple(int(p) for p in name.split(".")))
        except ValueError:
            continue                      # "main" and the like
    usable = [b for b in numbered if b <= tuple(version)]
    if not usable:
        raise RuntimeError("Hugging Face has no LTX model branch for Jasna %s" % ".".join(map(str, version)))
    return ".".join(map(str, max(usable)))


def fetch_manifest(branch, timeout=30):
    """{file name: (size, sha256)} of the branch's LFS files, from Hugging Face."""
    request = urllib.request.Request(TREE_API.format(branch=branch), headers={"User-Agent": "stashify-runner"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        rows = json.load(response)
    return {r["path"]: (int(r["lfs"]["size"]), r["lfs"]["oid"]) for r in rows if r.get("lfs")}


def _read_marks(directory):
    try:
        with open(os.path.join(directory, MARKS), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_marks(directory, marks):
    tmp = os.path.join(directory, MARKS + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(marks, fh)
    os.replace(tmp, os.path.join(directory, MARKS))


def _hash_file(path, log, label):
    digest, done, last = hashlib.sha256(), 0, time.time()
    total = os.path.getsize(path)
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            done += len(chunk)
            if time.time() - last >= LOG_EVERY:
                last = time.time()
                log("decensor: verifying %s (%d%%)" % (label, 100 * done // max(1, total)))
    return digest.hexdigest()


def _commit(part, target):
    """Rename over the target; Windows virus scanners can hold either file for a moment."""
    for attempt in range(40):
        try:
            os.replace(part, target)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 39:
                raise
            time.sleep(0.25)


def _open(url, offset):
    headers = {"User-Agent": "stashify-runner"}
    if offset:
        headers["Range"] = "bytes=%d-" % offset
    response = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30)
    if response.status == 206 and offset and not (response.headers.get("Content-Range") or "").startswith(
            "bytes %d-" % offset):
        response.close()
        return _open(url, 0)
    return response, (offset if response.status == 206 else 0)


def _download(name, size, sha256, directory, branch, log, done_before, total):
    target, part = os.path.join(directory, name), os.path.join(directory, name + ".part")
    for attempt in range(2):                       # the second attempt starts from scratch
        offset = os.path.getsize(part) if os.path.isfile(part) else 0
        if offset >= size or attempt:
            offset = 0
        error = None
        for source in SOURCES:
            url = "%s/%s" % (source.format(branch=branch), name)
            try:
                response, offset = _open(url, offset)
                break
            except (urllib.error.URLError, OSError) as exc:
                error = exc
                log("decensor: LTX download from %s failed (%s)" % (url.split("/")[2], exc))
        else:
            raise RuntimeError("could not download %s (%s)" % (name, error))
        digest = hashlib.sha256()
        if offset:
            with open(part, "rb") as fh:
                for chunk in iter(lambda: fh.read(CHUNK), b""):
                    digest.update(chunk)
        received, last = offset, 0.0
        with response, open(part, "ab" if offset else "wb") as out:
            while True:
                chunk = response.read(CHUNK)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                received += len(chunk)
                if received > size:
                    break
                if time.time() - last >= LOG_EVERY:
                    last = time.time()
                    got = done_before + received
                    log("decensor: downloading LTX model files %d%% (%.1f of %.1f GB)"
                        % (100 * got // max(1, total), got / 1e9, total / 1e9))
        if received == size and digest.hexdigest() == sha256:
            _commit(part, target)
            return
        os.remove(part)
        log("decensor: %s failed its checksum%s" % (name, "; downloading it again" if not attempt else ""))
    raise RuntimeError("%s is corrupted (checksum mismatch) after two downloads" % name)


def ensure(directory, model, branch, log, manifest=None):
    """Make the model's files present and verified in ``directory``; returns the names that
    were downloaded. Raises RuntimeError/OSError when that is not possible."""
    names = needed_names(model)
    manifest = manifest or fetch_manifest(branch)
    missing = [n for n in names if n not in manifest]
    if missing:
        raise RuntimeError("Hugging Face branch %s has no %s" % (branch, ", ".join(missing)))
    os.makedirs(directory, exist_ok=True)
    marks, todo = _read_marks(directory), []
    for name in names:
        size, sha = manifest[name]
        path = os.path.join(directory, name)
        try:
            info = os.stat(path)
        except OSError:
            todo.append(name)
            continue
        mark = marks.get(name) or {}
        if info.st_size != size:
            os.remove(path)               # a model of an older Jasna: unusable now
            todo.append(name)
        elif not (mark.get("sha256") == sha and mark.get("size") == size and mark.get("mtime_ns") == info.st_mtime_ns):
            if _hash_file(path, log, name) != sha:
                os.remove(path)
                todo.append(name)
                continue
            marks[name] = {"size": size, "mtime_ns": info.st_mtime_ns, "sha256": sha}
    if not todo:
        _write_marks(directory, marks)
        return []
    total = sum(manifest[n][0] for n in todo)
    have = sum(os.path.getsize(os.path.join(directory, n + ".part")) for n in todo
               if os.path.isfile(os.path.join(directory, n + ".part")))
    free = shutil.disk_usage(directory).free
    if free < total - have + (1 << 30):
        raise RuntimeError("not enough disk space for the LTX models: need %.1f GB, %.1f GB free in %s"
                           % ((total - have) / 1e9, free / 1e9, directory))
    log("decensor: LTX model files for Jasna %s are missing or outdated; downloading %.1f GB "
        "(one time, resumes if interrupted)" % (branch, total / 1e9))
    done = 0
    for name in todo:
        size, sha = manifest[name]
        _download(name, size, sha, directory, branch, log, done, total)
        info = os.stat(os.path.join(directory, name))
        marks[name] = {"size": size, "mtime_ns": info.st_mtime_ns, "sha256": sha}
        _write_marks(directory, marks)
        done += size
    log("decensor: LTX model files ready")
    return todo

import json
import os
import shutil
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def cgroup_cpus():
    try:
        with open("/sys/fs/cgroup/cpu.max", encoding="utf-8") as f:
            quota, period = f.read().split()
        if quota != "max":
            return max(1, int(int(quota) / int(period)))
    except (OSError, ValueError):
        pass
    return os.cpu_count() or 1


def cgroup_available():
    try:
        with open("/sys/fs/cgroup/memory.max", encoding="utf-8") as f:
            limit = f.read().strip()
        with open("/sys/fs/cgroup/memory.current", encoding="utf-8") as f:
            used = int(f.read().strip())
        if limit != "max":
            return max(0, int(limit) - used)
    except (OSError, ValueError):
        pass
    return None


CPUS = cgroup_cpus()
os.cpu_count = lambda: CPUS

import psutil  # noqa: E402

import pipeline  # noqa: E402
from config import DEFAULTS  # noqa: E402

pipeline.THREADS = CPUS
_virtual_memory = psutil.virtual_memory


def virtual_memory():
    real = _virtual_memory()
    available = cgroup_available()
    return real if available is None else real._replace(available=min(real.available, available))


pipeline.psutil.virtual_memory = virtual_memory

BUCKET = "colloquia"
TABLE = "colloquia_sessions"
PROGRESS_EVERY = 4.0
CFG = {**DEFAULTS, "model": os.environ.get("COLLOQUIA_MODEL", "large-v3-turbo"), "language": "es", "keep_wav": False}


class Supabase:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    def request(self, method, path, body=None, headers=None, raw=False):
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        req = urllib.request.Request(f"{self.url}{path}", data=data, method=method)
        req.add_header("apikey", self.key)
        req.add_header("Authorization", f"Bearer {self.key}")
        if body is not None and not isinstance(body, bytes):
            req.add_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            req.add_header(name, value)
        with urllib.request.urlopen(req, timeout=600) as res:
            payload = res.read()
        if raw:
            return payload
        return json.loads(payload) if payload else None

    def session(self, session_id):
        rows = self.request("GET", f"/rest/v1/{TABLE}?id=eq.{session_id}&select=*")
        if not rows:
            raise LookupError(f"No existe la sesión {session_id}")
        return rows[0]

    def update(self, session_id, values):
        self.request("PATCH", f"/rest/v1/{TABLE}?id=eq.{session_id}", values, {"Prefer": "return=minimal"})

    def list(self, prefix):
        return self.request(
            "POST",
            f"/storage/v1/object/list/{BUCKET}",
            {"prefix": prefix, "limit": 1000, "sortBy": {"column": "name", "order": "asc"}},
        )

    def download(self, path, dest):
        quoted = urllib.parse.quote(path)
        req = urllib.request.Request(f"{self.url}/storage/v1/object/{BUCKET}/{quoted}")
        req.add_header("apikey", self.key)
        req.add_header("Authorization", f"Bearer {self.key}")
        with urllib.request.urlopen(req, timeout=600) as res, open(dest, "ab") as out:
            shutil.copyfileobj(res, out)

    def upload(self, path, file, content_type):
        with open(file, "rb") as f:
            data = f.read()
        self.request(
            "POST",
            f"/storage/v1/object/{BUCKET}/{urllib.parse.quote(path)}",
            data,
            {"Content-Type": content_type, "x-upsert": "true"},
        )

    def remove(self, paths):
        if paths:
            self.request("DELETE", f"/storage/v1/object/{BUCKET}", {"prefixes": paths})


def now():
    return datetime.now(timezone.utc).isoformat()


def run(db, session_id):
    row = db.session(session_id)
    base = f"{row['clinic_id']}/{session_id}"
    parts = sorted(o["name"] for o in db.list(f"{base}/parts/") if o.get("id"))
    if not parts:
        raise RuntimeError("La sesión no tiene audio.")

    last = [0.0, None]

    def status(text, p):
        label = text.rstrip("…").rstrip(".")
        t = time.monotonic()
        if label == last[1] and t - last[0] < PROGRESS_EVERY:
            return
        last[0], last[1] = t, label
        try:
            db.update(session_id, {"progress_label": text, "progress": None if p is None else round(min(1, max(0, p)), 3)})
        except urllib.error.URLError as e:
            print(f"No se pudo guardar el progreso: {e}", flush=True)

    db.update(session_id, {"status": "processing", "progress_label": "Preparando el audio…", "progress": None, "error": None})
    work = tempfile.mkdtemp(prefix="colloquia-")
    try:
        audio = os.path.join(work, f"audio.{row['audio_ext']}")
        for name in parts:
            db.download(f"{base}/parts/{name}", audio)
        session_dir = pipeline.import_audio(audio, work)
        meta = pipeline.process(session_dir, CFG, status)
        entries = [
            {"start": round(e["start"], 2), "end": round(e["end"], 2), "role": e["role"], "text": e["text"]}
            for e in pipeline.entries(meta, CFG)
        ]
        status("Guardando el audio…", None)
        mp3 = f"{base}/sesion.mp3"
        db.upload(mp3, os.path.join(session_dir, pipeline.MP3), "audio/mpeg")
        db.update(
            session_id,
            {
                "status": "done",
                "entries": entries,
                "duration_seconds": round(meta["duration"], 1),
                "model": meta["model"],
                "has_literal": bool(meta.get("said")),
                "audio_path": mp3,
                "progress": None,
                "progress_label": None,
                "processed_at": now(),
            },
        )
        db.remove([f"{base}/parts/{name}" for name in parts])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv):
    session_id = argv[0] if argv else os.environ.get("COLLOQUIA_SESSION_ID")
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SECRET_KEY")
    if not session_id or not url or not key:
        print("Faltan COLLOQUIA_SESSION_ID, SUPABASE_URL o SUPABASE_SECRET_KEY.", file=sys.stderr)
        return 2
    db = Supabase(url, key)
    started = time.monotonic()
    print(f"Sesión {session_id}: {CPUS} CPU", flush=True)
    try:
        run(db, session_id)
    except Exception as e:
        traceback.print_exc()
        message = f"{e.__class__.__name__}: {e}"[:500]
        try:
            db.update(session_id, {"status": "error", "error": message, "progress": None, "progress_label": None})
        except Exception:
            traceback.print_exc()
        return 1
    print(f"Sesión {session_id}: lista en {time.monotonic() - started:.0f} s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

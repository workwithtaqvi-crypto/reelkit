"""Tiny local web UI for reelkit (standard library only, bound to 127.0.0.1)."""
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

JOBS = {}
SLOTS = {"hook_clip": "hook", "transition_clip": "transition", "homepage": "homepage", "content": "content", "music": "music"}


def run(port, kit, projects, reel_py, defaults, frozen=False):
    projects.mkdir(exist_ok=True)

    def slug(s):
        return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "project"

    def pdir(name):
        return projects / slug(name)

    def load(name):
        f = pdir(name) / "project.json"
        return json.loads(f.read_text("utf-8")) if f.exists() else None

    def start_job(name, args):
        jid = uuid.uuid4().hex[:8]
        job = {"status": "running", "log": ""}
        JOBS[jid] = job

        def work():
            base = [sys.executable] if frozen else [sys.executable, str(reel_py)]
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            p = subprocess.Popen(base + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 encoding="utf-8", errors="replace", env=env)
            for line in p.stdout:
                job["log"] += line.replace("\r", "\n")
                job["log"] = job["log"][-6000:]
            p.wait()
            job["status"] = "done" if p.returncode == 0 else "error"

        threading.Thread(target=work, daemon=True).start()
        return jid

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def _file(self, path):
            if not path.is_file():
                return self._json({"error": "not found"}, 404)
            size = path.stat().st_size
            ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            start, end, code = 0, size - 1, 200
            rng = self.headers.get("Range")
            if rng and (m := re.match(r"bytes=(\d*)-(\d*)", rng)):
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
                code = 206
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(end - start + 1))
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/":
                return self._file(kit / "ui.html")
            if u.path == "/api/projects":
                return self._json(sorted(p.name for p in projects.iterdir() if (p / "project.json").exists()))
            if u.path == "/api/project":
                c = load(q["name"][0])
                return self._json(c if c is not None else {"error": "none"}, 200 if c is not None else 404)
            if u.path == "/api/job":
                return self._json(JOBS.get(q["id"][0], {"status": "error", "log": "unknown job"}))
            m = re.match(r"^/files/([^/]+)/(.+)$", u.path)
            if m:
                base = pdir(m.group(1)).resolve()
                f = (base / unquote(m.group(2))).resolve()
                if base in f.parents:
                    return self._file(f)
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            n = int(self.headers.get("Content-Length", 0))
            if u.path == "/api/upload":
                d = pdir(q["name"][0])
                slot = q["slot"][0]
                if slot not in SLOTS or not (d / "project.json").exists():
                    return self._json({"error": "bad request"}, 400)
                ext = Path(q.get("filename", ["x.bin"])[0]).suffix.lower()[:8] or ".bin"
                for old in (d / "assets").glob(SLOTS[slot] + ".*"):
                    old.unlink()
                dest = d / "assets" / (SLOTS[slot] + ext)
                with open(dest, "wb") as f:
                    left = n
                    while left > 0:
                        chunk = self.rfile.read(min(1 << 20, left))
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
                cfg = json.loads((d / "project.json").read_text("utf-8"))
                cfg.setdefault("assets", {})[slot] = f"assets/{dest.name}"
                (d / "project.json").write_text(json.dumps(cfg, indent=2), "utf-8")
                return self._json({"ok": True, "file": dest.name})
            body = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/api/save":
                name = slug(body["name"])
                d = projects / name
                (d / "assets").mkdir(parents=True, exist_ok=True)
                old = load(name) or {}
                cfg = old
                for k, v in body["config"].items():
                    if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                        cfg[k].update(v)
                    else:
                        cfg[k] = v
                (d / "project.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False), "utf-8")
                return self._json({"ok": True, "name": name})
            if u.path == "/api/run":
                name = slug(body["name"])
                cmd = body["cmd"]
                if not (projects / name / "project.json").exists():
                    return self._json({"error": "save the project first"}, 400)
                args = {"capture": ["capture", name], "preview": ["preview", name],
                        "draft": ["build", name, "--draft"], "build": ["build", name]}.get(cmd)
                if not args:
                    return self._json({"error": "bad command"}, 400)
                return self._json({"job": start_job(name, args)})
            self._json({"error": "not found"}, 404)

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    url = f"http://127.0.0.1:{port}"
    print(f"reelkit UI running at {url}   (Ctrl+C to stop)")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

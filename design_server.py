"""
design_server.py - open your 3D Print Library in a browser (iPad, iPhone, other PCs).

Run on the PC that holds the library:

    python design_server.py                 (then open the printed address in Safari)
    python design_server.py --port 8765 --pin 123456
    python design_server.py               (no login - only on a network you fully trust)

Everything the desktop app can do is available in the browser: scan the library, rescan a
single artist, browse artists and designs, see every picture of a model, find missing
pictures on a website / Gumroad / Cults3D (incl. the Cults3D API) and save them into <Model>/Renders/.
The web server and the desktop app share the same saved results, so a scan done in one
shows up in the other.
"""
import argparse
import hashlib
import hmac
import io
import json
import mimetypes
import os
import secrets
import socket
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageDraw

import library_core as core

VERSION = "1.0"
BASE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
HTTPS_COOKIE = False  # set by --secure-cookie (when a reverse proxy serves the site over HTTPS)
COOKIE = "dbtoken"
FULL_MAX = 2400


def pid(path):
    """Stable short id for a file or folder path (the browser never sees real paths)."""
    return hashlib.sha1(os.path.normcase(os.path.normpath(path)).encode("utf-8", "replace")).hexdigest()[:20]


# =========================================================================== library state
class Library:
    """Holds the scanned library, runs scans in the background and reports their progress."""

    def __init__(self):
        self.lock = threading.RLock()
        self.artists, self.root, self.scanned_at = {}, None, None
        self.ids, self.design_paths = {}, {}
        self.job = self._idle_job()
        self.finished = 0
        self._cache_mtime = 0
        self.load()

    @staticmethod
    def _idle_job():
        return {"state": "idle", "kind": "", "done": 0, "total": 1, "label": "", "error": "", "artist": ""}

    # -- loading / indexing
    def load(self):
        c = core.load_cache()
        with self.lock:
            if c:
                self.artists, self.root, self.scanned_at = c["artists"], c["folder"], c.get("scanned_at")
                try:
                    self._cache_mtime = os.path.getmtime(core.CACHE)
                except OSError:
                    pass
            else:
                f = core.load_config().get("folder")
                self.root = f if f and os.path.isdir(f) else None
            self._index()

    def refresh_from_disk(self):
        """Pick up a scan that the desktop app saved while the server was running."""
        with self.lock:
            if self.job["state"] == "running":
                return
            try:
                m = os.path.getmtime(core.CACHE)
            except OSError:
                return
            if m > self._cache_mtime + 0.5:
                self.load()

    def _index(self):
        ids, designs = {}, {}
        for a in self.artists.values():
            if a.get("avatar"):
                ids[pid(a["avatar"])] = a["avatar"]
            for d in a["designs"]:
                designs[pid(d["path"])] = d
                for im in d.get("images") or []:
                    ids[pid(im)] = im
                if d.get("image"):
                    ids[pid(d["image"])] = d["image"]
        self.ids, self.design_paths = ids, designs
        if "warm_cache" in globals():  # not yet defined while the first load runs at import time
            warm_cache(self)

    # -- scan jobs
    def _begin(self, kind, label, artist=""):
        with self.lock:
            if self.job["state"] == "running":
                return False
            self.job = {"state": "running", "kind": kind, "done": 0, "total": 1, "label": label, "error": "", "artist": artist}
            return True

    def _progress(self, done, total, label):
        self.job.update(done=done, total=max(1, total), label=label)

    def _end(self, error=""):
        with self.lock:
            self.job["state"] = "error" if error else "done"
            self.job["error"] = error
            if not error:
                self.job["done"] = self.job["total"]
            self.finished += 1

    def start_scan(self, folder=None):
        folder = folder or self.root
        if not folder or not os.path.isdir(folder):
            return False, "That folder does not exist on the PC."
        if not self._begin("all", "Starting…"):
            return False, "A scan is already running."
        threading.Thread(target=self._scan_all, args=(folder,), daemon=True).start()
        return True, ""

    def _scan_all(self, folder):
        try:
            result = core.scan_library(folder, self._progress)
            with self.lock:
                core.mark_new(self.artists if folder == self.root else None, result)
                self.artists, self.root, self.scanned_at = result, folder, time.time()
                core.save_cache(folder, result)
                core.save_config(folder=folder)
                try:
                    self._cache_mtime = os.path.getmtime(core.CACHE)
                except OSError:
                    pass
                self._index()
            self._end()
        except Exception as e:  # noqa: BLE001
            self._end(str(e))

    def rescan_artist(self, key):
        art = self.artists.get(key)
        if not art:
            return False, "Unknown artist."
        if not self._begin("artist", f"Rescanning {art['name']}", art["name"]):
            return False, "A scan is already running."
        threading.Thread(target=self._scan_one, args=(key, art["name"], list(art["paths"])), daemon=True).start()
        return True, ""

    def _scan_one(self, key, name, paths):
        try:
            new = core.scan_artist(name, paths, self._progress)
            with self.lock:
                core.mark_new_artist(self.artists.get(key), new)
                if new is None:
                    self.artists.pop(key, None)
                else:
                    self.artists[key] = new
                self.scanned_at = self.scanned_at or time.time()
                core.save_cache(self.root, self.artists)
                try:
                    self._cache_mtime = os.path.getmtime(core.CACHE)
                except OSError:
                    pass
                self._index()
            self._end()
        except Exception as e:  # noqa: BLE001
            self._end(str(e))

    # -- views for the browser
    def status(self):
        with self.lock:
            j = dict(self.job)
            j["pct"] = int(j["done"] * 100 / max(1, j["total"])) if j["state"] == "running" else (100 if j["state"] == "done" else 0)
            j["finished"] = self.finished
            return j

    @staticmethod
    def matches(art, q):
        q = (q or "").strip().lower()
        if not q or q in art["name"].lower():
            return art["designs"]
        return [d for d in art["designs"] if q in d["name"].lower()]

    @staticmethod
    def _cover(d):
        c = d.get("image") or (d.get("images") or [None])[0]
        return pid(c) if c else None

    def overview(self, q=""):
        with self.lock:
            out = []
            for key in sorted(self.artists, key=lambda k: core.sort_key(self.artists[k]["name"])):
                a = self.artists[key]
                shown = self.matches(a, q)
                if not shown:
                    continue
                out.append({"key": key, "name": a["name"], "count": len(shown), "total": len(a["designs"]),
                            "missing": sum(1 for d in a["designs"] if core.needs_pictures(d)),
                            "new": len(core.recent_designs(a)),
                            "avatar": pid(a["avatar"]) if a.get("avatar") else None,
                            "avatar_logo": bool(a.get("avatar_logo"))})
            return {"configured": bool(self.artists or self.root), "root": self.root, "can_open": can_open_on_pc(),
                    "root_exists": bool(self.root and os.path.isdir(self.root)),
                    "scanned_at": self.scanned_at, "has_scan": bool(self.artists), "total_artists": len(self.artists),
                    "total_designs": sum(len(a["designs"]) for a in self.artists.values()),
                    "artists": out, "job": self.status()}

    def artist_view(self, key, q=""):
        with self.lock:
            a = self.artists.get(key)
            if not a:
                return None
            designs = []
            for d in self.matches(a, q):
                imgs = [pid(i) for i in d.get("images") or []]
                designs.append({"id": pid(d["path"]), "name": d["name"], "cover": self._cover(d), "images": imgs,
                                "files": d.get("files", 1), "types": d.get("types", []), "exists": os.path.exists(d["path"]),
                                "new": core.is_recent(a, d), "added_at": d.get("added_at")})
            return {"key": key, "name": a["name"], "scanned_at": a.get("scanned_at"), "total": len(a["designs"]),
                    "missing": sum(1 for d in a["designs"] if core.needs_pictures(d)),
                    "new": len(core.recent_designs(a)),
                    "avatar": pid(a["avatar"]) if a.get("avatar") else None,
                    "avatar_logo": bool(a.get("avatar_logo")), "designs": designs}

    def mark_seen(self, key):
        with self.lock:
            a = self.artists.get(key)
            if not a:
                return False
            core.mark_seen(a)
            core.save_cache(self.root, self.artists)
            try:
                self._cache_mtime = os.path.getmtime(core.CACHE)
            except OSError:
                pass
            return True

    def find_design(self, key, design_id):
        a = self.artists.get(key)
        if a:
            for d in a["designs"]:
                if pid(d["path"]) == design_id:
                    return d
        return None


LIB = Library()


# =========================================================================== login
class Auth:
    def __init__(self, pin_required, pin=None):
        self.required = pin_required
        cfg = core.load_config()
        self.pin = pin or cfg.get("web_pin") or f"{secrets.randbelow(1_000_000):06d}"
        if pin_required and cfg.get("web_pin") != self.pin:
            core.save_config(web_pin=self.pin)
        self.tokens = set(cfg.get("web_tokens", []))
        self.fails, self.locked_until = [], 0.0
        self.lock = threading.Lock()

    @staticmethod
    def _h(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def check(self, cookie_header):
        if not self.required:
            return True
        try:
            c = SimpleCookie(cookie_header or "")
            return COOKIE in c and self._h(c[COOKIE].value) in self.tokens
        except Exception:  # noqa: BLE001
            return False

    def login(self, pin):
        """Returns (token | None, error | None)."""
        with self.lock:
            now = time.time()
            if now < self.locked_until:
                return None, f"Too many wrong PINs. Try again in {int(self.locked_until - now)} seconds."
            if hmac.compare_digest(str(pin or "").strip(), self.pin):
                self.fails = []
                token = secrets.token_urlsafe(32)
                self.tokens.add(self._h(token))
                keep = list(self.tokens)[-20:]
                self.tokens = set(keep)
                core.save_config(web_tokens=keep)
                return token, None
            self.fails = [t for t in self.fails if now - t < 300] + [now]
            if len(self.fails) >= 8:
                self.locked_until, self.fails = now + 60, []
        time.sleep(1)
        return None, "Wrong PIN."

    def logout(self, cookie_header):
        try:
            c = SimpleCookie(cookie_header or "")
            if COOKIE in c:
                self.tokens.discard(self._h(c[COOKIE].value))
                core.save_config(web_tokens=list(self.tokens))
        except Exception:  # noqa: BLE001
            pass


AUTH = None  # created in main() (or by tests)


# =========================================================================== pictures
_thumb_slots = threading.Semaphore(4)
_icon_bytes = []


def picture_bytes(path, width=None, fit=None):
    """(bytes, mime, tag) of a picture. width: cover thumbnail (short side); fit: screen-size picture (longest side);
    neither: the original when it is already a normal web picture, otherwise a 2400 px JPEG. Everything is served from
    the shared on-disk cache, so each picture is decoded and scaled only once."""
    with _thumb_slots:
        if width:
            out, key = core.cached_thumb(path, core.bucket(width), "cover", 82)
        else:
            size = core.bucket(fit or FULL_MAX, core.FIT_SIZES)
            if not fit:
                with Image.open(path) as im0:
                    small = max(im0.size) <= FULL_MAX
                mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
                if small and mime in ("image/jpeg", "image/png", "image/webp", "image/gif"):
                    st = os.stat(path)
                    with open(path, "rb") as f:
                        return f.read(), mime, f"{pid(path)}_o_{int(st.st_mtime)}_{st.st_size}"
            out, key = core.cached_thumb(path, size, "fit", 86)
    with open(out, "rb") as f:
        return f.read(), "image/jpeg", key


_warm_gen = [0]


def warm_cache(lib):
    """Pre-create the thumbnails the web UI asks for first (cards, avatars) in a low-priority background thread."""
    _warm_gen[0] += 1
    gen = _warm_gen[0]
    jobs = []
    with lib.lock:
        arts = sorted(lib.artists.values(), key=lambda a: a["name"].lower())
        for a in arts:
            if a.get("avatar"):
                jobs += [(a["avatar"], 96, "cover"), (a["avatar"], 192, "cover")]
        for a in arts:
            for d in a.get("designs", []):
                if d.get("images"):
                    jobs.append((d["images"][0], 480, "cover"))

    def run():
        try:
            core.warm_thumbs(jobs, workers=2, should_stop=lambda: gen != _warm_gen[0])
        except Exception:  # noqa: BLE001
            pass
    threading.Thread(target=run, name="warm-thumbs", daemon=True).start()


def app_icon():
    if not _icon_bytes:
        try:  # the real icon artwork, if app_icon.png sits next to the server
            with open(os.path.join(BASE_DIR, "app_icon.png"), "rb") as f:
                _icon_bytes.append(f.read())
                return _icon_bytes[0]
        except OSError:
            pass
        n = 512
        im = Image.new("RGB", (n, n), (14, 16, 20))
        d = ImageDraw.Draw(im)
        c, r = n // 2, 150
        d.polygon([(c, c - r), (c + r, c), (c, c + r), (c - r, c)], fill=(124, 92, 255))
        d.polygon([(c, c - r // 2), (c + r // 2, c), (c, c + r // 2), (c - r // 2, c)], fill=(14, 16, 20))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        _icon_bytes.append(buf.getvalue())
    return _icon_bytes[0]


# =========================================================================== picture finder jobs
FINDERS = {}
FINDER_LOCK = threading.Lock()


def resolve_creds(nick, key):
    saved_nick, saved_key = core.get_cults_creds()
    nick = (nick or "").strip() or saved_nick
    key = (key or "").strip()
    if not key and nick == saved_nick:
        key = saved_key
    return nick, key


def finder_public(job):
    with FINDER_LOCK:
        return {"id": job["id"], "state": job["state"], "status": job["status"], "errors": list(job["errors"]),
                "api_count": job["api_count"], "n_products": len(job["products"]),
                "saved": job.get("saved", 0), "rows": [dict(r) for r in job["rows"]]}


def finder_start(key, website, cults, nick, api_key):
    art = LIB.artists.get(key)
    if not art:
        return None, "Unknown artist."
    # online search only for models whose folder has no image files at all
    missing = [d for d in art["designs"] if core.needs_pictures(d)]
    if not missing:
        return None, "Every model of this artist already has pictures."
    nick, api_key = resolve_creds(nick, api_key)
    core.save_cults_creds(nick, api_key)
    cfg = core.load_config()
    links = cfg.get("links", {})
    links[key] = {"website": website, "cults": cults}
    core.save_config(links=links)
    job = {"id": secrets.token_hex(6), "artist": key, "state": "searching", "status": "Starting…", "errors": [],
           "api_count": 0, "products": [], "rows": [], "created": time.time()}
    with FINDER_LOCK:
        for jid in [j for j, v in FINDERS.items() if time.time() - v["created"] > 7200]:
            FINDERS.pop(jid, None)
        FINDERS[job["id"]] = job

    def say(text):
        job["status"] = text

    def work():
        try:
            products, errors, api_count = core.find_products(website, cults, nick, api_key, say)
            rows = []
            for d, prod, score in core.match_products(missing, products):
                idx = products.index(prod) if prod else None
                rows.append({"design": pid(d["path"]), "name": d["name"], "product": idx, "score": round(score, 2),
                             "title": prod["title"] if prod else "", "source": prod["source"] if prod else "",
                             "url": prod["url"] if prod else "", "checked": bool(prod) and score >= 0.55,
                             "status": "", "result": ""})
            with FINDER_LOCK:
                job.update(products=products, errors=errors, api_count=api_count, rows=rows, state="ready")
            msg = f"Found {len(products)} product(s) on the shop page(s)" + (f" ({api_count} via the Cults3D API)" if api_count else "")
            job["status"] = ("  |  ".join(errors) + ("   (you can still search each model online)" if not products else "")
                             if errors else msg + ". Check the matches, then download.")
        except Exception as e:  # noqa: BLE001
            job.update(state="error", status=f"Search failed: {e}")

    threading.Thread(target=work, daemon=True).start()
    return job["id"], ""


def finder_download(job_id, picks):
    job = FINDERS.get(job_id)
    if not job or job["state"] not in ("ready", "done"):
        return False, "Search first."
    by_design = {r["design"]: r for r in job["rows"]}
    todo = []
    for p in picks:
        r = by_design.get(p)
        if r and r["product"] is not None:
            d = LIB.find_design(job["artist"], p)
            if d:
                todo.append((r, d))
    if not todo:
        return False, "Tick at least one match to download."
    job["state"], job["saved"] = "downloading", 0
    for r, _d in todo:
        r["status"], r["result"] = "queued", ""

    def work():
        total = 0
        for i, (r, d) in enumerate(todo, 1):
            job["status"] = f"Downloading {i} of {len(todo)}: {r['name']}…"
            r["status"] = "downloading"
            try:
                n = core.download_pictures(job["products"][r["product"]], d)
                total += n
                r["status"], r["result"] = ("saved", f"Saved {n} picture(s)") if n else ("warn", "No usable pictures found on that page")
            except Exception as e:  # noqa: BLE001
                r["status"], r["result"] = "failed", f"Failed: {e}"
            job["saved"] = total
        job["state"] = "done"
        job["status"] = f"Done - {total} picture(s) saved." + (" Refreshing this artist…" if total else "")
        if total:
            for _ in range(60):  # wait for a running scan, then refresh just this artist
                ok, _msg = LIB.rescan_artist(job["artist"])
                if ok:
                    break
                time.sleep(1)

    threading.Thread(target=work, daemon=True).start()
    return True, ""


# =========================================================================== folder picker / open
def browse(path):
    """Sub-folders of `path` on the PC (names only). Empty path -> drives / home."""
    if not path:
        items = []
        if os.name == "nt":
            for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                if os.path.isdir(f"{letter}:\\"):
                    items.append({"name": f"{letter}:\\", "path": f"{letter}:\\"})
        else:
            items.append({"name": "/", "path": "/"})
        home = os.path.expanduser("~")
        items.insert(0, {"name": "Home folder  (" + home + ")", "path": home})
        return {"path": "", "parent": None, "dirs": items}
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        return {"error": "That folder does not exist."}
    dirs = []
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_dir() and not e.name.startswith((".", "$")):
                        dirs.append({"name": e.name, "path": e.path})
                except OSError:
                    continue
    except OSError as e:
        return {"error": str(e)}
    dirs.sort(key=lambda d: core.sort_key(d["name"]))
    parent = os.path.dirname(path)
    return {"path": path, "parent": parent if parent != path else "", "dirs": dirs}


def can_open_on_pc():
    """'Show on PC' only makes sense where this machine has a screen (not on a headless Linux server)."""
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def open_on_pc(path):
    if not can_open_on_pc():
        return False, "This server has no screen, so folders cannot be opened here."
    if not os.path.exists(path):
        return False, "That folder no longer exists - rescan the artist."
    try:
        if sys.platform.startswith("win"):
            if os.path.isfile(path):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            else:
                os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path if os.path.isdir(path) else os.path.dirname(path)])
        return True, ""
    except Exception as e:  # noqa: BLE001
        return False, str(e)


# =========================================================================== HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "3DLibrary/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, *_a):
        pass

    # -- helpers
    def _send(self, code, body, ctype, extra=None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, obj, code=200, extra=None):
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8",
                   {"Cache-Control": "no-store", **(extra or {})})

    def _err(self, code, msg):
        self._json({"error": msg}, code)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n > 1_000_000:
            return None
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return None
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:  # noqa: BLE001
            return None

    def _authed(self):
        return AUTH.check(self.headers.get("Cookie"))

    # -- GET
    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_GET(self):  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        p, q = u.path, {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if p in ("/", "/index.html"):
                with open(os.path.join(BASE_DIR, "web_ui.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8", {"Cache-Control": "no-cache"})
            if p == "/manifest.webmanifest":
                m = {"name": "3D Print Library", "short_name": "3D Library", "start_url": "/", "display": "standalone",
                     "background_color": "#0e1014", "theme_color": "#0e1014",
                     "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png"}]}
                return self._send(200, json.dumps(m).encode(), "application/manifest+json")
            if p in ("/icon.png", "/apple-touch-icon.png"):
                return self._send(200, app_icon(), "image/png", {"Cache-Control": "public, max-age=86400"})
            if p == "/api/session":
                return self._json({"pin_required": AUTH.required, "authed": self._authed(), "version": VERSION})
            if not self._authed():
                return self._err(401, "login")
            if p.startswith(("/img/", "/thumb/")):
                return self._picture(p, q)
            if p == "/api/library":
                LIB.refresh_from_disk()
                return self._json(LIB.overview(q.get("q", "")))
            if p == "/api/status":
                return self._json(LIB.status())
            if p == "/api/artist":
                v = LIB.artist_view(q.get("key", ""), q.get("q", ""))
                return self._json(v) if v else self._err(404, "Unknown artist")
            if p == "/api/browse":
                r = browse(q.get("path", ""))
                return self._json(r, 400 if "error" in r else 200)
            if p == "/api/finder/links":
                nick, key = core.get_cults_creds()
                links = core.load_config().get("links", {}).get(q.get("key", ""), {})
                return self._json({"website": links.get("website") or links.get("gumroad", ""), "cults": links.get("cults", ""), "nick": nick,
                                   "has_key": bool(key), "keyring": core.keyring_available()})
            if p == "/api/finder/job":
                j = FINDERS.get(q.get("id", ""))
                return self._json(finder_public(j)) if j else self._err(404, "Unknown search")
            return self._err(404, "Not found")
        except Exception as e:  # noqa: BLE001
            return self._err(500, str(e))

    def _picture(self, p, q):
        kind, _, ident = p[1:].partition("/")
        path = LIB.ids.get(ident)
        if not path or not os.path.isfile(path):
            return self._err(404, "Picture not found")
        width = fit = None
        try:
            if kind == "thumb":
                width = int(q.get("w", 360) or 360)
            elif q.get("w"):
                fit = int(q["w"])
        except ValueError:
            return self._err(400, "Bad size")
        try:
            data, mime, tag = picture_bytes(path, width, fit)
        except Exception:  # noqa: BLE001
            return self._err(415, "Cannot read this picture")
        etag = f'"{tag}"'
        if self.headers.get("If-None-Match") == etag:
            return self._send(304, b"", mime, {"ETag": etag})
        return self._send(200, data, mime, {"ETag": etag, "Cache-Control": "private, max-age=86400"})

    # -- POST
    def do_POST(self):  # noqa: N802
        p = urllib.parse.urlparse(self.path).path
        b = self._body()
        if b is None:
            return self._err(400, "Bad request")
        try:
            if p == "/api/login":
                token, err = AUTH.login(b.get("pin"))
                if err:
                    return self._err(429 if "Too many" in err else 403, err)
                secure = HTTPS_COOKIE or self.headers.get("X-Forwarded-Proto", "").lower() == "https"
                cookie = f"{COOKIE}={token}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if secure else "")
                return self._json({"ok": True}, extra={"Set-Cookie": cookie})
            if not self._authed():
                return self._err(401, "login")
            if p == "/api/logout":
                AUTH.logout(self.headers.get("Cookie"))
                return self._json({"ok": True}, extra={"Set-Cookie": f"{COOKIE}=; Max-Age=0; Path=/"})
            if p == "/api/scan":
                ok, err = LIB.start_scan((b.get("folder") or "").strip() or None)
                return self._json({"ok": ok, "error": err}, 200 if ok else 409)
            if p == "/api/rescan-artist":
                ok, err = LIB.rescan_artist(b.get("key", ""))
                return self._json({"ok": ok, "error": err}, 200 if ok else 409)
            if p == "/api/mark-seen":
                ok = LIB.mark_seen(b.get("key", ""))
                return self._json({"ok": ok}, 200 if ok else 404)
            if p == "/api/open":
                path = None
                if b.get("design"):
                    d = LIB.design_paths.get(b["design"])
                    path = d["path"] if d else None
                elif b.get("artist") in LIB.artists:
                    path = LIB.artists[b["artist"]]["paths"][0]
                if not path:
                    return self._err(404, "Unknown folder")
                ok, err = open_on_pc(path)
                return self._json({"ok": ok, "error": err}, 200 if ok else 400)
            if p == "/api/finder/test":
                nick, key = resolve_creds(b.get("nick"), b.get("key"))
                if not (nick and key):
                    return self._json({"ok": False, "error": "Enter your Cults3D nick and API key first."})
                try:
                    who = core.CultsApi(nick, key).whoami()
                    core.save_cults_creds(nick, key)
                    return self._json({"ok": True, "nick": who})
                except Exception as e:  # noqa: BLE001
                    return self._json({"ok": False, "error": str(e)})
            if p == "/api/finder/search":
                g, c = (b.get("website") or b.get("gumroad") or "").strip(), (b.get("cults") or "").strip()
                if not (g or c):
                    return self._err(400, "Paste the artist's website and/or Cults3D page link first.")
                jid, err = finder_start(b.get("artist", ""), g, c, b.get("nick"), b.get("key"))
                return self._json({"id": jid}) if jid else self._err(400, err)
            if p == "/api/finder/download":
                ok, err = finder_download(b.get("job", ""), b.get("picks") or [])
                return self._json({"ok": ok, "error": err}, 200 if ok else 400)
            return self._err(404, "Not found")
        except Exception as e:  # noqa: BLE001
            return self._err(500, str(e))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


# =========================================================================== start
def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no traffic is sent; picks the interface used for the LAN
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:  # noqa: BLE001
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:  # noqa: BLE001
            return "127.0.0.1"


def main():
    global AUTH, HTTPS_COOKIE
    env = os.environ.get
    ap = argparse.ArgumentParser(description="3D Print Library - web access")
    ap.add_argument("--host", default=env("LIBRARY_HOST", "0.0.0.0"),
                    help="address to listen on (default: all; use 127.0.0.1 behind a reverse proxy) [env LIBRARY_HOST]")
    ap.add_argument("--port", type=int, default=int(env("LIBRARY_PORT", "8765")), help="[env LIBRARY_PORT]")
    ap.add_argument("--pin", default=env("LIBRARY_PIN"),
                    help="optional: ask for this PIN before showing the library (default: no PIN) [env LIBRARY_PIN]")
    ap.add_argument("--no-pin", action="store_true", help="never ask for a PIN (this is already the default)")
    ap.add_argument("--folder", default=env("LIBRARY_FOLDER"),
                    help="library folder (if none has been chosen yet) [env LIBRARY_FOLDER]")
    ap.epilog = "Settings, scan results and thumbnails are kept in the home folder; set DESIGN_BROWSER_HOME to change that."
    ap.add_argument("--secure-cookie", action="store_true",
                    help="mark the login cookie Secure (when a reverse proxy serves the site over https)")
    args = ap.parse_args()
    HTTPS_COOKIE = args.secure_cookie

    AUTH = Auth(bool(args.pin) and not args.no_pin, args.pin)
    warm_cache(LIB)  # thumbnails of an already scanned library, ready before the first visitor asks
    if args.folder and os.path.isdir(args.folder) and not LIB.artists:
        LIB.root = os.path.abspath(args.folder)
        core.save_config(folder=LIB.root)
    try:
        srv = Server((args.host, args.port), Handler)
    except OSError as e:
        sys.exit(f"Cannot start on port {args.port}: {e}\nIs the server already running? Try --port {args.port + 1}")

    ip = lan_ip()
    print("\n  3D Print Library - web access")
    print("  -----------------------------")
    print(f"  On this machine:   http://localhost:{args.port}")
    print(f"  On your network:   http://{ip}:{args.port}")
    if AUTH.required:
        print(f"  PIN:               {AUTH.pin}")
    else:
        print("  Login:             none - anyone on your network can open this (add --pin 123456 to require a PIN)")
    print(f"  Library:           {LIB.root or 'not chosen yet - choose it in the browser'}"
          f"  ({sum(len(a['designs']) for a in LIB.artists.values())} designs in the saved scan)")
    print(f"  Settings/cache:    {core.DATA_DIR}")
    if sys.platform.startswith("win"):
        print("\n  iPad and PC must be on the same Wi-Fi. If Windows asks, allow Python on PRIVATE networks.")
    else:
        print(f"\n  Devices must be on the same network. If it cannot be reached, open the port in the firewall "
              f"(e.g. sudo ufw allow {args.port}/tcp).")
    print("  Press Ctrl+C to stop.\n", flush=True)

    def _term(*_a):  # systemd / docker stop
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, _term)
    except (ValueError, OSError, AttributeError):
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped.")


if __name__ == "__main__":
    main()

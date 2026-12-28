"""
library_core.py - shared logic (no windows): scanning, saved results, sorting,
online picture finder (any website / Gumroad / Cults3D incl. the Cults3D GraphQL API).

Used by both the desktop app (design_browser.py) and the web server (design_server.py).
"""
import base64
import difflib
import hashlib
import io
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from PIL import Image, ImageOps

MODEL_EXT = {".stl", ".3mf", ".obj", ".step", ".stp", ".gcode", ".amf", ".ply", ".scad", ".f3d", ".blend",
             ".lys", ".ctb", ".chitubox"}
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
RENDERS_DIR = "Renders"  # per-artist folder for pictures downloaded from the internet
AVATAR_NAMES = ("artist", "avatar", "profile", "logo", "icon", "photo", "portrait")
COVER_NAMES = ("cover", "preview", "render", "thumbnail", "thumb", "main")
# Where settings, scan results and thumbnails are kept. Default: the user's home folder. A Linux service / Docker
# container sets DESIGN_BROWSER_HOME (or `--data-dir`) to its own folder, e.g. /var/lib/3d-print-library.
DATA_DIR = os.environ.get("DESIGN_BROWSER_HOME") or os.path.expanduser("~")
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except OSError:
    pass
CONFIG = os.path.join(DATA_DIR, ".design_browser.json")


def load_config():
    try:
        with open(CONFIG, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(**updates):
    cfg = load_config()
    cfg.update(updates)
    try:
        with open(CONFIG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=1)
        try:
            os.chmod(CONFIG, 0o600)  # holds the login tokens (and the Cults3D key if no keyring) - owner only
        except OSError:
            pass
    except Exception:
        pass



CACHE = os.path.join(DATA_DIR, ".design_browser_cache.json")
CACHE_VERSION = 1


def save_cache(folder, artists):
    """Remember the scan results so the next start does not need to scan again."""
    tmp = CACHE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": CACHE_VERSION, "folder": folder, "scanned_at": time.time(),
                       "artists": artists}, f)
        os.replace(tmp, CACHE)
    except Exception:
        pass


def load_cache():
    """Return the saved scan (dict) or None when no scan has been done before."""
    try:
        with open(CACHE, "r", encoding="utf-8") as f:
            c = json.load(f)
        if c.get("version") == CACHE_VERSION and c.get("folder") and isinstance(c.get("artists"), dict):
            return c
    except Exception:
        pass
    return None


# ----------------------------------------------------------------- scanning
def sort_key(name):
    """A-Z key: ignores case, accents and leading symbols; numbers sort naturally (2 before 10)."""
    t = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().casefold()
    core = t.lstrip(" _-.[](){}#@!~+'\"")
    parts = [(0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.findall(r"\d+|\D+", core or t)]
    return (parts, t)


def _stem(path):
    return re.sub(r"[\s_\-.]+", " ", os.path.splitext(os.path.basename(path))[0].lower()).strip()


def avatar_rank(path):
    """Lower = better. 0: 'artist icon' (any case / spacing / _ - separators), 1: contains it, 2: other usual names."""
    st = _stem(path)
    if st == "artist icon":
        return 0
    if "artist icon" in st:
        return 1
    if any(a in st for a in AVATAR_NAMES):
        return 2
    return None


def is_logo(path):
    """Logos / icons are shown whole (not cropped to a circle)."""
    st = _stem(path)
    return "icon" in st or "logo" in st


def ext(name):
    return os.path.splitext(name)[1].lower()


def pick(images, keywords):
    """Prefer an image whose name contains one of the keywords, else the first."""
    for key in keywords:
        for p in images:
            if key in os.path.basename(p).lower():
                return p
    return images[0] if images else None


def safe_name(name):
    """Folder-name-safe version of a model name (Windows-illegal characters removed)."""
    n = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(". ")
    return n or "model"


def _images_in(folder):
    out = []
    for root, _d, files in os.walk(folder):
        out += [os.path.join(root, f) for f in files if ext(f) in IMG_EXT]
    return sorted(out, key=lambda p: (p.count(os.sep), p.lower()))


# ------------------------------------------------------------------ fast pictures (shared by app + web)
# Big pictures are decoded ONCE, scaled down and stored as small JPEG files on disk. The desktop app and the web
# server both use that cache, so a library is only decoded the first time it is shown; after that pictures appear
# instantly (a 4000x3000 render takes ~60 ms to decode, its cached thumbnail ~1 ms).
THUMB_DIR = os.path.join(DATA_DIR, ".design_browser_thumbs")
THUMB_SIZES = (96, 192, 360, 480, 720, 1200)   # cover thumbnails: SHORT side in pixels
FIT_SIZES = (1200, 1600, 2400)                 # screen-size pictures: LONGEST side in pixels
_thumb_locks, _thumb_locks_guard = {}, threading.Lock()


def bucket(width, sizes=THUMB_SIZES):
    return next((s for s in sizes if s >= width), sizes[-1])


def flatten_image(im):
    """Upright RGB picture; transparency is composited on the dark UI colour."""
    im = ImageOps.exif_transpose(im)
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (30, 34, 44))
        bg.paste(im, mask=im.split()[-1])
        return bg
    return im.convert("RGB")


def thumb_key(path, width, mode):
    st = os.stat(path)
    raw = f"{os.path.normcase(os.path.abspath(path))}|{mode}|{width}|{st.st_mtime_ns}|{st.st_size}"
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:24]


def cached_thumb(path, width, mode="cover", quality=82):
    """Path of a cached JPEG of `path`, created if needed (thread-safe, written atomically).
    mode "cover": the SHORT side is `width` (cards, avatars);  mode "fit": the LONGEST side is at most `width`."""
    key = thumb_key(path, width, mode)
    out = os.path.join(THUMB_DIR, key[:2], key + ".jpg")
    if os.path.exists(out):
        return out, key
    with _thumb_locks_guard:
        lock = _thumb_locks.setdefault(key, threading.Lock())
    with lock:
        if os.path.exists(out):
            return out, key
        with Image.open(path) as im:
            if im.format == "JPEG":  # let the decoder skip detail we throw away (1/2, 1/4, 1/8 scale)
                im.draft("RGB", (width, width) if mode == "cover" else (width // 2, width // 2))
            im = flatten_image(im)
        w, h = im.size
        if mode == "cover":
            s = width / min(w, h)
            if s < 1:
                im = im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS, reducing_gap=2.0)
            w, h = im.size
            lim = width * 4  # absurdly long panoramas: keep the centre
            if w > lim:
                im = im.crop(((w - lim) // 2, 0, (w + lim) // 2, h))
            elif h > lim:
                im = im.crop((0, (h - lim) // 2, w, (h + lim) // 2))
        elif max(w, h) > width:
            s = width / max(w, h)
            im = im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS, reducing_gap=2.0)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = f"{out}.{os.getpid()}.{threading.get_ident()}.tmp"
        im.save(tmp, "JPEG", quality=quality, optimize=True, progressive=(mode == "fit"))
        os.replace(tmp, out)
    with _thumb_locks_guard:
        _thumb_locks.pop(key, None)
    return out, key


def warm_thumbs(jobs, workers=2, should_stop=lambda: False):
    """Create cached thumbnails in the background. jobs: iterable of (path, width, mode)."""
    import concurrent.futures as cf

    def one(job):
        if should_stop():
            return
        try:
            cached_thumb(*job)
        except Exception:
            pass
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, jobs))


def needs_pictures(d):
    """True only when the model has no image files at all (checked on disk, not just in the saved scan):
    none in its folder or sub-folders (incl. Renders) and none that were attached to it."""
    if d.get("images"):
        if any(os.path.exists(p) for p in d["images"]):
            return False
    path = d["path"]
    if os.path.isdir(path):
        return not _images_in(path)
    # loose model file: pictures live in <Artist>/<Model>/Renders/ or next to the file with a matching name
    folder = os.path.join(os.path.dirname(os.path.normpath(path)), safe_name(d["name"]))
    if os.path.isdir(folder) and _images_in(folder):
        return False
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    try:
        for f in os.listdir(os.path.dirname(os.path.normpath(path))):
            if ext(f) in IMG_EXT and _same_model(os.path.splitext(f)[0].lower(), stem):
                return False
    except OSError:
        pass
    return True


def _attach_renders(art, renders_dir):
    """Add pictures from <Artist>/Renders/<Model name>/ (or loose files there) to the matching designs."""
    subs = {}
    flat = []
    for e in os.scandir(renders_dir):
        if e.is_dir():
            subs[e.name.strip().lower()] = e.path
        elif ext(e.name) in IMG_EXT:
            flat.append(e.path)
    for d in art["designs"]:
        key = safe_name(d["name"]).lower()
        found = _images_in(subs[key]) if key in subs else []
        found += [p for p in flat if _same_model(os.path.splitext(os.path.basename(p))[0].lower(), d["name"].lower())]
        have = set(d.get("images") or [])
        new = [p for p in found if p not in have]
        if new:
            d["images"] = list(d.get("images") or []) + new
            if not d.get("image"):
                d["image"] = d["images"][0]


def _same_model(img_stem, model_stem):
    """'dragon 2' / 'dragon_render' count as pictures of model 'dragon'."""
    return img_stem == model_stem or (img_stem.startswith(model_stem)
                                      and img_stem[len(model_stem)] in " _-.()0123456789")


def scan_design_folder(path):
    models, images = [], []
    for root, _dirs, files in os.walk(path):
        for f in files:
            full = os.path.join(root, f)
            if ext(f) in MODEL_EXT:
                models.append(full)
            elif ext(f) in IMG_EXT:
                images.append(full)
    if not models:
        return None
    images.sort(key=lambda p: (p.count(os.sep), p.lower()))
    cover = pick(images, COVER_NAMES)
    if cover:  # cover picture first, then the rest
        images = [cover] + [i for i in images if i != cover]
    return {
        "name": os.path.basename(path),
        "path": path,
        "image": cover,
        "images": images,
        "files": len(models),
        "types": sorted({ext(m)[1:].upper() for m in models}),
    }


def _list_items(path):
    with os.scandir(path) as sub:
        return sorted([(x.name, x.path, x.is_dir()) for x in sub], key=lambda t: t[0].lower())


def _scan_items(art, aname, apath, items, on_item):
    """Scan one artist folder and add its designs to `art`."""
    art["paths"].append(apath)
    top_images, top_models, renders, picture_only = [], [], [], []
    for sname, spath, is_dir in items:
        on_item(f"{aname}  /  {sname}")
        if is_dir and sname.lower() == RENDERS_DIR.lower():
            renders.append(spath)
        elif is_dir:
            d = scan_design_folder(spath)
            if d:
                art["designs"].append(d)
            else:
                picture_only.append((sname, spath))
        elif ext(sname) in IMG_EXT or ext(sname) == ".ico":
            top_images.append(spath)
        elif ext(sname) in MODEL_EXT:
            top_models.append(spath)

    # artist picture: the file called "artist icon" wins, then other usual names
    ranked = sorted((avatar_rank(p), os.path.basename(p).lower(), p) for p in top_images if avatar_rank(p) is not None)
    if ranked and (not art["avatar"] or ranked[0][0] < art.get("_avatar_rank", 9)):
        art["avatar"], art["_avatar_rank"] = ranked[0][2], ranked[0][0]
        art["avatar_logo"] = is_logo(ranked[0][2])

    # loose model files directly in the artist folder
    for m in top_models:
        stem = os.path.splitext(os.path.basename(m))[0].lower()
        imgs = [p for p in top_images if _same_model(os.path.splitext(os.path.basename(p))[0].lower(), stem)]
        art["designs"].append({
            "name": os.path.splitext(os.path.basename(m))[0], "path": m,
            "image": imgs[0] if imgs else None, "images": imgs,
            "files": 1, "types": [ext(m)[1:].upper()],
        })

    for r in renders:  # older layout: <Artist>/Renders/<Model>/
        _attach_renders(art, r)

    # <Artist>/<Model>/Renders/ for loose model files that have no folder of their own
    for sname, spath in picture_only:
        if not os.path.isdir(os.path.join(spath, RENDERS_DIR)):
            continue
        for d in art["designs"]:
            if not os.path.isdir(d["path"]) and safe_name(d["name"]).lower() == sname.strip().lower():
                new = [i for i in _images_in(spath) if i not in (d.get("images") or [])]
                d["images"] = list(d.get("images") or []) + new
                if new and not d.get("image"):
                    d["image"] = d["images"][0]


def _finalize(art):
    """Sort designs and pick an artist picture. Returns None for an artist with no designs."""
    if not art["designs"]:
        return None
    art["designs"].sort(key=lambda d: sort_key(d["name"]))
    art.pop("_avatar_rank", None)
    if not art["avatar"]:
        art["avatar"] = next((d["image"] for d in art["designs"] if d["image"]), None)
        art["avatar_logo"] = False
    art["scanned_at"] = time.time()
    return art


# ------------------------------------------------- "recently added" tracking
def mark_new(old, new):
    """Compare a fresh scan with the previous one. Models that were not there before get `added_at`;
    models that were already known keep their old value. `old` is {key: artist} or None (no baseline ->
    nothing is flagged, so the very first scan does not mark everything as new)."""
    if not old:
        return new
    now = time.time()
    for key, art in new.items():
        before = old.get(key)
        if before is None:  # a whole new artist folder
            for d in art["designs"]:
                d["added_at"] = now
            continue
        art["seen_at"] = before.get("seen_at", 0)
        known = {d["path"]: d for d in before["designs"]}
        for d in art["designs"]:
            prev = known.get(d["path"])
            if prev is None:
                d["added_at"] = now
            elif prev.get("added_at"):
                d["added_at"] = prev["added_at"]
    return new


def mark_new_artist(old_art, new_art):
    """Same for a single rescanned artist (`old_art` may be None)."""
    if new_art is not None and old_art is not None:
        mark_new({"k": old_art}, {"k": new_art})
    return new_art


def is_recent(art, d):
    return d.get("added_at", 0) > art.get("seen_at", 0)


def recent_designs(art):
    return [d for d in art["designs"] if is_recent(art, d)]


def mark_seen(art):
    art["seen_at"] = time.time()


def scan_library(root, progress=None):
    """Return {artist_key: artist_dict}. Same artist name (any case) is merged.

    progress(done, total, label) is called as items are scanned.
    """
    report = progress or (lambda *a: None)
    artists = {}

    # phase 1: quickly list artists and their items so the total is known
    report(0, 1, "Listing folders…")
    with os.scandir(root) as it:
        entries = sorted([e for e in it if e.is_dir()], key=lambda e: e.name.lower())
    listing = [(e.name, e.path, _list_items(e.path)) for e in entries]
    total = max(1, sum(len(items) for _, _, items in listing))
    state = {"done": 0}

    def tick(label):
        report(state["done"], total, label)
        state["done"] += 1

    # phase 2: scan every item
    for aname, apath, items in listing:
        key = aname.strip().lower()
        art = artists.setdefault(key, {"name": aname.strip(), "paths": [], "avatar": None, "designs": []})
        _scan_items(art, aname, apath, items, tick)

    report(total, total, "Finishing…")
    result = {}
    for key, art in artists.items():
        if _finalize(art):
            result[key] = art
    return result


def scan_artist(name, paths, progress=None):
    """Rescan only one artist (all of their folders). Returns the artist dict, or None if nothing is left."""
    report = progress or (lambda *a: None)
    report(0, 1, "Listing folders…")
    listing = [(os.path.basename(p), p, _list_items(p)) for p in paths if os.path.isdir(p)]
    total = max(1, sum(len(items) for _, _, items in listing))
    state = {"done": 0}

    def tick(label):
        report(state["done"], total, label)
        state["done"] += 1

    art = {"name": name, "paths": [], "avatar": None, "designs": []}
    for aname, apath, items in listing:
        _scan_items(art, aname, apath, items, tick)
    report(total, total, "Finishing…")
    return _finalize(art)


# ------------------------------------------------- online picture finder
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
STOP_WORDS = {"stl", "3mf", "3d", "print", "printable", "printing", "model", "file", "files", "for", "the",
              "and", "of", "a", "miniature", "digital", "download", "figure", "figurine", "pack", "set"}
_last_request = [0.0]


class FetchError(Exception):
    pass


def _throttle():
    """Polite client: at most one request per ~0.8 s."""
    wait = 0.8 - (time.monotonic() - _last_request[0])
    if wait > 0:
        time.sleep(wait)
    _last_request[0] = time.monotonic()


def http_get(url, timeout=20):
    _throttle()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(20_000_000), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        if e.code in (403, 429, 503):
            raise FetchError(f"HTTP {e.code} - the site refused automatic access")
        raise FetchError(f"HTTP {e.code}")
    except Exception as e:
        raise FetchError(str(e))


def http_text(url):
    return http_get(url)[0].decode("utf-8", "replace")


def http_post_json(url, obj, timeout=20):
    _throttle()
    req = urllib.request.Request(url, data=json.dumps(obj).encode(), method="POST",
                                 headers={"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read(20_000_000).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise FetchError(f"HTTP {e.code}")
    except Exception as e:
        raise FetchError(str(e))


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.imgs, self.props, self.metas, self._a = [], [], [], {}, None
        self.ld, self._ld = [], False      # JSON-LD blocks (schema.org Product / ItemList)
        self.free_imgs = []                # <img> that are not part of a link to another page (not "related products")
        self.card_links = []               # (href, text, has_image)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("data-react-props"):
            self.props.append(a["data-react-props"])
        if tag == "script" and "ld+json" in (a.get("type") or ""):
            self._ld = True
            self.ld.append("")
        if tag == "a" and a.get("href"):
            self._a = {"href": a["href"], "text": [a.get("title") or "", a.get("aria-label") or ""], "img": False}
            if re.search(r"\.(jpe?g|png|webp)(\?|$)", a["href"], re.I):  # thumbnail linking to the full picture
                self.free_imgs.append(a["href"])
        elif tag == "meta":
            key = a.get("property") or a.get("name")
            if key and a.get("content"):
                self.metas.setdefault(key, []).append(a["content"])
        elif tag == "img":
            got = []
            for k in ("src", "data-src", "data-original", "data-lazy-src"):
                if a.get(k):
                    got.append(a[k])
            if a.get("srcset") or a.get("data-srcset"):
                got.append((a.get("srcset") or a.get("data-srcset")).split(",")[-1].strip().split(" ")[0])
            self.imgs += got
            if self._a is None:
                self.free_imgs += got
            else:
                self._a["img"] = True
                if a.get("alt"):
                    self._a["text"].append(a["alt"])

    def handle_data(self, data):
        if self._ld:
            self.ld[-1] += data
        elif self._a is not None and data.strip():
            self._a["text"].append(data.strip())

    def handle_endtag(self, tag):
        if tag == "script":
            self._ld = False
        if tag == "a" and self._a:
            text = " ".join(t for t in self._a["text"] if t)
            self.links.append((self._a["href"], text))
            self.card_links.append((self._a["href"], text, self._a["img"]))
            self._a = None


def parse_page(html):
    p = _Page()
    try:
        p.feed(html)
    except Exception:
        pass
    return p


def _walk_json(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk_json(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk_json(v)


def _json_blobs(page):
    for raw in page.props:
        try:
            yield json.loads(raw)
        except Exception:
            continue


def normalize_gumroad(url):
    url = url.strip()
    if not re.match(r"^https?://", url):
        url = "https://" + url
    u = urllib.parse.urlparse(url)
    host = u.netloc.lower()
    if host in ("gumroad.com", "www.gumroad.com") and u.path.strip("/"):
        return f"https://{u.path.strip('/').split('/')[0]}.gumroad.com"
    return f"{u.scheme}://{u.netloc}{u.path}".rstrip("/") or url


def normalize_website(url):
    url = url.strip()
    if not re.match(r"^https?://", url):
        url = "https://" + url
    if urllib.parse.urlparse(url).netloc.lower() in ("gumroad.com", "www.gumroad.com"):
        return normalize_gumroad(url)
    return url


def normalize_cults(url):
    url = url.strip()
    if not re.match(r"^https?://", url):
        url = "https://" + url
    u = urllib.parse.urlparse(url)
    path = u.path.rstrip("/")
    if "/users/" in path and not re.search(r"/(creations|3d-models)$", path):
        path += "/creations"
    return f"{u.scheme}://{u.netloc}{path}"


def _gumroad_link(href, base):
    m = re.search(r"/l/([A-Za-z0-9_\-]+)", href)
    if not m:
        return None
    u = urllib.parse.urlparse(urllib.parse.urljoin(base, href))
    return f"{u.scheme}://{u.netloc}/l/{m.group(1)}"


def gumroad_products(url):
    page = parse_page(http_text(url))
    found = {}
    for href, text in page.links:
        link = _gumroad_link(href, url)
        if link and len(text) > len(found.get(link, "")):
            found[link] = text
    for blob in _json_blobs(page):
        for d in _walk_json(blob):
            if isinstance(d, dict) and isinstance(d.get("name"), str):
                u = d.get("url") or d.get("permalink_url")
                link = _gumroad_link(u, url) if isinstance(u, str) else None
                if link:
                    found[link] = f"{d['name']} {found.get(link, '')}".strip()
    return [{"url": u, "text": t or u, "title": (t or u)[:80], "source": "Gumroad"} for u, t in found.items()]


# ------------------------------------------------------------- any website (shop, portfolio, store page)
PRODUCT_HINT = re.compile(r"/(products?|items?|shop|store|stores|models?|3d-models?|designs?|prints?|miniatures?|"
                          r"busts?|statues?|figures?|download|downloads|projects?|posts?|l|p|listing|listings)/", re.I)
NOT_PRODUCT = re.compile(r"/(cart|checkout|login|signin|sign-in|register|account|my-account|wishlist|search|tag|tags|"
                         r"category|categories|blog|about|contact|faq|terms|privacy|policy|policies|feed|wp-json|"
                         r"wp-admin|cdn-cgi)(/|$|\?)", re.I)
PRICE = re.compile(r"(?:[$€£]\s?\d[\d.,]*|\d[\d.,]*\s?(?:usd|eur|gbp)|\b(?:sale|sold out|add to cart|buy now|new|from)\b)", re.I)
_BAD_IMG = ("logo", "icon", "avatar", "sprite", "flag", "badge", "favicon", "placeholder", "spinner", "payment",
            "emoji", "gravatar", "pixel", "blank")


def _clean_title(text, link):
    t = re.sub(r"\s+", " ", PRICE.sub(" ", text or "")).strip(" -–|·•")
    if len(t) < 3:
        slug = urllib.parse.unquote(urllib.parse.urlparse(link).path.rstrip("/").rsplit("/", 1)[-1])
        t = re.sub(r"[-_+]+", " ", re.sub(r"\.\w{2,4}$", "", slug)).strip().title()
    return t[:120]


def _same_site(a, b):
    ha, hb = urllib.parse.urlparse(a).netloc.lower(), urllib.parse.urlparse(b).netloc.lower()
    strip = lambda h: h[4:] if h.startswith("www.") else h  # noqa: E731
    return strip(ha) == strip(hb)


def _ld_products(page, base):
    """Products announced in schema.org JSON-LD: [(url, name, [images])]."""
    out = []
    for raw in page.ld:
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for d in _walk_json(data):
            if not isinstance(d, dict):
                continue
            kind = d.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if "Product" in kinds or "CreativeWork" in kinds or "3DModel" in kinds:
                img = d.get("image")
                if isinstance(img, (str, dict)):
                    img = [img]
                imgs = [i if isinstance(i, str) else (i or {}).get("url") for i in (img or [])]
                url = d.get("url")
                if not url and isinstance(d.get("offers"), dict):
                    url = d["offers"].get("url")
                out.append((urllib.parse.urljoin(base, url) if url else None, d.get("name") or "",
                            [urllib.parse.urljoin(base, i) for i in imgs if isinstance(i, str)]))
    return out


def _shopify_products(origin, on_page=None):
    found = []
    for n in range(1, 9):
        if on_page:
            on_page(n)
        try:
            data = json.loads(http_text(f"{origin}/products.json?limit=250&page={n}"))
        except Exception:
            break
        items = data.get("products") if isinstance(data, dict) else None
        if not items:
            break
        for p in items:
            title = p.get("title") or ""
            imgs = [i.get("src") for i in p.get("images", []) if i.get("src")]
            found.append({"url": f"{origin}/products/{p.get('handle', '')}", "text": f"{title} {p.get('handle', '').replace('-', ' ')}",
                          "title": title[:80], "source": "Website", "images": imgs})
        if len(items) < 250:
            break
    return found


def _woo_products(origin, on_page=None):
    found = []
    for n in range(1, 9):
        if on_page:
            on_page(n)
        try:
            items = json.loads(http_text(f"{origin}/wp-json/wc/store/v1/products?per_page=100&page={n}"))
        except Exception:
            break
        if not isinstance(items, list) or not items:
            break
        for p in items:
            title = re.sub(r"<[^>]+>", "", p.get("name") or "")
            found.append({"url": p.get("permalink") or origin, "text": title, "title": title[:80], "source": "Website",
                          "images": [i.get("src") for i in p.get("images", []) if i.get("src")]})
        if len(items) < 100:
            break
    return found


def _sitemap_urls(origin, limit=600):
    urls, todo = [], [origin + "/sitemap.xml"]
    seen = set()
    while todo and len(urls) < limit and len(seen) < 6:
        sm = todo.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        try:
            xml = http_text(sm)
        except FetchError:
            continue
        locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml)
        if "<sitemapindex" in xml:
            todo += sorted(locs, key=lambda u: 0 if re.search(r"product|shop|store|model|design", u, re.I) else 1)
        else:
            urls += locs
    return urls[:limit]


def website_products(url, on_page=None, max_pages=6):
    """Products of any shop / portfolio website. Shopify and WooCommerce shops are read through their product feeds,
    other sites by reading the listing page(s): schema.org data first, then links that look like product pages."""
    url = normalize_website(url)
    u = urllib.parse.urlparse(url)
    origin = f"{u.scheme}://{u.netloc}"
    if u.netloc.lower().endswith("gumroad.com"):
        return gumroad_products(url)
    for feed in (_shopify_products, _woo_products):
        got = feed(origin, on_page)
        if got:
            return got
    found, queue, seen_pages = {}, [url], set()
    while queue and len(seen_pages) < max_pages:
        page_url = queue.pop(0)
        if page_url in seen_pages:
            continue
        seen_pages.add(page_url)
        if on_page:
            on_page(len(seen_pages))
        page = parse_page(http_text(page_url))
        for link, name, imgs in _ld_products(page, page_url):
            if link and _same_site(link, url):
                found.setdefault(link, {"text": name, "images": imgs})
        for href, text, has_img in page.card_links:
            link = urllib.parse.urljoin(page_url, href.split("#")[0])
            lu = urllib.parse.urlparse(link)
            if lu.scheme not in ("http", "https") or not _same_site(link, url):
                continue
            path = lu.path or "/"
            if re.search(r"[?&]page=\d+|/page/\d+", link) and len(seen_pages) + len(queue) < max_pages and link not in seen_pages:
                queue.append(link)
                continue
            if path.strip("/") == "" or path == u.path or NOT_PRODUCT.search(path + "/") or re.search(r"\.(jpe?g|png|webp|pdf|zip)$", path, re.I):
                continue
            depth = len([s for s in path.split("/") if s])
            if PRODUCT_HINT.search(path) or (has_img and depth >= 1 and len(text) > 2):
                link = f"{lu.scheme}://{lu.netloc}{lu.path}"
                if len(text) > len(found.get(link, {}).get("text", "")):
                    found[link] = {"text": text, "images": found.get(link, {}).get("images", [])}
    if not found:  # nothing on the page itself (JavaScript shop?) - try the sitemap
        if on_page:
            on_page(0)
        for link in _sitemap_urls(origin):
            lu = urllib.parse.urlparse(link)
            if _same_site(link, url) and PRODUCT_HINT.search(lu.path) and not NOT_PRODUCT.search(lu.path + "/"):
                found.setdefault(link, {"text": "", "images": []})
    out = []
    for link, v in found.items():
        title = _clean_title(v["text"], link)
        slug = urllib.parse.unquote(urllib.parse.urlparse(link).path.rstrip("/").rsplit("/", 1)[-1]).replace("-", " ").replace("_", " ")
        d = {"url": link, "text": f"{title} {slug}", "title": title[:80], "source": "Website"}
        if v["images"]:
            d["images"] = v["images"]
        out.append(d)
    return out


# ---- Ecwid shops (very common on WordPress sites): the product page is a JavaScript shell, the pictures of the
# product come from Ecwid's storefront API, not from the HTML.
ECWID_REGIONS = ("eu-fra2", "eu-fra1", "us-west1", "us-east1", "ap-sin1")


def _ecwid_store_id(html):
    m = (re.search(r"ecwid\.com/script\.js\?(\d{4,})", html)
         or re.search(r"cloudfront\.net/images/(\d{5,})/", html) or re.search(r"data-storeid=[\"'](\d{4,})", html))
    return m.group(1) if m else None


def _ecwid_product_id(url):
    u = urllib.parse.unquote(url)
    m = (re.search(r"-p(\d{5,})(?:[/?#]|$)", u) or re.search(r"/p/(\d{5,})(?:[/?#]|$)", u)
         or re.search(r"[?&](?:id|product)=(\d{5,})", u))
    return int(m.group(1)) if m else None


def ecwid_images(html, url):
    """All pictures of an Ecwid product (full size, main picture first). [] if this is not an Ecwid product page."""
    store, pid = _ecwid_store_id(html), _ecwid_product_id(url)
    if not (store and pid):
        return []
    hosts = []
    try:  # the shop's script tells which regional API server it uses
        js = http_text(f"https://app.ecwid.com/script.js?{store}")
        hosts += re.findall(r"([a-z0-9]+-[a-z0-9]+-storefront-api\.ecwid\.com)", js)
    except FetchError:
        pass
    hosts += [f"{r}-storefront-api.ecwid.com" for r in ECWID_REGIONS] + ["storefront-api.ecwid.com", "app.ecwid.com"]
    body = {"lang": "en", "productIdentifier": {"type": "PUBLISHED", "productId": pid}}
    for host in _dedupe(hosts):
        try:
            data = http_post_json(f"https://{host}/storefront/api/v1/{store}/catalog/product", body)
        except FetchError:
            continue
        items = (data.get("defaultOptionsOverrides", {}).get("variationOverrides", {}).get("mediaItems") or [])
        urls = []
        for it in sorted(items, key=lambda m: 0 if m.get("isMain") else 1):
            if it.get("type", "PICTURE") == "PICTURE":
                u = it.get("imageOriginalUrl") or it.get("image1500pxUrl") or it.get("image800pxUrl")
                if u:
                    urls.append(u)
        if urls:
            return _dedupe(urls)
    return []


def _id_images(html, url):
    """Images whose address contains the product's number (e.g. .../products/848902692/...), biggest versions first."""
    pid = _ecwid_product_id(url) or (lambda m: int(m.group(1)) if m else None)(re.search(r"(\d{6,})/?(?:[?#].*)?$", url))
    if not pid:
        return []
    found = re.findall(r"https?://[^\s\"'<>)]*/%s/[^\s\"'<>)]+?\.(?:jpe?g|png|webp)" % pid, html.replace("\\/", "/"))
    originals = re.findall(r"originalImageUrl:\s*\"(https?://[^\"]+)\"", html)
    originals = [u for u in originals if str(pid) in u]
    return _dedupe(originals + found)


def website_images(html, base):
    """Picture links on a product page: the shop's own gallery data first, then structured data / og:image,
    page images only when nothing else is available."""
    shop = ecwid_images(html, base)
    if shop:
        return shop
    page = parse_page(html)
    urls = [i for _u, _n, imgs in _ld_products(page, base) for i in imgs]
    urls += [urllib.parse.urljoin(base, i) for k in ("og:image", "og:image:secure_url", "twitter:image") for i in page.metas.get(k, [])]
    if len(_dedupe(urls)) < 2:
        mine = _id_images(html, base)  # pictures that carry this product's number in their address
        urls += mine if mine else [urllib.parse.urljoin(base, i) for i in page.free_imgs]
    good = []
    for u in urls:
        low = u.lower().split("?")[0]
        if u.startswith("http") and re.search(r"\.(jpe?g|png|webp)$", low) and not any(b in low for b in _BAD_IMG):
            good.append(u)
    return _dedupe(good, key=lambda u: re.sub(r"_\d+x\d*|-\d+x\d+", "", u.split("?")[0].rsplit("/", 1)[-1]))[:20]


CULTS_MODEL = re.compile(r"/(?:[a-z]{2}/)?3d-model/([^/?#]+)/([^/?#]+)")


def cults_products(url, on_page=None, max_pages=8):
    found = {}
    for n in range(1, max_pages + 1):
        if on_page:
            on_page(n)
        page = parse_page(http_text(url if n == 1 else url + ("&" if "?" in url else "?") + f"page={n}"))
        new = 0
        for href, _text in page.links:
            m = CULTS_MODEL.search(href)
            if m:
                link = f"https://cults3d.com/en/3d-model/{m.group(1)}/{m.group(2)}"
                if link not in found:
                    found[link] = m.group(2).replace("-", " ")
                    new += 1
        if not new:
            break
    return [{"url": u, "text": t, "title": t.title(), "source": "Cults3D"} for u, t in found.items()]


def _dedupe(urls, key=lambda u: u):
    seen, out = set(), []
    for u in urls:
        k = key(u)
        if k not in seen:
            seen.add(k)
            out.append(u)
    return out


def gumroad_images(html):
    page = parse_page(html)
    urls = []
    for blob in _json_blobs(page):
        for d in _walk_json(blob):
            if isinstance(d, dict) and isinstance(d.get("covers"), list):
                for c in d["covers"]:
                    if isinstance(c, dict) and c.get("type", "image") == "image":
                        u = c.get("original_url") or c.get("url")
                        if isinstance(u, str) and u.startswith("http"):
                            urls.append(u)
    return _dedupe(urls or page.metas.get("og:image", []))


def cults_images(html):
    page = parse_page(html)
    out = []
    for u in page.metas.get("og:image", []) + page.imgs:
        low = u.lower()
        if (u.startswith("http") and "cults3d" in low and re.search(r"\.(jpe?g|png|webp)(\?|$)", low)
                and not any(b in low for b in ("avatar", "logo", "icon", "flag", "badge", "sprite", "/users/"))):
            out.append(u)
    return _dedupe(out, key=lambda u: u.split("?")[0].rsplit("/", 1)[-1])


# ------------------------------------------------------ Cults3D GraphQL API
CULTS_GRAPHQL = "https://cults3d.com/graphql"
KEYRING_SERVICE = "3d-print-library-cults3d"


class CultsApiError(FetchError):
    pass


class CultsAuthError(CultsApiError):
    pass


def _unwrap(t):
    """Strip NON_NULL / LIST wrappers from an introspection type -> (named type, is_list)."""
    is_list = False
    while t and t.get("kind") in ("NON_NULL", "LIST"):
        is_list = is_list or t["kind"] == "LIST"
        t = t.get("ofType")
    return t or {}, is_list


def _collect_urls(v):
    if isinstance(v, str):
        return [v] if v.startswith("http") else []
    if isinstance(v, list):
        return [u for x in v for u in _collect_urls(x)]
    if isinstance(v, dict):
        return [u for x in v.values() for u in _collect_urls(x)]
    return []


_TYPE_Q = ('query { __type(name: "%s") { fields { name args { name type { kind } } '
           'type { kind name ofType { kind name ofType { kind name ofType { kind name } } } } } } }')


class CultsApi:
    """Minimal client for the official Cults3D GraphQL API (HTTP Basic: nick + API key)."""

    def __init__(self, nick, key):
        token = base64.b64encode(f"{nick}:{key}".encode("utf-8")).decode()
        self.headers = {"Authorization": "Basic " + token, "Content-Type": "application/json",
                        "User-Agent": UA, "Accept": "application/json"}
        self.image_sel = None  # e.g. ["illustrationImageUrl", "illustrations { imageUrl }"]
        self.has_offset = True

    @property
    def image_keys(self):
        return [x.split(" ")[0] for x in (self.image_sel or ["illustrationImageUrl"])]

    def query(self, q):
        _throttle()
        req = urllib.request.Request(CULTS_GRAPHQL, data=json.dumps({"query": q}).encode("utf-8"),
                                     headers=self.headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise CultsAuthError(f"Login refused (HTTP {e.code}). Use your Cults3D nick (not your e-mail) "
                                     "and an API key from cults3d.com/en/api/keys")
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:
                raise CultsApiError(f"HTTP {e.code}")
        except Exception as e:
            raise CultsApiError(str(e))
        try:
            data = json.loads(body)
        except Exception:
            raise CultsApiError("Unexpected answer from the Cults3D API")
        if data.get("errors"):
            msg = "; ".join(str(x.get("message", x)) for x in data["errors"][:3])
            if re.search(r"unauthori[sz]ed|authenticat|credentials", msg, re.I):
                raise CultsAuthError(msg)
            raise CultsApiError(msg)
        return data.get("data") or {}

    def whoami(self):
        return self.query("{ myself { user { nick } } }")["myself"]["user"]["nick"]

    def discover(self):
        """Ask the API schema which picture fields a creation has (falls back to the cover picture)."""
        if self.image_sel is not None:
            return
        sel = []
        try:
            for f in self.query(_TYPE_Q % "Creation")["__type"]["fields"]:
                n, low = f["name"], f["name"].lower()
                if not any(k in low for k in ("illustration", "image", "photo", "picture")) or "blueprint" in low:
                    continue
                if any(a["type"]["kind"] == "NON_NULL" for a in f.get("args", [])):
                    continue
                named, _ = _unwrap(f["type"])
                if named.get("kind") == "SCALAR":
                    sel.append(n)
                elif named.get("kind") == "OBJECT":
                    subs = self.query(_TYPE_Q % named["name"])["__type"]["fields"]
                    urls = [x["name"] for x in subs if "url" in x["name"].lower()
                            and _unwrap(x["type"])[0].get("kind") == "SCALAR"
                            and not any(a["type"]["kind"] == "NON_NULL" for a in x.get("args", []))]
                    urls.sort(key=lambda x: "image" not in x.lower())
                    if urls:
                        sel.append(f"{n} {{ {urls[0]} }}")
            for f in self.query(_TYPE_Q % "User")["__type"]["fields"]:
                if f["name"] == "creations":
                    self.has_offset = any(a["name"] == "offset" for a in f.get("args", []))
        except CultsAuthError:
            raise
        except (CultsApiError, KeyError, TypeError):
            pass  # introspection unavailable: use the documented cover-picture field only
        if "illustrationImageUrl" not in sel:
            sel.insert(0, "illustrationImageUrl")
        self.image_sel = sel

    def _fetch_all(self, nick, sel, on_page, page=50, max_pages=60):
        out, offset = [], 0
        for n in range(max_pages):
            if on_page:
                on_page(n + 1)
            args = f"limit: {page}" + (f", offset: {offset}" if self.has_offset else "")
            q = (f"{{ user(nick: {json.dumps(nick)}) {{ creations({args}) "
                 f"{{ name(locale: EN) shortUrl url(locale: EN) {' '.join(sel)} }} }} }}")
            user = self.query(q).get("user")
            if user is None:
                raise CultsApiError(f"No Cults3D user with the nick “{nick}” was found")
            batch = user.get("creations") or []
            out += batch
            if len(batch) < page or not self.has_offset:
                break
            offset += page
        return out

    def user_creations(self, nick, on_page=None):
        self.discover()
        attempts = [self.image_sel] + ([["illustrationImageUrl"]] if self.image_sel != ["illustrationImageUrl"] else [])
        last = None
        for sel in attempts:
            try:
                res = self._fetch_all(nick, sel, on_page)
                self.image_sel = sel
                return res
            except CultsAuthError:
                raise
            except CultsApiError as e:
                last = e
                if "No Cults3D user" in str(e):
                    raise
        raise last


def cults_nick(text):
    """The artist's nick from a Cults3D profile link (…/users/NICK/…) or a plain nick."""
    t = (text or "").strip()
    m = re.search(r"/users/([^/?#]+)", t)
    if m:
        return urllib.parse.unquote(m.group(1))
    return t if t and "/" not in t and " " not in t else None


def cults_api_products(api, nick, on_page=None):
    out = []
    for c in api.user_creations(nick, on_page):
        name = (c.get("name") or "").strip()
        url = c.get("url") or c.get("shortUrl") or ""
        slug = url.rstrip("/").rsplit("/", 1)[-1].replace("-", " ")
        images = _dedupe([u for k in api.image_keys for u in _collect_urls(c.get(k))])
        out.append({"url": url, "text": f"{name} {slug}", "title": name or slug.title(),
                    "source": "Cults3D", "images": images})
    return out


def get_cults_creds():
    nick = load_config().get("cults_api", {}).get("nick", "")
    key = load_config().get("cults_api", {}).get("key", "")
    try:
        import keyring
        if nick:
            key = keyring.get_password(KEYRING_SERVICE, nick) or key
    except Exception:
        pass
    return nick, key


def keyring_available():
    try:
        import keyring  # noqa: F401
        return True
    except Exception:
        return False


def save_cults_creds(nick, key):
    if not (nick and key):
        return
    try:
        import keyring
        keyring.set_password(KEYRING_SERVICE, nick, key)
        save_config(cults_api={"nick": nick})
    except Exception:
        save_config(cults_api={"nick": nick, "key": key})


def tokens(text):
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return [t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in STOP_WORDS]


def match_score(name, text):
    a, b = tokens(name), tokens(text)
    if not a or not b:
        return 0.0
    cover = len(set(a) & set(b)) / len(set(a))
    ratio = difflib.SequenceMatcher(None, " ".join(a), " ".join(b)).ratio()
    return 0.7 * cover + 0.3 * ratio


def _unique(path):
    base, e = os.path.splitext(path)
    n, cand = 2, path
    while os.path.exists(cand):
        cand, n = f"{base}-{n}{e}", n + 1
    return cand


def download_pictures(product, design, limit=15):
    """Download a product's pictures next to the model. Returns the number saved."""
    if product.get("images"):  # picture links already known (Cults3D API)
        urls = product["images"]
    else:
        html = http_text(product["url"])
        if product["source"] == "Gumroad":
            urls = gumroad_images(html)
        elif product["source"] == "Cults3D":
            urls = cults_images(html)
        else:
            urls = website_images(html, product["url"])
    # <Artist>/<Model name>/Renders/  (a loose model file gets a folder of its name next to it)
    if os.path.isdir(design["path"]):
        model_dir = design["path"]
    else:
        model_dir = os.path.join(os.path.dirname(os.path.normpath(design["path"])), safe_name(design["name"]))
    folder = os.path.join(model_dir, RENDERS_DIR)
    os.makedirs(folder, exist_ok=True)
    # pictures the model already has (a rescan must not store the same picture twice)
    seen, existing = set(), 0
    for root_dir in {folder, model_dir}:
        for fn in os.listdir(root_dir):
            fp = os.path.join(root_dir, fn)
            if os.path.isfile(fp) and os.path.splitext(fn)[1].lower() in IMG_EXT:
                try:
                    with open(fp, "rb") as fh:
                        seen.add(hashlib.md5(fh.read()).hexdigest())
                except OSError:
                    continue
                if root_dir == folder:
                    existing += 1
    saved = 0
    for u in urls:
        if saved >= limit:
            break
        try:
            data, _ = http_get(u)
            im = Image.open(io.BytesIO(data))
            fmt, (w, h) = im.format, im.size
        except Exception:
            continue
        e = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}.get(fmt)
        if not e or min(w, h) < 200:
            continue
        digest = hashlib.md5(data).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        base = "cover" if (saved == 0 and existing == 0) else f"render_{existing + saved + 1}"
        with open(_unique(os.path.join(folder, base + e)), "wb") as f:
            f.write(data)
        saved += 1
    return saved


# ---------------------------------------------- finder: search + match (shared)
def find_products(website="", cults="", nick="", key="", status=None):
    """Read the artist's website / shop pages. Returns (products, errors, number_found_via_cults_api)."""
    say = status or (lambda *_: None)
    products, errors, api_count = [], [], 0
    if website:
        say("Reading the website…")
        try:
            products += website_products(website, lambda n: say(f"Reading the website, page {n}…" if n else "Reading the site map…"))
        except FetchError as e:
            errors.append(f"Website: {e}")
    if cults:
        got_api = False
        artist_nick = cults_nick(cults)
        if nick and key and artist_nick:
            try:
                say("Asking the Cults3D API…")
                prods = cults_api_products(CultsApi(nick, key), artist_nick,
                                           lambda n: say(f"Cults3D API: reading creations, page {n}…"))
                if prods:
                    products += prods
                    got_api, api_count = True, len(prods)
                else:
                    errors.append(f"Cults3D API: no creations found for “{artist_nick}”")
            except FetchError as e:
                errors.append(f"Cults3D API: {e}")
        if not got_api:
            try:
                products += cults_products(normalize_cults(cults), lambda n: say(f"Reading Cults3D page {n}…"))
            except FetchError as e:
                errors.append(f"Cults3D: {e}")
    return products, errors, api_count


def _tok_eq(a, b):
    """Tokens are the same word, allowing small spelling differences (cammy / cammie, chunli / chun)."""
    if a == b:
        return True
    if len(a) < 4 or len(b) < 4:
        return False
    if a.startswith(b) or b.startswith(a):
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.84


def match_products(designs, products, threshold=0.35):
    """For every design return (design, best_product_or_None, score).

    Names are NOT compared as a whole: model folders and shop titles rarely read the same
    ("Cammy_Sexy_v2" vs "Street Fighter - Cammy Bust STL"). Instead every word is weighted by how
    distinctive it is for this artist - words that appear in many of the artist's models/products
    ("street", "fighter", "bust", "statue") count for little, a character name like "Cammy" counts
    for a lot - and the model's main (most distinctive) word has to be found in the product title."""
    import math
    d_tok = [tokens(d["name"]) for d in designs]
    p_tok = [tokens(p["text"]) for p in products]
    docs = [set(t) for t in d_tok + p_tok]
    n = max(len(docs), 1)
    df = {}
    for s in docs:
        for t in s:
            df[t] = df.get(t, 0) + 1

    def w(t):  # 0.15 (everywhere) .. 1.0 (unique)
        return 0.15 + 0.85 * math.log((n + 1) / (df.get(t, 1) + 0.5)) / math.log(n + 1)

    out = []
    for d, dt in zip(designs, d_tok):
        best, score = None, 0.0
        # only words that occur somewhere in the artist's shop count ("sexy", "v2", "sf6" in a folder name
        # that no product title uses are ignored); the most distinctive of the rest is the main name
        dset = [t for t in dict.fromkeys(dt) if any(_tok_eq(t, x) for pt in p_tok for x in pt)]
        if dset:
            total = sum(w(t) for t in dset)
            main = max(dset, key=lambda t: (w(t), len(t)))
            # a word found in most of the shop's titles ("street fighter") is a series name, not the character
            in_prods = sum(1 for pt in p_tok if any(_tok_eq(main, x) for x in pt))
            main_ok = len(products) < 4 or in_prods <= 0.5 * len(products)
            for p, pt in zip(products, p_tok):
                pset = list(dict.fromkeys(pt))
                if not pset:
                    continue
                hit = sum(w(t) for t in dset if any(_tok_eq(t, x) for x in pset))
                main_hit = main_ok and any(_tok_eq(main, x) for x in pset)
                p_total = sum(w(x) for x in pset)
                sc = 0.5 * (hit / total) + 0.3 * (1.0 if main_hit else 0.0) + 0.2 * min(1.0, hit / p_total)
                if not main_hit:
                    sc = min(sc, 0.34)  # without the character / main name there is no match
                if sc > score:
                    best, score = p, sc
        out.append((d, best if score >= threshold else None, score))
    return out

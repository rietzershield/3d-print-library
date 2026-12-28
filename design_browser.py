"""
3D Print Library - desktop app (dark UI).

Scans a folder of 3D-printable designs, groups them by artist and shows each design
with its picture, plus a picture of the artist. The same library can be opened in a
browser (e.g. on an iPad) with design_server.py.

Expected folder layout (flexible):

    Library/
      ArtistName/
        avatar.jpg              <- artist picture (artist/avatar/profile/logo/photo)
        Dragon Bust/            <- one folder per design
          dragon.stl
          cover.jpg             <- design picture (cover/preview/render/thumbnail, or any image)
          Renders/              <- pictures downloaded from the internet go here
        Loose Model.3mf         <- loose model files also work
        Loose Model.png         <- image with same name = its picture

Run:  python design_browser.py
"""
import collections
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
try:
    import tkinter as tk
except ImportError:  # Linux: Tk is a separate package
    sys.exit("tkinter is not installed.\n"
             "  Debian / Ubuntu / Mint:  sudo apt install python3-tk python3-pil.imagetk\n"
             "  Fedora:                  sudo dnf install python3-tkinter\n"
             "  Arch:                    sudo pacman -S tk\n"
             "(Only the web version - design_server.py - works without it.)")
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageTk

from library_core import (CultsApi, FetchError, cults_api_products, cults_nick, cults_products,
                          download_pictures, get_cults_creds, website_products, keyring_available,
                          load_cache, load_config, match_products, needs_pictures, normalize_cults,
                          save_cache, save_config, save_cults_creds, scan_artist, scan_library, sort_key,
                          mark_new, mark_new_artist, recent_designs, mark_seen)
import library_core as core


# -------------------------------------------------------------------- theme
BG = "#0e1014"
PANEL = "#14171d"
CARD = "#1a1e26"
CARD_HOVER = "#232836"
BORDER = "#272c38"
TEXT = "#e8eaf0"
MUTED = "#8a92a3"
ACCENT = "#7c5cff"
ACCENT_HOVER = "#9279ff"
SELECT = "#232838"
CHIP_BG = "#2a2450"
CHIP_FG = "#b9a9ff"
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
FONT = "Segoe UI"  # replaced by the best available font when the window starts (see pick_font)


def pick_font(root):
    """Segoe UI on Windows; on Linux / macOS the first nice sans-serif font that is installed."""
    global FONT
    from tkinter import font as tkfont
    have = {f.lower(): f for f in tkfont.families(root)}
    for name in ("Segoe UI", "SF Pro Text", "Helvetica Neue", "Inter", "Noto Sans", "Ubuntu", "Cantarell",
                 "DejaVu Sans", "Liberation Sans", "Roboto", "Arial", "Helvetica"):
        if name.lower() in have:
            FONT = have[name.lower()]
            return
    FONT = tkfont.nametofont("TkDefaultFont").actual("family")


def wheel_units(e):
    """Scroll amount for a mouse-wheel event on Windows (delta 120), macOS (small delta) and X11 (Button-4/5)."""
    if getattr(e, "num", None) == 4:
        return -3
    if getattr(e, "num", None) == 5:
        return 3
    if IS_MAC:
        return int(-e.delta) or (-1 if e.delta > 0 else 1)
    return int(-e.delta / 120) or (-1 if e.delta > 0 else 1)


def bind_wheel(widget, func, add=None):
    """Bind the mouse wheel in a way that also works on Linux (X11 sends Button-4 / Button-5)."""
    widget.bind("<MouseWheel>", func, add)
    if not (IS_WIN or IS_MAC):
        widget.bind("<Button-4>", func, add)
        widget.bind("<Button-5>", func, add)


def bind_wheel_all(widget, func):
    widget.bind_all("<MouseWheel>", func)
    if not (IS_WIN or IS_MAC):
        widget.bind_all("<Button-4>", func)
        widget.bind_all("<Button-5>", func)


def set_window_icon(win):
    """Window / taskbar icon: .ico on Windows, PNG elsewhere (also inherited by the gallery / finder windows)."""
    here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    try:
        if IS_WIN:
            win.iconbitmap(default=os.path.join(here, "app_icon.ico"))
        else:
            from PIL import Image, ImageTk
            im = Image.open(os.path.join(here, "app_icon.png")).convert("RGBA")
            win._icons = [ImageTk.PhotoImage(im.resize((n, n), Image.LANCZOS)) for n in (256, 64, 32)]
            win.iconphoto(True, *win._icons)
    except Exception:
        pass

SCALE = 1.0  # set from the screen DPI when the window starts


def px(n):
    return int(round(n * SCALE))


# --------------------------------------------------------------- thumbnails
_CACHE_MAX = 700
_cache = collections.OrderedDict()  # small LRU: finished PhotoImages (a big library must not fill the memory)
_mask_cache = {}
_ui_post = [None]  # set by App: runs a function on the Tk thread (worker threads never touch Tk)


def _font(size):
    for name in ("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            pass
    return ImageFont.load_default()


def placeholder(size, text):
    img = Image.new("RGB", size, (30, 34, 44))
    if text:
        d = ImageDraw.Draw(img)
        fsize = max(10, min(size) // (3 if len(text) <= 2 else 8))
        try:
            d.text((size[0] // 2, size[1] // 2), text, fill=(124, 92, 255), anchor="mm", font=_font(fsize))
        except Exception:
            d.text((size[0] // 2, size[1] // 2), text, fill=(124, 92, 255))
    return img


def _mask(size, radius):
    key = (size, radius)
    m = _mask_cache.get(key)
    if m is None:
        k = 4  # supersample for smooth edges
        m = Image.new("L", (size[0] * k, size[1] * k), 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] * k - 1, size[1] * k - 1), radius=radius * k, fill=255)
        m = _mask_cache[key] = m.resize(size, Image.LANCZOS)
    return m


def render_pil(path, size, circle=False, label="", contain=False):
    """The finished picture (cropped to fill, rounded corners / circle) as a PIL image. Needs no Tk, so it can run
    in a worker thread. Big originals are read ONCE: the scaled-down copy is cached on disk (shared with the web
    server) and every later load only decodes that small file."""
    img = None
    if path:
        try:
            if contain:  # artist logos: whole picture, kept inside 80 %
                src, _ = core.cached_thumb(path, max(64, -(-max(size) // 64) * 64), "fit", 90)
                with Image.open(src) as im:
                    im = im.convert("RGB")
                    im.thumbnail((int(size[0] * 0.8), int(size[1] * 0.8)), Image.LANCZOS)
                    img = Image.new("RGB", size, (30, 34, 44))
                    img.paste(im, ((size[0] - im.width) // 2, (size[1] - im.height) // 2))
            else:
                src, _ = core.cached_thumb(path, core.bucket(max(size)), "cover", 85)
                with Image.open(src) as im:
                    img = ImageOps.fit(im.convert("RGB"), size, Image.LANCZOS)
        except Exception:
            img = None
    if img is None:
        img = placeholder(size, label)
    img = img.convert("RGBA")
    img.putalpha(_mask(size, size[0] // 2 if circle else px(12)))
    return img


def _remember(key, tkimg):
    _cache[key] = tkimg
    _cache.move_to_end(key)
    while len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)
    return tkimg


def photo(path, size, circle=False, label="", contain=False):
    """PhotoImage of a picture (Tk thread). Used for small things; lists of pictures use photo_async()."""
    key = (path, size, circle, label, contain)
    hit = _cache.get(key)
    if hit is not None:
        _cache.move_to_end(key)
        return hit
    return _remember(key, ImageTk.PhotoImage(render_pil(path, size, circle, label, contain)))


class Loader:
    """Background picture loading: a few worker threads decode/scale pictures, always the most urgent one first
    (the job's prio() says how urgent; None drops it). The Tk thread only wraps the finished picture."""

    def __init__(self, workers=None):
        self.cv = threading.Condition()
        self.jobs = []
        n = workers or max(2, min(4, os.cpu_count() or 2))
        for i in range(n):
            threading.Thread(target=self._run, name=f"pic-{i}", daemon=True).start()

    def submit(self, fn, done, prio):
        with self.cv:
            self.jobs.append((fn, done, prio))
            self.cv.notify()

    def _next(self):
        with self.cv:
            while True:
                best, bp, keep = None, None, []
                for j in self.jobs:
                    p = j[2]()
                    if p is None:
                        continue  # cancelled (card gone, other artist selected, window closed)
                    keep.append(j)
                    if bp is None or p < bp:
                        best, bp = j, p
                self.jobs = keep
                if best:
                    self.jobs.remove(best)
                    return best
                self.cv.wait()

    def _run(self):
        while True:
            fn, done, _ = self._next()
            try:
                res = fn()
            except Exception:
                res = None
            post = _ui_post[0]
            if post:
                post(done, res)


LOADER = Loader()


def photo_async(path, size, circle, label, contain, apply, prio):
    """apply(PhotoImage) is called on the Tk thread - at once when the picture is already in memory."""
    key = (path, size, circle, label, contain)
    hit = _cache.get(key)
    if hit is not None:
        _cache.move_to_end(key)
        apply(hit)
        return

    def done(pil):
        if pil is None:
            return
        tk_img = _cache.get(key) or _remember(key, ImageTk.PhotoImage(pil))
        apply(tk_img)
    LOADER.submit(lambda: render_pil(path, size, circle, label, contain), done, prio)


def initials(name):
    return "".join(w[0] for w in name.split()[:2]).upper() or "?"


def open_path(path):
    if not os.path.exists(path):
        messagebox.showinfo("Not found", "This folder no longer exists.\nRescan the artist (or all) to refresh the list.")
        return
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
    except Exception as e:
        messagebox.showerror("Cannot open", str(e))


def dark_titlebar(win):
    """Dark window title bar on Windows 10/11."""
    if not IS_WIN:
        return
    try:
        import ctypes
        win.update()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1)
        for attr in (20, 19):
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), 4) == 0:
                break
    except Exception:
        pass


def walk(widget):
    yield widget
    for c in widget.winfo_children():
        yield from walk(c)


# ------------------------------------------------------------------------ UI
class Gallery(tk.Toplevel):
    """Window showing every picture of one model: big preview + thumbnail sidebar."""

    def __init__(self, app, design):
        super().__init__(app)
        self.design = design
        self.images = design.get("images") or []
        self.index = 0
        self.thumbs = []
        self._alive, self._want = True, 0
        self._job = None
        self._preview_img = None
        self.title(f"{design['name']} – pictures")
        self.configure(bg=BG)
        self.geometry(f"{px(1100)}x{px(720)}")
        self.minsize(px(700), px(480))

        head = tk.Frame(self, bg=PANEL)
        head.pack(fill="x")
        hi = tk.Frame(head, bg=PANEL)
        hi.pack(fill="x", padx=px(20), pady=px(12))
        tk.Label(hi, text=design["name"], bg=PANEL, fg=TEXT, font=(FONT, 14, "bold")).pack(side="left")
        for t in design["types"][:4]:
            tk.Label(hi, text=t, bg=CHIP_BG, fg=CHIP_FG, font=(FONT, 8, "bold"), padx=6, pady=1).pack(
                side="left", padx=(8, 0))
        self.counter = tk.Label(hi, bg=PANEL, fg=MUTED, font=(FONT, 9))
        self.counter.pack(side="left", padx=px(18))
        ttk.Button(hi, text="Open folder", style="Ghost.TButton",
                   command=lambda: open_path(design["path"])).pack(side="right")
        tk.Frame(self, bg=BORDER, height=1).pack(fill="x")

        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True)

        # right: scrollable thumbnails
        side = tk.Frame(body, bg=PANEL, width=px(300))
        side.pack(side="right", fill="y")
        side.pack_propagate(False)
        sb = ttk.Scrollbar(side, style="Dark.Vertical.TScrollbar")
        sb.pack(side="right", fill="y")
        self.sc = tk.Canvas(side, bg=PANEL, highlightthickness=0, bd=0, yscrollcommand=sb.set)
        sb.config(command=self.sc.yview)
        self.sc.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.sc, bg=PANEL)
        self.sc.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.sc.configure(scrollregion=self.sc.bbox("all")))
        tk.Frame(body, bg=BORDER, width=1).pack(side="right", fill="y")

        # left: big preview
        self.stage = tk.Frame(body, bg=BG)
        self.stage.pack(side="left", fill="both", expand=True)
        self.stage.pack_propagate(False)
        self.preview = tk.Label(self.stage, bg=BG, bd=0)
        self.preview.place(relx=0.5, rely=0.5, anchor="center")
        self.stage.bind("<Configure>", self._on_stage)

        if not self.images:
            self.counter.config(text="")
            self.preview.config(text="No pictures found in this design folder", fg=MUTED, font=(FONT, 13))
        else:
            ttk.Button(self.stage, text="‹", style="Ghost.TButton", width=3,
                       command=lambda: self.show(self.index - 1)).place(relx=0, rely=0.5, x=px(14), anchor="w")
            ttk.Button(self.stage, text="›", style="Ghost.TButton", width=3,
                       command=lambda: self.show(self.index + 1)).place(relx=1, rely=0.5, x=-px(14), anchor="e")
            self._build_thumbs()

        self.bind("<Left>", lambda e: self.images and self.show(self.index - 1))
        self.bind("<Right>", lambda e: self.images and self.show(self.index + 1))
        self.bind("<Escape>", lambda e: self.destroy())
        self.bind("<Destroy>", lambda e: e.widget is self and setattr(self, "_alive", False), add="+")
        bind_wheel(self, lambda e: self.sc.yview_scroll(wheel_units(e), "units"))
        dark_titlebar(self)
        self.focus_set()

    # -- thumbnails
    def _build_thumbs(self):
        self.tsize = (px(124), px(96))
        blank = photo(None, self.tsize, False, "")
        for i, path in enumerate(self.images):
            frame = tk.Frame(self.inner, bg=CARD, highlightthickness=2, highlightbackground=BORDER, cursor="hand2")
            lab = tk.Label(frame, bg=CARD, image=blank, bd=0)
            lab.pack(padx=px(3), pady=px(3))
            frame.grid(row=i // 2, column=i % 2, padx=px(8), pady=px(8))
            for w in (frame, lab):
                w.bind("<Button-1>", lambda e, n=i: self.show(n))
            frame.lab = lab
            self.thumbs.append(frame)
        self._load_thumbs()
        self.show(0)

    def _load_thumbs(self):
        """Strip thumbnails load in the background; the ones near the selected picture first."""
        def alive():
            try:
                return self.winfo_exists()
            except tk.TclError:
                return False
        for i, path in enumerate(self.images):
            def apply(img, n=i):
                try:
                    self.thumbs[n].lab.config(image=img)
                except tk.TclError:
                    pass
            photo_async(path, self.tsize, False, "?", False, apply,
                        lambda n=i: abs(n - self.index) + 1 if self._alive else None)

    # -- preview
    def show(self, i):
        self.index = i % len(self.images)
        path = self.images[self.index]
        self.counter.config(text=f"{self.index + 1} / {len(self.images)}   ·   {os.path.basename(path)}")
        for n, f in enumerate(self.thumbs):
            f.configure(highlightbackground=ACCENT if n == self.index else BORDER)
        self._render()
        self._reveal()

    def _reveal(self):
        self.update_idletasks()
        w = self.thumbs[self.index]
        top, bot = w.winfo_y(), w.winfo_y() + w.winfo_height()
        H = max(1, self.inner.winfo_height())
        v0, v1 = self.sc.yview()
        if top < v0 * H:
            self.sc.yview_moveto(max(0, top - px(8)) / H)
        elif bot > v1 * H:
            self.sc.yview_moveto((bot + px(8) - (v1 - v0) * H) / H)

    def _on_stage(self, _e):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(80, self._render)

    def _render(self):
        """Big preview. Decoding/scaling happens in a worker thread from a cached screen-size copy (never the 5-20 MB
        original again), so clicking through pictures never freezes the window. Finished previews are kept."""
        if not self.images:
            return
        path = self.images[self.index]
        w = max(self.stage.winfo_width() - px(150), 50)
        h = max(self.stage.winfo_height() - px(48), 50)
        self._want += 1
        want = self._want
        key = ("preview", path, w, h)
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
            self._preview_img = hit
            self.preview.config(image=hit, text="")
            self._prefetch()
            return

        def work():
            src, _ = core.cached_thumb(path, 1600 if max(w, h) <= 1600 else 2400, "fit", 88)
            with Image.open(src) as im:
                im = im.convert("RGB")
                im.thumbnail((w, h), Image.LANCZOS)
            im = im.convert("RGBA")
            im.putalpha(_mask(im.size, px(12)))
            return im

        def done(im):
            if not self._alive or want != self._want:
                return
            if im is None:
                self.preview.config(image="", text="Cannot open this picture", fg=MUTED, font=(FONT, 12))
                return
            self._preview_img = _remember(key, ImageTk.PhotoImage(im))
            self.preview.config(image=self._preview_img, text="")
            self._prefetch()
        LOADER.submit(work, done, lambda: 0 if self._alive and want == self._want else None)

    def _prefetch(self):
        """Create the screen-size copies of the next/previous pictures so that clicking on is instant."""
        n = len(self.images)
        size = 1600 if max(self.stage.winfo_width(), self.stage.winfo_height()) <= 1600 else 2400
        for off in (1, -1, 2):
            if n > abs(off):
                p = self.images[(self.index + off) % n]
                LOADER.submit(lambda p=p: core.cached_thumb(p, size, "fit", 88) and None, lambda _r: None,
                              lambda: 500 + off if self._alive else None)


class ImageFinder(tk.Toplevel):
    """Finds pictures for an artist's models that have none, via their website / Cults3D page."""

    def __init__(self, app, key):
        super().__init__(app)
        self.app, self.key = app, key
        self.art = app.artists[key]
        # only models whose folder has no image files at all are searched online
        self.missing = [d for d in self.art["designs"] if needs_pictures(d)]
        self.rows, self.busy, self.api_count = [], False, 0
        self.title(f"Find missing pictures – {self.art['name']}")
        self.configure(bg=BG)
        self.geometry(f"{px(960)}x{px(780)}")
        self.minsize(px(720), px(560))

        head = tk.Frame(self, bg=PANEL)
        head.pack(fill="x")
        hi = tk.Frame(head, bg=PANEL)
        hi.pack(fill="x", padx=px(20), pady=px(14))
        tk.Label(hi, text="Find missing pictures", bg=PANEL, fg=TEXT, font=(FONT, 14, "bold")).pack(anchor="w")
        tk.Label(hi, text=f"{self.art['name']}  ·  {len(self.missing)} model(s) whose folder has no pictures at all. "
                          "Paste the artist's shop page below.", bg=PANEL, fg=MUTED, font=(FONT, 9)).pack(anchor="w")
        tk.Frame(self, bg=BORDER, height=1).pack(fill="x")

        links = load_config().get("links", {}).get(key, {})
        form = tk.Frame(self, bg=BG)
        form.pack(fill="x", padx=px(20), pady=px(14))
        self.gum, self.cults = tk.StringVar(value=links.get("website") or links.get("gumroad", "")), tk.StringVar(value=links.get("cults", ""))
        for r, (label, var, hint) in enumerate((("Website", self.gum, "https://www.artist-shop.com/shop  (any shop or portfolio page)"),
                                               ("Cults3D", self.cults, "https://cults3d.com/en/users/ArtistName"))):
            tk.Label(form, text=label, bg=BG, fg=TEXT, font=(FONT, 10, "bold"), width=9, anchor="w").grid(
                row=r, column=0, pady=px(4))
            ttk.Entry(form, textvariable=var, style="Dark.TEntry").grid(row=r, column=1, sticky="ew", pady=px(4))
            tk.Label(form, text=hint, bg=BG, fg=MUTED, font=(FONT, 8)).grid(row=r, column=2, padx=px(10))
        form.columnconfigure(1, weight=1)
        self.btn_search = ttk.Button(form, text="Search", style="Accent.TButton", command=self.search)
        self.btn_search.grid(row=0, column=3, rowspan=2, padx=(px(6), 0), sticky="ns")

        nick0, key0 = get_cults_creds()
        self.api_nick, self.api_key = tk.StringVar(value=nick0), tk.StringVar(value=key0)
        box = tk.Frame(self, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        box.pack(fill="x", padx=px(20), pady=(0, px(8)))
        bi = tk.Frame(box, bg=CARD)
        bi.pack(fill="x", padx=px(12), pady=px(10))
        tk.Label(bi, text="Cults3D API (recommended)", bg=CARD, fg=TEXT, font=(FONT, 10, "bold")).grid(
            row=0, column=0, columnspan=5, sticky="w")
        tk.Label(bi, text="Your nick", bg=CARD, fg=MUTED, font=(FONT, 9)).grid(row=1, column=0, sticky="w", pady=px(4))
        ttk.Entry(bi, textvariable=self.api_nick, style="Dark.TEntry", width=18).grid(row=1, column=1, padx=px(8))
        tk.Label(bi, text="API key", bg=CARD, fg=MUTED, font=(FONT, 9)).grid(row=1, column=2, sticky="w")
        ttk.Entry(bi, textvariable=self.api_key, style="Dark.TEntry", show="•", width=30).grid(row=1, column=3, padx=px(8))
        self.btn_test = ttk.Button(bi, text="Test login", style="Ghost.TButton", command=self.test_login)
        self.btn_test.grid(row=1, column=4)
        where = ("Windows Credential Manager" if keyring_available()
                 else "your user profile folder (install the 'keyring' package to use Credential Manager instead)")
        tk.Label(bi, text=f"Your Cults3D nick and an API key from cults3d.com/en/api/keys. Saved in {where}. "
                          "Used instead of scraping the website.", bg=CARD, fg=MUTED, font=(FONT, 8),
                 wraplength=px(820), justify="left").grid(row=2, column=0, columnspan=5, sticky="w")

        self.info = tk.Label(self, text="", bg=BG, fg=MUTED, font=(FONT, 9), anchor="w")
        self.info.pack(fill="x", padx=px(20))

        foot = tk.Frame(self, bg=PANEL)
        foot.pack(side="bottom", fill="x")
        fi = tk.Frame(foot, bg=PANEL)
        fi.pack(fill="x", padx=px(20), pady=px(12))
        self.btn_dl = ttk.Button(fi, text="Download selected", style="Accent.TButton", command=self.download)
        self.btn_dl.pack(side="right")
        self.btn_dl.state(["disabled"])
        ttk.Button(fi, text="Close", style="Ghost.TButton", command=self.destroy).pack(side="right", padx=px(8))
        self.note = tk.Label(fi, text="Saved to <artist folder>/<model>/Renders/. Pictures belong to their artists - for your own library only.",
                             bg=PANEL, fg=MUTED, font=(FONT, 8))
        self.note.pack(side="left")

        mid = tk.Frame(self, bg=BG)
        mid.pack(fill="both", expand=True, pady=(px(8), 0))
        sb = ttk.Scrollbar(mid, style="Dark.Vertical.TScrollbar")
        sb.pack(side="right", fill="y")
        self.sc = tk.Canvas(mid, bg=BG, highlightthickness=0, bd=0, yscrollcommand=sb.set)
        sb.config(command=self.sc.yview)
        self.sc.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.sc, bg=BG)
        win = self.sc.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.sc.configure(scrollregion=self.sc.bbox("all")))
        self.sc.bind("<Configure>", lambda e: self.sc.itemconfigure(win, width=e.width))
        bind_wheel(self, lambda e: self.sc.yview_scroll(wheel_units(e), "units"))
        dark_titlebar(self)

    def say(self, text):
        if self.winfo_exists():
            self.info.config(text=text)

    def _ui(self, fn, *args):
        try:
            self.app.post(fn, *args)
        except Exception:
            pass

    def test_login(self):
        nick, key = self.api_nick.get().strip(), self.api_key.get().strip()
        if not (nick and key):
            self.say("Enter your Cults3D nick and API key first.")
            return
        self.btn_test.state(["disabled"])
        self.say("Testing the Cults3D login…")

        def work():
            try:
                who = CultsApi(nick, key).whoami()
                save_cults_creds(nick, key)
                self._ui(self.say, f"Cults3D API: connected as “{who}”. Login saved.")
            except Exception as e:
                self._ui(self.say, f"Cults3D API: {e}")
            self._ui(self.btn_test.state, ["!disabled"])

        threading.Thread(target=work, daemon=True).start()

    # -- step 1: read the shop pages and match models
    def search(self):
        if self.busy:
            return
        g, c = self.gum.get().strip(), self.cults.get().strip()
        if not (g or c):
            self.say("Paste the artist's website and/or Cults3D page link first.")
            return
        cfg = load_config()
        cfg.setdefault("links", {})[self.key] = {"website": g, "cults": c}
        save_config(links=cfg["links"])
        save_cults_creds(self.api_nick.get().strip(), self.api_key.get().strip())
        self.busy = True
        self.btn_search.state(["disabled"])
        self.btn_dl.state(["disabled"])
        for w in self.inner.winfo_children():
            w.destroy()
        self.rows = []
        threading.Thread(target=self._search_work, args=(g, c), daemon=True).start()

    def _search_work(self, g, c):
        products, errors = [], []
        self.api_count = 0
        if g:
            self._ui(self.say, "Reading the website…")
            try:
                products += website_products(g, lambda n: self._ui(self.say, f"Reading the website, page {n}…" if n else "Reading the site map…"))
            except FetchError as e:
                errors.append(f"Website: {e}")
        if c:
            got_api = False
            nick, key, artist_nick = self.api_nick.get().strip(), self.api_key.get().strip(), cults_nick(c)
            if nick and key and artist_nick:
                try:
                    self._ui(self.say, "Asking the Cults3D API…")
                    prods = cults_api_products(CultsApi(nick, key), artist_nick,
                                               lambda n: self._ui(self.say, f"Cults3D API: reading creations, page {n}…"))
                    if prods:
                        products += prods
                        got_api = True
                        self.api_count = len(prods)
                    else:
                        errors.append(f"Cults3D API: no creations found for “{artist_nick}”")
                except FetchError as e:
                    errors.append(f"Cults3D API: {e}")
            if not got_api:
                try:
                    products += cults_products(normalize_cults(c), lambda n: self._ui(self.say, f"Reading Cults3D page {n}…"))
                except FetchError as e:
                    errors.append(f"Cults3D: {e}")
        results = match_products(self.missing, products)
        self._ui(self._show_results, results, len(products), errors)

    def _show_results(self, results, n_products, errors):
        if not self.winfo_exists():
            return
        self.busy = False
        self.btn_search.state(["!disabled"])
        msg = f"Found {n_products} product(s) on the shop page(s)" + (
            f" ({self.api_count} via the Cults3D API)" if self.api_count else "") + ". Check the matches, then download."
        if errors:
            msg = "  |  ".join(errors) + ("   (you can still save pictures manually via 'Search online')" if not n_products else "")
        self.say(msg)
        for d, prod, score in results:
            self.rows.append(self._row(d, prod, score))
        if any(r["product"] for r in self.rows):
            self.btn_dl.state(["!disabled"])

    def _row(self, d, prod, score):
        f = tk.Frame(self.inner, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        f.pack(fill="x", padx=px(20), pady=px(5))
        var = tk.BooleanVar(value=bool(prod) and score >= 0.55)
        if prod:
            tk.Checkbutton(f, variable=var, bg=CARD, activebackground=CARD, fg=ACCENT_HOVER,
                           activeforeground=ACCENT_HOVER, selectcolor=CARD_HOVER, bd=0, highlightthickness=0).pack(side="left", padx=(px(10), 0))
        txt = tk.Frame(f, bg=CARD)
        txt.pack(side="left", fill="x", expand=True, padx=px(10), pady=px(8))
        tk.Label(txt, text=d["name"], bg=CARD, fg=TEXT, font=(FONT, 10, "bold"), anchor="w").pack(anchor="w")
        status = tk.Label(txt, bg=CARD, fg=MUTED, font=(FONT, 9), anchor="w")
        status.pack(anchor="w")
        if prod:
            status.config(text=f"→ {prod['title']}   ·   {prod['source']}   ·   {int(score * 100)}% match")
            ttk.Button(f, text="View page", style="Ghost.TButton",
                       command=lambda u=prod["url"]: webbrowser.open(u)).pack(side="right", padx=px(10))
        else:
            status.config(text="No match found on the shop page(s)")
            q = urllib.parse.quote(f"{self.art['name']} {d['name']}")
            ttk.Button(f, text="Search online", style="Ghost.TButton",
                       command=lambda q=q: webbrowser.open(f"https://cults3d.com/en/search?q={q}")).pack(
                side="right", padx=px(10))
        return {"design": d, "product": prod, "var": var, "status": status}

    # -- step 2: download the ticked ones
    def download(self):
        todo = [r for r in self.rows if r["product"] and r["var"].get()]
        if self.busy or not todo:
            self.say("Tick at least one match to download.")
            return
        self.busy = True
        self.btn_dl.state(["disabled"])
        self.btn_search.state(["disabled"])
        threading.Thread(target=self._download_work, args=(todo,), daemon=True).start()

    def _download_work(self, todo):
        total = 0
        for i, r in enumerate(todo, 1):
            self._ui(self.say, f"Downloading {i} of {len(todo)}: {r['design']['name']}…")
            self._ui(r["status"].config, {"text": "Downloading…", "fg": ACCENT_HOVER})
            try:
                n = download_pictures(r["product"], r["design"])
                total += n
                self._ui(r["status"].config, {"text": f"Saved {n} picture(s)" if n else "No usable pictures found on that page",
                                              "fg": "#5fd18b" if n else "#e0a050"})
            except Exception as e:
                self._ui(r["status"].config, {"text": f"Failed: {e}", "fg": "#e06060"})
        self._ui(self._download_done, total)

    def _download_done(self, total):
        self.busy = False
        if not self.winfo_exists():
            return
        self.btn_search.state(["!disabled"])
        self.say(f"Done - {total} picture(s) saved. Refreshing this artist…" if total else "No pictures were saved.")
        if total:
            self.app.rescan_artist(self.key)


class App(tk.Tk):
    def __init__(self):
        super().__init__(className="3DPrintLibrary")  # WM_CLASS on Linux (taskbar grouping / .desktop file)
        global SCALE
        SCALE = max(1.0, self.winfo_fpixels("1i") / 96.0)
        pick_font(self)
        # Worker threads never touch Tk directly (not safe on Linux / macOS): they post work to this queue,
        # which the main thread empties every 30 ms.
        self._uiq = queue.Queue()
        self._drain_ui()
        self.title("3D Print Library")
        set_window_icon(self)
        self.geometry(f"{px(1280)}x{px(800)}")
        self.minsize(px(900), px(560))
        self.configure(bg=BG)

        self.artists = {}
        self.root_dir = None
        self.cards = []
        self.current = None
        self.scanning = False
        self.scanned_at = None
        self._load_token = 0
        self._tree_token = 0
        self._resize_job = None
        self.IW, self.IH = px(212), px(160)
        _ui_post[0] = self.post
        self._view_job, self._view_mid = None, 0

        self._style()
        self._build_ui()
        dark_titlebar(self)
        self.show_artist(None)
        # Do NOT scan on start: reuse the results of the last scan if there is one.
        cache = load_cache()
        if cache:
            self.root_dir = cache["folder"]
            self.artists = cache["artists"]
            self.scanned_at = cache.get("scanned_at")
            self.refresh_tree()
        else:
            last = load_config().get("folder")
            self.root_dir = last if last and os.path.isdir(last) else None
        self.update_status()

    def post(self, fn, *args):
        """Run fn(*args) on the main (Tk) thread. Safe to call from any thread."""
        self._uiq.put((fn, args))

    def _drain_ui(self):
        end = time.perf_counter() + 0.012  # never hold the UI for more than ~12 ms per round
        try:
            while time.perf_counter() < end:
                fn, args = self._uiq.get_nowait()
                try:
                    fn(*args)
                except Exception as e:  # a failing callback must not stop the loop
                    print("UI callback failed:", e, file=sys.stderr)
        except queue.Empty:
            pass
        self.after(8 if not self._uiq.empty() else 30, self._drain_ui)

    # -- styling
    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=TEXT, font=(FONT, 10))

        s.configure("Accent.TButton", background=ACCENT, foreground="white", borderwidth=0,
                    focusthickness=0, focuscolor=ACCENT, padding=(px(16), px(8)), font=(FONT, 10, "bold"))
        s.map("Accent.TButton", background=[("disabled", "#2f2b52"), ("active", ACCENT_HOVER)],
              foreground=[("disabled", "#7d79a5")])
        s.configure("Ghost.TButton", background=CARD, foreground=TEXT, bordercolor=BORDER, lightcolor=CARD,
                    darkcolor=CARD, focusthickness=0, focuscolor=CARD, padding=(px(14), px(8)))
        s.map("Ghost.TButton", background=[("disabled", PANEL), ("active", CARD_HOVER)],
              foreground=[("disabled", MUTED)])

        s.configure("Dark.TEntry", fieldbackground=CARD, foreground=TEXT, insertcolor=TEXT, bordercolor=BORDER,
                    lightcolor=BORDER, darkcolor=BORDER, padding=(px(10), px(7)))
        s.map("Dark.TEntry", bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)],
              darkcolor=[("focus", ACCENT)])

        s.configure("Artists.Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                    borderwidth=0, rowheight=px(58), font=(FONT, 11))
        s.map("Artists.Treeview", background=[("selected", SELECT)], foreground=[("selected", "white")])
        s.layout("Artists.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])

        s.layout("Dark.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {
            "sticky": "ns", "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        s.configure("Dark.Vertical.TScrollbar", troughcolor=BG, background="#2c3240", bordercolor=BG,
                    lightcolor="#2c3240", darkcolor="#2c3240", arrowsize=px(10), gripcount=0)
        s.map("Dark.Vertical.TScrollbar", background=[("active", "#3b4254")], lightcolor=[("active", "#3b4254")],
              darkcolor=[("active", "#3b4254")])

        s.configure("Accent.Horizontal.TProgressbar", troughcolor=CARD, background=ACCENT, bordercolor=CARD,
                    lightcolor=ACCENT, darkcolor=ACCENT, thickness=px(8))

    # -- layout
    def _build_ui(self):
        bar = tk.Frame(self, bg=PANEL)
        bar.pack(fill="x")
        inner = tk.Frame(bar, bg=PANEL)
        inner.pack(fill="x", padx=px(20), pady=px(14))
        tk.Label(inner, text="◆", bg=PANEL, fg=ACCENT, font=(FONT, 16)).pack(side="left")
        tk.Label(inner, text=" 3D Print Library", bg=PANEL, fg=TEXT, font=(FONT, 14, "bold")).pack(side="left")
        self.status = tk.Label(inner, text="", bg=PANEL, fg=MUTED, font=(FONT, 9))
        self.status.pack(side="left", padx=px(20))

        self.btn_rescan = ttk.Button(inner, text="Scan folder", style="Ghost.TButton",
                                     command=lambda: self.root_dir and self.start_scan(self.root_dir))
        self.btn_rescan.pack(side="right")
        self.btn_choose = ttk.Button(inner, text="Choose folder…", style="Accent.TButton", command=self.choose_folder)
        self.btn_choose.pack(side="right", padx=px(8))
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *_: self.refresh_tree())
        ttk.Entry(inner, textvariable=self.search, style="Dark.TEntry", width=26).pack(side="right", padx=px(8))
        tk.Label(inner, text="Search", bg=PANEL, fg=MUTED, font=(FONT, 9)).pack(side="right")
        tk.Frame(self, bg=BORDER, height=1).pack(fill="x")

        # progress row (only visible while scanning)
        self.prog_frame = tk.Frame(self, bg=BG)
        row = tk.Frame(self.prog_frame, bg=BG)
        row.pack(fill="x", padx=px(20), pady=(px(12), px(4)))
        self.prog_label = tk.Label(row, text="", bg=BG, fg=MUTED, font=(FONT, 9), anchor="w")
        self.prog_label.pack(side="left", fill="x", expand=True)
        self.prog_pct = tk.Label(row, text="0%", bg=BG, fg=TEXT, font=(FONT, 11, "bold"), width=5, anchor="e")
        self.prog_pct.pack(side="right")
        self.prog_bar = ttk.Progressbar(self.prog_frame, style="Accent.Horizontal.TProgressbar",
                                        mode="determinate", maximum=100)
        self.prog_bar.pack(fill="x", padx=px(20), pady=(0, px(10)))

        self.body = tk.Frame(self, bg=BG)
        self.body.pack(fill="both", expand=True)

        # left: artists
        left = tk.Frame(self.body, bg=PANEL, width=px(310))
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        tk.Label(left, text="ARTISTS", bg=PANEL, fg=MUTED, font=(FONT, 9, "bold"), anchor="w").pack(
            fill="x", padx=px(20), pady=(px(16), px(8)))
        lw = tk.Frame(left, bg=PANEL)
        lw.pack(fill="both", expand=True, padx=(px(8), 0))
        self.tree = ttk.Treeview(lw, show="tree", style="Artists.Treeview", selectmode="browse")
        sb = ttk.Scrollbar(lw, command=self.tree.yview, style="Dark.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        tk.Frame(self.body, bg=BORDER, width=1).pack(side="left", fill="y")

        # right: header + design grid
        right = tk.Frame(self.body, bg=BG)
        right.pack(side="left", fill="both", expand=True)
        self.header = tk.Frame(right, bg=BG)
        self.header.pack(fill="x", padx=px(28), pady=(px(22), px(8)))
        self.hdr_img = tk.Label(self.header, bg=BG)
        self.hdr_img.pack(side="left")
        txt = tk.Frame(self.header, bg=BG)
        txt.pack(side="left", padx=px(18))
        self.hdr_name = tk.Label(txt, text="", bg=BG, fg=TEXT, font=(FONT, 22, "bold"), anchor="w")
        self.hdr_name.pack(anchor="w")
        self.hdr_sub = tk.Label(txt, text="", bg=BG, fg=MUTED, font=(FONT, 10), anchor="w")
        self.hdr_sub.pack(anchor="w")
        actions = tk.Frame(txt, bg=BG)  # buttons on their own row so a long subtitle never squeezes them
        actions.pack(anchor="w", pady=(px(10), 0))
        self.hdr_btn = ttk.Button(actions, text="Open artist folder", style="Ghost.TButton")
        self.hdr_rescan = ttk.Button(actions, text="Rescan artist", style="Ghost.TButton")
        self.hdr_find = ttk.Button(actions, text="Find missing pictures", style="Accent.TButton")

        wrap = tk.Frame(right, bg=BG)
        wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(wrap, highlightthickness=0, bg=BG, bd=0)
        vs = ttk.Scrollbar(wrap, command=self.canvas.yview, style="Dark.Vertical.TScrollbar")
        self.vscroll = vs
        self.canvas.configure(yscrollcommand=self._on_yview)
        vs.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.grid_frame = tk.Frame(self.canvas, bg=BG)
        self.win = self.canvas.create_window((px(18), 0), window=self.grid_frame, anchor="nw")
        self.canvas.bind("<Configure>", self.on_resize)
        self.grid_frame.bind("<Configure>", lambda e: self.canvas.configure(
            scrollregion=(0, 0, self.grid_frame.winfo_reqwidth() + px(18), self.grid_frame.winfo_reqheight())))
        bind_wheel_all(self, self.on_wheel)

    def on_wheel(self, e):
        if e.widget.winfo_toplevel() is self:
            self.canvas.yview_scroll(wheel_units(e), "units")

    # -- scanning
    def choose_folder(self):
        d = filedialog.askdirectory(title="Select the folder with your designs")
        if d:
            self.start_scan(d)

    def start_scan(self, folder):
        if self.scanning:
            return
        self.scanning = True
        self._prev_scan = self.artists if folder == self.root_dir else None  # baseline for "recently added"
        self.root_dir = folder
        self.btn_choose.state(["disabled"])
        self.btn_rescan.state(["disabled"])
        self.update_progress(0, 1, "Starting…")
        self.prog_frame.pack(fill="x", before=self.body)
        self.status.config(text=f"Scanning {folder}")
        save_config(folder=folder)

        on_progress = self._progress_cb()

        def work():
            try:
                result = scan_library(folder, on_progress)
                self.post(self.scan_done, result)
            except Exception as e:
                msg = str(e)
                self.post(self.scan_failed, msg)

        threading.Thread(target=work, daemon=True).start()

    def _progress_cb(self):
        last = [0.0]

        def on_progress(done, total, label):
            now = time.monotonic()
            if now - last[0] >= 0.05 or done >= total:  # throttle UI updates
                last[0] = now
                self.post(self.update_progress, done, total, label)
        return on_progress

    def update_status(self):
        if self.artists:
            total = sum(len(a["designs"]) for a in self.artists.values())
            when = (time.strftime("%d %b %Y, %H:%M", time.localtime(self.scanned_at))
                    if self.scanned_at else "unknown")
            txt = f"{len(self.artists)} artists  ·  {total} designs  ·  last scanned {when}"
            if self.root_dir and not os.path.isdir(self.root_dir):
                txt += "  ·  folder not found (drive disconnected?)"
        elif self.root_dir:
            txt = f"No scan yet  ·  press “Scan folder” to scan {self.root_dir}"
        else:
            txt = "No scan yet  ·  choose the folder that contains your artists' designs"
        self.status.config(text=txt)
        self.btn_rescan.config(text="Rescan all" if self.artists else "Scan folder")
        self.btn_rescan.state(["!disabled"] if (self.root_dir and not self.scanning) else ["disabled"])

    def update_progress(self, done, total, label):
        pct = int(done * 100 / max(1, total))
        self.prog_bar["value"] = pct
        self.prog_pct.config(text=f"{pct}%")
        self.prog_label.config(text=f"Scanning: {label}    ({done} of {total} items)")

    def finish_scan(self):
        self.scanning = False
        self.prog_frame.pack_forget()
        self.btn_choose.state(["!disabled"])
        self.hdr_rescan.state(["!disabled"])
        self.update_status()

    def scan_failed(self, msg):
        self.finish_scan()
        self.status.config(text="Scan failed  ·  showing the previous results")
        messagebox.showerror("Scan failed", msg)

    def scan_done(self, artists):
        mark_new(getattr(self, "_prev_scan", None), artists)
        self._prev_scan = None
        self.artists = artists
        self.scanned_at = time.time()
        save_cache(self.root_dir, artists)
        self.finish_scan()
        keep, self.current = self.current, None
        self.refresh_tree()
        kids = self.tree.get_children()
        if keep and self.tree.exists(keep):
            self.tree.selection_set(keep)
        elif kids:
            self.tree.selection_set(kids[0])

    def rescan_artist(self, key):
        """Rescan only one artist and update the saved results."""
        if self.scanning or key not in self.artists:
            return
        art = self.artists[key]
        self.scanning = True
        self.btn_choose.state(["disabled"])
        self.btn_rescan.state(["disabled"])
        self.hdr_rescan.state(["disabled"])
        self.update_progress(0, 1, "Starting…")
        self.prog_frame.pack(fill="x", before=self.body)
        self.status.config(text=f"Rescanning {art['name']}")
        on_progress = self._progress_cb()

        def work():
            try:
                new = scan_artist(art["name"], art["paths"], on_progress)
                self.post(self.artist_done, key, new)
            except Exception as e:
                msg = str(e)
                self.post(self.scan_failed, msg)

        threading.Thread(target=work, daemon=True).start()

    def artist_done(self, key, new):
        mark_new_artist(self.artists.get(key), new)
        if new is None:  # folder deleted or no designs left
            self.artists.pop(key, None)
        else:
            self.artists[key] = new
        save_cache(self.root_dir, self.artists)
        self.finish_scan()
        self.current = None
        self.refresh_tree()
        kids = self.tree.get_children()
        if new is not None and self.tree.exists(key):
            self.tree.selection_set(key)
        elif kids:
            self.tree.selection_set(kids[0])

    # -- artist list
    def matches(self, art):
        q = self.search.get().strip().lower()
        if not q or q in art["name"].lower():
            return art["designs"]
        return [d for d in art["designs"] if q in d["name"].lower()]

    def refresh_tree(self):
        sel = self.current
        self._tree_token += 1
        self.tree.delete(*self.tree.get_children())
        size = (px(40), px(40))
        for key in sorted(self.artists, key=lambda k: sort_key(self.artists[k]["name"])):
            art = self.artists[key]
            designs = self.matches(art)
            if not designs:
                continue
            lbl, logo = initials(art["name"]), art.get("avatar_logo", False)
            img = photo(None, size, True, lbl)  # initials at once, the real picture follows in the background
            if art["avatar"]:
                cached = _cache.get((art["avatar"], size, True, lbl, logo))
                if cached is not None:
                    img = cached
                else:
                    self._tree_avatar(key, art["avatar"], size, lbl, logo)
            self.tree.insert("", "end", iid=key, image=img, text=f"   {art['name']}   ·  {len(designs)}"
                             + (f"   ●{len(recent_designs(art))} new" if recent_designs(art) else ""))
        if sel and self.tree.exists(sel):
            self.tree.selection_set(sel)
        elif self.tree.get_children():
            self.tree.selection_set(self.tree.get_children()[0])
        else:
            self.show_artist(None)

    def _tree_avatar(self, key, path, size, lbl, logo):
        token = self._tree_token

        def apply(img):
            try:
                if token == self._tree_token and self.tree.exists(key):
                    self.tree.item(key, image=img)
            except tk.TclError:
                pass
        photo_async(path, size, True, lbl, logo, apply, lambda: 0 if token == self._tree_token else None)

    def on_select(self, _e):
        sel = self.tree.selection()
        if sel and sel[0] != self.current:
            self.show_artist(sel[0])

    # -- designs grid
    def clear_cards(self):
        for c in self.cards:
            c.destroy()
        self.cards = []

    def show_artist(self, key):
        self.current = key
        self._load_token += 1
        self.clear_cards()
        if not key:
            self.hdr_img.config(image="")
            self.hdr_name.config(text="")
            self.hdr_sub.config(text="")
            for b in (self.hdr_btn, self.hdr_rescan, self.hdr_find):
                b.pack_forget()
            msg = ("No scan yet - choose a folder to get started" if not (self.artists or self.root_dir)
                   else "Press “Scan folder” to scan your library" if not self.artists
                   else "No artists or designs match your search")
            lab = tk.Label(self.grid_frame, text=msg, bg=BG, fg=MUTED, font=(FONT, 13))
            lab.grid(row=0, column=0, padx=px(30), pady=px(80))
            self.cards.append(lab)
            return

        art = self.artists[key]
        designs = self.matches(art)
        hs, hl = (px(88), px(88)), initials(art["name"])
        self.hdr_img.config(image=photo(None, hs, True, hl))
        if art["avatar"]:
            tok = self._load_token

            def set_hdr(img):
                if tok == self._load_token:
                    self.hdr_img.config(image=img)
            photo_async(art["avatar"], hs, True, hl, art.get("avatar_logo", False), set_hdr,
                        lambda: 0 if tok == self._load_token else None)
        self.hdr_name.config(text=art["name"])
        missing = sum(1 for d in art["designs"] if needs_pictures(d))
        sub = f"{len(designs)} design{'s' if len(designs) != 1 else ''}   ·   click a design to see all its pictures"
        if missing:
            sub += f"   ·   {missing} without pictures"
        if art.get("scanned_at"):
            sub += "   ·   scanned " + time.strftime("%d %b %H:%M", time.localtime(art["scanned_at"]))
        self.hdr_sub.config(text=sub)
        self.hdr_btn.config(command=lambda p=art["paths"][0]: open_path(p))
        for b in (self.hdr_btn, self.hdr_rescan, self.hdr_find):
            b.pack_forget()
        if missing:
            self.hdr_find.config(text=f"Find missing pictures ({missing})", command=lambda k=key: ImageFinder(self, k))
            self.hdr_find.pack(side="left", padx=(0, px(8)))
        self.hdr_rescan.config(command=lambda k=key: self.rescan_artist(k))
        self.hdr_rescan.state(["disabled"] if self.scanning else ["!disabled"])
        self.hdr_rescan.pack(side="left", padx=(0, px(8)))
        self.hdr_btn.pack(side="left")

        blank = photo(None, (self.IW, self.IH), False, "")
        recent = [d for d in recent_designs(art) if d in designs]
        if recent:
            self.cards.append(self.make_header("Recently added", f"{len(recent)} new since you last marked them as seen",
                                               "Mark as seen", lambda k=key: self.mark_seen_artist(k)))
            for d in recent:
                self.cards.append(self.make_card(d, blank, new=True))
            self.cards.append(self.make_header("All designs", str(len(designs))))
        for d in designs:
            self.cards.append(self.make_card(d, blank, new=bool(recent) and d in recent))
        self.layout_cards()
        self.canvas.yview_moveto(0)
        self.load_images()

    def make_header(self, title, sub="", button=None, command=None):
        f = tk.Frame(self.grid_frame, bg=BG)
        f.is_header = True
        tk.Label(f, text=title, bg=BG, fg=TEXT, font=(FONT, 13, "bold")).pack(side="left")
        tk.Label(f, text=sub, bg=BG, fg=MUTED, font=(FONT, 9)).pack(side="left", padx=(px(12), 0))
        if button:
            ttk.Button(f, text=button, style="Ghost.TButton", command=command).pack(side="right")
        return f

    def mark_seen_artist(self, key):
        art = self.artists.get(key)
        if art:
            mark_seen(art)
            save_cache(self.root_dir, self.artists)
            self.refresh_tree()
            if self.tree.exists(key):
                self.tree.selection_set(key)
            self.show_artist(key)

    def make_card(self, d, blank, new=False):
        card = tk.Frame(self.grid_frame, bg=CARD, highlightthickness=1,
                        highlightbackground=ACCENT if new else BORDER, cursor="hand2")
        img = tk.Label(card, bg=CARD, image=blank, bd=0)
        img.pack(padx=px(8), pady=(px(8), px(6)))
        if new:
            tk.Label(card, text=" NEW ", bg=ACCENT, fg="#ffffff", font=(FONT, 8, "bold")).place(x=px(14), y=px(14))
        name = tk.Label(card, text=d["name"], bg=CARD, fg=TEXT, font=(FONT, 10, "bold"), wraplength=self.IW - px(4),
                        justify="left", anchor="nw", height=2)
        name.pack(fill="x", padx=px(10))
        row = tk.Frame(card, bg=CARD)
        row.pack(fill="x", padx=px(10), pady=(px(2), px(10)))
        for t in d["types"][:3]:
            tk.Label(row, text=t, bg=CHIP_BG, fg=CHIP_FG, font=(FONT, 8, "bold"), padx=6, pady=1).pack(
                side="left", padx=(0, 4))
        meta = tk.Label(row, text=f"{d['files']} file{'s' if d['files'] != 1 else ''}", bg=CARD, fg=MUTED,
                        font=(FONT, 8))
        meta.pack(side="right")

        card.img_label, card.design, card.bgw, card.is_new = img, d, [card, img, name, row, meta], new
        card.img_state, card._y = 0, 0
        for w in walk(card):
            w.bind("<Enter>", lambda e, c=card: self.hover(c, True), add="+")
            w.bind("<Leave>", lambda e, c=card: self.on_leave(e, c), add="+")
            w.bind("<Button-1>", lambda e, dd=d: Gallery(self, dd), add="+")
        return card

    def hover(self, card, on):
        color = CARD_HOVER if on else CARD
        for w in card.bgw:
            w.configure(bg=color)
        card.configure(highlightbackground=ACCENT if on or getattr(card, "is_new", False) else BORDER)

    def on_leave(self, e, card):
        w = self.winfo_containing(e.x_root, e.y_root)
        while w is not None:
            if w == card:
                return
            w = w.master
        self.hover(card, False)

    def load_images(self):
        """Queue the card pictures. Cards on screen (and just below) come first, the rest follows in the background."""
        self._update_card_pos()
        size = (self.IW, self.IH)
        token = self._load_token
        for card in self.cards:
            d = getattr(card, "design", None)
            if d is None or card.img_state:
                continue
            card.img_state = 1

            def apply(img, c=card):
                try:
                    c.img_label.config(image=img)
                except tk.TclError:
                    pass

            def prio(c=card):
                if token != self._load_token:
                    return None
                return abs(c._y - self._view_mid)
            photo_async(d["image"], size, False, "" if d["image"] else "No preview", False, apply, prio)

    def _update_card_pos(self):
        """Remember where every card is (plain numbers, so worker threads can rank the jobs without touching Tk)."""
        self.update_idletasks()
        for c in self.cards:
            c._y = c.winfo_y() + c.winfo_height() // 2
        self._note_view()

    def _note_view(self):
        self._view_mid = self.canvas.canvasy(0) + self.canvas.winfo_height() / 2

    def _on_yview(self, a, b):
        self.vscroll.set(a, b)
        if self._view_job is None:
            self._view_job = self.after(40, self._view_moved)

    def _view_moved(self):
        self._view_job = None
        self._note_view()  # queued jobs re-rank themselves: whatever is near the new position loads next

    def layout_cards(self):
        width = max(self.canvas.winfo_width() - px(36), 1)
        cell = self.IW + px(18) + px(24)
        cols = max(1, width // cell)
        row = col = 0
        for card in self.cards:
            if getattr(card, "is_header", False):
                if col:
                    row, col = row + 1, 0
                card.grid(row=row, column=0, columnspan=cols, padx=px(12), pady=(px(10), px(2)), sticky="ew")
                row += 1
                continue
            card.grid(row=row, column=col, padx=px(12), pady=px(12), sticky="n")
            col += 1
            if col >= cols:
                row, col = row + 1, 0

    def _relayout(self):
        self.layout_cards()
        self._update_card_pos()

    def on_resize(self, e):
        self.canvas.itemconfigure(self.win, width=max(e.width - px(18), 1))
        if self._resize_job:
            self.after_cancel(self._resize_job)
        self._resize_job = self.after(120, self._relayout)


if __name__ == "__main__":
    if IS_WIN:
        try:  # show OUR icon in the taskbar instead of the Python icon
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("3DPrintLibrary.Desktop")
        except Exception:
            pass
        try:  # crisp text on high-DPI Windows screens
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    try:
        app = App()
    except tk.TclError as e:  # e.g. no display (SSH session / server)
        sys.exit(f"Cannot open a window: {e}\nOn a machine without a screen use the web version:  python3 design_server.py")
    app.mainloop()

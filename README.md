# 3D Print Library

Browse a folder of 3D-printable designs from many digital artists. Designs are grouped by artist and shown with pictures, in a dark desktop app for Windows and in any browser (for example an iPad).

## Features

- **Scan** a library folder once; results are saved, so reopening the app is instant. Rescan everything or a single artist.
- **Artists A-Z** with their picture (a file called `artist icon` in the artist folder), design cards with cover picture, file types and file counts, and search.
- **Gallery** with every picture of a model (swipe on touch screens).
- **Recently added** section per artist: models that appeared since the previous scan are listed at the top with a NEW badge until you press *Mark as seen*. The first scan never marks anything as new.
- **Find missing pictures** online only for models whose folder contains no image files at all, using the artist's own website (any shop or portfolio page, Gumroad pages also work), their Cults3D page or the Cults3D GraphQL API. Downloads go to `<Artist>/<Model>/Renders/`.
- **Web access**: the same library in Safari/Chrome on an iPad or phone over your home network (no login by default; an optional PIN can be switched on).
- Recognised model files: `.stl .3mf .obj .step .stp .gcode .amf .ply .scad .f3d .blend .lys .ctb .chitubox`

## Folder layout

```
Library/
  ArtistName/
    artist icon.png          <- artist picture (also .jpg/.webp/.ico)
    Dragon Bust/             <- one folder per design
      dragon.stl
      cover.jpg
      Renders/               <- pictures downloaded from the internet
    Loose Model.3mf          <- loose model files work too
    Loose Model.png          <- picture with the same name
```

## Install and run

Requires Python 3.10+ on Windows (tkinter is included) and:

```
pip install -r requirements.txt
python design_browser.py          # desktop app
python design_server.py           # web access (or double-click start_web.bat)
```

`design_server.py` prints an address such as `http://192.168.1.20:8765`. Open it on the iPad (same Wi-Fi) - there is no PIN. (Want one? start with `--pin 123456`.) The desktop app and the web server share the same saved scan.

Run `create_shortcuts.bat` once to put desktop shortcuts with the app icon on your desktop.

## Cults3D API

Create an API key at <https://cults3d.com/en/api/keys>. Use your Cults3D **nick** (not your e-mail) plus the key in the "Find missing pictures" window. The key is stored on your PC (Windows Credential Manager if `keyring` is installed) and is never sent to the browser.

## Build an .exe

```
pip install pyinstaller
pyinstaller --onefile --windowed --name "3D Print Library" --icon app_icon.ico --add-data "app_icon.ico;." design_browser.py
pyinstaller --onefile --name DesignServer --icon app_icon.ico --add-data "web_ui.html;." --add-data "app_icon.png;." design_server.py
```

## Files

| File | Purpose |
|---|---|
| `design_browser.py` | Desktop app (tkinter, dark UI) |
| `design_server.py` + `web_ui.html` | Web server and browser interface |
| `library_core.py` | Shared logic: scanning, saved results, online picture finder, Cults3D API |
| `app_icon.ico/.png`, `make_icon.py` | App icon and the script that draws it |
| `start_web.bat`, `create_shortcuts.*` | Windows helpers |

## Notes

Pictures downloaded from artists' shop pages belong to those artists; use them for your own library only. The web server is meant for a trusted home network. For access away from home, use a VPN such as Tailscale rather than exposing the port to the internet.

### Website search

Paste any page that lists the artist's models (their shop, store or portfolio page). The app reads Shopify and WooCommerce shops
through their product feeds, other sites through schema.org product data or by following the product links on the page (including
"next page" links, and the site map if the page itself shows nothing). Models are matched to products by their main (character)
name, and pictures come from the product page's own gallery (not from "related products"). Ecwid shops (common on WordPress sites, e.g. sanix3d.com) are supported: the full picture gallery of a product is read from Ecwid's storefront data. Sites that block automatic access or
build their pages only with JavaScript may not work - the finder then tells you so.

## Fast picture loading

Big renders are decoded **once**: the app and the web server keep small scaled-down JPEG copies in a cache folder
(`.design_browser_thumbs` next to the saved scan data; safe to delete - it is rebuilt on demand).

* **Desktop app (Windows and Linux):** pictures are loaded by background threads, the ones on screen first, so the
  window never freezes while scrolling or opening a model. Changing artist or opening the gallery shows pictures
  almost instantly after the first time; the gallery prepares the next pictures ahead of you.
* **Web / iPad:** the server builds the card and avatar thumbnails in the background after a scan or start, sends
  them with cache headers (a second visit loads from the iPad's own cache), and the gallery shows a 1600 px version
  (about 0.4 MB instead of 5 MB or more) with a blurred preview while it arrives. "Open original" still gives the
  full-size file.

## Desktop app on Linux

The desktop app (`design_browser.py`) runs on Linux as well as on Windows, with the same features.

```bash
sudo apt install python3-tk python3-venv       # Fedora: sudo dnf install python3-tkinter   Arch: sudo pacman -S tk
bash linux/install_desktop.sh                  # creates .venv, installs Pillow and adds "3D Print Library" to your applications menu
```

Start it from the applications menu, or with `bash linux/start_desktop.sh`. Settings and scan results are stored in your
home folder (`~/.design_browser*.json`), the same as on Windows.

On Linux the app picks a good installed font (Inter, Noto Sans, Ubuntu, DejaVu Sans ...), uses the PNG icon, scrolls with the
X11 mouse wheel, and does its background work through a thread-safe queue. "Open artist folder" uses `xdg-open`.
The desktop app needs a screen. On a server without one use the web version (next section).

## Hosting the web part on a Linux machine

Only `library_core.py`, `design_server.py`, `web_ui.html` (and Pillow) are needed - no tkinter, no desktop. Python 3.9+.

**Quick start**

```bash
sudo apt install python3 python3-venv          # Debian / Ubuntu (other distros: the same packages)
bash linux/install_linux.sh --no-service       # creates .venv and installs Pillow
bash linux/start_web.sh --folder /srv/3d-library --pin 123456
```

Then open `http://<ip-of-the-linux-machine>:8765` on the iPad / any browser - no login is needed (use `--pin` if you want one).

**Run it as a service that starts at boot (systemd)**

```bash
sudo bash linux/install_linux.sh /srv/3d-library      # system service, runs as the user who ran sudo
bash linux/install_linux.sh /srv/3d-library --user              # or a user service, no root
journalctl -u 3d-print-library -f                                # log (use --user for the user service)
```

The service user needs **write access** to the library folder: downloaded pictures are saved to `<Artist>/<Model>/Renders/`.
Settings, scan results and thumbnails go to `/var/lib/3d-print-library` (system service) or your home folder.

**Docker**

```bash
# edit docker-compose.yml: the library path, and optionally `user:`
docker compose up -d --build
```

**Settings** (command-line option or environment variable): `--folder` / `LIBRARY_FOLDER`, `--pin` / `LIBRARY_PIN`,
`--port` / `LIBRARY_PORT`, `--host` / `LIBRARY_HOST`, `DESIGN_BROWSER_HOME` (where settings and cache are kept).

**Notes**

- "Show on PC" is hidden automatically on a machine without a screen.
- **There is no login by default**: anyone on your network can open and change the library (including "Show on PC" and the finder). Only use it on a network you trust, or use a VPN / `--pin 123456`. Traffic is not encrypted on plain HTTP. For access from outside your home network use a VPN (WireGuard / Tailscale),
  or put a reverse proxy with HTTPS in front (Caddy, nginx) and start the server with `--host 127.0.0.1 --secure-cookie`.
- Open the port if a firewall is active, e.g. `sudo ufw allow 8765/tcp`.
- A library folder on a NAS works when it is mounted on the Linux machine (NFS / SMB). Folder names are case-sensitive on Linux.
- Scan results saved on Windows are not reused on Linux - press **Scan folder** once.

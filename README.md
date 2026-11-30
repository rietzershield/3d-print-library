# 3D Print Library

Browse a folder of 3D-printable designs from many digital artists. Designs are grouped by artist and shown with pictures, in a dark desktop app for Windows and in any browser (for example an iPad).

## Features

- **Scan** a library folder once; results are saved, so reopening the app is instant. Rescan everything or a single artist.
- **Artists A-Z** with their picture (a file called `artist icon` in the artist folder), design cards with cover picture, file types and file counts, and search.
- **Gallery** with every picture of a model (swipe on touch screens).
- **Recently added** section per artist: models that appeared since the previous scan are listed at the top with a NEW badge until you press *Mark as seen*. The first scan never marks anything as new.
- **Rescan pictures online** also checks models that already have pictures and only adds new ones.
- **Find missing pictures** for models without any, using the artist's Gumroad page, Cults3D page or the Cults3D GraphQL API. Downloads go to `<Artist>/<Model>/Renders/`.
- **Web access**: the same library in Safari/Chrome on an iPad or phone over your home network (PIN protected).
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

`design_server.py` prints an address such as `http://192.168.1.20:8765` and a PIN. Open the address on the iPad (same Wi-Fi) and enter the PIN once. The desktop app and the web server share the same saved scan.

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

#!/usr/bin/env python3
"""Package the Linux build as a .deb, for Ubuntu, Debian and Mint.

    pyinstaller hamdash.spec              # -> dist/hamdash
    python tools/make_deb.py              # -> dist/hamdash_X.Y.Z_amd64.deb
    python tools/make_deb.py --version 1.7.0.1 --dist some/other/build

The same build folder as the Linux zip, laid out the way a Debian package
puts a program on a system - the shape SDRoxide's .deb has, which is what
the operator installs their other radio software as:

    /opt/hamdash/                     the PyInstaller build, as it is
    /usr/bin/hamdash                  a two-line script that runs it
    /usr/share/applications/hamdash.desktop
    /usr/share/icons/hicolor/NxN/apps/hamdash.png
    /usr/share/doc/hamdash/copyright

* **/usr/bin/hamdash is a script, not a symlink.** Every card is the app
  re-running itself (invariant 6), so `sys.executable` has to be the real
  binary inside its own folder; a symlink in /usr/bin would leave that to
  how PyInstaller resolves one.
* **No maintainer scripts.** The menu and the icon cache are refreshed by
  dpkg's own triggers (desktop-file-utils, hicolor-icon-theme), an upgrade
  removes files the new version no longer has - the thing the Windows
  installer needed `[InstallDelete]` for - and the settings are in
  ~/.config/hamdash, which no package touches. Removing the package leaves
  them, as uninstalling on Windows does.
* **Depends on the system's WebKitGTK, GTK and PortAudio.** The bundle
  carries none of the GTK stack (hamdash.spec says why: a 24.04 GTK under
  26.10's WebKit never opened a window), so the system supplies all of it,
  and girepository for the bundled PyGObject. libc 2.39 is Ubuntu 24.04,
  the build machine.
* **StartupWMClass is "Hamdash", capitalised, and that was measured.**
  pywebview's GTK backend names nothing, so GTK takes the program's name:
  the board's window reads WM_CLASS "hamdash", "Hamdash" (xprop on Xvfb,
  the packaged build). Desktops match StartupWMClass against the class -
  the second, capitalised one - so "hamdash" here was the guess and
  "Hamdash" is the fact. The instance matches the menu file's own name,
  which some desktops use instead, and Wayland's app id is the same.

Needs numpy (for the icons, drawn by tools/make_icon.py) and dpkg-deb.
`tests/test_deb.py`; CI installs, runs, upgrades and removes it.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

PACKAGE = "hamdash"
ARCH = "amd64"
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256, 512)
DEPENDS = ("libc6 (>= 2.39), gir1.2-webkit2-4.1, gir1.2-gtk-3.0, "
           "libgirepository-1.0-1, libportaudio2")
SUGGESTS = "flrig, libhamlib-utils, wsjtx"
MAINTAINER = "Wizzardsl <119893508+wizzardsl@users.noreply.github.com>"
HOMEPAGE = "https://github.com/wizzardsl/hamdash"

LAUNCHER = """#!/bin/sh
# hamdash, installed in /opt/hamdash by its .deb. See tools/make_deb.py.
exec /opt/hamdash/hamdash "$@"
"""

DESKTOP = """[Desktop Entry]
Type=Application
Version=1.1
Name=hamdash
GenericName=Ham Radio Dashboard
Comment=Your radio, log, spots, maps and decoders on one board
Exec=hamdash
Icon=hamdash
Terminal=false
Categories=Network;HamRadio;
Keywords=ham;amateur;radio;rig;logbook;FT8;WSPR;CW;RTTY;PSK;spots;dashboard;
StartupWMClass=Hamdash
StartupNotify=true
"""

DESCRIPTION = """\
Ham radio dashboard: your station's cards on one board
 Rig control (flrig, Hamlib, OmniRig), a logbook that syncs with LoTW,
 QRZ and World Radio League, DX and POTA/SOTA spots, PSK Reporter and
 propagation maps, satellites, a waterfall, and a decoder for CW, RTTY,
 PSK31, FT8, FT4 and WSPR - each a card you arrange on one board, in its
 own window or in a browser from another room.
 .
 A radio on a serial port needs your user in the "dialout" group:
   sudo usermod -aG dialout $USER   (then log out and in)"""


def version() -> str:
    import hamdash
    return hamdash.__version__


def _icons(root: Path) -> None:
    import make_icon
    for size in ICON_SIZES:
        d = root / "usr/share/icons/hicolor" / f"{size}x{size}" / "apps"
        d.mkdir(parents=True, exist_ok=True)
        (d / "hamdash.png").write_bytes(make_icon.png(make_icon.render(size)))


def _size_kb(root: Path) -> int:
    total = 0
    for p in root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            total += p.stat().st_size
    return (total + 1023) // 1024


def control(ver: str, installed_kb: int) -> str:
    return (f"Package: {PACKAGE}\n"
            f"Version: {ver}\n"
            "Section: hamradio\n"
            "Priority: optional\n"
            f"Architecture: {ARCH}\n"
            f"Maintainer: {MAINTAINER}\n"
            f"Installed-Size: {installed_kb}\n"
            f"Depends: {DEPENDS}\n"
            f"Suggests: {SUGGESTS}\n"
            f"Homepage: {HOMEPAGE}\n"
            f"Description: {DESCRIPTION}\n")


def stage(dist: Path, root: Path, ver: str, icons: bool = True) -> Path:
    """Lay the package out under `root`; returns it."""
    if not (dist / "hamdash").is_file():
        raise SystemExit(f"{dist}/hamdash not found - build with pyinstaller first")
    shutil.copytree(dist, root / "opt/hamdash", symlinks=True)
    (root / "opt/hamdash/hamdash").chmod(0o755)
    usr_bin = root / "usr/bin"
    usr_bin.mkdir(parents=True)
    (usr_bin / "hamdash").write_text(LAUNCHER, newline="\n")
    (usr_bin / "hamdash").chmod(0o755)
    apps = root / "usr/share/applications"
    apps.mkdir(parents=True)
    (apps / "hamdash.desktop").write_text(DESKTOP, newline="\n")
    doc = root / "usr/share/doc/hamdash"
    doc.mkdir(parents=True)
    (doc / "copyright").write_text(
        "hamdash is distributed under the MIT licence below. The program in\n"
        "/opt/hamdash bundles third-party software; its licences travel with\n"
        "it there, and the README's licence table lists them.\n\n"
        + (ROOT / "LICENSE").read_text())
    if icons:
        _icons(root)
    deb = root / "DEBIAN"
    deb.mkdir()
    (deb / "control").write_text(control(ver, _size_kb(root)), newline="\n")
    # What dpkg installs is what is in the archive: 755 for directories
    # and programs, 644 for the rest, whatever this machine's umask made.
    for p in [root, *root.rglob("*")]:
        if p.is_symlink():
            continue
        if p.is_dir() or p.stat().st_mode & 0o111:
            p.chmod(0o755)
        else:
            p.chmod(0o644)
    return root


def build(dist: Path, out: Path, ver: str) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{PACKAGE}_{ver}_{ARCH}.deb"
    with tempfile.TemporaryDirectory() as tmp:
        root = stage(dist, Path(tmp) / "pkg", ver)
        subprocess.run(["dpkg-deb", "--root-owner-group", "-Zxz", "--build",
                        str(root), str(target)], check=True)
    return target


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dist", type=Path, default=ROOT / "dist" / "hamdash")
    ap.add_argument("--out", type=Path, default=ROOT / "dist")
    ap.add_argument("--version", default=None,
                    help="default: hamdash.__version__")
    args = ap.parse_args(argv)
    print(build(args.dist, args.out, args.version or version()))
    return 0


if __name__ == "__main__":
    sys.exit(main())

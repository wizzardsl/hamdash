#!/usr/bin/env python3
"""A second launch shows the running hamdash, on the frozen build.

    pyinstaller hamdash.spec
    python tools/second_launch_check.py
    gh workflow run windows-check.yml -f script=tools/second_launch_check.py

Written for the Windows runner, where bringing a window forward and a
window onto a headless board had never run (they were proven under GTK
on Xvfb). Three cases, each on its own scratch config:

1. A board with its own window; launching again must exit within seconds
   having brought that window forward, not start a second board.
2. A board running headless (`--server`); a second `--server` on the same
   config must be refused, exit 2.
3. The same headless board; a plain launch must open a window onto it,
   the board must report `native` while it is open, and closing that
   window - a real close message, the same as its X button - must end
   only the window, with the board still serving and back to `browser`.

Screenshots go to shots/ and the scratch logs are copied there, which is
what the workflow keeps. Exit code 0 only if every check passed.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = Path(os.environ.get("HAMDASH_DIST") or ROOT / "dist" / "hamdash")
BINARY = DIST / ("hamdash.exe" if os.name == "nt" else "hamdash")
SHOTS = ROOT / "shots"
WINDOWS = os.name == "nt"
failures: list[str] = []


def check(ok: bool, what: str) -> None:
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        failures.append(what)


def get(url: str, timeout: float = 3):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def post(url: str):
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read() or b"{}")


def wait(cond, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if cond():
                return True
        except Exception:                               # noqa: BLE001
            pass
        time.sleep(0.5)
    return False


def shot(name: str) -> None:
    if not WINDOWS:
        return
    SHOTS.mkdir(exist_ok=True)
    ps = ("Add-Type -AssemblyName System.Windows.Forms, System.Drawing; "
          "$b = [System.Windows.Forms.SystemInformation]::VirtualScreen; "
          "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height; "
          "$g = [System.Drawing.Graphics]::FromImage($bmp); "
          "$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size); "
          f"$bmp.Save('{SHOTS / name}')")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=False)


def close_window(pid: int) -> None:
    """What the window's X button sends: WM_CLOSE, not a kill."""
    if WINDOWS:
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        f"(Get-Process -Id {pid}).CloseMainWindow() | Out-Null"],
                       check=False)
    else:
        subprocess.run(["kill", "-TERM", str(pid)], check=False)


def home(name: str) -> Path:
    base = Path(os.environ.get("HAMDASH_HOME") or tempfile.mkdtemp())
    h = base / name
    shutil.rmtree(h, ignore_errors=True)
    h.mkdir(parents=True)
    return h


def keep_log(h: Path, name: str) -> None:
    SHOTS.mkdir(exist_ok=True)
    log = h / "hamdash.log"
    if log.exists():
        shutil.copy(log, SHOTS / f"{name}.log")
    print(f"--- {name}.log, last lines")
    if log.exists():
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-8:]:
            print("   ", line[:200])


def stop(url: str) -> None:
    try:
        post(f"{url}/api/shutdown")
    except Exception:                                   # noqa: BLE001
        pass
    wait(lambda: not _answers(url), 20)


def _answers(url: str) -> bool:
    try:
        return get(f"{url}/api/ping", 1).get("ok") is True
    except Exception:                                   # noqa: BLE001
        return False


def windowed_board() -> None:
    print("\n== 1. a second click on a board with its own window")
    h = home("one-window")
    url = "http://127.0.0.1:8791"
    board = subprocess.Popen([str(BINARY), "--home", str(h), "--port", "8791"])
    up = wait(lambda: get(f"{url}/api/bus/stats")["subscribers"] > 0, 90)
    check(up, "the board opened its window and reached the bus")
    if not up:
        board.kill()
        keep_log(h, "one-window")
        return
    time.sleep(5)
    note = json.loads((h / "running.json").read_text())
    t0 = time.monotonic()
    second = subprocess.run([str(BINARY), "--home", str(h)], timeout=60)
    took = time.monotonic() - t0
    check(second.returncode == 0, f"the second launch exited 0 (got {second.returncode})")
    check(took < 20, f"and promptly ({took:.1f} s)")
    log = (h / "hamdash.log").read_text(encoding="utf-8", errors="replace")
    check("brought its window forward" in log, "it brought the board's window forward")
    check(json.loads((h / "running.json").read_text()) == note,
          "the board's note is untouched - no second board")
    check(board.poll() is None and _answers(url), "the board is still running")
    shot("1-second-click.png")
    stop(url)
    check(wait(lambda: board.poll() is not None, 20), "the board stopped when asked")
    keep_log(h, "one-window")


def headless_board() -> None:
    print("\n== 2. a second --server, and 3. a window onto a headless board")
    h = home("one-server")
    url = "http://127.0.0.1:8792"
    server = subprocess.Popen([str(BINARY), "--server", "--home", str(h),
                               "--port", "8792"])
    up = wait(lambda: _answers(url), 60)
    check(up, "the headless board is serving")
    if not up:
        server.kill()
        keep_log(h, "one-server")
        return
    check(get(f"{url}/api/shell")["native"] is False, "and says it is in a browser")

    again = subprocess.run([str(BINARY), "--server", "--home", str(h),
                            "--port", "8793"], timeout=60)
    check(again.returncode == 2, f"a second --server is refused, exit 2 (got {again.returncode})")
    check(not _answers("http://127.0.0.1:8793"), "and serves nothing")

    viewer = subprocess.Popen([str(BINARY), "--home", str(h)])
    native = wait(lambda: get(f"{url}/api/shell")["native"] is True, 60)
    check(native, "a plain launch opened a window onto it (the board says native)")
    opened = wait(lambda: get(f"{url}/api/bus/stats")["subscribers"] > 0, 60)
    check(opened, "the board page in that window reached the bus")
    time.sleep(8)
    shot("3-viewer.png")
    check(json.loads((h / "running.json").read_text()).get("port") == 8792,
          "the note still names the headless board")

    close_window(viewer.pid)
    gone = wait(lambda: viewer.poll() is not None, 30)
    check(gone, "closing the window ended the viewer")
    if not gone:
        viewer.kill()
    # On Linux the close here is SIGTERM, which skips the sign-off, so the
    # lease has to lapse; WM_CLOSE on Windows ends the window properly.
    check(wait(lambda: get(f"{url}/api/shell")["native"] is False,
               10 if WINDOWS else 40),
          "the board went back to browser")
    check(server.poll() is None and _answers(url), "and is still serving")
    stop(url)
    check(wait(lambda: server.poll() is not None, 20), "the board stopped when asked")
    keep_log(h, "one-server")


def leftovers() -> list[str]:
    """Every process still running this build's binary, with its command
    line - a card a stopped board restarted ran on after it, and the next
    step only said "hamdash still running"."""
    target = str(BINARY.resolve()).lower()
    if WINDOWS:
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='hamdash.exe'\" | "
              "ForEach-Object { \"$($_.ProcessId)`t$($_.ExecutablePath)`t$($_.CommandLine)\" }")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                             capture_output=True, text=True).stdout
        rows = [line.split("\t") for line in out.splitlines() if line.strip()]
        return [f"{r[0]} {r[2] if len(r) > 2 else ''}" for r in rows
                if len(r) > 1 and r[1].lower() == target]
    found = []
    for d in Path("/proc").iterdir():
        try:
            if d.name.isdigit() and os.readlink(d / "exe").lower() == target:
                cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ")
                found.append(f"{d.name} {cmd.decode(errors='replace')}")
        except OSError:
            pass
    return found


def main() -> int:
    if not BINARY.exists():
        print(f"no build at {BINARY} - run pyinstaller hamdash.spec first")
        return 2
    windowed_board()
    headless_board()
    print("== nothing left behind")
    wait(lambda: not leftovers(), 20)
    left = leftovers()
    for line in left:
        print("    still running:", line)
    check(not left, "every hamdash this check started has exited")
    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s)")
        for f in failures:
            print("  -", f)
        return 1
    print("PASS  a second launch shows the running hamdash")
    return 0


if __name__ == "__main__":
    sys.exit(main())

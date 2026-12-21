#!/usr/bin/env python3
"""hamdash launcher.

    python run.py              native desktop window (needs pywebview);
                               if one is already running for this config,
                               shows it instead of starting another
    python run.py --server     headless: serve the board, open it in a browser
                               (--browser is the older name for the same)
    python run.py --port 8765  pin the port
    python run.py --run-card <entry>   run one card in this process

--run-card exists for the frozen build, where sys.executable is this binary
rather than an interpreter, so the app has to be its own card runner. See
proc.card_command().

The HTTP server is an implementation detail: bound to loopback, started in a
background thread, and shut down with the window. No terminal, no URL to
remember, nothing for the user to administer.
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import errno
import json
import os
import signal
import socket
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

from hamdash import __version__
from hamdash.app import VIEWER_RENEW, create_app, reachable
from hamdash.config import BUNDLED_STATIC, Config
from hamdash import windows as native_windows
from hamdash.services import diagnostics


def ensure_streams() -> None:
    """Give print() somewhere to go in a windowed build.

    A PyInstaller --windowed app has no console, and sys.stdout/stderr are
    None. Every print() in the host then raises AttributeError on NoneType -
    including the one in proc._drain that relays a card's output, which would
    kill the drain thread and lose exactly the diagnostics the log exists for.
    A real stream (a pipe from the supervisor, or a console) is left alone.
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


LIBRARY_PATHS = ("LD_LIBRARY_PATH",)


def restore_system_libraries(environ=None, frozen=None) -> None:
    """Hand the programs we start the system's libraries, not ours.

    A frozen Linux build runs with LD_LIBRARY_PATH pointing at its own
    _internal folder (the bootloader sets it, and keeps any earlier value
    as LD_LIBRARY_PATH_ORIG). Every child inherits it, so a system program
    loads hamdash's bundled copies of shared libraries: TQSL died with
    "Failed loading SDL3 library" and exit -6 on every LoTW push, and
    rigctld, `rigctl -l`, xdg-open and the browser launcher took the same
    risk. The loader reads the variable once, at process start, so putting
    it back here changes nothing for this process - only for its children.
    Cards re-exec this binary, whose bootloader sets it again for itself.
    """
    environ = os.environ if environ is None else environ
    if not (getattr(sys, "frozen", False) if frozen is None else frozen):
        return
    for key in LIBRARY_PATHS:
        orig = environ.pop(key + "_ORIG", None)
        if orig is not None:
            environ[key] = orig
        else:
            environ.pop(key, None)


GTK_HOOK_VARS = ("GI_TYPELIB_PATH", "GIO_MODULE_DIR", "GTK_DATA_PREFIX",
                 "GTK_EXE_PREFIX", "GTK_PATH", "PANGO_LIBDIR",
                 "PANGO_SYSCONFDIR", "GDK_PIXBUF_MODULE_FILE")


def use_system_gtk(environ=None, bundle=None, linux=None) -> None:
    """Undo what PyInstaller's GTK runtime hooks aimed at the bundle.

    The Linux build carries no GTK, GLib, typelibs or pixbuf loaders - the
    system's WebKit needs the system's (hamdash.spec says why) - but the
    hooks still run, because `gi` is bundled, and they point GTK, pango,
    gio and gdk-pixbuf at folders inside the bundle. Some of those are
    harmless when empty; GDK_PIXBUF_MODULE_FILE is set to a cache that is
    not there, which leaves GTK unable to load an image, and GTK_DATA_PREFIX
    hides the system's themes. WebKit's helper processes inherit all of it.
    """
    environ = os.environ if environ is None else environ
    bundle = getattr(sys, "_MEIPASS", None) if bundle is None else bundle
    if not bundle or not (sys.platform.startswith("linux") if linux is None
                          else linux):
        return
    for key in GTK_HOOK_VARS:
        if environ.get(key, "").startswith(bundle):
            environ.pop(key)
    # Linux spelling whatever runs the tests: ':' and '/'.
    ours = bundle.rstrip("/") + "/share"
    dirs = [d for d in environ.get("XDG_DATA_DIRS", "").split(":")
            if d and d.rstrip("/") != ours]
    if dirs:
        environ["XDG_DATA_DIRS"] = ":".join(dirs)
    else:
        environ.pop("XDG_DATA_DIRS", None)


def run_card(entry: str) -> int:
    """Be the interpreter for one card, then exit with it.

    A card is a plain script that expects to be __main__ with its own
    directory as cwd (the supervisor sets that). Nothing else from the host
    may start here: this process is the card, and it binds the card's port.
    """
    import runpy

    path = Path(entry)
    if not path.exists():
        print(f"--run-card: {path} does not exist (cwd {Path.cwd()})",
              file=sys.stderr)
        return 2
    # `python card.py` puts the script's own directory on sys.path; runpy
    # does not. Without this a card that splits itself over more than one
    # file imports fine from source and fails only in a frozen build, which
    # is exactly the difference that makes a broken spec look healthy.
    here = str(path.resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    sys.argv = [str(path)]
    runpy.run_path(str(path), run_name="__main__")
    return 0


def why_not_bindable(host: str, port: int) -> str:
    """"" if the board can listen there, else the reason in plain words.

    Checked before anything is built, because waitress fails deep: the
    operator gets a traceback ending in `PermissionError: [WinError
    10013] An attempt was made to access a socket in a way forbidden by
    its access permissions`, which does not name the port and, on
    Windows, does not say the thing that is actually true - that
    something already has it. Whoever passes --port for a fixed address
    is exactly who meets this.

    **SO_REUSEADDR on POSIX, and only there.** waitress sets it on the
    socket it really listens on, and without it here the probe was the
    stricter of the two: on Linux the connections a stopped instance
    leaves in TIME_WAIT refuse a plain bind for about a minute, so a
    restart said "something is already using it" with nothing listening
    at all. With it, a live listener still refuses, which is the case
    that matters. Not on Windows: there SO_REUSEADDR lets a bind succeed
    on top of somebody's live listener, which would turn this check into
    one that never fires - and Windows does not hold TIME_WAIT against a
    bind in the first place.
    """
    s = socket.socket()
    try:
        if os.name != "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        return ""
    except OSError as exc:
        if getattr(exc, "winerror", None) in (10013, 10048) or \
                exc.errno in (errno.EADDRINUSE, errno.EACCES):
            return "something is already using it"
        return str(exc)
    finally:
        s.close()

def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_for(url: str, timeout: float = 15.0) -> bool:
    """Is the server answering? Not the radio, not the cards - the server.

    This probed `/api/health`, which asked the rig inline: with flrig not
    running that took 2-4 s on Windows, every 0.5 s probe timed out, and
    1.0.0 opened no window at all. `/api/ping` touches nothing, and the
    per-probe timeout is generous because a slow answer is still an answer.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url + "/api/ping", timeout=2.0)
            return True
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    return False


WINDOW = (1440, 900)        # the size the board is laid out for
WINDOW_LEAST = (960, 640)   # below this the board is cramped
WINDOW_SHARE = 0.9          # of the screen, leaving the taskbar and a margin


def window_size(screens):
    """(width, height, min width, min height) for the main window.

    1440x900 on a screen smaller than that opened partly off it - found
    on GitHub's 1024x768 Windows runner, and the same on a 1366x768
    laptop, or a 1920x1080 one at 150% scaling, which is 1280x720 to
    the window. Both pywebview backends give screens in logical pixels,
    the unit window sizes are in, so they compare directly. The first
    screen is the primary; no screens (no toolkit to ask) means the
    default."""
    if not screens:
        return (*WINDOW, *WINDOW_LEAST)
    sw, sh = screens[0]
    room_w, room_h = int(sw * WINDOW_SHARE), int(sh * WINDOW_SHARE)
    width, height = min(WINDOW[0], room_w), min(WINDOW[1], room_h)
    return (width, height,
            min(WINDOW_LEAST[0], width), min(WINDOW_LEAST[1], height))


# What a desktop window needs that pip does not bring, said when it is missing.
WINDOW_HINT = ("On Linux the window needs GTK's Python bindings - "
               "`sudo apt install python3-gi gir1.2-webkit2-4.1` and a venv made "
               "with --system-site-packages - or `pip install pywebview[qt]`.")


def fail(code: int, *lines: str) -> int:
    """Say why the app is not starting, on stderr *and* in the log.

    A windowed build has no console - stderr is devnull (ensure_streams) -
    so a reason printed only there is no reason at all: the operator sees
    nothing open and the log ends mid-start. `main()` sets logging up
    before the first of these. Not used by `--stop`, a console command
    whose output is the point, nor by `--run-card`, whose stderr is a pipe
    the supervisor already logs - a card must not take the log file.
    """
    for line in lines:
        print(line, file=sys.stderr)
    logging.getLogger("hamdash").error("not starting: %s", " ".join(lines))
    return code


class _Truncating(logging.Formatter):
    """Cap one record at a readable length.

    A runaway repr (pywebview walking a .NET object graph, a card dumping a
    huge payload) can otherwise emit megabytes per line, which fills the log,
    floods the console and makes the real error impossible to find.
    """

    LIMIT = 2000

    def format(self, record):
        out = super().format(record)
        if len(out) > self.LIMIT:
            out = f"{out[:self.LIMIT]}… [truncated, {len(out)} chars]"
        return out


RUNNING = "running.json"


def note_running(cfg, host: str, port: int, url: str) -> None:
    """Leave a note saying where this instance is listening.

    So that `--stop` has something to talk to. The port is often not a
    fixed one - a native window takes whatever is free - and the bind
    address may not be loopback, so guessing is no good.
    """
    try:
        (cfg.home / RUNNING).write_text(json.dumps({
            "pid": os.getpid(), "host": host, "port": port, "url": url,
            "started": time.time(),
        }), encoding="utf-8")
    except OSError:              # a read-only home is not worth failing on
        pass


def clear_running(cfg, mine: bool = False) -> None:
    """Remove the note; with `mine`, only if this process wrote it.

    A second instance on the same home - a menu launch beside a headless
    board - overwrites the note, and used to delete it on the way out, so
    `--stop` then had nothing to find and the board it was meant for kept
    running an old version through an upgrade.
    """
    note = cfg.home / RUNNING
    try:
        if mine:
            at = json.loads(note.read_text(encoding="utf-8"))
            if at.get("pid") != os.getpid():
                return
        note.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def stop_running(cfg, port: int = 0) -> int:
    """`python run.py --stop`: ask the instance recorded here to close.

    The point is that a kill cannot be caught. On Windows a headless
    instance has no window to close and taskkill needs /F, which skips
    the signal handlers - so the cards are not stopped and `rig.stop()`
    never runs, which is what takes a transmitter off the air. This asks
    properly instead.
    """
    import requests
    note = cfg.home / RUNNING
    if port:
        # Named outright: the note may be another instance's, or gone.
        at = {"url": f"http://127.0.0.1:{port}"}
    elif not note.exists():
        print(f"no running hamdash recorded in {cfg.home} - "
              "name it with --stop --port N", file=sys.stderr)
        return 1
    else:
        try:
            at = json.loads(note.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print(f"{note} is unreadable; deleting it", file=sys.stderr)
            clear_running(cfg)
            return 1
    url = at.get("url") or f"http://127.0.0.1:{at.get('port')}"
    try:
        r = requests.post(f"{url}/api/shutdown", timeout=10)
    except requests.RequestException as exc:
        if port:
            print(f"nothing answering at {url} ({exc})", file=sys.stderr)
            return 1
        print(f"nothing answering at {url} ({exc}); clearing the note",
              file=sys.stderr)
        clear_running(cfg)
        return 1
    if r.status_code == 403:
        print(r.json().get("error", "refused"), file=sys.stderr)
        return 1
    if not r.ok:
        print(f"{url} said {r.status_code}: {r.text[:200]}", file=sys.stderr)
        return 1
    print(f"asked hamdash on {url} to stop")
    # Wait for it to actually go, so a script can restart it straight after.
    for _ in range(100):
        time.sleep(0.1)
        try:
            requests.get(f"{url}/api/health", timeout=1)
        except requests.RequestException:
            if not port:
                clear_running(cfg)
            print("stopped")
            return 0
    print("it is still answering; it may be stuck", file=sys.stderr)
    return 1

def find_running(cfg) -> str | None:
    """The address of a hamdash already serving this config directory.

    Its note says where it is, and it has to answer: a note left by a copy
    that was killed is not an instance.
    """
    try:
        at = json.loads((cfg.home / RUNNING).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    url = at.get("url") or f"http://127.0.0.1:{at.get('port')}"
    try:
        with urllib.request.urlopen(f"{url}/api/ping", timeout=1.5) as r:
            return url if r.status == 200 else None
    except (OSError, ValueError):
        return None


def _post(url: str, body: dict | None = None, timeout: float = 3) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def bring_forward(window) -> bool:
    """Show the board's own window and put it in front of the others."""
    if window is None:
        return False
    for step in ("restore", "show"):
        try:
            getattr(window, step)()
        except Exception:                               # noqa: BLE001
            pass
    try:
        # Neither toolkit has a "raise" pywebview exposes; on top and back
        # is the one that works on GTK and WinForms alike.
        window.on_top = True
        window.on_top = False
    except Exception:                                   # noqa: BLE001
        pass
    return True


def start_options() -> dict:
    """What webview.start() is given. The icon on Linux only, where GTK
    reads it; Windows takes the exe's, which the spec sets.

    Passed on Windows too from 1.5.1 to 1.7.3, and on the Windows runner
    the window then opened and never loaded the board - `native` true,
    nothing on the bus - in every release from 1.6.0, while 1.5.0 passed
    the same check on the same day's runner.
    """
    if sys.platform.startswith("linux"):
        return {"icon": str(BUNDLED_STATIC / "icon" / "hamdash-512.png")}
    return {}


def make_window(webview, url: str, js_api):
    """The board's window, sized from the primary screen."""
    try:
        # Reading the screens starts the GUI toolkit, so with none it
        # raises here - before the window exists. The default size is
        # fine then: webview.start() fails the same way and the board
        # carries on in the browser.
        found = list(webview.screens)
    except Exception:                                   # noqa: BLE001
        found = []
    screens = [(s.width, s.height) for s in found]
    width, height, least_w, least_h = window_size(screens)
    logging.getLogger("hamdash").info(
        "window %dx%d on screen %s", width, height,
        "x".join(map(str, screens[0])) if screens else "unknown")
    # Handed the screen, pywebview centres the window on it itself. Without
    # one, WinForms' own CenterScreen put a 921x691 window at (165, 160)
    # on a 1024x768 runner - the right size, still off the edge.
    return webview.create_window("hamdash", url, width=width, height=height,
                                 min_size=(least_w, least_h), js_api=js_api,
                                 screen=found[0] if found else None)


def show_running(url: str, cfg) -> int:
    """A second launch - another click on the icon - shows the running
    board instead of starting a second one on the same config.

    Two on one config split the log, fight over WSJT-X's port and upload
    to PSK Reporter twice; and a click on an app's icon means "show me the
    app". If the board has its own window it is brought forward; if it is
    running headless (`--server`), a window is opened onto it, and closing
    that window closes only the window - the board carries on.
    """
    log = logging.getLogger("hamdash")
    try:
        if _post(f"{url}/api/window/front").get("window"):
            log.info("already running at %s; brought its window forward", url)
            return 0
    except (OSError, ValueError):
        pass
    log.info("already running at %s; opening a window onto it", url)
    return open_viewer(url, cfg)


def open_viewer(url: str, cfg) -> int:
    """A window onto a board served by another process. It starts no
    server, no cards and nothing that touches the radio."""
    import uuid
    vid = uuid.uuid4().hex

    def say(on: bool) -> None:
        try:
            _post(f"{url}/api/shell/viewer", {"id": vid, "on": on})
        except (OSError, ValueError):
            pass

    try:
        import webview
    except ImportError:
        import webbrowser
        webbrowser.open(url)
        return 0
    # Before the page loads: it asks /api/shell which pop-out backend to
    # use, and in this window the answer has to be "native" (invariant 2).
    say(True)
    done = threading.Event()

    def renew():
        while not done.wait(VIEWER_RENEW):
            say(True)

    threading.Thread(target=renew, daemon=True, name="hamdash-viewer").start()
    native_windows.configure(url, cfg.home / "windows.json")
    try:
        window = make_window(webview, url, native_windows.PopoutApi())
        native_windows.attach_main(window)
        webview.start(**start_options())
    except Exception as exc:                            # noqa: BLE001
        logging.getLogger("hamdash").warning(
            "no desktop window (%s); opening %s in the browser", exc, url)
        import webbrowser
        webbrowser.open(url)
    finally:
        done.set()
        say(False)
        native_windows.close_all()
    return 0


def setup_logging(cfg) -> None:
    """Log to a file as well as the console.

    On Windows the app is usually launched without a console, so a crash
    leaves nothing behind to read. This is where to look, and what to send
    when something goes wrong: <config dir>/hamdash.log
    """
    # Windows consoles are cp1252 by default, so a stray non-ASCII byte in a
    # card's output turns into "--- Logging error ---" instead of a message.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    fmt = _Truncating("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    # Rolls over by size and keeps diagnostics.MAIN_KEEP old files; it also
    # keeps writing when Windows will not let it rename (see the handler).
    handler = diagnostics.main_handler(cfg.home, fmt)
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(_Truncating("%(levelname)-7s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    root.addHandler(console)
    # Debug logging has its own daily files; both handlers above stay at
    # INFO, so the radio trace never reaches the main log or the console.
    diagnostics.install(cfg.home, fmt)

    def hook(exc_type, exc, tb):
        logging.getLogger("hamdash").error(
            "unhandled exception\n%s", "".join(
                traceback.format_exception(exc_type, exc, tb)))
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = hook

    def thread_hook(args):
        # `threading.ExceptHookArgs` carries `thread`, not `thread_name`.
        # It was the latter, so this hook raised AttributeError every time
        # it fired - and what reached the log was that AttributeError
        # instead of the exception it exists to record. Every unhandled
        # exception in a thread has been lost since it was written, which
        # is the worst possible thing for the one piece of machinery whose
        # whole job is to make silent failures visible. `thread` is None
        # when the thread object has already gone, which happens during
        # interpreter shutdown - which is exactly when this fired.
        thread = getattr(args, "thread", None)
        name = thread.name if thread is not None else "unknown"
        try:
            logging.getLogger("hamdash").error(
                "unhandled exception in thread %s\n%s", name,
                "".join(traceback.format_exception(
                    args.exc_type, args.exc_value, args.exc_traceback)))
        except Exception:                               # noqa: BLE001
            # Logging can be half torn down at shutdown. A diagnostic that
            # raises is worse than one that gives up.
            pass

    threading.excepthook = thread_hook

    log = logging.getLogger("hamdash")
    log.info("hamdash %s starting: python %s on %s, config in %s",
             __version__, sys.version.split()[0], sys.platform, cfg.home)
    try:
        import webview
        try:
            from importlib.metadata import version
            ver = version("pywebview")
        except Exception:  # noqa: BLE001
            ver = getattr(webview, "__version__", "unknown")
        log.info("pywebview %s, gui backend %s", ver,
                 getattr(webview, "guilib", None) or "not started yet")
    except Exception as exc:  # noqa: BLE001
        log.info("pywebview not importable (%s)", exc)


def main() -> int:
    # Before argparse and before any host setup: when frozen, this binary is
    # also the card runner, and a card process must not build a Config, take
    # the log file or start a server. proc.card_command() is the other half.
    ensure_streams()
    restore_system_libraries()
    use_system_gtk()
    if len(sys.argv) >= 3 and sys.argv[1] == "--run-card":
        return run_card(sys.argv[2])

    ap = argparse.ArgumentParser(description="ham radio dashboard")
    ap.add_argument("--server", action="store_true",
                    help="run headless: serve the board for a browser, "
                         "no window (port 8765 unless --port)")
    ap.add_argument("--browser", action="store_true",
                    help="the same as --server, its older name")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0, help="0 picks a free port")
    ap.add_argument("--home", default=None, help="config directory override")
    ap.add_argument("--threads", type=int, default=64,
                    help="server threads; each open event stream uses one")
    ap.add_argument("--stop", action="store_true",
                    help="ask a running hamdash on this machine to stop")
    args = ap.parse_args()

    if args.stop:
        return stop_running(Config(args.home), args.port)

    args.browser = args.browser or args.server
    port = args.port or (8765 if args.browser else free_port())

    # Logging first, so a refusal below reaches hamdash.log: in a windowed
    # build it is the only place anything can be read.
    cfg = Config(args.home)
    setup_logging(cfg)

    # One hamdash per config directory. A click on the icon shows the one
    # that is running; asking for a second server is refused by name.
    running = find_running(cfg)
    if running and args.browser:
        return fail(2, f"hamdash is already running for {cfg.home} at {running}",
                    "  open that in a browser, stop it with `hamdash --stop`, "
                    "or give this one its own --home")
    if running:
        return show_running(running, cfg)

    why = why_not_bindable(args.host, port)
    if why:
        return fail(2, f"cannot listen on {args.host}:{port} - {why}",
                    "  pick another with --port, or stop whatever has it")
    # /api/shutdown calls this. close_once is defined below; the hook is
    # read when the route fires, which is long after. Ending the process
    # belongs here rather than in the app: by this point the cards are
    # stopped and the rig is closed - which is what takes a transmitter
    # off the air - so what is left to unwind is a blocking server with
    # no clean way to be stopped from one of its own threads.
    def quit_now():
        close_once()
        logging.shutdown()
        os._exit(0)

    shell = {"native": not args.browser, "window": None}
    app, shutdown = create_app(
        cfg, host=args.host, port=port, native=lambda: shell["native"],
        on_quit=quit_now, check_updates=True,
        on_front=lambda: shell["native"] and bring_forward(shell["window"]))
    # The page the window opens, or that is printed for the
    # operator - the bind address may be a wildcard, which is
    # not something a browser can go to.
    url = f"http://{reachable(args.host)}:{port}"

    # Closing has to happen once, and it has to happen on the ways out that
    # actually occur. The `finally` around the server covers a clean return;
    # it does not run when the process is interrupted, which on Windows is
    # most of the time - and the rig manager's shutdown is what takes a
    # transmitter off the air. A hard kill still cannot be caught by
    # anything, which is why the radio's own timeout is the real backstop.
    note_running(cfg, args.host, port, url)

    closing = threading.Lock()
    closed = []

    def close_once():
        with closing:
            if closed:
                return
            closed.append(True)
        clear_running(cfg, mine=True)
        try:
            native_windows.close_all()
        except Exception:                               # noqa: BLE001
            pass
        shutdown()

    def _on_signal(signum, _frame):
        close_once()
        sys.exit(0)

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass            # not the main thread, or not deliverable here

    from waitress import serve as wsgi_serve
    # Event streams hold a thread each for their (bounded) life: the board,
    # every card page, and every card process keeps one. channel_timeout sits
    # just above the stream lifetime so an abandoned socket is reclaimed
    # promptly instead of squatting a thread for minutes.
    kwargs = dict(host=args.host, port=port, threads=max(16, args.threads),
                  channel_timeout=70, clear_untrusted_proxy_headers=True)

    if args.browser:
        print(f"hamdash on {url}  (config in {cfg.home})")
        # Headless has no window to close, and a kill cannot be caught -
        # which matters because closing is what unkeys the radio.
        # The command that works where this is running: an installed copy
        # has no run.py, and --stop looks in the same --home.
        stop = "hamdash --stop" if getattr(sys, "frozen", False) else "python run.py --stop"
        if args.home:
            stop += f" --home {args.home}"
        print(f"stop it with Ctrl-C here, or `{stop}` "
              "from another window on this machine")
        try:
            wsgi_serve(app, **kwargs)
        finally:
            close_once()
        return 0

    try:
        import webview
    except ImportError:
        shell["native"] = False
        print("pywebview is not installed; falling back to --server mode.\n"
              "  pip install pywebview   for the desktop window", file=sys.stderr)
        print(f"hamdash on {url}")
        try:
            wsgi_serve(app, **kwargs)
        finally:
            close_once()
        return 0

    http = threading.Thread(target=wsgi_serve, kwargs={"app": app, **kwargs},
                            daemon=True, name="hamdash-http")
    http.start()
    if not wait_for(url):
        close_once()
        return fail(1, f"the server at {url} did not answer within 15 s",
                    "  check the lines above in hamdash.log")

    native_windows.configure(url, cfg.home / "windows.json")
    popouts = native_windows.PopoutApi()

    window = make_window(webview, url, popouts)
    shell["window"] = window
    native_windows.attach_main(window)
    window.events.closed += close_once
    try:
        # The window's own icon on Linux (GTK and Qt read it); Windows
        # takes the exe's, which the spec gives it.
        webview.start(**start_options())
    except Exception as exc:                            # noqa: BLE001
        # No GUI toolkit pywebview can use - on Linux, GTK or Qt with
        # Python bindings, which a pip-installed pywebview does not bring.
        # It raised with the board already serving and the cards already
        # starting, and the traceback took them all down: exit 1, no
        # window, nothing on screen. The board works without a window, so
        # carry on as --server does and say why.
        shell["native"] = False
        logging.getLogger("hamdash").warning(
            "no desktop window (%s); carrying on in the browser "
            "at %s. %s", exc, url, WINDOW_HINT)
        print(f"hamdash on {url}  (no desktop window: {exc})")
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:                               # noqa: BLE001
            pass
        http.join()
    close_once()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

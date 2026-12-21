"""The host: static shell, REST API, SSE bus, card reverse proxy."""
from __future__ import annotations

import json
import logging
import sys
import socket
import threading
import time
from html import escape
from functools import wraps
from pathlib import Path

import requests
from flask import (Flask, Response, abort, jsonify, request,
                   send_from_directory, stream_with_context)

from . import __version__, registry
from .bus import BUS, MAX_SUBSCRIBERS, parse_last_id
from .config import (BUNDLED_STATIC, CREDENTIALS, SECRETS, Config,
                     listen_moves_to_rig, tidy_credential, without_cards)
from .proc import Supervisor, free_port  # noqa: F401  (re-exported for run.py)
from .services import dxcc
from .services import grid as gridlib
from .services.callsign import Lookup
from .services.logbook import Logbook, fill_blanks, qso_gap
from .services.qsl import (Lotw, QrzLogbook, Runner, SyncError, WrlLogbook,
                           adif_record, as_qso)
from .services.radio import MODES
from .services import audio as audiosvc

from .services import bands as bandsvc
from .services import rigs as rigsvc
from .services.space import Aurora, Drap, Ionosondes, Solar
from .services import pskreporter as pskrsvc
from .services import wsprnet as wsprnetsvc
from .services import updates as updatesvc
from .services import wsjtx as wsjtxsvc
from .services import diagnostics

LOG = logging.getLogger("hamdash.app")

# One requests.Session per server thread, for the card proxy.
_local = threading.local()

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
OWN_TTL = 60.0          # how long the machine's own addresses are trusted
OWN_WAIT = 2.0          # how long a request may wait to learn them
# "at" starts at minus infinity, not 0: the clock counts from boot, so on
# a machine up for under OWN_TTL a 0 read as "looked just now" and nothing
# was ever looked up - which failed the 1.6.1 release run on a fresh VM.
NEVER = float("-inf")
_own = {"at": NEVER, "addrs": set(), "busy": False, "gen": 0}
_own_lock = threading.Lock()


def _resolve_own(gen: int) -> None:
    try:
        name = socket.gethostname()
        addrs = {name, *socket.gethostbyname_ex(name)[2]}
    except OSError:                                     # no DNS, no matter
        addrs = set()
    with _own_lock:
        # Only the newest lookup may answer: a slow one started earlier
        # must not land afterwards and replace a newer answer - the same
        # rule as audio.devices(), and what made the test flaky on CI.
        if gen == _own["gen"]:
            _own.update(at=time.monotonic(), addrs=addrs, busy=False)


def _local_addresses() -> set[str]:
    """Every address that means "this machine".

    Loopback is not enough: an instance bound to a LAN address does not
    listen on 127.0.0.1 at all, so a request made on the host itself
    arrives from that LAN address. A request from anywhere else carries
    the caller's own address, which is not in this set.

    **Resolving this machine's own name can stall.** On macOS it goes
    through local-network name resolution, and with the "find devices on
    local networks" prompt up it did not return at all: `--stop` timed
    out on the Mac runner, and every problem-report button runs the same
    check. So it is cached for OWN_TTL, looked up off the request thread,
    and a request waits at most OWN_WAIT before going on with what is
    known; the lookup finishes in the background for the next one.
    """
    with _own_lock:
        fresh = time.monotonic() - _own["at"] < OWN_TTL
        start = not fresh and not _own["busy"]
        if start:
            _own["busy"] = True
            _own["gen"] += 1
            gen = _own["gen"]
    if start:
        t = threading.Thread(target=_resolve_own, args=(gen,), daemon=True,
                             name="own-addresses")
        t.start()
        t.join(OWN_WAIT)
    with _own_lock:
        return LOOPBACK | _own["addrs"]


def is_this_machine(addr: str) -> bool:
    """Loopback is this machine without asking anything - the case every
    ordinary request is - and only a LAN address needs the lookup."""
    addr = addr or ""
    if addr in LOOPBACK or addr.startswith("127."):
        return True
    return addr in _local_addresses()

# A proxied reply at or over this streams; under it is sent as bytes.
# 64 kB covers every JSON reply and every ordinary card page.
STREAM_CHUNK = 65536

# How long a contact from WSJT-X waits for its callsign lookup before it
# is logged without one. Usually answered from the cache in milliseconds.
ENRICH_WAIT = 5.0
VIEWER_LEASE = 30.0     # a window onto the board renews every VIEWER_RENEW s
VIEWER_RENEW = 10.0

HOP_BY_HOP = {"content-encoding", "content-length", "transfer-encoding",
              "connection", "keep-alive", "upgrade", "proxy-authenticate",
              "proxy-authorization", "te", "trailers"}

# What you bind is not what you dial. 0.0.0.0 means "every interface" to
# bind() and is not a destination at all: connecting to it on Windows is
# WinError 10049, "the requested address is not valid in its context".
WILDCARD = {"", "0.0.0.0", "::", "[::]", "*"}


def reachable(host: str) -> str:
    """An address this machine can actually open a connection to.

    `--host 0.0.0.0` listens everywhere, which is the point, but the host
    URL built from it is handed to every card process as HAMDASH_HOST and
    to the native window as the page to open. Both then dial 0.0.0.0 and
    fail - and a card that cannot call home does not crash, it just gets
    manifest defaults instead of its tile's settings and hears nothing
    from the bus. That is the quietest possible failure: the board loads,
    the tiles paint, and the settings silently do nothing.
    """
    return "127.0.0.1" if str(host).strip() in WILDCARD else str(host)


def create_app(cfg: Config, host: str = "127.0.0.1", port: int = 8765,
               native=False, on_quit=None, check_updates=False,
               on_front=None):
    static = BUNDLED_STATIC
    app = Flask(__name__, static_folder=None)

    # Windows opened onto this board by a second launch (run.py: a click on
    # the icon while the board runs headless). Each holds a lease it renews,
    # so one that crashed cannot leave the board saying "native" for ever.
    viewers: dict[str, float] = {}

    def in_window() -> bool:
        # A callable because the launcher can find out too late: a build
        # with no GUI toolkit fails in webview.start(), after this app is
        # serving, and the board then carries on in a browser - which must
        # be told it is one (invariant 2).
        if native() if callable(native) else native:
            return True
        now = time.monotonic()
        return any(until > now for until in list(viewers.values()))
    # Cards dial this, so it must be dialable: see reachable().
    host_url = f"http://{reachable(host)}:{port}"

    cards = registry.discover(cfg.plugin_dirs)
    sup = Supervisor(host_url, home=str(cfg.home))

    def _retired() -> set[str]:
        """Cards still installed but no longer offered (`hidden`)."""
        return {c.id for c in cards.values() if c.hidden}

    def _needed() -> set[str]:
        """Cards that must keep a process: those with a tile, and anything
        they `use`. The rig card plays audio through `rx_audio`, which has
        no tiles of its own - reaping by tiles alone stopped the engine on
        the next layout save, mid-listen."""
        need = set(cfg.active_card_ids())
        todo = list(need)
        while todo:
            c = cards.get(todo.pop())
            for used in (c.uses if c else []):
                if used not in need:
                    need.add(used)
                    todo.append(used)
        return need

    # A retired card's tiles come off the board once, here, rather than
    # sitting there as tiles for something the Cards menu no longer has.
    _before = cfg.load_layout()
    _after = without_cards(listen_moves_to_rig(_before), _retired())
    if _after != _before:
        cfg.save_layout(_after)
        LOG.info("layout: removed tiles of retired cards %s",
                 ", ".join(sorted(_retired())))
    # Before the radios open, so a debug log that was left on records the
    # first conversation with each of them - often the one that fails.
    diagnostics.set_debug((cfg.data.get("debug") or {}).get("enabled"))
    rigsvc.ensure_rigs(cfg)
    rig = rigsvc.RigManager(cfg)
    rig.start_polling(hz=2)
    log = Logbook(cfg.db_path)
    look = _make_lookup(cfg)
    syncer = Runner(lambda t, p: BUS.publish(t, p, source='host'))
    aurora = Aurora()
    drap = Drap()
    solar = Solar()
    ionosondes = Ionosondes()

    # WSJT-X's UDP broadcast. A host service and not a card, because a
    # card's process exists only while a tile does - close the tile and
    # the socket goes with it, and the failure is a session of FT8 that
    # was never logged with nothing on screen saying so.
    def _looked_up(call: str) -> dict:
        """A lookup that gives up after `ENRICH_WAIT` rather than holding
        the WSJT-X reader: with every provider slow that is tens of
        seconds, and a contact is logged whether or not it is filled in.
        A late answer still lands in the cache for the next one."""
        box: dict = {}

        def ask():
            try:
                box["info"] = look.lookup(call)
            except Exception as exc:  # noqa: BLE001 - logging must not wait on it
                LOG.info("wsjtx: lookup of %s failed: %s", call, exc)
        t = threading.Thread(target=ask, daemon=True, name=f"lookup-{call}")
        t.start()
        t.join(ENRICH_WAIT)
        return box.get("info") or {}

    def _wsjtx_logged(adif: str) -> dict:
        # Filled from a lookup the way a contact typed into the logbook
        # card is (`fill_blanks`): WSJT-X sends the call, the grid and
        # the reports, so its contacts used to arrive with no name, QTH,
        # country or state - reported as Canadian contacts with a blank
        # province that the lookup plainly knew.
        mine = cfg.data.get("station", {}).get("callsign", "")
        recs = [fill_blanks(r, _looked_up(r.get("call", "")), mine)
                for r in Logbook.parse_adif(adif)]
        # No bus event here: `Logbook.import_adif` publishes
        # `log.qso_added` itself, as every writer to the log does. Doing
        # it again from the caller was a second event per contact and
        # every logbook tile refreshing twice.
        return log.import_adif("<EOH>\n" + "\n".join(
            adif_record(r) for r in recs) + "\n" if recs else adif)

    wsjtx = wsjtxsvc.Listener(on_adif=_wsjtx_logged,
                              log=lambda line: LOG.warning(line))

    def _apply_wsjtx():
        """Match the listener to the config, restarting only on a change.

        Rebinding on every save would drop the socket - and any datagram
        in flight with it - every time an unrelated setting was touched.
        """
        c = cfg.data.get("wsjtx", {}) or {}
        bind = str(c.get("bind") or wsjtxsvc.DEFAULT_BIND).strip()
        port = int(c.get("port") or wsjtxsvc.DEFAULT_PORT)
        want = bool(c.get("enabled"))
        same = (bind == wsjtx.bind and port == wsjtx.port)
        # Retrying counts as "already doing what was asked" - rebinding
        # it would only restart the same wait, and would drop a working
        # socket every time an unrelated setting was saved.
        if want and same and (wsjtx.listening or wsjtx.retrying):
            return
        wsjtx.stop()
        wsjtx.bind, wsjtx.port = bind, port
        if want:
            if wsjtx.start():
                LOG.info("wsjtx: listening on %s:%s", bind, port)
            else:
                # Not fatal and not final: it keeps trying, so this says
                # what is in the way rather than announcing a failure.
                LOG.warning("wsjtx: %s (still trying)", wsjtx.error)

    _apply_wsjtx()

    # PSK Reporter: what the Decoder card copies on FT8/FT4, reported as
    # WSJT-X would. A host service so it outlives any tile; it hears the
    # card's events in-process rather than holding a stream for them.
    # Started only by the launcher: every test builds an app, and none of
    # them should be asking GitHub anything.
    updates = updatesvc.Updates(
        lambda: bool((cfg.data.get("updates") or {}).get("check", True)))
    if check_updates:
        updates.start()

    pskr = pskrsvc.Reporter(lambda: cfg.data.get("station") or {},
                            __version__).start()
    BUS.listen("decoder.decoded", pskr.offer)

    def _apply_pskr():
        on = bool((cfg.data.get("pskreporter") or {}).get("enabled"))
        if on != pskr.enabled:
            LOG.info("pskreporter: %s", "on" if on else "off")
        pskr.set_enabled(on)

    _apply_pskr()

    wsprnet = wsprnetsvc.Uploader(lambda: cfg.data.get("station") or {},
                                  __version__).start()
    BUS.listen("decoder.decoded", wsprnet.offer)

    def _apply_wsprnet():
        on = bool((cfg.data.get("wsprnet") or {}).get("enabled"))
        if on != wsprnet.enabled:
            LOG.info("wsprnet: %s", "on" if on else "off")
        wsprnet.set_enabled(on)

    _apply_wsprnet()

    # ---------------- permissions --------------------------------------
    # A card declares what it needs in card.json ("permissions": ["radio"]).
    # Server-side card calls carry that card's token, so they are checked for
    # real. Calls from a card's own *web* page carry no token - they run in the
    # dashboard origin - so those are matched on Referer, which is a speed
    # bump and not a sandbox. See the README: real isolation needs card pages
    # on their own origin.
    def _calling_card():
        card = sup.card_for_token(request.headers.get("X-Hamdash-Token", ""))
        if card:
            return card, True
        ref = request.headers.get("Referer", "")
        marker = "/cards/"
        if marker in ref:
            cid = ref.split(marker, 1)[1].split("/", 1)[0].split("?", 1)[0]
            return cards.get(cid), False
        return None, False

    def guard(permission):
        """Refuse a shared service the calling card didn't ask for."""
        def wrap(fn):
            @wraps(fn)
            def inner(*a, **kw):
                card, verified = _calling_card()
                if card and not card.may(permission):
                    return jsonify(
                        error=f"{card.id} has no '{permission}' permission; "
                              f"add it to permissions in card.json",
                        permission=permission, card=card.id,
                        verified=verified), 403
                return fn(*a, **kw)
            return inner
        return wrap

    # ---------------- shell -------------------------------------------
    @app.get("/")
    def index():
        return send_from_directory(static, "index.html")

    @app.get("/api/shell")
    def shell():
        """Which shell the page is in. The UI must not guess: inside a native
        webview, window.open and Picture-in-Picture are not just degraded,
        they hand the URL to the OS (Windows then offers to find an app for
        the 'about:' link), so the pop-out backend is chosen from this."""
        return jsonify(native=in_window(), platform=sys.platform)

    @app.post("/api/shell/viewer")
    def shell_viewer():
        """A window onto this board, opened by another launch, says it is
        there (`on: true`, renewed every few seconds) and when it closes.
        While one is open the pages in it are in a native shell, and
        invariant 2 is decided from /api/shell. Only from this machine -
        a window is always opened here."""
        if not is_this_machine(request.remote_addr or ""):
            return jsonify(error="only from the machine hamdash runs on"), 403
        body = request.get_json(silent=True) or {}
        vid = str(body.get("id") or "")[:64]
        if not vid:
            return jsonify(error="id is required"), 400
        if body.get("on"):
            viewers[vid] = time.monotonic() + VIEWER_LEASE
        else:
            viewers.pop(vid, None)
        return jsonify(ok=True, native=in_window())

    @app.post("/api/window/front")
    def window_front():
        """Bring this board's own window forward - a second click on the
        icon, which should show the running app rather than start another.
        `window: false` means there is none (running headless), and the
        caller opens one onto it instead."""
        if not is_this_machine(request.remote_addr or ""):
            return jsonify(error="only from the machine hamdash runs on"), 403
        shown = False
        if on_front is not None:
            try:
                shown = bool(on_front())
            except Exception as exc:                    # noqa: BLE001
                LOG.warning("could not bring the window forward: %s", exc)
        return jsonify(ok=True, window=shown)

    @app.get("/api/ping")
    def ping():
        """The server is up. Touches nothing, so it answers as fast as
        waitress can - which is the whole of what the launcher asks."""
        return jsonify(ok=True)

    @app.get("/popout")
    def popout_shell():
        """Chrome for a popped-out card: same card, second window."""
        return send_from_directory(static, "popout.html")

    @app.get("/static/<path:sub>")
    def assets(sub):
        return send_from_directory(static, sub)

    # ---------------- bus ---------------------------------------------
    @app.get("/api/events")
    def events():
        # Refuse politely rather than starving the thread pool. EventSource
        # retries on its own, and the SDK's reader backs off.
        if BUS.full():
            return jsonify(error="too many event streams open",
                           subscribers=BUS.subscribers), 503
        topics = request.args.get("topics", "*")
        card, _ = _calling_card()
        # EventSource sends Last-Event-ID on its own when it reconnects; the
        # SDK sends the same header. With it the stream resumes after that
        # event instead of replaying the last one on every topic again.
        last_id = parse_last_id(request.headers.get("Last-Event-ID")
                                or request.args.get("last_id"))
        gen = stream_with_context(
            BUS.stream(topics, card.subscribe_filter() if card else None,
                       last_id=last_id))
        # No Connection header: PEP 3333 forbids hop-by-hop headers from a
        # WSGI app and waitress asserts on it. The server keeps it alive anyway.
        return Response(gen, mimetype="text/event-stream", headers={
            "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/publish")
    def publish():
        """Publish to the bus, inside the caller's namespace.

        The host owns bus.RESERVED; a card owns <card_id>.* and nothing more.
        Identified callers do not get to choose `source` either - it used to
        be taken from the body, so a card could label its events "host".
        """
        body = request.get_json(silent=True) or {}
        topic = body.get("topic")
        if not topic:
            return jsonify(error="topic is required"), 400
        card, verified = _calling_card()
        if card:
            why = card.may_publish(topic)
            if why:
                return jsonify(error=why, topic=topic, card=card.id,
                               verified=verified), 403
            src = card.id
        else:
            # The board and the pop-out shell: host pages, not cards.
            src = body.get("source") or request.headers.get("X-Hamdash-Card", "ui")
        return jsonify(BUS.publish(topic, body.get("payload") or {}, source=src))

    @app.get("/api/events/recent")
    def recent_events():
        card, _ = _calling_card()
        return jsonify(BUS.recent(request.args.get("topics", "*"),
                                  int(request.args.get("limit", 50)),
                                  allow=card.subscribe_filter() if card else None))

    # ---------------- cards -------------------------------------------
    @app.get("/api/cards")
    def list_cards():
        nonlocal cards
        if request.args.get("rescan"):
            cards = registry.discover(cfg.plugin_dirs)
        out = []
        for c in cards.values():
            d = c.public()
            w = sup.get(c.id)
            d["runtime"] = w.info() if w else {"status": "stopped"}
            out.append(d)
        return jsonify(out)

    @app.post("/api/cards/<cid>/start")
    def start_card(cid):
        c = cards.get(cid) or abort(404)
        if c.kind != "python":
            return jsonify(status="n/a")
        return jsonify(sup.ensure(c).info())

    @app.post("/api/cards/<cid>/restart")
    def restart_card(cid):
        cards.get(cid) or abort(404)
        sup.restart(cid)
        return jsonify(sup.get(cid).info())

    @app.post("/api/cards/<cid>/stop")
    def stop_card(cid):
        w = sup.get(cid) or abort(404)
        w.stop()
        return jsonify(w.info())

    @app.post("/api/cards")
    def create_card():
        """A `url` card, written from the board instead of by hand.

        A `kind: url` manifest is a name and an address and nothing else,
        so making somebody open an editor for one was the only reason the
        feature needed a text editor at all.

        This is the first manifest written from a *form*, which is why
        `registry.tidy_url` exists: the address becomes an iframe `src`
        on the board's own origin.
        """
        nonlocal cards
        body = request.get_json(silent=True) or {}
        try:
            made = registry.make_url_card(
                cfg.user_plugins, body.get("name", ""), body.get("url", ""),
                body.get("w", 4), body.get("h", 3),
                card_id=body.get("id", ""), taken=cards.keys())
        except registry.CardError as exc:
            return jsonify(error=str(exc)), 400
        except OSError as exc:
            return jsonify(error=f"could not write the card: {exc}"), 500
        cards = registry.discover(cfg.plugin_dirs)
        return jsonify(cards.get(made.id, made).public()), 201

    @app.delete("/api/cards/<cid>")
    def delete_card(cid):
        """Remove a card the board made, and only one the board made.

        Cards made from a URL accumulate - that is the cost of being easy
        to make - so there has to be a way to take one off the list. A
        card somebody *wrote* is their code and is not deleted from a
        menu; `registry.may_remove` is where that line is drawn.
        """
        nonlocal cards
        c = cards.get(cid) or abort(404)
        try:
            registry.remove(c, cfg.user_plugins)
        except registry.CardError as exc:
            return jsonify(error=str(exc)), 403
        except OSError as exc:
            return jsonify(error=f"could not remove the card: {exc}"), 500
        cards = registry.discover(cfg.plugin_dirs)
        return jsonify(ok=True, id=cid)

    @app.route("/cards/<cid>/", defaults={"sub": ""},
               methods=["GET", "POST", "PUT", "DELETE"])
    @app.route("/cards/<cid>/<path:sub>",
               methods=["GET", "POST", "PUT", "DELETE"])
    def card_mount(cid, sub):
        c = cards.get(cid) or abort(404)
        if c.error:
            return _card_error(c), 500
        if c.kind == "html":
            return send_from_directory(c.path, sub or c.view)
        if c.kind == "url":
            # Escaped: a `url` card's address now arrives from a form, so
            # a quote in it would close the attribute and the rest would
            # be markup on the board's origin.
            return Response('<meta http-equiv="refresh" '
                            f'content="0;url={escape(c.url, quote=True)}">',
                            mimetype="text/html")
        return _proxy(sup.ensure(c), sub)

    def _session() -> requests.Session:
        """One pooled connection to the cards, per server thread.

        `requests.request()` builds a whole Session - adapters, connection
        pool, the lot - and throws it away again, which measured 15.6 ms
        per call on Windows against 1.1 ms for a session that is kept.
        That is the Windows timer tick showing up a third time in this
        tree, and it was being paid on *every request to every card*: the
        tile's page, its settings, its polling, all of it.

        Thread-local rather than one shared Session, because requests does
        not promise a Session is safe to use from several threads and
        waitress hands every request to a different one. The pool is
        bounded by waitress' own thread count.
        """
        s = getattr(_local, "session", None)
        if s is None:
            s = _local.session = requests.Session()
        return s

    def _proxy(worker, sub):
        # The UI mounts a tile and immediately requests the card page, which
        # is usually faster than a fresh python process can bind its port.
        # Wait for it rather than painting a 502 on every first load.
        if worker.status == "starting":
            # Short wait only: this is holding a server thread. If the card is
            # slower than that, hand back a page that retries itself, so the
            # thread goes back to the pool instead of sleeping in it.
            deadline = time.time() + 2.5
            while time.time() < deadline and worker.status == "starting":
                time.sleep(0.1)
            if worker.status == "starting":
                return Response(_starting(worker), mimetype="text/html")
        if worker.status not in ("running", "wedged"):
            return _worker_down(worker, cfg.home), 503
        url = f"{worker.base}/{sub}"
        try:
            # The tile uid rides along in both the query string and a header,
            # so a card can tell its instances apart: two web_embed tiles are
            # two different pages, two beacon_map tiles two different targets.
            headers = {k: v for k, v in request.headers
                       if k.lower() not in ("host", "content-length")}
            uid = request.args.get("uid", "")
            if uid:
                headers["X-Hamdash-Tile"] = uid
            r = _session().request(
                request.method, url,
                params=request.args,
                data=request.get_data(),
                headers=headers,
                timeout=30, stream=True, allow_redirects=False)
        except requests.RequestException as exc:
            return (f"<pre>card {worker.card.id} not answering on "
                    f"{worker.base}\n{exc}</pre>"), 502
        headers = [(k, v) for k, v in r.raw.headers.items()
                   if k.lower() not in HOP_BY_HOP]
        # Hand back bytes when the whole reply is small, and only stream
        # what is actually big. A generator response costs a 15.6 ms
        # Windows timer tick inside waitress - measured at 15.12 ms against
        # 1.07 ms for the identical body returned as bytes - and almost
        # every card reply is a few kB of JSON that was paying it for
        # nothing. Bigger replies (a card page with images, a long audio
        # catch-up) still stream, because holding those in memory to save a
        # tick is the wrong trade.
        it = r.iter_content(STREAM_CHUNK)
        head = next(it, b"")
        if len(head) < STREAM_CHUNK:
            return Response(head, status=r.status_code, headers=headers)

        def rest():
            yield head
            yield from it
        return Response(rest(), status=r.status_code, headers=headers)

    # ---------------- layout & config ----------------------------------
    @app.get("/api/layout")
    def get_layout():
        return jsonify({"tiles": cfg.load_layout(),
                        "cols": cfg.data["grid_cols"],
                        "row_px": cfg.data["row_px"]})

    @app.put("/api/layout")
    def put_layout():
        body = request.get_json(silent=True) or {}
        # A board page opened before a card was retired still holds its
        # tile, and would save it straight back.
        cfg.save_layout(without_cards(body.get("tiles", []), _retired()))
        # A card with no tiles left has nothing to serve: stop its process
        # instead of leaking one per removed card until restart. A card
        # another one `uses` is still needed (`_needed`).
        stopped = sup.reap(_needed())
        if stopped:
            BUS.publish("card.reaped", {"cards": stopped}, source="host")
        return jsonify(ok=True, stopped=stopped)

    @app.get("/api/tiles")
    def tiles_list():
        """Tiles, optionally just the ones belonging to one card."""
        # Cards, not boxes. A card asking "what tiles do I have" means its
        # own instances, and one of them may be a tab in a stack - which is
        # still a tile as far as the card is concerned.
        want = request.args.get("card")
        out = [dict(e) for e in cfg.entries()
               if not want or e.get("card") == want]
        for t in out:
            c = cards.get(t.get("card"))
            t["settings"] = {**(c.defaults() if c else {}),
                             **(t.get("settings") or {})}
        return jsonify(out)

    @app.get("/api/tiles/<uid>/settings")
    def tile_settings_get(uid):
        tile = cfg.tile(uid)
        if not tile:
            return jsonify(error=f"no tile {uid} on the board"), 404
        card = cards.get(tile.get("card"))
        caller, _ = _calling_card()
        if caller and caller.id != tile.get("card"):
            return jsonify(error=f"{caller.id} cannot read another card's tile"), 403
        values = {**(card.defaults() if card else {}),
                  **(tile.get("settings") or {})}
        secret_set = {}
        if card:
            # The owning card needs its real values - path_map builds a tile
            # URL from its weather key. Everyone else, the settings form
            # included, gets to know a secret exists and not what it is. A
            # form that is shown a secret sends it back on the next save,
            # which is how the lookup password used to become "***".
            mine = caller is not None and caller.id == card.id
            for f in card.schema():
                if f["type"] != "secret":
                    continue
                secret_set[f["name"]] = bool(str(values.get(f["name"]) or "").strip())
                if not mine:
                    values[f["name"]] = ""
        return jsonify({"uid": uid, "card": tile.get("card"),
                        "schema": card.schema() if card else [],
                        "secrets_set": secret_set,
                        "values": values})

    @app.put("/api/tiles/<uid>/settings")
    def tile_settings_put(uid):
        body = request.get_json(silent=True) or {}
        tile = cfg.tile(uid)
        if not tile:
            return jsonify(error=f"no tile {uid} on the board"), 404
        caller, _ = _calling_card()
        if caller and caller.id != tile.get("card"):
            return jsonify(error=f"{caller.id} cannot write another card's tile"), 403
        incoming = dict(body.get("values", body) or {})
        # An empty secret means "I was not editing this", never "erase it".
        # The settings form is not shown a secret, so it cannot send one back,
        # and an untouched box must not wipe what is stored.
        card_for_tile = cards.get(tile.get("card"))
        if card_for_tile:
            held = tile.get("settings") or {}
            for f in card_for_tile.schema():
                name = f["name"]
                if f["type"] != "secret":
                    continue
                if not str(incoming.get(name) or "").strip() and held.get(name):
                    incoming[name] = held[name]
        try:
            values = cfg.set_tile_settings(uid, incoming)
        except KeyError as exc:
            return jsonify(error=str(exc)), 404
        # Cards cache settings; this is how they find out to stop. It is in
        # bus.ALWAYS, so every card page on the board hears it: the values
        # are what reading them returns to a card that is not the owner -
        # the manifest's defaults filled in (a page that took the stored
        # values alone lost every setting nobody had changed, which is how
        # the rig card's Listen fell back to the test tone the first time a
        # memory was saved), and secrets blanked. `stored` is what is on the
        # tile, secrets left out, for the board's own copy.
        public, secret_set = _public_settings(card_for_tile, values)
        stored = {k: v for k, v in values.items() if k not in secret_set}
        BUS.publish("card.settings_changed",
                    {"uid": uid, "card": tile.get("card"), "values": public,
                     "stored": stored, "secrets_set": secret_set},
                    source="host")
        return jsonify({"uid": uid, "values": values})

    def _public_settings(card, stored: dict) -> tuple[dict, dict]:
        """A tile's settings as anybody but its own card may see them."""
        values = {**(card.defaults() if card else {}), **(stored or {})}
        secret_set = {}
        for f in (card.schema() if card else []):
            if f["type"] != "secret":
                continue
            secret_set[f["name"]] = bool(str(values.get(f["name"]) or "").strip())
            values[f["name"]] = ""
        return values, secret_set

    def _safe_config() -> dict:
        """Config without the secrets.

        They used to come back as the literal "***", which the settings form
        loaded into the field and saved straight back - so opening settings
        and pressing Save replaced the password with three asterisks. Secrets
        now leave as empty, and `secrets_set` says which ones exist so the
        form can show that without knowing them.

        Used for the bus as well as the endpoint. `config.changed` is in
        `bus.ALWAYS`, so it reaches every card page there is; publishing
        `cfg.data` raw put the operator's QRZ password in all of them.
        """
        safe = json.loads(json.dumps(cfg.data))
        which = {}
        for section, key in SECRETS:
            block = safe.get(section)
            if not isinstance(block, dict):
                continue
            which[f"{section}.{key}"] = bool((block.get(key) or "").strip())
            block[key] = ""
        safe["secrets_set"] = which
        return safe

    @app.get("/api/config")
    def get_config():
        return jsonify(_safe_config())

    @app.put("/api/config")
    def put_config():
        nonlocal look
        body = request.get_json(silent=True) or {}
        # Before anything reads them: a credential never means the whitespace
        # around it, and the service that rejects it only says "incorrect".
        for section, key in CREDENTIALS:
            block = body.get(section)
            if isinstance(block, dict) and key in block:
                block[key] = tidy_credential(block[key])
        kept = {f"{sec}.{k}": (cfg.data.get(sec, {}) or {}).get(k, "")
                for sec, k in SECRETS}
        for key in ("station", "theme", "radio", "grid_cols", "row_px",
                    "callsign_lookup", "logbook_sync", "wsjtx", "units",
                    "debug", "pskreporter", "wsprnet", "updates"):
            if key in body:
                if isinstance(cfg.data.get(key), dict):
                    cfg.data[key].update(body[key])
                else:
                    cfg.data[key] = body[key]
        # A secret is only changed when a new one is actually supplied. Absent
        # or empty means "I was not editing this"; an explicit null means
        # "clear it". Without that rule every save rewrites every secret with
        # whatever the form happened to be showing.
        for section, key in SECRETS:
            incoming = body.get(section)
            if not isinstance(incoming, dict) or key not in incoming:
                continue
            value = incoming[key]
            if value is None:
                cfg.data.setdefault(section, {})[key] = ""
            elif str(value).strip():
                cfg.data.setdefault(section, {})[key] = value
            else:
                cfg.data.setdefault(section, {})[key] = kept.get(f"{section}.{key}", "")

        if "callsign_lookup" in body:
            # Rebuilt rather than left until restart: the point of changing the
            # provider is usually to look something up straight afterwards, and
            # silently using the old one is the kind of trap that costs an hour.
            look = _make_lookup(cfg)
        cfg.save()
        if "wsjtx" in body:
            # Same reasoning as the lookup above: somebody who has just
            # ticked this on wants to log the next contact, not the next
            # contact after a restart.
            _apply_wsjtx()
        if "pskreporter" in body:
            _apply_pskr()
        if "wsprnet" in body:
            _apply_wsprnet()
        if (body.get("updates") or {}).get("check"):
            updates.again()
        if "debug" in body:
            diagnostics.set_debug((cfg.data.get("debug") or {}).get("enabled"))
        BUS.publish("config.changed", _safe_config(), source="host")
        return jsonify(ok=True)

    @app.get("/api/wsjtx")
    def wsjtx_status():
        """Is it actually working?

        The only question anybody has about this, and the one a stored
        `enabled: true` cannot answer: the port can be open and correct
        while WSJT-X points somewhere else entirely, and from here the
        two look identical until a heartbeat arrives. So the reply
        separates "listening" from "connected" and carries the version
        of whatever is at the other end.
        """
        c = cfg.data.get("wsjtx", {}) or {}
        return jsonify({"enabled": bool(c.get("enabled")), **wsjtx.status()})

    @app.get("/api/updates")
    def updates_status():
        """The last answer about a newer release. Never asks GitHub on
        this thread - the check runs on its own (invariant 4)."""
        return jsonify(updates.status())

    @app.post("/api/updates/check")
    def updates_check():
        """Look again now: wakes the checker and returns at once. The page
        reads /api/updates a few seconds later for the answer."""
        updates.again()
        return jsonify(updates.status())

    @app.get("/api/pskreporter")
    def pskreporter_status():
        """When it last sent, how many, and if it cannot, why not."""
        return jsonify(pskr.status())

    @app.get("/api/wsprnet")
    def wsprnet_status():
        """How many WSPR spots have gone to WSPRnet, and if not, why not."""
        return jsonify(wsprnet.status())

    @app.get("/api/themes")
    def themes():
        out = []
        for d in cfg.theme_dirs:
            for f in sorted(d.glob("*.json")) if d.exists() else []:
                try:
                    t = json.loads(f.read_text())
                    t["id"] = t.get("id", f.stem)
                    out.append(t)
                except json.JSONDecodeError as exc:
                    print(f"{f}: bad theme JSON ({exc})")
        return jsonify(out)

    # ---------------- shared services ---------------------------------
    def _radio(body=None):
        """The radio a request means: `?rig=` or `"rig"` in the body, and
        the selected one when neither says. Every card that never names a
        radio goes on meaning the selected one, exactly as before."""
        want = request.args.get("rig") or (body or {}).get("rig") or ""
        return rig.link(str(want))

    def _radio_unknown(exc):
        want = request.args.get("rig") or ""
        return {"ok": False, "rig_id": want, "error": str(exc)}

    @app.get("/api/radio/state")
    @guard("radio")
    def radio_state():
        try:
            return jsonify(_radio().state())
        except rigsvc.RigError as exc:
            return jsonify(_radio_unknown(exc))

    @app.post("/api/radio/freq")
    @guard("radio")
    def radio_freq():
        b = request.get_json(silent=True) or {}
        try:
            return jsonify(_radio(b).set_freq(int(b.get("hz"))))
        except (TypeError, ValueError):
            return jsonify(error="hz must be an integer"), 400
        except Exception as exc:
            return jsonify(error=str(exc)), 502

    @app.post("/api/radio/mode")
    @guard("radio")
    def radio_mode():
        b = request.get_json(silent=True) or {}
        try:
            return jsonify(_radio(b).set_mode(b.get("mode", "USB"),
                                              int(b.get("width", 0))))
        except Exception as exc:
            return jsonify(error=str(exc)), 502

    @app.post("/api/radio/ptt")
    @guard("radio")
    def radio_ptt():
        b = request.get_json(silent=True) or {}
        try:
            return jsonify(_radio(b).set_ptt(bool(b.get("on"))))
        except Exception as exc:
            return jsonify(error=str(exc)), 502

    @app.get("/api/radio/meters")
    @guard("radio")
    def radio_meters():
        """The S-meter, or the power and SWR while transmitting.

        Its own endpoint rather than part of the state: a needle changes on
        every read and `radio.state` is published on change, so putting
        them together would wake every card on the board twice a second.
        Whoever draws a meter polls for it.
        """
        try:
            return jsonify(_radio().meters())
        except rigsvc.RigError as exc:
            return jsonify(_radio_unknown(exc))

    @app.post("/api/radio/vfo")
    @guard("radio")
    def radio_vfo():
        b = request.get_json(silent=True) or {}
        try:
            if b.get("swap"):
                return jsonify(_radio(b).swap_vfo())
            return jsonify(_radio(b).set_vfo(b.get("which", "A")))
        except Exception as exc:
            return jsonify(error=str(exc)), 502

    @app.post("/api/radio/split")
    @guard("radio")
    def radio_split():
        b = request.get_json(silent=True) or {}
        try:
            return jsonify(_radio(b).set_split(bool(b.get("on"))))
        except Exception as exc:
            return jsonify(error=str(exc)), 502

    # ---------------- the radios themselves -----------------------------
    # Separate from /api/radio/*, which is "talk to the live one". These are
    # "which radios exist and which is live", and are the board's own: a card
    # should not be able to point the operator's rig at a different port.
    @app.get("/api/rigs")
    def rigs_list():
        c = cfg.data.get("radio", {})
        exe = rigsvc.find_rigctld(c.get("rigctld_path", ""))
        return jsonify({
            "rigs": rig.rigs(), "active": c.get("active", ""),
            "max": rigsvc.MAX_RIGS, "backends": list(rigsvc.BACKENDS),
            "bauds": rigsvc.BAUDS, "ports": rigsvc.serial_ports(),
            "rigctld": exe, "rigctld_path": c.get("rigctld_path", ""),
            "state": rig.state(),
            # Which radios are open: the selected one, and any a rig tile
            # is driving by name.
            "open": rig.open_ids(),
            # Cached, so opening the sheet does not wait on PortAudio; the
            # Rescan button asks again.
            "audio": audiosvc.devices(),
        })

    @app.put("/api/rigs")
    def rigs_save():
        body = request.get_json(silent=True) or {}
        incoming = body.get("rigs")
        if not isinstance(incoming, list):
            return jsonify(error="rigs must be a list"), 400
        if len(incoming) > rigsvc.MAX_RIGS:
            return jsonify(error=f"at most {rigsvc.MAX_RIGS} radios"), 400
        c = cfg.data.setdefault("radio", {})
        c["rigs"] = [rigsvc.clean_rig(r) for r in incoming]
        if "rigctld_path" in body:
            c["rigctld_path"] = str(body.get("rigctld_path") or "").strip()
        want = body.get("active")
        cfg.save()
        # Close what was removed and reopen what was edited, leaving any
        # other radio a tile is driving alone; then reopen the selected
        # one, whose settings may be what just changed.
        rig.reconcile()
        state = rig.select(want if want is not None else c.get("active", ""))
        BUS.publish("config.changed", _safe_config(), source="host")
        return jsonify({"ok": True, "rigs": c["rigs"],
                        "active": c.get("active", ""), "state": state})

    @app.get("/api/audio/devices")
    def audio_devices():
        """The PC's sound devices, for assigning one to a radio.

        Enumeration happens off this thread with a timeout (see
        `services/audio.py`): PortAudio on Windows can take seconds or hang
        outright, and a waitress thread is not something to spend on a
        driver that may never answer.
        """
        fresh = request.args.get("refresh") in ("1", "true", "yes")
        return jsonify(audiosvc.devices(refresh=fresh))

    @app.post("/api/rigs/select")
    def rigs_select():
        want = (request.get_json(silent=True) or {}).get("id", "")
        return jsonify(rig.select(str(want)))

    @app.post("/api/rigs/test")
    def rigs_test():
        """Open one, ask it one question, close it again."""
        body = request.get_json(silent=True) or {}
        return jsonify(rig.test(rigsvc.clean_rig(body)))

    @app.get("/api/rigs/models")
    def rigs_models():
        """Every rig Hamlib supports, asked of Hamlib."""
        return jsonify(rigsvc.hamlib_models(
            cfg.data.get("radio", {}).get("rigctld_path", "")))

    @app.post("/api/rigs/omnirig/dialog")
    def rigs_omnirig_dialog():
        """Open OmniRig's own settings window.

        The rig type, port and baud rate live there, and two programs cannot
        share a serial port - so this opens theirs rather than offering a
        second set of fields that would disagree with it.
        """
        slot = int((request.get_json(silent=True) or {}).get("slot") or 1)
        try:
            back = rigsvc.OmniRigBackend(slot=slot)
            back.configure()
            return jsonify({"ok": True, **back.info()})
        except rigsvc.RigError as exc:
            return jsonify(ok=False, error=str(exc)), 502
        except Exception as exc:                    # noqa: BLE001 - reported
            return jsonify(ok=False, error=str(exc)), 502

    @app.get("/api/bands")
    def bands_list():
        """The band table, so the browser does not keep its own.

        Three copies had already drifted - 5.3 MHz was 60m to the logbook and
        out of band to the rig - so a fourth in JavaScript would just be a
        fourth answer.
        """
        return jsonify({"bands": bandsvc.as_json(), "names": bandsvc.NAMES})

    @app.get("/api/radio/modes")
    @guard("radio")
    def radio_modes():
        # The radio's own list where it can say: a fixed list offered
        # modes some radios refuse (CWR and PKTUSB through flrig, RTTY
        # through OmniRig) and none of the ones they do have.
        try:
            return jsonify(_radio().offered())
        except rigsvc.RigError:
            return jsonify(MODES)

    @app.get("/api/lookup/<call>")
    @guard("lookup")
    def lookup(call):
        # An explicit refresh is the operator asking, by hand, right now: it
        # is the one moment worth spending a login that was refused before.
        refresh = request.args.get("refresh") in ("1", "true", "yes")
        if refresh:
            look.retry_auth()
        res = dict(look.lookup(call, refresh=refresh))
        # ?grid= overrides the locator for this answer only. A logged QSO
        # carries the grid that was actually worked, which is not always where
        # the operator lives now - a portable activation, or someone who has
        # moved. The cached lookup is left alone.
        want = (request.args.get("grid") or "").strip().upper()
        if want and gridlib.valid(want) and want.upper() != (res.get("locator") or "").upper():
            res["locator"] = want
            res["locator_from"] = "log"
            res["approximate"] = False
        my_grid = cfg.data["station"].get("grid", "")
        if res.get("locator") and gridlib.valid(my_grid) \
                and gridlib.valid(res["locator"]):
            res["path"] = gridlib.distance_bearing(my_grid, res["locator"])
        # The flag comes from the prefix, not from the provider's country
        # name: providers spell countries differently and some give none.
        res["iso"] = dxcc.iso_for(res.get("callsign") or call)
        res["worked_before"] = log.worked_before(call)
        BUS.publish("lookup.result", res, source="host")
        return jsonify(res)

    @app.post("/api/lookup/test")
    @guard("lookup")
    def lookup_test():
        """Try the configured provider once, on purpose, and say what it said."""
        look.retry_auth()
        c = cfg.data["callsign_lookup"]
        call = (cfg.data["station"].get("callsign") or "W1AW").upper()
        try:
            res = look.lookup(call, refresh=True)
        except Exception as exc:                # noqa: BLE001 - reported, not raised
            return jsonify({"ok": False, "error": str(exc)}), 502
        if res.get("note"):
            return jsonify({"ok": False, "error": res["note"]}), 502
        return jsonify({"ok": True, "provider": c.get("provider", ""),
                        "source": res.get("source", ""), "callsign": call,
                        "name": res.get("name", ""),
                        "locator": res.get("locator", "")})

    @app.get("/api/lookup/cache")
    @guard("lookup")
    def lookup_cache_size():
        return jsonify({"entries": look.cache_size(),
                        "days": cfg.data["callsign_lookup"].get("cache_days", 30)})

    @app.delete("/api/lookup/cache")
    @guard("lookup")
    def lookup_cache_clear():
        """Forget every remembered lookup, for an answer that has gone stale."""
        return jsonify({"ok": True, "cleared": look.clear_cache()})

    @app.get("/api/space/aurora")
    @guard("space")
    def space_aurora():
        """NOAA's aurora forecast, cached here so every tile does not poll it.

        Public data, no account. Thinned to the cells that carry information -
        the raw grid is mostly zero.
        """
        try:
            threshold = max(1, min(100, int(request.args.get("threshold", 5))))
        except ValueError:
            threshold = 5
        # `grid=1` adds the whole field as one byte a cell, for drawing it as
        # an image rather than as a few thousand dots. Smaller than the
        # thresholded cells and it keeps the faint edge they cut off.
        grid = request.args.get("grid", "") in ("1", "true", "yes")
        return jsonify(aurora.get(threshold, grid=grid))

    @app.get("/api/space/drap")
    @guard("space")
    def space_drap():
        """D-region absorption: the highest frequency being absorbed.

        Zero over the whole planet is the normal, good case, so the answer
        carries `quiet` rather than leaving an empty list looking broken.
        """
        try:
            threshold = max(0.1, float(request.args.get("threshold", 1)))
        except ValueError:
            threshold = 1.0
        grid = request.args.get("grid", "") in ("1", "true", "yes")
        return jsonify(drap.get(threshold, grid=grid))

    @app.get("/api/space/solar")
    @guard("space")
    def space_solar():
        """SFI, sunspot number, A, K and the current X-ray flare class.

        The numbers along the top of the board. Three small NOAA files,
        cached for fifteen minutes: the flux and sunspot number are daily
        and Kp is three-hourly, so polling faster asks the same question
        many times for one answer.
        """
        return jsonify(solar.get(force=request.args.get("refresh") == "1"))

    @app.get("/api/space/muf")
    @guard("space")
    def space_muf():
        """Measured MUF and foF2 from the world's ionosondes.

        Points, not a field: the smooth MUF maps everyone knows are an
        interpolation of exactly these stations.
        """
        return jsonify(ionosondes.get())

    @app.post("/api/grid/locator")
    @guard("lookup")
    def grid_locator():
        """Coordinates to a Maidenhead locator.

        POST, not GET with a query string: this carries the operator's actual
        position, and a query string is the one place it would end up written
        down - in a log, in history, in a referer.
        """
        body = request.get_json(silent=True) or {}
        try:
            lat, lon = float(body["lat"]), float(body["lon"])
        except (KeyError, TypeError, ValueError):
            return jsonify(error="send lat and lon as numbers"), 400
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return jsonify(error=f"{lat},{lon} is not on Earth"), 400
        return jsonify(locator=gridlib.to_locator(lat, lon),
                       precision=6)

    @app.get("/api/grid/distance")
    @guard("lookup")
    def grid_distance():
        a = request.args.get("from") or cfg.data["station"].get("grid", "")
        b = request.args.get("to", "")
        if not a:
            return jsonify(error="no 'from' grid given and your station grid "
                                 "is not set (Settings -> station grid)"), 400
        try:
            return jsonify(gridlib.distance_bearing(a, b))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    def _flagged(rows):
        """Attach what can be worked out rather than stored: the country a
        callsign's prefix implies, and how far away it was.

        Derived at serve time on purpose. The prefix table improves, and the
        station's own grid can change - a log written last year should get
        today's answer to both, not the answer that was true when it was
        written.
        """
        mine = cfg.data["station"].get("grid", "")
        home = gridlib.valid(mine)
        for r in rows:
            r["iso"] = dxcc.iso_for(r.get("call", ""))
            r["km"] = None
            loc = (r.get("gridsquare") or "").strip()
            if home and loc and gridlib.valid(loc):
                try:
                    r["km"] = gridlib.distance_bearing(mine, loc)["km"]
                except ValueError:
                    pass
        return rows

    @app.get("/api/log")
    @guard("log")
    def log_list():
        q = request.args.get("q")
        return jsonify(_flagged(log.search(q) if q else log.recent(
            int(request.args.get("limit", 25)))))

    @app.get("/api/log/page")
    @guard("log")
    def log_page():
        def num(name, fallback):
            try:
                return int(request.args.get(name, fallback))
            except (TypeError, ValueError):
                return fallback
        # 0 means "no limit": the table offers an All choice, and a log that
        # fits on one page should not be paged.
        limit = num("limit", 30)
        got = log.page(request.args.get("q", ""),
                       limit if limit > 0 else 10 ** 7, num("offset", 0))
        got["rows"] = _flagged(got["rows"])
        return jsonify(got)

    @app.post("/api/log")
    @guard("log")
    def log_add():
        try:
            return jsonify(log.add(request.get_json(silent=True) or {}))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    @app.delete("/api/log/<int:qso_id>")
    @guard("log")
    def log_del(qso_id):
        log.delete(qso_id)
        return jsonify(ok=True)

    @app.get("/api/log/stats")
    @guard("log")
    def log_stats():
        return jsonify(log.stats())

    @app.get("/api/log/adif")
    @guard("log")
    def log_adif():
        body = log.export_adif(cfg.data["station"].get("callsign", ""))
        return Response(body, mimetype="text/plain", headers={
            "Content-Disposition": 'attachment; filename="hamdash.adi"'})

    @app.post("/api/log/adif")
    @guard("log")
    def log_adif_import():
        # Counts, not one number: importing the same file twice should say
        # "nothing new" rather than looking like it did the work again.
        res = log.import_adif(request.get_data(as_text=True))
        return jsonify(imported=res["added"], **res)

    # ---------------- logbook sync -------------------------------------
    def _lotw() -> Lotw:
        c = cfg.data.get("logbook_sync", {})
        return Lotw(c.get("lotw_user", ""), c.get("lotw_password", ""),
                    c.get("tqsl_path", ""), c.get("station_location", ""))

    def _qrz() -> QrzLogbook:
        return QrzLogbook(cfg.data.get("logbook_sync", {}).get("qrz_api_key", ""))

    def _iso(yyyymmdd: str) -> str:
        """The UI's YYYYMMDD as the ISO instant WRL asks for.

        LoTW and QRZ take the ADIF form; World Radio League keeps one instant
        rather than a date and a time, so the conversion lives here rather
        than making the form ask twice for the same thing.
        """
        d = "".join(ch for ch in str(yyyymmdd or "") if ch.isdigit())
        return f"{d[:4]}-{d[4:6]}-{d[6:8]}T00:00:00Z" if len(d) >= 8 else ""

    def _wrl() -> WrlLogbook:
        c = cfg.data.get("logbook_sync", {})
        return WrlLogbook(c.get("wrl_api_key", ""), c.get("wrl_logbook_id", ""))

    @app.get("/api/log/sync")
    @guard("log")
    def sync_state():
        c = cfg.data.get("logbook_sync", {})
        lotw = _lotw()
        newest = log.max_id()

        def pending(service):
            return len(log.unheld(service, marker=int(
                c.get(f"{service}_pushed_id") or 0)))
        return jsonify({
            "state": syncer.state,
            "newest_id": newest,
            "lotw": {
                "configured": bool(c.get("lotw_user") and c.get("lotw_password")),
                # Push is a separate capability, not a separate credential:
                # LoTW only takes signed uploads and TQSL is what signs them.
                "can_push": bool(lotw.tqsl()),
                "tqsl": lotw.tqsl() or "",
                "pushed_id": int(c.get("lotw_pushed_id") or 0),
                "pending": pending("lotw"),
            },
            "qrz": {"configured": bool(c.get("qrz_api_key")),
                    "pushed_id": int(c.get("qrz_pushed_id") or 0),
                    "pending": pending("qrz")},
            "wrl": {"configured": bool(c.get("wrl_api_key")),
                    "pushed_id": int(c.get("wrl_pushed_id") or 0),
                    "pending": pending("wrl")},
        })

    @app.post("/api/log/sync/<service>/<direction>")
    @guard("log")
    def sync_run(service, direction):
        body = request.get_json(silent=True) or {}
        since = str(body.get("since") or "").strip()
        # Uploads default to counting rather than sending. The far end has no
        # undo, and "push my log" to a logbook with ten years in it is not
        # something to find out you meant differently afterwards.
        dry_run = bool(body.get("dry_run", True))
        # A push sends what that service does not already have - not pulled
        # from it, not pushed to it (`Logbook.unheld`), so a log that came
        # *from* a service is never offered back to it. `since` narrows a
        # manual push to a date range; the automatic upload asks with
        # `new_only` and no range. The old per-service marker in config
        # still counts as "pushed up to here".
        new_only = bool(body.get("new_only"))
        mine = cfg.data["station"].get("callsign", "")

        def to_send(service):
            mark = int(cfg.data.get("logbook_sync", {})
                       .get(f"{service}_pushed_id") or 0)
            return log.unheld(service, since="" if new_only else since,
                              marker=mark)

        def wrl_already(book, rows) -> tuple[list[dict], int]:
            """Drop the contacts World Radio League already has.

            QRZ refuses a duplicate. WRL stores it, flags it `isDuplicate`
            and answers success - so a push that relies on the far end to
            dedupe, as the QRZ one does, adds another copy of the log every
            time it is run. Measured on a real account: 193 records of 87
            QSOs, from three pushes. Ask what is there first, and match it
            the way the importer would.
            """
            if not rows:
                return rows, 0
            syncer.note("checking what World Radio League already has…")
            theirs: dict[tuple, list[dict]] = {}
            for c in book.contacts():
                q = as_qso(c)
                theirs.setdefault((q.get("call"), q.get("qso_date")), []).append(q)
            have = {r["id"] for r in rows if any(
                qso_gap(r, t) is not None for t in theirs.get(
                    (str(r.get("call") or "").upper(), r.get("qso_date")), []))}
            log.mark_held("wrl", have)
            return [r for r in rows if r["id"] not in have], len(have)

        def _pulled(res: dict, where: str) -> dict:
            """The same ending for all three pulls.

            Including the bus event: a pull that imported contacts has
            changed the log, and `log.sync` only moves the status line -
            so without this the table sat stale behind a sync that had
            plainly just worked.
            """
            res["message"] = (f"{res['added']} new, {res['updated']} updated, "
                              f"{res['skipped']} already had")
            if res.get("repeats"):
                # Said, because the alternative is a count bigger than the
                # log - which reads as something here going wrong.
                total = sum(res[k] for k in
                            ("added", "updated", "skipped", "repeats"))
                res["message"] += (f" - {where} sent {total} records, "
                                   f"{res['repeats']} of them extra copies "
                                   f"of the same QSOs")
            return res

        def pull_lotw():
            text = _lotw().pull(since=since, owncall=mine)
            res = log.import_adif(text, held_by="lotw")
            return _pulled(res, "LoTW")

        def pull_qrz():
            res = log.import_adif(_qrz().pull(), held_by="qrz")
            return _pulled(res, "QRZ")

        def push_lotw():
            rows = to_send("lotw")
            if dry_run:
                return {"would_send": len(rows), "dry_run": True,
                        "message": f"{len(rows)} QSOs would go to TQSL"
                                   f"{' from ' + since if since else ''}. "
                                   f"Untick dry run to send them."}
            if not rows:
                return {"sent": 0, "message": "nothing to send"}
            adif = "\n".join(log.export_adif_record(r, my_callsign=mine)
                             for r in rows)
            out = _lotw().push("<EOH>\n" + adif + "\n")
            log.mark_held("lotw", [r["id"] for r in rows])
            out["message"] = f"TQSL accepted {len(rows)} QSOs"
            return out

        def push_qrz():
            rows = to_send("qrz")
            if dry_run:
                return {"would_send": len(rows), "dry_run": True,
                        "message": f"{len(rows)} QSOs would be sent to QRZ"
                                   f"{' from ' + since if since else ''}. "
                                   f"Untick dry run to send them."}
            book, sent, failed = _qrz(), 0, []
            total = len(rows)
            for i, rec in enumerate(rows):
                # No rate pause here, but it is still one request per
                # contact: a few hundred QSOs is minutes of silence.
                syncer.note(f"sending {i + 1} of {total}…")
                one = log.export_adif_record(rec, my_callsign=mine)
                try:
                    book.push_record(one)
                    sent += 1
                    log.mark_held("qrz", [rec["id"]])
                except SyncError as exc:
                    # QRZ rejects a QSO it already has. That is the normal
                    # case on a re-run, not a failure worth stopping for -
                    # and it is QRZ saying it holds this one.
                    if "duplicate" in str(exc).lower():
                        log.mark_held("qrz", [rec["id"]])
                        continue
                    failed.append(f"{rec.get('call')}: {exc}")
                    if len(failed) > 20:
                        break
            return {"sent": sent, "failed": failed,
                    "message": f"{sent} sent"
                               + (f", {len(failed)} refused" if failed else "")}

        def pull_wrl():
            res = log.import_adif(_wrl().pull(since=_iso(since)), held_by="wrl")
            return _pulled(res, "World Radio League")

        def push_wrl():
            book = _wrl()
            # In a dry run too: a count that includes what is already
            # there is the number that misled in the first place.
            rows, there = wrl_already(book, to_send("wrl"))
            already = f"{there} already on World Radio League. " if there else ""
            if dry_run:
                return {"would_send": len(rows), "dry_run": True,
                        "already": there,
                        "message": f"{already}{len(rows)} QSOs would be sent "
                                   f"to World Radio League"
                                   f"{' from ' + since if since else ''}. "
                                   f"Untick dry run to send them."}
            # One contact per request, 60 a minute: their API has no bulk
            # endpoint and says so - a whole log belongs in their own ADIF
            # import. Pacing here keeps an ordinary push inside the budget
            # instead of earning a 429 halfway through.
            sent, dupes, failed = 0, 0, []
            total = len(rows)
            for i, rec in enumerate(rows):
                if i:
                    time.sleep(book.WRITE_PAUSE)
                # Their rate limit makes this minutes long, so it has to
                # say where it has got to: "working…" for three minutes
                # is indistinguishable from stuck, and was reported as
                # stuck while the push was working perfectly.
                syncer.note(f"sending {i + 1} of {total}…")
                try:
                    out = book.push_record(rec, my_callsign=mine)
                    sent += 1
                    dupes += 1 if out.get("duplicate") else 0
                    log.mark_held("wrl", [rec["id"]])
                except SyncError as exc:
                    failed.append(f"{rec.get('call')}: {exc}")
                    # A rate limit will not clear by trying harder, and the
                    # rest of the log is still here for the next run.
                    if "rate limiting" in str(exc) or len(failed) > 20:
                        break
            return {"sent": sent, "failed": failed, "already": there,
                    "message": f"{sent} sent"
                               + (f", {there} already there" if there else "")
                               + (f", {dupes} stored again as duplicates"
                                  if dupes else "")
                               + (f", {len(failed)} refused" if failed else "")}

        def test_wrl():
            return _wrl().test()

        def test_lotw():
            return _lotw().test()

        def test_qrz():
            return _qrz().test()

        jobs = {("lotw", "pull"): pull_lotw, ("qrz", "pull"): pull_qrz,
                ("wrl", "pull"): pull_wrl,
                ("lotw", "push"): push_lotw, ("qrz", "push"): push_qrz,
                ("wrl", "push"): push_wrl,
                ("lotw", "test"): test_lotw, ("qrz", "test"): test_qrz,
                ("wrl", "test"): test_wrl}
        fn = jobs.get((service, direction))
        if fn is None:
            return jsonify(error=f"no {direction} for {service}"), 404
        try:
            return jsonify(syncer.start(f"{service} {direction}", fn))
        except SyncError as exc:
            return jsonify(error=str(exc)), 409

    @app.get("/api/bus/stats")
    def bus_stats():
        return jsonify(subscribers=BUS.subscribers, limit=MAX_SUBSCRIBERS,
                       full=BUS.full())

    @app.get("/api/health")
    def health():
        # The poller's last reading, never `rig.state()`: an unreachable
        # radio made this take 2-4 s, and the launcher waits on it.
        radio = rig.last_state()
        return jsonify(ok=True, cards=len(cards),
                       running=sum(1 for w in sup.workers.values()
                                   if w.status == "running"),
                       wedged=[w.card.id for w in sup.workers.values()
                               if w.status == "wedged"],
                       radio=(radio or {}).get("ok"))

    # ---- problem reports -------------------------------------------------
    # Debug logging, the read-only radio check and the report zip. See
    # services/diagnostics.py. Nothing here sends anything anywhere: the
    # report is written to disk and the operator attaches it to an issue.
    def _from_here() -> bool:
        return is_this_machine(request.remote_addr or "")

    def _not_here():
        # The report is logs and config gathered into one file - the same
        # rule as /api/shutdown: not something a browser elsewhere on the
        # network should be able to collect by loading a URL.
        return jsonify(
            error="problem reports can only be made on the machine hamdash "
                  "is running on - open the board there to make one",
            asked_from=request.remote_addr or ""), 403

    def _known_secrets() -> list[str]:
        out = [str((cfg.data.get(sec) or {}).get(k) or "") for sec, k in SECRETS]
        for entry in cfg.entries():
            card = cards.get(entry.get("card"))
            if not card:
                continue
            for f in card.schema():
                if f["type"] == "secret":
                    out.append(str((entry.get("settings") or {})
                                   .get(f["name"]) or ""))
        return [x for x in out if x.strip()]

    def _report_info() -> dict:
        import platform
        workers = {}
        for cid, w in sup.workers.items():
            workers[cid] = {"status": w.status, "restarts": w.restarts,
                            "output": list(w.log[-60:])}
        try:
            sound = audiosvc.devices()
        except Exception as exc:                    # noqa: BLE001 - reported
            sound = {"error": str(exc)}
        try:
            from importlib.metadata import version
            pyweb = version("pywebview")
        except Exception:                           # noqa: BLE001
            pyweb = "not installed"
        links = {}
        for rid in rig.open_ids():
            try:
                links[rid] = rig.link(rid).last
            except Exception as exc:                # noqa: BLE001 - reported
                links[rid] = {"error": str(exc)}
        return {
            "hamdash": __version__,
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "machine": platform.machine(),
            "frozen": bool(getattr(sys, "frozen", False)),
            "pywebview": pyweb,
            "native_window": in_window(),
            "listening": host_url,
            "debug_logging": diagnostics.debug_on(),
            "radios": {"selected": rig.selected_id(), "open": rig.open_ids(),
                       "entries": rig.rigs(), "last_state": links,
                       "last_check": rig.last_probe},
            "sound_devices": sound,
            "cards": workers,
            "board": [{"card": e.get("card")} for e in cfg.entries()],
            "bus": {"subscribers": BUS.subscribers, "limit": MAX_SUBSCRIBERS},
            "config": _safe_config(),
        }

    @app.get("/api/diag")
    def diag_status():
        folder = cfg.home / diagnostics.REPORT_DIR
        reports = sorted(p.name for p in folder.glob("hamdash-report-*.zip")) \
            if folder.exists() else []
        return jsonify(debug=diagnostics.debug_on(),
                       debug_files=[p.name for p in diagnostics.debug_files(cfg.home)],
                       reports=reports, here=_from_here(),
                       issues=diagnostics.ISSUES_URL)

    @app.post("/api/diag/radio-check")
    def diag_radio_check():
        """Test my radio: reads only. It never sets, and never keys."""
        body = request.get_json(silent=True) or {}
        try:
            return jsonify(rig.probe(body.get("rig") or request.args.get("rig")))
        except rigsvc.RigError as exc:
            return jsonify(error=str(exc)), 400

    @app.post("/api/diag/report")
    def diag_report():
        if not _from_here():
            return _not_here()
        data = diagnostics.build_report(cfg.home, _report_info(),
                                        secrets=_known_secrets())
        path = diagnostics.write_report(cfg.home, data)
        LOG.info("problem report written: %s (%d kB)", path, len(data) // 1024)
        return jsonify(ok=True, name=path.name, path=str(path),
                       folder=str(path.parent), size=len(data),
                       issue=diagnostics.issue_url(
                           __version__, sys.platform,
                           (rig.active() or {}).get("backend", "")))

    sender = diagnostics.Sender()

    def _report_meta() -> dict:
        import platform
        r = rig.active() or {}
        radio = " via ".join(x for x in (str(r.get("name") or ""),
                                          str(r.get("backend") or "")) if x)
        return {"version": __version__,
                "platform": f"{platform.system()} {platform.release()}".strip(),
                "radio": radio}

    @app.post("/api/diag/send")
    def diag_send():
        """Make a report and send it to the project, for an operator with
        no GitHub account. Only when they press Send - the sheet says what
        goes first - and only from this machine, like making one. The
        upload runs on its own thread; GET says how it went."""
        if not _from_here():
            return _not_here()
        body = request.get_json(silent=True) or {}
        data = diagnostics.build_report(cfg.home, _report_info(),
                                        secrets=_known_secrets())
        path = diagnostics.write_report(cfg.home, data)
        if not sender.start(path, _report_meta(), str(body.get("note") or "")):
            return jsonify(ok=False, error="a report is already being sent"), 409
        LOG.info("problem report %s (%d kB) sending", path.name, len(data) // 1024)
        return jsonify({**sender.status(), "ok": True, "name": path.name,
                        "size": len(data), "folder": str(path.parent)})

    @app.get("/api/diag/send")
    def diag_send_status():
        if not _from_here():
            return _not_here()
        return jsonify(sender.status())

    @app.get("/api/diag/report/<name>")
    def diag_report_file(name):
        if not _from_here():
            return _not_here()
        folder = cfg.home / diagnostics.REPORT_DIR
        if not diagnostics.REPORT_NAME.fullmatch(name) or \
                not (folder / name).is_file():
            abort(404)
        return send_from_directory(folder, name, as_attachment=True)

    @app.post("/api/diag/reveal")
    def diag_reveal():
        """Open the reports folder in the file manager, on this machine."""
        if not _from_here():
            return _not_here()
        folder = cfg.home / diagnostics.REPORT_DIR
        folder.mkdir(parents=True, exist_ok=True)
        try:
            diagnostics.reveal(folder)
        except Exception as exc:                    # noqa: BLE001 - reported
            return jsonify(error=f"could not open {folder}: {exc}",
                           folder=str(folder)), 500
        return jsonify(ok=True, folder=str(folder))

    @app.post("/api/shutdown")
    def shutdown_now():
        """Stop the app properly, from the machine it is running on.

        Without this, a headless instance on Windows can only be killed,
        and a kill cannot be caught: the signal handlers never run, the
        cards are not stopped and - the part with consequences outside
        the computer - `rig.stop()` never takes the transmitter off the
        air. A window can be asked to close; `--browser` has no window,
        which is the normal case for a board somebody operates remotely.

        **Only from this machine.** Not a security control - nothing here
        is authenticated, and an operator who wanted one would say so -
        but stopping the station is not something a browser on the far
        side of the house should be able to do by loading a URL, and the
        local check costs nothing and needs no configuration.
        """
        who = request.remote_addr or ""
        if not is_this_machine(who):
            return jsonify(
                error="hamdash can only be stopped from the machine it is "
                      "running on; press Ctrl-C in its window, or run "
                      "`python run.py --stop` there",
                asked_from=who), 403
        if on_quit is None:
            return jsonify(error="this instance has no way to stop itself"), 501

        def bye():
            # Answer first, then close. The order matters: the caller is
            # told it worked rather than seeing the connection drop and
            # having to guess whether it did.
            #
            # `on_quit` owns ending the process as well as closing things
            # down, and that is deliberate: ending it is the launcher's
            # business, not the app's. It was `os._exit(0)` here, which
            # worked and also meant the test suite killed itself the
            # moment it exercised this route - exit code 0, no summary
            # line, every later test silently not run.
            time.sleep(0.25)
            on_quit()

        threading.Thread(target=bye, daemon=True, name="shutdown").start()
        return jsonify(ok=True, stopping=True)

    def shutdown():
        sup.stop_all()
        rig.stop()
        wsjtx.stop()
        pskr.stop()
        wsprnet.stop()

    return app, shutdown


def _make_lookup(cfg) -> Lookup:
    c = cfg.data["callsign_lookup"]
    return Lookup(c.get("provider", "callook"), c.get("user", ""),
                  c.get("password", ""), cache_path=cfg.db_path,
                  cache_days=c.get("cache_days", 30),
                  account=c.get("account", ""))


# The tile is where somebody writing a card is looking when it does not
# work, so it is where the reason belongs - not only in the log, which they
# have to be told exists before it helps.
#
# **Escape it.** This is a card own output rendered by the *host*, on the
# host origin. Unescaped, a traceback "in <module>" is read as a tag and
# silently vanishes - the single most useful word on the line - and anything
# a card prints that contains a script tag would run.
def _page(body: str, refresh: int = 0) -> str:
    bits = ["<!doctype html><meta charset=utf-8>",
            "<link rel=stylesheet href=/static/css/app.css>"]
    if refresh:
        bits.append(f"<meta http-equiv=refresh content={refresh}>")
    bits.append("<style>body{font:13px system-ui,sans-serif;padding:14px;"
                "margin:0}pre{font:12px/1.45 ui-monospace,monospace;"
                "white-space:pre-wrap;word-break:break-word;margin:8px 0;"
                "padding:8px;background:var(--panel-2);border-radius:6px;"
                "max-height:60vh;overflow:auto}"
                ".why{color:var(--alert);font-weight:600;margin:0}"
                ".hint{color:var(--muted);margin:6px 0 0}</style>")
    bits.append(body)
    return "".join(bits)


def _card_error(card):
    return _page(
        f'<p class="why">{escape(card.id)} cannot load</p>'
        f"<pre>{escape(card.error)}</pre>"
        f'<p class="hint">Its manifest is {escape(str(card.path))}'
        f"/card.json. Fix it, then Cards &rarr; Rescan.</p>")


def _starting(worker):
    return _page(
        f'<p class="hint">Starting {escape(worker.card.id)}&hellip;</p>',
        refresh=1)


def _worker_down(worker, home=""):
    """A card that will not run, said where its author is looking.

    It refreshes while the supervisor is still going to try again, so a card
    that gets fixed comes back on its own; once it has given up there is
    nothing to wait for and the page stops reloading itself.
    """
    tail = ("\n".join(worker.log[-20:]) or "(no output)")
    coming_back = not worker.status.startswith("failed")
    log = f"{home}/hamdash.log" if home else "hamdash.log"
    return _page(
        f'<p class="why">{escape(worker.card.id)} is '
        f"{escape(worker.status)}</p>"
        f"<pre>{escape(tail)}</pre>"
        f'<p class="hint">'
        + ("Fix it and it will come back by itself. " if coming_back else
           "It has stopped trying. Fix it, then restart hamdash. ")
        + f"Everything it prints also goes to {escape(log)}.</p>",
        refresh=5 if coming_back else 0)

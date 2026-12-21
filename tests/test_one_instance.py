"""One hamdash per config directory: a second launch shows the first.

A click on the icon while the board runs used to start a second copy on
the same settings - two writers on one log, two claims on WSJT-X's port,
every PSK Reporter spot uploaded twice, and a running.json that pointed
`--stop` at the wrong one. Now a launch that finds a board answering for
its config brings that board's window forward, or, for a board running
headless (`--server`), opens a window onto it that closes on its own.

Run with:  python -m unittest discover -s tests
"""
import ast
import json
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import run                                              # noqa: E402
from hamdash import app as app_module                   # noqa: E402
from hamdash.app import create_app                      # noqa: E402
from hamdash.config import Config                       # noqa: E402

HERE = {"REMOTE_ADDR": "127.0.0.1"}
ELSEWHERE = {"REMOTE_ADDR": "203.0.113.7"}


def a_host(**kw):
    home = Path(tempfile.mkdtemp(prefix="hamdash-one-"))
    (home / "config.json").write_text(json.dumps({"radio": {"mock": True}}),
                                      encoding="utf-8")
    (home / "layout.json").write_text("[]", encoding="utf-8")
    app, _ = create_app(Config(home), port=8765, **kw)
    return home, app.test_client()


class TestAWindowOntoTheBoard(unittest.TestCase):
    """Pop-outs are chosen from /api/shell (invariant 2): in a window onto
    a headless board the answer has to be native, or a pop-out falls back
    to window.open and escapes to the operating system."""

    def setUp(self):
        self.home, self.client = a_host(native=False)
        self.addCleanup(shutil.rmtree, self.home, True)

    def native(self):
        return self.client.get("/api/shell").get_json()["native"]

    def say(self, on, where=HERE):
        return self.client.post("/api/shell/viewer", json={"id": "v1", "on": on},
                                environ_overrides=where)

    def test_headless_is_a_browser_until_a_window_says_it_is_there(self):
        self.assertFalse(self.native())
        self.assertEqual(self.say(True).status_code, 200)
        self.assertTrue(self.native())
        self.say(False)
        self.assertFalse(self.native())

    def test_a_window_that_stops_renewing_lapses(self):
        """One that crashed cannot leave the board saying native for ever."""
        clock = [1000.0]
        with mock.patch.object(app_module.time, "monotonic", lambda: clock[0]):
            self.say(True)
            clock[0] += app_module.VIEWER_LEASE - 1
            self.assertTrue(self.native())
            clock[0] += 2
            self.assertFalse(self.native())

    def test_it_renews_well_inside_the_lease(self):
        self.assertLessEqual(app_module.VIEWER_RENEW * 2, app_module.VIEWER_LEASE)

    def test_only_from_this_machine(self):
        self.assertEqual(self.say(True, ELSEWHERE).status_code, 403)
        self.assertFalse(self.native())


class TestBringingTheWindowForward(unittest.TestCase):
    def test_the_board_with_a_window_shows_it(self):
        shown = []
        home, client = a_host(native=True, on_front=lambda: shown.append(1) or True)
        self.addCleanup(shutil.rmtree, home, True)
        r = client.post("/api/window/front", environ_overrides=HERE)
        self.assertEqual((r.get_json()["window"], shown), (True, [1]))

    def test_a_headless_board_says_it_has_none(self):
        home, client = a_host(native=False)
        self.addCleanup(shutil.rmtree, home, True)
        r = client.post("/api/window/front", environ_overrides=HERE)
        self.assertFalse(r.get_json()["window"])

    def test_only_from_this_machine(self):
        home, client = a_host(native=True, on_front=lambda: True)
        self.addCleanup(shutil.rmtree, home, True)
        r = client.post("/api/window/front", environ_overrides=ELSEWHERE)
        self.assertEqual(r.status_code, 403)


class _Ping(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/api/ping" else 404)
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, *a):
        pass


class TestFindingTheRunningBoard(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="hamdash-one-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.cfg = SimpleNamespace(home=self.home)

    def note(self, port):
        (self.home / run.RUNNING).write_text(json.dumps(
            {"pid": 1, "port": port, "url": f"http://127.0.0.1:{port}"}))

    def test_no_note_is_nothing_running(self):
        self.assertIsNone(run.find_running(self.cfg))

    def test_a_note_nobody_answers_is_not_an_instance(self):
        """What a killed copy leaves behind."""
        self.note(run.free_port())
        self.assertIsNone(run.find_running(self.cfg))

    def test_one_that_answers_is(self):
        srv = HTTPServer(("127.0.0.1", 0), _Ping)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.note(srv.server_port)
        self.assertEqual(run.find_running(self.cfg),
                         f"http://127.0.0.1:{srv.server_port}")


class TestTheLauncher(unittest.TestCase):
    def main_src(self):
        for node in ast.walk(ast.parse((ROOT / "run.py").read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef) and node.name == "main":
                return ast.unparse(node)
        self.fail("run.py has no main()")

    def test_it_looks_before_it_builds_anything(self):
        """Before the port check and before create_app: a second copy must
        not start cards, take WSJT-X's port or write the note."""
        src = self.main_src()
        at = src.index("find_running(cfg)")
        for later in ("why_not_bindable(", "create_app(", "note_running("):
            self.assertLess(at, src.index(later), later)

    def test_a_second_server_is_refused_by_name(self):
        src = self.main_src()
        self.assertIn("if running and args.browser:", src)
        self.assertIn("already running for", src)

    def test_server_is_the_headless_switch(self):
        self.assertIn("args.browser = args.browser or args.server", self.main_src())

    def test_a_window_found_is_brought_forward_not_doubled(self):
        posted = []

        def post(url, body=None, timeout=3):
            posted.append(url)
            return {"ok": True, "window": True}
        with mock.patch.object(run, "_post", post), \
                mock.patch.object(run, "open_viewer") as viewer:
            self.assertEqual(run.show_running("http://127.0.0.1:4444", None), 0)
        self.assertEqual(posted, ["http://127.0.0.1:4444/api/window/front"])
        viewer.assert_not_called()

    def test_a_headless_board_gets_a_window_onto_it(self):
        with mock.patch.object(run, "_post", return_value={"window": False}), \
                mock.patch.object(run, "open_viewer", return_value=0) as viewer:
            run.show_running("http://127.0.0.1:4444", "cfg")
        viewer.assert_called_once_with("http://127.0.0.1:4444", "cfg")

    def test_the_viewer_starts_nothing_of_the_host(self):
        """It is a window and nothing else: no server, no cards, no radio."""
        for node in ast.walk(ast.parse((ROOT / "run.py").read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef) and node.name == "open_viewer":
                src = ast.unparse(node)
                break
        for absent in ("create_app", "wsgi_serve", "note_running", "Supervisor"):
            self.assertNotIn(absent, src)
        self.assertLess(src.index("say(True)"), src.index("make_window("),
                        "the page asks /api/shell as it loads")


if __name__ == "__main__":
    unittest.main()

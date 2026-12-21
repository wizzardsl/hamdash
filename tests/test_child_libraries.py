"""Programs hamdash starts get the system's libraries, not the bundle's.

A frozen Linux build's LD_LIBRARY_PATH points at its _internal folder, and
TQSL started with it died on every LoTW push ("Failed loading SDL3
library", exit -6). run.restore_system_libraries puts the variable back as
it was before the bootloader touched it, for every child at once.

Run with:  python -m unittest discover -s tests
"""
import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import run                                              # noqa: E402

BUNDLE = "/opt/hamdash/_internal"


class TestRestore(unittest.TestCase):
    def test_the_bundle_is_taken_out_when_there_was_nothing_before(self):
        env = {"LD_LIBRARY_PATH": BUNDLE, "HOME": "/home/x"}
        run.restore_system_libraries(env, frozen=True)
        self.assertEqual(env, {"HOME": "/home/x"})

    def test_what_the_operator_had_set_comes_back(self):
        env = {"LD_LIBRARY_PATH": BUNDLE, "LD_LIBRARY_PATH_ORIG": "/usr/local/lib"}
        run.restore_system_libraries(env, frozen=True)
        self.assertEqual(env, {"LD_LIBRARY_PATH": "/usr/local/lib"})

    def test_from_source_nothing_is_touched(self):
        env = {"LD_LIBRARY_PATH": "/somewhere"}
        run.restore_system_libraries(env, frozen=False)
        self.assertEqual(env, {"LD_LIBRARY_PATH": "/somewhere"})


class TestSystemGtk(unittest.TestCase):
    """The Linux build leaves GTK to the system (hamdash.spec), so what
    PyInstaller's GTK hooks aim at the bundle is taken back off."""

    def test_the_hooks_pointers_into_the_bundle_go(self):
        b = "/opt/hamdash/_internal"
        env = {"GI_TYPELIB_PATH": b + "/gi_typelibs",
               "GDK_PIXBUF_MODULE_FILE": b + "/lib/gdk-pixbuf/loaders.cache",
               "GTK_DATA_PREFIX": b, "GTK_PATH": b, "GIO_MODULE_DIR": b + "/gio_modules",
               "XDG_DATA_DIRS": b + "/share:/usr/share/ubuntu:/usr/share/",
               "HOME": "/home/x"}
        run.use_system_gtk(env, bundle=b, linux=True)
        self.assertEqual(env, {"XDG_DATA_DIRS": "/usr/share/ubuntu:/usr/share/",
                               "HOME": "/home/x"})

    def test_a_setting_of_the_operators_own_is_kept(self):
        env = {"GTK_PATH": "/usr/lib/gtk-extra"}
        run.use_system_gtk(env, bundle="/opt/hamdash/_internal", linux=True)
        self.assertEqual(env, {"GTK_PATH": "/usr/lib/gtk-extra"})

    def test_other_platforms_and_source_runs_are_left_alone(self):
        env = {"GTK_PATH": "/opt/hamdash/_internal"}
        run.use_system_gtk(env, bundle="/opt/hamdash/_internal", linux=False)
        run.use_system_gtk(env, bundle="", linux=True)
        self.assertEqual(env, {"GTK_PATH": "/opt/hamdash/_internal"})

    def test_the_spec_leaves_the_gtk_stack_out_on_linux(self):
        spec = (ROOT / "hamdash.spec").read_text(encoding="utf-8")
        for needle in ('"libwebkit2gtk-4.1.so.0"', '"libgirepository-1.0.so.1"',
                       '"libgirepository-2.0.so.0"',
                       "gio/modules", "gdk-pixbuf-2.0", '"gi_typelibs"',
                       "a.binaries = [b for b in a.binaries if not _system_supplies"):
            self.assertIn(needle, spec)


class TestItRunsFirst(unittest.TestCase):
    def test_main_restores_before_anything_can_start_a_program(self):
        """Before the card runner too: nothing is spawned earlier, and a
        card that starts a program of its own needs the same."""
        tree = ast.parse((ROOT / "run.py").read_text(encoding="utf-8"))
        main = next(n for n in tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "main")
        calls = [n.value.func.id for n in main.body
                 if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
                 and isinstance(n.value.func, ast.Name)]
        self.assertEqual(calls[:3], ["ensure_streams", "restore_system_libraries",
                                     "use_system_gtk"])


if __name__ == "__main__":
    unittest.main()

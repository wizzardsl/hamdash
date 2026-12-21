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
        self.assertEqual(calls[:2], ["ensure_streams", "restore_system_libraries"])


if __name__ == "__main__":
    unittest.main()

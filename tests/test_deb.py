"""The Linux .deb: what goes where, and that CI still installs it.

Built from a stand-in for the PyInstaller folder, so it runs anywhere;
where dpkg-deb exists the archive itself is built and read back. CI builds
the real one and installs, runs, upgrades and removes it with apt
(.github/workflows/build.yml) - this keeps that step from quietly going.

Run with:  python -m unittest discover -s tests
"""
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import make_deb                                         # noqa: E402

try:
    import numpy  # noqa: F401
    HAVE_NUMPY = True
except ImportError:
    HAVE_NUMPY = False


def fake_dist(where: Path) -> Path:
    d = where / "dist"
    (d / "_internal").mkdir(parents=True)
    (d / "hamdash").write_text("#!/bin/sh\necho hamdash\n")
    (d / "hamdash").chmod(0o700)
    (d / "_internal" / "libsomething.so").write_text("x")
    (d / "_internal" / "libsomething.so").chmod(0o660)
    return d


class TestTheLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="hamdash-deb-"))
        cls.root = make_deb.stage(fake_dist(cls.tmp), cls.tmp / "pkg",
                                  "1.7.1", icons=HAVE_NUMPY)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def fields(self) -> dict:
        out = {}
        for line in (self.root / "DEBIAN/control").read_text().splitlines():
            if line and not line.startswith(" ") and ":" in line:
                k, v = line.split(":", 1)
                out[k] = v.strip()
        return out

    def test_the_control_file(self):
        f = self.fields()
        self.assertEqual((f["Package"], f["Version"], f["Architecture"],
                          f["Section"]), ("hamdash", "1.7.1", "amd64", "hamradio"))
        for dep in ("gir1.2-webkit2-4.1", "gir1.2-gtk-3.0", "libgirepository-1.0-1",
                    "libportaudio2", "libc6 (>= 2.39)"):
            self.assertIn(dep, f["Depends"])
        self.assertGreater(int(f["Installed-Size"]), 0)

    def test_the_build_goes_in_opt_as_it_is(self):
        self.assertTrue((self.root / "opt/hamdash/hamdash").is_file())
        self.assertTrue((self.root / "opt/hamdash/_internal/libsomething.so").is_file())

    def test_the_command_runs_the_real_binary(self):
        """A script, not a symlink: every card re-runs sys.executable, which
        must be the binary in its own folder (invariant 6)."""
        launcher = self.root / "usr/bin/hamdash"
        self.assertFalse(launcher.is_symlink())
        self.assertIn('exec /opt/hamdash/hamdash "$@"', launcher.read_text())

    @unittest.skipIf(os.name == "nt", "Windows has no Unix file modes")
    def test_modes_are_what_a_package_should_carry(self):
        for rel, want in (("usr/bin/hamdash", 0o755), ("opt/hamdash/hamdash", 0o755),
                          ("opt/hamdash/_internal/libsomething.so", 0o644),
                          ("usr/share/applications/hamdash.desktop", 0o644),
                          ("opt/hamdash", 0o755)):
            with self.subTest(rel):
                self.assertEqual(stat.S_IMODE((self.root / rel).stat().st_mode), want)

    def test_the_menu_entry(self):
        entry = dict(line.split("=", 1) for line in
                     (self.root / "usr/share/applications/hamdash.desktop")
                     .read_text().splitlines() if "=" in line)
        self.assertEqual(entry["Exec"], "hamdash")
        self.assertEqual(entry["Icon"], "hamdash")
        self.assertEqual(entry["Terminal"], "false")
        self.assertIn("HamRadio", entry["Categories"].split(";"))
        # What the packaged window reports, measured with xprop: WM_CLASS
        # "hamdash", "Hamdash". Desktops match against the class.
        self.assertEqual(entry["StartupWMClass"], "Hamdash")

    @unittest.skipUnless(shutil.which("desktop-file-validate"), "no desktop-file-utils")
    def test_the_menu_entry_validates(self):
        subprocess.run(["desktop-file-validate",
                        str(self.root / "usr/share/applications/hamdash.desktop")],
                       check=True)

    @unittest.skipUnless(HAVE_NUMPY, "numpy draws the icons")
    def test_an_icon_at_every_size(self):
        for size in make_deb.ICON_SIZES:
            p = self.root / f"usr/share/icons/hicolor/{size}x{size}/apps/hamdash.png"
            with self.subTest(size=size):
                self.assertTrue(p.read_bytes().startswith(b"\x89PNG"))

    def test_no_maintainer_scripts(self):
        """dpkg's triggers refresh the menu and icons, and the settings are
        in the user's home: nothing for a script to do, so nothing that
        could touch them."""
        self.assertEqual(sorted(p.name for p in (self.root / "DEBIAN").iterdir()),
                         ["control"])

    def test_the_licence_travels(self):
        text = (self.root / "usr/share/doc/hamdash/copyright").read_text()
        self.assertIn("MIT License", text)


@unittest.skipUnless(shutil.which("dpkg-deb") and HAVE_NUMPY, "needs dpkg-deb")
class TestTheArchive(unittest.TestCase):
    def test_it_builds_and_reads_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            deb = make_deb.build(fake_dist(Path(tmp)), Path(tmp) / "out", "1.7.1")
            self.assertEqual(deb.name, "hamdash_1.7.1_amd64.deb")
            version = subprocess.run(["dpkg-deb", "-f", str(deb), "Version"],
                                     capture_output=True, text=True, check=True)
            self.assertEqual(version.stdout.strip(), "1.7.1")
            listing = subprocess.run(["dpkg-deb", "-c", str(deb)],
                                     capture_output=True, text=True,
                                     check=True).stdout
            self.assertIn("root/root", listing)
            self.assertIn("./opt/hamdash/hamdash", listing)


class TestCiStillDoesIt(unittest.TestCase):
    def test_the_build_installs_upgrades_runs_and_removes_it(self):
        build = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
        for step in ("python tools/make_deb.py",
                     'sudo apt-get install -y "./dist/hamdash_${v}_amd64.deb"',
                     "only-in-the-old-version.txt",
                     "HAMDASH_DIST=/opt/hamdash python tools/smoke_frozen.py",
                     "HAMDASH_DIST=/opt/hamdash xvfb-run -a python tools/smoke_frozen.py --window",
                     "hamdash --browser --port 8799",
                     "sudo apt-get remove -y hamdash",
                     "keep-me.txt",
                     "name: hamdash-linux-x64-deb"):
            with self.subTest(step):
                self.assertIn(step, build)

    def test_the_release_publishes_it_as_it_is(self):
        release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn('cp "$dir"/*.deb assets/', release)


if __name__ == "__main__":
    unittest.main()

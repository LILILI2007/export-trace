import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

from export_trace import scan


class ExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q")
        self.file = "assets/pub/a b.txt"
        (self.root / "assets/pub").mkdir(parents=True)
        (self.root / self.file).write_bytes(b"ok")
        (self.root / "assets/private").write_bytes(b"skip")
        self.rules = self.root / ".gitattributes"

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root),
            "-c", "user.name=Example", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args])

    def commit(self, rules):
        self.rules.write_bytes(rules.encode())
        self.git("add", "-f", ".")
        self.git("commit", "-qm", "fixture")

    def names(self):
        with tarfile.open(fileobj=io.BytesIO(self.git("archive", "HEAD"))) as archive:
            return archive.getnames()

    def cli(self, *args, code=1):
        proc = subprocess.run([sys.executable, str(Path(__file__).with_name("export_trace.py")),
            "-C", str(self.root), "--json", *args], capture_output=True)
        self.assertEqual(proc.returncode, code, proc.stderr)
        return json.loads(proc.stdout)["findings"] if code != 2 else proc.stdout

    def test_blocked(self):
        self.commit("assets/ export-ignore\nassets/pub/** -export-ignore\n")
        self.assertNotIn(self.file, self.names())
        self.assertEqual(self.cli("--require", self.file), [
            dict(path=self.file, rule="blocked-exception", blocked_by="assets/")])

    def test_fix(self):
        self.commit("assets/* export-ignore\nassets/pub/ -export-ignore\n")
        self.assertIn(self.file, self.names())
        self.assertNotIn("assets/private", self.names())
        self.assertEqual(self.cli("--require", self.file, code=0), [])

    def test_directory_exception(self):
        self.commit("assets export-ignore\nassets/pub/ -export-ignore\n")
        self.assertEqual(self.cli()[0]["path"], "assets/pub/")
        self.assertNotIn(self.file, self.names())

    def test_require(self):
        self.commit("assets/private export-ignore\n")
        self.assertEqual(self.cli("--require", "missing", "--require", "assets/private"), [
            dict(path="missing", rule="absent", blocked_by=None),
            dict(path="assets/private", rule="excluded", blocked_by="assets/private")])

    def test_revision(self):
        self.commit("assets/ export-ignore\n")
        self.commit("")
        self.rules.write_bytes(b"assets/ export-ignore\n")
        self.assertEqual(self.cli("--require", self.file, code=0), [])
        self.assertEqual(self.cli("--rev", "HEAD~1", "--require", self.file)[0]["blocked_by"],
                         "assets/")

    def test_nested(self):
        (self.root / "assets/pub/.gitattributes").write_bytes(b"*.txt -export-ignore\n")
        self.commit("assets/pub/ export-ignore\n")
        self.assertNotIn(self.file, self.names())
        self.assertEqual(self.cli()[0]["blocked_by"], "assets/pub/")

    def test_bare(self):
        self.commit("assets/ export-ignore\nassets/pub/** -export-ignore\n")
        dest = self.root / "bare.git"
        self.git("clone", "-q", "--bare", ".", str(dest))
        self.assertEqual(scan(dest, "HEAD", [])["findings"], self.cli())

    def test_invalid_revision(self):
        self.commit("")
        self.assertEqual(self.cli("--rev=--help", code=2), b"")

    def test_subdirectory(self):
        self.commit("")
        with self.assertRaisesRegex(ValueError, "repository root"):
            scan(self.root / "assets", "HEAD", [])


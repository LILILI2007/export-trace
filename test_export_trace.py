import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile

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
            return [entry.name for entry in archive if not entry.isdir()]

    def cli(self, *args, code=1):
        proc = subprocess.run([sys.executable, str(Path(__file__).with_name("export_trace.py")),
            "-C", str(self.root), "--json", *args], capture_output=True)
        self.assertEqual(proc.returncode, code, proc.stderr)
        return json.loads(proc.stdout)["findings"] if code != 2 else proc.stdout

    def test_all_lfs(self):
        import hashlib
        data = b"expanded"
        pointer = (b"version https://git-lfs.github.com/spec/v1\noid sha256:" +
                   hashlib.sha256(data).hexdigest().encode() + b"\nsize 8\n")
        (self.root / self.file).write_bytes(pointer)
        (self.root / "assets/pub/empty.txt").write_bytes(b"")
        # Stage the payloads before setting filters. The tests need no LFS installation.
        self.git("add", "-f", "assets")
        nested = "assets/pub/.gitattributes"
        (self.root / nested).write_bytes(b"*.txt filter=lfs\n")
        self.rules.write_bytes(b"assets/private filter=lfs export-ignore\n")
        self.git("add", "-f", ".gitattributes", nested)
        self.git("commit", "-qm", "attribute fixture")
        path = self.root / "release.zip"
        entries = {self.file: data, "assets/pub/empty.txt": b"",
                   ".gitattributes": self.rules.read_bytes(), nested: (self.root / nested).read_bytes()}
        (self.root / nested).write_bytes(b"*.txt -filter\n")

        def run():
            with zipfile.ZipFile(path, "w") as z:
                for name, content in entries.items():
                    z.writestr("src/" + name, content)
            return scan(self.root, "HEAD", [], check_zip=path, zip_prefix="src/",
                        require_lfs_all=True, check_zip_bytes=True)

        self.assertEqual(run()["lfs_matched"], 2)
        self.assertEqual(run()["findings"], [])
        entries[self.file] = pointer
        self.assertEqual(run()["findings"][0]["rule"], "zip-lfs-pointer")
        del entries[self.file]
        self.assertEqual(run()["findings"][0]["rule"], "zip-missing")
        entries[self.file] = data
        entries["assets/pub/empty.txt"] = b"x"
        self.assertEqual(run()["findings"][0]["rule"], "zip-lfs-size")
        entries["assets/pub/empty.txt"] = b""
        entries[nested] = b"changed"
        self.assertEqual(run()["findings"][0]["rule"], "zip-content")

    def test_all_lfs_invalid_reference(self):
        self.cli("--require-lfs-all", code=2)
        self.git("add", "-f", "assets")
        self.rules.write_bytes(b"*.txt filter=lfs\n")
        self.git("add", "-f", ".gitattributes")
        self.git("commit", "-qm", "invalid pointer")
        path = self.root / "release.zip"
        with zipfile.ZipFile(path, "w") as z:
            for name in (self.file, "assets/private", ".gitattributes"):
                z.writestr(name, (self.root / name).read_bytes())
        rows = self.cli("--check-zip", path, "--require-lfs-all")
        self.assertEqual([r["rule"] for r in rows], ["lfs-reference"])

    def test_expanded_lfs(self):
        import hashlib
        data = b"x" * 140000
        pointer = (b"version https://git-lfs.github.com/spec/v1\noid sha256:" +
                   hashlib.sha256(data).hexdigest().encode() + b"\nsize 140000\n")
        (self.root / self.file).write_bytes(pointer)
        self.commit("assets/private export-ignore\n")
        path = self.root / "release.zip"
        flags = ("--check-zip", path, "--zip-prefix", "src/", "--require-lfs", self.file)

        def pack(content, rules=None):
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("src/" + self.file, content)
                z.writestr("src/.gitattributes", rules or self.rules.read_bytes())

        for payload, rule in [(pointer, "zip-lfs-pointer"), (data[:-1], "zip-lfs-size"),
                              (b"z" + data[1:], "zip-lfs-content")]:
            pack(payload)
            self.assertEqual(self.cli(*flags)[0]["rule"], rule)
        pack(data)
        self.cli(*flags, "--check-zip-bytes", code=0)
        pack(data, b"changed")
        self.cli(*flags, code=0)
        self.assertEqual(self.cli(*flags, "--check-zip-bytes")[0]["rule"], "zip-content")
        self.assertEqual(self.cli(*flags, "--require-lfs", ".gitattributes")[0]["rule"],
                         "lfs-reference")

    def test_lfs_requirements(self):
        self.commit("assets/private export-ignore\n")
        self.cli("--require-lfs", self.file, code=2)
        path = self.root / "release.zip"
        path.write_bytes(self.git("archive", "--format=zip", "HEAD"))
        rows = self.cli("--check-zip", path, "--require-lfs", "assets/private",
                        "--require-lfs", "absent")
        self.assertEqual({r["rule"] for r in rows}, {"excluded", "absent"})

    def mode_archive(self):
        self.commit("assets/private export-ignore\n")
        self.git("update-index", "--chmod=+x", self.file)
        self.links({"alias": self.file})
        archive = self.root / "release.zip"
        archive.write_bytes(self.git("archive", "--format=zip", "--prefix=src/", "HEAD"))
        return archive

    def test_blob_zip_links(self):
        archive = self.mode_archive()
        self.assertFalse(self.cli("--check-zip", str(archive), "--zip-prefix", "src/",
                                  "--check-zip-modes", "--check-zip-bytes", code=0))

    def test_blob_zip_boundary(self):
        (self.root / self.file).write_bytes(b"x" * 65535 + b"\nend\n")
        self.commit("*.txt text eol=crlf\n")
        archive = self.root / "release.zip"
        archive.write_bytes(self.git("archive", "--format=zip", "HEAD"))
        self.assertFalse(self.cli("--check-zip", str(archive), code=0))
        self.assertEqual(self.cli("--check-zip", str(archive), "--check-zip-bytes"),
                         [dict(path=self.file, rule="zip-crlf", blocked_by=None)])

    def test_blob_zip_binary(self):
        (self.root / self.file).write_bytes(b"bin\0\r\n\r")
        self.commit("*.txt -text\n")
        archive = self.root / "release.zip"
        archive.write_bytes(self.git("archive", "--format=zip", "HEAD"))
        self.assertFalse(self.cli("--check-zip", str(archive), "--check-zip-bytes", code=0))

    def test_blob_zip_subst(self):
        (self.root / self.file).write_bytes(b"$Format:%H$")
        self.commit("*.txt export-subst\n")
        archive = self.root / "release.zip"
        archive.write_bytes(self.git("archive", "--format=zip", "HEAD"))
        rows = self.cli("--check-zip", str(archive), "--check-zip-bytes",
                        "--require-commit-id", self.file)
        self.assertEqual(rows, [dict(path=self.file, rule="zip-content", blocked_by=None)])

    def test_blob_zip_requires_archive(self):
        self.cli("--check-zip-bytes", code=2)


    def test_git_zip_modes(self):
        archive = self.mode_archive()
        self.assertFalse(self.cli("--check-zip", str(archive), "--zip-prefix", "src/",
                                  "--check-zip-modes", "--check-links", code=0))

    def test_repacked_zip_modes(self):
        archive = self.mode_archive()
        repack = self.root / "repack.zip"
        with zipfile.ZipFile(archive) as src, zipfile.ZipFile(repack, "w") as dst:
            for entry in src.infolist():
                if entry.is_dir():
                    continue
                info = zipfile.ZipInfo(entry.filename)
                info.create_system = 3
                info.external_attr = (0o100755 if entry.filename.endswith(".gitattributes")
                                      else 0o100644) << 16
                dst.writestr(info, src.read(entry))
        args = ["--check-zip", str(repack), "--zip-prefix", "src/"]
        self.assertFalse(self.cli(*args, code=0))
        rows = self.cli(*args, "--check-zip-modes")
        self.assertEqual({r["path"]: r["rule"] for r in rows}, {
            self.file: "zip-executable", "alias": "zip-type", ".gitattributes": "zip-executable"})

    def test_dos_zip_modes(self):
        archive = self.mode_archive()
        repack = self.root / "dos.zip"
        with zipfile.ZipFile(archive) as src, zipfile.ZipFile(repack, "w") as dst:
            for entry in src.infolist():
                data = src.read(entry)
                entry.create_system = 0
                dst.writestr(entry, data)
        rows = self.cli("--check-zip", str(repack), "--zip-prefix", "src/", "--check-zip-modes")
        self.assertEqual({r["path"] for r in rows}, {self.file, "alias"})
        self.assertEqual({r["rule"] for r in rows}, {"zip-mode-unknown"})
        self.cli("--check-zip-modes", code=2)

    def test_git_zip_and_revision(self):
        (self.root / "version").write_bytes(b"$Format:%H$")
        self.commit("version export-subst\nassets/private export-ignore\n")
        data = self.git("archive", "--format=zip", "--prefix=app/", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "same tree")
        path = self.root / "app.zip"
        path.write_bytes(data)
        args = ["--check-zip", str(path), "--zip-prefix", "app/", "--require-commit-id", "version"]
        self.assertEqual(self.cli(*args, "--rev", "HEAD~", code=0), [])
        self.assertEqual([r["rule"] for r in self.cli(*args)], ["zip-revision", "missing-id"])

    def test_zip_drift(self):
        self.commit("assets/private export-ignore\n")
        path = self.root / "app.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("app/.gitattributes", b"")
            archive.writestr("app/assets/private", b"extra")
            archive.writestr("outside", b"outside")
            with self.assertWarns(UserWarning):
                archive.writestr("app/assets/private", b"again")
        rows = self.cli("--check-zip", str(path), "--zip-prefix", "app/")
        self.assertEqual([r["rule"] for r in rows],
                         ["zip-extra", "zip-outside", "zip-duplicate", "zip-missing"])
        self.assertEqual(rows[-1]["path"], self.file)

    def test_zip_reads_distributed_content(self):
        self.commit("* export-subst\n")
        path = self.root / "artifact.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for name in self.names():
                archive.writestr(name, b"$Format:%H$")
        args = ["--require-commit-id", self.file]
        self.assertEqual(self.cli(*args)[0]["rule"], "missing-id")
        self.assertEqual(self.cli(*args, "--check-zip", str(path))[0]["rule"], "unexpanded-id")

    def test_zip_bad_input(self):
        self.commit("")
        self.cli("--check-zip", str(self.rules), code=2)
        self.cli("--zip-prefix", "dir/", code=2)
        self.cli("--check-zip", str(self.rules), "--zip-prefix", "../", code=2)

    def test_zip_metadata_limit(self):
        self.commit("")
        path = self.root / "app.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(self.file, b"x" * (2 ** 20 + 1))
        self.cli("--check-zip", str(path), "--require-commit-id", self.file, code=2)

    def test_commit_id_in_tag_archive(self):
        path = ".git_archival.txt"
        (self.root / path).write_bytes(b"node: $Format:%H$\n")
        self.commit(path + " export-subst\n")
        self.git("tag", "-a", "release", "-m", "version")
        self.commit("")
        self.assertEqual(self.cli("--require-commit-id", path)[0]["rule"], "unexpanded-id")
        self.assertEqual(self.cli("--rev", "release", "--require-commit-id", path, code=0), [])
        self.assertEqual(self.cli("--rev", "release^{tree}", "--require-commit-id", path)[0]["rule"],
                         "no-commit")

    def test_literal_archival_paths(self):
        for name in ("[a]", "a", "-version", self.file):
            (self.root / name).write_bytes(b"$Format:%H$" if name != "a" else b"wrong")
        self.commit("* export-subst\n")
        args = ["--require-commit-id", "[a]", "--require-commit-id=-version",
                "--require-commit-id", self.file]
        self.assertEqual(self.cli(*args, code=0), [])
        self.assertEqual(self.cli(*args, "--require-commit-id", "a"),
                         [dict(path="a", rule="missing-id", blocked_by=None)])

    def test_id_blocked_or_absent(self):
        self.commit("assets/ export-ignore\n")
        rows = self.cli("--require-commit-id", self.file, "--require-commit-id", "lost")
        self.assertEqual([r["rule"] for r in rows], ["absent", "excluded"])
        self.assertEqual(rows[1]["blocked_by"], "assets/")

    def test_id_symlink(self):
        self.commit("")
        self.links({"version": self.file})
        self.assertEqual(self.cli("--require-commit-id", "version")[0]["rule"], "nonregular")

    def test_id_must_be_delimited(self):
        (self.root / "version").write_bytes(b"0$Format:%H$\n")
        self.commit("version export-subst\n")
        self.assertEqual(self.cli("--require-commit-id", "version")[0]["rule"], "missing-id")

    def links(self, mapping):
        for name, target in mapping.items():
            oid = subprocess.check_output(
                ["git", "-C", str(self.root), "hash-object", "-w", "--stdin"],
                input=target.encode()).decode().strip()
            self.git("update-index", "--add", "--cacheinfo", "120000", oid, name)
        self.git("commit", "-qm", "links")

    def test_link_excluded(self):
        self.commit("assets/pub/ export-ignore\n")
        self.links({"manual": self.file, "assets/pub/ignored": "missing"})
        with tarfile.open(fileobj=io.BytesIO(self.git("archive", "HEAD"))) as tar:
            self.assertEqual(tar.getmember("manual").linkname, self.file)
            self.assertNotIn(self.file, tar.getnames())
        self.assertEqual(self.cli("--require", "manual", code=0), [])
        self.assertEqual(self.cli("--check-links"), [
            dict(path="manual", rule="link-excluded", blocked_by="assets/pub/")])

    def test_link_resolution(self):
        self.commit("assets/private export-ignore\n")
        self.links({"alias": "assets/pub", "ok": "alias/a b.txt",
                    "via": "alias/../private", "assets/up": "../alias/",
                    "root": ".", "nested": "assets/up/../../assets/pub"})
        self.assertEqual(self.cli("--check-links"), [
            dict(path="via", rule="link-excluded", blocked_by="assets/private")])

    def test_gitlink_directory(self):
        self.commit("hidden/ export-ignore\n")
        oid = self.git("rev-parse", "HEAD").decode().strip()
        for name in ("vendor", "hidden"):
            self.git("update-index", "--add", "--cacheinfo", "160000", oid, name)
        self.links({"directory": "vendor", "inside": "vendor/file", "skip": "hidden"})
        with tarfile.open(fileobj=io.BytesIO(self.git("archive", "HEAD"))) as tar:
            self.assertTrue(tar.getmember("vendor").isdir())
            self.assertNotIn("hidden", tar.getnames())
        self.assertEqual(self.cli("--check-links"), [
            dict(path="inside", rule="link-missing", blocked_by=None),
            dict(path="skip", rule="link-excluded", blocked_by="hidden/")])

    def test_submodule_pins(self):
        self.commit("skip/ export-ignore\nprivate/ export-ignore\n")
        oid = self.git("rev-parse", "HEAD").decode().strip()
        for name in ("third party/lib", "skip", "private/inner"):
            self.git("update-index", "--add", "--cacheinfo", "160000", oid, name)
        self.git("commit", "-qm", "pins")
        self.cli(code=0)
        self.cli("--rev", "HEAD~", "--check-submodules", code=0)
        expected = [dict(path="third party/lib", rule="empty-submodule",
                         blocked_by=None, commit=oid)]
        for flags in ([], ["--check-links"]):
            self.assertEqual(self.cli("--check-submodules", *flags), expected)

    def test_bad_links(self):
        self.commit("")
        self.links({"loop": "loop/x", "absolute": "/tmp", "out": "../a",
                    "gone": "none/../assets", "filedir": "assets/private/"})
        self.assertEqual({r["path"]: r["rule"] for r in self.cli("--check-links")},
                         {"loop": "link-depth", "absolute": "link-external",
                          "out": "link-external", "gone": "link-missing",
                          "filedir": "link-not-directory"})

    def test_link_revision(self):
        self.commit("assets/pub/* export-ignore\n")
        self.links({"empty": "assets/pub/", "same": "./assets//pub/../private"})
        self.assertEqual(self.cli("--check-links", code=0), [])
        self.links({"later": "missing"})
        self.assertEqual(self.cli("--rev", "HEAD~", "--check-links", code=0), [])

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

    def test_transitions_match_archives(self):
        self.commit("assets/pub/ export-ignore\n")
        before = set(self.names())
        self.commit("assets/private export-ignore\n")
        after = set(self.names())
        changes = self.cli("--compare", "HEAD~1")
        self.assertEqual({r["path"] for r in changes if r["rule"] == "newly-included"},
                         after - before)
        self.assertEqual({r["path"] for r in changes if r["rule"] == "newly-excluded"},
                         before - after)
        self.assertEqual({r["path"]: r["blocked_by"] for r in changes},
                         {self.file: "assets/pub/", "assets/private": "assets/private"})
        reverse = self.cli("--compare", "HEAD", "--rev", "HEAD~1")
        self.assertEqual({r["rule"]: r["path"] for r in reverse},
                         {"newly-excluded": self.file, "newly-included": "assets/private"})

    def test_added_deleted_and_edited(self):
        self.commit("")
        (self.root / "assets/private").unlink()
        (self.root / self.file).write_bytes(b"changed")
        (self.root / "assets/new").write_bytes(b"new")
        self.commit("")
        self.assertEqual(self.cli("--compare", "HEAD~1", code=0), [])
        self.assertEqual(self.cli("--compare", "HEAD~1", "--forbid", "assets/new"),
                         [dict(path="assets/new", rule="forbidden", blocked_by=None)])

    def test_changing_blocker_only(self):
        self.commit("assets/ export-ignore\n")
        self.commit("assets/* export-ignore\n")
        self.assertEqual(self.cli("--compare", "HEAD~1", "--forbid", "assets/", code=0), [])

    def test_forbid_boundaries(self):
        (self.root / "assets/public").write_bytes(b"sibling")
        self.commit("assets/private export-ignore\n")
        self.assertEqual(self.cli("--forbid", "assets/pub", "--forbid", self.file,
                                  "--forbid", "assets/private", "--forbid", "absent"),
                         [dict(path=self.file, rule="forbidden", blocked_by=None)])
        self.assertEqual(self.cli("--forbid", "assets/pub/"), self.cli("--forbid", "assets/pub"))

    def test_invalid_options(self):
        self.commit("")
        for bad in ("", "a//", "../a", "a/./b", "C:/tmp", "/abs", "a\\b", "a/*", "a[0]"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                scan(self.root, "HEAD", [], forbid=[bad])
        self.assertEqual(self.cli("--forbid", "assets/**", code=2), b"")
        self.assertEqual(self.cli("--compare=--help", code=2), b"")
        self.assertEqual(self.cli("--compare=", code=2), b"")

    def test_bare_comparison_and_json(self):
        self.commit("")
        self.commit("assets/ export-ignore\nassets/pub/** -export-ignore\n")
        bare = self.root / "compare.git"
        self.git("clone", "-q", "--bare", ".", str(bare))
        result = scan(bare, "HEAD", [self.file], compare="HEAD~1")
        self.assertEqual(result["base_tree"], self.git("rev-parse", "HEAD~1^{tree}").strip().decode())
        self.assertEqual(result["findings"], self.cli("--compare", "HEAD~1", "--require", self.file))
        self.assertEqual([r["rule"] for r in result["findings"]].count("newly-excluded"), 2)
        self.assertEqual([r["rule"] for r in result["findings"]].count("blocked-exception"), 1)
        self.assertNotIn("base_tree", scan(self.root, "HEAD", []))

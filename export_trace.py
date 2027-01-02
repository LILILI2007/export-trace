"""Trace export-ignore exceptions and review changes to Git archive membership."""
import argparse
from collections import deque
from io import BytesIO
import hashlib
import json
import re
import stat
import subprocess
import sys
import tarfile
import zipfile
import zlib


def git(repo, *args, data=b""):
    proc = subprocess.run(["git", "-C", repo, *args], input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode:
        raise ValueError(proc.stderr.decode("utf8", "replace").strip() or "Git failed")
    if proc.stderr:
        print(ascii(proc.stderr.decode("utf8", "replace").strip()), file=sys.stderr)
    return proc.stdout


def attributes(repo, tree, paths, key="export-ignore"):
    if not paths:
        return {}
    stream = b"\0".join(paths) + b"\0"
    fields = git(repo, "check-attr", "--source=" + tree, "-z", "--stdin",
                 key, data=stream).split(b"\0")
    if len(fields) != 3 * len(paths) + 1 or fields[-1]:
        raise ValueError("Incomplete attribute response")
    attrs = {}
    for i, path in enumerate(paths):
        name, attr, state = fields[3*i:3*i+3]
        if name != path or attr != key.encode("ascii"):
            raise ValueError("Unexpected attribute response")
        attrs[path] = state
    return attrs


def display(path):
    return path.decode("utf8", "surrogateescape") if path else None


def snapshot(repo, revision, links=None, modes=None, blobs=None, modules=None):
    """Map each tracked blob to its first blocker, or None when exported."""
    if not revision:
        raise ValueError("Expected a non-empty Git revision")
    tree = git(repo, "rev-parse", "--verify", "--end-of-options",
               revision + "^{tree}").strip().decode("ascii")
    listing = git(repo, "ls-tree", "-rtz", "--full-tree", tree)
    paths = []
    gitlinks = set()
    for record in listing.split(b"\0"):
        if not record:
            continue
        header, path = record.split(b"\t", 1)
        mode, kind, oid = header.split()
        if blobs is not None and kind == b"blob":
            blobs[display(path)] = oid.decode("ascii")
        if modes is not None and kind == b"blob":
            modes[display(path)] = mode
        if links is not None and mode == b"120000":
            links[path] = oid
        if modules is not None and kind == b"commit":
            modules[path] = oid.decode("ascii")
        if (links is not None or modules is not None) and kind == b"commit":
            gitlinks.add(path + b"/")
            paths.append(path + b"/")
        if kind == b"tree":
            paths.append(path + b"/")
        elif kind == b"blob":
            paths.append(path)
    attrs = attributes(repo, tree, paths)
    exceptions = {}
    files = {}
    blocked = {}
    for path in paths:
        parent = path.rstrip(b"/").rpartition(b"/")[0]
        ancestor = blocked.get(parent)
        if path not in gitlinks and ancestor and attrs[path] == b"unset":
            exceptions[path] = ancestor
        blocker = ancestor or (path if attrs[path] == b"set" else None)
        if path.endswith(b"/"):
            blocked[path[:-1]] = blocker
        else:
            files[path] = blocker
    return tree, files, exceptions, blocked


def read_links(repo, links, files):
    visible = {path: oid for path, oid in links.items() if not files[path]}
    if not visible:
        return {}
    ids = sorted(set(visible.values()))
    data = b"".join(oid + b"\n" for oid in ids)
    stream = BytesIO(git(repo, "cat-file", "--batch", data=data))
    targets = {}
    for oid in ids:
        actual, kind, size = stream.readline().split()
        target = stream.read(int(size))
        if (actual != oid or kind != b"blob" or len(target) != int(size)
                or stream.read(1) != b"\n"):
            raise ValueError("Invalid link blob response")
        targets[oid] = target
    return {path: targets[oid] for path, oid in visible.items()}


def resolve(path, targets, files, directories):
    """Follow POSIX components in order. A link can change the meaning of '..'."""
    pending = deque(path.split(b"/"))
    parent = []
    hops = 0
    while pending:
        part = pending.popleft()
        if part in (b"", b"."):
            continue
        if part == b"..":
            if not parent:
                return "link-external", None
            parent.pop()
            continue
        name = b"/".join(parent + [part])
        blocker = directories.get(name) or files.get(name)
        if blocker:
            return "link-excluded", blocker
        if name in directories:
            parent.append(part)
        elif name in targets:
            hops += 1
            if hops > 40:
                return "link-depth", None
            target = targets[name]
            if not target or b"\0" in target:
                return "link-invalid", None
            if target.startswith(b"/"):
                return "link-external", None
            pending.extendleft(reversed(target.split(b"/")))
        elif name not in files:
            return "link-missing", None
        elif pending:
            return "link-not-directory", None
    return None, None


def forbidden_paths(names):
    exact = set()
    prefixes = set()
    for name in names:
        raw = name.encode("utf8", "surrogateescape")
        directory = raw.endswith(b"/")
        path = raw[:-1] if directory else raw
        if (any(char in path for char in b"\\*?[]")
                or any(part in (b"", b".", b"..") for part in path.split(b"/"))
                or path[1:3] == b":/"):
            raise ValueError("Use literal repository-relative --forbid paths with forward slashes")
        prefixes.add(path + b"/")
        if not directory:
            exact.add(path)
    return exact, tuple(sorted(prefixes))


def id_rule(revision, content):
    if b"$Format:%H$" in content:
        return "unexpanded-id"
    pattern = rb"(?<![0-9a-fA-F])" + revision.encode("ascii") + rb"(?![0-9a-fA-F])"
    if not re.search(pattern, content):
        return "missing-id"
    return None


def zip_mode_rule(entry, expected):
    # Git's own ZIP writer can omit Unix attributes for ordinary files.
    if entry.create_system != 3 or not (entry.external_attr >> 16):
        return None if expected == b"100644" else "zip-mode-unknown"
    mode = entry.external_attr >> 16
    if expected == b"120000":
        return None if stat.S_ISLNK(mode) else "zip-type"
    if stat.S_IFMT(mode) not in (0, stat.S_IFREG):
        return "zip-type"
    if bool(mode & stat.S_IXUSR) != (expected == b"100755"):
        return "zip-executable"
    return None


def content_rule(archive, entry, oid):
    # Git hashes a type/size header before the payload. Count CRLF
    # while reading so a normalized second pass has the right size.
    algorithm = {40: "sha1", 64: "sha256"}[len(oid)]

    def digest(size, normalize):
        obj = hashlib.new(algorithm, b"blob %d\0" % size)
        count = pairs = 0
        carry = b""
        with archive.open(entry) as stream:
            while True:
                block = stream.read(65536)
                if not block:
                    break
                block = carry + block
                carry = b"\r" if block.endswith(b"\r") else b""
                if carry:
                    block = block[:-1]
                count += len(block)
                pairs += block.count(b"\r\n")
                obj.update(block.replace(b"\r\n", b"\n") if normalize else block)
        obj.update(carry)
        if count + len(carry) != entry.file_size:
            raise ValueError("ZIP member size mismatch")
        return obj.hexdigest(), pairs

    actual, pairs = digest(entry.file_size, False)
    if actual == oid:
        return None
    if pairs and digest(entry.file_size - pairs, True)[0] == oid:
        return "zip-crlf"
    return "zip-content"


def lfs_rule(repo, archive, entry, mode, oid):
    if mode not in (b"100644", b"100755") or int(git(repo, "cat-file", "-s", oid)) > 1024:
        return "lfs-reference"
    pointer = git(repo, "cat-file", "blob", oid)
    if not pointer:
        # Git LFS passes empty files through unchanged.
        if stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG):
            return "nonregular"
        return "zip-lfs-size" if entry.file_size else None
    match = re.fullmatch(rb"version https://git-lfs.github.com/spec/v1\n"
                         rb"oid sha256:([0-9a-f]{64})\nsize (0|[1-9][0-9]*)\n", pointer)
    if not match:
        return "lfs-reference"
    if stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG):
        return "nonregular"
    if entry.file_size == len(pointer) and archive.read(entry) == pointer:
        return "zip-lfs-pointer"
    if entry.file_size != int(match[2]):
        return "zip-lfs-size"
    digest = hashlib.sha256()
    with archive.open(entry) as stream:
        for chunk in iter(lambda: stream.read(131072), b""):
            digest.update(chunk)
    if digest.hexdigest().encode("ascii") != match[1]:
        return "zip-lfs-content"
    return None


def inspect_zip(repo, revision, filename, prefix, files, ids, modes=None, blobs=None, lfs=None):
    if prefix and (not prefix.endswith("/") or "\\" in prefix or
                   any(p in ("", ".", "..") for p in prefix[:-1].split("/"))):
        raise ValueError("Expected a relative ZIP prefix ending in /")
    commit = git(repo, "cat-file", "-t", revision).strip() == b"commit"
    expected = {display(p) for p, blocker in files.items() if not blocker}
    check = {display(p) for p in ids} & expected
    rows = []
    seen = set()

    def report(path, rule):
        rows.append(dict(path=path, rule=rule, blocked_by=None))

    with zipfile.ZipFile(filename) as archive:
        if (commit and re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})", archive.comment)
                and archive.comment != revision.encode("ascii")):
            report(".", "zip-revision")
        for entry in archive.infolist():
            name = entry.orig_filename
            if not name or "\0" in name:
                raise ValueError("Invalid ZIP member name")
            if name.endswith("/"):
                continue
            if not name.startswith(prefix):
                report(name, "zip-outside")
                continue
            path = name[len(prefix):]
            if path in seen:
                report(path, "zip-duplicate")
                continue
            seen.add(path)
            if path not in expected:
                report(path, "zip-extra")
            elif modes is not None:
                rule = zip_mode_rule(entry, modes[path])
                if rule:
                    report(path, rule)
            if lfs and path in lfs and path in expected:
                rule = lfs_rule(repo, archive, entry, *lfs[path])
                if rule:
                    report(path, rule)
            elif blobs is not None and path in expected:
                rule = content_rule(archive, entry, blobs[path])
                if rule:
                    report(path, rule)
            if path in check:
                if not commit:
                    report(path, "no-commit")
                elif stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG):
                    report(path, "nonregular")
                elif entry.file_size > 2 ** 20:
                    raise ValueError("ZIP metadata file exceeds 1 MiB")
                else:
                    rule = id_rule(revision, archive.read(entry))
                    if rule:
                        report(path, rule)
    for path in sorted(expected - seen):
        report(path, "zip-missing")
    return rows


def check_commit_ids(repo, revision, paths, files):
    """Inspect a literal-path archive without extracting files to disk."""
    paths = sorted(p for p in paths if p in files and not files[p])
    if not paths:
        return []
    if git(repo, "cat-file", "-t", revision).strip() != b"commit":
        return [dict(path=display(p), rule="no-commit", blocked_by=None) for p in paths]
    data = git(repo, "--literal-pathspecs", "archive", "--format=tar", revision,
               "--", *map(display, paths))
    states = dict.fromkeys(paths, "archive-absent")
    try:
        with tarfile.open(fileobj=BytesIO(data), mode="r:", encoding="utf8",
                          errors="surrogateescape") as archive:
            for entry in archive:
                path = entry.name.encode("utf8", "surrogateescape")
                if path not in states:
                    continue
                if not entry.isfile():
                    states[path] = "nonregular"
                    continue
                with archive.extractfile(entry) as stream:
                    content = stream.read()
                states[path] = id_rule(revision, content)
    except tarfile.TarError as exc:
        raise ValueError("Cannot inspect Git archive") from exc
    return [dict(path=display(p), rule=rule, blocked_by=None)
            for p, rule in states.items() if rule]


def scan(repo, revision, required, *, compare=None, forbid=(), check_links=False,
         require_commit_id=(), check_zip=None, zip_prefix="", check_zip_modes=False,
         check_zip_bytes=False, check_submodules=False, require_lfs=(), require_lfs_all=False):
    if git(repo, "rev-parse", "--show-prefix").strip(b"\r\n"):
        raise ValueError("Use -C with the repository root")
    exact, prefixes = forbidden_paths(forbid)
    ids = {name.encode("utf8", "surrogateescape") for name in require_commit_id}
    wanted = {name.encode("utf8", "surrogateescape") for name in required} | ids
    if (require_lfs or require_lfs_all) and check_zip is None:
        raise ValueError("LFS verification requires --check-zip")
    wanted.update(name.encode("utf8", "surrogateescape") for name in require_lfs)
    if zip_prefix and check_zip is None:
        raise ValueError("--zip-prefix requires --check-zip")
    if check_zip_bytes and check_zip is None:
        raise ValueError("--check-zip-bytes requires --check-zip")
    if check_zip_modes and check_zip is None:
        raise ValueError("--check-zip-modes requires --check-zip")
    if ids or check_zip is not None:
        if not revision:
            raise ValueError("Expected a non-empty Git revision")
        revision = git(repo, "rev-parse", "--verify", "--end-of-options",
                       revision + "^{}").strip().decode("ascii")
    links = {} if check_links else None
    blobs = {} if check_zip_bytes or require_lfs or require_lfs_all else None
    modes = {} if check_zip_modes or require_lfs or require_lfs_all else None
    modules = {} if check_submodules else None
    tree, files, exceptions, directories = snapshot(repo, revision, links, modes, blobs, modules)
    findings = []
    result = dict(tree=tree, files=len(files), findings=findings)
    if modules:
        for path, commit in modules.items():
            if not directories[path]:
                findings.append(dict(path=display(path), rule="empty-submodule",
                                     blocked_by=None, commit=commit))
    for path in sorted(wanted - files.keys()):
        findings.append(dict(path=display(path), rule="absent", blocked_by=None))
    for path, blocker in exceptions.items():
        findings.append(dict(path=display(path), rule="blocked-exception",
                             blocked_by=display(blocker)))
    for path, blocker in files.items():
        if blocker and path in wanted and path not in exceptions:
            findings.append(dict(path=display(path), rule="excluded", blocked_by=display(blocker)))
        if not blocker and (path in exact or path.startswith(prefixes)):
            findings.append(dict(path=display(path), rule="forbidden", blocked_by=None))
    if check_zip is not None:
        selected = set(require_lfs)
        if require_lfs_all:
            paths = [p for p, blocker in files.items()
                     if not blocker and modes[display(p)] in (b"100644", b"100755")]
            filters = attributes(repo, tree, paths, "filter")
            detected = {display(p) for p in paths if filters[p] == b"lfs"}
            result["lfs_matched"] = len(detected)
            selected.update(detected)
        lfs = {name: (modes[name], blobs[name]) for name in selected if name in blobs}
        findings.extend(inspect_zip(repo, revision, check_zip, zip_prefix, files, ids,
                                    modes if check_zip_modes else None,
                                    blobs if check_zip_bytes else None, lfs))
    elif ids:
        findings.extend(check_commit_ids(repo, revision, ids, files))
    if check_links:
        targets = read_links(repo, links, files)
        for path in targets:
            rule, blocker = resolve(path, targets, files, directories)
            if rule:
                findings.append(dict(path=display(path), rule=rule, blocked_by=display(blocker)))
    if compare is not None:
        base_tree, previous, _, _ = snapshot(repo, compare)
        result["base_tree"] = base_tree
        for path, blocker in files.items():
            if path not in previous or bool(previous[path]) == bool(blocker):
                continue
            rule = "newly-excluded" if blocker else "newly-included"
            findings.append(dict(path=display(path), rule=rule,
                                 blocked_by=display(blocker or previous[path])))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-C", default=".", metavar="ROOT")
    parser.add_argument("--rev", default="HEAD")
    parser.add_argument("--check-zip", metavar="FILE", help="compare a local ZIP to expected exports")
    parser.add_argument("--check-zip-bytes", action="store_true",
                        help="require ZIP file bytes to match raw Git blobs")
    parser.add_argument("--check-zip-modes", action="store_true",
                        help="compare ZIP Unix executable and link metadata to Git")
    parser.add_argument("--zip-prefix", default="", help="exact wrapper directory including trailing /")
    parser.add_argument("--require-lfs-all", action="store_true",
                        help="verify every exported regular file with filter=lfs in the ZIP")
    parser.add_argument("--require-lfs", action="append", default=[], metavar="FILE",
                        help="verify expanded ZIP bytes against a committed LFS pointer (repeatable)")
    parser.add_argument("--require", action="append", default=[], metavar="FILE",
                        help="require this exact tracked file in the export (repeatable)")
    parser.add_argument("--require-commit-id", action="append", default=[], metavar="FILE",
                        help="verify the full commit ID in this archived file (repeatable)")
    parser.add_argument("--forbid", action="append", default=[], metavar="PATH",
                        help="flag exported files at or below this literal path (repeatable)")
    parser.add_argument("--compare", metavar="BASE",
                        help="also flag changes in export status for paths tracked in both trees")
    parser.add_argument("--check-submodules", action="store_true",
                        help="flag submodules exported as empty directories by git archive")
    parser.add_argument("--check-links", action="store_true",
                        help="resolve exported symlinks inside the target tree")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        result = scan(args.C, args.rev, args.require, compare=args.compare,
                      forbid=args.forbid, check_links=args.check_links,
                      check_submodules=args.check_submodules,
                      require_commit_id=args.require_commit_id, require_lfs=args.require_lfs,
                      require_lfs_all=args.require_lfs_all,
                      check_zip=args.check_zip, zip_prefix=args.zip_prefix,
                      check_zip_modes=args.check_zip_modes, check_zip_bytes=args.check_zip_bytes)
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
        print(ascii(str(exc)), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in result["findings"]:
            label = " previously blocked by " if row["rule"] == "newly-included" else " blocked by "
            why = label + ascii(row["blocked_by"]) if row["blocked_by"] else ""
            if "commit" in row:
                why += " pinned at " + row["commit"]
            print(row["rule"], ascii(row["path"]) + why)
        if args.require_lfs_all:
            print("LFS matches:", result["lfs_matched"])
        print("Files:", result["files"], "Findings:", len(result["findings"]))
    return int(bool(result["findings"]))


if __name__ == "__main__":
    sys.exit(main())

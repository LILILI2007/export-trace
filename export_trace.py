"""Trace export-ignore exceptions and review changes to Git archive membership."""
import argparse
import json
import subprocess
import sys


def git(repo, *args, data=b""):
    proc = subprocess.run(["git", "-C", repo, *args], input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode:
        raise ValueError(proc.stderr.decode("utf8", "replace").strip() or "Git failed")
    if proc.stderr:
        print(ascii(proc.stderr.decode("utf8", "replace").strip()), file=sys.stderr)
    return proc.stdout


def attributes(repo, tree, paths):
    if not paths:
        return {}
    stream = b"\0".join(paths) + b"\0"
    fields = git(repo, "check-attr", "--source=" + tree, "-z", "--stdin",
                 "export-ignore", data=stream).split(b"\0")
    if len(fields) != 3 * len(paths) + 1 or fields[-1]:
        raise ValueError("Incomplete attribute response")
    attrs = {}
    for i, path in enumerate(paths):
        name, attr, state = fields[3*i:3*i+3]
        if name != path or attr != b"export-ignore":
            raise ValueError("Unexpected attribute response")
        attrs[path] = state
    return attrs


def display(path):
    return path.decode("utf8", "surrogateescape") if path else None


def snapshot(repo, revision):
    """Map each tracked blob to its first blocker, or None when exported."""
    if not revision:
        raise ValueError("Expected a non-empty Git revision")
    tree = git(repo, "rev-parse", "--verify", "--end-of-options",
               revision + "^{tree}").strip().decode("ascii")
    listing = git(repo, "ls-tree", "-rtz", "--full-tree", tree)
    paths = []
    for record in listing.split(b"\0"):
        if not record:
            continue
        header, path = record.split(b"\t", 1)
        kind = header.split()[1]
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
        if ancestor and attrs[path] == b"unset":
            exceptions[path] = ancestor
        blocker = ancestor or (path if attrs[path] == b"set" else None)
        if path.endswith(b"/"):
            blocked[path[:-1]] = blocker
        else:
            files[path] = blocker
    return tree, files, exceptions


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


def scan(repo, revision, required, *, compare=None, forbid=()):
    if git(repo, "rev-parse", "--show-prefix").strip(b"\r\n"):
        raise ValueError("Use -C with the repository root")
    exact, prefixes = forbidden_paths(forbid)
    wanted = {name.encode("utf8", "surrogateescape") for name in required}
    tree, files, exceptions = snapshot(repo, revision)
    findings = []
    result = dict(tree=tree, files=len(files), findings=findings)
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
    if compare is not None:
        base_tree, previous, _ = snapshot(repo, compare)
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
    parser.add_argument("--require", action="append", default=[], metavar="FILE",
                        help="require this exact tracked file in the export (repeatable)")
    parser.add_argument("--forbid", action="append", default=[], metavar="PATH",
                        help="flag exported files at or below this literal path (repeatable)")
    parser.add_argument("--compare", metavar="BASE",
                        help="also flag changes in export status for paths tracked in both trees")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        result = scan(args.C, args.rev, args.require, compare=args.compare, forbid=args.forbid)
    except (OSError, ValueError) as exc:
        print(ascii(str(exc)), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in result["findings"]:
            label = " previously blocked by " if row["rule"] == "newly-included" else " blocked by "
            why = label + ascii(row["blocked_by"]) if row["blocked_by"] else ""
            print(row["rule"], ascii(row["path"]) + why)
        print("Files:", result["files"], "Findings:", len(result["findings"]))
    return int(bool(result["findings"]))


if __name__ == "__main__":
    sys.exit(main())

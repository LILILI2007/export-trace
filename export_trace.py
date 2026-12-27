"""Find export-ignore exceptions blocked by an excluded Git directory."""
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


def scan(repo, revision, required):
    if git(repo, "rev-parse", "--show-prefix").strip(b"\r\n"):
        raise ValueError("Use -C with the repository root")
    tree = git(repo, "rev-parse", "--verify", "--end-of-options",
               revision + "^{tree}").strip().decode("ascii")
    listing = git(repo, "ls-tree", "-rtz", "--full-tree", tree)
    paths = []
    files = set()
    for record in listing.split(b"\0"):
        if not record:
            continue
        header, path = record.split(b"\t", 1)
        kind = header.split()[1]
        if kind == b"tree":
            paths.append(path + b"/")
        elif kind == b"blob":
            paths.append(path)
            files.add(path)
    attrs = attributes(repo, tree, paths)
    findings = []
    wanted = {name.encode("utf8", "surrogateescape") for name in required}
    for path in sorted(wanted - files):
        findings.append(dict(path=display(path), rule="absent", blocked_by=None))
    blocked = {}
    for path in paths:
        parent = path.rstrip(b"/").rpartition(b"/")[0]
        ancestor = blocked.get(parent)
        if ancestor and attrs[path] == b"unset":
            rule = "blocked-exception"
        elif path in wanted and (ancestor or attrs[path] == b"set"):
            rule = "excluded"
        else:
            rule = None
        if rule:
            findings.append(dict(path=display(path), rule=rule,
                                 blocked_by=display(ancestor or path)))
        if path.endswith(b"/"):
            blocked[path[:-1]] = ancestor or (path if attrs[path] == b"set" else None)
    return dict(tree=tree, files=len(files), findings=findings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-C", default=".", metavar="ROOT")
    parser.add_argument("--rev", default="HEAD")
    parser.add_argument("--require", action="append", default=[], metavar="FILE",
                        help="require this exact tracked file in the export (repeatable)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        result = scan(args.C, args.rev, args.require)
    except (OSError, ValueError) as exc:
        print(ascii(str(exc)), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in result["findings"]:
            why = " blocked by " + ascii(row["blocked_by"]) if row["blocked_by"] else ""
            print(row["rule"], ascii(row["path"]) + why)
        print("Files:", result["files"], "Findings:", len(result["findings"]))
    return int(bool(result["findings"]))


if __name__ == "__main__":
    sys.exit(main())

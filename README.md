# Export Trace

Find files that look included in Git attributes but disappear from a full
`git archive`. A directory with `export-ignore` stops archive traversal.
An explicit exception on a child can look correct in `git check-attr`
while the child never reaches the release.
Compare two revisions to catch files silently added to or dropped from
the archive when only the attributes changed.

## Install and run

Download and extract the source ZIP from Releases. Copy `export_trace.py`
anywhere. You need Python 3.9+ and Git with `check-attr --source` on PATH.
No pip dependencies. Use a trusted repository root or bare repository.

```sh
python export_trace.py -C . --rev HEAD
python export_trace.py -C . --require LICENSE --require README.md --json
```

The examples use the current repository. From a release ZIP, first
substitute the path to your own Git repository for the dot. By default
the scanner finds explicit blocked exceptions throughout HEAD. Repeat
`--require` for exact repository-relative file names with forward slashes.
Use `--rev v1.2.0` to check a tag without checking it out.

## Example

Suppose your committed .gitattributes contains these two lines and you
track `assets/pub/a.txt` and `assets/private`.

```gitattributes
assets/ export-ignore
assets/pub/** -export-ignore
```

Running the first command above reports:

```text
blocked-exception 'assets/pub/a.txt' blocked by 'assets/'
```

For this layout, replace the two rules with the following and commit.
Git can now visit assets, skip its other children and enter pub.

```gitattributes
assets/* export-ignore
assets/pub/ -export-ignore
```

Check the resulting file list with `git archive -o release.tar HEAD` and
`tar -tf release.tar`. Review any newly included files before publishing.

## Review an export rule change

After committing the fix above, run these commands from the repository root
with the script on hand. The first compares HEAD with its first parent.
The second enforces the intended layout on future builds.

```sh
python export_trace.py --compare HEAD~1 --rev HEAD
python export_trace.py --require assets/pub/a.txt --forbid assets/private --json
```

For the two-file example the comparison exits 1 and reports

```text
newly-included 'assets/pub/a.txt' previously blocked by 'assets/'
```

The second command exits 0. If a later commit removes all exclusions,
the guard flags `assets/private` even if its contents never changed.

* `--compare BASE` adds findings for paths tracked as blobs in both trees
  that switched export status. Use a local commit, tree or tag. The
  comparison ignores additions, deletions, renames to new paths, content
  edits alone and switches between two different exclusion rules.
  Existing blocked exceptions in the target are still reported.
* Repeat `--forbid PATH` to reject any exported blob at or beneath a path.
  A trailing slash checks descendants only. `assets/pub` does not match
  `assets/public`. Missing paths pass. This also catches brand-new files.
  Use literal, case-sensitive repository paths with forward slashes.
  Wildcard characters (`* ? [ ]`), backslashes and dot components are rejected.
  Quote paths to prevent shell expansion.

## Check for empty submodules

A release may pass a file list check and still fail to build when
`git archive` leaves a dependency directory empty. See
[cuda-python #3445](https://github.com/NVIDIA/cuda-python/issues/3445).

```sh
python export_trace.py -C . --rev HEAD --check-submodules --json
```

Each visible gitlink produces an `empty-submodule` finding with the
path and pinned `commit` (exit 1). The check skips directories excluded
by export-ignore, including excluded parents. It reads the selected Git
tree without fetching or opening submodules and works without a checkout
of the dependency. It cannot see nested pins inside another repository.

Use the pins to prepare a separate complete source package if needed,
or document how to fetch the dependencies. Initializing submodules
alone does not change a plain Git archive. This check predicts plain
Git exports even with `--check-zip`. It does not verify the contents of
a separately assembled source package.

## Check symbolic links before shipping

Run `python export_trace.py -C . --check-links --rev HEAD` to check
links in the target export, including when your checkout stores links as
ordinary files. For example, if `manual` points to `docs/a` and the rule
`docs/ export-ignore` hides its target, `--require manual` alone passes.
The additional check reports `link-excluded 'manual' blocked by 'docs/'`.
Include the target or remove the link from the export.

The check reads committed link blobs in a batch without following any
links on disk. It skips excluded links. Other possible rules are
`link-missing` (absent component), `link-not-directory` (file used as a
directory), `link-external` (absolute or outside the archive root),
`link-invalid` (empty or NUL-containing target) and `link-depth` (more
than 40 link traversals including the starting link, possibly a loop).
External references can be intentional.

Resolution uses case-sensitive POSIX components and treats exported
submodules as empty directories. It models a full Git tar export without
a prefix. It cannot predict extraction order, platform restrictions,
ZIP conversions, or extra files added by a build. Use trusted trees
with ordinary link sizes. Memory use includes the exported link contents.

## Compare a downloaded ZIP to the expected file list

Point `--rev` at the commit or tag used for the release. Supply the
exact wrapper directory if the host adds one. Leave out `--zip-prefix`
for a ZIP rooted directly at the source files.

```sh
python export_trace.py -C . --rev v1.3.0 --check-zip source.zip --zip-prefix project-1.3.0/ --json
```

The ZIP path is relative to the caller. Names are case-sensitive.
`zip-missing`, `zip-extra` and `zip-duplicate` refer to files relative
to the prefix. `zip-outside` reports a full member name outside it.
Directory entries are ignored. When the ZIP comment is exactly a
lowercase 40- or 64-digit hex ID and the revision identifies a commit,
`zip-revision` on path `.` indicates disagreement. A missing comment
is allowed. Git-generated ZIPs often include this ID.

Add `--require-commit-id FILE` to read a metadata file from this ZIP
instead of generating a local tar. Use repository-relative names without
the wrapper. Each requested ZIP metadata file is limited to 1 MiB.
Other files are checked by name only by default. Existing policies, comparisons
and symlink resolution still inspect the Git tree. Use trusted ZIPs
with UTF-8 or ASCII names. This check does not authenticate downloads,
validate every member's contents or assess extraction safety.

### Compare ZIP payloads with raw Git blobs

A ZIP can have the expected names, modes and commit comment yet contain
different bytes. For example, Git can apply line endings during export.
See [diaktoros #2873](https://github.com/coe0718/diaktoros/issues/2873).

```sh
python export_trace.py -C . --rev HEAD --check-zip source.zip --check-zip-modes --check-zip-bytes
```

Use this strict policy when you need exactly the stored source bytes.
Each expected file present in the ZIP, including symlink target text,
is streamed into the repository's Git blob hash format. Missing or
duplicate members still trigger the usual membership findings.

* `zip-crlf` means replacing CRLF pairs with LF reproduces the committed
  bytes. Check text attributes and Git configuration. This rule describes
  a byte transformation, including for binary files.
* `zip-content` means another difference. Review generated files, filters,
  LFS expansion and export-subst. Even intentional substitutions trigger
  this policy, including a correctly expanded commit ID.

Use trusted ZIPs. CPU time scales with decompressed size. Mismatched
files with CRLF can be read twice. This comparison does not authenticate
the commit or validate extraction behavior.


### Verify expanded Git LFS assets

When a release should contain the actual asset, compare the downloaded
ZIP to the pointer in a complete local Git repository. Use the exact
repository path without the ZIP prefix. Repeat --require-lfs for each
required file.

~~~sh
python export_trace.py -C . --rev v1 --check-zip release.zip --zip-prefix project-1/ --require-lfs assets/model.bin --check-zip-bytes
~~~

To cover new assets automatically, use the filter rules of the selected
revision. For example, check all LFS assets and compare ordinary files
with their committed bytes in the same pass.

~~~sh
python export_trace.py -C . --rev v1 --check-zip release.zip --zip-prefix project-1/ --require-lfs-all --check-zip-bytes --json
~~~

`--require-lfs-all` selects exported regular files with `filter=lfs`,
including matches from nested .gitattributes. It skips symlinks, submodules
and paths blocked by export-ignore. JSON field `lfs_matched` counts automatic
matches before checking ZIP contents. Zero matches alone is a success.
Combine with `--require-lfs FILE` to enforce specific assets even if their
rules disappear. Local Git attribute overrides can affect selection. Run
from the repository root in a clean environment. Large asset sets can take
time because each matching Git blob is inspected separately.

For selected paths this replaces raw blob comparison with a streamed
SHA-256 and size check against the committed pointer. Other paths retain
the usual checks. Without --check-zip-bytes only selected payloads are
verified. No working copy, LFS client or object download is required.

* lfs-reference means the commit lacks a supported pointer at a present
  file. Only regular files with canonical three-line v1 SHA-256 pointers
  (LF endings, no extensions, up to 1024 bytes) or empty blobs are supported.
  Empty blobs require empty ZIP files, following the
  [Git LFS specification](https://github.com/git-lfs/git-lfs/blob/main/docs/spec.md).
* zip-lfs-pointer means the ZIP contains the unchanged pointer.
* zip-lfs-size and zip-lfs-content indicate wrong length or digest.
* Absent, excluded, missing or nonregular assets also fail.

Review the publisher's archive settings or build the package from a
checkout populated with the intended assets. Trust the reference commit
and use a trusted ZIP. Time scales with the size of the expanded assets.

### Compare stored executable bits and symbolic links

```sh
python export_trace.py --rev HEAD --check-zip source.zip --check-zip-modes --json
```

Add the usual `--zip-prefix` if needed. Run this before extraction to
distinguish a packaging problem from an
[extractor dropping permissions](https://github.com/dotnet/msbuild/issues/9949).

* `zip-executable` means the Unix owner execute bit differs from Git,
  in either direction.
* `zip-type` means a symbolic link was stored as another type or a
  regular file has a conflicting type. Unix permission bits without a
  type are treated as a regular file.
* `zip-mode-unknown` means Git expects an executable or symlink and
  the ZIP lacks nonzero Unix mode metadata from a Unix creator. Git
  itself may omit these fields for ordinary non-executable files.

Rebuild from the intended revision with `git archive --format=zip -o source.zip HEAD`
when that fits your release process. The check does not compare link
targets, group permissions or the permissions after extraction.

## Verify version metadata in a source archive

To include the full Git commit ID, put `node: $Format:%H$` in
`.git_archival.txt` and add `.git_archival.txt export-subst` to
`.gitattributes`. Commit both files. Check the release commit or tag:

```sh
python export_trace.py -C . --rev HEAD --require-commit-id .git_archival.txt --json
```

Repeat `--require-commit-id FILE` for each small metadata file. This
implies `--require`. Without `--check-zip`, the check peels tags and runs local Git archive
once for the selected literal paths. It reads regular tar members in
memory without writing them to disk. Use trusted repositories because
Git can run configured filters. Size memory for the selected archive
and its contents. For a name starting with a dash, use
`--require-commit-id=-version`.

* `no-commit` means the revision identifies only a tree. Git needs a
  commit to expand the format marker.
* `unexpanded-id` means a literal `$Format:%H$` remains in the output.
  Check the committed export-subst rule.
* `missing-id` means the full lowercase commit ID was not found as a
  token delimited by non-hex characters or file boundaries.
* `nonregular` and `archive-absent` flag an unexpected member type or
  an expected member missing from the actual tar stream.

This checks presence anywhere in the file. It does not parse your
version format, verify tag descriptions or test a hosting provider's
download. Test the distributed artifact separately.

## CI and scope

Exit 0 means no findings. Exit 1 means at least one finding. Exit 2
indicates an invocation or Git error. JSON has tree (tree object ID),
files (blob count), and findings containing path, rule and blocked_by.
Directory paths end with a slash.

* blocked-exception reports an explicit unset under an excluded ancestor.
  The first blocking directory is shown. A broad exception may be intentional.
* excluded reports a required file blocked by itself or a parent.
* absent reports a required path that is not a tracked blob. Symlinks count
  as blobs. Submodule contents and directory requirements are unsupported.
* forbidden reports an exported path matched by a prohibition.
* newly-included identifies the former blocker in the base tree.
  newly-excluded identifies the current blocker in the target tree.
  With `--compare`, JSON also includes base_tree (the base tree object ID).
  A single path can trigger both a policy finding and a comparison finding.

The scanner queries committed tree entries and batches NUL-delimited
attribute lookups for files and directories. Memory use scales with the
path lists of the selected trees. Local Git attribute overrides can affect
both sides of a comparison. Git warnings
go to stderr. Use ordinary boolean export-ignore rules. Literal values
like `export-ignore=set` are ambiguous in Git's text output. Uncommitted
rules, path-limited exports, custom packaging and hosting behavior can
differ. Always test the final archive.

Run `python -m unittest -v` in the extracted directory. Tests create local
temporary repositories and compare fixtures with Git archive output.
Tested on Windows with Git 2.54.0 and Python 3.9.13. MIT license.

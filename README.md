# Export Trace

Find files that look included in Git attributes but disappear from a full
`git archive`. A directory with `export-ignore` stops archive traversal.
An explicit exception on a child can look correct in `git check-attr`
while the child never reaches the release.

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

The scanner queries committed tree entries and batches NUL-delimited
attribute lookups for files and directories. Memory use scales with the
path list. Local Git attribute overrides can affect results. Git warnings
go to stderr. Use ordinary boolean export-ignore rules. Literal values
like `export-ignore=set` are ambiguous in Git's text output. Uncommitted
rules, path-limited exports, custom packaging and hosting behavior can
differ. Always test the final archive.

Run `python -m unittest -v` in the extracted directory. Tests create local
temporary repositories and compare fixtures with Git archive output.
Tested on Windows with Git 2.54.0 and Python 3.9.13. MIT license.

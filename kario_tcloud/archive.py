"""A backup archive checked file by file before anything it saves is deleted: one decrypted archive (a gzipped tar
on stdin) read whole, each file's size and SHA-256; with --want LIST (sha256sum's lines, paths as the tar names them)
every file of LIST must be in it with that SHA-256 and nothing else; with --want-dir DIR, the files under DIR now
(the tar names them DIR's name/...). Prints one line; fails on an empty archive or any difference. Standard library
only.

  python3 -m kario_tcloud.archive [--name NAME] [--want LIST | --want-dir DIR] < archive.tar.gz
"""

import argparse
import gzip
import hashlib
import os
import sys
import tarfile
from pathlib import Path


def members(stream):
    """(entries, {path: (size, sha256)} of its files) of a gzipped tar stream, read to its end: tar stops at its
    end-of-archive blocks, gzip checks its CRC and length only at the very end (a cut archive fails there)."""
    files, entries = {}, 0
    g = gzip.GzipFile(fileobj=stream, mode="rb")
    with tarfile.open(fileobj=g, mode="r|") as t:
        for m in t:
            entries += 1
            if not m.isfile():
                continue
            h = hashlib.sha256()
            f = t.extractfile(m)
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
            files[m.name.removeprefix("./")] = (m.size, h.hexdigest())
    while g.read(1 << 20):
        pass
    return entries, files


def want_list(path):
    out = {}
    for line in Path(path).read_text().splitlines():
        if line.strip():
            s, name = line.split(None, 1)
            out[name.strip().removeprefix("./").lstrip("*")] = s
    return out


def want_dir(d):
    d = Path(d)
    out = {}
    for p in sorted(d.rglob("*")):
        if p.is_file() and not p.is_symlink():
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            out[f"{d.name}/{p.relative_to(d)}"] = h.hexdigest()
    return out


def compare(want, files):
    """(missing, not expected, different) between want ({path: sha256}) and files ({path: (size, sha256)})."""
    missing = sorted(set(want) - set(files))
    extra = sorted(set(files) - set(want))
    changed = sorted(n for n in set(want) & set(files) if want[n] != files[n][1])
    return missing, extra, changed


def main(argv=None, stdin=None):
    ap = argparse.ArgumentParser(prog="python3 -m kario_tcloud.archive")
    ap.add_argument("--name", default="archive")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--want")
    g.add_argument("--want-dir")
    a = ap.parse_args(argv)
    try:
        entries, files = members(stdin or sys.stdin.buffer)
    except (tarfile.TarError, OSError, EOFError) as e:
        print(f"{a.name}: not a whole gzipped tar ({e})", file=sys.stderr)
        return 1
    size = sum(s for s, _ in files.values())
    if not entries:
        print(f"{a.name}: empty", file=sys.stderr)
        return 1
    line = f"{a.name}: {entries} entries, {len(files)} files, {size} bytes"
    want = want_list(a.want) if a.want else want_dir(a.want_dir) if a.want_dir else None
    if want is not None:
        missing, extra, changed = compare(want, files)
        if missing or extra or changed:
            for what, names in (("missing", missing), ("not expected", extra), ("different", changed)):
                for n in names[:20]:
                    print(f"{a.name}: {what}: {n}", file=sys.stderr)
            print(f"{line}: {len(missing)} missing, {len(extra)} not expected, {len(changed)} different "
                  f"from {a.want or a.want_dir}", file=sys.stderr)
            return 1
        line += f", each the same SHA-256 as {'the node' if a.want else os.path.basename(a.want_dir.rstrip('/'))}'s {len(want)}"
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())

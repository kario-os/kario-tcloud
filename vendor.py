#!/usr/bin/env python3
"""kario-tcloud copied into a project, pinned: the package (with LICENSE) into DEST/kario_tcloud, replacing the copy
there, and DEST/kario-tcloud.lock with the repository's URL (--url, else the origin remote's, else the lock's), the
commit, the VERSION and the SHA-256 of the files copied. Only from a checkout without local changes, so that the
commit is what was copied. The project imports it from DEST and checks the copy with python3 -m
kario_tcloud.vendored (README.md, "Using it").

  python3 vendor.py [--url URL] DEST
  python3 vendor.py --projects [--force] PROJECT...
      every project's copy again, wherever a kario-tcloud.lock is in its tree (git's files, tracked or not), and
      what changed in each; nothing committed. A copy that is not what its lock says (changed in the project) is
      left as it is unless --force.
"""

import argparse
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from kario_tcloud import vendored  # noqa: E402

LOCK = "kario-tcloud.lock"


def git(*args):
    return subprocess.run(["git", "-C", str(HERE), *args], capture_output=True, text=True, check=True).stdout.strip()


def origin():
    return subprocess.run(["git", "-C", str(HERE), "remote", "get-url", "origin"], capture_output=True,
                          text=True).stdout.strip()


def hashes(d):
    """{path relative to d: SHA-256} of the files vendored.digest counts."""
    return {p.relative_to(d).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in vendored.files(d)}


def copy(dest, url, commit, version):
    """kario-tcloud into dest: [(A|M|D, path relative to dest)] of what changed, the lock too."""
    out, lock = dest / "kario_tcloud", dest / LOCK
    before = hashes(out) if out.is_dir() else {}
    old_lock = lock.read_text() if lock.exists() else None
    part = dest / "kario_tcloud.part"
    shutil.rmtree(part, ignore_errors=True)
    shutil.copytree(HERE / "kario_tcloud", part, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy(HERE / "LICENSE", part / "LICENSE")
    shutil.rmtree(out, ignore_errors=True)
    part.rename(out)
    new_lock = ("# kario-tcloud copied into kario_tcloud/ beside this file by its vendor.py, pinned: its repository,\n"
                "# the commit, its VERSION, the SHA-256 of the files (python3 -m kario_tcloud.vendored checks the\n"
                "# copy against it)\n"
                f"url={url}\ncommit={commit}\nversion={version}\nfiles={vendored.digest(out)}\n")
    lock.write_text(new_lock)
    after = hashes(out)
    changed = [("D" if k not in after else "A" if k not in before else "M", f"kario_tcloud/{k}")
               for k in sorted(before.keys() | after.keys()) if before.get(k) != after.get(k)]
    if old_lock != new_lock:
        changed.append(("A" if old_lock is None else "M", LOCK))
    return changed


def locks(project):
    """The kario-tcloud.lock files in project's tree: git's files (tracked, or untracked and not ignored) in a
    checkout, else every one outside .git and node_modules."""
    p = subprocess.run(["git", "-C", str(project), "ls-files", "-co", "--exclude-standard", "--", f"*{LOCK}"],
                       capture_output=True, text=True)
    if p.returncode == 0:
        found = {project / f for f in p.stdout.splitlines() if Path(f).name == LOCK}
    else:
        found = {f for f in project.rglob(LOCK) if not {".git", "node_modules"} & set(f.relative_to(project).parts)}
    return sorted(f for f in found if f.is_file())


def projects(names, url_arg, commit, version, force):
    """Every project's copies again, each said: 0, or 1 when a project had none or one was left as it was."""
    print(f"vendor: kario-tcloud {version} at {commit[:12]} into {len(names)} project(s); nothing committed")
    code = 0
    for name in names:
        project = Path(name)
        found = locks(project) if project.is_dir() else []
        if not found:
            print(f"{project}: no {LOCK} in its tree (vendor.py DEST once first)" if project.is_dir()
                  else f"{project}: no such directory")
            code = 1
        for lock in found:
            dest = lock.parent
            where = f"{project}: {dest.relative_to(project).as_posix() or '.'}"
            old = vendored.read_lock(lock)
            err = vendored.check(lock, dest / "kario_tcloud") if (dest / "kario_tcloud").is_dir() else ""
            if err and not force:
                print(f"{where}: left as it is: {err} (--force: replaced)")
                code = 1
                continue
            changed = copy(dest, url_arg or origin() or old.get("url", ""), commit, version)
            was = f"{old.get('version', '?')} at {old.get('commit', '?')[:12]}"
            if not changed:
                print(f"{where}: {was}, unchanged")
                continue
            print(f"{where}: {was} -> {version} at {commit[:12]}, {len(changed)} file(s):")
            for kind, path in changed:
                print(f"  {kind} {path}")
    return code


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", help="the repository's URL in the lock (default: the origin remote's)")
    ap.add_argument("--projects", action="store_true", help="the arguments are projects: every copy in each again")
    ap.add_argument("--force", action="store_true", help="with --projects: a copy changed in its project replaced too")
    ap.add_argument("dest", type=Path, nargs="+", help="DEST (or, with --projects, PROJECT...)")
    a = ap.parse_args(argv)
    if not a.projects and len(a.dest) > 1:
        ap.error("one DEST (several projects: --projects)")
    if git("status", "--porcelain"):
        print("vendor: this checkout has local changes: commit them first", file=sys.stderr)
        return 1
    commit, version = git("rev-parse", "HEAD"), (HERE / "VERSION").read_text().strip()
    if a.projects:
        if not (a.url or origin()) and any(not vendored.read_lock(f).get("url") for p in a.dest if p.is_dir()
                                           for f in locks(p)):
            print("vendor: no origin remote and a lock without a url: --url URL", file=sys.stderr)
            return 1
        return projects(a.dest, a.url, commit, version, a.force)
    dest = a.dest[0]
    lock = dest / LOCK
    url = a.url or origin() or (vendored.read_lock(lock).get("url") if lock.exists() else "")
    if not url:
        print("vendor: no origin remote and no lock with a url: --url URL", file=sys.stderr)
        return 1
    if not dest.is_dir():
        print(f"vendor: no directory {dest}", file=sys.stderr)
        return 1
    copy(dest, url, commit, version)
    print(f"vendor: kario-tcloud {version} at {commit[:12]} into {dest / 'kario_tcloud'}, {lock}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

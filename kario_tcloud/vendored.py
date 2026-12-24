"""A project's copy of kario-tcloud checked against its lock file (kario-tcloud.lock beside the copy, written by
kario-tcloud's vendor.py): the commit it was copied from and the SHA-256 of its files, so that a change made to the
copy instead of to kario-tcloud is found; and, asked, whether that commit is still the repository's main.

  python3 -m kario_tcloud.vendored [LOCK]   the copy this module is in against LOCK (default: kario-tcloud.lock
                                            beside it)
  python3 -m kario_tcloud.vendored --latest [--strict] [LOCK]
                                            LOCK's commit against the main of LOCK's url (git ls-remote), one line:
                                            a warning when main is another commit; offline, said. Exit 0 (--strict:
                                            1 when main is another commit, for CI)
"""

import argparse
import hashlib
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def files(d):
    d = Path(d)
    return sorted(p for p in d.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")


def digest(d):
    """The SHA-256 of sha256sum's lines of every file under d (paths relative to d, sorted)."""
    d = Path(d)
    lines = "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(d).as_posix()}\n" for p in files(d))
    return hashlib.sha256(lines.encode()).hexdigest()


def read_lock(path):
    out = {}
    for line in Path(path).read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def check(lock, d=HERE):
    """"" when the copy d is what lock names, else what differs."""
    want = read_lock(lock)
    if not want.get("commit") or not want.get("files"):
        return f"{lock}: no commit= or files="
    have = digest(d)
    if have != want["files"]:
        return (f"{d} is not kario-tcloud {want['commit'][:12]} as {lock} says (files {have[:12]}, not "
                f"{want['files'][:12]}): change kario-tcloud and vendor it again (its vendor.py), not the copy")
    return ""


def ls_remote(url, timeout=20):
    """git ls-remote's lines for url's main; OSError (or subprocess.TimeoutExpired) when it could not ask. No prompt
    for a password: a repository that needs one and has none is one that could not be asked. HTTPS_PROXY, when set,
    over git's own http.proxy: the proxy this run's tccli takes too."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    cmd = ["git", *(["-c", f"http.proxy={proxy}"] if proxy else []), "ls-remote", url, "refs/heads/main"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    if p.returncode:
        err = p.stderr.strip().splitlines()
        raise OSError(err[-1] if err else f"git ls-remote: exit {p.returncode}")
    return p.stdout


def latest(lock, ls_remote=ls_remote):
    """Whether lock's commit is the main of lock's url: ("latest" | "behind" | "unknown", one line saying so).
    "behind" is main at another commit: kario-tcloud's history is one commit amended in place, so another commit on
    main is a newer kario-tcloud (or this one not pushed yet)."""
    v = read_lock(lock)
    url, commit, version = v.get("url", ""), v.get("commit", ""), v.get("version", "?")
    if not url or not commit:
        return "unknown", f"kario-tcloud: {lock} has no url= or commit=: whether it is the latest not checked"
    try:
        out = ls_remote(url)
    except (OSError, subprocess.SubprocessError) as e:
        why = " ".join(str(e).split())[:160]
        return "unknown", (f"kario-tcloud: {url} not reached (offline?): whether {commit[:12]} is the latest not "
                           f"checked ({why})")
    main = next((line.split()[0] for line in out.splitlines() if line.split()[1:] == ["refs/heads/main"]), "")
    if not main:
        return "unknown", f"kario-tcloud: {url} has no main: whether {commit[:12]} is the latest not checked"
    if main == commit:
        return "latest", f"kario-tcloud {version} at {commit[:12]} is the latest ({url} main)"
    return "behind", (f"kario-tcloud: warning: this copy is {commit[:12]} ({version}) but {url} main is {main[:12]}: "
                      f"vendor main again (make cloud-kario-tcloud), unless this copy is not pushed yet")


def main(argv=None, ls_remote=ls_remote):
    ap = argparse.ArgumentParser(prog="python3 -m kario_tcloud.vendored", description=__doc__.split("\n\n")[0])
    ap.add_argument("--latest", action="store_true", help="LOCK's commit against its url's main (git ls-remote)")
    ap.add_argument("--strict", action="store_true", help="with --latest: exit 1 when main is another commit (CI)")
    ap.add_argument("lock", nargs="?", type=Path, default=HERE.parent / "kario-tcloud.lock")
    a = ap.parse_args(sys.argv[1:] if argv is None else argv)
    if a.latest:
        if not a.lock.exists():
            print(f"kario-tcloud: no {a.lock}: whether it is the latest not checked", file=sys.stderr)
            return 2 if a.strict else 0
        state, line = latest(a.lock, ls_remote)
        print(line, file=sys.stdout if state == "latest" else sys.stderr)
        return 1 if a.strict and state == "behind" else 0
    if not a.lock.exists():
        print(f"kario-tcloud: no {a.lock}", file=sys.stderr)
        return 2
    err = check(a.lock)
    if err:
        print(f"kario-tcloud: {err}", file=sys.stderr)
        return 1
    v = read_lock(a.lock)
    print(f"kario-tcloud {v.get('version', '?')} at {v['commit'][:12]}, as {a.lock.name} says")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""tccli as kario-tcloud calls it: one process per API call, its JSON answer, a failure as Fail. tccli keeps its
own credentials (tccli configure, or its environment); nothing here reads them."""

import json
import os
import subprocess
import uuid

from . import Fail


def run_cli(cmd):
    """cmd's JSON answer; Fail with its error text when it exits non-zero."""
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise Fail(f"{' '.join(cmd[:3])}: {(p.stderr.strip() or p.stdout.strip())}")
    return json.loads(p.stdout) if p.stdout.strip() else {}


def run_plain(cmd):
    """cmd's text (coscli and tccli cos answer in text): Fail when it exits non-zero or prints an "Error:" line,
    which tccli cos does with status 0."""
    p = subprocess.run(cmd, capture_output=True, text=True)
    out = (p.stdout + p.stderr).strip()
    if p.returncode != 0 or any(line.startswith("Error:") for line in out.splitlines()):
        raise Fail(f"{' '.join(cmd[:3])}: {out}")
    return p.stdout


def tccli(run, local, service, action, params, region=None, by_file=False):
    """tccli SERVICE ACTION with params on the command line, or by_file from a private file in local: a secret never
    goes on a command line (every process on the machine reads those), and a parameter that is a JSON text stays
    text there."""
    cmd = ["tccli", service, action] + (["--region", region] if region else [])
    if not by_file:
        for k, v in params.items():
            cmd += [f"--{k}", v if isinstance(v, str) else json.dumps(v)]
        return run(cmd)
    if local is None:
        raise Fail(f"tccli {service} {action}: a directory for its parameters' file is needed")
    local.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = local / f".tccli-{uuid.uuid4().hex}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(params, f)
        return run(cmd + ["--cli-input-json", f"file://{path}"])
    finally:
        path.unlink(missing_ok=True)

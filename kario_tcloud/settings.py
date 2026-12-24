"""A project's settings and state on the machine that runs its tools: a TOML file in the repository with a local one
(not in git) over it, table by table, and private files written whole or not at all.

A project with several environments, each its own server, keeps one file: the tables every environment shares, and
an [envs.<name>] table for each environment over them (env), with its own region, zone, instance type, DNS names and
buckets:

    [tencent]
    region = "ap-guangzhou"
    zone = "ap-guangzhou-6"
    instance_type = "SA2.MEDIUM2"

    [envs.eu.tencent]
    region = "eu-frankfurt"
    zone = "eu-frankfurt-1"

    [envs.eu.dns]
    names = ["eu-api"]
"""

import copy
import hashlib
import json
import os
import tomllib
from pathlib import Path

ENVS = "envs"


def merge(base, over):
    """over's values into base, table by table (a table in both merged, anything else replaced); base."""
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            merge(base[k], v)
        else:
            base[k] = v
    return base


def env(cfg, name):
    """The settings of the environment name: its [envs.<name>] table over the others, table by table, without the
    envs table; a copy, cfg left as it is. An environment without a table of its own has the shared settings."""
    base = copy.deepcopy({k: v for k, v in cfg.items() if k != ENVS})
    return merge(base, copy.deepcopy((cfg.get(ENVS) or {}).get(name) or {}))


def envs(cfg):
    """The environments cfg has a table for ([envs.<name>]), sorted."""
    return sorted(cfg.get(ENVS) or {})


def load(path, local=None, env_name=None):
    """The TOML file path, with local/<its name> over it when there is one; env_name: that environment's settings
    (env)."""
    path = Path(path)
    cfg = tomllib.loads(path.read_text())
    if local is not None:
        over = Path(local) / path.name
        if over.exists():
            merge(cfg, tomllib.loads(over.read_text()))
    return cfg if env_name is None else env(cfg, env_name)


def write_private(path, text):
    """path written whole or not at all, readable by its owner only (its directory made, mode 700)."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.unlink(missing_ok=True)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    part.replace(path)


def read_json(path):
    """path's JSON, or None when there is no such file."""
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else None


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

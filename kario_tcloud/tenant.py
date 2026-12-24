"""A project's service as a tenant on a host another project runs, by configuration: its units in a systemd slice of
its own (a share of the host's memory and CPU), its site in the host's front (a shared Caddy, or k3s's Traefik), its
files, user and packages, each recorded on the host so that removing it takes away exactly what it added; the host,
its front and its DNS are never the tenant's to change. The host's side is tenant.sh beside this module, sent with
each call (README.md; docs/design.md, "Tenants").

An environment's settings ([envs.<name>] over the shared tables, kario_tcloud.settings) say whose host it runs on:

    [host]
    mode = "tenant"                 # "own" (the default): a VM of the project's own, made and destroyed by it
    front = "caddy"                 # the host's front: "caddy" or "traefik" (k3s)
    instance = "ins-..."            # the host's instance (TAT), in region ([tencent] region when empty)
    address = ""                    # or user@address (SSH)
    name = "app.example.org"        # the site's DNS name (or a list); the host's DNS points it there
    memory_max = "384M"             # the slice: every unit of the service within it
    cpu_quota = "100%"              # of one core
    cpu_weight = 50                 # against the host's other services under contention (systemd's default: 100)
    min_available_mb = 1024         # what the host keeps available besides memory_max, or the first deploy refuses

    [service]
    name = "myproj"                 # the tenant's name: myproj.slice, /etc/myproj, /opt/myproj, /var/lib/myproj, ...
    unit = "myproj-server"          # the unit the front reaches (a .service)
    units = ["myproj-job.timer", "myproj-job.service"]   # its other units
    user = "myproj"                 # the user it runs as: made when missing
    port = 18080                    # where the unit listens on the host
    health = "/health"              # its health path
    packages = []                   # Debian packages it needs (installed only when that upgrades nothing)
    env_files = ["/etc/myproj.env"] # its settings files outside its directories
    data = ["/var/lib/myproj"]      # what a backup takes (its directories' own data, nothing of the host's)

  python3 -m kario_tcloud.tenant --settings FILE [--local DIR] [--env NAME] [--tag TAG] COMMAND [ARG...]

    mode                     own or tenant
    env                      shell lines for the project's scripts: the host (CLOUD_INSTANCE, CLOUD_REGION, CLOUD_HOST;
                             another one set is refused), CLOUD_XFER_DIR, CLOUD_HOST_MODE, CLOUD_FRONT, CLOUD_TENANT_*
    plan                     what a deploy adds to the host
    facts                    the host's facts (KEY=value); nothing changes
    check                    facts, then whether the service may be a tenant there as the settings say: a shell line
                             (TENANT_LISTEN, TENANT_PROXIES, TENANT_ISSUER, TENANT_FIRST, TENANT_FILES) to eval, what
                             it found on stderr; or exit 1
    prepare                  the packages, the user, the directories
    venv DIR [PROMPT]        DIR a venv with pip (pip from its pinned wheel where Python has no ensurepip)
    slice                    the slice unit
    dropin UNIT [--listen ADDR] [--exec-start CMD]
                             a drop-in putting UNIT into the slice (the main unit: its memory_max, and with Traefik,
                             waiting for ADDR; CMD in place of its ExecStart)
    manifests --listen ADDR [--issuer NAME]
                             the objects for k3s's Traefik
    install [UNIT...]        stdin: a tar of files named from / (etc/..., opt/...), each the tenant's; UNITs restarted
    front [--listen ADDR] [--issuer NAME]
                             the site in the host's front: Caddy's from stdin; Traefik's objects from stdin, else these
    health --listen ADDR [--path PATH]
                             the health path on the unit, then through the host's front by each name
    status                   the units, the slice's memory and CPU, the front, the host's memory
    backup DIR               the data directories into DIR (a gzipped tar), checked file by file
    remove                   the service off the host by its record, then asked for anything of it left
    leftovers                anything of the service still on the host

Every command but mode, env, plan, slice, dropin and manifests runs on the host through kario_tcloud.remote (its
CLOUD_* settings from the environment; CLOUD_XFER_DIR defaults to the tenant's own, [host] xfer_dir). facts, remove
and leftovers go without the sealed transfer (nothing secret either way, and remove takes the transfer's directory
away); the others as CLOUD_XFER_BUCKET says.
"""

import argparse
import base64
import copy
import gzip
import io
import json
import os
import re
import shlex
import sys
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import Fail
from . import settings as tsettings
from .archive import compare, members
from .remote import Remote
from .settings import write_private

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "tenant.sh"
MODES = ("own", "tenant")
FRONTS = ("caddy", "traefik")
LE_PRODUCTION = "https://acme-v02.api.letsencrypt.org/directory"
# pip for a venv on a host whose Python has no ensurepip (Debian / Ubuntu without python3-venv: a tenant does not
# install it, it would upgrade the host's Python), fetched there and checked
PIP_WHEEL_URL = ("https://files.pythonhosted.org/packages/81/58/267b69da183283de67d6f1567dca30b7725f556a5a96451a096e"
                 "426097e4/pip-26.3.1-py3-none-any.whl")
PIP_WHEEL_SHA256 = "5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb"
# the shared sealed transfer's directory (kario_tcloud.xfer) before a tenant had its own: a record that says the
# tenant's calls made it has it taken away with the tenant
SHARED_XFER = "/var/lib/tcloud/xfer"

HOST = {"mode": "own", "front": "caddy", "instance": "", "region": "", "address": "", "name": "",
        "memory_max": "384M", "cpu_quota": "100%", "cpu_weight": 50, "tasks_max": 256, "min_available_mb": 1024,
        "namespace": "", "tls_issuer": "", "tls_cert": "", "tls_key": "", "caddyfile": "/etc/caddy/Caddyfile",
        "sites": "/etc/caddy/sites/*.caddy", "xfer_dir": ""}
SERVICE = {"name": "", "unit": "", "units": [], "user": "", "port": 0, "health": "/health", "memory_max": "",
           "python": "", "packages": [], "env_files": [], "data": [], "dirs": [], "record": ""}

NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")
UNIT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]*\.(service|timer|socket|path)")
DNS = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
K8S = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
SIZE = re.compile(r"[1-9][0-9]*[KMG]")
PATH = re.compile(r"/[A-Za-z0-9._+@/-]+")
PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]+")
# where nothing of a tenant may be: the host's own system directories (a tenant's go below them)
SYSTEM = {"/", "/etc", "/opt", "/srv", "/var", "/var/lib", "/var/backups", "/usr", "/usr/local", "/home", "/root",
          "/run", "/tmp", "/var/tmp", "/etc/systemd", "/etc/systemd/system", "/boot", "/bin", "/sbin", "/lib"}


def mb(size):
    """A size like 384M in MB."""
    s = str(size)
    n = int(s[:-1]) if s[-1:] in "KMG" and s[:-1].isdigit() else int(s)
    return {"K": n // 1024, "M": n, "G": n * 1024}.get(s[-1:], n)


def version(text):
    """(3, 12) of "3.12"; None when it is not one."""
    m = re.fullmatch(r"(\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


@dataclass
class Config:
    """An environment's [host] and [service], with their defaults; region: its [tencent] region."""
    host: dict
    service: dict
    region: str = ""
    env: str = ""

    @property
    def mode(self):
        return self.host["mode"]

    @property
    def tenant(self):
        return self.mode == "tenant"

    @property
    def name(self):
        return self.service["name"]

    @property
    def front(self):
        return self.host["front"]

    @property
    def names(self):
        n = self.host["name"]
        return [n] if isinstance(n, str) and n else list(n or [])

    @property
    def unit(self):
        u = self.service["unit"]
        return u if "." in u else f"{u}.service"

    @property
    def units(self):
        others = [u if "." in u else f"{u}.service" for u in self.service["units"]]
        return [self.unit] + [u for u in others if u != self.unit]

    @property
    def slice(self):
        return f"{self.name}.slice"

    @property
    def user(self):
        return self.service["user"] or self.name

    @property
    def port(self):
        return self.service["port"]

    @property
    def dirs(self):
        n = self.name
        return list(self.service["dirs"]) or [f"/etc/{n}", f"/opt/{n}", f"/srv/{n}", f"/var/lib/{n}", f"/var/backups/{n}"]

    @property
    def data(self):
        return list(self.service["data"]) or [f"/var/lib/{self.name}"]

    @property
    def files(self):
        return list(self.service["env_files"])

    @property
    def record(self):
        return self.service["record"] or f"/etc/{self.name}/tenant.env"

    @property
    def xfer_dir(self):
        return self.host["xfer_dir"] or f"{os.path.dirname(self.record)}/xfer"

    @property
    def namespace(self):
        return self.host["namespace"] or self.name

    @property
    def instance(self):
        return self.host["instance"]

    @property
    def host_region(self):
        return self.host["region"] or self.region

    def where(self):
        """The host as words: its instance and region, or its SSH address."""
        return f"{self.instance} in {self.host_region}" if self.instance else self.host["address"]


def config(cfg, env=""):
    """An environment's settings (kario_tcloud.settings.env's, or a project without environments') as a Config: [host]
    and [service] with their defaults. A tenant's are checked: Fail saying what is wrong."""
    host = {**HOST, **(cfg.get("host") or {})}
    service = {**SERVICE, **(cfg.get("service") or {})}
    c = Config(host, service, (cfg.get("tencent") or {}).get("region", ""), env)
    if c.mode not in MODES:
        raise Fail(f"[host] mode = {c.mode!r}: own or tenant")
    if c.tenant:
        bad = problems(c)
        if bad:
            raise Fail(f"{env + ': ' if env else ''}[host] and [service] of a tenant: " + "; ".join(bad))
    return c


def problems(c):
    """What is wrong with a tenant's settings, a line each."""
    h, s, bad = c.host, c.service, []
    if h["front"] not in FRONTS:
        bad.append(f"front = {h['front']!r}: caddy or traefik")
    if not (h["instance"] or h["address"]):
        bad.append("instance (TAT) or address (SSH, user@address): the host")
    if not c.names or not all(isinstance(n, str) and DNS.fullmatch(n) for n in c.names):
        bad.append(f"name = {h['name']!r}: the site's DNS name (the host's DNS points it there)")
    for k in ("memory_max",):
        if not SIZE.fullmatch(str(h[k])):
            bad.append(f"{k} = {h[k]!r}: a size like 384M")
    if s["memory_max"] and not SIZE.fullmatch(str(s["memory_max"])):
        bad.append(f"[service] memory_max = {s['memory_max']!r}: a size like 300M, or \"\"")
    if not re.fullmatch(r"[1-9][0-9]*%", str(h["cpu_quota"])):
        bad.append(f"cpu_quota = {h['cpu_quota']!r}: a share of one core like 100%")
    if not (isinstance(h["cpu_weight"], int) and 1 <= h["cpu_weight"] <= 10000):
        bad.append(f"cpu_weight = {h['cpu_weight']!r}: 1-10000 (systemd's default is 100)")
    if not (isinstance(h["tasks_max"], int) and h["tasks_max"] >= 16):
        bad.append(f"tasks_max = {h['tasks_max']!r}: at least 16")
    if not isinstance(h["min_available_mb"], int) or h["min_available_mb"] < 0:
        bad.append(f"min_available_mb = {h['min_available_mb']!r}: MB")
    if bool(h["tls_cert"]) != bool(h["tls_key"]):
        bad.append("tls_cert and tls_key: both (the host's certificate files) or neither")
    if not K8S.fullmatch(c.namespace):
        bad.append(f"namespace = {c.namespace!r}: a Kubernetes namespace name")
    if not NAME.fullmatch(str(s["name"])):
        bad.append(f"[service] name = {s['name']!r}: the tenant's name, lowercase letters, digits and -")
        return bad
    if not UNIT.fullmatch(c.unit) or not c.unit.endswith(".service"):
        bad.append(f"[service] unit = {s['unit']!r}: the systemd service the front reaches")
    for u in c.units[1:]:
        if not UNIT.fullmatch(u):
            bad.append(f"[service] units: {u!r} is not a unit's name")
    if not NAME.fullmatch(c.user):
        bad.append(f"[service] user = {c.user!r}: a system user's name")
    if not (isinstance(s["port"], int) and 1024 <= s["port"] <= 65535):
        bad.append(f"[service] port = {s['port']!r}: its TCP port on the host, 1024-65535")
    if not str(s["health"]).startswith("/"):
        bad.append(f"[service] health = {s['health']!r}: a path")
    if s["python"] and not version(str(s["python"])):
        bad.append(f"[service] python = {s['python']!r}: the oldest Python it runs on, like 3.11")
    for p in s["packages"]:
        if not PACKAGE.fullmatch(str(p)):
            bad.append(f"[service] packages: {p!r} is not a package's name")
    paths = [*c.dirs, *c.files, *c.data, c.record, c.xfer_dir]
    for p in paths:
        if not PATH.fullmatch(str(p)) or "/../" in f"{p}/" or "/./" in f"{p}/" or p.rstrip("/") in SYSTEM:
            bad.append(f"{p!r}: not a path of the tenant's own (absolute, below the host's system directories)")
    for p in [*c.data, c.record, c.xfer_dir]:
        if not any(p.startswith(d.rstrip("/") + "/") or p == d for d in c.dirs):
            bad.append(f"{p}: not under one of the tenant's directories ({', '.join(c.dirs)})")
    if os.path.dirname(c.record) not in c.dirs:
        bad.append(f"[service] record = {c.record!r}: a file in one of the tenant's directories")
    for p in c.files:
        if any(p.startswith(d.rstrip("/") + "/") for d in c.dirs) or p.startswith("/etc/systemd/"):
            bad.append(f"[service] env_files: {p} is under the tenant's directories or systemd's (not an env file of "
                       "its own)")
    return bad


def mode(cfg):
    """own or tenant, as [host] mode says."""
    m = (cfg.get("host") or {}).get("mode", "own")
    if m not in MODES:
        raise Fail(f"[host] mode = {m!r}: own or tenant")
    return m


def refuse(c, what, project="the project"):
    """Fail when c (a Config) is a tenant's: what (a VM made, destroyed, ...) is not for a host the project does not
    own."""
    if c.tenant:
        raise Fail(f"{c.env + ' is ' if c.env else ''}a tenant on {c.where()}, a host {project} does not own: {what}")


@dataclass
class Placement:
    """What a deploy does on the host, decided from its facts: listen (where the unit listens: 127.0.0.1 behind
    Caddy, the node's address on the pod network behind Traefik), proxies (whose X-Forwarded-For it takes), issuer
    (Traefik: the ClusterIssuer of its certificate; "" with the host's certificate files), first (no record of the
    tenant on the host yet)."""
    listen: str
    proxies: str
    issuer: str = ""
    first: bool = True
    facts: dict = field(default_factory=dict, repr=False)


def env_lines(c, env):
    """Shell lines that export what a project's scripts read of a tenant's host: the host's CLOUD_INSTANCE,
    CLOUD_REGION and CLOUD_HOST (another one already set stops the script: a value left from another server must not
    send the deploy there), CLOUD_XFER_DIR (the tenant's own), CLOUD_HOST_MODE, CLOUD_FRONT, CLOUD_TENANT_NAME (the
    site's first name), CLOUD_TENANT_NAMES (comma-separated), CLOUD_TENANT_PORT. Of an own host: CLOUD_HOST_MODE=own."""
    q = shlex.quote
    if not c.tenant:
        return ["export CLOUD_HOST_MODE=own"]
    out = []
    for var, val in (("CLOUD_INSTANCE", c.instance), ("CLOUD_HOST", c.host["address"])):
        out.append(f'if [ -n "${{{var}:-}}" ] && [ "${var}" != {q(val)} ]; then echo "tenant: {var}=${var} is set, '
                   f'but {env} is a tenant on {c.where()} ([host]): unset {var}" >&2; exit 1; fi')
    out.append("unset CLOUD_TAG")
    out.append(f"export CLOUD_HOST_MODE=tenant CLOUD_ENV={q(env)} CLOUD_INSTANCE={q(c.instance)} "
               f"CLOUD_REGION={q(c.host_region)} CLOUD_HOST={q(c.host['address'])} CLOUD_ADDRESS= "
               f"CLOUD_XFER_DIR={q(c.xfer_dir)}")
    out.append(f"export CLOUD_FRONT={q(c.front)} CLOUD_TENANT_NAME={q(c.names[0])} "
               f"CLOUD_TENANT_NAMES={q(','.join(c.names))} CLOUD_TENANT_PORT={int(c.port)}")
    return out


def plan_lines(c, project=None):
    """What a deploy adds to the host, as lines."""
    front = {"caddy": f"the host's Caddy: a site file in {os.path.dirname(c.host['sites'])}/ (or the directory its "
                      "Caddyfile imports)",
             "traefik": f"k3s's Traefik: an Ingress in the namespace {c.namespace}"}[c.front]
    cap = f", {c.unit} {c.service['memory_max']}" if c.service["memory_max"] else ""
    return [f"deploy adds: {' '.join(c.units)} on port {c.port} under the user {c.user} in {c.slice} (memory "
            f"{c.host['memory_max']}{cap}; CPU {c.host['cpu_quota']} of a core, weight {c.host['cpu_weight']}), "
            f"{front}" + (f"; packages {' '.join(c.service['packages'])} (only if that upgrades nothing)"
                          if c.service["packages"] else ""),
            f"the site: {', '.join('https://' + n for n in c.names)} (the host's DNS; nothing made or deleted)"]


class Tenant:
    """c: a tenant's Config; remote: a kario_tcloud.remote.Remote reaching its host (as root); tag: the project's
    tag key, the managed-by label of what it adds to k3s; local: the project's state directory (its record of the
    deploy, tenant-<env>.json); out: a line printer."""

    RUN = 'b=$1; shift; bash -c "$(printf %s "$b" | base64 -d | gunzip)" tenant.sh "$@"'

    def __init__(self, c, remote=None, tag="", local=None, out=None, err=None, script=SCRIPT):
        self.c, self.remote, self.tag, self.local = c, remote, tag or f"{c.name}-tenant", local
        self.out = out or (lambda line: print(line, flush=True))
        self.err = err
        self.script = Path(script)

    # ---- the host's side ----
    def settings(self):
        """tenant.sh's T_* settings."""
        c = self.c
        return {"T_NAME": c.name, "T_USER": c.user, "T_UNIT": c.unit, "T_UNITS": " ".join(c.units),
                "T_DIRS": " ".join(c.dirs), "T_FILES": " ".join(c.files), "T_DATA": " ".join(c.data),
                "T_PACKAGES": " ".join(c.service["packages"]), "T_RECORD": c.record, "T_XFER": c.xfer_dir,
                "T_FRONT": c.front, "T_PORT": str(c.port), "T_NAMES": " ".join(c.names), "T_NAMESPACE": c.namespace,
                "T_LABEL": self.tag, "T_ISSUER": c.host["tls_issuer"], "T_CERT": c.host["tls_cert"],
                "T_KEY": c.host["tls_key"], "T_CADDYFILE": c.host["caddyfile"], "T_SITES": c.host["sites"]}

    def blob(self):
        """tenant.sh with its settings before it, gzipped, base64: the first argument of RUN."""
        head = "".join(f"{k}={shlex.quote(v)}\n" for k, v in self.settings().items())
        text = self.script.read_text()
        first, _, rest = text.partition("\n")
        return base64.b64encode(gzip.compress((first + "\n" + head + rest).encode(), mtime=0)).decode()

    def plain(self):
        """The remote without the sealed transfer: for what carries no secret either way."""
        r = copy.copy(self.remote)
        r.xfer_bucket = ""
        return r

    def call(self, cmd, *args, stdin=None, sealed=True, timeout=900, out=None):
        """tenant.sh CMD ARGS on the host as root; its stdout (bytes) when out is None, else written to out. Fail when
        it exits other than 0."""
        if self.remote is None:
            raise Fail("no way to the host (kario_tcloud.remote)")
        r = self.remote if sealed else self.plain()
        buf, err = (io.BytesIO() if out is None else out), io.StringIO()
        code = r.run("set -euo pipefail; " + self.RUN, [self.blob(), cmd, *map(str, args)], stdin=stdin,
                     timeout=timeout, out=buf, err=err)
        text = buf.getvalue() if out is None else b""
        if code != 0:
            tail = (text.decode(errors="replace").strip() + "\n" + err.getvalue().strip()).strip()[-2000:]
            raise Fail(f"tenant.sh {cmd} on {self.c.where()}: exit {code}" + (f"\n{tail}" if tail else ""))
        if err.getvalue():
            (self.err or sys.stderr).write(err.getvalue())
        return text

    def say(self, data):
        for line in data.decode(errors="replace").splitlines():
            self.out(line)

    # ---- before a deploy ----
    def facts(self):
        """The host's facts (tenant.sh facts), read without the sealed transfer: nothing secret either way, and it
        comes before the first sealed call, which makes the transfer's directory there."""
        facts = {}
        for line in self.call("facts", sealed=False).decode(errors="replace").splitlines():
            k, sep, v = line.partition("=")
            if sep and re.fullmatch(r"[a-z_]+", k):
                facts[k] = v
        if "os" not in facts:
            raise Fail("the host said nothing of itself")
        return facts

    def decide(self, facts):
        """A Placement from the host's facts, or Fail when the service may not be a tenant there as the settings say:
        its front runs, its names and namespace are nobody else's, its port is free (or its own unit's), Python is
        new enough, and on a first deploy the host keeps min_available_mb besides the slice's memory_max."""
        c, f = self.c, facts

        def no(why):
            raise Fail(f"{c.name} as a tenant on {c.where()}: {why}")
        if f.get("own"):
            no(f"{c.name} is there already, not as a tenant ({f['own']}): not a host to be a tenant on as it is")
        installed = f.get("installed", "")
        if installed and installed != c.front:
            no(f"it is a tenant there behind the host's {installed}, not {c.front}: remove it first")
        want = version(str(c.service["python"]))
        if want and (version(f.get("python", "")) or (0, 0)) < want:
            no(f"the host's python3 is {f.get('python') or 'none'}: {c.name} needs {c.service['python']} or newer")
        if f.get("port_user") and f.get("port_unit") != c.unit:
            who = f["port_user"] + (f" ({f['port_unit']})" if f.get("port_unit") else "")
            no(f"port {c.port} is in use by {who}: [service] port = <a free one>")
        first = not installed and f.get("record", "no") != "yes"
        if first:
            need, have = mb(c.host["memory_max"]), int(f.get("mem_available_mb") or 0)
            if have - need < c.host["min_available_mb"]:
                no(f"the host has {have} MB available: {c.name}'s {need} MB ([host] memory_max) would leave less than "
                   f"{c.host['min_available_mb']} MB for the rest")
        names = ", ".join(c.names)
        if c.front == "caddy":
            if f.get("caddy", "none") != "active":
                no(f"the host's Caddy is {f.get('caddy', 'none')}: front = caddy needs the host's own running Caddy")
            if f.get("caddyfile", "none") != "present":
                no(f"the host's Caddy has no {c.host['caddyfile']}")
            if f.get("name_claimed"):
                no(f"the host's Caddy names {names} already ({f['name_claimed']}): left alone")
            return Placement("127.0.0.1", "127.0.0.1", "", first, f)
        if f.get("kubectl", "none") != "ok":
            no("no kubectl there that reaches the cluster: front = traefik needs k3s (or kubectl and its KUBECONFIG)")
        if f.get("nodes", "0") != "1":
            no(f"the cluster has {f.get('nodes', '0')} nodes: the unit runs on this one, and Traefik may run on another "
               "(one node only)")
        if f.get("gateway_up", "no") != "yes":
            no(f"the node's address on the pod network ({f.get('gateway') or '?'}) is not up")
        if f.get("ingressclass") != "traefik":
            no("the cluster has no IngressClass traefik")
        if f.get("ns_label", "none") not in ("none", self.tag):
            no(f"the namespace {c.namespace} is there and not {c.name}'s (managed-by: {f['ns_label'] or 'nobody'}): "
               "[host] namespace = <another>")
        if f.get("name_claimed"):
            no(f"{names} is routed already by {f['name_claimed']}: left alone")
        issuer = ""
        if c.host["tls_cert"]:
            if f.get("tls_files") != "ok":
                no(f"no readable {c.host['tls_cert']} and {c.host['tls_key']} there ([host] tls_cert, tls_key)")
        elif c.host["tls_issuer"]:
            if f.get("issuer_ready") != "True":
                no(f"the host's ClusterIssuer {c.host['tls_issuer']} is not ready ({f.get('issuer_ready', 'none')})")
            issuer = c.host["tls_issuer"]
        else:
            ok = []
            for i in f.get("issuers", "").split():
                n, server, ready = (i.split(",") + ["", "", ""])[:3]
                if server == LE_PRODUCTION and ready == "True":
                    ok.append(n)
            if len(ok) != 1:
                no(f"the host's cert-manager has {len(ok)} ready ClusterIssuers for Let's Encrypt's production "
                   f"directory ({f.get('issuers') or 'none'}): [host] tls_issuer = <one>, or tls_cert and tls_key")
            issuer = ok[0]
        return Placement(f["gateway"], f["pod_cidr"], issuer, first, f)

    def check(self):
        """facts, then decide; the deploy's record here made on the first (remember)."""
        p = self.decide(self.facts())
        self.remember()
        f = p.facts
        self.out(f"host: {f.get('os')}, python {f.get('python')}, {f.get('mem_available_mb')} MB available of "
                 f"{f.get('mem_total_mb')}; {self.c.unit} on {p.listen}:{self.c.port}"
                 + (f"; TLS from {p.issuer}" if p.issuer else ""))
        return p

    # ---- the deploy's record here ----
    def record_file(self):
        return Path(self.local) / f"tenant-{self.c.env}.json" if self.local else None

    def record(self):
        f = self.record_file()
        return tsettings.read_json(f) if f else None

    def remember(self):
        """local/tenant-<env>.json, made by the first deploy: the host, the front, the names and the tenant's
        directory of the sealed transfer on the host."""
        f = self.record_file()
        if f is None or f.exists():
            return
        write_private(f, json.dumps({"host": self.c.instance or self.c.host["address"], "front": self.c.front,
                                     "name": ",".join(self.c.names), "xfer_dir": self.c.xfer_dir,
                                     "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")

    # ---- what goes on the host ----
    def slice_unit(self):
        h = self.c.host
        return (f"# {self.c.name}'s share of this host, a tenant's (kario_tcloud.tenant): every unit of it runs in it\n"
                f"[Unit]\nDescription={self.c.name}: a tenant of this host, its units\n\n"
                f"[Slice]\nMemoryAccounting=yes\nMemoryMax={h['memory_max']}\nCPUAccounting=yes\n"
                f"CPUQuota={h['cpu_quota']}\nCPUWeight={h['cpu_weight']}\nTasksMax={h['tasks_max']}\n")

    def dropin(self, unit, listen="", exec_start=""):
        """unit's drop-in (<unit>.d/tenant.conf): into the slice; the main unit also its memory_max, and with Traefik
        after k3s, waiting for listen (its address on the pod network is there once k3s has started); exec_start in
        place of its ExecStart."""
        c = self.c
        unit = unit if "." in unit else f"{unit}.service"
        main = unit == c.unit
        lines = [f"# kario_tcloud.tenant: {unit} in {c.slice}" + (f", on {listen}:{c.port}" if main and listen else "")]
        if main and c.front == "traefik":
            lines += ["[Unit]", "After=k3s.service", ""]
        lines += ["[Service]", f"Slice={c.slice}"]
        if main and c.service["memory_max"]:
            lines.append(f"MemoryMax={c.service['memory_max']}")
        if main and c.front == "traefik" and listen:
            lines += ["# its address on the pod network (cni0) is there once k3s has started", "TimeoutStartSec=330",
                      "ExecStartPre=/usr/bin/timeout 300 /bin/sh -c 'until ip -4 -o addr show | grep -qF \" inet "
                      f"{listen}/\"; do sleep 1; done'"]
        if exec_start:
            lines += ["ExecStart=", f"ExecStart={exec_start}"]
        return "\n".join(lines) + "\n"

    def manifests(self, listen, issuer=""):
        """The tenant's objects for k3s's Traefik, all in its own namespace and labelled as its own: a Service without
        a selector whose EndpointSlice is the unit on the node (listen, the node's pod network address), Middlewares
        with the headers a Caddy site sets and a redirect to HTTPS, the HTTPS Ingress (issuer's certificate through
        cert-manager, or the Secret <name>-tls from the host's files) and the plain HTTP one that redirects. No
        request body limit: Traefik's buffering would hold back an event stream."""
        c, ns = self.c, self.c.namespace
        svc = c.unit.removesuffix(".service")
        labels = f"    app.kubernetes.io/managed-by: {self.tag}\n    app.kubernetes.io/part-of: {c.name}"
        ann = f"    cert-manager.io/cluster-issuer: {issuer}\n" if issuer else ""
        hosts = ", ".join(f'"{n}"' for n in c.names)
        rules = "".join(f"    - host: {n}\n      http:\n        paths:\n          - path: /\n            pathType: Prefix\n"
                        f"            backend:\n              service:\n                name: {svc}\n"
                        f"                port:\n                  name: http\n" for n in c.names)
        docs = [
            f"apiVersion: v1\nkind: Namespace\nmetadata:\n  name: {ns}\n  labels:\n{labels}\n",
            f"apiVersion: v1\nkind: Service\nmetadata:\n  name: {svc}\n  namespace: {ns}\n  labels:\n{labels}\nspec:\n"
            f"  ports:\n    - name: http\n      port: 80\n      targetPort: {c.port}\n      protocol: TCP\n",
            f"apiVersion: discovery.k8s.io/v1\nkind: EndpointSlice\nmetadata:\n  name: {svc}-node\n  namespace: {ns}\n"
            f"  labels:\n    kubernetes.io/service-name: {svc}\n    endpointslice.kubernetes.io/managed-by: {self.tag}\n"
            f"{labels}\naddressType: IPv4\nports:\n  - name: http\n    port: {c.port}\n    protocol: TCP\nendpoints:\n"
            f'  - addresses: ["{listen}"]\n    conditions:\n      ready: true\n',
            f"apiVersion: traefik.io/v1alpha1\nkind: Middleware\nmetadata:\n  name: headers\n  namespace: {ns}\n"
            f"  labels:\n{labels}\nspec:\n  headers:\n    stsSeconds: 31536000\n    contentTypeNosniff: true\n"
            f'    referrerPolicy: no-referrer\n    customResponseHeaders:\n      Server: ""\n',
            f"apiVersion: traefik.io/v1alpha1\nkind: Middleware\nmetadata:\n  name: https\n  namespace: {ns}\n"
            f"  labels:\n{labels}\nspec:\n  redirectScheme:\n    scheme: https\n    permanent: true\n",
            f"apiVersion: networking.k8s.io/v1\nkind: Ingress\nmetadata:\n  name: {c.name}\n  namespace: {ns}\n"
            f"  labels:\n{labels}\n  annotations:\n{ann}"
            f"    traefik.ingress.kubernetes.io/router.entrypoints: websecure\n"
            f'    traefik.ingress.kubernetes.io/router.tls: "true"\n'
            f"    traefik.ingress.kubernetes.io/router.middlewares: {ns}-headers@kubernetescrd\nspec:\n"
            f"  ingressClassName: traefik\n  tls:\n    - hosts: [{hosts}]\n      secretName: {c.name}-tls\n"
            f"  rules:\n{rules}",
            f"apiVersion: networking.k8s.io/v1\nkind: Ingress\nmetadata:\n  name: {c.name}-http\n  namespace: {ns}\n"
            f"  labels:\n{labels}\n  annotations:\n    traefik.ingress.kubernetes.io/router.entrypoints: web\n"
            f"    traefik.ingress.kubernetes.io/router.middlewares: {ns}-https@kubernetescrd\nspec:\n"
            f"  ingressClassName: traefik\n  rules:\n{rules}",
        ]
        return "---\n".join(docs)

    # ---- the deploy ----
    def prepare(self):
        """The packages (only when installing them upgrades nothing of the host's), the user, the directories."""
        self.say(self.call("prepare"))

    def venv(self, path, prompt=""):
        self.say(self.call("venv", path, PIP_WHEEL_URL, PIP_WHEEL_SHA256, prompt or self.c.name, timeout=1200))

    def owns(self, path):
        """Whether path (absolute) is the tenant's to write: under one of its directories, one of its env files, one of
        its units, its slice, or a drop-in of one of those (tenant.sh checks the same on the host)."""
        c = self.c
        if ".." in path.split("/") or not PATH.fullmatch(path):
            return False
        if path in c.files or any(path.startswith(d.rstrip("/") + "/") for d in c.dirs):
            return True
        for u in [*c.units, c.slice]:
            if path == f"/etc/systemd/system/{u}" or re.fullmatch(re.escape(f"/etc/systemd/system/{u}.d/") + r"[^/]+\.conf",
                                                                  path):
                return True
        return False

    def install(self, files, start=()):
        """files ({absolute path: (mode, text or bytes)}, or a tar's bytes with paths named from /) onto the host, each
        the tenant's (its directories, env files, units and their drop-ins); systemd reloaded, start restarted."""
        if isinstance(files, (bytes, bytearray)):
            data = bytes(files)
            with tarfile.open(fileobj=io.BytesIO(data)) as t:
                names = ["/" + m.name.removeprefix("./") for m in t.getmembers() if not m.isdir()]
        else:
            names = list(files)
        bad = [n for n in names if not self.owns(n)]
        if bad:
            raise Fail(f"{', '.join(bad)}: not {self.c.name}'s to write (its directories, env files, units and their "
                       "drop-ins): nothing written")
        if not isinstance(files, (bytes, bytearray)):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as t:
                for path, (fmode, body) in sorted(files.items()):
                    raw = body.encode() if isinstance(body, str) else body
                    ti = tarfile.TarInfo(path.lstrip("/"))
                    ti.size, ti.mode, ti.mtime = len(raw), fmode, int(time.time())
                    t.addfile(ti, io.BytesIO(raw))
            data = buf.getvalue()
        self.say(self.call("install", *start, stdin=data))

    def front(self, placement=None, site=None, manifests=None):
        """Into the host's front: Caddy's site (its site block(s), no global options or snippets: the host's config
        has its own), or Traefik's objects (manifests; the library's for placement when None)."""
        if self.c.front == "caddy":
            if not site:
                raise Fail("front = caddy: the site (a Caddy site block for the names) is the project's")
            self.out(f"== the site in the host's Caddy: {', '.join(self.c.names)} to 127.0.0.1:{self.c.port}")
            self.say(self.call("caddy", stdin=site.encode() if isinstance(site, str) else site))
        else:
            if manifests is None:
                if placement is None:
                    raise Fail("front = traefik: the unit's address on the pod network (a placement) or the objects")
                manifests = self.manifests(placement.listen, placement.issuer)
            self.out(f"== k3s's Traefik: the namespace {self.c.namespace}, {', '.join(self.c.names)} to the unit on the "
                     "node")
            self.say(self.call("traefik", stdin=manifests.encode() if isinstance(manifests, str) else manifests))

    def health(self, listen, path="", tries=150):
        self.say(self.call("health", listen, path or self.c.service["health"], tries, timeout=tries * 12 + 120))

    def status(self):
        self.say(self.call("status"))

    def backup(self, dest):
        """The tenant's data directories (tenant.sh backup: an SQLite database as its sqlite3 backs it up) into dest/
        <name>-<env>-<time>.tar.gz, read back whole and each file checked against the list made on the host; its
        path."""
        dest = Path(dest)
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = dest / f"{self.c.name}-{self.c.env or 'env'}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.tar.gz"
        part = path.with_name(path.name + ".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            self.call("backup", out=f, timeout=3600)
        with open(part, "rb") as f:
            entries, got = members(f)
        with tarfile.open(part, "r:gz") as t:
            lst = t.extractfile(t.getmember("./BACKUP.sha256")).read().decode()
        want = {}
        for line in lst.splitlines():
            if line.strip():
                s, name = line.split(None, 1)
                want[name.strip().removeprefix("./")] = s
        got.pop("BACKUP.sha256", None)
        missing, extra, changed = compare(want, got)
        if missing or extra or changed or not want:
            part.unlink()
            raise Fail(f"the backup of {self.c.name} is not what the host listed: {len(missing)} missing, "
                       f"{len(extra)} not expected, {len(changed)} different, of {len(want)}")
        part.replace(path)
        self.out(f"backup: {path}, {len(want)} files, {sum(s for s, _ in got.values())} bytes, each the SHA-256 the "
                 "host listed")
        return path

    # ---- taking it away ----
    def remove(self):
        """The service off the host by its record (tenant.sh remove, which ends by asking for anything of it left and
        fails when there is), without the sealed transfer: it takes the tenant's directory of the transfer away. A
        record of this deploy that says its calls made the shared transfer directory has that taken away first. The
        host, its front and its DNS stay."""
        rec = self.record() or {}
        if rec.get("xfer_dir") == "made" and self.remote is not None:
            self.out(f"== {SHARED_XFER}: this deploy's sealed calls made it")
            code = self.plain().run(f'rm -rf {SHARED_XFER} && {{ rmdir {os.path.dirname(SHARED_XFER)} 2>/dev/null || '
                                    'true; }', [], timeout=300, err=self.err, out=io.BytesIO())
            if code != 0:
                raise Fail(f"{SHARED_XFER} not removed (exit {code})")
        self.say(self.call("remove", sealed=False, timeout=1200))
        if rec.get("xfer_dir") == "made":
            left = self.plain().run(f"[ ! -e {SHARED_XFER} ]", [], timeout=120, err=self.err, out=io.BytesIO())
            if left != 0:
                raise Fail(f"still on the host: {SHARED_XFER}")
        f = self.record_file()
        if f is not None:
            f.unlink(missing_ok=True)

    def leftovers(self):
        """Anything of the service's still on the host, a line each ([] when nothing)."""
        out = self.call("leftovers", sealed=False).decode(errors="replace").split("\n")
        lines = [x for x in out if x.strip()]
        return [] if lines == ["none"] else lines


def main(argv=None, environ=None, stdin=None, stdout=None, **kw):
    """The command line; stdin, stdout binary file objects (this process's by default). kw: Remote's (a fake cloud)."""
    environ = os.environ if environ is None else environ
    ap = argparse.ArgumentParser(prog="python3 -m kario_tcloud.tenant", description=__doc__.split("\n\n")[0])
    ap.add_argument("--settings", required=True, help="the project's TOML settings")
    ap.add_argument("--local", default=None, help="its local directory: local/<settings' name> over them; its state")
    ap.add_argument("--env", default=environ.get("CLOUD_ENV", ""), help="the environment ([envs.<name>] over the rest)")
    ap.add_argument("--tag", default="", help="the project's tag key: the managed-by label of its objects in k3s")
    ap.add_argument("command", choices=["mode", "env", "plan", "facts", "check", "prepare", "venv", "slice", "dropin",
                                        "manifests", "install", "front", "health", "status", "backup", "remove",
                                        "leftovers"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--listen", default="")
    ap.add_argument("--issuer", default="")
    ap.add_argument("--exec-start", default="")
    ap.add_argument("--path", default="")
    a = ap.parse_args(argv)
    src = stdin or sys.stdin.buffer
    dst = stdout or sys.stdout.buffer

    def say(line):
        dst.write(line.encode() + b"\n")
        dst.flush()
    try:
        cfg = tsettings.load(a.settings, a.local, env_name=a.env or None)
        c = config(cfg, a.env)
        if a.command == "mode":
            say(c.mode)
            return 0
        if a.command == "env":
            for line in env_lines(c, a.env):
                say(line)
            return 0
        if not c.tenant:
            raise Fail(f"{a.env or 'this environment'} is not a tenant ([host] mode = {c.mode})")
        remote = Remote.from_env(environ, **({"xfer_dir": environ.get("CLOUD_XFER_DIR") or c.xfer_dir}), **kw)
        if not remote.instance and not remote.host:
            remote.instance, remote.host = c.instance, c.host["address"]
            remote.region = remote.region or c.host_region
        t = Tenant(c, remote, a.tag, a.local, out=say)
        if a.command == "plan":
            for line in plan_lines(c):
                say(line)
        elif a.command == "facts":
            for k, v in t.facts().items():
                say(f"{k}={v}")
        elif a.command == "check":
            t.out = lambda line: print(line, file=sys.stderr, flush=True)
            p = t.check()
            q = shlex.quote
            say(f"TENANT_LISTEN={q(p.listen)} TENANT_PROXIES={q(p.proxies)} TENANT_ISSUER={q(p.issuer)} "
                f"TENANT_FIRST={int(p.first)} TENANT_FILES={q(p.facts.get('files', ''))}")
        elif a.command == "prepare":
            t.prepare()
        elif a.command == "venv":
            if not a.args:
                ap.error("venv DIR [PROMPT]")
            t.venv(a.args[0], a.args[1] if len(a.args) > 1 else "")
        elif a.command == "slice":
            dst.write(t.slice_unit().encode())
        elif a.command == "dropin":
            if not a.args:
                ap.error("dropin UNIT [--listen ADDR] [--exec-start CMD]")
            dst.write(t.dropin(a.args[0], a.listen, a.exec_start).encode())
        elif a.command == "manifests":
            dst.write(t.manifests(a.listen, a.issuer).encode())
        elif a.command == "install":
            t.install(src.read(), a.args)
        elif a.command == "front":
            data = src.read() if not (hasattr(src, "isatty") and src.isatty()) else b""
            if c.front == "caddy":
                t.front(site=data)
            else:
                t.front(Placement(a.listen, "", a.issuer), manifests=data or None)
        elif a.command == "health":
            t.health(a.listen or "127.0.0.1", a.path)
        elif a.command == "status":
            t.status()
        elif a.command == "backup":
            if not a.args:
                ap.error("backup DIR")
            t.backup(a.args[0])
        elif a.command == "remove":
            t.remove()
        elif a.command == "leftovers":
            left = t.leftovers()
            for line in left or ["none"]:
                say(line)
            return 1 if left else 0
    except Fail as e:
        print(f"tenant: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

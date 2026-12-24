"""A script as root on a project's VM, over SSH or through TAT, chosen by one setting (CLOUD_TRANSPORT):

  ssh   ssh [-i CLOUD_SSH_KEY -o IdentitiesOnly=yes] [CLOUD_SSH_OPTS] CLOUD_HOST "sudo -n bash -c SCRIPT bash ARG...":
        stdin, stdout and stderr streamed as they are, the script's exit code (ssh's 255: no connection); no sudo when
        the login user is root (ssh -G says who that is)
  tat   kario_tcloud.tat on CLOUD_INSTANCE in CLOUD_REGION: an HTTPS API call (tccli), no inbound port, so it works
        behind a proxy that lets only TLS through; stdin sent ahead in chunks, checked by SHA-256; stdout and stderr
        come back together, as text, at most their last 24 KB. TAT keeps every command, a stdin's chunks too, and
        that output in the account's records: no secret through it, unless sealed. With CLOUD_XFER_BUCKET (a
        transfer bucket's name) the script goes through kario_tcloud.xfer instead: stdin and stdout sealed both
        ways and of any size (the bucket carries what TAT cannot), stderr apart; the instance's side keeps its key in
        CLOUD_XFER_DIR (default /var/lib/tcloud/xfer: a tenant on another project's host keeps one of its own there)
  auto  (the default) ssh when only CLOUD_HOST is set, tat when only CLOUD_INSTANCE is; both: ssh when
        `ssh ... -o BatchMode=yes -o ConnectTimeout=10 HOST true` answers, else tat; neither: an error

The VM of an environment: with CLOUD_ENV and CLOUD_TAG (the project's tag key), the one instance tagged
CLOUD_TAG=CLOUD_ENV in CLOUD_REGIONS (comma-separated; else CLOUD_REGION) is the VM: CLOUD_INSTANCE and CLOUD_REGION
come from it, or, when given, must be it, and a CLOUD_HOST at an address must be at its address (a CLOUD_HOST left
from another server is refused, not used).

  python3 -m kario_tcloud.remote [SETTING...] choose
      ssh or tat (auto decided)
  python3 -m kario_tcloud.remote [SETTING...] which
      the VM: INSTANCE REGION ADDRESS (CLOUD_ENV's when CLOUD_TAG is set), or the host when SSH is all there is
  python3 -m kario_tcloud.remote [SETTING...] run [--timeout S] [--stdin] -- SCRIPT [ARG...]
      SCRIPT as root on the VM with ARGs as $1...; this stdin as its stdin with --stdin (else none); its exit code
      (124: timed out; 255: it could not be run, the reason on stderr)
  python3 -m kario_tcloud.remote [SETTING...] ssh-command [-- SSH-OPTION...]
      ssh's command line up to the destination, shell-quoted, with SSH-OPTIONs before it (a tunnel: -L ...), for
      what needs a connection of its own; refused when the transport is tat

SETTINGs: --transport, --host, --ssh-key, --ssh-opts, --instance, --region, --xfer-bucket, --xfer-keys, --xfer-dir,
--env, --tag, --regions, each over the environment's CLOUD_TRANSPORT, CLOUD_HOST, CLOUD_SSH_KEY, CLOUD_SSH_OPTS,
CLOUD_INSTANCE, CLOUD_REGION, CLOUD_XFER_BUCKET, CLOUD_XFER_KEYS, CLOUD_XFER_DIR, CLOUD_ENV, CLOUD_TAG, CLOUD_REGIONS. CLOUD_HOST is
user@address or an ssh config Host; CLOUD_SSH_KEY is used when the file exists; CLOUD_SSH_OPTS is split as a shell
would; CLOUD_XFER_KEYS is this machine's directory for its sealing key and the instances' public keys (default:
~/.local/state/kario-tcloud/xfer). CLOUD_ENV alone changes nothing: the VM is looked up by it only with CLOUD_TAG.
"""

import argparse
import io
import ipaddress
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import Fail
from .cli import run_cli
from .cvm import CVM, GONE
from .tat import TAT, TIMEOUT

TRANSPORTS = ("auto", "ssh", "tat")
# each setting and the environment variable it is read from
ENV = {"transport": "CLOUD_TRANSPORT", "host": "CLOUD_HOST", "ssh_key": "CLOUD_SSH_KEY", "ssh_opts": "CLOUD_SSH_OPTS",
       "instance": "CLOUD_INSTANCE", "region": "CLOUD_REGION", "xfer_bucket": "CLOUD_XFER_BUCKET",
       "xfer_keys": "CLOUD_XFER_KEYS", "xfer_dir": "CLOUD_XFER_DIR", "env": "CLOUD_ENV", "tag": "CLOUD_TAG",
       "regions": "CLOUD_REGIONS"}
PROBE_SECONDS = 10
XFER_KEYS = "~/.local/state/kario-tcloud/xfer"
TIMED_OUT = 124
NOT_RUN = 255


def settings(environ=None, **over):
    """The settings ENV names from environ (os.environ), over's over them (None: not given)."""
    environ = os.environ if environ is None else environ
    s = {k: environ.get(v, "") for k, v in ENV.items()}
    s.update({k: v for k, v in over.items() if v is not None})
    return s


def has_fd(f):
    try:
        f.fileno()
        return True
    except (AttributeError, OSError, io.UnsupportedOperation):
        return False


class Remote:
    """The VM a project's settings name (settings(); Remote.from_env), reached as CLOUD_TRANSPORT says; with env and
    tag, the one instance tagged tag=env in regions (else region). run: the tccli runner the cloud's calls go through
    (a fake cloud in tests); ssh: the ssh program; xfer_dir (node_dir, its older name): the sealed transfer's directory
    on the instance."""

    def __init__(self, transport="auto", host="", ssh_key="", ssh_opts="", instance="", region="", xfer_bucket="",
                 xfer_keys="", run=run_cli, ssh="ssh", sleep=time.sleep, node_dir=None, env="", tag="", regions="",
                 xfer_dir=""):
        self.transport, self.host, self.ssh_key, self.ssh_opts = transport or "auto", host, ssh_key, ssh_opts
        self.instance, self.region, self.xfer_bucket, self.xfer_keys = instance, region, xfer_bucket, xfer_keys
        self.cli, self.ssh, self.sleep, self.node_dir = run, ssh, sleep, xfer_dir or node_dir
        self.env, self.tag, self.regions = env, tag, regions
        self._chosen, self._vm = None, None

    @classmethod
    def from_env(cls, environ=None, **kw):
        """A Remote of the environment's settings, kw's over them (a setting given None: the environment's)."""
        return cls(**settings(environ, **{k: kw.pop(k) for k in list(kw) if k in ENV}), **kw)

    def pick(self):
        """With env and tag: the VM (kario_tcloud.cvm.VM), the one instance tagged tag=env in regions (else region),
        not gone; instance and region set from it. A given instance must be it, a host at an address (ssh -G's
        hostname, else what follows its user@) must be at its address. None without env or tag. Asked once."""
        if self._vm or not (self.env and self.tag):
            return self._vm
        where = [r for r in re.split(r"[,\s]+", self.regions or self.region or "") if r]
        if not where:
            raise Fail(f"CLOUD_ENV={self.env} with CLOUD_TAG={self.tag} needs CLOUD_REGIONS or CLOUD_REGION: where "
                       "its instance is")
        found = [v for r in where for v in CVM({"region": r}, self.cli, self.tag).find(self.env) if v.state not in GONE]
        what = f"tagged {self.tag}={self.env} in {', '.join(where)}"
        if self.instance:
            mine = [v for v in found if v.id == self.instance]
            if not mine:
                raise Fail(f"CLOUD_INSTANCE={self.instance} is not the instance {what} ("
                           + (", ".join(f"{v.id} {v.state}" for v in found) or "there is none") + ")")
            found = mine
        if not found:
            raise Fail(f"no instance {what}")
        if len(found) > 1:
            raise Fail(f"{len(found)} instances {what}: {', '.join(f'{v.id} {v.ip}' for v in found)} "
                       "(CLOUD_INSTANCE says which)")
        vm = found[0]
        if self.host:
            addr = self.host_address()
            try:
                stale = ipaddress.ip_address(addr) != ipaddress.ip_address(vm.ip or "0.0.0.0")
            except ValueError:
                stale = False  # a name: not compared
            if stale:
                raise Fail(f"CLOUD_HOST={self.host} is not at {vm.ip or 'the address'} of {vm.id}, the instance "
                           f"{what}: another server's (unset CLOUD_HOST, or set it to {vm.ip})")
        self.instance, self.region, self._vm = vm.id, vm.region or where[0], vm
        return vm

    def choose(self):
        """ssh or tat, decided once."""
        if self._chosen:
            return self._chosen
        self.pick()
        t, why = self.transport, f"CLOUD_TRANSPORT={self.transport}"
        if t not in TRANSPORTS:
            raise Fail(f"{why}: auto, ssh or tat")
        if t == "auto":
            if self.host and self.instance:
                t = "ssh" if self.answers() else "tat"
                why = f"SSH to {self.host} does not answer, and TAT"
            elif self.host or self.instance:
                t = "ssh" if self.host else "tat"
            else:
                raise Fail("neither CLOUD_HOST (SSH) nor CLOUD_INSTANCE (TAT) is set")
        if t == "ssh" and not self.host:
            raise Fail(f"{why} needs CLOUD_HOST (user@address or an ssh config Host)")
        if t == "tat" and not (self.instance and self.region):
            raise Fail(f"{why} needs CLOUD_INSTANCE and CLOUD_REGION (the VM's id and its region)")
        self._chosen = t
        return t

    def ssh_argv(self, options=()):
        """ssh's command line up to the destination: the key (when it is a file), CLOUD_SSH_OPTS, options."""
        cmd = [self.ssh]
        key = os.path.expanduser(self.ssh_key) if self.ssh_key else ""
        if key and os.path.isfile(key):
            cmd += ["-i", key, "-o", "IdentitiesOnly=yes"]
        try:
            opts = shlex.split(self.ssh_opts or "")
        except ValueError as e:
            raise Fail(f"CLOUD_SSH_OPTS: {e}") from None
        return cmd + opts + list(options) + [self.host]

    def ssh_command(self, options=()):
        """ssh_argv for a connection of the caller's own (a tunnel); Fail when the transport is tat."""
        if self.choose() != "ssh":
            raise Fail(f"a connection of its own needs SSH, and {self.host or self.instance} is reached through TAT here")
        return self.ssh_argv(options)

    def answers(self):
        """Whether SSH gets through to the host within PROBE_SECONDS, without a password."""
        cmd = self.ssh_argv(["-o", "BatchMode=yes", "-o", f"ConnectTimeout={PROBE_SECONDS}"]) + ["true"]
        try:
            return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=3 * PROBE_SECONDS).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def ssh_config(self, key):
        """ssh -G's value of key for the host (its config, CLOUD_SSH_OPTS), "" when it says none."""
        try:
            p = subprocess.run([self.ssh, "-G"] + self.ssh_argv()[1:], stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, timeout=30)
            for line in p.stdout.splitlines():
                k, _, v = line.partition(" ")
                if k == key:
                    return v.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
        return ""

    def login_user(self):
        """The user ssh logs in as: ssh -G's (its config, CLOUD_SSH_OPTS), else CLOUD_HOST's user@."""
        return self.ssh_config("user") or self.host.rpartition("@")[0]

    def host_address(self):
        """Where ssh connects for the host: ssh -G's hostname, else what follows CLOUD_HOST's user@."""
        return self.ssh_config("hostname") or self.host.rpartition("@")[2]

    def which(self):
        """The VM as a line: INSTANCE REGION ADDRESS (the address when known), or the host when there is no
        instance."""
        vm = self.pick()
        if self.instance:
            return " ".join(x for x in (self.instance, self.region, vm.ip if vm else "") if x)
        if self.host:
            return self.host
        raise Fail("neither CLOUD_HOST (SSH) nor CLOUD_INSTANCE (TAT) is set")

    def command_line(self, script, args=()):
        """The command ssh has the VM's shell run: SCRIPT as root by bash, ARGS its $1..."""
        cmd = shlex.join(["bash", "-c", script, "bash", *args])
        return cmd if self.login_user() == "root" else "sudo -n " + cmd

    def run(self, script, args=(), stdin=None, timeout=None, out=None, err=None):
        """SCRIPT as root on the VM (bash -c SCRIPT bash ARGS...); its exit code, TIMED_OUT after timeout seconds (SSH:
        none by default, TAT: tat.TIMEOUT). stdin: None (none), bytes or a binary file object; out: a binary file
        object, err a text one (this process's stdout and stderr by default). Over SSH a real file is ssh's own, so
        everything streams; TAT's output arrives when the script is done. Fail: it could not be run."""
        args = list(args)
        if self.choose() == "ssh":
            return self.run_ssh(script, args, stdin, timeout, out, err)
        data = stdin if isinstance(stdin, bytes) or stdin is None else stdin.read()
        if self.xfer_bucket:
            return self.run_sealed(script, args, data, timeout or TIMEOUT, out, err)
        code, text = TAT(self.cli, self.region, sleep=self.sleep).run(self.instance, script, args, data or b"",
                                                                      timeout or TIMEOUT)
        dst = out if out is not None else sys.stdout.buffer
        dst.write(text.encode())
        dst.flush()
        return code

    def run_ssh(self, script, args, stdin, timeout, out, err):
        cmd = self.ssh_argv() + [self.command_line(script, args)]
        kw = {}
        if stdin is None:
            kw["stdin"] = subprocess.DEVNULL
        elif not isinstance(stdin, bytes) and has_fd(stdin):
            kw["stdin"] = stdin
        else:
            kw["input"] = stdin if isinstance(stdin, bytes) else stdin.read()
        sinks = {}
        for name, f, std in (("stdout", out, sys.stdout), ("stderr", err, sys.stderr)):
            (f or std).flush()
            if f is not None and not has_fd(f):
                kw[name], sinks[name] = subprocess.PIPE, f
            elif f is not None:
                kw[name] = f
        late = False
        try:
            p = subprocess.run(cmd, timeout=timeout, **kw)
            code, got = p.returncode, {"stdout": p.stdout, "stderr": p.stderr}
        except subprocess.TimeoutExpired as e:
            code, got, late = TIMED_OUT, {"stdout": e.stdout, "stderr": e.stderr}, True
        except OSError as e:
            raise Fail(f"{self.ssh}: {e}") from None
        for name, f in sinks.items():
            if got[name]:
                f.write(got[name].decode(errors="replace") if isinstance(f, io.TextIOBase) else got[name])
        if late:
            (err or sys.stderr).write(f"remote: timed out after {timeout} s\n")
        return code

    def run_sealed(self, script, args, data, timeout, out, err):
        from .cos import Buckets
        from .xfer import Xfer
        keys = Path(os.path.expanduser(self.xfer_keys or XFER_KEYS))
        tat = TAT(self.cli, self.region, keys, sleep=self.sleep)
        x = Xfer(tat, Buckets(self.cli, keys, self.region, "tcloud-xfer", sleep=self.sleep), self.xfer_bucket, keys,
                 err=err or sys.stderr, **({"node_dir": self.node_dir} if self.node_dir else {}))
        return x.run(self.instance, script, args, stdin=None if data is None else io.BytesIO(data), timeout=timeout,
                     out=out or sys.stdout.buffer, err=err or sys.stderr)


def main(argv=None, environ=None, stdin=None, stdout=None, stderr=None, **kw):
    """The command line; stdin and stdout binary file objects, stderr a text one (this process's by default)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    after = []
    if "--" in argv:
        i = argv.index("--")
        argv, after = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="python3 -m kario_tcloud.remote", description=__doc__.split("\n\n")[0])
    for name, var in ENV.items():
        ap.add_argument("--" + name.replace("_", "-"), dest=name, default=None, help=f"over {var}")
    ap.add_argument("command", choices=["choose", "which", "run", "ssh-command"])
    ap.add_argument("--timeout", type=int, default=None, help="run: seconds before the script is stopped (124)")
    ap.add_argument("--stdin", action="store_true", help="run: this stdin is the script's")
    ap.add_argument("rest", nargs="*")
    a = ap.parse_args(argv)
    err = stderr or sys.stderr
    r = Remote.from_env(environ, **{k: getattr(a, k) for k in ENV}, **kw)

    def say(text):
        dst = stdout or sys.stdout.buffer
        dst.write(text.encode() + b"\n")
        dst.flush()
    try:
        if a.command == "choose":
            say(r.choose())
        elif a.command == "which":
            say(r.which())
        elif a.command == "ssh-command":
            say(shlex.join(r.ssh_command(a.rest + after)))
        else:
            words = a.rest + after
            if not words:
                ap.error("run [--timeout S] [--stdin] -- SCRIPT [ARG...]")
            src = None
            if a.stdin:
                src = stdin or sys.stdin.buffer
            return r.run(words[0], words[1:], stdin=src, timeout=a.timeout, out=stdout, err=stderr)
    except Fail as e:
        print(f"remote: {e}", file=err)
        return NOT_RUN if a.command == "run" else 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())

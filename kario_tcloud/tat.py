"""Commands on an instance through TencentCloud Automation Tools (TAT): its agent runs them, as root or another user;
an HTTPS API call from here (tccli), no inbound port, so it works behind a proxy that lets only TLS through. TAT takes
a command of at most 64 KB (base64) and keeps the last 24 KB of its output; run() sends a larger stdin ahead in
chunks, checked by SHA-256.

  python3 -m kario_tcloud.tat [--timeout S] INSTANCE REGION SCRIPT [ARG...] < STDIN
      SCRIPT as root (bash -c SCRIPT bash ARG...) with this stdin as its stdin; its output here, its exit code
      (124 when TAT timed it out)
"""

import argparse
import base64
import hashlib
import os
import shlex
import sys
import time

from . import Fail
from .cli import run_cli, tccli

CONTENT_MAX = 60 * 1024   # RunCommand's Content (base64) is at most 64 KB
CHUNK = 24 * 1024         # a chunk of stdin, base64 twice over in a command
WAITING = ("PENDING", "DELIVERING", "DELIVER_DELAYED", "RUNNING", "START")
TIMEOUT = 600


def b64(b):
    return base64.b64encode(b if isinstance(b, bytes) else b.encode()).decode()


class TAT:
    def __init__(self, run, region, local=None, sleep=time.sleep, now=time.time):
        self.cli, self.region, self.local, self.sleep, self.now = run, region, local, sleep, now

    def call(self, action, **params):
        return tccli(self.cli, self.local, "tat", action, params, region=self.region)

    def invoke(self, instance, content, timeout, user="root"):
        """(TAT's status, the exit code, the output's last 24 KB) of content run on instance as user, waited for."""
        enc = b64(content)
        if len(enc) > CONTENT_MAX:
            raise Fail(f"the command is {len(enc)} bytes for TAT, more than {CONTENT_MAX}")
        inv = self.call("RunCommand", InstanceIds=[instance], CommandType="SHELL", Content=enc, Timeout=int(timeout),
                        Username=user, WorkingDirectory="/root" if user == "root" else f"/home/{user}")["InvocationId"]
        deadline, delay = self.now() + timeout + 180, 1.0
        while True:
            self.sleep(delay)
            delay = min(delay * 1.5, 5.0)
            try:
                t = self.task(inv)
            except Fail:
                if self.now() > deadline:
                    raise
                continue
            if t and t.get("TaskStatus") not in WAITING:
                res = t.get("TaskResult") or {}
                out = base64.b64decode(res.get("Output") or "").decode(errors="replace")
                return t["TaskStatus"], res.get("ExitCode"), out
            if self.now() > deadline:
                raise Fail(f"TAT {inv} on {instance}: no result after {timeout} s ({t and t.get('TaskStatus')})")

    def task(self, invocation):
        """The invocation's task as TAT has it now (TaskStatus, TaskResult with ExitCode and Output), or None."""
        r = self.call("DescribeInvocationTasks", HideOutput="False", Filters=[{"Name": "invocation-id", "Values": [invocation]}])
        return (r.get("InvocationTaskSet") or [None])[0]

    def agent_online(self, instance):
        try:
            r = self.call("DescribeAutomationAgentStatus", InstanceIds=[instance])
        except Fail as e:
            if "InstanceNotFound" in str(e) or "AgentNotInstalled" in str(e) or "NotFound" in str(e):
                return False
            raise
        return any(a.get("AgentStatus") == "Online" for a in r.get("AutomationAgentSet") or [])

    def ready(self, instance, timeout=900, tools="openssl curl base64"):
        """The agent online, then cloud-init done (waited for on the instance) and tools there; cloud-init's status."""
        end = self.now() + timeout
        while not self.agent_online(instance):
            if self.now() > end:
                raise Fail(f"{instance}: TAT's agent not online after {timeout} s")
            self.sleep(10)
        st, rc, out = self.invoke(instance, "cloud-init status --wait >/dev/null 2>&1; cloud-init status 2>/dev/null; "
                                            f"command -v {tools} >/dev/null", max(60, int(end - self.now())))
        if st != "SUCCESS":
            raise Fail(f"{instance}: cloud-init or the tools TAT's commands need: {st} {out.strip()[-300:]}")
        return out.strip()

    def run(self, instance, script, args=(), stdin=b"", timeout=TIMEOUT):
        """(exit code, output) of SCRIPT as root on instance (bash -c SCRIPT bash ARGS...) with stdin as its stdin:
        sent ahead in chunks into a private file in root's home (TCLOUD_TAT_DIR on the instance: elsewhere), checked
        by SHA-256, deleted afterwards. 124: TAT timed it out."""
        path = "/dev/null"
        if stdin:
            path = f'"${{TCLOUD_TAT_DIR:-/root}}/.tat-stdin-{os.getpid()}-{int(self.now() * 1000)}"'
            for i in range(0, len(stdin), CHUNK):
                st, code, out = self.invoke(instance, f"umask 077; printf %s {b64(stdin[i:i + CHUNK])} | base64 -d >> {path}", 120)
                if st != "SUCCESS":
                    return (code if isinstance(code, int) else 1), out
            digest = hashlib.sha256(stdin).hexdigest()
            check = (f'[ "$(sha256sum < {path} | cut -d" " -f1)" = {digest} ] || '
                     f'{{ rm -f {path}; echo "tat: stdin did not arrive whole" >&2; exit 1; }}')
        else:
            check = "true"
        wrapped = (f"{check}\nbash -c {shlex.quote(script)} bash {' '.join(shlex.quote(a) for a in args)} < {path}\n"
                   f"code=$?\n[ {path} = /dev/null ] || rm -f {path}\nexit $code\n")
        st, code, out = self.invoke(instance, wrapped, timeout)
        if st == "TIMEOUT":
            return 124, out + f"\ntat: timed out after {timeout} s\n"
        return (code if isinstance(code, int) else 1), out


def main(argv=None, run=run_cli, stdin=None, stdout=None):
    ap = argparse.ArgumentParser(prog="python3 -m kario_tcloud.tat", description="SCRIPT as root on INSTANCE through TAT")
    ap.add_argument("--timeout", type=int, default=int(os.environ.get("TAT_TIMEOUT") or TIMEOUT))
    ap.add_argument("instance")
    ap.add_argument("region")
    ap.add_argument("script")
    ap.add_argument("args", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    src = stdin or sys.stdin
    data = b"" if src.isatty() else src.buffer.read()
    try:
        code, out = TAT(run, a.region).run(a.instance, a.script, a.args, data, a.timeout)
    except Fail as e:
        print(f"tat: {e}", file=sys.stderr)
        return 1
    (stdout or sys.stdout).write(out)
    return code


if __name__ == "__main__":
    sys.exit(main())

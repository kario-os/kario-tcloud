import base64
import getpass
import hashlib
import io
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from kario_tcloud import Fail
from kario_tcloud import remote
from kario_tcloud.remote import Remote

from tests.fake import FakeCOS, FakeTencent, Node

ROOT = Path(__file__).resolve().parent.parent
SECRET = b"proj-test-secret-4f1c9e"
SSHD = "/usr/sbin/sshd"


def no_sleep(s):
    pass


class FakeSSH:
    """An ssh program that logs each command line (one per line, shell-quoted), says who logs in to ssh -G and
    exits with rc otherwise."""

    def __init__(self, tmp, rc=255, user="ubuntu"):
        self.path, self.log = Path(tmp) / "ssh", Path(tmp) / "ssh.log"
        self.path.write_text(f"#!/bin/bash\nprintf '%q ' \"$@\" >> {self.log}; echo >> {self.log}\n"
                             f'if [ "$1" = -G ]; then echo "user {user}"; echo "port 22"; exit 0; fi\nexit {rc}\n')
        self.path.chmod(0o755)

    def calls(self):
        return [shlex.split(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


class ChooseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.key = self.tmp / "key"
        self.key.write_text("not a key")

    def r(self, rc=255, **kw):
        self.ssh = FakeSSH(self.tmp, rc)
        return Remote(ssh=str(self.ssh.path), **kw)

    def test_neither_host_nor_instance(self):
        with self.assertRaisesRegex(Fail, "neither CLOUD_HOST"):
            self.r().choose()

    def test_only_a_host_is_ssh_without_asking(self):
        self.assertEqual(self.r(host="u@203.0.113.5").choose(), "ssh")
        self.assertEqual(self.ssh.calls(), [])

    def test_only_an_instance_is_tat_with_its_region(self):
        self.assertEqual(self.r(instance="ins-1", region="ap-guangzhou").choose(), "tat")
        with self.assertRaisesRegex(Fail, "CLOUD_TRANSPORT=auto needs CLOUD_INSTANCE and CLOUD_REGION"):
            self.r(instance="ins-1").choose()

    def test_both_ssh_where_it_answers_else_tat(self):
        r = self.r(0, host="u@203.0.113.5", instance="ins-1", region="r", ssh_key=str(self.key), ssh_opts="-p 2222")
        self.assertEqual(r.choose(), "ssh")
        self.assertEqual(self.ssh.calls(), [["-i", str(self.key), "-o", "IdentitiesOnly=yes", "-p", "2222",
                                             "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "u@203.0.113.5", "true"]])
        self.assertEqual(r.choose(), "ssh")
        self.assertEqual(len(self.ssh.calls()), 1)  # decided once
        self.assertEqual(self.r(255, host="u@203.0.113.5", instance="ins-1", region="r").choose(), "tat")
        with self.assertRaisesRegex(Fail, "SSH to u@203.0.113.5 does not answer, and TAT needs"):
            self.r(255, host="u@203.0.113.5", instance="ins-1").choose()

    def test_given_transports_need_their_settings(self):
        self.assertEqual(self.r(transport="ssh", host="h", instance="ins-1").choose(), "ssh")
        self.assertEqual(self.r(transport="tat", host="h", instance="ins-1", region="r").choose(), "tat")
        self.assertEqual(self.ssh.calls(), [])
        with self.assertRaisesRegex(Fail, "CLOUD_TRANSPORT=ssh needs CLOUD_HOST"):
            self.r(transport="ssh", instance="ins-1").choose()
        with self.assertRaisesRegex(Fail, "CLOUD_TRANSPORT=tat needs CLOUD_INSTANCE"):
            self.r(transport="tat", host="h").choose()
        with self.assertRaisesRegex(Fail, "CLOUD_TRANSPORT=telnet: auto, ssh or tat"):
            self.r(transport="telnet", host="h").choose()

    def test_settings_from_the_environment_flags_over_them(self):
        env = {"CLOUD_TRANSPORT": "tat", "CLOUD_INSTANCE": "ins-env", "CLOUD_REGION": "ap-env", "CLOUD_HOST": "h"}
        r = Remote.from_env(env, instance="ins-flag", region=None)
        self.assertEqual((r.transport, r.instance, r.region, r.host, r.ssh_key), ("tat", "ins-flag", "ap-env", "h", ""))
        self.assertEqual(Remote.from_env({}).transport, "auto")

    def test_the_sealed_transfers_directory_on_the_instance_is_a_setting(self):
        self.assertIsNone(Remote.from_env({}).node_dir)
        self.assertEqual(Remote.from_env({"CLOUD_XFER_DIR": "/etc/proj/xfer"}).node_dir, "/etc/proj/xfer")
        self.assertEqual(Remote.from_env({"CLOUD_XFER_DIR": "/etc/a/xfer"}, xfer_dir="/etc/b/xfer").node_dir, "/etc/b/xfer")
        self.assertEqual(Remote(node_dir="/var/lib/proj/xfer").node_dir, "/var/lib/proj/xfer")


class SSHCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_sudo_unless_the_login_user_is_root(self):
        args = ["a b", "it's", "$HOME", ""]
        r = Remote(transport="ssh", host="vm", ssh=str(FakeSSH(self.tmp, user="ubuntu").path))
        line = r.command_line('printf "%s|" "$@"', args)
        self.assertEqual(shlex.split(line), ["sudo", "-n", "bash", "-c", 'printf "%s|" "$@"', "bash"] + args)
        r = Remote(transport="ssh", host="vm", ssh=str(FakeSSH(self.tmp, user="root").path))
        self.assertEqual(shlex.split(r.command_line("id", [])), ["bash", "-c", "id", "bash"])
        self.assertEqual(Remote(host="root@vm", ssh=str(self.tmp / "no-ssh")).login_user(), "root")
        with self.assertRaisesRegex(Fail, "no-ssh"):
            Remote(transport="ssh", host="vm", ssh=str(self.tmp / "no-ssh")).run("true")

    def test_the_ssh_command_for_a_connection_of_ones_own(self):
        key = self.tmp / "key"
        key.write_text("k")
        r = Remote(transport="ssh", host="u@vm", ssh_key=str(key), ssh_opts="-F '/a b/config'")
        self.assertEqual(r.ssh_command(["-L", "1:127.0.0.1:2"]),
                         ["ssh", "-i", str(key), "-o", "IdentitiesOnly=yes", "-F", "/a b/config", "-L", "1:127.0.0.1:2", "u@vm"])
        self.assertEqual(Remote(transport="ssh", host="vm", ssh_key=str(self.tmp / "none")).ssh_command(), ["ssh", "vm"])
        with self.assertRaisesRegex(Fail, "needs SSH, and ins-1 is reached through TAT"):
            Remote(transport="tat", instance="ins-1", region="r").ssh_command()
        with self.assertRaisesRegex(Fail, "CLOUD_SSH_OPTS"):
            Remote(transport="ssh", host="vm", ssh_opts="-o 'unclosed").ssh_command()

    def test_the_command_line(self):
        out, err = io.BytesIO(), io.StringIO()
        rc = remote.main(["ssh-command", "--", "-L", "8080:127.0.0.1:80"], environ={"CLOUD_HOST": "u@vm"}, stdout=out,
                         stderr=err)
        self.assertEqual((rc, out.getvalue()), (0, b"ssh -L 8080:127.0.0.1:80 u@vm\n"))
        rc = remote.main(["--transport", "tat", "ssh-command"], environ={"CLOUD_INSTANCE": "ins-1", "CLOUD_REGION": "r"},
                         stdout=out, stderr=err)
        self.assertEqual(rc, 1)
        self.assertIn("remote: a connection of its own needs SSH", err.getvalue())


class TATTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.node = Node(self.tmp)
        self.cloud = FakeTencent(self.node)

    def r(self, **kw):
        return Remote(transport="tat", instance="ins-1", region="ap-guangzhou", run=self.cloud, sleep=no_sleep, **kw)

    def test_a_script_its_arguments_stdin_and_exit_code(self):
        out = io.BytesIO()
        data = SECRET + os.urandom(30_000)
        rc = self.r().run('sha256sum | cut -c1-64; printf "%s|" "$@"; echo to-stderr >&2; exit 3',
                          ["a b", "it's", ""], stdin=data, out=out)
        self.assertEqual(rc, 3)
        lines = out.getvalue().decode().splitlines()
        self.assertEqual(lines[0], hashlib.sha256(data).hexdigest())
        self.assertEqual(lines[1], "a b|it's||to-stderr")  # TAT has one output: stderr in it
        # TAT's records keep a plain stdin (base64 in its command): no secret through it unsealed
        self.assertIn(base64.b64encode(data[:24 * 1024]).decode(), "".join(self.cloud.contents))

    def test_the_command_line_and_the_environment(self):
        out = io.BytesIO()
        env = {"CLOUD_TRANSPORT": "tat", "CLOUD_INSTANCE": "ins-1", "CLOUD_REGION": "ap-guangzhou"}
        rc = remote.main(["run", "--stdin", "--", 'cat; printf " %s" "$@"; exit 4', "a b"], environ=env, run=self.cloud,
                         sleep=no_sleep, stdin=io.BytesIO(b"in"), stdout=out)
        self.assertEqual((rc, out.getvalue()), (4, b"in a b"))
        out = io.BytesIO()
        rc = remote.main(["run", "--", "cat; echo end"], environ=env, run=self.cloud, sleep=no_sleep,
                         stdin=io.BytesIO(b"not read"), stdout=out)
        self.assertEqual((rc, out.getvalue()), (0, b"end\n"))
        out = io.BytesIO()
        self.assertEqual(remote.main(["choose"], environ=env, stdout=out), 0)
        self.assertEqual(out.getvalue(), b"tat\n")

    def test_it_could_not_run(self):
        err = io.StringIO()
        rc = remote.main(["--transport", "tat", "run", "--", "true"], environ={}, stderr=err)
        self.assertEqual(rc, remote.NOT_RUN)
        self.assertIn("remote: CLOUD_TRANSPORT=tat needs CLOUD_INSTANCE", err.getvalue())
        self.cloud.timeout = True
        out = io.BytesIO()
        self.assertEqual(self.r().run("sleep 999", timeout=60, out=out), 124)
        self.assertIn(b"timed out after 60 s", out.getvalue())


class SealedTest(unittest.TestCase):
    """CLOUD_XFER_BUCKET: TAT through kario_tcloud.xfer, nothing of stdin or stdout in TAT's records or the bucket."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cos = FakeCOS()
        os.environ["TCLOUD_COS_ENDPOINT"] = self.cos.start()
        self.addCleanup(self.cos.server_close)
        self.addCleanup(self.cos.shutdown)
        self.addCleanup(os.environ.pop, "TCLOUD_COS_ENDPOINT", None)
        os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1"
        self.node = Node(self.tmp)
        self.cloud = FakeTencent(self.node)

    def test_stdin_and_stdout_sealed_stderr_apart(self):
        out, err = io.BytesIO(), io.StringIO()
        big = SECRET + os.urandom(100_000)
        r = Remote(transport="tat", instance="ins-test", region="ap-guangzhou", xfer_bucket="proj-xfer-test",
                   xfer_keys=str(self.tmp / "keys"), run=self.cloud, sleep=no_sleep, node_dir="/var/lib/proj/xfer")
        rc = r.run('cat; printf "%s" "$1"; echo to-stderr >&2; exit 3', ["-end"], stdin=big, out=out, err=err)
        self.assertEqual((rc, out.getvalue()), (3, big + b"-end"))
        self.assertIn("to-stderr", err.getvalue())
        self.assertTrue((self.tmp / "keys" / "local.pem").exists())
        self.assertIn("D=${TCLOUD_XFER_DIR:-/var/lib/proj/xfer}", self.cloud.contents[-1])
        seen = b"\n".join([c.encode() for c in self.cloud.contents] + self.cloud.outputs + [b for *_, b in self.cos.log])
        self.assertNotIn(SECRET, seen)
        self.assertNotIn(base64.b64encode(SECRET[:18]), seen)
        self.assertEqual(self.cos.objects, {})


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(os.access(SSHD, os.X_OK) and shutil.which("ssh") and shutil.which("ssh-keygen"),
                     f"{SSHD}, ssh and ssh-keygen")
class RealSSHTest(unittest.TestCase):
    """The SSH path against an sshd of this user's on 127.0.0.1: its own host key and authorized_keys, a key made for
    the run, nothing of ~/.ssh read; sudo on its PATH a stand-in that logs and runs the command."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        t = cls.tmp
        for k in ("host_key", "client_key"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(t / k)], check=True)
        (t / "authorized_keys").write_text((t / "client_key.pub").read_text())
        (t / "bin").mkdir()
        (t / "bin" / "sudo").write_text(f'#!/bin/sh\necho "$*" >> {t}/sudo.log\n[ "$1" = -n ] && shift\nexec "$@"\n')
        (t / "bin" / "sudo").chmod(0o755)
        cls.port = free_port()
        (t / "sshd_config").write_text(
            f"Port {cls.port}\nListenAddress 127.0.0.1\nHostKey {t}/host_key\nPidFile {t}/sshd.pid\n"
            f"AuthorizedKeysFile {t}/authorized_keys\nUsePAM no\nStrictModes no\nPasswordAuthentication no\n"
            f"ChallengeResponseAuthentication no\nPubkeyAuthentication yes\nSetEnv PATH={t}/bin:/usr/bin:/bin\n"
            "LogLevel ERROR\n")
        with open(t / "sshd.log", "wb") as log:
            cls.sshd = subprocess.Popen([SSHD, "-D", "-e", "-f", str(t / "sshd_config")], stdout=subprocess.DEVNULL,
                                        stderr=log)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", cls.port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            cls.tearDownClass()
            raise unittest.SkipTest(f"{SSHD} did not start as this user")
        cls.env = dict(os.environ, PYTHONPATH=str(ROOT), CLOUD_TRANSPORT="auto", CLOUD_HOST=f"{getpass.getuser()}@127.0.0.1",
                       CLOUD_SSH_KEY=str(t / "client_key"), CLOUD_INSTANCE="", CLOUD_REGION="",
                       CLOUD_SSH_OPTS=f"-F /dev/null -p {cls.port} -o UserKnownHostsFile={t}/known_hosts "
                                      "-o GlobalKnownHostsFile=/dev/null -o StrictHostKeyChecking=accept-new "
                                      "-o LogLevel=ERROR")

    @classmethod
    def tearDownClass(cls):
        cls.sshd.terminate()
        cls.sshd.wait(10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def cli(self, *args, stdin=b"", timeout=60, **env):
        return subprocess.run([sys.executable, "-m", "kario_tcloud.remote", *args], input=stdin, capture_output=True,
                              timeout=timeout, env=dict(self.env, **env))

    def test_a_script_its_arguments_streams_and_exit_code_as_root_by_sudo(self):
        data = SECRET + os.urandom(1 << 20)
        p = self.cli("run", "--stdin", "--", 'printf "%s|" "$@"; echo to-stderr >&2; sha256sum | cut -c1-64; exit 3',
                     "a b", "it's", "$HOME", "", stdin=data)
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertEqual(p.stdout.decode(), f"a b|it's|$HOME||{hashlib.sha256(data).hexdigest()}\n")
        self.assertEqual(p.stderr.decode(), "to-stderr\n")
        self.assertIn("-n bash -c", (self.tmp / "sudo.log").read_text())
        p = self.cli("run", "--", "cat; echo none")
        self.assertEqual((p.returncode, p.stdout), (0, b"none\n"))

    def test_both_ways_at_once(self):
        p = subprocess.Popen([sys.executable, "-m", "kario_tcloud.remote", "run", "--stdin", "--",
                              'while read -r l; do echo "got $l"; done'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             env=self.env)
        try:
            for word in ("one", "two"):
                p.stdin.write(word.encode() + b"\n")
                p.stdin.flush()
                self.assertEqual(p.stdout.readline(), f"got {word}\n".encode())
            p.stdin.close()
            self.assertEqual(p.wait(30), 0)
        finally:
            p.kill()
            p.wait()
            p.stdout.close()

    def test_auto_asks_ssh_and_a_closed_port_is_tat_or_255(self):
        p = self.cli("choose", CLOUD_INSTANCE="ins-1", CLOUD_REGION="r")
        self.assertEqual(p.stdout, b"ssh\n", p.stderr)
        closed = self.env["CLOUD_SSH_OPTS"].replace(f"-p {self.port}", f"-p {free_port()}")
        p = self.cli("choose", CLOUD_INSTANCE="ins-1", CLOUD_REGION="r", CLOUD_SSH_OPTS=closed)
        self.assertEqual(p.stdout, b"tat\n", p.stderr)
        p = self.cli("run", "--", "true", CLOUD_SSH_OPTS=closed)
        self.assertEqual(p.returncode, 255)

    def test_a_timeout(self):
        t0 = time.monotonic()
        p = self.cli("run", "--timeout", "2", "--", "echo started; sleep 30")
        self.assertEqual(p.returncode, 124)
        self.assertEqual(p.stdout, b"started\n")
        self.assertIn(b"remote: timed out after 2 s", p.stderr)
        self.assertLess(time.monotonic() - t0, 20)

    def test_a_tunnel_through_the_ssh_command(self):
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)

        def answer():
            c, _ = srv.accept()
            with c:
                c.sendall(b"through the tunnel\n")
        threading.Thread(target=answer, daemon=True).start()
        local = free_port()
        p = self.cli("ssh-command", "--", "-L", f"127.0.0.1:{local}:127.0.0.1:{srv.getsockname()[1]}")
        self.assertEqual(p.returncode, 0, p.stderr)
        tunnel = subprocess.Popen(shlex.split(p.stdout.decode()) + ["sleep 20"], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(tunnel.wait)
        self.addCleanup(tunnel.kill)
        got = b""
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", local), 1) as c:
                    got = c.makefile("rb").readline()
                if got:
                    break
            except OSError:
                pass
            time.sleep(0.1)
        self.assertEqual(got, b"through the tunnel\n")


if __name__ == "__main__":
    unittest.main()

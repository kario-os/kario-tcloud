import base64
import hashlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from kario_tcloud import Fail
from kario_tcloud import tat as tatmod
from kario_tcloud.cos import Buckets
from kario_tcloud.tat import TAT
from kario_tcloud.xfer import Xfer

from tests.fake import APPID, FakeCOS, FakeTencent, Node

SECRET = b"proj-test-secret-4f1c9e"


class TATTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.node = Node(self.tmp)
        self.cloud = FakeTencent(self.node)
        self.clock = [0.0]
        self.t = TAT(self.cloud, "ap-guangzhou", sleep=lambda s: self.clock.__setitem__(0, self.clock[0] + s),
                     now=lambda: self.clock[0])

    def test_a_command_its_arguments_stdin_in_chunks_and_exit_code(self):
        data = SECRET + os.urandom(60_000)
        code, out = self.t.run("ins-1", 'sha256sum | cut -c1-64; printf "%s|" "$@"; exit 3', ["a b", "it's", ""], data)
        self.assertEqual(code, 3)
        self.assertEqual(out.splitlines()[0], hashlib.sha256(data).hexdigest())
        self.assertEqual(out.splitlines()[1], "a b|it's||")
        self.assertEqual(len(self.cloud.contents), 4)  # three chunks of 24 KB, then the command
        self.assertEqual(list(self.node.home.iterdir()), [])
        self.assertTrue(all(c["Username"] == "root" for s, a, c in self.cloud.calls if a == "RunCommand"))

    def test_no_stdin_and_a_timeout(self):
        code, out = self.t.run("ins-1", "echo hi")
        self.assertEqual((code, out), (0, "hi\n"))
        self.cloud.timeout = True
        code, out = self.t.run("ins-1", "sleep 999", timeout=60)
        self.assertEqual(code, 124)
        self.assertIn("timed out after 60 s", out)

    def test_ready_waits_for_the_agent_and_cloud_init(self):
        self.node.tool("cloud-init", "echo 'status: done'")
        self.assertIn("done", self.t.ready("ins-1", 60))
        self.cloud.agent = "Offline"
        with self.assertRaisesRegex(Fail, "agent not online after 60 s"):
            self.t.ready("ins-1", 60)

    def test_too_large_a_command(self):
        with self.assertRaisesRegex(Fail, "more than"):
            self.t.invoke("ins-1", "x" * 70_000, 60)

    def test_the_command_line(self):
        out, src = io.StringIO(), io.TextIOWrapper(io.BytesIO(b"in"))
        rc = tatmod.main(["ins-1", "ap-guangzhou", 'cat; echo " $1"', "one"], run=self.cloud, stdin=src, stdout=out)
        self.assertEqual((rc, out.getvalue()), (0, "in one\n"))


class XferTest(unittest.TestCase):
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
        self.keys = self.tmp / "keys"
        self.err = io.StringIO()

    def x(self):
        t = TAT(self.cloud, "ap-guangzhou", sleep=lambda s: None)
        return Xfer(t, Buckets(self.cloud, self.tmp, "ap-guangzhou", "proj-xfer", sleep=lambda s: None), "proj-xfer-test",
                    self.keys, err=self.err)

    def run_node(self, script, args=(), stdin=None):
        out = io.BytesIO()
        rc = self.x().run("ins-test", script, list(args), stdin=stdin, out=out, err=self.err)
        return rc, out.getvalue()

    def seen(self):
        """Everything TAT's records and the bucket hold, as bytes, the commands' base64 values decoded too."""
        decoded = []
        for c in self.cloud.contents:
            for v in re.findall(r"X_\w+='([A-Za-z0-9+/=]*)'", c):
                try:
                    decoded.append(base64.b64decode(v, validate=True))
                except ValueError:
                    pass
        return b"\n".join([c.encode() for c in self.cloud.contents] + decoded + self.cloud.outputs +
                          [v for v in self.cos.objects.values()] + [b for *_, b in self.cos.log])

    def test_a_command_its_arguments_output_errors_and_status(self):
        rc, out = self.run_node('printf "%s|" "$@"; echo to-stderr >&2; exit 3', ["a b", "it's", "$HOME", ""])
        self.assertEqual(rc, 3)
        self.assertEqual(out, b"a b|it's|$HOME||")
        self.assertIn("to-stderr", self.err.getvalue())
        self.assertEqual((self.keys / "local.pem").stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.node.dir / "key.pem").exists())

    def test_the_script_has_the_command_s_umask_and_the_node_s_files_are_private(self):
        want = subprocess.run(["bash", "-c", "umask"], capture_output=True, env=self.node.env()).stdout.strip()
        mode = f"{0o666 & ~int(want, 8):o}".encode()
        for stdin in (None, io.BytesIO(b"in")):
            rc, out = self.run_node('cat > /dev/null; umask; : > "$1"/made; stat -c %a "$1"/made', [str(self.tmp)],
                                    stdin=stdin)
            self.assertEqual((rc, out.split()), (0, [want, mode]))
            (self.tmp / "made").unlink()
        self.assertNotEqual(want, b"0077")
        self.assertEqual((self.node.dir / "key.pem").stat().st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.node.dir).st_mode & 0o777, 0o700)

    def test_a_script_that_reads_none_of_its_stdin(self):
        rc, out = self.run_node("echo done", stdin=io.BytesIO(os.urandom(300_000)))
        self.assertEqual((rc, out), (0, b"done\n"))

    def test_small_stdin_and_stdout_go_inline_sealed(self):
        rc, out = self.run_node("cat; printf '%s' \"$1\"", ["-end"], stdin=io.BytesIO(SECRET))
        self.assertEqual((rc, out), (0, SECRET + b"-end"))
        self.assertNotIn(SECRET, self.seen())
        self.assertEqual(self.cos.objects, {})

    def test_large_stdin_and_stdout_go_through_the_bucket_sealed_and_leave_nothing(self):
        data = SECRET + os.urandom(200_000) + SECRET
        f = self.tmp / "in"
        f.write_bytes(data)
        with open(f, "rb") as s:
            rc, out = self.run_node("sha256sum | cut -c1-64; cat /dev/zero | head -c 100000; printf '%s' \"$1\"",
                                    [SECRET.decode()], stdin=s)
        self.assertEqual(rc, 0)
        self.assertEqual(out[:64].decode(), hashlib.sha256(data).hexdigest())
        self.assertEqual(len(out), 65 + 100000 + len(SECRET))
        puts = [k for m, b, k, _ in self.cos.log if m == "PUT" and k]
        self.assertEqual(len(puts), 2, puts)  # the stdin up, the stdout up from the instance
        self.assertEqual(self.cos.objects, {})  # both deleted once read
        seen = b"\n".join([v for *_, v in self.cos.log] + self.cloud.outputs)
        self.assertNotIn(SECRET, seen)
        self.assertNotIn(data[100:200], seen)
        self.assertNotIn(b"\0" * 1000, seen)
        self.assertIn(f"proj-xfer-test-{APPID}", self.cos.buckets)
        self.assertIn(b"<ID>tcloud-xfer</ID>", self.cos.lifecycles[f"proj-xfer-test-{APPID}"])
        self.assertIn("made (private", self.err.getvalue())

    def test_an_object_of_the_bucket_as_stdin_checked_against_its_sum(self):
        x = self.x()
        c = x.cos()
        f = self.tmp / "image"
        f.write_bytes(b"image" * 1000)
        c.put("image/a.tar.gz", f)
        out = io.BytesIO()
        rc = x.run("ins-test", "wc -c", [], obj=("image/a.tar.gz", hashlib.sha256(f.read_bytes()).hexdigest()), out=out)
        self.assertEqual((rc, out.getvalue().strip()), (0, b"5000"))
        with self.assertRaisesRegex(Fail, "the input's checksum"):
            x.run("ins-test", "wc -c", [], obj=("image/a.tar.gz", "0" * 64), out=io.BytesIO())

    def test_a_new_instance_key_is_fetched_and_an_unopened_input_fails(self):
        self.run_node("true")
        (self.keys / "node-ins-test.pub").unlink()
        rc, out = self.run_node("cat", stdin=io.BytesIO(b"x"))
        self.assertEqual((rc, out), (0, b"x"))
        (self.node.dir / "key.pem").unlink()  # the instance made again with the same id: a key unknown here
        with self.assertRaisesRegex(Fail, "key changed"):
            self.run_node("cat", stdin=io.BytesIO(b"x"))

    def test_the_instance_directory_is_the_caller_s(self):
        t = TAT(self.cloud, "ap-guangzhou", sleep=lambda s: None)
        x = Xfer(t, Buckets(self.cloud, self.tmp, "ap-guangzhou", "proj-xfer"), "proj-xfer-test", self.keys,
                 node_dir="/var/lib/proj/xfer", own_key=self.tmp / "mine.pem")
        self.assertIn("D=${TCLOUD_XFER_DIR:-/var/lib/proj/xfer}", x.node)
        x.run("ins-test", "true", [], out=io.BytesIO())
        self.assertTrue((self.tmp / "mine.pem").exists())


if __name__ == "__main__":
    unittest.main()

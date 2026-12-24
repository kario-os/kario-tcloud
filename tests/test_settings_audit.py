import hashlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kario_tcloud import Fail, run_cli, run_plain, tccli
from kario_tcloud.audit import Log
from kario_tcloud.settings import load, merge, read_json, sha256, write_private


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_the_local_file_over_the_repository_s_table_by_table(self):
        (self.tmp / "infra.toml").write_text('[vm]\nname = "a"\ntcp = [80]\n[dns]\nttl = 600\n')
        local = self.tmp / "local"
        self.assertEqual(load(self.tmp / "infra.toml", local)["vm"], {"name": "a", "tcp": [80]})
        local.mkdir()
        (local / "infra.toml").write_text('[vm]\ntcp = [443]\n[acme]\nemail = "ops@example.org"\n')
        cfg = load(self.tmp / "infra.toml", local)
        self.assertEqual(cfg, {"vm": {"name": "a", "tcp": [443]}, "dns": {"ttl": 600}, "acme": {"email": "ops@example.org"}})
        self.assertEqual(merge({"a": {"b": 1}}, {"a": 2}), {"a": 2})

    def test_private_files_whole(self):
        p = self.tmp / "state" / "s.json"
        write_private(p, json.dumps({"id": "x"}))
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(p.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(read_json(p), {"id": "x"})
        self.assertIsNone(read_json(self.tmp / "none.json"))
        self.assertFalse(p.with_name("s.json.part").exists())
        self.assertEqual(sha256(p), hashlib.sha256(p.read_bytes()).hexdigest())


class AuditTest(unittest.TestCase):
    def test_lines_by_whom_read_back_by_field_and_age(self):
        tmp = Path(tempfile.mkdtemp())
        t = [datetime(2026, 12, 1, tzinfo=timezone.utc)]
        log = Log(tmp / "audit.log", now=lambda: t[0])
        a = log.write(env="test", action="down", id="ins-1")
        self.assertIn("@", a["by"])
        t[0] += timedelta(days=40)
        log.write(env="prod", action="unprotect", id="ins-2", by="someone@there")
        with open(tmp / "audit.log", "a") as f:
            f.write("not json\n")
        self.assertEqual([x["id"] for x in log.read()], ["ins-1", "ins-2"])
        self.assertEqual([x["id"] for x in log.read(env="prod")], ["ins-2"])
        self.assertEqual([x["id"] for x in log.read(days=31)], ["ins-2"])
        self.assertEqual(log.read(days=31)[0]["by"], "someone@there")
        self.assertEqual((tmp / "audit.log").stat().st_mode & 0o777, 0o600)
        plain = Log(tmp / "gone.log", now=lambda: t[0], by=False)
        self.assertNotIn("by", plain.write(env="test", id="ins-3", ip="203.0.113.4", disks=["disk-1"]))


class CliTest(unittest.TestCase):
    def test_answers_and_failures(self):
        py = sys.executable
        self.assertEqual(run_cli([py, "-c", "print('{\"a\": 1}')"]), {"a": 1})
        self.assertEqual(run_cli([py, "-c", "pass"]), {})
        with self.assertRaisesRegex(Fail, "denied"):
            run_cli([py, "-c", "import sys; sys.exit('AuthFailure: denied')"])
        self.assertEqual(run_plain([py, "-c", "print('a table')"]), "a table\n")
        with self.assertRaisesRegex(Fail, "Error: no such bucket"):
            run_plain([py, "-c", "print('Error: no such bucket')"])

    def test_a_secret_goes_through_a_private_file_never_the_command_line(self):
        tmp = Path(tempfile.mkdtemp())
        seen = []

        def run(cmd):
            path = cmd[cmd.index("--cli-input-json") + 1].removeprefix("file://")
            seen.append((cmd, json.loads(Path(path).read_text()), os.stat(path).st_mode & 0o777))
            return {}
        tccli(run, tmp / "local", "ses", "UpdateEmailSmtpPassWord", {"Password": "hunter2"}, region="ap-guangzhou",
              by_file=True)
        cmd, params, mode = seen[0]
        self.assertNotIn("hunter2", " ".join(cmd))
        self.assertEqual((params, mode), ({"Password": "hunter2"}, 0o600))
        self.assertEqual(list((tmp / "local").iterdir()), [])
        self.assertEqual(cmd[:5], ["tccli", "ses", "UpdateEmailSmtpPassWord", "--region", "ap-guangzhou"])
        with self.assertRaisesRegex(Fail, "a directory"):
            tccli(run, None, "ses", "X", {}, by_file=True)
        line = []
        tccli(line.append, None, "cvm", "DescribeInstances", {"InstanceIds": ["ins-1"], "Name": "x"})
        self.assertEqual(line[0], ["tccli", "cvm", "DescribeInstances", "--InstanceIds", '["ins-1"]', "--Name", "x"])


if __name__ == "__main__":
    unittest.main()

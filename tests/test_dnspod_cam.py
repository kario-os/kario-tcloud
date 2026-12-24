import json
import tempfile
import unittest
from pathlib import Path

from kario_tcloud import Fail
from kario_tcloud.cam import CAM, statements
from kario_tcloud.dnspod import DNSPod, relative, txt

from tests.fake import FakeTencent


class DNSPodTest(unittest.TestCase):
    def test_records_set_changed_and_deleted(self):
        cloud = FakeTencent()
        d = DNSPod(cloud)
        self.assertEqual(d.records("example.org"), [])
        rid = d.set_a("example.org", "www", "203.0.113.5", 600)
        [r] = d.records("example.org")
        self.assertEqual((r.id, r.name, r.type, r.value), (rid, "www", "A", "203.0.113.5"))
        self.assertEqual(d.set_a("example.org", "www", "203.0.113.6", 600, r), rid)
        d.set_record("example.org", "@", "MX", "mx.example.org.", 600, mx=10)
        self.assertEqual(cloud.calls[-1][2]["MX"], 10)
        self.assertEqual([x.name for x in d.at("example.org", {"203.0.113.6"})], ["www"])
        self.assertEqual(d.at("example.org", {"203.0.113.6"}, names=["api"]), [])
        d.delete("example.org", rid)
        self.assertEqual([x.type for x in d.records("example.org")], ["MX"])

    def test_names_and_texts(self):
        self.assertEqual(relative("Example.Org.", "example.org"), "@")
        self.assertEqual(relative("k._domainkey.example.org", "example.org"), "k._domainkey")
        with self.assertRaisesRegex(Fail, "not in the zone"):
            relative("example.net", "example.org")
        self.assertEqual(txt('"k=rsa;p=AB" "CD"'), "k=rsa;p=ABCD")
        self.assertEqual(txt('"say \\"hi\\""'), 'say "hi"')
        self.assertEqual(txt("v=spf1 -all"), "v=spf1 -all")


class CAMTest(unittest.TestCase):
    def test_user_policy_and_key_the_document_through_a_private_file(self):
        cloud = FakeTencent()
        local = Path(tempfile.mkdtemp())
        cam = CAM(cloud, local / "state")
        self.assertEqual(cam.account(), ("100000000001", "1250000000"))
        self.assertIsNone(cam.user("ops"))
        cam.add_user("ops", "reads the backups")
        uin = cam.user("ops")["Uin"]
        self.assertEqual(cloud.users["ops"]["ConsoleLogin"], 0)
        doc = {"version": "2.0", "statement": [{"effect": "allow", "action": ["name/cos:GetObject"], "resource": ["*"]}]}
        pid = cam.create_policy("ops", json.dumps(doc), "reads")
        self.assertEqual(cloud.by_file[1], "0o600")
        self.assertFalse(Path(cloud.by_file[0]).exists())
        self.assertEqual(cam.policy("ops"), pid)
        self.assertIsNone(cam.policy("other"))
        self.assertEqual(statements(cam.policy_document(pid)), statements(doc))
        changed = {"version": "2.0", "statement": [{"effect": "allow", "action": "name/cos:GetObject", "resource": "*"}]}
        self.assertEqual(statements(changed), statements(doc))
        cam.update_policy(pid, json.dumps({"version": "2.0", "statement": []}))
        self.assertNotEqual(statements(cam.policy_document(pid)), statements(doc))
        cam.attach(pid, uin)
        self.assertEqual(cam.attached(uin), {pid: "ops"})
        key = cam.create_key(uin, "made by a test")
        self.assertEqual([k["AccessKeyId"] for k in cam.keys(uin)], [key["AccessKeyId"]])


if __name__ == "__main__":
    unittest.main()

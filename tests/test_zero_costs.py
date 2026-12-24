import unittest

from kario_tcloud import costs, zero
from kario_tcloud.cvm import CVM
from kario_tcloud.dnspod import DNSPod

from tests.fake import FakeTencent
from tests.test_cvm import CFG


class ZeroTest(unittest.TestCase):
    def setUp(self):
        self.cloud = FakeTencent()
        self.slept = []
        self.c = CVM(CFG, self.cloud, "proj-cloud", sleep=self.slept.append)
        self.dns = DNSPod(self.cloud)
        self.cloud.record("@", "NS", "ns1.example.net.")

    def up(self, env="test"):
        vid = self.c.create(self.c.spec("proj-" + env, env, "", ""))
        return self.c.wait_running(vid)

    def ask(self, vm, buckets=None, **kw):
        counts = buckets or {"proj-xfer-test-1250000000": (0, 0, 0)}
        return zero.check(self.c, "test", {vm.id}, {vm.ip}, set(vm.disks), self.slept.append, wait=60, dns=self.dns,
                          domain="example.org", buckets=list(counts), count=counts.get, images="proj-test",
                          balancers="proj", **kw)

    def test_nothing_left_after_a_destroy(self):
        vm = self.up()
        self.c.destroy(vm, "test")
        left, lines = self.ask(vm)
        self.assertEqual(left, [])
        text = "\n".join(lines)
        self.assertIn(f"VMs tagged proj-cloud=test or recorded ({vm.id}): ", text)
        self.assertIn("snapshots of those disks: none", text)
        self.assertIn("load balancers named proj* or tagged: none (0 in the region)", text)
        self.assertIn("private images named proj-test*: none", text)
        self.assertIn(f"DNS records of example.org at {vm.ip}: none", text)
        self.assertIn("cos://proj-xfer-test-1250000000: 0 objects, 0 bytes, 0 unfinished uploads", text)

    def test_what_is_left_is_named(self):
        vm = self.up()
        other = self.up("prod")
        disk = vm.disks[0]
        self.c.destroy(vm, "test")
        self.cloud.disks[disk] = {"DiskId": disk, "DiskState": "UNATTACHED", "InstanceId": ""}
        self.cloud.snapshots.append({"SnapshotId": "snap-1", "DiskId": disk})
        self.cloud.eips += [{"AddressId": "eip-1", "AddressIp": "198.51.100.9", "AddressStatus": "UNBIND"},
                            {"AddressId": "eip-2", "AddressIp": other.ip, "AddressStatus": "BIND", "InstanceId": other.id}]
        self.cloud.clbs += [{"LoadBalancerId": "lb-1", "LoadBalancerName": "proj-test-lb"},
                            {"LoadBalancerId": "lb-2", "LoadBalancerName": "someone-else"},
                            {"LoadBalancerId": "lb-3", "LoadBalancerName": "x", "Tags": [{"TagKey": "proj-cloud"}]}]
        self.cloud.images.append({"ImageId": "img-1", "ImageName": "proj-test-snapshot"})
        self.cloud.record("www", "A", vm.ip)
        left, _ = self.ask(vm, {"proj-xfer-test-1250000000": (2, 3 * 2 ** 30, 1), "proj-gone-1250000000": None})
        kinds = dict(left)
        self.assertEqual(sorted(kinds), sorted(["disk", "snapshot", "elastic IP", "load balancer", "image", "DNS record",
                                                "bucket"]))
        texts = " | ".join(f"{k} {v}" for k, v in left)
        for what in (f"disk {disk} UNATTACHED", "snapshot snap-1", "elastic IP eip-1", "load balancer lb-1",
                     "load balancer lb-3", "image img-1", f"DNS record www.example.org A {vm.ip}",
                     "bucket cos://proj-xfer-test-1250000000 3221225472 bytes in 2 objects, 1 unfinished uploads"):
            self.assertIn(what, texts)
        self.assertNotIn("eip-2", texts)
        self.assertNotIn("lb-2", texts)
        self.assertEqual(self.slept, [15, 15, 15, 15])  # a disk going away is waited for

    def test_a_vm_still_running(self):
        vm = self.up()
        left, _ = self.ask(vm)
        self.assertIn(("VM", f"{vm.id} running"), left)

    def test_no_domain(self):
        vm = self.up()
        left, lines = zero.leftovers(self.c, "test", {vm.id}, set(), set())
        self.assertIn("DNS: not asked (no domain)", lines)


class CostsTest(unittest.TestCase):
    def setUp(self):
        self.cloud = FakeTencent()
        self.c = CVM(CFG, self.cloud, "proj-cloud")

    def test_sizes_and_buckets_from_coscli(self):
        self.assertEqual(costs.parse_size("1.5 KB"), 1536)
        self.assertEqual(costs.parse_size("2 GiB"), 2 * 2 ** 30)
        self.assertIsNone(costs.parse_size("lots"))
        tables = {
            ("coscli", "ls"): "+------+--------+\n| NAME | REGION |\n+------+--------+\n"
                              "| proj-data-1250000000 | ap-guangzhou |\n| bad name | x |\n+------+--------+\n",
            ("coscli", "du"): "| STANDARD | 3 | 1.00 GB |\n| ARCHIVE | 1 | 512 MB |\n| Total | 4 | 1.50 GB |\n"}
        bs = costs.cos_buckets(lambda cmd: tables[tuple(cmd[:2])])
        self.assertEqual([(b.name, b.region) for b in bs], [("proj-data-1250000000", "ap-guangzhou")])
        self.assertEqual(bs[0].classes, {"STANDARD": (3, 2 ** 30), "ARCHIVE": (1, 2 ** 29)})
        self.assertEqual(bs[0].size_gb(), 1.5)
        self.assertEqual(bs[0].text(), "ARCHIVE 1 objects 0.50 GB, STANDARD 3 objects 1.00 GB")
        self.assertEqual(costs.money(None).strip(), "?")
        self.assertEqual(costs.money(1.234).strip(), "1.23")

    def test_disks_quoted_or_from_the_list(self):
        month, listed = costs.disk_month(self.c.call, "CLOUD_PREMIUM", 50)
        self.assertAlmostEqual(month, 14.6)
        self.assertFalse(listed)
        month, listed = costs.disk_month(self.c.call, "CLOUD_BSSD", 20, 730, {"CLOUD_BSSD": 0.001})
        self.assertAlmostEqual(month, 14.6)
        self.assertTrue(listed)
        with self.assertRaisesRegex(Exception, "no price for a CLOUD_BSSD disk"):
            costs.disk_month(self.c.call, "CLOUD_BSSD", 20)

    def test_an_instance_s_hour_and_the_domain_s_renewal(self):
        vm = self.c.create(self.c.spec("p", "test", "", "", spot=True))
        i = dict(self.cloud.vms[vm], Placement={"Zone": "ap-guangzhou-3"}, ImageId="img-1", InstanceType="SA2.MEDIUM2")
        self.assertEqual(costs.instance_hour(self.c.call, i, 0.1), 0.05)
        self.assertEqual(self.cloud.calls[-1][2]["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"], "0.1")
        self.assertIsNone(costs.instance_hour(self.c.call, {}))
        dom, year = costs.domain_renewal(self.cloud, "example.org")
        self.assertEqual((dom["ExpirationDate"], year), ("2027-11-25", 84.0))
        self.assertEqual(self.cloud.calls[-1][2]["TldList"], [".org"])
        self.assertEqual(costs.domain_renewal(self.cloud, "example.net"), (None, None))


if __name__ == "__main__":
    unittest.main()

import unittest

from kario_tcloud import Fail
from kario_tcloud.cvm import CVM, Lighthouse, Quote

from tests.fake import FakeTencent

CFG = {"region": "ap-guangzhou", "zone": "ap-guangzhou-3", "instance_type": "SA2.MEDIUM2", "image": "img-00000000",
       "disk_type": "CLOUD_BSSD", "disk_gb": 20, "bandwidth_mbps": 10, "spot_max_price": 0.1}


class CVMTest(unittest.TestCase):
    def setUp(self):
        self.cloud = FakeTencent()
        self.slept = []
        self.c = CVM(CFG, self.cloud, "proj-cloud", "proj's servers", sleep=self.slept.append)

    def make(self, env="test", **kw):
        sg = self.c.firewall("proj-fw", [80, 443])
        return self.c.create(self.c.spec("proj-" + env, env, sg, "dXNlcg==", **kw))

    def test_hourly_instance_tagged_found_running_and_destroyed(self):
        vid = self.make()
        vm = self.c.wait_running(vid)
        self.assertEqual((vm.state, vm.charge, vm.tags), ("running", "POSTPAID_BY_HOUR", {"proj-cloud": "test"}))
        self.assertTrue(vm.ip)
        self.assertEqual(vm.disks, ["disk-" + vid.split("-")[1]])
        self.assertEqual([v.id for v in self.c.find("test")], [vid])
        self.assertEqual(self.c.find("prod"), [])
        self.assertEqual([v.id for v in self.c.find_all()], [vid])
        self.c.destroy(vm, "test")
        self.c.wait_gone(vid)
        self.assertIsNone(self.c.get(vid))
        run = self.cloud.vms[vid]["run"]
        self.assertEqual(run["SecurityGroupIds"], list(self.cloud.sgs))
        self.assertEqual(run["InternetAccessible"]["InternetChargeType"], "TRAFFIC_POSTPAID_BY_HOUR")
        self.assertIn("ClientToken", run)

    def test_spot_instance_at_its_maximum_price(self):
        vid = self.make(spot=True)
        run = self.cloud.vms[vid]["run"]
        self.assertEqual(run["InstanceChargeType"], "SPOTPAID")
        self.assertEqual(run["InstanceMarketOptions"]["SpotOptions"], {"MaxPrice": "0.1", "SpotInstanceType": "one-time"})
        self.assertEqual(self.c.quote(self.c.spec("p", "test", "", "", spot=True)).hourly, 0.05)
        vm = self.c.wait_running(vid)
        self.c.destroy(vm, "test")
        no_price = CVM(dict(CFG, spot_max_price=None), self.cloud, "proj-cloud")
        with self.assertRaisesRegex(Fail, "spot_max_price"):
            no_price.spec("p", "test", "", "", spot=True)

    def test_firewall_made_once_with_its_ports(self):
        a = self.c.firewall("proj-fw", [80, 443])
        b = self.c.firewall("proj-fw", [80, 443, 8443])
        self.assertEqual(a, b)
        sg = self.cloud.sgs[a]
        self.assertEqual(sg["description"], "proj's servers")
        self.assertEqual([r.get("Port") for r in sg["Ingress"] if r["Protocol"] == "TCP"], ["80", "443", "8443"])
        self.assertEqual(len([r for r in sg["Ingress"] if r["Protocol"] == "ICMP"]), 1)
        self.assertEqual(len(sg["Egress"]), 1)

    def test_prepaid_is_never_bought_stopped_or_destroyed(self):
        spec = self.c.spec("p", "prod", "", "")
        spec.update(InstanceChargeType="PREPAID", InstanceChargePrepaid={"Period": 1, "RenewFlag": "NOTIFY_AND_AUTO_RENEW"})
        q = self.c.quote(spec)
        self.assertEqual((q.amount, q.original, q.traffic), (140.0, 150.0, 0.8))
        with self.assertRaisesRegex(Fail, "by the hour or spot only"):
            self.c.create(spec)
        self.assertNotIn("RunInstances", self.cloud.actions())
        vid = self.make("prod")
        self.cloud.vms[vid]["InstanceChargeType"] = "PREPAID"
        vm = self.c.wait_running(vid)
        with self.assertRaisesRegex(Fail, "prepaid: stopping it saves nothing"):
            self.c.stop(vm)
        with self.assertRaisesRegex(Fail, "billed PREPAID"):
            self.c.destroy(vid, "prod")
        self.assertNotIn("StopInstances", self.cloud.actions())
        self.assertNotIn("TerminateInstances", self.cloud.actions())
        self.assertEqual(self.c.quote_renew(vid, 3).amount, 420.0)
        self.assertEqual(self.c.refund(vid), (12.5, "pro rata"))
        self.assertEqual(self.c.balance(), 1234.56)

    def test_destroy_takes_only_its_environment_s_instance_or_an_owned_one(self):
        vid = self.make("prod")
        vm = self.c.wait_running(vid)
        with self.assertRaisesRegex(Fail, "does not carry the tag proj-cloud=test"):
            self.c.destroy(vm, "test")
        self.cloud.vms[vid]["Tags"] = []
        with self.assertRaisesRegex(Fail, "does not carry the tag"):
            self.c.destroy(self.c.get(vid), "prod")
        self.c.destroy(self.c.get(vid), "prod", owned=True)
        self.assertEqual(self.c.get(vid).state, "terminating")
        self.assertIsNone(self.c.get(vid))

    def test_stop_start_protect_bandwidth(self):
        vid = self.make()
        vm = self.c.wait_running(vid)
        self.c.stop(vm)
        self.assertEqual(self.c.wait_state(vid, "stopped").ip, "")
        self.assertEqual(self.cloud.calls[-2][2]["StoppedMode"], "STOP_CHARGING")
        self.c.start(vid)
        self.assertNotEqual(self.c.wait_running(vid).ip, vm.ip)
        self.c.protect(vid, True)
        self.assertTrue(self.c.get(vid).protected)
        with self.assertRaisesRegex(Fail, "InstancesProtected"):
            self.c.destroy(self.c.get(vid), "test")
        self.c.set_bandwidth(vid, 50)
        self.assertEqual(self.cloud.vms[vid]["run"]["InternetAccessible"]["InternetMaxBandwidthOut"], 50)

    def test_waits_give_up(self):
        vid = self.make()
        self.cloud.vms[vid]["InstanceState"] = "LAUNCH_FAILED"
        with self.assertRaisesRegex(Fail, "failed to launch"):
            self.c.wait_running(vid)
        self.cloud.vms[vid]["InstanceState"] = "RUNNING"
        with self.assertRaisesRegex(Fail, "still there after 20 s"):
            self.c.wait_gone(vid, 20)
        self.assertEqual(self.slept, [5] * 4)

    def test_dry_run_and_quote(self):
        spec = self.c.spec("p", "test", "", "", protected=True)
        self.assertTrue(spec["DisableApiTermination"])
        self.c.dry_run(spec)
        self.assertEqual(self.c.quote(spec), Quote(hourly=0.27, traffic=0.8))
        self.assertEqual(self.cloud.calls[0][2]["DryRun"], True)

    def test_lighthouse_read_by_tag(self):
        self.cloud.lighthouses.append({"InstanceId": "lhins-1", "InstanceName": "p", "InstanceState": "RUNNING",
                                       "PublicAddresses": ["198.51.100.4"], "Tags": [{"Key": "proj-cloud", "Value": "prod"}]})
        lh = Lighthouse(CFG, self.cloud, "proj-cloud")
        [vm] = lh.find("prod")
        self.assertEqual((vm.id, vm.ip, vm.charge), ("lhins-1", "198.51.100.4", "PREPAID"))
        self.assertEqual(lh.find("test"), [])
        self.assertEqual(lh.get("lhins-1").state, "running")


if __name__ == "__main__":
    unittest.main()

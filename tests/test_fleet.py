import io
import shutil
import tempfile
import unittest
from pathlib import Path

from kario_tcloud import Fail, remote, settings, zero
from kario_tcloud.cvm import CVM
from kario_tcloud.dnspod import DNSPod
from kario_tcloud.fleet import Fleet
from kario_tcloud.remote import Remote

from tests.fake import FakeTencent
from tests.test_cvm import CFG
from tests.test_remote import FakeSSH

# the shared settings, a "prod" environment in another region with its own type and names, and "test" with only
# its own names
SETTINGS = {"tencent": dict(CFG), "dns": {"domain": "example.org", "names": ["api"], "ttl": 600},
            "vm": {"tcp": [80, 443], "xfer_bucket": "proj-xfer"},
            "envs": {"prod": {"tencent": {"region": "eu-frankfurt", "zone": "eu-frankfurt-1",
                                          "instance_type": "SA9.MEDIUM2", "spot_max_price": 0.2},
                              "dns": {"names": ["prod-api"]}, "vm": {"tcp": [8443], "xfer_bucket": "proj-xfer-prod"}},
                     "test": {"dns": {"names": ["test-api"]}}}}


def no_sleep(s):
    pass


class EnvSettingsTest(unittest.TestCase):
    def test_an_environment_s_table_over_the_shared_ones(self):
        prod = settings.env(SETTINGS, "prod")
        self.assertEqual((prod["tencent"]["region"], prod["tencent"]["instance_type"], prod["tencent"]["disk_gb"]),
                         ("eu-frankfurt", "SA9.MEDIUM2", 20))
        self.assertEqual((prod["dns"], prod["vm"]["tcp"]),
                         ({"domain": "example.org", "names": ["prod-api"], "ttl": 600}, [8443]))
        self.assertNotIn("envs", prod)
        self.assertEqual(settings.env(SETTINGS, "other"), {k: v for k, v in SETTINGS.items() if k != "envs"})
        self.assertEqual(settings.envs(SETTINGS), ["prod", "test"])
        self.assertEqual(settings.envs({"tencent": {}}), [])
        prod["tencent"]["zone"] = "changed"
        self.assertEqual(SETTINGS["envs"]["prod"]["tencent"]["zone"], "eu-frankfurt-1")
        self.assertEqual(SETTINGS["tencent"]["region"], "ap-guangzhou")

    def test_load_an_environment_with_the_local_file_over_the_repository_s(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "infra.toml").write_text('[tencent]\nregion = "ap-hongkong"\n'
                                        '[envs.eu.tencent]\nregion = "eu-frankfurt"\n')
        (tmp / "local").mkdir()
        (tmp / "local" / "infra.toml").write_text('[dns]\ndomain = "example.org"\n[envs.eu.dns]\nnames = ["eu"]\n')
        self.assertEqual(settings.load(tmp / "infra.toml", tmp / "local", "eu"),
                         {"tencent": {"region": "eu-frankfurt"}, "dns": {"domain": "example.org", "names": ["eu"]}})
        self.assertEqual(settings.load(tmp / "infra.toml", tmp / "local", "test")["tencent"], {"region": "ap-hongkong"})
        self.assertEqual(settings.envs(settings.load(tmp / "infra.toml", tmp / "local")), ["eu"])


class FleetTest(unittest.TestCase):
    def setUp(self):
        self.cloud = FakeTencent()
        self.fleet = Fleet(SETTINGS, self.cloud, "proj-cloud", sleep=no_sleep)

    def up(self, env, region=None):
        c = self.fleet.cvm(env, region)
        return c.wait_running(c.create(c.spec("proj-" + env, env, "", "")))

    def test_each_environment_s_cvm_in_its_region(self):
        prod, test = self.fleet.cvm("prod"), self.fleet.cvm("test")
        self.assertEqual((prod.c["region"], prod.c["zone"], prod.tag), ("eu-frankfurt", "eu-frankfurt-1", "proj-cloud"))
        self.assertEqual(test.c["region"], "ap-guangzhou")
        self.assertEqual(self.fleet.cvm("test", "ap-hongkong").c["region"], "ap-hongkong")
        self.assertEqual(self.fleet.regions(), ["ap-guangzhou", "eu-frankfurt"])
        self.assertEqual(self.fleet.regions(everywhere=True), ["ap-guangzhou", "ap-hongkong", "eu-frankfurt"])

    def test_every_server_of_the_project_in_every_region_by_its_tag(self):
        prod, test = self.up("prod"), self.up("test")
        old = self.up("old", "ap-hongkong")  # an environment no longer in the settings, in a region none names
        other = CVM(dict(CFG), self.cloud, "someone-else")
        other.wait_running(other.create(other.spec("x", "test", "", "")))
        got = {(s.env, s.region, s.vm.id) for s in self.fleet.servers()}
        self.assertEqual(got, {("prod", "eu-frankfurt", prod.id), ("test", "ap-guangzhou", test.id)})
        everywhere = self.fleet.servers(self.fleet.regions(everywhere=True))
        self.assertIn(("old", "ap-hongkong", old.id), {(s.env, s.region, s.vm.id) for s in everywhere})
        (p,) = self.fleet.find("prod")
        self.assertEqual((p.vm.zone, p.vm.region, p.vm.state, p.vm.ip),
                         ("eu-frankfurt-1", "eu-frankfurt", "running", prod.ip))
        self.assertEqual(self.fleet.find("nothing"), [])

    def test_each_server_s_price_an_hour(self):
        self.up("prod")
        (s,) = self.fleet.find("prod")
        self.assertEqual(self.fleet.hourly(s), 0.27)
        q = self.cloud.calls[-1]
        self.assertEqual((q[1], q[2]["InstanceType"], q[2]["Placement"]), ("InquiryPriceRunInstances", "SA9.MEDIUM2",
                                                                           {"Zone": "eu-frankfurt-1"}))
        self.assertEqual(self.cloud.region, "eu-frankfurt")


class AcrossTest(unittest.TestCase):
    """zero.across: every environment checked in its own region; one meant to run listed; strays named."""

    def setUp(self):
        self.cloud = FakeTencent()
        self.fleet = Fleet(SETTINGS, self.cloud, "proj-cloud", sleep=no_sleep)
        self.dns = DNSPod(self.cloud)
        self.cloud.record("@", "NS", "ns1.example.net.")

    def up(self, env, region=None):
        c = self.fleet.cvm(env, region)
        return c.wait_running(c.create(c.spec("proj-" + env, env, "", "")))

    def checks(self, test_vm, counts=None):
        counts = counts or {"proj-xfer-1250000000": (0, 0, 0)}
        return {"test": {"ids": {test_vm.id}, "ips": {test_vm.ip}, "disks": set(test_vm.disks), "dns": self.dns,
                         "domain": "example.org", "buckets": list(counts), "count": counts.get}}

    def test_one_environment_kept_the_others_gone(self):
        prod, test = self.up("prod"), self.up("test")
        self.fleet.cvm("test").destroy(test, "test")
        left, lines = zero.across(self.fleet, self.checks(test), keep={"prod"}, sleep=no_sleep, wait=30)
        self.assertEqual(left, [])
        text = "\n".join(f"{e}| {line}" for e, line in lines)
        self.assertIn(f"prod| kept, meant to run: {prod.id} running {prod.ip} in eu-frankfurt", text)
        self.assertIn(f"test| ap-guangzhou: VMs tagged proj-cloud=test or recorded ({test.id}): ", text)
        self.assertIn("test| ap-guangzhou: cos://proj-xfer-1250000000: 0 objects", text)
        self.assertEqual(lines[-1][0], "")
        self.assertTrue(lines[-1][1].startswith("instances tagged proj-cloud in ap-guangzhou, eu-frankfurt: "))
        self.assertIn(f"{prod.id} prod running in eu-frankfurt", lines[-1][1])
        self.assertIn(f"{test.id} test terminating in ap-guangzhou", lines[-1][1])  # going: not left

    def test_what_still_bills_anywhere_is_named_by_environment(self):
        prod, test = self.up("prod"), self.up("test")
        old = self.up("old", "ap-hongkong")
        moved = self.up("test", "eu-frankfurt")  # test's, in a region test no longer has
        self.fleet.cvm("test").destroy(test, "test")
        self.cloud.record("test-api", "A", test.ip)
        counts = {"proj-xfer-1250000000": (1, 10, 0)}
        left, _ = zero.across(self.fleet, self.checks(test, counts), keep={"prod"}, sleep=no_sleep, wait=30)
        self.assertEqual(sorted((e, k) for e, k, _ in left),
                         [("test", "DNS record"), ("test", "VM"), ("test", "bucket")])
        self.assertIn(("test", "VM", f"{moved.id} running in eu-frankfurt, tagged proj-cloud=test"), left)
        left, lines = zero.across(self.fleet, self.checks(test), keep=(), sleep=no_sleep, wait=30, everywhere=True)
        vms = {t.split()[0] for e, k, t in left if k == "VM"}
        self.assertEqual(vms, {prod.id, moved.id, old.id})
        self.assertIn(("prod", "VM", f"{prod.id} running in eu-frankfurt, tagged proj-cloud=prod"), left)
        self.assertIn("ap-hongkong", lines[-1][1])

    def test_a_vm_still_in_its_environment_s_region_is_named_once(self):
        test = self.up("test")
        left, _ = zero.across(self.fleet, self.checks(test), sleep=no_sleep, wait=15)
        self.assertEqual([t for e, k, t in left if k == "VM"], [f"{test.id} running"])


class PickByEnvTest(unittest.TestCase):
    """remote with CLOUD_ENV and CLOUD_TAG: the environment's own instance, found in its region, nothing else."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cloud = FakeTencent()
        self.fleet = Fleet(SETTINGS, self.cloud, "proj-cloud", sleep=no_sleep)
        c = self.fleet.cvm("prod")
        self.prod = c.wait_running(c.create(c.spec("proj-prod", "prod", "", "")))
        c = self.fleet.cvm("test")
        self.test = c.wait_running(c.create(c.spec("proj-test", "test", "", "")))
        self.ssh = FakeSSH(self.tmp, rc=0)

    def r(self, **kw):
        kw = {"transport": "tat", "env": "prod", "tag": "proj-cloud", "regions": "ap-guangzhou,eu-frankfurt", **kw}
        return Remote(run=self.cloud, sleep=no_sleep, ssh=str(self.ssh.path), **kw)

    def test_the_instance_and_its_region_from_the_environment(self):
        r = self.r()
        self.assertEqual(r.choose(), "tat")
        self.assertEqual((r.instance, r.region), (self.prod.id, "eu-frankfurt"))
        self.assertEqual(self.r(env="test").which(), f"{self.test.id} ap-guangzhou {self.test.ip}")
        self.assertEqual(self.r(regions="", region="eu-frankfurt").which(),
                         f"{self.prod.id} eu-frankfurt {self.prod.ip}")
        self.assertEqual(self.r(instance=self.prod.id).which(), f"{self.prod.id} eu-frankfurt {self.prod.ip}")
        r = self.r(transport="auto", host=f"ubuntu@{self.prod.ip}")
        self.assertEqual(r.choose(), "ssh")  # both set, SSH answers
        self.assertEqual(r.instance, self.prod.id)

    def test_another_server_s_instance_or_address_is_refused(self):
        with self.assertRaisesRegex(Fail, f"CLOUD_INSTANCE={self.test.id} is not the instance tagged proj-cloud=prod"):
            self.r(instance=self.test.id).choose()
        with self.assertRaisesRegex(Fail, f"CLOUD_HOST=ubuntu@{self.test.ip} is not at {self.prod.ip}"):
            self.r(transport="ssh", host=f"ubuntu@{self.test.ip}").choose()
        self.assertEqual(self.r(transport="ssh", host="prod-alias").choose(), "ssh")  # a name: not compared
        with self.assertRaisesRegex(Fail, "no instance tagged proj-cloud=prod in ap-guangzhou"):
            self.r(regions="ap-guangzhou").choose()
        with self.assertRaisesRegex(Fail, "needs CLOUD_REGIONS or CLOUD_REGION"):
            self.r(regions="").choose()
        c = self.fleet.cvm("prod")
        c.wait_running(c.create(c.spec("proj-prod-2", "prod", "", "")))
        with self.assertRaisesRegex(Fail, "2 instances tagged proj-cloud=prod in ap-guangzhou, eu-frankfurt"):
            self.r().choose()

    def test_without_a_tag_nothing_is_asked(self):
        n = len(self.cloud.calls)
        r = Remote(transport="tat", env="prod", instance="ins-x", region="r", run=self.cloud, sleep=no_sleep)
        self.assertEqual((r.choose(), r.instance, r.which()), ("tat", "ins-x", "ins-x r"))
        self.assertEqual(len(self.cloud.calls), n)

    def test_the_command_line(self):
        env = {"CLOUD_ENV": "test", "CLOUD_TAG": "proj-cloud", "CLOUD_REGIONS": "eu-frankfurt ap-guangzhou",
               "CLOUD_TRANSPORT": "tat"}
        out = io.BytesIO()
        self.assertEqual(remote.main(["which"], environ=env, run=self.cloud, stdout=out), 0)
        self.assertEqual(out.getvalue(), f"{self.test.id} ap-guangzhou {self.test.ip}\n".encode())
        err = io.StringIO()
        rc = remote.main(["--env", "gone", "run", "--", "true"], environ=env, run=self.cloud, stderr=err)
        self.assertEqual(rc, remote.NOT_RUN)
        self.assertIn("remote: no instance tagged proj-cloud=gone in eu-frankfurt, ap-guangzhou", err.getvalue())


if __name__ == "__main__":
    unittest.main()

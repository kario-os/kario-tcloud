import base64
import io
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from kario_tcloud import Fail, tenant
from kario_tcloud.cvm import CVM
from kario_tcloud.fleet import Fleet
from kario_tcloud.remote import Remote
from kario_tcloud.tenant import Placement, Tenant

from tests.fake import FakeCOS, FakeHost, FakeTencent, Node

LE = "https://acme-v02.api.letsencrypt.org/directory"
SECRET = "proj-secret-9d2e"


def no_sleep(s):
    pass


def settings(front="caddy", **host):
    """A tenant's settings, as settings.env would give them."""
    return {"tencent": {"region": "ap-guangzhou"},
            "host": {"mode": "tenant", "front": front, "instance": "ins-host0001", "name": "app.example.org", **host},
            "service": {"name": "myproj", "unit": "myproj-server", "units": ["myproj-job.service", "myproj-job.timer"],
                        "port": 18080, "health": "/health", "memory_max": "300M", "python": "3.11",
                        "packages": ["enginepkg"], "env_files": ["/etc/myproj.env", "/etc/myproj.secrets"]}}


def conf(front="caddy", **host):
    return tenant.config(settings(front, **host), "t")


class ConfigTest(unittest.TestCase):
    def test_own_is_the_default_and_needs_nothing_else(self):
        c = tenant.config({"tencent": {"region": "r"}})
        self.assertEqual((c.mode, c.tenant), ("own", False))
        self.assertEqual(tenant.env_lines(c, "test"), ["export CLOUD_HOST_MODE=own"])
        tenant.refuse(c, "make a VM")
        with self.assertRaisesRegex(Fail, "own or tenant"):
            tenant.config({"host": {"mode": "guest"}})

    def test_the_defaults_follow_the_name(self):
        c = conf()
        self.assertEqual(c.dirs, ["/etc/myproj", "/opt/myproj", "/srv/myproj", "/var/lib/myproj", "/var/backups/myproj"])
        self.assertEqual((c.record, c.xfer_dir, c.slice, c.user, c.namespace, c.data),
                         ("/etc/myproj/tenant.env", "/etc/myproj/xfer", "myproj.slice", "myproj", "myproj",
                          ["/var/lib/myproj"]))
        self.assertEqual(c.units, ["myproj-server.service", "myproj-job.service", "myproj-job.timer"])
        self.assertEqual((c.where(), c.names), ("ins-host0001 in ap-guangzhou", ["app.example.org"]))

    def test_a_tenants_settings_are_checked(self):
        cases = [({"front": "nginx"}, {}, "front = 'nginx': caddy or traefik"),
                 ({"name": "app"}, {}, "name = 'app': the site's DNS name"),
                 ({"instance": ""}, {}, "instance (TAT) or address (SSH"),
                 ({"memory_max": "lots"}, {}, "memory_max = 'lots': a size like 384M"),
                 ({"cpu_quota": "1"}, {}, "cpu_quota = '1': a share of one core"),
                 ({"cpu_weight": 0}, {}, "cpu_weight = 0: 1-10000"),
                 ({"tls_cert": "/etc/ssl/c.pem"}, {}, "tls_cert and tls_key: both"),
                 ({}, {"port": 80}, "[service] port = 80: its TCP port on the host"),
                 ({}, {"name": "My Proj"}, "[service] name = 'My Proj'"),
                 ({}, {"unit": "myproj-server.timer"}, "the systemd service the front reaches"),
                 ({}, {"memory_max": "much"}, "[service] memory_max = 'much'"),
                 ({}, {"packages": ["a b"]}, "'a b' is not a package's name"),
                 ({}, {"env_files": ["/etc"]}, "'/etc': not a path of the tenant's own"),
                 ({}, {"env_files": ["/etc/myproj/x.env"]}, "is under the tenant's directories"),
                 ({}, {"data": ["/var/lib/other"]}, "/var/lib/other: not under one of the tenant's directories"),
                 ({}, {"dirs": ["/opt/myproj", "/var/lib/myproj"]}, "record = '/etc/myproj/tenant.env'"),
                 ({}, {"python": "three"}, "python = 'three'")]
        for host, service, why in cases:
            s = settings(**host)
            s["service"].update(service)
            with self.assertRaisesRegex(Fail, re.escape(why), msg=(host, service)):
                tenant.config(s, "t")
        self.assertEqual(tenant.config(settings(name=["a.example.org", "b.example.org"])).names,
                         ["a.example.org", "b.example.org"])

    def test_a_tenant_makes_no_vm_and_its_cvm_neither_makes_nor_destroys_one(self):
        with self.assertRaisesRegex(Fail, "t is a tenant on ins-host0001 in ap-guangzhou, a host myproj does not own: "
                                          "it makes no VM there"):
            tenant.refuse(conf(), "it makes no VM there", "myproj")
        cloud = FakeTencent()
        cfg = {"tencent": {"region": "ap-guangzhou", "zone": "ap-guangzhou-6", "instance_type": "SA2.MEDIUM2",
                           "image": "img-x", "disk_type": "CLOUD_BSSD", "disk_gb": 20, "bandwidth_mbps": 10},
               "envs": {"t": {"host": {"mode": "tenant", "instance": "ins-host0001"}}}}
        f = Fleet(cfg, cloud, "proj-cloud", sleep=no_sleep)
        own = f.cvm()
        vid = own.create(own.spec("proj-test", "test", "", ""))
        c = f.cvm("t")
        for op in (lambda: c.create(c.spec("proj-t", "t", "", "")), lambda: c.destroy(vid, "test"),
                   lambda: c.stop(vid), lambda: c.start(vid)):
            with self.assertRaisesRegex(Fail, "t is a tenant on ins-host0001, a host of another project's"):
                op()
        self.assertEqual(cloud.actions().count("RunInstances"), 1)
        self.assertNotIn("TerminateInstances", cloud.actions())
        self.assertEqual(CVM(cfg["tencent"], cloud, "proj-cloud").tenant, "")

    def test_env_lines_name_the_host_and_refuse_another(self):
        script = "\n".join(tenant.env_lines(conf(), "t")) + '\necho "$CLOUD_INSTANCE $CLOUD_REGION $CLOUD_XFER_DIR ' \
                                                            '$CLOUD_FRONT $CLOUD_TENANT_NAME $CLOUD_TENANT_PORT ${CLOUD_TAG-unset}"'
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLOUD_")}
        p = subprocess.run(["bash", "-c", script], env=dict(env, CLOUD_INSTANCE="ins-other"), capture_output=True,
                           text=True, check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("CLOUD_INSTANCE=ins-other is set, but t is a tenant on ins-host0001 in ap-guangzhou", p.stderr)
        p = subprocess.run(["bash", "-c", script], env=dict(env, CLOUD_TAG="proj-cloud"), capture_output=True, text=True,
                           check=True)
        self.assertEqual(p.stdout.split(), ["ins-host0001", "ap-guangzhou", "/etc/myproj/xfer", "caddy",
                                            "app.example.org", "18080", "unset"])

    def test_the_plan_says_what_goes_on_the_host(self):
        lines = tenant.plan_lines(conf("traefik"))
        self.assertIn("myproj-server.service myproj-job.service myproj-job.timer on port 18080 under the user myproj "
                      "in myproj.slice (memory 384M, myproj-server.service 300M; CPU 100% of a core, weight 50), k3s's "
                      "Traefik: an Ingress in the namespace myproj; packages enginepkg", lines[0])
        self.assertEqual(lines[1], "the site: https://app.example.org (the host's DNS; nothing made or deleted)")


class DecideTest(unittest.TestCase):
    """What a deploy decides from the host's facts."""

    COMMON = {"os": "ubuntu 24.04", "python": "3.12", "mem_available_mb": "2318", "installed": "", "record": "no",
              "own": "", "port_user": "", "port_unit": "", "files": ""}
    TRAEFIK = {"kubectl": "ok", "nodes": "1", "pod_cidr": "10.42.0.0/24", "gateway": "10.42.0.1", "gateway_up": "yes",
               "node_ip": "172.19.0.12", "ingressclass": "traefik", "ns_label": "none", "name_claimed": "",
               "issuers": f"letsencrypt-production,{LE},True letsencrypt-staging,https://acme-staging-v02.api"
                          ".letsencrypt.org/directory,True "}
    CADDY = {"caddy": "active", "caddyfile": "present", "caddy_import": "none", "name_claimed": ""}

    def decide(self, front, change=None, **host):
        t = Tenant(conf(front, **host), tag="proj-cloud")
        return t.decide({**self.COMMON, **(self.TRAEFIK if front == "traefik" else self.CADDY), **(change or {})})

    def test_traefik_listens_on_the_pod_network_trusts_it_and_takes_the_hosts_production_issuer(self):
        p = self.decide("traefik")
        self.assertEqual((p.listen, p.proxies, p.issuer, p.first), ("10.42.0.1", "10.42.0.0/24", "letsencrypt-production",
                                                                    True))
        with self.assertRaisesRegex(Fail, "no readable /etc/ssl/c.pem"):
            self.decide("traefik", tls_cert="/etc/ssl/c.pem", tls_key="/etc/ssl/k.pem")
        p = self.decide("traefik", {"tls_files": "ok"}, tls_cert="/etc/ssl/c.pem", tls_key="/etc/ssl/k.pem")
        self.assertEqual(p.issuer, "")
        with self.assertRaisesRegex(Fail, "ClusterIssuer mine is not ready"):
            self.decide("traefik", {"issuers": ""}, tls_issuer="mine")

    def test_caddy_listens_on_loopback_behind_the_hosts_running_caddy(self):
        p = self.decide("caddy")
        self.assertEqual((p.listen, p.proxies, p.issuer), ("127.0.0.1", "127.0.0.1", ""))

    def test_what_is_someone_elses_or_too_small_is_refused(self):
        cases = [
            ("caddy", {"caddy": "inactive"}, "the host's Caddy is inactive"),
            ("caddy", {"caddy": "none"}, "needs the host's own running Caddy"),
            ("caddy", {"name_claimed": "/etc/caddy/Caddyfile"}, "names app.example.org already"),
            ("traefik", {"ns_label": "Helm"}, "there and not myproj's (managed-by: Helm)"),
            ("traefik", {"name_claimed": "other/web"}, "routed already by other/web"),
            ("traefik", {"nodes": "2"}, "2 nodes"),
            ("traefik", {"gateway_up": "no"}, "is not up"),
            ("traefik", {"kubectl": "none"}, "no kubectl there"),
            ("traefik", {"issuers": f"a,{LE},True b,{LE},True "}, "2 ready ClusterIssuers"),
            ("traefik", {"issuers": ""}, "0 ready ClusterIssuers"),
            ("traefik", {"port_user": "nginx"}, "port 18080 is in use by nginx"),
            ("traefik", {"port_user": "uvicorn", "port_unit": "other.service"}, "in use by uvicorn (other.service)"),
            ("traefik", {"mem_available_mb": "1300"}, "has 1300 MB available: myproj's 384 MB"),
            ("traefik", {"python": "3.10"}, "python3 is 3.10: myproj needs 3.11"),
            ("traefik", {"python": "none"}, "python3 is none"),
            ("traefik", {"own": "/opt/myproj /etc/systemd/system/myproj-server.service"}, "there already, not as a "
                                                                                          "tenant (/opt/myproj"),
            ("traefik", {"installed": "caddy", "record": "yes"}, "behind the host's caddy, not traefik"),
        ]
        for front, change, why in cases:
            with self.assertRaisesRegex(Fail, re.escape(why), msg=change):
                self.decide(front, change)
        # its own unit on the port, or less memory once it runs: a redeploy
        p = self.decide("traefik", {"installed": "traefik", "record": "yes", "port_user": "uvicorn",
                                    "port_unit": "myproj-server.service", "mem_available_mb": "1300"})
        self.assertFalse(p.first)


class FilesTest(unittest.TestCase):
    def test_the_slice_and_the_drop_ins_follow_the_settings(self):
        t = Tenant(conf(memory_max="1G", cpu_quota="150%", cpu_weight=80, tasks_max=128))
        s = t.slice_unit()
        self.assertIn("[Slice]\nMemoryAccounting=yes\nMemoryMax=1G\nCPUAccounting=yes\nCPUQuota=150%\nCPUWeight=80\n"
                      "TasksMax=128\n", s)
        d = t.dropin("myproj-server", "127.0.0.1", "/opt/myproj/bin/server --port 18080")
        self.assertEqual(d.splitlines()[1:], ["[Service]", "Slice=myproj.slice", "MemoryMax=300M", "ExecStart=",
                                              "ExecStart=/opt/myproj/bin/server --port 18080"])
        self.assertEqual(t.dropin("myproj-job.service").splitlines()[1:], ["[Service]", "Slice=myproj.slice"])
        k = Tenant(conf("traefik")).dropin("myproj-server.service", "10.42.0.1")
        self.assertIn("[Unit]\nAfter=k3s.service\n\n[Service]\nSlice=myproj.slice\nMemoryMax=300M\n", k)
        self.assertIn("grep -qF \" inet 10.42.0.1/\"", k)
        self.assertNotIn("ExecStart=\n", k)

    def test_the_traefik_objects_are_the_tenants_own_and_route_the_name_to_the_node(self):
        t = Tenant(conf("traefik"), tag="proj-cloud")
        docs = t.manifests("10.42.0.1", "letsencrypt-production").split("---\n")
        self.assertEqual([re.search(r"^kind: (\w+)", d, re.MULTILINE).group(1) for d in docs],
                         ["Namespace", "Service", "EndpointSlice", "Middleware", "Middleware", "Ingress", "Ingress"])
        for d in docs:
            self.assertIn("app.kubernetes.io/managed-by: proj-cloud\n    app.kubernetes.io/part-of: myproj", d)
            if "kind: Namespace" not in d:
                self.assertIn("  namespace: myproj\n", d)
        eps = docs[2]
        self.assertIn("kubernetes.io/service-name: myproj-server", eps)
        self.assertIn('addresses: ["10.42.0.1"]', eps)
        self.assertIn("port: 18080", eps)
        self.assertNotIn("selector", docs[1])
        tls, http = docs[5], docs[6]
        self.assertIn("cert-manager.io/cluster-issuer: letsencrypt-production", tls)
        self.assertIn('hosts: ["app.example.org"]\n      secretName: myproj-tls', tls)
        self.assertIn("router.middlewares: myproj-headers@kubernetescrd", tls)
        self.assertIn("router.entrypoints: web\n", http)
        self.assertIn("router.middlewares: myproj-https@kubernetescrd", http)
        self.assertNotIn("tls:", http)
        self.assertNotIn("cert-manager.io", t.manifests("10.42.0.1", ""))
        self.assertNotIn("buffering", "".join(docs))


class HostTest(unittest.TestCase):
    """tenant.sh on a FakeHost, driven as a project drives it (Tenant)."""

    SITE = "# myproj\napp.example.org {\n\treverse_proxy 127.0.0.1:18080\n}\n"
    HOST = "{\n\temail ops@example.org\n}\n\ndummy.example.org {\n\trespond \"dummy\"\n}\n"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.host = FakeHost(self.tmp)
        self.lines = []
        self.err = io.StringIO()

    def t(self, front="caddy", name="myproj", **host):
        s = settings(front, **host)
        if name != "myproj":
            s["service"] = {"name": name, "unit": f"{name}-web", "port": 18090}
            s["host"]["name"] = f"{name}.example.org"
        return Tenant(tenant.config(s, "t"), self.host, "proj-cloud", self.tmp / "local", out=self.lines.append,
                      err=self.err)

    def caddyfile(self, text=None):
        f = self.host.root / "etc/caddy/Caddyfile"
        if text is not None:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        return f.read_text()

    def record(self, name="myproj"):
        return self.host.record(f"/etc/{name}/tenant.env")

    # ---- the Caddy front ----

    def test_a_caddyfile_without_an_import_gets_one_and_gets_it_back_whole_at_remove(self):
        before = self.caddyfile(self.HOST)
        t = self.t()
        t.front(site=self.SITE)
        after = self.caddyfile()
        self.assertTrue(after.startswith(before))
        self.assertTrue(after.endswith("\n# kario_tcloud.tenant: the sites of this host's tenants; the last of them to "
                                       "leave takes these two lines out, and /etc/caddy/sites/\n"
                                       "import /etc/caddy/sites/*.caddy\n"), after)
        self.assertEqual(self.host.read("/etc/caddy/sites/myproj.caddy"), self.SITE)
        self.assertIn("site myproj.caddy", self.host.log.read_text())  # validated with the site in place
        self.assertIn("systemctl reload caddy", self.host.calls("systemctl"))
        self.assertNotIn("systemctl restart caddy", self.host.calls("systemctl"))
        r = self.record()
        self.assertEqual((r["front"], r["caddy_site"], r["caddy_dir"]), ("caddy", "/etc/caddy/sites/myproj.caddy", "made"))
        t.front(site=self.SITE)  # again: the import is there now
        self.assertEqual(self.caddyfile().count("import "), 1)
        t.remove()
        self.assertEqual(self.caddyfile(), before)
        self.assertFalse(self.host.exists("/etc/caddy/sites"))
        self.assertIn("caddy: the tenants' import line taken out of the Caddyfile (no site left under it)", self.lines)
        self.assertFalse(self.host.exists("/etc/myproj"))
        self.assertEqual(t.leftovers(), [])

    def test_two_tenants_share_the_import_and_the_last_to_leave_takes_it_out(self):
        before = self.caddyfile(self.HOST)
        a, b = self.t(), self.t(name="other")
        a.front(site=self.SITE)
        b.front(site="other.example.org {\n\trespond other\n}\n")
        self.assertEqual(self.caddyfile().count("import "), 1)
        a.remove()
        self.assertIn("import /etc/caddy/sites/*.caddy", self.caddyfile())
        self.assertEqual(sorted(p.name for p in (self.host.root / "etc/caddy/sites").iterdir()), ["other.caddy"])
        self.assertEqual(a.leftovers(), [])
        b.remove()
        self.assertEqual(self.caddyfile(), before)
        self.assertFalse(self.host.exists("/etc/caddy/sites"))

    def test_a_hosts_own_import_and_sites_stay_as_they_are(self):
        before = self.caddyfile(self.HOST + "import sites/*\n")
        (self.host.root / "etc/caddy/sites").mkdir()
        (self.host.root / "etc/caddy/sites/other").write_text("other.example.org {\n\trespond other\n}\n")
        t = self.t()
        self.assertEqual(t.facts()["caddy_import"], "/etc/caddy/sites/*")
        t.front(site=self.SITE)
        self.assertEqual(self.host.read("/etc/caddy/sites/myproj"), self.SITE)
        self.assertEqual(self.caddyfile(), before)
        t.remove()
        self.assertEqual(self.caddyfile(), before)
        self.assertEqual(sorted(p.name for p in (self.host.root / "etc/caddy/sites").iterdir()), ["other"])

    def test_a_site_caddy_refuses_puts_everything_back(self):
        before = self.caddyfile(self.HOST)
        (self.host.state / "caddy-refuses").touch()
        with self.assertRaisesRegex(Fail, "(?s)bad site.*refused myproj's site"):
            self.t().front(site=self.SITE)
        self.assertEqual(self.caddyfile(), before)
        self.assertFalse(self.host.exists("/etc/caddy/sites"))

    def test_caddy_facts_name_another_site_with_the_name(self):
        self.caddyfile(self.HOST + "app.example.org {\n\trespond taken\n}\n")
        self.host.over["FAKE_LISTEN_18080"] = "nginx"
        f = self.t().facts()
        self.assertEqual((f["caddy"], f["caddyfile"], f["caddy_import"]), ("active", "present", "none"))
        self.assertEqual(f["name_claimed"], "/etc/caddy/Caddyfile")
        self.assertEqual((f["port_user"], f["installed"], f["record"], f["own"], f["files"]), ("nginx", "", "no", "", ""))
        self.assertEqual((f["mem_available_mb"], f["mem_total_mb"], f["python"] != "none"), ("2263", "3720", True))
        self.assertEqual(f["packages_missing"], "enginepkg")
        self.caddyfile(self.HOST + "www.app.example.org {\n\trespond other\n}\n")
        self.assertEqual(self.t().facts()["name_claimed"], "")

    def test_what_is_there_without_a_record_is_not_the_tenants(self):
        (self.host.root / "opt/myproj").mkdir(parents=True)
        (self.host.root / "etc/myproj/xfer").mkdir(parents=True)  # the sealed transfer's: not counted
        self.assertEqual(self.t().facts()["own"], "/opt/myproj")
        self.caddyfile(self.HOST)
        with self.assertRaisesRegex(Fail, r"there already, not as a tenant \(/opt/myproj\)"):
            self.t().check()

    # ---- the Traefik front ----

    def test_traefik_facts_say_where_the_unit_listens_and_which_issuers_there_are(self):
        issuers = f"letsencrypt-production,{LE},True "
        self.host.over.update(FAKE_ISSUERS=issuers, FAKE_INGRESSES="a/web store.example.org\\nother/x app.example.org\\n")
        f = self.t("traefik").facts()
        self.assertEqual((f["kubectl"], f["nodes"], f["pod_cidr"], f["gateway"], f["gateway_up"], f["node_ip"]),
                         ("ok", "1", "10.42.0.0/24", "10.42.0.1", "yes", "172.19.0.12"))
        self.assertEqual((f["ingressclass"], f["ns_label"], f["name_claimed"], f["issuers"]),
                         ("traefik", "none", "other/x", issuers))
        self.host.over["FAKE_CNI"] = "down"
        self.assertEqual(self.t("traefik").facts()["gateway_up"], "no")

    def test_traefik_objects_go_into_the_tenants_own_namespace_and_only_that_goes_at_remove(self):
        t = self.t("traefik")
        t.front(Placement("10.42.0.1", "10.42.0.0/24", "letsencrypt-production"))
        self.assertIn("kind: EndpointSlice", (self.host.state / "applied.0").read_text())
        self.assertEqual((self.host.state / "ns").read_text(), "proj-cloud")
        self.assertEqual((self.record()["front"], self.record()["namespace"]), ("traefik", "myproj"))
        t.remove()
        self.assertIn("kubectl delete namespace myproj --wait=true --timeout=300s", self.host.calls("kubectl"))
        self.assertEqual(t.leftovers(), [])

    def test_a_namespace_that_is_not_the_tenants_is_left_alone(self):
        (self.host.state / "ns").write_text("Helm")
        t = self.t("traefik")
        with self.assertRaisesRegex(Fail, r"the namespace myproj is not myproj's \(managed-by: Helm\): left alone"):
            t.front(manifests="kind: Namespace\n")
        self.assertFalse(list(self.host.state.glob("applied.*")))
        (self.host.root / "etc/myproj").mkdir(parents=True)
        (self.host.root / "etc/myproj/tenant.env").write_text("front=traefik\nnamespace=myproj\n")
        t.remove()
        self.assertIn("the namespace myproj: not there, or not myproj's: left alone", self.lines)
        self.assertNotIn("delete", " ".join(self.host.calls("kubectl")))

    def test_the_hosts_certificate_files_make_the_namespaces_secret(self):
        t = self.t("traefik", tls_cert="/etc/ssl/app/cert.pem", tls_key="/etc/ssl/app/key.pem")
        t.front(manifests="kind: Namespace\n")
        secret = (self.host.state / "applied.1").read_text()
        self.assertIn("kind: Secret", secret)
        self.assertIn("app.kubernetes.io/managed-by=proj-cloud app.kubernetes.io/part-of=myproj", secret)
        create = next(c for c in self.host.calls("kubectl") if "create secret tls" in c)
        self.assertIn(f"myproj-tls --cert={self.host.root}/etc/ssl/app/cert.pem --key={self.host.root}/etc/ssl/app/"
                      "key.pem", create)

    # ---- packages, files, units, remove ----

    def test_packages_are_installed_only_when_that_upgrades_nothing(self):
        self.host.over["FAKE_APT_SIM"] = "Inst libstdc++6 [12.3.0-1] (14.2.0-4 Ubuntu:24.04/noble-updates)\\nInst enginepkg (16)"
        with self.assertRaisesRegex(Fail, "would upgrade libstdc\\+\\+6 on this host"):
            self.t().prepare()
        self.assertNotIn("enginepkg", (self.host.state / "installed").read_text())
        self.assertFalse(any("install -yq" in c for c in self.host.calls("apt-get")))
        del self.host.over["FAKE_APT_SIM"]
        self.t().prepare()
        self.assertIn("packages: installed enginepkg", self.lines)
        r = self.record()
        self.assertEqual((r["packages"], r["user"]), ("enginepkg", "present"))
        self.assertEqual(r["dirs"].split(), sorted(conf().dirs))
        for d, m in (("var/lib/myproj", 0o700), ("etc/myproj", 0o750), ("var/backups/myproj", 0o700), ("opt/myproj", 0o755)):
            self.assertEqual((self.host.root / d).stat().st_mode & 0o777, m, d)
        self.host.log.unlink()
        self.t().prepare()
        self.assertIn("packages: enginepkg there", self.lines)
        self.assertEqual(self.host.calls("apt-get"), [])

    def test_remove_purges_what_it_installed_unless_that_takes_more(self):
        self.t().prepare()
        self.host.over["FAKE_PURGE_EXTRA"] = "libfoo1"
        self.t().remove()
        self.assertIn("kept: purging them would also remove libfoo1", self.lines)
        self.assertIn("enginepkg", (self.host.state / "installed").read_text())
        del self.host.over["FAKE_PURGE_EXTRA"]
        (self.host.state / "installed").write_text("python3\ncurl\n")
        self.t().prepare()
        self.assertIn("apt-get -o APT::Keep-Downloaded-Packages=false -o DPkg::Lock::Timeout=600 install -yq "
                      "--no-install-recommends enginepkg", self.host.calls("apt-get"))
        # the host's own apt holds the lock: remove fails and keeps the record with the packages, the next one purges
        self.host.over["FAKE_PURGE_FAILS"] = "1"
        with self.assertRaisesRegex(Fail, "apt-get purge enginepkg failed: E: Could not get lock .*the record is kept"):
            self.t().remove()
        self.assertEqual(self.record()["packages"], "enginepkg")
        self.assertIn("enginepkg", (self.host.state / "installed").read_text())
        del self.host.over["FAKE_PURGE_FAILS"]
        self.t().remove()
        self.assertNotIn("enginepkg", (self.host.state / "installed").read_text())
        self.assertIn("python3", (self.host.state / "installed").read_text())
        self.assertIn("apt-get -o DPkg::Lock::Timeout=600 purge -yq enginepkg", self.host.calls("apt-get"))
        self.assertEqual(self.t().leftovers(), [])

    def test_install_writes_the_tenants_files_records_them_and_starts_its_unit(self):
        t = self.t()
        t.prepare()
        t.install({"/etc/myproj.env": (0o644, "MYPROJ_ENV=test\n"), "/etc/myproj.secrets": (0o600, f"KEY={SECRET}\n"),
                   "/etc/systemd/system/myproj-server.service": (0o644, "[Service]\nExecStart=/x\n"),
                   "/etc/systemd/system/myproj.slice": (0o644, t.slice_unit()),
                   "/etc/systemd/system/myproj-server.service.d/tenant.conf": (0o644, t.dropin("myproj-server")),
                   "/opt/myproj/app/main.py": (0o644, "print(1)\n")}, start=["myproj-server.service"])
        self.assertEqual(self.host.read("/etc/myproj.env"), "MYPROJ_ENV=test\n")
        self.assertEqual((self.host.root / "etc/myproj.secrets").stat().st_mode & 0o777, 0o600)
        self.assertIn("Slice=myproj.slice", self.host.read("/etc/systemd/system/myproj-server.service.d/tenant.conf"))
        self.assertEqual(sorted(self.record()["files"].split()),
                         ["/etc/myproj.env", "/etc/myproj.secrets", "/etc/systemd/system/myproj-server.service",
                          "/etc/systemd/system/myproj-server.service.d/tenant.conf", "/etc/systemd/system/myproj.slice"])
        calls = self.host.calls("systemctl")
        self.assertLess(calls.index("systemctl daemon-reload"), calls.index("systemctl enable myproj-server.service"))
        self.assertLess(calls.index("systemctl enable myproj-server.service"),
                        calls.index("systemctl restart myproj-server.service"))
        self.assertNotIn(SECRET, self.host.log.read_text())
        self.assertIn("install: 6 files; myproj-server.service restarted", self.lines)
        t.remove()
        units = self.host.root / "etc/systemd/system"
        self.assertEqual(sorted(str(p.relative_to(units)) for p in units.rglob("*") if not p.is_dir()), [])
        for p in ("/etc/myproj.env", "/etc/myproj.secrets", "/opt/myproj", "/etc/myproj", "/var/lib/myproj"):
            self.assertFalse(self.host.exists(p), p)
        self.assertIn("systemctl disable --now myproj-job.timer", self.host.calls("systemctl"))

    def test_install_writes_nothing_that_is_not_the_tenants(self):
        t = self.t()
        for path in ("/etc/caddy/Caddyfile", "/etc/systemd/system/other.service", "/opt/myproj/../x",
                     "/etc/systemd/system/sshd.service.d/tenant.conf", "/etc/myprojX.env"):
            with self.assertRaisesRegex(Fail, f"{re.escape(path)}: not myproj's to write"):
                t.install({path: (0o644, "x\n"), "/opt/myproj/ok": (0o644, "ok\n")})
            self.assertFalse(self.host.exists("/opt/myproj/ok"))
        # the host checks the same: a tar that names another's file writes nothing
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for name in ("opt/myproj/ok", "etc/caddy/Caddyfile"):
                ti = tarfile.TarInfo(name)
                ti.size = 3
                tf.addfile(ti, io.BytesIO(b"x\n\n"[:3]))
        t.owns = lambda path: True
        with self.assertRaisesRegex(Fail, "/etc/caddy/Caddyfile is not myproj's to write"):
            t.install(buf.getvalue())
        self.assertFalse(self.host.exists("/opt/myproj/ok"))

    def test_leftovers_name_what_is_still_there(self):
        (self.host.root / "opt/myproj").mkdir(parents=True)
        (self.host.root / "etc").mkdir(exist_ok=True)
        (self.host.root / "etc/myproj.env").write_text("x\n")
        self.assertEqual(self.t().leftovers(), ["/opt/myproj", "/etc/myproj.env"])
        wants = self.host.root / "etc/systemd/system/timers.target.wants"
        wants.mkdir(parents=True)
        (wants / "myproj-job.timer").symlink_to("/etc/systemd/system/myproj-job.timer")
        self.assertIn("/etc/systemd/system/timers.target.wants/myproj-job.timer", self.t().leftovers())
        stamps = self.host.root / "var/lib/systemd/timers"
        stamps.mkdir(parents=True)
        (stamps / "stamp-myproj-job.timer").touch()
        (stamps / "stamp-apt-daily.timer").touch()  # the host's
        self.assertIn("/var/lib/systemd/timers/stamp-myproj-job.timer", self.t().leftovers())
        self.t().remove()
        self.assertEqual(self.t().leftovers(), [])
        self.assertEqual([p.name for p in stamps.iterdir()], ["stamp-apt-daily.timer"])

    def test_nothing_there_nothing_removed(self):
        self.t().remove()
        self.assertEqual(self.lines, ["nothing of myproj here"])
        self.assertEqual(self.host.calls("systemctl"), [])

    def test_a_record_that_says_the_shared_transfer_directory_was_made_takes_it_away(self):
        (self.host.root / "var/lib/tcloud/xfer").mkdir(parents=True)
        local = self.tmp / "local"
        local.mkdir()
        (local / "tenant-t.json").write_text('{"host": "ins-host0001", "xfer_dir": "made"}\n')
        t = self.t()
        t.install({"/opt/myproj/x": (0o644, "x\n")})
        # the FakeHost runs the plain command here: /var/lib/tcloud there is this machine's; a stand-in root instead
        self.host.run = self.rooted(self.host.run)
        t.remove()
        self.assertFalse(self.host.exists("/var/lib/tcloud"))
        self.assertFalse((local / "tenant-t.json").exists())

    def rooted(self, run):
        root = self.host.root

        def go(script, args=(), **kw):
            return run(script.replace("/var/lib/tcloud", f"{root}/var/lib/tcloud"), args, **kw)
        return go

    def test_check_remembers_the_first_deploy_here_once(self):
        self.caddyfile(self.HOST)
        p = self.t().check()
        self.assertEqual((p.listen, p.first), ("127.0.0.1", True))
        rec = (self.tmp / "local" / "tenant-t.json")
        self.assertIn('"xfer_dir": "/etc/myproj/xfer"', rec.read_text())
        self.assertEqual(oct(rec.stat().st_mode & 0o777), "0o600")
        text = rec.read_text()
        self.t().check()
        self.assertEqual(rec.read_text(), text)

    # ---- backup ----

    @unittest.skipUnless(hasattr(sqlite3.Connection, "serialize"), "sqlite3 serialize")
    def test_a_backup_takes_the_data_directories_databases_whole_and_checks_them(self):
        data = self.host.root / "var/lib/myproj"
        data.mkdir(parents=True)
        con = sqlite3.connect(data / "app.db")
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t (k TEXT)")
        con.executemany("INSERT INTO t VALUES (?)", [(f"row{i}",) for i in range(50)])
        con.commit()  # still open: its WAL holds the rows
        (data / "notes.txt").write_text("plain\n")
        (self.host.root / "etc/myproj").mkdir(parents=True)
        (self.host.root / "etc/myproj/secret.env").write_text("not data\n")
        path = self.t().backup(self.tmp / "backups")
        con.close()
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        with tarfile.open(path) as t:
            names = sorted(n.removeprefix("./") for n in t.getnames() if t.getmember(n).isfile())
            self.assertEqual(names, ["BACKUP.sha256", "var/lib/myproj/app.db", "var/lib/myproj/notes.txt"])
            t.extract("./var/lib/myproj/app.db", self.tmp / "x", filter="data")
        db = sqlite3.connect(self.tmp / "x/var/lib/myproj/app.db")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT count(*) FROM t").fetchone()[0], 50)
        self.assertIn("2 files", self.lines[-1])


class TATTest(unittest.TestCase):
    """The same through kario_tcloud.remote and the fake tccli: TAT runs each command here with bash, as the host
    would; plain for facts and remove, sealed (kario_tcloud.xfer, the tenant's own directory) for the rest."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.host = FakeHost(self.tmp)
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(self.host.env())
        self.cos = FakeCOS()
        os.environ["TCLOUD_COS_ENDPOINT"] = self.cos.start()
        self.addCleanup(self.cos.server_close)
        self.addCleanup(self.cos.shutdown)
        os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1"
        self.node = Node(self.tmp)
        for tool in self.host.bin.iterdir():  # the sealed transfer's side puts its own PATH first
            self.node.tool(tool.name, tool.read_text().removeprefix("#!/bin/bash\n"))
        self.cloud = FakeTencent(self.node)
        (self.host.root / "etc/caddy").mkdir(parents=True)
        (self.host.root / "etc/caddy/Caddyfile").write_text(HostTest.HOST)

    def test_a_deploy_and_its_removal_through_tat(self):
        c = conf()
        r = Remote(transport="tat", instance="ins-host0001", region="ap-guangzhou", xfer_bucket="proj-xfer",
                   xfer_keys=str(self.tmp / "keys"), run=self.cloud, sleep=no_sleep, xfer_dir=c.xfer_dir)
        lines = []
        t = Tenant(c, r, "proj-cloud", self.tmp / "local", out=lines.append, err=io.StringIO())
        p = t.check()
        self.assertEqual(p.listen, "127.0.0.1")
        self.assertNotIn("TCLOUD-XFER", self.cloud.contents[0])  # facts: plain
        t.prepare()
        t.install({"/etc/myproj.secrets": (0o600, f"KEY={SECRET}\n")}, start=["myproj-server.service"])
        self.assertIn("D=${TCLOUD_XFER_DIR:-/etc/myproj/xfer}", self.cloud.contents[-1])
        t.front(site=HostTest.SITE)
        self.assertEqual(self.host.read("/etc/myproj.secrets"), f"KEY={SECRET}\n")
        seen = "\n".join(self.cloud.contents) + "\n".join(o.decode(errors="replace") for o in self.cloud.outputs)
        self.assertNotIn(SECRET, seen)
        self.assertNotIn(base64.b64encode(f"KEY={SECRET}".encode()).decode()[:16], seen)
        n = len(self.cloud.contents)
        t.remove()
        self.assertTrue(all("TCLOUD-XFER" not in x for x in self.cloud.contents[n:]))  # remove: plain
        self.assertEqual(self.host.read("/etc/caddy/Caddyfile"), HostTest.HOST)
        self.assertEqual(t.leftovers(), [])
        self.assertEqual(self.cos.objects, {})
        self.assertLess(max(len(x) for x in self.cloud.contents), 48 * 1024)

    def test_the_command_line(self):
        f = self.tmp / "infra.toml"
        f.write_text('[tencent]\nregion = "ap-guangzhou"\n[service]\nname = "myproj"\nunit = "myproj-server"\n'
                     'port = 18080\n[envs.t.host]\nmode = "tenant"\nfront = "caddy"\ninstance = "ins-host0001"\n'
                     'name = "app.example.org"\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLOUD_")}

        def cli(*args, stdin=b""):
            out = io.BytesIO()
            code = tenant.main(["--settings", str(f), "--local", str(self.tmp / "local"), "--env", "t",
                                "--tag", "proj-cloud", *args], environ=dict(env, CLOUD_TRANSPORT="tat"),
                               stdin=io.BytesIO(stdin), stdout=out, run=self.cloud, sleep=no_sleep)
            return code, out.getvalue().decode()
        self.assertEqual(cli("mode"), (0, "tenant\n"))
        self.assertEqual(tenant.main(["--settings", str(f), "--env", "test", "mode"], environ=env,
                                     stdout=io.BytesIO()), 0)
        code, out = cli("env")
        self.assertIn("CLOUD_XFER_DIR=/etc/myproj/xfer", out)
        code, out = cli("check")
        self.assertEqual(code, 0, out)
        self.assertIn("TENANT_LISTEN=127.0.0.1 TENANT_PROXIES=127.0.0.1 TENANT_ISSUER='' TENANT_FIRST=1", out)
        self.assertIn("[Slice]", cli("slice")[1])
        self.assertIn("Slice=myproj.slice", cli("dropin", "myproj-server")[1])
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            ti = tarfile.TarInfo("opt/myproj/hello")
            ti.size = 3
            tf.addfile(ti, io.BytesIO(b"hi\n"))
        self.assertEqual(cli("install", stdin=buf.getvalue())[0], 0)
        self.assertEqual(self.host.read("/opt/myproj/hello"), "hi\n")
        self.assertEqual(cli("front", stdin=HostTest.SITE.encode())[0], 0)
        self.assertEqual(cli("leftovers")[0], 1)
        self.assertEqual(cli("remove")[0], 0)
        self.assertEqual(cli("leftovers"), (0, "none\n"))


if __name__ == "__main__":
    unittest.main()

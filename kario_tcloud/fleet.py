"""A project's servers across its environments and regions. The settings name the environments (kario_tcloud.settings:
the shared tables and an [envs.<name>] table over them for each), each with its own region, zone and instance type;
every instance the project makes carries its tag, KEY=<env>. Fleet asks each region the environments name (and, when
asked, every region the account has) for the instances carrying the key, whatever their environment, so that a
server made on another machine, or left by an environment no longer in the settings, is found as well. Questions
only: DescribeRegions, DescribeInstances, InquiryPriceRunInstances."""

import time
from dataclasses import dataclass, field

from . import settings
from .costs import instance_hour
from .cvm import CVM, VM


@dataclass
class Server:
    env: str  # the tag's value: the environment it serves
    region: str
    vm: VM
    item: dict = field(default_factory=dict, repr=False)  # DescribeInstances' item, which its price is asked with


class Fleet:
    """cfg: the project's settings, environments and all (settings.load without an environment); section: the table
    of the cloud's settings (a CVM's: region, zone, instance_type, ...)."""

    def __init__(self, cfg, run, tag, description="", sleep=time.sleep, section="tencent"):
        self.cfg, self.run, self.tag, self.description, self.sleep = cfg, run, tag, description, sleep
        self.section = section

    def envs(self):
        """The environments the settings have a table for, sorted."""
        return settings.envs(self.cfg)

    def settings(self, env=None):
        """env's settings (settings.env); the shared ones for None."""
        return settings.env(self.cfg, env)

    def cvm(self, env=None, region=None):
        """A CVM of env's settings (the shared ones for None), in region when given. An environment that is a tenant
        on another project's host ([host] mode = "tenant", kario_tcloud.tenant) gets one that makes, stops, starts and
        destroys nothing."""
        s = self.settings(env)
        c, host = s[self.section], s.get("host") or {}
        tenant = (f"{env or 'the shared settings'} is a tenant on {host.get('instance') or host.get('address') or '?'}"
                  if host.get("mode") == "tenant" else "")
        return CVM(dict(c, region=region) if region else c, self.run, self.tag, self.description, sleep=self.sleep,
                   tenant=tenant)

    def regions(self, everywhere=False):
        """The regions of the shared settings and of every environment; everywhere: and every region the account
        may run CVM in (DescribeRegions, which leaves out a region that sells the account no new instance; the
        settings' regions are asked all the same)."""
        found = {self.settings(e)[self.section]["region"] for e in [None, *self.envs()]}
        if everywhere:
            r = self.cvm().call("cvm", "DescribeRegions")
            found |= {x["Region"] for x in r.get("RegionSet") or [] if x.get("RegionState", "AVAILABLE") == "AVAILABLE"}
        return sorted(found)

    def servers(self, regions=None):
        """[Server] of every instance carrying the tag's key in regions (self.regions() when None), gone ones too
        (their state says so)."""
        out = []
        for region in regions or self.regions():
            c, offset = self.cvm(region=region), 0
            while True:
                r = c.call("cvm", "DescribeInstances", Filters=[{"Name": "tag-key", "Values": [self.tag]}],
                           Offset=offset, Limit=100)
                items = r.get("InstanceSet") or []
                for i in items:
                    vm = CVM.vm(i)
                    out.append(Server(vm.tags.get(self.tag, ""), region, vm, i))
                offset += len(items)
                if not items or offset >= (r.get("TotalCount") or 0):
                    break
        return out

    def find(self, env, regions=None):
        """The servers of env in regions (every region of the settings when None)."""
        return [s for s in self.servers(regions) if s.env == env]

    def hourly(self, server):
        """CNY an hour of an instance like server's, with its system disk (InquiryPriceRunInstances); a spot one at
        most its environment's spot_max_price; None when not quoted."""
        env = server.env if server.env in self.envs() else None
        spot = self.settings(env)[self.section].get("spot_max_price")
        return instance_hour(self.cvm(region=server.region).call, server.item, spot)

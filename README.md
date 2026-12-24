# kario-tcloud

Tencent Cloud operations for a project's deployment tools, in Python: the instances an environment runs on, their DNS
records, COS buckets and keys for them, commands on an instance over SSH or through TAT (one setting chooses) with
sealed transfers, the check of a backup archive before anything is deleted, the proof that nothing of an environment
still bills, what things cost, and the settings and logs around them; for one server or several, each environment in
its own region, and a project's service as a tenant on a host another project runs, by configuration. Apache-2.0
([LICENSE](LICENSE)); the design: [docs/design.md](docs/design.md).

It is a library, not a tool: a project keeps its own command line, settings, guards and deployment (what runs on the
instance, how it is backed up), and calls kario-tcloud for what any project on Tencent Cloud would do the same
way. Its Python package is `kario_tcloud`.

- **Dependencies**: Python 3.11 or newer (standard library only) and Tencent's CLI, `tccli`, which makes every API
  call with its own credentials (`tccli configure`, or its environment, a proxy's `HTTPS_PROXY` too); kario-tcloud
  never reads them. COS goes through its XML API with a temporary STS key. The sealed transfer needs `openssl` here and
  `bash`, `openssl`, `curl`, `base64` and `sha256sum` on the instance (the cloud's Linux images have them); the SSH
  path, `ssh` here and `bash` and `sudo` there.
- **Money**: instances billed by the hour (pay-as-you-go) or spot are made, stopped, started and destroyed; a prepaid
  one is only read (expiry, renewal, a refund's quote, the balance): `create` refuses to buy one, `stop` and
  `destroy` refuse to touch one. `destroy` takes only an instance carrying the environment's tag (or one the caller
  says it owns, e.g. adopted). A project that buys prepaid instances does it in its own code, with its own guards.
- **Tests**: `make test` (stdlib, `bash`, `openssl`, `curl`, `git`): a fake `tccli` in memory, a COS stand-in that
  checks COS's signatures, TAT's commands run here as an instance would, the SSH path against an `sshd` started as
  this user on 127.0.0.1 (skipped without `/usr/sbin/sshd`), `tenant.sh` on a stand-in host (a directory for /,
  stand-ins for systemctl, caddy, kubectl, apt-get and the rest), `vendor.py` into throwaway projects, `vendored
  --latest` with `git ls-remote` stubbed or on a local repository; no account and no network needed.
  `tests/test_neutral.py` keeps any project's names out of this repository.

## Using it

kario-tcloud is copied into a project and pinned, not installed: `python3 vendor.py --url URL DEST` (from a checkout
of this repository without local changes) puts the package, with its LICENSE, into `DEST/kario_tcloud` and writes
`DEST/kario-tcloud.lock` with the repository's URL, the commit, the version and the SHA-256 of the files. The
project's scripts beside it `import kario_tcloud`; its tests run `python3 -m kario_tcloud.vendored` there, which
fails when the copy is not what the lock says (a change goes into kario-tcloud, then `vendor.py` again). A copy needs
no network, no second checkout and no package index: it goes wherever the project's tree goes (a CI runner, a build
machine, a public repository).

Every project at once: `make update-projects PROJECTS="DIR ..."` (`python3 vendor.py --projects DIR...`) copies this
commit again wherever a `kario-tcloud.lock` is in each project's tree (git's files, tracked or not) and lists, project
by project, what changed (`A`, `M`, `D`, the lock); it commits nothing there, and a copy that is not what its lock
says (changed in the project) is left as it is unless `--force`. Whether a copy is still the latest:
`python3 -m kario_tcloud.vendored --latest [LOCK]` asks the lock's URL for its main (`git ls-remote`, no password
prompt) and prints one line: the latest; a warning when main is another commit (kario-tcloud's history is one commit
amended in place, so that is a newer kario-tcloud, or this one not pushed yet); or that it could not ask (offline). It
exits 0 whatever it found, so that a project's `test-cloud` can print it; `--strict` exits 1 on the warning, for CI.

Every class takes `run`, the function that runs a `tccli` command line and returns its JSON
(`kario_tcloud.run_cli`); a project's tests pass a fake cloud there. A failure is `kario_tcloud.Fail`, its text saying
what and why.

```python
import time
import kario_tcloud
from kario_tcloud import settings, cvm, dnspod, zero
from kario_tcloud.audit import Log

cfg = settings.load("deploy/infra.toml", "deploy/local")            # local/infra.toml over it, table by table
c = cvm.CVM(cfg["tencent"], kario_tcloud.run_cli, tag="myproj-cloud", description="myproj's servers")
sg = c.firewall("myproj", [80, 443])
vid = c.create(c.spec("myproj-test", "test", sg, user_data_b64))   # spot=True: SPOTPAID at spot_max_price
vm = c.wait_running(vid)
dnspod.DNSPod(kario_tcloud.run_cli).set_a("example.org", "www", vm.ip, 600)
...
c.destroy(c.get(vid), "test")                                      # refuses a prepaid or untagged instance
Log("deploy/local/destroyed.log", by=False).write(env="test", id=vid, ip=vm.ip, disks=vm.disks)
left, lines = zero.check(c, "test", {vid}, {vm.ip}, set(vm.disks), time.sleep, dns=..., domain="example.org")
```

### Several servers: an environment each, in its own region

The settings keep the tables every environment shares and an `[envs.<name>]` table for each environment over them,
with its own region, zone, instance type, DNS names, ports and buckets (bucket names are the account's across
regions, so each region's buckets need names of their own). `settings.env(cfg, name)` (or `load(..., env_name=name)`)
is one environment's settings, `settings.envs(cfg)` the environments; `fleet.Fleet` finds the project's servers in
every region by the tag's key, prices them, and gives each environment its `CVM`; `zero.across` is the zero check of
every environment in its region at once, with those meant to run kept, and finds the project's instances that no
environment accounts for.

```toml
[tencent]                       # shared: an environment without its own value takes these
region = "ap-guangzhou"
zone = "ap-guangzhou-6"
instance_type = "SA2.MEDIUM2"
# image, disk_type, disk_gb, bandwidth_mbps ...

[envs.eu.tencent]
region = "eu-frankfurt"
zone = "eu-frankfurt-1"
instance_type = "SA9.MEDIUM2"

[envs.eu.dns]
names = ["eu-api"]
```

```python
from kario_tcloud import fleet, settings, zero

cfg = settings.load("deploy/infra.toml", "deploy/local")           # every environment's
f = fleet.Fleet(cfg, kario_tcloud.run_cli, tag="myproj-cloud")
eu = f.cvm("eu")                                                   # eu's settings, in eu-frankfurt
for s in f.servers(f.regions(everywhere=True)):                    # every region the account has
    print(s.env, s.region, s.vm.id, s.vm.state, s.vm.ip, f.hourly(s))
left, lines = zero.across(f, {"test": dict(ids=..., ips=..., disks=..., buckets=..., count=...)}, keep={"eu"},
                          everywhere=True)                         # [(env, kind, text)], [(env, line)]
```

### Commands on the instance: SSH or TAT

`remote` runs a script as root on the VM over SSH or through TAT, as `CLOUD_TRANSPORT` says: `ssh`, `tat` or `auto`
(the default: SSH where it answers, else TAT). Every project reads the same settings from the environment:
`CLOUD_TRANSPORT`, `CLOUD_HOST` (user@address or an ssh config Host), `CLOUD_SSH_KEY`, `CLOUD_SSH_OPTS`,
`CLOUD_INSTANCE`, `CLOUD_REGION`; `CLOUD_XFER_BUCKET` (and `CLOUD_XFER_KEYS`) seals TAT's stdin and stdout through
`xfer`, whose key on the instance is in `CLOUD_XFER_DIR` (`/var/lib/tcloud/xfer` by default; a tenant's is its own).
Flags (`--transport`, `--host`, `--ssh-key`, `--ssh-opts`, `--instance`, `--region`, `--xfer-bucket`, `--xfer-keys`,
`--xfer-dir`) override them. A project keeps its default in its own settings (`transport = "tat"`) and exports
`CLOUD_TRANSPORT=${CLOUD_TRANSPORT:-tat}` to its scripts. With `CLOUD_ENV` and `CLOUD_TAG` (the project's tag key;
`--env`, `--tag`), the VM is the environment's: the one instance tagged `CLOUD_TAG=CLOUD_ENV` in `CLOUD_REGIONS`
(comma-separated; else `CLOUD_REGION`) gives `CLOUD_INSTANCE` and `CLOUD_REGION`, a given `CLOUD_INSTANCE` must be
it, and a `CLOUD_HOST` at another address (left from another server) is refused; `which` prints it.

```sh
export PYTHONPATH=deploy   # where the copy is
t=$(python3 -m kario_tcloud.remote choose) && export CLOUD_TRANSPORT=$t   # ssh or tat, decided once
python3 -m kario_tcloud.remote run -- 'systemctl is-active "$1"' myproj   # its exit code
CLOUD_ENV=eu CLOUD_TAG=myproj-cloud CLOUD_REGIONS=eu-frankfurt python3 -m kario_tcloud.remote which   # ins-... eu-frankfurt 203.0.113.7
tar -cz site | python3 -m kario_tcloud.remote run --stdin --timeout 600 -- 'tar -xz -C /srv'
eval "tunnel=($(python3 -m kario_tcloud.remote ssh-command -- -L 8080:127.0.0.1:80))" &&   # SSH only
	"${tunnel[@]}" 'sleep 3600'
```

```python
from kario_tcloud.remote import Remote

r = Remote.from_env(transport="auto")          # the environment's settings, the arguments over them
code = r.run('cat > "$1"', ["/etc/myproj.env"], stdin=open("myproj.env", "rb"), timeout=120)
```

Over SSH stdin, stdout and stderr stream as they are; over TAT stdout and stderr come back together, at most their
last 24 KB, when the script ends, and TAT's records keep the command and a plain stdin: a secret goes over SSH or
sealed (`CLOUD_XFER_BUCKET`). The exit code is the script's, 124 for a timeout, 255 when it could not run.

### A tenant on another project's host

An environment may have no VM of its own and run instead on a host another project keeps, beside that project's
services: a **tenant** there. It is configuration, not code: `[host]` says whose host it is and `[service]` what the
project runs (the settings' `[envs.<name>]` over the shared tables, as everywhere):

```toml
[service]                       # what the project runs, in any mode
name = "myproj"                 # the tenant's name: myproj.slice, /etc/myproj, /opt/myproj, /srv/myproj, /var/lib/myproj,
                                # /var/backups/myproj (dirs = [...] instead), its record /etc/myproj/tenant.env
unit = "myproj-server"          # the systemd service the front reaches
units = ["myproj-job.service", "myproj-job.timer"]   # its other units: in the slice too, taken away with it
user = "myproj"                 # the user it runs as (default: name): made when missing, removed when made
port = 18080                    # where the unit listens on the host: 127.0.0.1 (Caddy) or the node's pod address (Traefik)
health = "/health"              # its health path
memory_max = "300M"             # the unit's own cap, within the slice's ("" none)
python = "3.11"                 # the oldest python3 it runs on ("" no check)
packages = ["sqlite3"]          # Debian packages it needs: installed only when that upgrades nothing of the host's
env_files = ["/etc/myproj.env", "/etc/myproj.secrets"]   # its settings outside its directories
data = ["/var/lib/myproj"]      # what a backup takes

[envs.shared.host]
mode = "tenant"                 # "own" (the default): a VM of the project's
front = "caddy"                 # the host's front on 80/443: "caddy", or "traefik" (k3s)
instance = "ins-..."            # the host (TAT), in region ([tencent] region when empty); or address = "user@host" (SSH)
name = "app.example.org"        # the site's name (or a list): the host's DNS points it there, nothing made or deleted
memory_max = "384M"             # the slice: everything of the tenant's within it
cpu_quota = "100%"              # of one core
cpu_weight = 50                 # against the host's other services under contention (systemd's default: 100)
tasks_max = 256
min_available_mb = 1024         # the first deploy refuses when the host would keep less besides memory_max
# traefik: namespace (default: [service] name), tls_issuer (a ClusterIssuer; default the one ready for Let's
# Encrypt's production directory), or tls_cert and tls_key (the host's files); caddy: caddyfile
# ("/etc/caddy/Caddyfile"), sites (the import added when it has none, "/etc/caddy/sites/*.caddy"); xfer_dir (the
# sealed transfer's directory there, default /etc/<name>/xfer)
```

`kario_tcloud.tenant` does the rest on the host, through `remote` (`tenant.sh` beside it, sent with each call):

- **read only first** (`facts`, `check`): the front runs (Caddy active with its Caddyfile; k3s with one node, its
  Traefik IngressClass, the node's pod network address up), the names are in nobody else's site or Ingress, the
  namespace is nobody else's, the port is free (or the tenant's own unit's), Python is new enough, nothing of the
  tenant's is there without its record, and on a first deploy the host keeps `min_available_mb` besides the slice;
  otherwise it stops and nothing changes;
- `prepare`: the packages (simulated first with `apt-get -s`: an upgrade of anything installed refuses; apt waits for
  the host's own and keeps no `.deb`), the user, the directories; `venv`: a Python venv with pip, pip from its pinned
  wheel where Python has no ensurepip (no pip cache in root's home);
- `install`: the project's files (env files, units, its own slice and drop-ins from `slice_unit()` and `dropin()`,
  code under its directories), each checked to be the tenant's, recorded, units restarted;
- `front`: a Caddy site file in the directory the host's Caddyfile imports (the import added when it has none, shared
  by every tenant, the last to leave takes it out), validated with the host's whole config, reloaded (never
  restarted), everything put back when Caddy refuses it; or, for k3s, the tenant's namespace (labelled with the
  project's tag) with a selector-less Service whose EndpointSlice is the unit on the node, Middlewares, the HTTPS and
  the redirecting HTTP Ingress, TLS from the host's issuer or its certificate files (`manifests()`);
- `health`, `status` (the slice's memory and CPU, the host's), `backup` (the `data` directories only, an SQLite
  database as its sqlite3 backs it up, checked file by file here);
- `remove`: by the host's record, the units (and a timer's stamp), the slice, the site or namespace, the packages
  (a failed purge keeps the record for the next `remove`), the files, the directories, the user it made, then asked
  again: anything left fails it (`leftovers`). The host, its front and DNS stay. A project's own tools keep their
  caches and temporary files in its directories (root's home and `/tmp` are the host's).

A tenant's CVM (`fleet.Fleet.cvm`) makes, stops, starts and destroys nothing, and `tenant.refuse(config, what)` stops
a project's own VM commands for it.

```python
from kario_tcloud import settings, tenant
from kario_tcloud.remote import Remote

c = tenant.config(settings.load("deploy/infra.toml", "deploy/local", env_name="shared"), "shared")
tenant.refuse(c, "it makes no VM there")                  # Fail: a tenant's host is another project's
t = tenant.Tenant(c, Remote.from_env(xfer_dir=c.xfer_dir, instance=c.instance, region=c.host_region),
                  tag="myproj-cloud", local="deploy/local")
p = t.check()                                             # Placement: listen, proxies, issuer, first
t.prepare()
t.install({"/etc/myproj.env": (0o644, "PORT=18080\n"), "/etc/systemd/system/myproj.slice": (0o644, t.slice_unit()),
           "/etc/systemd/system/myproj-server.service": (0o644, open("deploy/myproj-server.service").read()),
           "/etc/systemd/system/myproj-server.service.d/tenant.conf": (0o644, t.dropin("myproj-server", p.listen))},
          start=["myproj-server.service"])
t.front(p, site="app.example.org {\n\treverse_proxy 127.0.0.1:18080\n}\n")   # Traefik: t.front(p)
t.health(p.listen)
...
t.remove()                                                # fails while anything of it is left
```

A project's shell scripts take the command line: `python3 -m kario_tcloud.tenant --settings FILE --local DIR --env
NAME --tag TAG COMMAND` (`mode`, `env`, `plan`, `facts`, `check`, `prepare`, `venv`, `slice`, `dropin`, `manifests`,
`install` with a tar of files on stdin, `front`, `health`, `status`, `backup`, `remove`, `leftovers`).

## The make targets of a project that uses kario-tcloud

One command for every need, plus bundled commands that do the whole thing in one go; the bundles end in `-auto`.
A project that deploys with kario-tcloud names its deployment targets this way, each with this meaning; `make help`
lists them in this order (the single steps, then pause and resume, then the two bundles, then local-backup and
local-restore) with these lines. A target that does not apply to a project is there too: it says why and exits 0.
The project's other cloud targets are `cloud-<thing>`.

| Target | Meaning |
|---|---|
| `cloud-plan` | what `cloud-up` would make, checked by the cloud (dry run), and its price |
| `cloud-up` | the machine only: the VM, its firewall and DNS records; one already there is kept (a paused one resumed) |
| `cloud-deploy` | this checkout's service onto the machine, then its health |
| `cloud-restore` | a backup into the service: `BACKUP=...`, or the newest; with none, called from a bundle, it says so and exits 0 |
| `cloud-test` | the running service tested from outside |
| `cloud-status` | what runs on the machine: the services, their health, memory, disk |
| `cloud-vm` | the VM itself: its state, how long it has run, its DNS records |
| `cloud-logs` | the service's journal |
| `cloud-ssh` | a shell on the VM over SSH |
| `cloud-backup` | a backup of the service's data, now, verified |
| `cloud-down` | destroys the VM and its DNS records (data buckets stay); refused without a verified backup of that VM from the last hour (`FORCE=1`: without) |
| `cloud-zero` | asked of the cloud: nothing of `CLOUD_ENV` left that bills; what is kept on purpose is listed as kept |
| `cloud-costs` | what runs and what it costs |
| `cloud-kario-tcloud` | kario-tcloud copied in at `KARIO_TCLOUD`'s commit and pinned in `kario-tcloud.lock` |
| `test-cloud` | `deploy/cloud`'s own tests, no cloud needed: a fake tccli, the kario-tcloud copy against its lock, shellcheck |
| `cloud-pause` | the VM powered off, its disks kept: only they bill (a spot VM cannot: refused) |
| `cloud-resume` | the VM powered on again: a new address, its DNS records follow |
| `cloud-up-auto` | `cloud-up`, `cloud-deploy`, `cloud-restore` (the newest backup, if any), `cloud-test` |
| `cloud-down-auto` | `cloud-backup` (verified), `cloud-down`, `cloud-zero` |
| `local-backup` | this machine's cloud state (`deploy/cloud/local/`: secrets, keys, the VM's state) in one encrypted file |
| `local-restore` | that file back, on this machine or another |

`cloud-up` makes the machine and nothing else; `cloud-down` destroys and nothing else, and refuses without a verified
backup of that VM from the last hour. The bundles chain the single steps; `cloud-up-auto` calls `cloud-restore` with
`AUTO=1`, so that a new environment without any backup is said and no error. A renamed target's old name still works:
it prints "<old> is now <new>", then runs the new one.

## The modules

| Module | What |
|---|---|
| `kario_tcloud` | `Fail`; `run_cli`, `run_plain` (a CLI's text: coscli, `tccli cos`), `tccli(run, local, service, action, params, region, by_file)` (a secret through a private file, never the command line) |
| `settings` | `load(file, local, env_name)` (TOML, the local file over it; one environment's), `env(cfg, name)` (its `[envs.<name>]` table over the shared ones), `envs(cfg)`, `merge`, `write_private` (whole or not at all, mode 600), `read_json`, `sha256` |
| `audit` | `Log(path, now, by=True)`: JSON lines with the time and user@host; `write(**fields)`, `read(days, **match)` |
| `cvm` | `CVM(cfg, run, tag, description, sleep, tenant)`: `find(env)`, `find_all`, `get`, `firewall`, `spec` (hourly or spot), `quote`, `dry_run`, `create`, `stop`, `start`, `destroy`, `protect`, `set_bandwidth`, `wait_running`, `wait_state`, `wait_gone`; prepaid read only: `quote_renew`, `refund`, `balance`; `VM` (its `zone` and `region`), `Quote`; `Lighthouse` (read only) |
| `fleet` | `Fleet(cfg, run, tag, description, sleep, section)`: a project's servers across environments and regions: `envs`, `settings(env)`, `cvm(env, region)` (a tenant's refuses to make or destroy), `regions(everywhere)` (the settings', or every region the account has), `servers(regions)` (every instance with the tag's key, its environment from the tag), `find(env)`, `hourly(server)`; `Server` |
| `dnspod` | `DNSPod(run)`: `records`, `set_a`, `set_record`, `delete`, `at`; `relative(fqdn, zone)`, `txt(value)` |
| `cam` | `CAM(run, local)`: `account`, `user`, `add_user`, `policy`, `create_policy`, `update_policy`, `attach`, `attached`, `keys`, `create_key`; `statements(document)` to compare policies |
| `cos` | `Buckets(run, local, region, name)`: a bucket's client by name (the APPID added), through an STS key for the buckets used so far; `COS`: `presign`, `exists`, `create(lifecycle)`, `set_lifecycle`, `lifecycle`, `put`, `get`, `delete` (a version by its id), `list`, `versioning`, `versions` (every version and delete marker), `uploads`, `abort`, `count`, `empty` (a versioned bucket's every version and marker too), `dump` (a tar, each object checked); `expire_rule(id, days)`, `sts_key` |
| `remote` | `Remote(transport, host, ssh_key, ssh_opts, instance, region, xfer_bucket, xfer_keys, run, ..., env, tag, regions, xfer_dir)`, `Remote.from_env`: `pick` (the environment's instance by its tag), `choose` (ssh or tat), `which`, `run` (a script as root, its exit code), `ssh_command` (ssh's command line for a tunnel), `command_line`, `login_user`; `settings`; `python3 -m kario_tcloud.remote choose \| which \| run [--timeout S] [--stdin] -- SCRIPT [ARG...] \| ssh-command [-- SSH-OPTION...]` |
| `tat` | `TAT(run, region)`: `invoke` (status, exit code, output), `task`, `agent_online`, `ready` (agent and cloud-init), `run` (stdin in chunks, checked); `python3 -m kario_tcloud.tat INSTANCE REGION SCRIPT [ARG...]` |
| `xfer` | `Xfer(tat, buckets, transfer, keys, node_dir, own_key)`: `run` (stdin and stdout of any size, sealed both ways; an object of the transfer bucket as stdin), `url`, `cos` (the transfer bucket, private, emptied by a one-day rule); `seal`, `unseal` |
| `archive` | a decrypted backup (gzipped tar) checked file by file against sha256sum's list or a directory: `python3 -m kario_tcloud.archive [--name N] [--want LIST \| --want-dir DIR]` |
| `zero` | `leftovers` and `check` (waits while something is still going away): instances by tag and by id, disks, snapshots, elastic IPs, load balancers, private images, DNS records, bucket objects (every version and delete marker a versioned bucket keeps) and unfinished uploads; `across(fleet, envs, keep, everywhere)`: every environment in its region, those meant to run kept, the project's instances no environment accounts for |
| `costs` | `disk_month`, `instance_hour` (spot too), `domain_renewal`, `cos_buckets` (coscli `ls`, `du`), `Bucket`, `parse_size`, `money`, `HOURS` |
| `tenant` | `config(cfg, env)` (`[host]` and `[service]`, checked), `mode`, `refuse`, `env_lines`, `plan_lines`; `Tenant(config, remote, tag, local)`: `facts`, `decide` and `check` (a `Placement`), `prepare`, `venv`, `slice_unit`, `dropin`, `manifests`, `install`, `front`, `health`, `status`, `backup`, `remove`, `leftovers`; `tenant.sh`, its host's side; `python3 -m kario_tcloud.tenant` |
| `vendored` | `python3 -m kario_tcloud.vendored [LOCK]`: the copy against its lock; `--latest [--strict] [LOCK]`: the lock's commit against its URL's main (`ls_remote`, `latest`) |

## Design

[docs/design.md](docs/design.md): why the standard library and tccli, why a project copies and pins kario-tcloud
instead of installing it, the modules, the money rules in the operations, several servers in several regions, how
`remote` chooses between SSH and TAT and its settings, sealing, tenants on another project's host, what each project
keeps, and the tests.

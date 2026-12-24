# kario-tcloud: design

kario-tcloud is what any project deploying onto Tencent Cloud does the same way: its instances, DNS records, buckets
and keys, commands on an instance, the proof that a backup is whole before anything is deleted and that nothing of an
environment still bills, and running as a tenant on a host another project keeps. A project keeps everything that is its own (below). This page says why it is built the way
it is; [README.md](../README.md) says how to use it.

## Standard library and tccli

kario-tcloud is Python 3.11 or newer with nothing but the standard library, and it calls Tencent's CLI, `tccli`, for
every API call: `tccli` is one more program the machine has, logged in once (`tccli configure`, or its environment),
so kario-tcloud never holds the account's key and needs nothing installed. It passes `tccli` parameters and reads its
JSON; a secret parameter goes through a private file, never a command line (every process on the machine reads
those). Every module takes the function that runs `tccli` (`run`), so a project's tests hand it a fake cloud.

Only COS is spoken to directly, through its XML API signed with an STS key scoped to the buckets in use and kept in
memory: presigned URLs and streaming large objects are what `tccli cos` does not do well.

A later version may call Tencent's Python SDK instead (`tencentcloud-sdk-python`, `cos-python-sdk-v5`,
`qcloud-python-sts`). It does not today so that there is nothing to install: `tccli` brings that SDK, but in its own
environment, which a project's scripts do not import from; calling it here would add dependencies to every project
that copies kario-tcloud, pinned and installed wherever its tools run.

## Copied and pinned, not installed

`vendor.py` copies the package with its LICENSE into a project (`DEST/kario_tcloud`) and writes `kario-tcloud.lock`:
the repository's URL, the commit, the version and the SHA-256 of the files. The project's tests run
`python3 -m kario_tcloud.vendored`, which fails when the copy is not what the lock says. So:

- the copy goes wherever the project's tree goes (a CI runner, a build host's job that ships only the work tree, a
  developer's machine, a public repository) and needs no network, no second checkout and no package index, also
  while an environment is being taken down;
- a change is made in kario-tcloud and vendored again, never in a copy; each project moves to a new version when it
  chooses to.

A pinned copy falls behind silently, so a project's own tests also print `python3 -m kario_tcloud.vendored --latest`:
one `git ls-remote` of the lock's URL, one line, a warning when main is another commit, and never a failure (offline
it says so; `--strict` fails on the warning where a CI job wants that). Moving every project at once is
`vendor.py --projects` (`make update-projects`): the new commit into each project's copies, what changed listed per
project, nothing committed, so each project reviews, tests and commits its copy in its own history.

## The modules

- The cloud's resources: `cvm` (instances billed by the hour or spot; a prepaid one is only read), `dnspod`, `cam`,
  `cos`.
- Several servers: `fleet` (a project's instances in every region by the tag's key, each environment's settings).
- Commands on an instance: `remote` (one setting chooses SSH or TAT), `tat` (TAT's API), `xfer` (TAT with stdin and
  stdout sealed and of any size).
- Proofs before and after deleting: `archive` (a decrypted backup read whole, every file's SHA-256 compared with
  what was listed where it was made), `zero` (the cloud asked for anything of the environment that still bills, by
  tag and by the ids and disks recorded when it was destroyed, so that what the tag does not reach, a disk kept or an
  address left idle, is still found).
- Money: `costs`.
- Another project's host: `tenant` (a service as a tenant there, by configuration; `tenant.sh` is its host's side).
- Plumbing: `cli` (`tccli`), `settings` (a TOML file with a local one over it, private files), `audit` (JSON lines of
  who did what), `vendored`.

The money rules are in the operations themselves (`create` refuses a prepaid purchase; `stop` and `destroy` refuse a
prepaid instance; `destroy` refuses one without the environment's tag), so that no project's code path can forget
them. The project's own rules (protection, backups before a destroy, who may lift what) stay in the project.

## Several servers in several regions

A project often has more than one server: a test and a production one, or one inside a country and one outside it.
Each is an environment with its own region, zone, instance type, DNS names, ports and buckets; most of the settings
are the same for all. So the settings file keeps the shared tables once and an `[envs.<name>]` table for each
environment over them, merged table by table as the local file is (`settings.env`): an environment states only what
differs, and an environment without a table is the shared settings, as a single-server project always was. Bucket
names belong to the account in every region at once, so an environment in another region names its own.

Every instance a project makes carries its tag, `KEY=<env>`, in whatever region; a region is asked only for its
own instances. `fleet.Fleet` asks each region the environments name, or every region the account has
(`DescribeRegions`), for the instances carrying the key, whatever their value: that is the project's inventory,
including a server another machine made and one of an environment taken out of the settings. Each server's price
is asked as `costs` asks it, in its region.

The zero check of one environment (`zero.check`) proves nothing about the others, and an environment that moved
region leaves its old region unasked. `zero.across` checks every environment in its own region at once, lists those
meant to run (kept, not checked), and counts as left over any instance with the key that no environment accounts
for, in every region it asks.

The commands on an instance follow the environment too: with `CLOUD_ENV` and `CLOUD_TAG`, `remote` looks the
instance up by its tag in `CLOUD_REGIONS` rather than trusting an instance id or a host left in the shell from
another server; a `CLOUD_INSTANCE` that is not the environment's, or a `CLOUD_HOST` at another address, is refused
before anything runs. Without `CLOUD_TAG` it asks the cloud nothing, as before.

## Reaching an instance: `remote`

There are two ways to run a command as root on an instance, and each fails somewhere the other works:

| | SSH | TAT (TencentCloud Automation Tools) |
|---|---|---|
| path | a TCP connection to port 22 | an HTTPS API call (`tccli`); the instance's agent polls Tencent |
| needs | port 22 open, a network path, a key on the instance | the agent (on the cloud's images), the instance's id and region |
| behind a proxy that passes only TLS | blocked | works |
| stdin, stdout, stderr | streamed both ways, stderr apart | stdin sent ahead in commands of at most 64 KB; stdout and stderr together, the last 24 KB, as text, after the end |
| a tunnel, an interactive relay | yes | no |
| records | none | every command and the end of its output, in the account's TAT history |

`remote` puts both behind one call, `run(SCRIPT, ARGS, stdin)`, and one setting, `CLOUD_TRANSPORT`:

- `ssh`: `ssh [-i CLOUD_SSH_KEY -o IdentitiesOnly=yes] [CLOUD_SSH_OPTS] CLOUD_HOST "sudo -n bash -c SCRIPT bash ARG..."`,
  the file descriptors handed to ssh as they are, so a stream of any length goes straight through. `sudo -n`: the
  cloud's images log in as a user with sudo without a password; no sudo when the login user, as `ssh -G` resolves
  it, is root.
- `tat`: `kario_tcloud.tat` on `CLOUD_INSTANCE` in `CLOUD_REGION`, stdin chunked and checked by SHA-256.
- `auto` (the default): SSH when only `CLOUD_HOST` is set, TAT when only `CLOUD_INSTANCE` is; with both, SSH when
  `ssh -o BatchMode=yes -o ConnectTimeout=10 HOST true` answers, else TAT; with neither, an error. Asking only when
  there is a choice keeps a password or a passphrase prompt working where SSH is the only way.

Both run the script with bash and the same arguments (`bash -c SCRIPT bash ARG...`), so a script behaves the same
either way. The exit code is the script's; 124 when it was stopped at `--timeout`; 255 when it could not be run
(ssh's own code for a failed connection, and remote's for a missing setting or a refused API call).

The settings have one name in every project, so a person, a CI job or another tool sets the same variables
whichever project it drives: `CLOUD_TRANSPORT`, `CLOUD_HOST` (user@address or an ssh config Host), `CLOUD_SSH_KEY`
(used when the file exists), `CLOUD_SSH_OPTS` (split as a shell would), `CLOUD_INSTANCE`, `CLOUD_REGION`, for
sealing `CLOUD_XFER_BUCKET`, `CLOUD_XFER_KEYS` and `CLOUD_XFER_DIR`, and for the environment's own instance
`CLOUD_ENV`, `CLOUD_TAG` and `CLOUD_REGIONS` (above). Command-line flags (`--transport`, `--host`, ...) override them. A
project sets its default transport in its own settings file and its tooling exports
`CLOUD_TRANSPORT=${CLOUD_TRANSPORT:-<default>}`, so that the environment still decides for one run.

`auto` is decided once per `Remote` (per process on the command line), and each decision may cost an SSH connection
and up to 10 s when SSH does not answer: a script calls `choose` once and exports what it printed as
`CLOUD_TRANSPORT` for the calls after it.

What needs a connection of its own (a port forward, a relay that talks both ways at once) takes `ssh-command`, ssh's
command line up to the destination with the caller's options before it. Under TAT it is refused instead of falling
back: TAT has nothing that could stand in for it.

`remote` has no file copy (a tar through `run --stdin` does that over either transport), no terminal and no retries.

## Sealing

TAT keeps every command and the end of its output in the account's records, readable by anyone allowed to read the
account's TAT history; a plain stdin travels inside commands (base64), so it is kept too. A transfer bucket can be
listed by anyone with a key for it. So nothing secret goes through either in the clear: `xfer` gives each side an RSA
key (the instance's is made there and never leaves it; this machine's is a file of the caller's) and seals each stdin
and stdout with a fresh AES-256 key for the receiver (openssl at both ends). What is too large for TAT goes through
the transfer bucket by presigned URLs, which TAT's records keep and which open one object for an hour; each object
is deleted once read, and the bucket (made private when missing) has a rule that deletes what is left after a day.

`remote` offers it as an option: with `CLOUD_XFER_BUCKET` set, the TAT path is `xfer`, its stdin and stdout sealed
and of any size, its stderr apart (its last 4 KB). It costs a bucket (nothing while empty), an STS key scoped to it,
`openssl` here and `openssl`, `curl`, `base64` and `sha256sum` on the instance, an RSA key on the instance
(`/var/lib/tcloud/xfer` unless `CLOUD_XFER_DIR`, the caller's `xfer_dir`, says otherwise: a tenant keeps its own)
and this machine's in `CLOUD_XFER_KEYS` (`~/.local/state/kario-tcloud/xfer` by default), with the instance's public key beside it, fetched on first use (when
it changes, an instance made again, the call under way fails and the next one takes the new key). Without it, plain
TAT is for commands that carry no secret. SSH needs no sealing: the connection is encrypted and nothing is kept.

## Tenants: a service on another project's host

A small service need not have a VM of its own: a 2-core 2 GB host that runs another project's services usually has
room for it. Putting it there by hand means changing a host that is not the project's (its front proxy, its packages,
its systemd) and remembering what was changed; each project doing it in its own scripts did it slightly differently.
So it is configuration: an environment's `[host] mode = "tenant"` names the host and its front, `[service]` what the
project runs, and `tenant` does the same for every project. A project keeps its own units, its site's contents (its
routes and headers), its data and what its backups mean.

The rules, each in the code that acts:

- **Read before anything changes.** `facts` reads the host without the sealed transfer (its first call would make a
  directory there) and changes nothing; `decide` refuses what is someone else's (a name in another site or Ingress, a
  namespace without the project's label, a port of another unit, anything of the tenant's name there without its
  record) or too small (Python, the memory the host would keep besides the slice on a first deploy), before the
  first write.
- **A share, not the host.** Every unit of the tenant runs in its own slice (`MemoryMax`, `CPUQuota`, `CPUWeight`,
  `TasksMax`), its main unit with its own `MemoryMax` below that; the host's journald, sshd, firewall and front's
  settings are not touched. A package is installed only when `apt-get -s` shows it upgrades nothing installed: the
  host's owner decides about upgrades. Python's `ensurepip` is such a package on Debian and Ubuntu, so a venv gets
  pip from its wheel, pinned by SHA-256. apt waits for the host's own apt (its daily upgrade holds the lock for a
  while: a removal once ran into it) and keeps no downloaded `.deb` in the host's cache; a purge that fails stops
  `remove` with the record kept, so the next `remove` finishes it rather than leave a package nobody records.
- **Only what is the tenant's is written.** `install` takes a tar of files and writes each only when it is under the
  tenant's directories, one of its env files, one of its units, its slice, or a drop-in of those; the host checks
  the same again, so a project's mistake cannot write the host's files.
- **The front is shared, so it is changed as a guest.** Caddy: the tenant's site is a file of its own in the directory
  the host's Caddyfile imports, checked with the host's whole configuration and reloaded (the other sites keep
  serving); a configuration Caddy refuses is put back as it was. When the Caddyfile imports no such directory, the
  first tenant adds the import with a marked comment, and the last tenant to leave (no site left under it) takes it
  out, with the directory when a tenant made it: the host's Caddyfile ends as it was. k3s: everything in the tenant's
  own namespace, labelled with the project's tag (and refused when a namespace of that name is not), a Service
  without a selector whose EndpointSlice is the unit on the node (on the node's pod network address, which Traefik's
  pod reaches: one node only), TLS from the host's cert-manager issuer or its certificate files as a Secret.
- **A record, and removal by it.** The host keeps the tenant's record (`/etc/<name>/tenant.env`: the front, the site
  file or namespace, the packages, the user and directories it made, the files it wrote outside its directories);
  `remove` takes away exactly that and the settings' units and directories, then asks the host again for anything of
  the tenant's and fails when something is left. A tenant's sealed transfer keeps its key in a directory of its own
  (`CLOUD_XFER_DIR`), so removing one tenant never takes another's key, and `remove` runs without it.
- **No VM of its own.** A tenant's `CVM` (`fleet.Fleet.cvm`) makes, stops, starts and destroys nothing, and
  `tenant.refuse` stops a project's commands that would; the host stays whatever happens to the tenant.
- **Backups of its own data only.** `backup` packs the `[service] data` directories (an SQLite database as its
  sqlite3 backs it up, as the file's owner, consistent while the service writes), lists every file's SHA-256 on the
  host, and checks the archive here against that list.

## What a project keeps

- Its command line, its settings file and state, and which instance an environment is (it gives `remote` the
  `CLOUD_*` values from its state); its make targets, named and meant as README.md's "The make targets of a project
  that uses kario-tcloud" says.
- Its default transport (its settings' `transport`), and anything that is not an instance: a container a local test
  runs in is reached by the project's own `docker exec` or `podman exec`.
- Its guards (protection, prepaid purchases with their typed amounts), what runs on the instance and how it is backed
  up; as a tenant, its units' contents, its site's (Caddy) and what its data and backups mean, and its tools' caches
  and temporary files kept in its own directories (pip's `PIP_NO_CACHE_DIR`, which reaches pip's build subprocesses;
  uv's `UV_CACHE_DIR` and `TMPDIR`): root's home and `/tmp` are the host's, and `leftovers` knows only the tenant's
  paths.
- Its own sealed path when it has one with more than `run` (its bucket's name, its instance directory, presigned
  objects as stdin, a build host): it may still take `remote` for the choice of transport and the SSH path.
- Its tests of all that, against a fake cloud.

## Testable without an account

Every call goes through `run`: the tests' fake `tccli` keeps the cloud in memory (each instance in the region it was
made in) and runs TAT's commands with bash here, as an instance would, so the sealed protocol is exercised end to
end, and a COS stand-in checks COS's own signatures. `tenant.sh` runs against a stand-in host (`tests/fake.py`
`FakeHost`): a directory for /, this user for the tenant's, and stand-ins for systemctl, caddy, kubectl, apt-get, dpkg,
ss, ps, ip and curl that log what they are asked; the driver through the fake `tccli`'s TAT too, plain and sealed. The SSH path is tested against a real `sshd` started as this user on 127.0.0.1 with its own host key,
authorized keys and a key made for the run (skipped where there is no `/usr/sbin/sshd`), and `tests/test_neutral.py`
keeps any project's names out of the repository.

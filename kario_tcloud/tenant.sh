#!/bin/bash
# A project's service as a tenant on a host another project runs: the host's side of kario_tcloud.tenant (README.md,
# docs/design.md "Tenants"). kario_tcloud.tenant sends this script with each call (it is not installed on the host),
# its settings (the T_* variables) set before it, and runs it as root there:
#
#   tenant.sh facts          what a deploy decides on, KEY=value lines; changes nothing
#   tenant.sh prepare        T_PACKAGES that are missing, only when installing them upgrades nothing of the host's
#                            (apt-get -s); T_USER (when missing) and T_DIRS; what it made recorded
#   tenant.sh venv DIR URL SHA256 [PROMPT]
#                            DIR a Python venv with pip: python3 -m venv, or, where Python has no ensurepip, a venv
#                            without pip and pip from its wheel at URL, checked against SHA256 (a tenant's pip keeps no
#                            cache: root's home is the host's; PIP_NO_CACHE_DIR reaches pip's build subprocesses too)
#   tenant.sh install [UNIT...]
#                            stdin: a tar of files named from / (etc/..., opt/...), each the tenant's (under T_DIRS, one
#                            of T_FILES, a unit of T_UNITS or its drop-in): written, the ones outside T_DIRS recorded;
#                            systemd reloaded, each UNIT enabled and restarted
#   tenant.sh caddy          stdin: the site, a file in the directory the host's Caddyfile imports (the import and the
#                            directory added when it has none); checked with the host's whole config, Caddy reloaded;
#                            a config Caddy refuses puts everything back as it was
#   tenant.sh traefik        stdin: the tenant's objects for k3s's Traefik (its namespace's), applied server-side; with
#                            T_CERT and T_KEY, the host's certificate files as the namespace's TLS Secret
#   tenant.sh health LISTEN PATH [TRIES]
#                            PATH on the tenant's unit (LISTEN:T_PORT), then on each of T_NAMES through the host's front
#   tenant.sh status         the tenant's units, its slice's memory and CPU, the front, the host's memory and disk
#   tenant.sh backup         stdout: a gzipped tar of T_DATA (an SQLite database as Python's sqlite3 backs it up, while
#                            its service writes), BACKUP.sha256 in it listing the others
#   tenant.sh remove         what the record and the settings name taken away (the units, the slice, the site or the
#                            namespace, the files, the directories, the user and the packages it made), then the
#                            leftovers check; the host's Caddyfile as it was
#   tenant.sh leftovers      anything of the tenant's still on the host, a line each; "none" when nothing
#
# Nothing of the host's own is changed: its front's settings, its other sites, routes and namespaces, its packages (no
# upgrade), its journald and sshd. The record (T_RECORD, KEY=value lines) keeps what the tenant found and added, so
# that remove takes away exactly that. TENANT_ROOT stands in for / and TENANT_OWNER for T_USER (tests).
set -euo pipefail

R=${TENANT_ROOT:-}
: "${T_NAME:?}" "${T_UNIT:?}" "${T_RECORD:?}"
T_USER=${TENANT_OWNER:-${T_USER:-$T_NAME}}
T_UNITS=${T_UNITS:-$T_UNIT}
T_DIRS=${T_DIRS:-} T_FILES=${T_FILES:-} T_DATA=${T_DATA:-} T_PACKAGES=${T_PACKAGES:-} T_XFER=${T_XFER:-}
T_FRONT=${T_FRONT:-caddy} T_PORT=${T_PORT:-0} T_NAMES=${T_NAMES:-} T_NAMESPACE=${T_NAMESPACE:-$T_NAME}
T_LABEL=${T_LABEL:-$T_NAME-tenant} T_ISSUER=${T_ISSUER:-} T_CERT=${T_CERT:-} T_KEY=${T_KEY:-}
T_CADDYFILE=${T_CADDYFILE:-/etc/caddy/Caddyfile} T_SITES=${T_SITES:-/etc/caddy/sites/*.caddy}
STATE=$R$T_RECORD
UNITS=$R/etc/systemd/system
CADDYFILE=$R$T_CADDYFILE
SLICE=$T_NAME.slice
# The first of the two lines a tenant appends to a Caddyfile without an import of a sites directory (the import is the
# second): the sites of every tenant of the host go there, and the last of them to leave takes both out
MARK="# kario_tcloud.tenant: the sites of this host's tenants"
export KUBECONFIG=${KUBECONFIG:-/etc/rancher/k3s/k3s.yaml}

die() { echo "tenant: $*" >&2; exit 1; }
say() { printf '== %s\n' "$*"; }

tget() { [ ! -f "$STATE" ] || sed -n "s/^$1=//p" "$STATE" | tail -n 1; }
tset() {
	[ -d "$(dirname "$STATE")" ] || install -d -m 750 "$(dirname "$STATE")"
	{ grep -v "^$1=" "$STATE" 2> /dev/null || true; echo "$1=$2"; } > "$STATE.part"
	chmod 644 "$STATE.part" && mv "$STATE.part" "$STATE"
}
# KEY VALUE, kept only when KEY has no value yet: who made a thing is decided once, by the first deploy
tfirst() { [ -n "$(tget "$1")" ] || tset "$1" "$2"; }
# KEY WORD: WORD added to KEY's words
tadd() { tset "$1" "$(echo "$(tget "$1") $2" | xargs -n 1 | sort -u | paste -sd' ')"; }

kc() {
	if command -v kubectl > /dev/null; then kubectl "$@"; else k3s kubectl "$@"; fi
}

# "PROCESS PID" listening on TCP port $1 (any address), or nothing
listener() {
	ss -Hltnp "sport = :$1" 2> /dev/null | grep -o 'users:(("[^"]*",pid=[0-9]*' | head -n 1 |
		sed 's/users:(("//;s/",pid=/ /' || true
}

# The glob the host's Caddyfile imports a sites directory with (absolute), or nothing
caddy_import() {
	local g
	g=$(sed -nE 's/^[[:space:]]*import[[:space:]]+([^[:space:]]*sites\/[^[:space:]]*).*/\1/p' "$CADDYFILE" 2> /dev/null | head -n 1)
	[ -n "$g" ] || return 0
	case $g in /*) echo "$g" ;; *) echo "$(dirname "$T_CADDYFILE")/$g" ;; esac
}

# The site file for an import glob: its directory, the glob's file pattern with the tenant's name for its *
site_file() { echo "$(dirname "$1")/$(basename "$1" | sed "s/\*/$T_NAME/")"; }

# Whether PATH (absolute) is the tenant's to write: under one of T_DIRS, one of T_FILES, a unit of T_UNITS or its slice,
# or a drop-in of one
mine() {
	local p=$1 d u
	case $p in *..* | *" "* | "") return 1 ;; esac
	for d in $T_DIRS; do case $p in "$d"/*) return 0 ;; esac; done
	for d in $T_FILES; do [ "$p" != "$d" ] || return 0; done
	for u in $T_UNITS $SLICE; do
		case $p in "/etc/systemd/system/$u" | "/etc/systemd/system/$u.d/"*.conf) return 0 ;; esac
	done
	return 1
}

# The tenant's things on the host: its directories (the record's own with nothing but the record and the sealed
# transfer's directory in it does not count), files, units, unit links
present() {
	local d f u rd other
	rd=$(dirname "$T_RECORD")
	for d in $T_DIRS; do
		[ -e "$R$d" ] || continue
		if [ "$d" = "$rd" ]; then
			other=""
			for f in "$R$d"/* "$R$d"/.[!.]*; do
				[ -e "$f" ] || continue
				[ "$f" = "$R$T_RECORD" ] || [ "$f" = "$R${T_XFER:-/-}" ] || other=1
			done
			[ -n "$other" ] || continue
		fi
		echo "$d"
	done
	for f in $T_FILES; do [ ! -e "$R$f" ] || echo "$f"; done
	for u in $T_UNITS $SLICE; do
		[ ! -e "$UNITS/$u" ] || echo "/etc/systemd/system/$u"
		[ ! -e "$UNITS/$u.d" ] || echo "/etc/systemd/system/$u.d"
		for f in "$UNITS"/*.wants/"$u"; do [ ! -L "$f" ] || echo "${f#"$R"}"; done
		# a Persistent= timer's last run, kept by systemd
		[ ! -e "$R/var/lib/systemd/timers/stamp-$u" ] || echo "/var/lib/systemd/timers/stamp-$u"
	done
}

# ---- facts ----

facts() {
	local g mem total own p u
	# shellcheck source=/dev/null
	echo "os=$(. "$R/etc/os-release" && echo "${ID:-?} ${VERSION_ID:-?}")"
	echo "python=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2> /dev/null || echo none)"
	mem=$(awk '/^MemAvailable:/ {print $2}' "$R/proc/meminfo" 2> /dev/null || echo 0)
	total=$(awk '/^MemTotal:/ {print $2}' "$R/proc/meminfo" 2> /dev/null || echo 0)
	echo "mem_available_mb=$((mem / 1024))"
	echo "mem_total_mb=$((total / 1024))"
	echo "installed=$(tget front)"
	echo "record=$([ -f "$STATE" ] && echo yes || echo no)"
	own=""
	[ -f "$STATE" ] || own=$(present | paste -sd' ')
	echo "own=$own"
	echo "files=$(for p in $T_FILES; do [ ! -s "$R$p" ] || echo "$p"; done | paste -sd' ')"
	echo "user=$(id "$T_USER" > /dev/null 2>&1 && echo there || echo none)"
	read -r p u <<< "$(listener "$T_PORT")"
	echo "port_user=${p:-}"
	echo "port_unit=$({ [ -n "${u:-}" ] && ps -o unit= -p "$u" 2> /dev/null; } | tr -d ' ' || true)"
	echo "packages_missing=$(for p in $T_PACKAGES; do dpkg -s "$p" > /dev/null 2>&1 || echo "$p"; done | paste -sd' ')"
	case $T_FRONT in
	caddy)
		if ! command -v caddy > /dev/null; then
			echo "caddy=none"
		else
			echo "caddy=$(systemctl is-active caddy 2> /dev/null || true)"
		fi
		echo "caddyfile=$([ -f "$CADDYFILE" ] && echo present || echo none)"
		g=$(caddy_import)
		echo "caddy_import=${g:-none}"
		# a name of the tenant's in a site of someone else's (the Caddyfile, or another file of the sites directory)
		local f n others=""
		for f in "$CADDYFILE" "$R$(dirname "${g:-$T_SITES}")"/*; do
			f=${f#"$R"}
			[ -f "$R$f" ] || continue
			[ "$f" != "$(tget caddy_site)" ] || continue
			for n in $T_NAMES; do
				if grep -qE "(^|[[:space:],/])$(printf %s "$n" | sed 's/\./\\./g')([[:space:],:{]|$)" "$R$f" 2> /dev/null; then
					others="$others $f"
					break
				fi
			done
		done
		echo "name_claimed=${others# }"
		;;
	traefik)
		if ! kc version --client > /dev/null 2>&1 || ! kc get nodes > /dev/null 2>&1; then
			echo "kubectl=none"
			return 0
		fi
		echo "kubectl=ok"
		local cidr gw claimed
		echo "nodes=$(kc get nodes --no-headers | wc -l)"
		cidr=$(kc get nodes -o jsonpath='{.items[0].spec.podCIDR}')
		echo "pod_cidr=$cidr"
		# the node's address on the pod network: the first of its pod CIDR (flannel's cni0)
		gw=$(python3 -c 'import ipaddress, sys; print(next(ipaddress.ip_network(sys.argv[1]).hosts()))' "$cidr" 2> /dev/null || true)
		echo "gateway=$gw"
		echo "gateway_up=$({ [ -n "$gw" ] && ip -4 -o addr show | grep -qF " inet $gw/"; } && echo yes || echo no)"
		echo "node_ip=$(ip -4 route get 1.1.1.1 2> /dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1)"
		echo "ingressclass=$(kc get ingressclass traefik -o name 2> /dev/null | sed 's|.*/||')"
		echo "ns_label=$(kc get namespace "$T_NAMESPACE" -o jsonpath='{.metadata.labels.app\.kubernetes\.io/managed-by}' 2> /dev/null ||
			echo none)"
		# Ingresses and IngressRoutes of other namespaces with one of the names
		claimed=""
		for n in $T_NAMES; do
			claimed="$claimed $({
				kc get ingress -A -o jsonpath='{range .items[*]}{.metadata.namespace}/{.metadata.name} {.spec.rules[*].host}{"\n"}{end}' 2> /dev/null
				kc get ingressroute.traefik.io -A -o jsonpath='{range .items[*]}{.metadata.namespace}/{.metadata.name} {.spec.routes[*].match}{"\n"}{end}' 2> /dev/null
			} | grep -F "$n" | grep -v "^$T_NAMESPACE/" | cut -d' ' -f1 | paste -sd' ' || true)"
		done
		echo "name_claimed=$(echo "$claimed" | xargs -n 1 2> /dev/null | sort -u | paste -sd' ')"
		if [ -n "$T_CERT" ]; then
			echo "tls_files=$([ -r "$R$T_CERT" ] && [ -r "$R$T_KEY" ] && echo ok || echo missing)"
		fi
		# ClusterIssuers: name, ACME server, Ready
		echo "issuers=$(kc get clusterissuer -o jsonpath='{range .items[*]}{.metadata.name},{.spec.acme.server},{.status.conditions[?(@.type=="Ready")].status} {end}' 2> /dev/null || true)"
		[ -z "$T_ISSUER" ] || echo "issuer_ready=$(kc get clusterissuer "$T_ISSUER" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2> /dev/null || echo none)"
		;;
	esac
}

# ---- packages, the user, the directories ----

installed_packages() { dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' | awk '$1 == "ii" {print $2}' | sort; }

packages() {
	local want=() p sim up before after added
	export DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1
	for p in $T_PACKAGES; do dpkg -s "$p" > /dev/null 2>&1 || want+=("$p"); done
	if [ "${#want[@]}" = 0 ]; then
		[ -z "$T_PACKAGES" ] || echo "packages: $T_PACKAGES there"
		return 0
	fi
	if ! sim=$(LC_ALL=C apt-get install -s --no-install-recommends "${want[@]}" 2>&1); then
		apt-get -o DPkg::Lock::Timeout=600 update -q > /dev/null 2>&1 || true
		sim=$(LC_ALL=C apt-get install -s --no-install-recommends "${want[@]}" 2>&1) ||
			die "${want[*]}: not installable here: $(printf '%s\n' "$sim" | tail -n 3)"
	fi
	# "Inst NAME [OLD] (NEW ...)": an upgrade of an installed package
	up=$(printf '%s\n' "$sim" | sed -n 's/^Inst \([^ ]*\) \[.*/\1/p' | paste -sd' ')
	[ -z "$up" ] || die "installing ${want[*]} would upgrade $up on this host, which is not $T_NAME's to change: the host's owner upgrades them first (apt-get upgrade), or installs ${want[*]}"
	before=$(installed_packages)
	# the .deb files it downloads are not kept in the host's cache; the host's own apt (apt-daily, unattended-upgrades)
	# may hold the lock for a while
	sim=$(apt-get -o APT::Keep-Downloaded-Packages=false -o DPkg::Lock::Timeout=600 install -yq --no-install-recommends \
		"${want[@]}" 2>&1) || die "apt-get install ${want[*]} failed: $(printf '%s\n' "$sim" | tail -n 3 | paste -sd' ')"
	after=$(installed_packages)
	added=$(comm -13 <(echo "$before") <(echo "$after") | paste -sd' ')
	for p in $added; do tadd packages "$p"; done
	echo "packages: installed $added"
}

# a directory's mode and owner: the data directories the user's (700), the record's 750, backups 700, the others 755
make_dir() {
	local d=$1 mode=755 owner=root
	case " $T_DATA " in *" $d "*) mode=700 owner=$T_USER ;; esac
	[ "$d" != "$(dirname "$T_RECORD")" ] || mode=750
	case $d in /var/backups/*) mode=700 ;; esac
	if [ ! -d "$R$d" ]; then
		install -d -m "$mode" "$R$d"
		tadd dirs "$d"
	elif [ "$d" = "$(dirname "$T_RECORD")" ]; then
		# made by the sealed transfer's first call (its directory is in it), with its umask
		chmod "$mode" "$R$d"
	fi
	[ "$owner" = root ] || chown "$owner:$(id -gn "$owner")" "$R$d"
}

prepare() {
	local d home
	make_dir "$(dirname "$T_RECORD")"
	tfirst since "$(date -u +%FT%TZ)"
	packages
	home=$(echo "$T_DATA" | awk '{print $1}')
	if [ -z "$R" ] && ! id "$T_USER" > /dev/null 2>&1; then
		useradd --system --home-dir "${home:-/nonexistent}" --shell /usr/sbin/nologin "$T_USER"
		tset user made
		echo "user $T_USER: made"
	else
		tfirst user present
	fi
	for d in $T_DIRS; do make_dir "$d"; done
	echo "python $(python3 -V 2>&1 | cut -d' ' -f2)$(for p in $T_PACKAGES; do printf ', %s %s' "$p" "$(dpkg-query -W -f '${Version}' "$p" 2> /dev/null || echo '?')"; done)"
}

venv() {
	local dir=$1 url=$2 sum=$3 prompt=${4:-$T_NAME} w
	mine "$dir/bin" || die "$dir is not under one of $T_NAME's directories ($T_DIRS)"
	if [ -x "$R$dir/bin/pip" ]; then
		echo "venv: $dir there"
		return 0
	fi
	if python3 -m venv --prompt "$prompt" "$R$dir" > /dev/null 2>&1 && [ -x "$R$dir/bin/pip" ]; then
		echo "venv: $dir"
		return 0
	fi
	# no ensurepip (Debian / Ubuntu without python3-venv, which a tenant does not install: it would upgrade the
	# host's Python): a venv without pip, then pip from its wheel, checked
	rm -rf "$R$dir" && python3 -m venv --without-pip --prompt "$prompt" "$R$dir"
	w=$(mktemp -d)
	curl -fsSL --retry 3 -o "$w/${url##*/}" "$url"
	if [ "$(sha256sum < "$w/${url##*/}" | cut -c1-64)" != "$sum" ]; then
		rm -rf "$R$dir" "$w"
		die "pip's wheel is not the SHA-256 kario_tcloud.tenant pins"
	fi
	PIP_NO_CACHE_DIR=1 "$R$dir/bin/python" "$w/${url##*/}/pip" install -q --disable-pip-version-check --no-index "$w/${url##*/}"
	rm -rf "$w"
	echo "venv: $dir, pip from its wheel ($("$R$dir/bin/pip" --version | cut -d' ' -f1-2))"
}

# ---- files and units ----

install_files() {
	local stage f p u d under n=0
	stage=$(mktemp -d)
	# shellcheck disable=SC2064 # stage is this function's
	trap "rm -rf '$stage'" EXIT
	tar -x -p -C "$stage" --no-same-owner -f -
	while IFS= read -r -d '' f; do
		p=/${f#"$stage"/}
		mine "$p" || die "$p is not $T_NAME's to write (its directories: $T_DIRS; its files: ${T_FILES:-none}; its units: $T_UNITS $SLICE): nothing written"
	done < <(find "$stage" ! -type d -print0)
	while IFS= read -r -d '' f; do
		p=/${f#"$stage"/}
		[ -d "$R$(dirname "$p")" ] || install -d -m 755 "$R$(dirname "$p")"
		cp -p "$f" "$R$p.part"
		mv "$R$p.part" "$R$p"
		under=no
		for d in $T_DIRS; do case $p in "$d"/*) under=yes ;; esac; done
		[ "$under" = yes ] || tadd files "$p"
		n=$((n + 1))
	done < <(find "$stage" -type f -print0)
	systemctl daemon-reload
	for u in "$@"; do
		systemctl enable "$u" > /dev/null 2>&1
		systemctl restart "$u"
	done
	echo "install: $n files${*:+; $* restarted}"
}

# ---- the fronts ----

# The site (stdin) in the directory the host's Caddyfile imports; the import line and the directory first when it has
# neither. Checked with the host's whole config before Caddy reloads (a reload: the other sites keep serving); a config
# Caddy refuses puts everything back as it was.
caddy_front() {
	local g site new old="" added="" made="" mark
	command -v caddy > /dev/null || die "no Caddy on this host"
	[ -f "$CADDYFILE" ] || die "no $T_CADDYFILE"
	g=$(caddy_import)
	if [ -z "$g" ]; then
		g=$T_SITES
		mark="$MARK; the last of them to leave takes these two lines out"
		[ -d "$R$(dirname "$g")" ] || mark="$mark, and $(dirname "$g")/"
		cp -p "$CADDYFILE" "$CADDYFILE.tenant-part"
		printf '\n%s\n%s\n' "$mark" "import $g" >> "$CADDYFILE.tenant-part"
		mv "$CADDYFILE.tenant-part" "$CADDYFILE"
		added=1
		echo "caddy: import $g added to the host's Caddyfile"
	fi
	if [ ! -d "$R$(dirname "$g")" ]; then
		install -d -m 755 "$R$(dirname "$g")"
		made=1
		tfirst caddy_dir made
	fi
	tfirst caddy_dir present
	site=$(site_file "$g")
	new=$(mktemp)
	cat > "$new"
	if [ -f "$R$site" ]; then
		old=$(mktemp)
		cp -p "$R$site" "$old"
	fi
	install -m 644 "$new" "$R$site"
	rm -f "$new"
	if ! caddy validate --config "$CADDYFILE" --adapter caddyfile > "/tmp/$T_NAME-caddy-validate.log" 2>&1 ||
		! systemctl reload caddy; then
		tail -n 8 "/tmp/$T_NAME-caddy-validate.log" >&2 || true
		if [ -n "$old" ]; then mv "$old" "$R$site"; else rm -f "$R$site"; fi
		[ -z "$added" ] || drop_import
		[ -z "$made" ] || rmdir "$R$(dirname "$g")" 2> /dev/null || true
		systemctl reload caddy || true
		rm -f "/tmp/$T_NAME-caddy-validate.log"
		die "the host's Caddy refused $T_NAME's site (above): put back as it was"
	fi
	rm -f "$old" "/tmp/$T_NAME-caddy-validate.log"
	tset front caddy
	tset caddy_site "$site"
	echo "caddy: $site, Caddy reloaded"
}

# The two lines a tenant appended, out of the Caddyfile again
drop_import() {
	awk -v mark="$MARK" '
		index($0, mark) == 1 { held = $0; next }
		held != "" && $0 ~ /^import / { held = ""; dropped = 1; next }
		held != "" { print held; held = "" }
		{ lines[++n] = $0 }
		END {
			if (held != "") lines[++n] = held
			# the blank line caddy_front put before the mark
			if (dropped && n > 0 && lines[n] == "") n--
			for (i = 1; i <= n; i++) print lines[i]
		}' "$CADDYFILE" > "$CADDYFILE.tenant-part"
	chmod --reference="$CADDYFILE" "$CADDYFILE.tenant-part" 2> /dev/null || true
	mv "$CADDYFILE.tenant-part" "$CADDYFILE"
}

# The tenant's objects (stdin) applied into its own namespace, which must be the tenant's (its label) or not there yet;
# with T_CERT and T_KEY, the Secret <name>-tls made from the host's certificate files (the key stays on the host).
traefik_front() {
	local label
	label=$(kc get namespace "$T_NAMESPACE" -o jsonpath='{.metadata.labels.app\.kubernetes\.io/managed-by}' 2> /dev/null || echo none)
	case $label in
	none | "$T_LABEL") ;;
	*) die "the namespace $T_NAMESPACE is not $T_NAME's (managed-by: ${label:-nobody}): left alone" ;;
	esac
	kc apply --server-side --field-manager="$T_LABEL" -f - | sed 's/^/traefik: /'
	if [ -n "$T_CERT" ]; then
		kc -n "$T_NAMESPACE" create secret tls "$T_NAME-tls" --cert="$R$T_CERT" --key="$R$T_KEY" --dry-run=client -o yaml |
			kc label --local -f - "app.kubernetes.io/managed-by=$T_LABEL" "app.kubernetes.io/part-of=$T_NAME" -o yaml |
			kc apply --server-side --field-manager="$T_LABEL" -f - | sed 's/^/traefik: /'
	fi
	tset front traefik
	tset namespace "$T_NAMESPACE"
}

# ---- health, status ----

health() {
	local listen=$1 path=$2 tries=${3:-150} at=127.0.0.1 n out ok=""
	local b="http://$listen:$T_PORT$path"
	for _ in $(seq 60); do curl -fsS --noproxy '*' -o /dev/null --max-time 10 "$b" 2> /dev/null && break; sleep 1; done
	out=$(curl -fsS --noproxy '*' --max-time 10 "$b" 2>&1) || {
		journalctl -u "$T_UNIT" -n 40 --no-pager >&2 || true
		die "$b: ${out:0:300}"
	}
	echo "$b (the unit): ${out:0:300}"
	[ "$(tget front)" != traefik ] || at=$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1)
	for n in $T_NAMES; do
		ok=""
		for _ in $(seq "$tries"); do
			if out=$(curl -fsS --noproxy '*' --max-time 10 --connect-to "$n:443:$at:443" "https://$n$path" 2> /dev/null); then
				ok=1
				break
			fi
			sleep 2
		done
		[ -n "$ok" ] || {
			if [ "$(tget front)" = traefik ]; then
				kc -n "$T_NAMESPACE" get ingress,certificate,certificaterequest,order,challenge -o wide >&2 || true
			else
				journalctl -u caddy -n 30 --no-pager >&2 || true
			fi
			die "https://$n$path through the host's $(tget front) did not answer"
		}
		echo "https://$n$path (the host's $(tget front), on the host): ${out:0:300}"
	done
}

slice_line() {
	local cur max
	cur=$(systemctl show -p MemoryCurrent --value "$SLICE" 2> /dev/null || echo 0)
	max=$(systemctl show -p MemoryMax --value "$SLICE" 2> /dev/null || echo '?')
	case $cur in '' | *[!0-9]*) cur=0 ;; esac
	echo "$SLICE: memory $((cur / 1048576)) MB of $max, CPU $(systemctl show -p CPUUsageNSec --value "$SLICE" 2> /dev/null || echo 0) ns," \
		"quota $(systemctl show -p CPUQuotaPerSecUSec --value "$SLICE" 2> /dev/null || echo '?') a second, weight $(systemctl show -p CPUWeight --value "$SLICE" 2> /dev/null || echo '?')"
}

status() {
	local u
	systemctl --no-pager --lines=5 status "$T_UNIT" || true
	echo
	for u in $T_UNITS; do echo "$u: $(systemctl is-active "$u" 2> /dev/null || true)"; done
	slice_line
	case $(tget front) in
	caddy) echo "front: the host's Caddy ($(systemctl is-active caddy 2> /dev/null || true)), site $(tget caddy_site)" ;;
	traefik)
		echo "front: k3s's Traefik, namespace $(tget namespace)"
		kc -n "$(tget namespace)" get ingress,certificate 2> /dev/null || true
		;;
	*) echo "front: none recorded" ;;
	esac
	free -m | head -n 2
	df -h / | tail -n 1
}

# ---- backup ----

# An SQLite database (its path) on stdout as Python's sqlite3 backs it up, consistent while its service writes: as the
# file's owner, so that the -wal and -shm files it may open stay the service's
SQLITE_COPY='import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
mem = sqlite3.connect(":memory:")
src.backup(mem)
src.close()
ok = mem.execute("PRAGMA integrity_check").fetchone()[0]
if ok != "ok":
    sys.exit("%s: %s" % (sys.argv[1], ok))
sys.stdout.buffer.write(mem.serialize())'

backup() {
	local work d f rel owner
	umask 077
	work=$(mktemp -d)
	# shellcheck disable=SC2064 # work is this function's
	trap "rm -rf '$work'" EXIT
	for d in $T_DATA; do
		[ -d "$R$d" ] || continue
		while IFS= read -r -d '' f; do
			rel=${f#"$R"/}
			case $f in *-wal | *-shm | *-journal) [ ! -f "${f%-*}" ] || continue ;; esac
			mkdir -p "$work/$(dirname "$rel")"
			if [ "$(head -c 15 "$f" 2> /dev/null)" = "SQLite format 3" ]; then
				owner=$(stat -c %U "$f")
				if [ "$(id -u)" = 0 ] && [ "$owner" != root ]; then
					runuser -u "$owner" -- python3 -c "$SQLITE_COPY" "$f" > "$work/$rel"
				else
					python3 -c "$SQLITE_COPY" "$f" > "$work/$rel"
				fi
			else
				cp -p "$f" "$work/$rel"
			fi
		done < <(find "$R$d" -type f -print0)
	done
	[ -n "$(ls -A "$work")" ] || die "nothing in ${T_DATA:-no data directories} to back up"
	(cd "$work" && find . -type f | sed 's|^\./||' | LC_ALL=C sort | xargs -d '\n' sha256sum) > "$work.sha256"
	mv "$work.sha256" "$work/BACKUP.sha256"
	tar -C "$work" -czf - .
}

# ---- remove, leftovers ----

leftovers() {
	local out=() f u
	while IFS= read -r f; do [ -z "$f" ] || out+=("$f"); done < <(present)
	[ ! -e "$R/run/$T_NAME" ] || out+=("/run/$T_NAME")
	[ ! -e "$STATE" ] || out+=("$T_RECORD")
	[ -z "$T_XFER" ] || [ ! -e "$R$T_XFER" ] || out+=("$T_XFER")
	f=$(caddy_import)
	f=${f:-$T_SITES}
	if grep -q "^$MARK" "$CADDYFILE" 2> /dev/null && [ -z "$(ls -A "$R$(dirname "$f")" 2> /dev/null)" ]; then
		out+=("the tenants' import line in $T_CADDYFILE, no site left under it")
	fi
	[ ! -e "$R$(site_file "$f")" ] || out+=("$(site_file "$f")")
	if [ -z "$R" ]; then
		if [ "$T_USER" = "$T_NAME" ] && id "$T_USER" > /dev/null 2>&1; then out+=("user $T_USER"); fi
		for u in $T_UNITS $SLICE; do
			while read -r f; do [ -z "$f" ] || out+=("unit $f"); done < <(systemctl list-units --all --no-legend --plain "$u" 2> /dev/null | awk '{print $1}')
		done
		while read -r f; do [ -z "$f" ] || out+=("$f"); done < <(kc get namespace -l "app.kubernetes.io/managed-by=$T_LABEL,app.kubernetes.io/part-of=$T_NAME" -o name 2> /dev/null || true)
	fi
	if [ "${#out[@]}" = 0 ]; then echo none; else printf '%s\n' "${out[@]}"; fi
}

remove() {
	local front site ns pkgs extra sim u d user files g left out
	if [ ! -f "$STATE" ] && [ -z "$(present)" ]; then
		echo "nothing of $T_NAME here"
		return 0
	fi
	front=$(tget front) site=$(tget caddy_site) ns=$(tget namespace) pkgs=$(tget packages) user=$(tget user)
	files=$(tget files)
	say "the units and $SLICE"
	# one at a time: systemctl disable fails whole when one of its units has no file
	for u in $T_UNITS; do
		case $u in *.timer) systemctl disable --now "$u" > /dev/null 2>&1 || true ;; esac
	done
	for u in $T_UNITS; do
		systemctl disable --now "$u" > /dev/null 2>&1 || true
	done
	systemctl stop "$SLICE" > /dev/null 2>&1 || true
	for u in $T_UNITS $SLICE; do
		rm -rf "${UNITS:?}/$u" "${UNITS:?}/$u.d" "$UNITS"/*.wants/"$u" "$R/var/lib/systemd/timers/stamp-$u"
	done
	systemctl daemon-reload
	for u in $T_UNITS $SLICE; do systemctl reset-failed "$u" > /dev/null 2>&1 || true; done
	case $front in
	caddy)
		say "the site in the host's Caddy"
		[ -z "$site" ] || rm -f "$R$site"
		g=$(caddy_import)
		d=$(dirname "${g:-$T_SITES}")
		if grep -q "^$MARK" "$CADDYFILE" 2> /dev/null && [ -z "$(ls -A "$R$d" 2> /dev/null)" ]; then
			if grep "^$MARK" "$CADDYFILE" | grep -qF ", and $d/"; then
				rmdir "$R$d" 2> /dev/null && echo "caddy: $d (the tenants made it, empty) removed"
			fi
			drop_import
			echo "caddy: the tenants' import line taken out of the Caddyfile (no site left under it)"
		elif [ "$(tget caddy_dir)" = made ] && rmdir "$R$d" 2> /dev/null; then
			echo "caddy: $d ($T_NAME made it, empty) removed"
		fi
		if command -v caddy > /dev/null && systemctl is-active -q caddy; then
			caddy validate --config "$CADDYFILE" --adapter caddyfile > /dev/null 2>&1 || echo "warning: the host's Caddyfile does not validate now" >&2
			systemctl reload caddy || echo "warning: Caddy did not reload" >&2
		fi
		;;
	traefik)
		say "the namespace $ns"
		if [ -n "$ns" ] && [ "$(kc get namespace "$ns" -o jsonpath='{.metadata.labels.app\.kubernetes\.io/managed-by}' 2> /dev/null || true)" = "$T_LABEL" ]; then
			kc delete namespace "$ns" --wait=true --timeout=300s
		else
			echo "the namespace ${ns:-?}: not there, or not $T_NAME's: left alone"
		fi
		;;
	esac
	if [ -n "$pkgs" ]; then
		say "the packages it installed: $pkgs"
		# shellcheck disable=SC2086 # a list of package names
		sim=$(LC_ALL=C apt-get purge -s $pkgs 2>&1 || true)
		extra=$(printf '%s\n' "$sim" | sed -n 's/^Purg \([^ ]*\).*/\1/p' | grep -vxF -f <(echo "$pkgs" | xargs -n 1) | paste -sd' ' || true)
		if [ -n "$extra" ]; then
			echo "kept: purging them would also remove $extra"
		else
			# the host's own apt (apt-daily, unattended-upgrades) may hold the lock for a while; a failure keeps the
			# record (and the packages in it) for the next remove
			# shellcheck disable=SC2086
			out=$(DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 purge -yq $pkgs 2>&1) ||
				die "apt-get purge $pkgs failed: $(printf '%s\n' "$out" | tail -n 3 | paste -sd' ') (the record is kept: remove again)"
		fi
		tset packages ""
	fi
	say "the files, the directories, the data, the user"
	for f in $files $T_FILES; do rm -f "$R$f"; done
	for d in $T_DIRS; do [ -z "$d" ] || rm -rf "$R$d"; done
	rm -rf "$R/run/$T_NAME" "$R"/tmp/"$T_NAME"-* "$R"/var/tmp/"$T_NAME"-*
	[ -z "$T_XFER" ] || rm -rf "$R$T_XFER"
	# a record from before the user was recorded: the tenant made it
	if [ -z "$R" ] && { [ "$user" = made ] || [ -z "$user" ]; } && id "$T_USER" > /dev/null 2>&1; then
		userdel "$T_USER" 2> /dev/null || true
		! getent group "$T_USER" > /dev/null || groupdel "$T_USER" 2> /dev/null || true
	fi
	rm -f "$STATE"
	rmdir "$R$(dirname "$T_RECORD")" 2> /dev/null || true
	say "anything of $T_NAME's left on the host"
	left=$(leftovers)
	echo "$left"
	[ "$left" = none ] || die "still on the host: $(echo "$left" | paste -sd, -)"
	echo "removed: nothing of $T_NAME's is left here but its journal lines (the host's journald keeps them)"
}

main() {
	local cmd=${1:-}
	[ "$#" = 0 ] || shift
	case $cmd in
	facts) facts ;;
	prepare) prepare ;;
	venv) venv "$@" ;;
	install) install_files "$@" ;;
	caddy) caddy_front ;;
	traefik) traefik_front ;;
	health) health "$@" ;;
	status) status ;;
	backup) backup ;;
	remove) remove ;;
	leftovers) leftovers ;;
	*) die "usage: tenant.sh facts|prepare|venv DIR URL SHA256 [PROMPT]|install [UNIT...]|caddy|traefik|health LISTEN PATH [TRIES]|status|backup|remove|leftovers" ;;
	esac
}

main "$@"

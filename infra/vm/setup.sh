#!/usr/bin/env bash
# Set up (or re-apply) the cmip.whoi.edu VM from this repo: packages, the
# cmipsite user and /srv/cmip, the pull scripts and timer, and the Apache vhost
# (docs/deploy-plan.md §5, docs/vm-spec.md). Ubuntu 24.04 LTS. Idempotent: run
# it again after changing anything under infra/.
#
#   sudo infra/vm/setup.sh
#
# Stops without changing the mount, firewall or certificate: IT provides those.
# Expects
#   - /vast/cmip6 mounted read-only (whole /proj/cmip6 export; vm-spec §3),
#     with site releases in /vast/cmip6/site;
#   - the certificate in /etc/letsencrypt/live/cmip.whoi.edu/ (IT-9).
# fail2ban is installed but has no jail for the site yet (deploy-plan §5.2).
# If IT manages the VM with config management (IT-8), use this as the
# reference for what to configure instead of running it.

set -euo pipefail

case ${1:-} in
    "") ;;
    -h | --help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
esac

[[ $EUID -eq 0 ]] || { echo "run as root (sudo)" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
apache_src=$(cd "$here/../apache" && pwd)
crt=/etc/letsencrypt/live/cmip.whoi.edu
say() { echo "== $*"; }

say "mount and certificate"
mountpoint -q /vast/cmip6 ||
    { echo "/vast/cmip6 is not mounted (docs/vm-spec.md §3)" >&2; exit 1; }
findmnt -no OPTIONS /vast/cmip6 | tr ',' '\n' | grep -qx ro ||
    { echo "/vast/cmip6 is not mounted read-only (docs/vm-spec.md §3)" >&2; exit 1; }
[[ -f $crt/fullchain.pem && -f $crt/privkey.pem ]] ||
    { echo "no certificate in $crt (IT-9)" >&2; exit 1; }

say packages
apt-get update -q
DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
    apache2 rsync python3 libapache2-mod-qos unattended-upgrades fail2ban

say "user cmipsite and /srv/cmip"
id cmipsite >/dev/null 2>&1 ||
    useradd --system --home-dir /srv/cmip --shell /usr/sbin/nologin cmipsite
install -d -o cmipsite -g www-data -m 2755 /srv/cmip /srv/cmip/releases
# scripts are root-owned so the pull job cannot change them
install -d -o root -g root -m 0755 /srv/cmip/bin
install -o root -g root -m 0755 "$here/pull_site.sh" "$here/smoke_test.sh" /srv/cmip/bin/
runuser -u cmipsite -- test -r /vast/cmip6/site/LATEST ||
    echo "warning: cmipsite cannot read /vast/cmip6/site/LATEST (nothing published yet?)" >&2
runuser -u www-data -- test -r /vast/cmip6/data ||
    echo "warning: www-data cannot read /vast/cmip6/data" >&2

say apache
install -m 0644 "$apache_src/cmip.conf" /etc/apache2/sites-available/cmip.conf
a2enmod -q ssl headers ratelimit qos expires env deflate
a2dissite -q 000-default || true
a2ensite -q cmip
apachectl configtest

say "systemd timer"
install -m 0644 "$here/cmip-pull.service" "$here/cmip-pull.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cmip-pull.timer

say "first pull"
systemctl start cmip-pull.service ||
    echo "warning: pull failed; see journalctl -u cmip-pull" >&2

systemctl reload-or-restart apache2
say "done: current -> $(readlink /srv/cmip/current 2>/dev/null || echo 'none yet')"

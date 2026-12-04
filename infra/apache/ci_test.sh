#!/usr/bin/env bash
# Install infra/apache/cmip.conf on a DISPOSABLE Debian/Ubuntu host (the CI
# runner, or a throwaway container) and check it with real requests. Never run
# this on the VM: it overwrites /etc/apache2, /srv/cmip, /vast/cmip6 and the
# certificate directory with fakes.
#
#   sudo CI=true infra/apache/ci_test.sh <rendered site dir, e.g. site/_site>
#
# Checks (docs/deploy-plan.md §5.2 and §8, docs/vm-spec.md §4 and §6): config
# syntax; http redirects to https; pages served from the current release;
# /download/<path>.nc served from the fake store with byte ranges (206) and no
# compression; site JSON gzipped; listings, non-.nc files and symlinks in the store refused;
# path traversal refused; security and cache headers.

set -euo pipefail

[[ "${CI:-}" == true ]] || { echo "refusing: set CI=true on a disposable host" >&2; exit 1; }
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
site=$(cd "${1:?usage: ci_test.sh <rendered site dir>}" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
[[ -f $site/index.html ]] || { echo "no $site/index.html; render the site first" >&2; exit 1; }

if ! command -v apache2ctl >/dev/null || ! command -v curl >/dev/null || ! command -v openssl >/dev/null; then
    { apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q apache2 curl openssl; } >/dev/null
fi

# fake release, store, and certificate at the production paths
stamp=20260101T000000Z
rm -rf /srv/cmip && mkdir -p /srv/cmip/releases
cp -r "$site" /srv/cmip/releases/$stamp
ln -sfn /srv/cmip/releases/$stamp /srv/cmip/current
store=/vast/cmip6/data/cmip6/x
rm -rf /vast/cmip6 && mkdir -p $store /vast/cmip6/catalog
head -c 1000 /dev/urandom >$store/tas.nc
echo secret >$store/notes.txt
echo secret >/vast/cmip6/catalog/whoi_cmip6.csv
ln -s /etc/passwd $store/link.nc
crt=/etc/letsencrypt/live/cmip.whoi.edu
mkdir -p "$crt"
[[ -f "$crt/privkey.pem" ]] || openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
    -subj /CN=cmip.whoi.edu -keyout "$crt/privkey.pem" -out "$crt/fullchain.pem" 2>/dev/null

# modules as in the cmip.conf header (qos is optional: <IfModule>)
cp "$here/cmip.conf" /etc/apache2/sites-available/cmip.conf
a2enmod -q ssl headers ratelimit expires env alias mime deflate
a2dissite -q 000-default || true
a2ensite -q cmip
apache2ctl configtest
apache2ctl -k restart 2>/dev/null || apache2ctl -k start
sleep 1

fail=0
check() { # check <description> <expected> <actual>
    if [[ "$2" == "$3" ]]; then echo "ok    $1"; else echo "FAIL  $1: want '$2', got '$3'"; fail=1; fi
}
code() { curl -sk -o /dev/null -w '%{http_code}' "$@"; }
header() { # header <name> <url> [curl args]
    local name=$1 url=$2
    shift 2
    curl -skI "$@" "$url" | tr -d '\r' | sed -n "s/^$name: //Ip" | head -n 1
}

h=http://localhost
b=https://localhost
check "http redirects" 301 "$(code $h/browse.html)"
check "redirect target" https://cmip.whoi.edu/browse.html "$(header Location $h/browse.html)"

check "/ page" 200 "$(code $b/)"
check "/browse.html" 200 "$(code $b/browse.html)"
check "site data (data/site_config.json)" 200 "$(code $b/data/site_config.json)"
check "site data gzipped" gzip "$(header Content-Encoding $b/data/site_config.json -H 'Accept-Encoding: gzip')"
check "no site listing" 403 "$(code $b/data/)"

nc=$b/download/cmip6/x/tas.nc
check ".nc download" 200 "$(code "$nc")"
check ".nc range request" 206 "$(code -r 0-99 "$nc")"
check ".nc content type" application/x-netcdf "$(header Content-Type "$nc")"
check ".nc not compressed" "" "$(header Content-Encoding "$nc" -H 'Accept-Encoding: gzip')"
check "/download/ listing" 403 "$(code $b/download/)"
check "store dir listing" 403 "$(code $b/download/cmip6/x/)"
check "non-.nc store file" 403 "$(code $b/download/cmip6/x/notes.txt)"
check "symlink in store" 403 "$(code $b/download/cmip6/x/link.nc)"
# resolves to /catalog/... in the site docroot, not the store
check "traversal to catalog" 404 "$(code --path-as-is $b/download/../catalog/whoi_cmip6.csv)"
check "traversal to /etc" 400 "$(code --path-as-is $b/download/../../../etc/passwd.nc)"

check "HSTS" max-age=31536000 "$(header Strict-Transport-Security $b/)"
check "nosniff" nosniff "$(header X-Content-Type-Options $b/)"
check "Referrer-Policy" strict-origin-when-cross-origin "$(header Referrer-Policy $b/)"
check "CSP set" yes "$([[ -n "$(header Content-Security-Policy $b/)" ]] && echo yes || echo no)"
check "HTML cached 300 s" max-age=300 "$(header Cache-Control $b/browse.html)"

exit "$fail"

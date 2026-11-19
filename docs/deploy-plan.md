# Plan: make cmip.whoi.edu live

Date: 2026-11-06. Status: **in progress; decisions below made 2026-11-16.** Steps 6–8 of
`docs/static-site-plan.md` (tasks 4.1, 5.7, 5.8, 5.13, 6.2, 6.4).

**Approved (2026-11-16):** the VM **pulls** each build from VAST instead of HPC
pushing it over SSH (static-site-plan §2, A.2). No deploy key, no HPC-to-VM
connection (IT-10 goes away), and the VM runs only Apache and rsync. The push
variant is in the appendix; everything else is the same.

## 1. Overview

```
HPC nightly job (service account, fresh checkout of main)
  build_catalog.py -> check_catalog.py -> summarize_catalog.py -> quarto render
  publish_site.sh  -> /proj/cmip6/site/releases/<stamp>/ + BUILD_OK, then LATEST

VM (Ubuntu, Apache), VAST mounted read-only:
  /vast/cmip6      <- /proj/cmip6 (data)
  (site releases are at /vast/cmip6/site, same mount)
  pull_site.sh (every 15 min): copy new release -> smoke test -> staging -> current
  https://cmip.whoi.edu/       -> /srv/cmip/current
  https://cmip.whoi.edu/download/  -> /vast/cmip6/data (.nc only, no listing, rate limited)
  staging site                 -> /srv/cmip/staging (WHOI-only)

GitHub Actions: checks only.
```

Catalogs in the nightly job: the enabled ones, today `cmip6`, `20crv3`,
`era5`, `glorys12v1` and `soda3122` (`build_catalog.py --manifest`). The other
non-CMIP6 products are listed only (`docs/audit-runbook.md`, "Non-CMIP6
trees"); one enabled later in `manifests/catalogs.yaml` needs an HPC build and
`check_catalog.py` pass first. **How often the non-CMIP6 catalogs are checked
and rebuilt is undecided**: some may run on a schedule, some on demand, per
product. Until that is settled, nothing here assumes they are rebuilt nightly;
the summary uses each product's latest checked CSV. Generic products
(`builder: generic`: GLORYS, GREP, SODA, HYCOM, ECCO) need `--ncinfo` pointing at the
`check_nc.py` output for their tree (repeat it for several trees; `NCINFO`
in `slurm/build_catalog.sbatch` takes `:`-separated dirs); files with no
ncinfo row are left out
(invalid) until `check_nc.py` is re-run on them. `summarize_catalog.py` gets
one `--catalog` per enabled product's CSV plus `--products
manifests/catalogs.yaml` for the dataset pages' citations and the Other
holdings page. That page (`site/holdings.qmd`) lists the products that are
not catalogued; its file counts (`site/data/holdings.json`) come from
`summarize_other.py --site-json` and change only when the inventory is
re-run.

**Data updates** (found 2026-11-18). This plan rebuilds catalogs from what
is on the store. Fetching new data is separate: ERA5 has a monthly update
job (`slurm/update_product.sbatch`: plan, CDS download, checks, additions,
catalog check and promote; `docs/audit-runbook.md`, "Updating ERA5"). The
other products have no update plan yet: `docs/todo.md`, "Data updates".

## 2. Decisions

**Made 2026-11-16:**

- **Pull deploy** from `/proj/cmip6/site/` (below). The VM already mounts
  the whole `/proj/cmip6` export read-only at `/vast/cmip6`, so there is no
  separate `/vast/cmip-site` mount and no extra fstab line. Apache serves only
  `/vast/cmip6/data`, so `site/` is not web-reachable.
- **Builder:** Brett's HPC account for now; a service account later.
- **Manual builds for now:** Brett runs build and publish by hand; no
  `slurm/nightly.sbatch` or scheduled job yet. The VM pull timer is the only
  scheduled piece, and it does nothing until a new `LATEST` appears.
- **Access:** internal (`audience: internal` in `site/_variables.yml`; VAST
  paths shown). `infra/apache/cmip.conf` still has `Require all granted`;
  restrict it to WHOI ranges (**TBD**, ask IT) before announcing or pointing
  DNS at the VM.
- **TLS (IT-9):** `cmip.conf` reads the certificate from
  `/etc/letsencrypt/live/cmip.whoi.edu/`. The served certificate
  (2026-12-01) is issued by SSL.com and expires 2027-06-02, so it is not a
  Let's Encrypt certificate; who renews it, and how, is to confirm with IT.

**Release area** (written by `scripts/publish_site.sh`, read by
`infra/vm/pull_site.sh`):

```
/proj/cmip6/site/
  LATEST                    one line: newest complete release stamp
  releases/<UTC stamp>/     built site + BUILD_OK (stamp, commit, catalog
                            version, file count, sha256)
  releases/.tmp-<stamp>/    build in progress (hidden; ignored by the VM)
```

Order: copy to `.tmp-`, write `BUILD_OK`, rename, then write `LATEST`. Keep 14
on VAST and 7 on the VM.

**Still open:**

| Decision | ID | Blocks |
|---|---|---|
| WHOI IP ranges for internal access (PI-4 chosen: internal for now) | PI-4 | Access rules |
| VAST paths on the site | PI-5 | External build (§5.3) |
| Catalog path on VAST | C-4 | `catalog_path`, nightly job |
| Rate limits, security review | C-17 | Go-live |
| VM owner and patching | IT-8 | VM setup |
| Staging host name or port | — | VM setup |
| `_variables.yml` placeholders: `github_repo`, `help_email`, `catalog_path`, `https_prefix` (`https://cmip.whoi.edu/download`) | — | Rollout |
| Snapshot naming (not blocking) | C-12 | — |

## 3. Requests (drafts for Brett to send)

- **Storage:** `/proj/cmip6/site/` writable by the HPC account (group-readable).
  The VM already has `/proj/cmip6` read-only.
- **HPC:** (later; Brett's account until then) a service account for a nightly job (`scrontab` or cron), with
  outbound HTTPS to GitHub.
- **IT:** DNS for `cmip.whoi.edu`; firewall 443/80 per PI-4, SSH from admin
  hosts only; TLS certificate; staging name; security review (C-17); VM
  patching (IT-8); uptime monitoring; optional mail relay for alerts.

## 4. HPC

**Environment (project space, service account):**

- Quarto 1.10.19 (same as CI), `uv`, a repo clone used only for `git fetch`.
- GitHub read access: public repo or a read-only deploy key.

**Nightly build rules:**

- Build in a fresh checkout (`git worktree add --detach <tmp> origin/main`),
  so writing real `site/data/` never dirties the clone.
- Production settings (`catalog_version` = build date, `audience`,
  `catalog_path`, `https_prefix`) come from the build: a Quarto profile
  plus a production values file read by `write_site_config.py`.
- Notebooks are executed by the nightly render on HPC, where the catalog is
  reachable (fresh checkout, so no stale `_freeze/`). They are committed without
  outputs; CI renders with `--no-execute`.

**Code to write (in this repo):**

| File | Runs on | Does |
|---|---|---|
| `scripts/build_catalog.py` (4.1) | HPC | ecgtools scan -> catalog CSV + JSON with `master_id`, `size_bytes`; write temp, then rename |
| `scripts/check_catalog.py` | HPC | Fail on schema errors or large swings vs the last catalog (e.g. >5% fewer datasets). Report, never fix. `--vocabulary`: every variable of the catalog is in the store vocabulary. |
| `scripts/scan_var_attrs.py`, `scripts/build_vocab.py` (written 2026-11-23) | HPC | Store vocabulary `whoi_cmip_vocabulary.csv`, built after the catalogs: headers of one file per new variable key (`slurm/scan_var_attrs.sbatch`, cached in `runs/vocab`), then the merge with the committed official vocabularies (`slurm/build_vocab.sbatch`). Promoted to `live` with the catalogs; `summarize_catalog.py --vocab` writes the site's `variables.json`. `docs/audit-runbook.md` 8b. |
| `scripts/promote_catalog.py` | HPC | `catalog/next` -> `catalog/live`, one catalog per run (`--name whoi_<output>`). Dry run unless `--execute`. Refuses unless the `check_catalog.py` report (`--report`) exists, every check passed, and it is newer than the build; recomputes the dataset count against `live` (refuses a drop over `--max-drop`, default 5%, unless `--allow-drop`). Copies each file to a hidden temp name, then renames: CSV and `_invalid.parquet` first, JSON last. |
| `slurm/nightly.sbatch` | HPC | All steps, `set -euo pipefail`, `--mail-type=FAIL` |
| `scripts/publish_site.sh` | HPC | `_site/` -> `releases/<UTC stamp>/`; write `BUILD_OK` (stamp, commit, catalog version, file count, checksum), then `LATEST`. Keep 14. Dry run unless `--publish`. |
| `infra/vm/pull_site.sh` | VM | New `LATEST` with `BUILD_OK` -> rsync to `/srv/cmip/releases/<stamp>/`, check count, smoke test, switch `staging` symlink; promote to `current` unless `HOLD`. Keep 7. Also `--promote`, `--rollback <stamp>`. |
| `infra/vm/smoke_test.sh` | VM | Key pages exist; summary and config JSON parse; rows > 0; `vendor/` hashes match |
| `infra/vm/cmip-pull.{service,timer}` | VM | Every 15 min as `cmipsite`. The unit runs `/srv/cmip/bin/pull_site.sh` (copy `infra/vm/*.sh` there). |
| `infra/apache/cmip.conf` (5.13) | VM | §5.2, for IT review. `infra/apache/ci_test.sh` checks it with real requests on the CI runner. |
| `infra/vm/setup.sh` | VM | §5.1–5.2: packages, `cmipsite`, `/srv/cmip/bin`, vhost, timer. Idempotent; stops if the read-only mount or certificate is missing. |
| `docs/runbook-site.md` (6.4) | — | §7 |

**Status 2026-11-16:** `publish_site.sh`, `pull_site.sh`, `smoke_test.sh` and
the systemd units are written and were tested locally against a fake release
area (publish, pull, HOLD, promote, rollback, pruning, count mismatch, failed
smoke test, missing `BUILD_OK`). Not yet run on the VM or HPC at the time
(see 2026-11-17 and 2026-12-01 below). `vendor/` hash
check in the smoke test is not implemented.

**Status 2026-11-17:** first release (20261117T031034Z) built on HPC with
`slurm/build_site.sbatch` and pulled to the VM; it summarized only `cmip6` and
`20crv3`. `build_site.sbatch` now reads the enabled catalogs from
`manifests/catalogs.yaml` (`scripts/enabled_catalogs.py`; `CATALOGS=` still
overrides) and fails if a live CSV is missing. All five are in
`/proj/cmip6/catalog/live` (copied 2026-11-15). The Browse page's Python
snippet opens each dataset's own catalog (`whoi_<product>.json`, one block per
catalog for a mixed selection), and the Catalog page lists every catalog.

Tests (2026-12-01): `tests/test_deploy.py` runs `publish_site.sh`,
`pull_site.sh` and `smoke_test.sh` against temp dirs (publish, keep, HOLD,
promote, rollback, pruning, missing `BUILD_OK`, count mismatch, failed smoke
test, bad `LATEST`; the pull tests need GNU `mv`, so they run in CI, not on
macOS) and the production settings. CI also runs `shellcheck` on the shell
scripts and `infra/apache/ci_test.sh`.

**Production settings (2026-12-01):** `build_site.sbatch` builds in the
clone, not a fresh worktree. It writes `site/_production.yml` plus
`catalog_version` (date of the newest live catalog CSV) into
`site/_variables.yml` (`write_site_config.py --production`), renders with
`--profile production` (`site/_quarto-production.yml`), and restores
`_variables.yml` on exit.

**Status 2026-12-01:** rollout step 2 (§6) done on HPC and the VM.
`infra/vm/setup.sh` installed the repo `cmip.conf` (the VM copy had the CSP
header commented out for a test; the repo version adds `font-src 'self'
data:`) and the current `pull_site.sh`. `build_site.sbatch` published
20261201T155519Z (commit 3f12839, `catalog_version` 2026-11-20 from the
newest live CSV). The VM pulled it to staging and kept `current` under
`HOLD`, pruned the oldest release, and kept the live one. Promoted by hand,
rolled back to 20261124T171922Z and promoted again. §8 checks from a WHOI
workstation passed: http redirect, pages, a real `.nc` download with a
range request (206), no compression, listings and non-`.nc` refused,
traversal refused, catalog not reachable, HSTS, `nosniff`,
`Referrer-Policy`, CSP as in the repo, HTML cache, and Browse loads only
local scripts. Not checked: rate limits, off-site access, CSP errors in a
browser console. `HOLD` stays until step 6.

## 5. VM (Ubuntu 24.04+)

### 5.1 System

`sudo infra/vm/setup.sh` does §5.1 and §5.2 (except the firewall, fstab,
staging vhost and fail2ban jail) from a checkout on the VM. By hand:

```bash
sudo apt install apache2 rsync libapache2-mod-qos unattended-upgrades fail2ban
sudo a2enmod ssl headers ratelimit qos && sudo a2dissite 000-default
sudo useradd --system --home /srv/cmip --shell /usr/sbin/nologin cmipsite
sudo install -d -o cmipsite -g www-data -m 2755 /srv/cmip /srv/cmip/releases
```

- `/etc/fstab`: `/vast/cmip6` (whole `/proj/cmip6` export), `ro,nosuid,nodev,noexec`;
  done 2026-11-16 (`docs/vm-spec.md`).
  Check that `www-data` can read a `.nc` file and `cmipsite` can read releases.
- `ufw`: 443 and 80 per PI-4; 22 from admin hosts.

### 5.2 Apache

- `:80` redirects to `https://`.
- `/` -> `/srv/cmip/current`: `Options -Indexes SymLinksIfOwnerMatch`,
  `AllowOverride None`. Verify only the docroot symlink is followed.
- `/download` -> `/vast/cmip6/data`: `Options -Indexes -FollowSymLinks`,
  `Require all denied`, then allow `\.nc$` only. `application/x-netcdf`,
  range requests on, no compression.
- Rate limits (tune from logs): `mod_ratelimit` 20 MB/s per connection,
  `mod_qos` 10 connections per IP.
- Headers: HSTS, `nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`,
  CSP `default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'`
  (Quarto's OJS runtime and inline scripts need the `unsafe-*`).
- Cache: `vendor/`, `site_libs/` long; HTML and `data/` `max-age=300`.
- Staging: same, docroot `/srv/cmip/staging`, WHOI-only, `X-Robots-Tag: noindex`.
- Access per PI-4: `Require all granted`, or `Require ip <WHOI ranges from IT>`
  or WHOI SSO.
- fail2ban on the access log; agree log retention (logs hold IPs).

### 5.3 External build (if PI-5 says no VAST paths)

Drop `vast_prefix` from `site_config.json` when `audience: external`, make
the `vast_prefix` text on `about`, `access`, `catalog`, `index` depend on the
audience, and give external users an HTTPS catalog instead of the prefix swap.

### 5.4 TLS

A certificate is installed in `/etc/letsencrypt/live/cmip.whoi.edu/`
(`infra/apache/cmip.conf` uses it). Checked 2026-12-01: the served
certificate is issued by SSL.com and expires 2027-06-02, not Let's Encrypt,
so `certbot` renewal does not apply. Open (IT-9): who renews it before
expiry, and that Apache is reloaded after.

## 6. Rollout

1. HPC dry runs with the sample catalog; then `publish_site.sh --publish`.
2. Staging only, manual promotion (`pull_site.sh --promote`); run §8 checks.
3. Real catalog when the reorganization allows (5.7); check size and load
   time at ~28k datasets (C-6).
4. IT security review (C-17).
5. DNS (6.2); production live. `cmip6.whoi.edu` untouched until 6.3.
6. After two clean weeks, automatic promotion (`HOLD` stops it).
7. Announcement (draft for Brett).

## 7. Operations

Full steps: `docs/runbook-site.md`.

- **Rollback:** `pull_site.sh --rollback <stamp>` (sets `HOLD`; remove to resume).
- **Page edits:** merge to `main`, live next night; urgent: run the job by hand.
- **Alerts:** Slurm mail on failure; build date older than 48 h (uptime check
  or HPC check); VM pull errors in `journalctl -u cmip-pull`.
- **Upgrades:** Quarto on HPC and CI together (recheck OJS library versions
  in `browse.qmd`); `vendor_js.py --update`; Ubuntu via unattended-upgrades.
- **Disk:** tens of MB per release; 14 on VAST, 7 on the VM.
- **Logs:** usage summaries from Apache logs (static-site-plan §4.9).

## 8. Go-live checks

- Headers present; `http://` redirects.
- A dataset page's `.nc` link downloads; `curl -r 0-99` returns 206.
- `/download/` directory and non-`.nc` file return 403.
- Rate limits trigger.
- Headless Chrome: filters, counts, URL state, dataset links, no other hosts.
- Off-site access matches PI-4.
- Rollback and back works.
- A broken build leaves `LATEST` alone and the site on the last good release.

## Appendix: push variant

- No VAST site directory or `/vast/cmip-site` mount.
- `publish_site.sh` runs
  `rsync -a --delete --delay-updates _site/ cmipdeploy@cmip.whoi.edu:releases/<stamp>/`.
- VM user `cmipdeploy`, key limited in `authorized_keys`:
  `command="/usr/bin/rrsync -wo /srv/cmip/incoming",restrict ssh-ed25519 ...`.
  The VM timer still smoke-tests and switches symlinks, so the key can't
  change the live site directly.
- Needs IT-10 and protection of the key on HPC.

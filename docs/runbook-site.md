# Runbook: cmip.whoi.edu

Day-to-day operations for the static site. Design and setup:
`docs/deploy-plan.md` (task 6.4; §7 is the short version of this page);
VM requirements: `docs/vm-spec.md`.

- **HPC:** the repo clone builds and publishes with
  `slurm/build_site.sbatch`, submitted with `scripts/submit_site_build.sh`.
  Builds are run by hand; nothing is scheduled yet.
- **VAST:** releases in `/proj/cmip6/site` (`LATEST`, `releases/<stamp>/`,
  14 kept). The VM sees it read-only as `/vast/cmip6/site`.
- **VM:** `cmip-pull.timer` runs `/srv/cmip/bin/pull_site.sh` as `cmipsite`
  every 15 minutes. Releases in `/srv/cmip/releases/` (7 kept);
  `/srv/cmip/current` is live, `/srv/cmip/staging` is the newest pulled
  release, and `/srv/cmip/HOLD` stops automatic promotion.

On the VM, run the pull script as `cmipsite`:

```bash
pull() { sudo -u cmipsite /srv/cmip/bin/pull_site.sh "$@"; }
```

## Change a page

1. Preview locally: `uv run quarto preview site`.
2. Merge to `main` (CI must pass).
3. On HPC, in the clone:

   ```bash
   git pull && scripts/submit_site_build.sh
   ```

   The wrapper mails a failed build to `$CMIP_NOTIFY_EMAIL`. Set it once in
   `~/.bashrc` (`export CMIP_NOTIFY_EMAIL=<your address>`), not in the repo.
   Without it the wrapper warns and submits anyway: Slurm here has no mail
   domain, so failure mail without `--mail-user` reaches no one.

   The VM picks the release up within 15 minutes of the job ending (later
   if `HOLD` is set: see below). Check `https://cmip.whoi.edu/BUILD_OK`
   (stamp, commit, catalog version).

## Is it working?

On the VM:

```bash
ls -l /srv/cmip                                   # current, staging, HOLD
ls /srv/cmip/releases                             # pulled releases
cat /vast/cmip6/site/LATEST                       # newest published release
cat /srv/cmip/current/BUILD_OK                    # what is live
journalctl -u cmip-pull --since today             # pull log
systemctl list-timers cmip-pull.timer
```

`current` and `staging` should both point at the `LATEST` stamp unless
`HOLD` is set.

On HPC: `logs/site_<job>.log`; Slurm mails `$CMIP_NOTIFY_EMAIL` on failure
(when submitted with `scripts/submit_site_build.sh`).

## Bad release

```bash
ls /srv/cmip/releases          # pick a stamp still on the VM (7 kept)
pull --rollback <stamp>        # switches current and sets HOLD
```

With `HOLD` set, new releases are still pulled to `staging` but do not go
live. Fix on `main` and run the site build, then check the new staging
release (`/srv/cmip/staging/`) and:

```bash
pull --promote                 # staging -> current; HOLD stays
sudo rm /srv/cmip/HOLD         # resume automatic promotion
```

To stop updates without rolling back, create the file:
`sudo -u cmipsite touch /srv/cmip/HOLD`.

## A release failed its checks

`pull_site.sh` refuses a release when `BUILD_OK` is missing, the file count
differs from `BUILD_OK`, or the smoke test fails (`infra/vm/smoke_test.sh`:
key pages present, `site_config.json` complete, catalog summary has rows).
The reason is in `journalctl -u cmip-pull`; the copy is deleted and the site
stays on the previous release. The timer retries the same release every 15
minutes and fails each time until a new build is published, so fix the cause
and run a new build. To retry after a transient VAST problem, wait for the
next timer run or start it now: `sudo systemctl start cmip-pull.service`.

## A build failed on HPC

Nothing changes on the site: `LATEST` is written only after a complete
release. Read `logs/site_<job>.log`, fix, and re-run. Common causes:

- A live catalog CSV is missing for an enabled product in
  `manifests/catalogs.yaml` (`missing /proj/cmip6/catalog/live/whoi_<name>.csv`).
  Promote it or pass `CATALOGS=` (see the header of `build_site.sbatch`).
- No store vocabulary in `catalog/live`: the build continues with a warning,
  and the variable search and Variables page are empty.
- Quarto on `PATH` (`$HOME/opt/quarto/bin`) differs from the version CI uses
  (`.github/workflows/check.yml`).
- `ERROR: Directory not empty (os error 39): remove .../site/_site` (jobs
  before 2026-12-04): Quarto's cleanup of `site/_site` on VAST NFS failed
  intermittently, about one render in eight. The job now renders into a fresh
  folder on the node's local disk and does not touch `site/_site`. If it shows
  up again for another folder, re-run.
- A `warning: could not remove .../releases/<stamp>` after `published` is the
  same NFS problem in pruning old releases. The release is fine; the next
  publish retries the prune.

The job writes production values into `site/_variables.yml` for the render
and restores it when it exits. If a job was killed, check
`git diff site/_variables.yml` in the clone and restore the file if needed.

## Alerts and checks

- Slurm mail on a failed build (to `$CMIP_NOTIFY_EMAIL`, via
  `scripts/submit_site_build.sh`).
- Pull failures: `journalctl -u cmip-pull` (no mail yet).
- Not set up yet (deploy-plan §7): uptime monitor on `/`, alert when
  `BUILD_OK` is older than 48 hours, certificate expiry.

## Upgrades

- **OS:** unattended-upgrades (IT-8: who patches the VM is open).
- **Quarto:** together in `.github/workflows/check.yml`, on HPC
  (`$HOME/opt/quarto`), and in `site/README.md`, `site/_quarto.yml` and
  `site/vendor/vendor.yml` comments. Recheck the OJS library versions in
  `browse.qmd`, then `uv run scripts/vendor_js.py --update`.
- **Certificate:** read from `/etc/letsencrypt/live/cmip.whoi.edu/`, but
  issued by SSL.com (expires 2027-06-02; checked 2026-12-01), so it does not
  renew itself. Who renews it is open (IT-9). Check the expiry with
  `echo | openssl s_client -connect cmip.whoi.edu:443 2>/dev/null | openssl x509 -noout -enddate`;
  after a new certificate, `sudo apachectl configtest && sudo systemctl reload apache2`.
- **VM config:** edit under `infra/`, merge (CI runs `infra/apache/ci_test.sh`
  on the Apache config), update a checkout on the VM, then
  `sudo infra/vm/setup.sh`.
- **Compression:** site JSON (`data/`) is gzipped by `mod_deflate` (the
  catalog summary is ~17 MB raw, ~0.5 MB gzipped). Check with
  `curl -sI -H 'Accept-Encoding: gzip' https://cmip.whoi.edu/data/catalog_summary.json | grep -i content-encoding`.

## Disk

Tens of MB per release: 14 on VAST (`KEEP` in `scripts/publish_site.sh`),
7 on the VM (`KEEP` in `infra/vm/pull_site.sh`; releases in use are never
removed).

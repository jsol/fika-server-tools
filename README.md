# fika-server-tools

Small operations tools for a self-hosted server, as one Debian package. Each
tool comes with its own systemd units; nothing is enabled on install, and
the site's configuration (which data, which buckets, which noise to ignore)
lives outside the package.

| Tool | What | Configure | Enable |
| --- | --- | --- | --- |
| server-backup | nightly, encrypted backups to AWS S3 | `/etc/server-backup/backup.conf`, `/etc/server-backup/credentials/` | `server-backup.timer` |
| server-monitor | push messages (ntfy) for failed units, journal errors, a daily summary | `/etc/server-monitor/monitor.conf`, `rules.conf`, `ntfy-token` | `server-monitor-watch.service`, `server-monitor-digest.timer` |

Examples: `/usr/share/fika-server-tools/`. Both are Python 3, standard
library only (server-backup also needs rclone), in
`/usr/lib/fika-server-tools/`; run them with `python3 PATH COMMAND`.

## server-backup

`server_backup.py` (its docstring has the full config reference):

- **What:** `[sqlite NAME]` databases (`VACUUM INTO`, while in use),
  `[directory NAME]` directories as tar files (with `stop`/`start` units
  around the copy), `[garage-meta NAME]` Garage's metadata, and the
  `[garage]` buckets (only new and changed objects).
- **Where:** an S3 bucket in AWS, encrypted with rclone's crypt (contents
  and names): `state/daily/DATE/` every night, `state/monthly/MONTH/` once a
  month (expire them with lifecycle rules), `buckets/NAME/`. It never
  deletes anything there (`rclone copy`, never `sync`), so its AWS user needs
  no delete permission.
- **How:** `server-backup.service` runs the snapshot as root
  (`ExecStartPre=+`) into a private staging directory, and the upload as a
  dynamic user. Secrets are files in `/etc/server-backup/credentials/`
  (`aws-access-key-id`, `aws-secret-access-key`, `crypt-password`,
  `crypt-salt`, and with `[garage]`: `garage-access-key-id`,
  `garage-secret-access-key`), loaded as systemd credentials.
- **Restore:** `sudo python3 /usr/lib/fika-server-tools/server_backup.py
  rclone lsd backup:state/daily` and other rclone commands, with the
  backup's remotes.
- **Check a config:** `python3 /usr/lib/fika-server-tools/server_backup.py check`.

## server-monitor

`server_monitor.py`:

- **A unit failed:** add `OnFailure=notify-failure@%N.service` to the units
  to watch (e.g. a top-level drop-in, `/etc/systemd/system/service.d/`, for
  every service). One message, then a reminder with a count at most every
  6 hours.
- **Errors in the journal** (`server-monitor-watch.service`): batched per
  unit, at most one message per unit per hour; noise in `rules.conf`
  (`ignore` or `count`).
- **A daily summary** (`server-monitor-digest.timer`, 07:30).
- Posts to ntfy over its Unix socket with a token (credential `ntfy_token`
  from `/etc/server-monitor/ntfy-token`). Its units run as one shared
  dynamic user in the groups `systemd-journal` and `_ntfy`.
- **Check the rules:** `python3 /usr/lib/fika-server-tools/server_monitor.py check-rules`.

## Development

```sh
python3 -m unittest discover -s tests -v
~/git/github.com/jsol/deb-tools/build-deb.sh --lint   # dist/fika-server-tools_*.deb
```

Releases: push a version tag; `.github/workflows/deb.yml` runs the tests,
then builds and publishes the package with
[deb-tools](https://github.com/jsol/deb-tools).

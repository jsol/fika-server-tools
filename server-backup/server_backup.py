"""server-backup: a server's important data, encrypted, to an S3 bucket in AWS.

    server-backup snapshot   consistent copies of the configured sources into
                             the staging directory (as root: ExecStartPre=+)
    server-backup upload     staging and the configured Garage buckets to AWS
                             with rclone, encrypted on the way (as the unit's
                             dynamic user)
    server-backup check      check the config file
    server-backup rclone ... rclone with the backup's remotes (aws:, backup:,
                             garage:), as root, for looking around and restoring

Run as: python3 /usr/lib/fika-server-tools/server_backup.py COMMAND (server-backup.service
does). The config, /etc/server-backup/backup.conf, has one section per kind of
data:

    [backup]                    where it goes
    aws_bucket = my-backup-bucket
    aws_region = eu-north-1
    storage_class = GLACIER_IR          # buckets and monthly snapshots
    daily_storage_class = STANDARD      # nightly snapshots (no minimum storage time)

    [garage]                    S3 buckets to copy (only new and changed objects)
    endpoint = https://s3.example.com
    buckets = photos files

    [sqlite NAME]               a SQLite database: VACUUM INTO, while in use
    path = /var/lib/app/app.db

    [directory NAME]            a directory as a tar file
    path = /var/lib/app
    stop = app.socket app.service       # optional: stopped during the copy
    start = app.socket                  # what to start again (default: stop)

    [garage-meta NAME]          Garage's metadata: "garage meta snapshot" plus
    path = /var/lib/garage/meta         the node's key and layout files
    command = garage-admin meta snapshot

Where it goes in the bucket (encrypted with rclone crypt: contents and names):
    state/daily/YYYY-MM-DD/   the snapshots, every night (expire them after 14
                              days with a lifecycle rule)
    state/monthly/YYYY-MM/    the snapshots, first good night of each month
                              (expire after 12 months)
    buckets/NAME/             each Garage bucket; nothing is ever deleted
Secrets: files in /etc/server-backup/credentials/ (root, 0600), which the
unit loads as systemd credentials: aws-access-key-id, aws-secret-access-key,
crypt-password, crypt-salt, and garage-access-key-id, garage-secret-access-key
when [garage] is set. Standard library and rclone.
"""
import configparser
import datetime
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

CONF_FILE = Path(os.environ.get("SERVER_BACKUP_CONF", "/etc/server-backup/backup.conf"))
CREDENTIALS_FILES = Path(os.environ.get("SERVER_BACKUP_CREDENTIALS", "/etc/server-backup/credentials"))
RCLONE = os.environ.get("SERVER_BACKUP_RCLONE", "rclone")
SYSTEMCTL = os.environ.get("SERVER_BACKUP_SYSTEMCTL", "systemctl")

BACKUP_DEFAULTS = {"aws_region": "eu-north-1", "storage_class": "GLACIER_IR",
                   "daily_storage_class": "STANDARD"}
SOURCE_KEYS = {
    "sqlite": {"path"},
    "directory": {"path", "stop", "start"},
    "garage-meta": {"path", "command", "keep"},
}
AWS_CREDENTIALS = ["aws-access-key-id", "aws-secret-access-key", "crypt-password", "crypt-salt"]
GARAGE_CREDENTIALS = ["garage-access-key-id", "garage-secret-access-key"]

# Under systemd, a "<N>" prefix sets the journal priority (3 error, 4 warning, 5 notice).
IN_JOURNAL = "JOURNAL_STREAM" in os.environ


def log(msg, priority=6):
    prefix = f"<{priority}>" if IN_JOURNAL else ""
    print(prefix + msg, file=sys.stderr if priority <= 4 else sys.stdout, flush=True)


class Error(Exception):
    pass


# --- config ---------------------------------------------------------------------------

class Config:
    """The parsed config: .backup and .garage (dicts) and .sources [(type, name, dict)]."""

    def __init__(self, backup, garage, sources):
        self.backup, self.garage, self.sources = backup, garage, sources

    @property
    def buckets(self):
        return self.garage.get("buckets", "").split()


def load_config(path=None):
    path = Path(path or CONF_FILE)
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#",))
    try:
        if not cp.read(path):
            raise Error(f"{path}: cannot read it")
    except configparser.Error as e:
        raise Error(f"{path}: {e}") from None
    backup, garage, sources, names = dict(BACKUP_DEFAULTS), {}, [], set()
    for section in cp.sections():
        values = dict(cp[section])
        kind, _, name = section.partition(" ")
        name = name.strip()
        if section == "backup":
            unknown = set(values) - {"aws_bucket", *BACKUP_DEFAULTS}
            backup.update(values)
        elif section == "garage":
            unknown = set(values) - {"endpoint", "buckets", "region"}
            garage = values
            if not garage.get("endpoint"):
                raise Error(f"{path}: [garage] needs endpoint")
        elif kind in SOURCE_KEYS:
            if not name or "/" in name or name in names:
                raise Error(f"{path}: [{section}]: needs a unique name without /")
            unknown = set(values) - SOURCE_KEYS[kind]
            if kind != "garage-meta" and not values.get("path"):
                raise Error(f"{path}: [{section}] needs path")
            names.add(name)
            sources.append((kind, name, values))
        else:
            raise Error(f"{path}: unknown section [{section}] (backup, garage, sqlite NAME, "
                        "directory NAME, garage-meta NAME)")
        if unknown:
            raise Error(f"{path}: [{section}]: unknown keys {', '.join(sorted(unknown))}")
    return Config(backup, garage, sources)


def staging_dir():
    cache = os.environ.get("CACHE_DIRECTORY")
    if not cache:
        raise Error("no $CACHE_DIRECTORY: run through server-backup.service")
    return Path(cache) / "staging"


# --- snapshot (root) ------------------------------------------------------------------

def snapshot_sqlite(name, opts, out):
    """VACUUM INTO: a consistent copy while the database is in use (it only
    reads). Opened read-write: read-only fails on a WAL database whose -shm
    file is missing (the app not running); files SQLite creates go back to
    the database's owner."""
    db = Path(opts["path"])
    if not db.exists():
        log(f"{db} does not exist; skipping {name}", 4)
        return None
    owner = db.stat()
    target = out / f"{name}.db"
    target.unlink(missing_ok=True)
    con = sqlite3.connect(db)
    try:
        con.execute("VACUUM INTO ?", (str(target),))
    finally:
        con.close()
        for side in (db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
            if side.exists() and side.stat().st_uid != owner.st_uid:
                os.chown(side, owner.st_uid, owner.st_gid)
    return target


def snapshot_directory(name, opts, out):
    """A tar file, with the units in "stop" stopped meanwhile and those in
    "start" (default: the same) started again, also when the copy fails.
    Stop a socket-activated service's socket too, or the next request
    starts it again in the middle of the copy."""
    src = Path(opts["path"])
    if not src.exists():
        log(f"{src} does not exist; skipping {name}", 4)
        return None
    stop = opts.get("stop", "").split()
    start = opts.get("start", "").split() or stop
    target = out / f"{name}.tar"
    if stop:
        subprocess.run([SYSTEMCTL, "stop", *stop], check=True)
    try:
        with tarfile.open(target, "w") as tar:
            tar.add(src.resolve(), arcname=name)
    finally:
        if start:
            subprocess.run([SYSTEMCTL, "start", *start], check=True)
    return target


def snapshot_garage_meta(name, opts, out):
    """A fresh "garage meta snapshot" plus the node's own files (key,
    layout), not the live database; the oldest snapshots beyond "keep"
    (default 2) are removed from Garage's snapshot directory."""
    meta = Path(opts.get("path", "/var/lib/garage/meta"))
    if not meta.exists():
        log(f"{meta} does not exist; skipping {name}", 4)
        return None
    subprocess.run(opts.get("command", "garage-admin meta snapshot").split(), check=True,
                   stdout=subprocess.DEVNULL)
    snapdir = meta / "snapshots"
    snaps = sorted(snapdir.iterdir(), key=lambda p: p.stat().st_mtime) if snapdir.exists() else []
    if not snaps:
        raise Error(f"the snapshot command left nothing in {snapdir}")
    target = out / f"{name}.tar"
    with tarfile.open(target, "w") as tar:
        tar.add(snaps[-1], arcname=f"{name}/snapshot/{snaps[-1].name}")
        for f in sorted(meta.iterdir()):
            if f.is_file() and not f.name.startswith("db."):
                tar.add(f, arcname=f"{name}/{f.name}")
    for old in snaps[:-int(opts.get("keep", 2))]:
        shutil.rmtree(old) if old.is_dir() else old.unlink()
    return target


SNAPSHOTS = {"sqlite": snapshot_sqlite, "directory": snapshot_directory,
             "garage-meta": snapshot_garage_meta}


def cmd_snapshot(conf):
    out = staging_dir()
    owner = out.parent.stat()  # the dynamic user systemd made the cache directory for
    out.mkdir(mode=0o700, exist_ok=True)
    errors = []
    for kind, name, opts in conf.sources:
        try:
            path = SNAPSHOTS[kind](name, opts, out)
            if path:
                log(f"snapshot: {name} -> {path.name} ({path.stat().st_size // 1024} KiB)")
        except Exception as e:  # one failed copy must not stop the others
            errors.append(f"{name}: {e}")
            log(f"snapshot of {name} failed: {e}", 3)
    # Root made these; the upload runs as the unit's dynamic user.
    for p in [out, *out.iterdir()]:
        os.chown(p, owner.st_uid, owner.st_gid)
        os.chmod(p, 0o700 if p.is_dir() else 0o600)
    if errors:
        raise Error("snapshot incomplete: " + "; ".join(errors))
    return 0


# --- upload (dynamic user) ------------------------------------------------------------

def read_credentials(conf, allow_files=False):
    """From systemd: the unit loads the directory /etc/server-backup/credentials
    (LoadCredential=backup:DIR), each file as the credential "backup_FILE".
    For "rclone" by hand as root: from that directory itself."""
    d, prefix = os.environ.get("CREDENTIALS_DIRECTORY"), "backup_"
    if not d and allow_files:
        d, prefix = str(CREDENTIALS_FILES), ""
    if not d:
        raise Error("no $CREDENTIALS_DIRECTORY: run through server-backup.service")
    creds = {}
    for name in AWS_CREDENTIALS + (GARAGE_CREDENTIALS if conf.garage else []):
        try:
            creds[name] = (Path(d) / (prefix + name)).read_text().strip()
        except OSError as e:
            raise Error(f"credential {name}: {e}") from None
    return creds


def obscure(secret):
    """rclone's config wants crypt passwords "obscured" (rclone obscure)."""
    r = subprocess.run([RCLONE, "obscure", "-"], input=secret, capture_output=True, text=True)
    if r.returncode != 0:
        raise Error(f"rclone obscure: {r.stderr.strip()}")
    return r.stdout.strip()


def rclone_config(conf, creds, obscure=obscure):
    b = conf.backup
    if not b.get("aws_bucket") or b["aws_bucket"] == "CHANGE_ME":
        raise Error("aws_bucket is not set in [backup]")
    text = f"""[aws]
type = s3
provider = AWS
access_key_id = {creds['aws-access-key-id']}
secret_access_key = {creds['aws-secret-access-key']}
region = {b['aws_region']}
storage_class = {b['storage_class']}
no_check_bucket = true

[backup]
type = crypt
remote = aws:{b['aws_bucket']}
password = {obscure(creds['crypt-password'])}
password2 = {obscure(creds['crypt-salt'])}
"""
    if conf.garage:
        text += f"""
[garage]
type = s3
provider = Other
endpoint = {conf.garage['endpoint']}
region = {conf.garage.get('region', 'garage')}
force_path_style = true
access_key_id = {creds['garage-access-key-id']}
secret_access_key = {creds['garage-secret-access-key']}
"""
    return text


def write_rclone_config(conf, by_hand=False):
    """The config with the secrets, in the unit's private runtime directory;
    by hand, in a private temporary directory removed at exit."""
    run_dir = os.environ.get("RUNTIME_DIRECTORY")
    if not run_dir:
        if not by_hand:
            raise Error("no $RUNTIME_DIRECTORY: run through server-backup.service")
        import atexit
        run_dir = tempfile.mkdtemp(prefix="server-backup-")  # mode 0700
        atexit.register(shutil.rmtree, run_dir, True)
    path = Path(run_dir) / "rclone.conf"
    text = rclone_config(conf, read_credentials(conf, allow_files=by_hand))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    return path


def rclone_base(config):
    cache = os.environ.get("CACHE_DIRECTORY", tempfile.gettempdir())
    return [RCLONE, "--config", str(config), "--cache-dir", f"{cache}/rclone"]


def rclone(config, *args):
    return subprocess.run([*rclone_base(config), "--stats-log-level", "NOTICE", *args]).returncode


def rclone_lines(config, *args):
    """rclone's output, one item per line (for lsf); a path not made yet is empty."""
    r = subprocess.run([*rclone_base(config), *args], capture_output=True, text=True)
    if r.returncode != 0:
        if "directory not found" in r.stderr:
            return []
        raise Error(f"rclone {' '.join(args)}: {r.stderr.strip()[-300:]}")
    return [line.strip().rstrip("/") for line in r.stdout.splitlines() if line.strip()]


COPY_FLAGS = [
    # Objects carry their upload time; never rewrite metadata in place (a
    # server-side copy) and never delete anything: always "copy", never "sync".
    "--no-update-modtime",
    "--transfers", "4",
    "--retries", "5",
    "--low-level-retries", "20",
    "--stats", "1m",
    "--stats-one-line",
]


def upload_state(conf, config, staging, now):
    """The night's snapshots in two tiers; returns the tiers that failed."""
    failed = []
    day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
    if rclone(config, "copy", str(staging), f"backup:state/daily/{day}", *COPY_FLAGS,
              "--s3-storage-class", conf.backup["daily_storage_class"]):
        failed.append("state/daily")
    else:
        log(f"uploaded the snapshots to state/daily/{day}", 5)
    try:
        have_month = month in rclone_lines(config, "lsf", "--dirs-only", "backup:state/monthly")
    except Error as e:
        log(f"cannot list state/monthly: {e}", 3)
        return failed + ["state/monthly"]
    if not have_month:
        if rclone(config, "copy", str(staging), f"backup:state/monthly/{month}", *COPY_FLAGS):
            failed.append("state/monthly")
        else:
            log(f"uploaded the snapshots to state/monthly/{month}", 5)
    return failed


def cmd_upload(conf, now=None):
    config = write_rclone_config(conf)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    errors = []
    staging = staging_dir()
    if staging.exists() and any(staging.iterdir()):
        failed = upload_state(conf, config, staging, now)
        errors += failed
        if not failed:
            for f in staging.iterdir():
                f.unlink()
    elif conf.sources:
        log("no snapshots to upload", 4)
    for bucket in conf.buckets:
        if rclone(config, "copy", f"garage:{bucket}", f"backup:buckets/{bucket}", *COPY_FLAGS):
            errors.append(bucket)
        else:
            log(f"bucket {bucket} is backed up", 5)
    if errors:
        raise Error("upload failed for: " + ", ".join(errors))
    return 0


def cmd_check(conf):
    for kind, name, opts in conf.sources:
        print(f"{kind} {name}: {opts.get('path', '(default path)')}")
    for bucket in conf.buckets:
        print(f"bucket {bucket}")
    print(f"-> s3 bucket {conf.backup.get('aws_bucket', '(not set)')} ({conf.backup['aws_region']})")
    return 0


def cmd_rclone(conf, args):
    config = write_rclone_config(conf, by_hand=True)
    return rclone(config, *args)


def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if len(argv) >= 2 else 2
    try:
        conf = load_config()
        if argv[1] == "snapshot":
            return cmd_snapshot(conf)
        if argv[1] == "upload":
            return cmd_upload(conf)
        if argv[1] == "check":
            return cmd_check(conf)
        if argv[1] == "rclone":
            return cmd_rclone(conf, argv[2:])
    except Error as e:
        log(str(e), 3)
        return 1
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

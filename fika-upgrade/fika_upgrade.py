"""fika-upgrade: refresh only apt.fika.dev, and upgrade the installed packages
that come from it.

    python3 /usr/lib/fika-server-tools/fika_upgrade.py

Run every 30 minutes by fika-upgrade.timer, so a release of our own software
reaches the server soon, while the distribution's mirrors are only asked on
their own, kinder schedule (Ubuntu: apt-daily.timer twice a day, upgrades
by unattended-upgrades at ~06:00).

Only the repository's own index is fetched: the other sources' package lists
are kept as they are. The packages restart their own units on upgrade
(deb-tools' maintainer scripts), so needrestart is told to stay out of it.

Settings (environment): FIKA_UPGRADE_SOURCES, the repository's deb822 file
(default /etc/apt/sources.list.d/fika.sources); FIKA_UPGRADE_ORIGIN, the
Origin of its Release file (default fika.dev). Needs python3-apt.
"""
import os
import subprocess
import sys

SOURCES = os.environ.get("FIKA_UPGRADE_SOURCES", "/etc/apt/sources.list.d/fika.sources")
ORIGIN = os.environ.get("FIKA_UPGRADE_ORIGIN", "fika.dev")
# Wait for apt-daily or a person holding the apt/dpkg locks instead of failing.
WAIT = ["-o", "DPkg::Lock::Timeout=900"]


def log(msg, priority=6):
    """A line for the journal; "<N>" sets its priority under systemd."""
    prefix = f"<{priority}>" if "JOURNAL_STREAM" in os.environ else ""
    print(prefix + msg, flush=True)


class Failed(Exception):
    pass


def run(cmd, runner=subprocess.run, **kw):
    r = runner(cmd, **kw)
    if r.returncode != 0:
        raise Failed(f"{cmd[0]} {cmd[1]} failed with exit code {r.returncode}")


def update_command(sources=SOURCES):
    """apt-get update for one source file only, keeping the other lists."""
    return ["apt-get", "update", "-qq", *WAIT,
            "-o", f"Dir::Etc::SourceList={sources}",
            "-o", "Dir::Etc::SourceParts=/nonexistent",
            "-o", "APT::Get::List-Cleanup=false"]


def upgradable(cache, origin=ORIGIN):
    """Installed packages whose candidate is newer and comes from origin."""
    return sorted(p.name for p in cache
                  if p.is_upgradable and any(o.origin == origin for o in p.candidate.origins))


def install_command(names):
    return ["apt-get", "install", "-y", "-qq", "--only-upgrade", *WAIT, "-o", "Dpkg::Use-Pty=0",
            "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold",
            *names]


def main(runner=subprocess.run, cache_factory=None):
    if not os.path.exists(SOURCES):
        log(f"{SOURCES} does not exist", 3)
        return 1
    if cache_factory is None:
        import apt  # python3-apt
        cache_factory = apt.Cache
    try:
        run(update_command(), runner)
        cache = cache_factory()
        names = upgradable(cache)
        if not names:
            return 0
        log("upgrading " + ", ".join(
            f"{n} {cache[n].installed.version} -> {cache[n].candidate.version}" for n in names), 5)
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_SUSPEND="1")
        run(install_command(names), runner, env=env)
    except Failed as e:
        log(str(e), 3)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""server-monitor: turns the systemd journal into a few phone notifications.

    server-monitor failed UNIT   a unit failed (run by notify-failure@.service,
                                 from OnFailure= on every service)
    server-monitor watch         follow the journal; errors that are not known
                                 noise are sent at once, batched per unit
    server-monitor digest        a daily summary of warnings and worse
    server-monitor send TITLE    send stdin as a message (for scripts)

Messages go to ntfy over its local Unix socket, authenticated with the
token from the systemd credential "ntfy_token". Repeated alerts for the same
unit are rate limited (state in $STATE_DIRECTORY), so a unit failing every
few minutes produces one message, then a reminder with a count.

Configuration: /etc/server-monitor/monitor.conf (KEY=value) and
/etc/server-monitor/rules.conf (noise to ignore or only count).
Standard library only.
"""
import collections
import fcntl
import fnmatch
import http.client
import json
import os
import re
import select
import shlex
import socket
import subprocess
import sys
import time

CONF_DIR = os.environ.get("SERVER_MONITOR_CONF", "/etc/server-monitor")
JOURNALCTL = os.environ.get("SERVER_MONITOR_JOURNALCTL", "journalctl")
SYSTEMCTL = os.environ.get("SERVER_MONITOR_SYSTEMCTL", "systemctl")

DEFAULTS = {
    "ntfy_socket": "/run/ntfy/ntfy.sock",
    "topic": "server",
    "error_repeat_minutes": "60",     # errors: at most one message per unit per hour
    "failure_repeat_minutes": "360",  # a unit failing again and again: every 6 h
    "batch_seconds": "30",            # collect a unit's errors this long first
    "digest_top": "25",
    "max_lines": "8",
}


def log(msg, priority=None):
    """To stderr; under systemd, a priority (3 = error) becomes the journal's."""
    prefix = f"<{priority}>" if priority is not None and "JOURNAL_STREAM" in os.environ else ""
    print(prefix + msg, file=sys.stderr, flush=True)


# --- configuration -------------------------------------------------------------

def load_config():
    conf = dict(DEFAULTS)
    path = os.path.join(CONF_DIR, "monitor.conf")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    conf[k.strip()] = v.strip()
    return conf


class Rule:
    """ignore UNIT-GLOB REGEX, or count "LABEL" UNIT-GLOB REGEX."""

    def __init__(self, action, unit_glob, regex, label=None):
        self.action, self.unit_glob, self.label = action, unit_glob, label
        self.regex = re.compile(regex)

    def matches(self, unit, message):
        return fnmatch.fnmatchcase(unit, self.unit_glob) and self.regex.search(message) is not None


def load_rules(path=None):
    path = path or os.path.join(CONF_DIR, "rules.conf")
    rules = []
    if not os.path.exists(path):
        return rules
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()
    for n, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            words = shlex.split(line)
            if words[0] == "ignore" and len(words) == 3:
                rules.append(Rule("ignore", words[1], words[2]))
            elif words[0] == "count" and len(words) == 4:
                rules.append(Rule("count", words[2], words[3], label=words[1]))
            else:
                raise ValueError("expected: ignore UNIT REGEX | count LABEL UNIT REGEX")
        except (ValueError, re.error) as e:
            raise SystemExit(f"{path}:{n}: {e}")
    return rules


def classify(rules, unit, message):
    """("ignore"|"count"|None, label)"""
    for r in rules:
        if r.matches(unit, message):
            return r.action, r.label
    return None, None


# --- journal entries ---------------------------------------------------------------

def unit_of(entry):
    if entry.get("_TRANSPORT") == "kernel":
        return "kernel"
    return entry.get("_SYSTEMD_UNIT") or entry.get("SYSLOG_IDENTIFIER") or entry.get("_COMM") or "?"


def message_of(entry):
    m = entry.get("MESSAGE", "")
    if isinstance(m, list):  # non-UTF-8 messages come as byte arrays
        m = bytes(b for b in m if isinstance(b, int)).decode("utf-8", "replace")
    return str(m).strip()


_NORMALIZE = [
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<ip>"),
    (re.compile(r"\b[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}\b", re.I), "<ip>"),
    (re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\d+"), "#"),
]


def normalize(message):
    """Messages that differ only in numbers, addresses or ids count as one."""
    for rx, repl in _NORMALIZE:
        message = rx.sub(repl, message)
    return message[:200]


def priority_of(entry):
    try:
        return int(entry.get("PRIORITY", 6))
    except ValueError:
        return 6


# --- ntfy ------------------------------------------------------------------------------

class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=10):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def token():
    d = os.environ.get("CREDENTIALS_DIRECTORY")
    if not d:
        raise SystemExit("no $CREDENTIALS_DIRECTORY: run through systemd (LoadCredential=ntfy_token:...)")
    with open(os.path.join(d, "ntfy_token"), encoding="utf-8") as f:
        return f.read().strip()


def send(conf, title, message, priority=3, tags=()):
    """Publish one message; returns True on success (never raises)."""
    body = json.dumps({
        "topic": conf["topic"], "title": title[:250], "message": message[:3800] or "(no details)",
        "priority": priority, "tags": list(tags),
    })
    for attempt in range(3):
        try:
            c = UnixHTTPConnection(conf["ntfy_socket"])
            c.request("POST", "/", body=body, headers={
                "Authorization": "Bearer " + token(), "Content-Type": "application/json"})
            r = c.getresponse()
            r.read()
            c.close()
            if r.status == 200:
                return True
            log(f"ntfy answered {r.status} for {title!r}")
            return False
        except OSError as e:
            log(f"ntfy unreachable ({e}), attempt {attempt + 1}")
            time.sleep(2 * (attempt + 1))
    return False


# --- rate limiting (shared by all commands) ---------------------------------------

class RateLimit:
    """Per-key "last sent" times and suppressed counts, in a locked JSON file."""

    def __init__(self, path):
        self.path = path

    def check(self, key, window_seconds, now=None):
        """(send?, suppressed since the last message sent)"""
        now = now or time.time()
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            try:
                state = json.loads(f.read() or "{}")
            except ValueError:
                state = {}
            s = state.get(key, {"last": 0, "suppressed": 0})
            if now - s["last"] >= window_seconds:
                suppressed = s["suppressed"]
                state[key] = {"last": now, "suppressed": 0}
                ok = True
            else:
                s["suppressed"] += 1
                state[key], ok, suppressed = s, False, 0
            # Forget keys untouched for a week.
            state = {k: v for k, v in state.items() if now - v["last"] < 7 * 86400 or v["suppressed"]}
            f.seek(0)
            f.truncate()
            f.write(json.dumps(state))
            return ok, suppressed

    def unsend(self, key):
        """A message that could not be delivered does not count as sent."""
        with open(self.path, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            try:
                state = json.loads(f.read() or "{}")
            except ValueError:
                return
            if key in state:
                state[key]["last"] = 0
                f.seek(0)
                f.truncate()
                f.write(json.dumps(state))


def ratelimit():
    return RateLimit(os.path.join(os.environ.get("STATE_DIRECTORY", "/var/lib/server-monitor"), "ratelimit.json"))


# --- commands ---------------------------------------------------------------------------

def cmd_failed(conf, unit):
    window = int(conf["failure_repeat_minutes"]) * 60
    key = "unit:" + unit
    ok, suppressed = ratelimit().check(key, window)
    if not ok:
        log(f"{unit} failed again; reminder rate limited")
        return 0
    lines = subprocess.run([JOURNALCTL, "-u", unit, "-n", "15", "-o", "short-iso", "--no-pager", "-q"],
                           capture_output=True, text=True).stdout.strip()
    result = subprocess.run([SYSTEMCTL, "show", "-p", "Result", "--value", unit],
                            capture_output=True, text=True).stdout.strip()
    head = f"Result: {result}." if result else ""
    if suppressed:
        head += f" Failed {suppressed} more time(s) since the last message."
    if not send(conf, f"{unit} failed", (head + "\n\n" + lines).strip(), priority=4, tags=["rotating_light"]):
        ratelimit().unsend(key)
        return 1
    return 0


def flush_unit(conf, unit, entries):
    """One message for a unit's batch of errors (or a counted suppression)."""
    key = "unit:" + unit
    ok, suppressed = ratelimit().check(key, int(conf["error_repeat_minutes"]) * 60)
    if not ok:
        return
    seen = collections.OrderedDict()
    worst = 6
    for e in entries:
        worst = min(worst, priority_of(e))
        k = normalize(message_of(e))
        if k in seen:
            seen[k][1] += 1
        else:
            seen[k] = [message_of(e), 1]
    max_lines = int(conf["max_lines"])
    body = [f"{n}× {m}" if n > 1 else m for m, n in list(seen.values())[:max_lines]]
    if len(seen) > max_lines:
        body.append(f"… and {len(seen) - max_lines} other kinds of messages")
    if suppressed:
        body.append(f"(+{suppressed} batch(es) of errors since the last message were not sent)")
    title = f"{unit}: {len(entries)} error{'s' if len(entries) > 1 else ''}"
    prio = 5 if worst <= 2 else 4
    if not send(conf, title, "\n".join(body), priority=prio, tags=["warning"]):
        ratelimit().unsend(key)


def cmd_watch(conf, rules):
    state = os.environ.get("STATE_DIRECTORY", "/var/lib/server-monitor")
    cursor = os.path.join(state, "cursor")
    args = [JOURNALCTL, "--follow", "--output=json", "--priority=err", "--cursor-file=" + cursor]
    if not os.path.exists(cursor):
        # First start: only what comes from now on. (Not --since=now:
        # journalctl refuses it together with --cursor-file.)
        args.append("--lines=0")
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, text=True, bufsize=1)
    batch_seconds = int(conf["batch_seconds"])
    pending = {}  # unit -> (first seen, entries)
    me = {"server-monitor-watch.service", "server-monitor-digest.service"}
    eof = False
    while not eof or pending:
        timeout = None
        if pending:
            timeout = max(0.0, min(t for t, _ in pending.values()) + batch_seconds - time.time())
        if not eof:
            ready, _, _ = select.select([proc.stdout], [], [], timeout)
            if ready:
                line = proc.stdout.readline()
                if not line:
                    eof = True
                else:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    unit = unit_of(entry)
                    if unit in me or unit.startswith("notify-failure@"):
                        continue
                    action, _ = classify(rules, unit, message_of(entry))
                    if action is None:
                        pending.setdefault(unit, (time.time(), []))[1].append(entry)
        now = time.time()
        for unit in [u for u, (t, _) in pending.items() if eof or now - t >= batch_seconds]:
            flush_unit(conf, unit, pending.pop(unit)[1])
    proc.stdout.close()
    code = proc.wait()
    if code != 0:
        log(f"journalctl {' '.join(args[1:])} exited with {code}", 3)
    return code


def cmd_digest(conf, rules, since="-24h"):
    out = subprocess.run([JOURNALCTL, "--since=" + since, "--priority=warning", "--output=json", "--no-pager", "-q"],
                         capture_output=True, text=True).stdout
    counters = collections.Counter()
    groups = collections.Counter()
    sample = {}
    errors = warnings = 0
    for line in out.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        unit, msg = unit_of(entry), message_of(entry)
        action, label = classify(rules, unit, msg)
        if action == "ignore":
            continue
        if action == "count":
            counters[label] += 1
            continue
        if priority_of(entry) <= 3:
            errors += 1
        else:
            warnings += 1
        key = (unit, normalize(msg))
        groups[key] += 1
        sample.setdefault(key, msg)
    failed = subprocess.run([SYSTEMCTL, "list-units", "--state=failed", "--plain", "--no-legend", "--no-pager"],
                            capture_output=True, text=True).stdout.splitlines()
    failed = [l.split()[0].lstrip("●*") for l in failed if l.strip()]
    failed = [u for u in failed if u]
    lines = []
    if failed:
        lines.append("Failed now: " + ", ".join(failed))
    if counters:
        lines.append("Counted: " + "; ".join(f"{label} {n}" for label, n in counters.most_common()))
    if groups:
        lines.append("")
        top = int(conf["digest_top"])
        for (unit, _), n in groups.most_common(top):
            lines.append(f"{n:>5}× {unit}: {sample[(unit, _)][:160]}")
        if len(groups) > top:
            lines.append(f"… and {len(groups) - top} other kinds of messages")
    quiet = not failed and not groups
    title = "Server: all quiet" if quiet else f"Server: {errors} errors, {warnings} warnings (24 h)"
    if quiet:
        lines.insert(0, "No errors or warnings apart from counted noise.")
    prio = 2 if quiet else (4 if failed else 3)
    return 0 if send(conf, title, "\n".join(lines), priority=prio, tags=["clipboard"]) else 1


def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if len(argv) >= 2 else 2
    conf = load_config()
    cmd = argv[1]
    if cmd == "failed" and len(argv) == 3:
        return cmd_failed(conf, argv[2])
    if cmd == "watch":
        return cmd_watch(conf, load_rules())
    if cmd == "digest":
        return cmd_digest(conf, load_rules())
    if cmd == "send" and len(argv) == 3:
        return 0 if send(conf, argv[2], sys.stdin.read().strip()) else 1
    if cmd == "check-rules":
        print(f"{len(load_rules())} rules OK")
        return 0
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

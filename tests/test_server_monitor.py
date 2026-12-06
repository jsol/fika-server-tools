"""Tests for server-monitor/server_monitor.py.

    python3 -m unittest discover -s tests -v

A fake ntfy listens on a Unix socket and records messages; fake journalctl
and systemctl print prepared output. The real rules.conf is used.
"""
import contextlib
import http.server
import io
import importlib.machinery
import importlib.util
import json
import os
import shutil
import socketserver
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..", "server-monitor")
SCRIPT = os.path.join(ROOT, "server_monitor.py")

loader = importlib.machinery.SourceFileLoader("server_monitor", SCRIPT)
spec = importlib.util.spec_from_loader("server_monitor", loader)
sm = importlib.util.module_from_spec(spec)
loader.exec_module(sm)


class FakeNtfy(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path):
        self.messages, self.status = [], 200

        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                server.messages.append({"auth": self.headers.get("Authorization"), **json.loads(body)})
                self.send_response(server.status)
                self.end_headers()

            def log_message(self, *a):
                pass

            def address_string(self):
                return "unix"

        super().__init__(path, Handler)


def entry(unit, msg, prio=3, **kw):
    e = {"_SYSTEMD_UNIT": unit, "MESSAGE": msg, "PRIORITY": str(prio)}
    if unit == "kernel":
        e = {"_TRANSPORT": "kernel", "MESSAGE": msg, "PRIORITY": str(prio)}
    e.update(kw)
    return e


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="smtest")
        d = self.dir
        for sub in ("conf", "creds", "state", "bin"):
            os.mkdir(os.path.join(d, sub))
        self.sock = os.path.join(d, "ntfy.sock")
        with open(os.path.join(d, "conf", "monitor.conf"), "w") as f:
            f.write(f"ntfy_socket = {self.sock}\ntopic = server\nbatch_seconds = 1\n")
        shutil.copy(os.path.join(ROOT, "rules.conf.example"), os.path.join(d, "conf", "rules.conf"))
        with open(os.path.join(d, "creds", "ntfy_token"), "w") as f:
            f.write("tk_test\n")
        self.journal = os.path.join(d, "journal.json")
        self.journal_args = os.path.join(d, "journal.args")
        self.failed_units = os.path.join(d, "failed.txt")
        open(self.failed_units, "w").close()
        self.write_bin("journalctl", f"""\
            #!/bin/sh
            echo "$@" >> {self.journal_args}
            case "$*" in
              *short-iso*) echo "2026-12-04T07:00:00 host app[1]: could not open database"; echo "2026-12-04T07:00:01 host systemd[1]: app.service: Failed" ;;
              *) cat {self.journal} ;;
            esac
            """)
        self.write_bin("systemctl", f"""\
            #!/bin/sh
            case "$*" in
              *Result*) echo exit-code ;;
              *list-units*) cat {self.failed_units} ;;
            esac
            """)
        os.environ.update(CREDENTIALS_DIRECTORY=os.path.join(d, "creds"), STATE_DIRECTORY=os.path.join(d, "state"))
        sm.CONF_DIR = os.path.join(d, "conf")
        sm.JOURNALCTL = os.path.join(d, "bin", "journalctl")
        sm.SYSTEMCTL = os.path.join(d, "bin", "systemctl")
        sm.time.sleep = lambda s: None  # no retry delays
        self.ntfy = FakeNtfy(self.sock)
        threading.Thread(target=self.ntfy.serve_forever, daemon=True).start()
        self.conf = sm.load_config()
        self.rules = sm.load_rules()

    def tearDown(self):
        self.ntfy.shutdown()
        self.ntfy.server_close()
        shutil.rmtree(self.dir)

    def write_bin(self, name, script):
        p = os.path.join(self.dir, "bin", name)
        with open(p, "w") as f:
            f.write(textwrap.dedent(script))
        os.chmod(p, 0o755)

    def set_journal(self, entries):
        with open(self.journal, "w") as f:
            f.write("\n".join(json.dumps(e) for e in entries) + "\n")

    # --- rules and normalising ---

    def test_real_rules(self):
        c = lambda u, m: sm.classify(self.rules, u, m)
        self.assertEqual(c("ssh.service", "error: maximum authentication attempts exceeded for root from 1.2.3.4 port 5 ssh2 [preauth]")[0], "count")
        self.assertEqual(c("ssh.service", "error: kex_exchange_identification: read: Connection reset by peer"), ("count", "SSH: failed login attempts"))
        self.assertEqual(c("kernel", "[UFW BLOCK] IN=enp3s0 OUT= SRC=1.2.3.4"), ("count", "firewall: blocked packets"))
        self.assertEqual(c("init.scope", "recording-relay.service: Failed with result 'exit-code'.")[0], "ignore")
        self.assertEqual(c("ssh.service", "fatal: Cannot bind any address."), (None, None))
        self.assertEqual(c("rootsy-archive.service", "panic: runtime error"), (None, None))

    def test_bad_rule_is_refused(self):
        p = os.path.join(self.dir, "bad.conf")
        with open(p, "w") as f:
            f.write("ignore only-two-words\n")
        with self.assertRaises(SystemExit):
            sm.load_rules(p)

    def test_normalize(self):
        self.assertEqual(sm.normalize("db error 12 from 10.0.0.1"), sm.normalize("db error 345 from 192.168.0.7"))
        self.assertNotEqual(sm.normalize("db error"), sm.normalize("disk full"))

    def test_binary_message(self):
        self.assertEqual(sm.message_of({"MESSAGE": list(b"hello \xff")}), "hello �")

    # --- rate limiting ---

    def test_ratelimit(self):
        rl = sm.RateLimit(os.path.join(self.dir, "state", "rl.json"))
        self.assertEqual(rl.check("k", 60, now=1000), (True, 0))
        self.assertEqual(rl.check("k", 60, now=1010), (False, 0))
        self.assertEqual(rl.check("k", 60, now=1020), (False, 0))
        self.assertEqual(rl.check("k", 60, now=1100), (True, 2))
        rl.unsend("k")
        self.assertEqual(rl.check("k", 60, now=1101), (True, 0))

    # --- failed units ---

    def test_failed(self):
        self.assertEqual(sm.cmd_failed(self.conf, "app.service"), 0)
        m = self.ntfy.messages[-1]
        self.assertEqual((m["title"], m["priority"], m["topic"], m["auth"]), ("app.service failed", 4, "server", "Bearer tk_test"))
        self.assertIn("Result: exit-code.", m["message"])
        self.assertIn("could not open database", m["message"])
        # Failing again right away: no second message.
        sm.cmd_failed(self.conf, "app.service")
        self.assertEqual(len(self.ntfy.messages), 1)

    def test_failed_while_ntfy_down_is_retried(self):
        self.ntfy.status = 500
        self.assertEqual(sm.cmd_failed(self.conf, "app.service"), 1)
        self.ntfy.status = 200
        self.assertEqual(sm.cmd_failed(self.conf, "app.service"), 0)  # not rate limited by the lost one
        self.assertEqual(len(self.ntfy.messages), 2)

    # --- watching the journal ---

    def test_watch(self):
        self.set_journal([
            entry("ssh.service", "error: maximum authentication attempts exceeded for root from 1.2.3.4 port 1 ssh2 [preauth]"),
            entry("rootsy-archive.service", "db error 12"),
            entry("rootsy-archive.service", "db error 13"),
            entry("rootsy-archive.service", "cannot write /var/lib/x"),
            entry("kernel", "EXT4-fs error (device sda1): bad block", prio=2),
            entry("init.scope", "recording-relay.service: Failed with result 'exit-code'."),
            entry("server-monitor-watch.service", "ntfy unreachable"),
        ])
        self.assertEqual(sm.cmd_watch(self.conf, self.rules), 0)
        by_title = {m["title"]: m for m in self.ntfy.messages}
        self.assertEqual(set(by_title), {"rootsy-archive.service: 3 errors", "kernel: 1 error"})
        self.assertIn("2× db error 12", by_title["rootsy-archive.service: 3 errors"]["message"])
        self.assertEqual(by_title["kernel: 1 error"]["priority"], 5)
        with open(self.journal_args) as f:
            args = f.read()
        self.assertIn("--priority=err", args)
        self.assertIn("--lines=0", args)  # first start: no backlog
        self.assertNotIn("--since", args)  # journalctl refuses it with --cursor-file

    def test_a_failing_journalctl_is_reported(self):
        # Like systemd 259's journalctl refusing --since with --cursor-file.
        self.write_bin("journalctl", """\
            #!/bin/sh
            echo "Please specify only one of --since=, --cursor=, --cursor-file=" >&2
            exit 1
            """)
        err = io.StringIO()
        with mock.patch.dict(os.environ, JOURNAL_STREAM="8:1"), contextlib.redirect_stderr(err):
            self.assertEqual(sm.cmd_watch(self.conf, self.rules), 1)
        self.assertIn("<3>journalctl --follow", err.getvalue())
        self.assertIn("exited with 1", err.getvalue())

    def test_watch_and_failed_share_the_limit(self):
        sm.cmd_failed(self.conf, "rootsy-archive.service")
        self.set_journal([entry("rootsy-archive.service", "db error 12")])
        sm.cmd_watch(self.conf, self.rules)
        self.assertEqual([m["title"] for m in self.ntfy.messages], ["rootsy-archive.service failed"])

    # --- daily summary ---

    def test_digest(self):
        with open(self.failed_units, "w") as f:
            f.write("recording-relay.service loaded failed failed Relay v1.2 for recordings\n")
        self.set_journal(
            [entry("kernel", "[UFW BLOCK] IN=enp3s0 SRC=1.2.3.%d" % i, prio=4) for i in range(3)]
            + [entry("ssh.service", "error: kex_exchange_identification: read: Connection reset by peer")]
            + [entry("caddy-systemd-proxy.service", "certificate renewal failed, retrying in %ds" % i, prio=4) for i in (30, 60)]
            + [entry("rootsy-archive.service", "query took 5s", prio=4)]
            + [entry("rootsy-archive.service", "db error 12", prio=3)]
            + [entry("systemd-sysv-generator", "SysV service lacks a native unit", prio=4)]
        )
        self.assertEqual(sm.cmd_digest(self.conf, self.rules), 0)
        m = self.ntfy.messages[-1]
        self.assertEqual(m["title"], "Server: 1 errors, 3 warnings (24 h)")
        self.assertEqual(m["priority"], 4)  # a unit is failed
        body = m["message"]
        self.assertIn("Failed now: recording-relay.service", body)
        self.assertIn("firewall: blocked packets 3", body)
        self.assertIn("SSH: failed login attempts 1", body)
        self.assertIn("2× caddy-systemd-proxy.service: certificate renewal failed", body)
        self.assertNotIn("SysV", body)
        self.assertNotIn("v1.2", body)  # description words are not units

    def test_digest_all_quiet(self):
        self.set_journal([entry("kernel", "[UFW BLOCK] IN=enp3s0", prio=4)])
        sm.cmd_digest(self.conf, self.rules)
        m = self.ntfy.messages[-1]
        self.assertEqual((m["title"], m["priority"]), ("Server: all quiet", 2))
        self.assertIn("firewall: blocked packets 1", m["message"])


if __name__ == "__main__":
    unittest.main()

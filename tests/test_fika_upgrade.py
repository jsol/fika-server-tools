"""Tests for fika-upgrade/fika_upgrade.py, with a fake apt cache and runner.

    python3 -m unittest discover -s tests -v
"""
import importlib.machinery
import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace as NS
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "fika-upgrade", "fika_upgrade.py")
loader = importlib.machinery.SourceFileLoader("fika_upgrade", SCRIPT)
spec = importlib.util.spec_from_loader("fika_upgrade", loader)
fu = importlib.util.module_from_spec(spec)
loader.exec_module(fu)


def pkg(name, installed, candidate, origin, upgradable=True):
    return NS(name=name, is_upgradable=upgradable, installed=NS(version=installed),
              candidate=NS(version=candidate, origins=[NS(origin=origin)]))


class FakeCache(dict):
    def __init__(self, *pkgs):
        super().__init__((p.name, p) for p in pkgs)

    def __iter__(self):
        return iter(self.values())


class Runner:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail or set()

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        return NS(returncode=1 if cmd[1] in self.fail else 0)


class FikaUpgradeTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.sources = os.path.join(d.name, "fika.sources")
        open(self.sources, "w").close()
        p = mock.patch.object(fu, "SOURCES", self.sources)
        p.start()
        self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("JOURNAL_STREAM", None)

    def run_main(self, cache, runner):
        out = io.StringIO()
        with redirect_stdout(out):
            code = fu.main(runner=runner, cache_factory=lambda: cache)
        return code, out.getvalue()

    def test_update_fetches_only_the_one_source(self):
        cmd = fu.update_command("/etc/apt/sources.list.d/fika.sources")
        self.assertIn("Dir::Etc::SourceList=/etc/apt/sources.list.d/fika.sources", cmd)
        self.assertIn("Dir::Etc::SourceParts=/nonexistent", cmd)
        self.assertIn("APT::Get::List-Cleanup=false", cmd)  # the other lists stay

    def test_upgrades_only_packages_from_fika(self):
        cache = FakeCache(
            pkg("egress", "0.1.0", "0.2.0", "fika.dev"),
            pkg("img", "1.0.0", "1.1.0", "fika.dev"),
            pkg("openssl", "3.0", "3.1", "Ubuntu"),
            pkg("loopia", "1.0.0", "1.0.0", "fika.dev", upgradable=False),
        )
        runner = Runner()
        code, out = self.run_main(cache, runner)
        self.assertEqual(code, 0)
        self.assertEqual([c[0][1] for c in runner.calls], ["update", "install"])
        install, kw = runner.calls[1]
        self.assertEqual(install[-2:], ["egress", "img"])
        self.assertIn("--only-upgrade", install)
        self.assertEqual(kw["env"]["DEBIAN_FRONTEND"], "noninteractive")
        self.assertEqual(kw["env"]["NEEDRESTART_SUSPEND"], "1")
        self.assertIn("egress 0.1.0 -> 0.2.0", out)
        self.assertNotIn("openssl", out)

    def test_nothing_to_do_installs_nothing(self):
        runner = Runner()
        code, _ = self.run_main(FakeCache(pkg("openssl", "3.0", "3.1", "Ubuntu")), runner)
        self.assertEqual(code, 0)
        self.assertEqual([c[0][1] for c in runner.calls], ["update"])

    def test_failed_update_fails_and_installs_nothing(self):
        runner = Runner(fail={"update"})
        os.environ["JOURNAL_STREAM"] = "1:2"
        code, out = self.run_main(FakeCache(pkg("egress", "0.1.0", "0.2.0", "fika.dev")), runner)
        self.assertEqual(code, 1)
        self.assertEqual(len(runner.calls), 1)
        self.assertTrue(out.startswith("<3>apt-get update failed"), out)

    def test_failed_install_fails(self):
        runner = Runner(fail={"install"})
        code, _ = self.run_main(FakeCache(pkg("egress", "0.1.0", "0.2.0", "fika.dev")), runner)
        self.assertEqual(code, 1)

    def test_missing_sources_file_fails_without_apt(self):
        os.remove(self.sources)
        runner = Runner()
        code, out = self.run_main(FakeCache(), runner)
        self.assertEqual(code, 1)
        self.assertEqual(runner.calls, [])
        self.assertIn("does not exist", out)


if __name__ == "__main__":
    unittest.main()

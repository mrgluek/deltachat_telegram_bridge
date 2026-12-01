"""update.sh deploys only signed releases when VERIFY_TAGS=1 (real git, a local "origin", a fake docker)."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HAVE_TOOLS = all(shutil.which(t) for t in ("git", "ssh-keygen", "bash"))


def run(cmd, cwd, env=None, check=True):
    e = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    e.update(env or {})
    return subprocess.run(cmd, cwd=cwd, env=e, capture_output=True, text=True, check=check)


@unittest.skipUnless(HAVE_TOOLS, "needs git, ssh-keygen and bash")
class TestSignedDeploy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        t = Path(self.tmp)
        self.key = t / "key"
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.key)], self.tmp)
        pub = (t / "key.pub").read_text().split()
        (t / "allowed_signers").write_text(f"release@example.org {pub[0]} {pub[1]}\n")
        self.origin = t / "origin"
        self.origin.mkdir()
        ident = ["-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "gpg.format=ssh", "-c", f"user.signingkey={self.key}"]
        self.ident = ident
        run(["git", "init", "-q", "-b", "master"], self.origin)
        (self.origin / "file").write_text("one")
        shutil.copy(ROOT / "update.sh", self.origin / "update.sh")
        run(["git", "add", "."], self.origin)
        run(["git", *ident, "commit", "-q", "-m", "one"], self.origin)
        run(["git", *ident, "tag", "-s", "-m", "v1.0.0", "v1.0.0"], self.origin)
        self.deploy = t / "deploy"
        run(["git", "clone", "-q", str(self.origin), str(self.deploy)], self.tmp)
        # fake docker and curl, so nothing is built or called
        self.bin = t / "bin"
        self.bin.mkdir()
        (self.bin / "curl").write_text("#!/bin/sh\necho fake curl $@ >> \"$FAKE_LOG\"\n")
        (self.bin / "docker").write_text("""#!/bin/sh
echo fake docker $@ >> "$FAKE_LOG"
case "$1 $2" in
  "compose ps") echo cid123 ;;
  "inspect -f")
    n=$(cat "$FAKE_COUNT" 2>/dev/null || echo 0); echo $((n+1)) > "$FAKE_COUNT"
    if [ "$n" -eq 0 ]; then echo "cid123 true false 0"; else cat "$FAKE_AFTER"; fi ;;
esac
""")
        for tool in ("docker", "curl"):
            (self.bin / tool).chmod(0o755)
        self.log = t / "fake.log"
        self.after = t / "after_state"
        self.after.write_text("cid123 true false 0\n")
        (self.deploy / ".env.local").write_text(
            f"VERIFY_TAGS=1\nALLOWED_SIGNERS={t / 'allowed_signers'}\nHEALTH_WAIT=0\nMONITOR_URL=https://ping.example/x\n")
        run(["git", "checkout", "-q", "v1.0.0"], self.deploy)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def release(self, tag, signed):
        (self.origin / "file").write_text(tag)
        run(["git", "add", "."], self.origin)
        run(["git", *self.ident, "commit", "-q", "-m", tag], self.origin)
        run(["git", *self.ident, "tag", "-s" if signed else "-a", "-m", tag, tag], self.origin)
        return run(["git", "rev-parse", "HEAD"], self.origin).stdout.strip()

    def update(self):
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_LOG": str(self.log), "FAKE_AFTER": str(self.after),
               "FAKE_COUNT": str(Path(self.tmp) / "count"),
               "GIT_CONFIG_GLOBAL": str(Path(self.tmp) / "gitconfig")}
        (Path(self.tmp) / "gitconfig").write_text("[gpg]\n\tformat = ssh\n")
        return run(["bash", str(self.deploy / "update.sh")], self.deploy, env, check=False)

    def head(self):
        return run(["git", "rev-parse", "HEAD"], self.deploy).stdout.strip()

    def test_unsigned_tag_is_not_deployed(self):
        before = self.head()
        self.release("v1.0.1", signed=False)
        res = self.update()
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Signature check failed", res.stdout)
        self.assertEqual(self.head(), before)
        self.assertFalse(self.log.exists() and "docker" in self.log.read_text())

    def test_signed_tag_is_deployed(self):
        new = self.release("v1.0.1", signed=True)
        res = self.update()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.head(), new)
        self.assertIn("docker", self.log.read_text())

    def test_without_verify_tags_an_unsigned_tag_is_still_deployed(self):
        (self.deploy / ".env.local").write_text("HEALTH_WAIT=0\n")
        new = self.release("v1.0.1", signed=False)
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.head(), new)

    def deploy_with_state_after(self, state):
        (Path(self.tmp) / "count").unlink(missing_ok=True)
        self.after.write_text(state + "\n")
        (self.deploy / ".env.local").write_text(
            f"VERIFY_TAGS=1\nALLOWED_SIGNERS={Path(self.tmp) / 'allowed_signers'}\nHEALTH_WAIT=0\nMONITOR_URL=https://ping.example/x\n")
        self.release("v1.0.1", signed=True)
        res = self.update()
        return res, self.log.read_text()

    def run_again(self, state, first=False):
        """A later cron run: the tag has not changed, the fake docker reports `state` (a restarted
        container keeps its id and a bigger count)."""
        (Path(self.tmp) / "count").write_text("1\n")    # skip the baseline answer: the next inspect is the "after" one
        self.after.write_text(state + "\n")
        self.log.unlink(missing_ok=True)
        return self.update()

    def test_the_next_run_still_reports_a_container_that_keeps_restarting(self):
        res, log = self.deploy_with_state_after("cid123 true false 0")
        self.assertEqual(res.returncode, 0, res.stdout)
        res = self.run_again("cid123 true false 2")           # restarted twice since the last run
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("restarted 0 -> 2", res.stdout)
        self.assertIn("https://ping.example/x/fail", self.log.read_text())
        res = self.run_again("cid123 true false 5")           # and keeps going
        self.assertNotEqual(res.returncode, 0)
        res = self.run_again("cid123 true true 5")            # restarting right now
        self.assertNotEqual(res.returncode, 0)

    def test_a_steady_healthy_container_pings_success_on_every_run(self):
        res, log = self.deploy_with_state_after("cid123 true false 0")
        self.assertEqual(res.returncode, 0, res.stdout)
        for _ in range(3):
            res = self.run_again("cid123 true false 0")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("Already on", res.stdout)
            self.assertNotIn("/fail", self.log.read_text())

    def test_a_stopped_or_missing_container_is_reported_on_a_later_run(self):
        self.deploy_with_state_after("cid123 true false 0")
        res = self.run_again("cid123 false false 0")
        self.assertNotEqual(res.returncode, 0)

    def test_a_healthy_container_reports_success(self):
        res, log = self.deploy_with_state_after("cid123 true false 0")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("/fail", log)

    def assert_failed_deploy(self, state):
        res, log = self.deploy_with_state_after(state)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("not running or is restarting", res.stdout)
        self.assertIn("https://ping.example/x/fail", log)

    def test_a_container_restarting_right_now_is_reported_as_a_failure(self):
        self.assert_failed_deploy("cid123 true true 0")

    def test_an_exited_container_is_reported_as_a_failure(self):
        self.assert_failed_deploy("cid123 false false 0")

    def test_a_container_that_restarted_during_the_wait_is_reported_as_a_failure(self):
        res, log = self.deploy_with_state_after("cid123 true false 3")
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("restarted 0 -> 3", res.stdout)
        self.assertIn("https://ping.example/x/fail", log)


if __name__ == "__main__":
    unittest.main()

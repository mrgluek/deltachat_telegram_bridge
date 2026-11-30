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
        for tool in ("docker", "curl"):
            (self.bin / tool).write_text("#!/bin/sh\necho fake $0 $@ >> \"$FAKE_LOG\"\n")
            (self.bin / tool).chmod(0o755)
        self.log = t / "fake.log"
        (self.deploy / ".env.local").write_text(
            f"VERIFY_TAGS=1\nALLOWED_SIGNERS={t / 'allowed_signers'}\n")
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
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_LOG": str(self.log),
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
        (self.deploy / ".env.local").write_text("")
        new = self.release("v1.0.1", signed=False)
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.head(), new)


if __name__ == "__main__":
    unittest.main()

"""Checks of the deploy files that keep the code and docker-compose.yml in step."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Read from the environment by code, but deliberately not passed through docker-compose.yml
NOT_IN_COMPOSE = {
    "TELEGRAM_TOKEN": "kept in bridge.db (`init tg`); the line in the compose file is a commented example",
    "ADMIN_DC_EMAIL": "the owner is set with `init admin_dc` / set_admin.py (database); env is for runs outside Docker",
    "ADMIN_DC_FINGERPRINT": "same as ADMIN_DC_EMAIL",
    "DC_DB_DIR": "only the one-off tools read it; the compose file sets XDG_CONFIG_HOME instead",
}

ENV_NAME = re.compile(r'(?:environ\.get|getenv|_env_int)\(\s*"([A-Z][A-Z0-9_]+)"')


def source_files():
    return [p for p in ROOT.glob("*.py")]


class TestComposeEnvironment(unittest.TestCase):
    def setUp(self):
        self.compose = (ROOT / "docker-compose.yml").read_text()
        env_block = self.compose.split("environment:", 1)[1].split("deploy:", 1)[0]
        self.compose_names = {m.group(1) for m in re.finditer(r"^\s*-\s*([A-Z][A-Z0-9_]+)=", env_block, re.M)}

    def test_every_setting_the_code_reads_is_passed_through(self):
        read = {}
        for p in source_files():
            for m in ENV_NAME.finditer(p.read_text()):
                read.setdefault(m.group(1), p.name)
        missing = {n: f for n, f in read.items() if n not in self.compose_names and n not in NOT_IN_COMPOSE}
        self.assertEqual(missing, {}, "read by the code but missing from the `environment` list of docker-compose.yml "
                                      "(a setting that is not listed there never reaches the container)")

    def test_env_example_lists_only_passed_through_settings(self):
        example = (ROOT / ".env.example").read_text()
        names = {m.group(1) for m in re.finditer(r"^#?\s*([A-Z][A-Z0-9_]+)=", example, re.M)}
        self.assertTrue(names)
        for name in names:
            self.assertTrue(name in self.compose_names or name in NOT_IN_COMPOSE, f"{name} is in .env.example but not in the compose environment")

    def test_every_setting_the_code_reads_is_in_env_example_or_fixed_by_compose(self):
        example = (ROOT / ".env.example").read_text()
        fixed = {"DB_PATH", "DATA_DIR", "TMPDIR", "USERBOT_SESSION_PATH", "XDG_CONFIG_HOME", "PYTHONUNBUFFERED"}
        for name in self.compose_names - fixed:
            self.assertIn(f"{name}=", example, f"{name} is configurable in docker-compose.yml but not described in .env.example")


class TestContainerHardening(unittest.TestCase):
    def test_compose_drops_privileges(self):
        c = (ROOT / "docker-compose.yml").read_text()
        for needle in ("read_only: true", "cap_drop:", "- ALL", "no-new-privileges:true", "pids:"):
            self.assertIn(needle, c)

    def test_dockerfile_runs_unprivileged_and_installs_locked_requirements(self):
        d = (ROOT / "Dockerfile").read_text()
        self.assertIn("useradd --uid 10001", d)
        self.assertIn("--require-hashes", d)
        self.assertIn('ENTRYPOINT ["/app/entrypoint.sh"]', d)
        entry = (ROOT / "entrypoint.sh").read_text()
        self.assertIn("setpriv --reuid", entry)
        self.assertIn("--no-new-privs", entry)

    def test_base_image_is_pinned_by_digest_and_build_tools_are_locked(self):
        d = (ROOT / "Dockerfile").read_text()
        self.assertRegex(d, r"(?m)^FROM python:[\w.\-]+@sha256:[0-9a-f]{64}$")
        self.assertIn("--no-build-isolation", d)
        build = (ROOT / "build-requirements.txt").read_text()
        for pkg in ("setuptools==", "wheel=="):
            self.assertIn(pkg, build)
        self.assertGreaterEqual(build.count("--hash=sha256:"), 3)

    def test_rlottie_is_built_from_a_pinned_commit_into_a_pinned_base_image(self):
        d = (ROOT / "Dockerfile").read_text()
        for line in re.findall(r"(?m)^FROM .*$", d):
            self.assertRegex(line, r"^FROM python:[\w.\-]+@sha256:[0-9a-f]{64}( AS \w+)?$")
        self.assertIn("COPY --from=rlottie", d)
        script = (ROOT / "build_rlottie.sh").read_text()
        self.assertRegex(script, r"(?m)^RLOTTIE_COMMIT=[0-9a-f]{40}$")
        self.assertIn('test "$(git -C "$work" rev-parse HEAD)" = "$RLOTTIE_COMMIT"', script)

    def test_ci_installs_the_way_the_dockerfile_does(self):
        ci = (ROOT / ".github" / "workflows" / "tests.yml").read_text()
        self.assertIn("--require-hashes -r build-requirements.txt", ci)
        self.assertIn("--no-build-isolation -r requirements.txt", ci)

    def test_no_database_file_is_tracked_and_databases_are_ignored(self):
        self.assertIn("*.db", (ROOT / ".gitignore").read_text())
        out = __import__("subprocess").run(["git", "ls-files", "*.db"], cwd=ROOT, capture_output=True, text=True)
        if out.returncode == 0:
            self.assertEqual(out.stdout.strip(), "")

    def test_requirements_are_pinned_with_hashes(self):
        lines = [l for l in (ROOT / "requirements.txt").read_text().splitlines() if l and not l.startswith(("#", " "))]
        self.assertTrue(lines)
        for l in lines:
            self.assertRegex(l, r"^[A-Za-z0-9_.\-\[\]]+==[^=\s]+", f"not an exact pin: {l}")
        self.assertGreaterEqual((ROOT / "requirements.txt").read_text().count("--hash=sha256:"), len(lines))


if __name__ == "__main__":
    unittest.main()

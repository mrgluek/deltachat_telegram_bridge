"""2.43.0: the sticker converter is confined (Landlock and seccomp), and the decoders it runs on untrusted
files are the fixed ones. The confinement tests need Linux; CI runs them on x86_64, on the runner and in the
release image as docker-compose starts it."""
import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sticker_anim as anim
import sticker_worker as worker
from PIL import Image

from test_sticker_anim import lottie, run_converter, tgs

HERE = os.path.dirname(os.path.abspath(__file__))
LINUX = sys.platform.startswith("linux")


@unittest.skipUnless(LINUX, "Landlock and seccomp are Linux")
class TestConfinement(unittest.TestCase):
    def test_nothing_of_the_bot_is_reachable(self):
        # this kernel; 1 and 3 (5.13, 6.2: no network rules, seccomp alone closes the sockets); 4 (6.8, the server)
        for abi in (None, 1, 3, 4):
            with self.subTest(landlock_abi=abi):
                self.probe(abi)

    def probe(self, abi):
        with tempfile.TemporaryDirectory() as d:
            secret = os.path.join(d, "bridge.db")
            with open(secret, "wb") as f:
                f.write(b"secret")
            work = os.path.join(d, "box")
            os.mkdir(work)
            command = [sys.executable, os.path.join(HERE, "sandbox_probe.py"), work, secret] + ([str(abi)] if abi else [])
            out = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr[-2000:])
            result = json.loads(out.stdout)
            with open(secret, "rb") as f:
                self.assertEqual(f.read(), b"secret")
        self.assertIn(result.pop("hard link to the database"), ("denied", "error 18"))     # Landlock answers EXDEV
        allowed = {k for k, v in result.items() if v == "allowed"}
        self.assertEqual(allowed, {"write in the work directory", "own limits"}, result)
        self.assertEqual({v for k, v in result.items() if k not in allowed}, {"denied"}, result)


class TestLeftovers(unittest.TestCase):
    """The converter cannot leave its process group (seccomp), and the parent ends the group when it is done."""

    def test_a_process_the_converter_left_behind_is_killed_however_it_ends(self):
        for code in (0, 4):
            with self.subTest(exit=code), tempfile.TemporaryDirectory() as d:
                fake = os.path.join(d, "fake_worker.py")
                with open(fake, "w") as f:
                    f.write("import os, subprocess, sys\n"
                            "p = subprocess.Popen(['sleep', '30'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                            "open(os.path.join(os.path.dirname(sys.argv[3]), 'pid'), 'w').write(str(p.pid))\n"
                            f"sys.exit({code})\n")
                with patch.object(anim, "_WORKER", fake):
                    self.assertEqual(asyncio.run(anim.run_worker("tgs", os.path.join(d, "in"), os.path.join(d, "out.webp"))), code)
                with open(os.path.join(d, "pid")) as f:
                    pid = int(f.read())
                for _ in range(200):
                    if not running(pid):
                        break
                    time.sleep(0.01)
                self.assertFalse(running(pid))


def running(pid: int) -> bool:
    """A killed orphan may stay a zombie for a moment (or for good in a container without an init)."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True) if not os.path.isdir("/proc") else None
    if state is not None:
        return bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


class TestSeccompProgram(unittest.TestCase):
    """The filter, run by a small BPF interpreter: the same on a machine without seccomp."""

    def verdict(self, machine, nr, arg=0, arch=None):
        prog = worker.seccomp_program(machine, own_pid=1000)
        data = {0: nr, 4: worker._ARCH[machine][0] if arch is None else arch, 16: arg}
        pc, acc = 0, 0
        while True:
            code, jt, jf, k = prog[pc]
            pc += 1
            if code == 0x20:
                acc = data[k]
            elif code == 0x06:
                return {0x7FFF0000: "allow", 0x00050001: "deny", 0x80000000: "kill"}[k]
            else:
                pc += jt if (acc == k if code == 0x15 else acc >= k) else jf

    def test_both_architectures(self):
        for machine, (_, nr) in worker._ARCH.items():
            with self.subTest(machine):
                for name in worker._DENIED:
                    if name in nr:
                        self.assertEqual(self.verdict(machine, nr[name]), "deny", name)
                for name in ("truncate", "setpriority", "sched_setscheduler", "sched_setaffinity", "setsid", "setpgid"):
                    self.assertIn(name, nr)
                self.assertEqual(self.verdict(machine, nr["tgkill"], arg=1000), "allow")
                self.assertEqual(self.verdict(machine, nr["tgkill"], arg=1), "deny")
                self.assertEqual(self.verdict(machine, nr["prlimit64"], arg=0), "allow")
                self.assertEqual(self.verdict(machine, nr["prlimit64"], arg=1), "deny")
                self.assertEqual(self.verdict(machine, 0), "allow")
                self.assertEqual(self.verdict(machine, nr["socket"], arch=0x40000003), "kill")
        self.assertEqual(self.verdict("x86_64", 0x40000000 + 41), "kill")       # x32

    def test_an_unknown_machine_is_not_converted_on(self):
        with self.assertRaises(worker.SandboxError):
            worker.seccomp_program("riscv64", 1)


class TestNoSandboxNoConversion(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, anim, "_broken", False)

    def test_a_system_without_it_converts_nothing_and_says_so_once(self):
        def refuse(work_dir):
            raise worker.SandboxError("Landlock is not available")
        with patch.object(worker, "confine", refuse), patch.object(worker, "limit_resources", lambda: None):
            self.assertEqual(worker.main(["tgs", "in", "/tmp/x/out", "100"]), worker.EXIT_NO_SANDBOX)
        with self.assertLogs("tg_dc_bridge", level="WARNING") as logs:
            anim._no_sandbox()
            anim._no_sandbox()
        self.assertEqual(len(logs.output), 1)
        self.assertFalse(anim.enabled())


class TestRlottie(unittest.TestCase):
    def test_a_repeated_key_does_not_hide_what_rlottie_reads(self):
        image = {"id": "img", "w": 1, "h": 1, "e": 1,
                 "p": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="}
        text = json.dumps(lottie(assets=[image]))[:-1] + ', "assets": [], "h": 512}'
        self.assertEqual(json.loads(text)["assets"], [])          # what a check of the parsed file sees
        clean, _ = worker.load_lottie(tgs_text(text))
        self.assertNotIn("base64", clean)                        # what rlottie now gets
        self.assertEqual(clean.count('"assets"'), 1)

    def test_bounds(self):
        self.assertLessEqual(worker.MEMORY_LIMIT, 512 * 1024 * 1024)
        self.assertLessEqual(anim.TIMEOUT, 20)

    def test_many_animated_shapes_are_all_drawn(self):
        """Upstream's 15000 "content budget" drew 14 animated paths and silently left out the rest."""
        def square(n):
            x, y = 40 + (n % 8) * 56, 40 + (n // 8) * 56
            corner = {"c": True, "i": [[0, 0]] * 4, "o": [[0, 0]] * 4, "v": [[x, y], [x + 40, y], [x + 40, y + 40], [x, y + 40]]}
            path = {"ty": "sh", "ks": {"a": 1, "k": [{"t": 0, "s": [corner], "i": {"x": 1, "y": 1}, "o": {"x": 0, "y": 0}}, {"t": 60, "s": [corner]}]}}
            fill = {"ty": "fl", "c": {"a": 0, "k": [0, 1, 0, 1]}, "o": {"a": 0, "k": 100}}
            transform = {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]},
                         "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}}
            return {"ty": "gr", "it": [path, fill, transform]}
        data = lottie(1.0)
        data["layers"] = [{"ddd": 0, "ind": 1, "ty": 4, "sr": 1, "ip": 0, "op": 60, "st": 0, "shapes": [square(n) for n in range(64)], "ks": {}}]
        code, blob = run_converter("tgs", tgs(data))
        self.assertEqual(code, 0)
        with Image.open(io.BytesIO(blob)) as im:
            frame = im.convert("RGBA")
        scale = frame.width / 512
        drawn = sum(frame.getpixel((int((60 + (n % 8) * 56) * scale), int((60 + (n // 8) * 56) * scale)))[3] > 200 for n in range(64))
        self.assertEqual(drawn, 64)

    @unittest.skipUnless(anim.rlottie_commit(), "needs the rlottie of build_rlottie.sh (the release image)")
    def test_an_outline_of_too_many_points_does_not_hang(self):
        """Upstream skipped it without ending its task and then waited for itself until the timeout."""
        stroke = {"ty": "st", "c": {"a": 0, "k": [1, 0, 0, 1]}, "o": {"a": 0, "k": 100}, "w": {"a": 0, "k": 4}, "lc": 2, "lj": 2,
                  "d": [{"n": "d", "v": {"a": 0, "k": 0.01}}, {"n": "g", "v": {"a": 0, "k": 0.01}}, {"n": "o", "v": {"a": 0, "k": 0}}]}
        rect = {"ty": "rc", "p": {"a": 0, "k": [256, 256]}, "s": {"a": 0, "k": [400, 400]}, "r": {"a": 0, "k": 0}}
        corner = {"c": True, "i": [[0, 0]] * 1000, "o": [[0, 0]] * 1000, "v": [[(i * 37) % 500, (i * 91) % 500] for i in range(1000)]}
        path = {"ty": "sh", "ks": {"a": 0, "k": corner}}
        fill = {"ty": "fl", "c": {"a": 0, "k": [0, 1, 0, 1]}, "o": {"a": 0, "k": 100}}
        transform = {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]},
                     "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}}
        for name, items in (("a dash of 0.01", [rect, stroke]), ("60 outlines of 1000 points", [path] * 60 + [fill])):
            with self.subTest(name):
                data = lottie(0.5)
                data["layers"] = [{"ddd": 0, "ind": 1, "ty": 4, "sr": 1, "ip": 0, "op": 30, "st": 0, "ks": {},
                                   "shapes": [{"ty": "gr", "it": items + [transform]}]}]
                started = time.monotonic()
                code, _ = run_converter("tgs", tgs(data))
                self.assertNotEqual(code, -1)                        # -1: killed after the timeout
                self.assertLess(time.monotonic() - started, anim.TIMEOUT - 2)

    @unittest.skipUnless(anim.rlottie_commit(), "needs the rlottie of build_rlottie.sh (the release image)")
    def test_a_composition_that_contains_itself_does_not_crash(self):
        precomp = {"ty": 0, "refId": "a", "ind": 1, "ip": 0, "op": 60, "st": 0, "w": 512, "h": 512, "ks": {}}
        data = lottie(1.0)
        data["assets"] = [{"id": "a", "layers": [precomp]}]
        data["layers"] = [precomp]
        code, _ = run_converter("tgs", tgs(data))
        self.assertIn(code, (0, worker.EXIT_BAD))                # not killed by a signal


def tgs_text(text: str) -> bytes:
    import gzip
    return gzip.compress(text.encode())


if __name__ == "__main__":
    unittest.main()

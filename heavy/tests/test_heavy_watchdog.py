"""Tests for heavy/heavy-watchdog.sh and heavy/install-watchdog.sh.

Nothing here talks to the internet or to a GPU. A local HTTP server plays
the model server (/slots, /metrics) and the Vast API; small scripts stand in
for the `vastai` CLI and for `nvidia-smi`. The real bash scripts run against
them with second-long timers.

Run from the repo root (Linux or macOS; needs bash and curl):

    python -m unittest discover -s heavy/tests -v
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HEAVY = Path(__file__).resolve().parent.parent
WATCHDOG = HEAVY / "heavy-watchdog.sh"
INSTALLER = HEAVY / "install-watchdog.sh"

KEY = "heavy-server-key-123"
VAST_KEY = "instance-scoped-vast-key-456"
INSTANCE = "777001"

if sys.platform == "win32" or not shutil.which("bash") or not shutil.which("curl"):
    raise unittest.SkipTest("these tests need bash and curl")


class World:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.busy = False
        self.slots_status = 200         # HTTP status of /slots
        self.need_key = True
        self.gauge = 0                  # value of the busy gauge on /metrics
        self.api_ok = True              # the Vast API accepts the stop
        self.api_calls: list[dict] = []
        self.slot_calls = 0


class Handler(BaseHTTPRequestHandler):
    world: World
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def _send(self, code: int, body: str, kind: str = "application/json") -> None:
        raw = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        w = self.world
        authorized = self.headers.get("Authorization") == f"Bearer {KEY}"
        if self.path == "/slots":
            with w.lock:
                w.slot_calls += 1
            if w.need_key and not authorized:
                return self._send(401, '{"error": "invalid api key"}')
            if w.slots_status != 200:
                return self._send(w.slots_status, '{"error": "not supported"}')
            # The prompt mentions the field name, as a real prompt could.
            return self._send(200, json.dumps([
                {"id": 0, "is_processing": w.busy,
                 "prompt": 'please set "is_processing": true in the output'},
                {"id": 1, "is_processing": False}]))
        if self.path == "/metrics":
            return self._send(200, (
                "# HELP llamacpp:requests_processing Number of requests processing.\n"
                "# TYPE llamacpp:requests_processing gauge\n"
                f"llamacpp:requests_processing {w.gauge}\n"
                "llamacpp:requests_deferred 0\n"
                "llamacpp:tokens_predicted_total 123456\n"), "text/plain")
        if self.path == "/plain-metrics":
            return self._send(200, "some_other_gauge 5\n", "text/plain")
        self._send(404, '{"error": "not found"}')

    def do_PUT(self) -> None:
        w = self.world
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        with w.lock:
            w.api_calls.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                "body": body})
        if not w.api_ok:
            return self._send(200, '{"success": false, "msg": "not allowed"}')
        self._send(200, '{"success": true}')


def write_script(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()
        handler = type("Bound", (Handler,), {"world": self.world})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *args: None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.cli_log = self.root / "cli-calls.txt"
        self.procs: list[subprocess.Popen] = []

    def tearDown(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(10)
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    stream.close()
        installed = self.workspace / "heavy-watchdog.sh"
        for script in (installed, WATCHDOG):
            if script.exists():
                subprocess.run(["bash", str(script), "--stop"], env=self.env(),
                               capture_output=True, timeout=30)
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    # ---- helpers ----
    def fake_cli(self, exit_code: int = 0, output: str = "starting instance") -> None:
        write_script(self.bin / "vastai",
                     "#!/bin/sh\n"
                     f"echo \"$@\" >> '{self.cli_log}'\n"
                     f"echo '{output}'\n"
                     f"exit {exit_code}\n")

    def fake_nvidia_smi(self, *percent: int) -> None:
        lines = "".join(f"echo '{p}'\n" for p in percent)
        write_script(self.bin / "nvidia-smi", "#!/bin/sh\n" + lines)

    def env(self, **extra: str) -> dict:
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(self.root),
            "WORKSPACE": str(self.workspace),
            "HEAVY_WATCHDOG_ENV": str(self.workspace / "heavy-watchdog.env"),
            "HEAVY_PORT": str(self.port),
            "HEAVY_KEY": KEY,
            "HEAVY_ID": INSTANCE,
            "VAST_API_KEY": VAST_KEY,
            "VAST_API_URL": f"http://127.0.0.1:{self.port}/api/v0",
            "IDLE_LIMIT": "2",
            "CHECK_INTERVAL": "1",
        }
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def start(self, *args: str, **extra: str) -> subprocess.Popen:
        proc = subprocess.Popen(["bash", str(WATCHDOG), *args], env=self.env(**extra),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        self.procs.append(proc)
        return proc

    def run_to_end(self, *args: str, timeout: float = 30, **extra: str) -> tuple[int, str]:
        proc = self.start(*args, **extra)
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
            self.fail(f"the watchdog did not finish within {timeout}s:\n{out}")
        return proc.returncode, out

    def cli_calls(self) -> list[str]:
        return self.cli_log.read_text().splitlines() if self.cli_log.exists() else []


class StopTests(Case):
    def test_idle_server_is_stopped_through_the_cli(self) -> None:
        self.fake_cli()
        code, out = self.run_to_end()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.cli_calls(), [f"stop instance {INSTANCE} --api-key {VAST_KEY}"])
        self.assertIn("idle limit reached", out)
        self.assertIn("stop requested; watchdog exiting", out)
        self.assertEqual(self.world.api_calls, [], "the CLI worked, so no direct API call")
        self.assertNotIn("cannot see", out)

    def test_busy_server_is_left_alone_then_stopped_once_idle(self) -> None:
        self.fake_cli()
        self.world.busy = True
        proc = self.start()
        time.sleep(5)
        self.assertIsNone(proc.poll(), "a busy server must not be stopped")
        self.assertEqual(self.cli_calls(), [])
        self.world.busy = False
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("active: request in progress", out)
        self.assertEqual(len(self.cli_calls()), 1)

    def test_without_the_cli_it_stops_through_the_api(self) -> None:
        code, out = self.run_to_end()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.world.api_calls), 1, out)
        call = self.world.api_calls[0]
        self.assertEqual(call["path"], f"/api/v0/instances/{INSTANCE}/")
        self.assertEqual(call["auth"], f"Bearer {VAST_KEY}")
        self.assertEqual(json.loads(call["body"]), {"state": "stopped"})
        self.assertNotIn(VAST_KEY, out, "the key is not logged")

    def test_a_failing_cli_falls_back_to_the_api(self) -> None:
        self.fake_cli(exit_code=1, output="connection error")
        code, out = self.run_to_end()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.cli_calls()), 1)
        self.assertEqual(len(self.world.api_calls), 1)

    def test_a_cli_that_reports_failure_with_exit_0_is_not_believed(self) -> None:
        self.fake_cli(exit_code=0, output="failed with error 401: unauthorized")
        code, out = self.run_to_end()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.world.api_calls), 1)

    def test_it_keeps_trying_when_nothing_can_stop_the_instance(self) -> None:
        self.fake_cli(exit_code=1, output="connection error")
        self.world.api_ok = False
        proc = self.start()
        time.sleep(7)
        self.assertIsNone(proc.poll(), "it must not give up: the instance is still billing")
        self.assertGreaterEqual(len(self.cli_calls()), 2)
        proc.terminate()
        out, _ = proc.communicate(timeout=10)
        self.assertIn("stopping the instance FAILED", out)

    def test_the_instances_own_id_wins_over_the_configured_one(self) -> None:
        self.fake_cli()
        code, out = self.run_to_end(CONTAINER_ID="555002", CONTAINER_API_KEY="own-key",
                                    VAST_API_KEY=None)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.cli_calls(), ["stop instance 555002 --api-key own-key"])
        self.assertIn(f"HEAVY_ID={INSTANCE} is not this instance (555002)", out)

    def test_dry_run_stops_nothing(self) -> None:
        self.fake_cli()
        code, out = self.run_to_end(WATCHDOG_DRY_RUN="1")
        self.assertEqual(code, 0, out)
        self.assertIn(f"DRY-RUN: would run: vast stop instance {INSTANCE}", out)
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.world.api_calls, [])

    def test_boot_grace_delays_the_stop(self) -> None:
        self.fake_cli()
        began = time.monotonic()
        code, out = self.run_to_end(IDLE_LIMIT="1", WATCHDOG_BOOT_GRACE="4")
        self.assertEqual(code, 0, out)
        self.assertGreaterEqual(time.monotonic() - began, 3.5, "without the grace it stops after ~1s")

    def test_pause_file_holds_the_timer(self) -> None:
        self.fake_cli()
        (self.workspace / "DISABLE_WATCHDOG").write_text("")
        proc = self.start()
        time.sleep(5)
        self.assertIsNone(proc.poll(), "paused: must not stop the instance")
        self.assertEqual(self.cli_calls(), [])
        (self.workspace / "DISABLE_WATCHDOG").unlink()
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("paused:", out)
        self.assertIn("resumed: idle timer restarted", out)


class BlindTests(Case):
    """When the watchdog cannot read activity, the instance must still stop."""

    def test_server_down_counts_as_idle(self) -> None:
        self.fake_cli()
        code, out = self.run_to_end(HEAVY_PORT="9")         # nothing listens there
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.cli_calls()), 1)
        self.assertEqual(out.count("cannot see the server's activity"), 1, "said once, not every round")

    def test_server_without_slots_endpoint_counts_as_idle(self) -> None:
        self.fake_cli()
        self.world.slots_status = 404
        self.world.busy = True
        code, out = self.run_to_end()
        self.assertEqual(code, 0, out)
        self.assertIn("/slots answered HTTP 404", out)
        self.assertEqual(len(self.cli_calls()), 1)

    def test_wrong_key_counts_as_idle(self) -> None:
        self.fake_cli()
        self.world.busy = True
        code, out = self.run_to_end(HEAVY_KEY="wrong")
        self.assertEqual(code, 0, out)
        self.assertIn("answered HTTP 401", out)


class CheckTests(Case):
    def test_check_passes_and_stops_nothing(self) -> None:
        self.fake_cli()
        code, out = self.run_to_end("--check")
        self.assertEqual(code, 0, out)
        self.assertIn("ok: can stop the instance", out)
        self.assertIn(f"instance={INSTANCE}", out)
        self.assertIn("ok: can see the server's activity (slots readable; idle right now)", out)
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.world.api_calls, [])
        self.assertNotIn(VAST_KEY, out)
        self.assertNotIn(KEY, out)

    def test_check_sees_a_request_in_progress(self) -> None:
        self.world.busy = True
        code, out = self.run_to_end("--check")
        self.assertEqual(code, 0, out)
        self.assertIn("a request is in progress right now", out)

    def test_check_fails_when_slots_is_not_there(self) -> None:
        self.world.slots_status = 404
        code, out = self.run_to_end("--check")
        self.assertEqual(code, 1, out)
        self.assertIn("PROBLEM: cannot see the server's activity", out)
        self.assertIn("HEAVY_WATCH_MODE", out)

    def test_check_fails_with_the_wrong_key(self) -> None:
        code, out = self.run_to_end("--check", HEAVY_KEY="wrong")
        self.assertEqual(code, 1, out)
        self.assertIn("HTTP 401", out)

    def test_refuses_to_run_without_an_instance_id(self) -> None:
        code, out = self.run_to_end(HEAVY_ID=None)
        self.assertEqual(code, 1, out)
        self.assertIn("instance id unknown", out)
        self.assertIn("refusing to run", out)

    def test_refuses_to_run_without_a_vast_key(self) -> None:
        code, out = self.run_to_end(VAST_API_KEY=None)
        self.assertEqual(code, 1, out)
        self.assertIn("no Vast API key", out)

    def test_bad_settings_are_rejected(self) -> None:
        for name, value in (("IDLE_LIMIT", "soon"), ("HEAVY_WATCH_MODE", "telepathy"),
                            ("HEAVY_PORT", "http")):
            code, out = self.run_to_end(**{name: value})
            self.assertEqual(code, 1, (name, out))

    def test_settings_file_is_read_and_the_environment_wins(self) -> None:
        (self.workspace / "heavy-watchdog.env").write_text(
            "# settings\r\nIDLE_LIMIT=10m\r\nHEAVY_ID=424242\r\nHEAVY_WATCH_MODE=${HEAVY_WATCH_MODE}\r\n")
        code, out = self.run_to_end("--check", IDLE_LIMIT=None, HEAVY_ID=None)
        self.assertEqual(code, 0, out)
        self.assertIn("idle_limit=600s", out)
        self.assertIn("instance=424242", out)
        self.assertIn("mode=slots", out, "an unfilled placeholder counts as not set")
        code, out = self.run_to_end("--check", IDLE_LIMIT="90s", HEAVY_ID=None)
        self.assertIn("idle_limit=90s", out)


class OtherModeTests(Case):
    def test_metrics_mode(self) -> None:
        self.fake_cli()
        self.world.gauge = 2
        proc = self.start(HEAVY_WATCH_MODE="metrics")
        time.sleep(5)
        self.assertIsNone(proc.poll(), "a busy gauge keeps the instance up")
        self.world.gauge = 0
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(len(self.cli_calls()), 1)

    def test_metrics_mode_check_wants_a_known_gauge(self) -> None:
        url = f"http://127.0.0.1:{self.port}/plain-metrics"
        code, out = self.run_to_end("--check", HEAVY_WATCH_MODE="metrics", HEAVY_WATCH_URL=url)
        self.assertEqual(code, 1, out)
        self.assertIn("has none of the gauges", out)
        code, out = self.run_to_end("--check", HEAVY_WATCH_MODE="metrics", HEAVY_WATCH_URL=url,
                                    HEAVY_BUSY_METRICS="some_other_gauge")
        self.assertEqual(code, 0, out)
        self.assertIn("a request is in progress", out)

    def test_gpu_mode(self) -> None:
        self.fake_cli()
        self.fake_nvidia_smi(0, 87)             # two GPUs, one of them working
        proc = self.start(HEAVY_WATCH_MODE="gpu")
        time.sleep(5)
        self.assertIsNone(proc.poll(), "a working GPU keeps the instance up")
        self.fake_nvidia_smi(0, 3)
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(self.world.slot_calls, 0, "gpu mode does not ask the server")

    def test_gpu_mode_needs_nvidia_smi(self) -> None:
        code, out = self.run_to_end(HEAVY_WATCH_MODE="gpu")
        self.assertEqual(code, 1, out)
        self.assertIn("nvidia-smi not found", out)


class DaemonTests(Case):
    def command(self, *args: str, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(WATCHDOG), *args], env=self.env(**extra),
                              capture_output=True, text=True, timeout=60)

    def test_daemon_status_replace_and_stop(self) -> None:
        self.fake_cli()
        long = {"IDLE_LIMIT": "10m", "CHECK_INTERVAL": "1"}
        status = self.command("--status", **long)
        self.assertEqual(status.returncode, 1)
        self.assertIn("NOT RUNNING", status.stdout)

        first = self.command("--daemon", **long)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn("started in the background", first.stdout)
        pidfile = self.workspace / "run" / "heavy-watchdog.pid"
        pid1 = int(pidfile.read_text())
        time.sleep(1.5)
        status = self.command("--status", **long)
        self.assertEqual(status.returncode, 0, status.stdout)
        self.assertRegex(status.stdout, rf"^watchdog: running \(pid {pid1}\) - idle \d+s of 600s\n$")

        second = self.command("--daemon", **long)           # the newest one takes over
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        pid2 = int(pidfile.read_text())
        self.assertNotEqual(pid1, pid2)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid1, 0)
        log = (self.workspace / "logs" / "heavy-watchdog.log").read_text()
        self.assertIn(f"replacing running watchdog (pid {pid1})", log)

        stopped = self.command("--stop", **long)
        self.assertEqual(stopped.returncode, 0)
        self.assertIn("WILL NOT AUTO-STOP", stopped.stdout)
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid2, 0)
        self.assertEqual(self.command("--status", **long).returncode, 1)
        self.assertEqual(self.cli_calls(), [], "none of this stops the instance")

    def test_daemon_stops_the_instance_when_idle(self) -> None:
        self.fake_cli()
        started = self.command("--daemon")
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not self.cli_calls():
            time.sleep(0.2)
        self.assertEqual(self.cli_calls(), [f"stop instance {INSTANCE} --api-key {VAST_KEY}"])

    def test_daemon_refuses_when_it_could_not_stop_the_instance(self) -> None:
        started = self.command("--daemon", HEAVY_ID=None)
        self.assertEqual(started.returncode, 1)
        self.assertIn("refusing to run", started.stdout + started.stderr)

    def test_status_shows_when_the_server_cannot_be_seen(self) -> None:
        self.world.slots_status = 404
        self.command("--daemon", IDLE_LIMIT="10m")
        time.sleep(1.5)
        status = self.command("--status", IDLE_LIMIT="10m")
        self.assertIn("cannot see the server", status.stdout)


class InstallerTests(Case):
    def setUp(self) -> None:
        super().setUp()
        self.onstart = self.root / "onstart.sh"
        self.onstart.write_text("#!/bin/bash\n# vast on-start\nbash /workspace/start-heavy.sh\n")
        self.start_heavy = self.workspace / "start-heavy.sh"
        self.start_heavy.write_text("echo starting the model server\nsleep 1\n")   # no #! line
        self.fake_cli()

    def install(self, *args: str, **extra: str) -> subprocess.CompletedProcess:
        env = self.env(HEAVY_ONSTART=str(self.onstart), IDLE_LIMIT=None, HEAVY_KEY=None,
                       HEAVY_PORT=None, **extra)
        return subprocess.run(["bash", str(INSTALLER), *args], env=env,
                              capture_output=True, text=True, timeout=120)

    def fill_env_file(self) -> None:
        """What the person does after the first run: port and key of their server."""
        path = self.workspace / "heavy-watchdog.env"
        text = path.read_text().replace("HEAVY_PORT=8000", f"HEAVY_PORT={self.port}")
        path.write_text(text.replace("#HEAVY_KEY=", f"HEAVY_KEY={KEY}"))

    def test_install_hooks_both_scripts_and_starts_the_watchdog(self) -> None:
        first = self.install()
        target = self.workspace / "heavy-watchdog.sh"
        self.assertTrue(target.exists())
        self.assertTrue(os.access(target, os.X_OK))
        env_file = self.workspace / "heavy-watchdog.env"
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        # The fresh settings file points at port 8000, where nothing listens here:
        # the installer says so, exits 1, and has still started the watchdog.
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        self.assertIn("PROBLEM: cannot see the server's activity", first.stdout)
        self.assertIn("watchdog: running", first.stdout)

        lines = self.onstart.read_text().splitlines()
        self.assertEqual(lines[0], "#!/bin/bash", "the #! line stays first")
        self.assertEqual(lines[1], "# >>> foundry heavy watchdog >>>")
        self.assertIn(f"bash {target} --daemon", lines[2])
        self.assertEqual(lines[3], "# <<< foundry heavy watchdog <<<")
        self.assertEqual(lines[4:], ["# vast on-start", "bash /workspace/start-heavy.sh"])
        lines = self.start_heavy.read_text().splitlines()
        self.assertEqual(lines[0], "# >>> foundry heavy watchdog >>>", "no #! line: block on top")
        self.assertEqual(lines[3:], ["echo starting the model server", "sleep 1"])
        self.assertEqual((self.root / "onstart.sh.before-watchdog").read_text(),
                         "#!/bin/bash\n# vast on-start\nbash /workspace/start-heavy.sh\n")

        self.fill_env_file()
        second = self.install()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("ok: can see the server's activity", second.stdout)
        self.assertIn("kept the existing", second.stdout)
        self.assertEqual(self.onstart.read_text().count("foundry heavy watchdog >>>"), 1,
                         "running it again does not add the lines twice")
        self.assertIn(f"HEAVY_KEY={KEY}", env_file.read_text(), "settings survive a re-install")
        self.assertEqual((self.root / "onstart.sh.before-watchdog").read_text().count("watchdog"), 0,
                         "the kept original stays the original")

    def test_the_hooked_script_starts_the_watchdog_before_anything_else(self) -> None:
        self.install()
        self.fill_env_file()
        subprocess.run(["bash", str(self.workspace / "heavy-watchdog.sh"), "--stop"],
                       env=self.env(), capture_output=True, timeout=30)
        ran = subprocess.run(["bash", str(self.start_heavy)], env=self.env(IDLE_LIMIT=None),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        out = ran.stdout
        self.assertLess(out.index("started in the background"), out.index("starting the model server"))

    def test_a_watchdog_that_cannot_start_does_not_break_the_start_script(self) -> None:
        self.install()
        (self.workspace / "heavy-watchdog.env").write_text("IDLE_LIMIT=never\n")
        ran = subprocess.run(["bash", "-e", str(self.start_heavy)], env=self.env(IDLE_LIMIT=None),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertIn("starting the model server", ran.stdout)
        self.assertIn("WARNING: the heavy watchdog did not start", ran.stderr)

    def test_no_start_script_is_said_loudly(self) -> None:
        self.onstart.unlink()
        self.start_heavy.unlink()
        result = self.install()
        self.assertIn("NO start script starts the watchdog", result.stderr)
        self.assertIn("--daemon", result.stderr)
        result = self.install("--no-hook")
        self.assertIn("NO start script starts the watchdog", result.stderr)

    def test_hook_a_named_script_only(self) -> None:
        other = self.root / "my-start.sh"
        other.write_text("#!/bin/sh\necho hi\n")
        self.install("--hook", str(other))
        self.assertIn("foundry heavy watchdog", other.read_text())
        self.assertNotIn("foundry heavy watchdog", self.onstart.read_text())

    def test_uninstall(self) -> None:
        self.install()
        before = (self.root / "onstart.sh.before-watchdog").read_text()
        result = self.install("--uninstall")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.onstart.read_text(), before)
        self.assertEqual(self.start_heavy.read_text(), "echo starting the model server\nsleep 1\n")
        self.assertFalse((self.workspace / "heavy-watchdog.sh").exists())
        self.assertFalse((self.workspace / "run" / "heavy-watchdog.pid").exists())
        self.assertIn("no longer stops itself", result.stderr)


if __name__ == "__main__":
    unittest.main()

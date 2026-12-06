"""Tests for the Foundry Telegram bot.

Nothing here talks to the internet. One local HTTP server plays four parts:
the Telegram Bot API, the Vast.ai REST API, the LiteLLM proxy and the model
servers' /health. SSH is replaced by a small script. The real bot code runs
against them, including the real python-telegram-bot polling loop.

Run from the repo root (any OS):

    python -m unittest discover -s telegram/tests -v
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

import foundry_bot as fb  # noqa: E402

TOKEN = "123456:TEST-TOKEN-abcdefghijklmnopqrstuvwxyz"
VAST_KEY = "vast-secret-key-0123456789"
MASTER_KEY = "sk-master-secret-0123456789"
ME = 4242          # the authorised chat
STRANGER = 9999
INSTANCE = "777"

HEALTH_OUTPUT = """\
ROLE    PORT  PROCESS      HEALTH     CONTEXT
brain   8001  pid 1201     ok         32768 tokens per request, 4 slots
vision  8002  pid 1202     loading    -
fast    8003  not running  DOWN       -
watchdog: running (pid 1300) - idle 120s of 1500s
gpu memory: 41000 MiB, 49140 MiB

RESULT: 1/3 servers healthy - logs are in /workspace/logs/
"""


class World:
    """The fake outside world, shared with the HTTP handler."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        # Telegram
        self.updates: list[dict] = []
        self.next_update = 1
        self.sent: list[dict] = []
        self.telegram_calls: list[str] = []
        self.bad_tokens = 0
        # Vast
        self.actual = "exited"
        self.intended = "stopped"
        self.vast_puts: list[dict] = []
        self.vast_fail: int | None = None       # HTTP status to answer with
        self.vast_refuse: str | None = None     # {"success": false, "msg": ...}
        self.follow_requests = True             # PUT changes the state
        self.credit = 25.0
        self.vast_auth: list[str] = []
        # proxy / model servers
        self.proxy_up = True
        self.proxy_auth: list[str] = []
        self.health = {"brain": 200, "vision": 200, "fast": 503}

    def push(self, chat_id: int, text: str, edited: bool = False) -> None:
        message = {
            "message_id": 1000 + self.next_update,
            "date": int(time.time()),
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": chat_id, "is_bot": False, "first_name": "Tester"},
            "text": text,
        }
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0,
                                    "length": len(text.split()[0])}]
        with self.lock:
            key = "edited_message" if edited else "message"
            self.updates.append({"update_id": self.next_update, key: message})
            self.next_update += 1

    def texts(self) -> list[str]:
        with self.lock:
            return [m["text"] for m in self.sent]


class Handler(BaseHTTPRequestHandler):
    world: World
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def _reply(self, code: int, payload) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass        # the client hung up first (bot shutting down)

    def _params(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if "json" in (self.headers.get("Content-Type") or ""):
            return json.loads(raw or b"{}")
        return {k: v[0] for k, v in parse_qs(raw.decode()).items()}

    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_PUT(self) -> None:
        self._route("PUT")

    def _route(self, method: str) -> None:
        w = self.world
        path = urlparse(self.path).path
        params = self._params() if method in ("POST", "PUT") else {}

        if path.startswith("/bot"):
            token, _, call = path[4:].partition("/")
            if token != TOKEN:
                w.bad_tokens += 1
                return self._reply(404, {"ok": False, "error_code": 404, "description": "Not Found"})
            with w.lock:
                w.telegram_calls.append(call)
            return self._telegram(call, params)

        if path.startswith("/api/v0/"):
            with w.lock:
                w.vast_auth.append(self.headers.get("Authorization") or "")
            if self.headers.get("Authorization") != f"Bearer {VAST_KEY}":
                return self._reply(403, {"success": False, "error": "auth_error",
                                         "msg": "This action requires login."})
            if w.vast_fail:
                return self._reply(w.vast_fail, {"detail": "API requests too frequent"}
                                   if w.vast_fail == 429 else {"success": False, "msg": "boom"})
            if path == f"/api/v0/instances/{INSTANCE}/":
                if method == "PUT":
                    with w.lock:
                        w.vast_puts.append(params)
                        if w.vast_refuse:
                            return self._reply(200, {"success": False, "msg": w.vast_refuse})
                        if w.follow_requests:
                            w.intended = params["state"]
                    return self._reply(200, {"success": True})
                return self._reply(200, {"instances": {
                    "id": int(INSTANCE), "actual_status": w.actual,
                    "intended_status": w.intended, "gpu_name": "RTX A6000", "num_gpus": 1,
                    "dph_total": 0.45, "status_msg": "success, running ubuntu"}})
            if path == "/api/v0/users/current/":
                return self._reply(200, {"id": 1, "credit": w.credit})
            return self._reply(200, {"instances": None})

        if path == "/v1/models":
            with w.lock:
                w.proxy_auth.append(self.headers.get("Authorization") or "")
            if not w.proxy_up:
                return self._reply(500, {"error": "down"})
            if self.headers.get("Authorization") != f"Bearer {MASTER_KEY}":
                return self._reply(401, {"error": "bad key"})
            return self._reply(200, {"data": [{"id": "brain"}, {"id": "vision"}, {"id": "fast"}]})

        if path.startswith("/health/"):
            return self._reply(w.health[path.rsplit("/", 1)[1]], {"status": "x"})

        self._reply(404, {"error": "no such path"})

    def _telegram(self, call: str, params: dict) -> None:
        w = self.world
        if call == "getMe":
            return self._reply(200, {"ok": True, "result": {
                "id": 1, "is_bot": True, "first_name": "Foundry", "username": "foundry_test_bot",
                "can_join_groups": False, "can_read_all_group_messages": False,
                "supports_inline_queries": False}})
        if call == "deleteWebhook":
            if str(params.get("drop_pending_updates", "")).lower() == "true":
                with w.lock:
                    w.updates.clear()
            return self._reply(200, {"ok": True, "result": True})
        if call == "getUpdates":
            offset = int(params.get("offset") or 0)
            deadline = time.time() + 0.15
            while True:
                with w.lock:
                    w.updates = [u for u in w.updates if u["update_id"] >= offset]
                    ready = list(w.updates)
                if ready or time.time() > deadline:
                    return self._reply(200, {"ok": True, "result": ready})
                time.sleep(0.02)
        if call == "sendMessage":
            with w.lock:
                w.sent.append({"chat_id": int(params["chat_id"]), "text": params["text"]})
            return self._reply(200, {"ok": True, "result": {
                "message_id": 1, "date": int(time.time()),
                "chat": {"id": int(params["chat_id"]), "type": "private"}, "text": params["text"]}})
        return self._reply(200, {"ok": True, "result": True})


def start_server(world: World) -> tuple[ThreadingHTTPServer, str]:
    handler = type("BoundHandler", (Handler,), {"world": world})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    server.handle_error = lambda *args: None     # clients hanging up at shutdown
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def write_fake_ssh(folder: Path, output: str, exit_code: int = 1) -> str:
    """Stands in for ssh.exe: records its arguments, prints canned output."""
    script = folder / "fake-ssh.py"
    script.write_text(
        "import sys, pathlib\n"
        f"pathlib.Path({str(folder / 'ssh-args.txt')!r}).write_text('\\n'.join(sys.argv[1:]))\n"
        f"sys.stdout.write({output!r})\n"
        f"sys.exit({exit_code})\n")
    if sys.platform == "win32":
        launcher = folder / "fake-ssh.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
        return str(launcher)
    launcher = folder / "fake-ssh"
    launcher.write_text(f"#!/bin/sh\nexec {sys.executable!r} {str(script)!r} \"$@\"\n")
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    return str(launcher)


# --------------------------------------------------------------------------
# Pure functions
# --------------------------------------------------------------------------

class EnvFileTests(unittest.TestCase):
    def test_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_bytes(
                b"# comment\r\n"
                b"TELEGRAM_BOT_TOKEN=abc:def\r\n"
                b"TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID}\r\n"
                b"QUOTED=\"hello world\"\r\n"
                b"export EXPORTED=yes\r\n"
                b"VAST_SSH_KEY=C:\\foundry\\keys\\vast_key\r\n"
                b"not a setting\r\n"
                b"EMPTY=\r\n")
            values = fb.read_env_file(path)
        self.assertEqual(values["TELEGRAM_BOT_TOKEN"], "abc:def")
        self.assertNotIn("TELEGRAM_CHAT_ID", values, "an unfilled placeholder counts as not set")
        self.assertEqual(values["QUOTED"], "hello world")
        self.assertEqual(values["EXPORTED"], "yes")
        self.assertEqual(values["VAST_SSH_KEY"], r"C:\foundry\keys\vast_key")
        self.assertEqual(values["EMPTY"], "")

    def test_missing_file(self) -> None:
        self.assertEqual(fb.read_env_file(Path("/nonexistent/.env")), {})

    def test_config_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text(
                "TELEGRAM_BOT_TOKEN=1:a\nTELEGRAM_CHAT_ID=-100123\nVAST_ID=5\n"
                "VAST_API_KEY=${VAST_API_KEY}\nTELEGRAM_DAILY_COST=1\n"
                "TELEGRAM_DAILY_COST_TIME=07:30\n")
            saved = {k: os.environ.pop(k) for k in list(os.environ)
                     if k.startswith(("TELEGRAM_", "VAST_", "FOUNDRY_", "BOT_"))}
            try:
                cfg = fb.Config.load(root)
            finally:
                os.environ.update(saved)
        self.assertEqual(cfg.chat_id, -100123)
        self.assertEqual(cfg.vast_id, "5")
        self.assertEqual(cfg.vast_api_key, "")
        self.assertTrue(cfg.daily_cost)
        self.assertEqual(cfg.daily_cost_time, (7, 30))
        self.assertEqual(cfg.vast_api_url, "https://cloud.vast.ai/api/v0")
        self.assertEqual(cfg.poll_interval, 60.0)

    def test_bad_chat_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("TELEGRAM_BOT_TOKEN=1:a\nTELEGRAM_CHAT_ID=@myname\n")
            saved = os.environ.pop("TELEGRAM_CHAT_ID", None)
            try:
                cfg = fb.Config.load(root)
            finally:
                if saved is not None:
                    os.environ["TELEGRAM_CHAT_ID"] = saved
        self.assertIsNone(cfg.chat_id, "a non-numeric chat id must not authorise anyone")
        self.assertTrue(cfg.chat_id_problem)


class StateTests(unittest.TestCase):
    def test_stable_state(self) -> None:
        cases = [
            ("running", "running", "running"),
            ("exited", "stopped", "stopped"),
            ("exited", "running", None),        # start requested, not up yet
            ("running", "stopped", None),       # stop requested, still up
            ("loading", "running", None),
            ("offline", "running", "offline"),
            (None, "running", None),
        ]
        for actual, intended, expected in cases:
            inst = {"actual_status": actual, "intended_status": intended}
            self.assertEqual(fb.stable_state(inst), expected, (actual, intended))

    def test_describe_state(self) -> None:
        d = fb.describe_state
        self.assertEqual(d({"actual_status": "running", "intended_status": "running"}), "running")
        self.assertEqual(d({"actual_status": "loading", "intended_status": "running"}),
                         "starting (loading)")
        self.assertEqual(d({"actual_status": "running", "intended_status": "stopped"}), "stopping")
        self.assertEqual(d({"actual_status": "exited", "intended_status": "stopped"}), "stopped")

    def test_durations(self) -> None:
        self.assertEqual(fb.fmt_duration(42), "42s")
        self.assertEqual(fb.fmt_duration(125), "2m 05s")
        self.assertEqual(fb.fmt_duration(3725), "1h 02m")
        self.assertEqual(fb.fmt_hours(10), "not at all")
        self.assertEqual(fb.fmt_hours(1800), "about 30 min")
        self.assertEqual(fb.fmt_hours(9000), "about 2.5 h")


class HealthFormatTests(unittest.TestCase):
    def test_table(self) -> None:
        text = fb.format_health(HEALTH_OUTPUT)
        self.assertEqual(text.splitlines(), [
            "Pod health: 1/3 servers healthy - logs are in /workspace/logs/",
            "brain :8001 ok (32768 tokens per request, 4 slots)",
            "vision :8002 loading",
            "fast :8003 DOWN, process not running",
            "watchdog: running (pid 1300) - idle 120s of 1500s",
            "gpu memory: 41000 MiB, 49140 MiB",
        ])

    def test_real_script_layout(self) -> None:
        # The exact printf layout pod/healthcheck.sh uses.
        rows = [("brain", "8001", "pid 12345", "ok", "32768 tokens per request, 4 slots"),
                ("vision", "8002", "pid 99", "HTTP 500", "-"),
                ("fast", "8003", "not running", "DOWN", "-")]
        out = "%-7s %-5s %-12s %-10s %s\n" % ("ROLE", "PORT", "PROCESS", "HEALTH", "CONTEXT")
        out += "".join("%-7s %-5s %-12s %-10s %s\n" % r for r in rows)
        out += "watchdog: NOT RUNNING (instance will not auto-stop; run pod/start-servers.sh)\n"
        out += "\nRESULT: 1/3 servers healthy - logs are in /workspace/logs/\n"
        lines = fb.format_health(out).splitlines()
        self.assertEqual(lines[2], "vision :8002 HTTP 500")
        self.assertEqual(lines[3], "fast :8003 DOWN, process not running")
        self.assertTrue(lines[4].startswith("watchdog: NOT RUNNING"))

    def test_not_a_table(self) -> None:
        self.assertIsNone(fb.format_health("ssh: connect to host 1.2.3.4 port 22: timed out"))
        self.assertIsNone(fb.format_health(""))


class RedactionTests(unittest.TestCase):
    def test_redact(self) -> None:
        fb.set_secrets([TOKEN, VAST_KEY])
        try:
            self.assertEqual(fb.redact(f"GET https://api.telegram.org/bot{TOKEN}/getMe"),
                             "GET https://api.telegram.org/bot[redacted]/getMe")
            self.assertNotIn(VAST_KEY, fb.redact(f"Bearer {VAST_KEY}"))
        finally:
            fb.set_secrets([])


# --------------------------------------------------------------------------
# The real bot against the fake world
# --------------------------------------------------------------------------

class BotTestCase(unittest.IsolatedAsyncioTestCase):
    chat_id: int | None = ME
    daily_cost = False
    initial_state: dict | None = None
    queued_before_start: list[tuple[int, str]] = []
    instance_running = False        # what Vast reports when the bot starts

    async def asyncSetUp(self) -> None:
        self.world = World()
        if self.instance_running:
            self.world.actual = self.world.intended = "running"
        self.server, self.base = start_server(self.world)
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "logs").mkdir()
        (root / ".env").write_text(
            "VAST_SSH_IP=203.0.113.7\nVAST_SSH_PORT=41022\nVAST_SSH_KEY=/keys/vast_key\n")
        self.root = root
        self.ssh = write_fake_ssh(root, HEALTH_OUTPUT)
        self.cfg = fb.Config(
            root=root, env_file=root / ".env", log_dir=root / "logs",
            state_file=root / "logs" / "bot-state.json",
            token=TOKEN, chat_id=self.chat_id, vast_id=INSTANCE, vast_api_key=VAST_KEY,
            vast_api_url=self.base + "/api/v0", master_key=MASTER_KEY, proxy_url=self.base,
            server_urls={r: f"{self.base}/health/{r}" for r, _ in fb.ROLES},
            poll_interval=0.15, wait_interval=0.05, start_timeout=1.5, stop_timeout=1.5,
            daily_cost=self.daily_cost, daily_cost_time=(0, 0),
            ssh_bin=self.ssh, ssh_timeout=10, telegram_api_base=self.base)
        if self.initial_state is not None:
            self.cfg.state_file.write_text(json.dumps(self.initial_state))
        for chat, text in self.queued_before_start:
            self.world.push(chat, text)

        # Capture the bot's log the way production does (redacting formatter).
        self.log_path = root / "logs" / "test-bot.log"
        import logging
        self.log_handler = logging.FileHandler(self.log_path, encoding="utf-8")
        self.log_handler.setFormatter(fb._RedactingFormatter("%(levelname)s %(name)s %(message)s"))
        self.root_logger = logging.getLogger()
        self.old_level = self.root_logger.level
        self.root_logger.addHandler(self.log_handler)
        self.root_logger.setLevel(logging.DEBUG)       # worst case: everything is logged
        fb.set_secrets(self.cfg.secrets())

        self.bot = fb.FoundryBot(self.cfg)
        self.stop = asyncio.Event()
        self.task = asyncio.create_task(self.bot.run(self.stop, install_signals=False))
        await self.until(lambda: "getUpdates" in self.world.telegram_calls, "bot starts polling")

    async def asyncTearDown(self) -> None:
        self.stop.set()
        try:
            await asyncio.wait_for(self.task, 10)
        finally:
            await asyncio.to_thread(self.server.shutdown)
            self.server.server_close()
            self.root_logger.removeHandler(self.log_handler)
            self.root_logger.setLevel(self.old_level)
            self.log_handler.close()
            fb.set_secrets([])
            self.tmp.cleanup()

    async def until(self, condition, what: str, timeout: float = 6.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.task.done():
                self.task.result()      # surface a crash
                self.fail(f"bot exited while waiting for: {what}")
            if condition():
                return
            await asyncio.sleep(0.02)
        self.fail(f"timed out waiting for: {what}; messages so far: {self.world.texts()}")

    async def ask(self, text: str, chat: int = ME) -> str:
        """Send a command and return the next message the bot sends."""
        before = len(self.world.sent)
        self.world.push(chat, text)
        await self.until(lambda: len(self.world.sent) > before, f"a reply to {text}")
        return self.world.texts()[before]

    async def quiet(self, seconds: float = 0.5) -> None:
        await asyncio.sleep(seconds)


class CommandTests(BotTestCase):
    async def test_help(self) -> None:
        reply = await self.ask("/help")
        for command in ("/status", "/start", "/stop", "/health", "/help"):
            self.assertIn(command, reply)
        self.assertEqual(self.world.sent[0]["chat_id"], ME)

    async def test_status_stopped(self) -> None:
        reply = await self.ask("/status")
        self.assertIn(f"Instance {INSTANCE}: stopped", reply)
        self.assertIn("1x RTX A6000, $0.450/h while running", reply)
        self.assertIn("Stack: reachable (proxy lists brain, vision, fast)", reply)
        self.assertNotIn("Model servers", reply, "no tunnel check while the pod is stopped")
        self.assertEqual(self.world.proxy_auth[-1], f"Bearer {MASTER_KEY}")
        self.assertEqual(self.world.vast_auth[-1], f"Bearer {VAST_KEY}")

    async def test_status_proxy_down(self) -> None:
        self.world.proxy_up = False
        reply = await self.ask("/status")
        self.assertIn("Stack: NOT reachable", reply)
        self.assertIn("HTTP 500", reply)

    async def test_status_proxy_not_listening(self) -> None:
        self.cfg.proxy_url = "http://127.0.0.1:9"       # nothing listens there
        reply = await self.ask("/status")
        self.assertIn("Stack: NOT reachable (the proxy on localhost:4000 did not answer", reply)

    async def test_status_survives_vast_failure(self) -> None:
        self.world.vast_fail = 500
        reply = await self.ask("/status")
        self.assertIn("Instance: unknown (Vast API error HTTP 500: boom)", reply)
        self.assertIn("Stack: reachable", reply)
        self.world.vast_fail = None
        self.assertIn("/status", await self.ask("/help"), "the bot keeps working afterwards")

    async def test_start_then_running(self) -> None:
        first = await self.ask("/start")
        self.assertIn("Start requested", first)
        self.assertEqual(self.world.vast_puts, [{"state": "running"}])
        self.world.actual = "loading"
        await self.quiet(0.2)
        self.assertEqual(len(self.world.sent), 1, "nothing is announced while it is loading")
        self.world.actual = "running"
        await self.until(lambda: len(self.world.sent) >= 2, "the running message")
        self.assertIn(f"Instance {INSTANCE} is running (took", self.world.texts()[1])
        await self.quiet()
        self.assertEqual(len(self.world.sent), 2, "the monitor must not announce it a second time")

    async def test_start_twice(self) -> None:
        await self.ask("/start")
        self.assertIn("Already starting", await self.ask("/start"))
        self.assertEqual(len(self.world.vast_puts), 1)

    async def test_start_refused_by_vast(self) -> None:
        self.world.vast_refuse = "resources_unavailable"
        reply = await self.ask("/start")
        self.assertIn("/start failed: resources_unavailable", reply)
        self.assertIsNone(self.bot.waiting_for)

    async def test_start_times_out(self) -> None:
        await self.ask("/start")                        # stays "exited" forever
        await self.until(lambda: len(self.world.sent) >= 2, "the timeout message")
        text = self.world.texts()[1]
        self.assertIn("is not running after", text)
        self.assertIn("/stop to cancel", text)

    async def test_stop_when_already_stopped(self) -> None:
        self.assertIn("already stopped", await self.ask("/stop"))
        self.assertEqual(self.world.vast_puts, [])

    async def test_stop_cancels_a_pending_start(self) -> None:
        await self.ask("/start")
        reply = await self.ask("/stop")
        self.assertIn("Stop requested", reply)
        self.assertEqual([p["state"] for p in self.world.vast_puts], ["running", "stopped"])
        self.world.actual = "exited"
        await self.until(lambda: any("has stopped" in t for t in self.world.texts()), "stop confirmed")
        await self.quiet(1.8)                           # past the start timeout
        self.assertFalse(any("is not running after" in t for t in self.world.texts()),
                         "the cancelled start must not report a timeout")

    async def test_stop_reports_a_vast_failure(self) -> None:
        self.world.vast_fail = 429
        reply = await self.ask("/stop")
        self.assertIn("/stop failed: Vast API is rate limiting", reply)

    async def test_health_while_stopped(self) -> None:
        reply = await self.ask("/health")
        self.assertIn("is stopped, so there are no servers to check", reply)
        self.assertFalse((self.root / "ssh-args.txt").exists(), "no SSH attempt at a stopped pod")

    async def test_unknown_text(self) -> None:
        self.assertIn("/help", await self.ask("hello"))


class RunningCommandTests(BotTestCase):
    instance_running = True

    async def test_status_running(self) -> None:
        reply = await self.ask("/status")
        self.assertIn(f"Instance {INSTANCE}: running", reply)
        self.assertIn("Model servers: brain ok, vision ok, fast loading", reply)

    async def test_start_when_already_running(self) -> None:
        self.assertIn("already running", await self.ask("/start"))
        self.assertEqual(self.world.vast_puts, [])

    async def test_stop(self) -> None:
        first = await self.ask("/stop")
        self.assertIn("Stop requested", first)
        self.assertEqual(self.world.vast_puts, [{"state": "stopped"}])
        self.world.actual = "exited"
        await self.until(lambda: len(self.world.sent) >= 2, "the stopped message")
        self.assertIn("has stopped (took", self.world.texts()[1])
        await self.quiet()
        self.assertEqual(len(self.world.sent), 2)

    async def test_health(self) -> None:
        reply = await self.ask("/health")
        self.assertIn("Pod health: 1/3 servers healthy", reply)
        self.assertIn("brain :8001 ok (32768 tokens per request, 4 slots)", reply)
        self.assertIn("fast :8003 DOWN, process not running", reply)
        args = (self.root / "ssh-args.txt").read_text().splitlines()
        self.assertEqual(args[-2:], ["root@203.0.113.7", "bash /workspace/foundry/pod/healthcheck.sh"])
        self.assertEqual(args[args.index("-p") + 1], "41022")
        self.assertEqual(args[args.index("-i") + 1], "/keys/vast_key")
        self.assertIn("BatchMode=yes", args)

    async def test_health_ssh_failure(self) -> None:
        self.cfg.ssh_bin = write_fake_ssh(self.root, "", exit_code=255)
        reply = await self.ask("/health")
        self.assertIn("/health could not get the pod's healthcheck", reply)
        self.assertIn("SSH address may have changed", reply)

    async def test_health_reads_env_each_time(self) -> None:
        (self.root / ".env").write_text("VAST_SSH_IP=198.51.100.9\nVAST_SSH_PORT=555\n")
        await self.ask("/health")
        args = (self.root / "ssh-args.txt").read_text().splitlines()
        self.assertIn("root@198.51.100.9", args)
        self.assertEqual(args[args.index("-p") + 1], "555")

class SecurityTests(BotTestCase):
    instance_running = True

    async def test_other_chats_are_ignored(self) -> None:
        for text in ("/start", "/stop", "/status", "/health", "/help", "hello"):
            self.world.push(STRANGER, text)
        reply = await self.ask("/help")                 # ours, queued after theirs
        self.assertIn("/status", reply)
        await self.quiet(0.3)
        self.assertEqual(self.world.vast_puts, [], "a stranger must not start or stop anything")
        self.assertEqual({m["chat_id"] for m in self.world.sent}, {ME}, "strangers get no reply")
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn(f"ignored a message from chat id {STRANGER}", self.log_path.read_text())

    async def test_edited_messages_do_nothing(self) -> None:
        self.world.push(ME, "/start", edited=True)
        await self.ask("/help")
        await self.quiet(0.2)
        self.assertEqual(self.world.vast_puts, [])

    async def test_secrets_never_reach_the_log(self) -> None:
        await self.ask("/status")
        await self.ask("/health")
        self.world.vast_fail = 500
        await self.ask("/status")
        logged = self.log_path.read_text()
        self.assertGreater(len(logged), 200, "DEBUG logging was captured")
        for secret in (TOKEN, VAST_KEY, MASTER_KEY):
            self.assertNotIn(secret, logged)
        for text in self.world.texts():
            for secret in (TOKEN, VAST_KEY, MASTER_KEY):
                self.assertNotIn(secret, text)

    async def test_only_message_updates_are_requested(self) -> None:
        self.assertEqual(self.world.bad_tokens, 0)
        self.assertIn("deleteWebhook", self.world.telegram_calls, "long polling, no webhook")
        self.assertNotIn("setWebhook", self.world.telegram_calls)


class StaleCommandTests(BotTestCase):
    queued_before_start = [(ME, "/start")]

    async def test_commands_sent_while_offline_are_dropped(self) -> None:
        await self.ask("/help")
        await self.quiet(0.3)
        self.assertEqual(self.world.vast_puts, [], "an old /start must not start the instance")


class NoChatIdTests(BotTestCase):
    chat_id = None

    async def test_setup_mode_answers_nobody_and_logs_the_id(self) -> None:
        self.world.push(ME, "/start")
        self.world.push(ME, "/status")
        await self.until(lambda: f"chat id {ME}" in self.log_path.read_text(), "the id in the log")
        await self.quiet(0.3)
        self.assertEqual(self.world.sent, [])
        self.assertEqual(self.world.vast_puts, [])
        self.assertEqual(self.world.vast_auth, [], "no Vast polling without an owner")
        self.assertIn(f"TELEGRAM_CHAT_ID={ME}", self.log_path.read_text())


class NotificationTests(BotTestCase):
    async def test_state_changes_are_announced_once(self) -> None:
        await self.until(lambda: self.bot.state.get("announced") == "stopped", "first look")
        await self.quiet(0.3)
        self.assertEqual(self.world.sent, [], "the first observation is not a change")

        self.world.intended, self.world.actual = "running", "loading"
        await self.quiet(0.4)
        self.assertEqual(self.world.sent, [], "loading is not announced")

        self.world.actual = "running"
        await self.until(lambda: len(self.world.sent) == 1, "running announced")
        self.assertEqual(self.world.texts()[0],
                         f"Instance {INSTANCE} is now RUNNING (was stopped). "
                         "It costs $0.450/h until it stops.")

        self.world.intended, self.world.actual = "stopped", "exited"   # e.g. the watchdog
        await self.until(lambda: len(self.world.sent) == 2, "stopped announced")
        self.assertIn(f"Instance {INSTANCE} is now STOPPED (was running)", self.world.texts()[1])
        self.assertIn("idle watchdog", self.world.texts()[1])
        await self.quiet(0.5)
        self.assertEqual(len(self.world.sent), 2, "no repeats")

    async def test_vast_outage_is_survived(self) -> None:
        await self.until(lambda: self.bot.state.get("announced") == "stopped", "first look")
        self.world.vast_fail = 500
        await self.quiet(0.5)
        self.assertEqual(self.world.sent, [], "an API outage is logged, not announced")
        self.world.vast_fail = None
        self.world.intended = self.world.actual = "running"
        await self.until(lambda: len(self.world.sent) == 1, "announcements resume")
        self.assertIn("monitor: Vast API error HTTP 500", self.log_path.read_text())


class RestartNotificationTests(BotTestCase):
    initial_state = {"announced": "running"}

    async def test_change_while_the_bot_was_down_is_announced(self) -> None:
        # The saved state says "running"; Vast now says stopped.
        await self.until(lambda: len(self.world.sent) == 1, "the missed change")
        self.assertIn("is now STOPPED (was running)", self.world.texts()[0])
        saved = json.loads(self.cfg.state_file.read_text())
        self.assertEqual(saved["announced"], "stopped")


class DailyCostTests(BotTestCase):
    daily_cost = True
    initial_state = {
        "announced": "stopped",
        "daily_date": (datetime.now() - timedelta(days=1)).date().isoformat(),
        "daily_credit": 27.5, "run_seconds": 9000.0, "run_cost": 1.125, "rate": 0.45,
    }

    async def test_daily_line(self) -> None:
        await self.until(lambda: len(self.world.sent) == 1, "the daily line")
        self.assertEqual(
            self.world.texts()[0],
            f"Daily cost: instance {INSTANCE} ran about 2.5 h since the last report, roughly "
            "$1.12 at $0.450/h. It is stopped now. Vast credit: $25.00 (-2.50 since the last "
            "report).")
        await self.quiet(0.5)
        self.assertEqual(len(self.world.sent), 1, "once per day")
        saved = json.loads(self.cfg.state_file.read_text())
        self.assertEqual(saved["daily_date"], datetime.now().date().isoformat())
        self.assertEqual(saved["daily_credit"], 25.0)
        self.assertLess(saved["run_seconds"], 1.0)


class DailyCostFirstDayTests(BotTestCase):
    daily_cost = True

    async def test_first_day_only_sets_the_baseline(self) -> None:
        await self.until(lambda: self.bot.state.get("daily_date") is not None, "baseline")
        await self.quiet(0.4)
        self.assertEqual(self.world.sent, [])
        self.assertEqual(self.bot.state["daily_credit"], 25.0)


class RuntimeAccountingTests(BotTestCase):
    async def test_running_time_is_counted(self) -> None:
        self.world.intended = self.world.actual = "running"
        await self.until(lambda: self.bot.state.get("run_seconds", 0) > 0.3, "time accumulates")
        self.assertGreater(self.bot.state["run_cost"], 0)
        self.world.intended, self.world.actual = "stopped", "exited"
        await self.until(lambda: self.bot.state.get("seen_running") is False, "seen stopped")
        counted = self.bot.state["run_seconds"]
        await self.quiet(0.5)
        self.assertEqual(self.bot.state["run_seconds"], counted, "stopped time is not counted")


class VastClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.world = World()
        self.server, self.base = start_server(self.world)
        self.http = httpx.AsyncClient()
        self.cfg = fb.Config(root=Path("."), env_file=Path(".env"), log_dir=Path("."),
                             state_file=Path("s.json"), vast_id=INSTANCE, vast_api_key=VAST_KEY,
                             vast_api_url=self.base + "/api/v0")
        self.vast = fb.Vast(self.cfg, self.http)

    async def asyncTearDown(self) -> None:
        await self.http.aclose()
        await asyncio.to_thread(self.server.shutdown)
        self.server.server_close()

    async def test_wrong_key(self) -> None:
        self.cfg.vast_api_key = "wrong"
        with self.assertRaisesRegex(fb.VastError, "rejected the key"):
            await self.vast.instance()

    async def test_missing_settings(self) -> None:
        self.cfg.vast_api_key = ""
        with self.assertRaisesRegex(fb.VastError, "VAST_API_KEY not set"):
            await self.vast.instance()

    async def test_unknown_instance(self) -> None:
        self.cfg.vast_id = "1"
        with self.assertRaisesRegex(fb.VastError, "instance 1 not found"):
            await self.vast.instance()

    async def test_unreachable(self) -> None:
        self.cfg.vast_api_url = "http://127.0.0.1:9/api/v0"
        with self.assertRaisesRegex(fb.VastError, "not reachable"):
            await self.vast.instance()

    async def test_set_state_and_credit(self) -> None:
        await self.vast.set_state("running")
        self.assertEqual(self.world.vast_puts, [{"state": "running"}])
        self.assertEqual((await self.vast.instance())["intended_status"], "running")
        self.assertEqual(await self.vast.credit(), 25.0)


class MainTests(unittest.TestCase):
    """The real entry point, as a separate process, reading a real .env."""

    def setUp(self) -> None:
        self.world = World()
        self.server, self.base = start_server(self.world)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "telegram").mkdir()
        shutil.copy(Path(fb.__file__), self.root / "telegram" / "foundry_bot.py")
        self.proc: subprocess.Popen | None = None

    def tearDown(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(10)
            self.proc.stdout.close()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def write_env(self, **overrides: str) -> None:
        values = {
            "TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": str(ME), "VAST_ID": INSTANCE,
            "VAST_API_KEY": VAST_KEY, "LITELLM_MASTER_KEY": MASTER_KEY,
            "VAST_API_URL": self.base + "/api/v0", "FOUNDRY_PROXY_URL": self.base,
            "TELEGRAM_API_BASE": self.base, "BOT_POLL_INTERVAL": "0.2",
        }
        values.update(overrides)
        (self.root / ".env").write_text("".join(f"{k}={v}\r\n" for k, v in values.items()))

    def launch(self) -> subprocess.Popen:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("TELEGRAM_", "VAST_", "FOUNDRY_", "BOT_", "LITELLM_"))}
        self.proc = subprocess.Popen(
            [sys.executable, str(self.root / "telegram" / "foundry_bot.py")],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return self.proc

    def log_text(self) -> str:
        try:
            return (self.root / "logs" / "bot.log").read_text()
        except OSError:
            return ""

    def wait(self, condition, what: str, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.05)
        self.fail(f"timed out waiting for: {what}\nlog:\n{self.log_text()}")

    def test_runs_from_env_file_and_stops_cleanly(self) -> None:
        self.write_env()
        proc = self.launch()
        self.wait(lambda: "bot online" in self.log_text(), "bot online")
        self.world.push(ME, "/status")
        self.wait(lambda: len(self.world.sent) == 1, "a /status reply")
        self.assertIn("Stack: reachable (proxy lists brain, vision, fast)", self.world.texts()[0])
        self.world.intended = self.world.actual = "running"
        self.wait(lambda: len(self.world.sent) == 2, "a state change message")
        self.assertIn("is now RUNNING (was stopped)", self.world.texts()[1])

        state = json.loads((self.root / "logs" / "bot-state.json").read_text())
        self.assertEqual(state["announced"], "running")
        logged = self.log_text()
        self.assertIn(f"answering chat id {ME} only", logged)
        for secret in (TOKEN, VAST_KEY, MASTER_KEY):
            self.assertNotIn(secret, logged)

        if sys.platform != "win32":
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(15), 0)
            self.assertNotIn(TOKEN, proc.stdout.read().decode(errors="replace"))

    def test_no_token_exits_with_code_2(self) -> None:
        self.write_env(TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN}")
        proc = self.launch()
        self.assertEqual(proc.wait(15), 2)
        self.assertIn("TELEGRAM_BOT_TOKEN is not set", self.log_text())
        self.assertEqual(self.world.telegram_calls, [])

    def test_rejected_token_does_not_crash(self) -> None:
        self.write_env(TELEGRAM_BOT_TOKEN="111:wrong-token-wrong-token")
        proc = self.launch()
        self.wait(lambda: "Telegram rejected TELEGRAM_BOT_TOKEN" in self.log_text(), "the error line")
        self.assertIsNone(proc.poll(), "it waits and retries instead of exiting")
        self.assertNotIn("111:wrong-token-wrong-token", self.log_text())

    def test_telegram_unreachable_does_not_crash(self) -> None:
        self.write_env(TELEGRAM_API_BASE="http://127.0.0.1:9")
        proc = self.launch()
        self.wait(lambda: "Telegram not reachable" in self.log_text(), "the warning line")
        self.assertIsNone(proc.poll(), "it waits and retries instead of exiting")
        self.assertNotIn("Traceback", self.log_text())


if __name__ == "__main__":
    unittest.main()

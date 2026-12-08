"""Tests for the Foundry Telegram bot.

Nothing here talks to the internet. One local HTTP server plays four parts:
the Telegram Bot API, the Vast.ai REST API (with several instances), the
LiteLLM proxy and the model servers' /health. SSH is replaced by a small
script. The real bot code runs against them, including the real
python-telegram-bot polling loop.

Run from the repo root (any OS):

    python -m unittest discover -s telegram/tests -v
"""

from __future__ import annotations

import asyncio
import json
import logging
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
OTHER = 5151       # a second authorised chat (only in the multi-chat tests)
STRANGER = 9999

A, B, C = "101", "202", "303"      # pool members, in priority order
H = "909"                          # the heavy instance (only in the heavy tests)
HEAVY_KEY = "heavy-server-key-0123456789"
WATCHDOG_OK = "watchdog: running (pid 4321) - idle 0s of 1500s\n"

HEALTH_OUTPUT = """\
ROLE    PORT  PROCESS      HEALTH     CONTEXT
brain   8001  pid 1201     ok         32768 tokens per request, 4 slots
vision  8002  pid 1202     loading    -
fast    8003  not running  DOWN       -
watchdog: running (pid 1300) - idle 120s of 1500s
gpu memory: 41000 MiB, 49140 MiB

RESULT: 1/3 servers healthy - logs are in /workspace/logs/
"""


def make_instance(instance_id: str, label: str, rate: float, octet: int) -> dict:
    return {
        "id": int(instance_id), "label": label, "actual_status": "exited",
        "intended_status": "stopped", "gpu_name": "RTX A6000", "num_gpus": 1,
        "dph_total": rate, "status_msg": "", "image_runtype": "ssh_direc ssh_proxy",
        "public_ipaddr": f"198.51.100.{octet}", "ssh_host": f"ssh{octet}.vast.ai",
        "ssh_port": 30000 + octet, "ports": {},
        # test knobs (never sent to the bot)
        "_on_start": "run",     # run | stuck | refuse
        "_on_stop": "stop",     # stop | ignore
        "_fail": None,          # HTTP status for every call on this instance
        "_direct_port": 40000 + octet,
    }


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
        self.names = {ME: "Tester", OTHER: "Second Person", STRANGER: "Stranger"}
        self.never_opened: set[int] = set()         # chats Telegram does not know for the bot
        self.menus: list[int] = []                  # chats that got a command menu
        self.broken_lookup = False                  # getChat answers with an error
        # Vast
        self.instances: dict[str, dict] = {
            A: make_instance(A, "alpha", 0.45, 11),
            B: make_instance(B, "beta", 0.40, 22),
            C: make_instance(C, "gamma", 0.50, 33),
        }
        self.not_pool: set[str] = set()             # instances that are not pool members
        self.heavy_health = 200                     # /health of the heavy model server
        self.heavy_models = 200                     # its /v1/models (with the right key)
        self.heavy_auth: list[str] = []
        self.puts: list[tuple[str, str]] = []       # (instance id, requested state)
        self.vast_fail: int | None = None           # HTTP status for every Vast call
        self.most_wanted = 0                        # most instances up or coming up at once
        self.credit = 25.0
        self.vast_auth: list[str] = []
        # proxy / model servers
        self.proxy_up = True
        self.proxy_auth: list[str] = []
        self.health = {"brain": 200, "vision": 200, "fast": 200}

    # ---- helpers for tests ----
    def set(self, instance_id: str, actual: str, intended: str | None = None) -> None:
        with self.lock:
            inst = self.instances[instance_id]
            inst["actual_status"] = actual
            if intended is not None:
                inst["intended_status"] = intended
            self._sync(inst)
            self._count()

    def run(self, instance_id: str) -> None:
        self.set(instance_id, "running", "running")

    def _sync(self, inst: dict) -> None:
        up = inst["actual_status"] == "running" and inst["_direct_port"]
        inst["ports"] = ({"22/tcp": [{"HostIp": "0.0.0.0", "HostPort": str(inst["_direct_port"])}]}
                         if up else {})

    def _count(self) -> None:
        wanted = sum(1 for key, i in self.instances.items() if key not in self.not_pool
                     and (i["actual_status"] == "running" or i["intended_status"] == "running"))
        self.most_wanted = max(self.most_wanted, wanted)

    def push(self, chat_id: int, text: str, edited: bool = False,
             sender: tuple[int, str] | None = None) -> None:
        """A message arrives. sender=(user id, first name) is for group
        chats; in a private chat the user is the chat."""
        user_id, first_name = sender or (chat_id, self.names.get(chat_id, "Someone"))
        message = {
            "message_id": 1000 + self.next_update,
            "date": int(time.time()),
            "chat": ({"id": chat_id, "type": "group", "title": "Ops room"} if chat_id < 0
                     else {"id": chat_id, "type": "private"}),
            "from": {"id": user_id, "is_bot": False, "first_name": first_name},
            "text": text,
        }
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0,
                                    "length": len(text.split()[0])}]
        with self.lock:
            key = "edited_message" if edited else "message"
            self.updates.append({"update_id": self.next_update, key: message})
            self.next_update += 1

    def texts(self, chat: int | None = None) -> list[str]:
        with self.lock:
            return [m["text"] for m in self.sent if chat is None or m["chat_id"] == chat]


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
            return self._vast(method, path, params)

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

        if path == "/heavy/health":
            return self._reply(w.heavy_health, {"status": "x"})
        if path == "/heavy/v1/models":
            with w.lock:
                w.heavy_auth.append(self.headers.get("Authorization") or "")
            if self.headers.get("Authorization") != f"Bearer {HEAVY_KEY}":
                return self._reply(401, {"error": "bad key"})
            return self._reply(w.heavy_models, {"data": [{"id": "heavy"}]})

        self._reply(404, {"error": "no such path"})

    def _vast(self, method: str, path: str, params: dict) -> None:
        w = self.world
        with w.lock:
            w.vast_auth.append(self.headers.get("Authorization") or "")
        if self.headers.get("Authorization") != f"Bearer {VAST_KEY}":
            return self._reply(403, {"success": False, "error": "auth_error",
                                     "msg": "This action requires login."})
        if w.vast_fail:
            return self._reply(w.vast_fail, {"detail": "API requests too frequent"}
                               if w.vast_fail == 429 else {"success": False, "msg": "boom"})
        if path == "/api/v0/users/current/":
            return self._reply(200, {"id": 1, "credit": w.credit})
        parts = path.strip("/").split("/")
        if len(parts) != 4 or parts[2] != "instances":
            return self._reply(404, {"success": False, "msg": "no such endpoint"})
        with w.lock:
            inst = w.instances.get(parts[3])
            if inst is None:
                return self._reply(200, {"instances": None})
            if inst["_fail"]:
                return self._reply(inst["_fail"], {"success": False, "msg": "boom"})
            if method == "PUT":
                wanted = params["state"]
                w.puts.append((parts[3], wanted))
                if wanted == "running":
                    if inst["_on_start"] == "refuse":
                        return self._reply(200, {"success": False, "msg": "resources_unavailable"})
                    inst["intended_status"] = "running"
                    if inst["_on_start"] == "run":
                        inst["actual_status"] = "running"
                elif inst["_on_stop"] == "stop":
                    inst["intended_status"] = "stopped"
                    inst["actual_status"] = "exited"
                w._sync(inst)
                w._count()
                return self._reply(200, {"success": True})
            public = {k: v for k, v in inst.items() if not k.startswith("_")}
            return self._reply(200, {"instances": public})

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
        if call in ("sendMessage", "getChat") and int(params["chat_id"]) in w.never_opened:
            return self._reply(400, {"ok": False, "error_code": 400,
                                     "description": "Bad Request: chat not found"})
        if call == "getChat" and w.broken_lookup:
            return self._reply(500, {"ok": False, "error_code": 500,
                                     "description": "Internal Server Error"})
        if call == "getChat":
            chat_id = int(params["chat_id"])
            return self._reply(200, {"ok": True, "result": {
                "id": chat_id, "type": "private", "first_name": w.names.get(chat_id, "Someone"),
                "accent_color_id": 0, "max_reaction_count": 11,
                "accepted_gift_types": {"unlimited_gifts": True, "limited_gifts": True,
                                        "unique_gifts": True, "premium_subscription": True,
                                        "gifts_from_channels": True}}})
        if call == "setMyCommands":
            scope = params.get("scope")
            scope = json.loads(scope) if isinstance(scope, str) else (scope or {})
            with w.lock:
                w.menus.append(int(scope.get("chat_id", 0)))
            return self._reply(200, {"ok": True, "result": True})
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


def write_fake_ssh(folder: Path, output: str, exit_code: int = 1,
                   watchdog: tuple[str, int, str] = (WATCHDOG_OK, 0, "")) -> str:
    """Stands in for ssh.exe: records its arguments, prints canned output.
    A command that asks for the heavy watchdog gets `watchdog` instead:
    (stdout, exit code, stderr)."""
    script = folder / "fake-ssh.py"
    script.write_text(
        "import sys, pathlib\n"
        "if 'heavy-watchdog' in sys.argv[-1]:\n"
        f"    pathlib.Path({str(folder / 'ssh-heavy-args.txt')!r}).write_text('\\n'.join(sys.argv[1:]))\n"
        f"    sys.stdout.write({watchdog[0]!r})\n"
        f"    sys.stderr.write({watchdog[2]!r})\n"
        f"    sys.exit({watchdog[1]})\n"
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


def without_foundry_env() -> dict:
    """os.environ minus anything that would override the test .env files."""
    prefixes = ("TELEGRAM_", "VAST_", "FOUNDRY_", "BOT_", "LITELLM_")
    return {k: os.environ.pop(k) for k in list(os.environ) if k.startswith(prefixes)}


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
            saved = without_foundry_env()
            try:
                cfg = fb.Config.load(root)
            finally:
                os.environ.update(saved)
        self.assertEqual(cfg.chat_ids, [-100123])
        self.assertEqual(cfg.chat_id_problem, "")
        self.assertEqual(cfg.vast_id, "5")
        self.assertEqual(cfg.vast_api_key, "")
        self.assertTrue(cfg.daily_cost)
        self.assertEqual(cfg.daily_cost_time, (7, 30))
        self.assertEqual(cfg.vast_api_url, "https://cloud.vast.ai/api/v0")
        self.assertEqual(cfg.poll_interval, 60.0)
        self.assertEqual(cfg.start_timeout, 300.0)

    def test_bad_chat_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("TELEGRAM_BOT_TOKEN=1:a\nTELEGRAM_CHAT_ID=@myname\n")
            saved = without_foundry_env()
            try:
                cfg = fb.Config.load(root)
            finally:
                os.environ.update(saved)
        self.assertEqual(cfg.chat_ids, [], "a non-numeric chat id must not authorise anyone")
        self.assertEqual(cfg.chat_id_problem, "TELEGRAM_CHAT_ID is not a number")

    def test_parse_chat_ids(self) -> None:
        p = fb.parse_chat_ids
        self.assertEqual(p("4242"), ([4242], []), "a single id works as it always did")
        self.assertEqual(p("4242,5151"), ([4242, 5151], []))
        self.assertEqual(p(" 4242 , -1005151 ,"), ([4242, -1005151], []), "spaces, a group id")
        self.assertEqual(p("4242,4242"), ([4242], []), "duplicates dropped")
        self.assertEqual(p("4242,@name"), ([4242], ["@name"]))
        self.assertEqual(p("4242 5151"), ([], ["4242 5151"]),
                         "a space is not a separator: it must not create two other ids")
        self.assertEqual(p("4242;5151"), ([], ["4242;5151"]))
        self.assertEqual(p("12.5,1e3,+7"), ([], ["12.5", "1e3", "+7"]))
        self.assertEqual(p(""), ([], []))
        self.assertEqual(p(None), ([], []))

    def test_chat_id_list_in_env(self) -> None:
        for line, ids, problem in (
            ("TELEGRAM_CHAT_ID=4242,5151", [4242, 5151], False),
            ('TELEGRAM_CHAT_ID="4242, 5151"', [4242, 5151], False),
            ("TELEGRAM_CHAT_ID=4242", [4242], False),
            ("TELEGRAM_CHAT_ID=4242,@name", [4242], True),
            ("TELEGRAM_CHAT_ID=@a,@b", [], True),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / ".env").write_text(f"TELEGRAM_BOT_TOKEN=1:a\n{line}\n")
                saved = without_foundry_env()
                try:
                    cfg = fb.Config.load(root)
                finally:
                    os.environ.update(saved)
            self.assertEqual(cfg.chat_ids, ids, line)
            self.assertEqual(bool(cfg.chat_id_problem), problem, line)

    def test_heavy_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text(
                "TELEGRAM_BOT_TOKEN=1:a\nHEAVY_ID=909\nHEAVY_KEY=hk-secret\n"
                "HEAVY_LOCAL_PORT=8010\nHEAVY_START_TIMEOUT=120\nHEAVY_BOOT_TIMEOUT=900\n")
            saved = without_foundry_env()
            try:
                cfg = fb.Config.load(root)
                (root / ".env").write_text("TELEGRAM_BOT_TOKEN=1:a\nHEAVY_ID=${HEAVY_ID}\n")
                plain = fb.Config.load(root)
            finally:
                os.environ.update(saved)
        self.assertEqual(cfg.heavy_id, "909")
        self.assertEqual(cfg.heavy_url, "http://127.0.0.1:8010")
        self.assertEqual((cfg.heavy_start_timeout, cfg.heavy_boot_timeout), (120.0, 900.0))
        self.assertIn("hk-secret", cfg.secrets(), "the heavy key is kept out of the log too")
        self.assertEqual(plain.heavy_id, "", "an unfilled placeholder means: no heavy tier")
        self.assertEqual(plain.heavy_url, "http://127.0.0.1:8000")

    def test_parse_pool(self) -> None:
        self.assertEqual(fb.parse_pool("101, 202,303"), ["101", "202", "303"])
        self.assertEqual(fb.parse_pool("101;202 101"), ["101", "202"], "duplicates dropped")
        self.assertEqual(fb.parse_pool("abc, 12x, ,"), [], "only instance ids count")
        self.assertEqual(fb.parse_pool(None), [])


class UpdateEnvFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / ".env"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_only_the_named_lines_change(self) -> None:
        self.path.write_bytes(
            b"# Foundry settings\r\n"
            b"POD_KEY=secret-pod-key\r\n"
            b"\r\n"
            b"# SSH endpoint of the pod\r\n"
            b"VAST_SSH_IP=203.0.113.7\r\n"
            b"VAST_SSH_PORT=41022\r\n"
            b"VAST_SSH_KEY=C:\\foundry\\keys\\vast_key\r\n"
            b"#VAST_ID=commented-out\r\n"
            b"VAST_ID=${VAST_ID}\r\n"
            b"VAST_POOL=101,202\r\n")
        changed = fb.update_env_file(self.path, {
            "VAST_ID": "202", "VAST_SSH_IP": "198.51.100.22", "VAST_SSH_PORT": "40022"})
        self.assertTrue(changed)
        self.assertEqual(
            self.path.read_bytes(),
            b"# Foundry settings\r\n"
            b"POD_KEY=secret-pod-key\r\n"
            b"\r\n"
            b"# SSH endpoint of the pod\r\n"
            b"VAST_SSH_IP=198.51.100.22\r\n"
            b"VAST_SSH_PORT=40022\r\n"
            b"VAST_SSH_KEY=C:\\foundry\\keys\\vast_key\r\n"
            b"#VAST_ID=commented-out\r\n"
            b"VAST_ID=202\r\n"
            b"VAST_POOL=101,202\r\n")

    def test_no_change_means_no_write(self) -> None:
        self.path.write_text("VAST_ID=202\nVAST_SSH_IP=1.2.3.4\n")
        before = self.path.stat().st_mtime_ns
        self.assertFalse(fb.update_env_file(self.path, {"VAST_ID": "202", "VAST_SSH_IP": "1.2.3.4"}))
        self.assertEqual(self.path.stat().st_mtime_ns, before)

    def test_missing_keys_are_appended(self) -> None:
        self.path.write_text("POD_KEY=x\n")
        fb.update_env_file(self.path, {"VAST_ID": "5", "VAST_SSH_PORT": "22"})
        self.assertEqual(self.path.read_text(), "POD_KEY=x\nVAST_ID=5\nVAST_SSH_PORT=22\n")

    def test_bom_and_shorter_content(self) -> None:
        self.path.write_bytes(b"\xef\xbb\xbfVAST_SSH_IP=a-very-long-host-name.example.com\nPOD_KEY=x\n")
        fb.update_env_file(self.path, {"VAST_SSH_IP": "1.2.3.4"})
        self.assertEqual(self.path.read_bytes(), b"\xef\xbb\xbfVAST_SSH_IP=1.2.3.4\nPOD_KEY=x\n")
        self.assertEqual(fb.read_env_file(self.path), {"VAST_SSH_IP": "1.2.3.4", "POD_KEY": "x"})

    def test_values_cannot_inject_lines(self) -> None:
        self.path.write_text("VAST_SSH_IP=1.2.3.4\n")
        with self.assertRaises(ValueError):
            fb.update_env_file(self.path, {"VAST_SSH_IP": "1.2.3.4\nLITELLM_MASTER_KEY=evil"})
        self.assertEqual(self.path.read_text(), "VAST_SSH_IP=1.2.3.4\n")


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

    def test_ssh_endpoint(self) -> None:
        base = {"public_ipaddr": "198.51.100.7", "ssh_host": "ssh5.vast.ai", "ssh_port": 31000,
                "image_runtype": "ssh_direc ssh_proxy"}
        direct = dict(base, ports={"22/tcp": [{"HostIp": "0.0.0.0", "HostPort": "41234"}]})
        self.assertEqual(fb.ssh_endpoint(direct), ("198.51.100.7", 41234, True))
        self.assertEqual(fb.ssh_endpoint(dict(base, ports={})), ("ssh5.vast.ai", 31000, False))
        self.assertEqual(fb.ssh_endpoint(dict(base, ports=None)), ("ssh5.vast.ai", 31000, False))
        jupyter = dict(base, ports={}, image_runtype="jupyter_proxy ssh_proxy")
        self.assertEqual(fb.ssh_endpoint(jupyter), ("ssh5.vast.ai", 31001, False),
                         "same +1 rule as `vastai ssh-url`")
        self.assertIsNone(fb.ssh_endpoint({}))
        self.assertIsNone(fb.ssh_endpoint(dict(base, ports={}, ssh_host="evil host\nX=1")),
                          "nothing odd may end up in .env")
        self.assertIsNone(fb.ssh_endpoint(dict(base, ports={}, ssh_port=0)))
        self.assertTrue(fb.expects_direct_ssh(base))
        self.assertFalse(fb.expects_direct_ssh({"image_runtype": "ssh_proxy"}))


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
    chat_ids: tuple[int, ...] = (ME,)
    daily_cost = False
    initial_state: dict | None = None
    queued_before_start: list[tuple[int, str]] = []
    pool: str | None = f"{A},{B},{C}"   # VAST_POOL in .env; None = line absent
    active = A                          # VAST_ID in .env
    running_at_start: tuple[str, ...] = ()
    start_timeout = 0.5
    heavy = ""                          # HEAVY_ID; "" = no heavy tier
    watchdog: tuple[str, int, str] = (WATCHDOG_OK, 0, "")

    ENV_HEAD = ("# test settings\r\nPOD_KEY=pod-key\r\nVAST_SSH_IP=203.0.113.7\r\n"
                "VAST_SSH_PORT=41022\r\nVAST_SSH_KEY=/keys/vast_key\r\n")

    async def asyncSetUp(self) -> None:
        self.world = World()
        if self.heavy:
            self.world.instances[self.heavy] = make_instance(self.heavy, "heavy2x", 1.20, 44)
            self.world.not_pool.add(self.heavy)
        for instance_id in self.running_at_start:
            self.world.run(instance_id)
        self.prepare_world()
        self.server, self.base = start_server(self.world)
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "logs").mkdir()
        env = self.ENV_HEAD + f"VAST_ID={self.active}\r\n"
        if self.pool is not None:
            env += f"VAST_POOL={self.pool}\r\n"
        (root / ".env").write_bytes(env.encode())
        self.root = root
        self.ssh = write_fake_ssh(root, HEALTH_OUTPUT, watchdog=self.watchdog)
        self.saved_env = without_foundry_env()
        self.cfg = fb.Config(
            root=root, env_file=root / ".env", log_dir=root / "logs",
            state_file=root / "logs" / "bot-state.json",
            token=TOKEN, chat_ids=list(self.chat_ids), vast_id=self.active, vast_api_key=VAST_KEY,
            vast_api_url=self.base + "/api/v0", master_key=MASTER_KEY, proxy_url=self.base,
            server_urls={r: f"{self.base}/health/{r}" for r, _ in fb.ROLES},
            poll_interval=0.15, wait_interval=0.04, api_gap=0.0,
            start_timeout=self.start_timeout, stop_timeout=0.8, servers_timeout=1.0,
            endpoint_wait=0.3, daily_cost=self.daily_cost, daily_cost_time=(0, 0),
            ssh_bin=self.ssh, ssh_timeout=10, telegram_api_base=self.base,
            heavy_id=self.heavy, heavy_key=HEAVY_KEY, heavy_url=self.base + "/heavy",
            heavy_start_timeout=self.start_timeout, heavy_boot_timeout=1.0)
        if self.initial_state is not None:
            self.cfg.state_file.write_text(json.dumps(self.initial_state))
        for chat, text in self.queued_before_start:
            self.world.push(chat, text)

        # Capture the bot's log the way production does (redacting formatter).
        self.log_path = root / "logs" / "test-bot.log"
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

    def prepare_world(self) -> None:
        """Hook: adjust the fake world before the bot starts."""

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
            os.environ.update(self.saved_env)
            self.tmp.cleanup()

    async def until(self, condition, what: str, timeout: float = 8.0) -> None:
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

    async def message(self, fragment: str, timeout: float = 8.0) -> str:
        """Wait for a message containing the fragment and return it."""
        await self.until(lambda: any(fragment in t for t in self.world.texts()),
                         f"a message containing {fragment!r}", timeout)
        return next(t for t in self.world.texts() if fragment in t)

    async def quiet(self, seconds: float = 0.5) -> None:
        await asyncio.sleep(seconds)

    async def first_look(self) -> None:
        await self.until(lambda: len(self.bot.known) >= len(self.bot.pool_ids())
                         and "running_count" in self.bot.state, "the monitor's first look")

    def env(self) -> dict:
        return fb.read_env_file(self.root / ".env")

    def said(self, fragment: str) -> bool:
        return any(fragment in t for t in self.world.texts())


class BasicCommandTests(BotTestCase):
    async def test_help(self) -> None:
        reply = await self.ask("/help")
        for command in ("/status", "/start", "/stop", "/health", "/who", "/help"):
            self.assertIn(command, reply)
        self.assertEqual(self.world.sent[0]["chat_id"], ME)

    async def test_heavy_commands_without_a_heavy_instance(self) -> None:
        for command in ("/start heavy", "/stop heavy", "/health heavy"):
            self.assertIn("no heavy instance is set up", await self.ask(command))
        self.assertNotIn("Heavy", await self.ask("/status"))
        self.assertEqual(self.world.puts, [])

    async def test_a_word_after_a_command_never_falls_back_to_the_pool(self) -> None:
        self.assertIn("I only know /start (the pool) and /start heavy",
                      await self.ask("/start heavyy"))
        self.assertIn("Nothing was stopped", await self.ask("/stop all"))
        self.assertIn("I only know /health", await self.ask("/health everything"))
        await self.quiet(0.3)
        self.assertEqual(self.world.puts, [])

    async def test_who_with_one_chat(self) -> None:
        reply = await self.ask("/who")
        self.assertTrue(reply.startswith("Authorized chats (1):\n- 4242 Tester (this chat)\n"), reply)
        self.assertIn("every other chat is ignored", reply)
        self.assertNotIn("has not opened me", reply)

    async def test_unknown_text(self) -> None:
        self.assertIn("/help", await self.ask("hello"))

    async def test_status_lists_every_member(self) -> None:
        reply = await self.ask("/status")
        self.assertEqual(reply.splitlines(), [
            "Pool: 3 members, active: alpha (101)",
            "* alpha (101): stopped, $0.450/h",
            "- beta (202): stopped, $0.400/h",
            "- gamma (303): stopped, $0.500/h",
            "Stack: reachable (proxy lists brain, vision, fast)",
        ])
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
        await self.first_look()
        self.world.vast_fail = 500
        reply = await self.ask("/status")
        self.assertIn("* alpha (101): unknown (Vast API error HTTP 500: boom)", reply)
        self.assertIn("Stack: reachable", reply)
        self.world.vast_fail = None
        self.assertIn("/status", await self.ask("/help"), "the bot keeps working afterwards")

    async def test_status_shows_missing_and_unreadable_members(self) -> None:
        await self.first_look()
        del self.world.instances[B]
        self.world.instances[C]["_fail"] = 500
        reply = await self.ask("/status")
        self.assertIn("- beta (202): not found on this Vast account", reply)
        self.assertIn("- gamma (303): unknown (Vast API error HTTP 500: boom)", reply)

    async def test_health_while_stopped(self) -> None:
        reply = await self.ask("/health")
        self.assertIn("alpha (101) is stopped, so there are no servers to check", reply)
        self.assertFalse((self.root / "ssh-args.txt").exists(), "no SSH attempt at a stopped pod")

    async def test_stop_when_already_stopped(self) -> None:
        reply = await self.ask("/stop")
        self.assertIn("alpha (101) is already stopped. No pool member is running now.", reply)
        self.assertEqual(self.world.puts, [])

    async def test_pool_edit_needs_no_restart(self) -> None:
        (self.root / ".env").write_bytes(
            (self.ENV_HEAD + f"VAST_ID={A}\r\nVAST_POOL={B},{A}\r\n").encode())
        reply = await self.ask("/status")
        self.assertEqual(reply.splitlines()[:3], [
            "Pool: 2 members, active: alpha (101)",
            "- beta (202): stopped, $0.400/h",
            "* alpha (101): stopped, $0.450/h",
        ])


class SingleInstanceTests(BotTestCase):
    """No VAST_POOL at all: the pool is the one instance in VAST_ID."""
    pool = None

    async def test_status(self) -> None:
        reply = await self.ask("/status")
        self.assertEqual(reply.splitlines()[:2], [
            "Pool: 1 member, active: alpha (101)",
            "* alpha (101): stopped, $0.450/h",
        ])

    async def test_start_goes_live(self) -> None:
        self.assertIn("Starting alpha (101)", await self.ask("/start"))
        live = await self.message("is live")
        self.assertIn("alpha (101) is live (", live)
        self.assertIn("brain ok, vision ok, fast ok", live)
        self.assertEqual(self.world.puts, [(A, "running")])
        self.assertEqual(self.env()["VAST_SSH_IP"], "198.51.100.11")
        self.assertEqual(self.env()["VAST_SSH_PORT"], "40011")

    async def test_start_fails_and_is_cancelled(self) -> None:
        self.world.instances[A]["_on_start"] = "stuck"
        await self.ask("/start")
        final = await self.message("No pool member could be started")
        self.assertIn("- alpha (101): stopped - not running after", final)
        self.assertIn("Its GPU is probably rented to someone else", final)
        self.assertEqual(self.world.puts, [(A, "running"), (A, "stopped")],
                         "the failed start is cancelled so it cannot come up later")


class FailoverTests(BotTestCase):
    async def test_first_member_starts(self) -> None:
        self.assertEqual(await self.ask("/start"),
                         "Starting alpha (101). I will message you when the stack is up.")
        live = await self.message("is live")
        self.assertIn("alpha (101) is live", live)
        self.assertIn("It costs $0.450/h until it stops.", live)
        self.assertEqual(self.world.puts, [(A, "running")])
        self.assertEqual(self.world.most_wanted, 1)

    async def test_fails_over_to_the_next_member(self) -> None:
        self.world.instances[A]["_on_start"] = "stuck"
        self.world.instances[A]["status_msg"] = "Error: GPU is in use"
        await self.ask("/start")
        failed = await self.message("alpha (101) did not start")
        self.assertIn("not running after", failed)
        self.assertIn("Vast says: Error: GPU is in use", failed)
        await self.message("Trying beta (202) next.")
        live = await self.message("is live")
        self.assertIn("beta (202) is live", live)

        self.assertEqual(self.world.puts, [(A, "running"), (A, "stopped"), (B, "running")])
        self.assertEqual(self.world.most_wanted, 1, "never two members up or starting at once")
        env = self.env()
        self.assertEqual((env["VAST_ID"], env["VAST_SSH_IP"], env["VAST_SSH_PORT"]),
                         (B, "198.51.100.22", "40022"))
        self.assertEqual(env["VAST_POOL"], f"{A},{B},{C}", "the rest of .env is untouched")
        self.assertEqual(env["POD_KEY"], "pod-key")
        self.assertTrue((self.root / ".env").read_bytes().startswith(b"# test settings\r\n"))
        self.assertEqual(self.bot.cfg.vast_id, B)

        status = await self.ask("/status")
        self.assertIn("Pool: 3 members, active: beta (202)", status)
        self.assertIn("* beta (202): running, $0.400/h", status)
        self.assertIn("- alpha (101): stopped, $0.450/h", status)
        self.assertIn("Model servers: brain ok, vision ok, fast ok", status)

    async def test_refused_start_moves_on(self) -> None:
        self.world.instances[A]["_on_start"] = "refuse"
        await self.ask("/start")
        self.assertIn("resources_unavailable", await self.message("alpha (101) did not start"))
        await self.message("beta (202) is live")
        self.assertEqual(self.world.puts, [(A, "running"), (A, "stopped"), (B, "running")])
        self.assertEqual(self.world.most_wanted, 1)

    async def test_all_members_fail(self) -> None:
        for instance_id in (A, B, C):
            self.world.instances[instance_id]["_on_start"] = "stuck"
        self.world.instances[B]["_on_start"] = "refuse"
        await self.ask("/start")
        final = await self.message("No pool member could be started")
        lines = final.splitlines()
        self.assertTrue(lines[1].startswith("- alpha (101): stopped - not running after"), final)
        self.assertEqual(lines[2], "- beta (202): stopped - start request failed: resources_unavailable")
        self.assertTrue(lines[3].startswith("- gamma (303): stopped - not running after"), final)
        self.assertIn("Nothing is running", lines[4])
        self.assertEqual(self.world.puts, [
            (A, "running"), (A, "stopped"), (B, "running"), (B, "stopped"),
            (C, "running"), (C, "stopped")])
        self.assertEqual(self.world.most_wanted, 1)
        for instance_id in (A, B, C):
            self.assertEqual(self.world.instances[instance_id]["intended_status"], "stopped")
        self.assertEqual(self.env()["VAST_ID"], A, ".env is left alone when nothing started")

    async def test_missing_member_is_skipped(self) -> None:
        del self.world.instances[A]
        await self.ask("/start")
        await self.message("beta (202) is live")
        self.assertEqual(self.world.puts, [(B, "running")])

    async def test_unreadable_member_stops_everything(self) -> None:
        self.world.instances[C]["_fail"] = 500
        reply = await self.ask("/start")
        self.assertIn("I cannot read the state of", reply)
        self.assertIn("303", reply)
        self.assertIn("Nothing was started", reply)
        await self.quiet(0.3)
        self.assertEqual(self.world.puts, [], "no start while another member's state is unknown")

    async def test_unconfirmed_cancel_stops_the_failover(self) -> None:
        self.world.instances[A]["_on_start"] = "stuck"
        self.world.instances[A]["_on_stop"] = "ignore"      # Vast never confirms the stop
        await self.ask("/start")
        text = await self.message("I could not confirm that alpha (101) is stopped")
        self.assertIn("I will not start a second member", text)
        await self.quiet(0.3)
        self.assertNotIn((B, "running"), self.world.puts)
        self.assertEqual(self.world.most_wanted, 1)

    async def test_start_twice(self) -> None:
        self.world.health = {"brain": 503, "vision": 503, "fast": 503}
        await self.ask("/start")
        self.assertEqual(await self.ask("/start"),
                         "Start already in progress, started by Tester (4242). "
                         "I will message you when the stack is up.")
        self.assertEqual(self.world.puts, [(A, "running")])

    async def test_servers_come_up_later(self) -> None:
        self.world.health = {"brain": 503, "vision": 503, "fast": 503}
        await self.ask("/start")
        waiting = await self.message("Waiting for the tunnel and the model servers")
        self.assertIn("alpha (101) is running (took", waiting)
        self.assertFalse(self.said("is live"))
        self.world.health = {"brain": 200, "vision": 200, "fast": 200}
        await self.message("alpha (101) is live")

    async def test_servers_never_come_up(self) -> None:
        self.world.health = {"brain": 200, "vision": 503, "fast": 503}
        await self.ask("/start")
        text = await self.message("do not all answer")
        self.assertIn("brain ok, vision loading, fast loading", text)
        self.assertIn("It keeps running and billing", text)
        self.assertEqual(self.world.puts, [(A, "running")], "a running member is not stopped unasked")

    async def test_member_dies_while_loading(self) -> None:
        self.cfg.servers_timeout = 5.0
        self.world.health = {"brain": 503, "vision": 503, "fast": 503}
        await self.ask("/start")
        await self.message("Waiting for the tunnel")
        self.world.set(A, "exited", "stopped")
        await self.message("alpha (101) stopped again while the servers were loading")

    async def test_no_address_from_vast(self) -> None:
        inst = self.world.instances[A]
        inst["_direct_port"] = 0
        inst["ssh_host"] = ""
        await self.ask("/start")
        text = await self.message("I cannot point the tunnel at it")
        self.assertIn("Vast reports no SSH address", text)
        self.assertEqual(self.env()["VAST_SSH_IP"], "203.0.113.7", ".env unchanged")

    async def test_stop_during_start_cancels_it(self) -> None:
        self.cfg.start_timeout = 0.4
        self.world.instances[A]["_on_start"] = "stuck"
        self.world.instances[B]["_on_start"] = "stuck"
        self.world.instances[C]["_on_start"] = "stuck"
        await self.ask("/start")
        await self.message("Trying beta (202) next.")      # now in the middle of member B
        self.cfg.start_timeout = 30.0                       # keep it there
        reply = await self.ask("/stop")
        self.assertIn("Stop requested for", reply)
        self.assertIn("beta (202)", reply)
        await self.message("has stopped (took")
        await self.quiet(0.8)
        self.assertNotIn((C, "running"), self.world.puts, "the cancelled /start must not go on")
        self.assertEqual(self.world.instances[B]["intended_status"], "stopped")
        self.assertFalse(self.said("No pool member could be started"))


class AdoptionTests(BotTestCase):
    running_at_start = (B,)

    async def test_running_member_is_adopted_not_restarted(self) -> None:
        reply = await self.ask("/start")
        self.assertIn("beta (202) is already running and live", reply)
        self.assertEqual(self.world.puts, [], "nothing is started while a member already runs")
        env = self.env()
        self.assertEqual((env["VAST_ID"], env["VAST_SSH_IP"], env["VAST_SSH_PORT"]),
                         (B, "198.51.100.22", "40022"))

    async def test_status_points_out_the_inactive_runner(self) -> None:
        reply = await self.ask("/status")
        self.assertIn("Pool: 3 members, active: alpha (101)", reply)
        self.assertIn("- beta (202): running, $0.400/h", reply)
        self.assertIn("Note: beta (202) is running but is not the active member", reply)
        self.assertNotIn("Model servers", reply, "the tunnel does not point at beta yet")

    async def test_stop_names_what_it_left_running(self) -> None:
        reply = await self.ask("/stop")
        self.assertIn("alpha (101) is already stopped. Still running: beta (202).", reply)
        self.assertEqual(self.world.puts, [], "/stop only ever touches the active member")


class PendingStartTests(BotTestCase):
    start_timeout = 5.0

    def prepare_world(self) -> None:
        # Someone pressed Start on beta in the console; it is not up yet.
        self.world.set(B, "exited", "running")

    async def test_waits_for_the_pending_member_instead_of_starting_another(self) -> None:
        reply = await self.ask("/start")
        self.assertEqual(reply, "beta (202) is already starting; waiting for it.")
        await self.quiet(0.2)
        self.assertEqual(self.world.puts, [])
        self.world.run(B)
        await self.message("beta (202) is live")
        self.assertEqual(self.world.puts, [])
        self.assertEqual(self.world.most_wanted, 1)


class TwoRunningTests(BotTestCase):
    running_at_start = (A, B)

    async def test_start_uses_the_first_and_warns(self) -> None:
        await self.ask("/start")
        warning = await self.message("I am using alpha (101)")
        self.assertIn("alpha (101) and beta (202) are running at once", warning)
        await self.message("alpha (101) is already running and live")
        self.assertEqual(self.world.puts, [])

    async def test_monitor_warns_once(self) -> None:
        text = await self.message("Two members should never run together")
        self.assertIn("alpha (101) and beta (202)", text)
        await self.quiet(0.6)
        self.assertEqual(sum("Two members should never" in t for t in self.world.texts()), 1)


class RunningCommandTests(BotTestCase):
    running_at_start = (A,)

    async def test_status_running(self) -> None:
        self.world.health = {"brain": 200, "vision": 200, "fast": 503}
        reply = await self.ask("/status")
        self.assertIn("* alpha (101): running, $0.450/h", reply)
        self.assertIn("Model servers: brain ok, vision ok, fast loading", reply)

    async def test_start_when_already_live(self) -> None:
        reply = await self.ask("/start")
        self.assertIn("alpha (101) is already running and live: brain ok, vision ok, fast ok", reply)
        self.assertEqual(self.world.puts, [])
        self.assertEqual(self.env()["VAST_SSH_PORT"], "40011", "the address is refreshed from Vast")

    async def test_stop(self) -> None:
        await self.first_look()
        first = await self.ask("/stop")
        self.assertEqual(first, "Stop requested for alpha (101). I will confirm when it has stopped.")
        self.assertEqual(self.world.puts, [(A, "stopped")])
        done = await self.message("has stopped (took")
        self.assertIn("alpha (101) has stopped (took", done)
        self.assertIn("No pool member is running now.", done)
        await self.quiet()
        self.assertEqual(len(self.world.sent), 2, "the monitor must not announce it a second time")

    async def test_stop_not_confirmed(self) -> None:
        self.world.instances[A]["_on_stop"] = "ignore"
        await self.ask("/stop")
        text = await self.message("has not confirmed the stop")
        self.assertIn("treat it as still running", text)

    async def test_stop_reports_a_vast_failure(self) -> None:
        await self.first_look()
        self.world.vast_fail = 429
        reply = await self.ask("/stop")
        self.assertIn("/stop failed: Vast API is rate limiting", reply)

    async def test_health(self) -> None:
        reply = await self.ask("/health")
        self.assertTrue(reply.startswith("alpha (101)\nPod health: 1/3 servers healthy"), reply)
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
        self.assertIn("/start re-reads it from Vast", reply)

    async def test_health_uses_the_address_start_wrote(self) -> None:
        await self.ask("/start")            # refreshes .env from the API
        await self.ask("/health")
        args = (self.root / "ssh-args.txt").read_text().splitlines()
        self.assertIn("root@198.51.100.11", args)
        self.assertEqual(args[args.index("-p") + 1], "40011")


class SecurityTests(BotTestCase):
    running_at_start = (A,)

    async def test_other_chats_are_ignored(self) -> None:
        for text in ("/start", "/stop", "/status", "/health", "/help", "hello"):
            self.world.push(STRANGER, text)
        reply = await self.ask("/help")                 # ours, queued after theirs
        self.assertIn("/status", reply)
        await self.quiet(0.3)
        self.assertEqual(self.world.puts, [], "a stranger must not start or stop anything")
        self.assertEqual({m["chat_id"] for m in self.world.sent}, {ME}, "strangers get no reply")
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn(f"ignored a message from chat id {STRANGER}", self.log_path.read_text())

    async def test_edited_messages_do_nothing(self) -> None:
        self.world.push(ME, "/stop", edited=True)
        await self.ask("/help")
        await self.quiet(0.2)
        self.assertEqual(self.world.puts, [])

    async def test_secrets_never_reach_the_log(self) -> None:
        await self.ask("/status")
        await self.ask("/health")
        await self.ask("/start")
        self.world.vast_fail = 500
        await self.ask("/status")
        logged = self.log_path.read_text()
        self.assertGreater(len(logged), 200, "DEBUG logging was captured")
        for secret in (TOKEN, VAST_KEY, MASTER_KEY):
            self.assertNotIn(secret, logged)
        for text in self.world.texts():
            for secret in (TOKEN, VAST_KEY, MASTER_KEY):
                self.assertNotIn(secret, text)

    async def test_long_polling_only(self) -> None:
        self.assertEqual(self.world.bad_tokens, 0)
        self.assertIn("deleteWebhook", self.world.telegram_calls, "long polling, no webhook")
        self.assertNotIn("setWebhook", self.world.telegram_calls)


class StaleCommandTests(BotTestCase):
    queued_before_start = [(ME, "/start")]

    async def test_commands_sent_while_offline_are_dropped(self) -> None:
        await self.ask("/help")
        await self.quiet(0.3)
        self.assertEqual(self.world.puts, [], "an old /start must not start an instance")


class NoChatIdTests(BotTestCase):
    chat_ids = ()

    async def test_setup_mode_answers_nobody_and_logs_the_id(self) -> None:
        self.world.push(ME, "/start")
        self.world.push(ME, "/status")
        await self.until(lambda: f"chat id {ME}" in self.log_path.read_text(), "the id in the log")
        await self.quiet(0.3)
        self.assertEqual(self.world.sent, [])
        self.assertEqual(self.world.puts, [])
        self.assertEqual(self.world.vast_auth, [], "no Vast polling without an owner")
        self.assertIn(f"TELEGRAM_CHAT_ID={ME}", self.log_path.read_text())


class NotificationTests(BotTestCase):
    async def test_changes_and_the_empty_pool_are_announced_once(self) -> None:
        await self.first_look()
        await self.quiet(0.3)
        self.assertEqual(self.world.sent, [], "the first observation is not a change")

        self.world.set(B, "loading", "running")
        await self.quiet(0.4)
        self.assertEqual(self.world.sent, [], "loading is not announced")

        self.world.run(B)                               # started outside the bot
        await self.until(lambda: len(self.world.sent) == 1, "running announced")
        self.assertEqual(self.world.texts()[0],
                         "beta (202) is now RUNNING (was stopped). It costs $0.400/h until it stops.\n"
                         "It is now the active member; the tunnel points at it.")
        self.assertEqual(self.env()["VAST_ID"], B)
        self.assertEqual(self.env()["VAST_SSH_PORT"], "40022")

        self.world.set(B, "exited", "stopped")          # e.g. the watchdog
        await self.until(lambda: len(self.world.sent) == 2, "stopped announced")
        self.assertEqual(self.world.texts()[1],
                         "beta (202) is now STOPPED (was running). If you did not stop it, the "
                         "idle watchdog did.\nNo pool member is running now. /start brings one up.")
        await self.quiet(0.5)
        self.assertEqual(len(self.world.sent), 2, "no repeats")

    async def test_vast_outage_is_survived(self) -> None:
        await self.first_look()
        self.world.vast_fail = 500
        await self.quiet(0.5)
        self.assertEqual(self.world.sent, [], "an API outage is logged, not announced")
        self.world.vast_fail = None
        self.world.run(A)
        await self.until(lambda: len(self.world.sent) == 1, "announcements resume")
        self.assertIn("Vast API error HTTP 500", self.log_path.read_text())

    async def test_one_unreadable_member_does_not_look_like_an_empty_pool(self) -> None:
        await self.first_look()
        self.world.run(A)
        await self.message("alpha (101) is now RUNNING")
        self.world.instances[A]["_fail"] = 500          # alpha cannot be read for a while
        await self.quiet(0.6)
        self.assertFalse(self.said("No pool member is running now"))


class RestartNotificationTests(BotTestCase):
    initial_state = {"members": {A: "running", B: "stopped", C: "stopped"}, "running_count": 1}

    async def test_change_while_the_bot_was_down_is_announced(self) -> None:
        # The saved state says alpha runs; Vast now says it is stopped.
        await self.until(lambda: len(self.world.sent) == 1, "the missed change")
        text = self.world.texts()[0]
        self.assertIn("alpha (101) is now STOPPED (was running)", text)
        self.assertIn("No pool member is running now", text)
        saved = json.loads(self.cfg.state_file.read_text())
        self.assertEqual(saved["members"][A], "stopped")
        self.assertEqual(saved["running_count"], 0)


class OldStateFileTests(BotTestCase):
    pool = None
    initial_state = {"announced": "running"}        # written by the single-instance version

    async def test_old_state_file_is_understood(self) -> None:
        await self.until(lambda: len(self.world.sent) == 1, "the missed change")
        self.assertIn("alpha (101) is now STOPPED (was running)", self.world.texts()[0])


class DailyCostTests(BotTestCase):
    daily_cost = True
    initial_state = {
        "members": {A: "stopped", B: "stopped", C: "stopped"}, "running_count": 0,
        "daily_date": (datetime.now() - timedelta(days=1)).date().isoformat(),
        "daily_credit": 27.5, "run_seconds": 9000.0, "run_cost": 1.125, "rate": 0.45,
    }

    async def test_daily_line(self) -> None:
        await self.until(lambda: len(self.world.sent) == 1, "the daily line")
        self.assertEqual(
            self.world.texts()[0],
            "Daily cost: the pool ran about 2.5 h since the last report, roughly $1.12 at "
            "$0.450/h. Nothing is running now. Vast credit: $25.00 (-2.50 since the last "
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
    running_at_start = (B,)

    async def test_running_time_is_counted(self) -> None:
        await self.until(lambda: self.bot.state.get("run_seconds", 0) > 0.3, "time accumulates")
        self.assertGreater(self.bot.state["run_cost"], 0)
        self.assertEqual(self.bot.state["rate"], 0.40, "the running member's price")
        self.world.set(B, "exited", "stopped")
        await self.until(lambda: self.bot.state.get("seen_running") is False, "seen stopped")
        counted = self.bot.state["run_seconds"]
        await self.quiet(0.5)
        self.assertEqual(self.bot.state["run_seconds"], counted, "stopped time is not counted")


class TwoChatTests(BotTestCase):
    """TELEGRAM_CHAT_ID with two ids: both control the one shared pool."""
    chat_ids = (ME, OTHER)

    def got(self, chat: int, fragment: str) -> bool:
        return any(fragment in t for t in self.world.texts(chat))

    async def both_get(self, fragment: str) -> None:
        await self.until(lambda: self.got(ME, fragment) and self.got(OTHER, fragment),
                         f"both chats to get {fragment!r}")

    async def test_both_chats_are_answered_and_nobody_else(self) -> None:
        for text in ("/start", "/stop", "/status", "/who", "hello"):
            self.world.push(STRANGER, text)
        self.assertIn("/status", await self.ask("/help", chat=OTHER))
        self.assertIn("/status", await self.ask("/help", chat=ME))
        await self.quiet(0.3)
        self.assertEqual([m["chat_id"] for m in self.world.sent], [OTHER, ME])
        self.assertEqual(self.world.puts, [], "a stranger must not start or stop anything")
        self.assertIn(f"ignored a message from chat id {STRANGER}", self.log_path.read_text())

    async def test_answers_go_only_to_the_chat_that_asked(self) -> None:
        await self.first_look()
        for text in ("/status", "/health", "/who", "/help", "hello"):
            await self.ask(text, chat=OTHER)
        await self.quiet(0.2)
        self.assertEqual(len(self.world.sent), 5)
        self.assertEqual({m["chat_id"] for m in self.world.sent}, {OTHER})

    async def test_who_lists_the_authorized_chats(self) -> None:
        reply = await self.ask("/who", chat=OTHER)
        self.assertTrue(reply.startswith(
            "Authorized chats (2):\n- 4242 Tester\n- 5151 Second Person (this chat)\n"), reply)
        self.assertNotIn(str(STRANGER), reply)
        self.assertNotIn("has not opened me", reply)

    async def test_who_marks_a_chat_that_never_opened_the_bot(self) -> None:
        self.world.never_opened = {OTHER}
        reply = await self.ask("/who")
        self.assertIn("- 4242 Tester (this chat)\n- 5151 - has not opened me yet\n", reply)
        self.assertIn("gets no messages", reply)

    async def test_who_still_answers_when_the_names_cannot_be_looked_up(self) -> None:
        self.world.broken_lookup = True
        reply = await self.ask("/who", chat=OTHER)
        self.assertTrue(reply.startswith("Authorized chats (2):\n- 4242\n- 5151 (this chat)\n"),
                        reply)
        self.assertNotIn("has not opened me", reply)

    async def test_command_menu_is_published_for_every_chat(self) -> None:
        await self.until(lambda: sorted(self.world.menus) == [ME, OTHER], "both command menus")

    async def test_start_is_reported_to_every_chat(self) -> None:
        self.world.push(OTHER, "/start")
        await self.both_get("alpha (101) is live")
        await self.both_get("Starting alpha (101).")
        self.assertEqual(self.world.texts(ME)[0], "Second Person (5151) sent /start.",
                         "the other chat is told who started it, first")
        self.assertFalse(self.got(OTHER, "sent /start"), "the sender is not told what it sent")
        self.assertEqual(self.world.puts, [(A, "running")])
        self.assertEqual(self.env()["VAST_ID"], A)

    async def test_start_from_a_second_chat_while_one_is_in_progress(self) -> None:
        self.world.health = {"brain": 503, "vision": 503, "fast": 503}      # keeps /start busy
        self.world.push(ME, "/start")
        await self.both_get("Waiting for the tunnel and the model servers")
        before = len(self.world.texts(ME))
        reply = await self.ask("/start", chat=OTHER)
        self.assertEqual(reply, "Start already in progress, started by Tester (4242). "
                                "I will message you when the stack is up.")
        self.assertEqual(self.world.sent[-1]["chat_id"], OTHER)
        await self.quiet(0.2)
        self.assertEqual(len(self.world.texts(ME)), before, "the first chat hears nothing of it")
        self.assertEqual(self.world.puts, [(A, "running")], "nothing was started twice")
        self.world.health = {"brain": 200, "vision": 200, "fast": 200}
        await self.both_get("alpha (101) is live")
        self.assertEqual(self.world.most_wanted, 1)

    async def test_two_starts_at_the_same_moment(self) -> None:
        self.world.instances[A]["_on_start"] = "stuck"      # so failover is under way too
        self.world.push(ME, "/start")                       # both arrive back to back
        self.world.push(OTHER, "/start")
        await self.until(lambda: self.got(OTHER, "Start already in progress, started by "
                                                 "Tester (4242)"), "the second /start refused")
        await self.both_get("beta (202) is live")
        self.assertEqual(self.world.puts, [(A, "running"), (A, "stopped"), (B, "running")])
        self.assertEqual(self.world.most_wanted, 1, "never two members up or starting")
        self.assertEqual(sum("Starting alpha" in t for t in self.world.texts(ME)), 1)

    async def test_start_is_free_again_after_one_finished(self) -> None:
        self.world.push(ME, "/start")
        await self.both_get("alpha (101) is live")
        await self.until(lambda: not self.bot._busy(), "the first /start to finish")
        self.world.push(OTHER, "/start")
        await self.both_get("alpha (101) is already running and live")
        self.assertFalse(self.got(OTHER, "already in progress"))
        self.assertEqual(self.world.puts, [(A, "running")])

    async def test_status_says_who_started(self) -> None:
        self.world.health = {"brain": 503, "vision": 503, "fast": 503}
        self.world.push(ME, "/start")
        await self.both_get("Waiting for the tunnel")
        reply = await self.ask("/status", chat=OTHER)
        self.assertIn("A /start is still in progress (from Tester (4242)).", reply)

    async def test_stop_from_another_chat_cancels_the_start(self) -> None:
        self.cfg.start_timeout = 0.4
        for member in (A, B, C):
            self.world.instances[member]["_on_start"] = "stuck"
        self.world.push(ME, "/start")
        await self.both_get("Trying beta (202) next.")      # now in the middle of member B
        self.cfg.start_timeout = 30.0                       # keep it there
        self.world.push(OTHER, "/stop")
        await self.both_get("Stop requested for")
        mine = next(t for t in self.world.texts(ME) if "Stop requested for" in t)
        theirs = next(t for t in self.world.texts(OTHER) if "Stop requested for" in t)
        self.assertTrue(mine.startswith(
            "Second Person (5151) sent /stop. The /start from Tester (4242) was cancelled. "
            "Stop requested for "), mine)
        self.assertTrue(theirs.startswith("Stop requested for "), theirs)
        self.assertIn("beta (202)", theirs)
        await self.both_get("has stopped (took")
        await self.quiet(0.8)
        self.assertNotIn((C, "running"), self.world.puts, "the cancelled /start must not go on")
        self.assertEqual(self.world.instances[B]["intended_status"], "stopped")
        self.assertFalse(self.said("No pool member could be started"))

    async def test_a_cancelled_start_is_reported_even_with_nothing_to_stop(self) -> None:
        self.world.instances[B]["_fail"] = 500      # /start has to look twice before giving up
        self.cfg.wait_interval = 3.0                # ... and waits this long in between
        self.world.push(ME, "/start")
        await self.until(lambda: self.got(OTHER, "Tester (4242) sent /start."), "start announced")
        reply = await self.ask("/stop", chat=OTHER)
        self.assertIn("alpha (101) is already stopped.", reply)
        await self.until(lambda: self.got(ME, "The /start from Tester (4242) was cancelled."),
                         "the first chat is told its /start is gone")
        self.assertEqual(self.world.texts(ME)[-1], "Second Person (5151) sent /stop. "
                                                   "The /start from Tester (4242) was cancelled.")
        self.assertEqual(self.world.puts, [])
        self.assertFalse(self.bot._busy())

    async def test_stop_is_reported_to_every_chat(self) -> None:
        self.world.run(A)
        await self.both_get("alpha (101) is now RUNNING")
        self.assertEqual(await self.ask("/stop", chat=ME),
                         "Stop requested for alpha (101). I will confirm when it has stopped.")
        await self.until(lambda: self.got(OTHER, "Tester (4242) sent /stop. Stop requested for "
                                                 "alpha (101)."), "the other chat is told")
        await self.both_get("alpha (101) has stopped (took")
        await self.quiet(0.4)
        self.assertEqual(len(self.world.texts(ME)), 3)
        self.assertEqual(len(self.world.texts(OTHER)), 3, "and the monitor does not repeat it")

    async def test_stop_with_nothing_running_tells_only_the_sender(self) -> None:
        await self.first_look()
        self.assertIn("alpha (101) is already stopped.", await self.ask("/stop", chat=OTHER))
        await self.quiet(0.3)
        self.assertEqual(self.world.texts(ME), [])

    async def test_state_changes_go_to_every_chat(self) -> None:
        await self.first_look()
        self.world.run(B)
        await self.both_get("beta (202) is now RUNNING (was stopped).")
        self.world.set(B, "exited", "stopped")
        await self.both_get("beta (202) is now STOPPED (was running).")
        await self.both_get("No pool member is running now. /start brings one up.")
        await self.quiet(0.5)
        self.assertEqual(len(self.world.texts(ME)), 2, "no repeats")
        self.assertEqual(self.world.texts(ME), self.world.texts(OTHER), "the same to both")

    async def test_a_chat_that_cannot_be_reached_does_not_hold_up_the_others(self) -> None:
        self.world.never_opened = {OTHER}
        await self.first_look()
        self.world.run(A)
        await self.until(lambda: self.got(ME, "alpha (101) is now RUNNING"), "the announcement")
        await self.quiet(0.6)
        self.assertEqual(len(self.world.texts(ME)), 1, "it is not sent again and again")
        self.assertEqual(self.world.texts(OTHER), [])
        logged = self.log_path.read_text()
        self.assertIn(f"could not send a Telegram message to chat {OTHER}", logged)
        self.assertIn("pressed Start", logged)
        self.assertIn("/status", await self.ask("/help"), "and the bot carries on")


class TwoChatDailyCostTests(BotTestCase):
    chat_ids = (ME, OTHER)
    daily_cost = True
    initial_state = DailyCostTests.initial_state

    async def test_daily_line_goes_to_every_chat_once(self) -> None:
        await self.until(lambda: len(self.world.sent) == 2, "the daily line, twice")
        await self.quiet(0.5)
        self.assertEqual(sorted(m["chat_id"] for m in self.world.sent), [ME, OTHER])
        self.assertTrue(all(t.startswith("Daily cost: ") for t in self.world.texts()))


class GroupChatTests(BotTestCase):
    """A group id in the list: the people in it are told apart by name."""
    GROUP = -1007770001
    chat_ids = (GROUP,)

    async def test_the_lock_names_the_person_and_the_chat(self) -> None:
        self.world.health = {"brain": 503, "vision": 503, "fast": 503}
        self.world.push(self.GROUP, "/start", sender=(31, "Alice"))
        await self.message("Waiting for the tunnel")
        before = len(self.world.sent)
        self.world.push(self.GROUP, "/start", sender=(32, "Bob"))
        await self.until(lambda: len(self.world.sent) > before, "a reply to Bob")
        self.assertEqual(self.world.texts()[before],
                         f"Start already in progress, started by Alice ({self.GROUP}). "
                         "I will message you when the stack is up.")
        self.assertEqual({m["chat_id"] for m in self.world.sent}, {self.GROUP})
        self.assertEqual(self.world.puts, [(A, "running")])


class HeavyTests(BotTestCase):
    """HEAVY_ID set: a second instance next to the pool."""
    heavy = H

    async def heavy_seen(self) -> None:
        await self.first_look()
        await self.until(lambda: H in self.bot.known, "the monitor's first look at heavy")

    async def test_status_shows_both(self) -> None:
        reply = await self.ask("/status")
        lines = reply.splitlines()
        self.assertEqual(lines[0], "Pool: 3 members, active: alpha (101)")
        self.assertEqual(lines[1], "* alpha (101): stopped, $0.450/h")
        self.assertIn("Heavy: heavy2x (909): stopped, $1.200/h", lines)
        self.assertGreater(lines.index("Heavy: heavy2x (909): stopped, $1.200/h"),
                           lines.index("Stack: reachable (proxy lists brain, vision, fast)"))
        self.assertNotIn("Heavy server", reply, "nothing to ask while it is stopped")
        self.world.run(H)
        self.world.heavy_health = 503
        reply = await self.ask("/status")
        self.assertIn("Heavy: heavy2x (909): running, $1.200/h\nHeavy server: loading", reply)

    async def test_start_heavy_goes_live(self) -> None:
        first = await self.ask("/start heavy")
        self.assertEqual(first, "Heavy: starting heavy2x (909). I will message you when the "
                                "model server answers.")
        live = await self.message("Heavy: heavy2x (909) is live")
        self.assertIn("after /start heavy): model server ok. It costs $1.200/h until it stops. "
                      "Idle watchdog: running (pid 4321) - idle 0s of 1500s.", live)
        self.assertEqual(self.world.puts, [(H, "running")])
        env = self.env()
        self.assertEqual((env["HEAVY_SSH_HOST"], env["HEAVY_SSH_PORT"]), ("198.51.100.44", "40044"))
        self.assertEqual((env["VAST_ID"], env["VAST_SSH_IP"], env["VAST_SSH_PORT"]),
                         (A, "203.0.113.7", "41022"), "the pool's lines are not touched")
        args = (self.root / "ssh-heavy-args.txt").read_text().splitlines()
        self.assertEqual(args[-2:], ["root@198.51.100.44", "bash /workspace/heavy-watchdog.sh --status"])
        self.assertEqual(args[args.index("-p") + 1], "40044")
        self.assertEqual(args[args.index("-i") + 1], "/keys/vast_key", "falls back to the pool's key")
        await self.quiet(0.4)
        self.assertFalse(self.said("is now RUNNING"), "the monitor does not announce it again")

    async def test_heavy_and_a_pool_member_may_run_together(self) -> None:
        await self.ask("/start heavy")
        await self.ask("/start")
        await self.message("Heavy: heavy2x (909) is live")
        await self.message("alpha (101) is live")
        await self.quiet(0.5)
        self.assertEqual(sorted(self.world.puts), [(A, "running"), (H, "running")])
        self.assertFalse(self.said("running at once"), "this is allowed: no warning")
        self.assertEqual(self.world.most_wanted, 1, "still only one POOL member")
        reply = await self.ask("/status")
        self.assertIn("* alpha (101): running", reply)
        self.assertIn("Heavy: heavy2x (909): running", reply)
        self.assertIn("Heavy server: ok", reply)

    async def test_both_starts_can_be_in_progress_at_once(self) -> None:
        self.world.health = {"brain": 503, "vision": 503, "fast": 503}
        self.world.heavy_health = 503
        await self.ask("/start")
        await self.ask("/start heavy")
        await self.message("Heavy: heavy2x (909) is running (took")
        await self.message("alpha (101) is running (took")
        reply = await self.ask("/status")
        self.assertIn("A /start is still in progress.", reply)
        self.assertIn("A /start heavy is still in progress.", reply)

    async def test_start_heavy_twice_starts_it_once(self) -> None:
        self.world.heavy_health = 503
        await self.ask("/start heavy")
        self.assertEqual(await self.ask("/start heavy"),
                         "Start of heavy already in progress, started by Tester (4242). "
                         "I will message you when it is up.")
        await self.quiet(0.3)
        self.assertEqual(self.world.puts, [(H, "running")])

    async def test_two_heavy_starts_at_the_same_moment(self) -> None:
        self.world.heavy_health = 503
        self.world.push(ME, "/start heavy")
        self.world.push(ME, "/start heavy")
        await self.message("Start of heavy already in progress")
        await self.message("Heavy: heavy2x (909) is running (took")
        self.assertEqual(self.world.puts, [(H, "running")])

    async def test_running_heavy_is_adopted_not_restarted(self) -> None:
        self.world.run(H)
        reply = await self.ask("/start heavy")
        self.assertIn("Heavy: heavy2x (909) is already running and live: model server ok", reply)
        self.assertEqual(self.world.puts, [])
        self.assertEqual(self.env()["HEAVY_SSH_PORT"], "40044", "the address is refreshed")

    async def test_a_pending_start_is_waited_for(self) -> None:
        self.world.set(H, "loading", "running")         # started in the console a moment ago
        self.cfg.heavy_start_timeout = 5.0
        reply = await self.ask("/start heavy")
        self.assertEqual(reply, "Heavy: heavy2x (909) is already starting; waiting for it.")
        self.world.run(H)
        await self.message("Heavy: heavy2x (909) is live")
        self.assertEqual(self.world.puts, [], "no second start request")

    async def test_heavy_that_cannot_start_is_cancelled(self) -> None:
        self.world.instances[H]["_on_start"] = "stuck"
        await self.ask("/start heavy")
        text = await self.message("Heavy: heavy2x (909) did not start: not running after")
        self.assertIn("Its GPU is probably rented to someone else", text)
        await self.message("Heavy: the start was cancelled.")
        self.assertEqual(self.world.puts, [(H, "running"), (H, "stopped")])
        self.assertEqual(self.world.instances[H]["intended_status"], "stopped")
        self.assertFalse(self.bot._heavy_busy())
        self.assertEqual([p for p in self.world.puts if p[0] != H], [], "the pool is not involved")

    async def test_refused_start(self) -> None:
        self.world.instances[H]["_on_start"] = "refuse"
        await self.ask("/start heavy")
        await self.message("Heavy: heavy2x (909) did not start: resources_unavailable")
        await self.message("Heavy: nothing is running")

    async def test_unreadable_state_starts_nothing(self) -> None:
        self.world.instances[H]["_fail"] = 500
        reply = await self.ask("/start heavy")
        self.assertIn("Heavy: I cannot read the state of", reply)
        self.assertIn("Nothing was started", reply)
        self.assertEqual(self.world.puts, [])

    async def test_cancel_that_cannot_be_confirmed(self) -> None:
        self.world.instances[H]["_on_start"] = "stuck"
        self.world.instances[H]["_on_stop"] = "ignore"
        await self.ask("/start heavy")
        text = await self.message("Heavy: I could not confirm that heavy2x (909) is stopped")
        self.assertIn("/stop heavy asks it to stop again", text)

    async def test_model_server_never_answers(self) -> None:
        self.world.heavy_health = 503
        await self.ask("/start heavy")
        text = await self.message("the model server does not answer after")
        self.assertIn("(last: loading)", text)
        self.assertIn("It keeps running and billing", text)
        self.assertIn("Idle watchdog: running", text)
        self.assertEqual(self.world.puts, [(H, "running")], "it is not stopped unasked")

    async def test_heavy_dies_while_loading(self) -> None:
        self.cfg.heavy_boot_timeout = 5.0
        self.world.heavy_health = 503
        await self.ask("/start heavy")
        await self.message("Waiting for the tunnel and the model server")
        self.world.set(H, "exited", "stopped")
        await self.message("Heavy: heavy2x (909) stopped again while the model was loading")

    async def test_a_server_without_health_endpoint(self) -> None:
        self.world.heavy_health = 404
        await self.ask("/start heavy")
        await self.message("Heavy: heavy2x (909) is live")
        self.assertIn(f"Bearer {HEAVY_KEY}", self.world.heavy_auth)
        self.world.heavy_models = 500
        self.assertIn("Heavy server: HTTP 500", await self.ask("/status"))

    async def test_no_address_from_vast(self) -> None:
        inst = self.world.instances[H]
        inst["_direct_port"] = 0
        inst["ssh_host"] = ""
        await self.ask("/start heavy")
        text = await self.message("I cannot point the tunnel at it")
        self.assertIn("/stop heavy", text)
        self.assertNotIn("HEAVY_SSH_HOST", self.env())

    async def test_stop_heavy(self) -> None:
        self.world.run(H)
        self.world.run(A)
        await self.heavy_seen()
        first = await self.ask("/stop heavy")
        self.assertEqual(first, "Heavy: stop requested for heavy2x (909). I will confirm when "
                                "it has stopped.")
        done = await self.message("Heavy: heavy2x (909) has stopped (took")
        self.assertIn("Its disk is still billed", done)
        self.assertEqual(self.world.puts, [(H, "stopped")], "the pool member keeps running")
        await self.quiet(0.4)
        self.assertFalse(self.said("is now STOPPED"), "the monitor does not announce it again")
        self.assertFalse(self.said("No pool member is running"))

    async def test_stop_heavy_when_already_stopped(self) -> None:
        self.assertEqual(await self.ask("/stop heavy"), "Heavy: heavy2x (909) is already stopped.")
        self.assertEqual(self.world.puts, [])

    async def test_stop_heavy_cancels_start_heavy(self) -> None:
        self.world.instances[H]["_on_start"] = "stuck"
        self.cfg.heavy_start_timeout = 30.0
        await self.ask("/start heavy")
        await self.until(lambda: (H, "running") in self.world.puts, "the start request")
        reply = await self.ask("/stop heavy")
        self.assertIn("Heavy: stop requested for heavy2x (909)", reply)
        await self.message("Heavy: heavy2x (909) has stopped (took")
        await self.quiet(0.5)
        self.assertEqual(self.world.puts, [(H, "running"), (H, "stopped")])
        self.assertFalse(self.said("did not start"), "the cancelled /start heavy says no more")

    async def test_stop_not_confirmed(self) -> None:
        self.world.run(H)
        self.world.instances[H]["_on_stop"] = "ignore"
        await self.ask("/stop heavy")
        text = await self.message("Heavy: heavy2x (909) has not confirmed the stop")
        self.assertIn("treat it as still running", text)

    async def test_pool_stop_leaves_heavy_alone_and_says_so(self) -> None:
        self.world.run(A)
        self.world.run(H)
        await self.heavy_seen()
        await self.ask("/stop")
        done = await self.message("alpha (101) has stopped (took")
        self.assertIn("No pool member is running now. The heavy instance (heavy2x (909)) is "
                      "still up; /stop heavy stops it.", done)
        self.assertEqual(self.world.puts, [(A, "stopped")])
        self.assertEqual(self.world.instances[H]["actual_status"], "running")

    async def test_pool_start_never_starts_heavy(self) -> None:
        for member in (A, B, C):
            self.world.instances[member]["_on_start"] = "refuse"
        await self.ask("/start")
        text = await self.message("No pool member could be started")
        self.assertNotIn("heavy2x", text)
        self.assertNotIn((H, "running"), self.world.puts)

    async def test_health_heavy(self) -> None:
        self.assertIn("so there is nothing to check. /start heavy brings it up.",
                      await self.ask("/health heavy"))
        self.world.run(H)
        await self.ask("/start heavy")                  # writes the address
        await self.message("is already running and live")
        reply = await self.ask("/health heavy")
        self.assertEqual(reply.splitlines()[0], "Heavy: heavy2x (909)")
        self.assertIn("model server: ok (through the tunnel, ", reply)
        self.assertEqual(reply.splitlines()[2], "watchdog: running (pid 4321) - idle 0s of 1500s")

    async def test_monitor_announces_heavy_changes(self) -> None:
        await self.heavy_seen()
        self.assertEqual(self.world.sent, [], "the first observation is not a change")
        self.world.run(H)
        await self.until(lambda: len(self.world.sent) == 1, "running announced")
        self.assertEqual(self.world.texts()[0],
                         "Heavy: heavy2x (909) is now RUNNING (was stopped). It costs $1.200/h "
                         "until it stops.\nThe heavy tunnel now points at it.")
        self.assertEqual(self.env()["HEAVY_SSH_HOST"], "198.51.100.44")
        self.world.set(H, "exited", "stopped")
        await self.until(lambda: len(self.world.sent) == 2, "stopped announced")
        self.assertEqual(self.world.texts()[1],
                         "Heavy: heavy2x (909) is now STOPPED (was running). If you did not "
                         "stop it, the idle watchdog did.")
        await self.quiet(0.5)
        self.assertEqual(len(self.world.sent), 2, "no repeats, and no word about the pool")

    async def test_heavy_running_time_is_counted(self) -> None:
        self.world.run(H)
        await self.until(lambda: self.bot.state.get("heavy_run_seconds", 0) > 0.3, "time accumulates")
        self.assertEqual(self.bot.state["heavy_rate"], 1.20)
        self.assertGreater(self.bot.state["heavy_run_cost"], 0)
        self.assertEqual(self.bot.state.get("run_seconds", 0.0), 0.0, "not counted as pool time")

    async def test_secrets_never_reach_the_log(self) -> None:
        self.world.heavy_health = 404                   # makes the bot use the heavy key
        await self.ask("/start heavy")
        await self.message("Heavy: heavy2x (909) is live")
        await self.ask("/health heavy")
        logged = self.log_path.read_text()
        for secret in (TOKEN, VAST_KEY, MASTER_KEY, HEAVY_KEY):
            self.assertNotIn(secret, logged)
            for text in self.world.texts():
                self.assertNotIn(secret, text)


class HeavyNoWatchdogTests(BotTestCase):
    heavy = H
    watchdog = ("watchdog: NOT RUNNING - this instance will not stop itself when idle\n", 1, "")

    async def test_a_missing_watchdog_is_said_loudly(self) -> None:
        await self.ask("/start heavy")
        live = await self.message("Heavy: heavy2x (909) is live")
        self.assertIn("WARNING: no idle watchdog is running on it", live)
        self.assertIn("It will NOT stop itself. Send /stop heavy when you are done", live)
        reply = await self.ask("/health heavy")
        self.assertIn("WARNING: no idle watchdog is running on it", reply)


class HeavyWatchdogNotInstalledTests(BotTestCase):
    heavy = H
    watchdog = ("", 127, "bash: /workspace/heavy-watchdog.sh: No such file or directory\n")

    async def test_not_installed(self) -> None:
        await self.ask("/start heavy")
        live = await self.message("Heavy: heavy2x (909) is live")
        self.assertIn("WARNING: no idle watchdog is running on it (the watchdog is not "
                      "installed on it)", live)


class HeavyWatchdogUnknownTests(BotTestCase):
    heavy = H
    watchdog = ("", 255, "ssh: connect to host 198.51.100.44 port 40044: Connection refused\n")

    async def test_ssh_failure_is_not_reported_as_a_missing_watchdog(self) -> None:
        await self.ask("/start heavy")
        live = await self.message("Heavy: heavy2x (909) is live")
        self.assertIn("I could not check its idle watchdog (ssh: connect to host", live)
        self.assertNotIn("WARNING: no idle watchdog", live)


class HeavyInPoolListTests(BotTestCase):
    """HEAVY_ID typed into VAST_POOL by mistake: it is still not a pool member."""
    heavy = H
    pool = f"{A},{H}"

    async def test_heavy_is_kept_out_of_the_pool(self) -> None:
        self.assertEqual(self.bot.pool_ids(), [A])
        reply = await self.ask("/status")
        self.assertTrue(reply.startswith("Pool: 1 member, active: alpha (101)\n"), reply)
        self.assertEqual(reply.count("heavy2x (909)"), 1)
        self.world.instances[A]["_on_start"] = "refuse"
        await self.ask("/start")
        await self.message("No pool member could be started")
        self.assertNotIn((H, "running"), self.world.puts, "failover must not reach heavy")


class HeavyTwoChatTests(BotTestCase):
    heavy = H
    chat_ids = (ME, OTHER)

    async def test_heavy_is_shared_too(self) -> None:
        self.world.heavy_health = 503
        self.world.push(OTHER, "/start heavy")
        await self.until(lambda: any("Waiting for the tunnel" in t for t in self.world.texts(ME)),
                         "progress reaches the other chat")
        self.assertEqual(self.world.texts(ME)[0], "Second Person (5151) sent /start heavy.")
        reply = await self.ask("/start heavy", chat=ME)
        self.assertEqual(reply, "Start of heavy already in progress, started by Second Person "
                                "(5151). I will message you when it is up.")
        self.assertIn("A /start heavy is still in progress (from Second Person (5151)).",
                      await self.ask("/status", chat=ME))
        self.world.push(ME, "/stop heavy")
        await self.until(lambda: any("The /start heavy from Second Person (5151) was cancelled."
                                     in t for t in self.world.texts(OTHER)), "the other is told")
        await self.until(lambda: all(any("Heavy: heavy2x (909) has stopped" in t
                                         for t in self.world.texts(c)) for c in (ME, OTHER)),
                         "both get the confirmation")
        self.assertEqual(self.world.puts, [(H, "running"), (H, "stopped")])


class HeavyDailyCostTests(BotTestCase):
    heavy = H
    daily_cost = True
    initial_state = dict(DailyCostTests.initial_state, heavy_run_seconds=3600.0, heavy_run_cost=1.2)

    async def test_daily_line_includes_heavy(self) -> None:
        await self.until(lambda: len(self.world.sent) == 1, "the daily line")
        self.assertEqual(
            self.world.texts()[0],
            "Daily cost: the pool ran about 2.5 h since the last report, roughly $1.12 at "
            "$0.450/h. Nothing is running now. Heavy ran about 1.0 h, roughly $1.20. "
            "Vast credit: $25.00 (-2.50 since the last report).")
        saved = json.loads(self.cfg.state_file.read_text())
        self.assertLess(saved["heavy_run_seconds"], 1.0, "the tally starts again")


class VastClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.world = World()
        self.server, self.base = start_server(self.world)
        self.http = httpx.AsyncClient()
        self.cfg = fb.Config(root=Path("."), env_file=Path(".env"), log_dir=Path("."),
                             state_file=Path("s.json"), vast_api_key=VAST_KEY,
                             vast_api_url=self.base + "/api/v0", api_gap=0.0)
        self.vast = fb.Vast(self.cfg, self.http)

    async def asyncTearDown(self) -> None:
        await self.http.aclose()
        await asyncio.to_thread(self.server.shutdown)
        self.server.server_close()

    async def error(self, call) -> fb.VastError:
        with self.assertRaises(fb.VastError) as caught:
            await call
        return caught.exception

    async def test_wrong_key(self) -> None:
        self.cfg.vast_api_key = "wrong"
        exc = await self.error(self.vast.instance(A))
        self.assertIn("rejected the key", str(exc))
        self.assertEqual(exc.kind, "auth")

    async def test_missing_key(self) -> None:
        self.cfg.vast_api_key = ""
        exc = await self.error(self.vast.instance(A))
        self.assertIn("VAST_API_KEY is not set", str(exc))

    async def test_unknown_instance(self) -> None:
        exc = await self.error(self.vast.instance("1"))
        self.assertIn("instance 1 was not found", str(exc))
        self.assertEqual(exc.kind, "notfound")

    async def test_unreachable(self) -> None:
        self.cfg.vast_api_url = "http://127.0.0.1:9/api/v0"
        exc = await self.error(self.vast.instance(A))
        self.assertEqual(exc.kind, "network")

    async def test_rate_limit_is_retried_then_reported(self) -> None:
        self.world.vast_fail = 429
        exc = await self.error(self.vast.instance(A))
        self.assertEqual(exc.kind, "rate")
        self.assertEqual(len(self.world.vast_auth), 3, "three attempts")

    async def test_calls_are_spaced_out(self) -> None:
        self.cfg.api_gap = 0.2
        began = time.monotonic()
        for _ in range(3):
            await self.vast.instance(A)
        self.assertGreaterEqual(time.monotonic() - began, 0.4)

    async def test_set_state_and_credit(self) -> None:
        await self.vast.set_state(A, "running")
        self.assertEqual(self.world.puts, [(A, "running")])
        self.assertEqual((await self.vast.instance(A))["intended_status"], "running")
        self.assertEqual(await self.vast.credit(), 25.0)
        self.world.instances[B]["_on_start"] = "refuse"
        exc = await self.error(self.vast.set_state(B, "running"))
        self.assertEqual((str(exc), exc.kind), ("resources_unavailable", "refused"))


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
            "TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": str(ME), "VAST_ID": A,
            "VAST_POOL": f"{A},{B}", "VAST_SSH_IP": "203.0.113.7", "VAST_SSH_PORT": "41022",
            "VAST_API_KEY": VAST_KEY, "LITELLM_MASTER_KEY": MASTER_KEY,
            "VAST_API_URL": self.base + "/api/v0", "FOUNDRY_PROXY_URL": self.base,
            "TELEGRAM_API_BASE": self.base, "BOT_POLL_INTERVAL": "0.2",
            "BOT_WAIT_INTERVAL": "0.05", "BOT_API_GAP": "0.01", "BOT_START_TIMEOUT": "0.5",
            "BOT_HEALTH_URLS": ",".join(f"{r}={self.base}/health/{r}" for r, _ in fb.ROLES),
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
        self.fail(f"timed out waiting for: {what}\nmessages: {self.world.texts()}\n"
                  f"log:\n{self.log_text()}")

    def test_runs_from_env_file_fails_over_and_stops_cleanly(self) -> None:
        self.write_env()
        self.world.instances[A]["_on_start"] = "stuck"
        proc = self.launch()
        self.wait(lambda: "bot online" in self.log_text(), "bot online")
        self.world.push(ME, "/status")
        self.wait(lambda: len(self.world.sent) == 1, "a /status reply")
        self.assertIn("Pool: 2 members, active: alpha (101)", self.world.texts()[0])
        self.assertIn("Stack: reachable (proxy lists brain, vision, fast)", self.world.texts()[0])

        self.world.push(ME, "/start")
        self.wait(lambda: any("beta (202) is live" in t for t in self.world.texts()), "failover")
        self.assertEqual(self.world.puts, [(A, "running"), (A, "stopped"), (B, "running")])
        env = fb.read_env_file(self.root / ".env")
        self.assertEqual((env["VAST_ID"], env["VAST_SSH_IP"], env["VAST_SSH_PORT"]),
                         (B, "198.51.100.22", "40022"))
        self.assertEqual(env["TELEGRAM_BOT_TOKEN"], TOKEN, "the other lines survive the rewrite")

        logged = self.log_text()
        self.assertIn(f"answering chat id {ME} only; pool: {A}, {B}", logged)
        for secret in (TOKEN, VAST_KEY, MASTER_KEY):
            self.assertNotIn(secret, logged)

        if sys.platform != "win32":
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(15), 0)
            self.assertNotIn(TOKEN, proc.stdout.read().decode(errors="replace"))

    def test_active_member_is_remembered_across_restarts(self) -> None:
        self.write_env(VAST_ID=B)
        self.launch()
        self.wait(lambda: "bot online" in self.log_text(), "bot online")
        self.world.push(ME, "/status")
        self.wait(lambda: len(self.world.sent) == 1, "a /status reply")
        self.assertIn("active: beta (202)", self.world.texts()[0])

    def test_two_chat_ids_in_the_env_file(self) -> None:
        self.write_env(TELEGRAM_CHAT_ID=f'"{ME}, {OTHER}"')     # quoted, with a space
        self.launch()
        self.wait(lambda: "bot online" in self.log_text(), "bot online")
        self.assertIn(f"answering chat ids {ME}, {OTHER} only", self.log_text())
        self.world.push(STRANGER, "/who")
        self.world.push(OTHER, "/who")
        self.wait(lambda: len(self.world.sent) == 1, "a /who reply")
        self.assertEqual(self.world.sent[0]["chat_id"], OTHER)
        self.assertTrue(self.world.texts()[0].startswith(
            f"Authorized chats (2):\n- {ME} Tester\n- {OTHER} Second Person (this chat)\n"))
        self.world.push(ME, "/start")
        self.wait(lambda: sum("alpha (101) is live" in t for t in self.world.texts()) == 2,
                  "both chats told the stack is live")
        self.assertEqual(self.world.puts, [(A, "running")])

    def test_a_bad_entry_in_the_list_authorizes_nobody_new(self) -> None:
        self.write_env(TELEGRAM_CHAT_ID=f"{ME},@someone")
        self.launch()
        self.wait(lambda: "bot online" in self.log_text(), "bot online")
        logged = self.log_text()
        self.assertIn("TELEGRAM_CHAT_ID has 1 entry that is not a chat id (a number): '@someone'",
                      logged)
        self.assertIn(f"answering chat id {ME} only", logged)
        self.world.push(STRANGER, "/who")
        self.world.push(ME, "/who")
        self.wait(lambda: len(self.world.sent) == 1, "a /who reply")
        time.sleep(0.3)
        self.assertEqual([m["chat_id"] for m in self.world.sent], [ME])
        self.assertTrue(self.world.texts()[0].startswith("Authorized chats (1):\n- 4242 Tester"))

    def test_heavy_from_the_env_file(self) -> None:
        self.world.instances[H] = make_instance(H, "heavy2x", 1.20, 44)
        self.world.not_pool.add(H)
        ssh = write_fake_ssh(self.root, HEALTH_OUTPUT)
        self.write_env(HEAVY_ID=H, HEAVY_KEY=HEAVY_KEY, HEAVY_SSH_USER="root",
                       BOT_HEAVY_URL=self.base + "/heavy", FOUNDRY_SSH_BIN=ssh)
        self.launch()
        self.wait(lambda: "bot online" in self.log_text(), "bot online")
        self.assertIn(f"heavy instance: {H}", self.log_text())
        self.world.push(ME, "/start heavy")
        self.wait(lambda: any("Heavy: heavy2x (909) is live" in t for t in self.world.texts()),
                  "heavy live")
        self.assertIn("Idle watchdog: running", self.world.texts()[-1])
        env = fb.read_env_file(self.root / ".env")
        self.assertEqual((env["HEAVY_SSH_HOST"], env["HEAVY_SSH_PORT"]), ("198.51.100.44", "40044"))
        self.assertEqual(env["VAST_ID"], A, "the pool's active member is unchanged")
        self.assertEqual(self.world.puts, [(H, "running")])
        self.assertNotIn(HEAVY_KEY, self.log_text())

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

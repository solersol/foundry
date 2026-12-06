#!/usr/bin/env python3
"""Foundry Telegram control bot.

Lets one Telegram chat see whether the stack is alive and start/stop the
Vast.ai instance:

  /status  instance state + whether the stack answers on localhost:4000
  /start   start the instance, then report when Vast says it is running
  /stop    stop the instance
  /health  the pod's own healthcheck (three model servers), over SSH
  /help    list of commands

It also polls the instance every 60 seconds and sends a message when it
changes between running and stopped, and can send one cost line per day.

How it talks to the outside world:
  - Telegram: long polling only (outbound HTTPS). No webhook, no listening
    port, nothing exposed.
  - Vast.ai: REST API with "Authorization: Bearer VAST_API_KEY".
  - The pod: the same SSH key and address the tunnel uses.

Only the chat whose id is TELEGRAM_CHAT_ID is answered. Every other chat is
ignored without a reply.

Settings come from C:\\foundry\\.env (see .env.example). Normally started by
the "FoundryBot" scheduled task through windows\\start-bot.ps1. By hand:

  C:\\foundry\\.venv-bot\\Scripts\\python.exe C:\\foundry\\telegram\\foundry_bot.py

Log: C:\\foundry\\logs\\bot.log
"""

from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import httpx
from telegram import BotCommand, BotCommandScopeChat, Update
from telegram.error import InvalidToken, NetworkError, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

log = logging.getLogger("foundry.bot")

# Model servers behind the tunnel (windows\tunnel.ps1 forwards these ports).
ROLES = (("brain", 8001), ("vision", 8002), ("fast", 8003))

HELP_TEXT = (
    "Foundry bot\n"
    "/status - instance state, and whether the stack answers\n"
    "/start - start the Vast instance; I tell you when it is running\n"
    "/stop - stop the Vast instance\n"
    "/health - the three model servers, as the pod's healthcheck sees them\n"
    "/help - this list\n"
    "\n"
    "I also message you when the instance starts or stops by itself."
)

MAX_MESSAGE = 3900  # Telegram's limit is 4096 characters


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

_PLACEHOLDER = re.compile(r"^\$\{.*\}$")
_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines; '#' comments; optional quotes; a value that still
    looks like ${NAME} counts as not set. Same rules as the other scripts."""
    values: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        key, sep, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if not sep or not _KEY.match(key):
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if _PLACEHOLDER.match(val):
            continue
        values[key] = val
    return values


def load_values(env_file: Path) -> dict[str, str]:
    """.env values, with real environment variables taking precedence."""
    values = read_env_file(env_file)
    for key, val in os.environ.items():
        val = val.strip()
        if val and not _PLACEHOLDER.match(val):
            values[key] = val
    return values


def _truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _seconds(value: Optional[str], default: float) -> float:
    try:
        number = float(value) if value not in (None, "") else default
    except ValueError:
        return default
    return number if number > 0 else default


def _clock(value: Optional[str]) -> tuple[int, int]:
    match = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", value or "")
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour < 24 and minute < 60:
            return hour, minute
    return 9, 0


@dataclass
class Config:
    root: Path
    env_file: Path
    log_dir: Path
    state_file: Path
    token: str = ""
    chat_id: Optional[int] = None
    chat_id_problem: str = ""
    vast_id: str = ""
    vast_api_key: str = ""
    vast_api_url: str = "https://cloud.vast.ai/api/v0"
    master_key: str = ""
    proxy_url: str = "http://127.0.0.1:4000"
    server_urls: dict[str, str] = field(
        default_factory=lambda: {r: f"http://127.0.0.1:{p}/health" for r, p in ROLES}
    )
    poll_interval: float = 60.0
    wait_interval: float = 10.0
    start_timeout: float = 600.0
    stop_timeout: float = 180.0
    daily_cost: bool = False
    daily_cost_time: tuple[int, int] = (9, 0)
    health_command: str = "bash /workspace/foundry/pod/healthcheck.sh"
    ssh_bin: str = ""
    ssh_timeout: float = 45.0
    telegram_api_base: str = ""  # tests only; empty = the real Telegram API

    @classmethod
    def load(cls, root: Path) -> "Config":
        root = Path(root)
        env_file = Path(os.environ.get("FOUNDRY_ENV_FILE") or root / ".env")
        v = load_values(env_file)
        log_dir = root / "logs"
        cfg = cls(root=root, env_file=env_file, log_dir=log_dir,
                  state_file=log_dir / "bot-state.json")
        cfg.token = v.get("TELEGRAM_BOT_TOKEN", "")
        chat = v.get("TELEGRAM_CHAT_ID", "")
        if chat:
            try:
                cfg.chat_id = int(chat)
            except ValueError:
                cfg.chat_id_problem = "TELEGRAM_CHAT_ID is not a number"
        cfg.vast_id = v.get("VAST_ID", "")
        cfg.vast_api_key = v.get("VAST_API_KEY", "")
        cfg.vast_api_url = (v.get("VAST_API_URL") or cfg.vast_api_url).rstrip("/")
        cfg.master_key = v.get("LITELLM_MASTER_KEY", "")
        cfg.proxy_url = (v.get("FOUNDRY_PROXY_URL") or cfg.proxy_url).rstrip("/")
        cfg.poll_interval = _seconds(v.get("BOT_POLL_INTERVAL"), cfg.poll_interval)
        cfg.start_timeout = _seconds(v.get("BOT_START_TIMEOUT"), cfg.start_timeout)
        cfg.daily_cost = _truthy(v.get("TELEGRAM_DAILY_COST"))
        cfg.daily_cost_time = _clock(v.get("TELEGRAM_DAILY_COST_TIME"))
        cfg.ssh_bin = v.get("FOUNDRY_SSH_BIN", "")
        cfg.telegram_api_base = v.get("TELEGRAM_API_BASE", "").rstrip("/")
        return cfg

    def secrets(self) -> list[str]:
        return [s for s in (self.token, self.vast_api_key, self.master_key) if s]


# --------------------------------------------------------------------------
# Logging (secrets never reach the log)
# --------------------------------------------------------------------------

_SECRETS: list[str] = []


def redact(text: str) -> str:
    for secret in _SECRETS:
        if secret and secret in text:
            text = text.replace(secret, "[redacted]")
    return text


def set_secrets(values: list[str]) -> None:
    _SECRETS[:] = sorted({v for v in values if v}, key=len, reverse=True)


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(log_dir: Path) -> None:
    root = logging.getLogger()
    if getattr(root, "_foundry_ready", False):
        return
    fmt = _RedactingFormatter("%(asctime)s [bot] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    handlers: list[logging.Handler] = []
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            log_dir / "bot.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8"))
    except OSError:
        pass
    if not handlers or (sys.stderr is not None and sys.stderr.isatty()):
        handlers.append(logging.StreamHandler())
    for handler in handlers:
        handler.setFormatter(fmt)
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    # httpx logs every request URL at INFO, and Telegram URLs contain the token.
    for noisy in ("httpx", "httpcore", "telegram", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    root._foundry_ready = True  # type: ignore[attr-defined]


# --------------------------------------------------------------------------
# Vast.ai REST API
# --------------------------------------------------------------------------

class VastError(Exception):
    """A problem talking to Vast, worded so it can be shown to the user."""


class Vast:
    def __init__(self, cfg: Config, http: httpx.AsyncClient):
        self.cfg = cfg
        self.http = http

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if not self.cfg.vast_id or not self.cfg.vast_api_key:
            missing = [n for n, val in (("VAST_ID", self.cfg.vast_id),
                                        ("VAST_API_KEY", self.cfg.vast_api_key)) if not val]
            raise VastError(" and ".join(missing) + " not set in .env")
        headers = {"Authorization": f"Bearer {self.cfg.vast_api_key}",
                   "Accept": "application/json"}
        try:
            reply = await self.http.request(method, self.cfg.vast_api_url + path,
                                            headers=headers, timeout=20.0, **kwargs)
        except httpx.HTTPError as exc:
            raise VastError(f"Vast API not reachable ({type(exc).__name__})") from None
        try:
            data = reply.json()
        except ValueError:
            data = None
        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("msg") or data.get("error") or data.get("detail") or "")
        if reply.status_code == 429:
            raise VastError("Vast API is rate limiting; try again in a few seconds")
        if reply.status_code in (401, 403):
            raise VastError("Vast API rejected the key (check VAST_API_KEY)"
                            + (f": {detail}" if detail else ""))
        if reply.status_code == 404:
            raise VastError(f"instance {self.cfg.vast_id} not found on this Vast account")
        if reply.status_code >= 400:
            raise VastError(f"Vast API error HTTP {reply.status_code}"
                            + (f": {detail}" if detail else ""))
        if not isinstance(data, dict):
            raise VastError("Vast API sent an unexpected reply")
        return data

    async def instance(self) -> dict[str, Any]:
        data = await self._request("GET", f"/instances/{self.cfg.vast_id}/",
                                   params={"owner": "me"})
        inst = data.get("instances")
        if isinstance(inst, list):
            inst = inst[0] if inst else None
        if not isinstance(inst, dict):
            raise VastError(f"instance {self.cfg.vast_id} not found on this Vast account")
        return inst

    async def set_state(self, state: str) -> None:
        """state is "running" or "stopped" (the same call `vastai start/stop
        instance` makes)."""
        data = await self._request("PUT", f"/instances/{self.cfg.vast_id}/",
                                   json={"state": state})
        if data.get("success") is False:
            raise VastError(str(data.get("msg") or data.get("error") or "Vast refused the request"))

    async def credit(self) -> Optional[float]:
        data = await self._request("GET", "/users/current/", params={"owner": "me"})
        for key in ("credit", "balance"):
            value = data.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        return None


def stable_state(inst: dict[str, Any]) -> Optional[str]:
    """"running", "stopped" or "offline" once the instance has settled; None
    while it is on its way somewhere (loading, scheduling, stopping...)."""
    actual = str(inst.get("actual_status") or "").lower()
    intended = str(inst.get("intended_status") or "").lower()
    if actual == "running":
        return None if intended == "stopped" else "running"
    if actual in ("exited", "stopped"):
        return None if intended == "running" else "stopped"
    if actual == "offline":
        return "offline"
    return None


def describe_state(inst: dict[str, Any]) -> str:
    actual = str(inst.get("actual_status") or "").lower()
    intended = str(inst.get("intended_status") or "").lower()
    state = stable_state(inst)
    if state == "offline":
        return "offline (the host machine is not reachable)"
    if state:
        return state
    if intended == "running":
        return f"starting ({actual or 'no status yet'})"
    if intended == "stopped":
        return "stopping" if actual == "running" else f"stopped ({actual or 'no status yet'})"
    return actual or "unknown"


def describe_hardware(inst: dict[str, Any]) -> str:
    parts = []
    gpu = inst.get("gpu_name")
    if gpu:
        count = inst.get("num_gpus")
        parts.append(f"{count}x {gpu}" if isinstance(count, int) and count > 0 else str(gpu))
    rate = inst.get("dph_total")
    if isinstance(rate, (int, float)):
        parts.append(f"${rate:.3f}/h while running")
    return ", ".join(parts)


# --------------------------------------------------------------------------
# Pod healthcheck output
# --------------------------------------------------------------------------

_HEALTH_ROW = re.compile(
    r"^(brain|vision|fast)\s+(\d+)\s+(pid \d+|not running)\s+(ok|loading|DOWN|HTTP \d+)\s*(.*)$")


def format_health(output: str) -> Optional[str]:
    """Condense pod/healthcheck.sh output for a phone screen. None if the
    output is not the healthcheck table."""
    rows, extra, result = [], [], ""
    for raw in output.splitlines():
        line = raw.rstrip()
        match = _HEALTH_ROW.match(line)
        if match:
            role, port, proc, status, ctx = match.groups()
            text = f"{role} :{port} {status}"
            if proc == "not running":
                text += ", process not running"
            ctx = ctx.strip()
            if ctx and ctx != "-":
                text += f" ({ctx})"
            rows.append(text)
        elif line.startswith(("watchdog:", "gpu memory:")):
            extra.append(line)
        elif line.startswith("RESULT:"):
            result = line[len("RESULT:"):].strip()
    if not rows:
        return None
    head = "Pod health: " + (result or f"{len(rows)} servers reported")
    return "\n".join([head, *rows, *extra])


def run_command(args: list[str], timeout: float) -> tuple[Optional[int], str, str]:
    """Run a program without a console window. Returns (exit code, stdout,
    stderr); exit code None means it timed out or could not be started."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        done = subprocess.run(args, capture_output=True, text=True, errors="replace",
                              timeout=timeout, stdin=subprocess.DEVNULL, creationflags=flags)
    except subprocess.TimeoutExpired:
        return None, "", f"no answer within {int(timeout)}s"
    except OSError as exc:
        return None, "", f"could not start {args[0]}: {exc.strerror or exc}"
    return done.returncode, done.stdout or "", done.stderr or ""


def find_ssh(configured: str = "") -> Optional[str]:
    if configured:
        return configured
    found = shutil.which("ssh")
    if found:
        return found
    for base in (os.environ.get("SystemRoot"), os.environ.get("ProgramFiles")):
        if not base:
            continue
        for rel in (r"System32\OpenSSH\ssh.exe", r"OpenSSH\ssh.exe", r"Git\usr\bin\ssh.exe"):
            candidate = Path(base) / rel
            if candidate.is_file():
                return str(candidate)
    return None


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def fmt_hours(seconds: float) -> str:
    if seconds < 60:
        return "not at all"
    if seconds < 3600:
        return f"about {int(round(seconds / 60))} min"
    return f"about {seconds / 3600:.1f} h"


# --------------------------------------------------------------------------
# The bot
# --------------------------------------------------------------------------

class FoundryBot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.http: Optional[httpx.AsyncClient] = None
        self.vast: Optional[Vast] = None
        self.app: Optional[Application] = None
        self.state: dict[str, Any] = self._load_state()
        self.waiting_for: Optional[str] = None      # state a /start or /stop is waiting for
        self.waiter: Optional[asyncio.Task] = None
        self._control = asyncio.Lock()
        self._ignored_seen: dict[int, float] = {}
        self._poll_error_at = 0.0

    # ---- persisted state ---------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.cfg.state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {}

    def _save_state(self) -> None:
        try:
            self.cfg.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cfg.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state), encoding="utf-8")
            os.replace(tmp, self.cfg.state_file)
        except OSError as exc:
            log.warning("could not save %s: %s", self.cfg.state_file, exc)

    # ---- Telegram plumbing ---------------------------------------------------

    def build_application(self) -> Application:
        builder = (ApplicationBuilder().token(self.cfg.token)
                   .connect_timeout(15).read_timeout(30).write_timeout(30).pool_timeout(15))
        if self.cfg.telegram_api_base:
            builder = builder.base_url(self.cfg.telegram_api_base + "/bot")
        app = builder.build()

        if self.cfg.chat_id is not None:
            # Only fresh messages from the one configured chat reach a command.
            mine = (filters.Chat(chat_id=self.cfg.chat_id)
                    & filters.UpdateType.MESSAGE)
            app.add_handler(CommandHandler("status", self.cmd_status, filters=mine, block=False))
            app.add_handler(CommandHandler("health", self.cmd_health, filters=mine, block=False))
            app.add_handler(CommandHandler("start", self.cmd_start, filters=mine))
            app.add_handler(CommandHandler("stop", self.cmd_stop, filters=mine))
            app.add_handler(CommandHandler("help", self.cmd_help, filters=mine))
        app.add_handler(MessageHandler(filters.ALL, self.on_other))
        app.add_error_handler(self.on_error)
        return app

    async def send(self, text: str) -> bool:
        """Message the configured chat. Never raises."""
        if self.app is None or self.cfg.chat_id is None:
            return False
        text = redact(text)
        if len(text) > MAX_MESSAGE:
            text = text[:MAX_MESSAGE] + "\n[...]"
        try:
            await self.app.bot.send_message(chat_id=self.cfg.chat_id, text=text)
            return True
        except Exception as exc:  # network trouble, Telegram errors
            log.warning("could not send a Telegram message: %s: %s", type(exc).__name__, exc)
            return False

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("error while handling an update: %s: %s",
                  type(context.error).__name__, context.error)

    def _on_poll_error(self, exc: TelegramError) -> None:
        # Telegram unreachable: the library keeps retrying by itself. Say so
        # at most once every five minutes.
        now = time.monotonic()
        if now - self._poll_error_at > 300 or self._poll_error_at == 0.0:
            self._poll_error_at = now
            log.warning("Telegram polling problem (retrying): %s: %s", type(exc).__name__, exc)

    async def on_other(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        if chat is None:
            return
        if self.cfg.chat_id is not None and chat.id == self.cfg.chat_id:
            if update.message is not None:      # not an edit
                await self.send("I do not know that one. /help lists the commands.")
            return
        # Not our chat: never answer. Note the id once an hour per chat; that
        # is also how you find your own id during setup.
        now = time.monotonic()
        if now - self._ignored_seen.get(chat.id, -1e9) > 3600:
            if len(self._ignored_seen) > 1000:
                self._ignored_seen.clear()
            self._ignored_seen[chat.id] = now
            if self.cfg.chat_id is None:
                log.info("message from chat id %s ignored: TELEGRAM_CHAT_ID is not set. If that "
                         "is you, put TELEGRAM_CHAT_ID=%s in .env and restart the FoundryBot task.",
                         chat.id, chat.id)
            else:
                log.info("ignored a message from chat id %s (not TELEGRAM_CHAT_ID)", chat.id)

    # ---- checks ----------------------------------------------------------------

    async def check_proxy(self) -> tuple[bool, str]:
        """The stack test: GET /v1/models on the local proxy with the master key."""
        if not self.cfg.master_key:
            return False, "LITELLM_MASTER_KEY is not set in .env"
        try:
            reply = await self.http.get(self.cfg.proxy_url + "/v1/models", timeout=6.0,
                                        headers={"Authorization": f"Bearer {self.cfg.master_key}"})
        except httpx.HTTPError as exc:
            return False, f"the proxy on localhost:4000 did not answer ({type(exc).__name__})"
        if reply.status_code != 200:
            return False, f"the proxy on localhost:4000 answered HTTP {reply.status_code}"
        try:
            models = [str(m.get("id")) for m in reply.json().get("data", [])]
        except (ValueError, AttributeError):
            models = []
        return True, "proxy lists " + (", ".join(models) if models else "no models")

    async def check_servers(self) -> str:
        """/health of each model server through the tunnel (no key needed)."""
        async def one(role: str, url: str) -> str:
            try:
                reply = await self.http.get(url, timeout=5.0)
            except httpx.HTTPError:
                return f"{role} no answer"
            if reply.status_code == 200:
                return f"{role} ok"
            if reply.status_code == 503:
                return f"{role} loading"
            return f"{role} HTTP {reply.status_code}"
        results = await asyncio.gather(*(one(r, u) for r, u in self.cfg.server_urls.items()))
        return ", ".join(results)

    # ---- commands ---------------------------------------------------------------

    async def _guarded(self, name: str, work) -> None:
        """Run a command body; whatever goes wrong is logged and reported,
        never raised into the polling loop."""
        try:
            await work()
        except VastError as exc:
            log.warning("/%s: %s", name, exc)
            await self.send(f"/{name} failed: {exc}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("/%s failed", name)
            await self.send(f"/{name} failed: {type(exc).__name__}. Details are in bot.log.")

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.send(HELP_TEXT)

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        async def work() -> None:
            lines = []
            running = False
            try:
                inst = await self.vast.instance()
                running = stable_state(inst) == "running"
                lines.append(f"Instance {self.cfg.vast_id}: {describe_state(inst)}")
                hardware = describe_hardware(inst)
                if hardware:
                    lines.append(hardware)
                note = str(inst.get("status_msg") or "").strip()
                if note and not running:
                    lines.append("Vast says: " + note[:200])
            except VastError as exc:
                lines.append(f"Instance: unknown ({exc})")
            ok, detail = await self.check_proxy()
            lines.append(("Stack: reachable (" if ok else "Stack: NOT reachable (") + detail + ")")
            if running:
                lines.append("Model servers: " + await self.check_servers())
            await self.send("\n".join(lines))
        await self._guarded("status", work)

    def _cancel_waiter(self) -> None:
        if self.waiter is not None and not self.waiter.done():
            self.waiter.cancel()
        self.waiter = None
        self.waiting_for = None

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        async def work() -> None:
            async with self._control:
                inst = await self.vast.instance()
                if stable_state(inst) == "running":
                    await self.send(f"Instance {self.cfg.vast_id} is already running.")
                    return
                if self.waiting_for == "running" and self.waiter and not self.waiter.done():
                    await self.send("Already starting. I will message you when it is running.")
                    return
                self._cancel_waiter()
                await self.vast.set_state("running")
                log.info("/start: start requested for instance %s", self.cfg.vast_id)
                self._begin_wait("running", self.cfg.start_timeout)
                await self.send(f"Start requested for instance {self.cfg.vast_id}. "
                                "I will message you when Vast reports it running.")
        await self._guarded("start", work)

    async def cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        async def work() -> None:
            async with self._control:
                self._cancel_waiter()
                try:
                    inst = await self.vast.instance()
                except VastError:
                    inst = None     # cannot read the state: still send the stop
                if inst is not None and stable_state(inst) == "stopped":
                    await self.send(f"Instance {self.cfg.vast_id} is already stopped.")
                    return
                await self.vast.set_state("stopped")
                log.info("/stop: stop requested for instance %s", self.cfg.vast_id)
                self._begin_wait("stopped", self.cfg.stop_timeout)
                await self.send(f"Stop requested for instance {self.cfg.vast_id}. "
                                "I will confirm when it has stopped.")
        await self._guarded("stop", work)

    def _begin_wait(self, target: str, timeout: float) -> None:
        self.waiting_for = target
        self.waiter = asyncio.create_task(self._wait_for(target, timeout))

    async def _wait_for(self, target: str, timeout: float) -> None:
        """After /start or /stop: poll until Vast reports the target state."""
        began = time.monotonic()
        last = "no answer from Vast"
        reverted = 0
        other = "stopped" if target == "running" else "running"
        try:
            while time.monotonic() - began < timeout:
                await asyncio.sleep(self.cfg.wait_interval)
                try:
                    inst = await self.vast.instance()
                except VastError as exc:
                    log.warning("waiting for %s: %s", target, exc)
                    continue
                last = describe_state(inst)
                if stable_state(inst) == target:
                    self.state["announced"] = target
                    self._save_state()
                    took = fmt_duration(time.monotonic() - began)
                    if target == "running":
                        await self.send(
                            f"Instance {self.cfg.vast_id} is running (took {took}). The model "
                            "servers need a few more minutes to load; /status shows when they answer.")
                    else:
                        await self.send(
                            f"Instance {self.cfg.vast_id} has stopped (took {took}). "
                            "Its disk is still billed until the instance is destroyed.")
                    return
                # Someone (the watchdog, the console) asked for the opposite.
                reverted = reverted + 1 if str(inst.get("intended_status") or "").lower() == other else 0
                if reverted >= 2:
                    await self.send(f"Instance {self.cfg.vast_id}: the request was overridden; "
                                    f"it is now {last}.")
                    return
            limit = fmt_duration(timeout)
            if target == "running":
                await self.send(
                    f"Instance {self.cfg.vast_id} is not running after {limit} (now: {last}). "
                    "Its GPU may be rented to someone else while it was stopped. The start "
                    "request stays active on Vast, so it can still start later and cost "
                    "money: send /stop to cancel it.")
            else:
                await self.send(
                    f"Instance {self.cfg.vast_id} has not confirmed the stop after {limit} "
                    f"(now: {last}). Check the Vast console; treat it as still running.")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("waiting for the instance to be %s failed", target)
        finally:
            if self.waiter is asyncio.current_task():
                self.waiter = None
                self.waiting_for = None

    def ssh_settings(self) -> dict[str, str]:
        # Read again on every use: the address can change when the instance
        # restarts, and tunnel.ps1 picks up .env edits the same way.
        v = load_values(self.cfg.env_file)
        return {
            "host": v.get("VAST_SSH_IP", ""),
            "port": v.get("VAST_SSH_PORT", ""),
            "user": v.get("VAST_SSH_USER", "") or "root",
            "key": v.get("VAST_SSH_KEY", "") or str(self.cfg.root / "keys" / "vast_key"),
        }

    async def cmd_health(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        async def work() -> None:
            try:
                inst = await self.vast.instance()
                if stable_state(inst) != "running":
                    await self.send(f"Instance {self.cfg.vast_id} is {describe_state(inst)}, so "
                                    "there are no servers to check. /start starts it.")
                    return
            except VastError as exc:
                log.warning("/health: could not read the instance state (%s); trying SSH anyway", exc)
            ssh = self.ssh_settings()
            if not ssh["host"] or not ssh["port"]:
                await self.send("/health needs VAST_SSH_IP and VAST_SSH_PORT in .env.")
                return
            program = find_ssh(self.cfg.ssh_bin)
            if not program:
                await self.send("/health failed: ssh.exe not found on this machine.")
                return
            args = [
                program,
                "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "IdentitiesOnly=yes",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", f"UserKnownHostsFile={self.cfg.root / 'keys' / 'known_hosts'}",
                "-i", ssh["key"], "-p", ssh["port"], f"{ssh['user']}@{ssh['host']}",
                self.cfg.health_command,
            ]
            code, out, err = await asyncio.to_thread(run_command, args, self.cfg.ssh_timeout)
            summary = format_health(out)
            if summary:
                await self.send(summary)
                return
            problem = (err.strip().splitlines() or out.strip().splitlines() or ["no output"])[-1]
            log.warning("/health: ssh exit %s: %s", code, problem)
            hint = ""
            if code in (None, 255):
                hint = ("\nIf the instance was restarted, its SSH address may have changed: "
                        "compare VAST_SSH_IP / VAST_SSH_PORT in .env with the Vast console.")
            await self.send(f"/health could not get the pod's healthcheck: {problem[:300]}{hint}")
        await self._guarded("health", work)

    # ---- passive monitoring --------------------------------------------------------

    async def monitor_loop(self) -> None:
        while True:
            try:
                await self.monitor_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("monitor: unexpected error (continuing)")
            await asyncio.sleep(self.cfg.poll_interval)

    async def monitor_tick(self) -> None:
        now = time.time()
        inst = None
        try:
            inst = await self.vast.instance()
        except VastError as exc:
            log.warning("monitor: %s", exc)
        if inst is not None:
            state = stable_state(inst)
            self._account_runtime(state, inst, now)
            previous = self.state.get("announced")
            if state and state != previous:
                if previous is None:
                    self.state["announced"] = state         # first look: nothing to compare
                    log.info("monitor: instance %s is %s", self.cfg.vast_id, state)
                elif self.waiting_for == state:
                    pass                                    # /start or /stop reports this one
                else:
                    log.info("monitor: instance %s changed %s -> %s",
                             self.cfg.vast_id, previous, state)
                    if await self.send(self._change_text(previous, state, inst)):
                        self.state["announced"] = state     # else: try again next round
            self._save_state()
        await self._daily_tick(inst)

    def _change_text(self, previous: str, state: str, inst: dict[str, Any]) -> str:
        head = f"Instance {self.cfg.vast_id} is now {state.upper()} (was {previous})."
        if state == "stopped":
            return head + " If you did not stop it, the idle watchdog did."
        if state == "running":
            rate = inst.get("dph_total")
            if isinstance(rate, (int, float)):
                head += f" It costs ${rate:.3f}/h until it stops."
            return head
        return head + " Vast cannot reach the host machine."

    def _account_runtime(self, state: Optional[str], inst: dict[str, Any], now: float) -> None:
        """Add up how long the instance was seen running (for the daily line)."""
        last_at = self.state.get("seen_at")
        if self.state.get("seen_running") and isinstance(last_at, (int, float)):
            elapsed = now - last_at
            if 0 < elapsed <= 3 * self.cfg.poll_interval + 5:   # skip gaps while the bot was down
                self.state["run_seconds"] = self.state.get("run_seconds", 0.0) + elapsed
                rate = self.state.get("rate")
                if isinstance(rate, (int, float)):
                    self.state["run_cost"] = self.state.get("run_cost", 0.0) + elapsed / 3600.0 * rate
        self.state["seen_at"] = now
        self.state["seen_running"] = state == "running"
        rate = inst.get("dph_total")
        if isinstance(rate, (int, float)):
            self.state["rate"] = float(rate)

    async def _daily_tick(self, inst: Optional[dict[str, Any]]) -> None:
        if not self.cfg.daily_cost:
            return
        now = datetime.now()
        today = now.date().isoformat()
        last = self.state.get("daily_date")
        if last == today:
            return
        if last is None:
            # First day: only remember where we start, report from tomorrow.
            self.state.update(daily_date=today, run_seconds=0.0, run_cost=0.0)
            try:
                self.state["daily_credit"] = await self.vast.credit()
            except VastError:
                self.state["daily_credit"] = None
            self._save_state()
            return
        if (now.hour, now.minute) < self.cfg.daily_cost_time:
            return
        credit = None
        try:
            credit = await self.vast.credit()
        except VastError as exc:
            log.warning("daily cost: %s", exc)
        ran = float(self.state.get("run_seconds", 0.0))
        text = f"Daily cost: instance {self.cfg.vast_id} ran {fmt_hours(ran)} since the last report"
        cost, rate = self.state.get("run_cost"), self.state.get("rate")
        if ran >= 60 and isinstance(cost, (int, float)) and isinstance(rate, (int, float)):
            text += f", roughly ${cost:.2f} at ${rate:.3f}/h"
        text += "."
        if inst is not None:
            text += f" It is {describe_state(inst)} now."
        if credit is not None:
            text += f" Vast credit: ${credit:.2f}"
            before = self.state.get("daily_credit")
            if isinstance(before, (int, float)):
                text += f" ({credit - before:+.2f} since the last report)"
            text += "."
        if await self.send(text):
            self.state.update(daily_date=today, run_seconds=0.0, run_cost=0.0)
            if credit is not None:
                self.state["daily_credit"] = credit
            self._save_state()

    # ---- lifecycle --------------------------------------------------------------------

    async def run(self, stop: Optional[asyncio.Event] = None, install_signals: bool = True) -> None:
        stop = stop or asyncio.Event()
        if install_signals:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, stop.set)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass    # Windows: Ctrl+C arrives as KeyboardInterrupt instead
        self.http = httpx.AsyncClient()
        self.vast = Vast(self.cfg, self.http)
        self.app = self.build_application()
        monitor: Optional[asyncio.Task] = None
        try:
            async with self.app:
                await self.app.start()
                # Commands sent while the bot was down are dropped on purpose:
                # an hours-old /start must not start a paid instance at boot.
                await self.app.updater.start_polling(
                    timeout=20, bootstrap_retries=-1, drop_pending_updates=True,
                    allowed_updates=["message"], error_callback=self._on_poll_error)
                if self.cfg.chat_id is None:
                    log.warning("%s. Ignoring every chat. Send the bot any message, then read "
                                "the chat id from this log.",
                                self.cfg.chat_id_problem or "TELEGRAM_CHAT_ID is not set")
                else:
                    log.info("bot online; answering chat id %s only", self.cfg.chat_id)
                    await self._publish_commands()
                    monitor = asyncio.create_task(self.monitor_loop())
                await stop.wait()
                log.info("stopping")
                for task in (monitor, self.waiter):
                    if task is not None and not task.done():
                        task.cancel()
                await self.app.updater.stop()
                await self.app.stop()
        finally:
            for task in (monitor, self.waiter):
                if task is not None and not task.done():
                    task.cancel()
            await self.http.aclose()

    async def _publish_commands(self) -> None:
        """Show the command list in Telegram's menu, for our chat only."""
        commands = [
            BotCommand("status", "Instance state and stack reachability"),
            BotCommand("start", "Start the Vast instance"),
            BotCommand("stop", "Stop the Vast instance"),
            BotCommand("health", "Health of the three model servers"),
            BotCommand("help", "List of commands"),
        ]
        try:
            await self.app.bot.set_my_commands(
                commands, scope=BotCommandScopeChat(chat_id=self.cfg.chat_id))
        except Exception as exc:
            log.info("could not publish the command menu (harmless): %s", type(exc).__name__)


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    setup_logging(root / "logs")
    while True:
        cfg = Config.load(root)          # re-read on every (re)start
        set_secrets(cfg.secrets())
        if not cfg.token:
            log.error("TELEGRAM_BOT_TOKEN is not set in %s; nothing to do", cfg.env_file)
            return 2
        pause = 10
        try:
            log.info("starting (pid %s, root %s)", os.getpid(), root)
            asyncio.run(FoundryBot(cfg).run())
            return 0
        except KeyboardInterrupt:
            return 0
        except InvalidToken:
            log.error("Telegram rejected TELEGRAM_BOT_TOKEN. Fix it in .env; trying again in 60s.")
            pause = 60
        except NetworkError as exc:     # no internet yet (e.g. right after boot)
            log.warning("Telegram not reachable (%s); trying again in %ss", type(exc).__name__, pause)
        except Exception:
            log.exception("bot stopped unexpectedly; starting again in %ss", pause)
        time.sleep(pause)


if __name__ == "__main__":
    sys.exit(main())

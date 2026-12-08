#!/usr/bin/env python3
"""Foundry Telegram control bot.

Lets the authorized Telegram chats see whether the stack is alive and
start/stop the Vast.ai instances behind it:

  /status  every pool member (state, price, which one is active) and
           whether the stack answers on localhost:4000
  /start   bring the stack up: try the pool members in priority order until
           one runs, point the tunnel at it, wait for the model servers
  /stop    stop the active member
  /health  the pod's own healthcheck (three model servers), over SSH
  /who     the chats that are allowed to use the bot
  /help    list of commands

With HEAVY_ID in .env there is a second, separate instance, the heavy tier
(heavy/README.md): "/start heavy", "/stop heavy" and "/health heavy" act on
it, and /status shows it below the pool. It serves another model through its
own tunnel, so it may run at the same time as a pool member; the bot only
makes sure that heavy itself is not started twice.

The pool is VAST_POOL in .env (instance ids, priority order). A stopped
instance's GPU can be rented by someone else, so one instance alone can be
unstartable; with several members /start fails over to the next one.
Without VAST_POOL the pool is the single instance VAST_ID.

Two members are never started at once: before the bot starts a member it
checks that no other member is running or about to run, and a start that
did not succeed is cancelled and confirmed stopped before the next one is
tried.

It also polls the pool every 60 seconds and messages every authorized chat
when a member changes between running and stopped, when no member is running
any more, and can send one cost line per day.

How it talks to the outside world:
  - Telegram: long polling only (outbound HTTPS). No webhook, no listening
    port, nothing exposed.
  - Vast.ai: REST API with "Authorization: Bearer VAST_API_KEY".
  - The pod: the same SSH key and address the tunnel uses.

Only the chats listed in TELEGRAM_CHAT_ID (one id, or several separated by
commas) are answered. Every other chat is ignored without a reply.

The pool is shared: /start and /stop act on it whichever chat sends them,
and what they do is reported to every authorized chat. Answers to questions
(/status, /health, /who, /help) go only to the chat that asked.

Settings come from C:\\foundry\\.env (see .env.example). The bot also WRITES
three lines of that file when the active member changes: VAST_ID,
VAST_SSH_IP and VAST_SSH_PORT (windows\\tunnel.ps1 re-reads them before every
connection attempt), and two when the heavy instance comes up: HEAVY_SSH_HOST
and HEAVY_SSH_PORT (for windows\\tunnel-heavy.ps1). Nothing else in the file
is touched.

Normally started by the "FoundryBot" scheduled task through
windows\\start-bot.ps1. By hand:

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
from telegram.error import BadRequest, Forbidden, InvalidToken, NetworkError, TelegramError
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
    "/status - every pool member, and whether the stack answers\n"
    "/start - bring the stack up (tries the pool members in order)\n"
    "/stop - stop the active member\n"
    "/health - the three model servers, as the pod's healthcheck sees them\n"
    "/who - the chats that are allowed to use me\n"
    "/help - this list\n"
    "/start heavy, /stop heavy, /health heavy - the same for the heavy "
    "instance, if one is set up\n"
    "\n"
    "I also message you when a member starts or stops by itself, and when "
    "no member is running any more."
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


def update_env_file(path: Path, updates: dict[str, str]) -> bool:
    """Set KEY=value lines in an existing .env, leaving every other line,
    the line endings and the encoding as they are. A key that is missing is
    appended. Returns True if the file changed.

    The file is rewritten in place (not replaced by a new file) so that it
    keeps its Windows permissions: install.ps1 restricts .env to the owner,
    and a freshly created file would lose that.
    """
    path = Path(path)
    for key, value in updates.items():
        if not _KEY.match(key) or "\n" in value or "\r" in value:
            raise ValueError(f"refusing to write {key} to {path.name}")
    raw = path.read_bytes()
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    text = raw[len(bom):].decode("utf-8", errors="surrogateescape")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    seen: set[str] = set()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:]
        key, sep, _ = stripped.partition("=")
        key = key.strip()
        if sep and key in updates:
            lines[index] = f"{key}={updates[key]}"
            seen.add(key)
    missing = [key for key in updates if key not in seen]
    if missing:
        while lines and lines[-1] == "":
            lines.pop()
        lines.extend(f"{key}={updates[key]}" for key in missing)
        lines.append("")
    new_raw = bom + newline.join(lines).encode("utf-8", errors="surrogateescape")
    if new_raw == raw:
        return False
    with open(path, "r+b") as handle:
        handle.write(new_raw)
        handle.truncate()
        handle.flush()
        os.fsync(handle.fileno())
    return True


def parse_pool(value: Optional[str]) -> list[str]:
    """"123, 456,789" -> ["123", "456", "789"]: instance ids, order kept."""
    ids: list[str] = []
    for part in re.split(r"[,;\s]+", value or ""):
        if part.isdigit() and part not in ids:
            ids.append(part)
    return ids


def parse_chat_ids(value: Optional[str]) -> tuple[list[int], list[str]]:
    """TELEGRAM_CHAT_ID: one chat id, or several separated by commas.
    "123, -100456" -> ([123, -100456], []). The second list holds the entries
    that are not chat ids; they authorize nobody.

    Only a comma separates ids. "12345 67890" is one bad entry, not two ids:
    a stray space must never turn one id into two other people's ids."""
    ids: list[int] = []
    bad: list[str] = []
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        if re.fullmatch(r"-?[0-9]{1,20}", part):
            if int(part) not in ids:
                ids.append(int(part))
        else:
            bad.append(part)
    return ids, bad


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
    chat_ids: list[int] = field(default_factory=list)   # the authorized chats
    chat_id_problem: str = ""
    vast_id: str = ""               # the ACTIVE member; rewritten on failover
    vast_api_key: str = ""
    vast_api_url: str = "https://cloud.vast.ai/api/v0"
    master_key: str = ""
    proxy_url: str = "http://127.0.0.1:4000"
    server_urls: dict[str, str] = field(
        default_factory=lambda: {r: f"http://127.0.0.1:{p}/health" for r, p in ROLES}
    )
    poll_interval: float = 60.0     # passive monitoring
    wait_interval: float = 10.0     # polling while a /start or /stop is in progress
    api_gap: float = 2.0            # minimum seconds between two Vast API calls
    start_timeout: float = 300.0    # per member: how long to wait for "running"
    stop_timeout: float = 180.0
    servers_timeout: float = 900.0  # after "running": tunnel + model load
    endpoint_wait: float = 60.0     # after "running": wait for the SSH address
    daily_cost: bool = False
    daily_cost_time: tuple[int, int] = (9, 0)
    health_command: str = "bash /workspace/foundry/pod/healthcheck.sh"
    ssh_bin: str = ""
    ssh_timeout: float = 45.0
    telegram_api_base: str = ""     # tests only; empty = the real Telegram API
    # The heavy tier: one more instance with one model server, behind its own
    # tunnel (windows\tunnel-heavy.ps1). Empty heavy_id = no heavy tier.
    heavy_id: str = ""
    heavy_key: str = ""             # the heavy model server's API key, if it has one
    heavy_url: str = "http://127.0.0.1:8000"    # local end of the heavy tunnel
    heavy_start_timeout: float = 600.0          # how long to wait for "running"
    heavy_boot_timeout: float = 1800.0          # after "running": tunnel + model load
    heavy_watchdog_command: str = "bash /workspace/heavy-watchdog.sh --status"

    @classmethod
    def load(cls, root: Path) -> "Config":
        root = Path(root)
        env_file = Path(os.environ.get("FOUNDRY_ENV_FILE") or root / ".env")
        v = load_values(env_file)
        log_dir = root / "logs"
        cfg = cls(root=root, env_file=env_file, log_dir=log_dir,
                  state_file=log_dir / "bot-state.json")
        cfg.token = v.get("TELEGRAM_BOT_TOKEN", "")
        cfg.chat_ids, bad = parse_chat_ids(v.get("TELEGRAM_CHAT_ID"))
        if bad and len(bad) == 1 and not cfg.chat_ids:
            cfg.chat_id_problem = "TELEGRAM_CHAT_ID is not a number"
        elif bad:
            cfg.chat_id_problem = ("TELEGRAM_CHAT_ID has " + str(len(bad)) + " entr"
                                   + ("y that is" if len(bad) == 1 else "ies that are")
                                   + " not a chat id (a number): "
                                   + ", ".join(repr(b[:24]) for b in bad[:5]))
        vast_id = v.get("VAST_ID", "")
        cfg.vast_id = vast_id if vast_id.isdigit() else ""
        cfg.vast_api_key = v.get("VAST_API_KEY", "")
        cfg.vast_api_url = (v.get("VAST_API_URL") or cfg.vast_api_url).rstrip("/")
        cfg.master_key = v.get("LITELLM_MASTER_KEY", "")
        cfg.proxy_url = (v.get("FOUNDRY_PROXY_URL") or cfg.proxy_url).rstrip("/")
        cfg.poll_interval = _seconds(v.get("BOT_POLL_INTERVAL"), cfg.poll_interval)
        cfg.wait_interval = _seconds(v.get("BOT_WAIT_INTERVAL"), cfg.wait_interval)
        cfg.api_gap = _seconds(v.get("BOT_API_GAP"), cfg.api_gap)
        cfg.start_timeout = _seconds(v.get("BOT_START_TIMEOUT"), cfg.start_timeout)
        cfg.servers_timeout = _seconds(v.get("BOT_SERVERS_TIMEOUT"), cfg.servers_timeout)
        cfg.daily_cost = _truthy(v.get("TELEGRAM_DAILY_COST"))
        cfg.daily_cost_time = _clock(v.get("TELEGRAM_DAILY_COST_TIME"))
        cfg.ssh_bin = v.get("FOUNDRY_SSH_BIN", "")
        # Tests only: "brain=http://...,vision=http://...,fast=http://..."
        for pair in filter(None, v.get("BOT_HEALTH_URLS", "").split(",")):
            role, _, url = pair.partition("=")
            if role.strip() in cfg.server_urls and url.strip():
                cfg.server_urls[role.strip()] = url.strip()
        cfg.telegram_api_base = v.get("TELEGRAM_API_BASE", "").rstrip("/")
        heavy_id = v.get("HEAVY_ID", "")
        cfg.heavy_id = heavy_id if heavy_id.isdigit() else ""
        cfg.heavy_key = v.get("HEAVY_KEY", "")
        local_port = v.get("HEAVY_LOCAL_PORT", "")
        if local_port.isdigit() and 0 < int(local_port) < 65536:
            cfg.heavy_url = f"http://127.0.0.1:{int(local_port)}"
        cfg.heavy_url = (v.get("BOT_HEAVY_URL") or cfg.heavy_url).rstrip("/")   # tests only
        cfg.heavy_start_timeout = _seconds(v.get("HEAVY_START_TIMEOUT"), cfg.heavy_start_timeout)
        cfg.heavy_boot_timeout = _seconds(v.get("HEAVY_BOOT_TIMEOUT"), cfg.heavy_boot_timeout)
        return cfg

    def secrets(self) -> list[str]:
        return [s for s in (self.token, self.vast_api_key, self.master_key, self.heavy_key) if s]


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
    """A problem talking to Vast, worded so it can be shown to the user.

    kind: "config", "network", "rate", "auth", "notfound", "http", "refused".
    """

    def __init__(self, message: str, kind: str = "http"):
        super().__init__(message)
        self.kind = kind


class Vast:
    def __init__(self, cfg: Config, http: httpx.AsyncClient):
        self.cfg = cfg
        self.http = http
        self._turn = asyncio.Lock()
        self._last = 0.0

    async def _request(self, method: str, path: str, what: str = "",
                       **kwargs: Any) -> dict[str, Any]:
        if not self.cfg.vast_api_key:
            raise VastError("VAST_API_KEY is not set in .env", "config")
        headers = {"Authorization": f"Bearer {self.cfg.vast_api_key}",
                   "Accept": "application/json"}
        # One call at a time, spaced out: Vast rejects calls that follow each
        # other too quickly ("API requests too frequent").
        async with self._turn:
            for attempt in range(3):
                pause = self.cfg.api_gap - (time.monotonic() - self._last)
                if pause > 0:
                    await asyncio.sleep(pause)
                try:
                    reply = await self.http.request(method, self.cfg.vast_api_url + path,
                                                    headers=headers, timeout=20.0, **kwargs)
                except httpx.HTTPError as exc:
                    self._last = time.monotonic()
                    raise VastError(f"Vast API not reachable ({type(exc).__name__})",
                                    "network") from None
                self._last = time.monotonic()
                if reply.status_code != 429:
                    break
                if attempt < 2:
                    await asyncio.sleep(max(self.cfg.api_gap, 0.01) * 1.5)
        try:
            data = reply.json()
        except ValueError:
            data = None
        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("msg") or data.get("error") or data.get("detail") or "")
        if reply.status_code == 429:
            raise VastError("Vast API is rate limiting; try again in a few seconds", "rate")
        if reply.status_code in (401, 403):
            raise VastError("Vast API rejected the key (check VAST_API_KEY)"
                            + (f": {detail}" if detail else ""), "auth")
        if reply.status_code == 404:
            raise VastError(f"{what or 'it'} was not found on this Vast account", "notfound")
        if reply.status_code >= 400:
            raise VastError(f"Vast API error HTTP {reply.status_code}"
                            + (f": {detail}" if detail else ""), "http")
        if not isinstance(data, dict):
            raise VastError("Vast API sent an unexpected reply", "http")
        return data

    async def instance(self, instance_id: str) -> dict[str, Any]:
        what = f"instance {instance_id}"
        data = await self._request("GET", f"/instances/{instance_id}/", what,
                                   params={"owner": "me"})
        inst = data.get("instances")
        if isinstance(inst, list):
            inst = inst[0] if inst else None
        if not isinstance(inst, dict):
            raise VastError(f"{what} was not found on this Vast account", "notfound")
        return inst

    async def set_state(self, instance_id: str, state: str) -> None:
        """state is "running" or "stopped" (the same call `vastai start/stop
        instance` makes)."""
        data = await self._request("PUT", f"/instances/{instance_id}/",
                                   f"instance {instance_id}", json={"state": state})
        if data.get("success") is False:
            raise VastError(str(data.get("msg") or data.get("error")
                                or "Vast refused the request"), "refused")

    async def credit(self) -> Optional[float]:
        data = await self._request("GET", "/users/current/", "the account",
                                   params={"owner": "me"})
        for key in ("credit", "balance"):
            value = data.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        return None


def _status(inst: dict[str, Any], key: str) -> str:
    return str(inst.get(key) or "").lower()


def stable_state(inst: dict[str, Any]) -> Optional[str]:
    """"running", "stopped" or "offline" once the instance has settled; None
    while it is on its way somewhere (loading, scheduling, stopping...)."""
    actual, intended = _status(inst, "actual_status"), _status(inst, "intended_status")
    if actual == "running":
        return None if intended == "stopped" else "running"
    if actual in ("exited", "stopped"):
        return None if intended == "running" else "stopped"
    if actual == "offline":
        return "offline"
    return None


def describe_state(inst: dict[str, Any]) -> str:
    actual, intended = _status(inst, "actual_status"), _status(inst, "intended_status")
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


_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]*$")


def ssh_endpoint(inst: dict[str, Any]) -> Optional[tuple[str, int, bool]]:
    """(host, port, direct) the way `vastai ssh-url` works it out: the
    direct port mapping when the instance has one, else Vast's SSH proxy."""
    ports = inst.get("ports")
    mapping = ports.get("22/tcp") if isinstance(ports, dict) else None
    try:
        if mapping:
            host, port, direct = inst["public_ipaddr"], int(mapping[0]["HostPort"]), True
        else:
            host, port, direct = inst["ssh_host"], int(inst["ssh_port"]), False
            if "jupyter" in str(inst.get("image_runtype") or ""):
                port += 1
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    host = str(host or "").strip()
    if not _HOST.match(host) or not 0 < port < 65536:
        return None
    return host, port, direct


def expects_direct_ssh(inst: dict[str, Any]) -> bool:
    return "direc" in str(inst.get("image_runtype") or "")


@dataclass
class Member:
    """One pool member as last read from Vast (or the reason it could not be)."""
    id: str
    inst: Optional[dict[str, Any]] = None
    error: Optional[VastError] = None
    label: str = ""

    @property
    def name(self) -> str:
        return f"{self.label} ({self.id})" if self.label else f"instance {self.id}"

    @property
    def missing(self) -> bool:
        return self.error is not None and self.error.kind == "notfound"

    @property
    def state(self) -> Optional[str]:
        return stable_state(self.inst) if self.inst is not None else None

    @property
    def actual(self) -> str:
        return _status(self.inst, "actual_status") if self.inst is not None else ""

    @property
    def intended(self) -> str:
        return _status(self.inst, "intended_status") if self.inst is not None else ""

    @property
    def rate(self) -> Optional[float]:
        value = self.inst.get("dph_total") if self.inst is not None else None
        return float(value) if isinstance(value, (int, float)) else None

    def describe(self) -> str:
        if self.inst is not None:
            return describe_state(self.inst)
        if self.missing:
            return "not found on this Vast account"
        return f"unknown ({self.error})"

    def note(self) -> str:
        """Vast's own status message, when it says something useful."""
        text = str(self.inst.get("status_msg") or "").strip() if self.inst is not None else ""
        return " ".join(text.split())[:160]


class Abort(Exception):
    """A /start that must stop here; the text is shown to the user."""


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


def fmt_rate(rate: Optional[float]) -> str:
    return f"${rate:.3f}/h" if rate is not None else "price unknown"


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
        self.labels: dict[str, str] = dict(self.state.get("labels") or {})
        # A /start or /stop still at work in the background. While one is,
        # the passive monitor stays silent: the operation reports for itself.
        self.op: Optional[asyncio.Task] = None
        self.op_kind = ""
        self.op_target: Optional[str] = None    # member a /start is working on
        self.op_by = ""                         # who sent the command behind self.op
        # The same for the heavy instance. It has its own slot because a
        # heavy /start and a pool /start may be in progress at the same time.
        self.hop: Optional[asyncio.Task] = None
        self.hop_kind = ""
        self.hop_by = ""
        self._control = asyncio.Lock()
        self._ignored_seen: dict[int, float] = {}
        self._poll_error_at = 0.0

    # ---- persisted state ---------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.cfg.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        if not isinstance(data.get("members"), dict):
            data["members"] = {}
        old = data.pop("announced", None)       # state file from before the pool
        if old and self.cfg.vast_id and self.cfg.vast_id not in data["members"]:
            data["members"][self.cfg.vast_id] = old
        return data

    def _save_state(self) -> None:
        self.state["labels"] = self.labels
        try:
            self.cfg.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cfg.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state), encoding="utf-8")
            os.replace(tmp, self.cfg.state_file)
        except OSError as exc:
            log.warning("could not save %s: %s", self.cfg.state_file, exc)

    @property
    def known(self) -> dict[str, str]:
        """Last announced state per member id."""
        return self.state.setdefault("members", {})

    # ---- the pool --------------------------------------------------------------

    def pool_ids(self) -> list[str]:
        """Member ids in failover order. VAST_POOL is read from .env on every
        use, so adding a member needs no restart. The active instance always
        counts as a member, even if it is missing from the list."""
        ids = parse_pool(load_values(self.cfg.env_file).get("VAST_POOL"))
        if self.cfg.vast_id and self.cfg.vast_id not in ids:
            ids.append(self.cfg.vast_id)
        # The heavy instance is not a pool member, even if it was typed into
        # VAST_POOL: the pool's rules (one at a time, failover) are not for it.
        return [i for i in ids if i != self.cfg.heavy_id]

    def name(self, member_id: str) -> str:
        label = self.labels.get(member_id, "")
        return f"{label} ({member_id})" if label else f"instance {member_id}"

    async def read_member(self, member_id: str) -> Member:
        try:
            inst = await self.vast.instance(member_id)
        except VastError as exc:
            return Member(member_id, error=exc, label=self.labels.get(member_id, ""))
        label = " ".join(str(inst.get("label") or "").split())[:40]
        if label:
            self.labels[member_id] = label
        else:
            self.labels.pop(member_id, None)
        return Member(member_id, inst=inst, label=label)

    async def snapshot(self, ids: Optional[list[str]] = None) -> list[Member]:
        return [await self.read_member(i) for i in (self.pool_ids() if ids is None else ids)]

    async def snapshot_strict(self, ids: list[str]) -> list[Member]:
        """A snapshot in which every member's state is known. A member that
        no longer exists counts as known (it cannot be running). Anything
        else unreadable aborts: starting a member while another one's state
        is unknown could end with two running."""
        members = await self.snapshot(ids)
        unclear = [m for m in members if m.inst is None and not m.missing]
        if unclear:
            await asyncio.sleep(self.cfg.wait_interval)
            again = {m.id: m for m in await self.snapshot([m.id for m in unclear])}
            members = [again.get(m.id, m) for m in members]
            unclear = [m for m in members if m.inst is None and not m.missing]
        if unclear:
            raise Abort("I cannot read the state of " + ", ".join(m.name for m in unclear)
                        + f" ({unclear[0].error}), and I will not start a member while "
                        "another one might be running. Nothing was started. Try /start again.")
        return members

    def activate(self, member: Member) -> tuple[bool, str]:
        """Make this member the active one: write its id and SSH address to
        .env (the tunnel picks them up within seconds). Returns (changed,
        problem)."""
        endpoint = ssh_endpoint(member.inst or {})
        if endpoint is None:
            return False, "Vast reports no SSH address for it"
        host, port, _ = endpoint
        try:
            changed = update_env_file(self.cfg.env_file, {
                "VAST_ID": member.id, "VAST_SSH_IP": host, "VAST_SSH_PORT": str(port)})
        except (OSError, ValueError) as exc:
            return False, f"could not update .env ({exc})"
        self.cfg.vast_id = member.id
        if changed:
            log.info("active member is now %s; tunnel address %s port %s", member.name, host, port)
        return changed, ""

    # ---- Telegram plumbing ---------------------------------------------------

    def build_application(self) -> Application:
        builder = (ApplicationBuilder().token(self.cfg.token)
                   .connect_timeout(15).read_timeout(30).write_timeout(30).pool_timeout(15))
        if self.cfg.telegram_api_base:
            builder = builder.base_url(self.cfg.telegram_api_base + "/bot")
        app = builder.build()

        if self.cfg.chat_ids:
            # Only fresh messages from an authorized chat reach a command.
            mine = (filters.Chat(chat_id=list(self.cfg.chat_ids))
                    & filters.UpdateType.MESSAGE)
            app.add_handler(CommandHandler("status", self.cmd_status, filters=mine, block=False))
            app.add_handler(CommandHandler("health", self.cmd_health, filters=mine, block=False))
            app.add_handler(CommandHandler("start", self.cmd_start, filters=mine))
            app.add_handler(CommandHandler("stop", self.cmd_stop, filters=mine))
            app.add_handler(CommandHandler("who", self.cmd_who, filters=mine, block=False))
            app.add_handler(CommandHandler("help", self.cmd_help, filters=mine))
        app.add_handler(MessageHandler(filters.ALL, self.on_other))
        app.add_error_handler(self.on_error)
        return app

    @property
    def shared(self) -> bool:
        """More than one chat is authorized."""
        return len(self.cfg.chat_ids) > 1

    async def send(self, text: str, to: Optional[int] = None,
                   skip: Optional[int] = None) -> bool:
        """Message every authorized chat, or only one of them (to=), or all
        but one (skip=). A chat that is not authorized is never messaged.
        Never raises. True if at least one chat got the message."""
        if self.app is None:
            return False
        targets = [c for c in self.cfg.chat_ids if (to is None or c == to) and c != skip]
        if not targets:
            return False
        text = redact(text)
        if len(text) > MAX_MESSAGE:
            text = text[:MAX_MESSAGE] + "\n[...]"
        results = await asyncio.gather(*(self._send_one(c, text) for c in targets))
        return any(results)

    async def _send_one(self, chat_id: int, text: str) -> bool:
        try:
            await self.app.bot.send_message(chat_id=chat_id, text=text)
            return True
        except (BadRequest, Forbidden) as exc:
            # Telegram refuses: typically a chat that never opened the bot.
            log.warning("could not send a Telegram message to chat %s: %s: %s. Has that chat "
                        "opened the bot and pressed Start?", chat_id, type(exc).__name__, exc)
            return False
        except Exception as exc:  # network trouble, other Telegram errors
            log.warning("could not send a Telegram message to chat %s: %s: %s",
                        chat_id, type(exc).__name__, exc)
            return False

    @staticmethod
    def who(update: Update) -> str:
        """Who sent this: "Name (chat id)", or "chat <id>" without a name."""
        chat, user = update.effective_chat, update.effective_user
        name = ""
        if user is not None:
            name = user.full_name or (f"@{user.username}" if user.username else "")
        name = " ".join(name.split())[:40]
        return f"{name} ({chat.id})" if name else f"chat {chat.id}"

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
        if chat.id in self.cfg.chat_ids:
            if update.message is not None:      # not an edit
                await self.send("I do not know that one. /help lists the commands.", to=chat.id)
            return
        # Not an authorized chat: never answer. Note the id once an hour per
        # chat; that is also how you find an id to put into TELEGRAM_CHAT_ID.
        now = time.monotonic()
        if now - self._ignored_seen.get(chat.id, -1e9) > 3600:
            if len(self._ignored_seen) > 1000:
                self._ignored_seen.clear()
            self._ignored_seen[chat.id] = now
            if not self.cfg.chat_ids:
                log.info("message from chat id %s ignored: TELEGRAM_CHAT_ID is not set. If that "
                         "is you, put TELEGRAM_CHAT_ID=%s in .env and restart the FoundryBot task.",
                         chat.id, chat.id)
            else:
                log.info("ignored a message from chat id %s (not in TELEGRAM_CHAT_ID). To let "
                         "that chat use the bot, add its id to the list in .env, separated by "
                         "a comma, and restart the FoundryBot task.", chat.id)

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

    async def server_states(self) -> dict[str, str]:
        """/health of each model server through the tunnel (no key needed)."""
        async def one(url: str) -> str:
            try:
                reply = await self.http.get(url, timeout=5.0)
            except httpx.HTTPError:
                return "no answer"
            if reply.status_code == 200:
                return "ok"
            if reply.status_code == 503:
                return "loading"
            return f"HTTP {reply.status_code}"
        roles = list(self.cfg.server_urls)
        results = await asyncio.gather(*(one(self.cfg.server_urls[r]) for r in roles))
        return dict(zip(roles, results))

    @staticmethod
    def servers_text(states: dict[str, str]) -> str:
        return ", ".join(f"{role} {state}" for role, state in states.items())

    # ---- commands ---------------------------------------------------------------

    async def _guarded(self, name: str, chat: int, work) -> None:
        """Run a command body; whatever goes wrong is logged and reported to
        the chat that sent the command, never raised into the polling loop."""
        try:
            await work()
        except VastError as exc:
            log.warning("/%s: %s", name, exc)
            await self.send(f"/{name} failed: {exc}", to=chat)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("/%s failed", name)
            await self.send(f"/{name} failed: {type(exc).__name__}. Details are in bot.log.",
                            to=chat)

    def _busy(self, kind: str = "") -> bool:
        return (self.op is not None and not self.op.done()
                and (not kind or self.op_kind == kind))

    def _cancel_op(self) -> None:
        if self.op is not None and not self.op.done():
            self.op.cancel()
        self.op, self.op_kind, self.op_target, self.op_by = None, "", None, ""

    def _begin_op(self, kind: str, coro, by: str = "") -> None:
        """Run a /start or /stop in the background. It belongs to the pool,
        not to one chat: everything it reports goes to every authorized chat."""
        self.op_kind, self.op_by = kind, by
        self.op = asyncio.create_task(self._run_op(kind, coro))

    async def _run_op(self, kind: str, coro, heavy: bool = False) -> None:
        name = f"{kind} heavy" if heavy else kind
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Abort as exc:
            log.warning("/%s stopped: %s", name, exc)
            await self.send(str(exc))
        except VastError as exc:
            log.warning("/%s: %s", name, exc)
            await self.send(f"/{name} failed: {exc}")
        except Exception as exc:
            log.exception("/%s failed", name)
            await self.send(f"/{name} failed: {type(exc).__name__}. Details are in bot.log.")
        finally:
            if self.op is asyncio.current_task():
                self.op, self.op_kind, self.op_target, self.op_by = None, "", None, ""
            if self.hop is asyncio.current_task():
                self.hop, self.hop_kind, self.hop_by = None, "", ""

    def _heavy_busy(self, kind: str = "") -> bool:
        return (self.hop is not None and not self.hop.done()
                and (not kind or self.hop_kind == kind))

    def _heavy_cancel(self) -> None:
        if self.hop is not None and not self.hop.done():
            self.hop.cancel()
        self.hop, self.hop_kind, self.hop_by = None, "", ""

    def _heavy_begin(self, kind: str, coro, by: str = "") -> None:
        self.hop_kind, self.hop_by = kind, by
        self.hop = asyncio.create_task(self._run_op(kind, coro, heavy=True))

    @staticmethod
    def _tier(context: ContextTypes.DEFAULT_TYPE) -> str:
        """What a command was aimed at: "" (the pool), "heavy", or "?" for
        anything else typed after the command."""
        args = [a.lower() for a in (getattr(context, "args", None) or [])]
        if not args:
            return ""
        return "heavy" if args == ["heavy"] else "?"

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.send(HELP_TEXT, to=update.effective_chat.id)

    async def cmd_who(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat.id

        async def work() -> None:
            ids = list(self.cfg.chat_ids)
            looked_up = await asyncio.gather(*(self.chat_name(i) for i in ids))
            lines = [f"Authorized chats ({len(ids)}):"]
            unknown = False
            for chat_id, (name, known) in zip(ids, looked_up):
                row = f"- {chat_id}"
                if name:
                    row += f" {name}"
                if chat_id == chat:
                    row += " (this chat)"
                if known is False:
                    row += " - has not opened me yet"
                    unknown = True
                lines.append(row)
            lines.append("Only these chats can use me; every other chat is ignored. The list "
                         "is TELEGRAM_CHAT_ID in .env (restart the FoundryBot task after "
                         "changing it).")
            if unknown:
                lines.append("A chat that has not opened me yet gets no messages: Telegram "
                             "only lets me write to a chat after it has sent me something "
                             "(open the bot and press Start, or send /who).")
            await self.send("\n".join(lines), to=chat)
        await self._guarded("who", chat, work)

    async def chat_name(self, chat_id: int) -> tuple[str, Optional[bool]]:
        """(name, known) of an authorized chat, asked from Telegram. known is
        False when Telegram does not know the chat for this bot (it never
        wrote to the bot), None when the question could not be answered."""
        try:
            info = await self.app.bot.get_chat(chat_id)
        except Forbidden:               # blocked, or removed from the group
            return "", False
        except BadRequest as exc:
            if "not found" in str(exc).lower():
                return "", False
            log.info("/who: could not look up chat %s: %s", chat_id, exc)
            return "", None
        except Exception as exc:        # network trouble: say nothing either way
            log.info("/who: could not look up chat %s: %s", chat_id, type(exc).__name__)
            return "", None
        name = info.title or info.full_name or ""
        if info.username:
            name = f"{name} @{info.username}".strip()
        return " ".join(name.split())[:60], True

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat.id

        async def work() -> None:
            ids = self.pool_ids()
            lines = []
            active_running = False
            if not ids:
                lines.append("Pool: empty (set VAST_POOL or VAST_ID in .env)")
            else:
                members = await self.snapshot(ids)
                active = self.cfg.vast_id
                head = f"Pool: {len(members)} member" + ("" if len(members) == 1 else "s")
                head += f", active: {self.name(active)}" if active else ", no active member yet"
                lines.append(head)
                for m in members:
                    mark = "* " if m.id == active else "- "
                    row = f"{mark}{m.name}: {m.describe()}"
                    if m.inst is not None:
                        row += f", {fmt_rate(m.rate)}"
                        if m.state != "running" and m.note() and m.intended == "running":
                            row += f" [{m.note()}]"
                    lines.append(row)
                    if m.id == active and m.state == "running":
                        active_running = True
                running = [m for m in members if m.state == "running"]
                if len(running) > 1:
                    lines.append("WARNING: " + str(len(running)) + " members are running at once.")
                elif running and not active_running:
                    lines.append(f"Note: {running[0].name} is running but is not the active "
                                 "member. /start makes it the active one.")
                if self._busy():
                    lines.append(f"A /{self.op_kind} is still in progress"
                                 + (f" (from {self.op_by})." if self.shared and self.op_by
                                    else "."))
            ok, detail = await self.check_proxy()
            lines.append(("Stack: reachable (" if ok else "Stack: NOT reachable (") + detail + ")")
            if active_running:
                lines.append("Model servers: " + self.servers_text(await self.server_states()))
            lines.extend(await self._heavy_status_lines())
            await self.send("\n".join(lines), to=chat)
        await self._guarded("status", chat, work)

    # ---- /start: failover across the pool ------------------------------------------

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat, who = update.effective_chat.id, self.who(update)
        tier = self._tier(context)
        if tier == "heavy":
            await self._cmd_start_heavy(chat, who)
            return
        if tier:
            # Never guess: a typo must not start a paid instance.
            await self.send("I only know /start (the pool) and /start heavy. Nothing was started.",
                            to=chat)
            return

        async def work() -> None:
            # One /start at a time, whichever chat it comes from: the pool is
            # shared. The lock makes "is one in progress?" and "begin one" a
            # single step.
            async with self._control:
                if self._busy("start"):
                    log.info("/start from %s: one is already in progress (from %s)",
                             who, self.op_by or "unknown")
                    await self.send(
                        "Start already in progress, started by "
                        + (self.op_by or "an earlier /start")
                        + ". I will message you when the stack is up.", to=chat)
                    return
                ids = self.pool_ids()
                if not ids:
                    await self.send("/start failed: the pool is empty (set VAST_POOL or "
                                    "VAST_ID in .env).", to=chat)
                    return
                if not self.cfg.vast_api_key:
                    await self.send("/start failed: VAST_API_KEY is not set in .env.", to=chat)
                    return
                self._cancel_op()
                log.info("/start from %s: pool %s", who, ", ".join(ids))

                async def sequence() -> None:
                    await self.send(f"{who} sent /start.", skip=chat)   # the other chats
                    await self._start_sequence(ids)
                self._begin_op("start", sequence(), who)
        await self._guarded("start", chat, work)

    async def _start_sequence(self, ids: list[str]) -> None:
        began = time.monotonic()
        tried: list[str] = []           # in the order we tried them
        errors: dict[str, str] = {}
        announced_first = False

        while True:
            members = await self.snapshot_strict(ids)
            for m in members:
                if m.missing:
                    errors.setdefault(m.id, "not found on this Vast account")

            running = [m for m in members if m.state == "running"]
            if running:
                if len(running) > 1:
                    await self.send("WARNING: " + " and ".join(m.name for m in running)
                                    + f" are running at once. I am using {running[0].name}; "
                                    "stop the other one in the Vast console.")
                await self._go_live(running[0], began, already=running[0].id not in tried)
                return

            # A member that is still shutting down must be down before anything starts.
            for m in members:
                if m.actual == "running" and m.intended == "stopped":
                    await self._ensure_stopped(m.id, send_stop=False)

            pending = [m for m in members if m.intended == "running"]
            if pending:
                # Someone (an earlier /start, the console) already asked for a
                # start. Wait for that one instead of starting a second member.
                target = pending[0]
                for extra in pending[1:]:
                    await self._ensure_stopped(extra.id)
                if target.id in tried:
                    raise Abort(f"{target.name} still shows a pending start that I cancelled. "
                                "I am not starting anything else. Check the Vast console.")
                await self.send(f"{target.name} is already starting; waiting for it.")
            else:
                candidates = [m for m in members if m.inst is not None and m.id not in tried]
                if not candidates:
                    break
                target = candidates[0]
                if not announced_first:
                    await self.send(f"Starting {target.name}. I will message you when the stack is up.")
                else:
                    await self.send(f"Trying {target.name} next.")
                announced_first = True
                # From here on a /stop must also stop this member, whatever
                # happens to the request below.
                self.op_target = target.id
                try:
                    await self.vast.set_state(target.id, "running")
                except VastError as exc:
                    tried.append(target.id)
                    errors[target.id] = f"start request failed: {exc}"
                    log.warning("/start: %s: %s", target.name, errors[target.id])
                    await self.send(f"{target.name} did not start: {exc}")
                    await self._ensure_stopped(target.id)
                    self.op_target = None
                    continue
            announced_first = True
            tried.append(target.id)
            self.op_target = target.id
            log.info("/start: waiting for %s to run", target.name)

            started, why = await self._wait_running(target.id)
            if started is not None:
                await self._go_live(started, began, already=False)
                return
            errors[target.id] = why
            log.warning("/start: %s: %s", target.name, why)
            await self.send(f"{target.name} did not start: {why}")
            # Cancel the pending start and make sure of it before moving on;
            # otherwise it could come up later, next to the member that did start.
            await self._ensure_stopped(target.id)
            self.op_target = None

        lines = ["No pool member could be started:"]
        final = {m.id: m for m in await self.snapshot(ids)}
        for member_id in ids:
            m = final[member_id]
            lines.append(f"- {m.name}: {m.describe()} - "
                         + errors.get(member_id, "not tried"))
        lines.append("Nothing is running, so nothing is billed for compute. "
                     "Try /start again later, or add a member (docs/pool.md).")
        await self.send("\n".join(lines))

    async def _wait_running(self, member_id: str,
                            timeout: Optional[float] = None) -> tuple[Optional[Member], str]:
        """Poll one member until Vast reports it running. Returns (member, "")
        or (None, why it did not get there)."""
        timeout = self.cfg.start_timeout if timeout is None else timeout
        began = time.monotonic()
        last: Optional[Member] = None
        reverted = 0
        while time.monotonic() - began < timeout:
            await asyncio.sleep(self.cfg.wait_interval)
            m = await self.read_member(member_id)
            if m.inst is None:
                if m.missing:
                    return None, "it no longer exists on this Vast account"
                log.warning("waiting for %s: %s", m.name, m.error)
                continue
            last = m
            if m.state == "running":
                return m, ""
            # Someone (the console) asked for the opposite.
            reverted = reverted + 1 if m.intended == "stopped" else 0
            if reverted >= 2:
                return None, "the start was cancelled from somewhere else"
        why = f"not running after {fmt_duration(timeout)}"
        if last is not None:
            why += f" (state: {last.describe()}"
            why += f"; Vast says: {last.note()})" if last.note() else ")"
            why += ". Its GPU is probably rented to someone else"
        else:
            why += " (no answer from Vast)"
        return None, why

    async def _ensure_stopped(self, member_id: str, send_stop: bool = True,
                              heavy: bool = False) -> None:
        """Cancel a start / stop a member and do not return until Vast
        confirms it. Raises Abort if that cannot be confirmed: the caller
        must then not start another member."""
        name = self.name(member_id)
        problem = ""
        if send_stop:
            try:
                await self.vast.set_state(member_id, "stopped")
            except VastError as exc:
                if exc.kind == "notfound":
                    return
                problem = str(exc)
        began = time.monotonic()
        while time.monotonic() - began < self.cfg.stop_timeout:
            m = await self.read_member(member_id)
            if m.missing:
                return
            if m.inst is not None:
                if m.intended == "stopped" and m.actual != "running":
                    return
                if send_stop and m.intended != "stopped":
                    try:                                    # the first request did not take
                        await self.vast.set_state(member_id, "stopped")
                    except VastError as exc:
                        problem = str(exc)
            else:
                problem = str(m.error)
            await asyncio.sleep(self.cfg.wait_interval)
        if heavy:
            raise Abort(f"Heavy: I could not confirm that {name} is stopped"
                        + (f" ({problem})" if problem else "")
                        + ". It may still come up and bill. Check the Vast console; "
                        "/stop heavy asks it to stop again.")
        raise Abort(f"I could not confirm that {name} is stopped"
                    + (f" ({problem})" if problem else "")
                    + ", and I will not start a second member while one may be running. "
                    "Check the Vast console; /stop asks it to stop again.")

    async def _go_live(self, member: Member, began: float, already: bool) -> None:
        """A member is running: point the tunnel at it and wait until the
        model servers answer."""
        self.op_target = member.id
        self.known[member.id] = "running"
        self._save_state()

        # The direct SSH port appears a moment after "running".
        waited = time.monotonic()
        while (expects_direct_ssh(member.inst or {})
               and not (ssh_endpoint(member.inst or {}) or (None, 0, False))[2]
               and time.monotonic() - waited < self.cfg.endpoint_wait):
            await asyncio.sleep(self.cfg.wait_interval)
            fresh = await self.read_member(member.id)
            if fresh.inst is not None:
                member = fresh
        changed, problem = self.activate(member)
        if problem:
            await self.send(
                f"{member.name} is running, but I cannot point the tunnel at it: {problem}. "
                "It keeps running and billing. Send /start again in a minute to retry, "
                "or /stop to stop it.")
            return

        took = fmt_duration(time.monotonic() - began)
        states = await self.server_states()
        if all(s == "ok" for s in states.values()):
            lead = "is already running and live" if already else f"is live ({took} after /start)"
            await self.send(f"{member.name} {lead}: {self.servers_text(states)}. "
                            f"It costs {fmt_rate(member.rate)} until it stops.")
            return
        if already:
            await self.send(f"{member.name} is already running"
                            + (" and is now the active member" if changed else "")
                            + ". Waiting for the tunnel and the model servers.")
        else:
            await self.send(f"{member.name} is running (took {took}) and is the active member"
                            + ". Waiting for the tunnel and the model servers.")

        waited = time.monotonic()
        checked = time.monotonic()
        gone = 0
        while time.monotonic() - waited < self.cfg.servers_timeout:
            await asyncio.sleep(self.cfg.wait_interval)
            states = await self.server_states()
            if all(s == "ok" for s in states.values()):
                total = fmt_duration(time.monotonic() - began)
                await self.send(f"{member.name} is live ({total} after /start): "
                                f"{self.servers_text(states)}. "
                                f"It costs {fmt_rate(member.rate)} until it stops.")
                return
            if time.monotonic() - checked >= 3 * self.cfg.wait_interval:
                checked = time.monotonic()
                fresh = await self.read_member(member.id)
                if fresh.inst is not None:
                    gone = gone + 1 if fresh.state != "running" else 0
                    if gone >= 2:
                        self.known[member.id] = fresh.state or "stopped"
                        self._save_state()
                        await self.send(f"{member.name} stopped again while the servers were "
                                        f"loading (now: {fresh.describe()}). Send /start to retry.")
                        return
        await self.send(
            f"{member.name} is running, but the model servers do not all answer after "
            f"{fmt_duration(self.cfg.servers_timeout)}: {self.servers_text(states)}. "
            "It keeps running and billing. /health shows the pod's own view; /stop stops it.")

    # ---- /stop -------------------------------------------------------------------------

    async def cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat, who = update.effective_chat.id, self.who(update)
        tier = self._tier(context)
        if tier == "heavy":
            await self._cmd_stop_heavy(chat, who)
            return
        if tier:
            await self.send("I only know /stop (the active pool member) and /stop heavy. "
                            "Nothing was stopped.", to=chat)
            return

        async def work() -> None:
            async with self._control:
                # Also stop whatever an interrupted /start was in the middle of.
                targets = [t for t in (self.cfg.vast_id, self.op_target) if t]
                targets = list(dict.fromkeys(targets))
                # /stop wins over a /start in progress, whoever sent that one.
                # The other chats are told, whatever happens below.
                for_others = f"{who} sent /stop."
                cancelled = self._busy("start")
                if cancelled:
                    for_others += f" The /start from {self.op_by or 'earlier'} was cancelled."
                    log.info("/stop from %s cancels the /start from %s", who, self.op_by)
                self._cancel_op()
                told = False
                try:
                    if not targets:
                        await self.send("/stop: there is no active member yet. "
                                        "/status shows the pool.", to=chat)
                        return
                    to_wait: list[str] = []
                    for member_id in targets:
                        m = await self.read_member(member_id)
                        if m.missing or (m.state == "stopped"):
                            continue    # cannot read the state otherwise: still send the stop
                        await self.vast.set_state(member_id, "stopped")
                        log.info("/stop from %s: stop requested for %s", who, self.name(member_id))
                        to_wait.append(member_id)
                    if not to_wait:
                        await self.send(f"{self.name(targets[0])} is already stopped."
                                        + await self._others_running_text(targets), to=chat)
                        return
                    self._begin_op("stop", self._stop_sequence(to_wait), who)
                    text = ("Stop requested for " + " and ".join(self.name(t) for t in to_wait)
                            + ". I will confirm when it has stopped.")
                    told = True
                    await asyncio.gather(self.send(text, to=chat),
                                         self.send(f"{for_others} {text}", skip=chat))
                finally:
                    if cancelled and not told:
                        await self.send(for_others, skip=chat)
        await self._guarded("stop", chat, work)

    async def _stop_sequence(self, targets: list[str]) -> None:
        began = time.monotonic()
        left = list(targets)
        last = "no answer from Vast"
        while left and time.monotonic() - began < self.cfg.stop_timeout:
            await asyncio.sleep(self.cfg.wait_interval)
            for member_id in list(left):
                m = await self.read_member(member_id)
                if m.inst is None and not m.missing:
                    continue
                last = m.describe()
                if m.missing or m.state == "stopped":
                    left.remove(member_id)
                    if not m.missing:
                        self.known[member_id] = "stopped"
        self._save_state()
        names = " and ".join(self.name(t) for t in targets)
        if left:
            await self.send(
                f"{' and '.join(self.name(t) for t in left)} has not confirmed the stop after "
                f"{fmt_duration(self.cfg.stop_timeout)} (now: {last}). Check the Vast console; "
                "treat it as still running.")
            return
        took = fmt_duration(time.monotonic() - began)
        await self.send(f"{names} has stopped (took {took}). Its disk is still billed until "
                        "the instance is destroyed." + await self._others_running_text(targets))

    async def _others_running_text(self, stopped: list[str]) -> str:
        """After a stop: is the pool down, or is something else still up?"""
        others = [i for i in self.pool_ids() if i not in stopped]
        members = await self.snapshot(others) if others else []
        running = [m for m in members if m.state == "running"]
        if running:
            for m in members:
                if m.state:
                    self.known[m.id] = m.state
            return (" Still running: " + ", ".join(m.name for m in running)
                    + ". /stop only stops the active member; /start makes a running "
                    "member the active one." + await self._heavy_running_note())
        if all(m.inst is not None or m.missing for m in members):
            self.state["running_count"] = 0
            return " No pool member is running now." + await self._heavy_running_note()
        return await self._heavy_running_note()

    # ---- the heavy tier -------------------------------------------------------------------
    # One more instance (HEAVY_ID) with one model server, reached through
    # its own tunnel. It is not part of the pool and may run next to a pool
    # member; the only rule is that heavy itself is never started twice.

    def heavy_ssh_settings(self) -> dict[str, str]:
        v = load_values(self.cfg.env_file)
        return {
            "host": v.get("HEAVY_SSH_HOST", ""),
            "port": v.get("HEAVY_SSH_PORT", ""),
            "user": v.get("HEAVY_SSH_USER", "") or "root",
            "key": (v.get("HEAVY_SSH_KEY", "") or v.get("VAST_SSH_KEY", "")
                    or str(self.cfg.root / "keys" / "vast_key")),
        }

    def activate_heavy(self, member: Member) -> tuple[bool, str]:
        """Write the heavy instance's SSH address to .env (the heavy tunnel
        picks it up within seconds). Returns (changed, problem)."""
        endpoint = ssh_endpoint(member.inst or {})
        if endpoint is None:
            return False, "Vast reports no SSH address for it"
        host, port, _ = endpoint
        try:
            changed = update_env_file(self.cfg.env_file, {
                "HEAVY_SSH_HOST": host, "HEAVY_SSH_PORT": str(port)})
        except (OSError, ValueError) as exc:
            return False, f"could not update .env ({exc})"
        if changed:
            log.info("heavy tunnel address is now %s port %s", host, port)
        return changed, ""

    async def heavy_server_state(self) -> str:
        """The heavy model server, asked through the tunnel: "ok", "loading",
        "no answer" or "HTTP <code>"."""
        try:
            reply = await self.http.get(self.cfg.heavy_url + "/health", timeout=5.0)
        except httpx.HTTPError:
            return "no answer"
        if reply.status_code == 200:
            return "ok"
        if reply.status_code == 503:
            return "loading"
        if reply.status_code == 404:
            # A server without /health: listing its models proves it answers.
            headers = ({"Authorization": f"Bearer {self.cfg.heavy_key}"}
                       if self.cfg.heavy_key else {})
            try:
                reply = await self.http.get(self.cfg.heavy_url + "/v1/models",
                                            timeout=5.0, headers=headers)
            except httpx.HTTPError:
                return "no answer"
            if reply.status_code == 200:
                return "ok"
        return f"HTTP {reply.status_code}"

    async def heavy_watchdog(self) -> tuple[Optional[bool], str]:
        """Ask the heavy instance whether its idle watchdog is running.
        (True, its status line), (False, why not) or (None, why unknown)."""
        ssh = self.heavy_ssh_settings()
        program = find_ssh(self.cfg.ssh_bin)
        if not ssh["host"] or not ssh["port"] or not program:
            return None, "no SSH address or no ssh program"
        args = self.ssh_args(program, ssh, self.cfg.heavy_watchdog_command)
        code, out, err = await asyncio.to_thread(run_command, args, self.cfg.ssh_timeout)
        line = next((l.strip() for l in out.splitlines() if l.startswith("watchdog:")), "")
        if code == 0 and line.startswith("watchdog: running"):
            return True, line
        if line:
            return False, line
        if code in (126, 127) or "No such file" in out + err:
            return False, "the watchdog is not installed on it"
        problem = (err.strip().splitlines() or out.strip().splitlines() or ["no output"])[-1]
        return None, problem[:200]

    @staticmethod
    def heavy_watchdog_text(running: Optional[bool], detail: str) -> str:
        if running:
            return "Idle " + detail + "."
        if running is False:
            return ("WARNING: no idle watchdog is running on it (" + detail + "). It will NOT "
                    "stop itself. Send /stop heavy when you are done, and install the "
                    "watchdog (heavy/README.md).")
        return ("I could not check its idle watchdog (" + detail + "). /health heavy "
                "tries again.")

    async def _heavy_status_lines(self) -> list[str]:
        if not self.cfg.heavy_id:
            return []
        m = await self.read_member(self.cfg.heavy_id)
        row = f"Heavy: {m.name}: {m.describe()}"
        if m.inst is not None:
            row += f", {fmt_rate(m.rate)}"
            if m.state != "running" and m.note() and m.intended == "running":
                row += f" [{m.note()}]"
        lines = [row]
        if m.state == "running":
            lines.append("Heavy server: " + await self.heavy_server_state())
        if self._heavy_busy():
            lines.append(f"A /{self.hop_kind} heavy is still in progress"
                         + (f" (from {self.hop_by})." if self.shared and self.hop_by else "."))
        return lines

    async def _heavy_running_note(self) -> str:
        """For the answer to a pool /stop: do not let it read as "everything
        is off" while the heavy instance is still up."""
        if not self.cfg.heavy_id:
            return ""
        m = await self.read_member(self.cfg.heavy_id)
        if m.inst is not None and (m.state == "running" or m.intended == "running"):
            return f" The heavy instance ({m.name}) is still up; /stop heavy stops it."
        return ""

    async def _cmd_start_heavy(self, chat: int, who: str) -> None:
        async def work() -> None:
            async with self._control:
                if not self.cfg.heavy_id:
                    await self.send("/start heavy: no heavy instance is set up (HEAVY_ID in .env).",
                                    to=chat)
                    return
                # One /start heavy at a time, whichever chat it comes from.
                if self._heavy_busy("start"):
                    await self.send(
                        "Start of heavy already in progress, started by "
                        + (self.hop_by or "an earlier /start heavy")
                        + ". I will message you when it is up.", to=chat)
                    return
                if not self.cfg.vast_api_key:
                    await self.send("/start heavy failed: VAST_API_KEY is not set in .env.", to=chat)
                    return
                self._heavy_cancel()
                log.info("/start heavy from %s: instance %s", who, self.cfg.heavy_id)

                async def sequence() -> None:
                    await self.send(f"{who} sent /start heavy.", skip=chat)
                    await self._heavy_start_sequence()
                self._heavy_begin("start", sequence(), who)
        await self._guarded("start heavy", chat, work)

    async def _heavy_start_sequence(self) -> None:
        began = time.monotonic()
        heavy_id = self.cfg.heavy_id
        m = await self.read_member(heavy_id)
        if m.inst is None and not m.missing:
            await asyncio.sleep(self.cfg.wait_interval)
            m = await self.read_member(heavy_id)
        if m.missing:
            raise Abort(f"Heavy: instance {heavy_id} was not found on this Vast account. "
                        "Check HEAVY_ID in .env.")
        if m.inst is None:
            # Starting blind could be a second start of the same instance.
            raise Abort(f"Heavy: I cannot read the state of {m.name} ({m.error}). "
                        "Nothing was started. Try /start heavy again.")
        if m.state == "running":
            await self._heavy_go_live(m, began, already=True)
            return
        if m.actual == "running" and m.intended == "stopped":
            # Still shutting down: let that finish, then start it cleanly.
            await self._ensure_stopped(heavy_id, send_stop=False, heavy=True)
            m = await self.read_member(heavy_id)

        if m.inst is not None and m.intended == "running":
            # Someone (an earlier /start heavy, the console) already asked.
            await self.send(f"Heavy: {m.name} is already starting; waiting for it.")
        else:
            await self.send(f"Heavy: starting {m.name}. I will message you when the model "
                            "server answers.")
            try:
                await self.vast.set_state(heavy_id, "running")
            except VastError as exc:
                log.warning("/start heavy: start request failed: %s", exc)
                await self.send(f"Heavy: {m.name} did not start: {exc}")
                await self._ensure_stopped(heavy_id, heavy=True)
                await self.send("Heavy: nothing is running, so nothing is billed for compute. "
                                "Try /start heavy again later.")
                return
        log.info("/start heavy: waiting for %s to run", m.name)
        started, why = await self._wait_running(heavy_id, self.cfg.heavy_start_timeout)
        if started is None:
            log.warning("/start heavy: %s: %s", m.name, why)
            await self.send(f"Heavy: {m.name} did not start: {why}")
            # Cancel the pending start, so it does not come up later with
            # nobody waiting for it.
            await self._ensure_stopped(heavy_id, heavy=True)
            await self.send("Heavy: the start was cancelled. Nothing is running, so nothing "
                            "is billed for compute. Try /start heavy again later.")
            return
        await self._heavy_go_live(started, began, already=False)

    async def _heavy_go_live(self, member: Member, began: float, already: bool) -> None:
        """The heavy instance is running: point its tunnel at it, wait for the
        model server, and check that its idle watchdog is there."""
        self.known[member.id] = "running"
        self._save_state()

        waited = time.monotonic()
        while (expects_direct_ssh(member.inst or {})
               and not (ssh_endpoint(member.inst or {}) or (None, 0, False))[2]
               and time.monotonic() - waited < self.cfg.endpoint_wait):
            await asyncio.sleep(self.cfg.wait_interval)
            fresh = await self.read_member(member.id)
            if fresh.inst is not None:
                member = fresh
        _, problem = self.activate_heavy(member)
        if problem:
            await self.send(
                f"Heavy: {member.name} is running, but I cannot point the tunnel at it: "
                f"{problem}. It keeps running and billing. Send /start heavy again in a "
                "minute to retry, or /stop heavy to stop it.")
            return

        async def live(lead: str) -> None:
            running, detail = await self.heavy_watchdog()
            if running is not True:
                log.warning("heavy watchdog check: %s", detail)
            await self.send(f"Heavy: {member.name} {lead}: model server ok. "
                            f"It costs {fmt_rate(member.rate)} until it stops. "
                            + self.heavy_watchdog_text(running, detail))

        state = await self.heavy_server_state()
        if state == "ok":
            took = fmt_duration(time.monotonic() - began)
            await live("is already running and live" if already
                       else f"is live ({took} after /start heavy)")
            return
        if already:
            await self.send(f"Heavy: {member.name} is already running. Waiting for the tunnel "
                            "and the model server.")
        else:
            await self.send(f"Heavy: {member.name} is running (took "
                            f"{fmt_duration(time.monotonic() - began)}). Waiting for the "
                            "tunnel and the model server.")

        waited = time.monotonic()
        checked = time.monotonic()
        gone = 0
        while time.monotonic() - waited < self.cfg.heavy_boot_timeout:
            await asyncio.sleep(self.cfg.wait_interval)
            state = await self.heavy_server_state()
            if state == "ok":
                await live(f"is live ({fmt_duration(time.monotonic() - began)} after /start heavy)")
                return
            if time.monotonic() - checked >= 3 * self.cfg.wait_interval:
                checked = time.monotonic()
                fresh = await self.read_member(member.id)
                if fresh.inst is not None:
                    gone = gone + 1 if fresh.state != "running" else 0
                    if gone >= 2:
                        self.known[member.id] = fresh.state or "stopped"
                        self._save_state()
                        await self.send(f"Heavy: {member.name} stopped again while the model "
                                        f"was loading (now: {fresh.describe()}). Send "
                                        "/start heavy to retry.")
                        return
        running, detail = await self.heavy_watchdog()
        await self.send(
            f"Heavy: {member.name} is running, but the model server does not answer after "
            f"{fmt_duration(self.cfg.heavy_boot_timeout)} (last: {state}). It keeps running "
            "and billing. /health heavy shows more; /stop heavy stops it. "
            + self.heavy_watchdog_text(running, detail))

    async def _cmd_stop_heavy(self, chat: int, who: str) -> None:
        async def work() -> None:
            async with self._control:
                if not self.cfg.heavy_id:
                    await self.send("/stop heavy: no heavy instance is set up (HEAVY_ID in .env).",
                                    to=chat)
                    return
                heavy_id = self.cfg.heavy_id
                for_others = f"{who} sent /stop heavy."
                cancelled = self._heavy_busy("start")
                if cancelled:
                    for_others += (f" The /start heavy from {self.hop_by or 'earlier'} "
                                   "was cancelled.")
                    log.info("/stop heavy from %s cancels the /start heavy from %s",
                             who, self.hop_by)
                self._heavy_cancel()
                told = False
                try:
                    m = await self.read_member(heavy_id)
                    if m.missing:
                        await self.send(f"Heavy: instance {heavy_id} was not found on this "
                                        "Vast account. Check HEAVY_ID in .env.", to=chat)
                        return
                    if m.state == "stopped":
                        await self.send(f"Heavy: {m.name} is already stopped.", to=chat)
                        return
                    # State unreadable or anything else: still send the stop.
                    await self.vast.set_state(heavy_id, "stopped")
                    log.info("/stop heavy from %s: stop requested for %s", who, self.name(heavy_id))
                    self._heavy_begin("stop", self._heavy_stop_sequence(), who)
                    text = (f"Heavy: stop requested for {self.name(heavy_id)}. I will confirm "
                            "when it has stopped.")
                    told = True
                    await asyncio.gather(self.send(text, to=chat),
                                         self.send(f"{for_others} {text}", skip=chat))
                finally:
                    if cancelled and not told:
                        await self.send(for_others, skip=chat)
        await self._guarded("stop heavy", chat, work)

    async def _heavy_stop_sequence(self) -> None:
        began = time.monotonic()
        heavy_id = self.cfg.heavy_id
        last = "no answer from Vast"
        while time.monotonic() - began < self.cfg.stop_timeout:
            await asyncio.sleep(self.cfg.wait_interval)
            m = await self.read_member(heavy_id)
            if m.inst is None and not m.missing:
                continue
            last = m.describe()
            if m.missing or m.state == "stopped":
                if not m.missing:
                    self.known[heavy_id] = "stopped"
                self._save_state()
                await self.send(f"Heavy: {self.name(heavy_id)} has stopped (took "
                                f"{fmt_duration(time.monotonic() - began)}). Its disk is "
                                "still billed until the instance is destroyed.")
                return
        await self.send(
            f"Heavy: {self.name(heavy_id)} has not confirmed the stop after "
            f"{fmt_duration(self.cfg.stop_timeout)} (now: {last}). Check the Vast console; "
            "treat it as still running.")

    async def _cmd_health_heavy(self, chat: int) -> None:
        async def work() -> None:
            if not self.cfg.heavy_id:
                await self.send("/health heavy: no heavy instance is set up (HEAVY_ID in .env).",
                                to=chat)
                return
            m = await self.read_member(self.cfg.heavy_id)
            if m.inst is not None and m.state != "running":
                await self.send(f"Heavy: {m.name} is {m.describe()}, so there is nothing to "
                                "check. /start heavy brings it up.", to=chat)
                return
            if m.inst is None:
                log.warning("/health heavy: could not read the instance state (%s)", m.error)
            state = await self.heavy_server_state()
            running, detail = await self.heavy_watchdog()
            lines = [f"Heavy: {m.name}",
                     f"model server: {state} (through the tunnel, {self.cfg.heavy_url})"]
            if running:
                lines.append(detail)
            else:
                lines.append(self.heavy_watchdog_text(running, detail))
            await self.send("\n".join(lines), to=chat)
        await self._guarded("health heavy", chat, work)

    async def heavy_tick(self) -> None:
        """Passive monitoring of the heavy instance: announce when it starts
        or stops by itself, and keep its running time for the daily line."""
        heavy_id = self.cfg.heavy_id
        if not heavy_id or not self.cfg.vast_api_key:
            return
        m = await self.read_member(heavy_id)
        if m.inst is None:
            if not m.missing or self.known.get(heavy_id) != "missing":
                log.warning("monitor: heavy %s: %s", m.name, m.error)
            if m.missing:
                self.known[heavy_id] = "missing"
            return
        now = time.time()
        last_at = self.state.get("heavy_seen_at")
        if self.state.get("heavy_seen_running") and isinstance(last_at, (int, float)):
            elapsed = now - last_at
            if 0 < elapsed <= 3 * self.cfg.poll_interval + 5:   # skip gaps while the bot was down
                self.state["heavy_run_seconds"] = self.state.get("heavy_run_seconds", 0.0) + elapsed
                rate = self.state.get("heavy_rate")
                if isinstance(rate, (int, float)):
                    self.state["heavy_run_cost"] = (self.state.get("heavy_run_cost", 0.0)
                                                    + elapsed / 3600.0 * rate)
        self.state["heavy_seen_at"] = now
        self.state["heavy_seen_running"] = m.state == "running"
        if m.state == "running" and m.rate is not None:
            self.state["heavy_rate"] = m.rate

        state, previous = m.state, self.known.get(heavy_id)
        if self._heavy_busy() or not state or state == previous:
            self._save_state()          # a /start heavy or /stop heavy reports for itself
            return
        if previous in (None, "missing"):
            log.info("monitor: heavy %s is %s", m.name, state)      # first look: not a change
            self.known[heavy_id] = state
            self._save_state()
            return
        log.info("monitor: heavy %s changed %s -> %s", m.name, previous, state)
        lines = ["Heavy: " + self._change_text(m, previous, state)]
        if state == "running":
            # It came up outside the bot (console): point the tunnel at it.
            changed, problem = self.activate_heavy(m)
            if problem:
                lines.append(f"I could not point the heavy tunnel at it: {problem}.")
            elif changed:
                lines.append("The heavy tunnel now points at it.")
        if await self.send("\n".join(lines)):
            self.known[heavy_id] = state        # else: try again next round
        self._save_state()

    # ---- /health ---------------------------------------------------------------------------

    def ssh_settings(self) -> dict[str, str]:
        # Read again on every use: the address changes when the active member
        # changes, and tunnel.ps1 picks up .env edits the same way.
        v = load_values(self.cfg.env_file)
        return {
            "host": v.get("VAST_SSH_IP", ""),
            "port": v.get("VAST_SSH_PORT", ""),
            "user": v.get("VAST_SSH_USER", "") or "root",
            "key": v.get("VAST_SSH_KEY", "") or str(self.cfg.root / "keys" / "vast_key"),
        }

    def ssh_args(self, program: str, ssh: dict[str, str], command: str) -> list[str]:
        """An ssh command line that cannot prompt (the bot has no console)."""
        return [
            program,
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={self.cfg.root / 'keys' / 'known_hosts'}",
            "-i", ssh["key"], "-p", ssh["port"], f"{ssh['user']}@{ssh['host']}",
            command,
        ]

    async def cmd_health(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat.id
        tier = self._tier(context)
        if tier == "heavy":
            await self._cmd_health_heavy(chat)
            return
        if tier:
            await self.send("I only know /health (the active pool member) and /health heavy.",
                            to=chat)
            return

        async def send(text: str) -> None:
            await self.send(text, to=chat)

        async def work() -> None:
            if not self.cfg.vast_id:
                await send("/health: there is no active member yet. /start brings one up.")
                return
            m = await self.read_member(self.cfg.vast_id)
            if m.inst is not None and m.state != "running":
                await send(f"{m.name} is {m.describe()}, so there are no servers "
                                "to check. /start brings the stack up.")
                return
            if m.inst is None:
                log.warning("/health: could not read the instance state (%s); trying SSH anyway",
                            m.error)
            ssh = self.ssh_settings()
            if not ssh["host"] or not ssh["port"]:
                await send("/health needs VAST_SSH_IP and VAST_SSH_PORT in .env.")
                return
            program = find_ssh(self.cfg.ssh_bin)
            if not program:
                await send("/health failed: ssh.exe not found on this machine.")
                return
            args = self.ssh_args(program, ssh, self.cfg.health_command)
            code, out, err = await asyncio.to_thread(run_command, args, self.cfg.ssh_timeout)
            summary = format_health(out)
            if summary:
                await send(f"{m.name}\n{summary}")
                return
            problem = (err.strip().splitlines() or out.strip().splitlines() or ["no output"])[-1]
            log.warning("/health: ssh exit %s: %s", code, problem)
            hint = ""
            if code in (None, 255):
                hint = ("\nIf the instance was restarted outside the bot, its SSH address may "
                        "have changed: /start re-reads it from Vast and updates .env.")
            await send(f"/health could not get the pod's healthcheck: {problem[:300]}{hint}")
        await self._guarded("health", chat, work)

    # ---- passive monitoring --------------------------------------------------------

    async def monitor_loop(self) -> None:
        while True:
            for tick in (self.heavy_tick, self.monitor_tick):
                try:
                    await tick()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("monitor: unexpected error (continuing)")
            await asyncio.sleep(self.cfg.poll_interval)

    async def monitor_tick(self) -> None:
        now = time.time()
        ids = self.pool_ids()
        members: list[Member] = []
        if ids and self.cfg.vast_api_key:
            members = await self.snapshot(ids)
            for m in members:
                if m.inst is None and not m.missing:
                    log.warning("monitor: %s: %s", m.name, m.error)
        readable = [m for m in members if m.inst is not None]
        running = [m for m in readable if m.state == "running"]
        if readable:
            self._account_runtime(running, now)
        # "Everything is known and settled": only then is a count meaningful.
        settled = bool(members) and all(
            m.missing or (m.inst is not None and m.state is not None) for m in members)

        if self._busy():
            # A /start or /stop is at work and reports for itself.
            self._save_state()
            await self._daily_tick(running)
            return

        lines: list[str] = []
        updates: dict[str, str] = {}
        newly_running: list[Member] = []
        for m in readable:
            state, previous = m.state, self.known.get(m.id)
            if not state or state == previous:
                continue
            updates[m.id] = state
            if previous is None:
                log.info("monitor: %s is %s", m.name, state)    # first look: not a change
                continue
            log.info("monitor: %s changed %s -> %s", m.name, previous, state)
            lines.append(self._change_text(m, previous, state))
            if state == "running":
                newly_running.append(m)

        # A member that came up outside the bot (console, on its own): if it is
        # the only one running, point the tunnel at it.
        if len(running) == 1 and newly_running and newly_running[0].id == running[0].id:
            changed, problem = self.activate(running[0])
            if problem:
                lines.append(f"I could not point the tunnel at it: {problem}.")
            elif changed:
                lines.append("It is now the active member; the tunnel points at it.")

        count_before = self.state.get("running_count")
        if settled:
            if not running and isinstance(count_before, int) and count_before > 0:
                lines.append("No pool member is running now. /start brings one up.")
            if len(running) > 1 and not self.state.get("double_warned"):
                lines.append("WARNING: " + " and ".join(m.name for m in running)
                             + " are running at once. Two members should never run "
                             "together; stop one in the Vast console.")

        if lines and not await self.send("\n".join(lines)):
            self._save_state()                  # could not tell you: try again next round
            await self._daily_tick(running)
            return
        self.known.update(updates)
        if settled:
            self.state["running_count"] = len(running)
            self.state["double_warned"] = len(running) > 1
        self._save_state()
        await self._daily_tick(running)

    def _change_text(self, m: Member, previous: str, state: str) -> str:
        head = f"{m.name} is now {state.upper()} (was {previous})."
        if state == "stopped":
            return head + " If you did not stop it, the idle watchdog did."
        if state == "running":
            return head + (f" It costs {fmt_rate(m.rate)} until it stops."
                           if m.rate is not None else "")
        return head + " Vast cannot reach the host machine."

    def _account_runtime(self, running: list[Member], now: float) -> None:
        """Add up how long a member was seen running (for the daily line)."""
        last_at = self.state.get("seen_at")
        if self.state.get("seen_running") and isinstance(last_at, (int, float)):
            elapsed = now - last_at
            if 0 < elapsed <= 3 * self.cfg.poll_interval + 5:   # skip gaps while the bot was down
                self.state["run_seconds"] = self.state.get("run_seconds", 0.0) + elapsed
                rate = self.state.get("rate")
                if isinstance(rate, (int, float)):
                    self.state["run_cost"] = self.state.get("run_cost", 0.0) + elapsed / 3600.0 * rate
        self.state["seen_at"] = now
        self.state["seen_running"] = bool(running)
        rates = [m.rate for m in running if m.rate is not None]
        if rates:
            self.state["rate"] = sum(rates)

    async def _daily_tick(self, running: list[Member]) -> None:
        if not self.cfg.daily_cost:
            return
        now = datetime.now()
        today = now.date().isoformat()
        last = self.state.get("daily_date")
        if last == today:
            return
        if last is None:
            # First day: only remember where we start, report from tomorrow.
            self.state.update(daily_date=today, run_seconds=0.0, run_cost=0.0,
                              heavy_run_seconds=0.0, heavy_run_cost=0.0)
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
        text = f"Daily cost: the pool ran {fmt_hours(ran)} since the last report"
        cost, rate = self.state.get("run_cost"), self.state.get("rate")
        if ran >= 60 and isinstance(cost, (int, float)) and isinstance(rate, (int, float)):
            text += f", roughly ${cost:.2f} at ${rate:.3f}/h"
        text += "."
        if running:
            text += " Running now: " + ", ".join(m.name for m in running) + "."
        else:
            text += " Nothing is running now."
        if self.cfg.heavy_id:
            heavy_ran = float(self.state.get("heavy_run_seconds", 0.0))
            text += f" Heavy ran {fmt_hours(heavy_ran)}"
            heavy_cost = self.state.get("heavy_run_cost")
            if heavy_ran >= 60 and isinstance(heavy_cost, (int, float)):
                text += f", roughly ${heavy_cost:.2f}"
            text += "; it is running now." if self.state.get("heavy_seen_running") else "."
        if credit is not None:
            text += f" Vast credit: ${credit:.2f}"
            before = self.state.get("daily_credit")
            if isinstance(before, (int, float)):
                text += f" ({credit - before:+.2f} since the last report)"
            text += "."
        if await self.send(text):
            self.state.update(daily_date=today, run_seconds=0.0, run_cost=0.0,
                              heavy_run_seconds=0.0, heavy_run_cost=0.0)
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
                if not self.cfg.chat_ids:
                    log.warning("%s. Ignoring every chat. Send the bot any message, then read "
                                "the chat id from this log.",
                                self.cfg.chat_id_problem or "TELEGRAM_CHAT_ID is not set")
                else:
                    if self.cfg.chat_id_problem:
                        log.warning("%s. Those entries authorize nobody; fix them in .env.",
                                    self.cfg.chat_id_problem)
                    log.info("bot online; answering chat id%s %s only; pool: %s",
                             "s" if self.shared else "",
                             ", ".join(str(c) for c in self.cfg.chat_ids),
                             ", ".join(self.pool_ids()) or "empty")
                    if self.cfg.heavy_id:
                        log.info("heavy instance: %s (tunnel end %s)",
                                 self.cfg.heavy_id, self.cfg.heavy_url)
                    await self._publish_commands()
                    monitor = asyncio.create_task(self.monitor_loop())
                await stop.wait()
                log.info("stopping")
                for task in (monitor, self.op, self.hop):
                    if task is not None and not task.done():
                        task.cancel()
                await self.app.updater.stop()
                await self.app.stop()
        finally:
            for task in (monitor, self.op, self.hop):
                if task is not None and not task.done():
                    task.cancel()
            await self.http.aclose()

    async def _publish_commands(self) -> None:
        """Show the command list in Telegram's menu, for the authorized chats only."""
        commands = [
            BotCommand("status", "Pool members and stack reachability"),
            BotCommand("start", "Bring the stack up (with failover)"),
            BotCommand("stop", "Stop the active member"),
            BotCommand("health", "Health of the three model servers"),
            BotCommand("who", "Chats allowed to use this bot"),
            BotCommand("help", "List of commands"),
        ]
        for chat_id in self.cfg.chat_ids:
            try:
                await self.app.bot.set_my_commands(
                    commands, scope=BotCommandScopeChat(chat_id=chat_id))
            except Exception as exc:    # e.g. a chat that never opened the bot
                log.info("could not publish the command menu for chat %s (harmless): %s",
                         chat_id, type(exc).__name__)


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

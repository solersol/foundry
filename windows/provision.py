#!/usr/bin/env python3
"""Foundry: provision a new pool member (a spare Vast.ai instance).

Normally run through the wrapper:

    powershell -ExecutionPolicy Bypass -File C:\\foundry\\windows\\provision.ps1 -Member beta

What it does, in order (docs/pool.md has the manual version of every step):

  1. reads C:\\foundry\\.env and the model list (MODEL_SPECS_FILE)
  2. looks at the existing pool members (VAST_POOL, VAST_ID): which hosts
     they are on, and that none of them is running
  3. searches Vast offers: 1x RTX A6000, on-demand, the disk size asked for,
     reliability above 0.98, on a DIFFERENT host than every existing member,
     cheapest storage first. Shows the choice and asks before renting.
  4. creates the instance (on-demand, CUDA devel image, SSH launch mode,
     labelled with the member name, on-start script that runs
     pod/start-servers.sh)
  5. waits until it runs, works out its SSH address like `vastai ssh-url`
  6. copies pod/ and lib/, writes the pod's .env
  7. runs pod/bootstrap.sh (builds llama.cpp)
  8. downloads the models named in the model list (pod/fetch-models.sh)
  9. starts the servers once to prove the member works, then stops them
 10. stops the instance, and prints the id to add to VAST_POOL

It rents on-demand only and never interruptible. If anything fails after the
instance exists, the instance is stopped (not destroyed) so it stops billing
for compute, and the command to continue is printed.

Uses only the Python standard library, so any Python 3.10+ can run it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

ROLES = ("brain", "vision", "fast")

# What the pod's .env gets besides POD_KEY (pool members run one big-context
# brain slot; see docs/pool.md).
POD_SETTINGS = (
    ("BRAIN_CTX", "262144"),
    ("BRAIN_NP", "1"),
    ("VISION_CTX", "32768"),
    ("FAST_CTX", "32768"),
    ("BRAIN_EXTRA_ARGS", "--rope-scaling yarn --rope-scale 2"),
)

# Runs on every start of the instance. On the very first boot the scripts
# are not there yet, so it does nothing.
ONSTART = """#!/bin/bash
mkdir -p /workspace/logs
if [ -f /workspace/foundry/pod/start-servers.sh ]; then
  bash /workspace/foundry/pod/start-servers.sh >> /workspace/logs/onstart.log 2>&1
fi
"""

DEFAULT_IMAGE = "nvidia/cuda:12.4.1-devel-ubuntu22.04"
RUNTYPE = "ssh_direc ssh_proxy"      # SSH launch mode: direct port, proxy as fallback

_PLACEHOLDER = re.compile(r"^\$\{.*\}$")
_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]*$")


class Problem(Exception):
    """Something the user has to know about; the text is printed as is."""


def say(text: str = "") -> None:
    print(text, flush=True)


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def read_env_file(path: Path) -> dict[str, str]:
    """Same rules as the other scripts: KEY=VALUE, '#' comments, optional
    quotes, ${NAME} placeholders count as not set."""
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


def parse_pool(value: Optional[str]) -> list[str]:
    ids: list[str] = []
    for part in re.split(r"[,;\s]+", value or ""):
        if part.isdigit() and part not in ids:
            ids.append(part)
    return ids


def read_specs(path: Path) -> tuple[str, list[tuple[str, str, str]]]:
    """The model list: '<huggingface repo> <include-pattern> <role>' per line.
    Returns (text to send to the pod, parsed entries)."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        raise Problem(
            f"model list not found: {path}\n"
            "Create it (it is git-ignored) with one line per model file:\n"
            "  <huggingface repo> <include-pattern> <role>\n"
            "role is brain, vision or fast. See docs/pool.md.") from None
    entries, errors = [], []
    for number, raw in enumerate(text.splitlines(), 1):
        fields = raw.split("#", 1)[0].split()
        if not fields:
            continue
        if len(fields) != 3:
            errors.append(f"line {number}: expected 3 fields, found {len(fields)}")
        elif fields[2] not in ROLES:
            errors.append(f"line {number}: role must be brain, vision or fast, not '{fields[2]}'")
        elif "/" not in fields[0]:
            errors.append(f"line {number}: '{fields[0]}' is not a repo name of the form owner/name")
        else:
            entries.append((fields[0], fields[1], fields[2]))
    if errors:
        raise Problem(f"{path} has errors:\n  " + "\n  ".join(errors))
    missing = [r for r in ROLES if r not in {e[2] for e in entries}]
    if missing:
        raise Problem(f"{path} has no line for: {', '.join(missing)}. "
                      "Every role needs at least one model file.")
    clean = "".join(line.rstrip("\r\n") + "\n" for line in text.splitlines())
    return clean, entries


# --------------------------------------------------------------------------
# Vast.ai REST API (standard library only)
# --------------------------------------------------------------------------

class VastError(Exception):
    def __init__(self, message: str, kind: str = "http"):
        super().__init__(message)
        self.kind = kind


class Vast:
    def __init__(self, base_url: str, api_key: str, gap: float = 2.0):
        self.base = base_url.rstrip("/")
        self.key = api_key
        self.gap = gap
        self._last = 0.0

    def call(self, method: str, path: str, body: Any = None,
             query: Optional[dict[str, str]] = None, what: str = "it") -> dict[str, Any]:
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        status, payload = 0, b""
        for attempt in range(3):
            pause = self.gap - (time.monotonic() - self._last)
            if pause > 0:
                time.sleep(pause)       # Vast rejects calls that follow too quickly
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=30) as reply:
                    status, payload = reply.status, reply.read()
            except urllib.error.HTTPError as exc:
                status, payload = exc.code, exc.read()
            except (urllib.error.URLError, OSError) as exc:
                self._last = time.monotonic()
                reason = getattr(exc, "reason", exc)
                raise VastError(f"Vast API not reachable ({reason})", "network") from None
            self._last = time.monotonic()
            if status != 429:
                break
            time.sleep(max(self.gap, 0.01) * 1.5)
        try:
            parsed = json.loads(payload.decode("utf-8", errors="replace"))
        except ValueError:
            parsed = None
        detail = ""
        if isinstance(parsed, dict):
            detail = str(parsed.get("msg") or parsed.get("error") or parsed.get("detail") or "")
        if status == 429:
            raise VastError("Vast API is rate limiting; try again in a minute", "rate")
        if status in (401, 403):
            raise VastError("Vast API rejected the key (check VAST_API_KEY in .env)"
                            + (f": {detail}" if detail else ""), "auth")
        if status == 404:
            raise VastError(f"{what} was not found on this Vast account", "notfound")
        if status >= 400:
            raise VastError(f"Vast API error HTTP {status}" + (f": {detail}" if detail else ""))
        if not isinstance(parsed, dict):
            raise VastError("Vast API sent an unexpected reply")
        return parsed

    def instance(self, instance_id: str) -> dict[str, Any]:
        what = f"instance {instance_id}"
        data = self.call("GET", f"/instances/{instance_id}/", query={"owner": "me"}, what=what)
        inst = data.get("instances")
        if isinstance(inst, list):
            inst = inst[0] if inst else None
        if not isinstance(inst, dict):
            raise VastError(f"{what} was not found on this Vast account", "notfound")
        return inst

    def set_state(self, instance_id: str, state: str) -> None:
        data = self.call("PUT", f"/instances/{instance_id}/", {"state": state},
                         what=f"instance {instance_id}")
        if data.get("success") is False:
            raise VastError(str(data.get("msg") or data.get("error") or "Vast refused the request"),
                            "refused")

    def search(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        offers = self.call("POST", "/bundles/", query, what="the offer search").get("offers")
        if isinstance(offers, dict):
            offers = [offers]
        return [o for o in (offers or []) if isinstance(o, dict)]

    def create(self, offer_id: int, body: dict[str, Any]) -> str:
        data = self.call("PUT", f"/asks/{offer_id}/", body, what=f"offer {offer_id}")
        new_id = data.get("new_contract")
        if data.get("success") is False or not new_id:
            raise VastError(str(data.get("msg") or data.get("error")
                                or "Vast did not create the instance"), "refused")
        return str(new_id)


def status_of(inst: dict[str, Any], key: str) -> str:
    return str(inst.get(key) or "").lower()


def is_running(inst: dict[str, Any]) -> bool:
    return status_of(inst, "actual_status") == "running"


def wants_to_run(inst: dict[str, Any]) -> bool:
    return is_running(inst) or status_of(inst, "intended_status") == "running"


def ssh_endpoint(inst: dict[str, Any]) -> Optional[tuple[str, int, bool]]:
    """(host, port, direct), worked out the way `vastai ssh-url` does it."""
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


# --------------------------------------------------------------------------
# Choosing an offer
# --------------------------------------------------------------------------

def norm_gpu(name: Any) -> str:
    return str(name or "").replace("_", " ").strip().lower()


def offer_query(gpu: str, disk: float, min_reliability: float) -> dict[str, Any]:
    return {
        "verified": {"eq": True}, "external": {"eq": False},
        "rentable": {"eq": True}, "rented": {"eq": False},
        "gpu_name": {"eq": gpu}, "num_gpus": {"eq": 1},
        "reliability": {"gt": min_reliability},
        "disk_space": {"gte": disk},
        "type": "on-demand",                            # never "bid" (interruptible)
        "order": [["storage_cost", "asc"], ["dph_total", "asc"]],
        "limit": 100,
        "allocated_storage": disk,                      # prices include this much disk
    }


def number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def filter_offers(offers: list[dict[str, Any]], *, gpu: str, disk: float, min_reliability: float,
                  max_price: float, hosts: set[int], machines: set[int]) -> tuple[list[dict], dict[str, int]]:
    """Apply every rule again on our side (the API's filters are not trusted
    blindly), then sort: cheapest storage first, then cheapest per hour."""
    dropped: dict[str, int] = {}

    def drop(reason: str) -> None:
        dropped[reason] = dropped.get(reason, 0) + 1

    good = []
    for offer in offers:
        reliability = number(offer.get("reliability2"))
        if reliability is None:
            reliability = number(offer.get("reliability"))
        storage, price = number(offer.get("storage_cost")), number(offer.get("dph_total"))
        host, machine = offer.get("host_id"), offer.get("machine_id")
        if offer.get("is_bid"):
            drop("interruptible offer")
        elif offer.get("rentable") is False:
            drop("not rentable")
        elif norm_gpu(offer.get("gpu_name")) != norm_gpu(gpu) or offer.get("num_gpus") != 1:
            drop("different GPU")
        elif reliability is None or reliability <= min_reliability:
            drop("reliability too low")
        elif (number(offer.get("disk_space")) or 0) < disk:
            drop("disk too small")
        elif not isinstance(host, int) or not isinstance(machine, int):
            drop("host unknown")
        elif host in hosts or machine in machines:
            drop("same host as an existing pool member")
        elif storage is None or price is None:
            drop("price unknown")
        elif max_price > 0 and price > max_price:
            drop(f"over ${max_price:.2f}/h")
        elif not isinstance(offer.get("id"), int):
            drop("no offer id")
        else:
            good.append(offer)
    good.sort(key=lambda o: (o["storage_cost"], o["dph_total"]))
    return good, dropped


def offer_line(offer: dict[str, Any], disk: float) -> str:
    reliability = number(offer.get("reliability2")) or number(offer.get("reliability")) or 0
    return ("offer {id}: host {host}, machine {machine}, {where}; ${price:.3f}/h running, "
            "storage ${storage:.3f}/GB/month (about ${month:.2f}/month for {disk:g} GB while "
            "stopped), reliability {rel:.3f}").format(
        id=offer["id"], host=offer["host_id"], machine=offer["machine_id"],
        where=str(offer.get("geolocation") or "location unknown").strip(),
        price=offer["dph_total"], storage=offer["storage_cost"],
        month=offer["storage_cost"] * disk, disk=disk, rel=reliability)


def create_body(image: str, disk: float, label: str) -> dict[str, Any]:
    """The same JSON `vastai create instance --ssh --direct` sends. "price"
    stays empty: a price is a bid, and bids are for interruptible instances."""
    return {
        "client_id": "me", "image": image, "env": {}, "price": None, "disk": disk,
        "label": label, "extra": None, "onstart": ONSTART, "image_login": None,
        "python_utf8": False, "lang_utf8": False, "use_jupyter_lab": False,
        "jupyter_dir": None, "force": False, "cancel_unavail": True,
        "template_hash_id": None, "user": None, "runtype": RUNTYPE,
    }


# --------------------------------------------------------------------------
# SSH
# --------------------------------------------------------------------------

def find_tool(name: str, configured: str = "") -> Optional[str]:
    if configured:
        return configured
    found = shutil.which(name)
    if found:
        return found
    for base in (os.environ.get("SystemRoot"), os.environ.get("ProgramFiles")):
        if not base:
            continue
        for rel in (rf"System32\OpenSSH\{name}.exe", rf"OpenSSH\{name}.exe",
                    rf"Git\usr\bin\{name}.exe"):
            candidate = Path(base) / rel
            if candidate.is_file():
                return str(candidate)
    return None


class Remote:
    """Runs commands on the new instance with the same key and known_hosts
    file the tunnel uses."""

    def __init__(self, ssh: str, scp: str, key: str, known_hosts: Path,
                 host: str, port: int, user: str = "root"):
        self.ssh, self.scp = ssh, scp
        self.host, self.port, self.user = host, port, user
        self.options = [
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6",
            "-i", key,
        ]

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}"

    def run(self, command: str, stdin_text: Optional[str] = None, quiet: bool = False) -> int:
        """Run a command on the pod; its output goes straight to the console
        unless quiet. Secrets are passed on stdin, never on the command line."""
        args = [self.ssh, *self.options, "-p", str(self.port), self.target, command]
        kwargs: dict[str, Any] = {}
        if quiet:
            kwargs.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if stdin_text is None:
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["input"] = stdin_text.encode("utf-8")
        try:
            return subprocess.run(args, **kwargs).returncode
        except OSError as exc:
            raise Problem(f"could not start {self.ssh}: {exc}") from None

    def copy(self, sources: list[Path], destination: str) -> int:
        args = [self.scp, *self.options, "-P", str(self.port), "-r",
                *[str(s) for s in sources], f"{self.target}:{destination}"]
        try:
            return subprocess.run(args, stdin=subprocess.DEVNULL).returncode
        except OSError as exc:
            raise Problem(f"could not start {self.scp}: {exc}") from None


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------

class Provision:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parent.parent
        self.env_file = Path(os.environ.get("FOUNDRY_ENV_FILE") or self.root / ".env")
        self.env = read_env_file(self.env_file)
        for key in ("FOUNDRY_SSH_BIN", "FOUNDRY_SCP_BIN", "VAST_API_URL",
                    "PROVISION_POLL", "PROVISION_API_GAP"):
            if os.environ.get(key):
                self.env[key] = os.environ[key]
        self.poll = float(self.env.get("PROVISION_POLL") or 10)
        self.vast = Vast(self.env.get("VAST_API_URL") or "https://cloud.vast.ai/api/v0",
                         self.env.get("VAST_API_KEY", ""),
                         gap=float(self.env.get("PROVISION_API_GAP") or 2))
        self.instance_id = ""           # set as soon as an instance is ours to look after
        self.created = False
        self.step = 0

    def stage(self, text: str) -> None:
        self.step += 1
        say()
        say(f"[{self.step}/10] {text}")

    # ---- checks before anything is rented ----------------------------------

    def preflight(self) -> None:
        member = self.args.member
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$", member):
            raise Problem("-Member must be a short label of letters, digits, '-' or '_' "
                          "(for example: beta).")
        if not self.env_file.is_file():
            raise Problem(f"{self.env_file} not found. Provisioning needs the main install first.")
        missing = [k for k in ("VAST_API_KEY", "POD_KEY") if not self.env.get(k)]
        if missing:
            raise Problem("not set in .env: " + ", ".join(missing))
        self.key = self.env.get("VAST_SSH_KEY") or str(self.root / "keys" / "vast_key")
        if not Path(self.key).is_file():
            raise Problem(f"SSH key not found: {self.key} (docs/deploy.md, step 3)")
        self.ssh = find_tool("ssh", self.env.get("FOUNDRY_SSH_BIN", ""))
        self.scp = find_tool("scp", self.env.get("FOUNDRY_SCP_BIN", ""))
        if not self.ssh or not self.scp:
            raise Problem("ssh / scp not found (install the Windows feature \"OpenSSH Client\").")
        for folder in ("pod", "lib"):
            if not (self.root / folder).is_dir():
                raise Problem(f"{self.root / folder} is missing; run this from a complete checkout.")
        specs_path = Path(self.env.get("MODEL_SPECS_FILE") or self.root / "models.txt")
        self.specs_text, self.specs = read_specs(specs_path)
        say(f"model list: {specs_path} ({len(self.specs)} entr"
            + ("y" if len(self.specs) == 1 else "ies") + ")")

    def look_at_pool(self) -> None:
        """Hosts of the existing members, and that none of them is up."""
        ids = parse_pool(self.env.get("VAST_POOL"))
        active = self.env.get("VAST_ID", "")
        if active.isdigit() and active not in ids:
            ids.append(active)
        self.pool_ids = [i for i in ids if i != self.args.instance_id]
        self.hosts: set[int] = set()
        self.machines: set[int] = set()
        running = []
        for member_id in self.pool_ids:
            try:
                inst = self.vast.instance(member_id)
            except VastError as exc:
                if exc.kind == "notfound":
                    say(f"  member {member_id}: no longer exists on Vast "
                        "(remove it from VAST_POOL in .env)")
                    continue
                raise Problem(
                    f"cannot read pool member {member_id}: {exc}\n"
                    "The new member must be on a different host than every existing one, "
                    "and that cannot be checked right now. Nothing was rented.") from None
            host, machine = inst.get("host_id"), inst.get("machine_id")
            if not isinstance(host, int) or not isinstance(machine, int):
                raise Problem(f"Vast does not report the host of pool member {member_id}; "
                              "cannot make sure the new member is on a different one.")
            self.hosts.add(host)
            self.machines.add(machine)
            label = str(inst.get("label") or "").strip() or "no label"
            state = "RUNNING" if is_running(inst) else status_of(inst, "actual_status") or "unknown"
            say(f"  member {member_id} ({label}): host {host}, machine {machine}, {state}")
            if wants_to_run(inst):
                running.append(member_id)
        if not self.pool_ids:
            say("  the pool is empty so far")
        if running and not self.args.allow_running_member:
            raise Problem(
                "pool member " + ", ".join(running) + " is running (or starting). Two members "
                "should not run at once, and provisioning needs the new one running for about "
                "an hour.\nStop it first (/stop in Telegram), or pass -AllowRunningMember to "
                "provision alongside it and pay for both until this finishes.")

    # ---- renting -------------------------------------------------------------

    def choose_offer(self) -> dict[str, Any]:
        a = self.args
        offers = self.vast.search(offer_query(a.gpu, a.disk, a.min_reliability))
        good, dropped = filter_offers(
            offers, gpu=a.gpu, disk=a.disk, min_reliability=a.min_reliability,
            max_price=a.max_price, hosts=self.hosts, machines=self.machines)
        say(f"  Vast returned {len(offers)} offer(s); {len(good)} fit every rule")
        for reason, count in sorted(dropped.items()):
            say(f"    left out, {reason}: {count}")
        if not good:
            raise Problem(
                f"no suitable offer right now (1x {a.gpu}, on-demand, {a.disk:g} GB disk, "
                f"reliability > {a.min_reliability}, different host than the pool). "
                "Nothing was rented. Try again later, or raise -MaxPricePerHour.")
        for index, offer in enumerate(good[:5]):
            say(("  > " if index == 0 else "    ") + offer_line(offer, a.disk))
        return good[0]

    def confirm(self, offer: dict[str, Any]) -> None:
        if self.args.yes:
            return
        say()
        say(f"This rents offer {offer['id']} ON-DEMAND at ${offer['dph_total']:.3f}/h, "
            "starting now, for about an hour of setup.")
        try:
            answer = input("Rent it? Type yes to continue: ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            raise Problem("Not confirmed. Nothing was rented.")

    def wait_running(self, timeout: float) -> dict[str, Any]:
        began = time.monotonic()
        last = ""
        while time.monotonic() - began < timeout:
            try:
                inst = self.vast.instance(self.instance_id)
            except VastError as exc:
                if exc.kind == "notfound" and time.monotonic() - began > 6 * self.poll:
                    raise Problem(f"instance {self.instance_id} disappeared: Vast cancelled it "
                                  "(the machine could not start it).") from None
                inst = None
            if inst is not None:
                state = status_of(inst, "actual_status") or "no status yet"
                note = " ".join(str(inst.get("status_msg") or "").split())[:100]
                line = f"  {state}" + (f" - {note}" if note else "")
                if line != last:
                    say(line)
                    last = line
                if is_running(inst):
                    return inst
            time.sleep(self.poll)
        raise Problem(f"instance {self.instance_id} is not running after {int(timeout / 60)} minutes.")

    def wait_stopped(self, timeout: float = 180) -> bool:
        began = time.monotonic()
        while time.monotonic() - began < timeout:
            try:
                inst = self.vast.instance(self.instance_id)
                if (not is_running(inst)) and status_of(inst, "intended_status") == "stopped":
                    return True
            except VastError as exc:
                if exc.kind == "notfound":
                    return True
            time.sleep(self.poll)
        return False

    def connect(self, inst: dict[str, Any]) -> Remote:
        began = time.monotonic()
        endpoint = ssh_endpoint(inst)
        # The direct port shows up a moment after "running"; prefer it.
        while (endpoint is None or not endpoint[2]) and time.monotonic() - began < 6 * self.poll:
            time.sleep(self.poll)
            inst = self.vast.instance(self.instance_id)
            endpoint = ssh_endpoint(inst)
        if endpoint is None:
            raise Problem(f"Vast reports no SSH address for instance {self.instance_id}.")
        host, port, direct = endpoint
        say(f"  SSH address: {host} port {port}" + ("" if direct else " (through Vast's proxy)"))
        (self.root / "keys").mkdir(exist_ok=True)
        remote = Remote(self.ssh, self.scp, self.key, self.root / "keys" / "known_hosts", host, port)
        began = time.monotonic()
        while True:
            if remote.run("true", quiet=True) == 0:
                return remote
            if time.monotonic() - began > 30 * self.poll:
                raise Problem(
                    f"SSH to {host} port {port} does not work. Is the public half of {self.key} "
                    "on your Vast account (docs/deploy.md, step 3)?")
            time.sleep(self.poll)

    # ---- the steps -----------------------------------------------------------------

    def run(self) -> int:
        a = self.args
        self.stage("Reading settings and the model list")
        self.preflight()

        self.stage("Looking at the existing pool members")
        self.look_at_pool()

        if a.instance_id:
            self.stage(f"Continuing with instance {a.instance_id} (no new rental)")
            inst = self.vast.instance(a.instance_id)
            host, machine = inst.get("host_id"), inst.get("machine_id")
            if host in self.hosts or machine in self.machines:
                raise Problem(f"instance {a.instance_id} is on the same host as an existing pool "
                              "member; it would not help when that host's GPU is taken.")
            if inst.get("is_bid"):
                raise Problem(f"instance {a.instance_id} is interruptible; pool members must be on-demand.")
            self.instance_id = a.instance_id
            if not wants_to_run(inst):
                say("  it is stopped; starting it")
                self.vast.set_state(self.instance_id, "running")
            if str(inst.get("onstart") or "").strip() != ONSTART.strip():
                say("  NOTE: its on-start script is not the Foundry one. Set it in the Vast "
                    "console (docs/pool.md, step 9), or the servers will not start by themselves.")
            self.step += 1
        else:
            self.stage(f"Searching offers: 1x {a.gpu}, on-demand, {a.disk:g} GB disk")
            offer = self.choose_offer()
            if a.dry_run:
                say()
                say("Dry run: nothing was rented.")
                return 0
            self.confirm(offer)
            self.stage(f"Creating the instance \"{a.member}\" from offer {offer['id']}")
            self.instance_id = self.vast.create(offer["id"], create_body(a.image, a.disk, a.member))
            self.created = True
            say(f"  INSTANCE ID: {self.instance_id}   (it bills from now on)")

        self.stage("Waiting for the instance to run (pulling the image takes a few minutes)")
        inst = self.wait_running(timeout=a.boot_minutes * 60)
        if inst.get("is_bid"):
            raise Problem("Vast created an interruptible instance, which is not allowed here.")
        remote = self.connect(inst)

        self.stage("Copying pod/ and lib/, writing the pod's .env")
        if remote.run("mkdir -p /workspace/foundry") != 0:
            raise Problem("could not create /workspace/foundry on the pod")
        if remote.copy([self.root / "pod", self.root / "lib"], "/workspace/foundry/") != 0:
            raise Problem("copying pod/ and lib/ failed")
        pod_env = f"POD_KEY={self.env['POD_KEY']}\n" + "".join(f"{k}={v}\n" for k, v in POD_SETTINGS)
        if remote.run("umask 077; cat > /workspace/foundry/.env", stdin_text=pod_env) != 0:
            raise Problem("writing the pod's .env failed")
        say("  pod .env: POD_KEY, " + ", ".join(k for k, _ in POD_SETTINGS))

        self.stage("Running pod/bootstrap.sh (builds llama.cpp: 10 to 20 minutes)")
        if remote.run("bash /workspace/foundry/pod/bootstrap.sh") != 0:
            raise Problem("bootstrap.sh failed (output above)")

        self.stage("Downloading the models from your model list")
        if remote.run("bash /workspace/foundry/pod/fetch-models.sh -", stdin_text=self.specs_text) != 0:
            raise Problem("downloading the models failed (output above)")

        if a.skip_verify:
            self.step += 1
            say()
            say(f"[{self.step}/10] Skipping the test start (-SkipVerify)")
        else:
            self.stage("Test start: loading all three servers once")
            healthy = remote.run("bash /workspace/foundry/pod/start-servers.sh") == 0
            remote.run("bash /workspace/foundry/pod/stop-servers.sh --all", quiet=True)
            if not healthy:
                raise Problem("the servers did not all come up healthy (output above)")

        if a.keep_running:
            self.stage("Leaving the instance running (-KeepRunning)")
            say("  It has no watchdog running right now and bills until you stop it.")
        else:
            self.stage("Stopping the instance (a spare waits stopped)")
            self.vast.set_state(self.instance_id, "stopped")
            if not self.wait_stopped():
                say("  WARNING: Vast has not confirmed the stop. Check the console: "
                    f"instance {self.instance_id} may still be running.")

        self.report(inst)
        return 0

    def report(self, inst: dict[str, Any]) -> None:
        pool = list(self.pool_ids)
        if self.instance_id not in pool:
            pool.append(self.instance_id)
        say()
        say("=" * 70)
        say(f"DONE. New pool member \"{self.args.member}\": instance {self.instance_id}")
        price = number(inst.get("dph_total"))
        say(f"  host {inst.get('host_id')}, machine {inst.get('machine_id')}"
            + (f", ${price:.3f}/h while running" if price is not None else ""))
        say()
        say(f"Add it to VAST_POOL in {self.env_file} (order = failover priority):")
        say(f"  VAST_POOL={','.join(pool)}")
        say("The bot reads the new list by itself; no restart needed. Then send /status.")
        say("=" * 70)

    def after_failure(self) -> None:
        """Something failed after the instance existed: stop paying for compute."""
        if not self.instance_id:
            return
        say()
        if self.args.keep_on_failure:
            say(f"Instance {self.instance_id} is LEFT RUNNING (-KeepOnFailure) and keeps billing. "
                "Stop it in the Vast console when you are done looking.")
        else:
            say(f"Stopping instance {self.instance_id} so it stops billing for compute ...")
            try:
                self.vast.set_state(self.instance_id, "stopped")
                stopped = self.wait_stopped()
            except VastError as exc:
                say(f"  could not stop it: {exc}")
                stopped = False
            say("  stopped." if stopped else
                f"  NOT CONFIRMED. Stop instance {self.instance_id} in the Vast console NOW.")
        say("What is done so far is kept on its disk. To continue where it failed:")
        say(f"  powershell -ExecutionPolicy Bypass -File {self.root / 'windows' / 'provision.ps1'} "
            f"-Member {self.args.member} -InstanceId {self.instance_id}")
        say("To give up instead, destroy the instance in the Vast console "
            "(its disk is billed until you do).")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Provision a new Foundry pool member on Vast.ai.")
    p.add_argument("--member", required=True, help="label for the new member, e.g. beta")
    p.add_argument("--instance-id", default="", help="continue on this existing instance")
    p.add_argument("--yes", action="store_true", help="do not ask before renting")
    p.add_argument("--dry-run", action="store_true", help="show the offer that would be rented")
    p.add_argument("--disk", type=float, default=60.0, help="disk size in GB (default 60)")
    p.add_argument("--image", default=DEFAULT_IMAGE, help="CUDA devel image")
    p.add_argument("--gpu", default="RTX A6000")
    p.add_argument("--min-reliability", type=float, default=0.98)
    p.add_argument("--max-price", type=float, default=1.0, help="$/h ceiling; 0 = none")
    p.add_argument("--boot-minutes", type=float, default=20.0)
    p.add_argument("--allow-running-member", action="store_true")
    p.add_argument("--keep-running", action="store_true")
    p.add_argument("--keep-on-failure", action="store_true")
    p.add_argument("--skip-verify", action="store_true")
    p.add_argument("--root", default="", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.instance_id and not args.instance_id.isdigit():
        p.error("--instance-id must be a number")
    return args


def main(argv: Optional[list[str]] = None) -> int:
    job = Provision(parse_args(argv))
    try:
        return job.run()
    except KeyboardInterrupt:
        say()
        say("Interrupted.")
    except (Problem, VastError) as exc:
        say()
        say(f"ERROR: {exc}")
    job.after_failure()
    return 1


if __name__ == "__main__":
    sys.exit(main())

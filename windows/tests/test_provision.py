"""Tests for windows/provision.py.

Nothing here talks to the internet or rents anything. A local HTTP server
plays the Vast.ai REST API (offer search, instance creation, instance
state), and small scripts stand in for ssh and scp and record what they were
asked to do.

Run from the repo root (any OS, any Python 3.10+, no packages needed):

    python -m unittest discover -s windows/tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import provision as pv  # noqa: E402

VAST_KEY = "vast-secret-key-0123456789"
POD_KEY = "pod-secret-key-abcdef"
A, B = "101", "202"             # existing pool members
NEW = "9001"                    # id the fake API gives a created instance

MODELS = ("# my models (names are made up)\r\n"
          "acme/big-GGUF   *Q4_K_M*.gguf   brain\r\n"
          "acme/eyes-GGUF  *Q4_K_M*.gguf   vision\r\n"
          "acme/eyes-GGUF  mmproj*.gguf    vision\r\n"
          "acme/tiny-GGUF  *Q4_K_M*.gguf   fast\r\n")


def offer(offer_id: int, host: int, machine: int, storage: float, price: float, **extra) -> dict:
    data = {"id": offer_id, "host_id": host, "machine_id": machine, "storage_cost": storage,
            "dph_total": price, "gpu_name": "RTX A6000", "num_gpus": 1, "reliability2": 0.995,
            "disk_space": 500.0, "is_bid": False, "rentable": True, "geolocation": "Testland, TL"}
    data.update(extra)
    return data


def instance(instance_id: str, label: str, host: int, machine: int, actual: str = "exited") -> dict:
    return {"id": int(instance_id), "label": label, "host_id": host, "machine_id": machine,
            "actual_status": actual,
            "intended_status": "running" if actual == "running" else "stopped",
            "is_bid": False, "dph_total": 0.42, "image_runtype": "ssh_direc ssh_proxy",
            "public_ipaddr": "198.51.100.77", "ssh_host": "ssh7.vast.ai", "ssh_port": 30077,
            "ports": {}, "onstart": "", "status_msg": ""}


class World:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.instances = {A: instance(A, "alpha", 500, 50), B: instance(B, "beta", 600, 60)}
        self.offers = [
            offer(1, 500, 51, 0.05, 0.30),      # cheapest storage, but alpha's host
            offer(2, 700, 60, 0.06, 0.31),      # beta's machine
            offer(3, 800, 80, 0.20, 0.35),
            offer(4, 900, 90, 0.10, 0.45),      # cheapest storage among the allowed ones
            offer(5, 910, 91, 0.10, 0.40),      # same storage, cheaper per hour -> the pick
            offer(6, 920, 92, 0.01, 0.20, is_bid=True),
            offer(7, 930, 93, 0.01, 0.20, reliability2=0.97),
            offer(8, 940, 94, 0.01, 0.20, gpu_name="RTX 3090"),
            offer(9, 950, 95, 0.01, 2.50),      # over the price ceiling
        ]
        self.searches: list[dict] = []
        self.created: list[tuple[int, dict]] = []
        self.puts: list[tuple[str, str]] = []
        self.auth: list[str] = []
        self.fail: dict[str, int] = {}          # instance id -> HTTP status
        self.new_is_bid = False
        self.polls_until_running = 2

    def make_running(self, inst: dict) -> None:
        inst["actual_status"] = "running"
        inst["ports"] = {"22/tcp": [{"HostIp": "0.0.0.0", "HostPort": "40077"}]}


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
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}") if length else {}

    def do_GET(self) -> None:
        self._route("GET", {})

    def do_POST(self) -> None:
        self._route("POST", self._body())

    def do_PUT(self) -> None:
        self._route("PUT", self._body())

    def _route(self, method: str, body: dict) -> None:
        w = self.world
        path = urlparse(self.path).path
        with w.lock:
            w.auth.append(self.headers.get("Authorization") or "")
            if self.headers.get("Authorization") != f"Bearer {VAST_KEY}":
                return self._reply(403, {"success": False, "msg": "This action requires login."})
            parts = path.strip("/").split("/")          # api v0 <thing> [<id>]
            if parts[:3] == ["api", "v0", "bundles"] and method == "POST":
                w.searches.append(body)
                return self._reply(200, {"offers": w.offers})
            if parts[:3] == ["api", "v0", "asks"] and method == "PUT":
                chosen = next(o for o in w.offers if o["id"] == int(parts[3]))
                w.created.append((int(parts[3]), body))
                new = instance(NEW, body.get("label") or "", chosen["host_id"], chosen["machine_id"],
                               actual="loading")
                new.update(intended_status="running", onstart=body.get("onstart") or "",
                           is_bid=w.new_is_bid, _polls=0)
                w.instances[NEW] = new
                return self._reply(200, {"success": True, "new_contract": int(NEW)})
            if parts[:3] == ["api", "v0", "instances"] and len(parts) == 4:
                if w.fail.get(parts[3]):
                    return self._reply(w.fail[parts[3]], {"success": False, "msg": "boom"})
                inst = w.instances.get(parts[3])
                if inst is None:
                    return self._reply(200, {"instances": None})
                if method == "PUT":
                    w.puts.append((parts[3], body["state"]))
                    inst["intended_status"] = body["state"]
                    if body["state"] == "stopped":
                        inst["actual_status"], inst["ports"] = "exited", {}
                    else:
                        inst["actual_status"], inst["_polls"] = "loading", 0
                    return self._reply(200, {"success": True})
                if inst.get("intended_status") == "running" and inst["actual_status"] != "running":
                    inst["_polls"] = inst.get("_polls", 0) + 1
                    if inst["_polls"] >= w.polls_until_running:
                        w.make_running(inst)
                return self._reply(200, {"instances": {k: v for k, v in inst.items()
                                                       if not k.startswith("_")}})
            return self._reply(404, {"success": False, "msg": "no such endpoint"})


FAKE_REMOTE = r'''
import json, os, sys
tool = sys.argv[1]
argv = sys.argv[2:]
stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "remote-log.jsonl"), "a") as log:
    log.write(json.dumps({"tool": tool, "argv": argv, "stdin": stdin}) + "\n")
rules = json.load(open(os.path.join(here, "remote-rules.json")))
for fragment, code in rules:
    if fragment in " ".join(argv):
        sys.exit(code)
sys.exit(0)
'''


class ProvisionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()
        handler = type("BoundHandler", (Handler,), {"world": self.world})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *args: None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/api/v0"

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        for folder in ("pod", "lib", "keys", "tools"):
            (self.root / folder).mkdir()
        (self.root / "pod" / "bootstrap.sh").write_text("#!/bin/bash\n")
        (self.root / "lib" / "common.sh").write_text("# helpers\n")
        (self.root / "keys" / "vast_key").write_text("not a real key\n")
        (self.root / "models.txt").write_text(MODELS)
        self.write_env()

        tools = self.root / "tools"
        (tools / "fake-remote.py").write_text(FAKE_REMOTE)
        self.set_rules([])
        self.bins = {}
        for tool in ("ssh", "scp"):
            if sys.platform == "win32":
                launcher = tools / f"fake-{tool}.cmd"
                launcher.write_text(f'@"{sys.executable}" "{tools / "fake-remote.py"}" {tool} %*\r\n')
            else:
                launcher = tools / f"fake-{tool}"
                launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" '
                                    f'"{tools / "fake-remote.py"}" {tool} "$@"\n')
                launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
            self.bins[tool] = str(launcher)

        self.saved = dict(os.environ)
        for key in list(os.environ):
            if key.startswith(("VAST_", "FOUNDRY_", "PROVISION_", "MODEL_", "POD_")):
                del os.environ[key]
        os.environ.update({
            "FOUNDRY_SSH_BIN": self.bins["ssh"], "FOUNDRY_SCP_BIN": self.bins["scp"],
            "VAST_API_URL": self.base, "PROVISION_POLL": "0.01", "PROVISION_API_GAP": "0",
        })

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self.saved)
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def write_env(self, **overrides: str) -> None:
        values = {"VAST_API_KEY": VAST_KEY, "POD_KEY": POD_KEY, "VAST_ID": A,
                  "VAST_POOL": f"{A},{B}", "LITELLM_MASTER_KEY": "sk-master-not-for-the-pod"}
        values.update(overrides)
        (self.root / ".env").write_text(
            "".join(f"{k}={v}\r\n" for k, v in values.items() if v is not None))

    def set_rules(self, rules: list) -> None:
        (self.root / "tools" / "remote-rules.json").write_text(json.dumps(rules))

    def run_it(self, *args: str, answer: str = "") -> tuple[int, str]:
        out = io.StringIO()
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(answer)
        try:
            with contextlib.redirect_stdout(out):
                code = pv.main(["--member", "gamma", "--root", str(self.root), *args])
        finally:
            sys.stdin = old_stdin
        return code, out.getvalue()

    def remote_log(self) -> list[dict]:
        path = self.root / "tools" / "remote-log.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def commands(self) -> list[str]:
        """What ran on the pod, in order (the last ssh argument)."""
        return [entry["argv"][-1] for entry in self.remote_log() if entry["tool"] == "ssh"]


class HappyPathTests(ProvisionTestCase):
    def test_full_run(self) -> None:
        code, out = self.run_it("--yes")
        self.assertEqual(code, 0, out)

        # --- the search: on-demand, 1x A6000, disk 60, reliability > 0.98
        query = self.world.searches[0]
        self.assertEqual(query["type"], "on-demand")
        self.assertEqual(query["gpu_name"], {"eq": "RTX A6000"})
        self.assertEqual(query["num_gpus"], {"eq": 1})
        self.assertEqual(query["reliability"], {"gt": 0.98})
        self.assertEqual(query["disk_space"], {"gte": 60.0})
        self.assertEqual(query["order"][0], ["storage_cost", "asc"])

        # --- the choice: a different host than every member, cheapest storage
        self.assertEqual(len(self.world.created), 1)
        offer_id, body = self.world.created[0]
        self.assertEqual(offer_id, 5)
        self.assertIn("> offer 5: host 910, machine 91", out)
        self.assertIn("left out, same host as an existing pool member: 2", out)
        self.assertIn("left out, interruptible offer: 1", out)

        # --- the instance: on-demand, 60 GB, SSH mode, labelled, on-start script
        self.assertIsNone(body["price"], "a price would be a bid: on-demand only")
        self.assertEqual(body["disk"], 60.0)
        self.assertEqual(body["label"], "gamma")
        self.assertEqual(body["image"], "nvidia/cuda:12.4.1-devel-ubuntu22.04")
        self.assertEqual(body["runtype"], "ssh_direc ssh_proxy")
        self.assertIn("/workspace/foundry/pod/start-servers.sh", body["onstart"])
        self.assertEqual(body["env"], {}, "no secrets in the instance definition")

        # --- what ran on the pod, in order
        self.assertEqual(self.commands(), [
            "true",
            "mkdir -p /workspace/foundry",
            "umask 077; cat > /workspace/foundry/.env",
            "bash /workspace/foundry/pod/bootstrap.sh",
            "bash /workspace/foundry/pod/fetch-models.sh -",
            "bash /workspace/foundry/pod/start-servers.sh",
            "bash /workspace/foundry/pod/stop-servers.sh --all",
        ])
        log = self.remote_log()
        scp = [e for e in log if e["tool"] == "scp"]
        self.assertEqual(len(scp), 1)
        self.assertEqual(scp[0]["argv"][-3:], [str(self.root / "pod"), str(self.root / "lib"),
                                               "root@198.51.100.77:/workspace/foundry/"])
        self.assertEqual(scp[0]["argv"][scp[0]["argv"].index("-P") + 1], "40077")
        ssh = next(e for e in log if e["tool"] == "ssh")
        self.assertEqual(ssh["argv"][ssh["argv"].index("-p") + 1], "40077", "the direct SSH port")
        self.assertIn("root@198.51.100.77", ssh["argv"])
        self.assertIn(f"UserKnownHostsFile={self.root / 'keys' / 'known_hosts'}", ssh["argv"])

        # --- the pod's .env: exactly the lines asked for, sent on stdin
        env_write = next(e for e in log if e["argv"][-1].endswith("cat > /workspace/foundry/.env"))
        self.assertEqual(env_write["stdin"], (
            f"POD_KEY={POD_KEY}\n"
            "BRAIN_CTX=262144\n"
            "BRAIN_NP=1\n"
            "VISION_CTX=32768\n"
            "FAST_CTX=32768\n"
            "BRAIN_EXTRA_ARGS=--rope-scaling yarn --rope-scale 2\n"))
        for entry in log:
            self.assertNotIn(POD_KEY, " ".join(entry["argv"]), "secrets never on a command line")
            self.assertNotIn("sk-master", " ".join(entry["argv"]) + entry["stdin"],
                             "the master key never goes to the pod")
        self.assertNotIn(POD_KEY, out)
        self.assertNotIn(VAST_KEY, out)

        # --- the model list goes to the pod on stdin, and nowhere else
        fetch = next(e for e in log if "fetch-models.sh" in e["argv"][-1])
        self.assertIn("acme/big-GGUF   *Q4_K_M*.gguf   brain\n", fetch["stdin"])
        self.assertNotIn("\r", fetch["stdin"])
        self.assertNotIn("acme/", out, "model names are not echoed")

        # --- it ends stopped, and tells you what to add
        self.assertEqual(self.world.puts, [(NEW, "stopped")])
        self.assertEqual(self.world.instances[NEW]["actual_status"], "exited")
        self.assertIn(f'DONE. New pool member "gamma": instance {NEW}', out)
        self.assertIn(f"VAST_POOL={A},{B},{NEW}", out)
        self.assertEqual(set(self.world.auth), {f"Bearer {VAST_KEY}"})
        self.assertEqual((self.root / ".env").read_text().count("VAST_POOL"), 1,
                         ".env is not edited; the id is only printed")

    def test_asks_before_renting(self) -> None:
        code, out = self.run_it(answer="no\n")
        self.assertEqual(code, 1)
        self.assertIn("Not confirmed. Nothing was rented.", out)
        self.assertEqual(self.world.created, [])
        code, out = self.run_it(answer="yes\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.world.created), 1)

    def test_dry_run_rents_nothing(self) -> None:
        code, out = self.run_it("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("> offer 5:", out)
        self.assertIn("Dry run: nothing was rented.", out)
        self.assertEqual(self.world.created, [])
        self.assertEqual(self.remote_log(), [])

    def test_options(self) -> None:
        code, out = self.run_it("--yes", "--disk", "120", "--max-price", "0.36",
                                "--skip-verify", "--keep-running", "--image", "example/cuda:devel")
        self.assertEqual(code, 0, out)
        offer_id, body = self.world.created[0]
        self.assertEqual(offer_id, 3, "offers 4 and 5 are over the price ceiling")
        self.assertEqual((body["disk"], body["image"]), (120.0, "example/cuda:devel"))
        self.assertNotIn("bash /workspace/foundry/pod/start-servers.sh", self.commands())
        self.assertEqual(self.world.puts, [], "-KeepRunning leaves it up")
        self.assertIn("bills until you stop it", out)

    def test_empty_pool(self) -> None:
        self.write_env(VAST_POOL=None, VAST_ID=None)
        code, out = self.run_it("--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.world.created[0][0], 1, "with no members, the cheapest storage wins")
        self.assertIn(f"VAST_POOL={NEW}", out)


class RefusalTests(ProvisionTestCase):
    def nothing_rented(self) -> None:
        self.assertEqual(self.world.created, [])
        self.assertEqual(self.world.puts, [])
        self.assertEqual(self.remote_log(), [])

    def test_no_offer_on_a_different_host(self) -> None:
        self.world.offers = self.world.offers[:2] + self.world.offers[5:]
        code, out = self.run_it("--yes")
        self.assertEqual(code, 1)
        self.assertIn("no suitable offer right now", out)
        self.assertIn("Nothing was rented", out)
        self.nothing_rented()

    def test_running_member_blocks_provisioning(self) -> None:
        self.world.make_running(self.world.instances[A])
        self.world.instances[A]["intended_status"] = "running"
        code, out = self.run_it("--yes")
        self.assertEqual(code, 1)
        self.assertIn("pool member 101 is running", out)
        self.assertIn("-AllowRunningMember", out)
        self.nothing_rented()
        code, out = self.run_it("--yes", "--allow-running-member")
        self.assertEqual(code, 0, out)

    def test_unreadable_member_blocks_provisioning(self) -> None:
        self.world.fail[B] = 500
        code, out = self.run_it("--yes")
        self.assertEqual(code, 1)
        self.assertIn("cannot read pool member 202", out)
        self.assertIn("different host", out)
        self.nothing_rented()

    def test_destroyed_member_is_ignored(self) -> None:
        del self.world.instances[A]
        code, out = self.run_it("--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("member 101: no longer exists", out)
        self.assertEqual(self.world.created[0][0], 1, "alpha's old host is free to use again")

    def test_bad_settings(self) -> None:
        cases = [
            (dict(VAST_API_KEY="${VAST_API_KEY}"), "not set in .env: VAST_API_KEY"),
            (dict(POD_KEY=None), "not set in .env: POD_KEY"),
            (dict(VAST_SSH_KEY=str(self.root / "keys" / "missing")), "SSH key not found"),
            (dict(MODEL_SPECS_FILE=str(self.root / "nowhere.txt")), "model list not found"),
        ]
        for overrides, expected in cases:
            self.write_env(**overrides)
            code, out = self.run_it("--yes")
            self.assertEqual(code, 1, out)
            self.assertIn(expected, out)
            self.nothing_rented()

    def test_bad_model_list(self) -> None:
        (self.root / "models.txt").write_text("acme/big *Q4* brain\nacme/x *Q4* gpu\nnoslash *x* fast\n")
        code, out = self.run_it("--yes")
        self.assertEqual(code, 1)
        self.assertIn("line 2: role must be brain, vision or fast", out)
        self.assertIn("line 3: 'noslash' is not a repo name", out)
        (self.root / "models.txt").write_text("acme/big *Q4* brain\n")
        code, out = self.run_it("--yes")
        self.assertIn("no line for: vision, fast", out)
        self.nothing_rented()

    def test_model_list_path_from_env(self) -> None:
        other = self.root / "elsewhere.txt"
        other.write_text(MODELS)
        (self.root / "models.txt").unlink()
        self.write_env(MODEL_SPECS_FILE=str(other))
        code, out = self.run_it("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn(f"model list: {other} (4 entries)", out)

    def test_bad_member_name(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = pv.main(["--member", "two words", "--root", str(self.root), "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("-Member must be a short label", out.getvalue())


class FailureTests(ProvisionTestCase):
    def test_failed_step_stops_the_instance(self) -> None:
        self.set_rules([["bootstrap.sh", 1]])
        code, out = self.run_it("--yes")
        self.assertEqual(code, 1)
        self.assertIn("ERROR: bootstrap.sh failed", out)
        self.assertEqual(self.world.puts, [(NEW, "stopped")], "no instance is left billing")
        self.assertIn(f"-Member gamma -InstanceId {NEW}", out, "how to continue")
        self.assertNotIn("fetch-models.sh", " ".join(self.commands()))
        self.assertNotIn("DONE.", out)

    def test_failed_verification_stops_the_instance(self) -> None:
        self.set_rules([["start-servers.sh", 1]])
        code, out = self.run_it("--yes")
        self.assertEqual(code, 1)
        self.assertIn("the servers did not all come up healthy", out)
        self.assertIn("bash /workspace/foundry/pod/stop-servers.sh --all", self.commands())
        self.assertEqual(self.world.puts, [(NEW, "stopped")])

    def test_keep_on_failure(self) -> None:
        self.set_rules([["fetch-models.sh", 1]])
        code, out = self.run_it("--yes", "--keep-on-failure")
        self.assertEqual(code, 1)
        self.assertEqual(self.world.puts, [])
        self.assertIn("LEFT RUNNING", out)

    def test_ssh_never_works(self) -> None:
        self.set_rules([["true", 255]])
        code, out = self.run_it("--yes")
        self.assertEqual(code, 1)
        self.assertIn("does not work. Is the public half of", out)
        self.assertEqual(self.world.puts, [(NEW, "stopped")])

    def test_interruptible_instance_is_rejected(self) -> None:
        self.world.new_is_bid = True
        code, out = self.run_it("--yes")
        self.assertEqual(code, 1)
        self.assertIn("interruptible instance, which is not allowed", out)
        self.assertEqual(self.world.puts, [(NEW, "stopped")])
        self.assertEqual(self.remote_log(), [])


class ResumeTests(ProvisionTestCase):
    def test_continue_on_an_existing_instance(self) -> None:
        self.world.instances[NEW] = instance(NEW, "gamma", 910, 91)
        code, out = self.run_it("--instance-id", NEW)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.world.searches, [], "no new search")
        self.assertEqual(self.world.created, [], "no new rental")
        self.assertEqual(self.world.puts, [(NEW, "running"), (NEW, "stopped")])
        self.assertIn("bash /workspace/foundry/pod/bootstrap.sh", self.commands())
        self.assertIn("on-start script is not the Foundry one", out)
        self.assertIn(f"VAST_POOL={A},{B},{NEW}", out)

    def test_instance_on_a_members_host_is_refused(self) -> None:
        self.world.instances[NEW] = instance(NEW, "gamma", 500, 55)
        code, out = self.run_it("--instance-id", NEW)
        self.assertEqual(code, 1)
        self.assertIn("same host as an existing pool member", out)
        self.assertEqual(self.world.puts, [])

    def test_repairing_an_existing_member(self) -> None:
        code, out = self.run_it("--instance-id", B)
        self.assertEqual(code, 0, out)
        self.assertIn(f"VAST_POOL={A},{B}", out)
        self.assertNotIn(f"{B},{B}", out)


class OfferFilterTests(unittest.TestCase):
    def pick(self, offers, **kwargs):
        options = dict(gpu="RTX A6000", disk=60, min_reliability=0.98, max_price=1.0,
                       hosts={500}, machines={50})
        options.update(kwargs)
        return pv.filter_offers(offers, **options)

    def test_order_and_rules(self) -> None:
        good, dropped = self.pick(World().offers, hosts={500, 600}, machines={50, 60})
        self.assertEqual([o["id"] for o in good], [5, 4, 3])
        self.assertEqual(dropped["same host as an existing pool member"], 2)
        self.assertEqual(dropped["interruptible offer"], 1)
        self.assertEqual(dropped["reliability too low"], 1)
        self.assertEqual(dropped["different GPU"], 1)
        self.assertEqual(dropped["over $1.00/h"], 1)

    def test_edge_cases(self) -> None:
        ok = offer(1, 800, 80, 0.1, 0.4)
        self.assertEqual(len(self.pick([ok])[0]), 1)
        self.assertEqual(len(self.pick([dict(ok, gpu_name="RTX_A6000")])[0]), 1, "underscore form")
        self.assertEqual(self.pick([dict(ok, reliability2=0.98)])[0], [], "must be above 0.98")
        self.assertEqual(self.pick([dict(ok, num_gpus=2)])[0], [])
        self.assertEqual(self.pick([dict(ok, disk_space=40)])[0], [])
        self.assertEqual(self.pick([dict(ok, host_id=None)])[0], [], "unknown host is not trusted")
        self.assertEqual(self.pick([dict(ok, machine_id=50)])[0], [], "same machine, other host id")
        self.assertEqual(len(self.pick([dict(ok, dph_total=5.0)], max_price=0)[0]), 1, "0 = no ceiling")

    def test_ssh_endpoint_matches_the_cli_rule(self) -> None:
        inst = instance("1", "x", 1, 1)
        self.assertEqual(pv.ssh_endpoint(inst), ("ssh7.vast.ai", 30077, False))
        inst["ports"] = {"22/tcp": [{"HostPort": "41000"}]}
        self.assertEqual(pv.ssh_endpoint(inst), ("198.51.100.77", 41000, True))
        self.assertIsNone(pv.ssh_endpoint({"ssh_host": "bad host", "ssh_port": 22}))


if __name__ == "__main__":
    unittest.main()

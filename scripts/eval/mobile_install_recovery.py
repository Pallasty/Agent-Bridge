#!/usr/bin/env python3
"""Offline stdio regression for mobile_health.install_check, with an isolated fake ADB.

Run with --binary /absolute/path/to/agent-bridge. Uses private HOME, database
and PATH, no desktop session, devices, network models or real Android tools.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import selectors
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

Json = dict[str, Any]
PACKAGE = "org.example.pending"
SERIAL = "AB-FIXTURE-1"
EXPECTED = ["-s", SERIAL, "shell", "cmd", "package", "list", "packages",
            "--user", "10", "--show-versioncode", PACKAGE]
FAKE_ADB = r"""
import json
import os
import sys
import time
from pathlib import Path

root = Path(__file__).parent
data = json.loads((root / "reply").read_text())
with (root / "calls").open("a") as out:
    print(json.dumps({"args": sys.argv[1:], "pid": os.getpid()}), file=out)
if sys.argv[1:] != data["expected"]:
    sys.exit(40)
time.sleep(data["delay"])
print(data["stdout"])
print(data["stderr"], file=sys.stderr, end="")
sys.exit(data["code"])
"""


def require(ok: bool, message: str) -> None:
    """Check even under python -O."""
    if not ok:
        raise AssertionError(message)


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def calls(root: Path) -> list[Json]:
    return [json.loads(line) for line in (root / "calls").read_text().splitlines()]


def reply(root: Path, stdout: str = f"package:{PACKAGE} versionCode:42",
          *, stderr: str = "", code: int = 0, delay: float = 0) -> None:
    (root / "reply").write_text(compact(dict(
        stdout=stdout, stderr=stderr, code=code, delay=delay, expected=EXPECTED,
    )))


class Client:
    """Send one outstanding request per server process."""

    def __init__(self, child: subprocess.Popen[bytes]) -> None:
        self.child = child
        self.sequence = 0

    def send(self, method: str, params: Json, *, notification: bool = False) -> None:
        data: Json = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            self.sequence += 1
            data["id"] = self.sequence
        if not self.child.stdin:
            raise RuntimeError("MCP stdin unavailable")
        self.child.stdin.write((compact(data) + "\n").encode())
        self.child.stdin.flush()

    def receive(self) -> Json:
        stream = self.child.stdout
        if not stream:
            raise RuntimeError("MCP stdout unavailable")
        with selectors.DefaultSelector() as sel:
            sel.register(stream, selectors.EVENT_READ)
            require(bool(sel.select(timeout=20)), "MCP response timed out")
            data = json.loads(stream.readline())
        require(data.get("id") == self.sequence and "result" in data,
                f"unexpected MCP response {str(data)[:500]}")
        return data["result"]

    def start(self, tool: str, args: Json) -> None:
        self.send("tools/call", {"name": tool, "arguments": args})

    def result(self, *, rejected: bool = False) -> Json:
        result = self.receive()
        require(bool(result.get("isError")) == rejected, f"unexpected tool result {str(result)[:500]}")
        if rejected:
            return result
        if "structuredContent" in result:
            return result["structuredContent"]
        return json.loads(result["content"][0]["text"])

    def call(self, tool: str, args: Json, *, rejected: bool = False) -> Json:
        self.start(tool, args)
        return self.result(rejected=rejected)


@contextmanager
def mcp(binary: Path, root: Path, *, shell: bool = True) -> Iterator[Client]:
    env = {
        "PATH": str(root), "HOME": str(root), "TMPDIR": str(root),
        "XDG_CONFIG_HOME": str(root), "XDG_STATE_HOME": str(root), "XDG_DATA_HOME": str(root),
        "XDG_CACHE_HOME": str(root), "AGENT_BRIDGE_DB": str(root / "state.db"),
        "AGENT_BRIDGE_HEADLESS": "1", "AGENT_BRIDGE_EMBED_BACKEND": "hash",
        "AGENT_BRIDGE_TOOLSET": "codex-voice",
        "AGENT_BRIDGE_ADB": str(root / "adb"), "ADB": str(root / "adb"),
        "AB_ALLOW_SHELL_EXEC": "1" if shell else "0",
    }
    with (root / "stderr").open("ab") as log:
        child = subprocess.Popen([str(binary), "mcp"], cwd=root, env=env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=log)
        try:
            client = Client(child)
            client.send("initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "install-recovery-regression", "version": "1"},
            })
            client.receive()
            client.send("notifications/initialized", {}, notification=True)
            yield client
        finally:
            if child.stdin:
                child.stdin.close()
            try:
                child.wait(timeout=12)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise
            finally:
                if child.stdout:
                    child.stdout.close()
            require(child.returncode == 0, "MCP exit failure: " + (root / "stderr").read_text()[-500:])


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def guard_saved(client: Client, location: Json, args: Json) -> None:
    saved = client.call("work_memory", {"op": "save", **location, "content": compact(args)})
    require(saved.get("saved") is True and not saved.get("truncated"), str(saved)[:450])


def cue(client: Client, root: Path, *, query: str = "") -> str:
    """Check the actual startup view without loading a device or the full slot."""
    before = calls(root)
    params: Json = {"cwd": str(root), "limit": 5, "frontend": "cursor"}
    if query:
        params["query"] = query
    client.start("session_bootstrap", params)
    result = client.receive()
    text = result["content"][0]["text"]
    require(calls(root) == before, "bootstrap started a device operation")
    require(SERIAL not in text and PACKAGE not in text, "raw target leaked into bootstrap")
    lines = [line for line in text.splitlines() if "[work_memory]" in line and "pending." in line]
    require(len(lines) == 1, f"expected one task cue, got {len(lines)}")
    return lines[0]


def wait_for_read(root: Path, prior: int) -> int:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        invocation = calls(root)
        if len(invocation) == prior + 1:
            return invocation[-1]["pid"]
        time.sleep(0.01)
    raise AssertionError("expected one in-flight fixture query")


def check_stopped(pid: int) -> None:
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.01)
    raise AssertionError("ADB fixture still running after read was cancelled")


def run(binary: Path, root: Path) -> Json:
    fixture = root / "adb"
    fixture.write_text("#!" + sys.executable + "\n" + FAKE_ADB)
    fixture.chmod(0o700)
    (root / "calls").touch()
    args = {"serial": SERIAL, "package": PACKAGE, "timeout_ms": 5000,
            "install_check": {"operation_id": "pending.1", "version_code": 42, "user_id": 10}}
    location = {"cwd": str(root), "slot": "pending-install"}
    guarded = copy.deepcopy(args)
    guarded["install_check"]["guard"] = {**location, "expires_at_unix_ms": now_ms() + 180_000}
    cases: list[Json] = []
    ids: set[str] = set()

    def verify(name: str, result: Json, expected: str, reads: int) -> None:
        observed = result["observation"]
        proof = result["verification"]
        recovery = result["recovery"]
        require(result["status"] == expected and observed["adb_reads"] == reads, str(result))
        require(result["serial"] == SERIAL and result["user_id"] == 10
                and result["package"] == PACKAGE, "target changed")
        require(recovery["next_check"] == {
            "matched": "return_to_task", "unmet": "check_original_install_result",
            "unknown": "reconcile_observation", "withdrawn": "stop",
        }[expected], "wrong next check")
        require(proof["verified"] == (expected == "matched")
                and proof["causal_attribution"] == "unknown"
                and proof["task_completion_verified"] is False, str(proof))
        require(recovery["repeat_action"] is False and recovery["grants_authority"] is False
                and recovery["repeat_prompt"] is False,
                str(recovery))
        require(observed["read_id"] not in ids, "replayed observation")
        ids.add(observed["read_id"])
        require(".beta" not in compact(result) and "PRIVATE" not in compact(result),
                "unrelated output leaked")
        cases.append({"case": name, "status": expected, "reason": result["reason"],
                      "next": recovery["next_check"], "reads": reads,
                      "elapsed_ms": observed["elapsed_ms"], "result_bytes": len(compact(result).encode())})

    with mcp(binary, root) as first:
        first.send("tools/list", {})
        tools = {t["name"]: t for t in first.receive()["tools"]}
        require("work_memory" in tools and "mobile_health" in tools, "missing Codex tools")
        schema = tools["mobile_health"]["inputSchema"]["properties"]["install_check"]
        require(schema["properties"]["version_code"]["maximum"] == (1 << 53) - 1, "max version")
        reply(root)
        verify("exact", first.call("mobile_health", args), "matched", 1)
        guard_saved(first, location, guarded)
    with mcp(binary, root) as fresh:
        boot = cue(fresh, root)
        require("mobile_health.install_check" in boot and "勿重装" in boot, "missing recovery cue")
        require("mobile_health.install_check" in cue(fresh, root, query="pending install"),
                "targeted bootstrap omitted pending install")
        stored = fresh.call("work_memory", {"op": "get", **location})
        require(json.loads(stored["content"]) == guarded, "lost task during restart")
        verify("restart", fresh.call("mobile_health", guarded), "matched", 1)
        for name, text, status in [
            ("sibling", f"package:{PACKAGE}.beta versionCode:42", "unmet"),
            ("wrong_version", f"package:{PACKAGE} versionCode:41", "unmet"),
            ("missing", "", "unmet"),
            ("unavailable_version", f"package:{PACKAGE}", "unknown"),
            ("duplicate", f"package:{PACKAGE} versionCode:42\n" * 2, "unknown"),
            ("garbled", "PRIVATE error", "unknown"),
        ]:
            reply(root, text)
            verify(name, fresh.call("mobile_health", guarded), status, 1)
        reply(root, stderr="PRIVATE warning")
        verify("stderr", fresh.call("mobile_health", args), "unknown", 1)
        reply(root, code=1)
        verify("failure", fresh.call("mobile_health", args), "unknown", 1)

        reply(root, delay=8)
        verify("timeout", fresh.call("mobile_health", {**args, "timeout_ms": 1000}), "unknown", 1)
        check_stopped(calls(root)[-1]["pid"])
        prior = len(calls(root))
        invalid = [{**args, "include_ui": True}, {**args, "install_check": None},
                   {**args, "serial": ""}, {**args, "package": "org.bad;echo"},
                   {**args, "install_check": {"version_code": 42, "user_id": 10}},
                   {"serial": SERIAL, "package": PACKAGE, "install_chek": args["install_check"]}]
        for bad in invalid:
            fresh.call("mobile_health", bad, rejected=True)
        require(len(calls(root)) == prior, "invalid request reached ADB")

        changed = copy.deepcopy(guarded)
        changed["install_check"]["version_code"] = 43
        verify("stale_target", fresh.call("mobile_health", changed), "withdrawn", 0)
        expired = copy.deepcopy(guarded)
        expired["install_check"]["guard"]["expires_at_unix_ms"] = now_ms() - 1
        guard_saved(fresh, location, expired)
        require("过期" in cue(fresh, root), "expired recovery cue was not stopped")
        verify("expired", fresh.call("mobile_health", expired), "withdrawn", 0)
        require(len(calls(root)) == prior, "expired or mismatched request reached ADB")

        reply(root, f"package:{PACKAGE} versionCode:41")
        for state, marker in [("awaiting_reply", "已提问"), ("replied", "已答复"),
                              ("taken_over", "已接管")]:
            held = copy.deepcopy(guarded)
            held["install_check"]["guard"]["user_state"] = state
            guard_saved(fresh, location, held)
            line = cue(fresh, root)
            require(marker in line, "lost interaction state")
            takeover = state == "taken_over"
            require(("mobile_health.install_check" in line) != takeover, "wrong takeover cue")
            result = fresh.call("mobile_health", held)
            verify(state, result, "withdrawn" if takeover else "unmet", 0 if takeover else 1)
            require(result["recovery"]["user_state"] == state, "lost handoff")
            verify("old_" + state, fresh.call("mobile_health", guarded), "withdrawn", 0)

        reply(root, delay=8)
        with mcp(binary, root) as owner:
            for name in ("cancel", "replace_goal", "new_operation", "takeover", "deadline"):
                current = copy.deepcopy(guarded)
                current["install_check"]["operation_id"] = "pending." + name
                if name == "deadline":
                    current["install_check"]["guard"]["expires_at_unix_ms"] = now_ms() + 750
                guard_saved(owner, location, current)
                prior = len(calls(root))
                fresh.start("mobile_health", current)
                pid = wait_for_read(root, prior)
                if name == "cancel":
                    deleted = owner.call("work_memory", {"op": "clear", **location})
                    require(deleted["deleted"] is True, str(deleted))
                elif name == "replace_goal":
                    revised = copy.deepcopy(current)
                    revised["install_check"]["version_code"] = 43
                    guard_saved(owner, location, revised)
                elif name == "new_operation":
                    revised = copy.deepcopy(current)
                    revised["install_check"]["operation_id"] += ".new"
                    guard_saved(owner, location, revised)
                elif name == "takeover":
                    revised = copy.deepcopy(current)
                    revised["install_check"]["guard"]["user_state"] = "taken_over"
                    guard_saved(owner, location, revised)
                verify(name, fresh.result(), "withdrawn", 1)
                check_stopped(pid)
                verify(name + "_replay", fresh.call("mobile_health", current), "withdrawn", 0)

    with mcp(binary, root, shell=False) as denied:
        prior = len(calls(root))
        denied.call("mobile_health", args, rejected=True)
        require(len(calls(root)) == prior, "shell policy bypassed")
    recorded = calls(root)
    require(len(recorded) == sum(case["reads"] for case in cases), "extra ADB command")
    require(all(item["args"] == EXPECTED for item in recorded), "unexpected ADB arguments")
    return {
        "profile": "codex-voice", "tool_count": len(tools), "cases": cases,
        "rejected_inputs": len(invalid), "denied_calls": 1,
        "exact_queries": len(recorded), "other_commands": 0, "guard_content_bytes": len(compact(guarded).encode()),
        "install_check_schema_bytes": len(compact(schema).encode()),
        "bootstrap_cue_chars": len(boot), "bootstrap_cue_bytes": len(boot.encode()),
        "note": "Synthetic, no task completion, causal credit, or user time savings measured.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="ab-install-fixture-") as directory:
        root = Path(directory)
        print(json.dumps(run(binary, root), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

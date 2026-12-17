#!/usr/bin/env python3
"""Replay a selected work-memory slot against isolated AB processes, with no real ADB.

Use --binary PATH [--previous PATH]. A previous build should support
mobile_health.install_check and work_memory.get. It need not provide focus.
Count actual text and JSON-RPC bytes, not tokens or the host's model bill.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from mobile_install_recovery import (
    PACKAGE,
    SERIAL,
    Client,
    calls,
    compact,
    guard_saved,
    mcp,
    now_ms,
    require,
)

Json = dict[str, Any]
SLOT = "resume"
SUMMARY = "Verify the same package and version for Android user 0."
NEXT = "Check the result first. Do not reinstall or treat the package as full task completion."
EVIDENCE = "Fixture transcript line. The package action timed out. Do not replay it.\n"


def metered(client: Client, arguments: Json) -> tuple[Json, Json]:
    """Measure the exact request + reply lines, including JSON-RPC wrapping."""
    # The existing Client writes compact JSON and one LF. Use the same request
    # and capture the raw line before decoding to include escaping/metadata.
    import selectors

    seq = client.sequence + 1
    packet = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": "work_memory", "arguments": arguments},
        "id": seq,
    }
    request_bytes = len(compact(packet).encode()) + 1
    started = time.monotonic_ns()
    client.start("work_memory", arguments)
    stream = client.child.stdout
    if not stream:
        raise RuntimeError("missing MCP stdout")
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        require(bool(selector.select(timeout=15)), "missing reply")
        payload = stream.readline()
    elapsed = (time.monotonic_ns() - started) // 1000
    wire = json.loads(payload)
    require(wire.get("id") == seq and "result" in wire, "invalid reply")
    result = wire["result"]
    require(not result.get("isError"), str(result)[:350])
    text = result["content"][0]["text"]
    value = json.loads(text)
    if arguments["op"] == "focus":
        meter = value["meter"]
        require(
            meter["response_utf8"] == len(text.encode()) <= arguments.get("max_bytes", 1024),
            "response text meter/budget mismatch",
        )
        require(
            value["grants_authority"] is False
            and meter["tokens"] is None
            and meter["cost"] is None,
            "unsupported claims",
        )
    return value, {
        "request_bytes": request_bytes,
        "reply_bytes": len(payload),
        "roundtrip_bytes": request_bytes + len(payload),
        "text_bytes": len(text.encode()),
        "roundtrip_us": elapsed,
    }


def spec(client: Client) -> Json:
    client.send("tools/list", {})
    all_tools = client.receive()["tools"]
    registry = {s["name"]: s for s in all_tools}
    props = registry["work_memory"]["inputSchema"]["properties"]
    readers = registry["mobile_health"]["inputSchema"]["properties"]["install_check"]["properties"]
    return {
        "count": len(all_tools),
        "names": sorted(registry),
        "focus": "focus" in props["op"]["enum"],
        "legacy": "checkin_v1" in readers.get("reader", {}).get("enum", []),
        "tool_json_utf8": len(compact(all_tools).encode()),
        "memory_json_utf8": len(compact(registry["work_memory"]).encode()),
    }


# Emit the exact wire data. A synthesized final newline would hide a
# truncated response, and two newlines would change the record count.
PACKAGE_READER = r"""
import json
import sys
from pathlib import Path
root = Path(__file__).parent
with (root/"calls").open("a") as out:
    print(json.dumps({"args":sys.argv[1:]}), file=out)
data = json.loads((root/"reply").read_text())
if sys.argv[1:] != data["expected"]:
    raise SystemExit(40)
sys.stdout.write(data["stdout"])
"""


def setup(root: Path) -> Json:
    fake = root / "adb"
    fake.write_text("#!" + sys.executable + "\n" + PACKAGE_READER)
    fake.chmod(0o700)
    (root / "calls").touch()
    return {"cwd": str(root), "slot": SLOT}


def save(client: Client, loc: Json, lines: int) -> None:
    data = {
        "op": "save",
        **loc,
        "status": "waiting",
        "summary": SUMMARY,
        "next_step": NEXT,
        "files": ["local-verification.md"],
    }
    if lines:
        data["evidence"] = EVIDENCE.strip() if lines == 1 else (EVIDENCE * lines).strip()
    receipt = client.call("work_memory", data)
    require(receipt.get("saved") and not receipt["truncated"], "lost source input")


def complete_focus(client: Client, loc: Json, **options: Any) -> Json:
    return metered(client, {"op": "focus", **loc, **options})[0]


def measure(binary: Path, previous: Path, root: Path, lines: int) -> Json:
    loc = setup(root)
    with mcp(previous, root) as initial:
        save(initial, loc, lines)
    with mcp(previous, root) as old:
        full, original = metered(old, {"op": "get", **loc})
        require(
            SUMMARY in full["content"] and NEXT in full["content"], "missing original objective"
        )
    with mcp(binary, root) as current:
        before = current.call("work_memory", {"op": "get", **loc})
        first, focused = metered(current, {"op": "focus", **loc})
        require(
            first["status"] == "ready"
            and first["data"]["summary"] == SUMMARY
            and first["data"]["next_step"] == NEXT
            and first["data"]["state"] == "waiting"
            and first["data"]["has_files"]
            and first["data"]["has_evidence"] == bool(lines),
            "cue lost important detail",
        )
        require(
            "Fixture transcript" not in compact(first)
            and "local-verification" not in compact(first),
            "loaded details too early",
        )
        revision = first["revision"]
        files, expanded = metered(
            current, {"op": "focus", **loc, "part": "files", "revision": revision}
        )
        require(files["data"] == "- local-verification.md", "wrong file list")
        evidence = complete_focus(current, loc, part="evidence", revision=revision, max_bytes=32768)
        if lines:
            require(evidence["data"] == (EVIDENCE * lines).strip(), "wrong evidence")
        else:
            require(evidence["status"] == "no_part", "invented missing evidence")
        entire, all_metrics = metered(
            current,
            {"op": "focus", **loc, "part": "content", "revision": revision, "max_bytes": 32768},
        )
        require(
            entire["data"] == full["content"]
            and first["meter"]["source_utf8"] == len(full["content"].encode()),
            "source changed",
        )
        after = current.call("work_memory", {"op": "get", **loc})
        require(
            before["content"] == after["content"]
            and after["access_count"] == before["access_count"] + 1,
            "focus wrote the record or changed recall counters",
        )
        require(not calls(root), "reading accessed ADB")
    return {
        "log_lines": lines,
        "source_utf8": first["meter"]["source_utf8"],
        "previous_get": original,
        "cue": focused,
        "files": expanded,
        "all": all_metrics,
        "cue_delta": focused["roundtrip_bytes"] - original["roundtrip_bytes"],
        "cue_then_files_delta": focused["roundtrip_bytes"]
        + expanded["roundtrip_bytes"]
        - original["roundtrip_bytes"],
        "cue_then_full_delta": focused["roundtrip_bytes"]
        + all_metrics["roundtrip_bytes"]
        - original["roundtrip_bytes"],
    }


def changes(binary: Path, root: Path) -> list[str]:
    loc = setup(root)
    passed = []
    with mcp(binary, root) as source:
        save(source, loc, 5)
        for idx in range(8):
            source.call(
                "work_memory",
                {
                    "op": "save",
                    **loc,
                    "slot": f"other-{idx}",
                    "summary": "Decoy",
                    "next_step": "Decoy, never show",
                },
            )
    with mcp(binary, root) as current, mcp(binary, root) as editor:
        focus = complete_focus(current, loc)
        require(focus["data"]["next_step"] == NEXT and "Decoy" not in compact(focus), "wrong lane")
        passed.append("known_slot_among_eight_others")
        old = focus["revision"]
        save(editor, loc, 6)
        stale = complete_focus(current, loc, part="evidence", revision=old)
        require(
            stale["status"] == "changed" and not stale.get("data") and not stale.get("revision"),
            "stale expansion disclosed content",
        )
        passed.append("parallel_change")
        updated = complete_focus(current, loc)
        require(updated["revision"] != old, "cue revision did not include evidence")
        passed.append("reread_after_change")
        editor.call("work_memory", {"op": "clear", **loc})
        gone = complete_focus(current, loc, part="content", revision=updated["revision"])
        require(gone["status"] == "unavailable" and not gone.get("data"), "cleared row returned")
        passed.append("cleared")
        editor.call("work_memory", {"op": "save", **loc, "content": "private raw note"})
        opaque = complete_focus(current, loc)
        require(
            opaque["status"] == "unstructured" and "private raw" not in compact(opaque),
            "raw prefix leaked",
        )
        reveal = complete_focus(current, loc, part="content", revision=opaque["revision"])
        require(reveal["data"] == "private raw note", "explicit recovery failed")
        passed.append("unstructured_explicit_only")
        editor.call(
            "work_memory",
            {"op": "save", **loc, "summary": "隐私🌳" * 240, "next_step": "Never act."},
        )
        small = complete_focus(current, loc, max_bytes=512)
        require(
            small["status"] == "over_budget"
            and not small.get("data")
            and small["meter"]["required_utf8"] > 512,
            "partial warning or missing limit",
        )
        large = complete_focus(current, loc, revision=small["revision"], max_bytes=4096)
        require(large["data"]["next_step"] == "Never act.", "larger retry did not preserve warning")
        passed.append("budget_retry")
        editor.call("work_memory", {"op": "save", **loc, "status": "done", "summary": "closed"})
        require(
            complete_focus(current, loc)["status"] == "unavailable", "terminal item was restored"
        )
        passed.append("terminal")
        owner = {**loc, "session_id": "A/B"}
        save(editor, owner, 0)
        require(complete_focus(current, owner)["status"] == "ready", "missed owner")
        for other in [{**owner, "session_id": "a-b"}, loc, {**owner, "cwd": str(root / "child")}]:
            require(
                complete_focus(current, other)["status"] == "unavailable", "wrong scope or alias"
            )
        passed.append("owner_and_project")
        for field in [
            {"part": "content"},
            {"revision": "f"},
            {"max_bytes": 7},
            {"part": "anything"},
            {"session_id": None},
            {"key": "work_memory_x"},
            {"content": "write"},
            {"slot": "A/B"},
        ]:
            current.call("work_memory", {"op": "focus", **loc, **field}, rejected=True)
        current.call("work_memory", {"op": "clear", **owner, "revision": "f" * 64}, rejected=True)
        require(complete_focus(current, owner)["status"] == "ready", "wrong operation mutated slot")
        passed.append("invalid_inputs")
        require(not calls(root), "scratchpad access started an adb action")
    return passed


def mobile(binary: Path, root: Path) -> list[str]:
    loc = setup(root)
    passed = []
    request = {
        "serial": SERIAL,
        "package": PACKAGE,
        "timeout_ms": 3000,
        "install_check": {
            "operation_id": "pending.1",
            "version_code": 25,
            "user_id": 0,
            "reader": "checkin_v1",
            "guard": {**loc, "expires_at_unix_ms": now_ms() + 60000},
        },
    }
    command = ["-s", SERIAL, "shell", "dumpsys", "package", "--checkin", PACKAGE]
    header = f"vers,1\npkg,{PACKAGE},1000,25,1,2,?\n"
    yes = header + "pkg-usr,0,IbsL,0,?\n"
    with mcp(binary, root) as first:
        guard_saved(first, loc, request)
    with mcp(binary, root) as nxt, mcp(binary, root) as owner:
        listing = nxt.call("work_memory", {"op": "list", "cwd": str(root), "compact": True})
        require(
            len(listing["rows"]) == 1
            and "勿重装" in listing["rows"][0]["snippet"]
            and SERIAL not in compact(listing)
            and PACKAGE not in compact(listing)
            and listing["rows"][0]["truncated"]
            and not calls(root),
            "compact discovery leaked the raw install target",
        )
        passed.append("compact_discovery")
        receipt = complete_focus(nxt, loc)
        require(
            receipt["status"] == "ready"
            and "pending.1" in compact(receipt)
            and SERIAL not in compact(receipt)
            and PACKAGE not in compact(receipt)
            and receipt["data"]["repeat_action"] is False,
            "unsafe cue",
        )
        expanded = complete_focus(nxt, loc, part="content", revision=receipt["revision"])
        require(json.loads(expanded["data"]) == request and not calls(root), "guard changed")
        passed.append("guarded_restart")
        for name, raw, expected in [
            ("only_header", "vers,1\n", "unknown"),
            ("exact", yes, "matched"),
            ("wrong_version", yes.replace(",25,", ",26,"), "unmet"),
            ("user_not_installed", yes.replace("IbsL", "ibsL"), "unmet"),
            ("other_user", yes.replace("usr,0", "usr,1"), "unknown"),
            ("sibling", yes.replace(PACKAGE, PACKAGE + ".beta"), "unknown"),
            ("disabled_hidden", yes.replace("pkg,", "dis,"), "unknown"),
            ("duplicate_user", yes + "pkg-usr,0,IbsL,0,?\n", "unknown"),
            ("mixed_warning", yes + "warning\n", "unknown"),
            ("missing_final_lf", yes.rstrip(), "unknown"),
            ("legacy_denied", "Permission Denial\n", "unknown"),
        ]:
            data = {"expected": command, "stdout": raw}
            (root / "reply").write_text(compact(data))
            count = len(calls(root))
            result = nxt.call("mobile_health", request)
            require(
                result["status"] == expected
                and result["verification"]["verified"] == (expected == "matched")
                and not result["verification"]["task_completion_verified"]
                and result["verification"]["causal_attribution"] == "unknown"
                and result["observation"]["reader"] == "checkin_v1"
                and result["recovery"]["repeat_action"] is False
                and len(calls(root)) == count + 1
                and calls(root)[-1]["args"] == command,
                name,
            )
            passed.append(name)
        prior = len(calls(root))
        for label in ["taken_over", "expired", "replied"]:
            check = request["install_check"]
            check["operation_id"] = "pending." + label
            state = "taken_over" if label == "taken_over" else "replied"
            check["guard"] = {
                **loc,
                "expires_at_unix_ms": now_ms() + (-100 if label == "expired" else 60000),
                "user_state": state,
            }
            guard_saved(owner, loc, request)
            short = complete_focus(nxt, loc)
            full = complete_focus(nxt, loc, part="content", revision=short["revision"])
            if label == "replied":
                require(
                    short["status"] == "ready" and "独立核查" in compact(short),
                    "reply changed effect",
                )
            else:
                for view in (short, full):
                    require(
                        view["status"] == "withdrawn"
                        and SERIAL not in compact(view)
                        and PACKAGE not in compact(view),
                        "withdrawn read exposed target",
                    )
                require(nxt.call("mobile_health", request)["status"] == "withdrawn", label)
            passed.append(label)
        require(len(calls(root)) == prior, "withdrawal or a reply started an action")
        nxt.call(
            "mobile_health",
            {**request, "install_check": {**check, "reader": "auto"}},
            rejected=True,
        )
        require(len(calls(root)) == prior, "reader fallback")
    return passed


def run(binary: Path, old: Path) -> Json:
    with tempfile.TemporaryDirectory(prefix="ab-focus-") as tmp:
        tmpdir = Path(tmp)

        def fresh(name: str) -> Path:
            root = tmpdir / name
            root.mkdir(mode=0o700)
            return root

        previous_home, current_home = fresh("old"), fresh("new")
        # Tool exposure depends on ADB availability. Both manifests must see
        # the same isolated stub before the MCP server initializes.
        setup(previous_home)
        setup(current_home)
        with mcp(old, previous_home) as a, mcp(binary, current_home) as b:
            before, after = spec(a), spec(b)
            require(after["focus"] and after["legacy"], "missing declaration")
            require(before.pop("names") == after.pop("names"), "unexpected change to tool names")
        sizes = [measure(binary, old, fresh(f"s-{n:03}"), n) for n in (0, 1, 4, 16, 64, 128)]
        return {
            "isolated": True,
            "profile": "codex-voice",
            "before": before,
            "after": after,
            "costs": sizes,
            "memory_cases": changes(binary, fresh("mem")),
            "mobile_cases": mobile(binary, fresh("mobile")),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    new = args.binary.resolve(strict=True)
    previous = args.previous.resolve(strict=True) if args.previous else new
    print(json.dumps(run(new, previous), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

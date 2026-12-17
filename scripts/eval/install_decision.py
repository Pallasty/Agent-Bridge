#!/usr/bin/env python3
"""Replay opt-in install decisions through isolated AB processes and a fake ADB.

Usage: python3 -B scripts/eval/install_decision.py --binary /path/to/agent-bridge
       [--previous /path/to/earlier/build]. No phone, network, installer or model.
"""

from __future__ import annotations

import argparse
import copy
import json
import sqlite3
import sys
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

from mobile_install_recovery import (
    EXPECTED,
    FAKE_ADB,
    PACKAGE,
    SERIAL,
    Client,
    calls,
    check_stopped,
    compact,
    guard_saved,
    mcp,
    now_ms,
    reply,
    require,
    wait_for_read,
)
from work_memory_focus import complete_focus

Json = dict[str, Any]
MOBILE = "mobile_health"
MEMORY = "work_memory"
CHECKIN = ["-s", SERIAL, "shell", "dumpsys", "package", "--checkin", PACKAGE]


def target(
    root: Path,
    name: str,
    host: str = "unknown",
    state: str = "unspecified",
    **overrides: Any,
) -> Json:
    decision = {
        "host": host,
        "read_allowed": True,
        "if_match": "return_to_task",
        "if_unmet": "review_install",
        **overrides,
    }
    guard = {
        "cwd": str(root),
        "slot": "pending",
        "user_state": state,
        "expires_at_unix_ms": now_ms() + 90_000,
        "decision": decision,
    }
    return {
        "serial": SERIAL,
        "package": PACKAGE,
        "timeout_ms": 4500,
        "install_check": {
            "operation_id": "task." + name,
            "user_id": 10,
            "version_code": 42,
            "guard": guard,
        },
    }


def address(args: Json) -> Json:
    g = args["install_check"]["guard"]
    return {"slot": g["slot"], "cwd": g["cwd"]}


def preview(client: Client, args: Json, reason: str, next_step: str) -> Json:
    row = complete_focus(client, address(args))
    require(row["status"] == "ready", str(row))
    require(
        not row["grants_authority"] and not row["data"]["repeat_action"],
        "unsafe advice",
    )
    text = compact(row)
    require(PACKAGE not in text and SERIAL not in text, "target in preview")
    d = row["data"]["decision"]
    require(d["reason"] == reason and d["next_check"] == next_step, str(d))
    require(
        not d["repeat_prompt"] and not d["task_completion_verified"], "unsafe preview"
    )
    return row


def check(
    answer: Json,
    status: str,
    reads: int,
    next_step: str | None = None,
    reason: str | None = None,
) -> None:
    require(
        answer["status"] == status and answer["observation"]["adb_reads"] == reads,
        str(answer),
    )
    if next_step is not None:
        require(answer["recovery"]["next_check"] == next_step, str(answer))
    if reason is not None:
        require(answer["reason"] == reason, str(answer))
    proof = answer["verification"]
    require(
        not proof["task_completion_verified"]
        and proof["causal_attribution"] == "unknown",
        "false completion",
    )
    require(proof["verified"] == (status == "matched"), "old evidence replayed")
    require(
        not any(
            answer["recovery"][k]
            for k in ("repeat_action", "repeat_prompt", "grants_authority")
        ),
        "unsafe action",
    )
    if status in ("skipped", "unknown", "withdrawn"):
        require(answer["observed_version_code"] is None, "unexpected disclosed version")


def supports(client: Client) -> Json:
    client.send("tools/list", {})
    tools = client.receive()["tools"]
    schemas = {t["name"]: t["inputSchema"]["properties"] for t in tools}
    check_schema = (
        schemas.get(MOBILE, {}).get("install_check", {}).get("properties", {})
    )
    fields = (
        check_schema.get("guard", {})
        .get("properties", {})
        .get("decision", {})
        .get("required", [])
    )
    return {
        "count": len(tools),
        "schema_bytes": len(compact(tools).encode()),
        "declared": set(fields) == {"host", "read_allowed", "if_match", "if_unmet"}
        and "focus" in schemas.get(MEMORY, {}).get("op", {}).get("enum", []),
    }


def negative_cases(client: Client, root: Path) -> list[Json]:
    cases = []
    matrix = [
        ("cancel", "cancelled", "unspecified", {}, "installer_cancelled", "stop"),
        ("failure", "failed", "unspecified", {}, "installer_failed", "stop"),
        (
            "conflict",
            "conflict",
            "unspecified",
            {},
            "conflicting_report",
            "main_review",
        ),
        (
            "host",
            "already_checked",
            "unspecified",
            {},
            "host_has_result",
            "review_previous",
        ),
        ("pending", "pending", "unspecified", {}, "installer_pending", "wait"),
        (
            "human",
            "needs_user",
            "unspecified",
            {},
            "needs_person_review",
            "main_review",
        ),
        ("asked", "needs_user", "awaiting_reply", {}, "already_asked", "wait"),
        ("asked_unknown", "unknown", "awaiting_reply", {}, "already_asked", "wait"),
        ("replied", "needs_user", "replied", {}, "already_replied", "main_review"),
        (
            "no_permission",
            "unknown",
            "unspecified",
            {"read_allowed": False},
            "read_not_allowed",
            "stop",
        ),
        (
            "same",
            "reported_success",
            "unspecified",
            {"if_match": "hold", "if_unmet": "hold"},
            "same_next_step",
            "hold",
        ),
        (
            "cancel_over_wait",
            "cancelled",
            "awaiting_reply",
            {},
            "installer_cancelled",
            "stop",
        ),
    ]
    for name, host, user, fields, reason, action in matrix:
        args = target(root, name, host, user, **fields)
        guard_saved(client, address(args), args)
        preview(client, args, reason, action)
        answer = client.call(MOBILE, args)
        check(answer, "skipped", 0, action, reason)
        require(not calls(root), "host decision accessed device")
        cases.append(
            {
                "case": name,
                "reason": answer["reason"],
                "route": answer["recovery"]["next_check"],
            }
        )
    for name in ("takeover", "expired", "cleared", "changed"):
        args = target(root, name)
        if name == "expired":
            args["install_check"]["guard"]["expires_at_unix_ms"] = now_ms() - 1
        if name == "takeover":
            args["install_check"]["guard"]["user_state"] = "taken_over"
        guard_saved(client, address(args), args)
        if name == "cleared":
            client.call(MEMORY, {"op": "clear", **address(args)})
        if name == "changed":
            new = copy.deepcopy(args)
            new["install_check"]["version_code"] = 43
            guard_saved(client, address(args), new)
        answer = client.call(MOBILE, args)
        check(answer, "withdrawn", 0, "stop")
        cases.append({"case": name, "reason": answer["reason"], "route": "stop"})
    require(not calls(root), "withdrawn review started ADB")
    return cases


def invalid(client: Client, root: Path) -> int:
    args = target(root, "invalid")
    dec = args["install_check"]["guard"]["decision"]
    blocked = [
        None,
        {},
        {**dec, "read_allowed": 1},
        {**dec, "if_match": "install"},
        {**dec, "if_unmet": "retry"},
        {**dec, "host": "verified"},
        {**dec, "model_score": 1},
        {**dec, "if_match": None},
        "unknown",
    ]
    for value in blocked:
        malformed = copy.deepcopy(args)
        malformed["install_check"]["guard"]["decision"] = value
        client.call(MOBILE, malformed, rejected=True)
    client.call(MOBILE, {"decision": dec}, rejected=True)
    # An explicitly chosen key on a private slot must not impersonate the shared guard.
    loc = address(args)
    saved = client.call(MEMORY, {"op": "save", **loc, "content": compact(args)})
    client.call(
        MEMORY,
        {
            "op": "save",
            **loc,
            "session_id": "other",
            "key": saved["key"],
            "content": compact(args),
        },
    )
    check(client.call(MOBILE, args), "withdrawn", 0)
    require(not calls(root), "unexpected read from invalid arguments")
    return len(blocked) + 2


def read_cases(binary: Path, root: Path, writer: Client) -> list[Json]:
    rows = []
    for name, host, user, options, output, status, route, prior in [
        (
            "legacy",
            "unknown",
            "unspecified",
            {},
            # FAKE_ADB prints one terminating newline itself.
            f"vers,1\npkg,{PACKAGE},1000,42,1,2,?\npkg-usr,10,IbsL,0,?",
            "matched",
            "return_to_task",
            "previous_match",
        ),
        (
            "match",
            "unknown",
            "replied",
            {},
            f"package:{PACKAGE} versionCode:42",
            "matched",
            "return_to_task",
            "previous_match",
        ),
        (
            "wrong",
            "reported_success",
            "unspecified",
            {},
            f"package:{PACKAGE} versionCode:41",
            "unmet",
            "check_original_install_result",
            "previous_unmet",
        ),
        (
            "missing",
            "unknown",
            "unspecified",
            {"if_unmet": "hold"},
            "",
            "unmet",
            "hold",
            "previous_unmet",
        ),
        (
            "hold_if_present",
            "unknown",
            "unspecified",
            {"if_match": "hold"},
            f"package:{PACKAGE} versionCode:42",
            "matched",
            "hold",
            "previous_match",
        ),
        (
            "unreadable",
            "unknown",
            "unspecified",
            {},
            "permission denied",
            "unknown",
            "main_review",
            "previous_unresolved",
        ),
    ]:
        args = target(root, name, host, user, **options)
        reply(root, output)
        command = EXPECTED
        if name == "legacy":
            command = CHECKIN
            args["install_check"]["reader"] = "checkin_v1"
            mock = root / "reply"
            mock.write_text(
                compact({**json.loads(mock.read_text()), "expected": command})
            )
        guard_saved(writer, address(args), args)
        n = len(calls(root))
        with mcp(binary, root) as reader:
            cue = preview(reader, args, "answers_change_next_step", "read_package_once")
            d = cue["data"]["decision"]
            require(d["if_match"] != d["if_unmet"], "branches do not diverge")
            full = complete_focus(
                reader,
                address(args),
                revision=cue["revision"],
                part="content",
                max_bytes=4096,
            )
            require(
                json.loads(full["data"]) == args and len(calls(root)) == n,
                "wrong target or prefetch",
            )
            # A different client can serialize the same request in another key order.
            result = reader.call(MOBILE, json.loads(json.dumps(args, sort_keys=True)))
            check(result, status, 1, route)
        with mcp(binary, root) as resumed:
            updated = preview(resumed, args, prior, "review_previous")
            require(
                updated["revision"] == cue["revision"], "reading rewrote the scratchpad"
            )
            check(resumed.call(MOBILE, args), "skipped", 0, "review_previous", prior)
        require(
            len(calls(root)) == n + 1 and calls(root)[n]["args"] == command,
            "unexpected command",
        )
        rows.append(
            {
                "case": name,
                "outcome": status,
                "next": route,
                "after_restart": prior,
                "reads": 1,
            }
        )
    altered = copy.deepcopy(args)
    altered["install_check"]["version_code"] = 99
    altered["install_check"]["guard"]["slot"] = "switched"
    guard_saved(writer, address(altered), altered)
    preview(writer, altered, "operation_reused", "stop")
    check(writer.call(MOBILE, altered), "skipped", 0, "stop", "operation_reused")
    return rows


def compete(binary: Path, root: Path, writer: Client) -> Json:
    args = target(root, "race")
    guard_saved(writer, address(args), args)
    reply(root, delay=0.55)
    n = len(calls(root))
    with ExitStack() as stack:
        readers = [stack.enter_context(mcp(binary, root)) for _ in range(6)]
        for reader in readers:
            reader.start(MOBILE, args)
        results = [c.result() for c in readers]
    require(
        sum(x["status"] == "matched" for x in results) == 1
        and len(calls(root)) == n + 1,
        "race lost",
    )
    for answer in results:
        if answer["status"] == "matched":
            check(answer, "matched", 1)
        else:
            check(answer, "skipped", 0, "review_previous")
    preview(writer, args, "previous_match", "review_previous")
    return {
        "workers": 6,
        "reads": len(calls(root)) - n,
        "held": sum(x["status"] == "skipped" for x in results),
    }


def withdraw(binary: Path, root: Path, writer: Client) -> list[Json]:
    results = []
    for case in ("change_target", "cancel", "clear", "takeover", "expire", "timeout"):
        with mcp(binary, root) as reader:
            args = target(root, case)
            if case == "expire":
                args["install_check"]["guard"]["expires_at_unix_ms"] = now_ms() + 1100
            if case == "timeout":
                args["timeout_ms"] = 1000
            guard_saved(writer, address(args), args)
            n = len(calls(root))
            reply(root, delay=5.0)
            reader.start(MOBILE, args)
            pid = wait_for_read(root, n)
            if case == "clear":
                writer.call(MEMORY, {"op": "clear", **address(args)})
            elif case not in ("expire", "timeout"):
                changed = copy.deepcopy(args)
                g = changed["install_check"]["guard"]
                if case == "change_target":
                    changed["install_check"]["version_code"] = 43
                elif case == "cancel":
                    g["decision"]["host"] = "cancelled"
                else:
                    g["user_state"] = "taken_over"
                guard_saved(writer, address(changed), changed)
            r = reader.result()
            check(r, "unknown" if case == "timeout" else "withdrawn", 1)
            check_stopped(pid)
            check(
                reader.call(MOBILE, args),
                "skipped" if case == "timeout" else "withdrawn",
                0,
            )
            require(len(calls(root)) == n + 1, "second query after withdrawal")
            if case == "cancel":
                preview(writer, changed, "installer_cancelled", "stop")
            results.append(
                {
                    "case": case,
                    "status": r["status"],
                    "reads": 1,
                    "version_retained": False,
                }
            )
    return results


def interrupted(binary: Path, root: Path, writer: Client) -> Json:
    """Kill only our own isolated server once the fake child has recorded dispatch."""
    args = target(root, "crash")
    guard_saved(writer, address(args), args)
    reply(root, delay=0.8)
    n = len(calls(root))
    stopped = False
    try:
        with mcp(binary, root) as isolated:
            isolated.start(MOBILE, args)
            wait_for_read(root, n)
            isolated.child.kill()
            stopped = isolated.child.wait(timeout=4) < 0
    except AssertionError as failure:
        if not stopped or not str(failure).startswith("MCP exit failure:"):
            raise
    require(stopped, "fixture server did not stop")
    with mcp(binary, root) as successor:
        preview(successor, args, "read_started", "review_previous")
        check(
            successor.call(MOBILE, args),
            "skipped",
            0,
            "review_previous",
            "read_started",
        )
    require(len(calls(root)) == n + 1, "crash triggered replay")
    return {
        "crash_after_start": True,
        "reads": 1,
        "known_outcome": False,
        "automatic_retries": 0,
    }


def all_tests(binary: Path, previous: Path | None, root: Path) -> Json:
    fixture = root / "adb"
    fixture.write_text("#!" + sys.executable + "\n" + FAKE_ADB)
    fixture.chmod(0o700)
    (root / "calls").touch()
    reply(root)
    old = None
    if previous:
        with mcp(previous, root) as baseline:
            old = supports(baseline)
            require(
                not old["declared"] and not calls(root),
                "baseline advertised decision or read ADB",
            )
    with mcp(binary, root) as owner:
        capabilities = supports(owner)
        require(capabilities["declared"], "missing decision in tools/list")
        negative = negative_cases(owner, root)
        refused = invalid(owner, root)
        with mcp(binary, root, shell=False) as denied:
            req = target(root, "policy")
            guard_saved(owner, address(req), req)
            preview(denied, req, "check_not_exposed_or_denied", "stop")
            denied.call(MOBILE, req, rejected=True)
        # A tool can also be entirely absent in this connection. In that
        # case only inspect its registry and focus, never issue the read.
        hidden = root / "fixture-hidden"
        fixture.rename(hidden)
        try:
            with mcp(binary, root) as no_tool:
                require(not supports(no_tool)["declared"], "unexpected tool advertised")
                preview(no_tool, req, "check_not_exposed_or_denied", "stop")
        finally:
            hidden.rename(fixture)
        require(not calls(root), "shell policy bypass")
        with closing(sqlite3.connect(root / "state.db")) as db:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            count = (
                0
                if "install_probes" not in tables
                else db.execute("SELECT COUNT(*) FROM install_probes").fetchone()[0]
            )
            require(count == 0, "blocked decisions consumed a read")
        reads = read_cases(binary, root, owner)
        race = compete(binary, root, owner)
        aborted = interrupted(binary, root, owner)
        changes = withdraw(binary, root, owner)
        with closing(sqlite3.connect(root / "state.db")) as db:
            fields = [row[1] for row in db.execute("PRAGMA table_info(install_probes)")]
            require(
                fields
                == ["operation_sha256", "request_sha256", "expires_ms", "disposition"],
                "unexpected metadata",
            )
            data = db.execute("SELECT * FROM install_probes").fetchall()
            for row in data:
                require(
                    all(
                        len(x) == 64 and set(x) <= set("0123456789abcdef")
                        for x in row[:2]
                    ),
                    "raw identifier in guard",
                )
            # Simulate unavailable bookkeeping in this disposable database only.
            db.execute("DROP TABLE install_probes")
        unknown = target(root, "offline")
        guard_saved(owner, address(unknown), unknown)
        preview(owner, unknown, "probe_unavailable", "stop")
        check(owner.call(MOBILE, unknown), "skipped", 0, "stop", "probe_unavailable")
    actual = calls(root)
    require(
        [x["args"] for x in actual]
        == [CHECKIN] + [EXPECTED] * (len(reads) + len(changes) + 1),
        "unplanned command",
    )
    return {
        "isolated": True,
        "before": old,
        "after": capabilities,
        "stopped_before_io": negative,
        "refused_invalid": refused,
        "blocked_by_policy": 1,
        "blocked_without_tool": 1,
        "with_read": reads,
        "parallel": race,
        "interrupted": aborted,
        "while_waiting": changes,
        "previous_op_changed": "stop",
        "different_key_order_preserved": len(reads),
        "storage_error": "stop",
        "metadata_columns": fields,
        "total_exact_reads": len(actual),
        "other_commands": 0,
        "device_installs": 0,
        "outbound_messages": 0,
        "task_completion_claims": 0,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ab-install-decision-") as scratch:
        report = all_tests(
            args.binary.resolve(strict=True),
            args.previous.resolve(strict=True) if args.previous else None,
            Path(scratch),
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

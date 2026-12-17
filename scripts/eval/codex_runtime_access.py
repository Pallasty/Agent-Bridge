#!/usr/bin/env python3
"""Compare two local Codex AB launch routes in an offline namespace.

Only the client/tool selection is inherited. No host credentials, real ADB,
desktop session, server database, or live tool invocations are needed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import tomllib
from install_decision import address, check, negative_cases, preview, target
from mobile_install_recovery import (
    EXPECTED,
    FAKE_ADB,
    Client,
    calls,
    guard_saved,
    reply,
    require,
)

Json = dict[str, Any]
BINARY = "AGENT_BRIDGE_REAL_BIN"
ASSETS = "AGENT_BRIDGE_RUNTIME_ASSET_DIR"
PROFILE = ("AGENT_BRIDGE_CLIENT", "AGENT_BRIDGE_TOOLSET", "AGENT_BRIDGE_TOOL_PROFILE")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def config(path: Path) -> Json:
    server = tomllib.loads(path.read_text())["mcp_servers"]["agent-bridge"]
    require(
        server.get("enabled", True) and server["args"] == ["mcp"],
        "expected local stdio MCP",
    )
    require(Path(server["command"]).is_absolute(), "need absolute launcher")
    return server


@contextmanager
def connect(
    server: Json, root: Path, binary: Path, assets: Path | None, *, denied: bool = False
) -> Iterator[Client]:
    env = {key: server["env"][key] for key in PROFILE}
    env.update(
        {
            key: str(root)
            for key in (
                "HOME",
                "TMPDIR",
                "XDG_CONFIG_HOME",
                "XDG_STATE_HOME",
                "XDG_DATA_HOME",
                "XDG_CACHE_HOME",
            )
        }
    )
    env.update(
        PATH=str(root) + ":/usr/bin:/bin",
        AGENT_BRIDGE_DB=str(root / "state.db"),
        AGENT_BRIDGE_CREDS_FILE="/dev/null",
        AGENT_BRIDGE_MACHINE_ENV="/dev/null",
        AGENT_BRIDGE_HEADLESS="1",
        AGENT_BRIDGE_EMBED_BACKEND="hash",
        AGENT_BRIDGE_ADB=str(root / "adb"),
        ADB=str(root / "adb"),
    )
    if denied:
        env["AB_ALLOW_SHELL_EXEC"] = "0"
    elif "AB_ALLOW_SHELL_EXEC" in server["env"]:
        env["AB_ALLOW_SHELL_EXEC"] = server["env"]["AB_ALLOW_SHELL_EXEC"]
    if assets is not None:
        env.update({BINARY: str(binary), ASSETS: str(assets)})
    else:
        # Exercise the launcher's original fallback under the temporary HOME.
        folder = root / ".local/bin"
        folder.mkdir(exist_ok=True, parents=True)
        link = folder / "agent-bridge.real"
        if not link.exists():
            link.symlink_to(binary)
    with subprocess.Popen(
        [server["command"], *server["args"]],
        cwd=root,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        try:
            client = Client(child)
            client.send(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "codex-runtime-audit", "version": "1"},
                },
            )
            client.receive()
            require(
                Path(f"/proc/{child.pid}/exe").samefile(binary),
                "launcher did not select expected executable",
            )
            client.send("notifications/initialized", {}, notification=True)
            yield client
        finally:
            if child.stdin:
                child.stdin.close()
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise
    require(child.returncode == 0, "MCP did not exit cleanly")


def catalog(client: Client) -> dict[str, Json]:
    client.send("tools/list", {})
    result = client.receive()
    require(not result.get("nextCursor"), "incomplete catalog")
    tools = result["tools"]
    table = {t["name"]: t["inputSchema"] for t in tools}
    require(len(table) == len(tools), "ambiguous tools")
    return table


def features(table: dict[str, Json]) -> dict[str, bool]:
    work = table.get("work_memory", {}).get("properties", {})
    check_schema = (
        table.get("mobile_health", {})
        .get("properties", {})
        .get("install_check", {})
        .get("properties", {})
    )
    guard = check_schema.get("guard", {}).get("properties", {})
    return {
        "focus": "focus" in work.get("op", {}).get("enum", []),
        "install_check": bool(check_schema),
        "checkin_v1": "checkin_v1" in check_schema.get("reader", {}).get("enum", []),
        "decision": set(guard.get("decision", {}).get("required", []))
        == {"host", "read_allowed", "if_match", "if_unmet"},
    }


def schema(root: Path) -> dict[str, str]:
    with closing(sqlite3.connect(f"file:{root / 'state.db'}?mode=ro", uri=True)) as db:
        return dict(
            db.execute(
                "SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
            )
        )


def exercise(server: Json, old: Path, new: Path, assets: Path, root: Path) -> Json:
    fixture = root / "adb"
    fixture.write_text("#!" + sys.executable + "\n" + FAKE_ADB)
    fixture.chmod(0o700)
    (root / "calls").touch()
    reply(root)
    req = target(root, "codex")
    loc = address(req)
    with connect(server, root, old, None) as original:
        before = catalog(original)
        require(
            "save" in before["work_memory"]["properties"]["op"]["enum"],
            "baseline work memory missing",
        )
        guard_saved(original, loc, req)
    old_schema = schema(root)
    with connect(server, root, new, assets, denied=True) as limited:
        require(all(features(catalog(limited)).values()), "missing capabilities")
        preview(limited, req, "check_not_exposed_or_denied", "stop")
        require(not calls(root), "device accessed while denied")
    with connect(server, root, new, assets) as candidate:
        after = catalog(candidate)
        result = {
            "profile": {key: server["env"][key] for key in PROFILE},
            "old": digest(old),
            "candidate": digest(new),
            "launcher": digest(Path(server["command"])),
            "before": features(before),
            "after": features(after),
            "counts": [len(before), len(after)],
            "removed": sorted(before.keys() - after.keys()),
            "added": sorted(after.keys() - before.keys()),
            "changed": sorted(
                k for k in before.keys() & after.keys() if before[k] != after[k]
            ),
        }
        print(json.dumps(result, sort_keys=True), file=sys.stderr, flush=True)
        require(
            not result["removed"] and all(result["after"].values()),
            "missing tools or schema",
        )
        initial = preview(
            candidate, req, "answers_change_next_step", "read_package_once"
        )
        require(not calls(root), "preview unexpectedly performed IO")
        check(candidate.call("mobile_health", req), "matched", 1, "return_to_task")
    new_schema = schema(root)
    require(
        all(new_schema.get(k) == v for k, v in old_schema.items()),
        "old database schema altered",
    )
    with connect(server, root, old, None) as fallback:
        require(catalog(fallback) == before, "fallback tool set changed")
        raw = fallback.call("work_memory", {"op": "get", **loc})
        require(json.loads(raw["content"]) == req, "fallback lost original record")
    with connect(server, root, new, assets) as resumed:
        require(catalog(resumed) == after, "reconnect tool set changed")
        active = preview(resumed, req, "previous_match", "review_previous")
        require(initial["revision"] == active["revision"], "changed work revision")
        check(
            resumed.call("mobile_health", req),
            "skipped",
            0,
            "review_previous",
            "previous_match",
        )
    require([x["args"] for x in calls(root)] == [EXPECTED], "unexpected device command")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        other = Path(tmp)
        (other / "calls").touch()
        (other / "adb").write_bytes(fixture.read_bytes())
        (other / "adb").chmod(0o700)
        reply(other)
        with connect(server, other, new, assets) as fresh:
            require(all(features(catalog(fresh)).values()), "schema unavailable")
            negatives = negative_cases(fresh, other)
        require(not calls(other) and len(calls(root)) == 1, "unexpected query")
    result.update(
        added_db_objects=sorted(new_schema.keys() - old_schema.keys()),
        isolated=True,
        roundtrip=True,
        denied_stops=True,
        negative_cases=len(negatives),
        fixture_queries=1,
        real_device_queries=0,
        reconnect_queries=0,
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args()
    require(
        {name for _, name in socket.if_nameindex()} == {"lo"}
        and not Path("/dev/bus/usb").exists(),
        "use isolated network and device namespaces",
    )
    server = config(args.config)
    binary = Path(server["env"][BINARY])
    assets = Path(server["env"][ASSETS])
    require(
        binary.is_absolute()
        and assets.is_absolute()
        and (assets / "desktop_verify.py").is_file(),
        "missing runtime assets",
    )
    with tempfile.TemporaryDirectory(dir=args.scratch) as tmp:
        result = exercise(server, args.previous, binary, assets, Path(tmp))
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()

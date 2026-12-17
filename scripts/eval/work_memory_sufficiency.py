#!/usr/bin/env python3
"""Audit a frozen AB work slot's read trace without calling any tools.

This measures field coverage against a caller-supplied need, never semantic
correctness or authority. A cue must not be credited for an effect check.
The inputs are completed MCP event records in completion order.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

Need = Literal["cue", "evidence", "files"]
_HEX = re.compile("[0-9a-f]{64}")


@dataclass(frozen=True)
class Coverage:
    path: tuple[str, ...]
    text_bytes: int
    sufficient_at: int | None
    extra_calls: int | None
    excess_fields: tuple[str, ...]
    budget_misses: int
    exact: bool


def _check(ok: bool, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def assess(
    calls: Sequence[Mapping[str, Any]],
    *,
    address: Mapping[str, str],
    revision: str,
    need: Need,
    full_sha256: str | None = None,
) -> Coverage:
    """Check slot and revision identity before crediting returned fields.

    For a frozen slot, an optional independently verified hash of the complete
    response can establish coverage for a direct get. A changed slot requires
    another assessment on a fresh snapshot. Completion order alone cannot
    tell whether calls were issued together.
    """
    _check(need in ("cue", "evidence", "files"), "unknown evidence requirement")
    _check(bool(_HEX.fullmatch(revision)), "invalid expected revision")
    _check(
        {"cwd", "slot"} <= address.keys() <= {"cwd", "slot", "session_id"}
        and all(address.values()),
        "incomplete address",
    )
    first: int | None = None
    path: list[str] = []
    extra: list[str] = []
    total = misses = 0
    seen_cue = False
    for index, call in enumerate(calls, start=1):
        _check(
            call["server"] == "agent-bridge"
            and call["tool"] == "work_memory"
            and call["status"] == "completed",
            "unexpected tool or call failure",
        )
        args = call["args"]
        _check(
            "key" not in args
            and all(
                args.get(k) == address.get(k) for k in ("cwd", "slot", "session_id")
            ),
            "wrong slot or owner",
        )
        size = call["bytes"]
        _check(type(size) is int and size > 0, "missing response")
        total += size
        if args["op"] == "get":
            _check(
                full_sha256 is not None
                and bool(_HEX.fullmatch(full_sha256))
                and call["sha256"] == full_sha256,
                "unverified full read",
            )
            part = "get"
        else:
            _check(args["op"] == "focus", "unexpected operation")
            part = args.get("part", "cue")
            _check(part in ("cue", "evidence", "files", "content"), "unknown part")
            if part != "cue":
                _check(seen_cue and args.get("revision") == revision, "unbound read")
            _check(size == call["meter"], "incorrect response size")
            status = call["response_status"]
            _check(call.get("revision") == revision, "stale or unavailable slot")
            if status == "over_budget":
                misses += 1
                path.append(part + "/over_budget")
                continue
            _check(status == "ready", "unavailable field")
            if part == "cue":
                seen_cue = True
        path.append(part)
        if part in ("get", "content") or part not in ("cue", need):
            extra.append(part)
        if first is None and part in (need, "get", "content"):
            first = index
    ideal = ["cue"] if need == "cue" else ["cue", need]
    return Coverage(
        tuple(path),
        total,
        first,
        None if first is None else len(calls) - first,
        tuple(extra),
        misses,
        path == ideal,
    )

#!/usr/bin/env python3
"""Reject wrong-slot, incomplete and misleading traces before scoring savings."""

from __future__ import annotations

from typing import Any

import pytest
from work_memory_sufficiency import assess

SLOT = {"cwd": "/case", "slot": "resume"}
REV = "a" * 64


def read(part: str = "cue", status: str = "ready") -> dict[str, Any]:
    args = {"op": "focus", **SLOT, "part": part}
    if part != "cue":
        args["revision"] = REV
    return {
        "args": args,
        "server": "agent-bridge",
        "tool": "work_memory",
        "status": "completed",
        "revision": REV,
        "response_status": status,
        "bytes": 480,
        "meter": 480,
    }


def test_same_read_sufficient_for_scope_but_not_effect() -> None:
    cue = [read()]
    scope = assess(cue, address=SLOT, revision=REV, need="cue")
    outcome = assess(cue, address=SLOT, revision=REV, need="evidence")
    assert scope.exact and scope.sufficient_at == 1
    assert not outcome.exact and outcome.sufficient_at is None
    assert outcome.extra_calls is None


def test_extra_call_after_sufficient_read() -> None:
    coverage = assess(
        [read(), read("files"), read("content")],
        address=SLOT,
        revision=REV,
        need="files",
    )
    assert coverage.sufficient_at == 2 and coverage.extra_calls == 1
    assert coverage.excess_fields == ("content",)
    assert coverage.text_bytes == 1440 and not coverage.exact


def test_over_budget_never_counts_as_evidence() -> None:
    calls = [read(), read("content", "over_budget")]
    first = assess(calls, address=SLOT, revision=REV, need="evidence")
    assert first.sufficient_at is None and first.budget_misses == 1
    later = assess(
        [*calls, read("evidence")], address=SLOT, revision=REV, need="evidence"
    )
    assert later.sufficient_at == 3 and not later.exact


@pytest.mark.parametrize(
    "bad",
    [
        {"key": "aliased"},
        {"slot": "other"},
        {"cwd": "/other"},
        {"session_id": "other"},
        {"revision": "b" * 64},
        {"op": "clear"},
    ],
)
def test_refuse_unbound_expansion(bad: dict[str, str]) -> None:
    detail = read("evidence")
    detail["args"].update(bad)
    with pytest.raises(ValueError):
        assess([read(), detail], address=SLOT, revision=REV, need="evidence")


@pytest.mark.parametrize(
    "failure",
    [
        {"response_status": "changed"},
        {"revision": "b" * 64},
        {"meter": 1},
        {"status": "failed"},
    ],
)
def test_fail_closed_on_stale_or_invalid_reply(failure: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        assess(
            [read(), {**read("files"), **failure}],
            address=SLOT,
            revision=REV,
            need="files",
        )


def test_direct_full_get_requires_its_own_receipt() -> None:
    full = {**read(), "args": {**SLOT, "op": "get"}, "sha256": "d" * 64}
    with pytest.raises(ValueError):
        assess([full], address=SLOT, revision=REV, need="files")
    result = assess(
        [full], address=SLOT, revision=REV, need="files", full_sha256="d" * 64
    )
    assert result.sufficient_at == 1 and not result.exact

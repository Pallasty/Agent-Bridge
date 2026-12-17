#!/usr/bin/env python3
"""desktop_invoke — L2 semantic input for Linux Computer Use (forum thread 79).

Sibling of desktop_action.py. Where desktop_action drives the desktop by
*coordinates* (sway-ipc cursor / ydotool), desktop_invoke drives it by *meaning*:
it finds an AT-SPI accessible by app/role/name and calls its exposed
`Action.do_action` (e.g. a Gtk.Button's "click") — NO screenshot, NO OCR, NO
coordinates. This is the input-side dual of the bus-first read path
(desktop_snapshot already enumerates these accessibles).

SAFETY — same shape as desktop_action's confirmation gate, but the isolation
primitive differs. AT-SPI is a *session-global* D-Bus registry: a nested-cage
GTK app and a host app register on the SAME `org.a11y.Bus`, so isolation cannot
be by bus. Instead it is by PROCESS: an invoke is isolated iff the target
accessible's application PID is a descendant of a nested compositor (--cage-pid).
An action is allowed only if ONE of:
  (a) target app PID is a descendant of --cage-pid (isolated), OR
  (b) --confirm AND --i-understand-this-touches-the-real-desktop (host), OR
  (c) --dry-run (logs intent, invokes nothing).
Every call — allowed or denied — is appended to a JSONL audit trail. The MCP
wrapper never passes (b), so host invoke is structurally unreachable there.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from desktop_confirm_store import (  # noqa: E402  shared host-confirm store (tokens + grants)
    DEFAULT_CONFIRM_TTL,
    find_matching_grant,
    load_and_consume_pending,
    mint_token,
    notify_pending,
    record_grant_use,
    write_pending,
)
from desktop_snapshot import hydrate_linux_session_env  # noqa: E402

SCHEMA_VERSION = "desktop_invoke/v0"
_CACHE_ROOT = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "agent-bridge"
AUDIT_PATH = _CACHE_ROOT / "desktop_invoke_audit.jsonl"
_ACTION_PRIORITY = ("click", "press", "activate", "do", "toggle")
DEFAULT_SEARCH_BUDGET = 2.0
DEFAULT_SEARCH_MAX_NODES = 2_000
DEFAULT_SEARCH_MAX_DEPTH = 32


def audit(record: dict[str, Any]) -> None:
    """Append one invoke record to the audit trail (JSONL). Best-effort."""
    try:
        AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def build_summary(element, app_name: str | None, app_pid: int | None,
                  args: argparse.Namespace) -> str:
    """Human-readable one-liner describing the host action awaiting approval."""
    try:
        role = element.getRoleName()
        name = element.name or ""
    except Exception:  # noqa: BLE001
        role, name = "?", ""
    act = args.action or "auto(click/press/activate)"
    return (f"invoke {act!r} on {role} {name!r} in app {app_name!r} "
            f"(pid {app_pid}) on the REAL desktop")


def _pid_scope(pid: int, ancestor: int) -> bool | None:
    """Distinguish an unrelated app from an unreadable process ancestry."""
    if pid == ancestor:
        return True
    cur = pid
    for _ in range(64):
        try:
            with open(f"/proc/{cur}/stat", encoding="utf-8") as f:
                # comm is parenthesized and can contain spaces and parentheses.
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return None
        if ppid <= 1:
            return False
        if ppid == ancestor:
            return True
        cur = ppid
    return None


def pid_is_descendant(pid: int, ancestor: int) -> bool:
    """True only for a positively established parent relationship."""
    return _pid_scope(pid, ancestor) is True


def find_element(app_match, role_match, name_match, nth, *, cage_pid=None,
                 search_budget=DEFAULT_SEARCH_BUDGET,
                 max_nodes=DEFAULT_SEARCH_MAX_NODES,
                 max_depth=DEFAULT_SEARCH_MAX_DEPTH):
    """Resolve exactly one AT-SPI target with bounded, truthful coverage.

    Match ordering stays depth-first and compatible with the original resolver, but
    traversal stops as soon as the requested 0-based ``nth`` match is found.  The
    fourth return value is coverage metadata.  ``complete=False`` means absence was
    *not* established and callers must report ``search_incomplete``, never no-match.
    """
    # MCP servers may outlive the graphical session and launch this child without
    # XDG_RUNTIME_DIR/DBUS_SESSION_BUS_ADDRESS. Restore only the current UID's
    # owned runtime bus before pyatspi initializes its accessibility connection.
    hydrate_linux_session_env()
    import pyatspi  # noqa: deferred so --help works without the binding

    started = time.monotonic()
    deadline = started + max(0.0, search_budget)
    visited = 0
    matched = 0
    stop_reason: str | None = None
    found: tuple[Any, str, int | None] | None = None

    def exhausted(depth: int) -> bool:
        nonlocal stop_reason
        if depth > max_depth:
            stop_reason = "depth_budget"
        elif visited >= max_nodes:
            stop_reason = "node_budget"
        elif time.monotonic() >= deadline:
            stop_reason = "time_budget"
        return stop_reason is not None

    def walk(node: Any, app_name: str, app_pid: int | None, depth: int) -> bool:
        nonlocal visited, matched, found, stop_reason
        if exhausted(depth):
            return True
        visited += 1
        try:
            role = node.getRoleName()
            name = node.name or ""
            is_app = node.getRole() == pyatspi.ROLE_APPLICATION
        except Exception:
            stop_reason = "unreadable_node"
            return True
        ok_role = (not role_match) or (role_match.lower() in role.lower())
        ok_name = (not name_match) or (name_match.lower() in name.lower())
        if ok_role and ok_name and not is_app:
            if matched == nth:
                found = (node, app_name, app_pid)
                return True
            matched += 1
        try:
            child_count = node.childCount
        except Exception:
            child_count = None
        if not isinstance(child_count, int) or child_count < 0:
            stop_reason = "unreadable_children"
            return True
        for j in range(child_count):
            if exhausted(depth):
                return True
            try:
                c = node.getChildAtIndex(j)
            except Exception:
                c = None
            if c is None:
                stop_reason = "unreadable_child"
                return True
            if walk(c, app_name, app_pid, depth + 1):
                return True
        return False

    desktop = pyatspi.Registry.getDesktop(0)
    app_count = desktop.childCount
    if not isinstance(app_count, int) or app_count < 0:
        stop_reason = "unreadable_registry"
        app_count = 0
    for i in range(app_count):
        if exhausted(0):
            break
        try:
            app = desktop.getChildAtIndex(i)
            app_name = app.name or ""
        except Exception:
            stop_reason = "unreadable_application"
            break
        if app_match and app_match.lower() not in app_name.lower():
            continue
        try:
            app_pid = app.get_process_id()
        except Exception:
            app_pid = None
        if cage_pid is not None:
            in_scope = _pid_scope(app_pid, cage_pid) if app_pid else None
            if in_scope is None:
                stop_reason = "scope_unavailable"
                break
            if not in_scope:
                continue
        if walk(app, app_name, app_pid, 0):
            break

    coverage = {
        "complete": stop_reason is None,
        "stop_reason": stop_reason or ("target_found" if found is not None else "registry_exhausted"),
        "visited_nodes": visited,
        "matched_before_target": matched,
        "requested_nth": nth,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "budget_ms": int(max(0.0, search_budget) * 1000),
        "max_nodes": max_nodes,
        "max_depth": max_depth,
    }
    if found is None:
        return None, None, None, coverage
    return found[0], found[1], found[2], coverage


def _current_focus() -> str | None:
    """Best-effort 'app_id|title' of the focused sway window — the before-fingerprint
    desktop_verify consumes to split a focus_is miss into unchanged vs diverged. Lazy
    import so a missing desktop_snapshot never breaks an invoke."""
    try:
        from desktop_snapshot import focused_window_fingerprint  # noqa: PLC0415

        return focused_window_fingerprint()
    except Exception:  # noqa: BLE001
        return None


def gate(isolated: bool, args: argparse.Namespace) -> tuple[bool, str]:
    if args.dry_run:
        return True, "dry-run: logged intent, invoked nothing"
    if isolated:
        return True, "isolated: target app PID is a descendant of --cage-pid"
    if args.confirm and getattr(args, "i_understand_this_touches_the_real_desktop", False):
        return True, "host-acknowledged via --confirm + --i-understand-this-touches-the-real-desktop"
    return False, ("DENIED: target app is not in the --cage-pid subtree (host or unknown); "
                   "pass --cage-pid <nested compositor pid> for isolation, or "
                   "--confirm --i-understand-this-touches-the-real-desktop, or --dry-run")


def do_invoke(element, want_action: str | None) -> tuple[int, str]:
    """Invoke the element's action. Returns (rc, detail). rc=0 on success."""
    try:
        action = element.queryAction()
    except Exception as exc:
        return 2, f"element exposes no Action interface: {exc}"
    names = [action.getName(k) for k in range(action.nActions)]
    if not names:
        return 2, "element exposes zero actions"
    idx = None
    if want_action:
        for k, n in enumerate(names):
            if n.lower() == want_action.lower():
                idx = k
                break
        if idx is None:
            return 2, f"requested action {want_action!r} not in {names}"
    else:
        for pref in _ACTION_PRIORITY:
            for k, n in enumerate(names):
                if n.lower() == pref:
                    idx = k
                    break
            if idx is not None:
                break
        if idx is None:
            idx = 0
    try:
        ok = action.doAction(idx)
    except Exception as exc:
        return 1, f"doAction({names[idx]!r}) raised: {exc}"
    return (0 if ok else 1), f"doAction({names[idx]!r}) -> {ok}; available={names}"


def run_confirm_token(args: argparse.Namespace) -> int:
    """Phase 2 of the host-confirm path: execute a human-approved pending invoke.

    The token is loaded, validated, and marked consumed (single-use) BEFORE any
    invocation; then the stored selector is re-resolved fresh and invoked. Approval is
    implicit in possessing a valid token (a human assented to the phase-1 summary)."""
    token = args.confirm_token
    record: dict[str, Any] = {
        "schema": SCHEMA_VERSION, "ts": int(time.time()), "phase": "confirm", "token": token,
    }
    rec, reason = load_and_consume_pending(token, expect_kind="invoke")
    if rec is None:
        record.update(allowed=False, rc=3, error=reason)
        audit(record); print(json.dumps(record, ensure_ascii=False)); return 3

    payload = rec.get("payload", {}) or {}
    sel = payload.get("selector", {}) or {}
    action = payload.get("action")
    record["selector"] = sel
    record["summary"] = rec.get("summary")

    element = app_name = app_pid = None
    deadline = time.time() + max(0.0, args.wait)
    try:
        while True:
            element, app_name, app_pid, coverage = find_element(
                sel.get("app"), sel.get("role"), sel.get("name"), int(sel.get("nth", 0) or 0),
                search_budget=args.search_budget, max_nodes=args.search_max_nodes,
                max_depth=args.search_max_depth)
            if element is not None or not coverage["complete"] or time.time() >= deadline:
                break
            time.sleep(0.4)
    except ImportError as exc:
        record.update(allowed=True, rc=2, error=f"pyatspi unavailable: {exc}")
        audit(record); print(json.dumps(record, ensure_ascii=False)); return 2

    record["search"] = coverage
    if element is None and not coverage["complete"]:
        record.update(allowed=True, rc=4, error={
            "code": "search_incomplete",
            "message": "AT-SPI search budget exhausted before target absence was established",
        })
        audit(record); print(json.dumps(record, ensure_ascii=False)); return 4
    if element is None:
        record.update(allowed=True, rc=2,
                      error={"code": "target_not_found", "message":
                             "approved, but no matching accessible found now (token already consumed)"})
        audit(record); print(json.dumps(record, ensure_ascii=False)); return 2

    record["found"] = {"app": app_name, "app_pid": app_pid}
    rc, detail = do_invoke(element, action)
    record.update(allowed=True, rc=rc, detail=detail,
                  gate_reason="host-approved via consumed confirm token (phase 2)")
    audit(record); print(json.dumps(record, ensure_ascii=False))
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description="AT-SPI semantic invoke (L2 input, gated, isolated-only via MCP)")
    ap.add_argument("--app", default=None, help="application name substring (e.g. 'toy_button')")
    ap.add_argument("--role", default=None, help="role name substring (e.g. 'push button')")
    ap.add_argument("--name", default=None, help="accessible name/label substring (e.g. 'INVOKE_TARGET')")
    ap.add_argument("--nth", type=int, default=0, help="which match if several (default 0)")
    ap.add_argument("--action", default=None, help="action name to invoke (default: auto click/press/activate/first)")
    ap.add_argument("--cage-pid", type=int, default=(int(os.environ["AB_CAGE_PID"]) if os.environ.get("AB_CAGE_PID") else None),
                    help="nested compositor PID; target app must be its descendant for isolated invoke")
    ap.add_argument("--wait", type=float, default=4.0,
                    help="seconds to poll for the accessible to appear (a11y subtree can lag app registration)")
    ap.add_argument("--search-budget", type=float, default=DEFAULT_SEARCH_BUDGET,
                    help="maximum seconds for one AT-SPI tree scan (default 2)")
    ap.add_argument("--search-max-nodes", type=int, default=DEFAULT_SEARCH_MAX_NODES,
                    help="maximum accessibles visited in one scan (default 2000)")
    ap.add_argument("--search-max-depth", type=int, default=DEFAULT_SEARCH_MAX_DEPTH,
                    help="maximum AT-SPI tree depth in one scan (default 32)")
    ap.add_argument("--dry-run", action="store_true", help="log intent, invoke nothing")
    ap.add_argument("--confirm", action="store_true", help="confirm a host (non-isolated) invoke")
    ap.add_argument("--i-understand-this-touches-the-real-desktop",
                    dest="i_understand_this_touches_the_real_desktop", action="store_true",
                    help="explicit host acknowledgement (never passed by the MCP wrapper)")
    ap.add_argument("--request-host-confirm", action="store_true",
                    help="host target: do not invoke; mint a token + pending record for two-phase confirm")
    ap.add_argument("--use-grant", action="store_true",
                    help="host target: execute directly IF a human-minted capability grant covers it (path C)")
    ap.add_argument("--confirm-token", default=None,
                    help="execute a previously-minted pending host invoke by its token (human-approved phase 2)")
    ap.add_argument("--confirm-ttl", type=int, default=DEFAULT_CONFIRM_TTL,
                    help=f"seconds a minted pending token stays valid (default {DEFAULT_CONFIRM_TTL})")
    args = ap.parse_args()
    if args.nth < 0:
        ap.error("--nth must be >= 0")
    if args.search_budget <= 0 or args.search_max_nodes <= 0 or args.search_max_depth < 0:
        ap.error("search budget/nodes must be positive and depth must be >= 0")

    # Codex/CC MCP children can start without XDG_RUNTIME_DIR or the session
    # D-Bus address even though the user's AT-SPI services are healthy. Recover
    # only the current UID's validated runtime bus before importing pyatspi.
    # desktop_snapshot and desktop_verify use the same fail-closed helper.
    hydrate_linux_session_env()

    if args.confirm_token:  # phase 2: execute a human-approved pending host invoke
        return run_confirm_token(args)

    record: dict[str, Any] = {
        "schema": SCHEMA_VERSION, "ts": int(time.time()),
        "selector": {"app": args.app, "role": args.role, "name": args.name, "nth": args.nth},
        "action": args.action, "cage_pid": args.cage_pid, "dry_run": bool(args.dry_run),
    }

    if not (args.app or args.role or args.name):
        record.update(allowed=False, rc=2, error="no selector: pass at least one of --app/--role/--name")
        print(json.dumps(record, ensure_ascii=False))
        return 2

    element = app_name = app_pid = None
    deadline = time.time() + max(0.0, args.wait)
    try:
        while True:
            element, app_name, app_pid, coverage = find_element(
                args.app, args.role, args.name, args.nth,
                cage_pid=args.cage_pid,
                search_budget=args.search_budget, max_nodes=args.search_max_nodes,
                max_depth=args.search_max_depth)
            if element is not None or not coverage["complete"] or time.time() >= deadline:
                break
            time.sleep(0.4)
    except ImportError as exc:
        record.update(allowed=False, rc=2, error=f"pyatspi unavailable: {exc}")
        audit(record); print(json.dumps(record, ensure_ascii=False)); return 2

    record["search"] = coverage
    if element is None and not coverage["complete"]:
        record.update(allowed=False, rc=4, error={
            "code": "search_incomplete",
            "message": "AT-SPI search did not establish target absence",
        })
        audit(record); print(json.dumps(record, ensure_ascii=False)); return 4
    if element is None:
        record.update(allowed=False, rc=2, error={
            "code": "target_not_found",
            "message": "no matching accessible found in AT-SPI registry",
        })
        audit(record); print(json.dumps(record, ensure_ascii=False)); return 2

    isolated = bool(args.cage_pid and app_pid and pid_is_descendant(app_pid, args.cage_pid))
    record["found"] = {"app": app_name, "app_pid": app_pid, "isolated": isolated}
    # Before-fingerprint: the target resolved (so it was present), plus the focus before we
    # act. Pass these to desktop_verify (before_present / before_focus) and a miss splits
    # into unchanged (recheck) vs diverged (refresh target).
    record["before"] = {"focus": _current_focus(), "target_present": True}

    # Host-confirm path C: host target + --use-grant → execute IF a human-minted grant
    # covers it (no per-action pending). Default-closed unless such a grant exists.
    if args.use_grant and not isolated and not args.dry_run:
        grant = find_matching_grant("invoke", app=args.app, name=args.name, action=args.action)
        if grant is None:
            record.update(allowed=False, rc=3,
                          error="no covering capability grant for this host invoke "
                                "(mint one with scripts/desktop_grant.py)")
            audit(record); print(json.dumps(record, ensure_ascii=False)); return 3
        record_grant_use(grant["grant_id"])
        record["grant_id"] = grant["grant_id"]
        rc, detail = do_invoke(element, args.action)
        record.update(allowed=True, rc=rc, detail=detail,
                      gate_reason=f"authorized by capability grant {grant['grant_id']} (path C)")
        audit(record); print(json.dumps(record, ensure_ascii=False)); return rc

    # Host-confirm phase 1: host target + explicit request → mint pending, invoke nothing.
    if args.request_host_confirm and not isolated and not args.dry_run:
        summary = build_summary(element, app_name, app_pid, args)
        token = mint_token()
        expires_at = int(time.time()) + max(1, args.confirm_ttl)
        write_pending(token, "invoke",
                      {"selector": record["selector"], "action": args.action},
                      summary, expires_at)
        notify_pending(summary, token)
        record.update(allowed=False, pending=True, token=token, summary=summary,
                      expires_at=expires_at, rc=0,
                      gate_reason="host target: pending two-phase confirm "
                                  "(approve, then --confirm-token <token> to execute)")
        audit(record); print(json.dumps(record, ensure_ascii=False)); return 0

    allowed, reason = gate(isolated, args)
    record.update(allowed=allowed, gate_reason=reason)

    if not allowed:
        record["rc"] = 3
        audit(record); print(json.dumps(record, ensure_ascii=False)); return 3
    if args.dry_run:
        record["rc"] = 0
        audit(record); print(json.dumps(record, ensure_ascii=False)); return 0

    rc, detail = do_invoke(element, args.action)
    record["rc"] = rc
    record["detail"] = detail
    audit(record); print(json.dumps(record, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

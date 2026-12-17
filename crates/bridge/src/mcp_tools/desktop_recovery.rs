//! Keep the v0 recovery vocabulary across Python, the semantic bus and the
//! combined desktop task. A postflight miss never authorizes another action.
use serde_json::{json, Value};

use super::DESKTOP_VERIFY_SOURCE_SCHEMA;

pub(super) fn hint(payload: &Value) -> &'static str {
    match payload["verdict"].as_str() {
        Some("verified") if payload["schema"] == DESKTOP_VERIFY_SOURCE_SCHEMA => "proceed",
        Some("unmet") => "replan",
        Some("error") if payload["error"]["code"] == "search_incomplete" => "replan",
        _ => "escalate",
    }
}

pub(super) fn plan(payload: &Value) -> Value {
    let next = match payload["verdict"].as_str() {
        Some("unmet") if payload["change"] == "diverged" => Some("desktop_snapshot"),
        Some("unmet") => Some("desktop_verify"),
        _ => None,
    };
    json!({"repeat_action": false, "next_check": next})
}

pub(super) fn after_invoke_error(payload: Option<&Value>) -> Value {
    let timeout = payload.is_some_and(|v| v["error"]["code"] == "timeout");
    json!({"repeat_action": false, "next_check": timeout.then_some("desktop_verify")})
}

fn target_matches(payload: &Value, args: &Value) -> bool {
    let selector = &payload["selector"];
    let scope = &payload["scope"];
    let nth = |v: &Value| v.get("nth").cloned().unwrap_or_else(|| json!(0));
    args["expect"] == payload["expect"]
        && nth(selector) == nth(args)
        && [
            "app",
            "role",
            "name",
            "state",
            "win_pid",
            "win_app_id",
            "win_title",
        ]
        .iter()
        .all(|&key| selector[key] == args[key])
        && ["cage_pid", "swaysock"]
            .iter()
            .all(|&key| scope[key] == args[key])
}

fn matches_text(filter: &Value, actual: &Value) -> bool {
    filter.is_null()
        || filter.as_str().is_some_and(|selector| {
            selector.is_empty()
                || actual
                    .as_str()
                    .is_some_and(|s| s.to_lowercase().contains(&selector.to_lowercase()))
        })
}

fn supports_claim(payload: &Value) -> bool {
    let selector = &payload["selector"];
    let observed = &payload["observed"];
    let matches = observed["matches"].as_array();
    let windows = observed["windows"].as_array();
    let has_text = |key: &str| selector[key].as_str().is_some_and(|s| !s.trim().is_empty());
    let element_fields = ["app", "role", "name"];
    let window_matches = |w: &Value| {
        matches_text(&selector["win_app_id"], &w["app_id"])
            && matches_text(&selector["win_title"], &w["title"])
            && (selector["win_pid"].is_null() || selector["win_pid"] == w["pid"])
    };
    let has_window = has_text("win_app_id")
        || has_text("win_title")
        || selector["win_pid"].as_u64().is_some_and(|pid| pid > 0);
    let has_element = element_fields.iter().any(|k| has_text(k));
    let found = matches.and_then(|rows| rows.first()).filter(|m| {
        has_element
            && m["in_scope"] == true
            && element_fields
                .iter()
                .all(|&key| matches_text(&selector[key], &m[key]))
            && observed["count"] == 1
            && matches.is_some_and(|rows| rows.len() == 1)
    });
    match payload["expect"].as_str() {
        Some("element_gone") => {
            has_element
                && observed["count"] == 0
                && observed["search"]["complete"] == true
                && matches.is_some_and(Vec::is_empty)
        }
        Some("element_appeared") => found.is_some(),
        Some("state_is" | "state_not") => {
            let Some(target) = found else { return false };
            let Some(state) = payload["selector"]["state"].as_str() else {
                return false;
            };
            let state = Value::String(state.to_ascii_lowercase());
            let Some(states) = target["states"].as_array() else {
                return false;
            };
            // Legacy readers silently returned [] when getState failed. Only
            // readers with per-state coverage can establish a negative state.
            let unknown = target["unknown_states"].as_array();
            if payload["expect"] == "state_not" {
                !states.contains(&state) && unknown.is_some_and(|v| !v.contains(&state))
            } else {
                states.contains(&state) && !unknown.is_some_and(|v| v.contains(&state))
            }
        }
        Some("window_gone") => {
            has_window
                && observed["window_list_read"] == true
                && windows.is_some_and(Vec::is_empty)
                && observed["count"] == 0
        }
        Some("window_appeared") => {
            has_window
                && windows.is_some_and(|v| {
                    !v.is_empty() && observed["count"] == v.len() && v.iter().all(window_matches)
                })
        }
        Some("focus_is") => {
            has_window
                && windows.is_some_and(|v| {
                    v.iter().any(|w| {
                        w["focused"] == true
                            && window_matches(w)
                            && ["app_id", "title", "pid"]
                                .iter()
                                .all(|&k| w[k] == observed["focused"][k])
                    })
                })
        }
        _ => false,
    }
}

/// Check the echoed request before promoting a result from an installed
/// sidecar. Normalize old hints even if a caller asks for raw v0 output.
pub(super) fn normalize(payload: &mut Value, args: &Value, success: bool) -> bool {
    if payload["schema"] != DESKTOP_VERIFY_SOURCE_SCHEMA {
        return false;
    }
    match payload["verdict"].as_str() {
        Some("verified")
            if success
                && payload["error"].is_null()
                && target_matches(payload, args)
                && supports_claim(payload) => {}
        Some("unmet" | "error") => {}
        _ => return false,
    }
    payload["recover"] = json!(hint(payload));
    payload["recovery"] = plan(payload);
    true
}

#[cfg(test)]
mod tests {
    use super::super::{
        desktop_semantic_task_invoke_recover, desktop_semantic_task_verification_summary,
        desktop_verify_semantic_bus_payload,
    };
    use super::*;

    #[test]
    fn legacy_retry_is_read_only_in_all_outputs() {
        for change in [Value::Null, json!("unchanged"), json!("diverged")] {
            for legacy_hint in [json!("retry"), json!("proceed"), Value::Null] {
                let mut payload = json!({
                    "schema": DESKTOP_VERIFY_SOURCE_SCHEMA, "verdict":"unmet",
                    "recover":legacy_hint,"change":change,"expect":"element_gone"
                });
                assert!(normalize(&mut payload, &json!({}), false));
                let bus = desktop_verify_semantic_bus_payload(&payload, true);
                let task = desktop_semantic_task_verification_summary(Some(&payload));
                for v in [
                    &payload,
                    &bus["verification"],
                    &bus["presentation"]["machine_payload"],
                    &bus["raw_verify"],
                    &task,
                ] {
                    assert_eq!(v["recover"], "replan");
                    assert_eq!(v["recovery"]["repeat_action"], false);
                    let next = if change == "diverged" {
                        "desktop_snapshot"
                    } else {
                        "desktop_verify"
                    };
                    assert_eq!(v["recovery"]["next_check"], next);
                }
            }
        }
    }

    #[test]
    fn window_claim_requires_the_observed_target_or_a_complete_negative_read() {
        let mut args = json!({"expect":"focus_is","win_pid":42,"win_title":"Project"});
        let mut payload = json!({
            "schema":DESKTOP_VERIFY_SOURCE_SCHEMA, "verdict":"verified",
            "expect":"focus_is","selector":{"win_pid":42,"win_title":"Project"},
            "observed":{"count":1,"windows":[{"title":"Project A","pid":42,"focused":true}],
                        "focused":{"title":"Project A","pid":42}}
        });
        assert!(normalize(&mut payload, &args, true));
        payload["observed"]["focused"]["pid"] = json!(77);
        assert!(!normalize(&mut payload, &args, true));
        payload["observed"]["windows"][0]["pid"] = json!(77);
        assert!(!normalize(&mut payload, &args, true));
        args["expect"] = json!("window_gone");
        payload["expect"] = json!("window_gone");
        payload["observed"] = json!({"windows":[], "count":0});
        assert!(!normalize(&mut payload, &args, true));
        payload["observed"]["window_list_read"] = json!(true);
        assert!(normalize(&mut payload, &args, true));
    }

    #[test]
    fn timeout_does_not_request_a_second_invoke() {
        let failure = json!({"error":{"code":"timeout"}});
        assert_eq!(
            desktop_semantic_task_invoke_recover(Some(&failure)),
            "replan"
        );
        assert_eq!(
            after_invoke_error(Some(&failure)),
            json!({"repeat_action":false, "next_check":"desktop_verify"})
        );
    }

    #[test]
    fn stale_or_unreadable_negative_claim_stays_unverified() {
        let args = json!({"expect":"state_not","app":"player","state":"checked","cage_pid":9});
        let payload = json!({
            "schema":DESKTOP_VERIFY_SOURCE_SCHEMA,"verdict":"verified","expect":"state_not",
            "selector":{"app":"player","state":"checked","nth":0}, "scope":{"cage_pid":9},
            "observed":{"count":1, "matches":[{"app":"Player","in_scope":true,"states":[],"unknown_states":[]}]}
        });
        assert!(normalize(&mut payload.clone(), &args, true));
        assert!(!normalize(&mut payload.clone(), &args, false));
        for (pointer, value) in [
            ("/scope/cage_pid", json!(10)),
            ("/observed/matches/0/app", json!("other")),
            ("/selector/app", json!("other")),
            ("/selector/nth", json!(1)),
            ("/schema", json!("old")),
            ("/expect", json!("state_is")),
            ("/observed/matches/0/unknown_states", Value::Null),
            ("/observed/matches/0/unknown_states", json!(["checked"])),
            ("/observed/matches/0/states", json!(["checked"])),
        ] {
            let mut altered = payload.clone();
            let Some(field) = altered.pointer_mut(pointer) else {
                panic!("bad fixture {pointer}")
            };
            *field = value;
            assert!(!normalize(&mut altered, &args, true), "{pointer}");
        }
    }
}

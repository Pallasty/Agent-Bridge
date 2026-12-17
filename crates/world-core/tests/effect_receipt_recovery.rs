//! Fixed-clock regression of the pending-action cases. No device or action.
use ab_world_core::{
    complete_verified_effect_receipt, validate_effect_receipt, BodyId, ContractViolation,
    EffectExpectation, EffectReceipt, IntentId, ObservationEnvelope, ProjectionPlan,
    OBSERVATION_SCHEMA_V0, PROJECTION_PLAN_SCHEMA_V0,
};
use serde_json::{json, Value};

fn observe(body: &str, revision: u64, time: u64, item: &str, saved: bool) -> ObservationEnvelope {
    ObservationEnvelope {
        schema: OBSERVATION_SCHEMA_V0.into(),
        body_id: BodyId::from_raw(body),
        source: "local_store_read".into(),
        observed_at_unix_ms: time,
        freshness_ms: 0,
        confidence: 1.0,
        world_revision: revision,
        payload: json!({"item":item,"saved":saved}),
    }
}

fn plan() -> ProjectionPlan {
    ProjectionPlan {
        schema: PROJECTION_PLAN_SCHEMA_V0.into(),
        plan_id: "plan-1".into(),
        intent_id: IntentId::from_raw("intent-1"),
        body_id: BodyId::from_raw("phone"),
        authority_decision_id: "synthetic".into(),
        operation: "save".into(),
        arguments: json!({"item":"A"}),
        expected_after: Some(EffectExpectation {
            source: "local_store_read".into(),
            target: [("item".into(), json!("A"))].into(),
            required: [("saved".into(), json!(true))].into(),
            max_age_ms: 20,
        }),
        precondition: observe("phone", 7, 100, "A", false),
        reversible: true,
        re_observation_required: true,
    }
}

fn verify(
    plan: &ProjectionPlan,
    after: ObservationEnvelope,
) -> Result<EffectReceipt, Vec<ContractViolation>> {
    complete_verified_effect_receipt(
        plan,
        json!({"plan_id":"plan-1","dispatched_at_unix_ms":110}),
        json!({"checked_at_unix_ms":130}),
        after,
        None,
    )
}

#[test]
fn same_seven_cases_as_the_original_probe() {
    let plan = plan();
    let cases = [
        ("valid", observe("phone", 8, 120, "A", true), true),
        ("replay_before", plan.precondition.clone(), false),
        (
            "before_dispatch",
            observe("phone", 8, 105, "A", true),
            false,
        ),
        ("other_item", observe("phone", 8, 120, "B", true), false),
        ("still_unsaved", observe("phone", 8, 120, "A", false), false),
        (
            "revision_regressed",
            observe("phone", 6, 120, "A", true),
            false,
        ),
        ("other_device", observe("tablet", 8, 120, "A", true), false),
    ];
    for (case, after, supports) in cases {
        let result = verify(&plan, after);
        let marked = result
            .as_ref()
            .is_ok_and(|r| r.is_verified_closed_loop() && validate_effect_receipt(r).is_ok());
        println!("{case},{marked},{supports}");
        assert_eq!(result.is_ok(), supports, "{case}: {result:?}");
        assert_eq!(marked, supports, "{case}");
    }
}

#[test]
fn new_read_can_verify_an_unchanged_revision_without_claiming_causality(
) -> Result<(), Vec<ContractViolation>> {
    let mut plan = plan();
    plan.precondition.payload["saved"] = json!(true);
    let receipt = verify(&plan, observe("phone", 7, 120, "A", true))?;
    assert!(receipt.is_verified_closed_loop());
    assert!(receipt.outcome.get("caused_by").is_none());
    Ok(())
}

#[test]
fn handoff_rejects_a_valid_receipt_for_a_superseded_goal() -> Result<(), Vec<ContractViolation>> {
    let mut current = plan();
    let original = verify(&current, observe("phone", 8, 120, "A", true))?;
    assert!(original.is_verified_for(&current));
    current.arguments["item"] = json!("B");
    assert!(!original.is_verified_for(&current));
    current = plan();
    if let Some(expected) = &mut current.expected_after {
        expected.required.insert("saved".into(), json!(false));
    }
    assert!(!original.is_verified_for(&current));
    current = plan();
    current.intent_id = IntentId::from_raw("another");
    assert!(!original.is_verified_for(&current));
    Ok(())
}

#[test]
fn same_tick_future_cached_expired_and_unavailable_evidence_is_rejected() {
    let plan = plan();
    for time in [90, 100, 109, 110, 131, u64::MAX] {
        assert!(
            verify(&plan, observe("phone", 8, time, "A", true)).is_err(),
            "{time}"
        );
    }
    let good = observe("phone", 8, 120, "A", true);
    for after in [
        ObservationEnvelope {
            freshness_ms: 10,
            ..good.clone()
        },
        ObservationEnvelope {
            schema: "unknown".into(),
            ..good.clone()
        },
        ObservationEnvelope {
            source: "submit_echo".into(),
            ..good.clone()
        },
        ObservationEnvelope {
            payload: json!({"item":"A"}),
            ..good.clone()
        },
        ObservationEnvelope {
            payload: json!({"item":"A","saved":"true"}),
            ..good.clone()
        },
        ObservationEnvelope {
            confidence: f32::NAN,
            ..good.clone()
        },
        ObservationEnvelope {
            confidence: 0.0,
            ..good.clone()
        },
    ] {
        assert!(verify(&plan, after).is_err());
    }
    for (execution, outcome) in [
        (json!({}), json!({})),
        (
            json!({"plan_id":"other", "dispatched_at_unix_ms":110}),
            json!({"checked_at_unix_ms":130}),
        ),
        (
            json!({"plan_id":"plan-1","dispatched_at_unix_ms":99}),
            json!({"checked_at_unix_ms":130}),
        ),
        (
            json!({"plan_id":"plan-1","dispatched_at_unix_ms":110}),
            json!({"checked_at_unix_ms":141}),
        ),
    ] {
        assert!(
            complete_verified_effect_receipt(&plan, execution, outcome, good.clone(), None)
                .is_err()
        );
    }
}

#[test]
fn plan_cannot_use_an_empty_or_unbound_predicate() -> Result<(), serde_json::Error> {
    for (key, value) in [
        ("target", json!({})),
        ("target", json!({"item":"B"})),
        ("required", json!({})),
        ("required", json!({"item":"A"})),
        ("required", json!({"missing":null})),
        ("max_age_ms", json!(0)),
        ("max_age_ms", json!(60_001)),
    ] {
        let mut encoded = serde_json::to_value(plan())?;
        encoded["expected_after"][key] = value;
        let changed: ProjectionPlan = serde_json::from_value(encoded)?;
        assert!(
            verify(&changed, observe("phone", 8, 120, "A", true)).is_err(),
            "{key}"
        );
    }
    let mut encoded = serde_json::to_value(plan())?;
    if let Some(obj) = encoded.as_object_mut() {
        obj.remove("expected_after");
    }
    let legacy: ProjectionPlan = serde_json::from_value(encoded)?;
    assert!(verify(&legacy, observe("phone", 8, 120, "A", true)).is_err());
    Ok(())
}

#[test]
fn restored_receipts_recheck_the_proof_not_just_the_verified_flag() -> Result<(), String> {
    let receipt =
        verify(&plan(), observe("phone", 8, 120, "A", true)).map_err(|v| format!("{v:?}"))?;
    let encoded = serde_json::to_value(&receipt).map_err(|e| e.to_string())?;
    for (pointer, replacement) in [
        ("/observed_after/payload/item", json!("B")),
        ("/observed_after/payload/saved", json!(false)),
        ("/observed_after/observed_at_unix_ms", json!(109)),
        ("/outcome/checked_at_unix_ms", json!(119)),
        ("/execution/plan_id", json!("other")),
        ("/precondition/body_id", json!("tablet")),
        ("/status", json!("failed")),
        ("/expected_after", Value::Null),
    ] {
        let mut changed = encoded.clone();
        *changed
            .pointer_mut(pointer)
            .ok_or_else(|| pointer.to_string())? = replacement;
        let restored: EffectReceipt = serde_json::from_value(changed).map_err(|e| e.to_string())?;
        assert!(restored.verified);
        assert!(!restored.is_verified_closed_loop(), "{pointer}");
        assert!(validate_effect_receipt(&restored).is_err());
    }
    Ok(())
}

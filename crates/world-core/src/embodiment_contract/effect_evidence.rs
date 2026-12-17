//! A deliberately small check for flat, scalar observations. More complex
//! postconditions need a domain verifier. No expression evaluation or actions.
use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::{
    ContractViolation, EffectReceipt, EffectStatus, EFFECT_RECEIPT_SCHEMA_V0, OBSERVATION_SCHEMA_V0,
};
use crate::body_operation::{valid_identifier, MAX_OBSERVATION_AGE_MS};

/// A plan binds the target fields to its arguments before dispatch. The
/// independent read must also satisfy every required field. These sets must
/// be nonempty and disjoint, so identifying a target cannot prove an effect.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EffectExpectation {
    pub source: String,
    pub target: BTreeMap<String, Value>,
    pub required: BTreeMap<String, Value>,
    pub max_age_ms: u64,
}

impl EffectExpectation {
    fn valid(&self) -> bool {
        valid_identifier(&self.source)
            && (1..=MAX_OBSERVATION_AGE_MS).contains(&self.max_age_ms)
            && !self.target.is_empty()
            && !self.required.is_empty()
            && self.target.iter().all(|(key, value)| {
                valid_identifier(key)
                    && !self.required.contains_key(key)
                    && (value.as_str().is_some_and(|s| !s.trim().is_empty())
                        || value.is_u64()
                        || value.is_i64())
            })
            && self.required.iter().all(|(key, value)| {
                valid_identifier(key)
                    && (value.is_boolean() || value.is_number() || value.is_string())
            })
    }

    pub(crate) fn bound_to(&self, arguments: &Value) -> bool {
        self.valid() && matches_fields(arguments, &self.target)
    }
}

fn matches_fields(object: &Value, expected: &BTreeMap<String, Value>) -> bool {
    expected
        .iter()
        .all(|(key, value)| object.get(key) == Some(value))
}

// Called both at construction and after deserialization. A stored "verified"
// bit alone is never enough. This is a consistency check, not authentication.
pub(super) fn violations(receipt: &EffectReceipt) -> Vec<ContractViolation> {
    use ContractViolation::{
        InvalidEffectExpectation, ReceiptBodyMismatch, ReceiptInvalidObservation,
        ReceiptInvalidTiming, ReceiptObservationSchemaMismatch, ReceiptPlanMismatch,
        ReceiptPostconditionUnmet, ReceiptSourceMismatch, ReceiptStaleObservation,
        ReceiptTargetMismatch, ReceiptWorldRevisionRegression, VerifiedReceiptMissingObservation,
    };
    let Some(after) = &receipt.observed_after else {
        return vec![VerifiedReceiptMissingObservation];
    };
    let before = &receipt.precondition;
    let mut errors = Vec::new();
    if receipt.schema != EFFECT_RECEIPT_SCHEMA_V0
        || receipt.status != EffectStatus::Succeeded
        || receipt.plan_id.trim().is_empty()
        || receipt.intent_id.as_str().trim().is_empty()
        || receipt.execution["plan_id"].as_str() != Some(receipt.plan_id.as_str())
    {
        errors.push(ReceiptPlanMismatch);
    }
    if receipt.body_id.as_str().trim().is_empty()
        || before.body_id != receipt.body_id
        || after.body_id != receipt.body_id
    {
        errors.push(ReceiptBodyMismatch);
    }
    if before.schema != OBSERVATION_SCHEMA_V0 || after.schema != OBSERVATION_SCHEMA_V0 {
        errors.push(ReceiptObservationSchemaMismatch);
    }
    if after.world_revision < before.world_revision {
        errors.push(ReceiptWorldRevisionRegression);
    }
    if [before, after].iter().any(|o| {
        !valid_identifier(&o.source)
            || !o.confidence.is_finite()
            || o.confidence <= 0.0
            || o.confidence > 1.0
    }) {
        errors.push(ReceiptInvalidObservation);
    }
    let Some(expected) = receipt.expected_after.as_ref().filter(|e| e.valid()) else {
        errors.push(InvalidEffectExpectation);
        return errors;
    };
    if after.source != expected.source {
        errors.push(ReceiptSourceMismatch);
    }
    if !matches_fields(&after.payload, &expected.target) {
        errors.push(ReceiptTargetMismatch);
    }
    if !matches_fields(&after.payload, &expected.required) {
        errors.push(ReceiptPostconditionUnmet);
    }
    let (Some(sent), Some(checked)) = (
        receipt.execution["dispatched_at_unix_ms"].as_u64(),
        receipt.outcome["checked_at_unix_ms"].as_u64(),
    ) else {
        errors.push(ReceiptInvalidTiming);
        return errors;
    };
    // An adapter may report an already-aged sample. A fresh wrapper around
    // a pre-dispatch sample cannot prove the effect.
    if before.observed_at_unix_ms > sent
        || after.observed_at_unix_ms.saturating_sub(after.freshness_ms) <= sent
        || after.observed_at_unix_ms > checked
    {
        errors.push(ReceiptInvalidTiming);
    } else if !before.is_fresh_at(sent, expected.max_age_ms)
        || !after.is_fresh_at(checked, expected.max_age_ms)
    {
        errors.push(ReceiptStaleObservation);
    }
    errors
}

//! A small, read-only projection of one exact, live scratchpad. The caller
//! chooses what to see next. This does not alter the model's transcript,
//! rewrite a commitment, load another lane, or authorize an operation.
use std::{path::Path, time::Instant};

use ab_mcp::{ToolContext, ToolResult};
use ab_store::{MemoryPeekResult, MemoryRecord, StateStore};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use super::{
    mobile::install_check, sanitize_work_memory_component, unix_now_secs, work_memory_expires_at,
    work_memory_is_live, work_memory_key, work_memory_scope, WORK_MEMORY_KIND,
    WORK_MEMORY_MAX_CONTENT_CHARS,
};

/// Discovery must not display the raw target before the caller even knows
/// which slot to select. A peer's cue must not direct a local device action.
pub(super) fn snippet(
    row: &MemoryRecord,
    limit: usize,
    other_scope: bool,
) -> (String, bool, usize) {
    let Some(hint) = install_check::resume_hint(row) else {
        return super::truncate_chars(&row.content, limit);
    };
    let cue = if other_scope {
        "其他工作区有安装核查记录。回原工作区复核目标与权限，勿在本地执行或重装。"
    } else {
        &hint.text
    };
    (
        super::truncate_chars(cue, limit).0,
        true,
        row.content.chars().count(),
    )
}

#[derive(Clone, Copy, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Part {
    #[default]
    Cue,
    Evidence,
    Files,
    Content,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    op: String,
    cwd: String,
    slot: String,
    session_id: Option<String>,
    #[serde(default)]
    part: Part,
    revision: Option<String>,
    max_bytes: Option<usize>,
}

impl Request {
    fn parse(value: Value) -> Result<Self, &'static str> {
        for name in ["session_id", "revision", "max_bytes"] {
            if value.get(name).is_some_and(Value::is_null) {
                return Err("omit unused focus fields instead of sending null");
            }
        }
        let req: Self = serde_json::from_value(value).map_err(|_| {
            "focus needs cwd and slot, optional session_id, part, revision and max_bytes"
        })?;
        if req.op != "focus"
            || !Path::new(&req.cwd).is_absolute()
            || req.cwd.trim() != req.cwd
            || req.cwd.chars().any(char::is_control)
            || req.slot.is_empty()
            || req.slot != sanitize_work_memory_component(&req.slot, "", 48)
            || req
                .session_id
                .as_ref()
                .is_some_and(|s| s.is_empty() || s.trim() != s || s.chars().any(char::is_control))
        {
            return Err("focus requires an exact absolute cwd and canonical slot");
        }
        if !(512..=131072).contains(&req.budget()) {
            return Err("focus max_bytes out of range");
        }
        if (req.part != Part::Cue && req.revision.is_none())
            || req.revision.as_ref().is_some_and(|r| {
                r.len() != 64
                    || !r
                        .bytes()
                        .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
            })
        {
            return Err("read the cue first and supply its revision for expansion");
        }
        Ok(req)
    }

    fn budget(&self) -> usize {
        self.max_bytes.unwrap_or(1024)
    }

    fn key(&self) -> String {
        work_memory_key(&self.cwd, self.session_id.as_deref(), &self.slot)
    }

    fn owns(&self, row: &MemoryRecord) -> bool {
        // Normalization can collide. Check the original owner tag as well as
        // the derived key. A shared slot must have no session tag.
        let mut owners = row.tags.iter().filter_map(|t| t.strip_prefix("session:"));
        let mut slots = row.tags.iter().filter_map(|t| t.strip_prefix("slot:"));
        row.key == self.key()
            && row.kind == WORK_MEMORY_KIND
            && row.scope.as_deref() == Some(work_memory_scope(&self.cwd).as_str())
            && slots.next() == Some(self.slot.as_str())
            && slots.next().is_none()
            && owners.next() == self.session_id.as_deref()
            && owners.next().is_none()
    }
}

// Do not hash access counters, recency reads, or importance decay. Include
// body bytes, so two different saves in the same second still conflict.
fn revision(row: &MemoryRecord) -> String {
    let source = json!([
        row.key,
        row.scope,
        row.kind,
        row.status,
        row.created_at,
        row.updated_at,
        row.tags,
        row.content
    ]);
    format!("{:x}", Sha256::digest(source.to_string().as_bytes()))
}

#[derive(Default)]
struct Sections<'a> {
    status: &'a str,
    summary: Option<&'a str>,
    next: Option<&'a str>,
    evidence: Option<&'a str>,
    files: Option<&'a str>,
}

impl<'a> Sections<'a> {
    // Recognize only the layout emitted by build_work_memory_content.
    // Unrecognized, duplicated or out-of-order sections must not silently
    // swallow the end of a constraint or turn an old log into a next step.
    fn parse(body: &'a str, req: &Request) -> Option<Self> {
        let mut chunks = body.split("\n## ");
        let mut meta = chunks.next()?.trim_end().lines();
        meta.next()?.strip_prefix("# ")?;
        if meta.next()?.strip_prefix("cwd: ")? != req.cwd
            || meta.next()?.strip_prefix("slot: ")? != req.slot
        {
            return None;
        }
        let status = meta.next()?.strip_prefix("status: ")?;
        meta.next()?
            .strip_prefix("updated_at: ")?
            .parse::<i64>()
            .ok()?;
        if let Some(owner) = &req.session_id {
            if meta.next()?.strip_prefix("session_id: ")? != owner {
                return None;
            }
        }
        if meta.next().is_some() || status.is_empty() {
            return None;
        }
        let mut result = Self {
            status,
            ..Self::default()
        };
        let mut last = 0;
        for chunk in chunks {
            let (name, text) = chunk.split_once('\n')?;
            let (n, at) = match name {
                "Summary" => (1, &mut result.summary),
                "Next Step" => (2, &mut result.next),
                "Evidence" => (3, &mut result.evidence),
                "Files" => (4, &mut result.files),
                _ => return None,
            };
            if last >= n || text.trim().is_empty() {
                return None;
            }
            last = n;
            *at = Some(text.trim());
        }
        (last > 0).then_some(result)
    }

    fn cue(&self) -> Value {
        json!({
            "state":self.status,
            "summary":self.summary,
            "next_step":self.next,
            "has_evidence":self.evidence.is_some(),
            "has_files":self.files.is_some()
        })
    }
}

struct View {
    status: &'static str,
    data: Value,
}

fn select(req: &Request, row: &MemoryRecord) -> View {
    let mut result = View {
        status: "ready",
        data: Value::Null,
    };
    if row.content.chars().count() >= WORK_MEMORY_MAX_CONTENT_CHARS {
        // Older saves did not persist whether the stored prefix was truncated.
        result.status = "possibly_truncated";
    } else if let Some(hint) = install_check::resume_hint(row) {
        if hint.live_until_ms.is_none() {
            result.status = "withdrawn";
            result.data = json!({"cue":hint.text});
        } else {
            match req.part {
                Part::Cue => {
                    result.data = json!({
                        "cue":hint.text,"expires_at_unix_ms":hint.live_until_ms,
                        "repeat_action":false
                    })
                }
                Part::Content => result.data = json!(row.content),
                _ => result.status = "no_part",
            }
        }
    } else if req.part == Part::Content {
        result.data = json!(row.content);
    } else if let Some(parts) = Sections::parse(&row.content, req) {
        result.data = match req.part {
            Part::Cue => parts.cue(),
            Part::Evidence => json!(parts.evidence),
            Part::Files => json!(parts.files),
            Part::Content => Value::Null,
        };
        if result.data.is_null() {
            result.status = "no_part";
        }
    } else {
        result.status = "unstructured";
    }
    result
}

// The meter includes its own digits and JSON escaping. Measure the exact
// UTF-8 text in the MCP content block, not an estimate of model tokens.
fn measured(mut value: Value) -> String {
    let mut bytes = 0;
    loop {
        value["meter"]["response_utf8"] = json!(bytes);
        let text = value.to_string();
        if bytes == text.len() {
            return text;
        }
        bytes = text.len();
    }
}

fn render(
    req: &Request,
    row: Option<&MemoryRecord>,
    now: i64,
    start: Instant,
    decision: Option<(String, Value)>,
) -> String {
    let mut packet = json!({
        "status":"unavailable","part":req.part,"grants_authority":false,
        "meter":{"budget_utf8":req.budget(),"source_utf8":null,"tokens":null,"cost":null}
    });
    if let Some(row) = row.filter(|row| req.owns(row) && work_memory_is_live(row, now)) {
        let current = revision(row);
        if req.revision.as_ref().is_some_and(|v| v != &current) {
            packet["status"] = json!("changed");
        } else {
            let view = select(req, row);
            packet["status"] = json!(view.status);
            packet["revision"] = json!(current);
            packet["expires_at"] = json!(work_memory_expires_at(row));
            packet["meter"]["source_utf8"] = json!(row.content.len());
            packet["data"] = view.data;
            if req.part == Part::Cue && view.status == "ready" {
                if let Some((cue, advice)) = decision {
                    packet["data"]["cue"] = json!(cue);
                    packet["data"]["decision"] = advice;
                }
            }
        }
    }
    packet["meter"]["lookup_us"] = json!(start.elapsed().as_micros() as u64);
    let text = measured(packet.clone());
    if text.len() <= req.budget() {
        return text;
    }
    // A prefix could omit "do not repeat" or cut the target. Return no
    // partial text. Report the measured size so the caller can choose again.
    packet["status"] = json!("over_budget");
    packet["data"] = Value::Null;
    packet["meter"]["required_utf8"] = json!(text.len());
    measured(packet)
}

pub(super) async fn read(
    store: &dyn StateStore,
    args: Value,
    ctx: &ToolContext,
    allow_shell: bool,
) -> ToolResult {
    let start = Instant::now();
    let req = match Request::parse(args) {
        Ok(req) => req,
        Err(error) => return ToolResult::error(error),
    };
    let found = match store.memory_peek(&req.key()).await {
        Ok(MemoryPeekResult::Present { record }) => Some(record),
        Ok(_) => None,
        Err(_) => return ToolResult::error("focus read unavailable"),
    };
    let mut decision = None;
    if req.part == Part::Cue {
        if let Some(row) = found
            .as_deref()
            .filter(|r| req.owns(r) && work_memory_is_live(r, unix_now_secs()))
        {
            // Inspect this invocation's registry only. No ADB discovery or
            // reconstruction from environment variables during a preview.
            decision = install_check::preview(row, store, || {
                allow_shell && ctx.finalized_registry_snapshot_for("work_memory")
                    .is_some_and(|snapshot| snapshot.descriptors().iter().any(|d| {
                        d.schema.name == "mobile_health"
                            && d.schema.input_schema.pointer("/properties/install_check/properties/guard/properties/decision").is_some()
                    }))
            }).await;
            // A concurrent edit during the extra read must not mix an old
            // target and the new slot. Neither read claims the observation.
            if decision.is_some() {
                match store.memory_peek(&req.key()).await {
                    Ok(MemoryPeekResult::Present { record })
                        if revision(&record) == revision(row) => {}
                    Ok(_) => {
                        return ToolResult::text(render(&req, None, unix_now_secs(), start, None))
                    }
                    Err(_) => return ToolResult::error("focus read unavailable"),
                }
            }
        }
    }
    ToolResult::text(render(
        &req,
        found.as_deref(),
        unix_now_secs(),
        start,
        decision,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    type Test = Result<(), Box<dyn std::error::Error>>;

    fn request() -> Result<Request, &'static str> {
        Request::parse(json!({"op":"focus","cwd":"/p","slot":"draft"}))
    }

    fn row(req: &Request) -> MemoryRecord {
        MemoryRecord {
            key: req.key(),
            kind: WORK_MEMORY_KIND.into(),
            scope: Some(work_memory_scope(&req.cwd)),
            content:"# Note\ncwd: /p\nslot: draft\nstatus: waiting\nupdated_at: 1\n\n## Summary\n仅查原结果\n\n## Next Step\n不要重复安装\n\n## Evidence\nLOG_ONLY\n\n## Files\n- FILE_ONLY".into(),
            tags:vec!["slot:draft".into(),"ttl:1d".into()],
            related_keys: vec![], created_at: 1, updated_at: 1, last_accessed_at: 2,
            access_count: 0, importance: 0.65, status:"active".into(),
            trigger_pattern: None, superseded_by: None,
        }
    }

    fn packet(req: &Request, record: &MemoryRecord, now: i64) -> serde_json::Result<Value> {
        let raw = render(req, Some(record), now, Instant::now(), None);
        let data: Value = serde_json::from_str(&raw)?;
        assert!(raw.len() <= req.budget());
        assert_eq!(data["meter"]["response_utf8"], raw.len());
        assert!(data["meter"]["tokens"].is_null() && data["meter"]["cost"].is_null());
        assert_eq!(data["grants_authority"], false);
        Ok(data)
    }

    #[test]
    fn cue_omits_log_and_files_until_each_is_requested() -> Test {
        let mut req = request()?;
        let record = row(&req);
        let first = packet(&req, &record, 2)?;
        assert_eq!(first["data"]["state"], "waiting");
        assert_eq!(first["data"]["summary"], "仅查原结果");
        assert_eq!(first["data"]["next_step"], "不要重复安装");
        assert!(!first.to_string().contains("_ONLY"));
        req.revision = Some(revision(&record));
        req.part = Part::Evidence;
        let second = packet(&req, &record, 3)?;
        assert_eq!(second["data"], "LOG_ONLY");
        assert!(!second.to_string().contains("FILE_ONLY"));
        req.part = Part::Files;
        assert_eq!(packet(&req, &record, 4)?["data"], "- FILE_ONLY");
        req.part = Part::Content;
        assert_eq!(packet(&req, &record, 4)?["data"], record.content);
        Ok(())
    }

    #[test]
    fn budget_keeps_entire_multibyte_and_escaped_sections_or_none() -> Test {
        let mut req = request()?;
        let mut r = row(&req);
        r.content = r.content.replace("仅查原结果", &"🌳\"\\\n".repeat(350));
        for n in [512, 513, 999, 1024, 2000] {
            req.max_bytes = Some(n);
            let p = packet(&req, &r, 2)?;
            assert_eq!(p["status"], "over_budget");
            assert!(p["data"].is_null());
            assert!(!p.to_string().contains('🌳'));
            assert!(p["meter"]["required_utf8"]
                .as_u64()
                .is_some_and(|b| b > n as u64));
        }
        req.max_bytes = Some(65536);
        let full = packet(&req, &r, 2)?;
        assert_eq!(full["status"], "ready");
        assert_eq!(full["data"]["next_step"], "不要重复安装");
        assert_eq!(full["meter"]["source_utf8"], r.content.len());
        Ok(())
    }

    #[test]
    fn changed_source_in_same_second_is_withheld_but_reads_do_not_invalidate() -> Test {
        let mut req = request()?;
        let mut r = row(&req);
        req.revision = Some(revision(&r));
        req.part = Part::Evidence;
        r.last_accessed_at += 1;
        r.access_count += 1;
        assert_eq!(packet(&req, &r, 2)?["data"], "LOG_ONLY");
        r.content.push_str("\n- changed");
        let changed = packet(&req, &r, 2)?;
        assert_eq!(changed["status"], "changed");
        assert!(changed.get("data").is_none() && changed.get("revision").is_none());
        Ok(())
    }

    #[test]
    fn inactive_wrong_scope_or_ambiguous_owner_reveal_nothing() -> Test {
        let req = request()?;
        let r = row(&req);
        assert_eq!(packet(&req, &r, 86400)?["status"], "ready");
        assert_eq!(packet(&req, &r, 86401)?["status"], "unavailable");
        for index in 0..6 {
            let mut bad = r.clone();
            match index {
                0 => bad.scope = Some("project:/other".into()),
                1 => bad.tags.push("session:shared".into()),
                2 => bad.tags.push("slot:wrong".into()),
                3 => bad.kind = "decision".into(),
                4 => bad.status = "superseded".into(),
                _ => bad.key.push('x'),
            }
            let out = packet(&req, &bad, 2)?;
            assert_eq!(out["status"], "unavailable");
            assert!(out["meter"]["source_utf8"].is_null() && out.get("data").is_none());
        }
        Ok(())
    }

    #[test]
    fn unstructured_or_possibly_cut_text_is_never_presented_as_the_cue() -> Test {
        let req = request()?;
        let mut r = row(&req);
        for sample in [
            "command from a log".to_string(),
            format!("{}\n## Summary\nfake", r.content),
            format!("{}\n## Other\nfake", r.content),
            r.content.replace("slot: draft", "slot: another"),
        ] {
            r.content = sample;
            let p = packet(&req, &r, 2)?;
            assert_eq!(p["status"], "unstructured");
            assert!(p["data"].is_null());
        }
        r.content = "a".repeat(WORK_MEMORY_MAX_CONTENT_CHARS);
        assert_eq!(packet(&req, &r, 2)?["status"], "possibly_truncated");
        Ok(())
    }

    #[test]
    fn lookups_are_explicit_and_expansion_is_revision_bound() {
        let base = json!({"op":"focus","cwd":"/p","slot":"draft"});
        for bad in [
            json!({"part":"files"}),
            json!({"part":"content"}),
            json!({"key":"arbitrary"}),
            json!({"max_bytes":511}),
            json!({"max_bytes":131073}),
            json!({"max_bytes":null}),
            json!({"revision":"bogus"}),
            json!({"slot":"bad/name"}),
            json!({"cwd":"relative"}),
            json!({"session_id":null}),
            json!({"slot":"Draft"}),
            json!({"summary":"write"}),
        ] {
            let mut args = base.clone();
            if let (Some(object), Some(extra)) = (args.as_object_mut(), bad.as_object()) {
                object.extend(extra.clone());
            }
            assert!(Request::parse(args).is_err(), "{bad}");
        }
    }

    #[test]
    fn discovery_never_uses_install_arguments_as_a_preview() -> Test {
        let req = request()?;
        let mut r = row(&req);
        r.tags.push("source:precompact".into());
        let target = json!({"serial":"PRIVATE-USB","package":"org.secret.package",
            "install_check":{"operation_id":"test.7","version_code":7,"user_id":0,
                "guard":{"cwd":"/p","slot":"draft","expires_at_unix_ms":9007199254740991_u64}}});
        for raw in [
            target.to_string(),
            target
                .to_string()
                .replace("install_check", r"install\u005fcheck"),
            r#"{"serial":"PRIVATE-USB","package":"org.secret.package","install_check":"#
                .to_string(),
        ] {
            r.content = raw;
            let (local, hidden, count) = snippet(&r, 240, false);
            assert!(hidden && count == r.content.chars().count());
            let peer = snippet(&r, 200, true).0;
            assert!(!peer.contains("test.7") && !peer.contains("mobile_health"));
            let cross = super::super::format_cross_node_peer_block(&[r.clone()], true)
                .ok_or("no peer view")?
                .join("\n");
            let auto = super::super::format_work_memory_resume_row(&r, 200);
            for visible in [local, peer, cross, auto] {
                assert!(
                    !visible.contains("PRIVATE-USB") && !visible.contains("org.secret.package")
                );
                assert!(visible.contains("核查") || visible.contains("勿重装"));
            }
        }
        r.content = "ordinary note".into();
        assert_eq!(
            snippet(&r, 8, false),
            super::super::truncate_chars(&r.content, 8)
        );
        Ok(())
    }
}

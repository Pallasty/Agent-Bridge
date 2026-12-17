//! A single, scoped read for resuming a pending Android install. No installer,
//! foreground window, logcat, screenshots, UI dump or automatic fallback.
mod checkin;
mod decision;

pub(in crate::mcp_tools) use decision::preview;

use std::time::{Duration, SystemTime, UNIX_EPOCH};

use ab_mcp::ToolResult;
use ab_store::{MemoryPeekResult, MemoryRecord, StateStore};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::time::Instant;

use super::{adb_args, run_adb_command, AdbCommandOutput};
use crate::mcp_tools::{
    sanitize_work_memory_component, unix_now_secs, work_memory_is_live, work_memory_key,
    work_memory_scope, WORK_MEMORY_KIND,
};

pub(super) fn schema() -> Value {
    json!({
        "type": "object",
        "additionalProperties": false,
        "required": ["operation_id", "user_id", "version_code"],
        "description": "Only query the exact serial/package for this Android user. Omit include_ui/log_lines. Use a fresh operation_id when the goal changes.",
        "properties": {
            "operation_id": {"type":"string", "minLength":1, "maxLength":128},
            "user_id": {"type":"integer", "minimum":0, "maximum":2147483647},
            "version_code": {"type":"integer", "minimum":0, "maximum":MAX_SAFE_INTEGER},
            "reader":{"enum":["list","checkin_v1"],"description":"Default list. For confirmed Android 4.4 use explicit checkin_v1 (one named package). No fallback."},
            "guard": {
                "type":"object", "additionalProperties":false,
                "description":"Optional resume guard. Save the exact mobile_health arguments as JSON content in this project work_memory slot first. Clear or change to withdraw. Never grants authority.",
                "required":["cwd","slot","expires_at_unix_ms"],
                "properties":{
                    "cwd":{"type":"string","minLength":1},
                    "slot":{"type":"string","minLength":1,"maxLength":48},
                    "expires_at_unix_ms":{"type":"integer","minimum":1,"maximum":MAX_SAFE_INTEGER},
                    "decision":decision::schema(),
                    "user_state":{"enum":["unspecified","awaiting_reply","replied","taken_over"],"description":"Record an existing interaction. A reply does not prove effect. Takeover stops reads."}
                }
            }
        }
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    serial: String,
    package: String,
    install_check: Check,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Check {
    operation_id: String,
    user_id: u32,
    version_code: u64,
    #[serde(default)]
    reader: Reader,
    guard: Option<Guard>,
}

#[derive(Debug, Default, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Reader {
    #[default]
    List,
    CheckinV1,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Guard {
    cwd: String,
    slot: String,
    expires_at_unix_ms: u64,
    decision: Option<decision::Plan>,
    #[serde(default)]
    user_state: UserState,
}

#[derive(Default, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum UserState {
    #[default]
    Unspecified,
    AwaitingReply,
    Replied,
    TakenOver,
}

const MAX_SAFE_INTEGER: u64 = (1 << 53) - 1;

fn valid_package(name: &str) -> bool {
    // ADB shell joins remote arguments. Only an Android identifier may enter
    // the remote command, never arbitrary shell syntax or an option.
    name.len() <= 255
        && name.contains('.')
        && name.split('.').all(|part| {
            part.as_bytes().first().is_some_and(u8::is_ascii_alphabetic)
                && part.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
        })
}

fn parse(args: &Value) -> Result<Request, &'static str> {
    let req: Request = serde_json::from_value(args.clone())
        .map_err(|_| "install_check requires serial, package, operation_id, user_id and version_code, plus optional reader, timeout_ms and guard")?;
    let check = &req.install_check;
    if req.serial.is_empty()
        || req.serial.len() > 256
        || req.serial.starts_with('-')
        || !req.serial.bytes().all(|c| c.is_ascii_graphic())
        || !valid_package(&req.package)
        || check.operation_id.is_empty()
        || check.operation_id.len() > 128
        || !check
            .operation_id
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._:-".contains(&c))
        || check.user_id > i32::MAX as u32
        || check.version_code > MAX_SAFE_INTEGER
        || (check.reader == Reader::CheckinV1 && check.version_code > i32::MAX as u64)
        || args.get("timeout_ms").is_some_and(Value::is_null)
        || req
            .timeout_ms
            .is_some_and(|t| !(1000..=120000).contains(&t))
    {
        return Err("invalid install_check target or timeout");
    }
    if args["install_check"]
        .get("guard")
        .is_some_and(Value::is_null)
    {
        return Err("guard must not be null");
    }
    if let Some(guard) = &check.guard {
        if args["install_check"]["guard"]
            .get("decision")
            .is_some_and(Value::is_null)
            || !std::path::Path::new(&guard.cwd).is_absolute()
            || guard.cwd.trim() != guard.cwd
            || guard.cwd.chars().any(char::is_control)
            || guard.slot.is_empty()
            || guard.slot != sanitize_work_memory_component(&guard.slot, "", 48)
            || !(1..=MAX_SAFE_INTEGER).contains(&guard.expires_at_unix_ms)
        {
            return Err("invalid install_check work_memory guard");
        }
    }
    Ok(req)
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

impl Guard {
    fn owns(&self, record: &MemoryRecord) -> bool {
        record.kind == WORK_MEMORY_KIND
            && record.key == work_memory_key(&self.cwd, None, &self.slot)
            && record.scope.as_deref() == Some(work_memory_scope(&self.cwd).as_str())
            && (self.decision.is_none() || {
                let mut slots = record.tags.iter().filter_map(|t| t.strip_prefix("slot:"));
                slots.next() == Some(self.slot.as_str())
                    && slots.next().is_none()
                    && !record.tags.iter().any(|tag| tag.starts_with("session:"))
            })
    }

    // The task record is a freshness constraint, never an instruction source.
    // The current call has to supply the same target and operation explicitly.
    async fn current(
        &self,
        store: Option<&dyn StateStore>,
        args: &Value,
    ) -> Result<(), &'static str> {
        let store = store.ok_or("guard_unavailable")?;
        let key = work_memory_key(&self.cwd, None, &self.slot);
        let row = store
            .memory_peek(&key)
            .await
            .map_err(|_| "guard_unavailable")?;
        let MemoryPeekResult::Present { record } = row else {
            return Err("withdrawn_or_changed");
        };
        if !self.owns(&record)
            || !work_memory_is_live(&record, unix_now_secs())
            || serde_json::from_str::<Value>(&record.content).as_ref().ok() != Some(args)
        {
            return Err("withdrawn_or_changed");
        }
        if now_ms() >= self.expires_at_unix_ms {
            return Err("expired");
        }
        Ok(())
    }
}

/// Render a bounded cue, never the stored serial, command or free-form text.
/// Bootstrap reads no device and never turns remembered arguments into authority.
pub(in crate::mcp_tools) fn resume_cue(record: &MemoryRecord) -> Option<String> {
    resume_hint(record).map(|hint| hint.text)
}

pub(in crate::mcp_tools) struct ResumeHint {
    pub(in crate::mcp_tools) text: String,
    // Only live, properly bound checks can disclose the saved target on an
    // explicit second read. Neither the view nor this deadline grants access.
    pub(in crate::mcp_tools) live_until_ms: Option<u64>,
}

impl ResumeHint {
    fn stopped(text: String) -> Self {
        Self {
            text,
            live_until_ms: None,
        }
    }
}

pub(in crate::mcp_tools) fn resume_hint(record: &MemoryRecord) -> Option<ResumeHint> {
    if !record.content.trim_start().starts_with('{') {
        return None;
    }
    let args: Value = match serde_json::from_str(&record.content) {
        Ok(value) => value,
        Err(_)
            if record.content.contains("install_check")
                || (record.content.contains("\"serial\"")
                    && record.content.contains("\"package\"")) =>
        {
            return Some(ResumeHint::stopped(
                "安装核查记录不完整，停止并复核原记录。".into(),
            ));
        }
        Err(_) => return None,
    };
    args.get("install_check")?;
    let Ok(req) = parse(&args) else {
        return Some(ResumeHint::stopped(
            "安装核查参数不完整，停止并复核原记录。".into(),
        ));
    };
    let Some(guard) = req.install_check.guard else {
        return Some(ResumeHint::stopped(
            "安装核查没有关联当前任务，先复核目标与授权。".into(),
        ));
    };
    let operation = req.install_check.operation_id;
    let cue = if !guard.owns(record) || now_ms() >= guard.expires_at_unix_ms {
        "安装核查已过期或项目不符，停止。"
    } else if guard.user_state == UserState::TakenOver {
        "用户已接管，停止核查、提醒和重装。"
    } else if let Some(plan) = &guard.decision {
        let message = plan.stop_before_read(guard.user_state).map_or(
            "先用 work_memory focus 核对是否仍需查包，勿自动重发。",
            |s| s.cue,
        );
        return Some(ResumeHint {
            text: format!("{message}勿重装。op={operation}"),
            live_until_ms: Some(guard.expires_at_unix_ms),
        });
    } else {
        let status = match guard.user_state {
            UserState::AwaitingReply => "已提问，勿重复打扰。",
            UserState::Replied => "用户已答复，仍须独立核查。",
            _ => "先查原安装结果。",
        };
        return Some(ResumeHint {
            text: format!(
                "{status}用 work_memory.get 复核原目标及当前授权，必要时只读 mobile_health.install_check，勿重装。op={operation}"
            ),
            live_until_ms: Some(guard.expires_at_unix_ms),
        });
    };
    Some(ResumeHint::stopped(format!("{cue}op={operation}")))
}

#[derive(Debug, PartialEq, Eq)]
enum Readback {
    Listed(u64),
    NotListed,
    Skipped(decision::Choice),
    Unknown(&'static str),
}

fn readback(out: &AdbCommandOutput, package: &str) -> Readback {
    if !out.ok() || out.truncated || !out.stderr.trim().is_empty() {
        return Readback::Unknown("incomplete_package_query");
    }
    // Android's package filter is a substring test. Do not accept a sibling
    // variant or return unrelated package names to the model.
    let mut found = None;
    for line in out.stdout.lines().map(str::trim).filter(|s| !s.is_empty()) {
        let mut fields = line.split_ascii_whitespace();
        let Some(name) = fields.next().and_then(|f| f.strip_prefix("package:")) else {
            return Readback::Unknown("unexpected_package_output");
        };
        let Some(code) = fields
            .next()
            .and_then(|f| f.strip_prefix("versionCode:"))
            .filter(|s| s.bytes().all(|c| c.is_ascii_digit()))
            .and_then(|s| s.parse::<u64>().ok())
            .filter(|n| *n <= MAX_SAFE_INTEGER)
        else {
            return Readback::Unknown("version_unavailable");
        };
        if fields.next().is_some() || !valid_package(name) || !name.contains(package) {
            return Readback::Unknown("unexpected_package_output");
        }
        if name == package && found.replace(code).is_some() {
            return Readback::Unknown("ambiguous_package_output");
        }
    }
    found.map_or(Readback::NotListed, Readback::Listed)
}

impl Request {
    async fn query(
        &self,
        args: &Value,
        store: Option<&dyn StateStore>,
        reads: &mut u8,
    ) -> Readback {
        let check = &self.install_check;
        if let Some(guard) = &check.guard {
            if let Err(reason) = guard.current(store, args).await {
                return Readback::Unknown(reason);
            }
        }
        let cmd = match check.reader {
            Reader::List => adb_args(&[
                "shell",
                "cmd",
                "package",
                "list",
                "packages",
                "--user",
                &check.user_id.to_string(),
                "--show-versioncode",
                &self.package,
            ]),
            Reader::CheckinV1 => {
                adb_args(&["shell", "dumpsys", "package", "--checkin", &self.package])
            }
        };
        *reads = 1;
        let read = run_adb_command(Some(&self.serial), &cmd, self.timeout_ms.unwrap_or(5000));
        tokio::pin!(read);
        let result = if let Some(guard) = &check.guard {
            // Dropping a pending read also drops the kill-on-drop ADB child.
            let out = loop {
                tokio::select! {
                    result = &mut read => break result,
                    _ = tokio::time::sleep(Duration::from_millis(100)) => {
                        if let Err(reason) = guard.current(store, args).await {
                            return Readback::Unknown(reason);
                        }
                    }
                }
            };
            if let Err(reason) = guard.current(store, args).await {
                return Readback::Unknown(reason);
            }
            out
        } else {
            read.await
        };
        match result {
            Ok(out) if check.reader == Reader::CheckinV1 => {
                checkin::read(&out, &self.package, check.user_id)
            }
            Ok(out) => readback(&out, &self.package),
            Err(_) => Readback::Unknown("adb_unavailable"),
        }
    }
}

pub(super) async fn execute(args: Value, store: Option<&dyn StateStore>) -> ToolResult {
    let req = match parse(&args) {
        Ok(req) => req,
        Err(error) => return ToolResult::error(error),
    };
    let check = &req.install_check;
    let start = Instant::now();
    let started_ms = now_ms();
    let budget = req.timeout_ms.unwrap_or(5000);
    let remaining = check.guard.as_ref().map_or(budget, |g| {
        budget.min(g.expires_at_unix_ms.saturating_sub(started_ms))
    });
    let mut reads = 0;
    let user_state = check
        .guard
        .as_ref()
        .map(|g| g.user_state)
        .unwrap_or_default();
    let mut outcome = if user_state == UserState::TakenOver {
        Readback::Unknown("user_took_over")
    } else if remaining == 0 {
        Readback::Unknown("expired")
    } else {
        tokio::time::timeout(
            Duration::from_millis(remaining),
            decision::run(&req, &args, store, &mut reads),
        )
        .await
        .unwrap_or(Readback::Unknown("check_timeout"))
    };
    let end = now_ms();
    let elapsed = start.elapsed().as_millis() as u64;
    if end < started_ms
        || check
            .guard
            .as_ref()
            .is_some_and(|g| end >= g.expires_at_unix_ms)
    {
        outcome = Readback::Unknown("expired");
    } else if elapsed >= remaining {
        outcome = Readback::Unknown("check_timeout");
    }
    let plan = check.guard.as_ref().and_then(|g| g.decision.as_ref());
    let (status, reason, version, next) = match outcome {
        Readback::Skipped(choice) => ("skipped", choice.reason, None, choice.next),
        Readback::Listed(v) if v == check.version_code => (
            "matched",
            "exact_package_version",
            Some(v),
            plan.map_or("return_to_task", decision::Plan::matched),
        ),
        Readback::Listed(v) => (
            "unmet",
            "different_version",
            Some(v),
            plan.map_or("check_original_install_result", decision::Plan::unmet),
        ),
        Readback::NotListed => (
            "unmet",
            "package_not_listed",
            None,
            plan.map_or("check_original_install_result", decision::Plan::unmet),
        ),
        Readback::Unknown(reason @ ("withdrawn_or_changed" | "expired" | "user_took_over")) => {
            ("withdrawn", reason, None, "stop")
        }
        Readback::Unknown(reason) if plan.is_some() => ("unknown", reason, None, "main_review"),
        Readback::Unknown(reason) => ("unknown", reason, None, "reconcile_observation"),
    };
    ToolResult::json_text(&json!({
        "status":status, "reason":reason, "operation_id":check.operation_id,
        "serial":req.serial, "package":req.package, "user_id":check.user_id,
        "expected_version_code":check.version_code, "observed_version_code":version,
        "observation":{
            "reader":check.reader,
            "source":"android_package_manager", "read_id":uuid::Uuid::new_v4().to_string(),
            "started_at_unix_ms":started_ms, "finished_at_unix_ms":end,
            "elapsed_ms":elapsed, "adb_reads":reads, "guarded":check.guard.is_some()
        },
        "verification":{
            "predicate":"package_version_listed_for_user", "verified":status=="matched",
            "causal_attribution":"unknown", "task_completion_verified":false
        },
        "recovery":{"next_check":next, "repeat_action":false,"grants_authority":false,
                    "user_state":user_state,"repeat_prompt":false}
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn target() -> Value {
        json!({
            "serial":"emulator-5001", "package":"org.example.app",
            "install_check":{"user_id":10,"version_code":4_294_967_296_u64,"operation_id":"task.1"}
        })
    }

    fn output(text: &str) -> AdbCommandOutput {
        AdbCommandOutput {
            exit_code: 0,
            stdout: text.into(),
            stderr: String::new(),
            duration_ms: 5,
            truncated: false,
        }
    }

    #[test]
    fn only_exact_packages_qualify_even_when_adb_lists_siblings() {
        let package = "org.example.app";
        let sibling = "package:org.example.app.beta versionCode:1\n";
        assert_eq!(readback(&output(sibling), package), Readback::NotListed);
        assert_eq!(
            readback(
                &output(&format!(
                    "{sibling}package:{package} versionCode:4294967296\r\n"
                )),
                package
            ),
            Readback::Listed(4_294_967_296)
        );
        assert_eq!(readback(&output(""), package), Readback::NotListed);
    }

    #[tokio::test]
    async fn missing_store_cannot_be_mistaken_for_cancellation_or_trigger_a_read(
    ) -> Result<(), &'static str> {
        let mut args = target();
        args["install_check"]["guard"] = json!({
            "cwd":"/project", "slot":"pending", "expires_at_unix_ms": now_ms()+10_000,
        });
        let mut reads = 0;
        assert_eq!(
            parse(&args)?.query(&args, None, &mut reads).await,
            Readback::Unknown("guard_unavailable")
        );
        assert_eq!(reads, 0);
        Ok(())
    }

    #[test]
    fn malformed_partial_or_failed_queries_are_unknown() {
        let package = "org.example.app";
        let valid = "package:org.example.app versionCode:1";
        for text in [
            format!("{valid}\n{valid}"),
            format!("{valid}\nError: permission denied"),
            format!("{valid} other"),
            "package:org.example.app".into(),
            "package:org.example.app versionCode:-1".into(),
            "package:unrelated.package versionCode:2".into(),
            "package:org.example.app versionCode:9007199254740992".into(),
        ] {
            assert!(
                matches!(readback(&output(&text), package), Readback::Unknown(_)),
                "{text}"
            );
        }
        for out in [
            AdbCommandOutput {
                exit_code: 1,
                ..output(valid)
            },
            AdbCommandOutput {
                stderr: "warning".into(),
                ..output(valid)
            },
            AdbCommandOutput {
                truncated: true,
                ..output(valid)
            },
        ] {
            assert!(matches!(readback(&out, package), Readback::Unknown(_)));
        }
    }

    #[test]
    fn invalid_or_ambiguous_targets_do_not_enable_a_broad_read() {
        assert!(parse(&target()).is_ok());
        for (key, value) in [
            ("package", json!("org.bad;id")),
            ("package", json!("org._bad")),
            ("package", json!("org..bad")),
            ("package", json!("a.b\n")),
            ("serial", json!("-d")),
            ("serial", json!(" ")),
            ("serial", Value::Null),
            ("install_check", Value::Null),
            ("include_ui", json!(false)),
            ("log_lines", json!(1)),
            ("timeout_ms", json!(122_000)),
            ("timeout_ms", Value::Null),
        ] {
            let mut args = target();
            args[key] = value;
            assert!(parse(&args).is_err(), "{key}");
        }
        for (key, value) in [
            ("user_id", json!(-1)),
            ("user_id", json!("current")),
            ("reader", json!(null)),
            ("reader", json!("auto")),
            ("reader", json!("checkin_v1")),
            ("operation_id", json!(" ")),
            ("version_code", json!(1.5)),
            ("version_code", json!(MAX_SAFE_INTEGER + 1)),
            ("guard", Value::Null),
            (
                "guard",
                json!({"cwd":"relative","slot":"active","expires_at_unix_ms":12}),
            ),
            (
                "guard",
                json!({"cwd":"/project","slot":"a/b","expires_at_unix_ms":12}),
            ),
            ("consent", json!(true)),
        ] {
            let mut args = target();
            args["install_check"][key] = value;
            assert!(parse(&args).is_err(), "{key}");
        }
    }
}

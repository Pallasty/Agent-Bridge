//! Optional decision for an existing installation. Host statements can stop
//! a read, never prove success or enable an action. No retries after a crash.
use ab_store::{
    InstallProbeAction as Action, InstallProbeResult as Outcome, InstallProbeState as State,
    MemoryRecord, StateStore,
};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use super::{now_ms, parse, Guard, Readback, Request, UserState};

pub(super) fn schema() -> Value {
    json!({
        "type":"object","additionalProperties":false,
        "description":"Optional one-shot check. Copy installer.report or a current host state. Declare both branches before the read. No action or authority. Inspect via work_memory focus first.",
        "required":["host","read_allowed","if_match","if_unmet"],
        "properties":{
            "host":{"enum":["cancelled","failed","conflict","unknown","reported_success","pending","needs_user","already_checked"]},
            "read_allowed":{"type":"boolean","description":"Additional veto only. Independently check current permission."},
            "if_match":{"enum":["return_to_task","hold"]},
            "if_unmet":{"enum":["review_install","hold"]}
        }
    })
}

#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Host {
    Cancelled,
    Failed,
    Conflict,
    Unknown,
    ReportedSuccess,
    Pending,
    NeedsUser,
    AlreadyChecked,
}

#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
enum OnMatch {
    ReturnToTask,
    Hold,
}

#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
enum OnUnmet {
    ReviewInstall,
    Hold,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Plan {
    host: Host,
    read_allowed: bool,
    if_match: OnMatch,
    if_unmet: OnUnmet,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) struct Choice {
    pub(super) reason: &'static str,
    pub(super) next: &'static str,
    pub(super) cue: &'static str,
}

impl Choice {
    const fn new(reason: &'static str, next: &'static str, cue: &'static str) -> Self {
        Self { reason, next, cue }
    }

    fn previous(state: State) -> Self {
        match state {
            State::InFlightOrInterrupted => Self::new(
                "read_started",
                "review_previous",
                "核查在途或中断，结果未决。先查原回执，勿重发。",
            ),
            State::OtherRequest => Self::new(
                "operation_reused",
                "stop",
                "同一操作已绑定其他参数，停止并复核原目标。",
            ),
            State::Recorded(result) => match result {
                Outcome::Matched => Self::new(
                    "previous_match",
                    "review_previous",
                    "上次核查曾匹配。先查原回执与当前任务，不能作为新验效。",
                ),
                Outcome::Unmet => Self::new(
                    "previous_unmet",
                    "review_previous",
                    "上次核查未满足预期。回看安装器结果，勿重发。",
                ),
                Outcome::Unresolved => Self::new(
                    "previous_unresolved",
                    "review_previous",
                    "上次核查未决，先查原回执和缺失依据。",
                ),
            },
            _ => UNAVAILABLE,
        }
    }
}

const UNAVAILABLE: Choice =
    Choice::new("probe_unavailable", "stop", "无法核对已发出的核查，停止。");
const READ: Choice = Choice::new(
    "answers_change_next_step",
    "read_package_once",
    "两种答案会改变下一步。复核目标与当前权限后，最多查一次指定包。",
);

impl Plan {
    pub(super) fn matched(&self) -> &'static str {
        match self.if_match {
            OnMatch::ReturnToTask => "return_to_task",
            OnMatch::Hold => "hold",
        }
    }

    pub(super) fn unmet(&self) -> &'static str {
        match self.if_unmet {
            OnUnmet::ReviewInstall => "check_original_install_result",
            OnUnmet::Hold => "hold",
        }
    }

    pub(super) fn stop_before_read(&self, state: UserState) -> Option<Choice> {
        let blocked = match self.host {
            _ if state == UserState::TakenOver => {
                Choice::new("user_took_over", "stop", "用户已接管，停止。")
            }
            Host::Cancelled => Choice::new(
                "installer_cancelled",
                "stop",
                "安装器报告取消，操作者未知。停止本次安装路径。",
            ),
            Host::Failed => Choice::new(
                "installer_failed",
                "stop",
                "安装器明确报告失败，停止并保留原错误。",
            ),
            Host::Conflict => Choice::new(
                "conflicting_report",
                "main_review",
                "信息冲突或不完整，主 Agent 先核原始结果。",
            ),
            Host::AlreadyChecked => Choice::new(
                "host_has_result",
                "review_previous",
                "主机已有结果，先复核同一目标的证据。",
            ),
            _ if state == UserState::AwaitingReply => {
                Choice::new("already_asked", "wait", "已经提问，等待回复，勿重复打扰。")
            }
            Host::Pending => Choice::new(
                "installer_pending",
                "wait",
                "安装器仍在处理，等待状态变化。",
            ),
            Host::NeedsUser if state == UserState::Replied => Choice::new(
                "already_replied",
                "main_review",
                "已有答复，复核最新结果。勿重复提问。",
            ),
            Host::NeedsUser => Choice::new(
                "needs_person_review",
                "main_review",
                "主 Agent 核对是否确需本人操作，勿自动提醒。",
            ),
            _ if !self.read_allowed => {
                Choice::new("read_not_allowed", "stop", "当前没有核查许可，停止。")
            }
            _ if self.matched() == self.unmet() => Choice::new(
                "same_next_step",
                "hold",
                "两种答案都不改变下一步，无需查设备。",
            ),
            Host::ReportedSuccess | Host::Unknown => return None,
        };
        Some(blocked)
    }
}

struct Probe {
    operation: String,
    request: String,
}

impl Probe {
    fn new(guard: &Guard, op: &str, args: &Value) -> Self {
        // The operation is unique across slots in one project. A change to
        // the target, branch, reader or expiry cannot release its first claim.
        let digest = |v: &Value| format!("{:x}", Sha256::digest(v.to_string().as_bytes()));
        // Guard::current compares JSON values. A different key order from
        // another client must identify the same request, even with preserve_order.
        let mut canonical = args.clone();
        canonical.sort_all_objects();
        Self {
            operation: digest(&json!([guard.cwd, op])),
            request: digest(&canonical),
        }
    }

    async fn run(&self, store: &dyn StateStore, action: Action) -> Result<State, Choice> {
        store
            .install_probe(&self.operation, &self.request, action)
            .await
            .map_err(|_| UNAVAILABLE)
    }
}

/// Preview in focus. No claim, write, ADB, model, or implicit prompt.
pub(in crate::mcp_tools) async fn preview(
    record: &MemoryRecord,
    store: &dyn StateStore,
    can_check: impl FnOnce() -> bool + Send,
) -> Option<(String, Value)> {
    if !record.content.trim_start().starts_with('{') {
        return None;
    }
    let args: Value = serde_json::from_str(&record.content).ok()?;
    let req = parse(&args).ok()?;
    let check = &req.install_check;
    let guard = check.guard.as_ref()?;
    let plan = guard.decision.as_ref()?;
    if !guard.owns(record)
        || now_ms() >= guard.expires_at_unix_ms
        || guard.user_state == UserState::TakenOver
    {
        return None;
    }
    let choice = if let Some(why) = plan.stop_before_read(guard.user_state) {
        why
    } else {
        let probe = Probe::new(guard, &check.operation_id, &args);
        match probe.run(store, Action::Inspect).await {
            Ok(State::Available) if can_check() => READ,
            Ok(State::Available) => Choice::new(
                "check_not_exposed_or_denied",
                "stop",
                "当前连接缺少对应能力或权限，停止。",
            ),
            Ok(state) => Choice::previous(state),
            Err(why) => why,
        }
    };
    Some((
        format!("{}勿重装。op={}", choice.cue, check.operation_id),
        json!({"next_check":choice.next,"reason":choice.reason,
        "if_match":plan.matched(),"if_unmet":plan.unmet(),
        "repeat_prompt":false,"task_completion_verified":false}),
    ))
}

pub(super) async fn run(
    req: &Request,
    args: &Value,
    store: Option<&dyn StateStore>,
    reads: &mut u8,
) -> Readback {
    let check = &req.install_check;
    let Some((guard, plan)) = check
        .guard
        .as_ref()
        .and_then(|g| g.decision.as_ref().map(|p| (g, p)))
    else {
        return req.query(args, store, reads).await;
    };
    if let Err(reason) = guard.current(store, args).await {
        return Readback::Unknown(reason);
    }
    if let Some(why) = plan.stop_before_read(guard.user_state) {
        return Readback::Skipped(why);
    }
    let Some(db) = store else {
        return Readback::Skipped(UNAVAILABLE);
    };
    let probe = Probe::new(guard, &check.operation_id, args);
    match probe
        .run(
            db,
            Action::Claim {
                expires_at_ms: guard.expires_at_unix_ms as i64,
            },
        )
        .await
    {
        Ok(State::Acquired) => {}
        Ok(s) => return Readback::Skipped(Choice::previous(s)),
        Err(why) => return Readback::Skipped(why),
    }
    // Query checks the live slot again immediately before dispatch, while
    // waiting, and after the process exits. A timeout can leave a claim only.
    let answer = req.query(args, store, reads).await;
    let result = match answer {
        Readback::Listed(v) if v == check.version_code => Outcome::Matched,
        Readback::Listed(_) | Readback::NotListed => Outcome::Unmet,
        _ => Outcome::Unresolved,
    };
    if probe.run(db, Action::Finish(result)).await.is_err() {
        return Readback::Unknown("probe_unavailable");
    }
    if let Err(reason) = guard.current(store, args).await {
        return Readback::Unknown(reason);
    }
    answer
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn request_digest_matches_guard_equality_across_client_key_orders() {
        let guard = Guard {
            cwd: "/fixture".into(),
            slot: "same".into(),
            expires_at_unix_ms: 42,
            decision: None,
            user_state: UserState::Unspecified,
        };
        let a = json!({"serial":"x","install_check":{"user_id":10,"version_code":42}});
        let mut b = json!({"install_check":{"version_code":42,"user_id":10},"serial":"x"});
        let saved = Probe::new(&guard, "o", &a);
        assert_eq!(saved.request, Probe::new(&guard, "o", &b).request);
        b["install_check"]["version_code"] = json!(43);
        let changed = Probe::new(&guard, "o", &b);
        assert_eq!(saved.operation, changed.operation);
        assert_ne!(saved.request, changed.request);
    }

    #[test]
    fn only_unresolved_actionable_and_allowed_branches_can_request_io() {
        for host in [
            Host::Unknown,
            Host::ReportedSuccess,
            Host::Failed,
            Host::Cancelled,
            Host::Conflict,
            Host::Pending,
            Host::NeedsUser,
            Host::AlreadyChecked,
        ] {
            for user in [
                UserState::Unspecified,
                UserState::AwaitingReply,
                UserState::Replied,
                UserState::TakenOver,
            ] {
                for read_allowed in [false, true] {
                    for if_match in [OnMatch::Hold, OnMatch::ReturnToTask] {
                        for if_unmet in [OnUnmet::Hold, OnUnmet::ReviewInstall] {
                            let plan = Plan {
                                host,
                                read_allowed,
                                if_match,
                                if_unmet,
                            };
                            let useful = matches!(if_match, OnMatch::ReturnToTask)
                                || matches!(if_unmet, OnUnmet::ReviewInstall);
                            let admitted = matches!(host, Host::Unknown | Host::ReportedSuccess)
                                && read_allowed
                                && useful
                                && matches!(user, UserState::Unspecified | UserState::Replied);
                            assert_eq!(plan.stop_before_read(user).is_none(), admitted);
                        }
                    }
                }
            }
        }
    }
}

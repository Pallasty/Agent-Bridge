//! ADB can exit 0 after an installer failure. Preserve the transport record
//! separately from the installer's report. Neither proves the desired effect.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Report {
    Cancelled,
    Failed,
    ReportedSuccess,
    Unknown,
    Conflict,
}

impl Report {
    pub(super) fn label(self) -> &'static str {
        match self {
            Self::Cancelled => "cancelled",
            Self::Failed => "failed",
            Self::ReportedSuccess => "reported_success",
            Self::Unknown => "unknown",
            Self::Conflict => "conflict",
        }
    }

    pub(super) fn status(self, exit_code: i32) -> &'static str {
        match self {
            Self::ReportedSuccess => "ok",
            Self::Unknown if exit_code == 0 => "unknown",
            _ => "error",
        }
    }

    pub(super) fn next(self) -> &'static str {
        match self {
            Self::Cancelled | Self::Failed | Self::Conflict => "stop",
            Self::ReportedSuccess | Self::Unknown => "mobile_health.install_check",
        }
    }
}

fn installation_line(line: &str) -> Option<&str> {
    if let Some(extra) = line.strip_prefix("adb: failed to install ") {
        // The location can contain spaces and Windows drive separators.
        let (path, payload) = extra.rsplit_once(": Failure")?;
        if path.trim().is_empty() {
            return None;
        }
        return Some(payload);
    }
    line.strip_prefix("Failure")
        .filter(|rest| rest.is_empty() || rest.starts_with([' ', '\t', '[', ':']))
}

pub(super) fn classify(exit_code: i32, stdout: &str, stderr: &str, truncated: bool) -> Report {
    if truncated {
        return Report::Conflict;
    }
    let mut success = false;
    let mut failure = None;
    let mut command_error = exit_code != 0;
    for line in stdout.lines().chain(stderr.lines()).map(str::trim) {
        if line == "Success" {
            success = true;
            continue;
        }
        if let Some(payload) = installation_line(line) {
            let Some(raw) = payload
                .trim()
                .strip_prefix('[')
                .and_then(|s| s.strip_suffix(']'))
            else {
                return Report::Conflict;
            };
            let code = raw.split_once(':').map_or(raw, |(head, _)| head).trim();
            if code.is_empty()
                || raw.contains(['[', ']'])
                || failure.is_some_and(|prev| prev != code)
            {
                return Report::Conflict;
            }
            failure = Some(code);
        } else if line.starts_with("adb:")
            || line.starts_with("Error:")
            || line.starts_with("error:")
            || line.starts_with("Error ")
            || line.starts_with("failed to install ")
            || line.starts_with("java.lang.")
            || line.starts_with("Exception occurred")
            || line.starts_with("INSTALL_FAILED_")
            || line.starts_with("INSTALL_PARSE_FAILED_")
        {
            command_error = true;
        }
    }
    if success && (failure.is_some() || command_error) {
        return Report::Conflict;
    }
    match failure {
        Some("INSTALL_FAILED_CANCELLED_BY_USER") => Report::Cancelled,
        Some(_) => Report::Failed,
        None if success => Report::ReportedSuccess,
        None => Report::Unknown,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const CANCEL: &str = "Failure [INSTALL_FAILED_CANCELLED_BY_USER]";

    #[test]
    fn installer_cancellation_overrides_a_zero_exit_on_either_stream() {
        for (stdout, stderr) in [(CANCEL, ""), ("", CANCEL)] {
            let report = classify(0, stdout, stderr, false);
            assert_eq!(report, Report::Cancelled);
            assert_eq!(report.status(0), "error");
            assert_eq!(report.next(), "stop");
        }
    }

    #[test]
    fn no_actor_inference_from_names_or_quoted_diagnostics() {
        for s in [
            "previous log: Failure [INSTALL_FAILED_CANCELLED_BY_USER]",
            "/tmp/INSTALL_FAILED_CANCELLED_BY_USER.apk",
            "Success pending",
            "",
            "Failures: 0",
        ] {
            assert_eq!(classify(0, s, "", false), Report::Unknown);
        }
        assert_eq!(
            classify(
                0,
                "Failure [INSTALL_FAILED_CANCELLED_BY_USER_AGAIN]",
                "",
                false
            ),
            Report::Failed
        );
        assert_eq!(classify(1,"","adb: failed to install C:\\a b.apk: Failure [INSTALL_FAILED_CANCELLED_BY_USER: cancelled]",false),Report::Cancelled);
    }

    #[test]
    fn conflicting_or_partial_answers_never_become_an_ok() {
        for s in [
            CANCEL,
            "Failure [unclosed",
            "adb: error: offline",
            "INSTALL_FAILED_OTHER",
            "Error: connection closed",
            "Failure: installer stopped",
            "Error [INSTALL_FAILED_OTHER]",
            "java.lang.SecurityException: not allowed",
            "failed to install /tmp/example.apk",
        ] {
            assert_eq!(classify(0, "Success\r\n", s, false), Report::Conflict);
        }
        assert_eq!(classify(0, "Success", "", true), Report::Conflict);
        assert_eq!(classify(0, "Success", "", false), Report::ReportedSuccess);
        assert_eq!(classify(-1, "", "timeout", false).status(-1), "error");
        assert_eq!(classify(0, "", "", false).status(0), "unknown");
    }
}

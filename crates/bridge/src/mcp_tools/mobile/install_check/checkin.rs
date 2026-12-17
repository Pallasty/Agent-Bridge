//! Android 4.4 Settings.dumpPackageLPr emits "vers,1", an exact pkg row,
//! then pkg-usr rows. Do not treat a missing row or the header alone as
//! proof of absence: the legacy shell protocol may lose the remote status.
use std::collections::HashSet;

use super::{AdbCommandOutput, Readback};

fn decimal(field: &str, max: u64) -> Option<u64> {
    if field.len() > 1 && field.starts_with('0') {
        return None;
    }
    field
        .bytes()
        .all(|byte| byte.is_ascii_digit())
        .then(|| field.parse::<u64>().ok())
        .flatten()
        .filter(|value| *value <= max)
}

fn state(flags: &str) -> Option<bool> {
    match flags.as_bytes() {
        [installed @ (b'i' | b'I'), b'b' | b'B', b's' | b'S', b'l' | b'L'] => {
            Some(*installed == b'I')
        }
        _ => None,
    }
}

pub(super) fn read(out: &AdbCommandOutput, package: &str, user: u32) -> Readback {
    const MAX_ID: u64 = i32::MAX as u64;
    if !out.ok() || out.truncated || !out.stderr.trim().is_empty() || !out.stdout.ends_with('\n') {
        return Readback::Unknown("incomplete_package_query");
    }
    let mut lines = out.stdout.lines().map(|s| s.trim_end_matches('\r'));
    if lines.next() != Some("vers,1") {
        return Readback::Unknown("unsupported_checkin_format");
    }
    let Some(row) = lines.next() else {
        return Readback::Unknown("checkin_no_package_row");
    };
    let fields: Vec<_> = row.split(',').collect();
    let ["pkg", name, uid, version, first, updated, installer] = fields.as_slice() else {
        return Readback::Unknown("unexpected_package_output");
    };
    if *name != package
        || decimal(uid, MAX_ID).is_none()
        || decimal(first, i64::MAX as u64).is_none()
        || decimal(updated, i64::MAX as u64).is_none()
        || installer.is_empty()
    {
        return Readback::Unknown("unexpected_package_output");
    }
    let Some(version) = decimal(version, MAX_ID) else {
        return Readback::Unknown("version_unavailable");
    };
    let mut seen = HashSet::new();
    let mut installed = None;
    for line in lines {
        let fields: Vec<_> = line.split(',').collect();
        let ["pkg-usr", id, flags, enabled, caller] = fields.as_slice() else {
            // Also reject dis/dis-usr (a different, hidden system package)
            // and a second package rather than joining cross-package rows.
            return Readback::Unknown("unexpected_package_output");
        };
        let (Some(id), Some(present)) = (decimal(id, MAX_ID), state(flags)) else {
            return Readback::Unknown("invalid_checkin_user");
        };
        if !seen.insert(id) || decimal(enabled, 4).is_none() || caller.is_empty() {
            return Readback::Unknown("invalid_checkin_user");
        }
        if id == u64::from(user) {
            installed = Some(present);
        }
    }
    match installed {
        Some(true) => Readback::Listed(version),
        Some(false) => Readback::NotListed,
        None => Readback::Unknown("checkin_no_user_row"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const PACKAGE: &str = "com.android.settings";
    const RECORD: &str = "vers,1\npkg,com.android.settings,1000,25,1,2,?\n";
    const INSTALLED: &str = "pkg-usr,0,IbsL,0,?\n";

    fn output(text: &str) -> AdbCommandOutput {
        AdbCommandOutput {
            stdout: text.to_string(),
            stderr: String::new(),
            exit_code: 0,
            truncated: false,
            duration_ms: 1,
        }
    }

    #[test]
    fn reads_only_the_requested_user_of_the_exact_package() {
        let raw = format!("{RECORD}pkg-usr,10,ibSL,0,?\n{INSTALLED}").replace('\n', "\r\n");
        let out = output(&raw);
        assert_eq!(read(&out, PACKAGE, 0), Readback::Listed(25));
        assert_eq!(read(&out, PACKAGE, 10), Readback::NotListed);
        assert_eq!(
            read(&out, PACKAGE, 12),
            Readback::Unknown("checkin_no_user_row")
        );
        assert!(matches!(
            read(&out, "com.android.setting", 0),
            Readback::Unknown(_)
        ));
    }

    #[test]
    fn no_empty_partial_shifted_or_ambiguous_success() {
        let raw = format!("{RECORD}{INSTALLED}");
        for bad in [
            "".into(),
            "vers,1\n".into(),
            RECORD.into(),
            raw.trim_end().to_string(),
            raw.replace("vers,1", "vers,2"),
            raw.replace("25,", "2147483648,"),
            raw.replace("25,", "-1,"),
            raw.replace("25,", "025,"),
            raw.replace("IbsL", "Ibs"),
            raw.replace("IbsL", "IbZL"),
            raw.replace("IbsL", "IbsL,extra"),
            raw.replace("pkg,", "dis,"),
            raw.replace("pkg-usr,", "dis-usr,"),
            raw.replace("pkg-usr,0", "pkg-usr,00"),
            raw.replace(",1000,", ",,"),
            raw.replace(",0,?", ",42,?"),
            format!("{raw}{INSTALLED}"),
            format!("{raw}{RECORD}"),
            format!("{raw}dis,com.android.settings,1000,2,1,2,?\n"),
            format!("{raw}Permission Denial\n"),
        ] {
            assert!(
                matches!(read(&output(&bad), PACKAGE, 0), Readback::Unknown(_)),
                "{bad:?}"
            );
        }
        for out in [
            AdbCommandOutput {
                truncated: true,
                ..output(&raw)
            },
            AdbCommandOutput {
                exit_code: 1,
                ..output(&raw)
            },
            AdbCommandOutput {
                stderr: "warning".into(),
                ..output(&raw)
            },
        ] {
            assert!(matches!(read(&out, PACKAGE, 0), Readback::Unknown(_)));
        }
    }
}

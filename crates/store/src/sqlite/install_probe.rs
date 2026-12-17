//! Node-local, no memory tags, raw target, request body or remote sync.
//! A crash after claiming leaves the check unresolved, never available again
//! during that guard's lifetime. Only a later claim reclaims expired space.

use std::time::{SystemTime, UNIX_EPOCH};

use ab_core::{Error, Result};
use tokio_rusqlite::rusqlite::OptionalExtension;
use tokio_rusqlite::{params, rusqlite, Connection};

use super::{is_lower_hex_sha256, RusqliteResult};
use crate::{
    InstallProbeAction as Action, InstallProbeResult as Outcome, InstallProbeState as State,
};

const MAX_ACTIVE_PROBES: i64 = 4096;

pub(super) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS install_probes (
    operation_sha256 TEXT PRIMARY KEY NOT NULL CHECK (length(operation_sha256) = 64),
    request_sha256 TEXT NOT NULL CHECK (length(request_sha256) = 64),
    expires_ms INTEGER NOT NULL,
    disposition INTEGER NOT NULL CHECK(disposition BETWEEN 0 AND 3)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_install_probe_expiry ON install_probes(expires_ms);
";

fn now_ms() -> RusqliteResult<i64> {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .and_then(|d| i64::try_from(d.as_millis()).ok())
        .ok_or(rusqlite::Error::InvalidQuery)
}

fn inspect(db: &rusqlite::Connection, op: &str, request: &str, now: i64) -> RusqliteResult<State> {
    let row: Option<(String, i64)> = db
        .query_row(
            "SELECT request_sha256, disposition FROM install_probes
             WHERE operation_sha256=?1 AND expires_ms>?2",
            params![op, now],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    let Some((previous, state)) = row else {
        // Preview and claim share this check. A preview does not delete expired rows.
        let active: i64 = db.query_row(
            "SELECT count(*) FROM install_probes WHERE expires_ms>?1",
            [now],
            |r| r.get(0),
        )?;
        if active >= MAX_ACTIVE_PROBES {
            return Err(rusqlite::Error::InvalidQuery);
        }
        return Ok(State::Available);
    };
    if previous != request {
        return Ok(State::OtherRequest);
    }
    Ok(match state {
        0 => State::InFlightOrInterrupted,
        1 => State::Recorded(Outcome::Matched),
        2 => State::Recorded(Outcome::Unmet),
        3 => State::Recorded(Outcome::Unresolved),
        _ => return Err(rusqlite::Error::InvalidQuery),
    })
}

pub(super) async fn apply(
    conn: &Connection,
    operation: &str,
    request: &str,
    action: Action,
) -> Result<State> {
    if !is_lower_hex_sha256(operation) || !is_lower_hex_sha256(request) {
        return Err(Error::Backend("invalid install probe digest".into()));
    }
    let op = operation.to_owned();
    let req = request.to_owned();
    conn.call(move |db| apply_local(db, &op, &req, action))
        .await
        .map_err(|e| Error::Backend(format!("install probe: {e}")))
}

fn apply_local(
    db: &mut rusqlite::Connection,
    op: &str,
    req: &str,
    action: Action,
) -> RusqliteResult<State> {
    db.execute_batch(SCHEMA)?;
    match action {
        Action::Inspect => inspect(db, op, req, now_ms()?),
        Action::Claim { expires_at_ms } => {
            let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            let now = now_ms()?;
            if expires_at_ms <= now {
                return Err(rusqlite::Error::InvalidQuery);
            }
            tx.execute("DELETE FROM install_probes WHERE expires_ms <= ?1", [now])?;
            let previous = inspect(&tx, op, req, now)?;
            if previous != State::Available {
                return Ok(previous);
            }
            // The immediate transaction serializes capacity checks and claims.
            let n = tx.execute(
                "INSERT INTO install_probes
                 (operation_sha256, request_sha256, expires_ms, disposition)
                 VALUES (?1,?2,?3,0)",
                params![op, req, expires_at_ms],
            )?;
            if n != 1 {
                return Err(rusqlite::Error::InvalidQuery);
            }
            tx.commit()?;
            Ok(State::Acquired)
        }
        Action::Finish(result) => {
            let value = match result {
                Outcome::Matched => 1,
                Outcome::Unmet => 2,
                Outcome::Unresolved => 3,
            };
            let n = db.execute(
                "UPDATE install_probes SET disposition=?1
                 WHERE operation_sha256=?2 AND request_sha256=?3
                   AND disposition=0 AND expires_ms>?4",
                params![value, op, req, now_ms()?],
            )?;
            if n != 1 {
                return Err(rusqlite::Error::InvalidQuery);
            }
            Ok(State::Recorded(result))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{SqliteStore, StateStore};

    type Test = std::result::Result<(), Box<dyn std::error::Error>>;

    #[test]
    fn install_probe_full_store_keeps_live_claims_and_reuses_only_expired_space() -> Test {
        let mut db = rusqlite::Connection::open_in_memory()?;
        db.execute_batch(SCHEMA)?;
        let until = now_ms()? + 60_000;
        let req = "a".repeat(64);
        let op = "b".repeat(64);
        db.execute(
            "WITH RECURSIVE seq(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM seq WHERE x+1<?1)
             INSERT INTO install_probes SELECT printf('%064x', x), ?2, ?3, 0 FROM seq",
            params![MAX_ACTIVE_PROBES, req, until],
        )?;
        let claim = Action::Claim {
            expires_at_ms: until,
        };
        assert!(apply_local(&mut db, &op, &req, Action::Inspect).is_err());
        assert!(apply_local(&mut db, &op, &req, claim).is_err());
        let old = "0".repeat(64);
        assert_eq!(
            apply_local(&mut db, &old, &req, Action::Inspect)?,
            State::InFlightOrInterrupted
        );
        db.execute(
            "UPDATE install_probes SET expires_ms=0 WHERE operation_sha256=?1",
            [&old],
        )?;
        assert_eq!(
            apply_local(&mut db, &op, &req, Action::Inspect)?,
            State::Available
        );
        let count = |db: &rusqlite::Connection| {
            db.query_row(
                "SELECT count(*) FROM install_probes WHERE expires_ms=0",
                [],
                |r| r.get::<_, i64>(0),
            )
        };
        assert_eq!(count(&db)?, 1);
        assert_eq!(apply_local(&mut db, &op, &req, claim)?, State::Acquired);
        assert_eq!(count(&db)?, 0);
        Ok(())
    }

    #[tokio::test]
    async fn install_probe_cross_connection_claim_and_completion_are_conditional() -> Test {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("isolated.sqlite");
        let first = SqliteStore::open(&path).await?;
        let second = SqliteStore::open(&path).await?;
        {
            let db = rusqlite::Connection::open(&path)?;
            let present: i64 = db.query_row(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='install_probes'",
                [],
                |r| r.get(0),
            )?;
            assert_eq!(
                present, 0,
                "opening the store must not create install_probes"
            );
        }
        let op = "a".repeat(64);
        let req = "b".repeat(64);
        let other = "c".repeat(64);
        let claim = Action::Claim {
            expires_at_ms: now_ms()? + 60_000,
        };
        assert_eq!(
            first.install_probe(&op, &req, Action::Inspect).await?,
            State::Available
        );
        let (x, y) = tokio::join!(
            first.install_probe(&op, &req, claim),
            second.install_probe(&op, &req, claim)
        );
        let states = [x?, y?];
        assert!(
            states.contains(&State::Acquired) && states.contains(&State::InFlightOrInterrupted)
        );
        assert_eq!(
            first.install_probe(&op, &other, claim).await?,
            State::OtherRequest
        );
        assert!(second
            .install_probe(&op, &other, Action::Finish(Outcome::Matched))
            .await
            .is_err());
        assert_eq!(
            first
                .install_probe(&op, &req, Action::Finish(Outcome::Unmet))
                .await?,
            State::Recorded(Outcome::Unmet)
        );
        assert!(second
            .install_probe(&op, &req, Action::Finish(Outcome::Matched))
            .await
            .is_err());
        assert_eq!(
            second.install_probe(&op, &req, claim).await?,
            State::Recorded(Outcome::Unmet)
        );
        assert!(second
            .install_probe("not a hash", &req, claim)
            .await
            .is_err());
        assert!(second
            .install_probe(&other, &req, Action::Claim { expires_at_ms: 0 })
            .await
            .is_err());
        Ok(())
    }
}

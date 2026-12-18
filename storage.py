"""Durable storage and state transitions for QBind V2.

The plugin deliberately keeps this storage local to QBind.  Other plugins
should use the public resolver APIs instead of reading this database.

The legacy ``binds.json`` file is imported as *declared* data only.  A legacy
row is never promoted to ``verified`` merely because it was present in the
old file or because Gensokyo accepted a type=5 mapping update.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional


PERSONAL_DECLARED = "declared"
PERSONAL_VERIFIED = "verified"
PERSONAL_UNBIND_PENDING = "unbind_pending"
PERSONAL_REVOKED = "revoked"

GROUP_DECLARED = "declared"
GROUP_PENDING_VERIFICATION = "pending_verification"
GROUP_VERIFIED = "verified"
GROUP_CONFLICT = "conflict"
GROUP_REVOKED = "revoked"

MEMBERSHIP_VERIFIED = "verified"
MEMBERSHIP_REVOKED = "revoked"

REQUEST_PENDING = "pending"
REQUEST_COMPLETED = "completed"
REQUEST_CANCELED = "canceled"
REQUEST_EXPIRED = "expired"
REQUEST_FAILED = "failed"
REQUEST_BACKEND_UNKNOWN = "backend_unknown"

EMAIL_CHALLENGE_PENDING = "pending"
EMAIL_CHALLENGE_VERIFIED = "verified"
EMAIL_CHALLENGE_EXPIRED = "expired"
EMAIL_CHALLENGE_CANCELED = "canceled"
EMAIL_CHALLENGE_FAILED = "failed"

# Kind discriminator for ``gsk_sync_state``: which type=5 write a row records.
MAPPING_PERSONAL = "personal"
MAPPING_GROUP = "group"


class QbindStorageError(RuntimeError):
    """Base class for storage and state-transition failures."""


class BindingConflictError(QbindStorageError):
    """Raised when a requested identity is already owned by another record."""


class BindingVersionConflictError(QbindStorageError):
    """Raised when a binding changed between the caller's read and its write."""


class LegacyMigrationError(QbindStorageError):
    """Raised when the legacy JSON cannot be safely migrated."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalise(value: object, field: str) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError(f"{field} must not be empty")
    return text


def _digest(scope: str, value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return hashlib.sha256(f"{scope}\x00{value}".encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class PersonalBinding:
    bot_scope: str
    external_user_id: str
    canonical_user_id: Optional[str]
    binding_status: str
    verification_source: Optional[str]
    bound_by_user_id: Optional[str]
    verified_by: Optional[str]
    created_at: str
    verified_at: Optional[str]
    updated_at: str
    version: int
    last_error: Optional[str]
    # 远端 type=5 行的当前锚点（最近一次成功写入的 real 值；从未同步则 None）。
    # virtual 只是业务键，不再假设它是 GSK 行锚（设计 §3.3）。
    remote_anchor: Optional[str] = None


@dataclass(frozen=True)
class GroupBinding:
    bot_scope: str
    virtual_group_id: str
    real_group_id: Optional[str]
    group_name: Optional[str]
    binding_status: str
    verification_source: Optional[str]
    bound_by_user_id: Optional[str]
    verified_by: Optional[str]
    created_at: str
    verified_at: Optional[str]
    updated_at: str
    version: int
    last_error: Optional[str]
    remote_anchor: Optional[str] = None


@dataclass(frozen=True)
class ReplacementEvent:
    """顶替业务取证行：谁顶替谁、凭据与远端去向（明文风格，同 group_binding_history）。"""

    event_id: int
    bot_scope: str
    canonical_user_id: str
    old_external_user_id: str
    old_binding_status: str
    new_external_user_id: str
    email_challenge_id: Optional[str]
    remote_action: Optional[str]
    created_at: str


@dataclass(frozen=True)
class VerifiedPair:
    """Same-Bot personal and group bindings, both independently verified."""

    personal: PersonalBinding
    group: GroupBinding


@dataclass(frozen=True)
class GskSyncState:
    """The local row version whose type=5 write Gensokyo already accepted.

    QBind rewrites GSK mappings only when the recorded ``(canonical_id,
    local_version)`` no longer matches the live binding row, because a repeat
    write of an existing value is rejected by Gensokyo rather than being
    idempotent.  The persistent "current remote row anchor" lives on the
    binding rows themselves (``remote_anchor``), not here.
    """

    bot_scope: str
    external_id: str
    mapping_kind: str
    canonical_id: str
    local_version: int
    synced_at: str


@dataclass(frozen=True)
class GroupUserMembership:
    """A verified user/group relationship observed by an explicit command.

    The row is intentionally keyed by the Bot namespace and virtual IDs.  The
    real IDs are the current QBind projection and are refreshed when a
    verified mapping is replaced.  Read methods still join the live binding
    tables, so revoked identities stop being returned without deleting the
    historical observation.
    """

    bot_scope: str
    virtual_group_id: str
    real_group_id: str
    group_name: Optional[str]
    virtual_user_id: str
    real_user_id: str
    membership_status: str
    source: str
    first_seen_at: str
    last_seen_at: str


@dataclass(frozen=True)
class ConfirmationRequest:
    request_id: str
    request_kind: str
    bot_scope: str
    actor_user_id: str
    external_user_id: Optional[str]
    external_group_id: Optional[str]
    candidate_id: Optional[str]
    group_name: Optional[str]
    expected_version: Optional[int]
    status: str
    result_code: Optional[str]
    last_error: Optional[str]
    created_at: str
    expires_at: float
    updated_at: str


@dataclass(frozen=True)
class EmailChallenge:
    challenge_id: str
    purpose: str
    bot_scope: str
    actor_user_id: str
    external_user_id: Optional[str]
    external_group_id: Optional[str]
    candidate_id: Optional[str]
    group_name: Optional[str]
    expected_version: Optional[int]
    target_email_digest: str
    code_digest: str
    attempts: int
    max_attempts: int
    status: str
    created_at: str
    expires_at: float
    updated_at: str


@dataclass(frozen=True)
class EmailChallengeAttempt:
    accepted: bool
    reason: str
    challenge: Optional[EmailChallenge]


@dataclass(frozen=True)
class MigrationResult:
    imported: int
    skipped: int
    backup_path: Optional[str]


class QbindStore:
    """Small SQLite store with explicit, auditable state transitions."""

    def __init__(self, db_path: os.PathLike[str] | str, legacy_json_path: os.PathLike[str] | str):
        self.db_path = Path(db_path)
        self.legacy_json_path = Path(legacy_json_path)
        self._lock = threading.RLock()
        self.migration_error: Optional[str] = None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialise()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path), timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def _initialise(self) -> None:
        with self._lock:
            connection = self._connect()
            try:
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS personal_bindings (
                        bot_scope TEXT NOT NULL,
                        external_user_id TEXT NOT NULL,
                        canonical_user_id TEXT,
                        binding_status TEXT NOT NULL,
                        verification_source TEXT,
                        bound_by_user_id TEXT,
                        verified_by TEXT,
                        created_at TEXT NOT NULL,
                        verified_at TEXT,
                        updated_at TEXT NOT NULL,
                        version INTEGER NOT NULL DEFAULT 1,
                        last_error TEXT,
                        PRIMARY KEY (bot_scope, external_user_id)
                    );

                    CREATE INDEX IF NOT EXISTS ix_personal_canonical
                    ON personal_bindings (bot_scope, canonical_user_id);

                    CREATE TABLE IF NOT EXISTS group_bindings (
                        bot_scope TEXT NOT NULL,
                        virtual_group_id TEXT NOT NULL,
                        real_group_id TEXT,
                        group_name TEXT,
                        binding_status TEXT NOT NULL,
                        verification_source TEXT,
                        bound_by_user_id TEXT,
                        verified_by TEXT,
                        created_at TEXT NOT NULL,
                        verified_at TEXT,
                        updated_at TEXT NOT NULL,
                        version INTEGER NOT NULL DEFAULT 1,
                        last_error TEXT,
                        PRIMARY KEY (bot_scope, virtual_group_id)
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS uq_group_active_real
                    ON group_bindings (bot_scope, real_group_id)
                    WHERE real_group_id IS NOT NULL
                      AND binding_status IN ('verified', 'pending_verification');

                    CREATE UNIQUE INDEX IF NOT EXISTS uq_group_active_real_declared
                    ON group_bindings (bot_scope, real_group_id)
                    WHERE real_group_id IS NOT NULL
                      AND binding_status IN ('verified', 'pending_verification', 'declared');

                    CREATE INDEX IF NOT EXISTS ix_group_real
                    ON group_bindings (bot_scope, real_group_id);

                    CREATE TABLE IF NOT EXISTS group_user_memberships (
                        bot_scope TEXT NOT NULL,
                        virtual_group_id TEXT NOT NULL,
                        virtual_user_id TEXT NOT NULL,
                        real_group_id TEXT NOT NULL,
                        real_user_id TEXT NOT NULL,
                        group_name TEXT,
                        membership_status TEXT NOT NULL,
                        source TEXT NOT NULL,
                        first_seen_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL,
                        PRIMARY KEY (bot_scope, virtual_group_id, virtual_user_id)
                    );

                    CREATE INDEX IF NOT EXISTS ix_membership_real_group
                    ON group_user_memberships (
                        bot_scope, real_group_id, membership_status
                    );

                    CREATE INDEX IF NOT EXISTS ix_membership_real_user
                    ON group_user_memberships (
                        bot_scope, real_user_id, membership_status
                    );

                    CREATE TABLE IF NOT EXISTS group_binding_history (
                        history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        bot_scope TEXT NOT NULL,
                        virtual_group_id TEXT NOT NULL,
                        real_group_id TEXT,
                        binding_status TEXT NOT NULL,
                        operation_id TEXT,
                        actor_user_id TEXT,
                        verification_source TEXT,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS confirmation_requests (
                        request_id TEXT PRIMARY KEY,
                        request_kind TEXT NOT NULL,
                        bot_scope TEXT NOT NULL,
                        actor_user_id TEXT NOT NULL,
                        external_user_id TEXT,
                        external_group_id TEXT,
                        candidate_id TEXT,
                        group_name TEXT,
                        expected_version INTEGER,
                        status TEXT NOT NULL,
                        result_code TEXT,
                        last_error TEXT,
                        created_at TEXT NOT NULL,
                        expires_at REAL NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS email_challenges (
                        challenge_id TEXT PRIMARY KEY,
                        purpose TEXT NOT NULL,
                        bot_scope TEXT NOT NULL,
                        actor_user_id TEXT NOT NULL,
                        external_user_id TEXT,
                        external_group_id TEXT,
                        candidate_id TEXT,
                        group_name TEXT,
                        expected_version INTEGER,
                        target_email_digest TEXT NOT NULL,
                        code_digest TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        max_attempts INTEGER NOT NULL DEFAULT 5,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        expires_at REAL NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS ix_email_challenge_lookup
                    ON email_challenges (
                        purpose, bot_scope, actor_user_id, status, created_at
                    );

                    CREATE INDEX IF NOT EXISTS ix_confirmation_lookup
                    ON confirmation_requests (
                        request_kind, bot_scope, actor_user_id, status, created_at
                    );

                    CREATE TABLE IF NOT EXISTS audit_log (
                        audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_type TEXT NOT NULL,
                        bot_scope TEXT NOT NULL,
                        subject_type TEXT NOT NULL,
                        subject_digest TEXT,
                        actor_digest TEXT,
                        from_status TEXT,
                        to_status TEXT,
                        operation_id TEXT,
                        details_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS storage_meta (
                        meta_key TEXT PRIMARY KEY,
                        meta_value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS gsk_sync_state (
                        bot_scope TEXT NOT NULL,
                        external_id TEXT NOT NULL,
                        mapping_kind TEXT NOT NULL,
                        canonical_id TEXT NOT NULL,
                        local_version INTEGER NOT NULL,
                        synced_at TEXT NOT NULL,
                        PRIMARY KEY (bot_scope, external_id, mapping_kind)
                    );

                    CREATE TABLE IF NOT EXISTS replacement_events (
                        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        bot_scope TEXT NOT NULL,
                        canonical_user_id TEXT NOT NULL,
                        old_external_user_id TEXT NOT NULL,
                        old_binding_status TEXT NOT NULL,
                        new_external_user_id TEXT NOT NULL,
                        email_challenge_id TEXT,
                        remote_action TEXT,
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS ix_replacement_canonical
                    ON replacement_events (bot_scope, canonical_user_id, event_id);

                    CREATE INDEX IF NOT EXISTS ix_replacement_old
                    ON replacement_events (bot_scope, old_external_user_id, event_id);
                    """
                )
                # A trusted real identity may legitimately have more than one
                # virtual user row (for example, group-isolated virtual IDs).
                # Unverified declarations must still be unique so that two
                # users cannot claim the same canonical ID before review.
                connection.execute("DROP INDEX IF EXISTS uq_personal_active_canonical")
                connection.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_personal_active_canonical
                    ON personal_bindings (bot_scope, canonical_user_id)
                    WHERE canonical_user_id IS NOT NULL
                      AND binding_status IN ('declared', 'unbind_pending');
                    """
                )
                # 行锚列：沿用幂等建表风格（无版本化迁移框架，SPEC-7.4 例外登记）。
                for table in ("personal_bindings", "group_bindings"):
                    columns = {
                        row["name"]
                        for row in connection.execute(f"PRAGMA table_info({table})")
                    }
                    if "remote_anchor" not in columns:
                        connection.execute(
                            f"ALTER TABLE {table} ADD COLUMN remote_anchor TEXT"
                        )
                # 回填迁移①：gsk_sync_state 存在 = 最近一次成功 type=5 写入的
                # real 值即当前行锚（revoked/unbind_pending/declared 一律保持 NULL）。
                connection.execute(
                    """
                    UPDATE personal_bindings
                    SET remote_anchor = canonical_user_id
                    WHERE binding_status = 'verified'
                      AND canonical_user_id IS NOT NULL
                      AND remote_anchor IS NULL
                      AND EXISTS (
                          SELECT 1 FROM gsk_sync_state s
                          WHERE s.bot_scope = personal_bindings.bot_scope
                            AND s.external_id = personal_bindings.external_user_id
                            AND s.mapping_kind = 'personal'
                            AND s.canonical_id = personal_bindings.canonical_user_id
                      )
                    """
                )
                connection.execute(
                    """
                    UPDATE group_bindings
                    SET remote_anchor = real_group_id
                    WHERE binding_status = 'verified'
                      AND real_group_id IS NOT NULL
                      AND remote_anchor IS NULL
                      AND EXISTS (
                          SELECT 1 FROM gsk_sync_state s
                          WHERE s.bot_scope = group_bindings.bot_scope
                            AND s.external_id = group_bindings.virtual_group_id
                            AND s.mapping_kind = 'group'
                            AND s.canonical_id = group_bindings.real_group_id
                      )
                    """
                )
                connection.commit()
            finally:
                connection.close()

        try:
            self.migrate_legacy_json()
        except LegacyMigrationError as error:
            # Do not make an invalid legacy file disappear or silently turn it
            # into an empty identity database.  Commands will surface this
            # error through ``storage_health`` and write operations remain
            # blocked until the operator resolves it.
            self.migration_error = str(error)

    @staticmethod
    def _personal_from_row(row: Optional[sqlite3.Row]) -> Optional[PersonalBinding]:
        if row is None:
            return None
        return PersonalBinding(
            bot_scope=row["bot_scope"],
            external_user_id=row["external_user_id"],
            canonical_user_id=row["canonical_user_id"],
            binding_status=row["binding_status"],
            verification_source=row["verification_source"],
            bound_by_user_id=row["bound_by_user_id"],
            verified_by=row["verified_by"],
            created_at=row["created_at"],
            verified_at=row["verified_at"],
            updated_at=row["updated_at"],
            version=int(row["version"]),
            last_error=row["last_error"],
            remote_anchor=(
                row["remote_anchor"] if "remote_anchor" in row.keys() else None
            ),
        )

    @staticmethod
    def _group_from_row(row: Optional[sqlite3.Row]) -> Optional[GroupBinding]:
        if row is None:
            return None
        return GroupBinding(
            bot_scope=row["bot_scope"],
            virtual_group_id=row["virtual_group_id"],
            real_group_id=row["real_group_id"],
            group_name=row["group_name"],
            binding_status=row["binding_status"],
            verification_source=row["verification_source"],
            bound_by_user_id=row["bound_by_user_id"],
            verified_by=row["verified_by"],
            created_at=row["created_at"],
            verified_at=row["verified_at"],
            updated_at=row["updated_at"],
            version=int(row["version"]),
            last_error=row["last_error"],
            remote_anchor=(
                row["remote_anchor"] if "remote_anchor" in row.keys() else None
            ),
        )

    @staticmethod
    def _membership_from_row(
        row: Optional[sqlite3.Row],
    ) -> Optional[GroupUserMembership]:
        if row is None:
            return None
        return GroupUserMembership(
            bot_scope=row["bot_scope"],
            virtual_group_id=row["virtual_group_id"],
            real_group_id=row["real_group_id"],
            group_name=row["group_name"],
            virtual_user_id=row["virtual_user_id"],
            real_user_id=row["real_user_id"],
            membership_status=row["membership_status"],
            source=row["source"],
            first_seen_at=row["first_seen_at"],
            last_seen_at=row["last_seen_at"],
        )

    @staticmethod
    def _request_from_row(row: Optional[sqlite3.Row]) -> Optional[ConfirmationRequest]:
        if row is None:
            return None
        return ConfirmationRequest(
            request_id=row["request_id"],
            request_kind=row["request_kind"],
            bot_scope=row["bot_scope"],
            actor_user_id=row["actor_user_id"],
            external_user_id=row["external_user_id"],
            external_group_id=row["external_group_id"],
            candidate_id=row["candidate_id"],
            group_name=row["group_name"],
            expected_version=(
                int(row["expected_version"])
                if row["expected_version"] is not None
                else None
            ),
            status=row["status"],
            result_code=row["result_code"],
            last_error=row["last_error"],
            created_at=row["created_at"],
            expires_at=float(row["expires_at"]),
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _email_challenge_from_row(
        row: Optional[sqlite3.Row],
    ) -> Optional[EmailChallenge]:
        if row is None:
            return None
        return EmailChallenge(
            challenge_id=row["challenge_id"],
            purpose=row["purpose"],
            bot_scope=row["bot_scope"],
            actor_user_id=row["actor_user_id"],
            external_user_id=row["external_user_id"],
            external_group_id=row["external_group_id"],
            candidate_id=row["candidate_id"],
            group_name=row["group_name"],
            expected_version=(
                int(row["expected_version"])
                if row["expected_version"] is not None
                else None
            ),
            target_email_digest=row["target_email_digest"],
            code_digest=row["code_digest"],
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            status=row["status"],
            created_at=row["created_at"],
            expires_at=float(row["expires_at"]),
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _gsk_sync_from_row(row: Optional[sqlite3.Row]) -> Optional[GskSyncState]:
        if row is None:
            return None
        return GskSyncState(
            bot_scope=str(row["bot_scope"]),
            external_id=str(row["external_id"]),
            mapping_kind=str(row["mapping_kind"]),
            canonical_id=str(row["canonical_id"]),
            local_version=int(row["local_version"]),
            synced_at=str(row["synced_at"]),
        )

    def _audit_tx(
        self,
        connection: sqlite3.Connection,
        *,
        event_type: str,
        bot_scope: str,
        subject_type: str,
        subject_value: Optional[str],
        actor_user_id: Optional[str],
        from_status: Optional[str],
        to_status: Optional[str],
        operation_id: Optional[str],
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO audit_log (
                event_type, bot_scope, subject_type, subject_digest,
                actor_digest, from_status, to_status, operation_id,
                details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                bot_scope,
                subject_type,
                _digest(bot_scope, subject_value),
                _digest(bot_scope, actor_user_id),
                from_status,
                to_status,
                operation_id,
                json.dumps(details or {}, ensure_ascii=False, sort_keys=True),
                _now(),
            ),
        )

    def storage_health(self) -> dict[str, Optional[str]]:
        return {
            "database": str(self.db_path),
            "legacy_json": str(self.legacy_json_path),
            "migration_error": self.migration_error,
        }

    def list_active_personal_bindings(self) -> list[PersonalBinding]:
        """Return active personal declarations/verification records with a canonical ID."""
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE binding_status IN (?, ?) AND canonical_user_id IS NOT NULL
                      AND TRIM(canonical_user_id) <> ''
                    ORDER BY external_user_id, bot_scope
                    """,
                    (PERSONAL_DECLARED, PERSONAL_VERIFIED),
                ).fetchall()
                return [self._personal_from_row(row) for row in rows]
            finally:
                connection.close()

    def list_locally_resolvable_personal_bindings(self) -> list[PersonalBinding]:
        """Return bindings whose canonical identity is still exposed locally."""
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE binding_status IN (?, ?, ?) AND canonical_user_id IS NOT NULL
                      AND TRIM(canonical_user_id) <> ''
                    ORDER BY external_user_id, bot_scope
                    """,
                    (PERSONAL_DECLARED, PERSONAL_VERIFIED, PERSONAL_UNBIND_PENDING),
                ).fetchall()
                return [self._personal_from_row(row) for row in rows]
            finally:
                connection.close()

    def list_revoked_personal_bindings(self) -> list[PersonalBinding]:
        """对账桶③用：撤销过但可能留下远端残骸的个人行（只读、有上限）。"""

        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE binding_status = ? AND canonical_user_id IS NOT NULL
                      AND TRIM(canonical_user_id) <> ''
                    ORDER BY updated_at DESC
                    LIMIT 500
                    """,
                    (PERSONAL_REVOKED,),
                ).fetchall()
                return [self._personal_from_row(row) for row in rows]
            finally:
                connection.close()

    def get_personal(self, bot_scope: object, external_user_id: object) -> Optional[PersonalBinding]:
        scope = _normalise(bot_scope, "bot_scope")
        user_id = _normalise(external_user_id, "external_user_id")
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE bot_scope = ? AND external_user_id = ?
                    """,
                    (scope, user_id),
                ).fetchone()
                return self._personal_from_row(row)
            finally:
                connection.close()

    def get_personal_by_canonical(
        self, bot_scope: object, canonical_user_id: object
    ) -> Optional[PersonalBinding]:
        scope = _normalise(bot_scope, "bot_scope")
        canonical = _normalise(canonical_user_id, "canonical_user_id")
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE bot_scope = ? AND canonical_user_id = ?
                    ORDER BY version DESC LIMIT 1
                    """,
                    (scope, canonical),
                ).fetchone()
                return self._personal_from_row(row)
            finally:
                connection.close()

    def list_active_personal_by_canonical(
        self, bot_scope: object, canonical_user_id: object
    ) -> list[PersonalBinding]:
        scope = _normalise(bot_scope, "bot_scope")
        canonical = _normalise(canonical_user_id, "canonical_user_id")
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE bot_scope = ? AND canonical_user_id = ?
                      AND binding_status IN (?, ?, ?)
                    ORDER BY external_user_id, version DESC
                    """,
                    (
                        scope,
                        canonical,
                        PERSONAL_DECLARED,
                        PERSONAL_VERIFIED,
                        PERSONAL_UNBIND_PENDING,
                    ),
                ).fetchall()
                return [self._personal_from_row(row) for row in rows]
            finally:
                connection.close()

    def declare_personal(
        self,
        *,
        bot_scope: object,
        external_user_id: object,
        canonical_user_id: object,
        bound_by_user_id: object,
        verification_source: str,
        operation_id: Optional[str] = None,
        allow_verified_canonical_reuse: bool = False,
    ) -> PersonalBinding:
        scope = _normalise(bot_scope, "bot_scope")
        user_id = _normalise(external_user_id, "external_user_id")
        canonical = _normalise(canonical_user_id, "canonical_user_id")
        actor = _normalise(bound_by_user_id, "bound_by_user_id")
        source = _normalise(verification_source, "verification_source")

        try:
            with self._transaction() as connection:
                current_row = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE bot_scope = ? AND external_user_id = ?
                    """,
                    (scope, user_id),
                ).fetchone()
                current = self._personal_from_row(current_row)
                if current and current.binding_status in {
                    PERSONAL_DECLARED,
                    PERSONAL_VERIFIED,
                    PERSONAL_UNBIND_PENDING,
                }:
                    if (
                        current.canonical_user_id == canonical
                        and current.binding_status == PERSONAL_DECLARED
                    ):
                        return current
                    raise BindingConflictError(
                        "the user already has an active binding or unbind recovery"
                    )

                other_rows = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE bot_scope = ? AND canonical_user_id = ?
                      AND external_user_id <> ?
                      AND binding_status IN ('declared', 'verified', 'unbind_pending')
                    """,
                    (scope, canonical, user_id),
                ).fetchall()
                if other_rows and (
                    not allow_verified_canonical_reuse
                    or any(row["binding_status"] != PERSONAL_VERIFIED for row in other_rows)
                ):
                    raise BindingConflictError(
                        "the canonical QQ is already claimed in this Bot namespace"
                    )

                now = _now()
                if current is None:
                    connection.execute(
                        """
                        INSERT INTO personal_bindings (
                            bot_scope, external_user_id, canonical_user_id,
                            binding_status, verification_source,
                            bound_by_user_id, verified_by, created_at,
                            verified_at, updated_at, version, last_error
                        ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, 1, NULL)
                        """,
                        (
                            scope,
                            user_id,
                            canonical,
                            PERSONAL_DECLARED,
                            source,
                            actor,
                            now,
                            now,
                        ),
                    )
                    old_status = None
                    version = 1
                else:
                    connection.execute(
                        """
                        UPDATE personal_bindings
                        SET canonical_user_id = ?, binding_status = ?,
                            verification_source = ?, bound_by_user_id = ?,
                            verified_by = NULL, verified_at = NULL,
                            updated_at = ?, version = version + 1,
                            last_error = NULL
                        WHERE bot_scope = ? AND external_user_id = ?
                        """,
                        (
                            canonical,
                            PERSONAL_DECLARED,
                            source,
                            actor,
                            now,
                            scope,
                            user_id,
                        ),
                    )
                    old_status = current.binding_status
                    version = current.version + 1

                self._audit_tx(
                    connection,
                    event_type="personal.declared",
                    bot_scope=scope,
                    subject_type="user",
                    subject_value=user_id,
                    actor_user_id=actor,
                    from_status=old_status,
                    to_status=PERSONAL_DECLARED,
                    operation_id=operation_id,
                    details={
                        "canonical_digest": _digest(scope, canonical),
                        "verification_source": source,
                        "version": version,
                    },
                )
                row = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE bot_scope = ? AND external_user_id = ?
                    """,
                    (scope, user_id),
                ).fetchone()
                result = self._personal_from_row(row)
                if result is None:
                    raise QbindStorageError("personal binding disappeared after write")
                return result
        except sqlite3.IntegrityError as error:
            raise BindingConflictError("personal binding conflicts with an existing identity") from error

    def _assert_verified_personal_alias_available_tx(
        self,
        connection: sqlite3.Connection,
        *,
        bot_scope: str,
        external_user_id: str,
        canonical_user_id: str,
        reject_revoked_target: bool = False,
    ) -> Optional[PersonalBinding]:
        row = connection.execute(
            """
            SELECT * FROM personal_bindings
            WHERE bot_scope = ? AND external_user_id = ?
            """,
            (bot_scope, external_user_id),
        ).fetchone()
        current = self._personal_from_row(row)
        allowed_existing = (
            current is not None
            and current.binding_status == PERSONAL_VERIFIED
            and current.canonical_user_id == canonical_user_id
        )
        if (
            reject_revoked_target
            and current is not None
            and current.binding_status == PERSONAL_REVOKED
        ):
            raise BindingConflictError(
                "a revoked alias event key cannot be reused during email retry"
            )
        if current is not None and current.binding_status != PERSONAL_REVOKED:
            if not allowed_existing:
                raise BindingConflictError(
                    "the alias event key already has an active binding"
                )

        owner_rows = connection.execute(
            """
            SELECT binding_status FROM personal_bindings
            WHERE bot_scope = ? AND canonical_user_id = ?
              AND external_user_id <> ?
              AND binding_status IN ('declared', 'verified', 'unbind_pending')
            """,
            (bot_scope, canonical_user_id, external_user_id),
        ).fetchall()
        if any(row["binding_status"] != PERSONAL_VERIFIED for row in owner_rows):
            raise BindingConflictError(
                "the canonical QQ has a pending or declared owner in this Bot namespace"
            )
        return current

    def _assert_verified_personal_email_alias_source_tx(
        self,
        connection: sqlite3.Connection,
        *,
        bot_scope: str,
        source_external_user_id: str,
        canonical_user_id: str,
        email_challenge_id: str,
        source_expected_version: int,
        require_unique_challenge: bool = False,
    ) -> None:
        source_row = connection.execute(
            """
            SELECT * FROM personal_bindings
            WHERE bot_scope = ? AND external_user_id = ?
            """,
            (bot_scope, source_external_user_id),
        ).fetchone()
        source = self._personal_from_row(source_row)
        if (
            source is None
            or source.binding_status != PERSONAL_VERIFIED
            or source.canonical_user_id != canonical_user_id
            or source.version != source_expected_version
        ):
            raise QbindStorageError(
                "email alias source is not a matching verified personal binding"
            )

        challenge_rows = connection.execute(
            """
            SELECT challenge_id FROM email_challenges
            WHERE purpose = ? AND bot_scope = ? AND actor_user_id = ?
              AND external_user_id = ? AND external_group_id IS NULL
              AND candidate_id = ? AND status = ?
            """,
            (
                "personal_bind",
                bot_scope,
                source_external_user_id,
                source_external_user_id,
                canonical_user_id,
                EMAIL_CHALLENGE_VERIFIED,
            ),
        ).fetchall()
        matching_challenge = any(
            row["challenge_id"] == email_challenge_id for row in challenge_rows
        )
        if not matching_challenge or (
            require_unique_challenge
            and (
                len(challenge_rows) != 1
                or challenge_rows[0]["challenge_id"] != email_challenge_id
            )
        ):
            raise QbindStorageError(
                "email alias challenge is not a matching verified personal challenge"
            )

    def assert_verified_personal_alias_available(
        self,
        *,
        bot_scope: object,
        external_user_id: object,
        canonical_user_id: object,
        source_external_user_id: Optional[object] = None,
        email_challenge_id: Optional[object] = None,
        source_expected_version: Optional[int] = None,
        require_unique_challenge: bool = False,
        reject_revoked_target: bool = False,
    ) -> None:
        """Preflight a verified alias; link_verified_personal rechecks atomically."""

        scope = _normalise(bot_scope, "bot_scope")
        user_id = _normalise(external_user_id, "external_user_id")
        canonical = _normalise(canonical_user_id, "canonical_user_id")
        source_context = (
            source_external_user_id,
            email_challenge_id,
            source_expected_version,
        )
        if any(value is not None for value in source_context) and not all(
            value is not None for value in source_context
        ):
            raise ValueError(
                "source_external_user_id, email_challenge_id, and "
                "source_expected_version must be supplied together"
            )
        source_user_id = (
            _normalise(source_external_user_id, "source_external_user_id")
            if source_external_user_id is not None
            else None
        )
        challenge_id = (
            _normalise(email_challenge_id, "email_challenge_id")
            if email_challenge_id is not None
            else None
        )
        with self._transaction() as connection:
            if (
                source_user_id is not None
                and challenge_id is not None
                and source_expected_version is not None
            ):
                self._assert_verified_personal_email_alias_source_tx(
                    connection,
                    bot_scope=scope,
                    source_external_user_id=source_user_id,
                    canonical_user_id=canonical,
                    email_challenge_id=challenge_id,
                    source_expected_version=source_expected_version,
                    require_unique_challenge=require_unique_challenge,
                )
            self._assert_verified_personal_alias_available_tx(
                connection,
                bot_scope=scope,
                external_user_id=user_id,
                canonical_user_id=canonical,
                reject_revoked_target=reject_revoked_target,
            )

    def link_verified_personal(
        self,
        *,
        bot_scope: object,
        external_user_id: object,
        canonical_user_id: object,
        bound_by_user_id: object,
        verified_by: object,
        verification_source: str,
        operation_id: Optional[str] = None,
        source_external_user_id: Optional[object] = None,
        email_challenge_id: Optional[object] = None,
        source_expected_version: Optional[int] = None,
        require_unique_challenge: bool = False,
        reject_revoked_target: bool = False,
    ) -> PersonalBinding:
        """Atomically add a trusted verified alias without an interim declaration."""

        scope = _normalise(bot_scope, "bot_scope")
        user_id = _normalise(external_user_id, "external_user_id")
        canonical = _normalise(canonical_user_id, "canonical_user_id")
        actor = _normalise(bound_by_user_id, "bound_by_user_id")
        verifier = _normalise(verified_by, "verified_by")
        source = _normalise(verification_source, "verification_source")
        source_context = (
            source_external_user_id,
            email_challenge_id,
            source_expected_version,
        )
        if any(value is not None for value in source_context) and not all(
            value is not None for value in source_context
        ):
            raise ValueError(
                "source_external_user_id, email_challenge_id, and "
                "source_expected_version must be supplied together"
            )
        source_user_id = (
            _normalise(source_external_user_id, "source_external_user_id")
            if source_external_user_id is not None
            else None
        )
        challenge_id = (
            _normalise(email_challenge_id, "email_challenge_id")
            if email_challenge_id is not None
            else None
        )

        try:
            with self._transaction() as connection:
                if (
                    source_user_id is not None
                    and challenge_id is not None
                    and source_expected_version is not None
                ):
                    self._assert_verified_personal_email_alias_source_tx(
                        connection,
                        bot_scope=scope,
                        source_external_user_id=source_user_id,
                        canonical_user_id=canonical,
                        email_challenge_id=challenge_id,
                        source_expected_version=source_expected_version,
                        require_unique_challenge=require_unique_challenge,
                    )
                current = self._assert_verified_personal_alias_available_tx(
                    connection,
                    bot_scope=scope,
                    external_user_id=user_id,
                    canonical_user_id=canonical,
                    reject_revoked_target=reject_revoked_target,
                )
                if (
                    current is not None
                    and current.binding_status == PERSONAL_VERIFIED
                    and current.canonical_user_id == canonical
                ):
                    return current

                now = _now()
                if current is None:
                    connection.execute(
                        """
                        INSERT INTO personal_bindings (
                            bot_scope, external_user_id, canonical_user_id,
                            binding_status, verification_source,
                            bound_by_user_id, verified_by, created_at,
                            verified_at, updated_at, version, last_error
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL)
                        """,
                        (
                            scope,
                            user_id,
                            canonical,
                            PERSONAL_VERIFIED,
                            source,
                            actor,
                            verifier,
                            now,
                            now,
                            now,
                        ),
                    )
                    old_status = None
                    version = 1
                else:
                    connection.execute(
                        """
                        UPDATE personal_bindings
                        SET canonical_user_id = ?, binding_status = ?,
                            verification_source = ?, bound_by_user_id = ?,
                            verified_by = ?, verified_at = ?, updated_at = ?,
                            version = version + 1, last_error = NULL
                        WHERE bot_scope = ? AND external_user_id = ?
                        """,
                        (
                            canonical,
                            PERSONAL_VERIFIED,
                            source,
                            actor,
                            verifier,
                            now,
                            now,
                            scope,
                            user_id,
                        ),
                    )
                    old_status = current.binding_status
                    version = current.version + 1

                self._audit_tx(
                    connection,
                    event_type="personal.alias_verified",
                    bot_scope=scope,
                    subject_type="user",
                    subject_value=user_id,
                    actor_user_id=verifier,
                    from_status=old_status,
                    to_status=PERSONAL_VERIFIED,
                    operation_id=operation_id,
                    details={
                        "canonical_digest": _digest(scope, canonical),
                        "verification_source": source,
                        "version": version,
                    },
                )
                row = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE bot_scope = ? AND external_user_id = ?
                    """,
                    (scope, user_id),
                ).fetchone()
                result = self._personal_from_row(row)
                if result is None:
                    raise QbindStorageError("verified alias disappeared after write")
                return result
        except sqlite3.IntegrityError as error:
            raise BindingConflictError(
                "verified alias conflicts with an existing identity"
            ) from error

    def verify_personal(
        self,
        *,
        bot_scope: object,
        external_user_id: object,
        verified_by: object,
        verification_source: str,
        operation_id: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> PersonalBinding:
        scope = _normalise(bot_scope, "bot_scope")
        user_id = _normalise(external_user_id, "external_user_id")
        verifier = _normalise(verified_by, "verified_by")
        source = _normalise(verification_source, "verification_source")
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM personal_bindings
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (scope, user_id),
            ).fetchone()
            current = self._personal_from_row(row)
            if current is None or not current.canonical_user_id:
                raise QbindStorageError("no declared personal binding is available to verify")
            # A caller that showed the record to a human passes the version it
            # read; a concurrent re-declaration must not be promoted unseen.
            if expected_version is not None and current.version != expected_version:
                raise BindingVersionConflictError(
                    "personal binding changed between read and verification"
                )
            if current.binding_status == PERSONAL_VERIFIED:
                return current
            if current.binding_status != PERSONAL_DECLARED:
                raise QbindStorageError(
                    f"personal binding cannot be verified from status {current.binding_status}"
                )
            now = _now()
            connection.execute(
                """
                UPDATE personal_bindings
                SET binding_status = ?, verification_source = ?, verified_by = ?,
                    verified_at = ?, updated_at = ?, version = version + 1,
                    last_error = NULL
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (
                    PERSONAL_VERIFIED,
                    source,
                    verifier,
                    now,
                    now,
                    scope,
                    user_id,
                ),
            )
            self._audit_tx(
                connection,
                event_type="personal.verified",
                bot_scope=scope,
                subject_type="user",
                subject_value=user_id,
                actor_user_id=verifier,
                from_status=PERSONAL_DECLARED,
                to_status=PERSONAL_VERIFIED,
                operation_id=operation_id,
                details={
                    "canonical_digest": _digest(scope, current.canonical_user_id),
                    "verification_source": source,
                },
            )
            verified = connection.execute(
                """
                SELECT * FROM personal_bindings
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (scope, user_id),
            ).fetchone()
            result = self._personal_from_row(verified)
            if result is None:
                raise QbindStorageError("personal verification disappeared after write")
            return result

    def set_remote_anchor(
        self,
        *,
        bot_scope: object,
        external_id: object,
        mapping_kind: object,
        anchor: Optional[str],
        operation_id: Optional[str] = None,
    ) -> None:
        """记录一行当前的远端 type=5 行锚（写入成功后由同步层调用）。"""

        scope = _normalise(bot_scope, "bot_scope")
        external = _normalise(external_id, "external_id")
        kind = _normalise(mapping_kind, "mapping_kind")
        value = None if anchor is None else _normalise(anchor, "remote_anchor")
        with self._transaction() as connection:
            now = _now()
            # 行锚是传输层元数据，不推进身份 version（否则别名/乐观锁前置校验会被误伤）。
            if kind == MAPPING_GROUP:
                cursor = connection.execute(
                    """
                    UPDATE group_bindings
                    SET remote_anchor = ?, updated_at = ?
                    WHERE bot_scope = ? AND virtual_group_id = ?
                    """,
                    (value, now, scope, external),
                )
                subject_type, subject_value = "group", external
            elif kind == MAPPING_PERSONAL:
                cursor = connection.execute(
                    """
                    UPDATE personal_bindings
                    SET remote_anchor = ?, updated_at = ?
                    WHERE bot_scope = ? AND external_user_id = ?
                    """,
                    (value, now, scope, external),
                )
                subject_type, subject_value = "user", external
            else:
                raise QbindStorageError(f"unknown mapping kind: {kind}")
            if cursor.rowcount == 0:
                return
            self._audit_tx(
                connection,
                event_type=f"{kind}.anchor_set",
                bot_scope=scope,
                subject_type=subject_type,
                subject_value=subject_value,
                actor_user_id=external,
                from_status=None,
                to_status=None,
                operation_id=operation_id,
                details={"anchor_digest": _digest(scope, value)},
            )

    def transfer_verified_personal(
        self,
        *,
        bot_scope: object,
        new_external_user_id: object,
        old_holders: tuple[tuple[str, str], ...],
        canonical_user_id: object,
        email_challenge_id: str,
        actor_user_id: object,
        verification_source: str,
        operation_id: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> PersonalBinding:
        """邮箱证明后的单事务顶替：逐旧行置 revoked、写审计链、新行 declare+verify 合一。

        镜像 ``apply_verified_group`` 的事务纪律；``old_holders`` 是编排层已经
        完成远端清理后的 ``(旧外部ID, 远端去向)`` 对，远端动作在此只落表不再执行。
        """

        scope = _normalise(bot_scope, "bot_scope")
        new_user = _normalise(new_external_user_id, "new_external_user_id")
        canonical = _normalise(canonical_user_id, "canonical_user_id")
        actor = _normalise(actor_user_id, "actor_user_id")
        source = _normalise(verification_source, "verification_source")
        try:
            with self._transaction() as connection:
                row = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE bot_scope = ? AND external_user_id = ?
                    """,
                    (scope, new_user),
                ).fetchone()
                current = self._personal_from_row(row)
                if expected_version is not None:
                    # 0 = 期望「行不存在」（M-2 窗口内被解绑/新建都算变更）。
                    actual = current.version if current is not None else 0
                    if actual != expected_version:
                        raise BindingConflictError(
                            "personal binding changed while takeover was pending"
                        )
                # M-1：幂等早退也必须撤销旧行并落审计，否则「双 active 行」
                # 残留、replacement_events 缺失，而上层回执仍谎称已撤销。
                already_verified = (
                    current is not None
                    and current.binding_status == PERSONAL_VERIFIED
                    and current.canonical_user_id == canonical
                )
                now = _now()
                for old_user, remote_action in old_holders:
                    old_id = _normalise(old_user, "old_external_user_id")
                    if old_id == new_user:
                        continue
                    old_row = connection.execute(
                        """
                        SELECT * FROM personal_bindings
                        WHERE bot_scope = ? AND external_user_id = ?
                        """,
                        (scope, old_id),
                    ).fetchone()
                    holder = self._personal_from_row(old_row)
                    if (
                        holder is None
                        or holder.binding_status
                        not in {
                            PERSONAL_DECLARED,
                            PERSONAL_VERIFIED,
                            PERSONAL_UNBIND_PENDING,
                        }
                        or holder.canonical_user_id != canonical
                    ):
                        # 占用者在裁决与执行之间改了状态：整体放弃，交给重试。
                        raise BindingConflictError(
                            "takeover source changed while takeover was pending"
                        )
                    connection.execute(
                        """
                        UPDATE personal_bindings
                        SET binding_status = ?, remote_anchor = NULL,
                            updated_at = ?, version = version + 1,
                            last_error = NULL
                        WHERE bot_scope = ? AND external_user_id = ?
                        """,
                        (PERSONAL_REVOKED, now, scope, old_id),
                    )
                    connection.execute(
                        """
                        DELETE FROM gsk_sync_state
                        WHERE bot_scope = ? AND external_id = ?
                          AND mapping_kind = ?
                        """,
                        (scope, old_id, MAPPING_PERSONAL),
                    )
                    connection.execute(
                        """
                        INSERT INTO replacement_events (
                            bot_scope, canonical_user_id,
                            old_external_user_id, old_binding_status,
                            new_external_user_id, email_challenge_id,
                            remote_action, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            scope,
                            canonical,
                            old_id,
                            holder.binding_status,
                            new_user,
                            email_challenge_id,
                            remote_action,
                            now,
                        ),
                    )
                    self._audit_tx(
                        connection,
                        event_type="personal.replaced",
                        bot_scope=scope,
                        subject_type="user",
                        subject_value=old_id,
                        actor_user_id=actor,
                        from_status=holder.binding_status,
                        to_status=PERSONAL_REVOKED,
                        operation_id=operation_id,
                        details={
                            "canonical_digest": _digest(scope, canonical),
                            "email_challenge_id": str(email_challenge_id),
                            "remote_action": str(remote_action),
                        },
                    )
                if already_verified:
                    return current
                if current is None:
                    connection.execute(
                        """
                        INSERT INTO personal_bindings (
                            bot_scope, external_user_id, canonical_user_id,
                            binding_status, verification_source,
                            bound_by_user_id, verified_by, created_at,
                            verified_at, updated_at, version, last_error,
                            remote_anchor
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, NULL)
                        """,
                        (
                            scope,
                            new_user,
                            canonical,
                            PERSONAL_VERIFIED,
                            source,
                            actor,
                            actor,
                            now,
                            now,
                            now,
                        ),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE personal_bindings
                        SET canonical_user_id = ?, binding_status = ?,
                            verification_source = ?, bound_by_user_id = ?,
                            verified_by = ?, verified_at = ?,
                            updated_at = ?, version = version + 1,
                            last_error = NULL, remote_anchor = NULL
                        WHERE bot_scope = ? AND external_user_id = ?
                        """,
                        (
                            canonical,
                            PERSONAL_VERIFIED,
                            source,
                            actor,
                            actor,
                            now,
                            now,
                            scope,
                            new_user,
                        ),
                    )
                self._audit_tx(
                    connection,
                    event_type="personal.transferred",
                    bot_scope=scope,
                    subject_type="user",
                    subject_value=new_user,
                    actor_user_id=actor,
                    from_status=(
                        current.binding_status if current is not None else None
                    ),
                    to_status=PERSONAL_VERIFIED,
                    operation_id=operation_id,
                    details={
                        "canonical_digest": _digest(scope, canonical),
                        "email_challenge_id": str(email_challenge_id),
                        "verification_source": source,
                        "replaced_count": len(
                            [old for old, _ in old_holders if old != new_user]
                        ),
                    },
                )
                written = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE bot_scope = ? AND external_user_id = ?
                    """,
                    (scope, new_user),
                ).fetchone()
                result = self._personal_from_row(written)
                if result is None:
                    raise QbindStorageError("personal takeover disappeared after write")
                return result
        except sqlite3.IntegrityError as error:
            raise BindingConflictError(
                "personal takeover conflicts with an existing identity"
            ) from error

    def revert_personal_declaration(
        self,
        *,
        bot_scope: object,
        external_user_id: object,
        canonical_user_id: object,
        reason_code: str,
        operation_id: Optional[str] = None,
    ) -> Optional[PersonalBinding]:
        """``declare_personal`` 的逆原语：只撤销本次刚写入的 declared 行。"""

        scope = _normalise(bot_scope, "bot_scope")
        user_id = _normalise(external_user_id, "external_user_id")
        canonical = _normalise(canonical_user_id, "canonical_user_id")
        with self._transaction() as connection:
            now = _now()
            cursor = connection.execute(
                """
                UPDATE personal_bindings
                SET binding_status = ?, updated_at = ?, version = version + 1,
                    last_error = NULL
                WHERE bot_scope = ? AND external_user_id = ?
                  AND binding_status = ? AND canonical_user_id = ?
                """,
                (PERSONAL_REVOKED, now, scope, user_id, PERSONAL_DECLARED, canonical),
            )
            if cursor.rowcount == 0:
                return None
            self._audit_tx(
                connection,
                event_type="personal.declaration_reverted",
                bot_scope=scope,
                subject_type="user",
                subject_value=user_id,
                actor_user_id=user_id,
                from_status=PERSONAL_DECLARED,
                to_status=PERSONAL_REVOKED,
                operation_id=operation_id,
                details={
                    "canonical_digest": _digest(scope, canonical),
                    "reason_code": str(reason_code),
                },
            )
            row = connection.execute(
                """
                SELECT * FROM personal_bindings
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (scope, user_id),
            ).fetchone()
            return self._personal_from_row(row)

    def mark_remote_sync_error(
        self,
        *,
        bot_scope: object,
        external_id: object,
        mapping_kind: object,
        reason_code: str,
        operation_id: Optional[str] = None,
    ) -> None:
        """本地生效保留、远端同步失败的可重试标记（政策③）。"""

        scope = _normalise(bot_scope, "bot_scope")
        external = _normalise(external_id, "external_id")
        kind = _normalise(mapping_kind, "mapping_kind")
        reason = _normalise(reason_code, "reason_code")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", reason):
            raise QbindStorageError("reason_code must be lower snake_case")
        with self._transaction() as connection:
            now = _now()
            if kind == MAPPING_GROUP:
                connection.execute(
                    """
                    UPDATE group_bindings
                    SET last_error = ?, updated_at = ?, version = version + 1
                    WHERE bot_scope = ? AND virtual_group_id = ?
                    """,
                    (reason, now, scope, external),
                )
                subject_type = "group"
            elif kind == MAPPING_PERSONAL:
                connection.execute(
                    """
                    UPDATE personal_bindings
                    SET last_error = ?, updated_at = ?, version = version + 1
                    WHERE bot_scope = ? AND external_user_id = ?
                    """,
                    (reason, now, scope, external),
                )
                subject_type = "user"
            else:
                raise QbindStorageError(f"unknown mapping kind: {kind}")
            self._audit_tx(
                connection,
                event_type=f"{kind}.sync_pending",
                bot_scope=scope,
                subject_type=subject_type,
                subject_value=external,
                actor_user_id=external,
                from_status=None,
                to_status=None,
                operation_id=operation_id,
                details={"reason_code": reason},
            )

    def record_reconcile_action(
        self,
        *,
        bot_scope: object,
        external_id: object,
        canonical_id: object,
        result_code: str,
        mapping_kind: str = MAPPING_PERSONAL,
    ) -> None:
        """对账「执行」逐行结果审计（事件名 域.动作，SPEC-8.2；群行同轨）。"""

        scope = _normalise(bot_scope, "bot_scope")
        external = _normalise(external_id, "external_id")
        result = _normalise(result_code, "result_code")
        kind = _normalise(mapping_kind, "mapping_kind")
        if kind not in {MAPPING_PERSONAL, MAPPING_GROUP}:
            raise QbindStorageError(f"unknown mapping kind: {kind}")
        with self._transaction() as connection:
            self._audit_tx(
                connection,
                event_type=f"{kind}.reconciled",
                bot_scope=scope,
                subject_type="group" if kind == MAPPING_GROUP else "user",
                subject_value=external,
                actor_user_id=None,
                from_status=None,
                to_status=None,
                operation_id=None,
                details={
                    "canonical_digest": _digest(scope, str(canonical_id)),
                    "result_code": result,
                },
            )

    def get_replacement_events(
        self,
        *,
        bot_scope: Optional[object],
        canonical_user_id: Optional[object] = None,
        old_external_user_id: Optional[object] = None,
        limit: int = 20,
    ) -> list[ReplacementEvent]:
        """按被顶替链读取 replacement 审计行（SU 查询入口用）。"""

        clauses: list[str] = []
        params: list[object] = []
        if bot_scope is not None:
            clauses.append("bot_scope = ?")
            params.append(_normalise(bot_scope, "bot_scope"))
        if canonical_user_id is not None:
            clauses.append("canonical_user_id = ?")
            params.append(_normalise(canonical_user_id, "canonical_user_id"))
        if old_external_user_id is not None:
            clauses.append("old_external_user_id = ?")
            params.append(_normalise(old_external_user_id, "old_external_user_id"))
        limit = max(1, min(int(limit), 100))
        where = " AND ".join(clauses) if clauses else "1=1"
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    f"""
                    SELECT * FROM replacement_events
                    WHERE {where}
                    ORDER BY event_id DESC LIMIT ?
                    """,
                    (*params, limit),
                ).fetchall()
                return [
                    ReplacementEvent(
                        event_id=int(row["event_id"]),
                        bot_scope=row["bot_scope"],
                        canonical_user_id=row["canonical_user_id"],
                        old_external_user_id=row["old_external_user_id"],
                        old_binding_status=row["old_binding_status"],
                        new_external_user_id=row["new_external_user_id"],
                        email_challenge_id=row["email_challenge_id"],
                        remote_action=row["remote_action"],
                        created_at=row["created_at"],
                    )
                    for row in rows
                ]
            finally:
                connection.close()

    def mark_personal_unbind_pending(
        self,
        *,
        bot_scope: object,
        external_user_id: object,
        operation_id: Optional[str] = None,
    ) -> PersonalBinding:
        scope = _normalise(bot_scope, "bot_scope")
        user_id = _normalise(external_user_id, "external_user_id")
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM personal_bindings
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (scope, user_id),
            ).fetchone()
            current = self._personal_from_row(row)
            if current is None or not current.canonical_user_id:
                raise QbindStorageError("no personal binding exists for unbind")
            if current.binding_status == PERSONAL_REVOKED:
                return current
            if current.binding_status not in {
                PERSONAL_DECLARED,
                PERSONAL_VERIFIED,
                PERSONAL_UNBIND_PENDING,
            }:
                raise QbindStorageError(
                    f"personal binding cannot be unbound from status {current.binding_status}"
                )
            if current.binding_status != PERSONAL_UNBIND_PENDING:
                now = _now()
                connection.execute(
                    """
                    UPDATE personal_bindings
                    SET binding_status = ?, updated_at = ?, version = version + 1,
                        last_error = NULL
                    WHERE bot_scope = ? AND external_user_id = ?
                    """,
                    (PERSONAL_UNBIND_PENDING, now, scope, user_id),
                )
                self._audit_tx(
                    connection,
                    event_type="personal.unbind_started",
                    bot_scope=scope,
                    subject_type="user",
                    subject_value=user_id,
                    actor_user_id=user_id,
                    from_status=current.binding_status,
                    to_status=PERSONAL_UNBIND_PENDING,
                    operation_id=operation_id,
                    details={
                        "canonical_digest": _digest(scope, current.canonical_user_id)
                    },
                )
            updated = connection.execute(
                """
                SELECT * FROM personal_bindings
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (scope, user_id),
            ).fetchone()
            result = self._personal_from_row(updated)
            if result is None:
                raise QbindStorageError("personal unbind state disappeared after write")
            return result

    def set_personal_error(
        self,
        *,
        bot_scope: object,
        external_user_id: object,
        error: str,
        operation_id: Optional[str] = None,
    ) -> Optional[PersonalBinding]:
        scope = _normalise(bot_scope, "bot_scope")
        user_id = _normalise(external_user_id, "external_user_id")
        with self._transaction() as connection:
            now = _now()
            connection.execute(
                """
                UPDATE personal_bindings
                SET last_error = ?, updated_at = ?, version = version + 1
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (str(error)[:1000], now, scope, user_id),
            )
            self._audit_tx(
                connection,
                event_type="personal.operation_failed",
                bot_scope=scope,
                subject_type="user",
                subject_value=user_id,
                actor_user_id=user_id,
                from_status=None,
                to_status=None,
                operation_id=operation_id,
                details={"error": str(error)[:300]},
            )
            row = connection.execute(
                """
                SELECT * FROM personal_bindings
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (scope, user_id),
            ).fetchone()
            return self._personal_from_row(row)

    def complete_personal_unbind(
        self,
        *,
        bot_scope: object,
        external_user_id: object,
        operation_id: Optional[str] = None,
    ) -> PersonalBinding:
        scope = _normalise(bot_scope, "bot_scope")
        user_id = _normalise(external_user_id, "external_user_id")
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM personal_bindings
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (scope, user_id),
            ).fetchone()
            current = self._personal_from_row(row)
            if current is None:
                raise QbindStorageError("no personal binding exists for unbind")
            if current.binding_status == PERSONAL_REVOKED:
                return current
            if current.binding_status != PERSONAL_UNBIND_PENDING:
                raise QbindStorageError(
                    f"personal unbind must recover from {PERSONAL_UNBIND_PENDING}, "
                    f"not {current.binding_status}"
                )
            now = _now()
            connection.execute(
                """
                UPDATE personal_bindings
                SET binding_status = ?, updated_at = ?, version = version + 1,
                    last_error = NULL
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (PERSONAL_REVOKED, now, scope, user_id),
            )
            # The remote type=5 mapping is not deleted (no reliable delete
            # contract), but the local "already written" marker must not
            # outlive the identity it describes.
            connection.execute(
                """
                DELETE FROM gsk_sync_state
                WHERE bot_scope = ? AND external_id = ? AND mapping_kind = ?
                """,
                (scope, user_id, MAPPING_PERSONAL),
            )
            self._audit_tx(
                connection,
                event_type="personal.unbound",
                bot_scope=scope,
                subject_type="user",
                subject_value=user_id,
                actor_user_id=user_id,
                from_status=PERSONAL_UNBIND_PENDING,
                to_status=PERSONAL_REVOKED,
                operation_id=operation_id,
                details={
                    "canonical_digest": _digest(scope, current.canonical_user_id)
                },
            )
            updated = connection.execute(
                """
                SELECT * FROM personal_bindings
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (scope, user_id),
            ).fetchone()
            result = self._personal_from_row(updated)
            if result is None:
                raise QbindStorageError("personal unbind disappeared after write")
            return result

    def list_revoked_group_bindings(self) -> list[GroupBinding]:
        """对账群侧用：撤销过但可能留下远端残骸的群行（只读、有上限）。"""

        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM group_bindings
                    WHERE binding_status = ? AND real_group_id IS NOT NULL
                      AND TRIM(real_group_id) <> ''
                    ORDER BY updated_at DESC
                    LIMIT 500
                    """,
                    (GROUP_REVOKED,),
                ).fetchall()
                return [self._group_from_row(row) for row in rows]
            finally:
                connection.close()

    def get_group(self, bot_scope: object, virtual_group_id: object) -> Optional[GroupBinding]:
        scope = _normalise(bot_scope, "bot_scope")
        group_id = _normalise(virtual_group_id, "virtual_group_id")
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    """
                    SELECT * FROM group_bindings
                    WHERE bot_scope = ? AND virtual_group_id = ?
                    """,
                    (scope, group_id),
                ).fetchone()
                return self._group_from_row(row)
            finally:
                connection.close()

    def list_locally_resolvable_group_bindings(self) -> list[GroupBinding]:
        """Return real group targets guarding global maps, including conflicts."""

        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM group_bindings
                    WHERE binding_status IN (?, ?, ?, ?)
                      AND real_group_id IS NOT NULL
                      AND TRIM(real_group_id) <> ''
                    ORDER BY virtual_group_id, bot_scope
                    """,
                    (
                        GROUP_DECLARED,
                        GROUP_PENDING_VERIFICATION,
                        GROUP_VERIFIED,
                        GROUP_CONFLICT,
                    ),
                ).fetchall()
                return [self._group_from_row(row) for row in rows]
            finally:
                connection.close()

    def get_verified_pair(
        self,
        self_id: object,
        user_id: object,
        group_id: object,
    ) -> Optional[VerifiedPair]:
        """Read both verified bindings from one Bot-scoped SQLite snapshot."""

        scope = _normalise(self_id, "bot_scope")
        user = _normalise(user_id, "external_user_id")
        group = _normalise(group_id, "virtual_group_id")
        with self._lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN")
                personal_row = connection.execute(
                    """
                    SELECT * FROM personal_bindings
                    WHERE bot_scope = ? AND external_user_id = ?
                    """,
                    (scope, user),
                ).fetchone()
                group_row = connection.execute(
                    """
                    SELECT * FROM group_bindings
                    WHERE bot_scope = ? AND virtual_group_id = ?
                    """,
                    (scope, group),
                ).fetchone()
                personal = self._personal_from_row(personal_row)
                group_binding = self._group_from_row(group_row)
                connection.commit()
                if (
                    personal is None
                    or personal.binding_status != PERSONAL_VERIFIED
                    or not personal.canonical_user_id
                    or group_binding is None
                    or group_binding.binding_status != GROUP_VERIFIED
                    or not group_binding.real_group_id
                ):
                    return None
                return VerifiedPair(personal=personal, group=group_binding)
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def get_gsk_sync(
        self, bot_scope: object, external_id: object, mapping_kind: object
    ) -> Optional[GskSyncState]:
        """Return the recorded remote type=5 write for one local subject."""

        scope = _normalise(bot_scope, "bot_scope")
        external = _normalise(external_id, "external_id")
        kind = _normalise(mapping_kind, "mapping_kind")
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    """
                    SELECT * FROM gsk_sync_state
                    WHERE bot_scope = ? AND external_id = ? AND mapping_kind = ?
                    """,
                    (scope, external, kind),
                ).fetchone()
                return self._gsk_sync_from_row(row)
            finally:
                connection.close()

    def record_gsk_sync(
        self,
        *,
        bot_scope: object,
        external_id: object,
        mapping_kind: object,
        canonical_id: object,
        local_version: object,
    ) -> GskSyncState:
        """Upsert the local row version whose type=5 write Gensokyo accepted."""

        scope = _normalise(bot_scope, "bot_scope")
        external = _normalise(external_id, "external_id")
        kind = _normalise(mapping_kind, "mapping_kind")
        canonical = _normalise(canonical_id, "canonical_id")
        try:
            version = int(local_version)  # type: ignore[arg-type]
        except (TypeError, ValueError) as error:
            raise QbindStorageError("local_version must be an integer") from error
        synced_at = _now()
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO gsk_sync_state (
                    bot_scope, external_id, mapping_kind,
                    canonical_id, local_version, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (bot_scope, external_id, mapping_kind) DO UPDATE SET
                    canonical_id = excluded.canonical_id,
                    local_version = excluded.local_version,
                    synced_at = excluded.synced_at
                """,
                (scope, external, kind, canonical, version, synced_at),
            )
            row = connection.execute(
                """
                SELECT * FROM gsk_sync_state
                WHERE bot_scope = ? AND external_id = ? AND mapping_kind = ?
                """,
                (scope, external, kind),
            ).fetchone()
            state = self._gsk_sync_from_row(row)
        if state is None:
            raise QbindStorageError("gsk sync state disappeared after write")
        return state

    def clear_gsk_sync(
        self,
        *,
        bot_scope: object,
        external_id: Optional[object] = None,
        mapping_kind: Optional[object] = None,
    ) -> int:
        """Delete recorded type=5 writes, narrowed by the given conditions."""

        scope = _normalise(bot_scope, "bot_scope")
        clauses = ["bot_scope = ?"]
        params: list[object] = [scope]
        if external_id is not None:
            clauses.append("external_id = ?")
            params.append(_normalise(external_id, "external_id"))
        if mapping_kind is not None:
            clauses.append("mapping_kind = ?")
            params.append(_normalise(mapping_kind, "mapping_kind"))
        with self._transaction() as connection:
            cursor = connection.execute(
                f"DELETE FROM gsk_sync_state WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            return int(cursor.rowcount or 0)

    def get_group_by_real(
        self, bot_scope: object, real_group_id: object
    ) -> Optional[GroupBinding]:
        scope = _normalise(bot_scope, "bot_scope")
        real_id = _normalise(real_group_id, "real_group_id")
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    """
                    SELECT * FROM group_bindings
                    WHERE bot_scope = ? AND real_group_id = ?
                      AND binding_status IN ('verified', 'pending_verification', 'declared')
                    ORDER BY version DESC LIMIT 1
                    """,
                    (scope, real_id),
                ).fetchone()
                return self._group_from_row(row)
            finally:
                connection.close()

    def list_groups_by_real(
        self, bot_scope: object, real_group_id: object
    ) -> list[GroupBinding]:
        """Return every active binding that still claims one real group ID.

        ``get_group_by_real`` reports only the newest claim, which hides a
        stale placeholder such as a ``verified`` row from another virtual
        group.  An operator revoking by real group number needs all occupying
        rows, so the read paths can be cleared one binding at a time.
        """

        scope = _normalise(bot_scope, "bot_scope")
        real_id = _normalise(real_group_id, "real_group_id")
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM group_bindings
                    WHERE bot_scope = ? AND real_group_id = ?
                      AND binding_status IN (
                        'verified', 'pending_verification', 'declared', 'conflict'
                      )
                    ORDER BY version DESC, virtual_group_id ASC
                    """,
                    (scope, real_id),
                ).fetchall()
                bindings = [self._group_from_row(row) for row in rows]
                return [binding for binding in bindings if binding is not None]
            finally:
                connection.close()

    def record_verified_membership(
        self,
        *,
        bot_scope: object,
        virtual_group_id: object,
        virtual_user_id: object,
        group_name: Optional[object],
        source: str = "qbind.command_gate",
    ) -> Optional[GroupUserMembership]:
        """Record one relationship only when both live bindings are verified.

        This method derives both real IDs from the current binding rows.  A
        caller cannot submit a different QQ or group number and have it
        recorded as a trusted relationship.  ``None`` means that either
        binding is absent or is still only declared/pending.
        """

        scope = _normalise(bot_scope, "bot_scope")
        virtual_group = _normalise(virtual_group_id, "virtual_group_id")
        virtual_user = _normalise(virtual_user_id, "virtual_user_id")
        source_value = _normalise(source, "source")[:120]
        if group_name is None:
            group_label = None
        else:
            group_label = " ".join(
                str(group_name).replace("\x00", " ").split()
            ).strip()[:160] or None

        with self._transaction() as connection:
            personal_row = connection.execute(
                """
                SELECT canonical_user_id, binding_status
                FROM personal_bindings
                WHERE bot_scope = ? AND external_user_id = ?
                """,
                (scope, virtual_user),
            ).fetchone()
            group_row = connection.execute(
                """
                SELECT real_group_id, group_name, binding_status
                FROM group_bindings
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (scope, virtual_group),
            ).fetchone()
            if (
                personal_row is None
                or personal_row["binding_status"] != PERSONAL_VERIFIED
                or not personal_row["canonical_user_id"]
                or group_row is None
                or group_row["binding_status"] != GROUP_VERIFIED
                or not group_row["real_group_id"]
            ):
                return None

            real_user = str(personal_row["canonical_user_id"])
            real_group = str(group_row["real_group_id"])
            if group_label is None:
                group_label = group_row["group_name"]
            now = _now()
            connection.execute(
                """
                INSERT INTO group_user_memberships (
                    bot_scope, virtual_group_id, virtual_user_id,
                    real_group_id, real_user_id, group_name,
                    membership_status, source, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (bot_scope, virtual_group_id, virtual_user_id)
                DO UPDATE SET
                    real_group_id = excluded.real_group_id,
                    real_user_id = excluded.real_user_id,
                    group_name = excluded.group_name,
                    membership_status = excluded.membership_status,
                    source = excluded.source,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    scope,
                    virtual_group,
                    virtual_user,
                    real_group,
                    real_user,
                    group_label,
                    MEMBERSHIP_VERIFIED,
                    source_value,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                """
                SELECT * FROM group_user_memberships
                WHERE bot_scope = ? AND virtual_group_id = ?
                  AND virtual_user_id = ?
                """,
                (scope, virtual_group, virtual_user),
            ).fetchone()
            return self._membership_from_row(row)

    def get_group_members(
        self,
        bot_scope: object,
        real_group_id: object,
        *,
        limit: int = 1000,
    ) -> list[GroupUserMembership]:
        """Return currently verified users observed in one real group."""

        scope = _normalise(bot_scope, "bot_scope")
        real_group = _normalise(real_group_id, "real_group_id")
        bounded_limit = max(1, min(int(limit), 5000))
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT m.*
                    FROM group_user_memberships AS m
                    JOIN personal_bindings AS p
                      ON p.bot_scope = m.bot_scope
                     AND p.external_user_id = m.virtual_user_id
                    JOIN group_bindings AS g
                      ON g.bot_scope = m.bot_scope
                     AND g.virtual_group_id = m.virtual_group_id
                    WHERE m.bot_scope = ?
                      AND m.real_group_id = ?
                      AND m.membership_status = ?
                      AND p.binding_status = ?
                      AND g.binding_status = ?
                    ORDER BY m.last_seen_at DESC, m.virtual_user_id ASC
                    LIMIT ?
                    """,
                    (
                        scope,
                        real_group,
                        MEMBERSHIP_VERIFIED,
                        PERSONAL_VERIFIED,
                        GROUP_VERIFIED,
                        bounded_limit,
                    ),
                ).fetchall()
                return [
                    membership
                    for row in rows
                    if (membership := self._membership_from_row(row)) is not None
                ]
            finally:
                connection.close()

    def get_user_groups(
        self,
        bot_scope: object,
        real_user_id: object,
        *,
        limit: int = 1000,
    ) -> list[GroupUserMembership]:
        """Return currently verified groups observed for one real user."""

        scope = _normalise(bot_scope, "bot_scope")
        real_user = _normalise(real_user_id, "real_user_id")
        bounded_limit = max(1, min(int(limit), 5000))
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT m.*
                    FROM group_user_memberships AS m
                    JOIN personal_bindings AS p
                      ON p.bot_scope = m.bot_scope
                     AND p.external_user_id = m.virtual_user_id
                    JOIN group_bindings AS g
                      ON g.bot_scope = m.bot_scope
                     AND g.virtual_group_id = m.virtual_group_id
                    WHERE m.bot_scope = ?
                      AND m.real_user_id = ?
                      AND m.membership_status = ?
                      AND p.binding_status = ?
                      AND g.binding_status = ?
                    ORDER BY m.last_seen_at DESC, m.real_group_id ASC
                    LIMIT ?
                    """,
                    (
                        scope,
                        real_user,
                        MEMBERSHIP_VERIFIED,
                        PERSONAL_VERIFIED,
                        GROUP_VERIFIED,
                        bounded_limit,
                    ),
                ).fetchall()
                return [
                    membership
                    for row in rows
                    if (membership := self._membership_from_row(row)) is not None
                ]
            finally:
                connection.close()

    def _set_group_pending_tx(
        self,
        connection: sqlite3.Connection,
        *,
        scope: str,
        virtual_id: str,
        real_id: str,
        group_name: Optional[str],
        actor: str,
        source: str,
        operation_id: Optional[str],
        allow_replace: bool,
        binding_status: str,
    ) -> GroupBinding:
        current_row = connection.execute(
            """
            SELECT * FROM group_bindings
            WHERE bot_scope = ? AND virtual_group_id = ?
            """,
            (scope, virtual_id),
        ).fetchone()
        current = self._group_from_row(current_row)
        if current and current.binding_status == GROUP_VERIFIED and not allow_replace:
            raise BindingConflictError("the virtual group already has a verified binding")
        if (
            current
            and current.binding_status == binding_status
            and current.real_group_id == real_id
        ):
            return current

        other_row = connection.execute(
            """
            SELECT * FROM group_bindings
            WHERE bot_scope = ? AND real_group_id = ?
              AND virtual_group_id <> ?
              AND binding_status IN ('verified', 'pending_verification', 'declared')
            LIMIT 1
            """,
            (scope, real_id, virtual_id),
        ).fetchone()
        if other_row is not None:
            raise BindingConflictError(
                "the real group ID is already claimed in this Bot namespace"
            )

        now = _now()
        if current is None:
            connection.execute(
                """
                INSERT INTO group_bindings (
                    bot_scope, virtual_group_id, real_group_id,
                    group_name, binding_status, verification_source,
                    bound_by_user_id, verified_by, created_at,
                    verified_at, updated_at, version, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, 1, NULL)
                """,
                (
                    scope,
                    virtual_id,
                    real_id,
                    group_name,
                    binding_status,
                    source,
                    actor,
                    now,
                    now,
                ),
            )
            old_status = None
            version = 1
        else:
            connection.execute(
                """
                INSERT INTO group_binding_history (
                    bot_scope, virtual_group_id, real_group_id,
                    binding_status, operation_id, actor_user_id,
                    verification_source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope,
                    virtual_id,
                    current.real_group_id,
                    current.binding_status,
                    operation_id,
                    actor,
                    current.verification_source,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE group_bindings
                SET real_group_id = ?, group_name = ?,
                    binding_status = ?, verification_source = ?,
                    bound_by_user_id = ?, verified_by = NULL,
                    verified_at = NULL, updated_at = ?,
                    version = version + 1, last_error = NULL
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (
                    real_id,
                    group_name,
                    binding_status,
                    source,
                    actor,
                    now,
                    scope,
                    virtual_id,
                ),
            )
            old_status = current.binding_status
            version = current.version + 1

        self._audit_tx(
            connection,
            event_type=(
                "group.declared"
                if binding_status == GROUP_DECLARED
                else "group.verification_pending"
            ),
            bot_scope=scope,
            subject_type="group",
            subject_value=virtual_id,
            actor_user_id=actor,
            from_status=old_status,
            to_status=binding_status,
            operation_id=operation_id,
            details={
                "real_group_digest": _digest(scope, real_id),
                "verification_source": source,
                "version": version,
            },
        )
        row = connection.execute(
            """
            SELECT * FROM group_bindings
            WHERE bot_scope = ? AND virtual_group_id = ?
            """,
            (scope, virtual_id),
        ).fetchone()
        result = self._group_from_row(row)
        if result is None:
            raise QbindStorageError("group binding disappeared after write")
        return result

    def set_group_pending(
        self,
        *,
        bot_scope: object,
        virtual_group_id: object,
        real_group_id: object,
        group_name: Optional[str],
        bound_by_user_id: object,
        verification_source: str,
        operation_id: Optional[str] = None,
        allow_replace: bool = False,
        binding_status: str = GROUP_PENDING_VERIFICATION,
    ) -> GroupBinding:
        scope = _normalise(bot_scope, "bot_scope")
        virtual_id = _normalise(virtual_group_id, "virtual_group_id")
        real_id = _normalise(real_group_id, "real_group_id")
        actor = _normalise(bound_by_user_id, "bound_by_user_id")
        source = _normalise(verification_source, "verification_source")
        if binding_status not in {GROUP_PENDING_VERIFICATION, GROUP_DECLARED}:
            raise ValueError("group binding status must be declared or pending_verification")
        try:
            with self._transaction() as connection:
                return self._set_group_pending_tx(
                    connection,
                    scope=scope,
                    virtual_id=virtual_id,
                    real_id=real_id,
                    group_name=group_name,
                    actor=actor,
                    source=source,
                    operation_id=operation_id,
                    allow_replace=allow_replace,
                    binding_status=binding_status,
                )
        except sqlite3.IntegrityError as error:
            raise BindingConflictError("group binding conflicts with an existing identity") from error

    def declare_group(
        self,
        *,
        bot_scope: object,
        virtual_group_id: object,
        real_group_id: object,
        group_name: Optional[str],
        bound_by_user_id: object,
        verification_source: str,
        operation_id: Optional[str] = None,
        allow_replace: bool = False,
    ) -> GroupBinding:
        """Persist a usable mapping while retaining the declared review state."""

        return self.set_group_pending(
            bot_scope=bot_scope,
            virtual_group_id=virtual_group_id,
            real_group_id=real_group_id,
            group_name=group_name,
            bound_by_user_id=bound_by_user_id,
            verification_source=verification_source,
            operation_id=operation_id,
            allow_replace=allow_replace,
            binding_status=GROUP_DECLARED,
        )

    def verify_group(
        self,
        *,
        bot_scope: object,
        virtual_group_id: object,
        verified_by: object,
        verification_source: str,
        operation_id: Optional[str] = None,
        allow_replace: bool = False,
        expected_version: Optional[int] = None,
    ) -> GroupBinding:
        scope = _normalise(bot_scope, "bot_scope")
        virtual_id = _normalise(virtual_group_id, "virtual_group_id")
        verifier = _normalise(verified_by, "verified_by")
        source = _normalise(verification_source, "verification_source")
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM group_bindings
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (scope, virtual_id),
            ).fetchone()
            current = self._group_from_row(row)
            if current is None or not current.real_group_id:
                raise QbindStorageError("no group binding request is available to verify")
            if current.binding_status == GROUP_VERIFIED:
                return current
            if current.binding_status not in {
                GROUP_PENDING_VERIFICATION,
                GROUP_DECLARED,
            }:
                raise QbindStorageError(
                    f"group binding cannot be verified from status {current.binding_status}"
                )
            other_row = connection.execute(
                """
                SELECT * FROM group_bindings
                WHERE bot_scope = ? AND real_group_id = ?
                  AND virtual_group_id <> ?
                  AND binding_status IN ('verified', 'pending_verification', 'declared')
                LIMIT 1
                """,
                (scope, current.real_group_id, virtual_id),
            ).fetchone()
            if other_row is not None:
                raise BindingConflictError(
                    "the real group ID is already verified for another virtual group"
                )
            now = _now()
            expected = current.version if expected_version is None else expected_version
            cursor = connection.execute(
                """
                UPDATE group_bindings
                SET binding_status = ?, verification_source = ?, verified_by = ?,
                    verified_at = ?, updated_at = ?, version = version + 1,
                    last_error = NULL
                WHERE bot_scope = ? AND virtual_group_id = ? AND version = ?
                """,
                (
                    GROUP_VERIFIED,
                    source,
                    verifier,
                    now,
                    now,
                    scope,
                    virtual_id,
                    expected,
                ),
            )
            if cursor.rowcount != 1:
                # Optimistic lock: the caller verified a snapshot that another
                # writer has already replaced, so no audit row may claim it.
                raise QbindStorageError(
                    "group binding changed since it was read (version conflict)"
                )
            self._audit_tx(
                connection,
                event_type="group.verified",
                bot_scope=scope,
                subject_type="group",
                subject_value=virtual_id,
                actor_user_id=verifier,
                from_status=current.binding_status,
                to_status=GROUP_VERIFIED,
                operation_id=operation_id,
                details={
                    "real_group_digest": _digest(scope, current.real_group_id),
                    "verification_source": source,
                },
            )
            verified = connection.execute(
                """
                SELECT * FROM group_bindings
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (scope, virtual_id),
            ).fetchone()
            result = self._group_from_row(verified)
            if result is None:
                raise QbindStorageError("group verification disappeared after write")
            return result

    def apply_verified_group(
        self,
        *,
        bot_scope: object,
        virtual_group_id: object,
        real_group_id: object,
        group_name: Optional[str],
        bound_by_user_id: object,
        verified_by: object,
        verification_source: str,
        operation_id: Optional[str] = None,
        allow_replace: bool = False,
        expected_version: Optional[int] = None,
    ) -> GroupBinding:
        """Atomically create or replace a verified group mapping.

        The external proof is collected before this method is called; the
        database transition itself is still one transaction, so a rebind never
        exposes a half-written group identity.
        """

        scope = _normalise(bot_scope, "bot_scope")
        virtual_id = _normalise(virtual_group_id, "virtual_group_id")
        real_id = _normalise(real_group_id, "real_group_id")
        actor = _normalise(bound_by_user_id, "bound_by_user_id")
        verifier = _normalise(verified_by, "verified_by")
        source = _normalise(verification_source, "verification_source")
        try:
            with self._transaction() as connection:
                current_row = connection.execute(
                    """
                    SELECT * FROM group_bindings
                    WHERE bot_scope = ? AND virtual_group_id = ?
                    """,
                    (scope, virtual_id),
                ).fetchone()
                current = self._group_from_row(current_row)
                if expected_version is not None and (
                    current is None or current.version != expected_version
                ):
                    raise BindingConflictError(
                        "group binding changed while verification was pending"
                    )
                if current and current.binding_status == GROUP_VERIFIED:
                    if current.real_group_id == real_id:
                        return current
                    if not allow_replace:
                        raise BindingConflictError(
                            "the virtual group already has a verified binding"
                        )

                other_row = connection.execute(
                    """
                    SELECT * FROM group_bindings
                    WHERE bot_scope = ? AND real_group_id = ?
                      AND virtual_group_id <> ?
                      AND binding_status IN ('verified', 'pending_verification', 'declared')
                    LIMIT 1
                    """,
                    (scope, real_id, virtual_id),
                ).fetchone()
                if other_row is not None:
                    raise BindingConflictError(
                        "the real group ID is already claimed in this Bot namespace"
                    )

                now = _now()
                if current is None:
                    connection.execute(
                        """
                        INSERT INTO group_bindings (
                            bot_scope, virtual_group_id, real_group_id,
                            group_name, binding_status, verification_source,
                            bound_by_user_id, verified_by, created_at,
                            verified_at, updated_at, version, last_error
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL)
                        """,
                        (
                            scope,
                            virtual_id,
                            real_id,
                            group_name,
                            GROUP_VERIFIED,
                            source,
                            actor,
                            verifier,
                            now,
                            now,
                            now,
                        ),
                    )
                    old_status = None
                    version = 1
                else:
                    connection.execute(
                        """
                        INSERT INTO group_binding_history (
                            bot_scope, virtual_group_id, real_group_id,
                            binding_status, operation_id, actor_user_id,
                            verification_source, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            scope,
                            virtual_id,
                            current.real_group_id,
                            current.binding_status,
                            operation_id,
                            actor,
                            current.verification_source,
                            now,
                        ),
                    )
                    connection.execute(
                        """
                        UPDATE group_bindings
                        SET real_group_id = ?, group_name = ?,
                            binding_status = ?, verification_source = ?,
                            bound_by_user_id = ?, verified_by = ?,
                            verified_at = ?, updated_at = ?,
                            version = version + 1, last_error = NULL
                        WHERE bot_scope = ? AND virtual_group_id = ?
                        """,
                        (
                            real_id,
                            group_name,
                            GROUP_VERIFIED,
                            source,
                            actor,
                            verifier,
                            now,
                            now,
                            scope,
                            virtual_id,
                        ),
                    )
                    old_status = current.binding_status
                    version = current.version + 1

                self._audit_tx(
                    connection,
                    event_type="group.verified",
                    bot_scope=scope,
                    subject_type="group",
                    subject_value=virtual_id,
                    actor_user_id=verifier,
                    from_status=old_status,
                    to_status=GROUP_VERIFIED,
                    operation_id=operation_id,
                    details={
                        "real_group_digest": _digest(scope, real_id),
                        "verification_source": source,
                        "version": version,
                    },
                )
                row = connection.execute(
                    """
                    SELECT * FROM group_bindings
                    WHERE bot_scope = ? AND virtual_group_id = ?
                    """,
                    (scope, virtual_id),
                ).fetchone()
                result = self._group_from_row(row)
                if result is None:
                    raise QbindStorageError("group verification disappeared after write")
                return result
        except sqlite3.IntegrityError as error:
            raise BindingConflictError("group binding conflicts with an existing identity") from error

    def mark_group_conflict_from_verification(
        self,
        *,
        bot_scope: object,
        virtual_group_id: object,
        real_group_id: object,
        group_name: Optional[str],
        bound_by_user_id: object,
        verification_source: str,
        error: str,
        operation_id: Optional[str],
        expected_version: Optional[int],
        expected_absent: bool,
        allow_replace: bool = False,
    ) -> Optional[GroupBinding]:
        """Apply a verifier conflict only if its pre-await snapshot still matches."""

        scope = _normalise(bot_scope, "bot_scope")
        virtual_id = _normalise(virtual_group_id, "virtual_group_id")
        real_id = _normalise(real_group_id, "real_group_id")
        actor = _normalise(bound_by_user_id, "bound_by_user_id")
        source = _normalise(verification_source, "verification_source")
        if expected_absent == (expected_version is not None):
            raise ValueError("provide exactly one expected group binding state")

        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM group_bindings
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (scope, virtual_id),
            ).fetchone()
            current = self._group_from_row(row)
            if expected_absent:
                if current is not None:
                    return None
            elif current is None or current.version != expected_version:
                return None

            connection.execute("SAVEPOINT group_conflict_pending")
            try:
                pending = self._set_group_pending_tx(
                    connection,
                    scope=scope,
                    virtual_id=virtual_id,
                    real_id=real_id,
                    group_name=group_name,
                    actor=actor,
                    source=source,
                    operation_id=operation_id,
                    allow_replace=allow_replace,
                    binding_status=GROUP_PENDING_VERIFICATION,
                )
            except (BindingConflictError, sqlite3.IntegrityError):
                connection.execute("ROLLBACK TO SAVEPOINT group_conflict_pending")
                connection.execute("RELEASE SAVEPOINT group_conflict_pending")
                if current is None:
                    return None
                target = current
            else:
                connection.execute("RELEASE SAVEPOINT group_conflict_pending")
                target = pending

            now = _now()
            cursor = connection.execute(
                """
                UPDATE group_bindings
                SET binding_status = ?, last_error = ?, updated_at = ?,
                    version = version + 1
                WHERE bot_scope = ? AND virtual_group_id = ? AND version = ?
                """,
                (
                    GROUP_CONFLICT,
                    str(error)[:1000],
                    now,
                    scope,
                    virtual_id,
                    target.version,
                ),
            )
            if cursor.rowcount != 1:
                return None
            connection.execute(
                """
                DELETE FROM gsk_sync_state
                WHERE bot_scope = ? AND external_id = ? AND mapping_kind = ?
                """,
                (scope, virtual_id, MAPPING_GROUP),
            )
            self._audit_tx(
                connection,
                event_type="group.conflict",
                bot_scope=scope,
                subject_type="group",
                subject_value=virtual_id,
                actor_user_id=target.bound_by_user_id,
                from_status=target.binding_status,
                to_status=GROUP_CONFLICT,
                operation_id=operation_id,
                details={"error": str(error)[:300]},
            )
            updated = connection.execute(
                """
                SELECT * FROM group_bindings
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (scope, virtual_id),
            ).fetchone()
            return self._group_from_row(updated)

    def mark_group_conflict(
        self,
        *,
        bot_scope: object,
        virtual_group_id: object,
        error: str,
        operation_id: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> Optional[GroupBinding]:
        scope = _normalise(bot_scope, "bot_scope")
        virtual_id = _normalise(virtual_group_id, "virtual_group_id")
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM group_bindings
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (scope, virtual_id),
            ).fetchone()
            current = self._group_from_row(row)
            if current is None:
                return None
            if expected_version is not None and current.version != expected_version:
                return current
            now = _now()
            connection.execute(
                """
                UPDATE group_bindings
                SET binding_status = ?, last_error = ?, updated_at = ?,
                    version = version + 1
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (
                    GROUP_CONFLICT,
                    str(error)[:1000],
                    now,
                    scope,
                    virtual_id,
                ),
            )
            connection.execute(
                """
                DELETE FROM gsk_sync_state
                WHERE bot_scope = ? AND external_id = ? AND mapping_kind = ?
                """,
                (scope, virtual_id, MAPPING_GROUP),
            )
            self._audit_tx(
                connection,
                event_type="group.conflict",
                bot_scope=scope,
                subject_type="group",
                subject_value=virtual_id,
                actor_user_id=current.bound_by_user_id,
                from_status=current.binding_status,
                to_status=GROUP_CONFLICT,
                operation_id=operation_id,
                details={"error": str(error)[:300]},
            )
            updated = connection.execute(
                """
                SELECT * FROM group_bindings
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (scope, virtual_id),
            ).fetchone()
            return self._group_from_row(updated)

    def revoke_group(
        self,
        *,
        bot_scope: object,
        virtual_group_id: object,
        actor_user_id: object,
        expected_version: Optional[int] = None,
        operation_id: Optional[str] = None,
    ) -> GroupBinding:
        scope = _normalise(bot_scope, "bot_scope")
        virtual_id = _normalise(virtual_group_id, "virtual_group_id")
        actor = _normalise(actor_user_id, "actor_user_id")
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM group_bindings
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (scope, virtual_id),
            ).fetchone()
            current = self._group_from_row(row)
            if current is None:
                raise QbindStorageError("no group binding exists")
            if expected_version is not None and current.version != expected_version:
                raise BindingConflictError("group binding changed while confirmation was pending")
            if current.binding_status == GROUP_REVOKED:
                return current
            if current.binding_status not in {GROUP_VERIFIED, GROUP_DECLARED}:
                raise QbindStorageError(
                    f"group binding cannot be revoked from status {current.binding_status}"
                )
            now = _now()
            connection.execute(
                """
                INSERT INTO group_binding_history (
                    bot_scope, virtual_group_id, real_group_id,
                    binding_status, operation_id, actor_user_id,
                    verification_source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope,
                    virtual_id,
                    current.real_group_id,
                    current.binding_status,
                    operation_id,
                    actor,
                    current.verification_source,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE group_bindings
                SET binding_status = ?, updated_at = ?, version = version + 1,
                    last_error = NULL
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (GROUP_REVOKED, now, scope, virtual_id),
            )
            connection.execute(
                """
                DELETE FROM gsk_sync_state
                WHERE bot_scope = ? AND external_id = ? AND mapping_kind = ?
                """,
                (scope, virtual_id, MAPPING_GROUP),
            )
            self._audit_tx(
                connection,
                event_type="group.revoked",
                bot_scope=scope,
                subject_type="group",
                subject_value=virtual_id,
                actor_user_id=actor,
                from_status=current.binding_status,
                to_status=GROUP_REVOKED,
                operation_id=operation_id,
                details={
                    "real_group_digest": _digest(scope, current.real_group_id)
                },
            )
            updated = connection.execute(
                """
                SELECT * FROM group_bindings
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (scope, virtual_id),
            ).fetchone()
            result = self._group_from_row(updated)
            if result is None:
                raise QbindStorageError("group revoke disappeared after write")
            return result

    def create_email_challenge(
        self,
        *,
        challenge_id: Optional[str] = None,
        purpose: str,
        bot_scope: object,
        actor_user_id: object,
        target_email_digest: str,
        code_digest: str,
        external_user_id: Optional[object] = None,
        external_group_id: Optional[object] = None,
        candidate_id: Optional[object] = None,
        group_name: Optional[str] = None,
        expected_version: Optional[int] = None,
        ttl_seconds: float = 600.0,
        max_attempts: int = 5,
    ) -> EmailChallenge:
        """Create a one-time email challenge and invalidate older ones.

        The clear-text address and OTP never enter SQLite.  Only their scoped
        digest/code digest are retained, so a database inspection does not
        disclose the target mailbox or the code sent to it.
        """

        challenge_purpose = _normalise(purpose, "purpose")
        scope = _normalise(bot_scope, "bot_scope")
        actor = _normalise(actor_user_id, "actor_user_id")
        email_digest = _normalise(target_email_digest, "target_email_digest")
        otp_digest = _normalise(code_digest, "code_digest")
        user_id = str(external_user_id) if external_user_id is not None else None
        group_id = str(external_group_id) if external_group_id is not None else None
        candidate = str(candidate_id) if candidate_id is not None else None
        challenge_id = _normalise(challenge_id or uuid.uuid4().hex, "challenge_id")
        now = _now()
        expires_at = time.time() + max(30.0, float(ttl_seconds))
        attempts_limit = max(1, int(max_attempts))

        with self._transaction() as connection:
            connection.execute(
                """
                UPDATE email_challenges
                SET status = ?, updated_at = ?
                WHERE purpose = ? AND bot_scope = ? AND actor_user_id = ?
                  AND status = ?
                  AND (external_user_id IS ?)
                  AND (external_group_id IS ?)
                """,
                (
                    EMAIL_CHALLENGE_CANCELED,
                    now,
                    challenge_purpose,
                    scope,
                    actor,
                    EMAIL_CHALLENGE_PENDING,
                    user_id,
                    group_id,
                ),
            )
            connection.execute(
                """
                INSERT INTO email_challenges (
                    challenge_id, purpose, bot_scope, actor_user_id,
                    external_user_id, external_group_id, candidate_id,
                    group_name, expected_version, target_email_digest,
                    code_digest, attempts, max_attempts, status, created_at,
                    expires_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                """,
                (
                    challenge_id,
                    challenge_purpose,
                    scope,
                    actor,
                    user_id,
                    group_id,
                    candidate,
                    group_name,
                    expected_version,
                    email_digest,
                    otp_digest,
                    attempts_limit,
                    EMAIL_CHALLENGE_PENDING,
                    now,
                    expires_at,
                    now,
                ),
            )
            self._audit_tx(
                connection,
                event_type="email.challenge_created",
                bot_scope=scope,
                subject_type=challenge_purpose,
                subject_value=group_id or user_id or actor,
                actor_user_id=actor,
                from_status=None,
                to_status=EMAIL_CHALLENGE_PENDING,
                operation_id=challenge_id,
                details={
                    "target_email_digest": email_digest,
                    "expires_at": expires_at,
                    "max_attempts": attempts_limit,
                },
            )
            row = connection.execute(
                "SELECT * FROM email_challenges WHERE challenge_id = ?",
                (challenge_id,),
            ).fetchone()
            result = self._email_challenge_from_row(row)
            if result is None:
                raise QbindStorageError("email challenge disappeared after write")
            return result

    def cancel_email_challenge(
        self, challenge_id: object, *, reason: str = "canceled"
    ) -> Optional[EmailChallenge]:
        token = _normalise(challenge_id, "challenge_id")
        with self._transaction() as connection:
            connection.execute(
                """
                UPDATE email_challenges
                SET status = ?, updated_at = ?
                WHERE challenge_id = ? AND status = ?
                """,
                (
                    EMAIL_CHALLENGE_CANCELED,
                    _now(),
                    token,
                    EMAIL_CHALLENGE_PENDING,
                ),
            )
            row = connection.execute(
                "SELECT * FROM email_challenges WHERE challenge_id = ?",
                (token,),
            ).fetchone()
            return self._email_challenge_from_row(row)

    def get_email_challenge(self, challenge_id: object) -> Optional[EmailChallenge]:
        token = _normalise(challenge_id, "challenge_id")
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT * FROM email_challenges WHERE challenge_id = ?",
                    (token,),
                ).fetchone()
                return self._email_challenge_from_row(row)
            finally:
                connection.close()

    def find_email_challenge(
        self,
        *,
        purpose: str,
        bot_scope: object,
        actor_user_id: object,
        external_user_id: Optional[object] = None,
        external_group_id: Optional[object] = None,
    ) -> Optional[EmailChallenge]:
        challenge_purpose = _normalise(purpose, "purpose")
        scope = _normalise(bot_scope, "bot_scope")
        actor = _normalise(actor_user_id, "actor_user_id")
        user_id = str(external_user_id) if external_user_id is not None else None
        group_id = str(external_group_id) if external_group_id is not None else None
        self.expire_email_challenges()
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    """
                    SELECT * FROM email_challenges
                    WHERE purpose = ? AND bot_scope = ? AND actor_user_id = ?
                      AND status = ?
                      AND (external_user_id IS ?)
                      AND (external_group_id IS ?)
                      AND expires_at > ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (
                        challenge_purpose,
                        scope,
                        actor,
                        EMAIL_CHALLENGE_PENDING,
                        user_id,
                        group_id,
                        time.time(),
                    ),
                ).fetchone()
                return self._email_challenge_from_row(row)
            finally:
                connection.close()

    def find_verified_email_challenge(
        self,
        *,
        purpose: str,
        bot_scope: object,
        actor_user_id: object,
        external_user_id: object,
        candidate_id: object,
    ) -> Optional[EmailChallenge]:
        """Return a retry challenge only when the exact source match is unique."""

        challenge_purpose = _normalise(purpose, "purpose")
        scope = _normalise(bot_scope, "bot_scope")
        actor = _normalise(actor_user_id, "actor_user_id")
        user_id = _normalise(external_user_id, "external_user_id")
        candidate = _normalise(candidate_id, "candidate_id")
        if actor != user_id:
            return None
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM email_challenges
                    WHERE purpose = ? AND bot_scope = ? AND actor_user_id = ?
                      AND external_user_id = ? AND external_group_id IS NULL
                      AND candidate_id = ? AND status = ?
                    """,
                    (
                        challenge_purpose,
                        scope,
                        actor,
                        user_id,
                        candidate,
                        EMAIL_CHALLENGE_VERIFIED,
                    ),
                ).fetchall()
                if len(rows) != 1:
                    return None
                return self._email_challenge_from_row(rows[0])
            finally:
                connection.close()

    def list_verified_personal_email_challenges_for_candidate(
        self, *, bot_scope: object, candidate_id: object
    ) -> list[EmailChallenge]:
        """Return every verified personal challenge for an exact candidate key."""

        scope = _normalise(bot_scope, "bot_scope")
        candidate = _normalise(candidate_id, "candidate_id")
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM email_challenges
                    WHERE purpose = 'personal_bind' AND bot_scope = ?
                      AND candidate_id = ? AND status = ?
                      AND external_group_id IS NULL
                      AND external_user_id IS NOT NULL
                    ORDER BY created_at, challenge_id
                    """,
                    (scope, candidate, EMAIL_CHALLENGE_VERIFIED),
                ).fetchall()
                return [self._email_challenge_from_row(row) for row in rows]
            finally:
                connection.close()

    def verify_email_challenge(
        self, challenge_id: object, code_digest: str
    ) -> EmailChallengeAttempt:
        token = _normalise(challenge_id, "challenge_id")
        digest = _normalise(code_digest, "code_digest")
        now_timestamp = time.time()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM email_challenges WHERE challenge_id = ?",
                (token,),
            ).fetchone()
            current = self._email_challenge_from_row(row)
            if current is None:
                return EmailChallengeAttempt(False, "not_found", None)
            if current.status != EMAIL_CHALLENGE_PENDING:
                return EmailChallengeAttempt(False, current.status, current)
            if current.expires_at <= now_timestamp:
                connection.execute(
                    """
                    UPDATE email_challenges
                    SET status = ?, updated_at = ?
                    WHERE challenge_id = ? AND status = ?
                    """,
                    (
                        EMAIL_CHALLENGE_EXPIRED,
                        _now(),
                        token,
                        EMAIL_CHALLENGE_PENDING,
                    ),
                )
                updated = connection.execute(
                    "SELECT * FROM email_challenges WHERE challenge_id = ?",
                    (token,),
                ).fetchone()
                return EmailChallengeAttempt(
                    False,
                    EMAIL_CHALLENGE_EXPIRED,
                    self._email_challenge_from_row(updated),
                )
            if current.attempts >= current.max_attempts:
                connection.execute(
                    "UPDATE email_challenges SET status = ?, updated_at = ? WHERE challenge_id = ?",
                    (EMAIL_CHALLENGE_FAILED, _now(), token),
                )
                updated = connection.execute(
                    "SELECT * FROM email_challenges WHERE challenge_id = ?",
                    (token,),
                ).fetchone()
                return EmailChallengeAttempt(
                    False,
                    "max_attempts",
                    self._email_challenge_from_row(updated),
                )

            accepted = hmac.compare_digest(current.code_digest, digest)
            attempts = current.attempts + 1
            status = (
                EMAIL_CHALLENGE_VERIFIED
                if accepted
                else (
                    EMAIL_CHALLENGE_FAILED
                    if attempts >= current.max_attempts
                    else EMAIL_CHALLENGE_PENDING
                )
            )
            connection.execute(
                """
                UPDATE email_challenges
                SET attempts = ?, status = ?, updated_at = ?
                WHERE challenge_id = ? AND status = ?
                """,
                (
                    attempts,
                    status,
                    _now(),
                    token,
                    EMAIL_CHALLENGE_PENDING,
                ),
            )
            self._audit_tx(
                connection,
                event_type=(
                    "email.challenge_verified"
                    if accepted
                    else "email.challenge_attempt_failed"
                ),
                bot_scope=current.bot_scope,
                subject_type=current.purpose,
                subject_value=(
                    current.external_group_id
                    or current.external_user_id
                    or current.actor_user_id
                ),
                actor_user_id=current.actor_user_id,
                from_status=current.status,
                to_status=status,
                operation_id=token,
                details={"attempts": attempts},
            )
            updated = connection.execute(
                "SELECT * FROM email_challenges WHERE challenge_id = ?",
                (token,),
            ).fetchone()
            return EmailChallengeAttempt(
                accepted,
                "verified" if accepted else ("max_attempts" if status == EMAIL_CHALLENGE_FAILED else "invalid_code"),
                self._email_challenge_from_row(updated),
            )

    def expire_email_challenges(self) -> int:
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE email_challenges
                SET status = ?, updated_at = ?
                WHERE status = ? AND expires_at <= ?
                """,
                (
                    EMAIL_CHALLENGE_EXPIRED,
                    _now(),
                    EMAIL_CHALLENGE_PENDING,
                    time.time(),
                ),
            )
            return int(cursor.rowcount)

    def create_confirmation(
        self,
        *,
        request_kind: str,
        bot_scope: object,
        actor_user_id: object,
        external_user_id: Optional[object] = None,
        external_group_id: Optional[object] = None,
        candidate_id: Optional[object] = None,
        group_name: Optional[str] = None,
        expected_version: Optional[int] = None,
        ttl_seconds: float = 120.0,
    ) -> ConfirmationRequest:
        scope = _normalise(bot_scope, "bot_scope")
        actor = _normalise(actor_user_id, "actor_user_id")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        request_id = uuid.uuid4().hex
        now = _now()
        import time

        expires_at = time.time() + ttl_seconds
        external_user = (
            _normalise(external_user_id, "external_user_id")
            if external_user_id is not None
            else None
        )
        external_group = (
            _normalise(external_group_id, "external_group_id")
            if external_group_id is not None
            else None
        )
        candidate = (
            _normalise(candidate_id, "candidate_id") if candidate_id is not None else None
        )
        with self._transaction() as connection:
            connection.execute(
                """
                UPDATE confirmation_requests
                SET status = ?, result_code = 'replaced', updated_at = ?
                WHERE request_kind = ? AND bot_scope = ? AND actor_user_id = ?
                  AND status = 'pending'
                  AND (external_user_id IS ?)
                  AND (external_group_id IS ?)
                """,
                (
                    REQUEST_CANCELED,
                    now,
                    request_kind,
                    scope,
                    actor,
                    external_user,
                    external_group,
                ),
            )
            connection.execute(
                """
                INSERT INTO confirmation_requests (
                    request_id, request_kind, bot_scope, actor_user_id,
                    external_user_id, external_group_id, candidate_id,
                    group_name, expected_version, status, result_code,
                    last_error, created_at, expires_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, ?, ?, ?)
                """,
                (
                    request_id,
                    request_kind,
                    scope,
                    actor,
                    external_user,
                    external_group,
                    candidate,
                    group_name,
                    expected_version,
                    now,
                    expires_at,
                    now,
                ),
            )
            self._audit_tx(
                connection,
                event_type="confirmation.created",
                bot_scope=scope,
                subject_type=request_kind,
                subject_value=external_group or external_user or actor,
                actor_user_id=actor,
                from_status=None,
                to_status=REQUEST_PENDING,
                operation_id=request_id,
                details={
                    "candidate_digest": _digest(scope, candidate),
                    "expires_at": expires_at,
                },
            )
            row = connection.execute(
                "SELECT * FROM confirmation_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            result = self._request_from_row(row)
            if result is None:
                raise QbindStorageError("confirmation request disappeared after write")
            return result

    def get_confirmation(self, request_id: object) -> Optional[ConfirmationRequest]:
        token = _normalise(request_id, "request_id")
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT * FROM confirmation_requests WHERE request_id = ?",
                    (token,),
                ).fetchone()
                return self._request_from_row(row)
            finally:
                connection.close()

    def find_confirmation(
        self,
        *,
        request_kind: str,
        bot_scope: object,
        actor_user_id: object,
        external_user_id: Optional[object] = None,
        external_group_id: Optional[object] = None,
        candidate_id: Optional[object] = None,
    ) -> Optional[ConfirmationRequest]:
        scope = _normalise(bot_scope, "bot_scope")
        actor = _normalise(actor_user_id, "actor_user_id")
        import time

        candidate = (
            _normalise(candidate_id, "candidate_id")
            if candidate_id is not None
            else None
        )
        candidate_clause = ""
        query_params: list[object] = [
            request_kind,
            scope,
            actor,
            str(external_user_id) if external_user_id is not None else None,
            str(external_group_id) if external_group_id is not None else None,
        ]
        if candidate is not None:
            candidate_clause = " AND candidate_id = ?"
            query_params.append(candidate)
        query_params.append(time.time())

        self.expire_confirmations()
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    f"""
                    SELECT * FROM confirmation_requests
                    WHERE request_kind = ? AND bot_scope = ? AND actor_user_id = ?
                      AND status = 'pending'
                      AND (external_user_id IS ?)
                      AND (external_group_id IS ?)
                      {candidate_clause}
                      AND expires_at > ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    tuple(query_params),
                ).fetchone()
                return self._request_from_row(row)
            finally:
                connection.close()

    def update_confirmation_error(
        self, request_id: object, error: str, *, backend_unknown: bool = False
    ) -> Optional[ConfirmationRequest]:
        token = _normalise(request_id, "request_id")
        status = REQUEST_BACKEND_UNKNOWN if backend_unknown else REQUEST_PENDING
        with self._transaction() as connection:
            now = _now()
            connection.execute(
                """
                UPDATE confirmation_requests
                SET status = ?, last_error = ?, updated_at = ?
                WHERE request_id = ? AND status = 'pending'
                """,
                (status, str(error)[:1000], now, token),
            )
            row = connection.execute(
                "SELECT * FROM confirmation_requests WHERE request_id = ?",
                (token,),
            ).fetchone()
            return self._request_from_row(row)

    def complete_confirmation(
        self,
        request_id: object,
        *,
        result_code: str,
        status: str = REQUEST_COMPLETED,
        error: Optional[str] = None,
    ) -> Optional[ConfirmationRequest]:
        token = _normalise(request_id, "request_id")
        with self._transaction() as connection:
            now = _now()
            connection.execute(
                """
                UPDATE confirmation_requests
                SET status = ?, result_code = ?, last_error = ?, updated_at = ?
                WHERE request_id = ? AND status IN ('pending', 'backend_unknown')
                """,
                (status, result_code, error, now, token),
            )
            row = connection.execute(
                "SELECT * FROM confirmation_requests WHERE request_id = ?",
                (token,),
            ).fetchone()
            return self._request_from_row(row)

    def cancel_confirmation(
        self,
        request_id: object,
        *,
        result_code: str = "canceled",
        actor_user_id: Optional[object] = None,
        operation_id: Optional[str] = None,
    ) -> Optional[ConfirmationRequest]:
        token = _normalise(request_id, "request_id")
        with self._transaction() as connection:
            now = _now()
            cursor = connection.execute(
                """
                UPDATE confirmation_requests
                SET status = ?, result_code = ?, updated_at = ?
                WHERE request_id = ? AND status = 'pending'
                """,
                (REQUEST_CANCELED, result_code, now, token),
            )
            row = connection.execute(
                "SELECT * FROM confirmation_requests WHERE request_id = ?",
                (token,),
            ).fetchone()
            request = self._request_from_row(row)
            if request is None:
                return None
            # m-5：只有真正把 pending 行改成 canceled 才允许写代撤审计，
            # 重复取消/已终态请求的 no-op 不得伪造 supersede 记录。
            if cursor.rowcount == 0:
                return request
            # 代撤审计：操作者不是请求发起人时落 group.request_superseded。
            if (
                actor_user_id is not None
                and str(actor_user_id).strip()
                and str(actor_user_id).strip() != request.actor_user_id
            ):
                self._audit_tx(
                    connection,
                    event_type="group.request_superseded",
                    bot_scope=request.bot_scope,
                    subject_type="request",
                    subject_value=request.request_id,
                    actor_user_id=str(actor_user_id).strip(),
                    from_status=REQUEST_PENDING,
                    to_status=REQUEST_CANCELED,
                    operation_id=operation_id,
                    details={
                        "request_id": request.request_id,
                        "original_actor_digest": _digest(
                            request.bot_scope, request.actor_user_id
                        ),
                        "reason_code": "operator_supersede",
                    },
                )
            return request

    def expire_confirmations(self) -> int:
        import time

        with self._transaction() as connection:
            now = _now()
            cursor = connection.execute(
                """
                UPDATE confirmation_requests
                SET status = ?, result_code = 'expired', updated_at = ?
                WHERE status = 'pending' AND expires_at <= ?
                """,
                (REQUEST_EXPIRED, now, time.time()),
            )
            return int(cursor.rowcount)

    def list_audit(self, *, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT audit_id, event_type, bot_scope, subject_type,
                           subject_digest, actor_digest, from_status,
                           to_status, operation_id, details_json, created_at
                    FROM audit_log ORDER BY audit_id DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                return [dict(row) for row in rows]
            finally:
                connection.close()

    def migrate_legacy_json(self) -> MigrationResult:
        path = self.legacy_json_path
        if not path.exists():
            return MigrationResult(imported=0, skipped=0, backup_path=None)

        marker = f"legacy_json_migration:{path.resolve()}"
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT meta_value FROM storage_meta WHERE meta_key = ?",
                    (marker,),
                ).fetchone()
                if row is not None:
                    return MigrationResult(
                        imported=0,
                        skipped=0,
                        backup_path=row["meta_value"] or None,
                    )
            finally:
                connection.close()

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise LegacyMigrationError(f"unable to read legacy binds.json: {error}") from error

        if isinstance(payload, dict) and isinstance(payload.get("bindings"), dict):
            payload = payload["bindings"]
        if not isinstance(payload, dict):
            raise LegacyMigrationError("legacy binds.json must contain an object mapping")

        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.migration-{timestamp}.bak")
        try:
            shutil.copy2(path, backup)
        except OSError as error:
            raise LegacyMigrationError(f"unable to create legacy rollback backup: {error}") from error

        imported = 0
        skipped = 0
        legacy_scope = "legacy"
        try:
            with self._transaction() as connection:
                for external, canonical in payload.items():
                    if not isinstance(external, str) or not isinstance(canonical, str):
                        skipped += 1
                        continue
                    external = external.strip()
                    canonical = canonical.strip()
                    if not external or not canonical or external == canonical:
                        # The old implementation stored a reverse canonical ->
                        # canonical entry as well.  It is not a separate
                        # external identity and must not create a self-bind.
                        skipped += 1
                        continue
                    current = connection.execute(
                        """
                        SELECT 1 FROM personal_bindings
                        WHERE bot_scope = ? AND external_user_id = ?
                        """,
                        (legacy_scope, external),
                    ).fetchone()
                    if current is not None:
                        skipped += 1
                        continue
                    canonical_claim = connection.execute(
                        """
                        SELECT 1 FROM personal_bindings
                        WHERE bot_scope = ? AND canonical_user_id = ?
                          AND binding_status IN ('declared', 'verified', 'unbind_pending')
                        LIMIT 1
                        """,
                        (legacy_scope, canonical),
                    ).fetchone()
                    if canonical_claim is not None:
                        skipped += 1
                        self._audit_tx(
                            connection,
                            event_type="legacy.migration_conflict",
                            bot_scope=legacy_scope,
                            subject_type="user",
                            subject_value=external,
                            actor_user_id=None,
                            from_status=None,
                            to_status=None,
                            operation_id=marker,
                            details={"canonical_digest": _digest(legacy_scope, canonical)},
                        )
                        continue
                    now = _now()
                    connection.execute(
                        """
                        INSERT INTO personal_bindings (
                            bot_scope, external_user_id, canonical_user_id,
                            binding_status, verification_source,
                            bound_by_user_id, verified_by, created_at,
                            verified_at, updated_at, version, last_error
                        ) VALUES (?, ?, ?, ?, 'legacy_json', ?, NULL, ?, NULL, ?, 1, NULL)
                        """,
                        (
                            legacy_scope,
                            external,
                            canonical,
                            PERSONAL_DECLARED,
                            external,
                            now,
                            now,
                        ),
                    )
                    imported += 1
                    self._audit_tx(
                        connection,
                        event_type="legacy.migrated",
                        bot_scope=legacy_scope,
                        subject_type="user",
                        subject_value=external,
                        actor_user_id=None,
                        from_status=None,
                        to_status=PERSONAL_DECLARED,
                        operation_id=marker,
                        details={"canonical_digest": _digest(legacy_scope, canonical)},
                    )
                connection.execute(
                    """
                    INSERT INTO storage_meta (meta_key, meta_value)
                    VALUES (?, ?)
                    """,
                    (marker, str(backup)),
                )
        except sqlite3.IntegrityError as error:
            raise LegacyMigrationError(f"legacy migration encountered a storage conflict: {error}") from error

        return MigrationResult(imported=imported, skipped=skipped, backup_path=str(backup))


__all__ = [
    "BindingConflictError",
    "ConfirmationRequest",
    "EmailChallenge",
    "EmailChallengeAttempt",
    "EMAIL_CHALLENGE_CANCELED",
    "EMAIL_CHALLENGE_EXPIRED",
    "EMAIL_CHALLENGE_FAILED",
    "EMAIL_CHALLENGE_PENDING",
    "EMAIL_CHALLENGE_VERIFIED",
    "GROUP_CONFLICT",
    "GROUP_PENDING_VERIFICATION",
    "GROUP_REVOKED",
    "GROUP_VERIFIED",
    "GroupBinding",
    "GroupUserMembership",
    "GskSyncState",
    "GROUP_DECLARED",
    "LegacyMigrationError",
    "MAPPING_GROUP",
    "MAPPING_PERSONAL",
    "MigrationResult",
    "PERSONAL_DECLARED",
    "PERSONAL_REVOKED",
    "PERSONAL_UNBIND_PENDING",
    "PERSONAL_VERIFIED",
    "MEMBERSHIP_REVOKED",
    "MEMBERSHIP_VERIFIED",
    "QbindStorageError",
    "QbindStore",
    "REQUEST_BACKEND_UNKNOWN",
    "REQUEST_CANCELED",
    "REQUEST_COMPLETED",
    "REQUEST_EXPIRED",
    "REQUEST_FAILED",
    "REQUEST_PENDING",
    "PersonalBinding",
    "ReplacementEvent",
]

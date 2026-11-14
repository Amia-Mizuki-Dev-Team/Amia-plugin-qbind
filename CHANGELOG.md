# Changelog

All notable changes to QBind are documented here.

## [2026-11-14]

### Added
- `qbindverify <QQ号>`：Bot SUPERUSER 把某个 QQ 已声明的个人绑定（`declared`）升为 `verified`（`verification_source=qbind:superuser`），供未启用 SMTP 的部署补齐门禁的第二道个人校验；权限在 matcher 层由 `SUPERUSER` 拦截，`_BINDING_COMMANDS` 豁免优先级 -1 的身份门禁。指令只提升状态，不改动绑定的 QQ 号、不做账号替换，已撤销/解绑中等非 `declared` 状态会被拒绝；成功后同步 GSK 个人映射，群内且当前群已 `verified` 时再尝试成对映射，远端失败只告警并保留本地已验证状态。本验证不等同于本人 QQ 邮箱认证。参数按会话账号（`external_user_id`）优先、绑定 QQ 次之的双路解析：禁止任一路径静默验证另一条记录；canonical 命中一条时回执同时显示「外部账号」与「绑定 QQ」，命中多条时拒绝并列出候选虚拟账号，日志只记录外部账号。
- `qgverify [真实群号]`：Bot SUPERUSER 在群内把本群已声明（`declared`）或待真实群号审核（`pending_verification`）的真实群号推进为 `verified`（`verification_source=qbind:superuser`），供未启用 SMTP 的部署使用，也允许启用 SMTP 的部署跳过邮箱验证码；审计日志的 `group.verified` 事件记录该来源以便追溯。权限在 matcher 层由 `SUPERUSER` 拦截；可选参数只能重复已声明的群号，不一致或不支持的状态会被拒绝且不改写记录；真实群号已被其他群占用时回冲突文案。本验证不等于操作者本人 QQ 邮箱认证。

### Fixed
- `qbindverify` 不再把一切同步失败报成「GSK 失败；可稍后重试」：`BindingConflictError`（GSK 跨 Bot 映射冲突）单独回「需人工对账」，其余异常维持原文案。
- `qbindverify` 把读取到的记录 `version` 传给 `verify_personal(expected_version=...)`；记录在读取与写入之间被 `qbind` 重新声明时拒绝验证，并提示「个人绑定在验证前已被修改」，避免把操作者未看过的新 canonical 一并验证。

## [2026-10-28]

### Changed
- 邮箱认证模式下，群绑定门禁由「仅当前群主」放宽为「群主 / 管理员 / Bot SUPERUSER」；验证码仍只发送到操作者本人已认证的 QQ 邮箱，普通成员仍被拒，其他人不能代填验证码。
- 群绑定相关文案与 README 同步为「操作者本人邮箱」。

## [2026-10-23]

### Added
- Email proof now transfers a canonical QQ held by an older session identity: the conflict answers with a code prompt instead of a dead end, and a successful code moves the binding to the current identity without creating an alias. Declared or unbind-pending owners still conflict, because they never proved ownership.

### Fixed
- Masked addresses render with U+2217 so markdown cannot swallow the asterisks.

## [2026-10-22]

### Added
- Mirror every failure reported by the plugin loggers into `<data>/qbind_log/failures.jsonl`, keeping the newest 100 JSON records. The writer never raises, so a broken or read-only log cannot break a business request.
- `qgunbind <real group id>` previews the bindings that occupy a real group number and `qgunbind confirm <id>` revokes them for group owners/admins, so a stale virtual-group claim can be released and the real group bound again. Email verification proves the operator's mailbox, not that a virtual group really is that group number.

### Changed
- Group business gates now report the specific local blocking state (missing group binding, declared, pending verification, conflict, revoked, or unverified personal identity) instead of one generic GSK synchronization message.
- type=5 synchronization is state-aware: each successful write is recorded in SQLite (`gsk_sync_state`) and identical repeats are skipped, because Gensokyo rejects a re-write of an existing mapping instead of treating it as a no-op.

### Fixed
- Declared group bindings no longer point operators at `qgconfirm`/`qgcode`, which cannot succeed while email verification is disabled.
- Gensokyo's `已存在` (target already mapped) and `不存在` (virtual identity row missing) rejections are distinguished from generic failures: an existing target is accepted as the reached state, with the caveat that Gensokyo echoes the requested value and therefore cannot prove which virtual ID holds it; a missing row gets its own actionable message, and only a possible partial group write is compensated as a conflict.
- Completing a group binding no longer fails when the personal mapping was already written moments earlier.
- `set_group_mapping_client` keeps the group verifier on a client that can perform type=11 lookups.

## [2026-10-21]

### Added
- Emit fixed, identity-free reason codes when personal binding confirmations are rejected for conflicts.

### Fixed
- Allow identical virtual user ID and canonical QQ strings through the normal binding state machine; email-required mode still verifies only after a valid code.
- Prevent conflicting cross-Bot targets from overwriting the unscoped personal type=5 mapping; include locally resolvable pending bindings in conflict and rollback-reference checks while keeping batch eligibility to declared/verified records.
- Check all active canonical owners and report personal mapping sync failures safely without leaking identifiers or raising an unbound-variable error.
- Report personal binding conflicts explicitly instead of showing a generic failed status.
- Keep email-verification aliases fail-closed: after an exact QQ-mail challenge and explicit type=5 success, create a same-scope verified alias for the candidate key only under the current deployment assumption that the candidate key equals the post-map event key. type=5 success does not prove QQ ownership, and this key equality is not an adapter guarantee: the adapter provides neither mapping readback nor event-identity guarantees. Target conflicts, ambiguous recovery, and failed or unknown remote results never fall back to another key.
- Restrict QQ-mail sync retries to a unique verified challenge for the original source key; reject ambiguous histories, revoked targets, conflicts, and unknown outcomes without candidate-key recovery.

# Changelog

All notable changes to QBind are documented here.

## [2026-12-19]

### Added
- 个人绑定两拍化：邮箱模式且无占用时 `qbind <QQ号>` 直接发码，`qbindcode <6位验证码>` 通过即生效；`confirm_bind` 仅保留给占用接管确认与 legacy 声明模式。
- 邮箱证明自动顶替：占用者为 `verified`/`declared`/`unbind_pending` 时，新持有者邮箱验证通过后自动接管——旧行置 `revoked`，顶替链落 `replacement_events` 业务取证表并写 `personal.replaced` 审计（凭据=邮箱挑战，可回查）；政策参数 `QBIND_TAKEOVER_DECLARED` / `QBIND_TAKEOVER_UNBIND_PENDING` 默认开启、可关回旧拒绝语义。管理员不能代顶替：顶替凭据始终是目标 QQ 的邮箱验证码。
- 远端行锚：`personal_bindings`/`group_bindings` 新增 `remote_anchor` 列，升级事务按 `gsk_sync_state` 回填，缺失时 type=11 懒探测校正（非数字身份串不猜、转对账）；type=5 一律按「当前行锚→新值」行迁移语义写入。
- 远端清理原语：客户端新增置零删除（开关 `QBIND_GSK_ZERO_DELETE` 默认开）、type=18 强制解绑（开关 `QBIND_GSK_FORCE_UNBIND` 默认关，待活体确认后端再开）、type=19 快照、type=11 单行探针；被拒/结果未知时诚实降级为「远端待补清 + 对账入口」，不谎报已清除。
- 对账双拍：`批量重同步用户映射 对账` 输出快照 diff 四桶（一致/锚点漂移/远端残留/失踪待探测），`对账 执行` 逐残留行按锚置零并写 `personal.reconciled` 审计；快照不可用时明说降级、不假报结果。
- `qbindaudit <QQ号>`（Bot 管理员）：按 canonical QQ 串查顶替审计链（谁顶替谁、凭据、远端去向）。
- `qbind帮助`：紧凑指令表（≤15 行）；`QBIND_HELP_IMAGE=on` 时优先图片渲染，失败自动回退文本。
- `qgcancel` 代撤：默认（`QBIND_GROUP_CANCEL_DELEGATION=owner_only`）群主/Bot 管理员可撤销本群他人的待确认请求，写 `group.request_superseded` 审计；被代撤者按请求令牌再触达时得到被动感知文案；`operators`/`off` 为政策备选值。
- 失败回执统一内嵌对账/重同步命令入口，消灭「联系管理员」式死胡同；`BindingConflictError` 的 `已存在` 回包收敛为四类 reason_code（幂等重放/已达/他人占用/锚缺失，末类探测校正后单次重试）。

### Changed
- `_finalize_personal_email_binding` 重排为「预检→declare→verify→sync」：冲突路径撤销本次刚写入的 declared 行，收据不再与库态矛盾；同步失败默认保留本地 `verified` + `sync_pending` 可重试（`QBIND_SYNC_FAILURE_KEEPS_VERIFIED`，与 `qbindverify` 路径同一政策）。
- `qgunbind <真实群号>` 的执行步收紧为 Bot 管理员（预览仍对群主/群管理员开放）；本群解绑保持两段确认不变。
- 群权限语义文档化：本群流程发起/确认/取消/验证码开放群主/群管理员/Bot 管理员；跨群释放与 `qgverify`/`qbindverify` 保持 Bot 管理员。术语统一「Bot 管理员」「群管理员」全称。
- 用户可见回执不再直吐 GSK/type=5/type=11/状态枚举/异常文本；技术细节只进日志与 interface 文档。
- 15 个命令注册统一 `block=True`（同消息不再穿透到下游业务 matcher）。
- 批量重同步按 (virtual→real) 远端操作去重：跨 Bot 相同 pair 的同一 type=5 写只执行一次；资格维持 verified-only。
- `GensokyoGroupVerifier` 的 reason 文本改为中文且不再含内部端点编号（qgstatus「原因」展示位可读）。

### Breaking
- 删除 `QBIND_EMAIL_CODE_SECRET` 的硬编码开发密钥回退，且不再复用 SMTP 密码：未配置该键时邮箱服务拒发/拒验验证码（回执固定文案），存量部署必须显式配置。
- 插件 id 失配修复改在调用点：`require("qbind")` → `require("Amia-plugin-qbind")`（mizukisync / economy 两处，随本批跨仓提交）。

### Fixed
- 顶替/解绑/群确认的三类「收据与库态矛盾」缺陷修复：邮箱验证冲突遗留 declared 行（含顶替阻断后续再绑的问题）、群 `verified` 生效后同步失败却回「本地状态更新失败」、客户端把 fake 签名 TypeError 吞成网络错误（现只捕获 `httpx.TransportError`，其余异常上抛）。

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

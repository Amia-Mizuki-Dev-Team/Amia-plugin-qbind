# Changelog

All notable changes to QBind are documented here.

## [2026-12-20] - CI：挂接白皮书规范门禁

### Added

- 从白皮书真源 vendor 门禁脚本 `ci/spec_check.py` 与红线清单 `ci/spec-redlines.txt`（来源路径与更新方式见 `ci/SOURCE.md`）
- `.github/workflows/spec-gate.yml`：每次 push/PR 跑 `python ci/spec_check.py --component README.md --redlines ci/spec-redlines.txt`，红灯即告警

## [2026-12-19 #85 微修轮]

### Fixed
- n-a：非邮箱模式下「已有 declared 同值行」的用户再次 `qbind` 不再收到
  「重新发送即可生效」的假承诺——该分支当场执行 direct-pass 原语
  （declare/verify/同步与 confirm 直通段共用同一实现），库态直接推进为
  `verified`；历史 pending 确认请求存在时一并收口为 `direct_verified`。
- n-b：直通段 declare 后异常现在回滚本次写入（`revert_personal_declaration`，
  reason_code=direct_pass_rollback）；回滚自身失败给诚实回执
  （「本地记录已写入、自动回退失败」+ 对账出口），并把该行标记
  `direct_pass_rollback_failed` 留审计，不再出现「没有改动任何数据」与库态矛盾。
- n-c：`direct_verified` 结果码补 `_request_message` 映射（重放不谎报）；
  takeover_sync_pending/takeover_deferred/sync_pending/C-08 回执统一带对账柄；
  直通段 `complete_confirmation` 弃用返回值清理。

### Tests
- 行为级用例（断库态）：同 QQ declared 二次 qbind 直通生效+三次重同步短路；
  declare 后异常回滚无残留 active 行；回滚失败标记+诚实回执+请求 failed；
  direct_verified 重放映射。244 全绿。

## [2026-12-19 #83+#81 合并批]

### Changed
- 邮箱验证模式改为自动派生（#83 用户裁决）：`QBIND_EMAIL_REQUIRED` 未显式设置时，SMTP host/user/password + 验证码签名密钥四件配齐 → 自动启用邮箱验证；缺任一件 → 自动回退直通。显式 true/false 优先（true+缺配置=发码明确报错，绝不静默直通）。
- 未启用邮箱时 `confirm_bind` 直接升 `verified` 并同步远端（`verification_source=qbind:direct-pass`），回执「已绑定并生效」+下一步；任何环节不索要 `qbindcode`、不因缺 code_secret 报错；远端同步失败按政策③保留本地生效并标 sync_pending。旧「declared+再发 qbindcode」死路语义移除（历史 declared 行仍可由 `qbindverify`/`confirm` 补齐路径处理）。

### Added
- 远端同步类回执附对账柄尾注（#81）：绑定直通生效 / 两拍邮箱认证成功 / 接管完成 / bind 重同步 / qgconfirm verified_synced / qgcode 成功汇总，统一带「对账柄：scope …XXXX，绑定目标 …XXXX」掩码行，双库双 scope 分歧肉眼可辨。
- 回归矩阵 `tests/test_email_autofallback.py`：配置有/无 × 直通/挑战 × env 显式覆盖六用例（含 env=true 缺配置报错不直通、用户面不露 SMTP 键名、对账柄格式）。

## [2026-12-19 收尾批]

- 对账执行拍共锚复查改为锁内逐条重跑 `anchor_shared`（N-5-1：锁前旗标在 await
  序列中会过期，第 2+ 条按窗口内最新状态复查）。
- 群批量撤销的共锚 exclude 只累积实际撤销成功的行（N-5-2：锁外读到、执行时
  被跳过的活跃行不再被误当本轮已撤而放行置零）。
- 对账汇总句审计口径含群行（personal/group .reconciled）；报告中共锚残留
  label 与执行拍同口径（「跳过（共锚）」）。
- 群解绑重放回执去掉「远端映射正在清理」空话：群侧未做即时清理，改诚实
  deferred 口径（本地已撤销；远端映射未清理，请 Bot 管理员对账比对后补清）。

## [2026-12-19 N-1 微修轮]

### Fixed
- N-1 群侧共锚守卫：`anchor_shared` 同时扫个人与群生效行表（type=5 全局表两域共用 real 命名空间），exclude 按 (bot_scope, external_id) 精确配对；`qgunbind` 本群流与按真实群号批量流的远端置零全部接入守卫——共锚时不清零并回「仍与其他生效群共享」回执，批量流单列共锚计数。群侧「本地撤销+远端清理」并入 `_PERSONAL_MAPPING_WRITE_LOCK`，锁契约注释与全部 release_remote 调用点对齐。
- N-1 对账群行收敛：报告新增群残留桶（撤销群行的 real 仍在 type=19 快照 → 可清理/共锚标记），「对账 执行」按 kind 分派清理（群行走 clear_group_mapping）并对共锚残留跳过计数；审计事件 `group.reconciled` 与个人侧同轨。
- N-3 指引去空转：共锚桶与执行拍不再建议「先分锚/先跑对账」（GSK 单行模型下必然空转）——改为「保持守卫，共有人撤销后重跑对账 执行」；批量重同步「台账已记跳过」口径改「未再探远端，需核实跑对账」。
- N-2 死导出清理：删除 `config.env_flag`（零调用方）；`_flag` 注释说实话（mail.py `_env_bool` 为 HEAD 存量，未收敛）。
- N-4 fake 对齐生产：`release_remote` 的 `allow_zero_delete` 缺省由 True 改 False（未声明的替身默认不放行置零），测试 fake 显式声明 True。

### Added
- 回归用例：群共锚解绑拦截（`test_group_unbind_shared_anchor_is_deferred_not_cleared`）、对账群残留+共锚跳过（`test_reconcile_group_residual_clears_and_skips_shared`）。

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

## [2026-12-19 修复轮]

审查合成单（正确性 M-1/M-2/M-3+6 Minor、影响面 Major×2+黄批、完整性 F1-F7、验收红线）逐条处置：

### Fixed
- M-1 顶替幂等早退不再跳过旧行撤销：新行已是 `verified` 同值时，`transfer_verified_personal` 仍逐占用者置 `revoked`、写 `replacement_events` 与 `personal.replaced` 审计（消除「双 active 行 + 回执谎称已撤销」形态）。
- M-2 顶替乐观锁：`execute_takeover` 把预检读到的新行版本透传 `expected_version`（行不存在时期望 0）；qunbind 链的本地撤销、共享锚守卫与远端清理并入 `_PERSONAL_MAPPING_WRITE_LOCK` 同一锁窗口，await 期间不再有接管/换绑插队。
- M-3 共锚半态：`QBIND_GSK_ZERO_DELETE` 默认翻为**关**（与影响面 Major-2 同拆）；置零前经 `anchor_shared` 守卫，其他生效行共享同锚时跳过清理（顶替链记 `deferred:shared_anchor`、解绑链回「共享未清理」诚实文案）；对账报告新增「共锚半态」桶（列出共享锚行组+分锚建议），「对账 执行」对共享残留只跳过不误删。
- 批量重同步回执把「gsk_sync_state 台账匹配」从成功改为单列计数（`台账已记跳过 N 条`）——ledger 匹配不等于远端已核对。
- m-2 政策③关闭时同步失败回执不再谎报「本地验证已通过」，改「本地已记录，远端同步失败待重试」。
- m-4 顶替冲突回退时远端复位失败的独立上报口径：`TakeoverCompensationError` → 回执「接管已中止、本地已回滚，远端可能有残留，请跑对账」，不再复用「本次没有改动任何数据」。
- m-5 `cancel_confirmation` 校验 rowcount：no-op 取消不再伪造 `group.request_superseded` 审计。
- 验收红线：`qgunbind` 格式错误提示中的 9 位示例群号改占位形态 `qgunbind <真实群号>`。

### Changed
- m-1 env 布尔旗标单点收敛：`gensokyo.py` 的 `_env_flag` 删除，两个 transport 开关改经 `config.gsk_zero_delete()/gsk_force_unbind()`（默认关/关）单点声明（SPEC-3.11）。
- m-3 死面清理：`release_remote` 删旧 fake 回退分支（测试替身改为对齐真实客户端接口补 `unbind_mapping`）、`classify_exists` 删未被生产使用的 `sync_state_matches` 参数。
- m-6 锁契约注释与实际调用面对齐（finalize/解绑/对账执行三处均持 `_PERSONAL_MAPPING_WRITE_LOCK`）。
- E：qunbind 回执按清理结果分五档「文案=动作」（已清除/无远端记录/开关未启用/共锚未动/被拒待补清），旧「远端映射正在清理」空话口径删除；`set_membership_observer` 零调用推送 seam 删除（含 `__all__` 导出与全部调用点，关系投影消费方改走服务端内部 API 拉取）。
- F：docs/spec-exceptions.md SPEC-3.3 数字改实测口径（rebind.py 517 行、`_finalize` 136/`qbindcode` 245 行，声明「拆分已完成」的不实表述删除）；C-04/C-13 文案标记补到对应卡片；compatibility.yml 证据清单刷新（新测试文件、type=5 置零/18/19 的默认关与待活体边界）；qbind 组命令块补「17 项红测处置对照」说明。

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

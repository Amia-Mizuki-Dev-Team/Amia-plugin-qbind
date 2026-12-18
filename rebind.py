"""顶替/远端清理/对账编排层（设计 §2.1：命令层→编排层→存储网关/适配层）。

CQS：``plan_takeover`` 是纯查询（无副作用，返回 TakeoverPlan DTO）；
``execute_takeover`` 是命令序列，显式声明每步补偿。锁契约（m-6/N-1 尾）：
``release_remote``/``anchor_shared`` 守卫下的全部置零调用点——finalize 顶替链、
个人 qunbind 链、对账「执行」拍、群 qgunbind 两条链（group.py token 流与
按真实群号批量流）——都在 ``_PERSONAL_MAPPING_WRITE_LOCK``（GSK 写互斥锁）
窗口内执行，远端 await 期间无接管/解绑插队；
``plan_takeover``/``build_reconcile_report`` 为纯读，无此约束。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Sequence

from . import config
from .gensokyo import (
    GensokyoMappingError,
    GensokyoMappingExistsError,
    GensokyoMappingMissingError,
)
from .storage import (
    MAPPING_GROUP,
    MAPPING_PERSONAL,
    PERSONAL_DECLARED,
    PERSONAL_UNBIND_PENDING,
    PERSONAL_VERIFIED,
    QbindStore,
)

logger = logging.getLogger(__name__)

TAKEOVER_NO_TAKERS = "no_takers"
TAKEOVER_ALLOWED = "takeover_allowed"
TAKEOVER_BLOCKED = "takeover_blocked"

RELEASE_CLEANED = "cleaned"
RELEASE_REFUSED = "refused"
RELEASE_UNKNOWN = "unknown"
RELEASE_DISABLED = "disabled"

# ExistsError 判别（设计 §3.5 四类 reason_code）。
EXISTS_REPLAY_RECLAIMED = "replay_reclaimed"
EXISTS_ALREADY_SYNCED = "already_synced"
EXISTS_TARGET_HELD = "target_held_by_other"
EXISTS_ANCHOR_MISSING = "anchor_missing"


class TakeoverCompensationError(RuntimeError):
    """m-4：transfer 冲突回退时远端复位也失败——本地已回滚但远端被部分清理。

    回执必须给「跑对账」入口，禁止再用「本次没有改动任何数据」口径。
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class TakerRow:
    """占用者的最小投影（DTO，命令层不再 SELECT）。"""

    external_user_id: str
    binding_status: str
    remote_anchor: Optional[str]


@dataclass(frozen=True)
class TakeoverPlan:
    kind: str
    blocked_reason: Optional[str] = None
    takers: tuple[TakerRow, ...] = ()


@dataclass(frozen=True)
class TakeoverResult:
    """kind: transferred / sync_pending / remote_refused / reconciliation_required"""

    kind: str
    binding: Any = None
    reason_code: Optional[str] = None


def plan_takeover(
    store: QbindStore,
    *,
    bot_scope: str,
    user_id: str,
    candidate: str,
    email_required: bool,
    allow_declared: Optional[bool] = None,
    allow_unbind_pending: Optional[bool] = None,
) -> TakeoverPlan:
    """裁决候选 QQ 的占用者能否被邮箱证明顶替（纯查询）。"""

    owners = [
        row
        for row in store.list_active_personal_by_canonical(bot_scope, candidate)
        if row.external_user_id != user_id
    ]
    if not owners:
        return TakeoverPlan(TAKEOVER_NO_TAKERS)
    if not email_required:
        # legacy 声明模式没有所有权凭据，接管一律拒绝（保持 HEAD 语义）。
        return TakeoverPlan(TAKEOVER_BLOCKED, "legacy_declaration_mode")
    take_declared = (
        config.takeover_declared() if allow_declared is None else allow_declared
    )
    take_pending = (
        config.takeover_unbind_pending()
        if allow_unbind_pending is None
        else allow_unbind_pending
    )
    for owner in owners:
        if owner.binding_status == PERSONAL_DECLARED and not take_declared:
            return TakeoverPlan(TAKEOVER_BLOCKED, "declared_holder")
        if owner.binding_status == PERSONAL_UNBIND_PENDING and not take_pending:
            return TakeoverPlan(TAKEOVER_BLOCKED, "unbind_pending_holder")
    takers = tuple(
        TakerRow(owner.external_user_id, owner.binding_status, owner.remote_anchor)
        for owner in owners
    )
    return TakeoverPlan(TAKEOVER_ALLOWED, None, takers)


async def release_remote(
    client: Any,
    *,
    anchor: Optional[str],
    kind: str = MAPPING_PERSONAL,
) -> str:
    """按当前行锚把远端 type=5 行置零。返回四态（设计 §3.4 + M-3 守卫）。

    RELEASE_DISABLED：置零开关未开（GSK 服务端版本确认前的保守默认）；
    共锚守卫（anchor_shared）由调用方先行判断，这里不发请求。
    """

    if anchor is None:
        return RELEASE_REFUSED
    # N-4：缺省与生产默认一致（False）——未显式声明开关的替身不得默认放行置零。
    if not getattr(client, "allow_zero_delete", False):
        logger.warning("reason_code=remote_release_disabled kind=%s", kind)
        return RELEASE_DISABLED
    method_name = (
        "clear_group_mapping" if kind == MAPPING_GROUP else "unbind_mapping"
    )
    method = getattr(client, method_name, None)
    if not callable(method):
        logger.warning("reason_code=remote_release_unsupported")
        return RELEASE_REFUSED
    try:
        await method(anchor)
    except GensokyoMappingMissingError:
        # 行已不在 = 目标态已达（12 号黑板 Q4 对账语义）。
        return RELEASE_CLEANED
    except GensokyoMappingExistsError:
        return RELEASE_REFUSED
    except GensokyoMappingError as error:
        return RELEASE_UNKNOWN if error.retryable else RELEASE_REFUSED
    return RELEASE_CLEANED


def anchor_shared(
    store: QbindStore,
    *,
    anchor: Optional[str],
    exclude: Sequence[tuple[str, str]] = (),
) -> bool:
    """M-3/N-1：该锚是否仍被其他生效行共享（个人与群表一起扫）。

    历史上 ExistsError 同值回显可被吸收，多个身份行可能共享同一远端锚；
    单方置零会静默清掉共有人映射（type=5 无 Bot scope，跨 scope 也算）。
    type=5 全局表个人/群共用一个 real 命名空间，故两张生效行表都要扫；
    exclude 按 (bot_scope, external_id) 精确配对，避免不同 Bot 下同名
    virtual 被误当成同一行。
    """

    if not anchor:
        return False
    target = str(anchor)
    excluded = {(str(scope), str(external)) for scope, external in exclude}
    for record in store.list_locally_resolvable_personal_bindings():
        if (record.bot_scope, record.external_user_id) in excluded:
            continue
        if record.remote_anchor == target or (record.canonical_user_id or "") == target:
            return True
    for record in store.list_locally_resolvable_group_bindings():
        if (record.bot_scope, record.virtual_group_id) in excluded:
            continue
        if record.remote_anchor == target or (record.real_group_id or "") == target:
            return True
    return False


def classify_exists(
    error: GensokyoMappingError,
    want_value: str,
    *,
    reclaimed_this_round: bool = False,
) -> str:
    """把 ExistsError/MissingError 收敛成四类 reason_code（设计 §3.5）。"""

    if isinstance(error, GensokyoMappingMissingError):
        return EXISTS_ANCHOR_MISSING
    if not isinstance(error, GensokyoMappingExistsError):
        raise TypeError("classify_exists only accepts mapping errors")
    if error.remote_value is None or str(error.remote_value) != str(want_value):
        return EXISTS_TARGET_HELD
    if reclaimed_this_round:
        return EXISTS_REPLAY_RECLAIMED
    # 同值回显但没有本轮接管佐证：保持现状「目标态已达」的吸收语义（日志留痕）。
    return EXISTS_ALREADY_SYNCED


def normalize_snapshot(payload: Any) -> list[dict[str, Any]]:
    """type=19 回包归一：Go 空库 null / Rust [] / 裸 list 都归一为条目列表。"""

    if payload is None:
        return []
    if isinstance(payload, dict):
        payload = payload.get("mappings")
        if payload is None:
            return []
    if not isinstance(payload, list):
        raise GensokyoMappingError(
            "Gensokyo type=19 snapshot is not a list", retryable=False
        )
    return [entry for entry in payload if isinstance(entry, dict)]


async def execute_takeover(
    store: QbindStore,
    client: Any,
    *,
    bot_scope: str,
    new_external_user_id: str,
    canonical_user_id: str,
    email_challenge_id: str,
    operation_id: str,
    takers: Sequence[TakerRow],
    sync_write: Callable[[], Awaitable[None]],
    verification_source: str = "qbind:qq_email",
    expected_version: Optional[int] = None,
) -> TakeoverResult:
    """顶替命令序列（设计 §3.2 失败矩阵）：清远端→本地原子转移→同步新行。

    1) 逐占用者按行锚置零；服务端明确拒绝/结果未知 → 复位已清理行并整体放弃
       （旧行保持，验证码仍有效，回执 C-07）。置零开关未开或锚被其他生效行
       共享（M-3）时不动远端，记 deferred:* 继续——本地接管照常，远端残骸由
       「批量重同步用户映射 对账」收敛。
    2) transfer_verified_personal 单事务（M-2：带 expected_version 乐观锁）；
       冲突 → 复位已清理旧行；复位也失败 → TakeoverCompensationError（m-4）。
    3) sync_write 由调用方提供（type=5 迁移 + 记锚）；失败不回滚本地，
       新行标 sync_pending（政策③）。
    """

    actions: list[tuple[str, str]] = []
    released_anchors: list[str] = []
    taker_ids = tuple(taker.external_user_id for taker in takers)
    for taker in takers:
        if taker.binding_status == PERSONAL_DECLARED:
            # declared 从未写远端（现行政策），无需清理。
            actions.append((taker.external_user_id, "none"))
            continue
        anchor = taker.remote_anchor
        if anchor is None:
            state = store.get_gsk_sync(
                bot_scope, taker.external_user_id, MAPPING_PERSONAL
            )
            if state is not None and state.canonical_id:
                anchor = state.canonical_id
        if anchor is None:
            # 首跑懒探测（§3.3）：type=11 命中数字值即行锚；非数字缺行不猜。
            probe = getattr(client, "probe_row", None)
            if callable(probe):
                try:
                    found = await probe(taker.external_user_id)
                except GensokyoMappingError:
                    found = None
                if found is not None and str(found).isdigit():
                    anchor = str(found)
        if anchor is None:
            # 无锚又探测不出：只有 type=18 开关确认开启才按身份整族清除，否则不猜。
            force = getattr(client, "force_unbind", None)
            if callable(force) and getattr(client, "allow_force_unbind", False):
                try:
                    await force(taker.external_user_id)
                    actions.append((taker.external_user_id, "cleared"))
                    continue
                except GensokyoMappingError:
                    actions.append((taker.external_user_id, "deferred:force_failed"))
                    continue
            actions.append((taker.external_user_id, "deferred:anchor_unknown"))
            continue
        if anchor_shared(
            store,
            anchor=anchor,
            exclude=tuple(((bot_scope, tid) for tid in (*taker_ids, new_external_user_id))),
        ):
            # M-3：锚被本轮之外的其他生效行共享——置零会静默清除共有人映射。
            actions.append((taker.external_user_id, "deferred:shared_anchor"))
            continue
        outcome = await release_remote(client, anchor=anchor)
        if outcome in (RELEASE_REFUSED, RELEASE_UNKNOWN):
            await _restore_released(client, released_anchors, canonical_user_id)
            return TakeoverResult(
                "remote_refused", None, "gsk_release_" + outcome.lower()
            )
        action = "deferred:zero_disabled" if outcome == RELEASE_DISABLED else "cleared"
        if action == "cleared":
            released_anchors.append(taker.external_user_id)
        actions.append((taker.external_user_id, action))

    try:
        binding = store.transfer_verified_personal(
            bot_scope=bot_scope,
            new_external_user_id=new_external_user_id,
            old_holders=tuple(actions),
            canonical_user_id=canonical_user_id,
            email_challenge_id=email_challenge_id,
            actor_user_id=new_external_user_id,
            verification_source=verification_source,
            operation_id=operation_id,
            expected_version=expected_version,
        )
    except Exception as error:
        restore_failed = await _restore_released(
            client, released_anchors, canonical_user_id
        )
        logger.warning(
            "reason_code=takeover_transfer_conflict detail=%s",
            " ".join(str(error).split())[:120],
        )
        if restore_failed:
            # m-4：本地已回滚但远端复位失败——上报专门异常，走「跑对账」回执。
            raise TakeoverCompensationError("takeover_restore_failed") from error
        raise error

    try:
        await sync_write()
    except Exception as error:
        store.mark_remote_sync_error(
            bot_scope=bot_scope,
            external_id=new_external_user_id,
            mapping_kind=MAPPING_PERSONAL,
            reason_code="sync_pending",
            operation_id=operation_id,
        )
        logger.warning(
            "reason_code=takeover_sync_pending detail=%s",
            " ".join(str(error).split())[:120],
        )
        return TakeoverResult("sync_pending", binding, "sync_pending")
    deferred = any(a.startswith("deferred:") for _, a in actions)
    if deferred:
        # 远端清理被推迟（开关未开/共锚/无锚）：本地转移成立，回执需补对账尾句。
        return TakeoverResult("transferred", binding, "remote_deferred")
    return TakeoverResult("transferred", binding)


async def _restore_released(
    client: Any, released_external_ids: Sequence[str], canonical: str
) -> bool:
    """批量复位已置零旧行；返回是否有复位失败（m-4 上报依据）。"""

    failed = False
    for old_id in released_external_ids:
        if not await _try_restore(client, old_id, canonical):
            failed = True
    return failed


async def _try_restore(client: Any, old_external_id: str, canonical: str) -> bool:
    """补偿尝试：type=5(old_virtual→canonical) 复位旧行；失败留日志并回报。"""

    try:
        await client.set_personal_mapping(old_external_id, canonical)
        return True
    except Exception:
        logger.exception(
            "reason_code=takeover_compensation_failed old=%s",
            old_external_id,
        )
        return False


def build_reconcile_report(
    store: QbindStore,
    snapshot_entries: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """本地行锚 × type=19 快照 diff，四桶（设计 §3.4 对账主通道）。"""

    by_real: dict[str, dict[str, Any]] = {}
    by_virtual: dict[str, dict[str, Any]] = {}
    for entry in snapshot_entries:
        real = str(entry.get("real_id") or "").strip()
        virtual = str(entry.get("virtual_id") or "").strip()
        if real:
            by_real[real] = entry
        if virtual:
            by_virtual[virtual] = entry
    buckets: dict[str, list[str]] = {
        "drift": [],
        "residual": [],
        "missing": [],
        # M-3 修复通道：共享同一锚的多条生效行（半态），列出供人工修复。
        "shared_anchor": [],
    }
    consistent = 0
    # 共锚半态（个人+群，N-1）：同一锚对应多条生效行。GSK 单行模型下这是
    # 同值回显吸收后的既成事实——修复口径是「人工确认+顶替收敛」，不是分锚。
    anchor_owners: dict[tuple[str, str], list[str]] = {}
    for record in store.list_locally_resolvable_personal_bindings():
        if not record.canonical_user_id:
            continue
        key = (MAPPING_PERSONAL, record.remote_anchor or record.canonical_user_id)
        anchor_owners.setdefault(key, []).append(record.external_user_id)
    for record in store.list_locally_resolvable_group_bindings():
        if not record.real_group_id:
            continue
        key = (MAPPING_GROUP, record.remote_anchor or record.real_group_id)
        anchor_owners.setdefault(key, []).append(record.virtual_group_id)
    for (owner_kind, anchor), owners in anchor_owners.items():
        if len(owners) > 1:
            label = "群行" if owner_kind == MAPPING_GROUP else "个人行"
            buckets["shared_anchor"].append(
                f"{label}锚 …{anchor[-4:]} 被 {len(owners)} 条生效行共享："
                + "、".join(owners[:4])
                + "（服务端单行模型的既成事实：保持守卫，先不要尝试分锚；"
                "和共有人确认后由其本人走顶替/解绑，或等共有人撤销后再执行『批量重同步用户映射 对账 执行』补清）"
            )
    for record in store.list_active_personal_bindings():
        if record.binding_status != PERSONAL_VERIFIED or not record.canonical_user_id:
            continue
        anchor = record.remote_anchor or record.canonical_user_id
        entry = by_real.get(anchor)
        if entry is not None:
            consistent += 1
            continue
        virtual_entry = by_virtual.get(record.external_user_id)
        if virtual_entry is not None:
            current = str(virtual_entry.get("real_id") or "")
            if current != record.canonical_user_id:
                buckets["drift"].append(
                    f"虚拟 {record.external_user_id}：本地锚 {anchor}，"
                    f"远端实际 {current}（建议修正映射）"
                )
            else:
                # 远端行仍锚在 virtual（未迁移或已被普通流量重建），补记即可。
                buckets["drift"].append(
                    f"虚拟 {record.external_user_id}：远端行仍锚 {anchor}，"
                    "本地未记录行锚（建议回填）"
                )
            continue
        real_entry = by_real.get(record.canonical_user_id or "")
        if real_entry is None:
            buckets["missing"].append(
                f"虚拟 {record.external_user_id} → QQ …{record.canonical_user_id[-4:] if record.canonical_user_id else ''}："
                "快照查无（待探测/可能从未同步）"
            )
        else:
            consistent += 1
    for record in store.list_locally_resolvable_group_bindings():
        if record.binding_status != "verified" or not record.real_group_id:
            continue
        anchor = record.remote_anchor or record.real_group_id
        if anchor in by_real:
            consistent += 1
        elif record.virtual_group_id not in by_virtual:
            buckets["missing"].append(
                f"虚拟群 {record.virtual_group_id} → 群 …{record.real_group_id[-4:]}：快照查无"
            )
    # 残留：本地已 revoked 的行，其 canonical 在快照中仍有远端行（顶替/解绑残骸）。
    revoked_targets = {
        (record.canonical_user_id, record.external_user_id, record.bot_scope)
        for record in store.list_revoked_personal_bindings()
        if record.canonical_user_id
    }
    for revoked_canonical, revoked_external, revoked_scope in sorted(revoked_targets):
        entry = by_real.get(revoked_canonical)
        if entry is None:
            continue
        # M-3：执行拍清残留前过共享锚守卫——重新绑回场景 shared=True，
        # 预览 label 与执行行为同口径（N-5 label 修正）。
        shared = anchor_shared(store, anchor=revoked_canonical)
        buckets["residual"].append(
            {
                "anchor": revoked_canonical,
                "bot_scope": revoked_scope,
                "external_user_id": revoked_external,
                "kind": MAPPING_PERSONAL,
                "shared": shared,
                "label": (
                    f"本地已撤销（虚拟 {revoked_external}）→ 远端行仍在：跳过（共锚）"
                    if shared
                    else f"本地已撤销（虚拟 {revoked_external}）→ 远端行仍在：可清理"
                ),
            }
        )
    # 群侧收敛通道（N-1）：撤销群行的 real 仍在快照 → 群残留；共锚守卫同上。
    revoked_groups = {
        (record.real_group_id, record.virtual_group_id, record.bot_scope)
        for record in store.list_revoked_group_bindings()
        if record.real_group_id
    }
    for revoked_real, revoked_virtual, revoked_scope in sorted(revoked_groups):
        if revoked_real not in by_real:
            continue
        shared = anchor_shared(store, anchor=revoked_real)
        buckets["residual"].append(
            {
                "anchor": revoked_real,
                "bot_scope": revoked_scope,
                "external_user_id": revoked_virtual,
                "kind": MAPPING_GROUP,
                "shared": shared,
                "label": (
                    f"群已撤销（虚拟群 {revoked_virtual}）→ 远端群行仍在：跳过（共锚）"
                    if shared
                    else f"群已撤销（虚拟群 {revoked_virtual}）→ 远端群行仍在：可清理"
                ),
            }
        )
    return {
        "consistent": consistent,
        "drift": buckets["drift"],
        "residual": buckets["residual"],
        "missing": buckets["missing"],
        "shared_anchor": buckets["shared_anchor"],
        "snapshot_total": len(snapshot_entries),
    }


__all__ = [
    "EXISTS_ALREADY_SYNCED",
    "EXISTS_ANCHOR_MISSING",
    "EXISTS_REPLAY_RECLAIMED",
    "EXISTS_TARGET_HELD",
    "RELEASE_CLEANED",
    "RELEASE_DISABLED",
    "RELEASE_REFUSED",
    "RELEASE_UNKNOWN",
    "TAKEOVER_ALLOWED",
    "TAKEOVER_BLOCKED",
    "TAKEOVER_NO_TAKERS",
    "TakeoverCompensationError",
    "TakeoverPlan",
    "TakeoverResult",
    "TakerRow",
    "anchor_shared",
    "build_reconcile_report",
    "classify_exists",
    "execute_takeover",
    "normalize_snapshot",
    "plan_takeover",
    "release_remote",
]

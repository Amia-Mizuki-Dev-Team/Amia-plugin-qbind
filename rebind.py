"""顶替/远端清理/对账编排层（设计 §2.1：命令层→编排层→存储网关/适配层）。

CQS：``plan_takeover`` 是纯查询（无副作用，返回 TakeoverPlan DTO）；
``execute_takeover`` 是命令序列，显式声明每步补偿。所有函数必须在
``_PERSONAL_MAPPING_WRITE_LOCK``（__init__.py）内调用，本模块不自持锁。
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

# ExistsError 判别（设计 §3.5 四类 reason_code）。
EXISTS_REPLAY_RECLAIMED = "replay_reclaimed"
EXISTS_ALREADY_SYNCED = "already_synced"
EXISTS_TARGET_HELD = "target_held_by_other"
EXISTS_ANCHOR_MISSING = "anchor_missing"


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
    """按当前行锚把远端 type=5 行置零。返回三态（设计 §3.4）。"""

    if anchor is None:
        return RELEASE_REFUSED
    method_name = (
        "clear_group_mapping" if kind == MAPPING_GROUP else "unbind_mapping"
    )
    method = getattr(client, method_name, None)
    if not callable(method):
        # 老 fake/旧客户端：个人侧用 clear_personal_mapping 等价置零。
        method = getattr(client, "clear_personal_mapping", None)
        if not callable(method) or kind == MAPPING_GROUP:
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


def classify_exists(
    error: GensokyoMappingError,
    want_value: str,
    *,
    reclaimed_this_round: bool = False,
    sync_state_matches: bool = False,
) -> str:
    """把 ExistsError/MissingError 收敛成四类 reason_code（设计 §3.5）。"""

    if isinstance(error, GensokyoMappingMissingError):
        return EXISTS_ANCHOR_MISSING
    if not isinstance(error, GensokyoMappingExistsError):
        raise TypeError("classify_exists only accepts mapping errors")
    if error.remote_value is None or str(error.remote_value) != str(want_value):
        return EXISTS_TARGET_HELD
    if sync_state_matches:
        return EXISTS_ALREADY_SYNCED
    if reclaimed_this_round:
        return EXISTS_REPLAY_RECLAIMED
    # 同值回显但没有本地佐证：保持现状「目标态已达」的吸收语义（日志留痕）。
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
) -> TakeoverResult:
    """顶替命令序列（设计 §3.2 失败矩阵）：清远端→本地原子转移→同步新行。

    1) 逐占用者按行锚置零；任一拒绝/未知 → 整体放弃（旧行保持，验证码仍有效）。
    2) transfer_verified_personal 单事务；冲突 → 尝试复位已清理的旧行，
       失败按「需人工对账」上报。
    3) sync_write 由调用方提供（type=5 迁移 + 记锚）；失败不回滚本地，
       新行标 sync_pending（政策③）。
    """

    actions: list[tuple[str, str]] = []
    released_anchors: list[str] = []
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
                except GensokyoMappingError:
                    actions.append((taker.external_user_id, "residual:force_refused"))
            else:
                actions.append((taker.external_user_id, "residual:anchor_unknown"))
            continue
        outcome = await release_remote(client, anchor=anchor)
        if outcome == RELEASE_REFUSED:
            for old_id in released_anchors:
                await _try_restore(client, old_id, canonical_user_id)
            return TakeoverResult("remote_refused", None, "gsk_release_refused")
        action = "cleared" if outcome == RELEASE_CLEANED else "residual:unknown"
        if action == "cleared":
            released_anchors.append(taker.external_user_id)
        actions.append((taker.external_user_id, action))
    if any(a.startswith("residual:") for _, a in actions):
        # 无法安全清理旧行时中止顶替：远端残留交给对账，不做半吊子接管。
        return TakeoverResult("remote_refused", None, "gsk_release_incomplete")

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
        )
    except Exception as error:
        for old_id in released_anchors:
            await _try_restore(client, old_id, canonical_user_id)
        logger.warning(
            "reason_code=takeover_transfer_conflict detail=%s",
            " ".join(str(error).split())[:120],
        )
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
    return TakeoverResult("transferred", binding)


async def _try_restore(client: Any, old_external_id: str, canonical: str) -> None:
    """补偿尝试：type=5(old_virtual→canonical) 复位旧行；失败只留日志。"""

    try:
        await client.set_personal_mapping(old_external_id, canonical)
    except Exception:
        logger.exception(
            "reason_code=takeover_compensation_failed old=%s",
            old_external_id,
        )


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
    }
    consistent = 0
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
    active_canon = {
        record.canonical_user_id
        for record in store.list_active_personal_bindings()
        if record.canonical_user_id
    }
    revoked_targets = {
        (record.canonical_user_id, record.external_user_id, record.bot_scope)
        for record in store.list_revoked_personal_bindings()
        if record.canonical_user_id
    }
    for revoked_canonical, revoked_external, revoked_scope in sorted(revoked_targets):
        entry = by_real.get(revoked_canonical)
        if entry is None:
            continue
        if revoked_canonical in active_canon:
            # 同一 QQ 又有了生效绑定（如重新绑回），不算残留。
            continue
        buckets["residual"].append(
            {
                "anchor": revoked_canonical,
                "bot_scope": revoked_scope,
                "external_user_id": revoked_external,
                "label": f"本地已撤销（虚拟 {revoked_external}）→ 远端行仍在：可清理",
            }
        )
    return {
        "consistent": consistent,
        "drift": buckets["drift"],
        "residual": buckets["residual"],
        "missing": buckets["missing"],
        "snapshot_total": len(snapshot_entries),
    }


__all__ = [
    "EXISTS_ALREADY_SYNCED",
    "EXISTS_ANCHOR_MISSING",
    "EXISTS_REPLAY_RECLAIMED",
    "EXISTS_TARGET_HELD",
    "RELEASE_CLEANED",
    "RELEASE_REFUSED",
    "RELEASE_UNKNOWN",
    "TAKEOVER_ALLOWED",
    "TAKEOVER_BLOCKED",
    "TAKEOVER_NO_TAKERS",
    "TakeoverPlan",
    "TakeoverResult",
    "TakerRow",
    "build_reconcile_report",
    "classify_exists",
    "execute_takeover",
    "normalize_snapshot",
    "plan_takeover",
    "release_remote",
]

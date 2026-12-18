"""Phase 2 政策参数单点声明（SPEC-3.11）。

每个参数都是「安全权衡」而非样式开关，默认值即用户裁决结果（plans/01）；
读取走环境变量，风格与本仓 mail.py `_setting` 一致，缺配置即取默认。
"""

from __future__ import annotations

import os


def env_flag(name: str, default: bool) -> bool:
    """布尔环境旗标单点实现（m-1：gensokyo/mail 不再各自复制）。"""

    return _flag(name, default)


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _choice(name: str, default: str, allowed: set[str]) -> str:
    raw = (os.getenv(name) or "").strip().lower()
    return raw if raw in allowed else default


def takeover_declared() -> bool:
    """QQB-政策④：declared 占用者可被邮箱证明顶替。

    declared 从未证明所有权，新持有者通过邮箱验证即覆盖它；关闭则回到
    「占用方未完成验证不可接管」的旧拒绝语义。
    """

    return _flag("QBIND_TAKEOVER_DECLARED", True)


def takeover_unbind_pending() -> bool:
    """QQB-政策⑤：unbind_pending 占用者可被顶替（对方本就想解绑）。"""

    return _flag("QBIND_TAKEOVER_UNBIND_PENDING", True)


def batch_resync_eligibility() -> str:
    """批量重同步的本地行资格：verified（默认，仅已验证行写远端）或
    verified_plus_declared（恢复 2026-10-21 前旧政策）。"""

    return _choice(
        "QBIND_BATCH_RESYNC_ELIGIBILITY", "verified", {"verified", "verified_plus_declared"}
    )


def sync_failure_keeps_verified() -> bool:
    """QQB-政策③：远端映射同步失败时本地保留 verified + 可重试标记。

    关闭则回退「同步失败回滚为 declared」旧语义（email 路径与 qbindverify
    路径曾经互相矛盾的根源）。
    """

    return _flag("QBIND_SYNC_FAILURE_KEEPS_VERIFIED", True)


def group_cancel_delegation() -> str:
    """qgcancel 代撤范围：owner_only（默认，群主/SUPERUSER 可代撤本群他人
    pending 请求）、operators（管理员也可）、off（保持只能撤自己）。"""

    return _choice(
        "QBIND_GROUP_CANCEL_DELEGATION",
        "owner_only",
        {"owner_only", "operators", "off"},
    )


def help_image_enabled() -> bool:
    """qbind帮助 优先走 htmlrender 图片渲染；渲染失败自动回退紧凑文本。"""

    return _flag("QBIND_HELP_IMAGE", False)


def gsk_zero_delete() -> bool:
    """transport 开关：type=5 newRowValue=0 整行删除。

    默认 **关**（M-3/影响面 Major-2）：GSK 部署版本未活体确认前，老版 Go
    可能把 0 当合法值写出孤儿行；经「单行置零实机验证通过」后再开。
    开启后 qunbind/顶替/对账执行的远端清理才会真正发置零请求。
    """

    return _flag("QBIND_GSK_ZERO_DELETE", False)


def gsk_force_unbind() -> bool:
    """transport 开关：type=18 按身份整族清除。默认关——破坏面大于置零，
    需确认部署为现行 Rust 后端（12 号黑板 Gaps 1）后手工开启。"""

    return _flag("QBIND_GSK_FORCE_UNBIND", False)


__all__ = [
    "batch_resync_eligibility",
    "env_flag",
    "gsk_force_unbind",
    "gsk_zero_delete",
    "group_cancel_delegation",
    "help_image_enabled",
    "sync_failure_keeps_verified",
    "takeover_declared",
    "takeover_unbind_pending",
]

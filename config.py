"""Phase 2 政策参数单点声明（SPEC-3.11）。

每个参数都是「安全权衡」而非样式开关，默认值即用户裁决结果（plans/01）；
读取走环境变量，风格与本仓 mail.py `_setting` 一致，缺配置即取默认。
"""

from __future__ import annotations

import os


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


__all__ = [
    "batch_resync_eligibility",
    "group_cancel_delegation",
    "help_image_enabled",
    "sync_failure_keeps_verified",
    "takeover_declared",
    "takeover_unbind_pending",
]

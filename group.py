"""QGroupBind models, resolvers and commands.

QGroupBind follows the same normal-use contract as personal QBind. A group
operator (群主/群管理员/Bot 管理员) can submit the real group number for the
current group. QGroupBind stores that relation in its own Bot-scoped database,
which is the source used by the backend and the binding gate. Group business
features require BOTH the operator's personal binding and the group binding to
be ``verified`` and their remote mappings paired-synced; ``declared`` rows are
never exposed as identities, in any mode (政策①双 verified 强制).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from nonebot import get_driver, on_command
from nonebot.adapters import Message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.params import CommandArg
from nonebot.permission import SUPERUSER

from .failure_log import install_failure_handler
from .gensokyo import GensokyoMappingClient, GensokyoMappingError
from . import rebind
from .mail import MailConfigurationError, MailDeliveryError, code_digest
from .storage import (
    BindingConflictError,
    ConfirmationRequest,
    GROUP_CONFLICT,
    GROUP_DECLARED,
    GROUP_PENDING_VERIFICATION,
    GROUP_REVOKED,
    GROUP_VERIFIED,
    GroupBinding,
    MAPPING_GROUP,
    QbindStorageError,
    REQUEST_CANCELED,
    REQUEST_BACKEND_UNKNOWN,
    REQUEST_EXPIRED,
    REQUEST_FAILED,
    REQUEST_PENDING,
)


logger = logging.getLogger(__name__)

# Mirror every ERROR to data/qbind_log so failures survive without a terminal.
install_failure_handler(logger)

_GROUP_ID_RE = re.compile(r"^[1-9]\d{4,11}$")
_REQUEST_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
_GROUP_REQUEST_TTL = 300.0

# N-1 群版「文案=动作」回执：共锚守卫拦截时的口径。
C_GROUP_UNBOUND_SHARED = (
    "远端群行还和其他生效群共用同一个锚，为防误删共有人映射，这次没有清理；"
    "共有人撤销后，请 Bot 管理员执行：批量重同步用户映射 对账 执行 补清"
)


@dataclass(frozen=True)
class GroupIdentityResolution:
    """Return the usable real-group mapping plus its review status.

    ``canonical_group_id`` is populated only for a locally verified mapping.
    Group business operations additionally require the same-Bot verified user
    record and an explicit successful GSK pair synchronization.
    """

    bot_scope: str
    external_group_id: str
    canonical_group_id: Optional[str]
    verification_status: str
    reason: Optional[str] = None

    @property
    def verified(self) -> bool:
        return (
            self.verification_status == GROUP_VERIFIED
            and self.canonical_group_id is not None
        )


@dataclass(frozen=True)
class GroupVerificationContext:
    bot_scope: str
    virtual_group_id: str
    requested_real_group_id: str
    requested_by_user_id: str
    event: Any


@dataclass(frozen=True)
class GroupVerificationResult:
    status: str
    source: str
    reason: Optional[str] = None


class GroupVerificationAdapter(Protocol):
    async def verify(
        self, context: GroupVerificationContext, bot: Bot
    ) -> GroupVerificationResult:
        """Return verified, pending, conflict or rejected."""


class _UnavailableGroupVerifier:
    async def verify(
        self, context: GroupVerificationContext, bot: Bot
    ) -> GroupVerificationResult:
        return GroupVerificationResult(
            status="pending",
            source="verification_unavailable",
            reason=(
                "当前 Gensokyo/适配器没有提供真实群号归属证明；"
                "手填群号和群内确认不足以完成验证"
            ),
        )


class GensokyoGroupVerifier:
    """Use type=11 only to reject inconsistent mappings, never to verify."""

    def __init__(self, client: Optional[GensokyoMappingClient] = None):
        self.client = client or GensokyoMappingClient()

    async def declare(
        self, context: GroupVerificationContext, bot: Bot
    ) -> GroupVerificationResult:
        """Save a local declaration without changing Gensokyo's ID map."""

        return GroupVerificationResult(
            status="declared",
            source="qgroupbind:declared",
        )

    async def verify(
        self, context: GroupVerificationContext, bot: Bot
    ) -> GroupVerificationResult:
        from . import get_verified_qq

        verified_user_id = get_verified_qq(
            context.requested_by_user_id, context.bot_scope
        )
        try:
            resolved = await self.client.resolve_group_user(
                context.virtual_group_id, context.requested_by_user_id
            )
        except GensokyoMappingError:
            logger.exception("group verification lookup failed")
            # 细节只进日志；reason 会流到 qgstatus 的「原因」展示位。
            return GroupVerificationResult(
                status="pending",
                source="gensokyo:type11:consistency_only",
                reason="远端映射核对暂不可用，请稍后重试或联系 Bot 管理员",
            )
        if resolved.real_group_id != context.requested_real_group_id:
            return GroupVerificationResult(
                status="rejected",
                source="gensokyo:type11:consistency_only",
                reason="远端映射核对返回的真实群号与申请不一致",
            )
        if verified_user_id and resolved.real_user_id != verified_user_id:
            return GroupVerificationResult(
                status="rejected",
                source="gensokyo:type11:consistency_only",
                reason="远端映射核对返回的真实用户与已有绑定不一致",
            )
        return GroupVerificationResult(
            status="pending",
            source="gensokyo:type11:consistency_only",
            reason="远端核对只是一致性检查，不能单独证明群号归属；仍需邮箱验证或可信审核",
        )


_group_mapping_client: Any = GensokyoMappingClient()
_group_verifier: GroupVerificationAdapter = GensokyoGroupVerifier(
    _group_mapping_client
)


def set_group_verifier(verifier: GroupVerificationAdapter) -> None:
    """Register an application-owned, trusted group verification adapter."""

    global _group_verifier
    if not hasattr(verifier, "verify"):
        raise TypeError("group verifier must provide an async verify() method")
    _group_verifier = verifier


def get_group_verifier() -> GroupVerificationAdapter:
    return _group_verifier


def set_group_mapping_client(client: Any) -> None:
    """Replace the client used for verified group type=5 mapping writes."""

    if not callable(getattr(client, "set_group_mapping", None)) or not callable(
        getattr(client, "clear_group_mapping", None)
    ):
        raise TypeError(
            "group mapping client must provide set_group_mapping/clear_group_mapping"
        )
    global _group_mapping_client
    _group_mapping_client = client
    # Only a client that can read type=11 may serve the verifier; a write-only
    # fake would otherwise break the verifier with an AttributeError mid-qgconfirm.
    if isinstance(_group_verifier, GensokyoGroupVerifier) and callable(
        getattr(client, "resolve_group_user", None)
    ):
        _group_verifier.client = client


def get_group_mapping_client() -> Any:
    return _group_mapping_client


def _store():
    # Import lazily to avoid a cycle while qbind's module-level commands load.
    from . import get_store

    return get_store()


def _context(event: Any) -> Optional[tuple[str, str, str]]:
    group_id = getattr(event, "group_id", None)
    if group_id is None or str(group_id).strip() == "":
        return None
    if getattr(event, "message_type", None) == "private":
        return None
    scope = str(getattr(event, "self_id", "")).strip()
    user_id = str(event.get_user_id()).strip()
    if not scope or not user_id:
        return None
    return scope, user_id, str(group_id).strip()


def is_bot_superuser(user_id: str) -> bool:
    """Bot 管理员（superusers 配置）——与「群管理员」是两个概念（SPEC-15.1）。"""

    configured = getattr(get_driver().config, "superusers", set()) or set()
    if isinstance(configured, str):
        configured = {configured}
    return user_id in {str(value) for value in configured}


def is_group_operator(event: Any, user_id: str) -> bool:
    """群操作门禁单点：Bot 管理员或群主/群管理员（b7af40d 语义不变）。"""

    if is_bot_superuser(user_id):
        return True
    sender = getattr(event, "sender", None)
    role = str(getattr(sender, "role", "")).lower()
    return role in {"admin", "owner"}


def is_group_owner_or_superuser(event: Any, user_id: str) -> bool:
    """代撤专属判定：群主或 Bot 管理员，防管理员互顶请求刷屏（r2 §C-①）。"""

    if is_bot_superuser(user_id):
        return True
    sender = getattr(event, "sender", None)
    role = str(getattr(sender, "role", "")).lower()
    return role == "owner"


# 旧私有名保留为兼容别名（SPEC-3.5 禁改义），新代码一律引用上面的新名。
_is_superuser = is_bot_superuser
_has_group_operator_access = is_group_operator


def _validate_real_group_id(value: str) -> Optional[str]:
    if not _GROUP_ID_RE.fullmatch(value):
        return "真实群号格式不正确，请输入 5-12 位非零开头的数字，例如 `qgbind 12345678`。"
    return None


def _token(value: str) -> bool:
    return bool(_REQUEST_TOKEN_RE.fullmatch(value))


async def _query_group_name(bot: Bot, group_id: str) -> Optional[str]:
    getter = getattr(bot, "get_group_info", None)
    if not callable(getter):
        return None
    try:
        info = await getter(group_id=group_id)
    except Exception:
        logger.debug("unable to query group name", exc_info=True)
        return None
    if isinstance(info, dict):
        name = info.get("group_name")
        return str(name).strip() if name else None
    return None


def _message(content: str, buttons: Optional[list[list[dict[str, Any]]]] = None):
    from . import USE_MARKDOWN, _build_markdown_msg

    if USE_MARKDOWN:
        return _build_markdown_msg(content, buttons)
    return content


def _personal_email_ready(scope: str, user_id: str) -> bool:
    from . import email_verification_required, personal_auth_ready

    if not email_verification_required():
        return True
    return personal_auth_ready(user_id, scope)


def _personal_email_prompt(user_id: str):
    return _message(
        "### 🔒 需要先完成个人 QQ 邮箱认证\n\n"
        "> 群绑定验证码只会发送到操作者本人 QQ 号对应的 QQ 邮箱。\n"
        "> 请先发送 `qbind <你的QQ号>`，完成邮箱验证码认证后再发起 `qgbind`。",
        [
            [
                {
                    "render_data.label": "开始个人绑定",
                    "action.data": "qbind",
                    "action.enter": True,
                    "action.permission.type": 0,
                    "action.permission.specify_user_ids": [str(user_id)],
                },
                {
                    "render_data.label": "查看群绑定状态",
                    "action.data": "qgstatus",
                    "action.enter": True,
                },
            ]
        ],
    )


def _group_action_buttons(
    *,
    include_bind: bool = False,
    include_status: bool = True,
    include_rebind: bool = False,
    include_unbind: bool = False,
) -> list[list[dict[str, Any]]]:
    """Build safe navigation buttons for QGroupBind commands.

    The buttons are convenience actions only.  The command handlers continue
    to enforce the current group owner/admin and Bot SUPERUSER checks.
    """

    actions = []
    if include_status:
        actions.append(("查看群绑定状态", "qgstatus"))
    if include_bind:
        actions.append(("发起群绑定", "qgbind"))
    if include_rebind:
        actions.append(("申请群换绑", "qgrebind"))
    if include_unbind:
        actions.append(("申请群解绑", "qgunbind"))
    if not actions:
        return []
    return [
        [
            {
                "render_data.label": label,
                "action.data": command,
                "action.enter": True,
            }
            for label, command in actions
        ]
    ]


def _group_email_code_buttons(
    user_id: str,
    *,
    include_bind: bool = False,
    include_status: bool = True,
    include_rebind: bool = False,
    include_unbind: bool = False,
) -> list[list[dict[str, Any]]]:
    """Build a group email-code input button plus optional navigation.

    The keyboard cannot read a code from the operator's mailbox.  It therefore
    pre-fills ``qgcode `` without submitting, so the operator can append the
    six-digit code and send it normally.
    """

    rows = [
        [
            {
                "render_data.label": "输入群邮箱验证码",
                "action.data": "qgcode ",
                "action.enter": False,
                "action.permission.type": 0,
                "action.permission.specify_user_ids": [str(user_id)],
            }
        ]
    ]
    rows.extend(
        _group_action_buttons(
            include_bind=include_bind,
            include_status=include_status,
            include_rebind=include_rebind,
            include_unbind=include_unbind,
        )
    )
    return rows


def _group_confirm_buttons(
    request: ConfirmationRequest, user_id: str, message: str
) -> list[list[dict[str, Any]]]:
    """Pick qgconfirm follow-up buttons from the stored outcome.

    The conflict caused by another binding claiming the real group number is
    only actionable through the existing ``qgunbind <real id>`` flow, so that
    case gets a dedicated revoke-first keyboard instead of generic navigation.
    """

    error = (request.last_error or "").casefold()
    candidate = (request.candidate_id or "").strip()
    if request.result_code == "conflict" and "already claimed" in error and candidate:
        return [
            [
                {
                    "render_data.label": "确认撤销该群号",
                    "action.data": f"qgunbind {candidate}",
                    "action.enter": True,
                }
            ],
            [
                {
                    "render_data.label": "查看群状态",
                    "action.data": "qgstatus",
                    "action.enter": True,
                }
            ],
        ]
    if request.result_code == "email_pending" or "`qgcode <6位验证码>`" in message:
        return _group_email_code_buttons(
            user_id,
            include_status=True,
            include_rebind=True,
            include_unbind=True,
        )
    return _group_action_buttons(
        include_status=True,
        include_rebind=True,
        include_unbind=True,
    )


def _status_label(status: str) -> str:
    return {
        GROUP_DECLARED: "已声明（可使用，待可信验证）",
        GROUP_VERIFIED: "已验证",
        GROUP_PENDING_VERIFICATION: "待真实群号审核",
        GROUP_CONFLICT: "冲突，禁止自动覆盖",
        GROUP_REVOKED: "已撤销",
    }.get(status, status)


def _request_matches(
    request: ConfirmationRequest,
    *,
    kind: str,
    scope: str,
    user_id: str,
    group_id: str,
) -> bool:
    return (
        request.request_kind == kind
        and request.bot_scope == scope
        and request.actor_user_id == user_id
        and request.external_group_id == group_id
    )


def _get_group_request(
    *,
    kind: str,
    scope: str,
    user_id: str,
    group_id: str,
    token: Optional[str],
) -> Optional[ConfirmationRequest]:
    store = _store()
    if token:
        request = store.get_confirmation(token)
        if request is None:
            return None
        if not _request_matches(
            request,
            kind=kind,
            scope=scope,
            user_id=user_id,
            group_id=group_id,
        ):
            raise PermissionError("confirmation request does not belong to this Bot/user/group")
        return request
    return store.find_confirmation(
        request_kind=kind,
        bot_scope=scope,
        actor_user_id=user_id,
        external_group_id=group_id,
    )


def _group_conflict_message(request: ConfirmationRequest) -> str:
    """Turn a refused group binding into the next executable step.

    A ``conflict`` is not a dead end.  When another group binding already
    claims the real group number, the operator can only continue by revoking
    that claim through ``qgunbind <real id>``; a bare failure notice leaves
    the user with no way forward.
    """

    error = (request.last_error or "").casefold()
    candidate = (request.candidate_id or "").strip()
    if "already claimed" in error:
        if candidate:
            return (
                "### ⚠️ 该真实群号已被其他群绑定占用\n\n"
                f"> 真实群号：`{candidate}`\n"
                "> 这个群号当前挂在别的群绑定上，本群无法直接绑定。\n"
                f"> 本群群主/群管理员可发送 `qgunbind {candidate}` 预览占用；"
                "跨群释放的执行需 Bot 管理员确认，之后再重新 `qgbind <真实群号>`。"
            )
        return (
            "### ⚠️ 该真实群号已被其他群绑定占用\n\n"
            "> 这个群号当前挂在别的群绑定上，本群无法直接绑定。\n"
            "> 请由群主/群管理员发送 `qgunbind <真实群号>` 预览，"
            "跨群释放的执行需 Bot 管理员确认后再重新 `qgbind <真实群号>`。"
        )
    if "a verified mapping already exists" in error:
        return (
            "### ⚠️ 本群已经有已验证绑定\n\n"
            "> 要换真实群号，请使用 `qgrebind <真实群号>`；"
            "不会直接覆盖现有记录。"
        )
    return (
        "⚠️ 该请求已进入冲突状态，没有覆盖已有群映射。\n"
        "> 可用 qgstatus 查看当前记录，或联系管理员对账。"
    )


def _request_result_message(request: ConfirmationRequest) -> str:
    if request.result_code == "email_pending":
        return (
            "📩 群绑定 QQ 邮箱验证码已发送。\n"
            "请发送 `qgcode <6位验证码>` 完成群绑定。"
        )
    if request.result_code == "declared":
        return (
            "✅ 真实群号已保存到本群（本地声明，尚未生效）。\n"
            "继续完成群管理员邮箱验证（qgcode），或由 Bot 管理员执行可信审核。"
        )
    if request.result_code == "verified":
        return "✅ 本群群绑定已在本地验证；待同 Bot 个人绑定验证完成后成对同步远端映射。"
    if request.result_code == "verified_synced":
        from . import _reconcile_tail_note

        return (
            "✅ 群绑定已验证，个人与群的远端映射均已明确同步。"
            + _reconcile_tail_note(
                request.bot_scope, request.candidate_id or ""
            )
        )
    if request.result_code == "group_verified_sync_pending":
        # C-10：修 #29 后的新结果码，收据与库态一致。
        return (
            "✅ 群绑定已在本地生效；远端映射同步未完成，"
            "管理员可执行：批量重同步用户映射 对账 查看。"
        )
    if request.result_code == "pending_verification":
        return "⏳ 请求已记录，但真实群号仍待可信来源审核；当前不会向其他插件提供该群号。"
    if request.result_code == "conflict":
        return _group_conflict_message(request)
    if request.result_code == "revoked":
        return (
            "✅ 本地群绑定已撤销，历史记录已保留；"
            "远端映射未清理，请 Bot 管理员执行『批量重同步用户映射 对账』"
            "比对后补清"
        )
    if request.result_code == "failed":
        return (
            "❌ 本次群操作未完成，数据未改动。可稍后重试同一命令；"
            "连续失败请把本条转给 Bot 管理员。"
        )
    if request.result_code == "operator_canceled":
        # C-19：被代撤者的被动感知口径。
        return (
            "ℹ️ 你上次的群绑定请求被群管理角色撤销了（原因见 qgstatus 时间线）。"
            "觉得不对就找群主核实一下。"
        )
    if request.result_code == "backend_applied_unrecorded":
        return "⚠️ 远端状态更新了，本地记录却没存全；这次先不算成功，请联系 Bot 管理员恢复。"
    if request.status == REQUEST_EXPIRED:
        return "⏰ 群绑定确认已过期，请重新发起。"
    if request.status == REQUEST_CANCELED:
        return "✅ 群绑定确认请求已取消。"
    if request.status == REQUEST_BACKEND_UNKNOWN:
        return "⚠️ 远端验证结果还不明确，这次群绑定先保留着；稍后重新点一次确认就行。"
    return f"请求状态：{request.status}。"


def _resolve_group(scope: str, group_id: str) -> GroupIdentityResolution:
    record = _store().get_group(scope, group_id)
    if record is None:
        return GroupIdentityResolution(scope, group_id, None, "unbound", "no binding")
    canonical = (
        record.real_group_id
        if record.binding_status == GROUP_VERIFIED
        else None
    )
    return GroupIdentityResolution(
        scope,
        group_id,
        canonical,
        record.binding_status,
        record.last_error,
    )


def get_real_group(
    virtual_group_id: object,
    self_id: Optional[object] = None,
    *,
    verified_only: bool = True,
) -> Optional[str]:
    """Return a verified group number for one Bot namespace.

    ``verified_only`` remains for call compatibility; declarations are never
    returned. Group operations still require paired identity through
    :func:`qbind.sync_verified_pair`.
    """

    if self_id is None:
        return None
    record = _store().get_group(str(self_id), str(virtual_group_id))
    if record is None:
        return None
    # Declarations are never exposed as group identities, even to legacy callers.
    if record.binding_status != GROUP_VERIFIED:
        return None
    return record.real_group_id


def get_group_name(
    virtual_group_id: object, self_id: Optional[object] = None
) -> Optional[str]:
    """Return the group name captured for one Bot-scoped mapping."""

    if self_id is None:
        return None
    record = _store().get_group(str(self_id), str(virtual_group_id))
    if record is None or not record.group_name:
        return None
    return str(record.group_name).strip() or None


def is_group_bound(
    virtual_group_id: object,
    self_id: Optional[object] = None,
    *,
    verified_only: bool = True,
) -> bool:
    return get_real_group(
        virtual_group_id, self_id, verified_only=verified_only
    ) is not None


def get_group_binding_status(
    virtual_group_id: object, self_id: Optional[object] = None
) -> str:
    if self_id is None:
        return "unbound"
    return _resolve_group(str(self_id), str(virtual_group_id)).verification_status


async def resolve_group_identity(
    self_id: object, virtual_group_id: object
) -> GroupIdentityResolution:
    return _resolve_group(str(self_id), str(virtual_group_id))


class GroupIdentityResolver:
    async def resolve_group_identity(
        self, self_id: object, virtual_group_id: object
    ) -> GroupIdentityResolution:
        return await resolve_group_identity(self_id, virtual_group_id)

    async def get_real_group(
        self, self_id: object, virtual_group_id: object
    ) -> Optional[str]:
        return get_real_group(virtual_group_id, self_id, verified_only=True)


async def ensure_group_bound(event: Any, bot: Bot) -> bool:
    context = _context(event)
    if context is None:
        return False
    scope, user_id, group_id = context
    from . import sync_verified_pair

    try:
        await sync_verified_pair(scope, user_id, group_id)
    except Exception:
        logger.warning("verified personal/group GSK pair is unavailable")
        await bot.send(
            event,
            _message(
                "### 🔒 当前群身份暂不可用\n\n"
                "> 个人与群绑定都要验证通过、远端映射也都同步成功，本群业务才能用；本次请求未执行。"
            ),
        )
        return False
    return True

async def approve_group_binding(
    *,
    self_id: object,
    virtual_group_id: object,
    verified_by: object,
    verification_source: str,
    operation_id: Optional[str] = None,
) -> GroupBinding:
    """Apply a trusted external verification result atomically.

    This is an integration boundary for a real verification service or a
    separately audited administrator workflow.  Calling it is intentionally
    not part of the normal qgbind command path.
    """

    return _store().verify_group(
        bot_scope=str(self_id),
        virtual_group_id=str(virtual_group_id),
        verified_by=str(verified_by),
        verification_source=verification_source,
        operation_id=operation_id,
    )


def approve_group_binding_request(
    request_id: object,
    *,
    verified_by: object,
    verification_source: str,
):
    """Approve a still-pending qgbind/qgrebind request from a trusted review flow."""

    store = _store()
    request = store.get_confirmation(request_id)
    if request is None or request.request_kind not in {"group_bind", "group_rebind"}:
        raise QbindStorageError("group verification request was not found")
    if request.status != REQUEST_PENDING:
        return request
    if not request.external_group_id or not request.candidate_id:
        raise QbindStorageError("group verification request has no group candidate")
    store.apply_verified_group(
        bot_scope=request.bot_scope,
        virtual_group_id=request.external_group_id,
        real_group_id=request.candidate_id,
        group_name=request.group_name,
        bound_by_user_id=request.actor_user_id,
        verified_by=str(verified_by),
        verification_source=verification_source,
        operation_id=request.request_id,
        allow_replace=request.request_kind == "group_rebind",
        expected_version=request.expected_version,
    )
    return store.complete_confirmation(request.request_id, result_code="verified")


async def _confirm_group_bind(
    event: Any,
    bot: Bot,
    request: ConfirmationRequest,
) -> str:
    scope, _, group_id = _context(event) or ("", "", "")
    user_id = str(event.get_user_id()).strip()
    store = _store()
    if request.status != REQUEST_PENDING:
        return _request_result_message(request)
    if request.expires_at <= time.time():
        expired = store.complete_confirmation(
            request.request_id, result_code="expired", status=REQUEST_EXPIRED
        )
        return _request_result_message(expired or request)
    from . import email_verification_required

    if not is_group_operator(event, user_id):
        # C-17 统一模板（PermissionError 文本会直接进 qgconfirm/qgcode 回执）。
        raise PermissionError(
            "这项操作需要群主或群管理员身份。可先用 qgstatus 查看本群绑定状态，"
            "或请群主/群管理员继续"
        )
    if not _personal_email_ready(scope, user_id):
        raise PermissionError(
            "操作者必须先完成个人 QQ 邮箱认证，才能认证这个群的绑定"
        )

    current = store.get_group(scope, group_id)
    if request.expected_version is not None:
        if current is None or current.version != request.expected_version:
            store.complete_confirmation(
                request.request_id,
                result_code="conflict",
                status=REQUEST_FAILED,
                error="group binding changed while the request was pending",
            )
            return "⚠️ 当前群绑定已发生变化，请重新查询状态后再操作。"
    elif current is not None and current.binding_status == GROUP_VERIFIED:
        store.complete_confirmation(
            request.request_id,
            result_code="conflict",
            status=REQUEST_FAILED,
            error="a verified mapping already exists",
        )
        return "⚠️ 当前群已经有已验证映射；请使用 qgrebind 申请换绑。"
    elif (
        request.expected_version is None
        and current is not None
        and (
            current.binding_status != GROUP_PENDING_VERIFICATION
            or current.real_group_id != request.candidate_id
        )
    ):
        store.complete_confirmation(
            request.request_id,
            result_code="conflict",
            status=REQUEST_FAILED,
            error="another group binding request changed the target",
        )
        return "⚠️ 当前群绑定申请已发生变化，未覆盖现有记录。"

    candidate = request.candidate_id or ""
    verification_context = GroupVerificationContext(
        bot_scope=scope,
        virtual_group_id=group_id,
        requested_real_group_id=candidate,
        requested_by_user_id=user_id,
        event=event,
    )
    verifier = get_group_verifier()
    try:
        # The built-in adapter stores a local declaration. Custom adapters may
        # still perform a trusted ownership check and promote it to verified.
        declare = getattr(verifier, "declare", None)
        client = getattr(verifier, "client", None)
        if callable(declare) and callable(
            getattr(client, "set_group_mapping", None)
        ):
            result = await declare(verification_context, bot)
        else:
            result = await verifier.verify(verification_context, bot)
    except GensokyoMappingError as error:
        logger.warning("Gensokyo group mapping declaration failed: %s", error)
        failed = store.update_confirmation_error(
            request.request_id, str(error), backend_unknown=error.retryable
        )
        return _request_result_message(failed or request)
    except Exception as error:
        logger.exception("group binding adapter failed")
        failed = store.update_confirmation_error(
            request.request_id,
            f"group binding adapter failed: {error}",
            backend_unknown=True,
        )
        return _request_result_message(failed or request)

    from . import get_verified_qq, start_email_challenge

    if email_verification_required() and result.status in {"declared", "verified"}:
        operator_qq = get_verified_qq(user_id, scope)
        if not operator_qq:
            raise PermissionError(
                "操作者必须先完成个人 QQ 邮箱认证，才能认证这个群的绑定"
            )
        try:
            pending = store.set_group_pending(
                bot_scope=scope,
                virtual_group_id=group_id,
                real_group_id=candidate,
                group_name=request.group_name,
                bound_by_user_id=user_id,
                verification_source=f"{result.source}:qq_email_pending",
                operation_id=request.request_id,
                allow_replace=request.request_kind == "group_rebind",
            )
            _, masked = await start_email_challenge(
                purpose=request.request_kind,
                bot_scope=scope,
                actor_user_id=user_id,
                external_user_id=user_id,
                external_group_id=group_id,
                candidate_id=candidate,
                group_name=request.group_name,
                expected_version=pending.version,
                qq_number=operator_qq,
            )
        except (BindingConflictError, QbindStorageError) as error:
            logger.exception("group email challenge could not enter pending state")
            failed = store.complete_confirmation(
                request.request_id,
                result_code="conflict" if isinstance(error, BindingConflictError) else "failed",
                status=REQUEST_FAILED,
                error=str(error),
            )
            return _request_result_message(failed or request)
        except (MailConfigurationError, MailDeliveryError) as error:
            logger.warning("group email challenge could not be delivered: %s", error)
            store.complete_confirmation(
                request.request_id,
                result_code="failed",
                status=REQUEST_FAILED,
                error="email_send_failed",
            )
            # C-12 同族：不透出异常细节。
            return "❌ 验证码邮件发送失败，本次没有改动群绑定。已通知 Bot 管理员。"
        store.complete_confirmation(request.request_id, result_code="email_pending")
        return (
            "📩 群绑定 QQ 邮箱验证已发起。\n"
            f"> 验证码已发送至：`{masked}`\n"
            "> 请发起人发送 `qgcode <6位验证码>` 完成群绑定。\n"
            "> 验证码有效期为 10 分钟，最多可尝试 5 次。"
        )

    try:
        if result.status == "declared":
            store.declare_group(
                bot_scope=scope,
                virtual_group_id=group_id,
                real_group_id=candidate,
                group_name=request.group_name,
                bound_by_user_id=user_id,
                verification_source=result.source,
                operation_id=request.request_id,
                allow_replace=request.request_kind == "group_rebind",
            )
            completed = store.complete_confirmation(
                request.request_id, result_code="declared"
            )
            return _request_result_message(completed or request)

        if result.status == "verified":
            store.apply_verified_group(
                bot_scope=scope,
                virtual_group_id=group_id,
                real_group_id=candidate,
                group_name=request.group_name,
                bound_by_user_id=user_id,
                verified_by=user_id,
                verification_source=result.source,
                operation_id=request.request_id,
                allow_replace=request.request_kind == "group_rebind",
                expected_version=request.expected_version,
            )
            from . import sync_verified_pair

            try:
                await sync_verified_pair(scope, user_id, group_id)
            except Exception:
                # 修 #29：群 verified 已生效则保留（政策③），不再写
                # 「本地状态更新失败」这种与库态矛盾的收据。
                logger.exception("verified group mapping could not be synchronized")
                store.mark_remote_sync_error(
                    bot_scope=scope,
                    external_id=group_id,
                    mapping_kind=MAPPING_GROUP,
                    reason_code="group_verified_sync_pending",
                    operation_id=request.request_id,
                )
                store.complete_confirmation(
                    request.request_id,
                    result_code="group_verified_sync_pending",
                )
                return (
                    "✅ 群绑定已在本地生效；远端映射同步未完成，"
                    "管理员可执行：批量重同步用户映射 对账 查看。"
                )
            completed = store.complete_confirmation(
                request.request_id, result_code="verified_synced"
            )
            return _request_result_message(completed or request)

        if result.status == "pending":
            if current is None or current.binding_status not in {
                GROUP_VERIFIED,
                GROUP_DECLARED,
            }:
                try:
                    store.set_group_pending(
                        bot_scope=scope,
                        virtual_group_id=group_id,
                        real_group_id=candidate,
                        group_name=request.group_name,
                        bound_by_user_id=user_id,
                        verification_source=result.source,
                        operation_id=request.request_id,
                    )
                except BindingConflictError as error:
                    logger.exception(
                        "group binding pending transition hit a binding conflict"
                    )
                    store.mark_group_conflict(
                        bot_scope=scope,
                        virtual_group_id=group_id,
                        error=str(error),
                        operation_id=request.request_id,
                    )
                    completed = store.complete_confirmation(
                        request.request_id,
                        result_code="conflict",
                        status=REQUEST_FAILED,
                        error=str(error),
                    )
                    return _request_result_message(completed or request)
            pending_request = store.complete_confirmation(
                request.request_id,
                result_code="pending_verification",
                status=REQUEST_PENDING,
                error=result.reason,
            )
            return _request_result_message(pending_request or request)

        if result.status in {"conflict", "rejected"}:
            if current is None or current.binding_status not in {
                GROUP_VERIFIED,
                GROUP_DECLARED,
            }:
                store.mark_group_conflict_from_verification(
                    bot_scope=scope,
                    virtual_group_id=group_id,
                    real_group_id=candidate,
                    group_name=request.group_name,
                    bound_by_user_id=user_id,
                    verification_source=result.source,
                    error=result.reason or result.status,
                    operation_id=request.request_id,
                    expected_version=current.version if current is not None else None,
                    expected_absent=current is None,
                )
            completed = store.complete_confirmation(
                request.request_id,
                result_code="conflict",
                status=REQUEST_FAILED,
                error=result.reason or result.status,
            )
            return _request_result_message(completed or request)

        raise ValueError(f"unsupported group verification status: {result.status}")
    except (BindingConflictError, QbindStorageError) as error:
        logger.exception("group binding state transition failed")
        completed = store.complete_confirmation(
            request.request_id,
            result_code="conflict" if isinstance(error, BindingConflictError) else "failed",
            status=REQUEST_FAILED,
            error=str(error),
        )
        return _request_result_message(completed or request)


qgbind = on_command("qgbind", priority=5, block=True)


@qgbind.handle()
async def qgbind_handler(
    event: GroupMessageEvent, bot: Bot, arg: Message = CommandArg()
):
    context = _context(event)
    if context is None:
        await qgbind.finish(_message("### ❌ 无法发起群绑定\n\n> `qgbind` 只能在群聊中使用。"))
    scope, user_id, group_id = context
    if not is_group_operator(event, user_id):
        # C-17 统一模板：说人话 + 下一步动作 + 命令名。
        await qgbind.finish(
            _message(
                "### ❌ 没有操作权限\n\n"
                "> 这项操作需要群主或群管理员身份。"
                "你可以先用 `qgstatus` 查看本群绑定状态，"
                "或请群主/群管理员执行：`qgbind <真实群号>`",
                _group_action_buttons(include_status=True),
            )
        )
    if not _personal_email_ready(scope, user_id):
        await qgbind.finish(_personal_email_prompt(user_id))
    candidate = arg.extract_plain_text().strip()
    error = _validate_real_group_id(candidate)
    if error:
        await qgbind.finish(
            _message(
                f"### ❌ 群绑定失败\n\n> {error}\n> 格式：`qgbind <真实群号>`",
                _group_action_buttons(include_status=True),
            )
        )
    current = _store().get_group(scope, group_id)
    if current and current.binding_status == GROUP_VERIFIED:
        message = (
            f"### ⚠️ 当前群已有已验证映射\n\n"
            f"> 当前虚拟群：`{group_id}`\n"
            "> 要纠错的话请发送 `qgrebind <真实群号>`，不会直接覆盖现有记录。"
        )
        await qgbind.finish(
            _message(
                message,
                _group_action_buttons(include_status=True, include_rebind=True),
            )
        )
    if current and current.binding_status == GROUP_DECLARED:
        message = (
            f"### ℹ️ 当前群已有已声明绑定\n\n"
            f"> 当前虚拟群：`{group_id}`\n"
            f"> 当前真实群号：`{current.real_group_id}`\n"
            "> 要纠错的话请发送 `qgrebind <真实群号>`，不会直接覆盖现有记录。"
        )
        await qgbind.finish(
            _message(
                message,
                _group_action_buttons(include_status=True, include_rebind=True),
            )
        )
    if (
        current
        and current.binding_status == GROUP_PENDING_VERIFICATION
        and current.real_group_id == candidate
    ):
        # A previous type=11/manual-review request can leave the group row in
        # pending_verification after its confirmation request expires.  Only
        # block a new request when the corresponding confirmation is still
        # live; an expired request must be replaceable by qgbind.
        active_request = _store().find_confirmation(
            request_kind="group_bind",
            bot_scope=scope,
            actor_user_id=current.bound_by_user_id,
            external_group_id=group_id,
            candidate_id=candidate,
        ) or _store().find_confirmation(
            request_kind="group_rebind",
            bot_scope=scope,
            actor_user_id=current.bound_by_user_id,
            external_group_id=group_id,
            candidate_id=candidate,
        )
        if active_request is not None:
            if active_request.actor_user_id == user_id:
                await qgbind.finish(
                    _message(
                        "### ⏳ 当前群已有待处理请求\n\n"
                        "> 当前群已有相同的待处理绑定请求，请点击原消息的‘确认群绑定’按钮，"
                        "或发送 `qgconfirm` 继续。",
                        _group_action_buttons(include_status=True),
                    )
                )
            await qgbind.finish(
                _message(
                    "### ⏳ 当前群已有其他管理员的待处理请求\n\n"
                    "> 请等待对方确认或取消后再重新申请。",
                    _group_action_buttons(include_status=True),
                )
            )
    group_name = await _query_group_name(bot, group_id)
    request = _store().create_confirmation(
        request_kind="group_bind",
        bot_scope=scope,
        actor_user_id=user_id,
        external_group_id=group_id,
        candidate_id=candidate,
        group_name=group_name,
        expected_version=current.version if current else None,
        ttl_seconds=_GROUP_REQUEST_TTL,
    )
    await qgbind.finish(
        _message(
            "### ⚠️ 确认当前群绑定\n\n"
            f"> 当前虚拟群：`{group_id}`\n"
            f"> 当前群名称：`{group_name or '未读取到'}`\n"
            f"> 待绑定真实群号：`{candidate}`\n\n"
            "> 确认后只会保存本群声明，暂不生效；"
            "群业务需要个人与群都通过验证并同步远端映射。\n"
            "> ⏰ 请求五分钟内有效。",
            [
                [
                    {
                        "render_data.label": "✅ 确认群绑定",
                        "action.data": f"qgconfirm {request.request_id}",
                        "action.enter": True,
                        "action.permission.type": 0,
                        "action.permission.specify_user_ids": [user_id],
                    },
                    {
                        "render_data.label": "❌ 取消",
                        "action.data": f"qgcancel {request.request_id}",
                        "action.enter": True,
                        "action.permission.type": 0,
                        "action.permission.specify_user_ids": [user_id],
                    },
                ]
            ],
        )
    )


qgrebind = on_command("qgrebind", priority=5, block=True)


@qgrebind.handle()
async def qgrebind_handler(
    event: GroupMessageEvent, bot: Bot, arg: Message = CommandArg()
):
    context = _context(event)
    if context is None:
        await qgrebind.finish(_message("### ❌ 无法申请换绑\n\n> `qgrebind` 只能在群聊中使用。"))
    scope, user_id, group_id = context
    if not is_group_operator(event, user_id):
        # C-17 统一模板。
        await qgrebind.finish(
            _message(
                "### ❌ 没有操作权限\n\n"
                "> 这项操作需要群主或群管理员身份。"
                "你可以先用 `qgstatus` 查看本群绑定状态，"
                "或请群主/群管理员执行：`qgrebind <真实群号>`",
                _group_action_buttons(include_status=True),
            )
        )
    if not _personal_email_ready(scope, user_id):
        await qgrebind.finish(_personal_email_prompt(user_id))
    candidate = arg.extract_plain_text().strip()
    error = _validate_real_group_id(candidate)
    if error:
        await qgrebind.finish(
            _message(
                f"### ❌ 群换绑失败\n\n> {error}\n> 格式：`qgrebind <真实群号>`",
                _group_action_buttons(include_status=True),
            )
        )
    current = _store().get_group(scope, group_id)
    if current is None or current.binding_status not in {
        GROUP_VERIFIED,
        GROUP_DECLARED,
    }:
        await qgrebind.finish(
            _message(
                "### ❌ 当前群没有可换绑的映射\n\n"
                "> 请先使用 `qgbind <真实群号>` 发起首次绑定。",
                _group_action_buttons(include_bind=True),
            )
        )
    if current.real_group_id == candidate:
        await qgrebind.finish(
            _message(
                "### ℹ️ 不用重复换绑\n\n> 当前群已经绑定这个真实群号，不用重复提交。",
                _group_action_buttons(include_status=True, include_unbind=True),
            )
        )
    group_name = await _query_group_name(bot, group_id)
    request = _store().create_confirmation(
        request_kind="group_rebind",
        bot_scope=scope,
        actor_user_id=user_id,
        external_group_id=group_id,
        candidate_id=candidate,
        group_name=group_name or current.group_name,
        expected_version=current.version,
        ttl_seconds=_GROUP_REQUEST_TTL,
    )
    await qgrebind.finish(
        _message(
            "### ⚠️ 确认申请换绑\n\n"
            f"> 当前真实群号：`{current.real_group_id}`\n"
            f"> 待绑定真实群号：`{candidate}`\n\n"
            "> 换绑不会删除历史记录；确认后会更新群映射并保留为已声明状态。",
            [
                [
                    {
                        "render_data.label": "✅ 确认换绑",
                        "action.data": f"qgconfirm {request.request_id}",
                        "action.enter": True,
                        "action.permission.type": 0,
                        "action.permission.specify_user_ids": [user_id],
                    }
                ]
            ],
        )
    )


qgconfirm = on_command("qgconfirm", priority=5, block=True)


@qgconfirm.handle()
async def qgconfirm_handler(
    event: GroupMessageEvent, bot: Bot, arg: Message = CommandArg()
):
    context = _context(event)
    if context is None:
        await qgconfirm.finish(_message("### ❌ 无法确认群绑定\n\n> `qgconfirm` 只能在群聊中使用。"))
    scope, user_id, group_id = context
    if not _personal_email_ready(scope, user_id):
        await qgconfirm.finish(_personal_email_prompt(user_id))
    token = arg.extract_plain_text().strip() or None
    if token and not _token(token):
        await qgconfirm.finish(
            _message(
                "### ❌ 确认失败\n\n> 确认令牌格式不正确，请使用原消息中的按钮。",
                _group_action_buttons(include_status=True),
            )
        )
    try:
        if token:
            request = _store().get_confirmation(token)
            if request is None or request.request_kind not in {
                "group_bind",
                "group_rebind",
            }:
                request = None
            elif not _request_matches(
                request,
                kind=request.request_kind,
                scope=scope,
                user_id=user_id,
                group_id=group_id,
            ):
                raise PermissionError(
                    "confirmation request does not belong to this Bot/user/group"
                )
        else:
            request = _get_group_request(
                kind="group_bind",
                scope=scope,
                user_id=user_id,
                group_id=group_id,
                token=None,
            ) or _get_group_request(
                kind="group_rebind",
                scope=scope,
                user_id=user_id,
                group_id=group_id,
                token=None,
            )
    except PermissionError:
        # 用户面直陈+下一步；归属判定细节只进日志与请求记录。
        logger.exception("qgconfirm request ownership check failed")
        await qgconfirm.finish(
            _message(
                "### ❌ 确认失败\n\n"
                "> 这个请求不是你在本群发起的，不能替你确认。"
                "可先用 `qgstatus` 查看本群绑定状态，或由发起人自己确认。",
                _group_action_buttons(include_status=True),
            )
        )
    if request is None:
        await qgconfirm.finish(
            _message(
                "### ❌ 没有待确认请求\n\n> 当前群没有属于你的待确认请求，或请求已经过期。",
                _group_action_buttons(include_bind=True),
            )
        )
    try:
        message = await _confirm_group_bind(event, bot, request)
    except PermissionError:
        # 两类前置（管理角色/个人邮箱认证）合并为直陈+下一步；细节进日志。
        logger.exception("group binding confirmation failed")
        await qgconfirm.finish(
            _message(
                "### ❌ 确认失败\n\n"
                "> 你的个人 QQ 邮箱认证未完成，或你已不是本群管理角色。"
                "先完成 `qbind` 邮箱认证，或由群主/群管理员继续确认。",
                _group_action_buttons(include_status=True),
            )
        )
    # ``request`` is the snapshot read before the confirmation ran; the store
    # now holds the outcome that decides which follow-up actions are possible.
    try:
        outcome = _store().get_confirmation(request.request_id) or request
    except QbindStorageError:
        logger.warning("could not reload the group confirmation outcome", exc_info=True)
        outcome = request
    await qgconfirm.finish(
        _message(message, _group_confirm_buttons(outcome, user_id, message))
    )


qgcode = on_command("qgcode", priority=5, block=True)


@qgcode.handle()
async def qgcode_handler(
    event: GroupMessageEvent, arg: Message = CommandArg()
):
    context = _context(event)
    if context is None:
        await qgcode.finish(_message("### ❌ 无法验证群邮箱\n\n> `qgcode` 只能在群聊中使用。"))
    scope, user_id, group_id = context
    from . import email_verification_required

    if not email_verification_required():
        await qgcode.finish(
            _message(
                "### ℹ️ QQ 邮箱认证未启用\n\n"
                "> 当前部署仍使用本地声明模式。"
            )
        )
    if not is_group_operator(event, user_id):
        # C-20：不再带内部词，给「转交发起人」的可执行出口。
        await qgcode.finish(
            _message(
                "### ❌ 不能提交这个验证码\n\n"
                "> 验证码只能由发起本次绑定的群主/群管理员本人提交。"
                "请把收到的 6 位码转给发起人，由他发送 `qgcode <6位码>`。",
                _group_action_buttons(include_status=True),
            )
        )
    if not _personal_email_ready(scope, user_id):
        await qgcode.finish(_personal_email_prompt(user_id))
    code = arg.extract_plain_text().strip()
    if not re.fullmatch(r"\d{6}", code):
        await qgcode.finish(
            _message(
                "### ❌ 验证码格式不正确\n\n> 请发送邮件中的 6 位数字验证码，例如：`qgcode 123456`。",
                _group_email_code_buttons(user_id, include_status=True),
            )
        )
    challenge = _store().find_email_challenge(
        purpose="group_rebind",
        bot_scope=scope,
        actor_user_id=user_id,
        external_user_id=user_id,
        external_group_id=group_id,
    ) or _store().find_email_challenge(
        purpose="group_bind",
        bot_scope=scope,
        actor_user_id=user_id,
        external_user_id=user_id,
        external_group_id=group_id,
    )
    if challenge is None:
        await qgcode.finish(
            _message(
                "### ❌ 没有待验证的群邮箱请求\n\n"
                "> 请先在本群发送 `qgbind <真实群号>` 发起群绑定。",
                _group_action_buttons(include_bind=True),
            )
        )
    from . import _email_service

    attempt = _store().verify_email_challenge(
        challenge.challenge_id,
        code_digest(challenge.challenge_id, code, _email_service.config.code_secret),
    )
    if not attempt.accepted:
        message = {
            "invalid_code": "验证码不正确，请检查你的 QQ 邮箱后重试。",
            "max_attempts": "验证码尝试次数已用完，请重新发起群绑定。",
            "expired": "验证码已过期，请重新发起群绑定。",
            "canceled": "验证码请求已失效，请重新发起群绑定。",
        }.get(attempt.reason, "当前验证码请求不可用，请重新发起群绑定。")
        await qgcode.finish(
            _message(
                f"### ❌ 群绑定 QQ 邮箱验证失败\n\n> {message}",
                _group_email_code_buttons(
                    user_id,
                    include_bind=True,
                    include_status=True,
                ),
            )
        )
    current = _store().get_group(scope, group_id)
    if (
        current is None
        or current.binding_status != GROUP_PENDING_VERIFICATION
        or current.real_group_id != challenge.candidate_id
        or (
            challenge.expected_version is not None
            and current.version != challenge.expected_version
        )
    ):
        await qgcode.finish(
            _message(
                "### ❌ 群绑定状态已变化\n\n> 邮箱已验证，但当前群映射已经变化，未覆盖现有记录。",
                _group_action_buttons(include_status=True, include_bind=True),
            )
        )
    try:
        verified = _store().verify_group(
            bot_scope=scope,
            virtual_group_id=group_id,
            verified_by=user_id,
            verification_source="qgroupbind:qq_email",
            operation_id=challenge.challenge_id,
            expected_version=challenge.expected_version,
        )
    except (BindingConflictError, QbindStorageError):
        logger.exception("group QQ email verification could not finalize mapping")
        await qgcode.finish(
            _message(
                "### ❌ 群邮箱已验证，但本群记录保存失败\n\n"
                "> 群绑定没有生效，本次未改动现有记录。"
                "请重新发起 `qgbind <真实群号>`；连续失败请把本条转给 Bot 管理员。",
                _group_action_buttons(include_status=True, include_bind=True),
            )
        )
    from . import _publish_verified_membership, sync_verified_pair

    try:
        await sync_verified_pair(scope, user_id, group_id)
    except Exception:
        # 政策③：群 verified 保留，标记可重试，回执给管理员入口（C-10 族）。
        logger.exception("group QQ verification succeeded but remote pair sync failed")
        _store().mark_remote_sync_error(
            bot_scope=scope,
            external_id=group_id,
            mapping_kind=MAPPING_GROUP,
            reason_code="group_verified_sync_pending",
            operation_id=challenge.challenge_id,
        )
        await qgcode.finish(
            _message(
                "### ⚠️ 群绑定已在本地生效\n\n"
                "> 远端映射同步未完成，管理员可执行："
                "批量重同步用户映射 对账 查看。",
                _group_action_buttons(include_status=True, include_bind=True),
            )
        )

    await _publish_verified_membership(
        self_id=scope,
        group_id=group_id,
        user_id=user_id,
        group_name=verified.group_name,
        source="qbind.group_verified",
    )
    # The Markdown + keyboard variant of this receipt was silently dropped by
    # the send/render layer, so the success notice is a plain string with no
    # buttons: any string is accepted by every adapter, and the fallback keeps
    # the user informed if even that fails.
    # A NUL byte truncates the frame at the send layer, and a newline would let
    # a group name inject extra lines into the receipt.
    group_label = " ".join(
        str(verified.group_name or "当前群").replace(chr(0), " ").split()
    ) or "当前群"
    from . import _reconcile_tail_note

    summary = (
        "✅ 群绑定 QQ 邮箱认证完成\n"
        f"当前群：{group_label}\n"
        "个人与群的远端映射已同步生效；其他用户仍需完成各自的个人绑定。\n"
        "发送 qgstatus 可查看状态与操作按钮。"
        + _reconcile_tail_note(scope, verified.real_group_id or group_id)
    )
    try:
        await qgcode.send(summary)
    except Exception:
        logger.exception("group verification success reply was not delivered")
        try:
            await qgcode.send("✅ 群绑定已完成。发送 qgstatus 查看状态。")
        except Exception:
            logger.exception("group verification fallback reply also failed")
    await qgcode.finish()


qgverify = on_command("qgverify", permission=SUPERUSER, priority=5, block=True)


@qgverify.handle()
async def qgverify_handler(event: GroupMessageEvent, arg: Message = CommandArg()):
    """Promote the current group's declared mapping to verified as a SUPERUSER.

    This is the trusted verification source used when SMTP is not enabled.  It
    never rewrites the real group number: the number must already be declared
    in this group, and an optional argument may only repeat it.
    """
    context = _context(event)
    if context is None:
        await qgverify.finish(
            _message("### ❌ 无法验证群绑定\n\n> `qgverify` 只能在群聊中使用。")
        )
    scope, user_id, group_id = context
    record = _store().get_group(scope, group_id)
    if record is None or not record.real_group_id:
        await qgverify.finish(
            _message(
                "### ❌ 当前群还没有声明真实群号\n\n"
                "> 请先在本群发送 `qgbind <真实群号>` 完成声明。",
                _group_action_buttons(include_bind=True),
            )
        )
    if record.binding_status == GROUP_VERIFIED:
        await qgverify.finish(
            _message(
                "### ℹ️ 本群已经验证通过\n\n"
                f"> 真实群号：`{record.real_group_id}`\n"
                "> 不用重复验证。",
                _group_action_buttons(include_status=True),
            )
        )
    if record.binding_status not in {GROUP_DECLARED, GROUP_PENDING_VERIFICATION}:
        await qgverify.finish(
            _message(
                "### ❌ 当前群绑定状态不可验证\n\n"
                f"> 当前状态：`{_status_label(record.binding_status)}`\n"
                "> 这条指令只会把已声明/待审核的映射标成已验证。",
                _group_action_buttons(include_status=True),
            )
        )
    requested = arg.extract_plain_text().strip()
    if requested and requested != record.real_group_id:
        await qgverify.finish(
            _message(
                "### ❌ 真实群号不一致\n\n"
                f"> 本群已声明：`{record.real_group_id}`\n"
                f"> 本次输入：`{requested}`\n"
                "> 这条指令不会改写真实群号；要更换就先发 `qgbind` 或 `qgrebind`。",
                _group_action_buttons(include_status=True),
            )
        )
    try:
        verified = _store().verify_group(
            bot_scope=scope,
            virtual_group_id=group_id,
            verified_by=user_id,
            verification_source="qbind:superuser",
            expected_version=record.version,
        )
    except BindingConflictError:
        logger.exception("superuser group verification hit a real-group conflict")
        await qgverify.finish(
            _message(
                "### ❌ 该真实群号已被其他群占用\n\n"
                f"> 真实群号：`{record.real_group_id}`\n"
                "> 本群记录未被改动；请管理员先处理占用该群号的其他群绑定。",
                _group_action_buttons(include_status=True),
            )
        )
    except QbindStorageError:
        # 存储异常串（英文/内部路径）只进日志；用户面给下一步动作。
        logger.exception("superuser group verification could not be saved")
        await qgverify.finish(
            _message(
                "### ❌ 群绑定验证失败\n\n"
                "> 当前群绑定记录无法推进，未改动任何记录。"
                "请先用 `qgstatus` 查看本群状态，再决定是否重试。",
                _group_action_buttons(include_status=True),
            )
        )
    from . import _publish_verified_membership, sync_verified_pair

    try:
        await sync_verified_pair(scope, user_id, group_id)
    except QbindStorageError as error:
        # Raised before any remote write when the operator's own binding is not
        # verified (get_verified_pair returns None), so never blame GSK here.
        logger.info(
            "superuser group verification skipped the GSK pair sync: %s", error
        )
        await qgverify.finish(
            _message(
                "### ⚠️ 本地已验证，但未执行远端同步\n\n"
                "> 未执行远端同步：操作者个人绑定尚未验证（本地已验证已保留）。",
                _group_action_buttons(include_status=True),
            )
        )
    except Exception:
        logger.exception(
            "superuser group verification succeeded but remote pair sync failed"
        )
        # 政策③：本地 verified 保留 + sync_pending 可重试（与邮箱链同一口径）。
        _store().mark_remote_sync_error(
            bot_scope=scope,
            external_id=group_id,
            mapping_kind=MAPPING_GROUP,
            reason_code="group_verified_sync_pending",
            operation_id=verified.virtual_group_id,
        )
        await qgverify.finish(
            _message(
                "### ⚠️ 本地已验证，但远端成对映射同步失败\n\n"
                "> 本地群绑定状态已保留；管理员可执行："
                "批量重同步用户映射 对账 查看。",
                _group_action_buttons(include_status=True),
            )
        )
    await _publish_verified_membership(
        self_id=scope,
        group_id=group_id,
        user_id=user_id,
        group_name=verified.group_name,
        source="qbind.superuser_group_verified",
    )
    await qgverify.finish(
        _message(
            "### ✅ 群绑定已验证\n\n"
            f"> 真实群号：`{verified.real_group_id}`\n"
            f"> 验证来源：`{verified.verification_source}`\n"
            "> Bot 管理员裁定只代表本地可信验证，不等同于操作者本人 QQ 邮箱认证。",
            _group_action_buttons(include_status=True),
        )
    )


qgcancel = on_command("qgcancel", priority=5, block=True)


def _cancel_delegation_allowed(event: Any, user_id: str) -> bool:
    """r2 §B-3 代撤判定：默认仅群主/Bot 管理员可代撤他人 pending 请求。"""

    from . import config

    mode = config.group_cancel_delegation()
    if mode == "off":
        return False
    if mode == "operators":
        return is_group_operator(event, user_id)
    return is_group_owner_or_superuser(event, user_id)


def _actor_label(user_id: str) -> str:
    """代撤回执里的操作者标签：只保留尾 4 位，避免整串 ID 刷屏。"""

    text = str(user_id).strip()
    if len(text) <= 4:
        return text[:1] + "∗" * max(1, len(text) - 1)
    return "∗" * (len(text) - 4) + text[-4:]


@qgcancel.handle()
async def qgcancel_handler(event: GroupMessageEvent, arg: Message = CommandArg()):
    context = _context(event)
    if context is None:
        await qgcancel.finish(_message("### ❌ 无法取消群绑定\n\n> `qgcancel` 只能在群聊中使用。"))
    scope, user_id, group_id = context
    token = arg.extract_plain_text().strip() or None
    if token and not _token(token):
        await qgcancel.finish(
            _message(
                "### ❌ 取消失败\n\n> 取消令牌格式不正确，请使用原消息中的按钮。",
                _group_action_buttons(include_status=True),
            )
        )
    store = _store()
    request = None
    if token:
        request = store.get_confirmation(token)
        if request is None or not _request_matches(
            request,
            kind=request.request_kind,
            scope=scope,
            user_id=user_id,
            group_id=group_id,
        ):
            if (
                request is not None
                and request.request_kind in {"group_bind", "group_rebind"}
                and request.bot_scope == scope
                and request.external_group_id == group_id
                and request.actor_user_id != user_id
            ):
                # r2 §B-3：本群他人 pending 请求的代撤分支（审计走 storage）。
                if request.status != REQUEST_PENDING or not _cancel_delegation_allowed(
                    event, user_id
                ):
                    await qgcancel.finish(
                        _message(
                            "### ❌ 没有操作权限\n\n"
                            "> 这项操作需要群主身份（或 Bot 管理员）。"
                            "你可以先用 `qgstatus` 查看本群绑定状态。",
                            _group_action_buttons(include_status=True),
                        )
                    )
                store.cancel_confirmation(
                    request.request_id,
                    result_code="operator_canceled",
                    actor_user_id=user_id,
                    operation_id=request.request_id,
                )
                # C-18：代撤成功回执。
                await qgcancel.finish(
                    _message(
                        f"✅ 已撤销 {_actor_label(request.actor_user_id)} 发起的待确认请求"
                        "（你是本群管理角色）。需要重新发起：`qgbind <真实群号>`",
                        _group_action_buttons(include_status=True, include_bind=True),
                    )
                )
            await qgcancel.finish(
                _message(
                    "### ❌ 取消失败\n\n> 该取消请求不属于当前 Bot、用户或群。",
                    _group_action_buttons(include_status=True),
                )
            )
    else:
        request = store.find_confirmation(
            request_kind="group_bind",
            bot_scope=scope,
            actor_user_id=user_id,
            external_group_id=group_id,
        ) or store.find_confirmation(
            request_kind="group_rebind",
            bot_scope=scope,
            actor_user_id=user_id,
            external_group_id=group_id,
        )
    if request is None:
        await qgcancel.finish(
            _message(
                "### ❌ 没有待取消请求\n\n> 当前群没有属于你的待取消请求。",
                _group_action_buttons(include_bind=True),
            )
        )
    canceled = store.cancel_confirmation(request.request_id)
    await qgcancel.finish(
        _message(
            _request_result_message(canceled or request),
            _group_action_buttons(include_status=True, include_bind=True),
        )
    )


qgstatus = on_command("qgstatus", priority=5, block=True)


@qgstatus.handle()
async def qgstatus_handler(event: GroupMessageEvent):
    context = _context(event)
    if context is None:
        await qgstatus.finish(_message("### ❌ 无法查看群状态\n\n> `qgstatus` 只能在群聊中使用。"))
    scope, user_id, group_id = context
    record = _store().get_group(scope, group_id)
    if record is None:
        await qgstatus.finish(
            _message(
                "### ℹ️ 本群还没有群绑定记录",
                _group_action_buttons(include_bind=True),
            )
        )
    can_view_candidate = is_group_operator(event, user_id)
    real_id = record.real_group_id if can_view_candidate else None
    details = [
        f"当前虚拟群：`{group_id}`",
        f"状态：`{_status_label(record.binding_status)}`",
        f"群名称：`{record.group_name or '未记录'}`",
    ]
    if real_id and record.binding_status in {GROUP_VERIFIED, GROUP_DECLARED}:
        details.append(f"当前真实群号：`{real_id}`")
    elif can_view_candidate and real_id:
        details.append(f"待审核群号：`{real_id}`（未验证，不对外提供）")
    if record.last_error:
        details.append(f"原因：`{record.last_error}`")
    await qgstatus.finish(
        _message(
            "### 群绑定状态\n\n" + "\n".join(details),
            _group_action_buttons(
                include_status=True,
                include_rebind=can_view_candidate
                and record.binding_status in {GROUP_VERIFIED, GROUP_DECLARED},
                include_unbind=can_view_candidate
                and record.binding_status in {GROUP_VERIFIED, GROUP_DECLARED},
            ),
        )
    )


def _real_revoke_empty_message():
    return _message(
        "### ℹ️ 没有找到占用该真实群号的群绑定",
        _group_action_buttons(include_bind=True),
    )


async def _qgunbind_real_preview(*, scope: str, user_id: str, real_id: str) -> None:
    """Show what a real-group-number revoke would clear, then ask to confirm."""

    try:
        rows = _store().list_groups_by_real(scope, real_id)
    except QbindStorageError:
        logger.exception("qgunbind could not list bindings for a real group id")
        await qgunbind.finish(
            _message(
                "### ❌ 撤销失败\n\n> 无法读取占用该真实群号的群绑定，请稍后重试。",
                _group_action_buttons(include_status=True),
            )
        )
    if not rows:
        await qgunbind.finish(_real_revoke_empty_message())
    lines = [
        "### ⚠️ 按真实群号撤销群绑定",
        "",
        f"> 真实群号：`{real_id}`",
        f"> 当前占用记录：{len(rows)} 条",
    ]
    lines.extend(
        f"> 占位虚拟群：`{row.virtual_group_id}`（状态 `{_status_label(row.binding_status)}`）"
        for row in rows[:5]
    )
    if len(rows) > 5:
        lines.append(f"> 其余 {len(rows) - 5} 条占位记录未列出。")
    lines.append(
        "> 撤销后该真实群号可以重新绑定；请确认这不是你正在使用的群。"
    )
    if not is_bot_superuser(user_id):
        # C-16 前置说明：预览只读开放，执行步需 Bot 管理员。
        lines.append("> 这个预览只展示占用情况；确认撤销的执行需要 Bot 管理员。")
    await qgunbind.finish(
        _message(
            "\n".join(lines),
            [
                [
                    {
                        "render_data.label": "确认撤销",
                        "action.data": f"qgunbind confirm {real_id}",
                        "action.enter": True,
                        "action.permission.type": 0,
                        "action.permission.specify_user_ids": [str(user_id)],
                    }
                ],
                [
                    {
                        "render_data.label": "取消",
                        "action.data": "qgstatus",
                        "action.enter": True,
                    }
                ],
            ],
        )
    )


async def _qgunbind_real_execute(*, scope: str, user_id: str, real_id: str) -> None:
    """Revoke every active binding that still claims ``real_id``."""

    # r2 §B-2 收紧：跨群释放执行步收归 Bot 管理员（预览只读，仍对 operator 开放）。
    if not is_bot_superuser(user_id):
        await qgunbind.finish(
            _message(
                "❌ 这个群号被其它群的绑定占用，跨群释放需要 Bot 管理员。\n"
                "> 请把本条转给 Bot 管理员执行 `qgunbind confirm <群号>`；"
                "本群自身的解绑你随时可以做：`qgunbind`"
            )
        )
    try:
        rows = _store().list_groups_by_real(scope, real_id)
    except QbindStorageError:
        logger.exception("qgunbind could not list bindings for a real group id")
        await qgunbind.finish(
            _message(
                "### ❌ 撤销失败\n\n> 无法读取占用该真实群号的群绑定，请稍后重试。",
                _group_action_buttons(include_status=True),
            )
        )
    if not rows:
        await qgunbind.finish(_real_revoke_empty_message())
    revoked_count = 0
    skipped_count = 0
    residual_count = 0
    shared_count = 0
    # N-5-2：exclude 只累积实际撤销成功的 (scope, virtual)——锁外读的 rows 里
    # 被跳过（状态已变/已 revoked）的行仍属活跃共有人，不得进 exclude。
    revoked_pairs: list[tuple[str, str]] = []
    from . import _PERSONAL_MAPPING_WRITE_LOCK

    try:
        # m-6 收尾：群侧「本地撤销+远端清理」与个人链共用同一把 GSK 写锁，
        # release_remote 的全部调用点（finalize/解绑/对账/群解绑）持锁一致。
        async with _PERSONAL_MAPPING_WRITE_LOCK:
            for row in rows:
                try:
                    revoked = _store().revoke_group(
                        bot_scope=scope,
                        virtual_group_id=row.virtual_group_id,
                        actor_user_id=user_id,
                        expected_version=row.version,
                    )
                except (BindingConflictError, QbindStorageError):
                    # A row that changed between the read and the write (or that is
                    # already revoked) is not an operator error; leave it and say so.
                    skipped_count += 1
                    logger.info(
                        "qgunbind by real group skipped a changed binding real=%s virtual=%s",
                        real_id,
                        row.virtual_group_id,
                    )
                    continue
                revoked_count += 1
                revoked_pairs.append((scope, row.virtual_group_id))
                logger.info(
                    "qgunbind by real group revoked binding real=%s virtual=%s version=%s",
                    real_id,
                    row.virtual_group_id,
                    revoked.version,
                )
                if not row.remote_anchor:
                    continue
                # N-1：共锚守卫——其他未参与本次撤销的生效群行仍持同锚时不清零。
                if rebind.anchor_shared(
                    _store(),
                    anchor=row.remote_anchor,
                    exclude=list(revoked_pairs),
                ):
                    shared_count += 1
                    continue
                outcome = await rebind.release_remote(
                    get_group_mapping_client(),
                    anchor=row.remote_anchor,
                    kind=MAPPING_GROUP,
                )
                if outcome != rebind.RELEASE_CLEANED:
                    residual_count += 1
    except Exception:  # noqa: BLE001 - 统一收口，细节只进日志
        logger.exception("qgunbind failed to revoke bindings by real group id")
        await qgunbind.finish(
            _message(
                "### ❌ 撤销失败\n\n"
                "> 群绑定记录没有被改动。请稍后重发 `qgunbind confirm <真实群号>`；"
                "持续失败请让 Bot 管理员查看运行日志。",
                _group_action_buttons(include_status=True),
            )
        )
    await qgunbind.finish(
        _message(
            "### ✅ 已按真实群号撤销群绑定\n\n"
            f"> 真实群号：`{real_id}`\n"
            f"> 已撤销 {revoked_count} 条，跳过 {skipped_count} 条（状态已变化）\n"
            + (
                f"> {residual_count} 条远端映射未能即时清除（不影响新绑定）；"
                "请转给 Bot 管理员处理。\n"
                if residual_count
                else ""
            )
            + (
                f"> {shared_count} 条远端群行还和其他生效群共用同一个锚，"
                "为防误删共有人映射，这次没有清理；共有人撤销后，请 Bot 管理员"
                "执行：批量重同步用户映射 对账 执行 补清。\n"
                if shared_count
                else ""
            )
            + "群绑定历史已保留。",
            _group_action_buttons(include_status=True, include_bind=True),
        )
    )


qgunbind = on_command("qgunbind", priority=5, block=True)


@qgunbind.handle()
async def qgunbind_handler(event: GroupMessageEvent, arg: Message = CommandArg()):
    context = _context(event)
    if context is None:
        await qgunbind.finish(_message("### ❌ 无法申请群解绑\n\n> `qgunbind` 只能在群聊中使用。"))
    scope, user_id, group_id = context
    if not is_group_operator(event, user_id):
        # C-17 统一模板。
        await qgunbind.finish(
            _message(
                "### ❌ 没有操作权限\n\n"
                "> 这项操作需要群主或群管理员身份。"
                "你可以先用 `qgstatus` 查看本群绑定状态，"
                "或请群主/群管理员执行：`qgunbind`",
                _group_action_buttons(include_status=True),
            )
        )
    value = arg.extract_plain_text().strip()
    parts = value.split()
    if value and not _token(value):
        if parts[0].lower() == "confirm":
            candidate = parts[1] if len(parts) == 2 else ""
            if _GROUP_ID_RE.fullmatch(candidate):
                await _qgunbind_real_execute(
                    scope=scope, user_id=user_id, real_id=candidate
                )
                return
            await qgunbind.finish(
                _message(
                    "### ❌ 解绑失败\n\n"
                    "> 真实群号格式不正确，请使用 `qgunbind confirm <5-12 位群号>`。",
                    _group_action_buttons(include_status=True),
                )
            )
        if _GROUP_ID_RE.fullmatch(value):
            await _qgunbind_real_preview(
                scope=scope, user_id=user_id, real_id=value
            )
            return
    token = value if value else None
    if token and not _token(token):
        detail = (
            "真实群号格式不正确，请输入 5-12 位非零开头的数字群号，"
            "例如 `qgunbind <真实群号>`。"
            if value.isdigit()
            else "解绑令牌格式不正确，请使用原消息中的按钮。"
        )
        await qgunbind.finish(
            _message(
                f"### ❌ 解绑失败\n\n> {detail}",
                _group_action_buttons(include_status=True),
            )
        )
    request = None
    if token:
        request = _store().get_confirmation(token)
        if request is None or not _request_matches(
            request,
            kind="group_unbind",
            scope=scope,
            user_id=user_id,
            group_id=group_id,
        ):
            await qgunbind.finish(
                _message(
                    "### ❌ 解绑失败\n\n> 该解绑请求不属于当前 Bot、用户或群。",
                    _group_action_buttons(include_status=True),
                )
            )
    else:
        current = _store().get_group(scope, group_id)
        if current is None or current.binding_status not in {
            GROUP_VERIFIED,
            GROUP_DECLARED,
        }:
            await qgunbind.finish(
                _message(
                    "### ❌ 当前群没有可解绑的映射",
                    _group_action_buttons(include_bind=True),
                )
            )
        request = _store().create_confirmation(
            request_kind="group_unbind",
            bot_scope=scope,
            actor_user_id=user_id,
            external_group_id=group_id,
            expected_version=current.version,
            ttl_seconds=_GROUP_REQUEST_TTL,
        )
        await qgunbind.finish(
            _message(
                "### ⚠️ 确认群解绑\n\n"
                f"> 当前真实群号：`{current.real_group_id}`\n"
                "> 解绑只撤销群身份映射，不会删除成员个人档案或经济资产。",
                [
                    [
                        {
                            "render_data.label": "⚠️ 确认解绑",
                            "action.data": f"qgunbind {request.request_id}",
                            "action.enter": True,
                            "action.permission.type": 0,
                            "action.permission.specify_user_ids": [user_id],
                        }
                    ]
                ],
            )
        )

    if request.status != REQUEST_PENDING:
        await qgunbind.finish(
            _message(
                _request_result_message(request),
                _group_action_buttons(include_status=True, include_bind=True),
            )
        )
    if request.expires_at <= time.time():
        expired = _store().complete_confirmation(
            request.request_id, result_code="expired", status=REQUEST_EXPIRED
        )
        await qgunbind.finish(
            _message(
                _request_result_message(expired or request),
                _group_action_buttons(include_status=True, include_bind=True),
            )
        )
    current = _store().get_group(scope, group_id)
    if current is None or current.binding_status not in {
        GROUP_VERIFIED,
        GROUP_DECLARED,
    }:
        await qgunbind.finish(
            _message(
                "### ❌ 群映射已变化\n\n> 当前群映射已变化，未执行解绑。",
                _group_action_buttons(include_status=True),
            )
        )
    try:
        revoked = _store().revoke_group(
            bot_scope=scope,
            virtual_group_id=group_id,
            actor_user_id=user_id,
            expected_version=request.expected_version,
            operation_id=request.request_id,
        )
    except (BindingConflictError, QbindStorageError) as error:
        logger.exception("group unbind could not revoke the local group binding")
        failed = _store().complete_confirmation(
            request.request_id,
            result_code="conflict",
            status=REQUEST_FAILED,
            error=str(error),
        )
        await qgunbind.finish(
            _message(
                _request_result_message(failed or request),
                _group_action_buttons(include_status=True, include_bind=True),
            )
        )
    # 撤销后投影自然失效：成员关系读取始终 join 生效绑定行（storage 读侧过滤），
    # 不再经插件内 observer 推送（零调用 seam 已删除）。
    from . import _PERSONAL_MAPPING_WRITE_LOCK

    remote_outcome = "none"
    async with _PERSONAL_MAPPING_WRITE_LOCK:
        # m-6 收尾/N-1：群侧解绑与个人链共用 GSK 写锁；置零前过共锚守卫。
        if current.remote_anchor:
            if rebind.anchor_shared(
                _store(),
                anchor=current.remote_anchor,
                exclude=[(scope, group_id)],
            ):
                remote_outcome = "shared"
            else:
                remote_outcome = await rebind.release_remote(
                    get_group_mapping_client(),
                    anchor=current.remote_anchor,
                    kind=MAPPING_GROUP,
                )
    completed = _store().complete_confirmation(request.request_id, result_code="revoked")
    if remote_outcome == rebind.RELEASE_CLEANED:
        remote_line = "远端映射已清除；成员个人身份未受影响。\n"
    elif remote_outcome == "none":
        remote_line = "这条群绑定没有留下远端映射记录，不用清理；成员个人身份未受影响。\n"
    elif remote_outcome == "shared":
        # N-1 群版回执：共锚不清零，给出真实可行的收敛路径（非「分锚」空话）。
        remote_line = C_GROUP_UNBOUND_SHARED + "\n"
    elif remote_outcome == rebind.RELEASE_DISABLED:
        remote_line = (
            "远端映射暂未清理（远端清理开关还没开，确认服务端版本后才启用）。\n"
        )
    else:
        remote_line = (
            "远端映射暂未清除（远端服务拒绝了本次清理，不影响新绑定）；"
            "请转给 Bot 管理员处理。\n"
        )
    await qgunbind.finish(
        _message(
            f"✅ 本地群绑定已撤销（版本 {revoked.version}），历史记录已保留。\n"
            + remote_line
            + "要核对远端映射的话，管理员可执行：批量重同步用户映射 对账"
            + (f"\n{_request_result_message(completed)}" if completed else ""),
            _group_action_buttons(include_status=True, include_bind=True),
        )
    )


__all__ = [
    "GroupIdentityResolution",
    "GroupIdentityResolver",
    "GroupVerificationAdapter",
    "GroupVerificationContext",
    "GroupVerificationResult",
    "GensokyoGroupVerifier",
    "approve_group_binding",
    "approve_group_binding_request",
    "ensure_group_bound",
    "get_group_binding_status",
    "get_group_name",
    "get_group_mapping_client",
    "get_group_verifier",
    "get_real_group",
    "is_bot_superuser",
    "is_group_bound",
    "is_group_operator",
    "is_group_owner_or_superuser",
    "resolve_group_identity",
    "set_group_verifier",
    "set_group_mapping_client",
    # 兼容旧私有名导出（SPEC-3.5：保留旧名，新代码用新名）。
    "_is_superuser",
    "_has_group_operator_access",
]

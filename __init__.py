"""Amia QBind V2.

QBind is the only identity binding boundary for the Amia plugin ecosystem.
The public compatibility helpers remain available.  With email verification
enabled, personal and group canonical identities are usable by ordinary
business handlers only after their QQ-mail challenges reach ``verified``;
legacy declaration mode remains available for migration and tests.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from nonebot import get_driver, on_command, on_message, require
from nonebot.adapters import Message
from nonebot.adapters.onebot.v11 import Bot, MessageEvent, MessageSegment
from nonebot.consts import CMD_KEY, PREFIX_KEY
from nonebot.matcher import Matcher
from nonebot.params import CommandArg, T_State
from nonebot.plugin import PluginMetadata
from nonebot.permission import SUPERUSER

from .failure_log import install_failure_handler
from .gensokyo import (
    GensokyoMappingClient,
    GensokyoMappingError,
    GensokyoMappingExistsError,
    GensokyoMappingMissingError,
)
from . import config
from . import rebind
from .mail import (
    MailConfigurationError,
    MailDeliveryError,
    QbindEmailService,
    code_digest,
    email_digest,
    mask_email,
    qq_email,
)
from .storage import (
    GROUP_CONFLICT,
    GROUP_DECLARED,
    GROUP_PENDING_VERIFICATION,
    GROUP_REVOKED,
    GROUP_VERIFIED,
    MAPPING_GROUP,
    MAPPING_PERSONAL,
    PERSONAL_DECLARED,
    PERSONAL_REVOKED,
    PERSONAL_UNBIND_PENDING,
    PERSONAL_VERIFIED,
    REQUEST_BACKEND_UNKNOWN,
    REQUEST_CANCELED,
    REQUEST_EXPIRED,
    REQUEST_FAILED,
    REQUEST_PENDING,
    BindingConflictError,
    BindingVersionConflictError,
    ConfirmationRequest,
    EmailChallenge,
    GroupUserMembership,
    PersonalBinding,
    VerifiedPair,
    QbindStorageError,
    QbindStore,
)

logger = logging.getLogger(__name__)

# Mirror every ERROR to data/qbind_log so failures survive without a terminal.
install_failure_handler(logger)

USE_MARKDOWN = os.getenv("QBIND_USE_MARKDOWN", "true").lower() not in {
    "0",
    "false",
    "no",
}

__plugin_meta__ = PluginMetadata(
    name="账号绑定",
    description="账号绑定与群组身份绑定（仅在收到绑定相关指令时响应）",
    usage=(
        "qbind <QQ号> / qunbind / qgbind <群号> / qgstatus / "
        "get_real_qq(), get_real_group(), resolve_context_identity()"
    ),
    extra={
        # Plan06 变更A/B5：17 个 on_command 实扫登记（__init__.py 9 + group.py 8）；
        # 旧隐藏键 menu_hide/hide 按「自家仓不写旧键」原则移除，改由 menu_meta 决定可见性。
        "menu_meta": {
            "family": "amia",
            "group": "身份",
            "order": 50,
        },
        "menu_data": [
            {
                "func": "个人身份绑定",
                "trigger_method": "指令",
                "trigger_condition": "qbind / confirm_bind / cancel_bind / qunbind / qbindcode / qbind帮助",
                "brief_des": "绑定、确认、解绑 QQ 与平台账号映射",
                "detail_des": "qbind <QQ号> 发起绑定；confirm_bind 确认；cancel_bind 中断流程；qunbind 解绑；qbindcode 获取验证码；qbind帮助 查看说明",
                "human": "发「qbind <QQ号>」发起，「confirm_bind」确认绑好账号",
                "emoji": "👤"
            },
            {
                "func": "群身份绑定",
                "trigger_method": "指令",
                "trigger_condition": "qgbind / qgconfirm / qgcode / qgstatus / qgrebind / qgcancel / qgunbind / qgverify",
                "brief_des": "绑定与查询群空间内的账号映射",
                "detail_des": "qgbind <群号> 发起群绑定；qgconfirm 确认；qgcode 取验证码；qgstatus 查状态；qgrebind 换绑；qgcancel/qgunbind 取消或解绑；qgverify 管理员核验",
                "human": "发「qgbind <群号>」绑群，「qgstatus」查群绑定状态",
                "emoji": "👥"
            },
            {
                "func": "绑定管理审计",
                "trigger_method": "指令",
                "trigger_condition": "qbindverify / qbindaudit / 批量重同步用户映射",
                "brief_des": "管理员核验、顶替审计与映射重同步",
                "detail_des": "qbindverify 核验绑定；qbindaudit <QQ号> 查顶替审计链；批量重同步用户映射 预览/执行/对账批量重建映射（均为管理员权限）",
                "human": "管理员发「qbindaudit <QQ号>」查顶替审计链",
                "emoji": "🕵️"
            },
        ],
    },
)


# ---------------------------------------------------------------------------
# Message and keyboard helpers
# ---------------------------------------------------------------------------

def _normalize_button(btn: Dict[str, Any]) -> Dict[str, Any]:
    nested: Dict[str, Any] = {}
    for key, value in btn.items():
        parts = key.split(".")
        current = nested
        for part in parts[:-1]:
            if part not in current:
                current[part] = {}
            current = current[part]
        current[parts[-1]] = value
    return nested


def _build_button_row(buttons: List[Dict[str, Any]]) -> dict:
    btn_list = []
    for btn in buttons:
        button = _normalize_button(btn)
        render_data = button.setdefault("render_data", {})
        label = render_data.get("label", "按钮")
        render_data.setdefault("visited_label", label)
        render_data.setdefault("style", 1)
        action = button.setdefault("action", {})
        action.setdefault("type", 2)
        action.setdefault("permission", {"type": 2, "specify_user_ids": []})
        action.setdefault("data", "")
        action.setdefault("unsupport_tips", "当前客户端不支持该按钮，请使用文本指令。")
        if action["type"] == 2:
            action.setdefault("reply", False)
            action.setdefault("enter", False)
            action.setdefault("anchor", 0)
        elif action["type"] == 0:
            action["enter"] = True
            action.pop("reply", None)
        if "id" not in button:
            digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:12]
            button["id"] = f"btn_{digest}"
        btn_list.append(button)
    return {"buttons": btn_list}


def _build_keyboard(buttons_config: List[List[Dict[str, Any]]]) -> dict:
    return {"content": {"rows": [_build_button_row(row) for row in buttons_config]}}


def _build_markdown_msg(
    content: str, buttons: Optional[List[List[Dict[str, Any]]]] = None
) -> Message:
    data: Dict[str, Any] = {"markdown": {"content": content}}
    if buttons:
        data["keyboard"] = _build_keyboard(buttons)
    return Message(MessageSegment(type="markdown", data={"data": data}))


def _reply(content: str, buttons: Optional[List[List[Dict[str, Any]]]] = None):
    return _build_markdown_msg(content, buttons) if USE_MARKDOWN else content


def _personal_action_buttons(
    user_id: str, *, include_unbind: bool = True
) -> List[List[Dict[str, Any]]]:
    """Return buttons for actions that are owned by the current user.

    The command handlers still enforce ownership.  The explicit button
    permission only prevents another member from accidentally clicking a
    personal binding action in a group message.
    """

    permission = {
        "action.permission.type": 0,
        "action.permission.specify_user_ids": [str(user_id)],
    }
    row: List[Dict[str, Any]] = [
        {
            "render_data.label": "重新发起绑定",
            "action.data": "qbind",
            "action.enter": True,
            **permission,
        }
    ]
    if include_unbind:
        row.append(
            {
                "render_data.label": "解绑个人绑定",
                "action.data": "qunbind",
                "action.enter": True,
                **permission,
            }
        )
    return [row]


def _personal_email_code_buttons(user_id: str) -> List[List[Dict[str, Any]]]:
    """Return a button that prefills the personal email-code command.

    QQ keyboard buttons cannot read the code from an email or submit a value
    that the user has not entered.  Keeping ``action.enter`` false lets the
    user click the button, type the six-digit code after the prefilled command,
    and then send it normally.
    """

    return [
        [
            {
                "render_data.label": "输入邮箱验证码",
                "action.data": "qbindcode ",
                "action.enter": False,
                "action.permission.type": 0,
                "action.permission.specify_user_ids": [str(user_id)],
            }
        ]
    ]


def _masked_for_display(value: str) -> str:
    """Render a masked address with ``∗`` so it cannot be read as a glob.

    ``mail.mask_email`` keeps ASCII ``*`` because the masking contract is
    asserted verbatim elsewhere; only the receipt text is swapped.
    """

    return str(value).replace("*", "∗")


def _mask_qq(value: str) -> str:
    """回执展示用的 QQ 掩码：保留前两位，其余用不可复制的 ``∗``。"""

    text = str(value).strip()
    if len(text) <= 2:
        return text[:1] + "∗"
    return text[:2] + "∗" * (len(text) - 2)


# ---------------------------------------------------------------------------
# Store lifecycle and legacy compatibility
# ---------------------------------------------------------------------------

_BINDS_FILE = Path(__file__).with_name("binds.json")
_DEFAULT_DB_PATH = Path(
    os.getenv("QBIND_DB_PATH")
    or (Path(os.getenv("QBIND_DATA_DIR", str(Path(__file__).with_name("data")))) / "qbind.sqlite3")
)

_store: Optional[QbindStore] = None
_storage_error: Optional[Exception] = None
_email_service = QbindEmailService()

# Kept only for source compatibility with old integrations and tests.  New
# writes use SQLite and never append to this mapping.
_binds: Dict[str, str] = {}
_pending_binds: Dict[str, Dict[str, Any]] = {}


def _load_binds() -> None:
    """Load the old map for legacy one-argument helper compatibility.

    The actual migration is performed by :class:`QbindStore` and remains in
    SQLite.  Invalid JSON is retained as an explicit startup error rather than
    silently becoming an empty mapping.
    """

    _binds.clear()
    if not _BINDS_FILE.exists():
        return
    try:
        payload = json.loads(_BINDS_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise QbindStorageError(f"unable to read legacy binds.json: {error}") from error
    if isinstance(payload, dict) and isinstance(payload.get("bindings"), dict):
        payload = payload["bindings"]
    if not isinstance(payload, dict):
        raise QbindStorageError("legacy binds.json must contain an object mapping")
    for key, value in payload.items():
        if isinstance(key, str) and isinstance(value, str):
            _binds[key] = value


def _initialise_store(
    db_path: Path = _DEFAULT_DB_PATH, legacy_json_path: Path = _BINDS_FILE
) -> None:
    global _store, _storage_error
    try:
        _store = QbindStore(db_path, legacy_json_path)
        _storage_error = None
        if legacy_json_path == _BINDS_FILE:
            _load_binds()
    except Exception as error:
        _store = None
        _storage_error = error
        logger.exception("QBind storage initialisation failed")


def configure_storage(
    db_path: os.PathLike[str] | str,
    legacy_json_path: Optional[os.PathLike[str] | str] = None,
) -> None:
    """Point QBind at an explicit database, primarily for tests/operations."""

    _initialise_store(Path(db_path), Path(legacy_json_path or _BINDS_FILE))
    if _store is None:
        raise QbindStorageError(str(_storage_error or "storage initialisation failed"))


def get_store() -> QbindStore:
    if _store is None:
        raise QbindStorageError(str(_storage_error or "QBind storage is unavailable"))
    return _store


def set_email_service(service: QbindEmailService) -> None:
    """Replace the mail service, primarily for isolated tests."""

    if not hasattr(service, "ensure_configured") or not hasattr(service, "send_code"):
        raise TypeError("email service must provide ensure_configured/send_code")
    global _email_service
    _email_service = service


def email_verification_required() -> bool:
    """Return whether new bindings must complete QQ-mail verification.

    判定单点在 QbindEmailService.required（#83）：显式 QBIND_EMAIL_REQUIRED
    优先；未显式设置时按 SMTP 四件套齐全自动启用，缺配置自动回退直通绑定。
    """

    return bool(_email_service.required)


def personal_auth_ready(user_id: object, self_id: object) -> bool:
    """Return the personal prerequisite used by QGroupBind.

    Existing deployments can keep the legacy declaration mode while SMTP is
    being configured.  Once ``QBIND_EMAIL_REQUIRED=true`` is enabled, only a
    personally email-verified record satisfies this gate.
    """

    if email_verification_required():
        return get_verified_qq(str(user_id), str(self_id)) is not None
    return is_bound(str(user_id), str(self_id))


async def start_email_challenge(
    *,
    purpose: str,
    bot_scope: str,
    actor_user_id: str,
    qq_number: str,
    external_user_id: Optional[str] = None,
    external_group_id: Optional[str] = None,
    candidate_id: Optional[str] = None,
    group_name: Optional[str] = None,
    expected_version: Optional[int] = None,
) -> tuple[EmailChallenge, str]:
    """Create and deliver one local QQ-mail challenge.

    The caller supplies a canonical QQ number already obtained from the
    binding flow.  The recipient is derived here as ``<qq>@qq.com``; callers
    cannot substitute another email address.
    """

    _email_service.ensure_configured()
    address = qq_email(qq_number)
    challenge_id = uuid.uuid4().hex
    code, digest = _email_service.new_code(challenge_id)
    challenge = get_store().create_email_challenge(
        challenge_id=challenge_id,
        purpose=purpose,
        bot_scope=bot_scope,
        actor_user_id=actor_user_id,
        external_user_id=external_user_id,
        external_group_id=external_group_id,
        candidate_id=candidate_id,
        group_name=group_name,
        expected_version=expected_version,
        target_email_digest=email_digest(bot_scope, address),
        code_digest=digest,
        ttl_seconds=_email_service.config.challenge_ttl_seconds,
        max_attempts=_email_service.config.max_attempts,
    )
    try:
        await _email_service.send_code(
            recipient=address,
            code=code,
            purpose=purpose,
        )
    except Exception:
        get_store().cancel_email_challenge(challenge.challenge_id)
        raise
    return challenge, mask_email(address)


def storage_health() -> dict[str, Optional[str]]:
    if _store is None:
        return {"database": None, "legacy_json": str(_BINDS_FILE), "migration_error": str(_storage_error)}
    return _store.storage_health()


def _save_binds() -> None:
    """Compatibility-only atomic writer for callers still using ``_binds``."""

    temporary = _BINDS_FILE.with_name(f"{_BINDS_FILE.name}.tmp-{uuid.uuid4().hex}")
    try:
        _BINDS_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(_binds, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary, _BINDS_FILE)
    except OSError as error:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise QbindStorageError(f"unable to write legacy binds.json: {error}") from error


_initialise_store()


def _legacy_get(session_id: str, *, verified_only: bool) -> Optional[str]:
    if verified_only:
        return None
    if session_id in _binds:
        return _binds[session_id]
    if session_id in _binds.values():
        return session_id
    if _store is not None:
        record = _store.get_personal("legacy", session_id)
        if record and record.binding_status in {
            PERSONAL_DECLARED,
            PERSONAL_VERIFIED,
            PERSONAL_UNBIND_PENDING,
        }:
            return record.canonical_user_id
        record = _store.get_personal_by_canonical("legacy", session_id)
        if record and record.binding_status in {
            PERSONAL_DECLARED,
            PERSONAL_VERIFIED,
            PERSONAL_UNBIND_PENDING,
        }:
            return record.canonical_user_id
    return None


def get_binding_status(session_id: object, self_id: Optional[object] = None) -> str:
    user_id = str(session_id)
    if self_id is None:
        if _legacy_get(user_id, verified_only=False) is not None:
            return PERSONAL_DECLARED
        return "unbound"
    record = get_store().get_personal(str(self_id), user_id)
    return record.binding_status if record else "unbound"


def get_real_qq(
    session_id: object,
    self_id: Optional[object] = None,
    *,
    verified_only: bool = False,
) -> Optional[str]:
    """Return the declared/verified QQ for compatibility.

    Pass ``verified_only=True`` or use :func:`get_verified_qq` for a trusted
    canonical identity.  Omitting ``self_id`` is a legacy compatibility mode;
    it never scans all Bot namespaces.
    """

    user_id = str(session_id)
    if self_id is None:
        return _legacy_get(user_id, verified_only=verified_only)
    record = get_store().get_personal(str(self_id), user_id)
    if record is None:
        return None
    if verified_only and record.binding_status != PERSONAL_VERIFIED:
        return None
    if record.binding_status not in {
        PERSONAL_DECLARED,
        PERSONAL_VERIFIED,
        PERSONAL_UNBIND_PENDING,
    }:
        return None
    return record.canonical_user_id


def get_verified_qq(session_id: object, self_id: Optional[object] = None) -> Optional[str]:
    return get_real_qq(session_id, self_id, verified_only=True)


def get_verified_pair(
    self_id: object, user_id: object, group_id: object
) -> Optional[VerifiedPair]:
    """Return same-Bot personal/group rows only when both are verified."""

    return get_store().get_verified_pair(self_id, user_id, group_id)


def record_verified_membership(
    *,
    self_id: object,
    group_id: object,
    user_id: object,
    group_name: Optional[object] = None,
    source: str = "qbind.command_gate",
) -> Optional[GroupUserMembership]:
    """Record a relationship only after both QBind sides are verified."""

    return get_store().record_verified_membership(
        bot_scope=str(self_id),
        virtual_group_id=str(group_id),
        virtual_user_id=str(user_id),
        group_name=group_name,
        source=source,
    )


def get_group_members(
    group_id: object,
    self_id: object,
    *,
    limit: int = 1000,
) -> list[GroupUserMembership]:
    """Return currently verified users observed in a real group."""

    return get_store().get_group_members(str(self_id), str(group_id), limit=limit)


def get_user_groups(
    user_id: object,
    self_id: object,
    *,
    limit: int = 1000,
) -> list[GroupUserMembership]:
    """Return currently verified groups observed for a real user."""

    return get_store().get_user_groups(str(self_id), str(user_id), limit=limit)


async def _publish_verified_membership(
    *,
    self_id: object,
    group_id: object,
    user_id: object,
    group_name: Optional[object] = None,
    source: str = "qbind.command_gate",
) -> Optional[GroupUserMembership]:
    # 关系投影只落本仓 SQLite；下游（Amia-Sync Server）经内部 API 拉取，
    # 不再有插件内注册的第二推送缝（影响面评审 #5：零调用 seam 删除）。
    return record_verified_membership(
        self_id=self_id,
        group_id=group_id,
        user_id=user_id,
        group_name=group_name,
        source=source,
    )


def is_bound(
    session_id: object,
    self_id: Optional[object] = None,
    *,
    verified_only: bool = False,
) -> bool:
    return get_real_qq(session_id, self_id, verified_only=verified_only) is not None


def approve_personal_binding(
    *,
    self_id: object,
    user_id: object,
    verified_by: object,
    verification_source: str,
    operation_id: Optional[str] = None,
    expected_version: Optional[int] = None,
):
    """Promote a declaration only after an external trusted verifier acted."""

    return get_store().verify_personal(
        bot_scope=str(self_id),
        external_user_id=str(user_id),
        verified_by=str(verified_by),
        verification_source=verification_source,
        operation_id=operation_id,
        expected_version=expected_version,
    )


def approve_personal_alias(
    *,
    self_id: object,
    user_id: object,
    canonical_user_id: object,
    verified_by: object,
    verification_source: str,
    operation_id: Optional[str] = None,
):
    """Link another virtual user ID after trusted proof of the same QQ identity."""

    return get_store().link_verified_personal(
        bot_scope=str(self_id),
        external_user_id=str(user_id),
        canonical_user_id=str(canonical_user_id),
        bound_by_user_id=str(verified_by),
        verified_by=str(verified_by),
        verification_source=verification_source,
        operation_id=operation_id,
    )


async def ensure_bound(event: MessageEvent, bot: Bot) -> bool:
    """Require a completed personal binding for an explicit command.

    This compatibility gate deliberately checks that a QBind record exists,
    including the ``declared`` state produced by the normal qbind flow.  APIs
    that need a trusted canonical QQ must continue to call
    :func:`get_verified_qq` or the Core resolver instead.
    """

    self_id = str(getattr(event, "self_id", ""))
    user_id = str(event.get_user_id())
    if self_id and is_bound(user_id, self_id):
        return True
    await _send_bind_prompt_once(event, bot)
    return False


# ---------------------------------------------------------------------------
# Prompt/rate-limit helpers
# ---------------------------------------------------------------------------

_BIND_PROMPT_TTL_SECONDS = 30
_PROMPT_CACHE_KEY = "_amia_qbind_bind_prompt_cache"
_RATE_LIMIT_SECONDS = 5
_last_cmd_time: Dict[str, float] = {}
_PENDING_TIMEOUT = 120


def _bind_prompt_key(event: MessageEvent) -> str:
    return ":".join(
        (
            str(getattr(event, "self_id", "")),
            str(getattr(event, "message_id", "")),
            event.get_user_id(),
        )
    )


async def _send_bind_prompt_once(event: MessageEvent, bot: Bot) -> bool:
    driver = get_driver()
    now = time.monotonic()
    cache = getattr(driver, _PROMPT_CACHE_KEY, None)
    if cache is None:
        cache = {}
        setattr(driver, _PROMPT_CACHE_KEY, cache)
    for key, expires_at in tuple(cache.items()):
        if expires_at <= now:
            cache.pop(key, None)
    key = _bind_prompt_key(event)
    if key in cache:
        return False
    cache[key] = now + _BIND_PROMPT_TTL_SECONDS
    if email_verification_required():
        content = (
            "### 🔒 请先完成 QQ 邮箱认证\n\n"
            "> 当前 Bot 下还没有你的已验证个人 QQ 绑定。\n"
            "> 请发送 `qbind <你的QQ号>`，再按邮件提示发送 "
            "`qbindcode <6位验证码>`；认证完成后才能使用业务指令。"
        )
    else:
        content = (
            "### 🔒 请先完成 QQ 号绑定\n\n"
            "> 当前 Bot 下还没有你的个人 QQ 号绑定。\n"
            "> 请发送 `qbind <你的QQ号>` 并确认；确认后业务功能就按这个 QQ 认你，安全审核之后另行完成。"
        )
    await bot.send(
        event,
        _reply(
            content,
            _personal_action_buttons(event.get_user_id(), include_unbind=False),
        ),
    )
    return True


def _check_rate_limit(key: str) -> Optional[int]:
    now = time.time()
    last = _last_cmd_time.get(key)
    if last and now - last < _RATE_LIMIT_SECONDS:
        return int(_RATE_LIMIT_SECONDS - (now - last)) + 1
    _last_cmd_time[key] = now
    return None


async def _cleanup_expired_pending() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            get_store().expire_confirmations()
        except QbindStorageError:
            logger.exception("unable to expire QBind confirmation requests")
        now = time.time()
        for key, value in tuple(_pending_binds.items()):
            if now - float(value.get("timestamp", now)) > _PENDING_TIMEOUT:
                _pending_binds.pop(key, None)


def _scope_user(event: MessageEvent) -> tuple[str, str]:
    return str(getattr(event, "self_id", "")).strip(), str(event.get_user_id()).strip()


_BINDING_COMMANDS = frozenset(
    {
        "qbind",
        "confirm_bind",
        "cancel_bind",
        "qbindcode",
        "qunbind",
        "qgbind",
        "qgconfirm",
        "qgcancel",
        "qgcode",
        "qgstatus",
        "qgunbind",
        "qgrebind",
        "qgverify",
        "qbindverify",
        "qbind帮助",
        "qbindaudit",
    }
)
_INFORMATION_COMMANDS = frozenset({"help", "menu", "qhelp", "帮助", "菜单"})
_GUARD_PROMPT_TTL_SECONDS = 30
_GUARD_PROMPT_CACHE_KEY = "_amia_qbind_guard_prompt_cache"


def _parsed_command_name(state: T_State) -> Optional[str]:
    """Return the command that NoneBot parsed for this message, if any.

    NoneBot runs ``TrieRule.get_value`` before checking matchers.  Reading that
    state is important here: checking the raw text would treat ordinary group
    conversation as a business command, especially when ``command_start``
    contains the empty string.
    """

    prefix = state.get(PREFIX_KEY)
    if not isinstance(prefix, dict):
        return None
    command = prefix.get(CMD_KEY)
    if not command:
        return None
    if isinstance(command, (tuple, list)):
        return ".".join(str(part) for part in command).casefold()
    return str(command).casefold()


def _is_binding_or_information_command(state: T_State) -> bool:
    command = _parsed_command_name(state)
    return command in _BINDING_COMMANDS or command in _INFORMATION_COMMANDS


def _guard_prompt_key(event: MessageEvent, kind: str) -> str:
    return ":".join(
        (
            kind,
            str(getattr(event, "self_id", "")),
            str(getattr(event, "message_id", "")),
            str(getattr(event, "group_id", "")),
            event.get_user_id(),
        )
    )


def _guard_prompt_is_new(event: MessageEvent, kind: str) -> bool:
    driver = get_driver()
    now = time.monotonic()
    cache = getattr(driver, _GUARD_PROMPT_CACHE_KEY, None)
    if cache is None:
        cache = {}
        setattr(driver, _GUARD_PROMPT_CACHE_KEY, cache)
    for key, expires_at in tuple(cache.items()):
        if expires_at <= now:
            cache.pop(key, None)
    key = _guard_prompt_key(event, kind)
    if key in cache:
        return False
    cache[key] = now + _GUARD_PROMPT_TTL_SECONDS
    return True


async def _send_group_bind_prompt_once(event: MessageEvent, bot: Bot) -> bool:
    if not _guard_prompt_is_new(event, "group"):
        return False
    await bot.send(
        event,
        _reply(
            "### 🔒 当前群尚未完成 QGroupBind\n\n"
            "> 当前 Bot 指令需要先完成本群身份绑定。\n"
            "> 请由群主/管理员在本群发送 `qgbind <真实群号>` 完成群身份绑定。\n"
            "> 绑定完成前，群业务指令不会执行；普通聊天不会触发此提示。",
            [
                [
                    {
                        "render_data.label": "发起群绑定",
                        "action.data": "qgbind",
                        "action.enter": True,
                    },
                    {
                        "render_data.label": "查看群绑定状态",
                        "action.data": "qgstatus",
                        "action.enter": True,
                    },
                ]
            ],
        ),
    )
    return True


def _group_status_buttons(*, include_bind: bool = False) -> List[List[Dict[str, Any]]]:
    row: List[Dict[str, Any]] = []
    if include_bind:
        row.append(
            {
                "render_data.label": "发起群绑定",
                "action.data": "qgbind ",
                "action.enter": False,
            }
        )
    row.append(
        {
            "render_data.label": "查看群绑定状态",
            "action.data": "qgstatus",
            "action.enter": True,
        }
    )
    return [row]


def _group_block_prompt(
    status: str,
) -> tuple[str, str, List[List[Dict[str, Any]]]]:
    """Explain a locally blocking group state.

    Returns the prompt-dedupe kind, the markdown body and its buttons.  Every
    text is derived from local state only: none of them carries a QQ number, a
    group number or a virtual ID, and none of them mentions GSK, because no
    remote write has happened yet in these branches.
    """

    if status == GROUP_DECLARED:
        return (
            "group_declared",
            # Declared rows only exist while email verification is disabled
            # (group.py promotes to pending_verification otherwise), so qgcode
            # and qgconfirm cannot help here: say what actually unblocks it.
            "### 🔒 本群绑定仍是声明状态\n\n"
            "> 当前部署为本地声明模式，群绑定声明不会放行群业务指令。\n"
            "> 需要启用 QQ 邮箱认证，或由管理员完成可信审核后，才能放行。\n"
            "> 可用 `qgstatus` 查看当前群绑定状态。",
            _group_status_buttons(),
        )
    if status == GROUP_PENDING_VERIFICATION:
        return (
            "group_pending_verification",
            "### 🔒 本群绑定等待邮箱验证码\n\n"
            "> 本群绑定正在等待邮箱验证码，验证完成前群业务指令不会执行。\n"
            "> 请发起人（群主/管理员）发送 `qgcode <6位验证码>` 完成验证。\n"
            "> 可用 `qgstatus` 查看当前群绑定状态。",
            _group_status_buttons(),
        )
    if status == GROUP_CONFLICT:
        return (
            "group_conflict",
            "### 🔒 本群绑定存在映射冲突\n\n"
            "> 本群绑定存在映射冲突，需要管理员对账，本次业务请求未执行。\n"
            "> 可用 `qgstatus` 查看当前群绑定状态。",
            _group_status_buttons(),
        )
    if status == GROUP_REVOKED:
        return (
            "group_revoked",
            "### 🔒 本群绑定已撤销\n\n"
            "> 本群绑定已撤销，群业务指令不会执行。\n"
            "> 要恢复的话，请由群主/管理员重新发送 `qgbind <真实群号>`。\n"
            "> 可用 `qgstatus` 查看当前群绑定状态。",
            _group_status_buttons(include_bind=True),
        )
    return (
        "group_unknown",
        "### 🔒 本群身份暂不可用\n\n"
        "> 本群绑定状态未知，群业务请求未执行。\n"
        "> 可用 `qgstatus` 查看当前群绑定状态。",
        _group_status_buttons(),
    )


async def _send_group_state_prompt(event: MessageEvent, bot: Bot, status: str) -> bool:
    kind, content, buttons = _group_block_prompt(status)
    if not _guard_prompt_is_new(event, kind):
        return False
    await bot.send(event, _reply(content, buttons))
    return True


def _personal_block_prompt(
    status: Optional[str], user_id: str
) -> tuple[str, str, List[List[Dict[str, Any]]]]:
    """Explain a locally blocking personal state.

    Like the group prompts these carry no QQ number, group number or virtual
    ID, and they never mention GSK: a locally unverified personal row blocks
    before any remote write is attempted, so retrying cannot help.
    """

    if status == PERSONAL_DECLARED:
        return (
            "personal_declared",
            "### 🔒 个人绑定仍是声明状态\n\n"
            "> 当前部署为本地声明模式，个人声明不会放行群业务指令。\n"
            "> 需要启用 QQ 邮箱认证，或由管理员完成可信审核后，才能放行。\n"
            "> 要重新确认的话，可发送 `qbind <你的QQ号>`；持续不可用请联系管理员。",
            _personal_action_buttons(user_id, include_unbind=False),
        )
    if status == PERSONAL_UNBIND_PENDING:
        return (
            "personal_unbind_pending",
            "### ⏳ 个人绑定正在解绑\n\n"
            "> 解绑处理完成前业务指令不会执行；要重新绑定请稍后再试。",
            _personal_action_buttons(user_id, include_unbind=False),
        )
    if status is None or status == PERSONAL_REVOKED:
        return (
            "personal_unavailable",
            "### 🔒 个人绑定不可用\n\n"
            "> 请先发送 `qbind <你的QQ号>` 完成个人绑定。",
            _personal_action_buttons(user_id, include_unbind=False),
        )
    return (
        "personal_unknown",
        "### 🔒 个人身份暂不可用\n\n"
        "> 个人绑定状态未知，业务请求未执行；请稍后重试或联系管理员。",
        _personal_action_buttons(user_id, include_unbind=False),
    )


async def _send_personal_state_prompt(
    event: MessageEvent, bot: Bot, status: Optional[str], user_id: str
) -> bool:
    kind, content, buttons = _personal_block_prompt(status, user_id)
    if not _guard_prompt_is_new(event, kind):
        return False
    await bot.send(event, _reply(content, buttons))
    return True


async def ensure_context_bound(event: MessageEvent, bot: Bot) -> bool:
    """Require verified identity and successful GSK sync before business work."""

    scope, user_id = _scope_user(event)
    if not scope or not user_id:
        await _send_bind_prompt_once(event, bot)
        return False

    group_id = getattr(event, "group_id", None)
    if group_id is None or str(group_id).strip() == "":
        try:
            verified_only = email_verification_required()
            bound = is_bound(user_id, scope, verified_only=verified_only)
            personal = get_store().get_personal(scope, user_id) if bound else None
            if personal is not None and personal.binding_status == PERSONAL_VERIFIED:
                await sync_verified_personal_mapping(scope, user_id)
        except Exception:
            logger.exception("QBind personal identity validation failed; blocking business request")
            await bot.send(
                event,
                _reply("### ⚠️ 个人身份暂不可用\n\n> 身份状态校验或远端映射同步失败，业务请求未执行。"),
            )
            return False
        if not bound:
            await _send_bind_prompt_once(event, bot)
            return False
        return True

    group_key = str(group_id).strip()
    if not is_bound(
        user_id, scope, verified_only=email_verification_required()
    ):
        await _send_bind_prompt_once(event, bot)
        return False
    try:
        group = get_store().get_group(scope, group_key)
    except Exception:
        logger.exception("QBind group binding lookup failed; blocking business request")
        await bot.send(
            event,
            _reply(
                "### ⚠️ 当前群身份暂不可用\n\n> QBind 本地状态校验失败，业务请求未执行。"
            ),
        )
        return False
    if group is None:
        await _send_group_bind_prompt_once(event, bot)
        return False
    if group.binding_status != GROUP_VERIFIED:
        # Local state alone already blocks: say which one, and never blame GSK.
        await _send_group_state_prompt(event, bot, group.binding_status)
        return False

    try:
        personal = get_store().get_personal(scope, user_id)
    except Exception:
        logger.exception("QBind personal binding lookup failed; blocking business request")
        await bot.send(
            event,
            _reply(
                "### ⚠️ 当前群身份暂不可用\n\n> QBind 本地状态校验失败，业务请求未执行。"
            ),
        )
        return False
    if personal is None or personal.binding_status != PERSONAL_VERIFIED:
        # Reported before the sync: get_verified_pair() needs a verified personal
        # row, so retrying GSK would never succeed either.
        await _send_personal_state_prompt(
            event,
            bot,
            None if personal is None else personal.binding_status,
            user_id,
        )
        return False

    try:
        pair = await sync_verified_pair(scope, user_id, group_key)
    except Exception:
        logger.exception("verified pair GSK sync is unavailable; blocking business request")
        await bot.send(
            event,
            _reply(
                "### 🔒 远端映射同步失败\n\n"
                "> 远端身份映射未能明确同步成功，本次业务请求未执行；"
                "可稍后重试，持续失败请用 `qgstatus` 并提供日志给管理员。",
                _group_status_buttons(),
            ),
        )
        return False

    group_name = pair.group.group_name
    if not group_name:
        getter = getattr(bot, "get_group_info", None)
        if callable(getter):
            try:
                info = await getter(group_id=group_key)
            except Exception:
                logger.debug("unable to query group name for membership archive", exc_info=True)
            else:
                if isinstance(info, dict) and info.get("group_name"):
                    group_name = str(info["group_name"]).strip()
    try:
        await _publish_verified_membership(
            self_id=scope,
            group_id=group_key,
            user_id=user_id,
            group_name=group_name,
        )
    except Exception:
        logger.exception("verified membership could not be persisted; blocking business request")
        await bot.send(
            event,
            _reply("### ⚠️ 当前群身份暂不可用\n\n> QBind 本地状态校验失败，业务请求未执行。"),
        )
        return False
    return True

access_guard = on_message(priority=-1, block=False)


@access_guard.handle()
async def access_guard_handler(
    event: MessageEvent, bot: Bot, matcher: Matcher, state: T_State
) -> None:
    """Stop business messages until their required identity bindings exist."""

    # Only messages already recognized by NoneBot's command trie are in scope.
    # In particular, this must not turn ordinary group conversation into a
    # QBind/QGroupBind prompt.
    if _parsed_command_name(state) is None:
        return
    if _is_binding_or_information_command(state):
        return
    try:
        if await ensure_context_bound(event, bot):
            return
    except Exception:
        logger.exception("QBind access validation failed; stopping business propagation")
    matcher.stop_propagation()


def _validate_qq(value: str) -> Optional[str]:
    if not re.fullmatch(r"[1-9]\d{4,10}", value):
        return "QQ 号格式不正确，请输入 5-11 位非零开头的数字，例如 `qbind 12345678`。"
    return None


def _build_api_url(session_id: str, real_qq: str) -> str:
    """Compatibility URL builder for one numeric type=5 mapping."""

    base = (os.getenv("QBIND_GENSOKYO_API_URL") or "http://127.0.0.1:15630").rstrip("/")
    return f"{base}/getid?{urlencode({'oldRowValue': session_id, 'newRowValue': real_qq, 'type': '5'})}"


_mapping_client: Any = GensokyoMappingClient()


def set_mapping_client(client: Any) -> None:
    if not hasattr(client, "set_personal_mapping") or not hasattr(
        client, "clear_personal_mapping"
    ):
        raise TypeError("mapping client must provide personal set/clear methods")
    global _mapping_client
    _mapping_client = client
    # A client that also owns the group mapping methods becomes the single
    # seam for both type=5 writes; a personal-only client leaves the group
    # client untouched, exactly as before.
    if callable(getattr(client, "set_group_mapping", None)) and callable(
        getattr(client, "clear_group_mapping", None)
    ):
        from .group import set_group_mapping_client

        set_group_mapping_client(client)


def _personal_request(
    *,
    kind: str,
    scope: str,
    user_id: str,
    token: Optional[str],
) -> Optional[ConfirmationRequest]:
    store = get_store()
    if token:
        request = store.get_confirmation(token)
        if request is None:
            return None
        if (
            request.request_kind != kind
            or request.bot_scope != scope
            or request.actor_user_id != user_id
            or request.external_user_id != user_id
        ):
            raise PermissionError("confirmation request does not belong to this Bot/user")
        return request
    return store.find_confirmation(
        request_kind=kind,
        bot_scope=scope,
        actor_user_id=user_id,
        external_user_id=user_id,
    )


def _request_message(request: ConfirmationRequest) -> str:
    if request.result_code == "conflict":
        return (
            "❌ QQ 号绑定冲突：本次个人绑定未完成。"
            "请先用 qbind 查询已有绑定，或把本条转给 Bot 管理员处理。"
        )
    if request.result_code == "email_pending":
        return (
            "📨 QQ 邮箱验证码已发送。\n"
            "请在有效期内发送 `qbindcode <6位验证码>` 完成个人绑定。"
        )
    if request.result_code == "declared":
        # C-03：声明收据，不再提「verified 才同步映射」内部枚举。
        return (
            "✅ 已记下 QQ 号（本地声明，尚未同步远端）。\n"
            "发 `qbindcode <6位验证码>` 完成验证，验证后自动可用。"
        )
    if request.result_code == "direct_verified":
        # #85 n-c：直通结果码的重放口径，不谎报也不留通用兜底行。
        return (
            "✅ 已绑定并生效（本部署未启用邮箱验证）。\n"
            "如需核对远端映射，管理员可执行：批量重同步用户映射 对账"
        )
    if request.result_code == "unbound":
        # C-01 改口径（文案=动作）：重放旧请求时不声称「正在清理」。
        return "✅ 本地已撤销；远端映射请 Bot 管理员执行：批量重同步用户映射 对账 清理"
    if request.result_code == "operator_canceled":
        # C-19：被代撤者再次触达同一请求时的被动感知。
        return (
            "ℹ️ 你上次的绑定请求被群管理角色撤销了（原因见 qgstatus 时间线）。"
            "觉得不对就找群主核实一下。"
        )
    if request.result_code == "failed":
        # C-14 同族：不再说「本地状态更新失败」这类与库态矛盾的措辞。
        return (
            "❌ 本次操作未完成，数据未改动。可稍后重试同一命令；"
            "连续失败请联系 Bot 管理员并附本条时间。"
        )
    if request.result_code == "backend_applied_unrecorded":
        return "⚠️ 后端状态已经变了，本地这步没记录上；这次先不算完全成功，请联系 Bot 管理员恢复。"
    if request.status == REQUEST_EXPIRED:
        return "⏰ 确认请求已过期，请重新发起。"
    if request.status == REQUEST_CANCELED:
        return "✅ 确认请求已取消。"
    if request.status == REQUEST_BACKEND_UNKNOWN:
        return "⚠️ 后端结果未知，保留了可恢复状态；请稍后重试或由管理员核对。"
    return f"请求状态：{request.status}。"


# ---------------------------------------------------------------------------
# Personal qbind
# ---------------------------------------------------------------------------

_PERSONAL_MAPPING_CONFLICT = "personal mapping conflicts with active bindings"
_PERSONAL_MAPPING_WRITE_LOCK = asyncio.Lock()

# 设计 §3.10 回执常量（C-01/C-02 族）：解绑执行链按清理结果分文案——
# 「文案=动作」，未实际调用远端的分支不得写「正在清理」（影响面评审 #3）。
C_UNBOUND_CLEAN = (
    "✅ 本地解绑已完成，远端映射已清除；"
    "要核对的话，管理员可执行：批量重同步用户映射 对账"
)
C_UNBOUND_NO_REMOTE = (
    "✅ 本地解绑已完成（该绑定未留有远端映射记录，不用清理），历史审计已保留。"
)
C_UNBOUND_DEFERRED = (
    "✅ 本地解绑已完成；远端映射暂未清理（远端清理开关还没开，确认服务端版本后才启用）。"
    "管理员可执行：批量重同步用户映射 对账 核对。"
)
C_UNBOUND_SHARED = (
    "✅ 本地解绑已完成；远端映射还和其他生效身份共用同一个锚，为防误删共有人映射"
    "这次没有清理。请 Bot 管理员执行：批量重同步用户映射 对账 核对。"
)
C_UNBOUND_RESIDUAL = (
    "⚠️ 本地已解绑，但远端映射暂未清除（远端服务拒绝了本次清理）。"
    "不影响新绑定；管理员可用『批量重同步用户映射 对账』补清。"
)


class _PostMappingAliasError(QbindStorageError):
    """A confirmed remote mapping could not be recorded as a local alias."""


class _TakeoverRemoteRefusedError(RuntimeError):
    """顶替第 1 步远端清理被拒：本地不改动，验证码仍有效（文案 C-07）。"""

    def __init__(self, reason_code: str):
        super().__init__(reason_code)
        self.reason_code = reason_code


def _personal_mapping_conflicts(records: List[Any]) -> Dict[str, set[str]]:
    targets: Dict[str, set[str]] = {}
    for record in records:
        if record.canonical_user_id:
            targets.setdefault(record.external_user_id, set()).add(
                record.canonical_user_id
            )
    return {
        external_user_id: canonical_ids
        for external_user_id, canonical_ids in targets.items()
        if len(canonical_ids) > 1
    }


def _assert_personal_mapping_consistent(
    external_user_id: str, canonical_user_id: str
) -> None:
    records = get_store().list_locally_resolvable_personal_bindings()
    if any(
        record.external_user_id == external_user_id
        and (
            not record.canonical_user_id
            or record.canonical_user_id != canonical_user_id
        )
        for record in records
    ):
        raise BindingConflictError(_PERSONAL_MAPPING_CONFLICT)


def _assert_group_mapping_consistent(
    external_group_id: str, canonical_group_id: str
) -> None:
    records = get_store().list_locally_resolvable_group_bindings()
    if any(
        record.virtual_group_id == external_group_id
        and record.real_group_id != canonical_group_id
        for record in records
    ):
        raise BindingConflictError("group mapping conflicts with active Bot bindings")


async def _probe_anchor(value: str) -> Optional[str]:
    """type=11 懒探测行锚：只接受数字锚；缺行/非数字/客户端不支持一律 None（§3.3 不猜）。"""

    probe = getattr(_mapping_client, "probe_row", None)
    if not callable(probe):
        return None
    try:
        found = await probe(value)
    except GensokyoMappingError:
        logger.warning("reason_code=anchor_probe_failed")
        return None
    text = "" if found is None else str(found).strip()
    if text.isdigit():
        return text
    if text:
        logger.warning("reason_code=anchor_probe_non_numeric")
    return None


async def _ensure_personal_anchor(
    scope: str, external_id: str, record: PersonalBinding
) -> Optional[str]:
    """返回该行当前的远端行锚；列缺失时懒探测并回填。"""

    if record.remote_anchor:
        return record.remote_anchor
    state = get_store().get_gsk_sync(scope, external_id, MAPPING_PERSONAL)
    if state is not None and state.canonical_id:
        return state.canonical_id
    probed = await _probe_anchor(external_id)
    if probed is not None:
        get_store().set_remote_anchor(
            bot_scope=scope,
            external_id=external_id,
            mapping_kind=MAPPING_PERSONAL,
            anchor=probed,
        )
    return probed


async def _ensure_group_anchor(
    scope: str, external_group: str, record: Any
) -> Optional[str]:
    """群行的当前远端锚（与个人侧同规则；虚拟群号仍是数字业务键）。"""

    if record.remote_anchor:
        return record.remote_anchor
    state = get_store().get_gsk_sync(scope, external_group, MAPPING_GROUP)
    if state is not None and state.canonical_id:
        return state.canonical_id
    probed = await _probe_anchor(external_group)
    if probed is not None:
        get_store().set_remote_anchor(
            bot_scope=scope,
            external_id=external_group,
            mapping_kind=MAPPING_GROUP,
            anchor=probed,
        )
    return probed


async def sync_verified_personal_mapping(
    self_id: object, user_id: object
) -> PersonalBinding:
    """Synchronize one locally verified personal mapping or fail closed.

    The type=5 write is skipped when SQLite already records the identical
    write for the live row version: Gensokyo is not idempotent and answers a
    repeat write with ``已存在``.  The write targets the persisted row anchor
    (§3.3), not the business virtual key.
    """

    scope, external_id = str(self_id).strip(), str(user_id).strip()
    async with _PERSONAL_MAPPING_WRITE_LOCK:
        store = get_store()
        record = store.get_personal(scope, external_id)
        if (
            record is None
            or record.binding_status != PERSONAL_VERIFIED
            or not record.canonical_user_id
        ):
            raise QbindStorageError("personal mapping is not locally verified")
        return await _sync_personal_mapping_locked(store, scope, external_id, record)


async def _sync_personal_mapping_locked(
    store: QbindStore, scope: str, external_id: str, record: PersonalBinding
) -> PersonalBinding:
    """单个已验证个人行的锚感知同步；调用方必须已持有写入锁。"""

    state = store.get_gsk_sync(scope, external_id, MAPPING_PERSONAL)
    if (
        state is not None
        and state.canonical_id == record.canonical_user_id
        and state.local_version == record.version
    ):
        return record
    _assert_personal_mapping_consistent(external_id, record.canonical_user_id)
    anchor = await _ensure_personal_anchor(scope, external_id, record)
    write_old = anchor if anchor is not None else external_id
    try:
        await _mapping_client.set_personal_mapping(
            write_old, record.canonical_user_id
        )
    except GensokyoMappingExistsError as error:
        # Gensokyo echoes the occupied value; classify_exists separates an
        # idempotent replay of our own write from a foreign holder (§3.5).
        if (
            rebind.classify_exists(
                error, record.canonical_user_id, reclaimed_this_round=True
            )
            == rebind.EXISTS_TARGET_HELD
        ):
            raise
        logger.warning(
            "GSK %s mapping already exists; treating the target state as "
            "reached (local_version=%s)",
            MAPPING_PERSONAL,
            record.version,
        )
    except GensokyoMappingMissingError:
        # 行锚过期：探测校正后单次重试，仍失败按 anchor_stale 上抛（§3.5-④）。
        probed = await _probe_anchor(external_id)
        if probed is None or probed == write_old:
            raise
        await _mapping_client.set_personal_mapping(probed, record.canonical_user_id)
    except GensokyoMappingError:
        raise
    except Exception as error:
        raise GensokyoMappingError(
            "personal GSK mapping result is unknown", retryable=True
        ) from error
    store.set_remote_anchor(
        bot_scope=scope,
        external_id=external_id,
        mapping_kind=MAPPING_PERSONAL,
        anchor=record.canonical_user_id,
    )
    current = store.get_personal(scope, external_id)
    if (
        current is None
        or current.binding_status != PERSONAL_VERIFIED
        or current.canonical_user_id != record.canonical_user_id
        or current.version < record.version
    ):
        raise QbindStorageError("personal binding changed during GSK synchronization")
    store.record_gsk_sync(
        bot_scope=scope,
        external_id=external_id,
        mapping_kind=MAPPING_PERSONAL,
        canonical_id=record.canonical_user_id,
        local_version=current.version,
    )
    return current


async def sync_verified_pair(
    self_id: object, user_id: object, group_id: object
) -> VerifiedPair:
    """Sync both same-Bot verified mappings in order and fail closed on partial writes.

    Each step is skipped when SQLite already records the identical write for
    the live row version, because a repeated type=5 write of an existing value
    is rejected by Gensokyo rather than being a no-op.
    """

    scope = str(self_id).strip()
    external_user = str(user_id).strip()
    external_group = str(group_id).strip()
    async with _PERSONAL_MAPPING_WRITE_LOCK:
        store = get_store()
        pair = store.get_verified_pair(scope, external_user, external_group)
        if pair is None:
            raise QbindStorageError(
                "same-Bot personal and group bindings must both be verified"
            )
        real_user = pair.personal.canonical_user_id or ""
        real_group = pair.group.real_group_id or ""
        _assert_personal_mapping_consistent(external_user, real_user)
        _assert_group_mapping_consistent(external_group, real_group)
        from .group import get_group_mapping_client

        group_client = get_group_mapping_client()
        personal_state = store.get_gsk_sync(scope, external_user, MAPPING_PERSONAL)
        group_state = store.get_gsk_sync(scope, external_group, MAPPING_GROUP)
        # Only the group step can leave a remote write partially applied after
        # this function returns, so compensation keys off that step alone.  A
        # personal-step failure is a deterministic refusal or a local check and
        # never warrants pinning the group row to a permanent conflict.
        partial_risk = False
        try:
            if not (
                personal_state is not None
                and personal_state.canonical_id == real_user
                and personal_state.local_version == pair.personal.version
            ):
                anchor = await _ensure_personal_anchor(
                    scope, external_user, pair.personal
                )
                write_old = anchor if anchor is not None else external_user
                try:
                    await _mapping_client.set_personal_mapping(write_old, real_user)
                except GensokyoMappingExistsError as error:
                    if (
                        rebind.classify_exists(
                            error, real_user, reclaimed_this_round=True
                        )
                        == rebind.EXISTS_TARGET_HELD
                    ):
                        raise
                    logger.warning(
                        "GSK %s mapping already exists; treating the target "
                        "state as reached (local_version=%s)",
                        MAPPING_PERSONAL,
                        pair.personal.version,
                    )
                except GensokyoMappingMissingError:
                    probed = await _probe_anchor(external_user)
                    if probed is None or probed == write_old:
                        raise
                    await _mapping_client.set_personal_mapping(probed, real_user)
                store.set_remote_anchor(
                    bot_scope=scope,
                    external_id=external_user,
                    mapping_kind=MAPPING_PERSONAL,
                    anchor=real_user,
                )
                refreshed = store.get_personal(scope, external_user)
                store.record_gsk_sync(
                    bot_scope=scope,
                    external_id=external_user,
                    mapping_kind=MAPPING_PERSONAL,
                    canonical_id=real_user,
                    local_version=(
                        refreshed.version if refreshed else pair.personal.version
                    ),
                )
                current = store.get_verified_pair(
                    scope, external_user, external_group
                )
                if (
                    current is None
                    or current.personal.version < pair.personal.version
                    or current.group.version != pair.group.version
                    or current.personal.canonical_user_id != real_user
                    or current.group.real_group_id != real_group
                ):
                    raise QbindStorageError(
                        "verified pair changed during GSK synchronization"
                    )
            if not (
                group_state is not None
                and group_state.canonical_id == real_group
                and group_state.local_version == pair.group.version
            ):
                # From this line on the remote group mapping may be partially
                # applied, so any later failure must be pinned as a conflict.
                partial_risk = True
                group_anchor = await _ensure_group_anchor(
                    scope, external_group, pair.group
                )
                group_old = (
                    group_anchor if group_anchor is not None else external_group
                )
                try:
                    await group_client.set_group_mapping(group_old, real_group)
                except GensokyoMappingExistsError as error:
                    if (
                        rebind.classify_exists(
                            error, real_group, reclaimed_this_round=True
                        )
                        == rebind.EXISTS_TARGET_HELD
                    ):
                        raise
                    logger.warning(
                        "GSK %s mapping already exists; treating the target "
                        "state as reached (local_version=%s)",
                        MAPPING_GROUP,
                        pair.group.version,
                    )
                except GensokyoMappingMissingError:
                    probed = await _probe_anchor(external_group)
                    if probed is None or probed == group_old:
                        raise
                    await group_client.set_group_mapping(probed, real_group)
                store.set_remote_anchor(
                    bot_scope=scope,
                    external_id=external_group,
                    mapping_kind=MAPPING_GROUP,
                    anchor=real_group,
                )
                refreshed_group = store.get_group(scope, external_group)
                store.record_gsk_sync(
                    bot_scope=scope,
                    external_id=external_group,
                    mapping_kind=MAPPING_GROUP,
                    canonical_id=real_group,
                    local_version=(
                        refreshed_group.version if refreshed_group else pair.group.version
                    ),
                )
            current = store.get_verified_pair(scope, external_user, external_group)
            if (
                current is None
                or current.personal.version < pair.personal.version
                or current.group.version < pair.group.version
            ):
                raise QbindStorageError("verified pair changed during GSK synchronization")
            return current
        except Exception as error:
            if partial_risk:
                # No safe compensation exists without type=5 readback or a reliable delete contract.
                try:
                    get_store().mark_group_conflict(
                        bot_scope=scope,
                        virtual_group_id=external_group,
                        error=(
                            "GSK pair synchronization failed or is unknown; "
                            "explicit reconciliation is required"
                        ),
                        expected_version=pair.group.version,
                    )
                except Exception:
                    logger.exception("partial GSK pair failure could not be persisted locally")
            if isinstance(
                error, (BindingConflictError, GensokyoMappingError, QbindStorageError)
            ):
                raise
            raise GensokyoMappingError(
                "GSK verified-pair mapping result is unknown; explicit reconciliation is required",
                retryable=True,
            ) from error


def _reconcile_tail_note(scope: str, canonical: str) -> str:
    """#81：远端同步类回执附对账柄——bot scope/canonical 各留尾 4 位掩码，
    双库或双 scope 出现分歧时肉眼可辨，报障直接带这行。"""

    scope_tail = str(scope)[-4:] or "----"
    canonical_tail = str(canonical)[-4:] or "----"
    return f"\n> 对账柄：scope …{scope_tail}，绑定目标 …{canonical_tail}"


class _DirectPassRollbackFailedError(QbindStorageError):
    """n-b：直通生效写了行后回滚失败——回执不得再称「数据没有改动」，
    必须指向对账。该行已打 direct_pass_rollback_failed 审计标记。"""


async def _direct_pass_effectuate(
    scope: str, user_id: str, candidate: str, operation_id: str
) -> str:
    """非邮箱模式当场生效的原语（#85 n-a）：confirm 直通段与 bind 的
    declared 同值分支共用，不复制逻辑。

    declare→verify（qbind:direct-pass）→远端同步（政策③失败标 sync_pending）。
    n-b：verify 前置异常回滚本段写入的行；回滚自身失败打审计标记并抛
    _DirectPassRollbackFailedError。返回成功回执文本。
    """

    store = get_store()
    declared_here = False
    try:
        record = store.get_personal(scope, user_id)
        if record is None or record.binding_status == PERSONAL_REVOKED:
            store.declare_personal(
                bot_scope=scope,
                external_user_id=user_id,
                canonical_user_id=candidate,
                bound_by_user_id=user_id,
                verification_source="qbind:direct-pass",
                operation_id=operation_id,
            )
            declared_here = True
        store.verify_personal(
            bot_scope=scope,
            external_user_id=user_id,
            verified_by=user_id,
            verification_source="qbind:direct-pass",
            operation_id=operation_id,
        )
    except (BindingConflictError, QbindStorageError):
        if declared_here:
            try:
                store.revert_personal_declaration(
                    bot_scope=scope,
                    external_user_id=user_id,
                    canonical_user_id=candidate,
                    reason_code="direct_pass_rollback",
                    operation_id=operation_id,
                )
            except QbindStorageError:
                logger.exception("direct pass rollback failed; marking row for reconciliation")
                try:
                    store.mark_remote_sync_error(
                        bot_scope=scope,
                        external_id=user_id,
                        mapping_kind=MAPPING_PERSONAL,
                        reason_code="direct_pass_rollback_failed",
                        operation_id=operation_id,
                    )
                except QbindStorageError:
                    logger.exception("direct pass rollback marker failed")
                raise _DirectPassRollbackFailedError(
                    "direct_pass_rollback_failed"
                ) from None
        raise
    sync_note = ""
    try:
        await sync_verified_personal_mapping(scope, user_id)
    except (GensokyoMappingError, QbindStorageError):
        # 直通生效不等远端：本地 verified 保留，远端按政策③标 sync_pending。
        logger.exception("direct-pass binding remote sync failed")
        try:
            store.mark_remote_sync_error(
                bot_scope=scope,
                external_id=user_id,
                mapping_kind=MAPPING_PERSONAL,
                reason_code="sync_pending",
                operation_id=operation_id,
            )
        except QbindStorageError:
            logger.exception("direct-pass sync marker failed")
            sync_note = (
                "\n> 远端映射未同步，本地补记重试标记也失败；"
                "请 Bot 管理员执行：批量重同步用户映射 对账。"
            )
        else:
            sync_note = (
                "\n> 远端映射未同步，稍后自动重试；"
                "管理员也可执行：批量重同步用户映射。"
            )
    return (
        "### ✅ 已绑定并生效\n\n"
        f"> QQ `{candidate}` 已绑定到当前身份，立即可用"
        "（本部署未启用邮箱验证）。\n"
        "> 下一步：需要群绑定时，由群主/群管理员在群里发送 "
        "`qgbind <真实群号>`。"
        + sync_note
        + _reconcile_tail_note(scope, candidate)
    )


DIRECT_PASS_ROLLBACK_RECEIPT = (
    "### ❌ 直接生效未完成\n\n"
    "> 本地记录已经写入，但自动回退失败，绑定未生效。"
    "请 Bot 管理员执行：批量重同步用户映射 对账 处理后，"
    "重新发送 `qbind <QQ号>`。"
)


bind = on_command("qbind", priority=5, block=True)


async def _start_bind_code(scope: str, user_id: str, candidate: str) -> str:
    """发起个人绑定邮箱挑战，返回掩码邮箱；失败异常上抛由命令层处理。"""

    _, masked = await start_email_challenge(
        purpose="personal_bind",
        bot_scope=scope,
        actor_user_id=user_id,
        external_user_id=user_id,
        candidate_id=candidate,
        qq_number=candidate,
    )
    return masked


def _takeover_notice_line(scope: str, user_id: str) -> str:
    """C-15：被顶替者下一次走 qbind 流程时被动告知（replacement 审计命中）。"""

    try:
        events = get_store().get_replacement_events(
            bot_scope=scope, old_external_user_id=user_id, limit=1
        )
    except QbindStorageError:
        logger.warning("reason_code=takeover_notice_read_failed")
        return ""
    if not events:
        return ""
    date = str(events[0].created_at)[:10]
    return (
        f"\n> ℹ️ 你的绑定已于 {date} 经邮箱验证转移到另一会话身份。"
        "如非本人操作请联系 Bot 管理员。"
    )


@bind.handle()
async def bind_handler(
    event: MessageEvent, bot: Bot, arg: Message = CommandArg()
):
    scope, user_id = _scope_user(event)
    if not scope or not user_id:
        await bind.finish(_reply("### ❌ 无法发起绑定\n\n> 无法确定当前 Bot 身份，未创建绑定请求。"))
    wait = _check_rate_limit(f"{scope}:{user_id}")
    if wait:
        await bind.finish(_reply(f"### ⏱ 操作过于频繁\n\n> 请 {wait} 秒后再试。"))
    candidate = arg.extract_plain_text().strip()
    if not candidate:
        await bind.finish(
            _reply(
                "### ❌ 缺少 QQ 号\n\n> 格式：`qbind <你的QQ号>`\n"
                "> 手动输入和确认只会产生声明，不代表独立验证所有权。"
            )
        )
    error = _validate_qq(candidate)
    if error:
        await bind.finish(
            _reply(
                f"### ❌ 绑定失败\n\n> {error}",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    try:
        current = get_store().get_personal(scope, user_id)
        if current and current.binding_status in {
            PERSONAL_DECLARED,
            PERSONAL_VERIFIED,
            PERSONAL_UNBIND_PENDING,
        }:
            if (
                current.canonical_user_id == candidate
                and current.binding_status == PERSONAL_VERIFIED
            ):
                try:
                    await sync_verified_personal_mapping(scope, user_id)
                except GensokyoMappingMissingError:
                    logger.exception(
                        "verified personal mapping sync found no Gensokyo virtual identity record"
                    )
                    await bind.finish(
                        _reply(
                            "### ⚠️ 远端缺少会话身份记录\n\n"
                            "> 远端映射中找不到当前会话对应的虚拟身份记录，可能已随会话或服务重启回收，本次无法建立映射。\n"
                            "> 请在群内或私聊中正常发送一条消息后再试；持续失败请联系管理员。",
                            _personal_action_buttons(user_id),
                        )
                    )
                except BindingConflictError:
                    logger.exception(
                        "verified personal mapping sync hit a cross-bot mapping conflict"
                    )
                    await bind.finish(
                        _reply(
                            "### ❌ 个人映射冲突\n\n"
                            "> 检测到与当前请求不一致的个人映射，未更新远端或本地身份，请联系管理员对账。",
                            _personal_action_buttons(user_id),
                        )
                    )
                except (GensokyoMappingError, QbindStorageError):
                    logger.exception("verified personal mapping sync failed")
                    await bind.finish(
                        _reply(
                            "### ❌ 远端用户映射同步失败\n\n"
                            "> 当前个人身份未报告同步成功，请稍后重试或联系管理员对账。",
                            _personal_action_buttons(user_id),
                        )
                    )
                await bind.finish(
                    _reply(
                        "### ✅ 远端用户映射已同步\n\n"
                        "> 当前个人绑定状态未更改。"
                        + _reconcile_tail_note(scope, candidate),
                        _personal_action_buttons(user_id),
                    )
                )
            if current.binding_status == PERSONAL_VERIFIED:
                # C-05：给出口、动词开头，不再提「渲染的按钮/管理员对账流程」。
                masked_current = _mask_qq(current.canonical_user_id or "")
                await bind.finish(
                    _reply(
                        "### ℹ️ 你已绑定 QQ " + masked_current + "\n\n"
                        "> 想换一个号：先 `qunbind` 解绑（2 步），"
                        "或直接发 `qbind <新QQ>` 走接管验证。",
                        _personal_action_buttons(user_id),
                    )
                )
            if (
                email_verification_required()
                and current.binding_status == PERSONAL_DECLARED
                and current.canonical_user_id == candidate
            ):
                try:
                    _assert_personal_mapping_consistent(user_id, candidate)
                except BindingConflictError:
                    logger.exception(
                        "declared personal mapping is inconsistent with another bot"
                    )
                    await bind.finish(
                        _reply(
                            "### ❌ 个人映射冲突\n\n"
                            "> 检测到其他 Bot 的有效个人绑定与当前请求不一致，未更新映射或本地身份。",
                            _personal_action_buttons(user_id),
                        )
                    )
                try:
                    _, masked = await start_email_challenge(
                        purpose="personal_bind",
                        bot_scope=scope,
                        actor_user_id=user_id,
                        external_user_id=user_id,
                        candidate_id=candidate,
                        qq_number=candidate,
                    )
                except (MailConfigurationError, MailDeliveryError):
                    # C-12：配置键名/投递细节只进日志，不透出用户面。
                    logger.exception("personal QQ email verification code delivery failed")
                    await bind.finish(
                        _reply(
                            "### ❌ 验证码邮件发送失败\n\n"
                            "> 邮件服务未就绪（配置或投递失败），"
                            "本次没有改动任何数据。已通知 Bot 管理员。",
                            _personal_action_buttons(user_id),
                        )
                    )
                await bind.finish(
                    _reply(
                        # C-04：重发码卡片口径。
                        "### 📩 新验证码已发到绑定 QQ 的邮箱\n\n"
                        f"> 收件邮箱：`{_masked_for_display(masked)}`\n"
                        "> 收到后发 `qbindcode <6位验证码>` 就行；10 分钟内有效。",
                        _personal_email_code_buttons(user_id),
                    )
                )
            if (
                current.binding_status == PERSONAL_DECLARED
                and current.canonical_user_id == candidate
            ):
                if email_verification_required():
                    await bind.finish(
                        _reply(
                            "### ℹ️ 当前个人身份仍为声明状态\n\n"
                            "> 声明尚未同步到远端；发送 `qbindcode <6位验证码>` "
                            "完成邮箱验证后自动可用。",
                            _personal_action_buttons(user_id),
                        )
                    )
                # n-a：非邮箱模式当场直通生效（与 confirm 直通段同原语），
                # 不再承诺「重新发送 qbind 即可生效」的假路径。
                pending = get_store().find_confirmation(
                    request_kind="personal_bind",
                    bot_scope=scope,
                    actor_user_id=user_id,
                    external_user_id=user_id,
                )
                op_id = (
                    pending.request_id
                    if pending is not None and pending.status == REQUEST_PENDING
                    else "qbind-resend"
                )
                try:
                    receipt = await _direct_pass_effectuate(
                        scope, user_id, candidate, op_id
                    )
                except _DirectPassRollbackFailedError:
                    logger.error(
                        "QBind bind direct pass incomplete; "
                        "reason_code=direct_pass_rollback_failed"
                    )
                    receipt = DIRECT_PASS_ROLLBACK_RECEIPT
                except BindingConflictError:
                    logger.exception("bind direct pass hit a mapping conflict")
                    receipt = (
                        "### ❌ 这个 QQ 号与现有绑定冲突，未能生效\n\n"
                        "> 请核对填写的 QQ；也可以先 `qunbind` 解绑再重绑。"
                    )
                except QbindStorageError:
                    logger.exception("bind direct pass save failed")
                    receipt = (
                        "### ❌ 直接生效失败\n\n> 请稍后重试；持续失败请让 Bot 管理员查看运行日志。"
                    )
                if (
                    pending is not None
                    and pending.status == REQUEST_PENDING
                    and "已绑定并生效" in receipt
                ):
                    get_store().complete_confirmation(
                        pending.request_id, result_code="direct_verified"
                    )
                await bind.finish(
                    _reply(receipt, _personal_action_buttons(user_id))
                )
            if current.binding_status == PERSONAL_UNBIND_PENDING:
                await bind.finish(
                    _reply(
                        "### ⏳ 个人绑定正在解绑\n\n"
                        "> 解绑流程完成前不会创建新的绑定请求。\n"
                        "> 要重新绑定的话，请稍后重试或联系管理员。",
                        _personal_action_buttons(user_id),
                    )
                )
            await bind.finish(
                _reply(
                    "### ⏳ 当前已有待审核声明\n\n"
                    "> 当前 Bot 下已有一条待验证的个人声明。\n"
                    "> 完成可信审核前不会自动合并档案；要撤销就发 `qunbind`。",
                    _personal_action_buttons(user_id),
                )
            )
        takeover_pending = False
        if email_verification_required():
            plan = rebind.plan_takeover(
                get_store(),
                bot_scope=scope,
                user_id=user_id,
                candidate=candidate,
                email_required=True,
            )
            if plan.kind == rebind.TAKEOVER_BLOCKED:
                logger.warning(
                    "QBind bind refused takeover; reason_code=bind.takeover_blocked_%s",
                    plan.blocked_reason,
                )
                await bind.finish(
                    _reply(
                        "### ❌ QQ 号绑定冲突：该 QQ 号正被其他会话身份占用\n\n"
                        "> 占用方当前状态不可接管；请等待对方完成验证，"
                        "或把本条转给 Bot 管理员处理。",
                        _personal_action_buttons(user_id),
                    )
                )
            if plan.kind == rebind.TAKEOVER_NO_TAKERS:
                # 两拍化：无占用直接发码，不再经过 confirm_bind。
                try:
                    _assert_personal_mapping_consistent(user_id, candidate)
                except BindingConflictError:
                    logger.warning(
                        "QBind bind rejected; reason_code=bind.cross_bot_conflict_precheck"
                    )
                    await bind.finish(
                        _reply(
                            "### ❌ 个人映射冲突\n\n"
                            "> 检测到其他 Bot 的有效个人绑定与当前请求不一致，"
                            "未更新映射或本地身份。",
                            _personal_action_buttons(user_id),
                        )
                    )
                try:
                    masked = await _start_bind_code(scope, user_id, candidate)
                except (MailConfigurationError, MailDeliveryError):
                    logger.exception(
                        "QBind bind code send failed; reason_code=binding.code_send_failed"
                    )
                    await bind.finish(
                        _reply(
                            "### ❌ 验证码邮件发送失败\n\n"
                            "> 本次没有改动任何数据。已通知 Bot 管理员。",
                            _personal_action_buttons(user_id, include_unbind=False),
                        )
                    )
                await bind.finish(
                    _reply(
                        "### 📩 验证码已发到绑定 QQ 的邮箱\n\n"
                        f"> 收件邮箱：`{_masked_for_display(masked)}`\n"
                        "> 收到后发 `qbindcode <6位验证码>` 就能生效；10 分钟内有效。"
                        + _takeover_notice_line(scope, user_id),
                        _personal_email_code_buttons(user_id),
                    )
                )
            takeover_pending = plan.kind == rebind.TAKEOVER_ALLOWED
        request = get_store().create_confirmation(
            request_kind="personal_bind",
            bot_scope=scope,
            actor_user_id=user_id,
            external_user_id=user_id,
            candidate_id=candidate,
            expected_version=current.version if current else None,
            ttl_seconds=120,
        )
    except QbindStorageError:
        logger.exception("personal binding request could not be persisted")
        await bind.finish(
            _reply(
                "### ❌ 绑定请求未保存\n\n"
                "> 本次没有改动任何数据，请稍后重试；持续失败请联系 Bot 管理员。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    await bind.finish(
        _reply(
            (
                # C-13：占用场景的接管确认卡（按钮动词开头）。
                "### ⚠️ 该 QQ 已绑在另一身份上\n\n"
                f"> 待接管 QQ：`{candidate}`\n\n"
                "> 确认后进入邮箱验证：验证码发到该 QQ 的邮箱，"
                "验证通过即自动转移到当前身份（原绑定会被撤销并留审计）。\n"
                "> ⏰ 请求两分钟内有效。"
            )
            if takeover_pending
            else (
                "### ⚠️ 确认个人身份声明\n\n"
                f"> 待声明 QQ：`{candidate}`\n\n"
                "> 确认后会将此 QQ 号保存到当前 Bot 的 QBind 本地映射，供后台业务使用。"
                "这属于本人声明，不代表已完成所有权核验；后续可通过安全审核提升状态。\n"
                "> ⏰ 请求两分钟内有效。"
            )
            + _takeover_notice_line(scope, user_id),
            [
                [
                    {
                        "render_data.label": "✅ 开始接管验证"
                        if takeover_pending
                        else "✅ 确认声明",
                        "action.data": f"confirm_bind {request.request_id}",
                        "action.enter": True,
                        "action.permission.type": 0,
                        "action.permission.specify_user_ids": [user_id],
                    },
                    {
                        "render_data.label": "❌ 取消",
                        "action.data": f"cancel_bind {request.request_id}",
                        "action.enter": True,
                        "action.permission.type": 0,
                        "action.permission.specify_user_ids": [user_id],
                    },
                ]
            ],
        )
    )


confirm = on_command("confirm_bind", priority=5, block=True)


@confirm.handle()
async def confirm_handler(
    event: MessageEvent, bot: Bot, arg: Message = CommandArg()
):
    scope, user_id = _scope_user(event)
    token = arg.extract_plain_text().strip() or None
    if token and not re.fullmatch(r"[0-9a-f]{32}", token):
        await confirm.finish(
            _reply(
                "### ❌ 确认失败\n\n> 确认令牌格式不正确，请使用原消息中的按钮。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    try:
        request = _personal_request(
            kind="personal_bind", scope=scope, user_id=user_id, token=token
        )
    except PermissionError:
        # 归属判定的英文异常串只进日志；用户面直陈+下一步。
        logger.exception("confirm_bind request ownership check failed")
        await confirm.finish(
            _reply(
                "### ❌ 确认失败\n\n"
                "> 这个确认请求不是你在当前 Bot 下发起的，不能替你确认。"
                "请重新发送 `qbind <QQ号>`，或使用自己收到的确认按钮。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    if request is None:
        await confirm.finish(
            _reply(
                "### ❌ 没有待确认请求\n\n> 没有属于当前 Bot/用户的待确认请求。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    if request.status != REQUEST_PENDING:
        await confirm.finish(
            _reply(_request_message(request), _personal_action_buttons(user_id))
        )
    if request.expires_at <= time.time():
        expired = get_store().complete_confirmation(
            request.request_id, result_code="expired", status=REQUEST_EXPIRED
        )
        await confirm.finish(
            _reply(_request_message(expired or request), _personal_action_buttons(user_id, include_unbind=False))
        )

    current = get_store().get_personal(scope, user_id)
    if request.expected_version is not None:
        if current is None or current.version != request.expected_version:
            logger.warning(
                "QBind confirmation rejected; "
                "reason_code=confirm_bind.expected_version_mismatch"
            )
            failed = get_store().complete_confirmation(
                request.request_id,
                result_code="conflict",
                status=REQUEST_FAILED,
                error="personal binding changed while confirmation was pending",
            )
            await confirm.finish(
                _reply(_request_message(failed or request), _personal_action_buttons(user_id))
            )
    elif current is not None and current.binding_status in {
        PERSONAL_DECLARED,
        PERSONAL_VERIFIED,
        PERSONAL_UNBIND_PENDING,
    }:
        logger.warning(
            "QBind confirmation rejected; "
            "reason_code=confirm_bind.active_binding_exists"
        )
        failed = get_store().complete_confirmation(
            request.request_id,
            result_code="conflict",
            status=REQUEST_FAILED,
            error="personal binding already exists",
        )
        await confirm.finish(
            _reply(_request_message(failed or request), _personal_action_buttons(user_id))
        )

    candidate = request.candidate_id or ""
    existing_owners = get_store().list_active_personal_by_canonical(scope, candidate)
    foreign_owners = [
        owner
        for owner in existing_owners
        if owner.external_user_id != user_id
    ]
    if foreign_owners:
        logger.warning(
            "QBind confirmation hit an existing canonical owner; "
            "reason_code=confirm_bind.canonical_owner_exists"
        )
        plan = rebind.plan_takeover(
            get_store(),
            bot_scope=scope,
            user_id=user_id,
            candidate=candidate,
            email_required=email_verification_required(),
        )
        if plan.kind != rebind.TAKEOVER_ALLOWED:
            reason = plan.blocked_reason or "blocked"
            get_store().complete_confirmation(
                request.request_id,
                result_code="conflict",
                status=REQUEST_FAILED,
                error=f"takeover blocked: {reason}",
            )
            if reason == "legacy_declaration_mode":
                await confirm.finish(
                    _reply(
                        "### ❌ QQ 号绑定冲突：该 QQ 号已被其他会话身份绑定\n\n"
                        "> 当前部署为本地声明模式，需要启用 QQ 邮箱认证后，"
                        "才能通过邮箱验证证明归属并转移绑定。\n"
                        "> 如急需处理，请联系 Bot 管理员对账。",
                        _personal_action_buttons(user_id),
                    )
                )
            await confirm.finish(
                _reply(
                    "### ❌ QQ 号绑定冲突：该 QQ 号正被其他会话身份占用\n\n"
                    "> 占用方当前状态不可接管；请等待对方完成验证，"
                    "或把本条转给 Bot 管理员处理。",
                    _personal_action_buttons(user_id),
                )
            )
        # 邮箱证明与首绑同凭据：验证通过后由 qbindcode 编排自动转移；
        # 旧行撤销与远端清理的审计链落在 replacement_events。
        try:
            masked = await _start_bind_code(scope, user_id, candidate)
        except (MailConfigurationError, MailDeliveryError):
            logger.exception(
                "QBind takeover code send failed; reason_code=binding.code_send_failed"
            )
            get_store().complete_confirmation(
                request.request_id,
                result_code="failed",
                status=REQUEST_FAILED,
                error="email_send_failed",
            )
            await confirm.finish(
                _reply(
                    "### ❌ 验证码邮件发送失败\n\n"
                    "> 本次没有改动任何数据。已通知 Bot 管理员。",
                    _personal_action_buttons(user_id, include_unbind=False),
                )
            )
        get_store().complete_confirmation(
            request.request_id, result_code="email_pending"
        )
        await confirm.finish(
            _reply(
                "### 📩 该 QQ 号已有绑定记录，需验证归属\n\n"
                f"> 验证码已发送至：`{_masked_for_display(masked)}`\n"
                "> 该 QQ 号当前绑定在另一个会话身份上；"
                "完成邮箱验证后会自动转移到当前身份。\n"
                "> 请发送 `qbindcode <6位验证码>` 完成验证，有效期 10 分钟。",
                _personal_email_code_buttons(user_id),
            )
        )
    try:
        _assert_personal_mapping_consistent(user_id, candidate)
    except BindingConflictError:
        logger.warning(
            "QBind confirmation rejected; "
            "reason_code=confirm_bind.cross_bot_mapping_inconsistent"
        )
        failed = get_store().complete_confirmation(
            request.request_id,
            result_code="conflict",
            status=REQUEST_FAILED,
            error=_PERSONAL_MAPPING_CONFLICT,
        )
        await confirm.finish(
            _reply(
                "### ❌ QQ 号绑定冲突（个人映射冲突）：本次个人绑定未完成\n\n"
                "> 检测到其他 Bot 的有效个人绑定与当前请求不一致，未更新映射或本地身份。",
                _personal_action_buttons(user_id),
            )
        )
    if email_verification_required():
        try:
            masked = await _start_bind_code(scope, user_id, candidate)
        except (MailConfigurationError, MailDeliveryError):
            logger.exception(
                "QBind confirmation code send failed; reason_code=binding.code_send_failed"
            )
            get_store().complete_confirmation(
                request.request_id,
                result_code="failed",
                status=REQUEST_FAILED,
                error="email_send_failed",
            )
            await confirm.finish(
                _reply(
                    "### ❌ 验证码邮件发送失败\n\n"
                    "> 本次没有改动任何数据。已通知 Bot 管理员。",
                    _personal_action_buttons(user_id, include_unbind=False),
                )
            )
        get_store().complete_confirmation(
            request.request_id, result_code="email_pending"
        )
        await confirm.finish(
            _reply(
                "### 📩 QQ 邮箱验证已发起\n\n"
                f"> 验证码已发送至：`{_masked_for_display(masked)}`\n"
                "> 请发送 `qbindcode <6位验证码>` 完成个人绑定。\n"
                "> 验证码有效期为 10 分钟，最多可尝试 5 次。",
                _personal_email_code_buttons(user_id),
            )
        )
    # #83：邮箱模式未启用（缺配置自动回退或显式关闭）→ confirm 直通生效。
    # 任何环节不发码、不索要 qbindcode；缺 code_secret 也不会到达 mail 层。
    try:
        receipt = await _direct_pass_effectuate(
            scope, user_id, candidate, request.request_id
        )
    except _DirectPassRollbackFailedError:
        # n-b：行已写入但回退失败——不再谎称「数据没有改动」，给对账出口。
        logger.error(
            "QBind direct pass incomplete; reason_code=direct_pass_rollback_failed"
        )
        get_store().complete_confirmation(
            request.request_id,
            result_code="failed",
            status=REQUEST_FAILED,
            error="direct_pass_rollback_failed",
        )
        await confirm.finish(
            _reply(
                DIRECT_PASS_ROLLBACK_RECEIPT,
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    except (BindingConflictError, QbindStorageError) as error:
        if isinstance(error, BindingConflictError):
            logger.warning(
                "QBind confirmation rejected; "
                "reason_code=confirm_bind.local_binding_conflict"
            )
        logger.exception("QBind local mapping save failed")
        failed = get_store().complete_confirmation(
            request.request_id,
            result_code="conflict" if isinstance(error, BindingConflictError) else "failed",
            status=REQUEST_FAILED,
            error=str(error),
        )
        await confirm.finish(
            _reply(_request_message(failed or request), _personal_action_buttons(user_id))
        )
    get_store().complete_confirmation(
        request.request_id, result_code="direct_verified"
    )
    # 直通已生效=绑定确定成功：补「绑定成功」遥测。与 qbindcode 邮箱路径的三个
    # 上报点互斥——本路径不发码，qbindcode 处理器不可能对同一绑定再计数。
    await _su_record(
        "绑定成功",
        trigger_user=user_id,
        trigger_group=getattr(event, "group_id", None),
    )
    await confirm.finish(
        _reply(receipt, _personal_action_buttons(user_id))
    )


personal_mapping_resync = on_command(
    "批量重同步用户映射", permission=SUPERUSER, priority=1, block=True
)


@personal_mapping_resync.handle()
async def handle_personal_mapping_resync(
    bot: Bot, matcher: Matcher, args: Message = CommandArg()
) -> None:
    """Preview by default; append 执行 to perform one explicit serial batch.

    追加「对账」输出快照 diff 四桶，「对账 执行」补清远端残留——这是文案里
    指引管理员使用的唯一对账入口（消灭 C1 死胡同）。
    """

    mode = " ".join(str(args).split())
    if mode in {"对账", "对账 执行"}:
        await _handle_reconciliation(matcher, execute=mode == "对账 执行")
        return
    execute = mode == "执行"
    eligible_statuses = {PERSONAL_VERIFIED}
    if config.batch_resync_eligibility() == "verified_plus_declared":
        eligible_statuses.add(PERSONAL_DECLARED)
    try:
        records = get_store().list_active_personal_bindings()
        guard_records = get_store().list_locally_resolvable_personal_bindings()
    except Exception:
        logger.error("Batch personal mapping resync could not read local records")
        await matcher.finish("批量重同步未执行：无法读取本地绑定记录。")

    # type=5 has no Bot scope: conflicting targets for a virtual ID are unsafe.
    conflicts = _personal_mapping_conflicts(guard_records)
    if conflicts:
        await matcher.finish(
            f"批量重同步已中止：发现 {len(conflicts)} 个跨 Bot 映射冲突；未调用远端接口。"
        )

    eligible_records = [
        record
        for record in records
        if record.canonical_user_id and record.binding_status in eligible_statuses
    ]
    # type=5 无 Bot scope：同一 (virtual→real) 远端写操作只执行一次。
    preview_pairs_by_op: dict[tuple[str, str], tuple[str, str]] = {}
    for record in eligible_records:
        preview_pairs_by_op.setdefault(
            (record.external_user_id, record.canonical_user_id),
            (record.bot_scope, record.external_user_id),
        )
    unique_pairs = list(preview_pairs_by_op.values())
    skipped = len(eligible_records) - len(unique_pairs)
    if not execute:
        await matcher.finish(
            f"预览：待同步 {len(unique_pairs)} 条个人映射，重复跳过 {skipped} 条。"
            "确认后发送：批量重同步用户映射 执行。群组映射不受影响。"
            "要核对远端残留的话，发送：批量重同步用户映射 对账。"
        )

    # Re-read immediately before the first write so preview-time state is never reused.
    try:
        records = get_store().list_active_personal_bindings()
        guard_records = get_store().list_locally_resolvable_personal_bindings()
    except Exception:
        logger.error("Batch personal mapping resync revalidation failed")
        await matcher.finish("批量重同步未执行：重新校验本地记录失败。")
    conflicts = _personal_mapping_conflicts(guard_records)
    if conflicts:
        await matcher.finish(
            f"批量重同步已中止：重新校验发现 {len(conflicts)} 个映射冲突；未调用远端接口。"
        )
    eligible_records = [
        record
        for record in records
        if record.canonical_user_id and record.binding_status in eligible_statuses
    ]
    # type=5 无 Bot scope：同一 (virtual→real) 远端写操作只执行一次。
    pairs_by_remote_op: dict[tuple[str, str], tuple[str, str]] = {}
    for record in eligible_records:
        pairs_by_remote_op.setdefault(
            (record.external_user_id, record.canonical_user_id),
            (record.bot_scope, record.external_user_id),
        )
    unique_pairs = list(pairs_by_remote_op.values())
    skipped = len(eligible_records) - len(unique_pairs)
    succeeded = failed = ledger_skipped = 0
    for scope, virtual_user_id in unique_pairs:
        try:
            # M-3：台账（gsk_sync_state）已匹配的行走 sync 内部 fast-path 时并不
            # 校验远端真实状态——不能计「成功」；此处显式分列计数与原因。
            record = get_store().get_personal(scope, virtual_user_id)
            state = (
                get_store().get_gsk_sync(scope, virtual_user_id, MAPPING_PERSONAL)
                if record is not None
                else None
            )
            if (
                record is not None
                and state is not None
                and state.canonical_id == record.canonical_user_id
                and state.local_version == record.version
            ):
                ledger_skipped += 1
                continue
            await sync_verified_personal_mapping(scope, virtual_user_id)
            succeeded += 1
        except Exception:
            failed += 1
            logger.error("Batch personal mapping resync record failed")
    await matcher.finish(
        f"批量重同步完成：成功 {succeeded} 条，失败 {failed} 条，"
        f"重复跳过 {skipped} 条，台账已记跳过 {ledger_skipped} 条"
        "（表示台账对得上、这次没有再探远端；想看远端真实情况，用『对账』比对快照）。"
        + ("失败项未自动重试，请管理员评估后再决定。" if failed else "")
    )


async def _handle_reconciliation(matcher: Matcher, *, execute: bool) -> None:
    """对账双拍：type=19 快照 diff 四桶；「执行」逐残留行按锚置零并留审计。"""

    client = _mapping_client
    fetch = getattr(client, "fetch_snapshot", None)
    entries: Optional[list[dict[str, Any]]] = None
    if callable(fetch):
        try:
            entries = rebind.normalize_snapshot(await fetch())
        except GensokyoMappingError:
            logger.warning("reason_code=reconcile_snapshot_unavailable")
    if entries is None:
        # 特性降级：快照不可用（服务未启动或旧版本），不谎报对账结果。
        await matcher.finish(
            "映射对账未执行：远端快照暂不可用（服务未启动或版本过旧）。"
            "请确认远端映射服务后重发：批量重同步用户映射 对账。"
        )
    report = rebind.build_reconcile_report(get_store(), entries)
    lines = [
        "映射对账："
        f"一致 {report['consistent']} 条；锚点漂移 {len(report['drift'])} 条；"
        f"远端残留 {len(report['residual'])} 条；待探测 {len(report['missing'])} 条；"
        f"共锚半态 {len(report['shared_anchor'])} 组。"
        f"（快照条目 {report['snapshot_total']}）"
    ]
    for bucket in ("shared_anchor", "drift", "missing"):
        for line in report[bucket][:5]:
            lines.append(f"- {line}")
    residual = report["residual"]
    if not execute:
        if residual:
            lines.append(
                "残留样例：" + "；".join(item["label"] for item in residual[:3])
            )
        lines.append("要补清残留就发送：批量重同步用户映射 对账 执行。")
        await matcher.finish("\n".join(lines))
    cleared = refused = shared_skipped = 0
    async with _PERSONAL_MAPPING_WRITE_LOCK:
        # m-6：对账执行的置零与顶替/解绑链同一把写锁，杜绝清理中被人接管。
        for item in residual:
            # N-5-1：shared 旗标是锁前算的，await 序列里可能已有新主绑回同锚——
            # 锁内逐条重跑守卫，第 2+ 条按窗口内最新状态复查。
            if rebind.anchor_shared(get_store(), anchor=item["anchor"]):
                shared_skipped += 1
                continue
            outcome = await rebind.release_remote(
                client,
                anchor=item["anchor"],
                kind=item.get("kind", MAPPING_PERSONAL),
            )
            result_code = "cleared" if outcome == rebind.RELEASE_CLEANED else outcome
            cleared += 1 if outcome == rebind.RELEASE_CLEANED else 0
            refused += 0 if outcome == rebind.RELEASE_CLEANED else 1
            try:
                get_store().record_reconcile_action(
                    bot_scope=str(item.get("bot_scope") or "reconcile"),
                    external_id=str(item.get("external_user_id") or item["anchor"]),
                    canonical_id=str(item["anchor"]),
                    result_code=result_code,
                    mapping_kind=item.get("kind", MAPPING_PERSONAL),
                )
            except QbindStorageError:
                logger.warning("reason_code=reconcile_audit_failed")
    summary = f"对账执行完成：补清 {cleared} 条，未清 {refused} 条"
    if shared_skipped:
        # N-3：不给「分锚/先跑对账」这种守卫下必然空转的指引。
        summary += (
            f"，共锚跳过 {shared_skipped} 条（仍有生效共有人；"
            "共有人撤销后再执行一次本命令）"
        )
    if refused:
        summary += "；未清的包括远端清理开关未开、服务端拒绝，详见审计 personal/group .reconciled"
    await matcher.finish(summary + "；结果已写入审计日志。")


qbind_audit = on_command(
    "qbindaudit", permission=SUPERUSER, priority=5, block=True
)


@qbind_audit.handle()
async def handle_qbind_audit(matcher: Matcher, args: Message = CommandArg()) -> None:
    """SU 顶替审计查询：按 canonical QQ 串 replacement 链（含远端去向）。"""

    requested = " ".join(str(args).split())
    if not requested.isdigit():
        await matcher.finish("用法：qbindaudit <QQ号>；查询该 QQ 的顶替审计链。")
    try:
        events = get_store().get_replacement_events(
            bot_scope=None, canonical_user_id=requested, limit=10
        )
    except QbindStorageError:
        logger.error("qbindaudit could not read replacement events")
        await matcher.finish("审计查询失败：无法读取本地数据库。")
    if not events:
        await matcher.finish(f"未找到与 QQ {requested} 相关的顶替审计记录。")
    lines = [f"QQ {requested} 顶替审计（最近 {len(events)} 条，新→旧）："]
    for event in events:
        lines.append(
            f"- {event.created_at} 虚拟 {event.old_external_user_id}"
            f"（{event.old_binding_status}）→ 虚拟 {event.new_external_user_id}"
            f"｜远端 {event.remote_action or '-'}"
            f"｜凭据 {event.email_challenge_id or '-'}"
        )
    await matcher.finish("\n".join(lines))


async def _sync_personal_locked_now(scope: str, external_id: str) -> PersonalBinding:
    """已持锁的同步入口：重读当前 verified 行再执行锚感知 type=5 迁移。"""

    store = get_store()
    record = store.get_personal(scope, external_id)
    if (
        record is None
        or record.binding_status != PERSONAL_VERIFIED
        or not record.canonical_user_id
    ):
        raise QbindStorageError("personal mapping is not locally verified")
    return await _sync_personal_mapping_locked(store, scope, external_id, record)


async def _link_personal_email_alias(
    store: QbindStore,
    scope: str,
    user_id: str,
    candidate: str,
    verified: PersonalBinding,
    challenge_id: str,
    verified_retry: bool,
) -> PersonalBinding:
    """verified 后补 candidate 事件键别名；顶替场景（仍有他人 active 行）不建别名。"""

    other_owners = [
        owner
        for owner in store.list_active_personal_by_canonical(scope, candidate)
        if owner.external_user_id != user_id
    ]
    if other_owners:
        logger.info(
            "personal canonical taken over by email proof (source=%s)",
            verified.verification_source,
        )
        return verified
    get_store().assert_verified_personal_alias_available(
        bot_scope=scope,
        external_user_id=candidate,
        canonical_user_id=candidate,
        source_external_user_id=user_id,
        email_challenge_id=challenge_id,
        source_expected_version=verified.version,
        require_unique_challenge=verified_retry,
        reject_revoked_target=True,
    )
    try:
        return store.link_verified_personal(
            bot_scope=scope,
            external_user_id=candidate,
            canonical_user_id=candidate,
            bound_by_user_id=user_id,
            verified_by=user_id,
            verification_source="qbind:qq_email_alias",
            operation_id=challenge_id,
            source_external_user_id=user_id,
            email_challenge_id=challenge_id,
            source_expected_version=verified.version,
            require_unique_challenge=verified_retry,
            reject_revoked_target=True,
        )
    except Exception as error:
        raise _PostMappingAliasError(
            "Gensokyo mapping succeeded but local alias persistence failed"
        ) from error


async def _finalize_personal_email_binding(
    scope: str,
    user_id: str,
    candidate: str,
    challenge_id: str,
    *,
    verified_retry: bool,
) -> tuple[PersonalBinding, str]:
    """邮箱通过后的落库编排：预检→（顶替 | declare→verify→sync）+补偿。

    返回 ``(binding, outcome)``，outcome ∈ verified / sync_pending /
    takeover / takeover_sync_pending；冲突路径撤销本次刚写入的 declared 行
    （修复 #17/#18：收据与库态不再矛盾）。
    """

    async with _PERSONAL_MAPPING_WRITE_LOCK:
        store = get_store()
        current = store.get_personal(scope, user_id)
        declared_here = False
        if verified_retry:
            if (
                current is None
                or current.binding_status != PERSONAL_VERIFIED
                or current.canonical_user_id != candidate
            ):
                raise QbindStorageError(
                    "verified email retry source is no longer a matching verified binding"
                )
        else:
            # 预检（不写库）：跨 Bot 一致性与接管裁决先行。
            # The exact QQ-mail challenge is the ownership proof; type=5 success is not.
            _assert_personal_mapping_consistent(user_id, candidate)
            plan = rebind.plan_takeover(
                store,
                bot_scope=scope,
                user_id=user_id,
                candidate=candidate,
                email_required=True,
            )
            if plan.kind == rebind.TAKEOVER_BLOCKED:
                raise BindingConflictError(
                    "qbind_takeover_blocked:" + (plan.blocked_reason or "blocked")
                )
            if plan.kind == rebind.TAKEOVER_ALLOWED:
                result = await rebind.execute_takeover(
                    store,
                    _mapping_client,
                    bot_scope=scope,
                    new_external_user_id=user_id,
                    canonical_user_id=candidate,
                    email_challenge_id=challenge_id,
                    operation_id=challenge_id,
                    takers=plan.takers,
                    sync_write=lambda: _sync_personal_locked_now(scope, user_id),
                    # M-2：把预检读到的新行版本透传给 transfer 做乐观锁；
                    # 行不存在时传 0，任何在 await 窗口内出现/改动的行都判为冲突。
                    expected_version=(
                        current.version if current is not None else 0
                    ),
                )
                if result.kind == "remote_refused":
                    raise _TakeoverRemoteRefusedError(
                        result.reason_code or "gsk_release_refused"
                    )
                outcome = (
                    "takeover_sync_pending"
                    if result.kind == "sync_pending"
                    else "takeover_deferred"
                    if result.reason_code == "remote_deferred"
                    else "takeover"
                )
                return result.binding, outcome
            if current is None or current.binding_status == PERSONAL_REVOKED:
                current = store.declare_personal(
                    bot_scope=scope,
                    external_user_id=user_id,
                    canonical_user_id=candidate,
                    bound_by_user_id=user_id,
                    verification_source="qbind:qq_email",
                    operation_id=challenge_id,
                    allow_verified_canonical_reuse=True,
                )
                declared_here = True
            elif current.canonical_user_id != candidate:
                raise BindingConflictError(
                    "current personal QQ differs from email challenge"
                )
            if current.binding_status not in {PERSONAL_DECLARED, PERSONAL_VERIFIED}:
                raise QbindStorageError(
                    f"personal binding cannot be email-verified from {current.binding_status}"
                )
        try:
            if config.sync_failure_keeps_verified():
                # 政策③：先 verified，远端失败保留本地生效 + sync_pending 可重试。
                verified = store.verify_personal(
                    bot_scope=scope,
                    external_user_id=user_id,
                    verified_by=user_id,
                    verification_source="qbind:qq_email",
                    operation_id=challenge_id,
                )
                try:
                    await _sync_personal_locked_now(scope, user_id)
                except GensokyoMappingMissingError:
                    raise
                except GensokyoMappingError:
                    store.mark_remote_sync_error(
                        bot_scope=scope,
                        external_id=user_id,
                        mapping_kind=MAPPING_PERSONAL,
                        reason_code="sync_pending",
                        operation_id=challenge_id,
                    )
                    return verified, "sync_pending"
            else:
                await _sync_personal_locked_now(scope, user_id)
                verified = store.verify_personal(
                    bot_scope=scope,
                    external_user_id=user_id,
                    verified_by=user_id,
                    verification_source="qbind:qq_email",
                    operation_id=challenge_id,
                )
            linked = await _link_personal_email_alias(
                store, scope, user_id, candidate, verified, challenge_id, verified_retry
            )
            return linked, "verified"
        except (BindingConflictError, GensokyoMappingError, QbindStorageError):
            if declared_here:
                # 本次 finalize 刚声明的行必须随失败一起撤销（修复 #17 遗留行）。
                store.revert_personal_declaration(
                    bot_scope=scope,
                    external_user_id=user_id,
                    canonical_user_id=candidate,
                    reason_code="finalize_conflict_rollback",
                    operation_id=challenge_id,
                )
            raise


qbindcode = on_command("qbindcode", priority=5, block=True)


@qbindcode.handle()
async def qbindcode_handler(
    event: MessageEvent, arg: Message = CommandArg()
):
    scope, user_id = _scope_user(event)
    if not email_verification_required():
        await qbindcode.finish(
            _reply(
                "### ℹ️ QQ 邮箱认证未启用\n\n"
                "> 当前部署仍使用本地声明模式；管理员可配置 `QBIND_EMAIL_REQUIRED=true` 后启用邮箱认证。"
            )
        )
    code = arg.extract_plain_text().strip()
    if not re.fullmatch(r"\d{6}", code):
        await qbindcode.finish(
            _reply(
                "### ❌ 验证码格式不正确\n\n> 请发送邮件中的 6 位数字验证码，例如：`qbindcode 123456`。",
                _personal_email_code_buttons(user_id),
            )
        )
    current = get_store().get_personal(scope, user_id)
    challenge = get_store().find_email_challenge(
        purpose="personal_bind",
        bot_scope=scope,
        actor_user_id=user_id,
        external_user_id=user_id,
    )
    if (
        challenge is None
        and current is not None
        and current.binding_status == PERSONAL_VERIFIED
        and current.canonical_user_id
    ):
        retry_challenge = get_store().find_verified_email_challenge(
            purpose="personal_bind",
            bot_scope=scope,
            actor_user_id=user_id,
            external_user_id=user_id,
            candidate_id=current.canonical_user_id,
        )
        if (
            retry_challenge is not None
            and retry_challenge.candidate_id == current.canonical_user_id
        ):
            challenge = retry_challenge
    if challenge is None:
        await qbindcode.finish(
            _reply(
                "### ❌ 没有待验证的 QQ 邮箱请求\n\n"
                "> 请先发送 `qbind <你的QQ号>` 发起个人绑定。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    candidate = challenge.candidate_id
    if not candidate or _validate_qq(candidate) is not None:
        await qbindcode.finish(
            _reply(
                "### ❌ QQ 邮箱认证请求无效\n\n"
                "> 认证请求缺少可验证的 QQ 候选，未更新绑定或映射。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    verified_retry = (
        challenge.status == "verified"
        and current is not None
        and current.binding_status == PERSONAL_VERIFIED
        and current.canonical_user_id == candidate
    )
    if challenge.status == "verified" and not verified_retry:
        await qbindcode.finish(
            _reply(
                "### ❌ 已验证请求不能用于当前身份\n\n"
                "> 请先发送 `qbind <你的QQ号>` 获取新的邮箱验证码；旧请求的验证结果挪不到新身份上。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    if not verified_retry:
        wait = _check_rate_limit(f"email:{scope}:{user_id}")
        if wait:
            await qbindcode.finish(
                _reply(
                    f"### ⏱ 操作过于频繁\n\n> 请 {wait} 秒后再试。",
                    _personal_email_code_buttons(user_id),
                )
            )
    if verified_retry:
        attempt = None
    else:
        try:
            attempt = get_store().verify_email_challenge(
                challenge.challenge_id,
                code_digest(
                    challenge.challenge_id, code, _email_service.config.code_secret
                ),
            )
        except MailConfigurationError:
            # 密钥缺失属部署事故：拒验并留审计线索，不透出配置细节。
            logger.error("reason_code=binding.code_refused secret_unconfigured")
            await qbindcode.finish(
                _reply(
                    "### ❌ 本次操作未完成\n\n"
                    "> 邮箱认证服务未正确配置，已通知 Bot 管理员；数据未改动。",
                    _personal_action_buttons(user_id, include_unbind=False),
                )
            )
    if attempt is not None and not attempt.accepted:
        # C-11：给动作出口。
        message = {
            "invalid_code": "验证码不对，再输一次，或发 `qbind` 重新收一封。",
            "max_attempts": "验证码尝试次数已用完，请重新发起绑定。",
            "expired": "验证码已过期，请重新发起绑定。",
            "canceled": "验证码请求已失效，请重新发起绑定。",
        }.get(attempt.reason, "当前验证码请求不可用，请重新发起绑定。")
        await qbindcode.finish(
            _reply(
                f"### ❌ QQ 邮箱验证失败\n\n> {message}",
                _personal_email_code_buttons(user_id),
            )
        )


    try:
        verified, outcome = await _finalize_personal_email_binding(
            scope, user_id, candidate, challenge.challenge_id,
            verified_retry=verified_retry,
        )
    except _PostMappingAliasError:
        logger.exception("Personal email mapping succeeded but alias persistence failed")
        await qbindcode.finish(
            _reply(
                "### ⚠️ 远端映射已确认，但本地事件别名未保存\n\n"
                "> 为保持安全，当前事件身份尚未放行；请联系 Bot 管理员恢复，"
                "系统不会自动回退或清除映射。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    except _TakeoverRemoteRefusedError:
        # C-07：远端拒绝顶替，验证码仍有效。
        logger.error("Personal takeover refused by remote mapping service")
        await qbindcode.finish(
            _reply(
                "### ❌ 这次转移没执行\n\n"
                "> 远端映射服务拒绝了本次清理请求。你的验证码仍然有效，"
                "管理员处理后可直接重发 `qbindcode`。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    except rebind.TakeoverCompensationError:
        # m-4：本地事务已回滚，但远端复位未全部成功——禁用「没有改动任何数据」口径。
        logger.error("Takeover compensation restore failed; reconciliation required")
        await qbindcode.finish(
            _reply(
                "### ⚠️ 本次接管已中止，本地状态已回滚\n\n"
                "> 但远端映射的复位尝试未全部成功，可能存在待核对的残留。"
                "请 Bot 管理员执行：批量重同步用户映射 对账；"
                "本验证码已失效，处理完成后重新发起 `qbind`。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    except BindingConflictError:
        # C-06：不再直吐内部枚举，给出可执行的下一步。
        logger.exception("QQ email verification hit a personal mapping conflict")
        await qbindcode.finish(
            _reply(
                "### ❌ 这个 QQ 号已绑定在另一个 Bot/会话身份上\n\n"
                "> 本次没有改动任何数据。请确认 QQ 是否填对；确需转移，"
                "发给该身份的使用者验证，或管理员执行：批量重同步用户映射 对账。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    except QbindStorageError:
        logger.exception("QQ email verification could not finalize personal binding")
        await qbindcode.finish(
            _reply(
                "### ❌ 邮箱验证未完成\n\n"
                "> 本地绑定尚未完成验证；请稍后重试或联系 Bot 管理员。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    except GensokyoMappingError:
        logger.error("Personal mapping sync after email verification failed")
        if config.sync_failure_keeps_verified():
            # C-08：政策③保留本地 verified，可重试。
            failure_receipt = (
                "### ⚠️ 本地验证已通过（绑定已可用）\n\n"
                "> 远端映射同步失败，稍后自动重试；"
                "管理员也可执行：批量重同步用户映射。"
                + _reconcile_tail_note(scope, candidate)
            )
        else:
            # m-2：政策③关闭时本次已回滚——不得谎报「本地已验证」。
            failure_receipt = (
                "### ⚠️ 本地已记录，远端同步失败待重试\n\n"
                "> 本次绑定未报告为成功（当前部署为同步失败不保留已验证状态）；"
                "可稍后重发 `qbindcode`，持续失败请联系 Bot 管理员。"
            )
        await qbindcode.finish(
            _reply(
                failure_receipt,
                _personal_action_buttons(user_id),
            )
        )
    except Exception:
        # C-14：状态未知不谎报。
        logger.exception("Personal email binding finalization failed unexpectedly")
        await qbindcode.finish(
            _reply(
                "### ❌ 本次操作未完成，数据未改动\n\n"
                "> 可直接重发 `qbindcode` 重试；连续失败请联系 Bot 管理员并附本条时间。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    if outcome in {"takeover", "takeover_sync_pending", "takeover_deferred"}:
        # C-09：顶替成功回执（掩码 + 审计声明）；远端未完成时补 C-02 尾句。
        await _su_record(
            "顶替成功",
            trigger_user=user_id,
            trigger_group=getattr(event, "group_id", None),
        )
        if outcome == "takeover_sync_pending":
            takeover_tail = (
                "\n> ⚠️ 远端映射暂未同步完成，不影响新绑定；"
                "管理员可用『批量重同步用户映射 对账』补清。"
            )
        elif outcome == "takeover_deferred":
            takeover_tail = (
                "\n> ⚠️ 旧身份的远端残留本次未自动清理"
                "（与其他身份共享远端锚，或清理开关未开），不影响新绑定；"
                "管理员可用『批量重同步用户映射 对账』处理。"
            )
        else:
            takeover_tail = ""
        await qbindcode.finish(
            _reply(
                "### ✅ 转移完成\n\n"
                f"> 已把 QQ {_mask_qq(candidate)} 的绑定转移到当前身份"
                "（原绑定已撤销，凭邮箱验证完成，操作已留审计）。"
                + takeover_tail
                # n-c：sync_pending/deferred 回执同样带柄，对账时可直接比对。
                + _reconcile_tail_note(scope, candidate),
                _personal_action_buttons(user_id),
            )
        )
    if outcome == "sync_pending":
        await qbindcode.finish(
            _reply(
                "### ⚠️ 本地验证已通过（绑定已可用）\n\n"
                f"> 已验证 QQ：{_mask_qq(str(verified.canonical_user_id or candidate))}\n"
                "> 远端映射同步失败，稍后自动重试；"
                "管理员也可执行：批量重同步用户映射。"
                + _reconcile_tail_note(scope, candidate),
                _personal_action_buttons(user_id),
            )
        )
    await _su_record(
        "绑定成功",
        trigger_user=user_id,
        trigger_group=getattr(event, "group_id", None),
    )
    await qbindcode.finish(
        _reply(
            "### ✅ 个人 QQ 绑定已完成邮箱认证\n\n"
            f"> 已验证 QQ：`{verified.canonical_user_id}`\n"
            "> 远端映射已同步。后续群绑定必须由这个 QQ 对应的群主/群管理员邮箱完成。"
            + _reconcile_tail_note(scope, candidate),
            _personal_action_buttons(user_id),
        )
    )


# ---------------------------------------------------------------------------
# Personal SUPERUSER verification
# ---------------------------------------------------------------------------

qbindverify = on_command("qbindverify", permission=SUPERUSER, priority=5, block=True)

_PERSONAL_VERIFY_SOURCE = "qbind:superuser"


@qbindverify.handle()
async def qbindverify_handler(event: MessageEvent, arg: Message = CommandArg()):
    """Promote one declared personal binding to verified as a Bot SUPERUSER.

    This is the operator-controlled verification source for deployments
    without SMTP.  It only raises the status: the bound QQ is read and reported,
    never rewritten, so it cannot be used to move a binding to another account.
    """

    scope = str(getattr(event, "self_id", "")).strip()
    operator = str(event.get_user_id())
    requested = arg.extract_plain_text().strip()
    invalid = (
        _validate_qq(requested)
        if requested
        else "请输入要验证的 QQ 号或虚拟账号 ID。"
    )
    if invalid:
        await qbindverify.finish(
            _reply(
                "### ❌ 参数格式不正确\n\n"
                "> 用法：`qbindverify <QQ号>` 或 `qbindverify <虚拟账号ID>`\n"
                f"> {invalid}"
            )
        )
    candidates = []
    try:
        store = get_store()
        current = store.get_personal(scope, requested)
        if current is None:
            # The parameter is documented as a QQ number, but the record is
            # keyed by the session account.  Fall back to the canonical value
            # only when it names exactly one active record.
            candidates = store.list_active_personal_by_canonical(scope, requested)
            if len(candidates) == 1:
                current = candidates[0]
    except Exception:
        logger.exception("superuser personal verification could not read the binding")
        await qbindverify.finish(
            _reply(
                "### ⚠️ 个人绑定暂不可用\n\n"
                "> QBind 本地状态读取失败，本次未修改任何绑定。"
            )
        )
    if current is None and len(candidates) > 1:
        externals = "、".join(f"`{row.external_user_id}`" for row in candidates)
        await qbindverify.finish(
            _reply(
                "### ❌ 绑定 QQ 对应多个虚拟账号\n\n"
                f"> 绑定 QQ `{requested}` 命中 {len(candidates)} 条生效记录，"
                "无法确定要验证哪一个。\n"
                f"> 候选虚拟账号：{externals}\n"
                "> 请改用 `qbindverify <虚拟账号ID>` 重发。"
            )
        )
    if current is None or not current.canonical_user_id:
        await qbindverify.finish(
            _reply(
                "### ❌ 该 QQ 尚无个人绑定\n\n"
                f"> 请让对方先发送 `qbind {requested}` 完成个人声明，再由管理员验证。",
                _personal_action_buttons(requested, include_unbind=False),
            )
        )
    external_id = current.external_user_id
    canonical_id = current.canonical_user_id
    if current.binding_status == PERSONAL_VERIFIED:
        await qbindverify.finish(
            _reply(
                "### ℹ️ 该个人绑定已经是已验证状态\n\n"
                f"> 外部账号：`{external_id}`\n"
                f"> 绑定 QQ：`{canonical_id}`\n"
                "> 不用重复验证。",
                _personal_action_buttons(external_id, include_unbind=False),
            )
        )
    if current.binding_status != PERSONAL_DECLARED:
        await qbindverify.finish(
            _reply(
                "### ❌ 当前个人绑定状态不可验证\n\n"
                f"> 外部账号：`{external_id}`\n"
                f"> 绑定 QQ：`{canonical_id}`\n"
                f"> 当前状态：`{current.binding_status}`\n"
                "> 该指令只把已声明的个人绑定推进为已验证。",
                _personal_action_buttons(external_id, include_unbind=False),
            )
        )
    try:
        verified = approve_personal_binding(
            self_id=scope,
            user_id=external_id,
            verified_by=operator,
            verification_source=_PERSONAL_VERIFY_SOURCE,
            expected_version=current.version,
        )
    except BindingVersionConflictError:
        await qbindverify.finish(
            _reply(
                "### ⚠️ 个人绑定在验证前已被修改\n\n"
                f"> 外部账号：`{external_id}`\n"
                "> 该记录在本次操作期间被重新声明或验证，本次未改动任何绑定。\n"
                "> 请重新查询当前绑定后再试。",
                _personal_action_buttons(external_id, include_unbind=False),
            )
        )
    except QbindStorageError:
        # 存储异常串只进日志；用户面给下一步动作。
        logger.exception("superuser personal verification could not be saved")
        await qbindverify.finish(
            _reply(
                "### ❌ 个人绑定验证失败\n\n"
                "> 这条绑定记录当前无法推进验证，未改动任何记录。"
                "请核对 `qbindverify` 参数指向的记录状态后重试；"
                "持续失败请让 Bot 管理员查看运行日志。",
                _personal_action_buttons(external_id, include_unbind=False),
            )
        )
    # Identities only: never log the bound canonical value or message bodies.
    logger.info(
        "QBind personal binding verified by superuser: external=%s source=%s",
        external_id,
        _PERSONAL_VERIFY_SOURCE,
    )

    notes: List[str] = []
    try:
        await sync_verified_personal_mapping(scope, external_id)
    except BindingConflictError:
        # A retry cannot fix a cross-Bot inconsistency; it needs reconciliation.
        logger.exception(
            "superuser personal verification succeeded but GSK personal mapping conflicts"
        )
        notes.append(
            "远端映射存在跨 Bot 冲突，需人工对账；本地已验证状态已保留，远端映射未改动。"
        )
    except Exception:
        # The local promotion is authoritative and must survive a remote
        # outage; GSK being down is an environment problem, not a failed order.
        logger.exception(
            "superuser personal verification succeeded but GSK personal sync failed"
        )
        notes.append("本地已验证，远端个人映射同步失败；可稍后重试，本地状态已保留。")

    group_id = str(getattr(event, "group_id", "") or "").strip()
    if group_id:
        try:
            group = get_store().get_group(scope, group_id)
        except Exception:
            logger.exception(
                "superuser personal verification could not read the current group"
            )
            group = None
            notes.append(
                "本地已验证，但当前群绑定状态读取失败，未尝试远端成对映射同步。"
            )
        if group is not None and group.binding_status == GROUP_VERIFIED:
            try:
                await sync_verified_pair(scope, external_id, group_id)
            except Exception:
                logger.exception(
                    "superuser personal verification succeeded but GSK pair sync failed"
                )
                notes.append("远端成对映射同步失败；本地已验证状态已保留。")

    body = (
        "### ✅ 个人绑定已验证\n\n"
        f"> 外部账号：`{verified.external_user_id}`\n"
        f"> 绑定 QQ：`{verified.canonical_user_id}`\n"
        f"> 操作人：`{operator}`\n"
        "> 只会把已声明的个人绑定标成已验证；不改动绑定的 QQ 号，也不等同于本人邮箱认证。"
    )
    for note in notes:
        body += f"\n> ⚠️ {note}"
    await qbindverify.finish(
        _reply(
            body,
            _personal_action_buttons(external_id, include_unbind=False)
            + _group_status_buttons(),
        )
    )


cancel_cmd = on_command("cancel_bind", priority=5, block=True)


@cancel_cmd.handle()
async def cancel_handler(event: MessageEvent, arg: Message = CommandArg()):
    scope, user_id = _scope_user(event)
    token = arg.extract_plain_text().strip() or None
    try:
        request = _personal_request(
            kind="personal_bind", scope=scope, user_id=user_id, token=token
        )
    except PermissionError:
        logger.exception("cancel_bind request ownership check failed")
        await cancel_cmd.finish(
            _reply(
                "### ❌ 取消失败\n\n"
                "> 这个请求不是你在当前 Bot 下发起的，不能替你取消。"
                "可重新发送 `qbind` 或 `qunbind` 查看当前状态。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    if request is None:
        await cancel_cmd.finish(
            _reply(
                "### ❌ 没有可取消的绑定请求\n\n> 当前 Bot/用户没有可取消的绑定请求。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    canceled = get_store().cancel_confirmation(request.request_id)
    await cancel_cmd.finish(
        _reply(
            _request_message(canceled or request),
            _personal_action_buttons(user_id, include_unbind=False),
        )
    )


# ---------------------------------------------------------------------------
# Personal qunbind with ownership and recoverable backend state
# ---------------------------------------------------------------------------

unbind = on_command("qunbind", priority=5, block=True)


def _unbind_parts(value: str) -> tuple[Optional[str], Optional[str], bool]:
    parts = value.split()
    confirmed = bool(parts and parts[-1] == "确认")
    if confirmed:
        parts.pop()
    token = next((part for part in parts if re.fullmatch(r"[0-9a-f]{32}", part)), None)
    parts = [part for part in parts if part != token]
    requested = parts[0] if parts else None
    return requested, token, confirmed


async def _execute_personal_unbind(
    event: MessageEvent, request: ConfirmationRequest
) -> str:
    scope, user_id = _scope_user(event)
    if request.status != REQUEST_PENDING:
        return _request_message(request)
    current = get_store().get_personal(scope, user_id)
    if current is None or not current.canonical_user_id:
        completed = get_store().complete_confirmation(
            request.request_id, result_code="unbound"
        )
        return _request_message(completed or request)
    if (
        request.expected_version is not None
        and current.version != request.expected_version
        and current.binding_status != PERSONAL_UNBIND_PENDING
    ):
        failed = get_store().complete_confirmation(
            request.request_id,
            result_code="conflict",
            status=REQUEST_FAILED,
            error="personal binding changed while unbind was pending",
        )
        return _request_message(failed or request)
    if request.candidate_id != current.canonical_user_id:
        failed = get_store().complete_confirmation(
            request.request_id,
            result_code="conflict",
            status=REQUEST_FAILED,
            error="unbind target does not belong to the current user",
        )
        return _request_message(failed or request)
    try:
        get_store().mark_personal_unbind_pending(
            bot_scope=scope,
            external_user_id=user_id,
            operation_id=request.request_id,
        )
    except Exception as error:
        logger.exception("personal unbind could not enter local pending state")
        failed = get_store().update_confirmation_error(
            request.request_id, str(error), backend_unknown=False
        )
        return _request_message(failed or request)

    try:
        # M-2：本地撤销、共享锚守卫、远端清理与请求收口放在与顶替链同一把
        # 写锁窗口内——release_remote 的 await 期间不再有接管/换绑插队改行。
        async with _PERSONAL_MAPPING_WRITE_LOCK:
            store = get_store()
            record = store.get_personal(scope, user_id)
            if record is None or record.binding_status == PERSONAL_REVOKED:
                anchor = current.remote_anchor
            else:
                anchor = record.remote_anchor
            store.complete_personal_unbind(
                bot_scope=scope,
                external_user_id=user_id,
                operation_id=request.request_id,
            )
            if anchor is None:
                state = store.get_gsk_sync(scope, user_id, MAPPING_PERSONAL)
                if state is not None and state.canonical_id == current.canonical_user_id:
                    anchor = state.canonical_id
            shared = anchor is not None and rebind.anchor_shared(
                store, anchor=anchor, exclude=[(scope, user_id)]
            )
            if anchor is None:
                # 从未同步过远端：没有可清理的映射（E：文案=动作，不说空话）。
                outcome = "none"
            elif shared:
                # M-3：锚仍被其他生效行共享，置零会清掉共有人映射——不动远端。
                outcome = "shared"
            else:
                outcome = await rebind.release_remote(_mapping_client, anchor=anchor)
            store.complete_confirmation(request.request_id, result_code="unbound")
    except QbindStorageError as error:
        logger.exception("QBind local unbind completed but request finalization failed")
        failed = get_store().complete_confirmation(
            request.request_id,
            result_code="failed",
            status=REQUEST_FAILED,
            error=str(error),
        )
        return _request_message(failed or request)
    # 走到这里说明本地解绑已收口（complete_confirmation unbound），四种
    # 远端去向都算「解绑」成功；失败路径在上面已全部提前 return。
    await _su_record(
        "解绑",
        trigger_user=user_id,
        trigger_group=getattr(event, "group_id", None),
    )
    if outcome == rebind.RELEASE_CLEANED:
        return C_UNBOUND_CLEAN
    if outcome == rebind.RELEASE_DISABLED:
        # 开关未开（GSK 版本未确认，默认态）：不谎称「正在清理」。
        return C_UNBOUND_DEFERRED
    if outcome == "shared":
        return C_UNBOUND_SHARED
    if outcome == "none":
        return C_UNBOUND_NO_REMOTE
    return C_UNBOUND_RESIDUAL


@unbind.handle()
async def unbind_handler(
    event: MessageEvent, bot: Bot, arg: Message = CommandArg()
):
    scope, user_id = _scope_user(event)
    wait = _check_rate_limit(f"{scope}:{user_id}")
    if wait:
        await unbind.finish(_reply(f"### ⏱ 操作过于频繁\n\n> 请 {wait} 秒后再试。"))
    requested, token, confirmed = _unbind_parts(arg.extract_plain_text().strip())
    current = get_store().get_personal(scope, user_id)
    if current is None or not current.canonical_user_id:
        await unbind.finish(
            _reply(
                "### ❌ 没有个人绑定\n\n> 当前 Bot 下没有可解绑的个人绑定记录。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    if current.binding_status == PERSONAL_REVOKED:
        await unbind.finish(
            _reply(
                "### ℹ️ 个人绑定已撤销\n\n> 当前个人绑定已经是已撤销状态。",
                _personal_action_buttons(user_id, include_unbind=False),
            )
        )
    if requested and requested != current.canonical_user_id:
        await unbind.finish(
            _reply(
                "### ❌ 解绑目标不匹配\n\n"
                "> 解绑目标与当前用户自己的绑定记录不一致。\n"
                "> 不能通过输入他人的 QQ 号修改他人身份。",
                _personal_action_buttons(user_id),
            )
        )

    if not confirmed and not token:
        request = get_store().create_confirmation(
            request_kind="personal_unbind",
            bot_scope=scope,
            actor_user_id=user_id,
            external_user_id=user_id,
            candidate_id=current.canonical_user_id,
            expected_version=current.version,
            ttl_seconds=120,
        )
        await unbind.finish(
            _reply(
                "### ⚠️ 确认解绑\n\n"
                f"> 当前个人 QQ：`{current.canonical_user_id}`\n\n"
                "> 解绑只撤销当前用户自己的身份映射，不会删除跨群档案资产。\n"
                "> ⏰ 请求两分钟内有效。",
                [
                    [
                        {
                            "render_data.label": "⚠️ 确认解绑",
                            "action.data": f"qunbind {request.request_id} 确认",
                            "action.enter": True,
                            "action.permission.type": 0,
                            "action.permission.specify_user_ids": [user_id],
                        }
                    ]
                ],
            )
        )

    try:
        request = _personal_request(
            kind="personal_unbind", scope=scope, user_id=user_id, token=token
        )
    except PermissionError:
        logger.exception("unbind request ownership check failed")
        await unbind.finish(
            _reply(
                "### ❌ 解绑失败\n\n"
                "> 这个解绑请求不是你在当前 Bot 下发起的，不能替你执行。"
                "请重新发送 `qunbind`。",
                _personal_action_buttons(user_id),
            )
        )
    if request is None:
        await unbind.finish(
            _reply(
                "### ❌ 没有待确认解绑请求\n\n> 当前没有属于你的待确认解绑请求，请先发送 `qunbind`。",
                _personal_action_buttons(user_id),
            )
        )
    if request.status != REQUEST_PENDING:
        await unbind.finish(_reply(_request_message(request)))
    if request.expires_at <= time.time():
        expired = get_store().complete_confirmation(
            request.request_id, result_code="expired", status=REQUEST_EXPIRED
        )
        await unbind.finish(_reply(_request_message(expired or request)))
    result = await _execute_personal_unbind(event, request)
    await unbind.finish(
        _reply(result, _personal_action_buttons(user_id, include_unbind=False))
    )


# ---------------------------------------------------------------------------
# Help command
# ---------------------------------------------------------------------------

qbind_help = on_command("qbind帮助", priority=5, block=True)

# 指令表与 README「指令」一节同源；改动先改 README 再同步这里。
_HELP_SECTIONS = (
    (
        "个人",
        "qbind <QQ号> → qbindcode <验证码>；qunbind；cancel_bind；confirm_bind（仅旧模式）",
    ),
    (
        "群组",
        "qgbind <真实群号> → qgconfirm → qgcode；qgstatus；qgcancel；qgrebind；qgunbind",
    ),
    (
        "Bot 管理员",
        "qbindverify <QQ号>；qgverify [真实群号]；批量重同步用户映射 [执行|对账[ 执行]]；"
        "qbindaudit <QQ号>",
    ),
)


@qbind_help.handle()
async def qbind_help_handler(event: MessageEvent, matcher: Matcher) -> None:
    """紧凑帮助（≤15 行）；QBIND_HELP_IMAGE=on 时优先图片，渲染失败回退文本。"""

    lines = ["### 📘 QBind 命令一览"]
    for title, body in _HELP_SECTIONS:
        lines.append(f"> {title}：{body}")
    lines.append("> 个人绑定就两步：qbind 发码 → qbindcode 输码生效；旧绑定会自动接管。")
    text = "\n".join(lines)
    if config.help_image_enabled():
        try:
            htmlrender = require("nonebot_plugin_htmlrender")
            render = getattr(htmlrender, "get_pic_by_text", None)
            if callable(render):
                image = await render(text)
                if image:
                    await matcher.send(MessageSegment.image(image))
                    await matcher.finish("📘 上图为本机器人身份绑定指令一览。")
        except Exception:
            logger.warning("reason_code=help_image_fallback", exc_info=True)
    await matcher.finish(_reply(text))


# ---------------------------------------------------------------------------
# Plugin registration
# ---------------------------------------------------------------------------

driver = get_driver()


@driver.on_startup
async def _start_cleanup() -> None:
    asyncio.create_task(_cleanup_expired_pending())


_core = require("amia_core")
registry = _core.registry

SU_PLUGIN_ID = "Amia-plugin-qbind"
"""上报归属插件 id = nonebot 目录插件名（与 hook 路线口径同键，su 总览可对齐）。"""


async def _su_record(
    feature: str,
    *,
    delta: int = 1,
    trigger_user: object = None,
    trigger_group: object = None,
) -> None:
    """Phase B 显式遥测上报（Amia-plugin-Summary 设计 B6 统一代码段）。

    Provider 缺失 / 调用异常一律静默降级——遥测绝不影响绑定业务。
    """
    try:
        provider = registry.get_stats_provider("summary")
        if provider is None:
            return
        await _core.call_provider_safe(
            provider.record,
            feature=feature,
            plugin=SU_PLUGIN_ID,
            delta=delta,
            source="explicit",
            trigger_user=None if trigger_user is None else str(trigger_user),
            trigger_group=None if trigger_group is None else str(trigger_group),
        )
    except Exception as exc:  # noqa: BLE001 - 遥测失败绝不冒泡进业务
        logger.debug(f"[qbind] 遥测上报失败（忽略）: feature={feature!r} err={exc!r}")

from .identity import QbindIdentityResolver


@driver.on_startup
async def _register_identity_resolver() -> None:
    registry.register_identity_resolver(QbindIdentityResolver(), replace=True)


# Importing the module registers QGroupBind commands and public resolvers.
from .group import (  # noqa: E402
    GensokyoGroupVerifier,
    GroupIdentityResolution,
    GroupIdentityResolver,
    GroupVerificationAdapter,
    GroupVerificationContext,
    GroupVerificationResult,
    approve_group_binding,
    approve_group_binding_request,
    ensure_group_bound,
    get_group_binding_status,
    get_group_name,
    get_group_mapping_client,
    get_real_group,
    is_group_bound,
    resolve_group_identity,
    set_group_verifier,
    set_group_mapping_client,
)


async def resolve_context_identity(
    *,
    self_id: object,
    user_id: object,
    group_id: Optional[object] = None,
) -> dict[str, Optional[str]]:
    """Resolve user and optional group IDs in one call.

    The personal canonical field is ``None`` unless independently verified.
    In group context, both same-Bot personal and group bindings must be
    verified before either canonical ID is returned; a declaration alone is
    not sufficient.  Unknown IDs are never inferred from names, number ranges,
    group names, or values in another Bot namespace.
    """

    resolver = QbindIdentityResolver()
    return await resolver.resolve_context_identity(
        self_id=self_id, user_id=user_id, group_id=group_id
    )


def get_group_verifier():
    from .group import get_group_verifier as _get_group_verifier

    return _get_group_verifier()


__all__ = [
    "GroupIdentityResolution",
    "GroupIdentityResolver",
    "GroupVerificationAdapter",
    "GroupVerificationContext",
    "GroupVerificationResult",
    "GensokyoGroupVerifier",
    "QbindIdentityResolver",
    "approve_group_binding",
    "approve_group_binding_request",
    "approve_personal_binding",
    "approve_personal_alias",
    "configure_storage",
    "ensure_bound",
    "ensure_context_bound",
    "ensure_group_bound",
    "get_binding_status",
    "get_group_binding_status",
    "get_group_name",
    "get_group_mapping_client",
    "get_group_verifier",
    "get_group_members",
    "get_real_group",
    "get_real_qq",
    "get_store",
    "get_user_groups",
    "get_verified_pair",
    "get_verified_qq",
    "sync_verified_pair",
    "sync_verified_personal_mapping",
    "is_bound",
    "is_group_bound",
    "record_verified_membership",
    "resolve_context_identity",
    "resolve_group_identity",
    "set_group_verifier",
    "set_group_mapping_client",
    "set_mapping_client",
    "storage_health",
]

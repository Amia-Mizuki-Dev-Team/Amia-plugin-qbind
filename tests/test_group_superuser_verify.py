"""Coverage for the SUPERUSER trusted group verification command (``qgverify``).

The built-in ``GensokyoGroupVerifier`` only rejects inconsistent mappings and
never promotes a group, and the QQ-mail flow needs a working SMTP setup.  This
command is the operator-controlled verification source used without SMTP: it
promotes this group's *already declared* real group number, never rewrites it.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from nonebot import get_driver
from nonebot.adapters.onebot.v11 import (
    Adapter,
    Bot,
    GroupMessageEvent,
    PrivateMessageEvent,
)
from nonebot.adapters.onebot.v11.event import Event
from nonebot.message import handle_event
from nonebot.permission import SUPERUSER

from test_qbind import qbind
from test_acceptance_matrix import (
    AcceptanceBase,
    FakeEvent,
    PlainArg,
    capture_handler,
    run,
)
from src.plugins.qbind import group
from src.plugins.qbind.storage import (
    BindingConflictError,
    GROUP_PENDING_VERIFICATION,
    QbindStorageError,
    _digest,
)


SCOPE = "bot-a"
VIRTUAL = "virtual-group-7"
OTHER_VIRTUAL = "virtual-group-8"
REAL = "389876336"
OTHER_REAL = "389876337"
OPERATOR = "99887766"


REAL_GROUP_PAYLOAD = {
    "time": 1700000000,
    "self_id": 10000,
    "post_type": "message",
    "sub_type": "normal",
    "user_id": int(OPERATOR),
    "message_type": "group",
    "message_id": 1,
    "message": [{"type": "text", "data": {"text": "qgverify"}}],
    "raw_message": "qgverify",
    "font": 0,
    "sender": {
        "user_id": int(OPERATOR),
        "nickname": "operator",
        "card": "",
        "role": "owner",
    },
    "group_id": 123456789,
    "to_me": True,
}

REAL_PRIVATE_PAYLOAD = {
    "time": 1700000000,
    "self_id": 10000,
    "post_type": "message",
    "sub_type": "friend",
    "user_id": int(OPERATOR),
    "message_type": "private",
    "message_id": 2,
    "message": [{"type": "text", "data": {"text": "qgverify"}}],
    "raw_message": "qgverify",
    "font": 0,
    "sender": {"user_id": int(OPERATOR), "nickname": "operator"},
    "to_me": True,
}


def real_bot_and_events() -> tuple[Bot, GroupMessageEvent, PrivateMessageEvent]:
    """Build adapter-validated events so the gate sees real pydantic models."""

    driver = get_driver()
    adapter = Adapter(driver)
    bot = Bot(adapter, self_id="10000")
    group_event = adapter.json_to_event(REAL_GROUP_PAYLOAD)
    private_event = adapter.json_to_event(REAL_PRIVATE_PAYLOAD)
    assert isinstance(group_event, GroupMessageEvent)
    assert isinstance(private_event, PrivateMessageEvent)
    return bot, group_event, private_event


PIPELINE_SCOPE = "10000"
PIPELINE_GROUP = "123456789"


class CapturingBot(Bot):
    """A real adapter Bot whose ``send_msg`` calls are kept for assertions."""

    def __init__(self, adapter: Adapter, self_id: str):
        super().__init__(adapter, self_id)
        self.sent: list[str] = []

    async def call_api(self, api: str, **data):
        if api == "send_msg":
            self.sent.append(str(data.get("message", "")))
        return {"message_id": 1}


def pipeline_bot_and_event() -> tuple[CapturingBot, GroupMessageEvent]:
    """Build a bot/event pair for the real ``handle_event`` message pipeline."""

    driver = get_driver()
    adapter = Adapter(driver)
    payload = dict(REAL_GROUP_PAYLOAD)
    # The default command_start is ``/``: without it the TrieRule never parses
    # the command and the matcher would not run for reasons unrelated to QBind.
    payload["message"] = [{"type": "text", "data": {"text": "/qgverify"}}]
    payload["raw_message"] = "/qgverify"
    bot = CapturingBot(adapter, self_id=PIPELINE_SCOPE)
    event = adapter.json_to_event(payload)
    assert isinstance(event, GroupMessageEvent)
    return bot, event


class GateEvent(Event):
    """Minimal real adapter event: nonebot validates the ``event`` parameter."""

    user_id: str

    def get_user_id(self) -> str:
        return self.user_id

    def get_type(self) -> str:
        return "message"


class TestMatcherPermission(unittest.TestCase):
    """The gate must be the matcher permission, not a message-level refusal."""

    def setUp(self):
        self.driver = get_driver()
        self.original_superusers = self.driver.config.superusers
        self.bot = Bot(Adapter(self.driver), self_id="10000")
        self.event = GateEvent(
            time=0, self_id=10000, post_type="message", user_id=OPERATOR
        )

    def tearDown(self):
        self.driver.config.superusers = self.original_superusers

    def set_superusers(self, *user_ids: str):
        self.driver.config.superusers = {str(value) for value in user_ids}

    def test_non_superuser_never_reaches_the_handler(self):
        self.set_superusers()
        self.assertFalse(run(group.qgverify.check_perm(self.bot, self.event)))

    def test_superuser_passes_the_same_matcher_gate(self):
        self.set_superusers(OPERATOR)
        self.assertTrue(run(group.qgverify.check_perm(self.bot, self.event)))


class TestRealEventPermission(unittest.TestCase):
    """The gate must hold for real adapter events, not only for stub events."""

    def setUp(self):
        self.driver = get_driver()
        self.original_superusers = self.driver.config.superusers

    def tearDown(self):
        self.driver.config.superusers = self.original_superusers

    def test_group_owner_role_is_not_enough_to_pass_the_gate(self):
        self.driver.config.superusers = set()
        bot, group_event, _ = real_bot_and_events()

        self.assertEqual(group_event.sender.role, "owner")
        self.assertFalse(run(group.qgverify.check_perm(bot, group_event)))

    def test_real_superuser_group_event_passes_the_gate(self):
        self.driver.config.superusers = {OPERATOR}
        bot, group_event, _ = real_bot_and_events()

        self.assertTrue(run(group.qgverify.check_perm(bot, group_event)))


class SuperuserVerifyBase(AcceptanceBase):
    def store(self):
        return qbind.get_store()

    def declare(self, real_id: str = REAL):
        return self.store().declare_group(
            bot_scope=SCOPE,
            virtual_group_id=VIRTUAL,
            real_group_id=real_id,
            group_name="Superuser Verify",
            bound_by_user_id=OPERATOR,
            verification_source="test:declaration",
        )

    def operator_event(self, user_id: str = OPERATOR):
        return FakeEvent(user_id, group_id=VIRTUAL, role="owner")

    def invoke(self, event, value: str = ""):
        return run(
            capture_handler(
                group.qgverify, group.qgverify_handler, event, PlainArg(value)
            )
        )


class TestPrivateChatRefusal(SuperuserVerifyBase):
    """A private chat has no group context, so nothing may be verified there."""

    def test_private_chat_is_refused_before_any_write(self):
        self.declare()
        _, _, private_event = real_bot_and_events()
        verify_spy = MagicMock()

        with patch.object(self.store(), "verify_group", verify_spy):
            message = self.invoke(private_event)

        self.assertIn("只能在群聊中使用", message)
        verify_spy.assert_not_called()
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "declared")


class TestSuperuserVerify(SuperuserVerifyBase):
    def test_declared_group_is_promoted_with_superuser_provenance(self):
        self.declare()
        sync = AsyncMock()

        with patch.object(qbind, "sync_verified_pair", sync):
            message = self.invoke(self.operator_event())

        self.assertIn("群绑定已验证", message)
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "verified")
        self.assertEqual(record.verified_by, OPERATOR)
        self.assertEqual(record.verification_source, "qbind:superuser")
        sync.assert_awaited_once_with(SCOPE, OPERATOR, VIRTUAL)

    def test_already_verified_group_is_reported_without_a_second_write(self):
        self.declare()
        verified = self.store().verify_group(
            bot_scope=SCOPE,
            virtual_group_id=VIRTUAL,
            verified_by="previous-reviewer",
            verification_source="test:review",
        )
        calls = []
        original = self.store().verify_group

        def spy(**kwargs):
            calls.append(kwargs)
            return original(**kwargs)

        with patch.object(self.store(), "verify_group", side_effect=spy):
            message = self.invoke(self.operator_event())

        self.assertIn("本群已经验证通过", message)
        self.assertEqual(calls, [])
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.version, verified.version)
        self.assertEqual(record.verified_by, "previous-reviewer")

    def test_argument_that_disagrees_with_the_declared_number_is_refused(self):
        declared = self.declare()

        message = self.invoke(self.operator_event(), OTHER_REAL)

        self.assertIn("真实群号不一致", message)
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "declared")
        self.assertEqual(record.real_group_id, REAL)
        self.assertEqual(record.version, declared.version)

    def test_matching_argument_is_accepted(self):
        self.declare()

        with patch.object(qbind, "sync_verified_pair", AsyncMock()):
            message = self.invoke(self.operator_event(), REAL)

        self.assertIn("群绑定已验证", message)
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "verified")

    def test_real_number_claim_by_another_group_is_reported_without_a_write(self):
        declared = self.declare()

        # Defensive branch: the storage check plus the uq_group_active_real*
        # unique indexes make the race unreachable in the single-writer SQLite
        # path, so the conflict is injected instead of being reproduced.
        with patch.object(
            self.store(),
            "verify_group",
            side_effect=BindingConflictError("real group already claimed"),
        ):
            message = self.invoke(self.operator_event())

        self.assertIn("已被其他群占用", message)
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "declared")
        self.assertEqual(record.version, declared.version)

    def test_remote_pair_sync_failure_keeps_the_local_verification(self):
        self.declare()
        sync = AsyncMock(side_effect=RuntimeError("gsk unreachable"))

        with patch.object(qbind, "sync_verified_pair", sync):
            message = self.invoke(self.operator_event())

        self.assertIn("远端成对映射同步失败", message)
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "verified")
        self.assertEqual(record.verification_source, "qbind:superuser")

    def test_status_other_than_declared_or_pending_is_refused(self):
        self.declare()
        conflicted = self.store().mark_group_conflict(
            bot_scope=SCOPE,
            virtual_group_id=VIRTUAL,
            error="remote group already mapped elsewhere",
        )

        message = self.invoke(self.operator_event())

        self.assertIn("当前群绑定状态不可验证", message)
        self.assertIn("冲突，禁止自动覆盖", message)
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "conflict")
        self.assertEqual(record.version, conflicted.version)

    def test_group_without_a_declaration_is_pointed_at_qgbind(self):
        message = self.invoke(self.operator_event())

        self.assertIn("qgbind", message)
        self.assertIn("还没有声明真实群号", message)
        self.assertIsNone(self.store().get_group(SCOPE, VIRTUAL))

    def test_pending_verification_group_is_promoted_with_provenance(self):
        self.store().set_group_pending(
            bot_scope=SCOPE,
            virtual_group_id=VIRTUAL,
            real_group_id=REAL,
            group_name="Superuser Verify",
            bound_by_user_id=OPERATOR,
            verification_source="test:pending",
            binding_status=GROUP_PENDING_VERIFICATION,
        )

        with patch.object(qbind, "sync_verified_pair", AsyncMock()):
            message = self.invoke(self.operator_event())

        self.assertIn("群绑定已验证", message)
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "verified")
        self.assertEqual(record.verified_by, OPERATOR)
        self.assertEqual(record.verification_source, "qbind:superuser")

    def test_storage_failure_is_reported_without_claiming_success(self):
        declared = self.declare()
        sync = AsyncMock()

        with (
            patch.object(
                self.store(),
                "verify_group",
                side_effect=QbindStorageError("disk full"),
            ),
            patch.object(qbind, "sync_verified_pair", sync),
        ):
            message = self.invoke(self.operator_event())

        self.assertIn("群绑定验证失败", message)
        # 卫生批：存储异常串不再直吐用户面，只进日志。
        self.assertNotIn("disk full", message)
        self.assertIn("qgstatus", message)
        self.assertNotIn("群绑定已验证", message)
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "declared")
        self.assertEqual(record.version, declared.version)
        sync.assert_not_awaited()

    def test_local_pair_precondition_is_not_reported_as_a_remote_failure(self):
        # get_verified_pair() refuses before any HTTP call when the operator's
        # own binding is not verified, so the receipt must not blame GSK.
        self.declare()
        sync = AsyncMock(
            side_effect=QbindStorageError(
                "same-Bot personal and group bindings must both be verified"
            )
        )

        with patch.object(qbind, "sync_verified_pair", sync):
            message = self.invoke(self.operator_event())

        self.assertIn("未执行远端同步：操作者个人绑定尚未验证", message)
        self.assertNotIn("远端结果可能未知", message)
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "verified")

    def test_handler_verifies_the_snapshot_version_it_read(self):
        declared = self.declare()
        calls = []
        original = self.store().verify_group

        def spy(**kwargs):
            calls.append(kwargs)
            return original(**kwargs)

        with (
            patch.object(self.store(), "verify_group", side_effect=spy),
            patch.object(qbind, "sync_verified_pair", AsyncMock()),
        ):
            self.invoke(self.operator_event())

        self.assertEqual(calls[0]["expected_version"], declared.version)

    def test_stale_version_cannot_overwrite_a_changed_group_binding(self):
        declared = self.declare()
        with self.store()._transaction() as connection:
            connection.execute(
                """
                UPDATE group_bindings SET version = version + 1
                WHERE bot_scope = ? AND virtual_group_id = ?
                """,
                (SCOPE, VIRTUAL),
            )

        with self.assertRaises(QbindStorageError) as caught:
            self.store().verify_group(
                bot_scope=SCOPE,
                virtual_group_id=VIRTUAL,
                verified_by=OPERATOR,
                verification_source="qbind:superuser",
                expected_version=declared.version,
            )

        self.assertIn("version conflict", str(caught.exception))
        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.binding_status, "declared")
        self.assertEqual(record.version, declared.version + 1)
        self.assertIsNone(record.verified_at)
        self.assertEqual(
            [
                event
                for event in self.store().list_audit(limit=50)
                if event["event_type"] == "group.verified"
            ],
            [],
        )

    def test_verification_is_audited_with_the_superuser_as_actor(self):
        self.declare()

        with patch.object(qbind, "sync_verified_pair", AsyncMock()):
            self.invoke(self.operator_event())

        events = [
            event
            for event in self.store().list_audit(limit=50)
            if event["event_type"] == "group.verified"
        ]
        self.assertEqual(len(events), 1)
        event = events[0]
        # The audit table stores identities only as scope-salted digests; the
        # actor column must still hash to this SUPERUSER and no one else.
        self.assertEqual(event["actor_digest"], _digest(SCOPE, OPERATOR))
        self.assertEqual(event["subject_digest"], _digest(SCOPE, VIRTUAL))
        self.assertEqual(event["from_status"], "declared")
        self.assertEqual(event["to_status"], "verified")
        self.assertEqual(
            json.loads(event["details_json"])["verification_source"],
            "qbind:superuser",
        )

    def test_success_publishes_membership_for_the_operator(self):
        self.declare()
        sync = AsyncMock()
        publish = AsyncMock()

        with (
            patch.object(qbind, "sync_verified_pair", sync),
            patch.object(qbind, "_publish_verified_membership", publish),
        ):
            self.invoke(self.operator_event())

        sync.assert_awaited_once_with(SCOPE, OPERATOR, VIRTUAL)
        publish.assert_awaited_once()
        kwargs = publish.await_args.kwargs
        self.assertEqual(kwargs["self_id"], SCOPE)
        self.assertEqual(kwargs["group_id"], VIRTUAL)
        self.assertEqual(kwargs["user_id"], OPERATOR)
        self.assertEqual(kwargs["source"], "qbind.superuser_group_verified")


class TestSuperuserVerifySecurity(SuperuserVerifyBase):
    def test_verification_never_rewrites_the_declared_number(self):
        self.declare()

        with patch.object(qbind, "sync_verified_pair", AsyncMock()):
            self.invoke(self.operator_event(), REAL)

        record = self.store().get_group(SCOPE, VIRTUAL)
        self.assertEqual(record.real_group_id, REAL)
        self.assertEqual(record.bound_by_user_id, OPERATOR)

    def test_another_groups_verified_number_cannot_be_claimed_here(self):
        self.declare(REAL)
        self.store().verify_group(
            bot_scope=SCOPE,
            virtual_group_id=VIRTUAL,
            verified_by=OPERATOR,
            verification_source="test:owner",
        )
        other = self.store().set_group_pending(
            bot_scope=SCOPE,
            virtual_group_id=OTHER_VIRTUAL,
            real_group_id=OTHER_REAL,
            group_name="Other Group",
            bound_by_user_id=OPERATOR,
            verification_source="test:other",
        )

        message = self.invoke(
            FakeEvent(OPERATOR, group_id=OTHER_VIRTUAL, role="owner"), REAL
        )

        self.assertIn("真实群号不一致", message)
        record = self.store().get_group(SCOPE, OTHER_VIRTUAL)
        self.assertEqual(record.binding_status, other.binding_status)
        self.assertEqual(record.real_group_id, OTHER_REAL)
        self.assertEqual(record.version, other.version)

    def test_undeclared_group_cannot_invent_a_verified_binding(self):
        verify_spy = MagicMock()

        with patch.object(self.store(), "verify_group", verify_spy):
            message = self.invoke(self.operator_event(), REAL)

        self.assertIn("还没有声明真实群号", message)
        verify_spy.assert_not_called()
        self.assertIsNone(self.store().get_group(SCOPE, VIRTUAL))


class TestAccessGuardExemption(unittest.TestCase):
    """The identity guard runs at priority -1 and stops business commands.

    ``access_guard_handler`` returns early only for ``_BINDING_COMMANDS`` and
    ``_INFORMATION_COMMANDS``; every other recognised command is blocked unless
    the caller's personal binding and *this group's* verified binding both
    exist -- the exact state ``qgverify`` is meant to create.  A SUPERUSER-only
    verification command therefore has to be exempted, or the handler is
    unreachable through the real message pipeline.
    """

    def test_binding_command_set_exempts_qgverify(self):
        from src.plugins.qbind import _BINDING_COMMANDS

        self.assertIn("qgverify", _BINDING_COMMANDS)


class TestAccessGuardPipeline(AcceptanceBase):
    """Drive ``qgverify`` through ``nonebot.message.handle_event``.

    The permission tests above call the matcher in isolation; this class proves
    the priority -1 guard lets the command through to the handler, which is the
    regression that once left ``qgverify`` unreachable in real groups.
    """

    def setUp(self):
        super().setUp()
        self.driver = get_driver()
        self.original_superusers = self.driver.config.superusers
        self.driver.config.superusers = {OPERATOR}
        qbind.get_store().declare_group(
            bot_scope=PIPELINE_SCOPE,
            virtual_group_id=PIPELINE_GROUP,
            real_group_id=REAL,
            group_name="Pipeline Group",
            bound_by_user_id=OPERATOR,
            verification_source="test:declaration",
        )

    def tearDown(self):
        self.driver.config.superusers = self.original_superusers
        super().tearDown()

    def test_declared_group_superuser_qgverify_reaches_the_handler(self):
        bot, event = pipeline_bot_and_event()

        with (
            patch.object(qbind, "sync_verified_pair", AsyncMock()),
            patch.object(qbind, "_publish_verified_membership", AsyncMock()),
        ):
            run(handle_event(bot, event))

        record = qbind.get_store().get_group(PIPELINE_SCOPE, PIPELINE_GROUP)
        self.assertEqual(record.binding_status, "verified")
        self.assertEqual(record.verified_by, OPERATOR)
        self.assertEqual(record.verification_source, "qbind:superuser")
        self.assertTrue(
            any("群绑定已验证" in text for text in bot.sent),
            f"handler receipt missing from {bot.sent!r}",
        )


if __name__ == "__main__":
    unittest.main()

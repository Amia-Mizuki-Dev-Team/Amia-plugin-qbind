"""Independent acceptance for ``qbindverify``: gate, scope and boundaries.

These cases complement ``test_personal_superuser_verify`` with the behaviours
that decide whether the command is *safe* to expose: private-chat reach, the
non-leak of the access-guard exemption to non-SUPERUSERs, per-row targeting,
bot-scope isolation and the argument boundaries.
"""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from nonebot import get_driver
from nonebot.adapters.onebot.v11 import (
    Adapter,
    Bot,
    GroupMessageEvent,
    PrivateMessageEvent,
)
from nonebot.message import handle_event

from test_qbind import qbind
from test_acceptance_matrix import (
    AcceptanceBase,
    FakeBot,
    FakeEvent,
    FakeMatcher,
    PlainArg,
    capture_handler,
    parsed_command,
    run,
)
from src.plugins.qbind.storage import PERSONAL_DECLARED, PERSONAL_VERIFIED

SCOPE = "bot-a"
OTHER_SCOPE = "bot-b"
TARGET = "11223344"
OTHER_TARGET = "55667788"
OPERATOR = "99887766"
MEMBER = "66778899"
VIRTUAL_GROUP = "virtual-group-7"
REAL_GROUP = "389876336"

PIPELINE_SCOPE = "10000"
PIPELINE_GROUP = "123456789"
PIPELINE_TARGET = "11223344"


def _message_payload(user_id: str, text: str, *, group_id: str | None) -> dict:
    payload = {
        "time": 1700000000,
        "self_id": int(PIPELINE_SCOPE),
        "post_type": "message",
        "user_id": int(user_id),
        "message_id": 1,
        "message": [{"type": "text", "data": {"text": text}}],
        "raw_message": text,
        "font": 0,
        "to_me": True,
    }
    if group_id is not None:
        payload.update(
            {
                "sub_type": "normal",
                "message_type": "group",
                "group_id": int(group_id),
                "sender": {
                    "user_id": int(user_id),
                    "nickname": "sender",
                    "card": "",
                    "role": "member",
                },
            }
        )
    else:
        payload.update(
            {
                "sub_type": "friend",
                "message_type": "private",
                "sender": {
                    "user_id": int(user_id),
                    "nickname": "sender",
                    "sex": "unknown",
                    "age": 20,
                },
            }
        )
    return payload


def group_event(user_id: str, text: str) -> GroupMessageEvent:
    adapter = Adapter(get_driver())
    event = adapter.json_to_event(
        _message_payload(user_id, text, group_id=PIPELINE_GROUP)
    )
    assert isinstance(event, GroupMessageEvent)
    return event


def private_event(user_id: str, text: str) -> PrivateMessageEvent:
    adapter = Adapter(get_driver())
    event = adapter.json_to_event(_message_payload(user_id, text, group_id=None))
    assert isinstance(event, PrivateMessageEvent)
    return event


class CapturingBot(Bot):
    """A real adapter Bot whose ``send_msg`` calls are kept for assertions."""

    def __init__(self, adapter: Adapter, self_id: str):
        super().__init__(adapter, self_id)
        self.sent: list[str] = []

    async def call_api(self, api: str, **data):
        if api == "send_msg":
            self.sent.append(str(data.get("message", "")))
        return {"message_id": 1}


class SuperuserBase(unittest.TestCase):
    def setUp(self):
        self.driver = get_driver()
        self.original_superusers = self.driver.config.superusers

    def tearDown(self):
        self.driver.config.superusers = self.original_superusers


class TestPrivateChatPermission(SuperuserBase):
    """``qbindverify`` has no group-only clause: confirm what that means."""

    def test_private_chat_superuser_passes_the_matcher_gate(self):
        self.driver.config.superusers = {OPERATOR}
        bot = Bot(Adapter(self.driver), self_id=PIPELINE_SCOPE)
        event = private_event(OPERATOR, f"/qbindverify {PIPELINE_TARGET}")

        self.assertTrue(run(qbind.qbindverify.check_perm(bot, event)))

    def test_private_chat_ordinary_user_is_refused(self):
        self.driver.config.superusers = set()
        bot = Bot(Adapter(self.driver), self_id=PIPELINE_SCOPE)
        event = private_event(OPERATOR, f"/qbindverify {PIPELINE_TARGET}")

        self.assertFalse(run(qbind.qbindverify.check_perm(bot, event)))

    def test_group_owner_without_superuser_right_is_refused(self):
        self.driver.config.superusers = set()
        bot = Bot(Adapter(self.driver), self_id=PIPELINE_SCOPE)
        event = group_event(OPERATOR, f"/qbindverify {PIPELINE_TARGET}")
        event.sender.role = "owner"

        self.assertFalse(run(qbind.qbindverify.check_perm(bot, event)))


class TestPrivateChatPipeline(AcceptanceBase):
    """A private SUPERUSER invocation must promote the row without a pair sync."""

    def setUp(self):
        super().setUp()
        self.driver = get_driver()
        self.original_superusers = self.driver.config.superusers
        self.driver.config.superusers = {OPERATOR}
        qbind.get_store().declare_personal(
            bot_scope=PIPELINE_SCOPE,
            external_user_id=PIPELINE_TARGET,
            canonical_user_id=PIPELINE_TARGET,
            bound_by_user_id=PIPELINE_TARGET,
            verification_source="test:declaration",
        )

    def tearDown(self):
        self.driver.config.superusers = self.original_superusers
        super().tearDown()

    def test_private_superuser_verifies_the_binding(self):
        bot = CapturingBot(Adapter(self.driver), PIPELINE_SCOPE)
        event = private_event(OPERATOR, f"/qbindverify {PIPELINE_TARGET}")

        with (
            patch.object(qbind, "sync_verified_personal_mapping", AsyncMock()) as sync,
            patch.object(qbind, "sync_verified_pair", AsyncMock()) as pair,
        ):
            run(handle_event(bot, event))

        sync.assert_awaited_once_with(PIPELINE_SCOPE, PIPELINE_TARGET)
        pair.assert_not_awaited()
        record = qbind.get_store().get_personal(PIPELINE_SCOPE, PIPELINE_TARGET)
        self.assertEqual(record.binding_status, PERSONAL_VERIFIED)
        self.assertTrue(any("个人绑定已验证" in text for text in bot.sent))


class TestGuardExemptionDoesNotLeak(AcceptanceBase):
    """The guard exempts the command name, never the operator."""

    def setUp(self):
        super().setUp()
        self.driver = get_driver()
        self.original_superusers = self.driver.config.superusers
        self.driver.config.superusers = set()
        self.store = qbind.get_store()
        self.store.declare_personal(
            bot_scope=PIPELINE_SCOPE,
            external_user_id=PIPELINE_TARGET,
            canonical_user_id=PIPELINE_TARGET,
            bound_by_user_id=PIPELINE_TARGET,
            verification_source="test:declaration",
        )
        self.store.declare_group(
            bot_scope=PIPELINE_SCOPE,
            virtual_group_id=PIPELINE_GROUP,
            real_group_id=REAL_GROUP,
            group_name="Pipeline Group",
            bound_by_user_id=OPERATOR,
            verification_source="test:declaration",
        )

    def tearDown(self):
        self.driver.config.superusers = self.original_superusers
        super().tearDown()

    def test_non_superuser_cannot_reach_the_handler_from_a_declared_group(self):
        bot = CapturingBot(Adapter(self.driver), PIPELINE_SCOPE)
        event = group_event(MEMBER, f"/qbindverify {PIPELINE_TARGET}")

        with (
            patch.object(qbind, "sync_verified_personal_mapping", AsyncMock()) as sync,
            patch.object(qbind, "sync_verified_pair", AsyncMock()) as pair,
        ):
            run(handle_event(bot, event))

        sync.assert_not_awaited()
        pair.assert_not_awaited()
        record = self.store.get_personal(PIPELINE_SCOPE, PIPELINE_TARGET)
        self.assertEqual(record.binding_status, PERSONAL_DECLARED)
        self.assertFalse(any("个人绑定已验证" in text for text in bot.sent), bot.sent)

    def test_guard_exempts_qbindverify_but_still_stops_other_commands(self):
        # Same declared-group conditions for both messages: only the command
        # name differs, so the exemption (not the gate) must be what changes.
        self.store.declare_personal(
            bot_scope=PIPELINE_SCOPE,
            external_user_id=str(MEMBER),
            canonical_user_id=str(MEMBER),
            bound_by_user_id=str(MEMBER),
            verification_source="test:declaration",
        )
        self.store.verify_personal(
            bot_scope=PIPELINE_SCOPE,
            external_user_id=str(MEMBER),
            verified_by=MEMBER,
            verification_source="test:review",
        )

        business = FakeEvent(
            str(MEMBER), self_id=PIPELINE_SCOPE, group_id=PIPELINE_GROUP
        )
        business_bot = FakeBot()
        business_matcher = FakeMatcher()
        run(
            qbind.access_guard_handler(
                business, business_bot, business_matcher, parsed_command("economy")
            )
        )
        self.assertTrue(business_matcher.stopped)
        self.assertTrue(
            any("本群绑定仍是声明状态" in str(text) for text in business_bot.sent),
            f"guard did not block the business command: {business_bot.sent!r}",
        )

        verify = FakeEvent(str(MEMBER), self_id=PIPELINE_SCOPE, group_id=PIPELINE_GROUP)
        verify_bot = FakeBot()
        verify_matcher = FakeMatcher()
        run(
            qbind.access_guard_handler(
                verify, verify_bot, verify_matcher, parsed_command("qbindverify")
            )
        )
        self.assertFalse(verify_matcher.stopped)
        self.assertEqual(verify_bot.sent, [])


class TestTargetingAndScope(AcceptanceBase):
    def store(self):
        return qbind.get_store()

    def declare(self, target: str, *, scope: str = SCOPE, canonical: str | None = None):
        return self.store().declare_personal(
            bot_scope=scope,
            external_user_id=target,
            canonical_user_id=canonical or target,
            bound_by_user_id=target,
            verification_source="test:declaration",
        )

    def invoke(self, event, value: str):
        return run(
            capture_handler(
                qbind.qbindverify, qbind.qbindverify_handler, event, PlainArg(value)
            )
        )

    def test_verifying_one_qq_leaves_another_binding_untouched(self):
        first = self.declare(TARGET)
        other = self.declare(OTHER_TARGET)

        with patch.object(qbind, "sync_verified_personal_mapping", AsyncMock()):
            message = self.invoke(FakeEvent(OPERATOR), OTHER_TARGET)

        self.assertIn("个人绑定已验证", message)
        untouched = self.store().get_personal(SCOPE, TARGET)
        self.assertEqual(untouched.binding_status, PERSONAL_DECLARED)
        self.assertEqual(untouched.version, first.version)
        promoted = self.store().get_personal(SCOPE, OTHER_TARGET)
        self.assertEqual(promoted.binding_status, PERSONAL_VERIFIED)
        self.assertEqual(promoted.canonical_user_id, OTHER_TARGET)
        self.assertEqual(promoted.version, other.version + 1)

    def test_cross_bot_row_is_never_verified(self):
        foreign = self.declare(TARGET, scope=OTHER_SCOPE)

        with patch.object(qbind, "sync_verified_personal_mapping", AsyncMock()) as sync:
            message = self.invoke(FakeEvent(OPERATOR), TARGET)

        self.assertIn("该 QQ 尚无个人绑定", message)
        sync.assert_not_awaited()
        self.assertIsNone(self.store().get_personal(SCOPE, TARGET))
        still_declared = self.store().get_personal(OTHER_SCOPE, TARGET)
        self.assertEqual(still_declared.binding_status, PERSONAL_DECLARED)
        self.assertEqual(still_declared.version, foreign.version)


class TestArgumentBoundaries(AcceptanceBase):
    def invoke(self, value: str):
        with patch.object(qbind, "sync_verified_personal_mapping", AsyncMock()) as sync:
            message = run(
                capture_handler(
                    qbind.qbindverify,
                    qbind.qbindverify_handler,
                    FakeEvent(OPERATOR),
                    PlainArg(value),
                )
            )
        return message, sync

    def test_overlong_spaced_and_leading_zero_arguments_are_rejected(self):
        for value in ("123456789012", "1122 3344", "0112233"):
            with self.subTest(value=value):
                message, sync = self.invoke(value)
                self.assertIn("参数格式不正确", message)
                sync.assert_not_awaited()
        self.assertIsNone(qbind.get_store().get_personal(SCOPE, TARGET))

    def test_eleven_digit_qq_is_accepted(self):
        longest = "12345678901"
        qbind.get_store().declare_personal(
            bot_scope=SCOPE,
            external_user_id=longest,
            canonical_user_id=longest,
            bound_by_user_id=longest,
            verification_source="test:declaration",
        )

        message, _ = self.invoke(longest)

        self.assertIn("个人绑定已验证", message)
        record = qbind.get_store().get_personal(SCOPE, longest)
        self.assertEqual(record.binding_status, PERSONAL_VERIFIED)


class TestGroupSyncCondition(AcceptanceBase):
    def test_declared_group_does_not_attempt_the_pair_sync(self):
        store = qbind.get_store()
        store.declare_personal(
            bot_scope=SCOPE,
            external_user_id=TARGET,
            canonical_user_id=TARGET,
            bound_by_user_id=TARGET,
            verification_source="test:declaration",
        )
        store.declare_group(
            bot_scope=SCOPE,
            virtual_group_id=VIRTUAL_GROUP,
            real_group_id=REAL_GROUP,
            group_name="Declared Group",
            bound_by_user_id=OPERATOR,
            verification_source="test:declaration",
        )

        with (
            patch.object(qbind, "sync_verified_personal_mapping", AsyncMock()),
            patch.object(qbind, "sync_verified_pair", AsyncMock()) as pair,
        ):
            message = run(
                capture_handler(
                    qbind.qbindverify,
                    qbind.qbindverify_handler,
                    FakeEvent(OPERATOR, group_id=VIRTUAL_GROUP),
                    PlainArg(TARGET),
                )
            )

        pair.assert_not_awaited()
        self.assertIn("个人绑定已验证", message)
        self.assertEqual(
            store.get_personal(SCOPE, TARGET).binding_status, PERSONAL_VERIFIED
        )


if __name__ == "__main__":
    unittest.main()

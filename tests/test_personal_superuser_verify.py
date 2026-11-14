"""Coverage for the SUPERUSER trusted personal verification command (``qbindverify``).

``qgverify`` covers the group half of the trust boundary; the personal half had
only an API (``approve_personal_binding``).  This command promotes an already
declared personal binding, never rewrites the bound QQ and never rolls the
local state back when Gensokyo is unreachable.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from nonebot import get_driver
from nonebot.adapters.onebot.v11 import Adapter, Bot, GroupMessageEvent
from nonebot.message import handle_event

from test_qbind import qbind
from test_acceptance_matrix import (
    AcceptanceBase,
    FakeEvent,
    PlainArg,
    capture_handler,
    run,
)
from src.plugins.qbind.storage import (
    PERSONAL_DECLARED,
    PERSONAL_REVOKED,
    PERSONAL_VERIFIED,
    BindingConflictError,
    BindingVersionConflictError,
    _digest,
)


SCOPE = "bot-a"
TARGET = "11223344"
CANONICAL = "55667788"
OTHER_ACCOUNT = "22334455"
OPERATOR = "99887766"
VIRTUAL_GROUP = "virtual-group-7"
REAL_GROUP = "389876336"

PIPELINE_SCOPE = "10000"
PIPELINE_GROUP = "123456789"
PIPELINE_TARGET = "11223344"


REAL_GROUP_PAYLOAD = {
    "time": 1700000000,
    "self_id": 10000,
    "post_type": "message",
    "sub_type": "normal",
    "user_id": int(OPERATOR),
    "message_type": "group",
    "message_id": 1,
    "message": [
        {"type": "text", "data": {"text": f"/qbindverify {PIPELINE_TARGET}"}}
    ],
    "raw_message": f"/qbindverify {PIPELINE_TARGET}",
    "font": 0,
    "sender": {
        "user_id": int(OPERATOR),
        "nickname": "operator",
        "card": "",
        "role": "member",
    },
    "group_id": int(PIPELINE_GROUP),
    "to_me": True,
}


def real_bot_and_group_event() -> tuple[Bot, GroupMessageEvent]:
    """Build an adapter-validated event so the permission gate sees real models."""

    adapter = Adapter(get_driver())
    bot = Bot(adapter, self_id=PIPELINE_SCOPE)
    event = adapter.json_to_event(REAL_GROUP_PAYLOAD)
    assert isinstance(event, GroupMessageEvent)
    return bot, event


class CapturingBot(Bot):
    """A real adapter Bot whose ``send_msg`` calls are kept for assertions."""

    def __init__(self, adapter: Adapter, self_id: str):
        super().__init__(adapter, self_id)
        self.sent: list[str] = []

    async def call_api(self, api: str, **data):
        if api == "send_msg":
            self.sent.append(str(data.get("message", "")))
        return {"message_id": 1}


class TestMatcherPermission(unittest.TestCase):
    """Only a SUPERUSER may reach the handler."""

    def setUp(self):
        self.driver = get_driver()
        self.original_superusers = self.driver.config.superusers

    def tearDown(self):
        self.driver.config.superusers = self.original_superusers

    def test_ordinary_member_is_refused_by_the_matcher_gate(self):
        self.driver.config.superusers = set()
        bot, event = real_bot_and_group_event()

        self.assertFalse(run(qbind.qbindverify.check_perm(bot, event)))

    def test_superuser_passes_the_same_matcher_gate(self):
        self.driver.config.superusers = {OPERATOR}
        bot, event = real_bot_and_group_event()

        self.assertTrue(run(qbind.qbindverify.check_perm(bot, event)))


class PersonalVerifyBase(AcceptanceBase):
    def store(self):
        return qbind.get_store()

    def declare(self, target: str = TARGET, canonical: str | None = None):
        return self.store().declare_personal(
            bot_scope=SCOPE,
            external_user_id=target,
            canonical_user_id=canonical or target,
            bound_by_user_id=target,
            verification_source="test:declaration",
        )

    def operator_event(self, group_id: str | None = None):
        return FakeEvent(OPERATOR, group_id=group_id)

    def invoke(self, event, value: str = TARGET):
        return run(
            capture_handler(
                qbind.qbindverify, qbind.qbindverify_handler, event, PlainArg(value)
            )
        )


class TestSuccessfulPromotion(PersonalVerifyBase):
    def test_declared_binding_is_promoted_with_superuser_provenance(self):
        declared = self.declare()
        sync = AsyncMock()

        with patch.object(qbind, "sync_verified_personal_mapping", sync):
            message = self.invoke(self.operator_event())

        self.assertIn("个人绑定已验证", message)
        record = self.store().get_personal(SCOPE, TARGET)
        self.assertEqual(record.binding_status, PERSONAL_VERIFIED)
        self.assertEqual(record.verified_by, OPERATOR)
        self.assertEqual(record.verification_source, "qbind:superuser")
        self.assertEqual(record.version, declared.version + 1)
        self.assertEqual(record.canonical_user_id, TARGET)
        sync.assert_awaited_once_with(SCOPE, TARGET)

    def test_verification_is_audited_with_the_superuser_as_actor(self):
        self.declare()

        with patch.object(qbind, "sync_verified_personal_mapping", AsyncMock()):
            self.invoke(self.operator_event())

        events = [
            event
            for event in self.store().list_audit(limit=50)
            if event["event_type"] == "personal.verified"
        ]
        self.assertEqual(len(events), 1)
        event = events[0]
        # Identities are stored only as scope-salted digests; the actor must
        # still hash to this SUPERUSER, never to the binding owner.
        self.assertEqual(event["actor_digest"], _digest(SCOPE, OPERATOR))
        self.assertEqual(event["subject_digest"], _digest(SCOPE, TARGET))
        self.assertEqual(event["from_status"], PERSONAL_DECLARED)
        self.assertEqual(event["to_status"], PERSONAL_VERIFIED)
        self.assertEqual(
            json.loads(event["details_json"])["verification_source"],
            "qbind:superuser",
        )

    def test_personal_sync_failure_keeps_the_local_verification(self):
        self.declare()
        sync = AsyncMock(side_effect=RuntimeError("gsk unreachable"))

        with patch.object(qbind, "sync_verified_personal_mapping", sync):
            message = self.invoke(self.operator_event())

        self.assertIn("本地已验证，GSK 个人映射同步失败", message)
        self.assertNotIn("个人绑定验证失败", message)
        record = self.store().get_personal(SCOPE, TARGET)
        self.assertEqual(record.binding_status, PERSONAL_VERIFIED)
        self.assertEqual(record.verification_source, "qbind:superuser")

    def test_verified_group_also_gets_the_pair_sync_attempt(self):
        self.declare()
        self.store().declare_group(
            bot_scope=SCOPE,
            virtual_group_id=VIRTUAL_GROUP,
            real_group_id=REAL_GROUP,
            group_name="Verified Group",
            bound_by_user_id=OPERATOR,
            verification_source="test:declaration",
        )
        self.store().verify_group(
            bot_scope=SCOPE,
            virtual_group_id=VIRTUAL_GROUP,
            verified_by=OPERATOR,
            verification_source="test:review",
        )
        pair = AsyncMock(side_effect=RuntimeError("gsk unreachable"))

        with (
            patch.object(qbind, "sync_verified_personal_mapping", AsyncMock()),
            patch.object(qbind, "sync_verified_pair", pair),
        ):
            message = self.invoke(self.operator_event(VIRTUAL_GROUP))

        pair.assert_awaited_once_with(SCOPE, TARGET, VIRTUAL_GROUP)
        self.assertIn("GSK 成对映射同步失败", message)
        record = self.store().get_personal(SCOPE, TARGET)
        self.assertEqual(record.binding_status, PERSONAL_VERIFIED)


class TestRefusals(PersonalVerifyBase):
    def test_unknown_qq_is_pointed_at_qbind_without_a_write(self):
        approve = MagicMock()

        with patch.object(qbind, "approve_personal_binding", approve):
            message = self.invoke(self.operator_event())

        self.assertIn("该 QQ 尚无个人绑定", message)
        self.assertIn(f"qbind {TARGET}", message)
        approve.assert_not_called()
        self.assertIsNone(self.store().get_personal(SCOPE, TARGET))

    def test_already_verified_binding_is_not_written_again(self):
        self.declare()
        verified = self.store().verify_personal(
            bot_scope=SCOPE,
            external_user_id=TARGET,
            verified_by="previous-reviewer",
            verification_source="test:review",
        )
        approve = MagicMock()

        with patch.object(qbind, "approve_personal_binding", approve):
            message = self.invoke(self.operator_event())

        self.assertIn("已经是已验证状态", message)
        approve.assert_not_called()
        record = self.store().get_personal(SCOPE, TARGET)
        self.assertEqual(record.version, verified.version)
        self.assertEqual(record.verified_by, "previous-reviewer")

    def test_revoked_binding_is_refused_with_its_current_status(self):
        self.declare()
        self.store().mark_personal_unbind_pending(
            bot_scope=SCOPE, external_user_id=TARGET
        )
        revoked = self.store().complete_personal_unbind(
            bot_scope=SCOPE, external_user_id=TARGET
        )
        approve = MagicMock()

        with patch.object(qbind, "approve_personal_binding", approve):
            message = self.invoke(self.operator_event())

        self.assertIn("当前个人绑定状态不可验证", message)
        self.assertIn(PERSONAL_REVOKED, message)
        approve.assert_not_called()
        record = self.store().get_personal(SCOPE, TARGET)
        self.assertEqual(record.binding_status, PERSONAL_REVOKED)
        self.assertEqual(record.version, revoked.version)

    def test_verification_never_rewrites_the_bound_qq(self):
        # The operator names the binding by its external ID; the canonical
        # value comes from the row and must survive untouched.
        self.declare(canonical="55667788")

        with patch.object(qbind, "sync_verified_personal_mapping", AsyncMock()):
            message = self.invoke(self.operator_event())

        self.assertIn("个人绑定已验证", message)
        record = self.store().get_personal(SCOPE, TARGET)
        self.assertEqual(record.canonical_user_id, "55667788")
        self.assertEqual(record.external_user_id, TARGET)


class TestInvalidArguments(PersonalVerifyBase):
    def test_empty_argument_asks_for_the_qq_number(self):
        approve = MagicMock()

        with patch.object(qbind, "approve_personal_binding", approve):
            message = self.invoke(self.operator_event(), "")

        self.assertIn("参数格式不正确", message)
        self.assertIn("qbindverify <QQ号>", message)
        approve.assert_not_called()

    def test_non_numeric_and_negative_arguments_are_rejected(self):
        approve = MagicMock()

        for value in ("abc", "-1", "1234"):
            with self.subTest(value=value):
                with patch.object(qbind, "approve_personal_binding", approve):
                    message = self.invoke(self.operator_event(), value)
                self.assertIn("参数格式不正确", message)

        approve.assert_not_called()
        self.assertIsNone(self.store().get_personal(SCOPE, TARGET))


class TestAccessGuardExemption(unittest.TestCase):
    """The priority -1 guard only exempts ``_BINDING_COMMANDS``."""

    def test_binding_command_set_exempts_qbindverify(self):
        from src.plugins.qbind import _BINDING_COMMANDS

        self.assertIn("qbindverify", _BINDING_COMMANDS)


class TestAccessGuardPipeline(AcceptanceBase):
    """Drive ``qbindverify`` through ``nonebot.message.handle_event``.

    The group row is deliberately left ``declared``: that is the state the guard
    blocks business commands in, and the state this SUPERUSER command must still
    reach the handler from.
    """

    def setUp(self):
        super().setUp()
        self.driver = get_driver()
        self.original_superusers = self.driver.config.superusers
        self.driver.config.superusers = {OPERATOR}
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

    def test_declared_group_superuser_qbindverify_reaches_the_handler(self):
        bot = CapturingBot(Adapter(self.driver), self_id=PIPELINE_SCOPE)
        event = bot.adapter.json_to_event(REAL_GROUP_PAYLOAD)
        assert isinstance(event, GroupMessageEvent)

        with patch.object(
            qbind, "sync_verified_personal_mapping", AsyncMock()
        ) as sync:
            run(handle_event(bot, event))

        sync.assert_awaited_once_with(PIPELINE_SCOPE, PIPELINE_TARGET)
        record = self.store.get_personal(PIPELINE_SCOPE, PIPELINE_TARGET)
        self.assertEqual(record.binding_status, PERSONAL_VERIFIED)
        self.assertEqual(record.verified_by, OPERATOR)
        self.assertEqual(record.verification_source, "qbind:superuser")
        self.assertTrue(
            any("个人绑定已验证" in text for text in bot.sent),
            f"handler receipt missing from {bot.sent!r}",
        )


class TestCanonicalLookup(PersonalVerifyBase):
    """Forwarded deployments key the row by the session account, not the QQ."""

    def test_single_canonical_hit_verifies_that_external_account(self):
        declared = self.declare(canonical=CANONICAL)
        sync = AsyncMock()

        with patch.object(qbind, "sync_verified_personal_mapping", sync):
            message = self.invoke(self.operator_event(), CANONICAL)

        record = self.store().get_personal(SCOPE, TARGET)
        self.assertEqual(record.binding_status, PERSONAL_VERIFIED)
        self.assertEqual(record.external_user_id, TARGET)
        self.assertEqual(record.canonical_user_id, CANONICAL)
        self.assertEqual(record.version, declared.version + 1)
        # Both identifiers must be visible so the operator can cross-check the
        # record that was promoted.
        self.assertIn(f"外部账号：`{TARGET}`", message)
        self.assertIn(f"绑定 QQ：`{CANONICAL}`", message)
        sync.assert_awaited_once_with(SCOPE, TARGET)
        # The canonical value is never used as an external key.
        self.assertIsNone(self.store().get_personal(SCOPE, CANONICAL))

    def test_multiple_canonical_hits_are_refused_without_a_write(self):
        self.declare(canonical=CANONICAL)
        verified = self.store().verify_personal(
            bot_scope=SCOPE,
            external_user_id=TARGET,
            verified_by="previous-reviewer",
            verification_source="test:review",
        )
        other = self.store().declare_personal(
            bot_scope=SCOPE,
            external_user_id=OTHER_ACCOUNT,
            canonical_user_id=CANONICAL,
            bound_by_user_id=OTHER_ACCOUNT,
            verification_source="test:declaration",
            allow_verified_canonical_reuse=True,
        )
        approve = MagicMock()

        with patch.object(qbind, "approve_personal_binding", approve):
            message = self.invoke(self.operator_event(), CANONICAL)

        self.assertIn("对应多个虚拟账号", message)
        self.assertIn(f"`{TARGET}`", message)
        self.assertIn(f"`{OTHER_ACCOUNT}`", message)
        approve.assert_not_called()
        self.assertEqual(
            self.store().get_personal(SCOPE, TARGET).version, verified.version
        )
        current = self.store().get_personal(SCOPE, OTHER_ACCOUNT)
        self.assertEqual(current.binding_status, PERSONAL_DECLARED)
        self.assertEqual(current.version, other.version)


class TestSyncFailureReporting(PersonalVerifyBase):
    def test_cross_bot_conflict_asks_for_reconciliation_instead_of_a_retry(self):
        self.declare()
        sync = AsyncMock(side_effect=BindingConflictError("cross-bot mismatch"))

        with patch.object(qbind, "sync_verified_personal_mapping", sync):
            message = self.invoke(self.operator_event())

        self.assertIn("GSK 跨 Bot 映射冲突", message)
        self.assertIn("人工对账", message)
        self.assertNotIn("可稍后重试", message)
        record = self.store().get_personal(SCOPE, TARGET)
        self.assertEqual(record.binding_status, PERSONAL_VERIFIED)
        self.assertEqual(record.verification_source, "qbind:superuser")


class TestVersionGuard(PersonalVerifyBase):
    def test_handler_passes_the_version_it_read(self):
        self.declare()
        approve = MagicMock(side_effect=BindingVersionConflictError("changed"))

        with patch.object(qbind, "approve_personal_binding", approve):
            message = self.invoke(self.operator_event())

        self.assertIn("个人绑定在验证前已被修改", message)
        kwargs = approve.call_args.kwargs
        self.assertEqual(kwargs["user_id"], TARGET)
        self.assertEqual(kwargs["expected_version"], 1)
        self.assertEqual(
            self.store().get_personal(SCOPE, TARGET).binding_status, PERSONAL_DECLARED
        )

    def test_stale_version_is_rejected_even_when_already_verified(self):
        self.declare()
        first = self.store().verify_personal(
            bot_scope=SCOPE,
            external_user_id=TARGET,
            verified_by="first-reviewer",
            verification_source="test:review",
        )

        with self.assertRaises(BindingVersionConflictError):
            self.store().verify_personal(
                bot_scope=SCOPE,
                external_user_id=TARGET,
                verified_by=OPERATOR,
                verification_source="test:super",
                expected_version=first.version - 1,
            )

        record = self.store().get_personal(SCOPE, TARGET)
        self.assertEqual(record.version, first.version)
        self.assertEqual(record.verified_by, "first-reviewer")


if __name__ == "__main__":
    unittest.main()

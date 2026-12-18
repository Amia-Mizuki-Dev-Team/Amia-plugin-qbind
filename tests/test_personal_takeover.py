"""Canonical-owner takeover behaviour for personal QBind bindings (Phase 2).

邮箱证明通过后自动顶替：旧行 revoked、新行 verified、replacement_events 落审计链；
declared / unbind_pending 占用者默认可接管（政策④⑤，可关）；
legacy 无邮箱模式仍拒绝接管。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from test_qbind import qbind

from src.plugins.qbind import mail
from src.plugins.qbind.mail import QbindEmailService, SMTPConfig

QQ = "1234567"
OWNER = "owner-identity"
INTRUDER = "current-identity"
SCOPE = "bot-a"


class FinishSignal(Exception):
    def __init__(self, value):
        super().__init__(str(value))
        self.value = value


class PlainArg:
    def __init__(self, value: str = ""):
        self.value = value

    def extract_plain_text(self) -> str:
        return self.value


class FakeEvent:
    def __init__(self, user_id: str, *, self_id: str = SCOPE):
        self.self_id = self_id
        self.user_id = user_id
        self.group_id = None
        self.message_id = str(id(self))
        self.message_type = "private"
        self.sender = SimpleNamespace(role="member")

    def get_user_id(self) -> str:
        return self.user_id


class FakeSender:
    def __init__(self):
        self.messages: list[dict[str, str]] = []

    async def send_code(
        self, *, recipient: str, code: str, purpose: str, expires_minutes: int
    ) -> None:
        self.messages.append(
            {
                "recipient": recipient,
                "code": code,
                "purpose": purpose,
                "expires_minutes": str(expires_minutes),
            }
        )


class FakeMapping:
    def __init__(self):
        self.personal_set_calls: list[tuple[str, str]] = []
        self.personal_clear_calls: list[str] = []
        # N-4：置零放行需显式声明（生产客户端默认 False）。
        self.allow_zero_delete = True
        self.allow_force_unbind = False

    async def set_personal_mapping(self, virtual_user_id, real_qq):
        self.personal_set_calls.append((str(virtual_user_id), str(real_qq)))

    async def clear_personal_mapping(self, virtual_user_id):
        self.personal_clear_calls.append(str(virtual_user_id))

    async def unbind_mapping(self, row_anchor):
        self.personal_clear_calls.append(str(row_anchor))

    async def set_group_mapping(self, virtual_group_id, real_group_id):
        return None

    async def clear_group_mapping(self, virtual_group_id):
        return None


def run(coro):
    return asyncio.run(coro)


async def capture_handler(matcher, handler, *args):
    async def finish(value=None, *unused_args, **unused_kwargs):
        raise FinishSignal(value)

    original = matcher.finish
    matcher.finish = finish
    try:
        await handler(*args)
    except FinishSignal as signal:
        return signal.value
    finally:
        matcher.finish = original
    raise AssertionError("handler returned without calling finish")


class TakeoverBase(unittest.TestCase):
    email_required = True

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="qbind-takeover-")
        root = Path(self.temporary.name)
        self.original_email_service = qbind._email_service
        self.original_mapping = qbind._mapping_client
        self.original_markdown = qbind.USE_MARKDOWN
        self.env_backup = {
            key: os.environ.get(key)
            for key in (
                "QBIND_TAKEOVER_DECLARED",
                "QBIND_TAKEOVER_UNBIND_PENDING",
            )
        }
        qbind.configure_storage(root / "qbind.sqlite3", root / "binds.json")
        qbind.USE_MARKDOWN = False
        qbind._last_cmd_time.clear()
        self.sender = FakeSender()
        self.mapping = FakeMapping()
        qbind.set_mapping_client(self.mapping)
        qbind.set_email_service(self.build_service(required=self.email_required))

    def tearDown(self):
        for key, value in self.env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        qbind.set_email_service(self.original_email_service)
        qbind.set_mapping_client(self.original_mapping)
        qbind.USE_MARKDOWN = self.original_markdown
        self.temporary.cleanup()

    def build_service(self, *, required: bool) -> QbindEmailService:
        return QbindEmailService(
            SMTPConfig(
                host="smtp.test",
                port=465,
                use_ssl=True,
                username="bot@example.test",
                password="test-password",
                from_address="bot@example.test",
                timeout_seconds=5.0,
                challenge_ttl_seconds=600.0,
                max_attempts=5,
                resend_cooldown_seconds=0.0,
                required=required,
                code_secret="test-code-secret",
            ),
            sender=self.sender,
        )

    # -- flow helpers -----------------------------------------------------
    def seed_owner(self, *, status: str = "verified") -> None:
        store = qbind.get_store()
        store.declare_personal(
            bot_scope=SCOPE,
            external_user_id=OWNER,
            canonical_user_id=QQ,
            bound_by_user_id=OWNER,
            verification_source="test:seed",
        )
        if status != "declared":
            store.verify_personal(
                bot_scope=SCOPE,
                external_user_id=OWNER,
                verified_by=OWNER,
                verification_source="qbind:qq_email",
            )
        if status == "unbind_pending":
            store.mark_personal_unbind_pending(
                bot_scope=SCOPE, external_user_id=OWNER
            )
        if status in {"verified", "unbind_pending"}:
            # 顶替前的远端行锚回填模拟（verified 行历史上已同步成功）。
            record = store.get_personal(SCOPE, OWNER)
            store.record_gsk_sync(
                bot_scope=SCOPE,
                external_id=OWNER,
                mapping_kind="personal",
                canonical_id=QQ,
                local_version=record.version,
            )
            store.set_remote_anchor(
                bot_scope=SCOPE,
                external_id=OWNER,
                mapping_kind="personal",
                anchor=QQ,
            )

    def start_request(self, user_id: str = INTRUDER):
        run(
            capture_handler(
                qbind.bind, qbind.bind_handler, FakeEvent(user_id), None, PlainArg(QQ)
            )
        )
        request = qbind.get_store().find_confirmation(
            request_kind="personal_bind",
            bot_scope=SCOPE,
            actor_user_id=user_id,
            external_user_id=user_id,
        )
        self.assertIsNotNone(request)
        return request

    def confirm(self, user_id: str = INTRUDER):
        request = self.start_request(user_id)
        return run(
            capture_handler(
                qbind.confirm,
                qbind.confirm_handler,
                FakeEvent(user_id),
                None,
                PlainArg(request.request_id),
            )
        )

    def submit_code(self, code: str, user_id: str = INTRUDER):
        return run(
            capture_handler(
                qbind.qbindcode,
                qbind.qbindcode_handler,
                FakeEvent(user_id),
                PlainArg(code),
            )
        )

    # -- database helpers -------------------------------------------------
    def scalar(self, sql: str, params: tuple = ()):
        store = qbind.get_store()
        with store._transaction() as connection:
            row = connection.execute(sql, params).fetchone()
        return row[0] if row is not None else None

    def personal_row_count(self) -> int:
        return int(self.scalar("SELECT COUNT(*) FROM personal_bindings"))

    def pending_challenge_count(self) -> int:
        return int(
            self.scalar(
                "SELECT COUNT(*) FROM email_challenges WHERE status = ?",
                ("pending",),
            )
        )

    def alias_row_count(self) -> int:
        return int(
            self.scalar(
                "SELECT COUNT(*) FROM personal_bindings WHERE verification_source = ?",
                ("qbind:qq_email_alias",),
            )
        )


class TestVerifiedOwnerTakeover(TakeoverBase):
    def test_verified_owner_sends_mailbox_challenge_without_new_binding(self):
        self.seed_owner()
        before = self.personal_row_count()

        message = self.confirm()

        self.assertIn("需验证归属", message)
        self.assertIn("qbindcode", message)
        self.assertIn("12∗∗∗∗∗@qq.com", message)
        self.assertEqual(len(self.sender.messages), 1)
        self.assertEqual(self.sender.messages[0]["recipient"], f"{QQ}@qq.com")
        self.assertEqual(self.pending_challenge_count(), 1)
        self.assertEqual(self.personal_row_count(), before)
        self.assertIsNone(qbind.get_verified_qq(INTRUDER, SCOPE))

    def test_correct_code_transfers_canonical_without_event_alias(self):
        self.seed_owner()
        self.confirm()
        before_sets = len(self.mapping.personal_set_calls)

        message = self.submit_code(self.sender.messages[-1]["code"])

        self.assertIn("转移完成", message)
        self.assertIn(QQ[:2] + "∗", message)
        self.assertEqual(qbind.get_binding_status(INTRUDER, SCOPE), "verified")
        self.assertEqual(qbind.get_verified_qq(INTRUDER, SCOPE), QQ)
        self.assertEqual(self.alias_row_count(), 0)
        owner = qbind.get_store().get_personal(SCOPE, OWNER)
        self.assertEqual(owner.binding_status, "revoked")
        # 行锚迁移：旧行按锚置零，新行第二次 type=5 的 old 必须是新值来源。
        self.assertEqual(self.mapping.personal_clear_calls, [QQ])
        self.assertEqual(
            self.mapping.personal_set_calls[before_sets:],
            [(INTRUDER, QQ)],
        )
        # 审计链：replacement_events 记录了去向与凭据。
        events = qbind.get_store().get_replacement_events(
            bot_scope=SCOPE, canonical_user_id=QQ
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].old_external_user_id, OWNER)
        self.assertEqual(events[0].old_binding_status, "verified")
        self.assertEqual(events[0].new_external_user_id, INTRUDER)
        self.assertEqual(events[0].remote_action, "cleared")
        self.assertTrue(events[0].email_challenge_id)
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM email_challenges WHERE status = ?",
                ("verified",),
            ),
            1,
        )

    def test_takeover_aborts_when_remote_release_refused(self):
        self.seed_owner()
        self.confirm()

        class RefusingMapping(FakeMapping):
            async def unbind_mapping(self, row_anchor):
                from src.plugins.qbind.gensokyo import GensokyoMappingError

                self.personal_clear_calls.append(str(row_anchor))
                raise GensokyoMappingError("server refused", retryable=False)

        refusing = RefusingMapping()
        qbind.set_mapping_client(refusing)
        message = self.submit_code(self.sender.messages[-1]["code"])

        # C-07：远端拒绝顶替 → 本地不改动、验证码仍有效。
        self.assertIn("这次转移没执行", message)
        self.assertEqual(qbind.get_binding_status(INTRUDER, SCOPE), "unbound")
        owner = qbind.get_store().get_personal(SCOPE, OWNER)
        self.assertEqual(owner.binding_status, "verified")


class TestDeclaredOwnerTakeover(TakeoverBase):
    def test_declared_owner_is_taken_over_by_mailbox_proof(self):
        # 政策④默认：declared 从未证明所有权，邮箱验证即可覆盖。
        self.seed_owner(status="declared")

        message = self.confirm()

        self.assertIn("需验证归属", message)
        self.assertEqual(len(self.sender.messages), 1)

        message = self.submit_code(self.sender.messages[-1]["code"])
        self.assertIn("转移完成", message)
        self.assertEqual(
            qbind.get_store().get_personal(SCOPE, OWNER).binding_status, "revoked"
        )
        self.assertEqual(self.mapping.personal_clear_calls, [])

    def test_declared_takeover_blocked_when_policy_switched_off(self):
        os.environ["QBIND_TAKEOVER_DECLARED"] = "false"
        self.seed_owner(status="declared")

        # 政策关闭后 bind 一拍即拒：不再创建确认请求，也不发邮件。
        message = run(
            capture_handler(
                qbind.bind, qbind.bind_handler, FakeEvent(INTRUDER), None, PlainArg(QQ)
            )
        )

        self.assertIn("正被其他会话身份占用", message)
        self.assertEqual(self.sender.messages, [])
        self.assertIsNone(qbind.get_store().get_personal(SCOPE, INTRUDER))

    def test_unbind_pending_takeover_blocked_when_policy_switched_off(self):
        os.environ["QBIND_TAKEOVER_UNBIND_PENDING"] = "false"
        self.seed_owner(status="unbind_pending")

        message = run(
            capture_handler(
                qbind.bind, qbind.bind_handler, FakeEvent(INTRUDER), None, PlainArg(QQ)
            )
        )

        self.assertIn("正被其他会话身份占用", message)
        self.assertEqual(self.sender.messages, [])


class TestLocalDeclarationModeTakeover(TakeoverBase):
    email_required = False

    def test_verified_owner_requires_enabling_mail_authentication(self):
        self.seed_owner()
        before = self.personal_row_count()

        message = self.confirm()

        self.assertIn("该 QQ 号已被其他会话身份绑定", message)
        self.assertIn("邮箱认证", message)
        self.assertEqual(self.sender.messages, [])
        self.assertEqual(self.pending_challenge_count(), 0)
        self.assertEqual(self.personal_row_count(), before)
        self.assertIsNone(qbind.get_store().get_personal(SCOPE, INTRUDER))


class TestIdempotentTransferAndOptimisticLock(TakeoverBase):
    """M-1/M-2 存储层回归：早退路径必须撤销、乐观锁必须拦截陈旧接管。"""

    def test_transfer_early_path_still_revokes_takers_and_audits(self):
        store = qbind.get_store()
        store.declare_personal(
            bot_scope=SCOPE,
            external_user_id=INTRUDER,
            canonical_user_id=QQ,
            bound_by_user_id=INTRUDER,
            verification_source="qbind:qq_email",
        )
        store.verify_personal(
            bot_scope=SCOPE,
            external_user_id=INTRUDER,
            verified_by=INTRUDER,
            verification_source="qbind:qq_email",
        )
        # 合法共存形态：唯一索引只约束 declared/unbind_pending。
        store.declare_personal(
            bot_scope=SCOPE,
            external_user_id=OWNER,
            canonical_user_id=QQ,
            bound_by_user_id=OWNER,
            verification_source="test:seed",
            allow_verified_canonical_reuse=True,
        )

        binding = store.transfer_verified_personal(
            bot_scope=SCOPE,
            new_external_user_id=INTRUDER,
            old_holders=((OWNER, "none"),),
            canonical_user_id=QQ,
            email_challenge_id="challenge-m1",
            actor_user_id=INTRUDER,
            verification_source="qbind:qq_email",
            operation_id="op-m1",
        )

        self.assertEqual(binding.binding_status, "verified")
        self.assertEqual(
            store.get_personal(SCOPE, OWNER).binding_status, "revoked"
        )
        events = store.get_replacement_events(bot_scope=SCOPE, canonical_user_id=QQ)
        self.assertEqual([e.old_external_user_id for e in events], [OWNER])
        self.assertEqual(events[0].remote_action, "none")

    def test_stale_expected_version_aborts_transfer(self):
        from src.plugins.qbind.storage import BindingConflictError

        store = qbind.get_store()
        self.seed_owner()
        store.declare_personal(
            bot_scope=SCOPE,
            external_user_id=INTRUDER,
            canonical_user_id="7654321",
            bound_by_user_id=INTRUDER,
            verification_source="test:other",
        )

        with self.assertRaises(BindingConflictError):
            store.transfer_verified_personal(
                bot_scope=SCOPE,
                new_external_user_id=INTRUDER,
                old_holders=((OWNER, "cleared"),),
                canonical_user_id=QQ,
                email_challenge_id="challenge-m2",
                actor_user_id=INTRUDER,
                verification_source="qbind:qq_email",
                operation_id="op-m2",
                # await 窗口内新行已被别人声明（version=1≠0）→ 冲突放弃。
                expected_version=0,
            )
        self.assertEqual(
            store.get_personal(SCOPE, OWNER).binding_status, "verified"
        )
        self.assertEqual(
            store.get_replacement_events(bot_scope=SCOPE, canonical_user_id=QQ),
            [],
        )


class TestMaskedDisplay(unittest.TestCase):
    def test_receipt_mask_uses_unicode_asterisk(self):
        self.assertEqual(qbind._masked_for_display("12*****@qq.com"), "12∗∗∗∗∗@qq.com")

    def test_mail_mask_email_keeps_ascii_asterisk(self):
        self.assertEqual(mail.mask_email("12*****@qq.com"), "12*****@qq.com")


if __name__ == "__main__":
    unittest.main()

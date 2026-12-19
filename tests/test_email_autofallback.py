"""#83 邮箱验证自动回退的三轴矩阵：配置有/无 × 直通/挑战 × env 显式覆盖。

裁决原话：没配邮箱就自动回退成直接通过，别搞反；配了就走邮箱验证，不用白不用。
- 未显式设置 QBIND_EMAIL_REQUIRED：host+user+password+code_secret 四件齐 → 邮箱挑战；
  缺任一件 → confirm 直通 VERIFIED（任何环节不得索要 qbindcode / 因缺 secret 报错）。
- 显式 env 优先：false 强关（配置齐也直通）；true 强开但缺配置 → 明确报错，
  不静默直通。
- #81：直通成功回执带对账柄（scope/canonical 尾 4 位掩码）。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_acceptance_matrix import (
    FakeEvent,
    PlainArg,
    capture_handler,
    run,
)
from test_personal_takeover import FakeMapping, FakeSender
from test_qbind import qbind
from src.plugins.qbind.mail import QbindEmailService, SMTPConfig

QQ = "1234567"
USER = "user-a"
SCOPE = "bot-a"


class AutoFallbackBase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="qbind-autofb-")
        root = Path(self.temporary.name)
        self.original_email_service = qbind._email_service
        self.original_mapping = qbind._mapping_client
        self.original_markdown = qbind.USE_MARKDOWN
        qbind.configure_storage(root / "qbind.sqlite3", root / "binds.json")
        qbind.USE_MARKDOWN = False
        qbind._last_cmd_time.clear()
        self.sender = FakeSender()
        self.mapping = FakeMapping()
        qbind.set_mapping_client(self.mapping)

    def tearDown(self):
        qbind.set_email_service(self.original_email_service)
        qbind.set_mapping_client(self.original_mapping)
        qbind.USE_MARKDOWN = self.original_markdown
        self.temporary.cleanup()

    def service(self, *, complete: bool, required=None) -> QbindEmailService:
        return QbindEmailService(
            SMTPConfig(
                host="smtp.test" if complete else "",
                port=465,
                use_ssl=True,
                username="bot@example.test" if complete else "",
                password="test-password" if complete else "",
                from_address="bot@example.test" if complete else "",
                timeout_seconds=5.0,
                challenge_ttl_seconds=600.0,
                max_attempts=5,
                resend_cooldown_seconds=0.0,
                required=required,
                code_secret="test-code-secret" if complete else "",
            ),
            sender=self.sender,
        )

    def neutral_env(self):
        """屏蔽 .env 继承：显式空串 = 未设置，走自动派生。"""

        return patch.dict(os.environ, {"QBIND_EMAIL_REQUIRED": ""})

    def bind_and_confirm(self):
        run(
            capture_handler(
                qbind.bind, qbind.bind_handler, FakeEvent(USER), None, PlainArg(QQ)
            )
        )
        request = qbind.get_store().find_confirmation(
            request_kind="personal_bind",
            bot_scope=SCOPE,
            actor_user_id=USER,
            external_user_id=USER,
        )
        self.assertIsNotNone(request)
        self.last_request = request
        return run(
            capture_handler(
                qbind.confirm,
                qbind.confirm_handler,
                FakeEvent(USER),
                None,
                PlainArg(request.request_id),
            )
        )


class TestAutoFallback(AutoFallbackBase):
    def test_full_config_auto_enables_email_challenge(self):
        # 四件齐、无显式设置 → 自动邮箱验证：bind 两拍直发挑战，绝不直通。
        with self.neutral_env():
            qbind.set_email_service(self.service(complete=True))
            self.assertTrue(qbind.email_verification_required())
            message = run(
                capture_handler(
                    qbind.bind, qbind.bind_handler, FakeEvent(USER), None, PlainArg(QQ)
                )
            )
        self.assertIn("验证码已发到绑定 QQ 的邮箱", message)
        self.assertEqual(self.sender.messages[0]["recipient"], f"{QQ}@qq.com")
        self.assertIsNone(qbind.get_store().get_personal(SCOPE, USER))
        self.assertIsNone(
            qbind.get_store().find_confirmation(
                request_kind="personal_bind",
                bot_scope=SCOPE,
                actor_user_id=USER,
                external_user_id=USER,
            )
        )

    def test_missing_config_confirm_passes_through_verified(self):
        # 缺配置 → 自动直通：不发消息、不要求验证码、直接 verified+远端同步。
        with self.neutral_env():
            qbind.set_email_service(self.service(complete=False))
            self.assertFalse(qbind.email_verification_required())
            message = self.bind_and_confirm()
        self.assertIn("已绑定并生效", message)
        self.assertEqual(self.sender.messages, [])
        record = qbind.get_store().get_personal(SCOPE, USER)
        self.assertEqual(record.binding_status, "verified")
        self.assertEqual(record.verification_source, "qbind:direct-pass")
        self.assertEqual(self.mapping.personal_set_calls, [(USER, QQ)])
        self.assertEqual(qbind.get_verified_qq(USER, SCOPE), QQ)

    def test_env_false_overrides_complete_config(self):
        # env=false 强关：配置齐也直通。
        with patch.dict(os.environ, {"QBIND_EMAIL_REQUIRED": "false"}):
            qbind.set_email_service(self.service(complete=True))
            self.assertFalse(qbind.email_verification_required())
            message = self.bind_and_confirm()
        self.assertIn("已绑定并生效", message)
        self.assertEqual(self.sender.messages, [])
        self.assertEqual(
            qbind.get_store().get_personal(SCOPE, USER).binding_status, "verified"
        )

    def test_env_true_without_config_errors_not_silent_pass(self):
        # env=true 强开但缺配置 → 发码即报错，绝不静默直通。
        with patch.dict(os.environ, {"QBIND_EMAIL_REQUIRED": "true"}):
            qbind.set_email_service(self.service(complete=False))
            self.assertTrue(qbind.email_verification_required())
            message = run(
                capture_handler(
                    qbind.bind, qbind.bind_handler, FakeEvent(USER), None, PlainArg(QQ)
                )
            )
        self.assertIn("验证码邮件发送失败", message)
        # 用户面不得透出 SMTP 配置键名（卫生批口径）。
        self.assertNotIn("QBIND_SMTP", message)
        self.assertNotIn("CODE_SECRET", message)
        self.assertIsNone(qbind.get_store().get_personal(SCOPE, USER))
        self.assertEqual(self.sender.messages, [])

    def test_explicit_field_false_overrides_derivation(self):
        # 注入 service 的显式 required=False（旧部署兼容）优先于四件齐派生。
        with self.neutral_env():
            qbind.set_email_service(self.service(complete=True, required=False))
            self.assertFalse(qbind.email_verification_required())
            message = self.bind_and_confirm()
        self.assertIn("已绑定并生效", message)

    def test_direct_pass_receipt_carries_reconcile_tail(self):
        # #81：直通回执带对账柄（scope/canonical 尾 4 位掩码）。
        with self.neutral_env():
            qbind.set_email_service(self.service(complete=False))
            message = self.bind_and_confirm()
        self.assertIn(f"对账柄：scope …{SCOPE[-4:]}", message)
        self.assertIn(f"绑定目标 …{QQ[-4:]}", message)


class TestDirectPassRollback(AutoFallbackBase):
    """#85 n-a/n-b：行为级断库态——二次 qbind 不再循环、失败路径不留残留。"""

    def test_second_qbind_with_declared_row_passes_through(self):
        # n-a：email-off 且同 QQ 已有 declared 行 → 再次 qbind 当场直通生效。
        store = qbind.get_store()
        store.declare_personal(
            bot_scope=SCOPE,
            external_user_id=USER,
            canonical_user_id=QQ,
            bound_by_user_id=USER,
            verification_source="test:legacy",
        )
        with self.neutral_env():
            qbind.set_email_service(self.service(complete=False))
            message = run(
                capture_handler(
                    qbind.bind, qbind.bind_handler, FakeEvent(USER), None, PlainArg(QQ)
                )
            )
        self.assertIn("已绑定并生效", message)
        record = store.get_personal(SCOPE, USER)
        self.assertEqual(record.binding_status, "verified")
        self.assertEqual(record.verification_source, "qbind:direct-pass")
        self.assertEqual(self.mapping.personal_set_calls, [(USER, QQ)])
        # 第三次 qbind 命中 verified 同值短路（重同步卡），不再落回提示循环。
        qbind._last_cmd_time.clear()
        with self.neutral_env():
            second = run(
                capture_handler(
                    qbind.bind, qbind.bind_handler, FakeEvent(USER), None, PlainArg(QQ)
                )
            )
        self.assertIn("远端用户映射已同步", second)
        self.assertIn("对账柄", second)

    def test_declare_then_failure_rolls_back_no_active_row(self):
        # n-b：declare 后异常 → revert 成功，库内不留 declared/verified。
        from src.plugins.qbind import storage as storage_mod

        store = qbind.get_store()
        original_verify = store.verify_personal

        def boom_verify(**kwargs):
            raise storage_mod.QbindStorageError("simulated verify failure")

        store.verify_personal = boom_verify
        try:
            with self.neutral_env():
                qbind.set_email_service(self.service(complete=False))
                message = self.bind_and_confirm()
        finally:
            store.verify_personal = original_verify
        self.assertIn("本次操作未完成", message)
        record = store.get_personal(SCOPE, USER)
        self.assertTrue(record is None or record.binding_status == "revoked")

    def test_rollback_failure_marks_row_and_reports_truthfully(self):
        # n-b：回滚也失败 → 行打 direct_pass_rollback_failed 审计标记，
        # 回执承认「本地记录已写入」并给对账出口，不称「没有改动」。
        from src.plugins.qbind import storage as storage_mod

        store = qbind.get_store()
        original_verify = store.verify_personal
        original_revert = store.revert_personal_declaration

        def boom_verify(**kwargs):
            raise storage_mod.QbindStorageError("simulated verify failure")

        def boom_revert(**kwargs):
            raise storage_mod.QbindStorageError("simulated revert failure")

        store.verify_personal = boom_verify
        store.revert_personal_declaration = boom_revert
        try:
            with self.neutral_env():
                qbind.set_email_service(self.service(complete=False))
                message = self.bind_and_confirm()
        finally:
            store.verify_personal = original_verify
            store.revert_personal_declaration = original_revert
        self.assertIn("直接生效未完成", message)
        self.assertIn("批量重同步用户映射 对账", message)
        record = store.get_personal(SCOPE, USER)
        self.assertEqual(record.binding_status, "declared")
        self.assertEqual(record.last_error, "direct_pass_rollback_failed")
        request = store.get_confirmation(self.last_request.request_id)
        self.assertEqual(request.status, "failed")
        self.assertEqual(request.result_code, "failed")


class TestReconcileTail(AutoFallbackBase):
    def test_direct_verified_request_replay_maps_honestly(self):
        # n-c：direct_verified 结果码在请求重放路径有诚实映射。
        with self.neutral_env():
            qbind.set_email_service(self.service(complete=False))
            self.bind_and_confirm()
        request = qbind.get_store().get_confirmation(self.last_request.request_id)
        self.assertEqual(request.result_code, "direct_verified")
        text = qbind._request_message(request)
        self.assertIn("已绑定并生效", text)
        self.assertNotIn("请求状态", text)


if __name__ == "__main__":
    unittest.main()

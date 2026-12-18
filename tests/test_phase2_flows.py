"""Phase 2 新增验收：行锚/降级/对账双拍/群权限矩阵/两拍流/密钥缺失。

基线 204 用例（14 号黑板）之外，本文件按设计 §6 新增清单补齐：
classify_exists 四分支、快照双形态、new=0 开关与降级、懒探测回锚、
对账「预览/执行」双拍、qgcancel 代撤矩阵、两拍绑定流、code_secret 缺失拒发码。
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from test_qbind import qbind
from test_acceptance_matrix import (
    AcceptanceBase,
    FakeEvent,
    FinishSignal,
    PlainArg,
    capture_handler,
    run,
)
from test_batch_mapping import BatchArg
from src.plugins.qbind import group, rebind
from src.plugins.qbind.gensokyo import (
    GensokyoMappingClient,
    GensokyoMappingError,
    GensokyoMappingExistsError,
    GensokyoMappingMissingError,
)
from src.plugins.qbind.mail import (
    MailConfigurationError,
    QbindEmailService,
    SMTPConfig,
)
from src.plugins.qbind.storage import MAPPING_PERSONAL


class TestClassifyExists(unittest.TestCase):
    def test_four_branch_matrix(self):
        want = "1234567"
        held = GensokyoMappingExistsError("已存在", remote_value="7654321")
        same = GensokyoMappingExistsError("已存在", remote_value=want)
        echoless = GensokyoMappingExistsError("已存在", remote_value=None)
        missing = GensokyoMappingMissingError("不存在:999", virtual_id="999")
        self.assertEqual(
            rebind.classify_exists(held, want), rebind.EXISTS_TARGET_HELD
        )
        self.assertEqual(
            rebind.classify_exists(echoless, want), rebind.EXISTS_TARGET_HELD
        )
        self.assertEqual(
            rebind.classify_exists(same, want), rebind.EXISTS_ALREADY_SYNCED
        )
        self.assertEqual(
            rebind.classify_exists(same, want, reclaimed_this_round=True),
            rebind.EXISTS_REPLAY_RECLAIMED,
        )
        self.assertEqual(
            rebind.classify_exists(missing, want), rebind.EXISTS_ANCHOR_MISSING
        )


class TestNormalizeSnapshot(unittest.TestCase):
    def test_null_list_and_wrapped_forms(self):
        # Go 空库 mappings=null、Rust 空库 []、以及裸 {"mappings": [...]}。
        self.assertEqual(rebind.normalize_snapshot(None), [])
        self.assertEqual(rebind.normalize_snapshot({"mappings": None}), [])
        self.assertEqual(rebind.normalize_snapshot({"mappings": []}), [])
        entries = [{"real_id": "1234567", "virtual_id": "111", "username": "u"}]
        self.assertEqual(rebind.normalize_snapshot({"mappings": entries}), entries)
        self.assertEqual(rebind.normalize_snapshot(entries), entries)


class TestGensokyoZeroDeleteSwitch(unittest.TestCase):
    def _client(self):
        return GensokyoMappingClient(base_url="http://127.0.0.1:15630")

    def test_zero_delete_disabled_by_default(self):
        # M-3/Major-2：GSK 版本未活体确认前置零默认关——客户端不得发请求。
        from src.plugins.qbind import gensokyo as gmod

        class BoomHttp:
            def __init__(self, *a, **k):
                raise AssertionError("must not call GSK when disabled")

        with (
            patch.dict("os.environ", {}, clear=False),
            patch.object(gmod.httpx, "AsyncClient", BoomHttp),
        ):
            os.environ.pop("QBIND_GSK_ZERO_DELETE", None)
            client = self._client()
            self.assertFalse(client.allow_zero_delete)
            with self.assertRaises(GensokyoMappingError):
                run(client.unbind_mapping("1234567"))

    def test_zero_delete_allowed_when_switch_on(self):
        from src.plugins.qbind import gensokyo as gmod

        class Resp:
            status_code = 200

            def json(self):
                return {"status": "success"}

        class FakeHttp:
            calls = []

            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            async def get(self, url, *, params, headers=None):
                FakeHttp.calls.append(params)
                return Resp()

        with (
            patch.dict(os.environ, {"QBIND_GSK_ZERO_DELETE": "true"}),
            patch.object(gmod.httpx, "AsyncClient", FakeHttp),
        ):
            client = self._client()
            run(client.unbind_mapping("1234567"))
        self.assertEqual(
            FakeHttp.calls,
            [{"type": "5", "oldRowValue": "1234567", "newRowValue": "0"}],
        )

    def test_force_unbind_disabled_by_default(self):
        client = self._client()
        self.assertFalse(client.allow_force_unbind)
        with self.assertRaises(GensokyoMappingError):
            run(client.force_unbind("1234567"))


class TakeoverFlowBase(AcceptanceBase):
    """邮箱模式 + fake 邮件/fake 映射的个人流基座。"""

    def setUp(self):
        super().setUp()
        from test_personal_takeover import FakeSender

        self.mail_sender = FakeSender()
        self.email_service = QbindEmailService(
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
                required=True,
                code_secret="test-code-secret",
            ),
            sender=self.mail_sender,
        )
        qbind.set_email_service(self.email_service)


class TestTwoStepAndFallbacks(TakeoverFlowBase):
    def test_bind_two_step_no_confirmation_row(self):
        event = FakeEvent("user-a")
        message = run(
            capture_handler(
                qbind.bind, qbind.bind_handler, event, None, PlainArg("1234567")
            )
        )
        self.assertIn("验证码已发到绑定 QQ 的邮箱", message)
        self.assertIsNone(
            qbind.get_store().find_confirmation(
                request_kind="personal_bind",
                bot_scope="bot-a",
                actor_user_id="user-a",
                external_user_id="user-a",
            )
        )
        self.assertEqual(len(self.mail_sender.messages), 1)

    def test_unbind_pending_self_row_still_blocked(self):
        store = qbind.get_store()
        store.declare_personal(
            bot_scope="bot-a",
            external_user_id="user-a",
            canonical_user_id="1234567",
            bound_by_user_id="user-a",
            verification_source="test",
        )
        store.mark_personal_unbind_pending(
            bot_scope="bot-a", external_user_id="user-a"
        )
        message = run(
            capture_handler(
                qbind.bind,
                qbind.bind_handler,
                FakeEvent("user-a"),
                None,
                PlainArg("7654321"),
            )
        )
        self.assertIn("个人绑定正在解绑", message)

    def test_missing_code_secret_refuses_send(self):
        broken = QbindEmailService(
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
                required=True,
                code_secret="",
            ),
            sender=self.mail_sender,
        )
        qbind.set_email_service(broken)
        message = run(
            capture_handler(
                qbind.bind, qbind.bind_handler, FakeEvent("user-a"), None, PlainArg("1234567")
            )
        )
        # C-12：固定文案，不透出密钥缺失细节；挑战不落库。
        self.assertIn("验证码邮件发送失败", message)
        self.assertNotIn("CODE_SECRET", message)
        self.assertEqual(self.mail_sender.messages, [])
        with self.assertRaises(MailConfigurationError):
            broken.new_code("challenge-x")

    def test_unbind_release_failure_is_honest(self):
        store = qbind.get_store()
        store.declare_personal(
            bot_scope="bot-a",
            external_user_id="user-a",
            canonical_user_id="1234567",
            bound_by_user_id="user-a",
            verification_source="test",
        )
        store.verify_personal(
            bot_scope="bot-a",
            external_user_id="user-a",
            verified_by="user-a",
            verification_source="qbind:qq_email",
        )
        record = store.get_personal("bot-a", "user-a")
        store.set_remote_anchor(
            bot_scope="bot-a",
            external_id="user-a",
            mapping_kind=MAPPING_PERSONAL,
            anchor="1234567",
        )
        request = store.create_confirmation(
            request_kind="personal_unbind",
            bot_scope="bot-a",
            actor_user_id="user-a",
            external_user_id="user-a",
            candidate_id="1234567",
            expected_version=record.version,
            ttl_seconds=60,
        )
        self.mapping.clear_error = GensokyoMappingError("server refused", retryable=False)
        result = run(qbind._execute_personal_unbind(FakeEvent("user-a"), request))
        self.assertIn("远端映射暂未清除", result)
        self.assertEqual(self.mapping.clear_calls, ["1234567"])
        self.assertEqual(
            store.get_personal("bot-a", "user-a").binding_status,
            qbind.storage.PERSONAL_REVOKED,
        )

    def test_unbind_shared_anchor_is_deferred_not_cleared(self):
        # M-3：锚被另一生效行共享时，解绑不得置零远端。
        store = qbind.get_store()
        store.declare_personal(
            bot_scope="bot-a",
            external_user_id="user-a",
            canonical_user_id="1234567",
            bound_by_user_id="user-a",
            verification_source="test",
        )
        store.verify_personal(
            bot_scope="bot-a",
            external_user_id="user-a",
            verified_by="user-a",
            verification_source="qbind:qq_email",
        )
        store.declare_personal(
            bot_scope="bot-a",
            external_user_id="user-b",
            canonical_user_id="1234567",
            bound_by_user_id="user-b",
            verification_source="test",
            allow_verified_canonical_reuse=True,
        )
        store.verify_personal(
            bot_scope="bot-a",
            external_user_id="user-b",
            verified_by="user-b",
            verification_source="qbind:qq_email",
        )
        for uid in ("user-a", "user-b"):
            store.set_remote_anchor(
                bot_scope="bot-a",
                external_id=uid,
                mapping_kind=MAPPING_PERSONAL,
                anchor="1234567",
            )
        record = store.get_personal("bot-a", "user-a")
        request = store.create_confirmation(
            request_kind="personal_unbind",
            bot_scope="bot-a",
            actor_user_id="user-a",
            external_user_id="user-a",
            candidate_id="1234567",
            expected_version=record.version,
            ttl_seconds=60,
        )

        result = run(qbind._execute_personal_unbind(FakeEvent("user-a"), request))

        self.assertIn("还和其他生效身份共用同一个锚", result)
        self.assertEqual(self.mapping.clear_calls, [])
        self.assertEqual(
            store.get_personal("bot-a", "user-a").binding_status,
            qbind.storage.PERSONAL_REVOKED,
        )
        self.assertEqual(
            store.get_personal("bot-a", "user-b").binding_status,
            qbind.storage.PERSONAL_VERIFIED,
        )

    def test_group_unbind_shared_anchor_is_deferred_not_cleared(self):
        # N-1：另一 Bot 的生效群行共享同锚时，本群解绑不得置零远端群行。
        store = qbind.get_store()
        for scope, virtual in (("bot-a", "group-a1"), ("bot-b", "group-b1")):
            store.apply_verified_group(
                bot_scope=scope,
                virtual_group_id=virtual,
                real_group_id="9876543",
                group_name=None,
                bound_by_user_id="admin-1",
                verified_by="admin-1",
                verification_source="test",
            )
            store.set_remote_anchor(
                bot_scope=scope,
                external_id=virtual,
                mapping_kind="group",
                anchor="9876543",
            )
        record = store.get_group("bot-a", "group-a1")
        request = store.create_confirmation(
            request_kind="group_unbind",
            bot_scope="bot-a",
            actor_user_id="admin-1",
            external_group_id="group-a1",
            expected_version=record.version,
            ttl_seconds=60,
        )

        message = run(
            capture_handler(
                group.qgunbind,
                group.qgunbind_handler,
                FakeEvent("admin-1", group_id="group-a1", role="owner"),
                PlainArg(request.request_id),
            )
        )

        self.assertIn("还和其他生效群共用同一个锚", message)
        self.assertEqual(self.mapping.group_clear_calls, [])
        self.assertEqual(
            store.get_group("bot-a", "group-a1").binding_status,
            qbind.storage.GROUP_REVOKED,
        )

    def test_lazy_probe_backfills_anchor(self):
        from test_acceptance_matrix import FakeMapping as AcceptanceFakeMapping

        class ProbingMapping(AcceptanceFakeMapping):
            async def probe_row(self, value):
                return "1234567"

        store = qbind.get_store()
        store.declare_personal(
            bot_scope="bot-a",
            external_user_id="user-a",
            canonical_user_id="1234567",
            bound_by_user_id="user-a",
            verification_source="test",
        )
        store.verify_personal(
            bot_scope="bot-a",
            external_user_id="user-a",
            verified_by="user-a",
            verification_source="qbind:qq_email",
        )
        probing = ProbingMapping()
        qbind.set_mapping_client(probing)
        run(qbind.sync_verified_personal_mapping("bot-a", "user-a"))
        record = store.get_personal("bot-a", "user-a")
        # 首次写：probe 回填锚=1234567 后 type=5(锚→real)（不是恒用 virtual）。
        self.assertEqual(probing.set_calls[0], ("1234567", "1234567"))
        self.assertEqual(record.remote_anchor, "1234567")


class TestReconcileDoubleStep(TakeoverFlowBase):
    def _seed_revoked(self):
        store = qbind.get_store()
        store.declare_personal(
            bot_scope="bot-a",
            external_user_id="ghost-user",
            canonical_user_id="1234567",
            bound_by_user_id="ghost-user",
            verification_source="test",
        )
        store.verify_personal(
            bot_scope="bot-a",
            external_user_id="ghost-user",
            verified_by="ghost-user",
            verification_source="qbind:qq_email",
        )
        store.mark_personal_unbind_pending(
            bot_scope="bot-a", external_user_id="ghost-user"
        )
        store.complete_personal_unbind(
            bot_scope="bot-a",
            external_user_id="ghost-user",
            operation_id="seed",
        )
        return store

    def _snapshot_mapping(self):
        from test_acceptance_matrix import FakeMapping as AcceptanceFakeMapping

        class SnapshotMapping(AcceptanceFakeMapping):
            def __init__(self):
                super().__init__()
                self.snapshot = [
                    {
                        "real_id": "1234567",
                        "virtual_id": "ghost-user-remote",
                        "username": "",
                    }
                ]

            async def fetch_snapshot(self):
                return {"mappings": self.snapshot, "count": len(self.snapshot)}

        return SnapshotMapping()

    def _invoke(self, text):
        from types import SimpleNamespace

        async def finish(value=None, *a, **k):
            raise FinishSignal(value)

        matcher = SimpleNamespace(finish=finish)
        return run(
            capture_handler(
                matcher,
                qbind.handle_personal_mapping_resync,
                SimpleNamespace(),
                matcher,
                BatchArg(text),
            )
        )

    def test_reconcile_preview_lists_residual(self):
        self._seed_revoked()
        mapping = self._snapshot_mapping()
        qbind.set_mapping_client(mapping)
        report = self._invoke("对账")
        self.assertIn("远端残留 1 条", report)
        self.assertIn("批量重同步用户映射 对账 执行", report)
        self.assertEqual(mapping.clear_calls, [])

    def test_reconcile_execute_clears_and_audits(self):
        store = self._seed_revoked()
        del store
        mapping = self._snapshot_mapping()
        qbind.set_mapping_client(mapping)
        report = self._invoke("对账 执行")
        self.assertIn("补清 1 条", report)
        self.assertEqual(mapping.clear_calls, ["1234567"])
        audits = qbind.get_store().list_audit(limit=50)
        self.assertTrue(
            any(row["event_type"] == "personal.reconciled" for row in audits)
        )

    def test_reconcile_lists_shared_anchor_group(self):
        # M-3 修复通道：共享锚的生效行对必须出现在「共锚半态」桶。
        store = qbind.get_store()
        store.declare_personal(
            bot_scope="bot-a", external_user_id="shared-a",
            canonical_user_id="1234567", bound_by_user_id="shared-a",
            verification_source="test",
        )
        store.verify_personal(
            bot_scope="bot-a", external_user_id="shared-a",
            verified_by="shared-a", verification_source="test",
        )
        store.declare_personal(
            bot_scope="bot-a", external_user_id="shared-b",
            canonical_user_id="1234567", bound_by_user_id="shared-b",
            verification_source="test",
            allow_verified_canonical_reuse=True,
        )
        store.verify_personal(
            bot_scope="bot-a", external_user_id="shared-b",
            verified_by="shared-b", verification_source="test",
        )
        mapping = self._snapshot_mapping()
        mapping.snapshot = []
        qbind.set_mapping_client(mapping)

        report = self._invoke("对账")
        self.assertIn("共锚半态 1 组", report)

    def test_reconcile_group_residual_clears_and_skips_shared(self):
        # N-1 群侧收敛：撤销群行的远端残骸进残留桶；无共有人→执行拍补清，
        # 有其他生效群共享同锚→执行拍跳过计数。
        store = qbind.get_store()
        store.apply_verified_group(
            bot_scope="bot-a",
            virtual_group_id="group-gone",
            real_group_id="9876543",
            group_name=None,
            bound_by_user_id="admin-1",
            verified_by="admin-1",
            verification_source="test",
        )
        store.set_remote_anchor(
            bot_scope="bot-a",
            external_id="group-gone",
            mapping_kind="group",
            anchor="9876543",
        )
        store.revoke_group(
            bot_scope="bot-a",
            virtual_group_id="group-gone",
            actor_user_id="admin-1",
        )
        mapping = self._snapshot_mapping()
        mapping.snapshot = [
            {"real_id": "9876543", "virtual_id": "row-old", "username": ""}
        ]
        qbind.set_mapping_client(mapping)

        preview = self._invoke("对账")
        self.assertIn("远端残留 1 条", preview)
        self.assertIn("群已撤销（虚拟群 group-gone）", preview)
        executed = self._invoke("对账 执行")
        self.assertIn("补清 1 条", executed)
        self.assertEqual(mapping.group_clear_calls, ["9876543"])

        # 现在另一个 Bot 的生效群行共享同锚——新产生的残留必须被跳过不清。
        store.apply_verified_group(
            bot_scope="bot-b",
            virtual_group_id="group-live",
            real_group_id="7654321",
            group_name=None,
            bound_by_user_id="admin-1",
            verified_by="admin-1",
            verification_source="test",
        )
        store.set_remote_anchor(
            bot_scope="bot-b",
            external_id="group-live",
            mapping_kind="group",
            anchor="7654321",
        )
        store.apply_verified_group(
            bot_scope="bot-c",
            virtual_group_id="group-dead",
            real_group_id="7654321",
            group_name=None,
            bound_by_user_id="admin-1",
            verified_by="admin-1",
            verification_source="test",
            allow_replace=True,
        )
        store.set_remote_anchor(
            bot_scope="bot-c",
            external_id="group-dead",
            mapping_kind="group",
            anchor="7654321",
        )
        store.revoke_group(
            bot_scope="bot-c",
            virtual_group_id="group-dead",
            actor_user_id="admin-1",
        )
        mapping.snapshot = [
            {"real_id": "7654321", "virtual_id": "row-live", "username": ""},
        ]
        executed = self._invoke("对账 执行")
        self.assertIn("共锚跳过 1 条", executed)
        self.assertEqual(mapping.group_clear_calls, ["9876543"])

    def test_reconcile_degrades_without_snapshot(self):
        qbind.set_mapping_client(self.mapping)  # 无 fetch_snapshot 的旧 fake

        report = self._invoke("对账")
        self.assertIn("远端快照暂不可用", report)


class GroupFlowBase(AcceptanceBase):
    def group_event(self, user_id: str, role: str, group_id="virtual-group-1"):
        event = FakeEvent(user_id, group_id=group_id, role=role)
        event.message_type = "group"
        return event


class TestGroupCancelMatrix(GroupFlowBase):
    def _pending_request(self, actor: str):
        return qbind.get_store().create_confirmation(
            request_kind="group_bind",
            bot_scope="bot-a",
            actor_user_id=actor,
            external_group_id="virtual-group-1",
            candidate_id="9876543",
            ttl_seconds=300,
        )

    def _invoke_cancel(self, event, token: str):
        return run(
            capture_handler(
                group.qgcancel, group.qgcancel_handler, event, PlainArg(token)
            )
        )

    def test_owner_can_supersede_admin_request_with_audit(self):
        request = self._pending_request("admin-1")
        message = self._invoke_cancel(self.group_event("owner-1", "owner"), request.request_id)
        self.assertIn("已撤销", message)
        canceled = qbind.get_store().get_confirmation(request.request_id)
        self.assertEqual(canceled.status, qbind.storage.REQUEST_CANCELED)
        self.assertEqual(canceled.result_code, "operator_canceled")
        audits = qbind.get_store().list_audit(limit=50)
        self.assertTrue(
            any(row["event_type"] == "group.request_superseded" for row in audits)
        )

    def test_admin_cannot_supersede_under_owner_only_default(self):
        request = self._pending_request("owner-1")
        message = self._invoke_cancel(self.group_event("admin-2", "admin"), request.request_id)
        self.assertIn("没有操作权限", message)
        kept = qbind.get_store().get_confirmation(request.request_id)
        self.assertEqual(kept.status, qbind.storage.REQUEST_PENDING)

    def test_member_cannot_supersede(self):
        request = self._pending_request("admin-1")
        message = self._invoke_cancel(self.group_event("member-1", "member"), request.request_id)
        self.assertIn("没有操作权限", message)

    def test_operator_can_cancel_own_request(self):
        request = self._pending_request("admin-1")
        message = self._invoke_cancel(self.group_event("admin-1", "admin"), request.request_id)
        self.assertIn("已取消", message)

    def test_repeated_supersede_writes_single_audit(self):
        # m-5：no-op 取消（行已是终态）不得再伪造 supersede 审计。
        request = self._pending_request("admin-1")
        store = qbind.get_store()
        store.cancel_confirmation(
            request.request_id,
            result_code="operator_canceled",
            actor_user_id="owner-1",
            operation_id=request.request_id,
        )
        store.cancel_confirmation(
            request.request_id,
            result_code="operator_canceled",
            actor_user_id="owner-1",
            operation_id=request.request_id,
        )
        audits = store.list_audit(limit=50)
        events = [
            row for row in audits if row["event_type"] == "group.request_superseded"
        ]
        self.assertEqual(len(events), 1)


class TestRebindPureHelpers(unittest.TestCase):
    def test_release_remote_three_states(self):
        class OkClient:
            allow_zero_delete = True

            def __init__(self):
                self.calls = []

            async def unbind_mapping(self, anchor):
                self.calls.append(anchor)

        client = OkClient()
        self.assertEqual(run(rebind.release_remote(client, anchor="1234567")), rebind.RELEASE_CLEANED)
        self.assertEqual(client.calls, ["1234567"])

        class MissingClient:
            allow_zero_delete = True

            async def unbind_mapping(self, anchor):
                raise GensokyoMappingMissingError("不存在:1", virtual_id="1")

        self.assertEqual(
            run(rebind.release_remote(MissingClient(), anchor="1")),
            rebind.RELEASE_CLEANED,
        )

        class RefusedClient:
            allow_zero_delete = True

            async def unbind_mapping(self, anchor):
                raise GensokyoMappingError("bad request", retryable=False)

        self.assertEqual(
            run(rebind.release_remote(RefusedClient(), anchor="1")),
            rebind.RELEASE_REFUSED,
        )

        class UnknownClient:
            allow_zero_delete = True

            async def unbind_mapping(self, anchor):
                raise GensokyoMappingError("timeout", retryable=True)

        self.assertEqual(
            run(rebind.release_remote(UnknownClient(), anchor="1")),
            rebind.RELEASE_UNKNOWN,
        )
        self.assertEqual(
            run(rebind.release_remote(OkClient(), anchor=None)),
            rebind.RELEASE_REFUSED,
        )

        class DisabledClient:
            allow_zero_delete = False

            async def unbind_mapping(self, anchor):  # pragma: no cover
                raise AssertionError("must not call GSK when disabled")

        self.assertEqual(
            run(rebind.release_remote(DisabledClient(), anchor="1")),
            rebind.RELEASE_DISABLED,
        )


if __name__ == "__main__":
    unittest.main()

"""Phase B 显式上报接线回归：假 Provider 断言 record 参数 + 降级路径零抛。

模块级引导沿用 test_qbind.py 配方（nonebot.init + 一次性 store/data 目录 +
把 amia_core 指向 sibling 隔离副本），验证 _su_record 的契约参数与
Provider 缺失 / registry 损坏时的静默降级，并驱动 confirm 直通成功路径
断言「绑定成功」恰计 1 次。
"""

from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import nonebot

# 幂等初始化：discover 会先导入 test_qbind（其 nonebot.init() 已装好 loguru
# handler，failure_log 镜像也在那时挂上）；这里再 init 一次会把 handler 清掉。
try:
    nonebot.get_driver()
except Exception:
    nonebot.init()

# failure_log 写入时**逐次**重读 QBIND_DATA_DIR/QBIND_DB_PATH（failure_log.py:38-39
# 实测），而 test_qbind 把 import 期目录冻结进了它的用例断言；这里必须「临时重定向
# → 触发加载 → 立刻恢复」，否则同进程 discover 会把镜像行写进本文件自己的目录。
_IMPORT_STORE_ROOT = Path(tempfile.mkdtemp(prefix="qbind-su-import-store-"))
atexit.register(shutil.rmtree, _IMPORT_STORE_ROOT, ignore_errors=True)
_saved_env = {
    key: os.environ.get(key) for key in ("QBIND_DB_PATH", "QBIND_DATA_DIR")
}
os.environ["QBIND_DB_PATH"] = str(_IMPORT_STORE_ROOT / "qbind.sqlite3")
os.environ["QBIND_DATA_DIR"] = str(_IMPORT_STORE_ROOT)

from standalone_loader import load_core, load_qbind  # noqa: E402

core = load_core()
_real_require = nonebot.require
nonebot.require = lambda name: core if name == "amia_core" else _real_require(name)
qbind = load_qbind()

for _key, _value in _saved_env.items():
    if _value is None:
        os.environ.pop(_key, None)
    else:
        os.environ[_key] = _value


class SuRecordTests(unittest.TestCase):
    def setUp(self):
        self._orig_registry = qbind.registry
        self._orig_core = qbind._core

    def tearDown(self):
        qbind.registry = self._orig_registry
        qbind._core = self._orig_core

    def test_record_called_with_contract_kwargs(self):
        calls = []

        class FakeProvider:
            async def record(self, **kwargs):
                calls.append(kwargs)
                return {"queued": 1}

        qbind.registry = SimpleNamespace(
            get_stats_provider=lambda name: FakeProvider() if name == "summary" else None
        )
        asyncio.run(
            qbind._su_record("绑定成功", trigger_user=123, trigger_group=456)
        )
        self.assertEqual(
            calls,
            [
                {
                    "feature": "绑定成功",
                    "plugin": "Amia-plugin-qbind",
                    "delta": 1,
                    "source": "explicit",
                    "trigger_user": "123",
                    "trigger_group": "456",
                }
            ],
        )

    def test_missing_provider_and_broken_registry_degrade_silently(self):
        qbind.registry = SimpleNamespace(get_stats_provider=lambda _name: None)
        asyncio.run(qbind._su_record("顶替成功"))
        qbind.registry = SimpleNamespace(
            get_stats_provider=lambda _name: (_ for _ in ()).throw(
                RuntimeError("registry 损坏")
            )
        )
        asyncio.run(qbind._su_record("解绑", trigger_user=1))  # 不得抛出


class _FinishSignal(Exception):
    def __init__(self, value):
        super().__init__(str(value))
        self.value = value


class _PlainArg:
    def __init__(self, value: str = ""):
        self.value = value

    def extract_plain_text(self) -> str:
        return self.value


class _FakeEvent:
    def __init__(self, user_id: str, *, self_id: str = "bot-a"):
        self.self_id = self_id
        self.user_id = user_id
        self.group_id = None
        self.message_id = str(id(self))
        self.message_type = "private"
        self.sender = SimpleNamespace(role="member")

    def get_user_id(self) -> str:
        return self.user_id

    def get_plaintext(self) -> str:
        return ""


class _FakeBot:
    async def get_group_info(self, *, group_id: str):
        return {"group_name": f"group-{group_id}"}

    async def send(self, event, message):
        return None


class _FakeMapping:
    allow_zero_delete = True
    allow_force_unbind = False

    async def set_personal_mapping(self, virtual_user_id, real_qq):
        return None

    async def clear_personal_mapping(self, virtual_user_id):
        return None

    async def unbind_mapping(self, row_anchor):
        return None


class ConfirmDirectPassRecordTests(unittest.TestCase):
    """#83 直通（邮箱模式未启用）成功收口必须补记恰 1 次「绑定成功」。"""

    def setUp(self):
        from src.plugins.qbind.mail import QbindEmailService, SMTPConfig

        self._orig_registry = qbind.registry
        self._orig_core = qbind._core
        self._orig_email = qbind._email_service
        self._orig_mapping = qbind._mapping_client
        self._orig_markdown = qbind.USE_MARKDOWN
        self.temporary = tempfile.TemporaryDirectory(prefix="qbind-su-confirm-")
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        qbind.configure_storage(root / "qbind.sqlite3", root / "binds.json")
        # host 为空 + required=False：email_verification_required() 回退 False → 直通。
        qbind.set_email_service(
            QbindEmailService(
                SMTPConfig(
                    host="",
                    port=465,
                    use_ssl=True,
                    username="",
                    password="",
                    from_address="",
                    timeout_seconds=15.0,
                    challenge_ttl_seconds=600.0,
                    max_attempts=5,
                    resend_cooldown_seconds=60.0,
                    required=False,
                    code_secret="test-only",
                )
            )
        )
        qbind.set_mapping_client(_FakeMapping())
        qbind.USE_MARKDOWN = False
        qbind._last_cmd_time.clear()

        self.calls: list[dict] = []
        calls = self.calls

        class RecordingProvider:
            async def record(self, **kwargs):
                calls.append(kwargs)
                return {"queued": 1}

        qbind.registry = SimpleNamespace(
            get_stats_provider=lambda name: (
                RecordingProvider() if name == "summary" else None
            )
        )

    def tearDown(self):
        qbind.registry = self._orig_registry
        qbind._core = self._orig_core
        qbind.set_email_service(self._orig_email)
        qbind.set_mapping_client(self._orig_mapping)
        qbind.USE_MARKDOWN = self._orig_markdown

    def test_confirm_direct_pass_records_bind_success_once(self):
        request = qbind.get_store().create_confirmation(
            request_kind="personal_bind",
            bot_scope="bot-a",
            actor_user_id="user-a",
            external_user_id="user-a",
            candidate_id="1234567",
            ttl_seconds=60,
        )

        async def finish(value=None, *unused_args, **unused_kwargs):
            raise _FinishSignal(value)

        original = qbind.confirm.finish
        qbind.confirm.finish = finish
        try:
            with self.assertRaises(_FinishSignal) as ctx:
                asyncio.run(
                    qbind.confirm_handler(
                        _FakeEvent("user-a"),
                        _FakeBot(),
                        _PlainArg(request.request_id),
                    )
                )
        finally:
            qbind.confirm.finish = original
        self.assertIn("已绑定并生效", str(ctx.exception.value))
        # 恰 1 次「绑定成功」：与 qbindcode 三点互斥，直通路径不得重复或漏计。
        self.assertEqual([call["feature"] for call in self.calls], ["绑定成功"])
        self.assertEqual(
            self.calls[0],
            {
                "feature": "绑定成功",
                "plugin": "Amia-plugin-qbind",
                "delta": 1,
                "source": "explicit",
                "trigger_user": "user-a",
                "trigger_group": None,
            },
        )


if __name__ == "__main__":
    unittest.main()

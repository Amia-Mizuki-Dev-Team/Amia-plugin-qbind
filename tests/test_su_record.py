"""Phase B 显式上报接线回归：假 Provider 断言 record 参数 + 降级路径零抛。

模块级引导沿用 test_qbind.py 配方（nonebot.init + 一次性 store/data 目录 +
把 amia_core 指向 sibling 隔离副本），只验证 _su_record 的契约参数与
Provider 缺失 / registry 损坏时的静默降级，不驱动绑定业务流。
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


if __name__ == "__main__":
    unittest.main()

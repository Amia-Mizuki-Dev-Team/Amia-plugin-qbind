# QBind 规范例外自登记（SPEC-13.4）

组件：Amia-plugin-qbind · 规范版本：spec-v1.2 · 本文与 README「规范遵循」槽位联动。
每条含：条款编号 / 影响角色 / 偏离内容 / 收敛触发条件 / owner / 状态 / 复查日期。

## SPEC-3.3 · 单文件不超过 400 行、单函数不超过 60 行

- 条款编号：SPEC-3.3
- 影响角色：维护者、代码评审代理
- 偏离内容（2026-12-19 实测）：`__init__.py` 3436 行、`storage.py` 4077 行、`group.py` 2205 行、`rebind.py` 517 行，均超 400 行预算；重构路径上的函数也未全部收敛到 60 行（实测 `_finalize_personal_email_binding` 136 行、`qbindcode_handler` 245 行、`execute_takeover` 124 行、`_confirm_group_bind` 287 行）。本期实际完成的是：编排逻辑（顶替/清理/对账）从呈现层拆出独立 `rebind.py` 模块、存储原语下沉单事务，未做整体拆包。
- 收敛触发条件：下一次涉及这两个文件 500 行以上改动的功能批次，或 2027-Q1 前，按 SPEC-3.2 目录形态拆分 api/services，并将上述命名函数拆到 ≤60 行。
- owner：qbind 维护组
- 状态：open
- 复查日期：2027-01-31

## SPEC-7.2 · 文件与目录路径只允许经官方 localstore 获取

- 条款编号：SPEC-7.2
- 影响角色：部署管理员
- 偏离内容：数据库与审计日志默认落在插件目录 `data/`（可用 `QBIND_DB_PATH`/`QBIND_DATA_DIR` 覆盖），未接入 `nonebot_plugin_localstore`；与仓内既有运行时数据布局一致，改动会迁移生产数据。
- 收敛触发条件：生态级 localstore 迁移批次统一处理（涉及既有部署数据搬迁方案）。
- owner：qbind 维护组
- 状态：open
- 复查日期：2027-01-31

## SPEC-7.4 · 必须交付有序、可重放的迁移执行路径

- 条款编号：SPEC-7.4
- 影响角色：部署管理员、测试代理
- 偏离内容：沿用 `_initialise` 幂等建表 + 守卫式 `ALTER TABLE ADD COLUMN`（含本期 remote_anchor 列与回填、`replacement_events` 新表），无版本化有序迁移器。每条变更自身幂等、可重放，但没有序号簿籍。
- 收敛触发条件：出现第一条不可幂等表达的数据迁移（如列改名/表合并）时引入版本化迁移器。
- owner：qbind 维护组
- 状态：open
- 复查日期：2027-01-31

## SPEC-7.5 · 事务与并发基线

- 条款编号：SPEC-7.5
- 影响角色：部署管理员
- 偏离内容：SQLite 直连 + `busy_timeout` 固定 5s + 应用层写锁；顶替链的远端清理与本地事务非原子（残留中间态由对账桶收敛），未做 busy 有限重试退避封装。
- 收敛触发条件：出现多进程并发写库的部署形态，或对账发现不可收敛的中间态残留。
- owner：qbind 维护组
- 状态：open
- 复查日期：2027-01-31

## SPEC-9.3 · 会话控制只用 got/Arg 注入与同步读取器

- 条款编号：SPEC-9.3
- 影响角色：维护者
- 偏离内容：存量部分 handler 直接读取 `event`/`MessageEvent` 字段（sender.role、group_id 等）做门禁与上下文解析，未全部改为参数注入；本期新增代码沿用仓内既有形态，未顺带重构不相交路径。
- 收敛触发条件：SPEC-3.3 拆包批次中随 handler 重写一并收敛。
- owner：qbind 维护组
- 状态：open
- 复查日期：2027-01-31

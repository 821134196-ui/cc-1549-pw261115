# defaultdb：支持在线改默认值的微型关系库

零依赖纯 Python 实现。所有状态收敛到**一个只追加的 JSONL 事件日志**
（`events.log`），内存表随时可由日志完整重放，备份就是日志文件的
物理副本。

## 运行

```bash
python3 -m unittest tests.test_defaultdb -v   # 7 个测试
python3 demo.py                                # 端到端时间线演示
```

## 1. 数据模型：稀疏行 + 默认值版本目录

数据行稀疏存储，**缺列不落盘**。备份/日志里一列缺失有两种含义，
两种含义用同一条规则解析：

| 缺列含义 | 判定与解析 |
| --- | --- |
| 写入时这列还不存在（后 ADD COLUMN） | 行出生时间戳早于该列首个默认版本，回退适用该列初始默认 |
| 该行沿用了写入时的默认值 | 按行出生时间戳 `asof` 找 `since <= asof < until` 的默认版本 |

**显式空值单独处理**：写入 `NULL` 时以 `None` 占位真实落盘，读取时
来源标记为 `null`，永远不会被默认值覆盖。缺列（键不存在）与
显式 NULL（键存在且值为 `None`）在物理上即可区分。

每行在 INSERT 事件里携带出生时间戳 `asof`（= 提交事件序号），
UPDATE 不改变它——这是"回填停住时更新另一列"不影响缺列解析的关键。

## 2. 在线改默认值（DDL 不重写表）

`SET DEFAULT` 只做两件事：把当前默认版本的区间闭合（写 `until`），
追加一个新版本（`SET_DEFAULT` 事件）。不触碰任何存量行，O(1) 完成，
锁粒度只在目录上。思路对应 PostgreSQL 11 的 fast default，区别是
本实现保留**完整版本链**，支持反复在线修改。

## 3. 两条读取路径

**即时路径（fast default）**——默认开启。读取时遇到缺列，用行的
`asof` 在该列默认版本链上做一次区间查找，当场补出值。
`get_explained()` 额外返回每列来源（`stored` / `null` /
`default`(含版本号) / `absent`），默认值来源随时可溯源。

**后台回填路径**——`backfill_column(table, column, batch_size,
max_batches)`：

- 分批扫描，每批先写 `BACKFILL_BATCH`（物化值进日志），再写
  `BACKFILL_PROGRESS` 水位 `(start_id, end_id, done_upto)`；
- 只补**仍然缺失**的键，显式值、显式 NULL、已物化值一律不动，
  重放天然幂等；崩溃在两事件之间，重启后从水位安全续跑；
- `max_batches` 让回填可以停在任意批次边界，期间普通读写照常。

## 4. 回填完成后，哪些旧规则可以删除

`archive_stale_defaults()` 的规则：

1. **前置条件**：该列回填状态为 `done`（所有存量行都已物化，
   即时补缺对存量行不再需要任何历史版本）。未完成时调用直接报错。
2. **可删的只是热目录里的历史版本**（`until` 非空、已被取代的
   `DefaultVersion`），打 `archived` 标记并写 `ARCHIVE_DEFAULT`
   事件，查询热路径从此跳过它们。
3. **当前生效版本不能删**：新写入的行仍可能缺列、需要它即时补值。
4. **事件日志里的原始 `SET_DEFAULT` / `ADD COLUMN` 事件永不物理
   删除**：旧备份可能取于回填之前，其中的行仍是缺列的，恢复后必须
   靠这些历史事件重建版本链才能读出正确值。"删规则"只是热目录的
   内存归档，不是日志清理（日志清理需要独立的、确认无更旧备份存活
   的保留策略，本实现刻意不做）。

## 5. 备份、重启与回滚

- **备份**：`backup()` 复制整个日志，默认值完整历史随备份带走，
  无需额外元数据。
- **重启**：Engine 构造时从头重放日志，表结构、版本链、稀疏数据、
  回填水位、归档标记全部重建。
- **回滚**：`restore()` 用备份字节原子替换日志后重放。演示与测试
  验证：回滚到"回填尚未开始"的备份后，批量导入的缺列行仍按各自
  写入时刻解析出 `express`，老行是 `normal`、新行是 `economy`。

## 6. 事件清单

| 事件 | 作用 |
| --- | --- |
| `CREATE_TABLE` | 建表（含初始默认，版本 since=0） |
| `ADD_COLUMN` | 在线加列；带默认时老行缺列、走同一补缺规则 |
| `SET_DEFAULT` | 闭合旧版本区间，追加新默认版本 |
| `INSERT` | 稀疏行数据 + 出生时间戳 asof |
| `UPDATE` | 只改给定列，asof 不变 |
| `BACKFILL_BATCH` / `BACKFILL_PROGRESS` | 分批物化与水位 |
| `ARCHIVE_DEFAULT` | 回填完成后热目录规则归档 |

## 7. SQL 门面

`sql_facade.py` 提供小型分词器，支持 `CREATE TABLE`、
`ALTER TABLE ... SET DEFAULT / ADD COLUMN`、`INSERT`、`UPDATE`、
`SELECT * ... WHERE id = n`、`EXPLAIN SELECT ...`（带来源）、
`BACKFILL ... BATCH n MAX_BATCHES m`。

## 目录结构

```
defaultdb/
  events.py      # 只追加 JSONL 日志、fsync、备份替换
  engine.py      # 重放、DDL/DML、即时路径、回填、归档
  sql_facade.py  # 极简 SQL 门面
  errors.py
tests/test_defaultdb.py
demo.py          # 题目时间线的端到端演示
```

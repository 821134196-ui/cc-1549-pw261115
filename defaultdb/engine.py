"""微型关系库引擎。

核心设计（对照 PostgreSQL 11 fast default 的思路，并扩展为支持
在线反复修改默认值）：

1. 数据行稀疏存储，缺列 *不* 落盘。备份/日志里一列缺失有两种含义：
   - 该行写入时该列还不存在（列是后来 ADD COLUMN 加的）；
   - 该行写入时沿用了当时的默认值。
   两种情况都按同一规则处理：读取时按行的出生时间戳 asof_ts，
   到该列的默认值历史中找当时生效的版本。

2. 显式空值不能和"缺列"混为一谈，因此写入时显式 NULL 会以
   ``None`` 占位落在行数据里，读取时原样返回 NULL，绝不被默认值
   覆盖。

3. 两条读取路径：
   - 即时路径（fast default）：缺列不落盘，读取瞬间按 asof_ts 查
     默认值历史即时补出，O(1) 内存查找，零表重写；
   - 后台回填路径：分批把缺列物化进数据行，带水位进度，可随时
     停在批次边界，重启后从水位续跑。回填期间用户写入照常进行，
     回填只补"仍然缺失"的列，绝不覆盖已物化值和显式 NULL。

4. 默认值历史（DEFAULT_VERSION 事件）和数据一样在只追加日志里，
   备份复制整个日志，因此恢复旧备份后，行的默认值来源照样查得到。
   回填完成后，热目录里的即时补缺规则才能归档；事件日志中的
   原始事件永不删除，旧备份恢复仍然需要它们。
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from typing import Any, Optional

from .errors import ConstraintError, NotFoundError, SchemaError
from .events import EventLog, LOG_NAME

# 哨兵：行字典里完全没有这个键（区别于显式 NULL 的 None）
MISSING = object()

_SUPPORTED_TYPES = {"int", "text", "bool"}


# --------------------------------------------------------------------------
# 内存目录结构（全部可由事件重放重建）
# --------------------------------------------------------------------------

@dataclass
class DefaultVersion:
    """一列默认值的一个历史版本（半开时间区间 [since, until)）。"""

    since: int
    value: Any                 # 默认值；None 表示显式默认 NULL
    until: Optional[int] = None  # 被下一版本取代的时刻；None = 当前版本
    archived: bool = False       # 回填完成后热规则可归档，日志事件不删


@dataclass
class Column:
    name: str
    dtype: str
    nullable: bool
    defaults: list[DefaultVersion] = field(default_factory=list)
    # 回填状态：None=无需回填 / 未开始；(start_id, end_id, done_upto)=进行中；
    # "done"=全部物化完成
    backfill: Any = None


@dataclass
class Table:
    name: str
    columns: dict[str, Column]
    order: list[str]                            # 列顺序
    rows: dict[int, dict[str, Any]]             # row_id -> 稀疏行数据
    asof: dict[int, int] = field(default_factory=dict)  # row_id -> 出生时间戳
    next_id: int = 1


class Engine:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(path, exist_ok=True)
        self.log = EventLog(path)
        self.tables: dict[str, Table] = {}
        self.tick: int = 0  # 逻辑时钟，事件序号即提交时间戳
        self._replay()

    def close(self) -> None:
        self.log.close()

    # ------------------------------------------------------------------ #
    # 事件提交与重放
    # ------------------------------------------------------------------ #

    def _commit(self, name: str, payload: dict[str, Any]) -> int:
        """在线路径：推进时钟、落日志（fsync）、应用到内存状态。"""
        self.tick += 1
        self.log.append(name, payload, self.tick)
        self._apply(name, payload, self.tick, replay=False)
        return self.tick

    def _replay(self) -> None:
        """重启路径：从头重放日志，重建目录、数据与回填进度。"""
        for event in EventLog.read_all(self.path):
            self.tick = event.seq
            self._apply(event.name, event.payload, event.seq, replay=True)

    def _apply(self, name: str, p: dict[str, Any], ts: int,
               replay: bool) -> None:
        if name == "CREATE_TABLE":
            self._apply_create_table(p)
        elif name == "SET_DEFAULT":
            self._apply_set_default(p, ts)
        elif name == "ADD_COLUMN":
            self._apply_add_column(p, ts)
        elif name == "INSERT":
            self._apply_insert(p)
        elif name == "UPDATE":
            self._apply_update(p)
        elif name == "BACKFILL_BATCH":
            self._apply_backfill_batch(p)
        elif name == "BACKFILL_PROGRESS":
            self._apply_backfill_progress(p)
        elif name == "ARCHIVE_DEFAULT":
            self._apply_archive_default(p)
        else:
            raise SchemaError(f"未知事件类型: {name}")

    # ------------------------------------------------------------------ #
    # DDL
    # ------------------------------------------------------------------ #

    def create_table(self, table: str, columns: list[dict[str, Any]]) -> None:
        """columns: [{"name","type","nullable","default"(可选)}]。"""
        if table in self.tables:
            raise SchemaError(f"表已存在: {table}")
        self._commit("CREATE_TABLE", {"table": table, "columns": columns})

    def _apply_create_table(self, p: dict[str, Any]) -> None:
        cols: dict[str, Column] = {}
        order: list[str] = []
        for c in p["columns"]:
            if c["type"] not in _SUPPORTED_TYPES:
                raise SchemaError(f"不支持的类型: {c['type']}")
            col = Column(name=c["name"], dtype=c["type"],
                         nullable=c.get("nullable", True))
            if "default" in c:
                col.defaults.append(
                    DefaultVersion(since=0, value=c["default"])
                )
            cols[c["name"]] = col
            order.append(c["name"])
        self.tables[p["table"]] = Table(
            name=p["table"], columns=cols, order=order, rows={}
        )

    def set_default(self, table: str, column: str, value: Any) -> int:
        """在线改默认值：只写一条新版本事件，不碰任何存量行。"""
        col = self._column(table, column)
        self._check_type(col, value)
        ts = self._commit(
            "SET_DEFAULT",
            {"table": table, "column": column, "value": value},
        )
        # 存量行还没物化这一列 -> 历史版本仍要保留给即时路径
        if col.backfill != "done":
            col.backfill = None
        return ts

    def _apply_set_default(self, p: dict[str, Any], ts: int) -> None:
        col = self._column(p["table"], p["column"])
        current = self._current_default(col)
        if current is not None:
            current.until = ts
        col.defaults.append(
            DefaultVersion(since=ts, value=p["value"])
        )

    def add_column(self, table: str, name: str, dtype: str,
                   nullable: bool = True, default: Any = MISSING) -> None:
        """在线加列。带默认值时老行不落盘，走即时/回填两条同样的路径。"""
        tbl = self._table(table)
        if name in tbl.columns:
            raise SchemaError(f"列已存在: {name}")
        if dtype not in _SUPPORTED_TYPES:
            raise SchemaError(f"不支持的类型: {dtype}")
        if not nullable and default is MISSING:
            raise ConstraintError("NOT NULL 新列必须提供默认值")
        payload = {
            "table": table,
            "column": {"name": name, "type": dtype, "nullable": nullable},
            "has_default": default is not MISSING,
            "default": None if default is MISSING else default,
        }
        ts = self._commit("ADD_COLUMN", payload)
        # 存量行需要按出生时间补这一列 -> 进入待回填
        col = tbl.columns[name]
        if default is not MISSING and tbl.rows:
            col.backfill = None
        return ts

    def _apply_add_column(self, p: dict[str, Any], ts: int) -> None:
        tbl = self._table(p["table"])
        spec = p["column"]
        col = Column(name=spec["name"], dtype=spec["type"],
                     nullable=spec["nullable"])
        if p["has_default"]:
            col.defaults.append(
                DefaultVersion(since=ts, value=p["default"])
            )
        tbl.columns[spec["name"]] = col
        tbl.order.append(spec["name"])

    # ------------------------------------------------------------------ #
    # DML：写入路径（稀疏存储，显式 NULL 用 None 占位）
    # ------------------------------------------------------------------ #

    def insert(self, table: str, values: dict[str, Any]) -> int:
        """缺省的列不写入行字典（保留为"缺列"）；显式 None 记为 NULL。"""
        tbl = self._table(table)
        sparse: dict[str, Any] = {}
        for name in tbl.order:
            col = tbl.columns[name]
            if name in values:
                v = values[name]
                if v is not None:
                    self._check_type(col, v)
                if v is None and not col.nullable:
                    raise ConstraintError(f"列 {name} 不允许 NULL")
                sparse[name] = v  # None 作为显式 NULL 占位落盘
            else:
                if col.defaults:
                    continue  # 缺列：读取时即时补默认，不落盘
                if not col.nullable:
                    raise ConstraintError(f"列 {name} 缺值且无默认值")
                # 无默认且可空：同样保持缺列，读出为 NULL
        row_id = tbl.next_id
        self._commit("INSERT", {"table": table, "id": row_id,
                                "asof": self.tick + 1, "data": sparse})
        return row_id
    def _apply_insert(self, p: dict[str, Any]) -> None:
        tbl = self._table(p["table"])
        tbl.rows[p["id"]] = dict(p["data"])
        tbl.asof[p["id"]] = p["asof"]
        # 重放时 next_id 也要推进；在线路径 insert 前已自增
        if p["id"] >= tbl.next_id:
            tbl.next_id = p["id"] + 1

    def update(self, table: str, row_id: int,
               values: dict[str, Any]) -> None:
        """只改给出的列；行的出生时间 asof 保持不变。

        这是回填停住时"更新另一列"仍正确的关键：更新别的列不会
        改变缺列按历史默认解析所依据的时间戳。
        """
        tbl = self._table(table)
        if row_id not in tbl.rows:
            raise NotFoundError(f"行不存在: {row_id}")
        changes: dict[str, Any] = {}
        for name, v in values.items():
            col = self._column(table, name)
            if v is not None:
                self._check_type(col, v)
            if v is None and not col.nullable:
                raise ConstraintError(f"列 {name} 不允许 NULL")
            changes[name] = v
        self._commit("UPDATE", {"table": table, "id": row_id,
                                "changes": changes})

    def _apply_update(self, p: dict[str, Any]) -> None:
        tbl = self._table(p["table"])
        tbl.rows[p["id"]].update(p["changes"])

    # ------------------------------------------------------------------ #
    # 读取路径 1：即时读取（fast default），缺列按 asof 查历史默认
    # ------------------------------------------------------------------ #

    def get(self, table: str, row_id: int) -> dict[str, Any]:
        """返回物化后的完整行（缺列即时补，显式 NULL 保留为 None）。"""
        materialized, _ = self.get_explained(table, row_id)
        return materialized

    def get_explained(self, table: str, row_id: int):
        """返回 (完整行, 每列来源说明)，来源说明让默认值来源可溯源。

        来源：
          stored   显式写入/已回填，值在数据行里
          null     显式 NULL 占位
          default  缺列，按行出生时间从默认值历史即时补出
          absent   写入时该列还不存在，且该列从未有过默认值 -> NULL
        """
        tbl = self._table(table)
        if row_id not in tbl.rows:
            raise NotFoundError(f"行不存在: {row_id}")
        raw = tbl.rows[row_id]
        asof = self._row_asof(table, row_id)
        out: dict[str, Any] = {}
        provenance: dict[str, dict[str, Any]] = {}
        for name in tbl.order:
            col = tbl.columns[name]
            if name in raw:
                if raw[name] is None:
                    out[name] = None
                    provenance[name] = {"source": "null"}
                else:
                    out[name] = raw[name]
                    provenance[name] = {"source": "stored"}
                continue
            ver = self._default_at(col, asof)
            if ver is None:
                out[name] = None  # 无默认值的可空列
                provenance[name] = {"source": "absent"}
            else:
                out[name] = ver.value
                provenance[name] = {
                    "source": "default",
                    "default_version_since": ver.since,
                    "default_value": ver.value,
                    "archived": ver.archived,
                }
        return out, provenance

    def _default_at(self, col: Column, ts: int) -> Optional[DefaultVersion]:
        """找 ts 时刻生效的默认版本：since <= ts < until。

        特殊回退：行的出生时间早于该列首个默认版本，说明行写入时
        这列还不存在（ADD COLUMN 加的），此时适用该列的初始默认。
        """
        for ver in col.defaults:
            if ver.since <= ts and (ver.until is None or ts < ver.until):
                return ver
        if col.defaults and ts < col.defaults[0].since:
            return col.defaults[0]
        return None

    def _current_default(self, col: Column) -> Optional[DefaultVersion]:
        cur = [v for v in col.defaults if v.until is None]
        return cur[0] if cur else None

    def _row_asof(self, table: str, row_id: int) -> int:
        """取行的出生时间戳（INSERT 的提交时刻，UPDATE 不改变）。"""
        tbl = self._table(table)
        if row_id in tbl.asof:
            return tbl.asof[row_id]
        # 兜底：从日志重查（正常路径下内存表重建后即有缓存）
        for event in EventLog.read_all(self.path):
            if (event.name == "INSERT"
                    and event.payload["table"] == table
                    and event.payload["id"] == row_id):
                return event.payload["asof"]
        raise NotFoundError(f"找不到行 {row_id} 的出生记录")

    # ------------------------------------------------------------------ #
    # 读取路径 2：后台回填（分批、可停、可重启续跑）
    # ------------------------------------------------------------------ #

    def backfill_column(self, table: str, column: str,
                        batch_size: int = 2, max_batches: int | None = None
                        ) -> dict[str, int]:
        """把该列仍然缺失的存量行分批物化。

        - 每个批次先写 BACKFILL_BATCH（物化值随事件落日志），
          再写 BACKFILL_PROGRESS 水位；崩溃在两事件之间时，
          重放幂等（已物化的键不再出现），重启从水位安全续跑。
        - max_batches 用于演示"回填停在半路"：只跑 N 批就返回。
        - 只补"仍然缺失"的列；显式 NULL 和已物化值一律不动。
        """
        tbl = self._table(table)
        col = self._column(table, column)
        ids = sorted(tbl.rows)

        # 续跑：从水位之后开始
        if isinstance(col.backfill, tuple):
            start_id, _end_id, done_upto = col.backfill
        else:
            start_id, done_upto = ids[0], ids[0] - 1
        end_id = ids[-1]
        col.backfill = (start_id, end_id, done_upto)

        batches = 0
        touched = 0
        while done_upto < end_id:
            if max_batches is not None and batches >= max_batches:
                break
            window = [i for i in ids
                      if done_upto < i <= done_upto + batch_size]
            values: dict[str, Any] = {}
            for rid in window:
                raw = tbl.rows[rid]
                if column in raw:
                    continue  # 显式值 / 显式 NULL / 上一轮已物化
                asof = self._row_asof(table, rid)
                ver = self._default_at(col, asof)
                if ver is None:
                    continue  # 无默认可补，保持缺列（读出仍是 NULL）
                values[str(rid)] = ver.value
            batch_end = window[-1]
            self._commit("BACKFILL_BATCH", {
                "table": table, "column": column,
                "values": values, "batch_end": batch_end,
            })
            touched += len(values)
            done_upto = batch_end
            self._commit("BACKFILL_PROGRESS", {
                "table": table, "column": column,
                "start_id": start_id, "end_id": end_id,
                "done_upto": done_upto,
            })
            batches += 1

        if done_upto >= end_id:
            col.backfill = "done"
        return {"batches": batches, "materialized": touched,
                "done_upto": done_upto, "end_id": end_id}

    def _apply_backfill_batch(self, p: dict[str, Any]) -> None:
        tbl = self._table(p["table"])
        for rid_str, value in p["values"].items():
            row = tbl.rows[int(rid_str)]
            if p["column"] not in row:  # 重放幂等：不覆盖任何现有值
                row[p["column"]] = value

    def _apply_backfill_progress(self, p: dict[str, Any]) -> None:
        col = self._column(p["table"], p["column"])
        col.backfill = (p["start_id"], p["end_id"], p["done_upto"])
        if p["done_upto"] >= p["end_id"]:
            col.backfill = "done"

    def backfill_status(self, table: str, column: str) -> dict[str, Any]:
        col = self._column(table, column)
        tbl = self._table(table)
        total = len(tbl.rows)
        missing = sum(1 for r in tbl.rows.values() if column not in r)
        return {
            "state": ("done" if col.backfill == "done"
                      else "in_progress" if isinstance(col.backfill, tuple)
                      else "pending"),
            "total_rows": total,
            "still_missing": missing,
            "materialized": total - missing,
            "progress": col.backfill,
        }

    # ------------------------------------------------------------------ #
    # 回填完成后：热规则归档（哪些旧规则可以删）
    # ------------------------------------------------------------------ #

    def archive_stale_defaults(self, table: str, column: str) -> list[int]:
        """回填全部完成后，把该列的历史默认版本从热目录归档。

        可删除（热目录层面）的条件，缺一不可：
          1. 该列回填状态为 done —— 所有存量行都已物化，即时补缺
             路径对存量行不再需要任何历史版本；
          2. 归档只在内存目录打 archived 标记并写 ARCHIVE_DEFAULT
             事件，事件日志里的原始 DEFAULT_VERSION 永不物理删除，
             因为旧备份（备份时回填可能还没做）恢复后仍要靠它
             即时补值。
        归档后新写入的行若再缺该列，仍使用 *当前* 默认版本。
        """
        col = self._column(table, column)
        if col.backfill != "done":
            raise SchemaError(
                f"列 {column} 回填未完成，历史默认规则不能删除"
            )
        archived: list[int] = []
        for ver in col.defaults:
            if ver.until is not None and not ver.archived:
                ver.archived = True
                archived.append(ver.since)
        if archived:
            self._commit("ARCHIVE_DEFAULT", {
                "table": table, "column": column, "since": archived,
            })
        return archived

    def _apply_archive_default(self, p: dict[str, Any]) -> None:
        col = self._column(p["table"], p["column"])
        for ver in col.defaults:
            if ver.since in p["since"]:
                ver.archived = True

    # ------------------------------------------------------------------ #
    # 备份与恢复：备份 = 整个只追加日志的物理副本（自带默认值历史）
    # ------------------------------------------------------------------ #

    def backup(self, backup_path: str) -> str:
        os.makedirs(backup_path, exist_ok=True)
        self.log.close()
        shutil.copyfile(
            os.path.join(self.path, LOG_NAME),
            os.path.join(backup_path, LOG_NAME),
        )
        self.log.reopen()
        return backup_path

    def restore(self, backup_path: str) -> None:
        """用旧备份替换日志并重放，回滚后行的默认值来源仍可溯源。"""
        full = os.path.join(backup_path, LOG_NAME)
        with open(full, "rb") as fh:
            data = fh.read()
        self.log.close()
        EventLog.replace(self.path, data)
        self.tables = {}
        self.tick = 0
        self.log = EventLog(self.path)
        self._replay()

    # ------------------------------------------------------------------ #
    # 辅助
    # ------------------------------------------------------------------ #

    def _table(self, name: str) -> Table:
        if name not in self.tables:
            raise NotFoundError(f"表不存在: {name}")
        return self.tables[name]

    def _column(self, table: str, column: str) -> Column:
        tbl = self._table(table)
        if column not in tbl.columns:
            raise NotFoundError(f"列不存在: {column}")
        return tbl.columns[column]

    @staticmethod
    def _check_type(col: Column, value: Any) -> None:
        if col.dtype == "int" and not isinstance(value, bool) \
                and not isinstance(value, int):
            raise SchemaError(f"列 {col.name} 需要 int，得到 {type(value)}")
        if col.dtype == "text" and not isinstance(value, str):
            raise SchemaError(f"列 {col.name} 需要 text，得到 {type(value)}")
        if col.dtype == "bool" and not isinstance(value, bool):
            raise SchemaError(f"列 {col.name} 需要 bool，得到 {type(value)}")

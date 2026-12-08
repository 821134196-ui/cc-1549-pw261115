"""极简 SQL 门面：把一小撮 SQL 语句翻译成引擎调用。

支持的语句（大小写不敏感）：

  CREATE TABLE t (a int NOT NULL, b text DEFAULT 'x', c bool NULL)
  ALTER TABLE t ALTER COLUMN c SET DEFAULT 10
  ALTER TABLE t ADD COLUMN d int NULL DEFAULT 0
  INSERT INTO t (a, b) VALUES (1, 'y')
  UPDATE t SET b = 'z', c = NULL WHERE id = 3
  SELECT * FROM t WHERE id = 3
  EXPLAIN SELECT * FROM t WHERE id = 3      -- 额外输出每列默认值来源
  BACKFILL TABLE t COLUMN c BATCH 2 [MAX_BATCHES 1]
"""

from __future__ import annotations

import re
from typing import Any

from .engine import Engine, MISSING
from .errors import DefaultDBError

_KEYWORDS = {
    "create", "table", "not", "null", "default", "alter", "column",
    "set", "add", "insert", "into", "values", "update", "where",
    "select", "from", "and", "explain", "backfill", "batch",
    "max_batches",
}


def _tokenize(sql: str) -> list[str]:
    spec = (
        r"'(?:[^']|'')*'"          # 字符串字面量
        r"|<=|>=|<>|!="            # 多字符操作符
        r"|[A-Za-z_][A-Za-z0-9_]*"  # 标识符 / 关键字
        r"|-?\d+"                    # 整数
        r"|[(),=*<>.]"               # 标点
    )
    return [t for t in re.findall(spec, sql, flags=re.IGNORECASE)
            if t.strip()]


def _parse_literal(tok: str) -> Any:
    if tok.upper() == "NULL":
        return None
    if tok.upper() == "TRUE":
        return True
    if tok.upper() == "FALSE":
        return False
    if tok.startswith("'") and tok.endswith("'"):
        return tok[1:-1].replace("''", "'")
    return int(tok)


class SQLSession:
    def __init__(self, engine: Engine):
        self.engine = engine

    def execute(self, sql: str) -> Any:
        toks = [t.lower() if t.upper() not in ("NULL", "TRUE", "FALSE")
                and not re.match(r"^-?\d+$|^'.*'$", t) else t
                for t in _tokenize(sql)]
        explain = False
        if toks and toks[0] == "explain":
            explain = True
            toks = toks[1:]
        if not toks:
            raise DefaultDBError("空语句")

        if toks[0] == "create":
            return self._create(toks)
        if toks[0] == "alter":
            return self._alter(toks)
        if toks[0] == "insert":
            return self._insert(toks)
        if toks[0] == "update":
            return self._update(toks)
        if toks[0] == "select":
            return self._select(toks, explain)
        if toks[0] == "backfill":
            return self._backfill(toks)
        raise DefaultDBError(f"不支持的语句: {toks[0]}")

    # ------------------------------------------------------------------ #

    def _split_paren(self, toks: list[str]) -> tuple[list[str], list[str]]:
        depth = 0
        for i, t in enumerate(toks):
            if t == "(":
                depth += 1
            elif t == ")":
                depth -= 1
                if depth == 0:
                    return toks[1:i], toks[i + 1:]
        raise DefaultDBError("括号不匹配")

    def _create(self, toks: list[str]) -> str:
        # create table t ( ... )
        if toks[1] != "table":
            raise DefaultDBError("仅支持 CREATE TABLE")
        table = toks[2]
        body, _ = self._split_paren(toks[3:])
        # 按逗号切分列定义
        defs, cur = [], []
        for t in body:
            if t == ",":
                defs.append(cur)
                cur = []
            else:
                cur.append(t)
        if cur:
            defs.append(cur)
        columns = []
        for d in defs:
            name, dtype = d[0], d[1]
            nullable = True
            default = MISSING
            i = 2
            while i < len(d):
                if d[i] == "not" and d[i + 1] == "null":
                    nullable = False
                    i += 2
                elif d[i] == "null":
                    nullable = True
                    i += 1
                elif d[i] == "default":
                    default = _parse_literal(d[i + 1])
                    i += 2
                else:
                    i += 1
            col = {"name": name, "type": dtype, "nullable": nullable}
            if default is not MISSING:
                col["default"] = default
            columns.append(col)
        self.engine.create_table(table, columns)
        return f"CREATED {table}"

    def _alter(self, toks: list[str]) -> str:
        # alter table t alter column c set default <lit>
        # alter table t add column c <type> [not null] [default <lit>]
        table = toks[2]
        if toks[3] == "alter":
            column = toks[5]
            if toks[6] != "set" or toks[7] != "default":
                raise DefaultDBError("仅支持 SET DEFAULT")
            self.engine.set_default(table, column,
                                    _parse_literal(toks[8]))
            return f"DEFAULT CHANGED {table}.{column}"
        if toks[3] == "add":
            column, dtype = toks[5], toks[6]
            nullable, default, i = True, MISSING, 7
            while i < len(toks):
                if toks[i] == "not" and toks[i + 1] == "null":
                    nullable, i = False, i + 2
                elif toks[i] == "null":
                    nullable, i = True, i + 1
                elif toks[i] == "default":
                    default, i = _parse_literal(toks[i + 1]), i + 2
                else:
                    i += 1
            self.engine.add_column(table, column, dtype,
                                   nullable=nullable, default=default)
            return f"COLUMN ADDED {table}.{column}"
        raise DefaultDBError("不支持的 ALTER 形式")

    def _insert(self, toks: list[str]) -> int:
        # insert into t (cols) values (vals)
        table = toks[2]
        col_toks, rest = self._split_paren(toks[3:])
        cols = [c for c in col_toks if c != ","]
        if rest[0] != "values":
            raise DefaultDBError("仅支持 INSERT ... VALUES")
        val_toks, _ = self._split_paren(rest[1:])
        vals = [_parse_literal(v) for v in val_toks if v != ","]
        if len(cols) != len(vals):
            raise DefaultDBError("列数与值数不匹配")
        return self.engine.insert(table, dict(zip(cols, vals)))

    def _update(self, toks: list[str]) -> str:
        # update t set c = v [, c = v] where id = n
        table = toks[1]
        if toks[2] != "set":
            raise DefaultDBError("UPDATE 语法错误")
        changes: dict[str, Any] = {}
        i = 3
        while i < len(toks) and toks[i] != "where":
            col = toks[i]
            if toks[i + 1] != "=":
                raise DefaultDBError("UPDATE SET 语法错误")
            changes[col] = _parse_literal(toks[i + 2])
            i += 3
            if i < len(toks) and toks[i] == ",":
                i += 1
        row_id = self._parse_id_where(toks, i)
        self.engine.update(table, row_id, changes)
        return f"UPDATED row {row_id}"

    def _parse_id_where(self, toks: list[str], i: int) -> int:
        if i >= len(toks) or toks[i] != "where" or toks[i + 1] != "id" \
                or toks[i + 2] != "=":
            raise DefaultDBError("仅支持 WHERE id = n")
        return int(toks[i + 3])

    def _select(self, toks: list[str], explain: bool) -> Any:
        # select * from t where id = n
        if toks[1] != "*" or toks[2] != "from":
            raise DefaultDBError("仅支持 SELECT * FROM t WHERE id = n")
        table = toks[3]
        row_id = self._parse_id_where(toks, 4)
        if explain:
            return self.engine.get_explained(table, row_id)
        return self.engine.get(table, row_id)

    def _backfill(self, toks: list[str]) -> dict[str, int]:
        # backfill table t column c batch n [max_batches m]
        table = toks[2]
        column = toks[4]
        batch = int(toks[6])
        max_batches = None
        if "max_batches" in toks:
            max_batches = int(toks[toks.index("max_batches") + 1])
        return self.engine.backfill_column(
            table, column, batch_size=batch, max_batches=max_batches
        )

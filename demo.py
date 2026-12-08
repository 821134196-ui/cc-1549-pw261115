#!/usr/bin/env python3
"""端到端演示：在线改默认值的完整时间线。

时间线（对照题目要求）：
  1. 建表，priority 默认 normal，写入 1 行；
  2. 第一次在线改默认 -> express；
  3. 批量导入 10 行（夹在两次修改之间）；
  4. 第二次在线改默认 -> economy，再写 1 行；
  5. 做物理备份（此时回填未开始，备份里批量行全部缺列）；
  6. 后台回填只跑一批就停住，停住期间更新另一列 note；
  7. 重启进程：水位、默认值来源都还在；
  8. 回滚到旧备份：缺列行靠日志内嵌的默认值历史即时补出；
  9. 重新回填完成后，演示哪些旧规则可以归档、哪些不能删。
"""

import os
import shutil
import tempfile

from defaultdb import Engine
from defaultdb.sql_facade import SQLSession


def banner(title: str) -> None:
    print("\n" + "=" * 68)
    print(f" {title}")
    print("=" * 68)


def show(session: SQLSession, row_id: int) -> None:
    row, prov = session.execute(f"EXPLAIN SELECT * FROM s WHERE id = {row_id}")
    src = prov["priority"]
    extra = (f"  默认版本 since={src['default_version_since']}"
             if src["source"] == "default" else "")
    print(f"  行 {row_id:>2}: {row}  <- priority 来源={src['source']}{extra}")


def main() -> None:
    root = tempfile.mkdtemp(prefix="ddb-demo-")
    db_dir = os.path.join(root, "db")
    backup_dir = os.path.join(root, "backup")
    print(f"数据目录: {db_dir}")

    engine = Engine(db_dir)
    sql = SQLSession(engine)

    banner("1. 建表（priority 默认 normal）并写第一行")
    sql.execute(
        "CREATE TABLE s (id int NOT NULL, priority text DEFAULT 'normal',"
        " note text DEFAULT 'ok')"
    )
    sql.execute("INSERT INTO s (id) VALUES (1)")
    show(sql, 1)

    banner("2. 第一次在线改默认 -> express（只写事件，不动存量行）")
    sql.execute("ALTER TABLE s ALTER COLUMN priority SET DEFAULT 'express'")
    row = engine.tables["s"].rows[1]
    print(f"  存量行 1 的物理内容仍为稀疏行: {row}（priority 未落盘）")

    banner("3. 批量导入 10 行，夹在两次默认值修改之间")
    for i in range(2, 12):
        sql.execute(f"INSERT INTO s (id) VALUES ({i})")

    banner("4. 第二次在线改默认 -> economy，再写一行")
    sql.execute("ALTER TABLE s ALTER COLUMN priority SET DEFAULT 'economy'")
    sql.execute("INSERT INTO s (id) VALUES (12)")
    show(sql, 1)
    show(sql, 5)    # 批量导入的代表行
    show(sql, 12)

    banner("5. 物理备份（备份 = 整个只追加日志，内嵌默认值完整历史）")
    engine.backup(backup_dir)
    print(f"  备份位置: {backup_dir}")
    print("  备份中批量行的 priority 全部缺列，恢复后靠历史版本即时补")

    banner("6. 后台回填只跑 1 批（batch=3）后停住")
    info = sql.execute(
        "BACKFILL TABLE s COLUMN priority BATCH 3 MAX_BATCHES 1"
    )
    print(f"  回填结果: {info}")
    print(f"  回填状态: {engine.backfill_status('s', 'priority')['state']}")

    banner("7. 回填停住期间更新另一列 note（行出生时间不变）")
    sql.execute("UPDATE s SET note = 'held' WHERE id = 6")
    show(sql, 6)

    banner("8. 模拟进程重启（关闭引擎，重放日志重建）")
    engine.close()
    engine = Engine(db_dir)
    sql = SQLSession(engine)
    print(f"  重启后回填状态: "
          f"{engine.backfill_status('s', 'priority')}")
    show(sql, 6)
    print("  -> 同一行的默认值来源（express，历史版本）重启后仍查得到")

    banner("9. 回滚到第 5 步的旧备份")
    engine.restore(backup_dir)
    sql = SQLSession(engine)
    show(sql, 1)
    show(sql, 5)
    show(sql, 11)
    show(sql, 12)
    _, prov = engine.get_explained("s", 5)
    assert prov["priority"]["source"] == "default"
    assert prov["priority"]["default_value"] == "express"
    print("  -> 备份里缺列的批量行，恢复后仍按写入时刻解析为 express")

    banner("10. 回填完成后的旧规则归档")
    try:
        engine.archive_stale_defaults("s", "priority")
    except Exception as exc:  # noqa: BLE001 - 演示用
        print(f"  回填未完成时删除旧规则被拒绝: {exc}")
    engine.backfill_column("s", "priority", batch_size=4)
    archived = engine.archive_stale_defaults("s", "priority")
    print(f"  回填完成，已归档的历史默认版本 since = {archived}")
    col = engine.tables["s"].columns["priority"]
    for ver in col.defaults:
        tag = "当前版本（保留）" if ver.until is None else "历史版本（热目录已归档）"
        print(f"    since={ver.since:>2} value={ver.value!r:>10} "
              f"archived={ver.archived}  {tag}")
    print("  注意：日志里的原始 DEFAULT 事件永不物理删除，")
    print("  旧备份恢复后仍然需要它们做即时补缺。")
    show(sql, 1)
    new_id = engine.insert("s", {"id": 99})
    show(sql, new_id)

    engine.close()
    shutil.rmtree(root, ignore_errors=True)
    print("\n演示完成，临时目录已清理。")


if __name__ == "__main__":
    main()

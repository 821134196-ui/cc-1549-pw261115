"""defaultdb 行为测试。

运行：python -m pytest tests/ -v   （或直接 python tests/test_defaultdb.py）
"""

import os
import shutil
import tempfile
import unittest

from defaultdb import Engine, MISSING, ConstraintError, SchemaError
from defaultdb.sql_facade import SQLSession


class DefaultDBTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ddb-test-")
        self.db_path = os.path.join(self.root, "db")
        self.backup_path = os.path.join(self.root, "backup")
        self.engine = Engine(self.db_path)

    def tearDown(self):
        self.engine.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def reopen(self) -> Engine:
        """模拟进程重启：关掉再重放日志。"""
        self.engine.close()
        self.engine = Engine(self.db_path)
        return self.engine

    # ------------------------------------------------------------------ #
    # 1. 在线改默认值：存量行不重写，即时路径按出生时间读历史默认
    # ------------------------------------------------------------------ #

    def test_online_default_change_fast_path(self):
        e = self.engine
        e.create_table("orders", [
            {"name": "id", "type": "int", "nullable": False},
            {"name": "tier", "type": "text", "nullable": True,
             "default": "standard"},
        ])
        rid1 = e.insert("orders", {"id": 1})                 # 默认 v1
        e.set_default("orders", "tier", "premium")           # 在线改默认
        rid2 = e.insert("orders", {"id": 2})                 # 默认 v2
        e.set_default("orders", "tier", "gold")              # 再改一次
        rid3 = e.insert("orders", {"id": 3})                 # 默认 v3

        self.assertEqual(e.get("orders", rid1)["tier"], "standard")
        self.assertEqual(e.get("orders", rid2)["tier"], "premium")
        self.assertEqual(e.get("orders", rid3)["tier"], "gold")

        # 存量行稀疏存储：tier 列根本没有落盘（只追加日志，无表重写）
        self.assertNotIn("tier", e.tables["orders"].rows[rid1])
        _, prov = e.get_explained("orders", rid1)
        self.assertEqual(prov["tier"]["source"], "default")
        self.assertEqual(prov["tier"]["default_value"], "standard")

    # ------------------------------------------------------------------ #
    # 2. 备份里缺列的两种含义 + 显式 NULL 单独处理
    # ------------------------------------------------------------------ #

    def test_missing_column_two_meanings_and_explicit_null(self):
        e = self.engine
        e.create_table("users", [
            {"name": "id", "type": "int", "nullable": False},
        ])
        r1 = e.insert("users", {"id": 1})
        # 含义一：写入时还没有这列（带默认值新增）
        e.add_column("users", "score", "int", nullable=True, default=0)
        r2 = e.insert("users", {"id": 2})                     # 含义二：沿用默认
        r3 = e.insert("users", {"id": 3, "score": None})      # 显式 NULL
        r4 = e.insert("users", {"id": 4, "score": 99})        # 显式值

        # 两种"缺列"读出同一个默认值，但行内都没有该键
        for rid in (r1, r2):
            self.assertNotIn("score", e.tables["users"].rows[rid])
            self.assertEqual(e.get("users", rid)["score"], 0)
        # 显式 NULL 用 None 占位，绝不被默认值覆盖
        self.assertIn("score", e.tables["users"].rows[r3])
        self.assertIsNone(e.get("users", r3)["score"])
        _, prov = e.get_explained("users", r3)
        self.assertEqual(prov["score"]["source"], "null")
        self.assertEqual(e.get("users", r4)["score"], 99)

        # 无默认值的可空新列：缺列读出 NULL，来源标记为 absent
        e.add_column("users", "note", "text", nullable=True)
        _, prov = e.get_explained("users", r1)
        self.assertEqual(prov["note"]["source"], "absent")

    def test_not_null_new_column_requires_default(self):
        e = self.engine
        e.create_table("t", [{"name": "id", "type": "int",
                              "nullable": False}])
        e.insert("t", {"id": 1})
        with self.assertRaises(ConstraintError):
            e.add_column("t", "c", "int", nullable=False)

    # ------------------------------------------------------------------ #
    # 3. 后台回填：分批、停住、重启续跑；期间更新另一列不受影响
    # ------------------------------------------------------------------ #

    def test_backfill_pause_resume_and_concurrent_update(self):
        e = self.engine
        e.create_table("items", [
            {"name": "id", "type": "int", "nullable": False},
            {"name": "status", "type": "text", "nullable": True,
             "default": "new"},
            {"name": "label", "type": "text", "nullable": True,
             "default": "plain"},
        ])
        ids = [e.insert("items", {"id": i}) for i in range(1, 7)]  # 6 行

        # 第一批只回填 2 行就停住
        info = e.backfill_column("items", "status",
                                 batch_size=2, max_batches=1)
        self.assertEqual(info["batches"], 1)
        self.assertEqual(info["materialized"], 2)
        status = e.backfill_status("items", "status")
        self.assertEqual(status["state"], "in_progress")
        self.assertEqual(status["still_missing"], 4)

        # 回填停住时更新 *另一列*：出生时间不变，缺列解析不受影响
        e.update("items", ids[2], {"label": "hot"})
        self.assertEqual(e.get("items", ids[2])["status"], "new")
        self.assertEqual(e.get("items", ids[2])["label"], "hot")
        # 重启：回填水位从日志重放，同一行默认值来源仍查得到
        e = self.reopen()
        self.assertEqual(e.get("items", ids[2])["status"], "new")
        status = e.backfill_status("items", "status")
        self.assertEqual(status["state"], "in_progress")

        # 续跑到完成
        info = e.backfill_column("items", "status", batch_size=2)
        self.assertEqual(e.backfill_status("items", "status")["state"],
                         "done")
        for rid in ids:
            self.assertEqual(e.get("items", rid)["status"], "new")
            self.assertIn("status", e.tables["items"].rows[rid])

        # 回填幂等：显式 NULL 不被覆盖
        e.set_default("items", "label", "x")
        rid_null = e.insert("items", {"id": 100, "label": None})
        e.backfill_column("items", "label", batch_size=3)
        self.assertIsNone(e.get("items", rid_null)["label"])

    # ------------------------------------------------------------------ #
    # 4. 回填完成后才能归档旧规则；未完成拒绝
    # ------------------------------------------------------------------ #

    def test_archive_rules_only_after_backfill_done(self):
        e = self.engine
        e.create_table("cfg", [
            {"name": "id", "type": "int", "nullable": False},
            {"name": "mode", "type": "int", "nullable": True,
             "default": 1},
        ])
        e.insert("cfg", {"id": 1})
        e.set_default("cfg", "mode", 2)
        e.insert("cfg", {"id": 2})

        col = e.tables["cfg"].columns["mode"]
        self.assertEqual(len(col.defaults), 2)

        # 回填没做完 -> 旧规则禁止删除
        with self.assertRaises(SchemaError):
            e.archive_stale_defaults("cfg", "mode")

        e.backfill_column("cfg", "mode", batch_size=10)
        archived = e.archive_stale_defaults("cfg", "mode")
        self.assertEqual(archived, [0])  # since=0 的历史版本被归档
        old, cur = col.defaults
        self.assertTrue(old.archived)
        self.assertFalse(cur.archived)   # 当前版本不能删
        # 归档后存量行读值不变（已物化），新行仍走当前默认
        self.assertEqual(e.get("cfg", 1)["mode"], 1)
        rid3 = e.insert("cfg", {"id": 3})
        self.assertEqual(e.get("cfg", rid3)["mode"], 2)

    # ------------------------------------------------------------------ #
    # 5. 样本场景：批量导入夹在两次改默认之间；重启 + 回滚后溯源
    # ------------------------------------------------------------------ #

    def test_full_scenario_restart_and_rollback_provenance(self):
        e = self.engine
        e.create_table("shipments", [
            {"name": "id", "type": "int", "nullable": False},
            {"name": "priority", "type": "text", "nullable": True,
             "default": "normal"},
        ])
        before = e.insert("shipments", {"id": 1})

        e.set_default("shipments", "priority", "express")  # 第一次改
        # 批量导入夹在两次修改之间
        bulk = [e.insert("shipments", {"id": i})
                for i in range(2, 12)]
        e.set_default("shipments", "priority", "economy")  # 第二次改
        after = e.insert("shipments", {"id": 12})

        # 备份点：回填尚未开始，备份里 bulk 行全部缺列
        e.backup(self.backup_path)

        # 回填只跑一批后停住，此时更新另一列（先给表加一列）
        e.add_column("shipments", "note", "text",
                     nullable=True, default="ok")
        e.backfill_column("shipments", "priority",
                          batch_size=3, max_batches=1)
        e.update("shipments", bulk[4], {"note": "held"})

        # 重启：同一行的默认值来源仍查得到
        e = self.reopen()
        row, prov = e.get_explained("shipments", bulk[4])
        self.assertEqual(row["priority"], "express")
        self.assertEqual(prov["priority"]["default_value"], "express")
        self.assertEqual(row["note"], "held")
        self.assertEqual(e.get("shipments", before)["priority"], "normal")
        self.assertEqual(e.get("shipments", after)["priority"], "economy")

        # 回滚到旧备份：备份中缺列的行，靠日志内嵌的默认历史即时补值
        e.restore(self.backup_path)
        for rid in bulk:
            self.assertEqual(
                e.get("shipments", rid)["priority"], "express"
            )
            _, p = e.get_explained("shipments", rid)
            self.assertEqual(p["priority"]["source"], "default")
        self.assertEqual(e.get("shipments", before)["priority"], "normal")
        self.assertEqual(e.get("shipments", after)["priority"], "economy")

    # ------------------------------------------------------------------ #
    # 6. SQL 门面端到端
    # ------------------------------------------------------------------ #

    def test_sql_facade_end_to_end(self):
        s = SQLSession(self.engine)
        s.execute("CREATE TABLE t (id int NOT NULL, v text DEFAULT 'a')")
        rid = s.execute("INSERT INTO t (id) VALUES (1)")
        s.execute("ALTER TABLE t ALTER COLUMN v SET DEFAULT 'b'")
        s.execute("INSERT INTO t (id) VALUES (2)")
        s.execute("UPDATE t SET v = NULL WHERE id = 2")
        self.assertEqual(s.execute("SELECT * FROM t WHERE id = 1")["v"],
                         "a")
        self.assertIsNone(
            s.execute("SELECT * FROM t WHERE id = 2")["v"])
        row, prov = s.execute("EXPLAIN SELECT * FROM t WHERE id = 1")
        self.assertEqual(prov["v"]["source"], "default")
        info = s.execute("BACKFILL TABLE t COLUMN v BATCH 1 MAX_BATCHES 1")
        self.assertEqual(info["materialized"], 1)
        s.execute("BACKFILL TABLE t COLUMN v BATCH 10")
        self.assertEqual(
            self.engine.backfill_status("t", "v")["state"], "done")


if __name__ == "__main__":
    unittest.main(verbosity=2)

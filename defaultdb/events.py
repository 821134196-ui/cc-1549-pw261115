"""只追加的事件日志。

整个数据库只有一个 append-only 的 JSONL 日志文件，所有状态都能通过
从头重放重建。备份就是把这个文件原样复制一份，因此备份天然内嵌了
默认值的完整历史（DEFAULT_VERSION 事件），恢复旧备份后仍能查到
每一行写入时刻的默认值来源。

每行一条 JSON，写入时 fsync，保证重启不丢、不出现半条记录。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Iterator

LOG_NAME = "events.log"


@dataclass(frozen=True)
class Event:
    seq: int          # 全局递增序号，同时也是逻辑时间戳
    name: str         # 事件类型
    payload: dict[str, Any]

    def to_line(self) -> str:
        return json.dumps(
            {"seq": self.seq, "name": self.name, "payload": self.payload},
            ensure_ascii=False,
        )

    @classmethod
    def from_line(cls, line: str) -> "Event":
        obj = json.loads(line)
        return cls(seq=obj["seq"], name=obj["name"], payload=obj["payload"])


class EventLog:
    """对单个 JSONL 文件的只追加读写封装。"""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(path, exist_ok=True)
        self._closed = False
        self._file = open(
            os.path.join(path, LOG_NAME), "a", encoding="utf-8"
        )

    # -- 写入 ---------------------------------------------------------------

    def append(self, name: str, payload: dict[str, Any], seq: int) -> Event:
        if self._closed:
            raise RuntimeError("日志已关闭，不能再追加事件")
        event = Event(seq=seq, name=name, payload=payload)
        self._file.write(event.to_line() + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())
        return event

    # -- 读取 ---------------------------------------------------------------

    @classmethod
    def read_all(cls, path: str) -> Iterator[Event]:
        full = os.path.join(path, LOG_NAME)
        if not os.path.exists(full):
            return
        with open(full, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield Event.from_line(line)

    # -- 备份 / 恢复 --------------------------------------------------------

    @staticmethod
    def replace(path: str, backup_bytes: bytes) -> None:
        """用备份字节原子替换日志（回滚到旧备份）。"""
        full = os.path.join(path, LOG_NAME)
        tmp = full + ".restore.tmp"
        with open(tmp, "wb") as fh:
            fh.write(backup_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, full)

    def close(self) -> None:
        if self._closed:
            return
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()
        self._closed = True

    def reopen(self) -> None:
        if not self._closed:
            self.close()
        self._file = open(
            os.path.join(self.path, LOG_NAME), "a", encoding="utf-8"
        )
        self._closed = False

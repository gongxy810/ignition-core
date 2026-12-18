"""flow_live 补录文件：写库重试用尽的批次落到本地 JSONL，锁释放后 / 下次启动时按到达顺序补回库。

- `pending.jsonl`：待补录，一行一条 [aggregate_id, session_date, ticker, occurred_at, payload]，按到达顺序追加。
- `pending.done.jsonl`：上一次已成功补录的内容（提交成功后整体改名留底，只保留一份）。
- `rejected.jsonl`：数据本身有问题、重试也写不进去的行（非锁 / 非磁盘类错误），留给人工排查。
磁盘也写不进去时退到内存（上限 MEM_MAX 行），磁盘恢复后随下一次补录入库；只有超过上限才会真正丢行并计数。

顺序：同一 aggregate_id 会被上游修订，后到的覆盖先到的。补录必须先于更新的批次写入，
所以 refill() 由写任务在同一个事务里、写自己的行之前调用；committed() 只在该事务提交成功后调用。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)
MEM_MAX = 500_000
CHUNK = 5000


@dataclass(frozen=True)
class Mark:
    """一次补录读到的位置：提交成功后只清掉这之前的内容，期间新追加的保留。"""
    offset: int
    mem: int
    rows: int


def _parse(line: bytes) -> tuple | None:
    try:
        r = json.loads(line)
    except ValueError:
        return None
    return tuple(r) if isinstance(r, list) and len(r) == 5 and all(isinstance(x, str) for x in r) else None


class FlowSpill:
    def __init__(self, directory: Path, mem_max: int = MEM_MAX):
        self.dir = Path(directory)
        self.path = self.dir / "pending.jsonl"
        self.mem_max = mem_max
        self._mem: list[tuple] = []
        self._dropped_head = 0          # 内存溢出时从头丢弃的行数（修正 Mark.mem）
        self._lock = threading.RLock()  # 写线程与引擎线程都可能追加
        self._start = 0                 # 已补录但尚未清理掉的文件前缀
        self.file_rows = 0
        self.lost = 0
        self.rejected = 0
        with self._lock:
            self._recover()

    def _recover(self) -> None:
        """启动：数出上次留下的行；进程被杀留下的半行补上换行，避免和下一条粘在一起。"""
        try:
            with self.path.open("rb") as f:
                last = b"\n"
                for line in f:
                    last = line
                    self.file_rows += _parse(line) is not None
            if not last.endswith(b"\n"):
                with self.path.open("ab") as f:
                    f.write(b"\n")
        except FileNotFoundError:
            return
        except OSError as e:
            log.error("补录文件读取失败 %s: %s", self.path, e)

    @property
    def pending(self) -> int:
        return self.file_rows + len(self._mem)

    @staticmethod
    def _dump(rows: list[tuple]) -> bytes:
        return "".join(json.dumps(list(r), ensure_ascii=False) + "\n" for r in rows).encode("utf-8")

    def _append(self, path: Path, blob: bytes) -> None:
        """整批追加并刷盘；写到一半失败（磁盘满）则截回原长度，不留残行。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as f:
            size = f.tell()
            try:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            except OSError:
                try:
                    f.truncate(size)
                except OSError:
                    pass
                raise

    def add(self, rows: list[tuple]) -> str:
        """返回落点："file" | "memory"。内存里已有更早的行时继续进内存，保持先后顺序。"""
        with self._lock:
            if not self._mem:
                try:
                    self._append(self.path, self._dump(rows))
                    self.file_rows += len(rows)
                    return "file"
                except OSError as e:
                    log.error("补录文件写入失败（%s），%d 行暂存内存", e, len(rows))
            self._mem.extend(rows)
            over = len(self._mem) - self.mem_max
            if over > 0:
                del self._mem[:over]
                self._dropped_head += over
                self.lost += over
                log.error("补录内存已满，丢弃最旧 %d 行（累计 %d）", over, self.lost)
            return "memory"

    def reject(self, rows: list[tuple]) -> None:
        with self._lock:
            self.rejected += len(rows)
            try:
                self._append(self.dir / "rejected.jsonl", self._dump(rows))
            except OSError as e:
                log.error("rejected.jsonl 写入失败：%s", e)

    def rows(self):
        """按到达顺序逐块读出待补录行（不改变状态）。"""
        with self._lock:
            end, mem = self._size(), list(self._mem)
        yield from self._file_chunks(end)
        for i in range(0, len(mem), CHUNK):
            yield mem[i:i + CHUNK]

    def _size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def _file_chunks(self, end: int):
        if end <= self._start:
            return
        buf: list[tuple] = []
        with self.path.open("rb") as f:
            f.seek(self._start)
            pos = self._start
            for line in f:
                pos += len(line)
                if pos > end:
                    break
                r = _parse(line)
                if r is not None:
                    buf.append(r)
                if len(buf) >= CHUNK:
                    yield buf
                    buf = []
        if buf:
            yield buf

    def refill(self, write: Callable[[list[tuple]], object]) -> Mark | None:
        """在写事务里调用：把待补录行全部写进去。返回 Mark，提交成功后交给 committed()。"""
        if not self.pending:
            return None
        with self._lock:
            end, mem, base = self._size(), list(self._mem), self._dropped_head
        n = 0
        for chunk in self._file_chunks(end):
            write(chunk)
            n += len(chunk)
        for i in range(0, len(mem), CHUNK):
            write(mem[i:i + CHUNK])
        return Mark(end, base + len(mem), n + len(mem))

    def committed(self, m: Mark) -> int:
        with self._lock:
            take = max(0, m.mem - self._dropped_head)
            if take:
                del self._mem[:take]
                self._dropped_head += take
            if m.offset:
                self._retire(m.offset)
            return m.rows

    def _retire(self, offset: int) -> None:
        """已补录的部分留底到 pending.done.jsonl；期间新追加的尾部留在 pending。
        文件被占用而清理失败时记住位置，本进程内不会重复补录旧行（否则可能盖掉更新的修订）。"""
        done = self.dir / "pending.done.jsonl"
        for i in range(5):  # Windows：杀毒 / 索引短暂占用
            try:
                if self._size() > offset:
                    tmp = self.path.with_suffix(".tail")
                    with self.path.open("rb") as f:
                        f.seek(offset)
                        tail = f.read()
                    shutil.copyfile(self.path, done)
                    tmp.write_bytes(tail)
                    os.replace(tmp, self.path)
                    self.file_rows = sum(_parse(x) is not None for x in tail.splitlines())
                else:
                    os.replace(self.path, done)
                    self.file_rows = 0
                self._start = 0
                return
            except OSError as e:
                err = e
                time.sleep(0.05)
        self._start = offset
        self.file_rows = sum(len(c) for c in self._file_chunks(self._size()))
        log.error("补录文件清理失败，稍后再试：%s", err)

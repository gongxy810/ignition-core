"""Parquet 原子写：docs/specs/data-lake-windows.md §3「Windows 特有的坑」、§5、§8.5。

临时文件 + os.replace；目标被占用（PermissionError WinError 5/32）时退避重试 5 次 × 200 ms；
全部失败则写成新的 part-N.parquet 并记 warning，绝不静默丢数据。
写参数：Parquet V2 + ZSTD 3 + write_page_checksum=True（§5、§8.5）。
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

log = logging.getLogger(__name__)

RETRIES = 5
RETRY_SLEEP_S = 0.2


def _next_part(dirpath: Path) -> Path:
    n = 0
    while (dirpath / f"part-{n:03d}.parquet").exists():
        n += 1
    return dirpath / f"part-{n:03d}.parquet"


def atomic_write_table(table: pa.Table, target: Path, *, lake_root: Path, row_group_size: int = 61_440,
                       _replace=os.replace, _sleep=time.sleep) -> Path:
    """写 `target`；返回实际写入的路径（正常为 target，回退时为新的 part-N）。

    只允许在 `lake_root`（必须已存在）之下创建分区子目录；不创建 lake_root 本身（§8.5）。
    """
    target = Path(target)
    lake_root = Path(lake_root)
    if not lake_root.is_dir():
        raise FileNotFoundError(f"lake 根目录不存在: {lake_root}")
    if lake_root.resolve() not in target.resolve().parents:
        raise ValueError(f"目标不在 lake 根目录下: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    pq.write_table(table, tmp, compression="zstd", compression_level=3, data_page_version="2.0",
                   row_group_size=row_group_size, write_page_checksum=True)
    last_err: Exception | None = None
    for i in range(RETRIES):
        try:
            _replace(tmp, target)
            return target
        except PermissionError as e:
            last_err = e
            _sleep(RETRY_SLEEP_S)
    fallback = _next_part(target.parent)
    _replace(tmp, fallback)
    log.warning("parquet 目标被占用 %s（%s），已改写为 %s", target, last_err, fallback)
    return fallback


def read_table(path: Path) -> pa.Table:
    return pq.read_table(path, page_checksum_verification=True)

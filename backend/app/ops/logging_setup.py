"""持久化日志：logs/backend.log，按大小滚动。写盘在独立线程（QueueListener），记日志的线程只入队。"""
from __future__ import annotations

import atexit
import logging
import logging.handlers
import queue
from pathlib import Path

FORMAT = "%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s"
MAX_BYTES, BACKUPS = 20 * 1024 * 1024, 20


class _Rotating(logging.handlers.RotatingFileHandler):
    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:  # Windows：文件被别的程序打开、改名失败 → 继续写当前文件，下次再滚
            if self.stream is None:
                self.stream = self._open()


def setup(log_dir: Path, *, console: bool = True, max_bytes: int = MAX_BYTES, backups: int = BACKUPS):
    """在 uvicorn.Config() 之后调用（它会重设 uvicorn 的 logger）。返回 listener；stop() 时写完剩余日志。"""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    fh = _Rotating(log_dir / "backend.log", maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    fh.setFormatter(logging.Formatter(FORMAT))
    outs: list[logging.Handler] = [fh]
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    if console:
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter(FORMAT))
        outs.append(sh)
    qh = logging.handlers.QueueHandler(queue.SimpleQueue())
    root.addHandler(qh)
    root.setLevel(logging.INFO)
    # uvicorn 启停 / 异常也落盘（它自己的控制台输出保持不变；access 日志不落）
    uq = logging.handlers.QueueHandler(qh.queue)
    uq.addFilter(lambda r: r.name != "uvicorn.access" and setattr(r, "_file_only", True) is None)
    logging.getLogger("uvicorn").addHandler(uq)
    if console:
        outs[1].addFilter(lambda r: not getattr(r, "_file_only", False))
    for noisy in ("httpx", "httpcore", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    lis = logging.handlers.QueueListener(qh.queue, *outs, respect_handler_level=True)
    lis.start()
    atexit.register(_stop, lis)
    return lis


def _stop(lis) -> None:
    if getattr(lis, "_thread", None) is not None:
        lis.stop()

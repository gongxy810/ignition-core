"""python -m app：启动后端（端口取 .env API_PORT，默认 8765）。
优雅关闭：POST /api/admin/shutdown（仅限 127.0.0.1）或 Ctrl+C；两者都会排空写队列并做 TRUNCATE checkpoint。
日志同时写控制台与 logs/backend.log（滚动）。"""
import uvicorn

from app.config import check_data_root, get_settings
from app.main import create_app
from app.ops.logging_setup import setup as setup_logging
from app.ops.loop_monitor import tune_gc

if __name__ == "__main__":
    s = get_settings()
    check_data_root(s)
    app = create_app(s)
    server = uvicorn.Server(uvicorn.Config(app, host=s.API_HOST, port=s.API_PORT, log_level="info"))
    setup_logging(s.abs_path(s.LOG_DIR))
    tune_gc()
    app.state.uvicorn_server = server
    server.run()

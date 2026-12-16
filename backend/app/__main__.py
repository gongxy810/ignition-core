"""python -m app：启动后端（端口取 .env API_PORT，默认 8765）。
优雅关闭：POST /api/admin/shutdown（仅限 127.0.0.1）或 Ctrl+C；两者都会排空写队列并做 TRUNCATE checkpoint。"""
import logging

import uvicorn

from app.config import check_data_root, get_settings
from app.main import create_app

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = get_settings()
    check_data_root(s)
    app = create_app(s)
    server = uvicorn.Server(uvicorn.Config(app, host=s.API_HOST, port=s.API_PORT, log_level="info"))
    app.state.uvicorn_server = server
    server.run()

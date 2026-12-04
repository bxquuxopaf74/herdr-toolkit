"""Serve the local herdr-quota settings editor."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from herdr_failover import CLI_ADAPTERS
from herdr_quota import (
    BUILTIN_CAPABILITIES,
    CLI_NAMES,
    LEVELS,
    TASK_TYPES,
    QuotaStore,
    get_base_dir,
    model_reference,
    quota_state,
    require_id,
    route,
    validate_config,
)


ASSETS = {
    "/": ("quota_web.html", "text/html; charset=utf-8"),
    "/quota_web.css": ("quota_web.css", "text/css; charset=utf-8"),
    "/quota_web.js": ("quota_web.js", "text/javascript; charset=utf-8"),
}
MAX_BODY = 512 * 1024
EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


class ConfigChanged(ValueError):
    pass


class Settings:
    def __init__(self, path: Path | None, store: QuotaStore):
        self.path = (path or get_base_dir() / "quota_config.json").absolute()
        self.template = Path(__file__).with_name("quota_config.template.json")
        self.store = store
        self.lock = threading.Lock()

    def read(self) -> tuple[dict, str]:
        try:
            existing = self.path.read_bytes()
        except FileNotFoundError:
            return json.loads(self.template.read_text(encoding="utf-8-sig")), "new"
        return json.loads(existing.decode("utf-8-sig")), hashlib.sha256(existing).hexdigest()

    def view(self) -> dict:
        raw, revision = self.read()
        config = validate_config(deepcopy(raw))
        observations = self.store.observations()
        now = time.time()
        return {
            "config": raw,
            "revision": revision,
            "path": str(self.path),
            "status": [
                {"reference": model_reference(profile, exact=True),
                 "state": quota_state(profile, config, observations, now)["state"]}
                for profile in config["profiles"]
            ],
            "catalog": {name: dict(zip(TASK_TYPES, levels)) for name, levels in BUILTIN_CAPABILITIES.items()},
            "adapters": {
                name: {"label": CLI_NAMES.get(name, name),
                       "efforts": [level for level in EFFORTS if level in spec["supported_reasoning"]]}
                for name, spec in CLI_ADAPTERS.items()
            },
        }

    def save(self, data: dict) -> dict:
        raw = data["config"]
        validate_config(deepcopy(raw))
        encoded = (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        with self.lock:
            if self.read()[1] != data["revision"]:
                raise ConfigChanged("配置文件已被修改。请重新读取后再保存。")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".quota-", delete=False) as file:
                temporary = Path(file.name)
            try:
                temporary.write_bytes(encoded)
                os.replace(temporary, self.path)
            finally:
                temporary.unlink(missing_ok=True)
        return {"revision": hashlib.sha256(encoded).hexdigest()}

    def preview(self, data: dict) -> dict:
        config = validate_config(data["config"])
        difficulty = data["difficulty"]
        if difficulty not in LEVELS:
            raise ValueError("请选择任务难度")
        task_id = data.get("task_id", "").strip()
        return route(config, self.store.observations(), require_id(data["task"], "任务类型"),
                     difficulty, task_id=task_id or None)


def serve(path: Path | None, store: QuotaStore, port: int, *, bind: str = "127.0.0.1") -> int:
    settings = Settings(path, store)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(10)
            super().setup()

        def log_message(self, *_args):
            pass

        def check_host(self) -> bool:
            port = self.server.server_port
            host = self.headers.get("Host")
            return host == f"{bind}:{port}" or (bind == "127.0.0.1" and host == f"localhost:{port}")

        def respond(self, status: int, body: bytes, content_type: str):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def respond_json(self, data: dict, status: int = 200):
            self.respond(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def do_GET(self):
            if not self.check_host():
                self.respond_json({"error": "请使用服务启动时显示的地址打开页面。"}, 403)
            elif self.path == "/api/settings":
                try:
                    self.respond_json(settings.view())
                except (OSError, ValueError, sqlite3.Error) as exc:
                    self.respond_json({"error": str(exc)}, 400)
            elif self.path in ASSETS:
                name, content_type = ASSETS[self.path]
                self.respond(200, Path(__file__).with_name(name).read_bytes(), content_type)
            else:
                self.respond_json({"error": "页面不存在"}, 404)

        def do_POST(self):
            if not self.check_host() or self.headers.get("Origin") != "http://" + self.headers["Host"]:
                self.respond_json({"error": "请从当前地址的配置页提交。"}, 403)
                return
            actions = {"/api/save": settings.save, "/api/preview": settings.preview}
            if self.path not in actions:
                self.respond_json({"error": "页面不存在"}, 404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_BODY or self.headers.get_content_type() != "application/json":
                    raise ValueError("配置请求格式或大小无效")
                data = json.loads(self.rfile.read(length))
                self.respond_json(actions[self.path](data))
            except ConfigChanged as exc:
                self.respond_json({"error": str(exc)}, 409)
            except (KeyError, TypeError, AttributeError):
                self.respond_json({"error": "配置请求缺少有效字段"}, 400)
            except (OSError, ValueError, sqlite3.Error) as exc:
                self.respond_json({"error": str(exc)}, 400)

    with ThreadingHTTPServer((bind, port), Handler) as server:
        print(f"Herdr Quota  http://{bind}:{server.server_port}", flush=True)
        print(f"配置文件  {settings.path}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0

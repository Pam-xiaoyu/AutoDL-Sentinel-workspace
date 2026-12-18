"""训练工作台的连接运行时。

连接信息来自 AutoDL 实例列表（由 Sentinel 的浏览器会话拿到 `ssh_command` 和
`root_password`），因此页面上不需要再输入 SSH 账号密码：在「我的实例」里点
「连接并查看训练」即可。这里只负责维护「当前连接」和把 AutoDL 实例行转换成
SSHConn 的配置。
"""

from __future__ import annotations

import re
import threading

from . import ssh as ssh_mod

# AutoDL 实例行里可能出现的字段名（普通实例 / Pro 实例使用的名字略有不同）
_SSH_HOST_KEYS = ("proxy_host", "ssh_host", "host")
_SSH_PORT_KEYS = ("ssh_port", "port")
_PASSWORD_KEYS = ("root_password", "ssh_password", "password")


def parse_ssh_command(text: str) -> dict | None:
    """解析 `ssh -p 50762 root@region-3.autodl.com` 这样的登录指令。"""
    m = re.search(r"ssh\s+(?:-p\s*(\d+)\s+)?(?:([\w.-]+)@)?([\w.-]+)", str(text or ""))
    if not m:
        return None
    return {"host": m.group(3), "port": int(m.group(1) or 22), "user": m.group(2) or "root"}


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def ssh_from_instance(row: dict) -> dict | None:
    """把 AutoDL 的实例行转成 SSH 连接配置；缺 SSH 信息就返回 None。"""
    if not isinstance(row, dict):
        return None
    cmd = parse_ssh_command(row.get("ssh_command") or "")
    host = next((str(row.get(k)) for k in _SSH_HOST_KEYS if row.get(k)), None)
    port = next((p for p in (_as_int(row.get(k)) for k in _SSH_PORT_KEYS) if p), None)
    password = next((str(row.get(k)) for k in _PASSWORD_KEYS if row.get(k)), None)
    if cmd:
        host = host or cmd["host"]
        port = port or cmd["port"]
        user = cmd["user"]
    else:
        user = "root"
    if not host:
        return None
    return {
        "id": str(row.get("uuid") or row.get("instance_uuid") or row.get("id") or ""),
        "name": row.get("name") or row.get("instance_name") or host,
        "host": host,
        "port": int(port or 22),
        "user": user,
        "password": password or "",
        "project_root": row.get("project_root") or None,
    }


class TrainRuntime:
    """持有当前 SSH 连接。同一时刻一个连接（对应一个 AutoDL 实例）。"""

    def __init__(self, ssh_factory=None):
        self._lock = threading.Lock()
        self.conn: ssh_mod.SSHConn | None = None
        self.instance_id: str | None = None
        self._ssh_factory = ssh_factory

    def status(self) -> dict:
        with self._lock:
            cfg = dict(self.conn.cfg) if self.conn else None
            return {
                "connected": bool(self.conn and self.conn.alive),
                "instance_id": self.instance_id,
                "name": (cfg or {}).get("name"),
                "host": (cfg or {}).get("host"),
                "port": (cfg or {}).get("port"),
                "project_root": (cfg or {}).get("project_root") or None,
            }

    def connect(self, row: dict) -> dict:
        """用 AutoDL 实例行建立 SSH 连接。返回连接后的状态。失败时清理新连接。"""
        cfg = ssh_from_instance(row)
        if not cfg or not cfg["host"]:
            raise ssh_mod.SSHError("这个实例暂时拿不到 SSH 信息：请在 AutoDL 控制台确认实例已开机")
        if not cfg.get("project_root"):
            from . import config as cfg_mod
            cfg["project_root"] = cfg_mod.project_root()
        new_conn = (self._ssh_factory or ssh_mod.SSHConn)(cfg)
        try:
            new_conn.connect()
            new_conn.detect_interpreter()
        except Exception:
            try:
                new_conn.close()
            except Exception:
                pass
            raise
        with self._lock:
            old = self.conn
            self.conn = new_conn
            self.instance_id = cfg.get("id") or None
            if old is not None and old is not new_conn:
                try:
                    old.close()
                except Exception:
                    pass
        return self.status()

    def disconnect(self) -> dict:
        with self._lock:
            if self.conn is not None:
                try:
                    self.conn.close()
                except Exception:
                    pass
            self.conn = None
            self.instance_id = None
        return self.status()

    def require(self) -> ssh_mod.SSHConn:
        with self._lock:
            conn = self.conn
        if conn is None:
            raise ssh_mod.SSHError("还没有连接实例：先在「我的实例」里选择一台并连接")
        return conn

    def get_by_id(self, conn_id: str):
        with self._lock:
            if self.conn is not None and self.instance_id == conn_id:
                return self.conn
        return None


RUNTIME = TrainRuntime()

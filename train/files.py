"""文件页：列表、上传、下载、新建、重命名、删除。

后端是 ssh.py 的 SFTP；文件夹下载用远程 tar 流式打包。

路径安全：浏览不限；上传/新建/重命名/删除只允许在项目根之内，解析后的绝对
路径必须以项目根开头，拒绝 `..`。删除受"允许删除"开关控制（默认关）。
"""

from __future__ import annotations

import shlex
import time
from pathlib import PurePosixPath

from . import config


class FileError(Exception):
    pass


def _norm_remote(path: str) -> str:
    """规范化远程路径：以 / 开头，去尾 /，拒绝 ..。Windows 的反斜杠当作分隔符。"""
    p = path.replace("\\", "/").strip()
    if not p.startswith("/"):
        raise FileError("路径必须是绝对路径")
    if ".." in p.split("/"):
        raise FileError("路径不允许包含 ..")
    while len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    return p or "/"


def _remote_name(path: str) -> str:
    """取路径最后一段做远端文件名。先统一分隔符，Windows 本地路径才不会整串变成名字。"""
    return path.replace("\\", "/").rsplit("/", 1)[-1]


class RemoteFS:
    """SFTP 后端。"""

    def __init__(self, conn, project_root: str):
        self.conn = conn
        self.project_root = _norm_remote(project_root)

    def list(self, path: str, offset: int = 0, limit: int = 500) -> dict:
        p = _norm_remote(path)
        entries = self.conn.list_dir(p)
        total = len(entries)
        page = entries[offset:offset + limit]
        return {"path": p, "total": total, "offset": offset,
                "entries": [{"name": n, "is_dir": d, "size": s, "mtime": m}
                            for n, d, s, m in page]}

    def check_writable(self, path: str) -> str:
        """校验可写操作的目标在项目根之内，返回规范化路径。"""
        p = _norm_remote(path)
        root = self.project_root.rstrip("/")
        if p != root and not p.startswith(root + "/"):
            raise FileError(f"只允许操作项目目录（{self.project_root}）之内的文件")
        return p

    def upload(self, local_path: str, remote_dir: str, progress=None) -> dict:
        d = self.check_writable(remote_dir)
        name = _remote_name(local_path)
        t0 = time.time()
        self.conn.put_file(local_path, d.rstrip("/") + "/" + name, progress=progress)
        return {"name": name, "to": d, "seconds": round(time.time() - t0, 1)}

    def upload_stream(self, filename: str, remote_dir: str, fileobj, progress=None) -> dict:
        d = self.check_writable(remote_dir)
        name = _remote_name(filename)
        self.conn.write_file(d.rstrip("/") + "/" + name, fileobj, progress=progress)
        return {"name": name, "to": d}

    def mkdir(self, path: str, name: str) -> dict:
        base = self.check_writable(path)
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise FileError("目录名不合法")
        new = base.rstrip("/") + "/" + name
        self.conn.mkdir(new)
        return {"path": new}

    def rename(self, path: str, new_name: str) -> dict:
        p = self.check_writable(path)
        if not new_name or "/" in new_name or "\\" in new_name or new_name in (".", ".."):
            raise FileError("名称不合法")
        parent = str(PurePosixPath(p).parent)
        new = parent.rstrip("/") + "/" + new_name
        self.check_writable(new)
        self.conn.rename(p, new)
        return {"path": new}

    def delete(self, paths: list[str]) -> dict:
        total_files = 0
        total_bytes = 0
        for p in paths:
            pp = self.check_writable(p)
            for _fp, size, _m, is_dir in self.conn.walk(pp):
                if not is_dir:
                    total_files += 1
                    total_bytes += size
            self.conn.delete(pp)
        return {"deleted": len(paths), "files": total_files,
                "bytes": total_bytes}

    def dir_tar(self, path: str):
        """远程文件夹打包成 tar.gz 字节流（远程 tar，流式回传）。参数一律 shlex.quote。"""
        p = self.check_writable(path)
        parent = str(PurePosixPath(p).parent)
        name = PurePosixPath(p).name
        cmd = f"tar -czf - -C {shlex.quote(parent)} {shlex.quote(name)}"
        return self.conn.stream_command(cmd)


def get_fs(conn) -> RemoteFS:
    root = config.project_root((conn.cfg or {}).get("project_root"))
    return RemoteFS(conn, root)

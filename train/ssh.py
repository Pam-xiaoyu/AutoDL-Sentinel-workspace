"""paramiko 封装：连接（密码/私钥）、主机指纹校验、保活、探测执行、SFTP 操作。

一个连接同一时刻只跑一个 SSH 操作（exec 走 self.lock，SFTP 走 self.sftp_lock，
两者可并行）。断开后调用方按 30 秒间隔重连。SFTP 大文件用流式读写。
所有抛给页面的错误先转成一句中文。
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

import paramiko

from . import config


class SSHError(Exception):
    """给页面看的错误：一句中文 + 原始错误。"""


def _friendly(e: Exception) -> str:
    text = str(e) or e.__class__.__name__
    if isinstance(e, paramiko.AuthenticationException):
        return "登录被拒绝：用户名或密码不对（实例密码可在 AutoDL 控制台复制）"
    if "timed out" in text.lower() or "timeout" in text.lower():
        return "连接超时：实例可能已关机，或网络不通"
    if "No route to host" in text or "Connection refused" in text or "getaddrinfo failed" in text \
            or "Name or service not known" in text or "not resolve" in text.lower():
        return "连不上主机：实例可能已关机或已释放，主机名/端口以控制台的登录指令为准"
    return f"连接出错：{text}"


class _LocalFileReader:
    """把本地文件包成带 read(n) 的对象：write_file 通过 read() 读数据并回报进度。"""

    def __init__(self, path: Path, progress=None):
        self._progress = progress
        self.total = path.stat().st_size
        self._done = 0
        self._file = path.open("rb")

    def read(self, n=-1):
        data = self._file.read(n) if n and n > 0 else self._file.read()
        if data:
            self._done += len(data)
            if self._progress:
                self._progress(self._done, self.total)
        return data

    def close(self):
        self._file.close()


class SSHConn:
    """一个 AutoDL 实例的 SSH + SFTP 连接。"""

    def __init__(self, conn_cfg: dict):
        self.cfg = dict(conn_cfg)
        self.id = conn_cfg.get("id") or uuid.uuid4().hex
        self.client: paramiko.SSHClient | None = None
        self.sftp: paramiko.SFTPClient | None = None
        self.lock = threading.Lock()          # SSH 操作串行
        self.sftp_lock = threading.Lock()     # SFTP 操作串行（与 SSH 可并行）
        self.interpreter: str | None = None  # 服务器上的 python 绝对路径

    # ---------- 连接管理 ----------

    def connect(self) -> None:
        """建立连接并校验主机指纹。失败抛 SSHError（中文）。"""
        cfg = self.cfg
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            kwargs = dict(
                hostname=cfg["host"], port=int(cfg.get("port") or 22),
                username=cfg.get("user") or "root",
                timeout=15, banner_timeout=15, auth_timeout=15,
                allow_agent=False, look_for_keys=False,
            )
            key_path = cfg.get("key_path")
            if key_path:
                client.connect(key_filename=key_path, **kwargs)
            else:
                client.connect(password=cfg.get("password") or "", **kwargs)
        except Exception as e:
            try:
                client.close()
            except Exception:
                pass
            raise SSHError(_friendly(e)) from e

        # 主机指纹：第一次记住，以后不一致就拒绝（防连到别的机器）
        try:
            remote_key = client.get_transport().get_remote_server_key()
            fp = ":".join(f"{b:02x}" for b in remote_key.get_fingerprint())
            known = config.load_known_hosts()
            slot = f"{cfg['host']}:{cfg.get('port') or 22}"
            saved = known.get(slot)
            if saved and saved.get("fingerprint") != fp:
                client.close()
                raise SSHError(
                    f"服务器身份变了（{slot} 的主机指纹与上次不同）。如果是有意重开的实例，"
                    f"点确认更新指纹再重连一次。")
            if not saved:
                known[slot] = {"fingerprint": fp, "algo": remote_key.get_name(),
                               "first_seen": time.time()}
                config.save_known_hosts(known)
        except SSHError:
            raise
        except Exception:
            pass  # 指纹记录失败不挡连接

        self.client = client
        transport = client.get_transport()
        if transport:
            transport.set_keepalive(30)  # 30 秒保活
        self._open_sftp()

    def _open_sftp(self) -> None:
        try:
            self.sftp = self.client.open_sftp()
        except Exception as e:
            raise SSHError(f"SFTP 打不开（文件功能不可用）：{_friendly(e)}") from e

    def close(self) -> None:
        for obj in (self.sftp, self.client):
            try:
                if obj:
                    obj.close()
            except Exception:
                pass
        self.sftp = None
        self.client = None

    @property
    def alive(self) -> bool:
        try:
            t = self.client.get_transport() if self.client else None
            return bool(t and t.is_active() and self.sftp)
        except Exception:
            return False

    @contextmanager
    def _ssh(self):
        """断线自动重连（睡眠唤醒、实例重启后由轮询触发）。"""
        with self.lock:
            if not self.alive:
                self.close()
                self.connect()
            yield

    def ensure(self) -> None:
        """断线自动重连（睡眠唤醒、实例重启后由轮询触发）。"""
        with self._ssh():
            pass

    @contextmanager
    def _sftp(self):
        with self.sftp_lock:
            self._ensure_sftp()
            yield

    def _ensure_sftp(self) -> None:
        if not self.sftp:
            self.close()
            self.connect()

    # ---------- 命令执行 ----------

    def run(self, cmd: str, timeout: float = 30.0) -> tuple[int, str, str]:
        """跑一条命令，返回 (退出码, stdout, stderr)。命令必须是绝对路径或 sh 内建。"""
        with self._ssh():
            try:
                _, out, err = self.client.exec_command(cmd, timeout=timeout)
                stdout = out.read().decode("utf-8", "replace")
                stderr = err.read().decode("utf-8", "replace")
                code = out.channel.recv_exit_status()
                return code, stdout, stderr
            except Exception as e:
                raise SSHError(_friendly(e)) from e

    def stream_command(self, cmd: str, chunk: int = 64 * 1024):
        """跑一条把二进制写到 stdout 的命令（如 tar -czf -），yield 输出字节块。

        先建好通道再返回生成器：连接错误在调用方拿到生成器之前抛出，
        页面能收到 502 而不是一个空下载。读数据走独立通道，不占 self.lock。
        """
        with self._ssh():
            try:
                transport = self.client.get_transport()
                chan = transport.open_session(timeout=15)
                chan.exec_command(cmd)
            except Exception as e:
                raise SSHError(_friendly(e)) from e

        def gen():
            try:
                while True:
                    data = chan.recv(chunk)
                    if not data:
                        break
                    yield data
            finally:
                try:
                    chan.close()
                except Exception:
                    pass

        return gen()

    def run_probe(self, script: str, argv: list[str], timeout: float = 60.0) -> str:
        """把探测脚本从 stdin 送进 python 执行（`<interp> - <argv…>`），返回 stdout 文本。

        脚本不落到服务器磁盘。
        """
        with self._ssh():
            try:
                interp = self.interpreter or "python3"
                quoted = " ".join("'" + a.replace("'", "'\\''") + "'" for a in argv)
                _, out, err = self.client.exec_command(f"{interp} - {quoted}", timeout=timeout)
                out.channel.sendall(script.encode("utf-8"))
                out.channel.shutdown_write()
                stdout = out.read().decode("utf-8", "replace")
                stderr = err.read().decode("utf-8", "replace")
                code = out.channel.recv_exit_status()
                if code != 0:
                    raise SSHError(f"探测脚本失败（退出码 {code}）：{stderr[:500]}")
                return stdout
            except SSHError:
                raise
            except Exception as e:
                raise SSHError(_friendly(e)) from e

    def detect_interpreter(self) -> str:
        """找服务器上可用的 python：档案里配置的云端 venv 优先，否则登录 shell 里的 python3。

        AutoDL 普通实例的 python 在 /root/miniconda3/bin，只有登录 shell 有 PATH，
        所以用 bash -lc 拿绝对路径。
        """
        venv_py = config.venv_python()
        if venv_py:
            cmd = (f'if [ -x "{venv_py}" ]; then echo "{venv_py}"; '
                   f'else bash -lc "command -v python3 || command -v python"; fi')
        else:
            cmd = 'bash -lc "command -v python3 || command -v python"'
        code, out, _ = self.run(cmd, timeout=20)
        interp = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if not interp:
            raise SSHError("服务器上找不到 python，无法探测")
        self.interpreter = interp
        return interp

    # ---------- SFTP ----------

    def list_dir(self, path: str):
        """列目录，返回 [(name, is_dir, size, mtime)]，按名称排序。"""
        with self._sftp():
            try:
                entries = self.sftp.listdir_attr(path)
            except FileNotFoundError:
                raise SSHError(f"目录不存在：{path}")
            except PermissionError:
                raise SSHError(f"没有权限读取目录：{path}")
            except Exception as e:
                raise SSHError(_friendly(e)) from e
            out = []
            for a in entries:
                name = a.filename
                is_dir = _is_dir(a)
                out.append((name, is_dir, a.st_size or 0, a.st_mtime or 0))
            out.sort(key=lambda t: (not t[1], t[0].lower()))
            return out

    def stat(self, path: str):
        try:
            with self._sftp():
                a = self.sftp.stat(path)
            return {"size": a.st_size or 0, "mtime": a.st_mtime or 0, "is_dir": _is_dir(a)}
        except FileNotFoundError:
            raise SSHError(f"文件不存在：{path}")
        except Exception as e:
            raise SSHError(_friendly(e)) from e

    def exists(self, path: str) -> bool:
        try:
            self.stat(path)
            return True
        except SSHError:
            return False

    def read_file(self, path: str, max_bytes: int | None = None) -> bytes:
        """读一个小文件（status.json、metrics.json、train_log.csv 这类）。"""
        with self._sftp():
            try:
                with self.sftp.open(path, "rb") as f:
                    data = f.read(max_bytes) if max_bytes else f.read()
                return data
            except FileNotFoundError:
                raise SSHError(f"文件不存在：{path}")
            except Exception as e:
                raise SSHError(_friendly(e)) from e

    def iter_file(self, path: str, chunk: int = 256 * 1024):
        """流式读文件（下载用），yield 字节块。

        整个读取过程持有 sftp 锁（paramiko 的 SFTPClient 不是线程安全的）；
        消费方提前断开时 StreamingResponse 会关闭生成器，finally 里释放锁。
        """
        self.sftp_lock.acquire()
        f = None
        try:
            self._ensure_sftp()
            f = self.sftp.open(path, "rb")
        except FileNotFoundError:
            self.sftp_lock.release()
            raise SSHError(f"文件不存在：{path}")
        except Exception as e:
            self.sftp_lock.release()
            raise SSHError(_friendly(e)) from e

        def gen():
            try:
                while True:
                    data = f.read(chunk)
                    if not data:
                        break
                    yield data
            finally:
                try:
                    f.close()
                except Exception:
                    pass
                self.sftp_lock.release()

        return gen()

    def write_file(self, path: str, fileobj, progress=None) -> None:
        """流式写文件（上传用）。fileobj 是可 read() 的对象；progress(done_bytes) 可选。"""
        with self._sftp():
            self._mkdirs(str(PurePosixPath(path).parent))
            try:
                with self.sftp.open(path, "wb") as f:
                    done = 0
                    while True:
                        data = fileobj.read(256 * 1024)
                        if not data:
                            break
                        f.write(data)
                        done += len(data)
                        if progress:
                            progress(done)
                return done
            except Exception as e:
                raise SSHError(f"写入失败 {path}：{_friendly(e)}") from e

    def put_file(self, local_path: str, remote_path: str, progress=None) -> None:
        """本地路径直传（大文件用）。"""
        src = Path(local_path)
        if not src.is_file():
            raise SSHError(f"本地文件不存在：{local_path}")
        reader = _LocalFileReader(src, progress)
        try:
            self.write_file(remote_path, reader)
        finally:
            reader.close()

    def _mkdirs(self, path: str) -> None:
        """逐级建目录；路径为空或 / 直接返回。"""
        parts = [p for p in path.split("/") if p]
        cur = ""
        for p in parts:
            cur += "/" + p
            try:
                self.sftp.stat(cur)
            except FileNotFoundError:
                try:
                    self.sftp.mkdir(cur)
                except Exception:
                    pass  # 并发已建等情况
            except Exception:
                pass

    def mkdir(self, path: str) -> None:
        with self._sftp():
            try:
                self._mkdirs(path)
            except Exception as e:
                raise SSHError(f"建目录失败：{_friendly(e)}") from e

    def rename(self, old: str, new: str) -> None:
        with self._sftp():
            try:
                self.sftp.rename(old, new)
            except FileNotFoundError:
                raise SSHError(f"文件不存在：{old}")
            except Exception as e:
                raise SSHError(f"重命名失败：{_friendly(e)}") from e

    def walk(self, path: str):
        """递归遍历，yield (path, size, mtime, is_dir)。不跟随符号链接。"""
        with self._sftp():
            stack = [path]
            while stack:
                cur = stack.pop()
                try:
                    entries = self.sftp.listdir_attr(cur)
                except Exception:
                    continue
                for a in entries:
                    p = cur.rstrip("/") + "/" + a.filename
                    if _is_dir(a):
                        yield p, 0, a.st_mtime or 0, True
                        stack.append(p)
                    else:
                        yield p, a.st_size or 0, a.st_mtime or 0, False

    def delete(self, path: str) -> None:
        """递归删除文件或目录（SFTP rm 逐个删；目录先删空再 rmdir）。"""
        with self._sftp():
            self._delete(path)

    def _delete(self, path: str) -> None:
        try:
            st = self.sftp.stat(path)
        except FileNotFoundError:
            return
        if _is_dir(st):
            for a in self.sftp.listdir_attr(path):
                self._delete(path.rstrip("/") + "/" + a.filename)
            self.sftp.rmdir(path)
        else:
            self.sftp.remove(path)


def _is_dir(attr) -> bool:
    import stat as _stat
    return _stat.S_ISDIR(attr.st_mode or 0)

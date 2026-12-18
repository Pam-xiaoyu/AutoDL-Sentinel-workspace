"""训练工作台的 FastAPI 路由。

与 Sentinel 共用同一个本地服务（127.0.0.1:8765）和同一个 AutoDL 登录会话：
- 实例 SSH 信息来自 Sentinel 的浏览器会话（market.instance_rows()）
- 断线/未连接时返回 JSON 错误，页面显示提示
- POST 请求沿用 Sentinel 的 same-origin 校验（页面带 X-Grab-Panel 头）
"""

from __future__ import annotations

import asyncio
import functools
import re
import shlex
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from . import config as cfg_mod
from . import files as files_mod
from . import ssh as ssh_mod
from . import sync as sync_mod
from . import tasks as tasks_mod
from .runtime import RUNTIME, ssh_from_instance

router = APIRouter(prefix="/api/train")

STATE: dict = {"allow_delete": False}
JOBS: dict[str, dict] = {}
_jobs_lock = threading.Lock()

# 实验/文件名：字母或数字开头，之后可含字母数字下划线点连字符。
# 同时挡住 shell 注入与路径穿越（../、..\）。实验名形如 2026-01-15_mymodel_cv2_f1_s0。
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")


def _require_conn():
    return RUNTIME.require()


def _err(message: str, status: int = 502):
    return JSONResponse({"detail": message}, status_code=status)


def _check_name(name):
    if not NAME_RE.fullmatch(str(name)):
        raise files_mod.FileError(f"名称不合法：{name}")


def _guard(fn):
    """把 FileError→400、SSHError→502、FileNotFoundError→404、其他→500。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except files_mod.FileError as e:
            return _err(str(e), 400)
        except ssh_mod.SSHError as e:
            return _err(str(e), 502)
        except FileNotFoundError as e:
            return _err(f"没有这个对象：{e}", 404)
        except Exception as e:
            return _err(f"{e.__class__.__name__}: {e}", 500)

    @functools.wraps(fn)
    async def awrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except files_mod.FileError as e:
            return _err(str(e), 400)
        except ssh_mod.SSHError as e:
            return _err(str(e), 502)
        except FileNotFoundError as e:
            return _err(f"没有这个对象：{e}", 404)
        except Exception as e:
            return _err(f"{e.__class__.__name__}: {e}", 500)

    return awrapper if asyncio.iscoroutinefunction(fn) else wrapper


# ---------- 状态 / 实例 ----------

@router.get("/state")
def train_state():
    return {
        "connected": RUNTIME.status()["connected"],
        "instance": RUNTIME.status(),
        "allow_delete": STATE["allow_delete"],
        "profile": cfg_mod.profile_info(),
    }


@router.get("/instances")
@_guard
async def train_instances(request: Request):
    """AutoDL 实例列表 + SSH 连接可行性（来自 Sentinel 的登录会话）。"""
    account, rows = await request.app.state.market.instance_rows()
    out = []
    for row in rows:
        info = ssh_from_instance(row) or {}
        out.append({
            "id": row.get("uuid") or row.get("id") or "",
            "name": row.get("name") or row.get("uuid") or "",
            "status": row.get("status") or row.get("sub_status") or "",
            "gpu": row.get("gpu_name") or row.get("gpu_type_name") or "",
            "host": info.get("host") or "",
            "port": info.get("port") or 22,
            "user": info.get("user") or "root",
            "has_ssh": bool(info.get("host") and info.get("password")),
            "connected": RUNTIME.instance_id is not None and RUNTIME.instance_id == (row.get("uuid") or row.get("id")),
        })
    return {"account": account, "instances": out}


@router.post("/connect")
@_guard
async def train_connect(body: dict, request: Request):
    """按 AutoDL 实例 uuid 连接（自动带 SSH 地址和 root 密码，不用手输）。

    SSH 握手是阻塞调用，放到线程里跑，避免卡住事件循环（抢卡轮询也在同一服务上）。
    """
    instance_id = str(body.get("id") or "").strip()
    if not instance_id:
        return _err("缺少实例 id", 400)
    _account, rows = await request.app.state.market.instance_rows()
    row = next((r for r in rows if (r.get("uuid") or r.get("id")) == instance_id), None)
    if row is None:
        return _err("在 AutoDL 实例列表里找不到这个实例，可能已释放", 404)
    status = await asyncio.to_thread(RUNTIME.connect, row)
    return {"ok": True, **status}


@router.post("/forget_fingerprint")
def train_forget_fingerprint(body: dict):
    """实例重开后主机指纹会变；确认后忘掉旧指纹，下次连接重新记住。"""
    host = str(body.get("host") or "").strip()
    port = body.get("port") or 22
    if not host:
        return _err("缺少 host", 400)
    cfg_mod.forget_known_host(host, port)
    return {"ok": True}


@router.post("/disconnect")
def train_disconnect():
    return RUNTIME.disconnect()


# ---------- 训练任务 ----------

@router.get("/tasks")
def train_tasks():
    try:
        conn = _require_conn()
        data = tasks_mod.get_overview_and_tasks(conn)
    except ssh_mod.SSHError as e:
        return {"mode": "ssh", "error": str(e), "tasks": []}
    except Exception as e:
        return {"mode": "ssh", "error": f"{e.__class__.__name__}: {e}", "tasks": []}
    return data


@router.get("/tasks/{run_name}")
@_guard
def train_task_detail(run_name: str):
    conn = _require_conn()
    return tasks_mod.task_detail(conn, run_name)


# ---------- 文件 ----------

@router.get("/files")
@_guard
def train_files(path: str = "/", offset: int = 0, limit: int = 500):
    fs = files_mod.get_fs(_require_conn())
    return fs.list(path, offset=offset, limit=min(limit, 500))


@router.post("/files/delete_allowed")
def train_delete_allowed(body: dict):
    STATE["allow_delete"] = bool(body.get("value"))
    return {"ok": True, "allow_delete": STATE["allow_delete"]}


@router.post("/files/mkdir")
@_guard
def train_mkdir(body: dict):
    if not STATE["allow_delete"]:
        return _err("删除开关没开（新建/改名/删除统一受它管）", 403)
    fs = files_mod.get_fs(_require_conn())
    return fs.mkdir(body["path"], body["name"])


@router.post("/files/rename")
@_guard
def train_rename(body: dict):
    if not STATE["allow_delete"]:
        return _err("删除开关没开（新建/改名/删除统一受它管）", 403)
    fs = files_mod.get_fs(_require_conn())
    return fs.rename(body["path"], body["new_name"])


@router.post("/files/delete")
@_guard
def train_delete(body: dict):
    if not STATE["allow_delete"]:
        return _err("先在文件页打开\"允许删除\"开关", 403)
    paths = body.get("paths") or []
    if not paths:
        return _err("没有选中要删除的路径", 400)
    fs = files_mod.get_fs(_require_conn())
    return fs.delete(paths)


def _new_job(kind: str, meta: dict) -> str:
    job_id = uuid.uuid4().hex[:8]
    with _jobs_lock:
        JOBS[job_id] = {"kind": kind, "status": "running", "done": 0, "total": None,
                        "result": None, "error": None, "started_at": time.time(), **meta}
        finished = sorted((k for k, v in JOBS.items() if v.get("status") != "running"),
                          key=lambda k: JOBS[k].get("started_at", 0))
        for old in finished[:-40]:
            JOBS.pop(old, None)
    return job_id


@router.post("/files/upload_url")
@_guard
def train_upload_url(body: dict):
    """本机路径直传（大文件用）。"""
    local_path = body.get("local_path") or ""
    remote_dir = body.get("remote_dir") or "/"
    src = Path(local_path)
    if not src.is_file():
        raise files_mod.FileError(f"本地文件不存在：{local_path}")
    _require_conn()
    files_mod.get_fs(_require_conn()).check_writable(remote_dir)
    total = src.stat().st_size
    job_id = _new_job("upload", {"name": src.name, "total": total, "to": remote_dir})

    def progress(done, t):
        with _jobs_lock:
            JOBS[job_id]["done"] = done
            JOBS[job_id]["total"] = t

    def work():
        try:
            fs = files_mod.get_fs(_require_conn())
            result = fs.upload(local_path, remote_dir, progress=progress)
            with _jobs_lock:
                JOBS[job_id]["status"] = "done"
                JOBS[job_id]["result"] = result
        except Exception as e:
            with _jobs_lock:
                JOBS[job_id]["status"] = "error"
                JOBS[job_id]["error"] = str(e)

    threading.Thread(target=work, daemon=True).start()
    return {"ok": True, "job_id": job_id}


@router.post("/files/upload")
def train_upload(remote_dir: str = Form("/"), file: UploadFile = File(...)):
    """浏览器上传。"""
    job_id = _new_job("upload", {"name": file.filename, "total": None, "to": remote_dir})

    def progress(done):
        with _jobs_lock:
            JOBS[job_id]["done"] = done

    try:
        fs = files_mod.get_fs(_require_conn())
        result = fs.upload_stream(file.filename, remote_dir, file.file, progress=progress)
        with _jobs_lock:
            JOBS[job_id]["status"] = "done"
            JOBS[job_id]["result"] = result
        return {"ok": True, "job_id": job_id, **result}
    except Exception as e:
        message = str(e)
        with _jobs_lock:
            JOBS[job_id]["status"] = "error"
            JOBS[job_id]["error"] = message
        if isinstance(e, files_mod.FileError):
            return _err(message, 400)
        if isinstance(e, ssh_mod.SSHError):
            return _err(message, 502)
        return _err(f"{e.__class__.__name__}: {e}", 500)


@router.get("/jobs/{job_id}")
def train_job(job_id: str):
    with _jobs_lock:
        job = JOBS.get(job_id)
        if not job:
            return _err("没有这个任务", 404)
        return {k: job.get(k) for k in
                ("kind", "status", "done", "total", "name", "to", "result", "error")}


@router.get("/files/download")
@_guard
def train_download(path: str):
    fs = files_mod.get_fs(_require_conn())
    name = Path(path.replace("\\", "/")).name
    gen = fs.iter_file(path)
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"}
    return StreamingResponse(gen, media_type="application/octet-stream", headers=headers)


@router.get("/files/download_dir")
@_guard
def train_download_dir(path: str):
    fs = files_mod.get_fs(_require_conn())
    name = Path(path.replace("\\", "/").rstrip("/")).name or "download"
    gen = fs.dir_tar(path)          # ssh.stream_command 先建通道再返回生成器，连接错误在这里抛出
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}.tar.gz"}
    return StreamingResponse(gen, media_type="application/gzip", headers=headers)


# ---------- 结果回传 ----------

@router.get("/sync/list")
@_guard
def train_sync_list():
    return {"items": sync_mod.list_syncable(_require_conn())}


@router.post("/sync/run")
@_guard
def train_sync_run(body: dict):
    runs = body.get("runs") or []
    if not runs:
        return _err("没有勾选要回传的 run", 400)
    bad = [r for r in runs if not NAME_RE.fullmatch(str(r))]
    if bad:
        return _err("实验名不合法：" + "、".join(map(str, bad)), 400)
    include_best = bool(body.get("include_best"))
    job_id = sync_mod.start_sync(_require_conn(), runs, include_best)
    return {"ok": True, "job_id": job_id}


@router.get("/sync/job/{job_id}")
def train_sync_job(job_id: str):
    job = sync_mod.get_job(job_id)
    if not job:
        return _err("没有这个任务", 404)
    return job


@router.get("/sync/jobs")
def train_sync_jobs():
    """最近的回传任务列表，用于页面刷新后恢复「回传中」状态。"""
    return {"items": sync_mod.list_jobs()}


@router.post("/sync/pause/{job_id}")
def train_sync_pause(job_id: str):
    """暂停/继续一个回传任务。"""
    job = sync_mod.pause_job(job_id)
    if job is None:
        return _err("没有这个任务", 404)
    return job


@router.get("/sync/download_tar")
@_guard
def train_sync_download_tar(run: str):
    _check_name(run)
    conn = _require_conn()
    root = cfg_mod.project_root((conn.cfg or {}).get("project_root"))
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(run)}.tar.gz"}
    cmd = f"tar -czf - -C {shlex.quote(cfg_mod.runs_dir(root))} {shlex.quote(run)}"
    gen = conn.stream_command(cmd)
    return StreamingResponse(gen, media_type="application/gzip", headers=headers)

"""结果回传：云端 runs/<run>/ -> 本地回传目录/<run>/。

规则：
- 排除 last.pt、*.tmp、*.part；没勾"含权重"时再排除 best.pt。
- 本地同路径的文件大小相同且修改时间差不超过 2 秒就跳过，否则增量下载。
- 先下载成 .part 临时名，下完再改名；中断后重跑就是续传（重下该文件）。
- 完成后核对两边的文件数和总大小，不一致的列出来。
- 默认目标：项目档案里的本地回传目录 / <run 名>。

任务在后台线程跑，进度通过 JOBS 字典暴露给页面。
"""

from __future__ import annotations

import fnmatch
import os
import threading
import time
import uuid
from pathlib import PurePosixPath

from . import config

BASE_EXCLUDE = ["last.pt", "*.tmp", "*.part"]
MTIME_TOL_S = 2.0

JOBS: dict[str, dict] = {}
_jobs_lock = threading.Lock()
# 回传线程的暂停/继续信号（job_id -> Event）。事件对象不放进 JOBS，
# 因为 JOBS 会被直接序列化成 JSON 返回给页面。
_controls: dict[str, threading.Event] = {}


def _excluded(name: str, include_best: bool) -> bool:
    low = name.lower()
    for pat in BASE_EXCLUDE:
        if fnmatch.fnmatch(low, pat):
            return True
    if not include_best and low == "best.pt":
        return True
    return False


def local_runs_dir() -> str:
    return str(config.local_runs_dir())


def list_syncable(conn) -> list[dict]:
    """回传页的清单：云端每个 run 一行，带本地状态。"""
    items = []
    rd = config.runs_dir((conn.cfg or {}).get("project_root"))
    conn.ensure()
    entries = conn.list_dir(rd)
    local_runs = config.local_runs_dir()
    local_names = {p.name for p in local_runs.iterdir()} if local_runs.is_dir() else set()
    for name, is_dir, _size, mtime in entries:
        if not is_dir or name.startswith(".") or name.startswith("_"):
            continue
        has_metrics = conn.exists(f"{rd}/{name}/eval/metrics.json")
        local_done = (local_runs / name / "eval" / "metrics.json").is_file()
        items.append({"name": name, "has_metrics": has_metrics,
                      "local_has": name in local_names,
                      "local_done": local_done,
                      "mtime": mtime})
    items.sort(key=lambda x: x["name"], reverse=True)
    return items


def start_sync(conn, run_names: list[str], include_best: bool,
               project_root: str | None = None) -> str:
    """起一个后台回传任务，返回 job id。"""
    job_id = uuid.uuid4().hex[:8]
    root = config.runs_dir(project_root or (conn.cfg or {}).get("project_root"))
    with _jobs_lock:
        JOBS[job_id] = {"kind": "sync", "status": "running", "runs": run_names,
                        "include_best": include_best,
                        "files_total": 0, "files_done": 0, "skipped": 0,
                        "bytes_total": 0, "bytes_done": 0,
                        "current": "", "log": [], "error": None,
                        "started_at": time.time(), "finished_at": None,
                        "mismatch": None}
        _controls[job_id] = threading.Event()
    t = threading.Thread(target=_run_sync, args=(job_id, conn, run_names, include_best, root),
                         daemon=True)
    t.start()
    return job_id


def _job(job_id: str) -> dict:
    with _jobs_lock:
        return JOBS[job_id]


def _log(job: dict, msg: str) -> None:
    job["log"].append(f"{time.strftime('%H:%M:%S')}  {msg}")
    if len(job["log"]) > 400:
        del job["log"][:200]


def _run_sync(job_id: str, conn, run_names: list[str], include_best: bool,
              rd: str) -> None:
    job = _job(job_id)
    control = _controls.get(job_id)
    try:
        conn.ensure()
        for run in run_names:
            _pause_point(job, control)
            remote_dir = f"{rd}/{run}"
            if not conn.exists(remote_dir):
                _log(job, f"跳过 {run}：云端没有这个 run")
                continue
            _sync_one(job, conn, remote_dir, run, include_best, control)
        _pause_point(job, control)
        # 核对
        mismatch = _verify(job, conn, rd, run_names, include_best)
        job["mismatch"] = mismatch
        job["status"] = "done"
        config.log_event(f"回传完成 {','.join(run_names)}：{job['files_done']} 个文件 / "
                         f"{job['skipped']} 跳过，差异 {len(mismatch)} 项")
    except Exception as e:
        job["status"] = "error"
        job["error"] = f"{e.__class__.__name__}: {e}"
        _log(job, f"出错：{job['error']}")
    finally:
        _controls.pop(job_id, None)
        job["finished_at"] = time.time()


def _pause_point(job: dict, control) -> None:
    """在文件之间检查暂停信号：暂停时停在这里，不占 SSH 也不继续下。"""
    if control is None or not control.is_set():
        return
    job["status"] = "paused"
    _log(job, "已暂停（点「继续回传」接着跑）")
    while control.is_set():
        control.wait(0.5)
    job["status"] = "running"
    _log(job, "继续回传")


def _sync_one(job: dict, conn, remote_dir: str, run: str, include_best: bool,
              control=None) -> None:
    local_base = os.path.join(str(config.local_runs_dir()), run)
    os.makedirs(local_base, exist_ok=True)
    # 先收集文件清单算总量
    files = []
    for fp, size, mtime, is_dir in conn.walk(remote_dir):
        if is_dir:
            continue
        name = PurePosixPath(fp).name
        if _excluded(name, include_best):
            continue
        files.append((fp, size, mtime))
    job["files_total"] += len(files)
    job["bytes_total"] += sum(f[1] for f in files)
    _log(job, f"{run}：{len(files)} 个文件，{job['bytes_total'] / 2**20:.1f} MB")

    for fp, size, mtime in files:
        _pause_point(job, control)
        rel = fp[len(remote_dir):].lstrip("/")
        rel_posix = rel.replace("\\", "/")
        local_path = os.path.join(local_base, *rel_posix.split("/"))
        job["current"] = rel_posix
        if _same_local(local_path, size, mtime):
            job["skipped"] += 1
            job["files_done"] += 1
            job["bytes_done"] += size
            continue
        os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
        part = local_path + ".part"
        base_done = job["bytes_done"]
        done = 0
        with open(part, "wb") as fo:
            for chunk in conn.iter_file(fp):
                fo.write(chunk)
                done += len(chunk)
                job["bytes_done"] = base_done + done
        os.replace(part, local_path)
        # 对齐本地 mtime 到远程，后续增量比对才准
        try:
            os.utime(local_path, (mtime, mtime))
        except OSError:
            pass
        job["files_done"] += 1
        _log(job, f"  下载 {rel_posix}（{size / 2**20:.2f} MB）")


def _same_local(local_path: str, size: int, mtime: float) -> bool:
    try:
        st = os.stat(local_path)
        return st.st_size == size and abs(st.st_mtime - mtime) <= MTIME_TOL_S
    except OSError:
        return False


def _verify(job: dict, conn, rd: str, run_names: list[str], include_best: bool) -> list[str]:
    """核对两边文件数和总大小，返回差异描述列表。"""
    out = []
    for run in run_names:
        remote_dir = f"{rd}/{run}"
        r_files = [(PurePosixPath(fp).name, size) for fp, size, _m, d in conn.walk(remote_dir)
                   if not d and not _excluded(PurePosixPath(fp).name, include_best)]
        local_base = os.path.join(str(config.local_runs_dir()), run)
        l_files = []
        if os.path.isdir(local_base):
            for r, _ds, fs in os.walk(local_base):
                for f in fs:
                    if f.endswith(".part"):
                        continue
                    try:
                        l_files.append((f, os.path.getsize(os.path.join(r, f))))
                    except OSError:
                        pass
        r_total = sum(s for _n, s in r_files)
        l_total = sum(s for _n, s in l_files)
        if len(r_files) != len(l_files) or r_total != l_total:
            out.append(f"{run}：云端 {len(r_files)} 个文件 / {r_total / 2**20:.1f} MB，"
                       f"本地 {len(l_files)} 个 / {l_total / 2**20:.1f} MB")
    return out


# ---------- job 查询 ----------

def get_job(job_id: str) -> dict | None:
    with _jobs_lock:
        job = JOBS.get(job_id)
        return dict(job) if job else None


def list_jobs(limit: int = 20) -> list[dict]:
    """最近的回传任务（新的在前）。页面刷新后靠它恢复进度显示。

    JOBS 只在服务进程内存在，服务重启后清空；但回传线程是 daemon，
    服务重启时正在写的 .part 会留在本地，重新点「回传所选」会按大小/时间跳过已下完的文件。
    """
    with _jobs_lock:
        rows = sorted(JOBS.items(), key=lambda kv: kv[1].get("started_at") or 0, reverse=True)
        return [{"job_id": job_id, **dict(job)} for job_id, job in rows[:limit]]


def pause_job(job_id: str) -> dict | None:
    """暂停一个正在跑的回传（或继续一个已暂停的回传）。

    暂停不是立刻掐断：线程只在文件之间停，正在下的文件会写完再停，
    所以调用后要等它走到下一个文件才变成 paused；再调一次就取消暂停。
    """
    with _jobs_lock:
        job = JOBS.get(job_id)
        control = _controls.get(job_id)
    if job is None:
        return None
    if control is None:
        # 任务不在运行（已完成/出错/服务重启前留下的）：直接原样返回它当前的状态
        return dict(job)
    if job.get("status") not in ("running", "paused"):
        return dict(job)
    if job.get("status") == "running":
        control.set()
        job["status"] = "pausing"
        _log(job, "正在暂停，当前文件下完后停下…")
    elif job.get("status") == "pausing":
        control.set()
    else:
        control.clear()
        job["status"] = "running"
        _log(job, "继续回传")
    return dict(job)

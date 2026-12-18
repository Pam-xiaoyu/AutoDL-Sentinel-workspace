"""任务状态与预计时间。

状态判定顺序（取第一个成立的）：
1. status.phase == error                        -> 出错
2. 心跳 3 分钟内更新过                           -> 运行中（train/val/test）
3. 有 metrics 但心跳是 test 且进程还在（已过期）  -> 复测中（eval_net 重跑评测）
4. eval/metrics.json 存在                       -> 已完成
5. 进程列表里有 --run <名> 的训练                -> 运行中（回退模式，按轮估算）
6. 有 train_log.csv 或 last.pt                  -> 中断
7. 其余                                         -> 未开始

预计完成时间：
- 运行中：当前轮按心跳的 epoch_s/step_s 折算每步用时；未来轮次用 train_log.csv
  最近 5 个轮号 seconds 的中位数（不足 3 轮退回心跳值），避免被个别卡顿轮放大。
  val_s 为空（首轮、断点续训后的第一轮）时验证时间按 0 算，文案标注"至少"。
- 测试/复测：val_s ×（测试图数/验证图数），图数来自档案配置的本地划分文件目录。
- 回退模式：已完成轮数取日志里最大的轮号（断点续训后行数会超过轮数），
  进程已运行秒数来自探测的 /proc/<pid>/stat starttime。
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
import statistics
import time

from . import config

HEARTBEAT_FRESH_S = 180          # 心跳 3 分钟内算活着

_log_cache: dict = {}            # run 名 -> {"sig": (size, mtime), "rows": [...], "header": [...]}


# ---------- train_log.csv ----------

def parse_log_csv(text: str) -> tuple[list[str], list[dict]]:
    """返回 (表头, 行列表)。每行是 dict；空文件返回 ([], [])。"""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return [], []
    header = [h.strip() for h in rows[0]]
    out = []
    for r in rows[1:]:
        if not any(x.strip() for x in r):
            continue
        item = {}
        for i, h in enumerate(header):
            v = r[i].strip() if i < len(r) else ""
            try:
                item[h] = float(v) if v else None
            except ValueError:
                item[h] = v
        out.append(item)
    return header, out


def fetch_log(conn, name: str) -> tuple[list[str], list[dict]]:
    """取一个 run 的 train_log.csv（解析后）。按 (大小, 修改时间) 缓存。"""
    path = f"{config.runs_dir(conn.cfg.get('project_root'))}/{name}/train_log.csv"
    try:
        st = conn.stat(path)
    except Exception:
        return [], []
    sig = (st["size"], st["mtime"])
    cached = _log_cache.get(name)
    if cached and cached["sig"] == sig:
        return cached["header"], cached["rows"]
    try:
        data = conn.read_file(path, max_bytes=8 * 1024 * 1024)
    except Exception:
        return [], []
    header, rows = parse_log_csv(data.decode("utf-8", "replace"))
    _log_cache[name] = {"sig": sig, "header": header, "rows": rows}
    return header, rows


# ---------- 状态与预计时间 ----------

def _run_in_procs(name: str, procs: list[dict]) -> dict | None:
    """在进程列表里找 --run <name>（空格分隔或 = 连接）。"""
    pat_space = re.compile(rf"--run[ =]{re.escape(name)}(\s|$)")
    best = None
    for p in procs:
        if "scripts." in p.get("cmd", "") and pat_space.search(p.get("cmd", "")):
            best = p  # 命中最后一个（同一 run 的进程 elapsed 相近）
    return best


def _norm_status(status: dict | None) -> dict | None:
    """清洗心跳里的数值：NaN/Inf 一律当没有。"""
    if not isinstance(status, dict):
        return None

    def f(x):
        try:
            v = float(x)
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) else None

    out = dict(status)
    for k in ("step_s", "epoch_s", "val_s", "train_loss", "updated"):
        out[k] = f(status.get(k))
    for k in ("epoch", "epochs", "step", "steps"):
        try:
            out[k] = int(status.get(k))
        except (TypeError, ValueError):
            out[k] = None
    return out


def _split_image_counts(split_name: str | None, fold) -> tuple[int, int] | None:
    """从本地划分文件目录取 (val 张数, test 张数)，供测试阶段的估计；目录未配置返回 None。

    平铺划分是 <split>.json 的 images；带折的划分文件存基名（folds 列表），
    而云端配置常写 split=<基名>_f<N>、fold=N，所以先按全名找，找不到再去掉
    _f<N> 后缀读基名文件。识别只看文件结构，不看名字。
    """
    if not split_name:
        return None
    base = config.splits_dir()
    if base is None:
        return None
    try:
        path = base / f"{split_name}.json"
        if not path.is_file() and isinstance(fold, int):
            m = re.fullmatch(r"(.*_)[fF](\d+)", split_name)
            if m and int(m.group(2)) == int(fold):
                path = base / f"{m.group(1).rstrip('_')}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(fold, int) and "folds" in data:
            im = data["folds"][int(fold) - 1]["images"]
        else:
            im = data["images"]
        return len(im["val"]), len(im["test"])
    except Exception:
        return None


def _epoch_seconds_from_log(rows) -> dict[int, float]:
    """日志行 -> {轮号: seconds}。断点续训会让同一轮号出现多行，以后一行为准。"""
    per_epoch = {}
    for row in rows:
        no, seconds = row.get("epoch"), row.get("seconds")
        if isinstance(no, (int, float)) and isinstance(seconds, (int, float)) and no > 0:
            per_epoch[int(no)] = seconds
    return per_epoch


def compute_eta(item: dict, status_code: str, proc: dict | None, conn=None) -> dict:
    """预计完成时间。返回 {"kind": ..., "eta_s": ...|"none", "text": ...}。"""
    st = _norm_status(item.get("status"))
    fresh = (item.get("status_age_s") is not None
             and item["status_age_s"] <= HEARTBEAT_FRESH_S)

    if st and fresh and st.get("phase") in ("train", "val"):
        steps = st.get("steps") or 0
        step = st.get("step") or 0
        epoch = st.get("epoch") or 1
        epochs = st.get("epochs") or 0
        if st.get("phase") == "val":
            step = steps
        s = None
        if st.get("epoch_s") and steps:
            s = st["epoch_s"] / steps
        elif st.get("step_s"):
            s = st["step_s"]
        if not (s and steps and epochs and epochs >= epoch):
            return {"kind": "none", "text": "首轮结束后给出预计时间"}
        # 未来轮次用最近几轮的中位数，避免被个别卡顿的轮放大；日志不够就用当前轮
        recent = _recent_epoch_seconds(conn, item["name"]) if conn is not None else []
        per_epoch = statistics.median(recent) if len(recent) >= 3 else s * steps
        train_left = (steps - step) * s + (epochs - epoch) * per_epoch
        # val_s 为空（首轮、断点续训后的第一轮）时验证时间按 0 算，结果只是下限
        lower_bound = st.get("val_s") is None
        val_left = (epochs - epoch + 1) * (st.get("val_s") or 0.0)
        total = train_left + val_left
        if lower_bound:
            txt = f"至少还需 {_human_minutes(total)}（本轮未含验证）"
        else:
            txt = (f"预计训练结束 {time.strftime('%H:%M', time.localtime(time.time() + total))}"
                   f"（约 {_human_minutes(total)}），之后还有一次测试评测")
        return {"kind": "heartbeat", "eta_s": round(total, 1), "lower_bound": lower_bound,
                "train_eta_s": round(train_left, 1), "val_eta_s": round(val_left, 1),
                "per_step_s": round(s, 3), "text": txt}

    if st and st.get("phase") == "test" and (fresh or status_code == "recheck"):
        counts = _split_image_counts((item.get("config") or {}).get("split") if item.get("config") else None,
                                     (item.get("config") or {}).get("fold") if item.get("config") else None)
        if st.get("val_s") and counts and counts[0]:
            total = st["val_s"] * counts[1] / counts[0]
            note = "，按验证速度折算" + ("（复测）" if not fresh else "")
            return {"kind": "test_est", "eta_s": round(total, 1),
                    "text": f"测试评测中（估计还需约 {_human_minutes(total)}{note}）"}
        return {"kind": "none", "text": "测试评测中，用时取决于测试图数量"}

    if status_code == "running_fallback" and proc:
        # 回退模式：已完成轮数取日志里最大的轮号（断点续训后行数会超过轮数），
        # 已运行秒数来自探测的 /proc/<pid>/stat starttime，不再用目录 mtime
        cfg = item.get("config") or {}
        epochs = (cfg.get("train") or {}).get("epochs")
        _header, rows = fetch_log(conn, item["name"])
        per_epoch = _epoch_seconds_from_log(rows)
        done_epochs = sorted(per_epoch)
        if not epochs or not done_epochs:
            return {"kind": "none", "text": "首轮结束后给出预计时间（按已完成轮估算）"}
        k = done_epochs[-1]
        m = statistics.median([per_epoch[e] for e in done_epochs[-5:]])
        elapsed = proc.get("elapsed_s") or 0.0
        done_total = sum(per_epoch[e] for e in done_epochs)
        if elapsed > done_total + m:
            return {"kind": "none", "text": "估算中（已运行时间超出预计，等下一轮记录）"}
        progress = min(1.0, max(0.0, (elapsed - done_total) / m))
        eta = max(0.0, m * ((1.0 - progress) + max(0, epochs - k)))
        return {"kind": "fallback", "eta_s": round(eta, 1),
                "text": f"预计结束 {time.strftime('%H:%M', time.localtime(time.time() + eta))}"
                        f"（约 {_human_minutes(eta)}）"
                        f"（按已完成轮的平均用时估算，含验证；训练后还有一次测试评测）"}

    return {"kind": "none", "text": ""}


def _recent_epoch_seconds(conn, name: str, window: int = 5) -> list[float]:
    """train_log.csv 里最近 window 个不同轮号的 seconds。"""
    _header, rows = fetch_log(conn, name)
    per_epoch = _epoch_seconds_from_log(rows)
    return [per_epoch[k] for k in sorted(per_epoch)[-window:]]


def _human_minutes(sec: float) -> str:
    if sec < 90:
        return f"{int(sec)} 秒"
    m = sec / 60
    if m < 90:
        return f"{m:.0f} 分钟"
    return f"{m / 60:.1f} 小时"


def build_task_row(item: dict, procs: list[dict], server_time: float,
                   conn=None) -> dict:
    """一个 run -> 任务表一行。"""
    name = item["name"]
    st = _norm_status(item.get("status"))
    fresh = (item.get("status_age_s") is not None
             and item["status_age_s"] <= HEARTBEAT_FRESH_S)
    proc = _run_in_procs(name, procs)

    # ---- 状态（出错 -> 运行中 -> 复测 -> 已完成 -> 回退 -> 中断 -> 未开始） ----
    phase_note = ""
    if st and st.get("phase") == "error":
        code = "error"
        label = "出错"
        phase_note = str(st.get("error") or "")
    elif st and fresh and st.get("phase") in ("train", "val", "test"):
        code = {"train": "running", "val": "running_val", "test": "running_test"}[st["phase"]]
        label = {"train": "训练中", "val": "验证中", "test": "测试评测中"}[st["phase"]]
    elif item.get("has_metrics") and st and st.get("phase") == "test" and proc:
        # metrics 已存在（训练进程写的简版）但 eval_net 还在重跑评测：不算已完成
        code = "recheck"
        label = "复测中"
    elif item.get("has_metrics"):
        code = "done"
        label = "已完成"
    elif proc:
        code = "running_fallback"
        label = "运行中（未装心跳）"
    elif item.get("has_last") or item.get("log_size"):
        code = "interrupted"
        label = "中断"
    else:
        code = "pending"
        label = "未开始"

    # ---- 进度 ----
    progress = None  # {"epoch","epochs","step","steps","pct"}
    if st and (code.startswith("running") or code == "done"):
        ep, eps = st.get("epoch"), st.get("epochs")
        sp, sps = st.get("step"), st.get("steps")
        if code == "done" and not (ep and eps):
            header, rows = _rows_for(item, conn)
            ep = eps = rows[-1].get("epoch") if rows else None
        if ep and eps:
            pct = ep / eps if eps else 0
            if code.startswith("running") and sp is not None and sps:
                pct = ((ep - 1) + sp / sps) / eps
            progress = {"epoch": ep, "epochs": eps, "step": sp, "steps": sps,
                        "pct": round(min(1.0, max(0.0, pct)) * 100, 1)}

    # ---- 当前 loss / 最近 val hit@2 ----
    cur_loss = st.get("train_loss") if st else None
    last_hit2 = None
    last_row = None
    if item.get("log_last_line"):
        _, rows = parse_log_csv(_fake_csv(item["log_last_line"]))
        last_row = rows[0] if rows else None
    if last_row:
        if cur_loss is None and isinstance(last_row.get("train_loss"), (int, float)):
            cur_loss = last_row["train_loss"]
        v = last_row.get("val_hit@2")
        if isinstance(v, (int, float)):
            last_hit2 = v

    eta = compute_eta(item, code, proc, conn)

    cfg = item.get("config") or {}
    tr = cfg.get("train") or {}
    return {
        "name": name,
        "model": cfg.get("model") or "—",
        "split": cfg.get("split") or None,
        "fold": cfg.get("fold"),
        "seed": tr.get("seed"),
        "status": code,
        "status_label": label,
        "note": phase_note[:300],
        "progress": progress,
        "loss": cur_loss,
        "val_hit2": last_hit2,
        "eta": eta,
        "heartbeat_age_s": item.get("status_age_s"),
        "has_metrics": item.get("has_metrics"),
        "pid": proc.get("pid") if proc else (st or {}).get("pid"),
    }


def _fake_csv(last_line: str) -> str:
    return ("epoch,lr,train_loss,val_hit@2,val_mae,seconds\n"
            + last_line + "\n")


def _rows_for(item: dict, conn):
    """完整读取日志行（表格里没有心跳时用）。"""
    header, rows = fetch_log(conn, item["name"])
    return header, rows


# 最近一次探测的结果缓存：任务详情在 5 秒内直接复用，不必重新探测一遍
_probe_cache: dict = {"conn": None, "at": 0.0, "data": None}


def _probe(conn) -> dict:
    from . import probe as probe_mod
    data = probe_mod.run_probe(conn)
    _probe_cache.update(conn=conn, at=time.time(), data=data)
    return data


def _probe_recent(conn, max_age_s: float = 5.0) -> dict:
    cached = _probe_cache
    if cached["data"] is not None and cached["conn"] is conn \
            and time.time() - cached["at"] <= max_age_s:
        return cached["data"]
    return _probe(conn)


def get_overview_and_tasks(conn) -> dict:
    """一次返回概览 + 任务列表。先自动重连再探测。"""
    conn.ensure()
    data = _probe(conn)
    procs = data.get("procs") or []
    runs = (data.get("runs") or {}).get("list") or []
    tasks = []
    for item in runs:
        try:
            tasks.append(build_task_row(item, procs, data.get("server_time", time.time()),
                                        conn))
        except Exception as e:
            tasks.append({"name": item.get("name"), "status": "unknown",
                          "status_label": "读取失败", "note": f"{e.__class__.__name__}: {e}"})
    # 稳定两级排序：先按名称倒序（新日期在前），再按状态优先级稳定排序
    tasks.sort(key=lambda t: t.get("name") or "", reverse=True)
    order = {"running": 0, "running_val": 0, "running_test": 0, "recheck": 1,
             "running_fallback": 2, "error": 3, "interrupted": 4, "pending": 5,
             "done": 6, "unknown": 7}
    tasks.sort(key=lambda t: order.get(t.get("status"), 9))
    return {
        "server_time": data.get("server_time"),
        "mode": "ssh",
        "gpus": data.get("gpus") or [],
        "disk": data.get("disk"),
        "cpu": data.get("cpu"),
        "mem": data.get("mem"),
        "procs": procs,
        "runs_truncated": bool((data.get("runs") or {}).get("truncated")),
        "tasks": tasks,
    }


def task_detail(conn, name: str) -> dict:
    """单个任务的详情：配置、曲线、测试指标、ETA 明细、文件清单。"""
    rd = f"{config.runs_dir(conn.cfg.get('project_root'))}/{name}"
    conn.ensure()
    data = _probe_recent(conn)
    item = next((r for r in (data.get("runs") or {}).get("list", []) if r["name"] == name), None)
    if item is None:
        raise FileNotFoundError(name)
    procs = data.get("procs") or []
    header, rows = fetch_log(conn, name)
    try:
        metrics = json.loads(conn.read_file(f"{rd}/eval/metrics.json", max_bytes=2 * 1024 * 1024)
                             .decode("utf-8", "replace"))
    except Exception:
        metrics = None
    files = [{"path": p, "size": s, "mtime": m}
             for p, s, m, is_dir in conn.walk(rd) if not is_dir]

    row = build_task_row(item, procs, time.time(), conn)
    cfg = item.get("config") or {}
    tr = cfg.get("train") or {}
    return {
        "name": name,
        "row": row,
        "config": {"model": cfg.get("model"), "split": cfg.get("split"), "fold": cfg.get("fold"),
                   "seed": tr.get("seed"), "epochs": tr.get("epochs"),
                   "params_m": _params_m(metrics)},
        "log_header": header,
        "log_rows": rows,
        "metrics": metrics,
        "files": sorted(files, key=lambda f: f["path"])[:500],
        "files_total": len(files),
        "status_json": _norm_status(item.get("status")),
        "status_age_s": item.get("status_age_s"),
    }


def _params_m(metrics: dict | None) -> float | None:
    if isinstance(metrics, dict):
        m = metrics.get("model") or {}
        v = m.get("params_m")
        if isinstance(v, (int, float)):
            return v
    return None

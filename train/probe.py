"""远程探测：一段纯标准库 Python 脚本，经 SSH stdin 送进服务器执行，一次取回
GPU、磁盘、CPU、内存、训练进程和全部 run 的状态。不在服务器上写任何文件。

脚本通过 `<python> - <runs_dir>` 执行，sys.argv[1] 是 runs 目录。
输出一段 JSON 到 stdout。任何一块失败都不影响其他块。
"""

from __future__ import annotations

import json

from . import ssh as ssh_mod
from . import config

# 注意：这是发给服务器的脚本字符串，只用标准库，Python 3.8+ 可运行。
PROBE_SCRIPT = r'''
import json, os, re, sys, time

RUNS_DIR = sys.argv[1]
now = time.time()
out = {"server_time": now}

def safe(name, fn):
    try:
        out[name] = fn()
    except Exception as e:
        out[name] = {"error": "%s: %s" % (e.__class__.__name__, str(e)[:200])}

def gpus():
    res = []
    try:
        import subprocess
        p = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, timeout=10)
        if p.returncode != 0:
            return []
        for line in p.stdout.decode("utf-8", "replace").strip().splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) >= 5:
                def num(x):
                    try:
                        return float(x)
                    except ValueError:
                        return None
                res.append({"name": parts[0], "mem_used_mb": num(parts[1]),
                            "mem_total_mb": num(parts[2]), "util": num(parts[3]),
                            "temp": num(parts[4])})
    except Exception:
        return []
    return res
safe("gpus", gpus)

def disk():
    # 数据盘（项目所在盘）；取不到就退回根分区
    for target in ("/root/autodl-tmp", "/"):
        try:
            st = os.statvfs(target)
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            if total:
                return {"path": target, "total_gb": round(total / 2**30, 1),
                        "free_gb": round(free / 2**30, 1),
                        "used_gb": round((total - free) / 2**30, 1)}
        except Exception:
            continue
    return None
safe("disk", disk)

def cpu():
    info = {"cores": os.cpu_count()}
    try:
        info["load"] = [round(x, 2) for x in os.getloadavg()]
    except Exception:
        info["load"] = None
    return info
safe("cpu", cpu)

def mem():
    data = {}
    with open("/proc/meminfo", encoding="ascii") as f:
        for line in f:
            key, _, rest = line.partition(":")
            data[key.strip()] = int(rest.strip().split()[0])  # kB
    total = data.get("MemTotal", 0)
    avail = data.get("MemAvailable", 0)
    if total:
        return {"total_gb": round(total / 2**20, 1), "used_gb": round((total - avail) / 2**20, 1)}
    return None
safe("mem", mem)

def procs():
    # 命令行含 scripts. 的 python 进程（训练、评测、批处理）。
    # 已运行秒数取 /proc/<pid>/stat 的 starttime（第 22 字段，clock ticks），
    # 配合 /proc/uptime 换算；目录 mtime 只是兜底，并不等于启动时间。
    res = []
    try:
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
    except Exception:
        uptime = None
    try:
        clk = os.sysconf("SC_CLK_TCK")
    except Exception:
        clk = 100
    for pid_dir in os.listdir("/proc"):
        if not pid_dir.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid_dir, "rb") as f:
                raw = f.read()
            cmdline = raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
            if "python" not in cmdline or "scripts." not in cmdline:
                continue
            elapsed = None
            try:
                with open("/proc/%s/stat" % pid_dir) as f:
                    text = f.read()
                # comm 可能带空格：右括号之后重新数，rest[19] 是 starttime
                starttime = float(text[text.rindex(")") + 1:].split()[19])
                if uptime is not None:
                    elapsed = max(0.0, uptime - starttime / clk)
            except Exception:
                pass
            if elapsed is None:
                elapsed = max(0.0, now - os.stat("/proc/%s" % pid_dir).st_mtime)
            res.append({"pid": int(pid_dir), "cmd": cmdline[:500],
                        "elapsed_s": round(elapsed, 1)})
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
            continue
    res.sort(key=lambda p: p["pid"])
    return res
safe("procs", procs)

CONFIG_KEYS = {"run", "split", "fold", "date", "selection_rule"}

def parse_config(path):
    # config.resolved.yaml 是 safe_dump 输出（两层缩进），按行提取需要的键，
    # 避免在服务器上依赖 pyyaml。
    result = {"model": None, "train": {}}
    section = None
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                indent = len(line) - len(line.lstrip())
                stripped = line.strip()
                key, _, rest = stripped.partition(":")
                value = rest.strip().strip("'\"")
                if value == "null":
                    value = None
                if indent == 0:
                    section = None
                    if key == "model":
                        if value:               # 顶层写法：model: my_model
                            result["model"] = value
                        else:                   # 嵌套写法：model:\n  name: ...
                            section = "model"
                    elif key == "train":
                        section = "train"
                    elif key in CONFIG_KEYS:
                        result[key] = value
                        if key == "fold":
                            try:
                                result["fold"] = int(rest)
                            except Exception:
                                result["fold"] = None
                elif indent > 0 and section == "model" and stripped.startswith("name:"):
                    result["model"] = value
                elif indent > 0 and section == "train":
                    if key.strip() in ("epochs", "seed"):
                        try:
                            result["train"][key.strip()] = int(rest.strip())
                        except Exception:
                            pass
    except Exception:
        pass
    return result

def runs():
    res = []
    try:
        names = sorted(os.listdir(RUNS_DIR))
    except FileNotFoundError:
        return {"error": "runs 目录不存在：%s" % RUNS_DIR}
    except Exception as e:
        return {"error": str(e)[:200]}
    for name in names:
        if name.startswith(".") or name.startswith("_"):
            continue
        if len(res) >= 300:
            break
        d = os.path.join(RUNS_DIR, name)
        if not os.path.isdir(d):
            continue
        item = {"name": name,
                "has_metrics": os.path.isfile(os.path.join(d, "eval", "metrics.json")),
                "has_last": os.path.isfile(os.path.join(d, "last.pt")),
                "status": None, "status_age_s": None,
                "config": None, "log_size": 0, "log_mtime": 0, "log_last_line": None}
        st_path = os.path.join(d, "status.json")
        try:
            with open(st_path, encoding="utf-8") as f:
                status = json.loads(f.read())
            item["status"] = status
            item["status_age_s"] = round(max(0, now - float(status.get("updated", 0))), 1)
        except Exception:
            pass
        cfg_path = os.path.join(d, "config.resolved.yaml")
        if os.path.isfile(cfg_path):
            item["config"] = parse_config(cfg_path)
        log_path = os.path.join(d, "train_log.csv")
        try:
            st = os.stat(log_path)
            item["log_size"] = st.st_size
            item["log_mtime"] = st.st_mtime
            with open(log_path, "rb") as f:
                if st.st_size > 4096:
                    f.seek(-1024, 2)
                tail = f.read().decode("utf-8", "replace")
            lines = [x for x in tail.strip().splitlines() if x.strip()]
            if lines:
                item["log_last_line"] = lines[-1][:500]
        except Exception:
            pass
        res.append(item)
    return {"list": res, "truncated": len(res) >= 300}
safe("runs", runs)

sys.stdout.write("@@BEGIN@@" + json.dumps(out, ensure_ascii=False) + "@@END@@")
'''


def run_probe(conn: ssh_mod.SSHConn) -> dict:
    """在一条已连接的 SSHConn 上跑探测，返回解析后的 dict。"""
    if not conn.interpreter:
        conn.detect_interpreter()
    runs_dir = config.runs_dir(conn.cfg.get("project_root"))
    text = conn.run_probe(PROBE_SCRIPT, [runs_dir])
    m = _extract(text)
    if m is None:
        raise ssh_mod.SSHError("探测输出不完整（服务器返回了意外的内容）")
    data = json.loads(m)
    data.setdefault("gpus", [])
    data.setdefault("runs", {})
    data.setdefault("procs", [])
    return data


def _extract(text: str) -> str | None:
    start = text.find("@@BEGIN@@")
    end = text.rfind("@@END@@")
    if start < 0 or end <= start:
        return None
    return text[start + len("@@BEGIN@@"):end]

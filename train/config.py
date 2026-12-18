"""训练工作台的本地状态与项目档案。

本地状态与 Sentinel 的 .local/ 一样放在 `.local/train/` 下（含实例信息，禁止进 git）。

云端与本地路径不写死在代码里：启动时读 `<数据目录>/train/profile.json`（项目档案），
换训练项目只改档案，不改代码。字段缺失落到内置中性默认；档案文件不存在时全用默认。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # autodl-sentinel/
LOCAL_DIR = Path(os.environ.get("AUTODLGRAB_DATA", ROOT / ".local")) / "train"
KNOWN_HOSTS_FILE = LOCAL_DIR / "known_hosts.json"
EVENTS_FILE = LOCAL_DIR / "events.log"
PROFILE_FILE = LOCAL_DIR / "profile.json"

_lock = threading.Lock()


# ---------- 项目档案（profile） ----------

# 内置中性默认：没写档案时按这个来（AutoDL 数据盘根 + 仓库内 runs/）。
# cloud_venv_python 空 = 只用登录 shell 的 python3；local_splits_dir 空 = 不估算测试耗时。
_DEFAULTS = {
    "name": "default",
    "project_root": "/root/autodl-tmp",
    "runs_subdir": "runs",
    "local_runs_dir": "runs",              # 相对仓库根
    "cloud_venv_python": "",
    "local_splits_dir": "",
}
_STR_FIELDS = tuple(_DEFAULTS)

_PROFILE: dict = dict(_DEFAULTS)


def _merge(raw) -> dict:
    """合并默认值、校验类型、归一路径。字段类型不对就回默认并记事件日志。"""
    if not isinstance(raw, dict):
        return _merge({})
    out = dict(_DEFAULTS)
    for key in _STR_FIELDS:
        value = raw.get(key)
        if value is None or not isinstance(value, str):
            if value is not None:
                log_event(f"项目档案字段 {key} 不是字符串，已用默认值")
            continue
        value = value.strip()
        if value:
            out[key] = value
    # 本地路径支持 ~ 与相对仓库根；空字符串保持为空（= 未配置）
    for key in ("local_runs_dir", "local_splits_dir"):
        if not out[key]:
            continue
        path = Path(out[key]).expanduser()
        if not path.is_absolute():
            path = ROOT / path
        out[key] = str(path.resolve())
    # 云端 venv 是相对路径时，按云端项目根解析
    venv = out["cloud_venv_python"]
    if venv and not venv.startswith("/"):
        out["cloud_venv_python"] = out["project_root"].rstrip("/") + "/" + venv
    return out


def load_profile() -> dict:
    """读项目档案。文件不存在用内置默认；JSON 解析失败直接抛错（服务不启动）。"""
    global _PROFILE
    try:
        text = PROFILE_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        _PROFILE = _merge({})
        return dict(_PROFILE)
    _PROFILE = _merge(json.loads(text))
    return dict(_PROFILE)


def use_profile(overrides: dict | None = None) -> dict:
    """整体替换生效档案（测试入口）。None / 空字典 = 恢复内置默认。"""
    global _PROFILE
    _PROFILE = _merge(overrides)
    return dict(_PROFILE)


def profile_info() -> dict:
    """给页面展示用的档案摘要。"""
    return {
        "name": _PROFILE["name"],
        "project_root": _PROFILE["project_root"],
        "cloud_runs_dir": runs_dir(),
        "local_runs_dir": str(local_runs_dir()),
    }


def project_root(root: str | None = None) -> str:
    """云端项目根：显式传入的实例值优先，其次档案。"""
    return root or _PROFILE["project_root"]


def runs_subdir() -> str:
    return _PROFILE["runs_subdir"]


def runs_dir(root: str | None = None) -> str:
    """云端 runs 目录：<项目根>/<runs 子目录>。"""
    return f"{project_root(root).rstrip('/')}/{runs_subdir()}"


def local_runs_dir() -> Path:
    """本地回传目录。"""
    return Path(_PROFILE["local_runs_dir"])


def splits_dir() -> Path | None:
    """本地划分文件目录（估算测试耗时用）；未配置返回 None。"""
    value = _PROFILE["local_splits_dir"]
    return Path(value) if value else None


def venv_python() -> str | None:
    """云端项目虚拟环境里的 python；未配置返回 None。"""
    return _PROFILE["cloud_venv_python"] or None


# ---------- 主机指纹 ----------

def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception:
        return default


def _save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    last_err: Exception | None = None
    for i in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as e:
            last_err = e
            time.sleep(0.3 * (i + 1))
    try:
        tmp.unlink()
    except OSError:
        pass
    if last_err:
        raise last_err


def load_known_hosts() -> dict:
    return _load_json(KNOWN_HOSTS_FILE, {})


def save_known_hosts(data: dict) -> None:
    _save_json(KNOWN_HOSTS_FILE, data)


def forget_known_host(host: str, port=22) -> None:
    """删除一条主机指纹。实例重开后指纹变化，用户确认后调用。"""
    known = load_known_hosts()
    known.pop(f"{host}:{port or 22}", None)
    save_known_hosts(known)


# ---------- 事件日志 ----------

def log_event(message: str) -> None:
    try:
        LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        with EVENTS_FILE.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {message}\n")
    except OSError:
        pass


# 导入时读一次档案；改档案后重启生效。
with _lock:
    load_profile()

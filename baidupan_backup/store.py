# coding: utf-8
"""配置与同步清单的读写（带文件锁，跨面板请求 / cron 进程安全）。"""
import os
import json
import time

try:
    import fcntl  # Linux
    _HAS_FCNTL = True
except ImportError:
    _HAS_FCNTL = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
LOG_DIR = os.path.join(BASE_DIR, 'logs')
CONFIG_FILE = os.path.join(DATA_DIR, 'config.json')
MANIFEST_FILE = os.path.join(DATA_DIR, 'manifest.json')
LOCK_FILE = os.path.join(DATA_DIR, 'sync.lock')

DEFAULT_CONFIG = {
    "app_key": "",            # 百度开放平台应用 AppKey
    "secret_key": "",         # SecretKey
    "access_token": "",
    "refresh_token": "",
    "token_expire": 0,        # access_token 过期的时间戳（秒）
    "user_name": "",          # 授权后的网盘用户名
    # -- 多目录任务：每组 {id,name,local_dir,remote_dir,enable,archive,keep_days} --
    "tasks": [],
    "interval": 30,           # 定时同步间隔（分钟）
    "cron_enable": False,     # 是否启用定时任务
    "exclude": ["*.tmp", "*.swp", ".git/*", "*/.DS_Store"],  # 排除规则（fnmatch）
    # -- 失败重试 --
    "retry_times": 3,         # 单文件上传失败重试次数
    "retry_backoff": 2,       # 重试退避基数（秒），第 n 次等待 backoff*n
    "run_retries": 1,         # 整体同步结束后若仍有失败，追加重跑的次数
    # 单文件上限（字节），超过则不上传、计入 failed 并告警；<=0 表示不限制
    "max_file_size": 4 * 1024 * 1024 * 1024,
    "last_sync": 0,           # 上次同步完成时间戳
    "last_result": "",        # 上次同步结果摘要
    # -- 通知设置 --
    "notify_enable": False,   # 是否开启同步完成通知
    "notify_on": "change",    # always=每次 / change=有变更或失败 / fail=仅失败
    "wecom_webhook": "",      # 企业微信群机器人 Webhook 地址
    "smtp_enable": False,     # 是否启用邮件通知
    "smtp_host": "",          # SMTP 服务器，如 smtp.qq.com
    "smtp_port": 465,
    "smtp_ssl": True,         # True=SSL(465) / False=STARTTLS(587)
    "smtp_user": "",          # 发件邮箱账号
    "smtp_pass": "",          # 邮箱授权码/密码
    "smtp_to": "",            # 收件人（多个用逗号分隔），留空则发给自己
}


def _ensure_dirs():
    for d in (DATA_DIR, LOG_DIR):
        if not os.path.exists(d):
            os.makedirs(d, 0o755)


def _read_json(path, default):
    if not os.path.exists(path):
        return dict(default) if isinstance(default, dict) else default
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data
    except Exception:
        return dict(default) if isinstance(default, dict) else default


def _write_json(path, data):
    _ensure_dirs()
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _next_task_id(tasks):
    n = 1
    existing = {t.get("id") for t in tasks}
    while ("t%d" % n) in existing:
        n += 1
    return "t%d" % n


def new_task(local_dir="", remote_dir="/apps/宝塔备份", name="", enable=True,
             archive=False, archive_cycle="day", keep_days=7, tasks=None):
    return {
        "id": _next_task_id(tasks or []),
        "name": name or (local_dir.rstrip("/").split("/")[-1] if local_dir else "备份任务"),
        "local_dir": local_dir,
        "remote_dir": remote_dir,
        "enable": enable,
        "archive": archive,            # True=归档(快照模式)
        "archive_cycle": archive_cycle,  # day=按天 / month=按月
        "keep_days": keep_days,        # 保留最近 N 份归档，0=不清理
    }


def load_config():
    """读取配置，缺失字段用默认值补齐，并迁移旧版单目录结构。"""
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(_read_json(CONFIG_FILE, {}))
    # 兼容旧版：把单目录 local_dir/remote_dir 迁移成一条任务
    if not cfg.get("tasks") and cfg.get("local_dir"):
        cfg["tasks"] = [new_task(
            local_dir=cfg.get("local_dir", ""),
            remote_dir=cfg.get("remote_dir", "/apps/宝塔备份"))]
    cfg.pop("local_dir", None)
    cfg.pop("remote_dir", None)
    return cfg


def save_config(cfg):
    _write_json(CONFIG_FILE, cfg)


def update_config(**kwargs):
    cfg = load_config()
    cfg.update(kwargs)
    save_config(cfg)
    return cfg


MANIFEST_VERSION = 2


def load_manifest():
    """同步清单 v2：按【网盘绝对路径】索引，天然支持多任务与日期归档。

    结构：{"_v":2, "files": {remote_path: {"size":int, "mtime":float, "ts":float}}}
    旧版(v1，按相对路径索引)不兼容，检测到则重置（重跑时靠秒传，代价很低）。
    """
    data = _read_json(MANIFEST_FILE, {})
    if data.get("_v") != MANIFEST_VERSION:
        return {"_v": MANIFEST_VERSION, "files": {}}
    return data


def save_manifest(manifest):
    if "_v" not in manifest:
        manifest = {"_v": MANIFEST_VERSION, "files": manifest}
    _write_json(MANIFEST_FILE, manifest)


class SyncLock:
    """防止多个同步进程并发运行（cron 与手动触发重叠）。"""

    def __init__(self, timeout=0):
        self.timeout = timeout
        self._fh = None

    def acquire(self):
        _ensure_dirs()
        self._fh = open(LOCK_FILE, 'w')
        if not _HAS_FCNTL:
            return True
        deadline = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except (IOError, OSError):
                if time.time() >= deadline:
                    return False
                time.sleep(1)

    def release(self):
        if self._fh:
            try:
                if _HAS_FCNTL:
                    fcntl.flock(self._fh, fcntl.LOCK_UN)
            except Exception:
                pass
            self._fh.close()
            self._fh = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *args):
        self.release()

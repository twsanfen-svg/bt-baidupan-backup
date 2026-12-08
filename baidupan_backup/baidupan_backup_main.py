# coding: utf-8
"""宝塔面板插件后端主模块。

面板通过 /plugin?action=a&name=baidupan_backup&s=<方法名> 调用本类的公开方法，
每个方法签名为 (self, get)，get 为请求参数对象（可用 get.xxx 访问）。
返回值会被面板 JSON 序列化后回传前端。
"""
import os
import sys
import json
import time
import subprocess

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import store
import baidu_api
import restore_pull

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
CRON_FILE = "/etc/cron.d/baidupan_backup"


def _g(get, key, default=None):
    """从面板 get 对象里安全取值。"""
    try:
        if hasattr(get, key):
            v = getattr(get, key)
            return v if v is not None else default
    except Exception:
        pass
    try:
        return get[key]
    except Exception:
        return default


def _ok(data=None, msg="操作成功"):
    r = {"status": True, "msg": msg}
    if data is not None:
        r["data"] = data
    return r


def _err(msg):
    return {"status": False, "msg": msg}


def _bt_python():
    for p in ("/www/server/panel/pyenv/bin/python3",
              "/www/server/panel/pyenv/bin/python"):
        if os.path.exists(p):
            return p
    return sys.executable


class baidupan_backup_main:

    # ------------------------------------------------------------------
    # 配置读写
    # ------------------------------------------------------------------
    def get_config(self, get):
        """返回当前配置（access_token / secret_key 做脱敏）。"""
        cfg = store.load_config()
        safe = dict(cfg)
        safe["secret_key"] = "******" if cfg.get("secret_key") else ""
        safe["smtp_pass"] = "******" if cfg.get("smtp_pass") else ""
        safe["access_token"] = bool(cfg.get("access_token"))
        safe["refresh_token"] = bool(cfg.get("refresh_token"))
        return _ok(safe)

    def save_config(self, get):
        """保存基础配置。secret_key 为 ****** 时保持原值不变。"""
        cfg = store.load_config()
        app_key = _g(get, "app_key")
        secret_key = _g(get, "secret_key")
        interval = _g(get, "interval")
        exclude = _g(get, "exclude")

        if app_key is not None:
            cfg["app_key"] = app_key.strip()
        if secret_key is not None and secret_key != "******":
            cfg["secret_key"] = secret_key.strip()
        for k in ("retry_times", "retry_backoff", "run_retries"):
            v = _g(get, k)
            if v is not None:
                try:
                    cfg[k] = max(0, int(v))
                except (ValueError, TypeError):
                    pass
        if interval is not None:
            try:
                iv = int(interval)
                cfg["interval"] = max(5, iv)
            except (ValueError, TypeError):
                return _err("同步间隔必须是数字（分钟）")
        if exclude is not None:
            if isinstance(exclude, str):
                exclude = [x.strip() for x in exclude.replace("\r", "").split("\n") if x.strip()]
            cfg["exclude"] = exclude

        # -- 通知设置 --
        notify_enable = _g(get, "notify_enable")
        if notify_enable is not None:
            cfg["notify_enable"] = str(notify_enable) in ("1", "true", "True", "on")
        notify_on = _g(get, "notify_on")
        if notify_on in ("always", "change", "fail"):
            cfg["notify_on"] = notify_on
        wecom = _g(get, "wecom_webhook")
        if wecom is not None:
            cfg["wecom_webhook"] = wecom.strip()
        smtp_enable = _g(get, "smtp_enable")
        if smtp_enable is not None:
            cfg["smtp_enable"] = str(smtp_enable) in ("1", "true", "True", "on")
        for k in ("smtp_host", "smtp_user", "smtp_to"):
            v = _g(get, k)
            if v is not None:
                cfg[k] = v.strip()
        smtp_pass = _g(get, "smtp_pass")
        if smtp_pass is not None and smtp_pass != "******":
            cfg["smtp_pass"] = smtp_pass.strip()
        smtp_port = _g(get, "smtp_port")
        if smtp_port is not None:
            try:
                cfg["smtp_port"] = int(smtp_port)
            except (ValueError, TypeError):
                pass
        smtp_ssl = _g(get, "smtp_ssl")
        if smtp_ssl is not None:
            cfg["smtp_ssl"] = str(smtp_ssl) in ("1", "true", "True", "on")

        store.save_config(cfg)
        # 若定时任务已开启，重新写入以应用新间隔
        if cfg.get("cron_enable"):
            self._write_cron(cfg.get("interval", 30))
        return _ok(msg="配置已保存")

    def save_tasks(self, get):
        """保存整份备份任务列表（前端传 JSON 字符串）。"""
        raw = _g(get, "tasks")
        if raw is None:
            return _err("缺少任务数据")
        try:
            tasks = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return _err("任务数据格式错误")
        if not isinstance(tasks, list):
            return _err("任务数据必须是列表")

        cleaned = []
        used_ids = set()
        for i, t in enumerate(tasks):
            local_dir = (t.get("local_dir") or "").strip().rstrip("/")
            if not local_dir:
                continue
            if not os.path.isdir(local_dir):
                return _err("第%d个任务的本地目录不存在：%s" % (i + 1, local_dir))
            remote_dir = (t.get("remote_dir") or "/apps/宝塔备份").strip().rstrip("/")
            tid = t.get("id") or store.new_task(tasks=cleaned)["id"]
            while tid in used_ids:
                tid = store.new_task(tasks=cleaned + [{"id": tid}])["id"]
            used_ids.add(tid)
            try:
                keep_days = max(0, int(t.get("keep_days", 7)))
            except (ValueError, TypeError):
                keep_days = 7
            cycle = t.get("archive_cycle", "day")
            if cycle not in ("day", "month"):
                cycle = "day"
            cleaned.append({
                "id": tid,
                "name": (t.get("name") or local_dir.split("/")[-1] or "备份任务").strip(),
                "local_dir": local_dir,
                "remote_dir": remote_dir,
                "enable": bool(t.get("enable", True)),
                "archive": bool(t.get("archive", False)),
                "archive_cycle": cycle,
                "keep_days": keep_days,
            })
        store.update_config(tasks=cleaned)
        return _ok({"count": len(cleaned)}, msg="已保存 %d 个备份任务" % len(cleaned))

    # ------------------------------------------------------------------
    # OAuth 授权（设备码模式）
    # ------------------------------------------------------------------
    def get_device_code(self, get):
        """申请设备码，前端引导用户打开链接输入 user_code 授权。"""
        cfg = store.load_config()
        if not cfg.get("app_key"):
            return _err("请先填写并保存 AppKey")
        try:
            data = baidu_api.start_device_code(cfg["app_key"])
        except baidu_api.BaiduApiError as e:
            return _err("申请设备码失败：%s" % e.msg)
        except Exception as e:
            return _err("网络错误：%s" % e)
        # 暂存 device_code 供轮询
        store.update_config(_device_code=data.get("device_code"),
                            _device_expire=int(time.time()) + int(data.get("expires_in", 300)))
        return _ok({
            "user_code": data.get("user_code"),
            "verification_url": data.get("verification_url", "https://openapi.baidu.com/device"),
            "qrcode_url": data.get("qrcode_url", ""),
            "interval": data.get("interval", 5),
            "expires_in": data.get("expires_in", 300),
        })

    def check_authorize(self, get):
        """轮询设备码授权结果。成功后保存 token 并拉取用户信息。"""
        cfg = store.load_config()
        device_code = cfg.get("_device_code")
        if not device_code:
            return _err("请先获取授权码")
        if time.time() > cfg.get("_device_expire", 0):
            return _err("授权码已过期，请重新获取")
        try:
            status, data = baidu_api.poll_device_token(
                cfg["app_key"], cfg["secret_key"], device_code)
        except Exception as e:
            return _err("网络错误：%s" % e)

        if status == "pending":
            return _ok({"authorized": False}, msg="等待用户在百度页面确认授权")
        if status == "error":
            return _err(data.get("msg", "授权失败"))

        # 授权成功
        cfg["access_token"] = data["access_token"]
        cfg["refresh_token"] = data.get("refresh_token", "")
        cfg["token_expire"] = int(time.time()) + int(data.get("expires_in", 2592000))
        cfg.pop("_device_code", None)
        cfg.pop("_device_expire", None)
        store.save_config(cfg)

        # 拉取用户名
        try:
            client = self._client(cfg)
            info = client.get_user_info()
            store.update_config(user_name=info.get("baidu_name") or info.get("netdisk_name", ""))
        except Exception:
            pass
        return _ok({"authorized": True}, msg="授权成功")

    def logout(self, get):
        store.update_config(access_token="", refresh_token="", token_expire=0, user_name="")
        return _ok(msg="已解除授权")

    # ------------------------------------------------------------------
    # 状态 / 容量
    # ------------------------------------------------------------------
    def get_status(self, get):
        cfg = store.load_config()
        tasks = cfg.get("tasks", [])
        result = {
            "authorized": bool(cfg.get("access_token")),
            "user_name": cfg.get("user_name", ""),
            "task_count": len(tasks),
            "task_enabled": len([t for t in tasks if t.get("enable", True)]),
            "interval": cfg.get("interval", 30),
            "cron_enable": cfg.get("cron_enable", False),
            "last_sync": cfg.get("last_sync", 0),
            "last_result": cfg.get("last_result", ""),
            "running": os.path.exists(store.LOCK_FILE) and self._is_locked(),
            "quota": None,
        }
        if result["authorized"]:
            try:
                client = self._client(cfg)
                q = client.get_quota()
                if q.get("errno", 0) == 0 or "total" in q:
                    result["quota"] = {
                        "total": q.get("total", 0),
                        "used": q.get("used", 0),
                    }
            except Exception:
                pass
        return _ok(result)

    # ------------------------------------------------------------------
    # 触发同步 / 日志
    # ------------------------------------------------------------------
    def sync_now(self, get):
        """后台异步执行一次同步（不阻塞面板请求）。"""
        cfg = store.load_config()
        if not cfg.get("access_token"):
            return _err("尚未完成百度网盘授权")
        if not [t for t in cfg.get("tasks", []) if t.get("enable", True) and t.get("local_dir")]:
            return _err("请先添加并启用至少一个备份任务")
        if self._is_locked():
            return _err("已有同步任务正在运行")
        py = _bt_python()
        run_py = os.path.join(PLUGIN_DIR, "run.py")
        log = os.path.join(store.LOG_DIR, "cron.log")
        try:
            subprocess.Popen(
                "%s %s >> %s 2>&1" % (py, run_py, log),
                shell=True, cwd=PLUGIN_DIR,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            return _err("启动同步失败：%s" % e)
        return _ok(msg="同步任务已在后台启动")

    def list_pull_snapshots(self, get):
        try:
            return _ok({'snapshots': restore_pull.list_snapshots(store.load_config())})
        except restore_pull.PullError as error:
            return _err(str(error))
        except Exception:
            return _err('无法读取网盘快照，请检查授权和网络。')

    def start_pull_snapshot(self, get):
        try:
            restore_pull.start(store.load_config(), _g(get, 'snapshot', ''),
                               _g(get, 'selection', 'all'), _bt_python())
            return _ok(msg='已开始拉取，请等待 SHA-256 校验完成。')
        except restore_pull.PullError as error:
            return _err(str(error))
        except Exception:
            return _err('无法启动拉取，请检查本地目录和空间。')

    def get_pull_status(self, get):
        return _ok(restore_pull.status())


    def get_log(self, get):
        """返回同步日志末尾若干行。"""
        lines = int(_g(get, "lines", 200) or 200)
        path = os.path.join(store.LOG_DIR, "sync.log")
        if not os.path.exists(path):
            return _ok({"log": ""})
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.readlines()[-lines:]
            return _ok({"log": "".join(content)})
        except Exception as e:
            return _err(str(e))

    def clear_manifest(self, get):
        """清空本地同步清单，下次同步会重新比对全部文件。"""
        store.save_manifest({})
        return _ok(msg="同步清单已清空")

    def test_notify(self, get):
        """发送一条测试通知，校验企业微信/邮件配置是否可用。"""
        import notify
        import socket
        cfg = store.load_config()
        webhook = cfg.get("wecom_webhook", "").strip()
        if not webhook and not (cfg.get("smtp_enable") and cfg.get("smtp_host")):
            return _err("请先填写企业微信 Webhook 或启用并填写邮件配置")
        title = "百度网盘同步 · 测试通知"
        body = ("这是一条来自宝塔「百度网盘同步备份」插件的测试通知。\n"
                "服务器：%s\n时间：%s") % (socket.gethostname(),
                                       time.strftime("%Y-%m-%d %H:%M:%S"))
        sent, errors = notify.dispatch(cfg, title, body)
        if errors and not sent:
            return _err("发送失败：" + "；".join(errors))
        if errors:
            return _ok(msg="部分渠道成功（%d）；失败：%s" % (sent, "；".join(errors)))
        return _ok(msg="测试通知已发送（%d 个渠道），请查收" % sent)

    # ------------------------------------------------------------------
    # 定时任务
    # ------------------------------------------------------------------
    def set_cron(self, get):
        enable = str(_g(get, "enable", "1")) in ("1", "true", "True")
        cfg = store.load_config()
        if enable:
            if not cfg.get("access_token"):
                return _err("请先完成授权再开启定时同步")
            if not [t for t in cfg.get("tasks", []) if t.get("enable", True) and t.get("local_dir")]:
                return _err("请先添加并启用至少一个备份任务")
            self._write_cron(cfg.get("interval", 30))
            store.update_config(cron_enable=True)
            return _ok(msg="定时同步已开启")
        else:
            self._remove_cron()
            store.update_config(cron_enable=False)
            return _ok(msg="定时同步已关闭")

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _client(self, cfg):
        def _persist(tok):
            store.update_config(**tok)
        return baidu_api.BaiduPanClient(
            cfg["app_key"], cfg["secret_key"],
            cfg["access_token"], cfg["refresh_token"],
            cfg.get("token_expire", 0), on_token_refreshed=_persist)

    def _write_cron(self, interval):
        interval = max(5, int(interval))
        py = _bt_python()
        run_py = os.path.join(PLUGIN_DIR, "run.py")
        log = os.path.join(store.LOG_DIR, "cron.log")
        content = (
            "# 宝塔百度网盘同步备份 - 自动生成，请勿手动修改\n"
            "*/%d * * * * root %s %s >> %s 2>&1\n" % (interval, py, run_py, log)
        )
        try:
            with open(CRON_FILE, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(CRON_FILE, 0o644)
            subprocess.call("systemctl restart crond 2>/dev/null || "
                            "systemctl restart cron 2>/dev/null || "
                            "service crond restart 2>/dev/null || "
                            "service cron restart 2>/dev/null", shell=True)
        except Exception as e:
            return _err("写入定时任务失败：%s" % e)
        return True

    def _remove_cron(self):
        try:
            if os.path.exists(CRON_FILE):
                os.remove(CRON_FILE)
        except Exception:
            pass

    def _is_locked(self):
        """检测是否有同步进程持锁。"""
        if not os.path.exists(store.LOCK_FILE):
            return False
        try:
            import fcntl
            fh = open(store.LOCK_FILE, "w")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
                return False   # 能拿到锁 -> 没在运行
            except (IOError, OSError):
                fh.close()
                return True    # 拿不到 -> 正在运行
        except Exception:
            return False

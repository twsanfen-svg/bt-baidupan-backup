# coding: utf-8
"""百度网盘开放平台 API 客户端。

覆盖：设备码 OAuth 授权、access_token 自动刷新、分片上传（precreate / superfile2 /
create，含秒传）、用户信息与容量查询。

参考文档：https://pan.baidu.com/union/doc
"""
import os
import json
import time
import hashlib

import requests

# 上传分片大小：普通用户 4MB，超会员可到 32MB。取 4MB 最稳妥。
SLICE_SIZE = 4 * 1024 * 1024

OAUTH_DEVICE_CODE = "https://openapi.baidu.com/oauth/2.0/device/code"
OAUTH_TOKEN = "https://openapi.baidu.com/oauth/2.0/token"
XPAN_FILE = "https://pan.baidu.com/rest/2.0/xpan/file"
XPAN_NAS = "https://pan.baidu.com/rest/2.0/xpan/nas"
PCS_SUPERFILE = "https://d.pcs.baidu.com/rest/2.0/pcs/superfile2"
QUOTA_API = "https://pan.baidu.com/api/quota"

UA = "pan.baidu.com"  # 上传接口要求 User-Agent 含此标识
TIMEOUT = 60

FILEMANAGER_BATCH = 100   # filemanager 单次 filelist 条数上限


class BaiduApiError(Exception):
    def __init__(self, code, msg):
        self.code = code
        self.msg = msg
        super().__init__("[%s] %s" % (code, msg))


# ---------------------------------------------------------------------------
# OAuth 设备码授权
# ---------------------------------------------------------------------------
def start_device_code(app_key):
    """第一步：申请设备码。返回 user_code / verification_url / device_code 等。"""
    r = requests.get(OAUTH_DEVICE_CODE, params={
        "response_type": "device_code",
        "client_id": app_key,
        "scope": "basic,netdisk",
    }, timeout=TIMEOUT)
    data = r.json()
    if "error" in data:
        raise BaiduApiError(data.get("error"), data.get("error_description", "申请设备码失败"))
    return data


def poll_device_token(app_key, secret_key, device_code):
    """第二步：用设备码轮询换取 token。

    返回 (status, data)：
      status = 'ok'      授权成功，data 含 access_token / refresh_token / expires_in
      status = 'pending' 用户尚未授权，继续轮询
      status = 'error'   出错（含 device_code 过期），data['msg'] 为原因
    """
    r = requests.get(OAUTH_TOKEN, params={
        "grant_type": "device_token",
        "code": device_code,
        "client_id": app_key,
        "client_secret": secret_key,
    }, timeout=TIMEOUT)
    data = r.json()
    if "access_token" in data:
        return "ok", data
    err = data.get("error", "")
    if err in ("authorization_pending", "slow_down"):
        return "pending", data
    return "error", {"msg": data.get("error_description", err or "授权失败")}


def refresh_token(app_key, secret_key, refresh_token_str):
    """用 refresh_token 刷新 access_token。"""
    r = requests.get(OAUTH_TOKEN, params={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token_str,
        "client_id": app_key,
        "client_secret": secret_key,
    }, timeout=TIMEOUT)
    data = r.json()
    if "access_token" not in data:
        raise BaiduApiError(data.get("error"), data.get("error_description", "刷新 token 失败"))
    return data


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------
class BaiduPanClient:
    """封装带 access_token 的网盘操作，并在需要时自动刷新 token。

    on_token_refreshed: 回调 (new_token_data) -> None，用于把刷新后的 token 持久化。
    """

    def __init__(self, app_key, secret_key, access_token, refresh_token_str,
                 token_expire=0, on_token_refreshed=None):
        self.app_key = app_key
        self.secret_key = secret_key
        self.access_token = access_token
        self.refresh_token_str = refresh_token_str
        self.token_expire = token_expire
        self.on_token_refreshed = on_token_refreshed
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": UA})

    # -- token 维护 --------------------------------------------------------
    def ensure_token(self):
        """token 剩余有效期不足 5 分钟则刷新。"""
        if self.token_expire and time.time() < self.token_expire - 300:
            return
        if not self.refresh_token_str:
            return
        data = refresh_token(self.app_key, self.secret_key, self.refresh_token_str)
        self.access_token = data["access_token"]
        self.refresh_token_str = data.get("refresh_token", self.refresh_token_str)
        self.token_expire = int(time.time()) + int(data.get("expires_in", 2592000))
        if self.on_token_refreshed:
            self.on_token_refreshed({
                "access_token": self.access_token,
                "refresh_token": self.refresh_token_str,
                "token_expire": self.token_expire,
            })

    def _check(self, data, action):
        errno = data.get("errno", data.get("error_code", 0))
        if errno not in (0, None):
            raise BaiduApiError(errno, "%s失败：%s" % (action, data.get("errmsg", data)))
        return data

    # -- 账号信息 ----------------------------------------------------------
    def get_user_info(self):
        self.ensure_token()
        r = self.session.get(XPAN_NAS, params={
            "method": "uinfo", "access_token": self.access_token}, timeout=TIMEOUT)
        return self._check(r.json(), "获取用户信息")

    def get_quota(self):
        self.ensure_token()
        r = self.session.get(QUOTA_API, params={
            "access_token": self.access_token, "checkfree": 1, "checkexpire": 1},
            timeout=TIMEOUT)
        return r.json()

    # -- 目录列举 / 删除（用于保留策略清理旧归档）----------------------------
    def list_dir(self, remote_dir):
        """列出目录直接子项。目录不存在返回空列表。"""
        self.ensure_token()
        r = self.session.get(XPAN_FILE, params={
            "method": "list", "dir": remote_dir, "order": "name",
            "limit": 10000, "access_token": self.access_token}, timeout=TIMEOUT)
        data = r.json()
        if data.get("errno", 0) != 0:
            return []
        return data.get("list", [])

    def delete_paths(self, paths):
        """删除一批网盘路径（同步方式）。paths 为绝对路径列表。"""
        if not paths:
            return {"errno": 0}
        self.ensure_token()
        r = self.session.post(XPAN_FILE, params={
            "method": "filemanager", "opera": "delete",
            "access_token": self.access_token
        }, data={"async": 0, "filelist": json.dumps(paths)}, timeout=TIMEOUT)
        return r.json()

    # -- 服务端复制（跨路径搬运，不走本机上行带宽）---------------------------
    def copy_paths(self, items):
        """服务端复制一批文件。items: [{"path": 源绝对路径, "dest": 目标目录, "newname": 文件名}]。

        用于文件已在网盘、只是换了个路径的场景（切换归档模式 / 新的归档周期）——
        重新上传要真传字节（第三方应用秒传命中率低，不能指望 precreate 的 return_type==2）。
        按 100 条一批提交异步任务并轮询到结束；整批失败抛 BaiduApiError。
        注意：接口返回成功【不代表每个文件都复制成功】（errno=12 为部分失败），
        调用方必须自行核对目标文件是否真的存在，不能据此认定备份完成。
        """
        if not items:
            return
        self.ensure_token()
        for i in range(0, len(items), FILEMANAGER_BATCH):
            chunk = items[i:i + FILEMANAGER_BATCH]
            r = self.session.post(XPAN_FILE, params={
                "method": "filemanager", "opera": "copy",
                "access_token": self.access_token,
            }, data={
                "async": 1,
                "filelist": json.dumps(chunk, ensure_ascii=False),
            }, timeout=TIMEOUT)
            data = r.json()
            errno = data.get("errno", 0)
            if errno not in (0, 12):   # 12=部分失败，交给调用方核对
                raise BaiduApiError(errno, "服务端复制失败：%s" % data.get("errmsg", data))
            taskid = data.get("taskid")
            if taskid:
                self.wait_task(taskid)

    def wait_task(self, taskid, timeout_s=600, interval=2):
        """轮询 filemanager 异步任务直到结束（成功返回响应，失败/超时抛异常）。"""
        deadline = time.time() + timeout_s
        while True:
            self.ensure_token()
            r = self.session.get(XPAN_NAS, params={
                "method": "filemanagertaskquery", "taskid": taskid,
                "access_token": self.access_token}, timeout=TIMEOUT)
            data = r.json()
            status = data.get("status", "")
            if status == "success":
                return data
            if status == "failed" or data.get("errno", 0) not in (0, 12):
                raise BaiduApiError(data.get("errno", -1), "复制任务失败：%s" % data)
            if time.time() >= deadline:
                raise BaiduApiError(-1, "复制任务超时（taskid=%s）" % taskid)
            time.sleep(interval)

    # -- 分片上传 ----------------------------------------------------------
    @staticmethod
    def _slice_md5_list(local_path):
        """按 4MB 分片，返回 (md5列表, 文件总大小)。"""
        md5_list = []
        size = 0
        with open(local_path, 'rb') as f:
            while True:
                chunk = f.read(SLICE_SIZE)
                if not chunk:
                    break
                size += len(chunk)
                md5_list.append(hashlib.md5(chunk).hexdigest())
        if not md5_list:  # 空文件
            md5_list = [hashlib.md5(b'').hexdigest()]
        return md5_list, size

    def upload_file(self, local_path, remote_path):
        """上传单个文件到网盘 remote_path（rtype=3 覆盖同名文件）。

        返回 dict：{"skipped": bool, ...}；skipped=True 表示命中秒传，未实际传输。
        """
        self.ensure_token()
        block_list, size = self._slice_md5_list(local_path)
        block_list_json = json.dumps(block_list)

        # 1) precreate
        r = self.session.post(XPAN_FILE, params={
            "method": "precreate", "access_token": self.access_token
        }, data={
            "path": remote_path,
            "size": size,
            "isdir": 0,
            "autoinit": 1,
            "rtype": 3,
            "block_list": block_list_json,
        }, timeout=TIMEOUT)
        pre = self._check(r.json(), "预上传(precreate)")

        # return_type==2 表示秒传命中，文件已存在于网盘，无需上传分片
        if pre.get("return_type") == 2:
            return {"skipped": True, "size": size, "info": pre.get("info", {})}

        uploadid = pre["uploadid"]
        # precreate 返回需要上传的分片序号；缺省则全部上传
        need = pre.get("block_list")
        if not need:
            need = list(range(len(block_list)))

        # 2) 逐分片上传 superfile2
        with open(local_path, 'rb') as f:
            for seq in range(len(block_list)):
                f.seek(seq * SLICE_SIZE)
                chunk = f.read(SLICE_SIZE)
                if seq not in need:
                    continue
                rr = self.session.post(PCS_SUPERFILE, params={
                    "method": "upload",
                    "access_token": self.access_token,
                    "type": "tmpfile",
                    "path": remote_path,
                    "uploadid": uploadid,
                    "partseq": seq,
                }, files={"file": ("part", chunk)}, timeout=TIMEOUT)
                jr = rr.json()
                if "md5" not in jr:
                    raise BaiduApiError(jr.get("error_code", -1),
                                        "分片%d上传失败：%s" % (seq, jr))

        # 3) create 合并
        r = self.session.post(XPAN_FILE, params={
            "method": "create", "access_token": self.access_token
        }, data={
            "path": remote_path,
            "size": size,
            "isdir": 0,
            "rtype": 3,
            "uploadid": uploadid,
            "block_list": block_list_json,
        }, timeout=TIMEOUT)
        created = self._check(r.json(), "创建文件(create)")
        return {"skipped": False, "size": size, "info": created}

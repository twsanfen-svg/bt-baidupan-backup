# coding: utf-8
"""单向增量同步引擎（多任务 / 日期归档 / 失败重试）。

- 多任务：遍历 cfg['tasks']，每组「本地目录 -> 网盘目录」独立同步。
- 增量镜像（默认，archive=False）：网盘只保留一份最新镜像，靠清单只上传变更文件，永不重复上传。
- 归档模式（archive=True）：网盘路径加周期层 <remote_dir>/<YYYY-MM-DD|YYYY-MM>/<相对路径>，
  每个周期生成一份完整快照。清单按含周期的网盘路径索引，新周期的路径全是新键，但未变更的
  文件不会重传：先用【服务端 copy】从上一周期目录搬过来（见 _migrate_prev_base），不占上行
  带宽——百度第三方应用秒传不可靠，勿指望 precreate 命中。快照仍然各占一份网盘空间，
  keep_days>0 时只保留最近 N 份、清理更旧的：只删本插件记录在案（manifest['archives']）
  的周期目录，不按目录名去猜，同时删掉对应的清单记录（否则清单只涨不减）。
  仅在确需历史快照时使用，否则请用增量镜像。
- 切换归档开关同理：网盘前缀变了，也走服务端 copy 迁移，不会整棵目录树重传一遍。
- 失败重试：单文件上传按指数退避重试 retry_times 次；整体结束若仍有失败，
  再整体重跑 run_retries 次（已成功文件走清单跳过，代价极低）。
- 单文件上限：大于 cfg['max_file_size'] 的文件在 os.stat 后直接拦下，不进入上传流程，
  但【计入 failed 并记 error 日志】以触发告警——这类文件是没备份上去，不能静默跳过。

变更判定（清单 manifest.files 按网盘绝对路径索引）：
  路径首次出现 / size 或 mtime 变化 -> 上传；否则跳过。
增量模式不删除网盘多余文件；仅归档模式按保留天数清理旧快照目录。
"""
import os
import re
import time
import socket
import fnmatch
import logging
import datetime

import store
import notify
from baidu_api import BaiduPanClient, BaiduApiError

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")     # 按天归档目录名
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")          # 按月归档目录名


def _archive_label(cycle, now):
    """按归档周期返回目录名。"""
    return now.strftime("%Y-%m") if cycle == "month" else now.strftime("%Y-%m-%d")


def _parse_archive_name(name):
    """把归档目录名解析成日期用于排序，非归档名返回 None。"""
    if DAY_RE.match(name):
        try:
            return datetime.datetime.strptime(name, "%Y-%m-%d").date()
        except ValueError:
            return None
    if MONTH_RE.match(name):
        try:
            return datetime.datetime.strptime(name, "%Y-%m").date()
        except ValueError:
            return None
    return None


def _setup_logger():
    logger = logging.getLogger("baidupan_backup")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    os.makedirs(store.LOG_DIR, exist_ok=True)
    fh = logging.FileHandler(os.path.join(store.LOG_DIR, "sync.log"), encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(fh)
    return logger


def _is_excluded(rel_path, patterns):
    rel_posix = rel_path.replace(os.sep, "/")
    for pat in patterns:
        if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(os.path.basename(rel_posix), pat):
            return True
    return False


def _iter_local_files(local_dir, exclude):
    for root, dirs, files in os.walk(local_dir):
        rel_root = os.path.relpath(root, local_dir)
        dirs[:] = [d for d in dirs
                   if not _is_excluded(os.path.join(rel_root, d) if rel_root != "." else d, exclude)]
        for name in files:
            abs_path = os.path.join(root, name)
            rel_path = os.path.relpath(abs_path, local_dir).replace(os.sep, "/")
            if _is_excluded(rel_path, exclude):
                continue
            yield abs_path, rel_path


def _remote_join(*parts):
    segs = []
    for p in parts:
        p = (p or "").strip("/")
        if p:
            segs.append(p)
    return "/" + "/".join(segs)


def _upload_with_retry(client, abs_path, remote_path, times, backoff, logger):
    """单文件上传，失败按指数退避重试。返回上传结果 dict；彻底失败抛异常。"""
    last_err = None
    for attempt in range(1, max(1, times) + 1):
        try:
            return client.upload_file(abs_path, remote_path)
        except Exception as e:  # noqa
            last_err = e
            if attempt < times:
                wait = backoff * attempt
                logger.warning("上传失败(第%d次) %s：%s，%ss 后重试", attempt, remote_path, e, wait)
                time.sleep(wait)
    raise last_err


def _guess_prev_base(files, remote_root, remote_base):
    """清单里没记过上次用的前缀时（升级后首次运行），从已有归档路径推断最近的一份。

    否则升级后的第一个周期还是会整棵树重传一遍——而那些文件其实就躺在上一个归档目录里。
    """
    prefix = remote_root.rstrip("/") + "/"
    best = None
    for path in files:
        if not path.startswith(prefix):
            continue
        name = path[len(prefix):].split("/", 1)[0]
        d = _parse_archive_name(name)
        if d is None:
            continue
        cand = prefix + name
        if cand != remote_base and (best is None or d > best[0]):
            best = (d, cand)
    return best[1] if best else None


def _migrate_prev_base(client, local_dir, exclude, manifest, prev_base, remote_base, logger):
    """网盘路径前缀变化时，把上一份路径下未变更的文件用【服务端复制】搬到新路径。

    触发场景：切换归档模式（路径多/少一层周期目录）、归档进入新周期。这两种情况下
    清单按新路径全部落空，若走上传等于把整棵目录树重传一遍——而秒传不可靠，不能指望
    precreate 命中，那就是实打实的上行带宽。文件本来就在网盘上，copy 由服务端完成，零带宽。

    安全前提：只有【复制后在网盘上核对到同名同大小】的文件才写清单。核对不上的一律不写，
    留给后面的上传流程处理——宁可多传一次，也不能让清单谎报"已备份"而实际网盘上没有。
    返回成功复制的目标路径集合。
    """
    files = manifest["files"]
    plan = []   # (src, dst, size, mtime)
    for abs_path, rel_path in _iter_local_files(local_dir, exclude):
        dst = _remote_join(remote_base, rel_path)
        if dst in files:
            continue
        try:
            st = os.stat(abs_path)
        except OSError:
            continue
        src = _remote_join(prev_base, rel_path)
        rec = files.get(src)
        # 只搬"上一份路径里记录过、且本地至今未变"的文件；变过的本来就该重新上传
        if rec and rec.get("size") == st.st_size and abs(rec.get("mtime", 0) - st.st_mtime) < 1:
            plan.append((src, dst, st.st_size, st.st_mtime))
    if not plan:
        return set()

    logger.info("网盘路径前缀变化 %s -> %s，服务端复制 %d 个未变更文件（不占上行带宽）",
                prev_base, remote_base, len(plan))
    items = []
    for src, dst, _size, _mtime in plan:
        parent, _, name = dst.rpartition("/")
        items.append({"path": src, "dest": parent or "/", "newname": name, "ondup": "overwrite"})
    try:
        client.copy_paths(items)
    except Exception as e:  # noqa
        # 整批失败也继续往下核对：可能前几批已经成功，剩下的自然回退成上传
        logger.warning("服务端复制未全部完成（未成功的将回退为上传）：%s", e)

    # 逐个目标目录列举核对，只认名字与大小都对得上的
    listed = {}
    copied = set()
    for src, dst, size, mtime in plan:
        parent, _, name = dst.rpartition("/")
        parent = parent or "/"
        if parent not in listed:
            listed[parent] = {e.get("server_filename"): e.get("size")
                              for e in client.list_dir(parent) if not e.get("isdir")}
        if listed[parent].get(name) == size:
            files[dst] = {"size": size, "mtime": mtime, "ts": time.time()}
            copied.add(dst)
    if copied:
        store.save_manifest(manifest)
    if len(copied) < len(plan):
        logger.warning("服务端复制核对：成功 %d / 计划 %d，其余 %d 个回退为上传",
                       len(copied), len(plan), len(plan) - len(copied))
    else:
        logger.info("服务端复制完成 %d 个文件", len(copied))
    return copied


def _sync_task(client, task, exclude, manifest, retry_times, retry_backoff, logger, now,
               max_file_size=0):
    """同步单个任务，返回 (uploaded, skipped, failed, bytes_uploaded, copied)。

    max_file_size>0 时，超过该字节数的文件不上传，计入 failed 并记 error 日志
    （不是静默跳过：必须让人知道这个文件没有备份上去）。
    copied 为本次靠服务端复制搬过来、没走上行带宽的文件数。
    """
    local_dir = task.get("local_dir", "")
    if not local_dir or not os.path.isdir(local_dir):
        logger.error("任务[%s] 本地目录不存在：%s", task.get("name"), local_dir)
        return 0, 0, 1, 0, 0

    remote_root = _remote_join(task.get("remote_dir") or "/apps/宝塔备份")
    remote_base = remote_root
    if task.get("archive"):
        remote_base = _remote_join(remote_root, _archive_label(task.get("archive_cycle", "day"), now))

    files = manifest["files"]
    uploaded = skipped = failed = 0
    bytes_uploaded = 0
    logger.info("任务[%s] %s -> %s", task.get("name"), local_dir, remote_base)

    # 上次这个任务用的网盘前缀；变了说明切了归档模式或进了新周期，先服务端复制再上传
    task_key = task.get("id") or task.get("local_dir") or task.get("name") or ""
    bases = manifest.setdefault("bases", {})
    prev_base = bases.get(task_key) or _guess_prev_base(files, remote_root, remote_base)
    if task.get("archive"):
        # 记账：这个周期目录是本插件建的。清理旧归档时只认这份记录，不靠目录名去猜
        manifest.setdefault("archives", {})[remote_base] = time.time()
    copied_paths = set()
    if prev_base and prev_base != remote_base:
        copied_paths = _migrate_prev_base(client, local_dir, exclude, manifest,
                                          prev_base, remote_base, logger)

    for abs_path, rel_path in _iter_local_files(local_dir, exclude):
        try:
            st = os.stat(abs_path)
        except OSError:
            continue
        if max_file_size > 0 and st.st_size > max_file_size:
            failed += 1
            logger.error("超过单文件上限未备份 %s（%.1fMB > %.1fMB）", abs_path,
                         st.st_size / 1024 / 1024, max_file_size / 1024 / 1024)
            continue
        remote_path = _remote_join(remote_base, rel_path)
        rec = files.get(remote_path)
        if rec and rec.get("size") == st.st_size and abs(rec.get("mtime", 0) - st.st_mtime) < 1:
            if remote_path not in copied_paths:   # 刚服务端复制过的单独计数，不混进"跳过"
                skipped += 1
            continue
        try:
            res = _upload_with_retry(client, abs_path, remote_path,
                                     retry_times, retry_backoff, logger)
            files[remote_path] = {"size": st.st_size, "mtime": st.st_mtime, "ts": time.time()}
            uploaded += 1
            if not res.get("skipped"):
                bytes_uploaded += res.get("size", 0)
            logger.info("已上传 %s%s", remote_path, "（秒传）" if res.get("skipped") else "")
            if uploaded % 20 == 0:
                store.save_manifest(manifest)
        except Exception as e:  # noqa
            failed += 1
            logger.error("上传最终失败 %s：%s", remote_path, e)

    bases[task_key] = remote_base
    return uploaded, skipped, failed, bytes_uploaded, len(copied_paths)


def _prune_manifest(manifest, deleted_dirs, logger):
    """删掉已被清理的归档目录对应的清单记录，避免清单只涨不减。

    留着这些记录不会导致误判（源目录没了，服务端复制会失败并回退成上传），但清单会随
    归档周期无限膨胀，每次同步都要整份读写。顺带清掉指向已删目录的 bases 记录，
    让下次同步用 _guess_prev_base 找还活着的那份归档做复制源。
    """
    if not deleted_dirs:
        return 0
    prefixes = tuple(d.rstrip("/") + "/" for d in deleted_dirs)
    files = manifest["files"]
    stale = [p for p in files if p.startswith(prefixes)]
    for p in stale:
        del files[p]
    bases = manifest.get("bases") or {}
    for k, v in list(bases.items()):
        if v and (v.rstrip("/") + "/").startswith(prefixes):
            del bases[k]
    archives = manifest.get("archives") or {}
    for p in list(archives):
        if (p.rstrip("/") + "/").startswith(prefixes):
            del archives[p]
    if stale:
        store.save_manifest(manifest)
        logger.info("已清理 %d 条过期归档的清单记录", len(stale))
    return len(stale)


def _used_by_mirror(tasks, root):
    """该网盘目录是否还被非归档任务用着。

    是的话，目录下名字像日期的子目录很可能是人家备份上来的【真实数据】（按日期分的日志
    目录太常见了），不能当过期归档删——那是删用户的备份。
    """
    for t in tasks:
        if not t.get("archive") and _remote_join(t.get("remote_dir") or "/apps/宝塔备份") == root:
            return True
    return False


def _cleanup_archives(client, tasks, logger, manifest=None):
    """归档模式下只保留最近 N 份归档目录（按天/按月统一处理），并同步清理清单记录。

    按 remote_dir 去重，取该目录下各归档任务的最大 keep_days 作为保留份数。

    删哪些目录不靠目录名猜：只删 manifest['archives'] 里记录过、确实是本插件建出来的
    周期目录。仅当该网盘目录没有镜像任务在用时（即目录归归档任务独占），才把名字像日期
    的未记录目录也当作旧归档处理——这样升级前留下的历史归档仍能被清掉。
    """
    policies = {}
    for t in tasks:
        if t.get("archive") and int(t.get("keep_days", 0)) > 0:
            base = _remote_join(t.get("remote_dir") or "/apps/宝塔备份")
            policies[base] = max(policies.get(base, 0), int(t["keep_days"]))

    known = (manifest.get("archives") or {}) if manifest is not None else {}
    deleted = []
    for base, keep in policies.items():
        try:
            entries = client.list_dir(base)
        except Exception as e:  # noqa
            logger.error("列举归档目录失败 %s：%s", base, e)
            continue
        mirror_shared = _used_by_mirror(tasks, base)
        # 收集所有归档目录并按日期倒序，保留最新的 keep 份，其余删除
        archives = []
        unknown = []
        for e in entries:
            if not e.get("isdir"):
                continue
            name = e.get("server_filename", "")
            d = _parse_archive_name(name)
            if d is None:
                continue
            path = e.get("path") or _remote_join(base, name)
            if path in known or not mirror_shared:
                archives.append((d, path))
            else:
                unknown.append(path)
        if unknown:
            logger.warning("以下目录名字像归档但不在本插件的归档记录里，且 %s 还有镜像任务在用，"
                           "不予清理（确认是过期归档请手动删）：%s", base, "；".join(unknown))
        archives.sort(key=lambda x: x[0], reverse=True)
        expired = [p for _, p in archives[keep:]]
        if expired:
            try:
                res = client.delete_paths(expired) or {}
                # delete_paths 不校验 errno，这里自己判：删失败就别去动清单，
                # 否则清单记录没了而网盘文件还在，下个周期会把它们当新文件重传一遍
                if res.get("errno", 0) != 0:
                    logger.error("清理归档失败 %s：%s", base, res.get("errmsg", res))
                    continue
                deleted.extend(expired)
                logger.info("已清理 %d 份旧归档（保留最近 %d 份）：%s", len(expired), keep, base)
            except Exception as e:  # noqa
                logger.error("清理归档失败 %s：%s", base, e)

    if manifest is not None:
        _prune_manifest(manifest, deleted, logger)


def run_sync():
    """执行一次同步（含整体重试）。返回结果摘要 dict。"""
    logger = _setup_logger()
    cfg = store.load_config()

    if not (cfg.get("app_key") and cfg.get("secret_key")):
        return _fail(logger, "未配置 AppKey / SecretKey")
    if not cfg.get("access_token"):
        return _fail(logger, "尚未完成百度网盘授权")

    tasks = [t for t in cfg.get("tasks", []) if t.get("enable", True) and t.get("local_dir")]
    if not tasks:
        return _fail(logger, "没有已启用的备份任务")

    lock = store.SyncLock(timeout=0)
    if not lock.acquire():
        return _fail(logger, "已有同步任务正在运行，本次跳过", quiet=True)

    started = time.time()
    retry_times = int(cfg.get("retry_times", 3) or 1)
    retry_backoff = int(cfg.get("retry_backoff", 2) or 1)
    run_retries = int(cfg.get("run_retries", 1) or 0)
    max_file_size = int(cfg.get("max_file_size", 0) or 0)   # 单文件上限（字节），<=0 不限制
    exclude = cfg.get("exclude", [])
    now = datetime.date.today()

    total_uploaded = total_bytes = total_copied = 0
    last_skipped = last_failed = 0
    try:
        def _persist_token(tok):
            store.update_config(**tok)

        client = BaiduPanClient(
            cfg["app_key"], cfg["secret_key"],
            cfg["access_token"], cfg["refresh_token"],
            cfg.get("token_expire", 0), on_token_refreshed=_persist_token)

        manifest = store.load_manifest()
        logger.info("=== 开始同步：%d 个任务 ===", len(tasks))

        for attempt in range(1 + run_retries):
            up = sk = fa = by = cp = 0
            for task in tasks:
                u, s, f, b, c = _sync_task(client, task, exclude, manifest,
                                           retry_times, retry_backoff, logger, now,
                                           max_file_size)
                up += u; sk += s; fa += f; by += b; cp += c
            store.save_manifest(manifest)
            total_uploaded += up
            total_bytes += by
            total_copied += cp
            last_skipped, last_failed = sk, fa
            if fa == 0:
                break
            if attempt < run_retries:
                wait = retry_backoff * (attempt + 1)
                logger.warning("仍有 %d 个文件失败，%ss 后整体重跑（第%d次）", fa, wait, attempt + 1)
                time.sleep(wait)

        _cleanup_archives(client, tasks, logger, manifest)

        elapsed = round(time.time() - started, 1)
        summary = "任务%d 上传%d 服务端复制%d 跳过%d 失败%d 用时%ss 传输%.1fMB" % (
            len(tasks), total_uploaded, total_copied, last_skipped, last_failed, elapsed,
            total_bytes / 1024 / 1024)
        logger.info("=== 同步结束：%s ===", summary)
        store.update_config(last_sync=int(time.time()), last_result=summary)
        result = {
            "status": True, "tasks": len(tasks), "uploaded": total_uploaded,
            "copied": total_copied, "skipped": last_skipped, "failed": last_failed,
            "elapsed": elapsed, "summary": summary,
        }
        _notify(cfg, result)
        return result
    finally:
        lock.release()


def _notify(cfg, result):
    try:
        cfg = dict(cfg)
        cfg["_hostname"] = socket.gethostname()
        notify.notify(cfg, result)
    except Exception:  # noqa
        pass


def _fail(logger, msg, quiet=False):
    logger.error(msg)
    store.update_config(last_result="失败：" + msg)
    result = {"status": False, "msg": msg}
    if not quiet:
        _notify(store.load_config(), result)
    return result


if __name__ == "__main__":
    print(run_sync())

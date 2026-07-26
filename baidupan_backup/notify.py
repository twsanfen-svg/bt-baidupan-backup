# coding: utf-8
"""同步完成通知：企业微信群机器人 Webhook + 邮件(SMTP)。

notify_on 决定何时通知：
  always -> 每次同步都通知
  change -> 仅当本次有文件上传或失败时通知
  fail   -> 仅当本次同步失败时通知
"""
import ssl
import time
import smtplib
import logging
from email.mime.text import MIMEText
from email.header import Header
from email.utils import formataddr

import requests

logger = logging.getLogger("baidupan_backup")

TIMEOUT = 15


def _should_notify(cfg, result):
    if not cfg.get("notify_enable"):
        return False
    mode = cfg.get("notify_on", "change")
    ok = result.get("status", False)
    if mode == "fail":
        return not ok
    if mode == "change":
        return ((not ok) or result.get("uploaded", 0) > 0
                or result.get("copied", 0) > 0 or result.get("failed", 0) > 0)
    return True  # always


def _compose(cfg, result):
    ok = result.get("status", False)
    host = cfg.get("_hostname", "")
    tag = "✅ 成功" if ok else "❌ 失败"
    title = "百度网盘同步%s" % ("完成" if ok else "失败")
    if ok:
        body = (
            "结果：%s\n"
            "任务数：%s\n"
            "上传：%s  服务端复制：%s  跳过：%s  失败：%s\n"
            "用时：%ss\n"
            "时间：%s" % (
                tag, result.get("tasks", 0),
                result.get("uploaded", 0), result.get("copied", 0),
                result.get("skipped", 0),
                result.get("failed", 0), result.get("elapsed", 0),
                time.strftime("%Y-%m-%d %H:%M:%S"))
        )
    else:
        body = (
            "结果：%s\n"
            "原因：%s\n"
            "时间：%s" % (tag, result.get("msg", "未知错误"),
                        time.strftime("%Y-%m-%d %H:%M:%S"))
        )
    if host:
        body = "服务器：%s\n%s" % (host, body)
    return title, body


# ---------------------------------------------------------------------------
# 渠道实现
# ---------------------------------------------------------------------------
def send_wecom(webhook, title, body):
    """企业微信群机器人 Webhook（markdown 消息）。"""
    md = "**%s**\n%s" % (title, body.replace("\n", "\n> "))
    r = requests.post(webhook, json={
        "msgtype": "markdown",
        "markdown": {"content": md},
    }, timeout=TIMEOUT)
    data = r.json()
    if data.get("errcode", 0) != 0:
        raise RuntimeError("企业微信返回错误：%s" % data.get("errmsg", data))
    return True


def send_email(cfg, title, body):
    """SMTP 邮件。支持 SSL(465) 与 STARTTLS(587)。"""
    host = cfg.get("smtp_host", "")
    port = int(cfg.get("smtp_port", 465) or 465)
    user = cfg.get("smtp_user", "")
    pwd = cfg.get("smtp_pass", "")
    to = cfg.get("smtp_to", "") or user
    use_ssl = bool(cfg.get("smtp_ssl", True))
    if not (host and user and pwd and to):
        raise RuntimeError("邮件配置不完整")

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = formataddr((str(Header("网盘备份", "utf-8")), user))
    msg["To"] = to

    recipients = [x.strip() for x in to.replace(";", ",").split(",") if x.strip()]
    if use_ssl:
        server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(host, port, timeout=TIMEOUT)
        try:
            server.starttls(context=ssl.create_default_context())
        except Exception:
            pass
    try:
        server.login(user, pwd)
        server.sendmail(user, recipients, msg.as_string())
    finally:
        server.quit()
    return True


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def dispatch(cfg, title, body):
    """按配置向所有已启用渠道发送，返回 (成功数, 错误列表)。"""
    sent, errors = 0, []
    webhook = cfg.get("wecom_webhook", "").strip()
    if webhook:
        try:
            send_wecom(webhook, title, body)
            sent += 1
        except Exception as e:
            errors.append("企业微信：%s" % e)
    if cfg.get("smtp_enable") and cfg.get("smtp_host"):
        try:
            send_email(cfg, title, body)
            sent += 1
        except Exception as e:
            errors.append("邮件：%s" % e)
    return sent, errors


def notify(cfg, result):
    """同步结束后调用：判断是否需要通知并发送（失败只记日志，不影响同步）。"""
    try:
        if not _should_notify(cfg, result):
            return
        title, body = _compose(cfg, result)
        sent, errors = dispatch(cfg, title, body)
        if errors:
            logger.error("通知发送部分失败：%s", "；".join(errors))
        elif sent:
            logger.info("已发送同步通知（%d 个渠道）", sent)
    except Exception as e:  # noqa
        logger.error("通知模块异常：%s", e)

#!/usr/bin/env python3
"""统一推送渠道：邮件 + 飞书。

用法:
  python pipeline/notify.py --test                 # 发送测试消息到全部已启用渠道
  python pipeline/notify.py --subject "..." --file reports/xxx.md
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import smtplib
import socket
import time
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from pathlib import Path

import requests
import yaml

import render  # 多渠道自适应渲染（邮件 HTML / 企业微信 markdown），见 render.py

ROOT = Path(__file__).resolve().parent.parent
CFG_PATH = ROOT / "config" / "push.yaml"

FEISHU_MD_LIMIT = 28000  # 飞书卡片 markdown 内容长度保护阈值


def load_cfg() -> dict:
    with open(CFG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


# ---------------------------------------------------------------- 邮件
def send_email(cfg: dict, subject: str, markdown: str) -> None:
    c = cfg["email"]
    pwd = str(c["password"])
    if "待填" in pwd or any("\u4e00" <= ch <= "\u9fff" for ch in pwd):
        raise RuntimeError("config/push.yaml 的 email.password 仍是占位符——"
                           "请填入 163 客户端授权码（不是登录密码）")
    # multipart/alternative：纯文本降级 + 响应式 HTML（PC/手机都友好，见 render.py）
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header("舆情简报", "utf-8")), c["from_addr"]))
    msg["To"] = ", ".join(c["to_addrs"])
    msg["Date"] = formatdate(localtime=True)
    msg.attach(MIMEText(markdown, "plain", "utf-8"))
    msg.attach(MIMEText(render.md_to_email_html(markdown, subject), "html", "utf-8"))
    with smtplib.SMTP_SSL(c["smtp_host"], int(c["smtp_port"]), timeout=30) as s:
        s.login(c["username"], c["password"])
        s.sendmail(c["from_addr"], c["to_addrs"], msg.as_string())
    print(f"[email] sent -> {c['to_addrs']}")


# ---------------------------------------------------------------- 企业微信群机器人
def send_wecom(cfg: dict, subject: str, markdown: str) -> None:
    """企业微信群机器人 webhook 推送（markdown 子集，微信不支持表格→render 转列表）。

    机器人入口：企业微信 → 群聊 → 右上角… → 群机器人 → 添加 → 复制 Webhook 地址。
    """
    c = cfg["wecom"]
    webhook = str(c.get("webhook") or "")
    if "待填" in webhook or not webhook.startswith("https://qyapi.weixin.qq.com"):
        raise RuntimeError("config/push.yaml 的 wecom.webhook 仍是占位符——"
                           "请填企业微信群机器人 Webhook 地址（https://qyapi.weixin.qq.com/...）")
    content = render.md_to_wecom(markdown)
    payload = {"msgtype": "markdown", "markdown": {"content": content}}
    r = requests.post(webhook, json=payload, timeout=15)
    data = r.json()
    if data.get("errcode", 0) != 0:
        raise RuntimeError(f"企业微信推送失败: {data}")
    print("[wecom] sent")


# ---------------------------------------------------------------- 飞书
def _feishu_sign(secret: str, timestamp: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def send_feishu(cfg: dict, subject: str, markdown: str) -> None:
    c = cfg["feishu"]
    if len(markdown) > FEISHU_MD_LIMIT:
        markdown = markdown[:FEISHU_MD_LIMIT] + "\n\n…（内容过长已截断，完整版见邮件/本地归档）"
    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": subject}},
            "elements": [{"tag": "markdown", "content": markdown}],
        },
    }
    if c.get("secret"):
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = _feishu_sign(c["secret"], ts)
    r = requests.post(c["webhook"], json=payload, timeout=15)
    data = r.json()
    if data.get("code", data.get("StatusCode", 0)) != 0:
        raise RuntimeError(f"feishu 推送失败: {data}")
    print("[feishu] sent")


# ---------------------------------------------------------------- 汇总入口
def send_report(subject: str, markdown: str) -> None:
    cfg = load_cfg()
    errors: list[str] = []
    if cfg.get("email", {}).get("enabled"):
        try:
            send_email(cfg, subject, markdown)
        except Exception as e:  # noqa: BLE001
            errors.append(f"email: {e}")
    if cfg.get("feishu", {}).get("enabled"):
        try:
            send_feishu(cfg, subject, markdown)
        except Exception as e:  # noqa: BLE001
            errors.append(f"feishu: {e}")
    if cfg.get("wecom", {}).get("enabled"):
        try:
            send_wecom(cfg, subject, markdown)
        except Exception as e:  # noqa: BLE001
            errors.append(f"wecom: {e}")
    if errors:
        raise RuntimeError("; ".join(errors))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true", help="发送渠道测试消息")
    ap.add_argument("--subject", default="舆情简报系统测试")
    ap.add_argument("--file", help="以该文件内容为正文发送")
    args = ap.parse_args()
    if args.test:
        body = (
            "**舆情简报系统渠道测试成功** ✅\n\n"
            f"- 时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- 主机: {socket.gethostname()}\n"
            "- 后续每天 07:00 晨报 / 21:00 晚报将经此渠道送达"
        )
        send_report(args.subject, body)
    elif args.file:
        send_report(args.subject, Path(args.file).read_text(encoding="utf-8"))
    else:
        ap.error("需要 --test 或 --file")

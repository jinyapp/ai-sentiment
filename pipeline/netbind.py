"""按出口分流：把指定任务绑到手机网卡出网（2026-12-09）。

背景
----
现有 scripts\\net_egress.ps1 是「整机切路由」：批开始时把默认路由改到手机，结束再还回办公网。
批一跑 6~8 小时，其间你在电脑上做别的事（浏览器、飞书、远程）全都吃手机流量，这是痛点。

本模块不碰路由表，做法是本机起一个 HTTP 代理（127.0.0.1:7891），它的每条出站
socket 都把源地址绑到手机网卡 IP（Windows 按源地址选路，实测可行）。于是：

- 走 http://127.0.0.1:7891 的请求 → 手机流量（联通 IP）
- 其它一切（含默认路由、Chrome 直连、办公软件）→ 仍走办公有线（移动 IP）

覆盖范围：HTTP/HTTPS 的 API 层（MediaCrawler 的 httpx、city-hot 的 requests、toutiao）。
Chrome 浏览器层（CDP 登录态）不走代理，仍在办公网——要给浏览器单独走手机，只能整机切
（net_egress.ps1），或者另开一个带 --proxy-server 的独立 Chrome 实例。

用法
----
  python pipeline\\netbind.py --check                 # 看三条出口各自是谁
  python pipeline\\netbind.py --serve --port 7891     # 起代理（前台；后台用 scripts\\net_split.ps1）
  curl.exe -x http://127.0.0.1:7891 https://myip.ipip.net

配置 config/network.yaml（缺省即可用，iPhone USB 网段 172.20.10.x）：
  phone_cidrs: ["172.20.10.", "192.168.42."]   # iOS 个人热点 / Android RNDIS
  phone_ip: ""                                  # 手动指定优先
  port: 7891
"""
from __future__ import annotations

import argparse
import os
import http.client
import re
import select
import socket
import ssl
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG_PATH = ROOT / "config" / "network.yaml"

DEFAULTS = {
    "phone_cidrs": ["172.20.10.", "192.168.42."],
    "phone_ip": "",
    "port": 7891,
    "check_url": "https://myip.ipip.net",
}

_RE_IPV4 = re.compile(r"IPv4[^:：]*[:：]\s*([0-9.]+)")


def _cfg() -> dict:
    cfg = dict(DEFAULTS)
    try:
        import yaml

        raw = yaml.safe_load(CFG_PATH.read_text(encoding="utf-8")) or {}
        for k, v in raw.items():
            if k in cfg and v not in (None, ""):
                cfg[k] = v
    except Exception:
        pass
    return cfg


def local_ipv4() -> list[str]:
    """本机所有 IPv4（走 ipconfig 解析；不依赖 psutil）。"""
    try:
        out = subprocess.run(
            ["ipconfig"], capture_output=True, text=True,
            encoding="utf-8", errors="ignore", timeout=10,
        ).stdout
    except Exception:
        return []
    return [ip for ip in _RE_IPV4.findall(out) if not ip.startswith("127.")]


def phone_ip(cfg: dict | None = None) -> str | None:
    """手机网卡当前 IPv4；网卡不在/热点关了 → None。"""
    cfg = cfg or _cfg()
    forced = str(cfg.get("phone_ip") or "").strip()
    addrs = local_ipv4()
    if forced:
        return forced if forced in addrs else None
    for ip in addrs:
        if any(ip.startswith(c) for c in cfg.get("phone_cidrs") or []):
            return ip
    return None


def egress_ip(bind_ip: str | None = None, url: str | None = None, timeout: int = 8) -> str | None:
    """从指定源地址访问一次出口查询页，返回「IP / 运营商」文本。"""
    url = url or _cfg()["check_url"]
    u = urllib.parse.urlsplit(url)
    path = (u.path or "/") + (("?" + u.query) if u.query else "")
    try:
        if u.scheme == "https":
            conn = _BoundHTTPS(u.hostname, source=bind_ip, timeout=timeout,
                              context=ssl.create_default_context())
        else:
            conn = _BoundHTTP(u.hostname, source=bind_ip, timeout=timeout)
        conn.request("GET", path, headers={"User-Agent": "Mozilla/5.0"})
        body = conn.getresponse().read().decode("utf-8", "ignore")
        conn.close()
        return body.strip().replace("当前 IP：", "").replace("\n", " ")
    except Exception as exc:  # 网络不通/站点变了
        return f"失败：{exc}"


class _BoundHTTP(http.client.HTTPConnection):
    def __init__(self, host, source=None, **kw):
        self._source = source
        super().__init__(host, **kw)
        if source:
            self.source_address = (source, 0)


class _BoundHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, source=None, **kw):
        self._source = source
        super().__init__(host, **kw)
        if source:
            self.source_address = (source, 0)


# ─────────────────────────── 代理 ───────────────────────────

def _pipe(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            r, _, _ = select.select([a, b], [], [], 300)
            if not r:
                break
            for s in r:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


def _handle(client: socket.socket, bind_ip: str) -> None:
    """一条客户端连接：CONNECT 打隧道，普通 HTTP 转一次。"""
    try:
        client.settimeout(60)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = client.recv(65536)
            if not chunk:
                client.close()
                return
            buf += chunk
            if len(buf) > 1 << 20:
                client.close()
                return
        head, _, rest = buf.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        method, target, version = lines[0].decode("latin-1").split(" ", 2)

        if method.upper() == "CONNECT":
            host, _, port = target.rpartition(":")
            up = socket.create_connection((host, int(port or 443)), 20, (bind_ip, 0))
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                up.sendall(rest)
            _pipe(client, up)
            return

        # 普通 HTTP：请求行是绝对 URI，转成 path 后原样转发
        m = re.match(r"https?://([^/]+)(/.*)?$", target)
        if not m:
            client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            client.close()
            return
        hostport, path = m.group(1), (m.group(2) or "/")
        host, _, port = hostport.partition(":")
        up = socket.create_connection((host, int(port or 80)), 20, (bind_ip, 0))
        hdrs = [ln for ln in lines[1:] if not ln.lower().startswith(b"proxy-connection")]
        out = [f"{method} {path} {version}".encode()] + hdrs + [b"Connection: close"]
        up.sendall(b"\r\n".join(out) + b"\r\n\r\n" + rest)
        while True:
            data = up.recv(65536)
            if not data:
                break
            client.sendall(data)
        up.close()
        client.close()
    except Exception:
        try:
            client.close()
        except OSError:
            pass


def serve(port: int, cfg: dict | None = None) -> None:
    cfg = cfg or _cfg()
    ip = phone_ip(cfg)
    if not ip:
        print("[netbind] 手机网卡没有 IPv4（热点/数据线断了？）→ 代理不启动")
        sys.exit(2)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # 不用 SO_REUSEADDR：Windows 上它允许两个进程同时监听同一端口，会出现「双代理抢连接」
    # 导致偶发 10054（2026-12-09 自测踩到）。这里要的是「已在跑就别再起」。
    srv.bind(("127.0.0.1", port))
    srv.listen(128)
    # 自己写 pid，方便被自愈拉起（collect_social._ensure_local_proxy）后 net_split.ps1 stop 也能停掉
    try:
        (ROOT / "logs").mkdir(exist_ok=True)
        (ROOT / "logs" / "netbind.pid").write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        pass
    print(f"[netbind] 监听 127.0.0.1:{port} → 绑定源地址 {ip}（手机流量）；其余流量仍走默认路由")
    while True:
        c, _ = srv.accept()
        threading.Thread(target=_handle, args=(c, ip), daemon=True).start()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--phone-ip", default="")
    a = ap.parse_args()
    cfg = _cfg()
    if a.phone_ip:
        cfg["phone_ip"] = a.phone_ip

    if a.check:
        ip = phone_ip(cfg)
        print(f"手机网卡 IP : {ip or '（未找到）'}")
        print(f"默认出口    : {egress_ip()}")
        print(f"手机出口    : {egress_ip(ip) if ip else '—'}")
        return
    if a.serve:
        port = a.port or int(cfg["port"])
        try:
            serve(port, cfg)
        except OSError as exc:
            print(f"[netbind] 端口 {port} 已被占用（多半已有一个代理在跑）：{exc}")
            sys.exit(0)
        return
    ap.print_help()


if __name__ == "__main__":
    main()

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

2026-12-15 修僵尸代理
---------------------
原先源地址在 serve() 启动时解析一次就冻结进 _handle(c, ip)。手机网卡一旦消失
（拔线/热点关/换 IP），监听端口照旧活着、TCP 握手照旧成功，但每条连接在
socket.create_connection(..., (旧IP, 0)) 上瞬间抛 OSError → 客户端只看到
RemoteDisconnected。而守护脚本按「端口能连上」判定健康，永远不会重起它。
12-15 10:20 那个进程就是这个状态：绑定 172.20.10.8，网卡早已不在，requests=0。

现在源地址**每条连接重新解析**（2s 缓存，ipconfig 一次 30~80ms，并发连接不各跑一次）：
  - 手机网卡不在 → 明确回 502，而不是让请求静默掉到办公网出口（那会把办公网 IP 打脏）；
  - 网卡回来（哪怕 IP 变了）→ 自动继续，不需要重启进程；
  - 绑定 IP 变化会同时同步到 logs/netbind_stats.json，供守护脚本判断是否僵尸。

用法
----
  python pipeline\\netbind.py --check                 # 看三条出口各自是谁
  python pipeline\\netbind.py --serve --port 7891     # 起代理（前台；后台用 scripts\\net_split.ps1）
  python pipeline\\netbind.py --selftest              # 真打一次穿代理的请求（判「能用」而非「在监听」）
  curl.exe -x http://127.0.0.1:7891 https://myip.ipip.net

配置 config/network.yaml（缺省即可用，iPhone USB 网段 172.20.10.x）：
  phone_cidrs: ["172.20.10.", "192.168.42."]   # iOS 个人热点 / Android RNDIS
  phone_ip: ""                                  # 手动指定优先
  port: 7891
"""
from __future__ import annotations

import argparse
import json
import os
import http.client
import re
import select
import socket
import ssl
import subprocess
import sys
import threading
import time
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


# ─────────────────── 源地址动态解析（2026-12-15 修僵尸代理） ───────────────────
# 为什么不在 serve() 里算一次：手机网卡会消失也会换 IP。冻结一个已失效的源地址后，
# 监听端口照旧可连、每次转发瞬间抛 OSError，从外面看就是「代理在跑但一发请求就断」。
# 缓存 2s：ipconfig 单次 30~80ms，同一波并发连接不该各跑一次；但热点重连要能被秒级看见。
_SRC_TTL = 2.0
_SRC_LOCK = threading.Lock()
_SRC = {"ip": None, "at": 0.0}


def current_source(cfg: dict | None = None, ttl: float = _SRC_TTL) -> str | None:
    """当前该用的手机源地址；None = 手机网卡不在（调用方据此拒绝转发）。"""
    now = time.monotonic()
    with _SRC_LOCK:
        if now - _SRC["at"] < ttl:
            return _SRC["ip"]
    ip = phone_ip(cfg or _cfg())
    with _SRC_LOCK:
        changed = ip != _SRC["ip"]
        _SRC["ip"], _SRC["at"] = ip, now
    if changed and _STATS_META.get("since"):
        # 绑定 IP 变了要立刻落到 stats，守护脚本靠它区分「新起」和「僵住」
        _STATS_META["phone_ip"] = ip or ""
        print(f"[netbind] 手机源地址变更 → {ip or '（网卡已不在，转发将回 502）'}")
        _stats_flush(force=True)
    return ip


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


# ─────────────────────────── 域名统计 ───────────────────────────
# 为什么记：流量页要回答「手机流量花在哪个域名/哪个功能上」。按目标域名累计字节，
# 每 15s 落一次 logs/netbind_stats.json（不另开端口：多一个监听就多一处端口冲突，
# 控制台读文件即可；要看实时值用 --stats）。
STATS_PATH = ROOT / "logs" / "netbind_stats.json"
_STATS: dict[str, dict] = {}
_STATS_LOCK = threading.Lock()
_STATS_META = {"since": "", "port": 0, "phone_ip": ""}
_STATS_DIRTY = False


def _stat_add(host: str, nbytes: int, req: int = 0) -> None:
    global _STATS_DIRTY
    if not nbytes and not req:
        return
    with _STATS_LOCK:
        s = _STATS.setdefault(host or "-", {"mb": 0.0, "req": 0, "bytes": 0})
        s["bytes"] += nbytes
        s["req"] += req
        _STATS_DIRTY = True


def _stats_flush(force: bool = False) -> None:
    """把内存计数写成 JSON（按 MB 排序）。失败静默——埋点不能影响代理。"""
    global _STATS_DIRTY
    with _STATS_LOCK:
        if not (_STATS_DIRTY or force):
            return
        _STATS_DIRTY = False
        hosts = {h: {"mb": round(v["bytes"] / (1024 ** 2), 3), "req": v["req"]}
                 for h, v in _STATS.items()}
        total = round(sum(v["bytes"] for v in _STATS.values()) / (1024 ** 2), 3)
        reqs = sum(v["req"] for v in _STATS.values())
        data = {"updated": time.strftime("%Y-%m-%d %H:%M:%S"), **(_STATS_META),
                "total_mb": total, "requests": reqs,
                "hosts": dict(sorted(hosts.items(), key=lambda kv: -kv[1]["mb"]))}
    try:
        STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _stats_loop(stop: threading.Event) -> None:
    while not stop.wait(15):
        _stats_flush()


# ─────────────────────────── 代理 ───────────────────────────

def _pipe(a: socket.socket, b: socket.socket, host: str = "") -> None:
    try:
        while True:
            r, _, _ = select.select([a, b], [], [], 300)
            if not r:
                break
            for s in r:
                data = s.recv(65536)
                if not data:
                    return
                _stat_add(host, len(data))
                (b if s is a else a).sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


def _handle(client: socket.socket, cfg: dict | None = None) -> None:
    """一条客户端连接：CONNECT 打隧道，普通 HTTP 转一次。

    bind_ip 不再由 serve() 冻结传入，这里每次现取（2s 缓存）。取不到就回 502：
    绝不退回直连——那样请求会从办公网出口出去，把办公网 IP 打脏（12-15 的
    xhs 216 / wb blocked 就是这么来的）。
    """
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
        else:
            m = re.match(r"https?://([^/]+)(/.*)?$", target)
            if not m:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                client.close()
                return
            hostport, path = m.group(1), (m.group(2) or "/")
            host, _, port = hostport.partition(":")
            port = port or "80"
        _stat_add(host, 0, req=1)

        src = current_source(cfg)
        if not src:
            body = b"netbind: phone nic unavailable"
            client.sendall(
                b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"X-Netbind-Error: no-phone-source\r\nConnection: close\r\n\r\n" + body)
            client.close()
            return

        if method.upper() == "CONNECT":
            up = socket.create_connection((host, int(port or 443)), 20, (src, 0))
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                up.sendall(rest)
            _pipe(client, up, host)
            return

        # 普通 HTTP：请求行是绝对 URI，转成 path 后原样转发
        up = socket.create_connection((host, int(port)), 20, (src, 0))
        hdrs = [ln for ln in lines[1:] if not ln.lower().startswith(b"proxy-connection")]
        out = [f"{method} {path} {version}".encode()] + hdrs + [b"Connection: close"]
        up.sendall(b"\r\n".join(out) + b"\r\n\r\n" + rest)
        while True:
            data = up.recv(65536)
            if not data:
                break
            _stat_add(host, len(data))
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
        # 故意不在没有手机出口时硬起：起来也只能回 502，而「代理没起」时采集侧会
        # 自动退回直连（collect_social 的既有行为）。守护脚本据此判断该不该拉起。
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
    with _SRC_LOCK:  # 启动瞬间就把缓存填上，避免第一批并发连接各跑一次 ipconfig
        _SRC["ip"], _SRC["at"] = ip, time.monotonic()
    print(f"[netbind] 监听 127.0.0.1:{port} → 绑定源地址 {ip}（手机流量）；"
          f"网卡变动时每条连接自动重解析；其余流量仍走默认路由")
    # 域名统计：重启即重新计（这是一轮代理生命周期的用量，跨月额度看 traffic_meter）
    _STATS_META.update(since=time.strftime("%Y-%m-%d %H:%M:%S"), port=port, phone_ip=ip)
    _stats_flush(force=True)
    stop = threading.Event()
    threading.Thread(target=_stats_loop, args=(stop,), daemon=True).start()
    try:
        while True:
            c, _ = srv.accept()
            threading.Thread(target=_handle, args=(c, cfg), daemon=True).start()
    finally:
        stop.set()
        _stats_flush(force=True)


def selftest(port: int, url: str | None = None, timeout: int = 8) -> int:
    """穿过代理真打一次 CONNECT + TLS 握手，返回退出码。

    为什么不用「端口能连上」判健康：监听活着的僵尸代理同样能完成 TCP 握手，
    直到转发那一步才失败（12-15 的 172.20.10.8 僵尸进程就是这么骗过守护的）。
    CONNECT 拿到 200 说明代理自己的出站 socket 绑源地址成功了——这才是「可用」。

    输出特意全用 ASCII：这个函数被 egress_guard.ps1 用 `&` 捕获，PS 5.1 按控制台
    编码（GBK）解码子进程 stdout，中文会变成不可读的乱码并写进守护日志。
    """
    url = url or _cfg()["check_url"]
    u = urllib.parse.urlsplit(url)
    host = u.hostname or "myip.ipip.net"
    tls_port = u.port or (443 if u.scheme == "https" else 80)
    try:
        c = socket.create_connection(("127.0.0.1", port), timeout)
    except OSError as exc:
        # 只留 errno / winerror：系统给的 str(exc) 是本地化中文，被 PS 按 GBK 解码后
        # 会变成乱码写进守护日志（12-15 实测）
        code = getattr(exc, "winerror", None) or getattr(exc, "errno", None) or "?"
        print(f"[selftest] cannot connect 127.0.0.1:{port}: OSError {code}")
        return 1
    try:
        c.settimeout(timeout)
        if u.scheme == "https":
            c.sendall(f"CONNECT {host}:{tls_port} HTTP/1.1\r\nHost: {host}:{tls_port}\r\n\r\n".encode())
            head = b""
            while b"\r\n\r\n" not in head:
                d = c.recv(4096)
                if not d:
                    break
                head += d
            first = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
            if " 200 " not in first:
                print(f"[selftest] proxy refused to forward: {first or '(empty response)'}")
                return 3
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            t = ctx.wrap_socket(c, server_hostname=host)
            t.sendall(f"GET {u.path or '/'} HTTP/1.1\r\nHost: {host}\r\n"
                      f"User-Agent: netbind-selftest\r\nConnection: close\r\n\r\n".encode())
            body = b""
            while True:
                d = t.recv(65536)
                if not d:
                    break
                body += d
            t.close()
        else:
            c.sendall(f"GET {url} HTTP/1.1\r\nHost: {host}\r\n"
                      f"User-Agent: netbind-selftest\r\nConnection: close\r\n\r\n".encode())
            body = b""
            while True:
                d = c.recv(65536)
                if not d:
                    break
                body += d
        ok = b" 200 " in body.split(b"\r\n", 1)[0] or b"200" in body[:20]
        txt = body.decode("utf-8", "replace").strip().replace("\n", " ")
        print(f"[selftest] via proxy {host} -> {'OK' if ok else 'BAD RESPONSE'}")
        print(f"[selftest] egress: {txt[:160]}")
        return 0 if ok else 4
    except Exception as exc:
        code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
        extra = f" {code}" if code else ""
        print(f"[selftest] forwarding failed: {type(exc).__name__}{extra}")
        return 5
    finally:
        try:
            c.close()
        except OSError:
            pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--selftest", action="store_true", help="穿代理真打一次请求（判可用性）")
    ap.add_argument("--stats", action="store_true", help="打印当前代理的域名用量（读日志文件）")
    ap.add_argument("--phone-ip", default="")
    a = ap.parse_args()
    cfg = _cfg()
    if a.phone_ip:
        cfg["phone_ip"] = a.phone_ip

    if a.selftest:
        sys.exit(selftest(a.port or int(cfg["port"])))

    if a.stats:
        try:
            d = json.loads(STATS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print(f"[netbind] 还没有统计（{STATS_PATH}）；代理启动后每 15s 落一次")
            return
        print(f"自 {d.get('since')} 起，手机出口共 {d.get('total_mb')} MB / "
              f"{d.get('requests')} 个连接，按域名：")
        for h, v in (d.get("hosts") or {}).items():
            print(f"  {v.get('mb'):>8.2f} MB  {v.get('req'):>5} 次  {h}")
        return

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

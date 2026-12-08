"""从本机浏览器里取出知乎登录 Cookie。

为什么需要它：`z_c0` 是 httpOnly，`document.cookie` 读不到；而 cookie 在磁盘上是
加密的（Chrome 128+ 在 Linux 上走 portal/keyring，密钥不在库里），自己解不开。
唯一能解开它的就是浏览器自己 —— 所以这里复制一份 profile 副本，用副本起一个
headless Chrome，再通过 CDP 的 `Storage.getCookies` 把明文读出来。

安全性：
  - 只读真实 profile，从不修改；一切写入都发生在临时目录，退出即删
  - 明文只写进 `.secrets/cookie.txt`（0600），控制台只打印掩码
  - 只保留知乎域下必要的几个字段，不上报、不联网（除了一次登录态校验）
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request

import zha_core as core

# 各家浏览器：可执行文件候选 + 用户数据目录（按平台）
_BINARIES = {
    "chrome": ["google-chrome", "google-chrome-stable", "chrome",
               "/opt/google/chrome/chrome",
               "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
               r"C:\Program Files\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "chromium": ["chromium", "chromium-browser",
                 "/usr/lib/chromium/chromium", "/snap/bin/chromium",
                 "/Applications/Chromium.app/Contents/MacOS/Chromium"],
    "edge": ["microsoft-edge", "microsoft-edge-stable", "msedge",
             "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
             r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"],
    "brave": ["brave-browser", "brave",
              "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"],
}

_DIRS = {
    "chrome": ["~/.config/google-chrome",
               "~/Library/Application Support/Google/Chrome",
               "~/AppData/Local/Google/Chrome/User Data"],
    "chromium": ["~/.config/chromium", "~/snap/chromium/common/chromium",
                 "~/Library/Application Support/Chromium",
                 "~/AppData/Local/Chromium/User Data"],
    "edge": ["~/.config/microsoft-edge",
             "~/Library/Application Support/Microsoft Edge",
             "~/AppData/Local/Microsoft/Edge/User Data"],
    "brave": ["~/.config/BraveSoftware/Brave-Browser",
              "~/Library/Application Support/BraveSoftware/Brave-Browser"],
}

# 知乎域下值得带上的字段（顺序即写入顺序）
WANT = ("z_c0", "d_c0", "_xsrf", "_zap", "q_c1", "SESSIONID", "__zse_ck")


# ---------------------------------------------------------------- 定位

def _expand(p):
    return os.path.expanduser(p)


def available():
    """本机装了哪些浏览器（有可执行文件且数据目录存在）。"""
    out = []
    for name in _DIRS:
        root = next((_expand(p) for p in _DIRS[name] if os.path.isdir(_expand(p))), None)
        if root and find_exe(name):
            out.append((name, root))
    return out


def find_exe(name):
    for c in _BINARIES.get(name, []):
        if os.path.isabs(c):
            if os.path.exists(c):
                return c
        else:
            p = shutil.which(c)
            if p:
                return p
    return None


def locate(user_data_dir=None, browser=None):
    """返回 (数据目录, 浏览器名)。优先用显式指定的目录。"""
    if user_data_dir:
        root = _expand(user_data_dir)
        if not os.path.isdir(root):
            raise core.UsageError(f"浏览器数据目录不存在：{root}")
        kind = browser or next((k for k in _DIRS
                               if any(os.path.basename(_expand(p)) in root
                                      for p in _DIRS[k])), "chrome")
        if not find_exe(kind):
            kind2 = next((k for k in _DIRS if find_exe(k)), None)
            if not kind2:
                raise core.UsageError("找不到任何 Chromium 系浏览器的可执行文件")
            kind = kind2
        return root, kind

    if browser:
        dirs = [_expand(p) for p in _DIRS.get(browser, [])]
        root = next((d for d in dirs if os.path.isdir(d)), None)
        if not root:
            raise core.UsageError(
                f"没找到 {browser} 的用户数据目录（找过：{', '.join(dirs)}）\n"
                f"可以手动指定：--user-data-dir <目录>")
        if not find_exe(browser):
            raise core.UsageError(f"没找到 {browser} 的可执行文件，装好或用 --browser 换一个")
        return root, browser

    found = available()
    if not found:
        raise core.UsageError(
            "本机没检测到 Chrome / Chromium / Edge / Brave。\n"
            "可以手动指定：--user-data-dir <数据目录> --browser chrome")
    return found[0][1], found[0][0]


# ---------------------------------------------------------------- 复制 profile

def _snapshot_db(src, dst):
    """安全拷一份 SQLite（浏览器正在跑、库被占用也能拷）。

    用 backup API 而不是 cp：WAL 里的最新 cookie 才会被带上。
    """
    try:
        con = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=5)
        try:
            out = sqlite3.connect(dst)
            try:
                con.backup(out)
            finally:
                out.close()
        finally:
            con.close()
        return True
    except Exception:
        try:
            shutil.copy2(src, dst)
            for suf in ("-wal", "-shm"):
                if os.path.exists(src + suf):
                    shutil.copy2(src + suf, dst + suf)
            return True
        except Exception:
            return False


def _prepare(profile_dir, workdir):
    """把 Local State + Cookies 复制进临时 user-data-dir。"""
    prof = os.path.join(workdir, "Default")
    os.makedirs(prof, exist_ok=True)
    src_cookie = os.path.join(profile_dir, "Cookies")
    if not os.path.exists(src_cookie):
        raise core.UsageError(
            f"{profile_dir} 里没有 Cookies 文件 —— 这个配置从来没打开过浏览器？\n"
            f"如果浏览器有多用户，用 --profile \"Profile 1\" 指定另一个配置")
    if not _snapshot_db(src_cookie, os.path.join(prof, "Cookies")):
        raise core.UsageError(f"复制 cookie 库失败：{src_cookie}")

    state = os.path.join(os.path.dirname(profile_dir), "Local State")
    if os.path.exists(state):
        shutil.copy2(state, os.path.join(workdir, "Local State"))
    for name in ("Preferences", "Secure Preferences"):
        p = os.path.join(profile_dir, name)
        if os.path.exists(p):
            shutil.copy2(p, os.path.join(prof, name))
    return workdir


# ---------------------------------------------------------------- CDP

def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _WS:
    """够用就好的 WebSocket 客户端（只连本机 Chrome，纯标准库）。"""

    def __init__(self, url, timeout=30):
        rest = url.split("://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port = hostport.rsplit(":", 1)
        self.s = socket.create_connection((host, int(port)), timeout=timeout)
        self.s.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
               f"Sec-WebSocket-Version: 13\r\n\r\n")
        self.s.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.s.recv(4096)
            if not chunk:
                raise RuntimeError("握手时连接被关闭")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0] + b" ":
            raise RuntimeError("WebSocket 握手失败：" +
                               head.decode("utf-8", "replace")[:200])

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise RuntimeError("调试连接断了")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, obj):
        data = json.dumps(obj).encode()
        mask = os.urandom(4)
        n = len(data)
        head = bytearray([0x81])
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack(">H", n)
        else:
            head.append(0x80 | 127)
            head += struct.pack(">Q", n)
        head += mask
        self.s.sendall(bytes(head) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self):
        payload = b""
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            if b2 & 0x80:
                mask = self._read(4)
                payload += bytes(x ^ mask[i % 4] for i, x in enumerate(self._read(ln)))
            else:
                payload += self._read(ln)
            if opcode == 0x9:                     # ping
                self.s.sendall(b"\x8a\x80" + os.urandom(4))
                continue
            if fin:
                return json.loads(payload.decode())

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


def _devtools_url(port, proc, deadline):
    # 本机回环别走代理：有 http_proxy 环境变量时也直连
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.time() < deadline:
        if proc.poll() is not None:
            return None
        try:
            with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=1.5) as r:
                tabs = json.load(r)
            for t in tabs:
                if t.get("webSocketDebuggerUrl"):
                    return t["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(0.3)
    return None


def _launch(exe, workdir, port, headless):
    cmd = [exe, headless, "--disable-gpu", "--disable-dev-shm-usage",
           "--no-first-run", "--no-default-browser-check",
           "--disable-background-networking", "--disable-sync",
           f"--user-data-dir={workdir}", f"--remote-debugging-port={port}",
           "about:blank"]
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        cmd.insert(2, "--no-sandbox")     # 容器里以 root 跑时 Chrome 才肯启动
    # 独立进程组：Chrome 会拉一堆子进程，只 terminate 主进程会在临时目录里留垃圾
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                            start_new_session=True)


def _kill(proc):
    """连子进程一起收掉，再等它真的退出。"""
    if proc is None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except Exception:
            try:
                proc.send_signal(sig)
            except Exception:
                break
        try:
            proc.wait(timeout=6)
            break
        except Exception:
            continue


def _rmtree(path):
    """Chrome 退出前可能还在目录里重建文件，所以重试几轮。"""
    for i in range(6):
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return True
        time.sleep(0.15 * (i + 1))
    return not os.path.exists(path)


def read_cookies(user_data_dir=None, browser=None, profile="Default",
                 port=0, timeout=60):
    """起 headless 浏览器读 cookie 明文。返回 (cookies, meta)。"""
    root, kind = locate(user_data_dir, browser)
    exe = find_exe(kind)
    if not exe:
        raise core.UsageError(f"找不到 {kind} 的可执行文件")
    profile_dir = os.path.join(root, profile)
    if not os.path.isdir(profile_dir):
        raise core.UsageError(f"浏览器配置不存在：{profile_dir}（多用户可试 --profile \"Profile 1\"）")

    workdir = tempfile.mkdtemp(prefix="zha-ck-")
    proc = None
    try:
        _prepare(profile_dir, workdir)
        port = port or _free_port()
        deadline = time.time() + timeout
        ws_url, headless_used = None, None
        for flag in ("--headless=new", "--headless"):
            proc = _launch(exe, workdir, port, flag)
            ws_url = _devtools_url(port, proc, min(deadline, time.time() + timeout / 2))
            if ws_url:
                headless_used = flag
                break
            _kill(proc)
            proc = None
            if time.time() >= deadline:
                break
        if not ws_url:
            raise core.UsageError(
                f"{kind} 没能以无头模式启动（试过 --headless=new / --headless）。\n"
                f"如果你的浏览器正开着且不让复用配置，先关掉它再试一次")

        ws = _WS(ws_url)
        try:
            ws.send({"id": 1, "method": "Storage.getCookies"})
            while True:
                m = ws.recv()
                if m.get("id") == 1:
                    if m.get("error"):
                        raise core.UsageError(f"读取 cookie 失败：{m['error'].get('message')}")
                    cookies = (m.get("result") or {}).get("cookies") or []
                    break
        finally:
            ws.close()
        meta = {"browser": kind, "profile": profile, "dir": prof_dir_display(root, profile),
                "headless": headless_used, "total": len(cookies)}
        return cookies, meta
    finally:
        _kill(proc)
        _rmtree(workdir)


def prof_dir_display(root, profile):
    return os.path.join(root, profile)


# ---------------------------------------------------------------- 组装 / 校验

def build_cookie_line(cookies):
    """从 cookie 列表里挑出知乎登录态，拼成 `k=v; k=v`。"""
    zh = [c for c in cookies if (c.get("domain") or "").endswith("zhihu.com")
          and c.get("value")]
    if not any(c["name"] == "z_c0" for c in zh):
        raise core.AuthError(
            "浏览器里没有知乎登录态（没找到 z_c0）。\n"
            "先在浏览器里打开 www.zhihu.com 登录，再重跑本命令。")
    parts, used, seen = [], [], set()
    for name in WANT:
        c = next((c for c in zh if c["name"] == name), None)
        if c and name not in seen:
            seen.add(name)
            parts.append(f'{name}={c["value"]}')
            used.append(c)
    zc = next(c for c in zh if c["name"] == "z_c0")
    exp = zc.get("expires") or 0
    info = {
        "fields": [p.split("=", 1)[0] for p in parts],
        "z_c0_prefix": zc["value"][:5],
        "z_c0_len": len(zc["value"]),
        "expires": time.strftime("%Y-%m-%d", time.localtime(exp)) if exp > 0 else "会话级",
    }
    return "; ".join(parts), info


def verify(cookie_line, timeout=20):
    """拿 /api/v4/me 验一下，顺便拿到登录的是谁。"""
    req = urllib.request.Request(
        "https://www.zhihu.com/api/v4/me",
        headers={"User-Agent": core.UA, "Cookie": cookie_line,
                 "Accept": "application/json, text/plain, */*",
                 "Referer": "https://www.zhihu.com/"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception as e:
        raise core.AuthError(f"Cookie 验证失败（{type(e).__name__}: {e}）。"
                             f"浏览器里可能已经退登，重新登录后再试") from None

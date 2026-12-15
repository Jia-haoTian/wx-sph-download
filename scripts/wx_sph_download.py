# -*- coding: utf-8 -*-
"""Wx视频号下载。免登录，不读取本机已登录状态。

流程：
  1. 按 Chrome、Edge、Firefox 的顺序选择本机浏览器（也可用 --browser 指定）。
     使用独立临时配置。Chrome / Edge 由本进程连接调试端口，Firefox 用 Playwright。
     让元宝网页自己完成访客登录，本进程采用这次响应里的会话。签名只能用一次，不再重放。
  2. 用该访客会话调用 /api/weixin/get_parse_result，再请求视频号 get_feed_info 并下载。
  3. 没有抓到签名请求就停止，不再尝试别的登录方式。

用法：
  python wx_sph_download.py "https://weixin.qq.com/sph/XXXX"
  python wx_sph_download.py url1 url2
  python wx_sph_download.py --file urls.txt
  python wx_sph_download.py URL --output-dir C:\\Downloads
  python wx_sph_download.py URL --browser auto|chrome|edge|firefox
  python wx_sph_gui.py

默认保存到 C:\\Downloads，文件名为「作者_标题.mp4」。先解析出视频地址，再决定是否写入；同名文件已存在则跳过，不覆盖。界面里改过的存储位置会在下次打开时沿用。
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import http.client
import queue
import struct
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from urllib.parse import parse_qs, urlparse

import requests

YUANBAO = "https://yuanbao.tencent.com"
ANON_LOGIN = YUANBAO + "/api/anon/login"
PARSE_API = YUANBAO + "/api/weixin/get_parse_result"
FEED_API = "https://channels.weixin.qq.com/finder-preview/api/feed/get_feed_info"
DEFAULT_OUT = r"C:\Downloads"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
class DownloadStopped(Exception):
    """用户停止了当前下载。"""


_SECRET_RE = re.compile(
    r"(?i)(hy_token|hy_user|x-uskey|x-bus-params-md5|x-turing-id|x-timestamp|x-token)"
    r"(\s*[=:]\s*)(\S+)"
)


def _emit(log, message):
    text = str(message)
    if not text.startswith("视频下载链接："):
        text = _SECRET_RE.sub(r"\1\2***", text)
    if log is None:
        print(text)
    else:
        log(text)


def _stopped(stop):
    if stop is None:
        return False
    try:
        return bool(stop())
    except Exception:
        return False


def normalize_quality(quality):
    text = str(quality or "").strip().lower().replace(".", "")
    if text in {"h265", "hevc", "265"}:
        return "h265"
    return "h264"


def normalize_conflict(mode):
    text = str(mode or "").strip().lower()
    if text in {"overwrite", "cover", "覆盖"}:
        return "overwrite"
    if text in {"rename", "number", "auto", "自动加序号"}:
        return "rename"
    return "skip"


def _stdout_utf8():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def safe_part(text, fallback):
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text or "")
    text = text.strip(" ._")
    text = re.sub(r"_+", "_", text)
    if not text:
        return fallback
    if text.upper() in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(COM|LPT)\d", text.upper()):
        text = "_" + text
    return text[:80]


def base_headers():
    return {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": YUANBAO,
        "Referer": YUANBAO + "/",
        "X-Source": "web",
        "X-Platform": "web",
        "X-Language": "zh-CN",
        "X-Instance-ID": "5",
        "X-device-id": str(uuid.uuid4()),
        "X-webdriver": "0",
    }


def settings_path():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "wx_sph_download", "settings.json")


def load_output_dir():
    """界面上次使用的存储位置。没有记录时用默认目录。"""
    try:
        with open(settings_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return DEFAULT_OUT
    saved = data.get("output_dir") if isinstance(data, dict) else ""
    if isinstance(saved, str) and saved.strip():
        return saved.strip()
    return DEFAULT_OUT


def save_output_dir(path):
    text = (path or "").strip()
    if not text:
        return
    dest = settings_path()
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        tmp = dest + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"output_dir": text}, fh, ensure_ascii=False)
        os.replace(tmp, dest)
    except OSError:
        pass


def new_session():
    session = requests.Session()
    session.headers.update(base_headers())
    return session


def _json_or_empty(resp):
    ctype = (resp.headers.get("content-type") or "").lower()
    if "json" not in ctype and not (resp.text or "").lstrip().startswith("{"):
        return {}
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def apply_guest_payload(session, payload):
    """把访客接口返回的 userId/token 放进本次进程的 cookie 罐，不写盘、不打印。"""
    if not isinstance(payload, dict):
        return False
    sources = [payload]
    data = payload.get("data")
    if isinstance(data, dict):
        sources.append(data)
    token = ""
    user_id = ""
    for src in sources:
        if not token:
            token = str(src.get("token") or "")
        if not user_id:
            user_id = str(src.get("userId") or src.get("user_id") or "")
    if not token:
        return False
    session.cookies.set("hy_token", token, domain="yuanbao.tencent.com", path="/")
    if user_id:
        session.cookies.set("hy_user", user_id, domain="yuanbao.tencent.com", path="/")
        session.headers["X-ID"] = user_id
    session.headers["X-Token"] = token
    session.cookies.set("hy_source", "web", domain="yuanbao.tencent.com", path="/")
    return True


def _error_brief(payload, status):
    if not isinstance(payload, dict):
        return status, ""
    err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    code = payload.get("code")
    if code is None:
        code = err.get("code")
    message = payload.get("message") or err.get("message") or err.get("msg") or ""
    if not isinstance(message, str):
        message = ""
    if len(message) > 80 or "token" in message.lower():
        message = ""
    return code, message


_BROWSER_LABEL = {"chrome": "Chrome", "edge": "Edge", "firefox": "Firefox", "auto": "自动"}
_BROWSER_REL = {
    "chrome": r"Google\Chrome\Application\chrome.exe",
    "edge": r"Microsoft\Edge\Application\msedge.exe",
    "firefox": r"Mozilla Firefox\firefox.exe",
}
_SIGN_HEADER_NAMES = (
    ("x-device-id", "设备号"),
    ("x-uskey", "X-Uskey"),
    ("x-bus-params-md5", "X-Bus-Params-Md5"),
    ("x-timestamp", "X-Timestamp"),
    ("x-turing-id", "X-Turing-Id"),
)


def browser_label(kind):
    return _BROWSER_LABEL.get(kind or "", "浏览器")


def _browser_roots():
    roots = []
    for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        value = os.environ.get(key, "")
        if value and value not in roots:
            roots.append(value)
    return roots


def _kind_from_exe(path):
    name = os.path.basename(path or "").lower()
    if name == "chrome.exe":
        return "chrome"
    if name == "msedge.exe":
        return "edge"
    if name == "firefox.exe":
        return "firefox"
    return ""


def detect_browser(kind="auto"):
    """按种类查找已安装的浏览器。自动顺序是 Chrome、Edge、Firefox。"""
    kind = (kind or "auto").strip().lower()
    if kind not in {"auto", "chrome", "edge", "firefox"}:
        kind = "auto"
    order = ["chrome", "edge", "firefox"] if kind == "auto" else [kind]
    for name in order:
        rel = _BROWSER_REL[name]
        for root in _browser_roots():
            path = os.path.join(root, rel)
            if os.path.isfile(path):
                return name, path
    if kind == "auto":
        return "auto", ""
    return kind, ""


def find_chrome():
    """返回本机 Chrome 或 Edge 的可执行文件路径，找不到则返回空字符串。"""
    _kind, path = detect_browser("chrome")
    if path:
        return path
    _kind, path = detect_browser("edge")
    return path


def resolve_browser(kind="auto", explicit_path=""):
    """返回 (种类, 路径, 状态)。状态是 ok、missing、not-found。"""
    kind = (kind or "auto").strip().lower()
    if kind not in {"auto", "chrome", "edge", "firefox"}:
        kind = "auto"
    explicit_path = (explicit_path or "").strip()
    if explicit_path:
        explicit_path = os.path.abspath(explicit_path)
        use = kind if kind != "auto" else (_kind_from_exe(explicit_path) or "chrome")
        if not os.path.isfile(explicit_path):
            return use, explicit_path, "missing"
        return use, explicit_path, "ok"
    found, path = detect_browser(kind)
    if path:
        return found, path, "ok"
    return kind, "", "not-found"


_KEEP_LOGIN_HEADERS = {
    "x-device-id",
    "x-hy92",
    "x-hy93",
    "x-instance-id",
    "x-language",
    "x-platform",
    "x-source",
    "x-webversion",
    "x-os_version",
    "x-web-third-source",
    "x-webdriver",
    "x-ybuitest",
    "x-commit-tag",
    "x-requested-with",
    "x-agentid",
    "accept-language",
}


def _copy_device_headers(session, headers):
    for key, value in headers.items():
        if key.lower() in _KEEP_LOGIN_HEADERS and value:
            session.headers[key] = value


# Chrome / Edge 由本进程连接调试端口，让元宝网页自己发出带签名的 anon/login。
def _pack_cdp_headers(raw):
    headers = {}
    if not isinstance(raw, dict):
        return headers
    for key, value in raw.items():
        low = str(key).lower()
        if not isinstance(value, str) or not value:
            continue
        if low.startswith(":") or low in {"host", "content-length", "connection"}:
            continue
        headers[str(key)] = value
    return headers


def _headers_have_uskey(headers):
    return any(str(key).lower() == "x-uskey" and value for key, value in headers.items())


class _DevToolsClient:
    """最小 CDP 客户端：只保留调试端口需要的 WebSocket 文本帧。"""

    def __init__(self, ws_url, timeout):
        parsed = urlparse(ws_url)
        if parsed.scheme != "ws" or not parsed.hostname or not parsed.port:
            raise OSError("devtools-refused")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        host = parsed.hostname
        host_header = f"[{host}]" if ":" in host and not host.startswith("[") else host
        self._sock = socket.create_connection((host, parsed.port), timeout=timeout)
        try:
            self._sock.settimeout(timeout)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host_header}:{parsed.port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"Origin: http://{host_header}:{parsed.port}\r\n"
                "\r\n"
            )
            self._sock.sendall(request.encode("ascii"))
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = self._sock.recv(4096)
                if not chunk:
                    raise OSError("devtools-refused")
                buf += chunk
                if len(buf) > 65536:
                    raise OSError("devtools-refused")
            head, rest = buf.split(b"\r\n\r\n", 1)
            lines = head.decode("latin1").split("\r\n")
            if not lines or " 101 " not in lines[0]:
                raise OSError("devtools-refused")
            accept = ""
            for line in lines[1:]:
                if line.lower().startswith("sec-websocket-accept:"):
                    accept = line.split(":", 1)[1].strip()
            expected = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")
            if accept != expected:
                raise OSError("devtools-refused")
            self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock.settimeout(None)
            self._buf = rest
        except Exception:
            try:
                self._sock.close()
            except OSError:
                pass
            raise
        self._send_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending = {}
        self._next_id = 0
        self.events = queue.Queue()
        self._closed = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, name="cdp-reader", daemon=True)
        self._reader.start()

    def call(self, method, params=None, session_id=None, timeout=10):
        with self._pending_lock:
            self._next_id += 1
            mid = self._next_id
            box = queue.Queue(1)
            self._pending[mid] = box
        payload = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        try:
            self._send_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        except OSError:
            with self._pending_lock:
                self._pending.pop(mid, None)
            raise
        try:
            msg = box.get(timeout=timeout)
        except queue.Empty:
            with self._pending_lock:
                self._pending.pop(mid, None)
            raise TimeoutError("cdp-timeout")
        if not isinstance(msg, dict) or msg.get("error"):
            raise TimeoutError("cdp-timeout")
        result = msg.get("result")
        return result if isinstance(result, dict) else {}

    def close(self):
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass
        self._reader.join(2)
        self._fail_pending()

    def _send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def _send_frame(self, opcode, payload):
        mask = os.urandom(4)
        size = len(payload)
        head = bytearray([0x80 | (opcode & 0x0F)])
        if size < 126:
            head.append(0x80 | size)
        elif size < 65536:
            head.append(0x80 | 126)
            head.extend(struct.pack("!H", size))
        else:
            head.append(0x80 | 127)
            head.extend(struct.pack("!Q", size))
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        data = bytes(head) + mask + masked
        with self._send_lock:
            self._sock.sendall(data)

    def _recv_exact(self, size):
        while len(self._buf) < size:
            chunk = self._sock.recv(max(4096, size - len(self._buf)))
            if not chunk:
                raise OSError("closed")
            self._buf += chunk
        data = self._buf[:size]
        self._buf = self._buf[size:]
        return data

    def _recv_frame(self):
        first, second = self._recv_exact(2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        if length > 16 * 1024 * 1024:
            raise OSError("frame too large")
        mask = self._recv_exact(4) if second & 0x80 else b""
        payload = self._recv_exact(length) if length else b""
        if mask:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return fin, opcode, payload

    def _recv_message(self):
        parts = []
        msg_op = None
        while True:
            fin, opcode, payload = self._recv_frame()
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                return 0x8, payload
            if opcode in (0x1, 0x2):
                msg_op = opcode
                parts = [payload]
            elif opcode == 0x0 and msg_op is not None:
                parts.append(payload)
            else:
                continue
            if fin:
                return msg_op, b"".join(parts)

    def _dispatch(self, data):
        try:
            msg = json.loads(data.decode("utf-8"))
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        mid = msg.get("id")
        if mid:
            with self._pending_lock:
                box = self._pending.pop(mid, None)
            if box is not None:
                box.put(msg)
                return
        if msg.get("method"):
            self.events.put(msg)

    def _fail_pending(self):
        with self._pending_lock:
            boxes = list(self._pending.values())
            self._pending.clear()
        for box in boxes:
            try:
                box.put_nowait({"error": {"message": "closed"}})
            except queue.Full:
                pass

    def _read_loop(self):
        try:
            while not self._closed.is_set():
                opcode, data = self._recv_message()
                if opcode == 0x8:
                    break
                if opcode in (0x1, 0x2):
                    self._dispatch(data)
        except Exception:
            pass
        finally:
            self._fail_pending()


def _wait_browser_version(port, stop, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _stopped(stop):
            raise DownloadStopped()
        conn = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", "/json/version")
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status == 200:
                data = json.loads(raw.decode("utf-8"))
                if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
                    return data
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        time.sleep(0.2)
    return None


def _connect_devtools(ws_url, stop, timeout):
    deadline = time.monotonic() + timeout
    saw_timeout = False
    while time.monotonic() < deadline:
        if _stopped(stop):
            raise DownloadStopped()
        remaining = max(1, deadline - time.monotonic())
        try:
            return _DevToolsClient(ws_url, timeout=min(5, remaining))
        except TimeoutError:
            saw_timeout = True
            break
        except OSError:
            saw_timeout = False
            time.sleep(0.2)
    if saw_timeout:
        raise TimeoutError("devtools-timeout")
    raise OSError("devtools-refused")


def _decode_cdp_body(result):
    raw = result.get("body") or ""
    if not isinstance(raw, str):
        return ""
    if result.get("base64Encoded"):
        try:
            raw = base64.b64decode(raw).decode("utf-8", "replace")
        except Exception:
            return ""
    return raw


def _wait_signed_login(browser, session_id, stop):
    pending = {}
    early_headers = {}
    responses = {}
    finished = set()
    saw_login = False
    network_events = 0
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if _stopped(stop):
            raise DownloadStopped()
        time.sleep(0.2)
        batch = []
        while True:
            try:
                batch.append(browser.events.get_nowait())
            except queue.Empty:
                break
        for msg in batch:
            method = msg.get("method")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            request_id = params.get("requestId")
            if method == "Network.requestWillBeSent":
                network_events += 1
                req = params.get("request") if isinstance(params.get("request"), dict) else {}
                url = str(req.get("url") or "")
                if str(req.get("method") or "").upper() == "POST" and "/api/anon/login" in url:
                    saw_login = True
                    headers = dict(req.get("headers") or {}) if isinstance(req.get("headers"), dict) else {}
                    extra = early_headers.pop(request_id, None)
                    if isinstance(extra, dict):
                        headers.update(extra)
                    post = req.get("postData") or ""
                    if not isinstance(post, str):
                        post = ""
                    pending[request_id] = {
                        "headers": headers,
                        "post": post,
                        "sessionId": msg.get("sessionId") or "",
                    }
            elif method == "Network.requestWillBeSentExtraInfo" and request_id:
                extra = params.get("headers") if isinstance(params.get("headers"), dict) else {}
                if request_id in pending:
                    pending[request_id]["headers"].update(extra)
                else:
                    bucket = early_headers.setdefault(request_id, {})
                    bucket.update(extra)
            elif method == "Network.responseReceived" and request_id:
                resp = params.get("response") if isinstance(params.get("response"), dict) else {}
                url = str(resp.get("url") or "")
                if "/api/anon/login" in url:
                    headers = resp.get("headers") if isinstance(resp.get("headers"), dict) else {}
                    responses[request_id] = {"status": resp.get("status"), "headers": dict(headers)}
            elif method == "Network.responseReceivedExtraInfo" and request_id:
                extra = params.get("headers") if isinstance(params.get("headers"), dict) else {}
                bucket = responses.setdefault(request_id, {"status": None, "headers": {}})
                bucket["headers"].update(extra)
            elif method == "Network.loadingFinished" and request_id:
                finished.add(request_id)
        for request_id, req in list(pending.items()):
            if request_id not in finished:
                continue
            headers = _pack_cdp_headers(req.get("headers"))
            if not _headers_have_uskey(headers):
                continue
            try:
                body_info = browser.call(
                    "Network.getResponseBody",
                    {"requestId": request_id},
                    req.get("sessionId") or None,
                    timeout=5,
                )
            except Exception:
                continue
            meta = responses.get(request_id) or {}
            return {
                "ok": True,
                "headers": headers,
                "body": req.get("post") or "",
                "responseText": _decode_cdp_body(body_info),
                "status": meta.get("status"),
                "responseHeaders": meta.get("headers") or {},
            }
    title = ""
    try:
        evaluated = browser.call(
            "Runtime.evaluate",
            {"expression": "document.title", "returnByValue": True},
            session_id,
            timeout=3,
        )
        title = str(((evaluated.get("result") or {}).get("value")) or "")
    except Exception:
        title = ""
    return {
        "ok": False,
        "error": "no-uskey" if saw_login else "timeout",
        "networkEvents": network_events,
        "title": title,
    }


def _cdp_capture_login(port, stop):
    if _stopped(stop):
        raise DownloadStopped()
    version = _wait_browser_version(port, stop, 20)
    if not isinstance(version, dict):
        return {"ok": False, "error": "browser-not-ready"}
    ws_url = version.get("webSocketDebuggerUrl")
    if not isinstance(ws_url, str) or not ws_url:
        return {"ok": False, "error": "browser-not-ready"}
    try:
        browser = _connect_devtools(ws_url, stop, 10)
    except DownloadStopped:
        raise
    except TimeoutError:
        return {"ok": False, "error": "devtools-timeout"}
    except OSError:
        return {"ok": False, "error": "devtools-refused"}
    stage = "launch"
    try:
        created = browser.call("Target.createTarget", {"url": "about:blank"})
        target_id = created.get("targetId")
        if not target_id:
            return {"ok": False, "error": "cdp-timeout"}
        attached = browser.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        session_id = attached.get("sessionId") or ""
        if not session_id:
            return {"ok": False, "error": "cdp-timeout"}
        browser.call("Page.enable", {}, session_id)
        browser.call("Network.enable", {"maxPostDataSize": 1048576}, session_id)
        browser.call("Page.navigate", {"url": "https://yuanbao.tencent.com/"}, session_id)
        stage = "page"
        return _wait_signed_login(browser, session_id, stop)
    except DownloadStopped:
        raise
    except TimeoutError:
        return {"ok": False, "error": "cdp-timeout"}
    except OSError:
        return {"ok": False, "error": "cdp-timeout" if stage == "page" else "devtools-refused"}
    except Exception:
        return {"ok": False, "error": "launch-failed"}
    finally:
        browser.close()


def _stop_profile_browsers(profile):
    marker = os.path.basename(profile or "")
    if not marker.startswith("yb-sph-"):
        return
    script = (
        "$m = $env:YB_BROWSER_MARK; "
        "if (-not $m) { exit 0 }; "
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.CommandLine -and $_.CommandLine.Contains($m) } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    env = os.environ.copy()
    env["YB_BROWSER_MARK"] = marker
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        creationflags=flags,
        env=env,
    )


def _shutdown_launched_browser(proc, pid_path, profile):
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    if pid_path:
        _stop_pid_file(pid_path)
    _stop_profile_browsers(profile)
    time.sleep(0.3)
    _cleanup_profile(profile)


def _stop_pid_file(path):
    pid = ""
    try:
        with open(path, encoding="utf-8") as fh:
            pid = fh.read().strip()
    except OSError:
        pid = ""
    if pid.isdigit():
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["taskkill", "/PID", pid, "/T", "/F"],
            capture_output=True,
            text=True,
            creationflags=flags,
        )
    try:
        os.remove(path)
    except OSError:
        pass


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cleanup_profile(path):
    if not isinstance(path, str) or not path:
        return
    root = os.path.abspath(path)
    if not os.path.basename(root).startswith("yb-sph-"):
        return
    temp_root = os.path.abspath(tempfile.gettempdir())
    try:
        if os.path.commonpath([root, temp_root]) != temp_root:
            return
    except ValueError:
        return
    shutil.rmtree(root, ignore_errors=True)


def _capture_failure_message(label, code):
    if code == "browser-not-ready":
        return f"{label} 没有启动，调试端口在等待时间内没有就绪。"
    if code == "startup-timeout":
        return f"{label} 没有在限定时间内完成启动。"
    if code in {"devtools-refused", "devtools-timeout", "cdp-timeout"}:
        return f"{label} 已启动，但没有连上调试端口。"
    if code == "launch-failed":
        return f"{label} 没有启动。"
    if code == "no-uskey":
        return "没有抓到带 X-Uskey 的访客登录请求。"
    if code == "timeout":
        return f"生成访客登录请求超时：{label} 已打开元宝页面，但在 60 秒内没有发出带 X-Uskey 的登录请求。"
    if code == "bad-output":
        return "生成访客登录请求失败：输出不是合法结果。"
    return f"生成访客登录请求失败：{label} 没有返回可用的签名登录请求。"


def _capture_signed_login(executable, label, log=None, stop=None):
    """用独立临时配置启动 Chrome 或 Edge，抓取网页生成的签名登录请求。"""
    if not executable or not os.path.isfile(executable):
        _emit(log, f"指定的{label}路径不存在，无法生成元宝访客签名。")
        return None
    port = _free_port()
    profile = tempfile.mkdtemp(prefix="yb-sph-")
    pid_fd, pid_path = tempfile.mkstemp(prefix="yb_browser_")
    os.close(pid_fd)
    proc = None
    payload = None
    try:
        try:
            proc = subprocess.Popen(
                [
                    executable,
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={profile}",
                    "--remote-allow-origins=*",
                    "--disable-blink-features=AutomationControlled",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                    "--window-position=40,40",
                    "--window-size=1100,800",
                    "about:blank",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            payload = {"ok": False, "error": "launch-failed"}
        else:
            try:
                with open(pid_path, "w", encoding="utf-8") as fh:
                    fh.write(str(proc.pid))
            except OSError:
                pass
            payload = _cdp_capture_login(port, stop)
    except DownloadStopped:
        raise
    finally:
        _shutdown_launched_browser(proc, pid_path, profile)
    if not isinstance(payload, dict):
        _emit(log, _capture_failure_message(label, "timeout"))
        return None
    if not payload.get("ok") or not isinstance(payload.get("headers"), dict):
        code = payload.get("error") if isinstance(payload.get("error"), str) else ""
        message = _capture_failure_message(label, code or "timeout")
        if code == "timeout":
            title = payload.get("title") if isinstance(payload.get("title"), str) else ""
            events = payload.get("networkEvents")
            if isinstance(events, int):
                message += f" 页面标题：{title or '空'}，已看到网络请求 {events} 个。"
        _emit(log, message)
        return None
    return payload


def _low_header_map(headers):
    found = {}
    for key, value in (headers or {}).items():
        if value is None:
            continue
        text = str(value).strip()
        if text:
            found[str(key).lower()] = text
    return found


def _missing_sign_headers(headers):
    found = _low_header_map(headers)
    missing = []
    for key, label in _SIGN_HEADER_NAMES:
        if not found.get(key):
            missing.append(label)
    return missing


def _replay_headers(headers):
    cleaned = {}
    for key, value in (headers or {}).items():
        low = str(key).lower()
        if low.startswith(":") or low in {"host", "content-length", "connection", "keep-alive", "transfer-encoding"}:
            continue
        if value is None:
            continue
        text = str(value).strip()
        if text:
            cleaned[str(key)] = text
    return cleaned


def _apply_set_cookies(session, headers):
    raw = ""
    for key, value in (headers or {}).items():
        if str(key).lower() == "set-cookie" and value:
            raw = str(value)
            break
    if not raw:
        return
    for part in re.split(r", (?=[A-Za-z0-9_\-]+=)", raw):
        piece = part.split(";", 1)[0]
        if "=" not in piece:
            continue
        name, value = piece.split("=", 1)
        name = name.strip()
        if name.lower() in {"hy_token", "hy_user", "hy_source"}:
            session.cookies.set(name, value.strip(), domain="yuanbao.tencent.com", path="/")


def _session_has_token(session):
    token = session.cookies.get("hy_token") or session.headers.get("X-Token") or ""
    if not token:
        return False
    session.headers["X-Token"] = token
    user_id = session.cookies.get("hy_user") or ""
    if user_id:
        session.headers["X-ID"] = user_id
    return True


def _login_from_capture(captured, log):
    """采用浏览器已经完成的访客登录。签名只能用一次，不再重放。"""
    headers = _replay_headers(captured.get("headers") or {})
    missing = _missing_sign_headers(headers)
    if missing and "X-Uskey" in missing and not captured.get("responseText"):
        _emit(log, "没有抓到带 X-Uskey 的访客登录请求。")
        return None
    response_text = captured.get("responseText") or ""
    payload = {}
    if response_text:
        try:
            parsed = json.loads(response_text)
        except ValueError:
            parsed = {}
        if isinstance(parsed, dict):
            payload = parsed
    status = captured.get("status")
    if not isinstance(status, int):
        status = 200 if payload else 0
    session = new_session()
    _copy_device_headers(session, headers)
    _apply_set_cookies(session, captured.get("responseHeaders") or {})
    if apply_guest_payload(session, payload) or _session_has_token(session):
        _emit(log, f"访客登录成功，HTTP {status}")
        return session
    if not response_text:
        _emit(log, "访客登录失败：浏览器没有返回登录结果。")
        return None
    code, message = _error_brief(payload, status)
    extra = f"，{message}" if message else ""
    _emit(log, f"访客登录失败，HTTP {status}，错误码 {code}{extra}")
    return None


def _playwright_firefox_exe(explicit):
    text = (explicit or "").replace("/", "\\").lower()
    if text and "ms-playwright" in text and os.path.isfile(explicit):
        return explicit
    return ""


def _capture_with_firefox(explicit_path="", log=None, stop=None):
    """用 Playwright 打开 Firefox，拦截网页自己发出的 anon/login。"""
    if _stopped(stop):
        raise DownloadStopped()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        _emit(
            log,
            "没有安装 Playwright，无法用 Firefox 生成签名。请先执行：python -m pip install playwright，然后 python -m playwright install firefox",
        )
        return None
    launch_path = _playwright_firefox_exe(explicit_path)
    captured = {}
    try:
        with sync_playwright() as playwright:
            bundled = ""
            try:
                bundled = playwright.firefox.executable_path or ""
            except Exception:
                bundled = ""
            exe = launch_path or bundled
            if not exe or not os.path.isfile(exe):
                _emit(log, "Playwright 的 Firefox 尚未安装。请执行：python -m playwright install firefox")
                return None
            _emit(log, f"使用浏览器：Firefox，路径：{exe}")
            kwargs = {"headless": False}
            if launch_path:
                kwargs["executable_path"] = launch_path
            try:
                browser = playwright.firefox.launch(**kwargs)
            except Exception as exc:
                text = str(exc)
                if "Executable doesn't exist" in text or "playwright install" in text.lower():
                    _emit(log, "Playwright 的 Firefox 尚未安装。请执行：python -m playwright install firefox")
                else:
                    _emit(log, "Firefox 没有启动，无法生成元宝访客签名。")
                return None
            try:
                context = browser.new_context(
                    user_agent=UA,
                    locale="zh-CN",
                    viewport={"width": 1100, "height": 800},
                )
                page = context.new_page()

                def on_response(response):
                    if captured.get("responseText") is not None:
                        return
                    request = response.request
                    if request.method != "POST" or "/api/anon/login" not in response.url:
                        return
                    headers = dict(request.headers)
                    if not any(str(key).lower() == "x-uskey" and value for key, value in headers.items()):
                        captured["saw"] = True
                        return
                    try:
                        text = response.text()
                    except Exception:
                        text = ""
                    captured["headers"] = headers
                    captured["responseText"] = text
                    captured["status"] = response.status
                    captured["responseHeaders"] = dict(response.headers)

                page.on("response", on_response)
                opened = True
                try:
                    page.goto("https://yuanbao.tencent.com/", wait_until="domcontentloaded", timeout=45000)
                except Exception:
                    opened = captured.get("responseText") is not None
                if not opened and captured.get("responseText") is None:
                    _emit(log, "Firefox 没有打开元宝页面，无法生成访客登录请求。")
                    return None
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline and captured.get("responseText") is None:
                    if _stopped(stop):
                        raise DownloadStopped()
                    page.wait_for_timeout(200)
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except DownloadStopped:
        raise
    except Exception:
        _emit(log, "Firefox 生成访客登录请求失败。")
        return None
    if captured.get("responseText") is not None:
        return {
            "headers": captured.get("headers") or {},
            "responseText": captured.get("responseText") or "",
            "status": captured.get("status"),
            "responseHeaders": captured.get("responseHeaders") or {},
        }
    if captured.get("saw"):
        _emit(log, "没有抓到带 X-Uskey 的访客登录请求。")
    else:
        _emit(log, "生成访客登录请求超时：Firefox 已打开元宝页面，但在 60 秒内没有发出带 X-Uskey 的登录请求。")
    return None


def make_guest_session(browser="auto", browser_path="", chrome="", log=None, stop=None):
    """拉起浏览器生成签名并重放访客登录。失败时返回 None，不读取 Cookie。"""
    if _stopped(stop):
        raise DownloadStopped()
    if not browser_path and chrome:
        browser_path = chrome
    kind, path, problem = resolve_browser(browser, browser_path)
    if problem == "missing":
        _emit(log, "指定的浏览器路径不存在，无法生成元宝访客签名。")
        return None
    if kind == "firefox":
        captured = _capture_with_firefox(path if problem == "ok" else "", log=log, stop=stop)
    else:
        if problem != "ok" or not path:
            if kind == "auto":
                _emit(log, "没有找到 Chrome、Edge 或 Firefox，无法生成元宝访客签名。")
            else:
                _emit(log, f"没有找到 {browser_label(kind)}，无法生成元宝访客签名。")
            return None
        label = browser_label(kind)
        _emit(log, f"使用浏览器：{label}，路径：{path}")
        captured = _capture_signed_login(path, label, log=log, stop=stop)
    if not captured:
        return None
    return _login_from_capture(captured, log)


def _one_line(text):
    return re.sub(r"\s+", " ", text or "").strip()


def parse_channel(session, url, log=None):
    """成功时返回播放参数；失败返回 None。不打印带签名的播放地址。"""
    try:
        resp = session.post(
            PARSE_API,
            json={"type": "video_channel_url", "url": url, "scene": 1},
            timeout=30,
        )
    except requests.RequestException:
        _emit(log, "解析失败：网络错误。")
        return None
    payload = _json_or_empty(resp)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    playable = data.get("playable_url") or ""
    if resp.status_code in (401, 403) or not playable:
        code, message = _error_brief(payload, resp.status_code)
        extra = f"，{message}" if message else ""
        _emit(log, f"解析失败，HTTP {resp.status_code}，错误码 {code}{extra}")
        return None
    query = parse_qs(urlparse(playable).query)
    token = (query.get("token") or [""])[0]
    eid = (query.get("eid") or [""])[0] or data.get("wx_export_id") or ""
    if not token or not eid:
        _emit(log, f"解析失败，HTTP {resp.status_code}，播放参数不完整。")
        return None
    author = data.get("author") or ""
    title = data.get("desc") or ""
    _emit(
        log,
        "解析成功，HTTP {}，作者：{}，标题：{}".format(
            resp.status_code,
            _one_line(author) or "未知",
            _one_line(title) or "未命名",
        ),
    )
    return {
        "token": token,
        "eid": eid,
        "author": author,
        "title": title,
        "referer": playable,
    }


def _pick_video(feed, quality):
    h264_info = feed.get("h264VideoInfo") if isinstance(feed.get("h264VideoInfo"), dict) else {}
    h265_info = feed.get("h265VideoInfo") if isinstance(feed.get("h265VideoInfo"), dict) else {}
    h264 = h264_info.get("videoUrl") or ""
    h265 = h265_info.get("videoUrl") or ""
    plain = feed.get("videoUrl") or ""
    if quality == "h265":
        if h265:
            return h265, ""
        if h264 or plain:
            return h264 or plain, "接口没有返回 H.265 地址，已改用 H.264。"
        return "", ""
    if h264 or plain:
        return h264 or plain, ""
    if h265:
        return h265, "接口没有返回 H.264 地址，已改用 H.265。"
    return "", ""


def feed_meta_and_video(parsed, quality="h264", log=None):
    quality = normalize_quality(quality)
    body = json.dumps(
        {"baseReq": {"generalToken": parsed["token"]}, "exportId": parsed["eid"]}
    ).encode("utf-8")
    resp = requests.post(
        FEED_API,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://channels.weixin.qq.com",
            "Referer": "https://channels.weixin.qq.com/",
            "User-Agent": UA,
        },
        timeout=40,
    )
    try:
        info = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"视频信息不是合法响应，HTTP {resp.status_code}") from exc
    if resp.status_code not in (200, 201):
        code, message = _error_brief(info if isinstance(info, dict) else {}, resp.status_code)
        extra = f"，{message}" if message else ""
        raise RuntimeError(f"获取视频信息失败，HTTP {resp.status_code}，错误码 {code}{extra}")
    feed = ((info.get("data") or {}).get("feedInfo") or {}) if isinstance(info, dict) else {}
    if not isinstance(feed, dict):
        feed = {}
    _emit(log, f"get_feed_info 成功，HTTP {resp.status_code}")
    video, fallback = _pick_video(feed, quality)
    if fallback:
        _emit(log, fallback)
    if not video:
        code, message = _error_brief(info if isinstance(info, dict) else {}, resp.status_code)
        extra = f"，{message}" if message else ""
        raise RuntimeError(f"接口没有返回视频地址，HTTP {resp.status_code}，错误码 {code}{extra}")
    _emit(log, "视频下载链接：" + video)
    contact = feed.get("contact") or feed.get("finderContact") or {}
    nick = ""
    if isinstance(contact, dict):
        nick = contact.get("nickname") or contact.get("nickName") or ""
    author = nick or feed.get("nickname") or feed.get("nickName") or parsed["author"] or "视频号"
    obj = feed.get("objectDesc") if isinstance(feed.get("objectDesc"), dict) else {}
    title = (
        parsed["title"]
        or feed.get("desc")
        or feed.get("description")
        or obj.get("description")
        or obj.get("title")
        or feed.get("title")
        or "未命名"
    )
    return author, title, video


def destination(out_dir, author, title):
    name = f"{safe_part(author, '视频号')}_{safe_part(title, '未命名')}.mp4"
    return os.path.join(out_dir, name)


def choose_destination(out_dir, author, title, on_conflict):
    path = destination(out_dir, author, title)
    if not os.path.exists(path):
        return path, "new"
    if on_conflict == "overwrite":
        return path, "overwrite"
    if on_conflict == "rename":
        root, ext = os.path.splitext(path)
        index = 1
        while index <= 9999:
            candidate = f"{root}_{index}{ext}"
            if not os.path.exists(candidate):
                return candidate, "rename"
            index += 1
        raise OSError("同名文件序号已用尽")
    return path, "skip"


def download_mp4(video_url, path, stop=None):
    part = path + ".part"
    headers = {
        "Referer": "https://channels.weixin.qq.com/",
        "Origin": "https://channels.weixin.qq.com",
        "User-Agent": UA,
    }
    done = threading.Event()
    try:
        with requests.get(video_url, headers=headers, stream=True, timeout=(20, 120)) as resp:
            if stop is not None:
                def _watch():
                    while not done.wait(0.3):
                        if _stopped(stop):
                            try:
                                resp.close()
                            except Exception:
                                pass
                            return

                threading.Thread(target=_watch, daemon=True).start()
            if _stopped(stop):
                raise DownloadStopped()
            if resp.status_code in (401, 403):
                raise RuntimeError("下载被拒绝")
            if resp.status_code >= 400:
                raise RuntimeError(f"下载失败，HTTP {resp.status_code}")
            with open(part, "wb") as fh:
                for chunk in resp.iter_content(256 * 1024):
                    if _stopped(stop):
                        raise DownloadStopped()
                    if chunk:
                        fh.write(chunk)
        with open(part, "rb") as fh:
            magic = fh.read(32)
        size = os.path.getsize(part)
        if b"ftyp" not in magic or size < 1024:
            raise RuntimeError("下载结果不是有效的 mp4")
        if _stopped(stop):
            raise DownloadStopped()
        os.replace(part, path)
        return size
    except Exception as exc:
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
        if not isinstance(exc, DownloadStopped) and _stopped(stop):
            raise DownloadStopped() from None
        raise
    finally:
        done.set()


def save_video(parsed, out_dir, quality="h264", on_conflict="skip", log=None, stop=None):
    if _stopped(stop):
        raise DownloadStopped()
    author, title, video = feed_meta_and_video(parsed, quality=quality, log=log)
    _emit(log, f"作者：{author}")
    _emit(log, f"标题：{title}")
    path, action = choose_destination(out_dir, author, title, normalize_conflict(on_conflict))
    if action == "skip":
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        _emit(log, f"保存路径：{path}")
        _emit(log, f"文件已存在，未写入新文件：{path}")
        _emit(log, f"文件大小：{size} 字节")
        return
    if action == "overwrite":
        _emit(log, f"同名文件已存在，将覆盖：{path}")
    elif action == "rename":
        _emit(log, f"同名文件已存在，自动加序号：{path}")
    _emit(log, f"保存路径：{path}")
    size = download_mp4(video, path, stop=stop)
    _emit(log, f"已保存：{path}（{size / 1024 / 1024:.1f} MB）")
    _emit(log, f"文件大小：{size} 字节")



def export_video_links(rows, path):
    """把已获取的下载地址写入文件。csv 含来源、作者和标题；其他扩展名每行一条地址。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        with open(path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["来源链接", "作者", "标题", "下载地址"])
            for row in rows:
                writer.writerow([row["source"], row["author"], row["title"], row["video_url"]])
        return
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(row["video_url"] + "\n")


def _clean_urls(urls):
    cleaned = []
    for raw in urls or []:
        text = (raw or "").strip()
        if text and not text.startswith("#"):
            cleaned.append(text)
    return cleaned


def resolve_video_links(
    urls,
    *,
    quality="h264",
    chrome="",
    browser="auto",
    browser_path="",
    log=None,
    stop=None,
):
    """只解析下载地址，不写视频文件。返回 (成功记录, 失败条数)。"""
    quality = normalize_quality(quality)
    quality_label = "H.265" if quality == "h265" else "H.264"
    cleaned = _clean_urls(urls)
    rows = []
    _emit(log, f"开始获取 {len(cleaned)} 条下载地址。")
    _emit(log, f"画质：{quality_label}")
    if _stopped(stop):
        _emit(log, "已停止。")
        return rows, 0
    if not cleaned:
        _emit(log, "没有可处理的链接。")
        return rows, 0
    try:
        guest = make_guest_session(
            browser=browser,
            browser_path=browser_path or chrome,
            log=log,
            stop=stop,
        )
    except DownloadStopped:
        _emit(log, "已停止。")
        return rows, 0
    if guest is None:
        return rows, len(cleaned)
    failed = 0
    try:
        for url in cleaned:
            if _stopped(stop):
                _emit(log, "已停止。")
                return rows, failed
            if not looks_like_channel(url):
                _emit(log, f"跳过无法识别的链接：{url}")
                failed += 1
                continue
            _emit(log, f"解析：{url}")
            parsed = parse_channel(guest, url, log=log)
            if parsed is None:
                failed += 1
                continue
            if _stopped(stop):
                _emit(log, "已停止。")
                return rows, failed
            try:
                author, title, video = feed_meta_and_video(parsed, quality=quality, log=log)
            except DownloadStopped:
                _emit(log, "已停止。")
                return rows, failed
            except RuntimeError as exc:
                _emit(log, f"获取地址失败：{exc}")
                failed += 1
                continue
            except requests.RequestException:
                _emit(log, "获取地址失败：网络错误。")
                failed += 1
                continue
            rows.append(
                {
                    "source": url,
                    "author": author,
                    "title": title,
                    "video_url": video,
                }
            )
            _emit(log, f"已获取：{author} / {title}")
    except DownloadStopped:
        _emit(log, "已停止。")
        return rows, failed
    _emit(log, f"地址获取结束，成功 {len(rows)} 条，失败 {failed} 条。")
    return rows, failed


def collect_urls(args):
    urls = []
    for raw in args.urls:
        text = raw.strip()
        if text:
            urls.append(text)
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            for line in fh:
                text = line.strip()
                if text and not text.startswith("#"):
                    urls.append(text)
    return urls


def looks_like_channel(url):
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and "sph" in (parsed.path or "")


def download_urls(
    urls,
    out_dir,
    *,
    quality="h264",
    on_conflict="skip",
    chrome="",
    browser="auto",
    browser_path="",
    log=None,
    stop=None,
):
    """按命令行同一条路径下载。返回失败条数。用户停止时提前返回。"""
    quality = normalize_quality(quality)
    on_conflict = normalize_conflict(on_conflict)
    out_dir = os.path.abspath(out_dir or DEFAULT_OUT)
    os.makedirs(out_dir, exist_ok=True)
    conflict_label = {"skip": "跳过", "overwrite": "覆盖", "rename": "自动加序号"}[on_conflict]
    quality_label = "H.265" if quality == "h265" else "H.264"
    cleaned = _clean_urls(urls)
    _emit(log, f"开始处理 {len(cleaned)} 条链接。")
    _emit(log, f"存储位置：{out_dir}")
    _emit(log, f"画质：{quality_label}；同名文件：{conflict_label}")
    if _stopped(stop):
        _emit(log, "已停止下载。")
        return 0
    if not cleaned:
        _emit(log, "没有可处理的链接。")
        return 0
    try:
        guest = make_guest_session(
            browser=browser,
            browser_path=browser_path or chrome,
            log=log,
            stop=stop,
        )
    except DownloadStopped:
        _emit(log, "已停止下载。")
        return 0
    if guest is None:
        return len(cleaned)
    failed = 0
    try:
        for url in cleaned:
            if _stopped(stop):
                _emit(log, "已停止下载。")
                return failed
            if not looks_like_channel(url):
                _emit(log, f"跳过无法识别的链接：{url}")
                failed += 1
                continue
            _emit(log, f"解析：{url}")
            parsed = parse_channel(guest, url, log=log)
            if parsed is None:
                failed += 1
                continue
            if _stopped(stop):
                _emit(log, "已停止下载。")
                return failed
            try:
                save_video(
                    parsed,
                    out_dir,
                    quality=quality,
                    on_conflict=on_conflict,
                    log=log,
                    stop=stop,
                )
            except DownloadStopped:
                _emit(log, "已停止下载。")
                return failed
            except RuntimeError as exc:
                _emit(log, f"下载失败：{exc}")
                failed += 1
            except requests.RequestException:
                _emit(log, "下载失败：网络错误。")
                failed += 1
            except OSError as exc:
                _emit(log, f"保存失败：{exc.strerror or exc.__class__.__name__}")
                failed += 1
    except DownloadStopped:
        _emit(log, "已停止下载。")
        return failed
    return failed


def main():
    _stdout_utf8()
    parser = argparse.ArgumentParser(description="下载Wx视频号分享链接中的视频")
    parser.add_argument("urls", nargs="*", help="一条或多条 https://weixin.qq.com/sph/... 链接")
    parser.add_argument("--file", help="文本文件，每行一条视频号链接")
    parser.add_argument("--output-dir", default=DEFAULT_OUT, help="输出目录，默认 C:\\Downloads")
    parser.add_argument(
        "--browser",
        default="auto",
        choices=["auto", "chrome", "edge", "firefox"],
        help="浏览器：auto、chrome、edge 或 firefox，默认 auto",
    )
    parser.add_argument("--browser-path", default="", help="浏览器可执行文件，可选")
    parser.add_argument("--links-only", action="store_true", help="只获取下载地址，不保存视频")
    parser.add_argument("--export", default="", help="把下载地址导出到 .csv 或 .txt")
    args = parser.parse_args()
    urls = collect_urls(args)
    if not urls:
        parser.error("请传入视频号链接，或使用 --file")
    if args.links_only or args.export:
        rows, failed = resolve_video_links(
            urls,
            browser=args.browser,
            browser_path=args.browser_path,
        )
        if args.export and rows:
            export_video_links(rows, args.export)
            print(f"已导出：{args.export}")
        elif args.export:
            print("没有可导出的下载地址。")
        return 1 if failed else 0
    failed = download_urls(
        urls,
        args.output_dir,
        browser=args.browser,
        browser_path=args.browser_path,
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

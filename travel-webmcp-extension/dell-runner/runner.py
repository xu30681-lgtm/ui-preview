#!/usr/bin/env python3
"""dell 差旅 runner：持久 profile Chromium(headless new) 加载自有扩展，经 CDP 调用页面工具。

红线：
- SSO 链接只从 ~/travel-runner/sso-url.txt 读入内存，绝不打印/入档/回传；
  文件缺失或页面落到登录/errorPage 时报 SESSION_EXPIRED，等 Perry 刷新，
  不反复用同一票据重登（单次运行最多导航一次 SSO 链接）。
- 不存凭证、不点提交（工具层保证）；选择器失效由工具返回 {error}，runner 原样透传。
- 仅 Python 标准库：CDP 的 websocket 用下面最小 WS 客户端实现（RFC 6455 客户端帧）。
"""
import argparse
import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.request
import uuid

DEFAULT_HOME = os.path.expanduser("~/travel-runner")
LOGIN_MARKERS = ("errorpage", "/login", "login.html", "sso-login", "统一身份认证", "请登录")


def log(*a):
    print("[travel-runner]", *a, file=sys.stderr, flush=True)


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


# ---------------- 最小 WebSocket 客户端（CDP 用） ----------------
def ws_encode_frame(payload: bytes, opcode: int = 0x1, mask_key: bytes | None = None) -> bytes:
    """客户端帧必须掩码。"""
    mask_key = mask_key or os.urandom(4)
    header = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header += struct.pack(">H", n)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", n)
    header += mask_key
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + masked


def ws_decode_frame(buf: bytes):
    """解一帧（服务端帧不掩码，但兼容掩码）。返回 (opcode, payload, consumed) 或 None（数据不足）。"""
    if len(buf) < 2:
        return None
    fin_op, b2 = buf[0], buf[1]
    opcode, masked, n = fin_op & 0x0F, bool(b2 & 0x80), b2 & 0x7F
    pos = 2
    if n == 126:
        if len(buf) < pos + 2:
            return None
        n = struct.unpack(">H", buf[pos:pos + 2])[0]
        pos += 2
    elif n == 127:
        if len(buf) < pos + 8:
            return None
        n = struct.unpack(">Q", buf[pos:pos + 8])[0]
        pos += 8
    mask = None
    if masked:
        if len(buf) < pos + 4:
            return None
        mask = buf[pos:pos + 4]
        pos += 4
    if len(buf) < pos + n:
        return None
    payload = buf[pos:pos + n]
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload, pos + n, bool(fin_op & 0x80)


class WSClient:
    def __init__(self, url: str, timeout: float = 30.0):
        # ws://host:port/path
        assert url.startswith("ws://"), "仅支持 ws:// CDP 端点"
        rest = url[5:]
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.partition(":")
        self.sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WS 握手被关闭")
            resp += chunk
        head, _, self._buf = resp.partition(b"\r\n\r\n")
        if b" 101" not in head.split(b"\r\n")[0]:
            raise ConnectionError("WS 握手失败: " + head.split(b"\r\n")[0].decode(errors="replace"))
        accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        if accept.encode() not in head:
            raise ConnectionError("WS 握手 accept 校验失败")

    def send_text(self, text: str):
        self.sock.sendall(ws_encode_frame(text.encode()))

    def recv_text(self, deadline: float) -> str:
        parts = []
        while True:
            frame = ws_decode_frame(self._buf)
            if frame is None:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise TimeoutError("WS 接收超时")
                self.sock.settimeout(remaining)
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise ConnectionError("WS 连接关闭")
                self._buf += chunk
                continue
            opcode, payload, consumed, fin = frame
            self._buf = self._buf[consumed:]
            if opcode == 0x9:  # ping -> pong
                self.sock.sendall(ws_encode_frame(payload, opcode=0xA))
                continue
            if opcode == 0x8:
                raise ConnectionError("WS 被服务端关闭")
            if opcode in (0x1, 0x2, 0x0):
                parts.append(payload)
                if fin:
                    return b"".join(parts).decode("utf-8", errors="replace")

    def close(self):
        try:
            self.sock.sendall(ws_encode_frame(b"", opcode=0x8))
        except OSError:
            pass
        self.sock.close()


class CDP:
    def __init__(self, ws_url: str, timeout: float = 30.0):
        self.ws = WSClient(ws_url, timeout=timeout)
        self._id = 0
        self.timeout = timeout

    def call(self, method: str, params: dict | None = None, timeout: float | None = None):
        self._id += 1
        mid = self._id
        self.ws.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + (timeout or self.timeout)
        while True:
            msg = json.loads(self.ws.recv_text(deadline))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 错误: {msg['error']}")
                return msg.get("result", {})
            # 事件消息忽略

    def evaluate(self, expression: str, timeout: float | None = None):
        r = self.call("Runtime.evaluate", {
            "expression": expression, "awaitPromise": True, "returnByValue": True,
        }, timeout=timeout)
        if r.get("exceptionDetails"):
            raise RuntimeError("页面 JS 异常: " + json.dumps(r["exceptionDetails"])[:300])
        return r.get("result", {}).get("value")


# ---------------- 会话/页面判定 ----------------
def is_login_or_error(url: str, title: str, text_head: str) -> bool:
    hay = f"{url} {title} {text_head}".lower()
    return any(m in hay for m in LOGIN_MARKERS)


def read_sso_url(path: str):
    """返回 (url, error_obj)。绝不把 url 写进日志/输出。"""
    try:
        with open(path, encoding="utf-8") as f:
            url = f.read().strip().splitlines()[0].strip() if os.path.getsize(path) else ""
    except FileNotFoundError:
        return None, {"error": "SESSION_EXPIRED",
                      "detail": f"SSO 链接文件不存在（{path}），请 Perry 刷新后写入该文件（chmod 600）"}
    except OSError as e:
        return None, {"error": "SESSION_EXPIRED", "detail": f"SSO 链接文件不可读: {e}"}
    if not url.startswith("https://"):
        return None, {"error": "SESSION_EXPIRED", "detail": "SSO 链接文件为空或不是 https 链接，请 Perry 刷新"}
    return url, None


def find_chromium(explicit: str | None) -> str | None:
    if explicit:
        return explicit if shutil.which(explicit) or os.path.exists(explicit) else None
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        p = shutil.which(name)
        if p:
            return p
    return None


def launch_chromium(args) -> subprocess.Popen:
    exe = find_chromium(args.chromium)
    if not exe:
        raise RuntimeError("未找到 Chromium/Chrome，请在 dell 安装 chromium 或用 --chromium 指定路径")
    os.makedirs(args.profile_dir, exist_ok=True)
    cmd = [exe, "--headless=new", f"--user-data-dir={args.profile_dir}",
           f"--remote-debugging-port={args.port}", "--remote-debugging-address=127.0.0.1",
           "--no-first-run", "--no-default-browser-check", "--disable-gpu",
           "--disable-dev-shm-usage", "--no-sandbox"]
    if args.extension_dir:
        cmd += [f"--load-extension={args.extension_dir}",
                f"--disable-extensions-except={args.extension_dir}"]
    cmd.append("about:blank")
    log("启动 Chromium（profile 持久化，扩展目录已加载）" if args.extension_dir else "启动 Chromium")
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_page_target(port: int, timeout: float = 20.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as r:
                targets = json.loads(r.read())
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return t["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(0.1)
    raise TimeoutError("Chromium DevTools 端口未就绪")


TOOL_CALL_JS = """
(name, input, timeoutMs) => new Promise((resolve) => {
  const id = 'runner-' + Math.random().toString(36).slice(2);
  const timer = setTimeout(() => { cleanup(); resolve({error: 'TOOL_TIMEOUT'}); }, timeoutMs);
  function onMsg(ev) {
    if (ev.data && ev.data.type === 'travel-tool-result' && ev.data.id === id) {
      cleanup(); resolve(ev.data.result);
    }
  }
  function cleanup() { clearTimeout(timer); window.removeEventListener('message', onMsg); }
  window.addEventListener('message', onMsg);
  window.postMessage({type: 'travel-tool-call', id, name, input}, location.origin);
})
"""


def call_tool(cdp: CDP, name: str, tool_args: dict, timeout: float):
    expr = f"({TOOL_CALL_JS})({json.dumps(name)}, {json.dumps(tool_args, ensure_ascii=False)}, {int(timeout * 1000)})"
    result = cdp.evaluate(expr, timeout=timeout + 5)
    if result is None:
        return {"error": "TOOL_NO_RESULT", "detail": "页面工具无返回（扩展可能未加载，看页面徽标）"}
    if isinstance(result, dict) and result.get("error") == "TOOL_TIMEOUT":
        return {"error": "TOOL_TIMEOUT", "detail": f"工具 {name} 超时（扩展未加载或页面未就绪）"}
    return result


def open_session(args):
    """启动浏览器、单次导航 SSO、判定会话。返回 (proc, cdp) 或 (None, error_obj)。"""
    sso_url, err = read_sso_url(args.sso_file)
    if err:
        return None, err
    proc = launch_chromium(args)
    try:
        cdp = CDP(wait_page_target(args.port), timeout=args.timeout)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Page.navigate", {"url": sso_url})  # 票据只用这一次，不重试重登
        deadline = time.time() + args.timeout
        state = {}
        while time.time() < deadline:
            time.sleep(0.15)
            try:
                state = cdp.evaluate(
                    "({url: location.href, title: document.title, "
                    "ready: document.readyState, badge: !!document.getElementById('travel-tools-badge'), "
                    "head: (document.body ? document.body.innerText.slice(0, 200) : '')})") or {}
            except Exception:
                continue
            if state.get("ready") == "complete" and "newtravel.iccec.cn" in state.get("url", ""):
                break
        url = state.get("url", "")
        if is_login_or_error(url, state.get("title", ""), state.get("head", "")) or \
                "newtravel.iccec.cn" not in url:
            proc.terminate()
            return None, {"error": "SESSION_EXPIRED",
                          "detail": "页面落到登录/errorPage 或未进入交建通，请 Perry 刷新 SSO 链接后写入 sso-url.txt；runner 不会反复用旧票据重登"}
        if not state.get("badge"):
            log("警告：未见扩展徽标，工具调用可能超时（查 --extension-dir 是否指向扩展目录）")
        return (proc, cdp), None
    except Exception as e:
        proc.terminate()
        return None, {"error": "RUNNER_ERROR", "detail": str(e)[:300]}


def run_once(args) -> int:
    session, err = open_session(args)
    if err:
        emit(err)
        return 2 if err.get("error") == "SESSION_EXPIRED" else 1
    proc, cdp = session
    try:
        try:
            result = call_tool(cdp, args.tool, args.tool_args, args.timeout)
        except RuntimeError as e:
            if "navigated or closed" not in str(e):
                raise
            time.sleep(3)
            result = call_tool(cdp, args.tool, args.tool_args, args.timeout)
        emit(result if isinstance(result, dict) else {"result": result})
        return 0 if not (isinstance(result, dict) and result.get("error")) else 1
    finally:
        try:
            cdp.ws.close()
        except Exception:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _cdp_click(cdp, rect, label=''):
    if label and '提交' in label and label != '重新提交':
        raise RuntimeError('黑名单拒绝点击: ' + label)
    # 元素级黑名单：读坐标处实际元素文本，防标签与元素不一致
    try:
        txt = cdp.evaluate(
            "(()=>{const e=document.elementFromPoint(%s,%s);"
            "return e?(e.textContent||'').trim().slice(0,40):''})()" % (rect["x"], rect["y"])) or ""
    except Exception:
        txt = ""
    if txt and '提交' in txt and txt != '重新提交' and label != '重新提交':
        raise RuntimeError('黑名单拒绝点击(元素文本): ' + txt)
    for t in ("mousePressed", "mouseReleased"):
        cdp.call("Input.dispatchMouseEvent",
                 {"type": t, "x": rect["x"], "y": rect["y"], "button": "left", "clickCount": 1})

def _wait(cdp, expr, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if cdp.evaluate(expr):
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False

def _pick_date(cdp, label, nth, datestr):
    """CDP 真鼠标选日历日期。datestr=YYYY-MM-DD。返回 (ok, detail)。"""
    y, m, d = datestr.split("-")
    month_title = f"{int(y)}年{int(m)}月"
    rect = cdp.evaluate(
        "(()=>{const labels=[...document.querySelectorAll('*')].filter(e=>e.children.length===0"
        f"&&(e.textContent||'').trim()==={json.dumps(label, ensure_ascii=False)});"
        f"const t=labels[{nth}];if(!t)return null;"
        "const row=t.closest('.popup-component')||t.parentElement;"
        "row.scrollIntoView({block:'center'});const r=row.getBoundingClientRect();"
        "return {x:r.left+r.width/2,y:r.top+r.height/2}})()")
    if not rect:
        return False, f"{label}行未找到"
    time.sleep(0.8); _cdp_click(cdp, rect, label)
    if not _wait(cdp, f"document.body.innerText.includes({json.dumps(month_title, ensure_ascii=False)})", 10):
        return False, f"日历未打开或无{month_title}"
    rect = cdp.evaluate(
        "(()=>{const heads=[...document.querySelectorAll('*')].filter(e=>e.children.length===0"
        f"&&(e.textContent||'').trim()==={json.dumps(month_title, ensure_ascii=False)}&&e.getBoundingClientRect().width>0);"
        "if(!heads.length)return null;const vis=heads.filter(h=>{const w=h.closest('.calendarWrapper');return w&&w.getBoundingClientRect().height>100&&getComputedStyle(w).display!=='none'});const hh=vis.length?vis[vis.length-1]:heads[heads.length-1];const box=hh.closest('.monthWrapper')||hh.parentElement;"
        f"const days=[...box.querySelectorAll('*')].filter(e=>e.children.length===0&&(e.textContent||'').trim()==='{int(d)}');"
        "if(!days.length)return null;const t=days[0];t.scrollIntoView({block:'center'});"
        "const r=t.getBoundingClientRect();"
        "return {x:r.left+r.width/2,y:r.top+r.height/2,cls:t.className,"
        "pcls:t.parentElement?t.parentElement.className:''}})()")
    if not rect:
        # 虚拟列表未渲染目标月：先把月标题滚入视图再找日格
        cdp.evaluate(
            "(()=>{const heads=[...document.querySelectorAll('*')].filter(e=>e.children.length===0"
            f"&&(e.textContent||'').trim()==={json.dumps(month_title, ensure_ascii=False)});"
            "const vis=heads.filter(h=>{const w=h.closest('.calendarWrapper');"
            "return w&&w.getBoundingClientRect().height>100});"
            "if(vis.length)vis[vis.length-1].scrollIntoView({block:'start'});return vis.length})()")
        time.sleep(1.5)
        rect = cdp.evaluate(
            "(()=>{const heads=[...document.querySelectorAll('*')].filter(e=>e.children.length===0"
            f"&&(e.textContent||'').trim()==={json.dumps(month_title, ensure_ascii=False)}&&e.getBoundingClientRect().width>0);"
            "const vis=heads.filter(h=>{const w=h.closest('.calendarWrapper');"
            "return w&&w.getBoundingClientRect().height>100&&getComputedStyle(w).display!=='none'});"
            "if(!vis.length)return null;const hh=vis[vis.length-1];"
            "const box=hh.closest('.monthWrapper')||hh.parentElement;"
            f"const days=[...box.querySelectorAll('*')].filter(e=>e.children.length===0&&(e.textContent||'').trim()==='{int(d)}');"
            "if(!days.length)return null;const t=days[0];t.scrollIntoView({block:'center'});"
            "const r=t.getBoundingClientRect();"
            "return {x:r.left+r.width/2,y:r.top+r.height/2,cls:t.className,"
            "pcls:t.parentElement?t.parentElement.className:''}})()")
    if not rect:
        return False, f"{month_title}{int(d)}日单元格未找到"
    if "disabled" in (rect.get("cls","") + rect.get("pcls","")):
        return False, f"{datestr} 在日历中被禁用（过去日期）"
    time.sleep(1.2)
    rect2 = cdp.evaluate(
        "(()=>{const heads=[...document.querySelectorAll('*')].filter(e=>e.children.length===0"
        f"&&(e.textContent||'').trim()==={json.dumps(month_title, ensure_ascii=False)}&&e.getBoundingClientRect().width>0);"
        "if(!heads.length)return null;const vis=heads.filter(h=>{const w=h.closest('.calendarWrapper');return w&&w.getBoundingClientRect().height>100&&getComputedStyle(w).display!=='none'});const hh=vis.length?vis[vis.length-1]:heads[heads.length-1];const box=hh.closest('.monthWrapper')||hh.parentElement;"
        f"const days=[...box.querySelectorAll('*')].filter(e=>e.children.length===0&&(e.textContent||'').trim()==='{int(d)}');"
        "if(!days.length)return null;const r=days[0].getBoundingClientRect();"
        "return {x:r.left+r.width/2,y:r.top+r.height/2}})()")
    _cdp_click(cdp, rect2 or rect, '日期'); time.sleep(1.5)
    # 有确认按钮则点
    btn = cdp.evaluate(
        "(()=>{const boxes=[...document.querySelectorAll('.calendarWrapper,.van-popup,.popup-component,[class*=picker],[class*=calendar]')].filter(b=>b.getBoundingClientRect().height>50);"
        "if(!boxes.length)return null;const scope=boxes[boxes.length-1];"
        "const e=[...scope.querySelectorAll('button,div,span')]"
        ".filter(e=>(e.textContent||'').trim()==='确定'&&e.children.length<=1);"
        "if(!e.length)return null;const t=e[e.length-1];const r=t.getBoundingClientRect();"
        "return r.width?{x:r.left+r.width/2,y:r.top+r.height/2}:null})()")
    if btn:
        _cdp_click(cdp, btn, '确定'); time.sleep(1)
    # 日历选完不自动关：点顶部空白关闭
    _cdp_click(cdp, {"x": 195, "y": 60}, '关闭弹层'); time.sleep(1)
    val = _field_value(cdp, label, nth)
    return (datestr in val), ("ok" if datestr in val else f"日期回读未生效：{val[:60]}")


def _field_value(cdp, label, nth):
    return cdp.evaluate(
        "(()=>{const labels=[...document.querySelectorAll('*')].filter(e=>e.children.length===0"
        f"&&(e.textContent||'').trim()==={json.dumps(label, ensure_ascii=False)});"
        f"const t=labels[{nth}];if(!t)return '';const row=t.closest('.popup-component')||t.parentElement;"
        "const fm=row.querySelector('.field-main');return fm?fm.textContent.trim():row.textContent.trim()})()") or ""

def _pick_option(cdp, label, nth, value):
    """CDP 真鼠标选弹层选项，选后回读 field-main 验证，最多重试 3 次。"""
    for attempt in range(3):
        if value in _field_value(cdp, label, nth):
            return True, "ok"
        rect = cdp.evaluate(
            "(()=>{const labels=[...document.querySelectorAll('*')].filter(e=>e.children.length===0"
            f"&&(e.textContent||'').trim()==={json.dumps(label, ensure_ascii=False)});"
            f"const t=labels[{nth}];if(!t)return null;"
            "const row=t.closest('.popup-component')||t.parentElement;"
            "row.scrollIntoView({block:'center'});const r=row.getBoundingClientRect();"
            "return {x:r.left+r.width/2,y:r.top+r.height/2}})()")
        if not rect:
            return False, f"{label}行未找到"
        time.sleep(1.2); _cdp_click(cdp, rect, label); time.sleep(2)
        rect = cdp.evaluate(
            "(()=>{const e=[...document.querySelectorAll('li,div,span,p,button')]"
            f".filter(e=>e.children.length<=2&&(e.textContent||'').trim()==={json.dumps(value, ensure_ascii=False)}&&e.getBoundingClientRect().width>0&&e.getBoundingClientRect().top>-50&&e.getBoundingClientRect().top<900);"
            "if(!e.length)return null;const radios=e.filter(x=>(x.className||'').includes('van-radio'));const t=radios.length?radios[0]:e[e.length-1];t.scrollIntoView({block:'center'});"
            "const r=t.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})()")
        if not rect:
            continue
        time.sleep(1.2)
        rect = cdp.evaluate(
            "(()=>{const e=[...document.querySelectorAll('li,div,span,p,button')]"
            f".filter(e=>e.children.length<=2&&(e.textContent||'').trim()==={json.dumps(value, ensure_ascii=False)}&&e.getBoundingClientRect().width>0&&e.getBoundingClientRect().top>-50&&e.getBoundingClientRect().top<900);"
            "if(!e.length)return null;const radios=e.filter(x=>(x.className||'').includes('van-radio'));const t=radios.length?radios[0]:e[e.length-1];"
            "const r=t.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})()")
        if not rect:
            continue
        _cdp_click(cdp, rect, value); time.sleep(1.5)
        btn = cdp.evaluate(
            "(()=>{const boxes=[...document.querySelectorAll('.van-popup,.popup-component,[class*=picker]')].filter(b=>b.getBoundingClientRect().height>50);"
            "if(!boxes.length)return null;const scope=boxes[boxes.length-1];"
            "const e=[...scope.querySelectorAll('button,div,span')]"
            ".filter(e=>(e.textContent||'').trim()==='确定'&&e.children.length<=1);"
            "if(!e.length)return null;const t=e[e.length-1];const r=t.getBoundingClientRect();"
            "return r.width?{x:r.left+r.width/2,y:r.top+r.height/2}:null})()")
        if btn:
            _cdp_click(cdp, btn, '确定'); time.sleep(1.5)
    val = _field_value(cdp, label, nth)
    return (value in val), ("ok" if value in val else f"选后回读未生效：{val[:60]}")

MODE_CODES = {"国内机票": (1, "国内机票"), "火车": (2, "火车"), "汽车": (3, "汽车"),
              "其他": (4, "其他"), "国际机票": (5, "国际机票")}
CITY_CODES = {"宁波市": "NGB", "杭州市": "HGH", "吉隆坡": "KUL", "舟山市": "HSN"}  # HSN: 站点自有 citylist20191017.js 实查
CITY_IDS = {"宁波市": "330200", "杭州市": "330100", "舟山市": "330900"}

def _set_legs_vue(cdp, legs):
    """Vue 结构化赋值行程（真机实测 dataList/showValue 字段）。舟山三字码未知不猜，标注 codeUnchanged。"""
    payload = []
    for leg in legs:
        mode = MODE_CODES.get(str(leg.get("mode") or ""))
        payload.append({
            "mode": mode[0] if mode else None, "modeDesc": mode[1] if mode else leg.get("mode"),
            "from": leg.get("from"), "fromCode": CITY_CODES.get(leg.get("from")),
            "fromId": CITY_IDS.get(leg.get("from")),
            "to": leg.get("to"), "toCode": CITY_CODES.get(leg.get("to")),
            "toId": CITY_IDS.get(leg.get("to")),
            "begin": leg.get("start"), "end": leg.get("end")})
    js = """
(() => {
  const comps = [];
  for (const e of document.querySelectorAll('*')) {
    const v = e.__vue__;
    if (v && Array.isArray(v.dataList) && v.dataList[0] && 'tripMode' in v.dataList[0]) comps.push(v);
  }
  if (!comps.length) return {error: 'Vue 行程组件未找到'};
  const legs = LEGS_JSON;
  const setCity = (t, name, code, id, isFrom) => {
    if (!name) return;
    if (isFrom) { t.departureCity = name; if (code) t.departureCityCode = code; if (id) t.departureCityID = id; }
    else { t.arrivalCity = name; if (code) t.arrivalCityCode = code; if (id) t.arrivalCityID = id; }
    const vo = isFrom ? t.departureCityVo : t.arrivalCityVo;
    if (vo) {
      vo.administrativeRegion = name; vo.countryCityName = name;
      if (id) { vo.administrativeRegionId = id; vo.countryCityCode = id; }
      if (code) { vo.administrativeRegionCode = code; vo.threeLetterCode = code; }
    }
  };
  const out = [];
  legs.forEach((leg, i) => {
    for (const c of comps) {
      const t = c.dataList[i]; if (!t) continue;
      if (leg.mode != null) { t.tripMode = leg.mode; t.tripModeDesc = leg.modeDesc; }
      setCity(t, leg.from, leg.fromCode, leg.fromId, true);
      setCity(t, leg.to, leg.toCode, leg.toId, false);
      if (leg.begin) t.beginTime = leg.begin;
      if (leg.end) t.endTime = leg.end;
    }
    const t = comps[0].dataList[i];
    if (!t) { out.push({leg: i + 1, error: '行程段不存在'}); return; }
    out.push({leg: i + 1, mode: t.tripModeDesc, from: t.departureCity, fromCode: t.departureCityCode,
      to: t.arrivalCity, toCode: t.arrivalCityCode, begin: t.beginTime, end: t.endTime,
      codeUnchanged: (!leg.fromCode && !!leg.from) || (!leg.toCode && !!leg.to)});
  });
  const root = document.querySelector('.submit-apply');
  const rv = root && root.__vue__;
  if (rv) {
    const cityComps = [], dateComps = [];
    const walk = (v, d) => {
      if (d > 6) return;
      if (v.$data && 'cityList' in v.$data) cityComps.push(v);
      if (v.$data && 'showValueStartList' in v.$data && 'tipIcon' in v.$data && !('cityList' in v.$data)) dateComps.push(v);
      (v.$children || []).forEach(c => walk(c, d + 1));
    };
    walk(rv, 0);
    legs.forEach((leg, i) => {
      const c = cityComps[i];
      if (c) {
        if (leg.from) c.showValueStart = leg.from;
        if (leg.to) { c.showValueEnd = leg.to; c.showValue = leg.to; }
        if (c.$forceUpdate) c.$forceUpdate();
      }
      const dc = dateComps[i];
      if (dc) {
        if (leg.begin) { dc.showValueStart = leg.begin; dc.showValueStartList = [leg.begin]; dc.startTime = leg.begin; dc.beginTime = leg.begin; if (dc.$set) { dc.$set(dc, 'showValueStart', leg.begin); } }
        if (leg.end) { dc.showValueEnd = leg.end; dc.showValueEndList = [leg.end]; dc.endTime = leg.end; if (dc.$set) { dc.$set(dc, 'showValueEnd', leg.end); } }
        dc.showValue = [leg.begin, leg.end].filter(Boolean).join(' - ');
        if (dc.$forceUpdate) dc.$forceUpdate();
      }
    });
    if (rv.$forceUpdate) rv.$forceUpdate();
  }
  for (const c of comps) if (c.$forceUpdate) c.$forceUpdate();
  return {legsReadback: out};
})()
"""
    return cdp.evaluate(js.replace("LEGS_JSON", json.dumps(payload, ensure_ascii=False)))



def run_resubmit(args) -> int:
    """历史单重新提交：CDP 真鼠标点卡片→更多→重新提交（合成 click 无效，2026-12-17 真机实测），
    进表单后调 travel-fill-draft 只改理由/行程，停提交前。"""
    _t0, _marks = time.perf_counter(), {}
    traveler = str(args.tool_args.get("traveler") or "").strip()
    if not traveler:
        emit({"error": "缺少 traveler，未做任何点击"}); return 1
    session, err = open_session(args)
    if err:
        emit(err); return 2 if err.get("error") == "SESSION_EXPIRED" else 1
    proc, cdp = session
    _marks["open_session"] = round((time.perf_counter() - _t0) * 1000)
    try:
        cdp.call("Emulation.setDeviceMetricsOverride",
                 {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
        cdp.evaluate("(()=>{const e=[...document.querySelectorAll('button,a,span,div,p')]"
                     ".filter(e=>(e.textContent||'').trim()==='更多申请'&&e.children.length<=2);"
                     "e[0]&&e[0].click();return e.length})()")
        list_cond = f"location.hash.includes('approveIndex') && document.body.innerText.includes({json.dumps(traveler, ensure_ascii=False)})"
        if not _wait(cdp, list_cond, 8):
            cdp.evaluate("(()=>{const e=[...document.querySelectorAll('button,a,span,div,p')]"
                         ".filter(e=>(e.textContent||'').trim()==='更多申请'&&e.children.length<=2);"
                         "e[0]&&e[0].click();return e.length})()")
            if not _wait(cdp, list_cond, 12):
                emit({"error": f"申请列表未出现「{traveler}」历史单，未乱点"}); return 1
        _marks["list_wait"] = round((time.perf_counter() - _t0) * 1000)
        rect = cdp.evaluate(
            "(()=>{const c=[...document.querySelectorAll('.applyItem-box')]"
            f".find(e=>(e.textContent||'').includes({json.dumps(traveler, ensure_ascii=False)}));"
            "if(!c)return null;c.scrollIntoView({block:'center'});"
            "const r=c.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+50,"
            "card:c.textContent.replace(/\s+/g,' ').slice(0,200)}})()")
        if not rect:
            emit({"error": "历史卡片元素未找到（页面改版），未乱点"}); return 1
        time.sleep(0.4)  # scrollIntoView 滚动稳定后再取坐标（删此等待实测点不进详情）
        rect2 = cdp.evaluate(
            "(()=>{const c=[...document.querySelectorAll('.applyItem-box')]"
            f".find(e=>(e.textContent||'').includes({json.dumps(traveler, ensure_ascii=False)}));"
            "if(!c)return null;const r=c.getBoundingClientRect();"
            "return {x:r.left+r.width/2,y:r.top+50}})()")
        _cdp_click(cdp, rect2 or rect, '历史卡片')
        if not _wait(cdp, "location.hash.includes('busTripApproveDetail')"):
            emit({"error": "点卡片未进详情，已停下", "sourceCard": rect.get("card")}); return 1
        detail_cond = (
            "location.hash.includes('busTripApproveDetail') "
            f"&& document.body.innerText.includes({json.dumps(traveler, ensure_ascii=False)}) "
            "&& [...document.querySelectorAll('button,a,span,div')].some(e=>(e.textContent||'').trim()==='更多')"
        )
        _wait(cdp, detail_cond, 15)
        detail = cdp.evaluate("document.body.innerText.slice(0,800)") or ""
        if traveler not in detail:
            emit({"error": f"进错详情（非{traveler}），已停下未操作", "detailHead": detail[:200]}); return 1
        _marks["detail"] = round((time.perf_counter() - _t0) * 1000)
        rect = cdp.evaluate(
            "(()=>{const e=[...document.querySelectorAll('button,a,span,div')]"
            ".filter(e=>(e.textContent||'').trim()==='更多');if(!e.length)return null;"
            "const t=e[e.length-1];"
            "const r=t.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})()")
        if not rect:
            emit({"error": "详情页无「更多」按钮，已停下"}); return 1
        _wait(cdp, "document.body.innerText.includes('审批记录')", 10)
        time.sleep(0.8)  # 详情页渲染稳定（太早点「更多」菜单不开，2026-12-17 实测）
        rect = cdp.evaluate(
            "(()=>{const e=[...document.querySelectorAll('button,a,span,div')]"
            ".filter(e=>(e.textContent||'').trim()==='更多');if(!e.length)return null;"
            "const t=e[e.length-1];const r=t.getBoundingClientRect();"
            "return {x:r.left+r.width/2,y:r.top+r.height/2}})()") or rect
        _cdp_click(cdp, rect, '更多')
        if not _wait(cdp, "document.body.innerText.includes('重新提交')", 3):
            # 菜单未开才重试：仍在详情页且菜单项不存在，重取坐标（Quick 评审）
            if cdp.evaluate("location.hash.includes('busTripApproveDetail') && !document.body.innerText.includes('重新提交')"):
                rect = cdp.evaluate(
                    "(()=>{const e=[...document.querySelectorAll('button,a,span,div')]"
                    ".filter(e=>(e.textContent||'').trim()==='更多');if(!e.length)return null;"
                    "const t=e[e.length-1];const r=t.getBoundingClientRect();"
                    "return {x:r.left+r.width/2,y:r.top+r.height/2}})()") or rect
                _cdp_click(cdp, rect, '更多')
            if not _wait(cdp, "document.body.innerText.includes('重新提交')", 7):
                emit({"error": "「更多」菜单无「重新提交」，已停下"}); return 1
        rect = cdp.evaluate(
            "(()=>{const e=[...document.querySelectorAll('button,a,span,div,li')]"
            ".filter(e=>(e.textContent||'').trim()==='重新提交'&&e.children.length<=2);"
            "if(!e.length)return null;const radios=e.filter(x=>(x.className||'').includes('van-radio'));const t=radios.length?radios[0]:e[e.length-1];"
            "const r=t.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})()")
        if not rect:
            emit({"error": "「重新提交」元素未定位，已停下"}); return 1
        _cdp_click(cdp, rect, '重新提交')
        if not _wait(cdp, "location.hash.includes('submitApply')", 4):
            # 仍在详情页且菜单项仍在才重试，重取坐标，防误点新页面（Quick 评审硬问题）
            if cdp.evaluate("location.hash.includes('busTripApproveDetail') && document.body.innerText.includes('重新提交')"):
                rect = cdp.evaluate(
                    "(()=>{const e=[...document.querySelectorAll('button,a,span,div,li')]"
                    ".filter(e=>(e.textContent||'').trim()==='重新提交'&&e.children.length<=2);"
                    "if(!e.length)return null;const t=e[e.length-1];"
                    "const r=t.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})()") or rect
                _cdp_click(cdp, rect, '重新提交')
            if not _wait(cdp, "location.hash.includes('submitApply')", 11):
                emit({"error": "点「重新提交」后表单未出现，已停下，未提交"}); return 1
        _wait(cdp, "document.body.innerText.includes('出差理由') && document.querySelector('textarea,input')", 10)
        _marks["form"] = round((time.perf_counter() - _t0) * 1000)
        fill_args = {}
        if args.tool_args.get("reason"):
            fill_args["出差理由"] = args.tool_args["reason"]
        legs = args.tool_args.get("legs") or []
        result = call_tool(cdp, "travel-fill-draft", fill_args, args.timeout)
        _marks["fill"] = round((time.perf_counter() - _t0) * 1000)
        if legs:  # 等行程组件渲染齐（太早赋值第二段不存在，2026-12-17 实测）
            _wait(cdp, "(()=>{for(const e of document.querySelectorAll('*')){const v=e.__vue__;"
                       f"if(v&&Array.isArray(v.dataList)&&v.dataList.length>={len(legs)})return true}}return false}})()", 8)
        vue_result = _set_legs_vue(cdp, legs)
        _marks["vue"] = round((time.perf_counter() - _t0) * 1000)
        time.sleep(0.3)
        still_form = cdp.evaluate("location.hash.includes('submitApply')")
        if not still_form:
            emit({"error": "流程末断言失败：不在表单页，可能已离开/提交，已停下"}); return 1
        readback = cdp.evaluate(
            "(()=>{const t=document.body.innerText;return t.slice(0,1200)})()")
        emit({"ok": not (isinstance(result, dict) and result.get("error"))
              and not (isinstance(vue_result, dict) and vue_result.get("error")),
              "traveler": traveler, "fill": result, "vue": vue_result,
              "formExcerpt": readback,
              "timing_ms": _marks,
              "note": "草稿已填，停在提交前，未提交"})
        return 0 if not (isinstance(result, dict) and result.get("error")) else 1
    finally:
        try: cdp.ws.close()
        except Exception: pass
        proc.terminate()


def run_daemon(args) -> int:
    """保活模式：会话打开后定时探活 travel-check-page；会话过期则报错退出，
    由 systemd Restart=on-failure 拉起——但 SSO 文件未刷新时每次只试一次导航，
    探活间隔内不重登。Perry 刷新 sso-url.txt 后服务自恢复。"""
    session, err = open_session(args)
    if err:
        emit(err)
        # 退出码 2 + RestartSec 拉长，避免拿旧票据高频重试
        return 2
    proc, cdp = session
    log(f"探活中：每 {args.probe_interval}s 调 travel-check-page")
    try:
        while True:
            result = call_tool(cdp, "travel-check-page", {}, args.timeout)
            emit({"probe": result, "ts": int(time.time())})
            if isinstance(result, dict) and result.get("error"):
                log("探活失败，退出等 systemd 拉起（先确认 SSO 是否需刷新）")
                return 1
            time.sleep(args.probe_interval)
    except KeyboardInterrupt:
        return 0
    finally:
        try:
            cdp.ws.close()
        except Exception:
            pass
        proc.terminate()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="dell 差旅 runner（不提交、不存凭证）")
    ap.add_argument("--tool", default="travel-check-page",
                    choices=["travel-check-page", "travel-list-my-trips",
                             "travel-fill-draft", "travel-resubmit-history"])
    ap.add_argument("--args-json", default="{}", help="工具参数 JSON，如 '{\"traveler\":\"林文\",...}'")
    ap.add_argument("--sso-file", default=os.path.join(DEFAULT_HOME, "sso-url.txt"))
    ap.add_argument("--extension-dir", default=os.path.join(DEFAULT_HOME, "extension"))
    ap.add_argument("--profile-dir", default=os.path.join(DEFAULT_HOME, "profile"))
    ap.add_argument("--port", type=int, default=19222)
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--chromium", default=None)
    ap.add_argument("--resubmit", action="store_true", help="历史单重新提交流程（CDP 真鼠标）")
    ap.add_argument("--daemon", action="store_true", help="保活探活模式（systemd 用）")
    ap.add_argument("--probe-interval", type=float, default=300.0)
    ap.add_argument("--check-config", action="store_true",
                    help="只检查配置（SSO 文件/Chromium/扩展目录）不启动浏览器，不打印 SSO 内容")
    args = ap.parse_args(argv)
    try:
        args.tool_args = json.loads(args.args_json)
        if not isinstance(args.tool_args, dict):
            raise ValueError("args-json 必须是 JSON 对象")
    except (json.JSONDecodeError, ValueError) as e:
        ap.error(f"--args-json 无效: {e}")
    return args


def check_config(args) -> int:
    _, sso_err = read_sso_url(args.sso_file)
    report = {
        "sso_file_present": sso_err is None,
        "chromium": find_chromium(args.chromium),
        "extension_dir_exists": os.path.isdir(args.extension_dir),
        "profile_dir": args.profile_dir,
    }
    if sso_err:
        report["error"] = sso_err["error"]
        report["detail"] = sso_err["detail"]
    emit(report)
    return 0 if not sso_err else 2


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.check_config:
        return check_config(args)
    return run_daemon(args) if args.daemon else (run_resubmit(args) if args.resubmit else run_once(args))


if __name__ == "__main__":
    sys.exit(main())

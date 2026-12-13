# -*- coding: utf-8 -*-
"""
问卷星「抢名额」脚本（Edge + CDP 直连浏览器，不依赖任何第三方驱动）

原理：
  1. 提前启动 Edge 打开报名页做预热（DNS/TLS/静态资源全部走缓存）；
  2. 用 HTTP 的 Date 响应头校准本机时钟与服务端的偏差；
  3. 到点后用 Page.navigate 刷新页面，毫秒级抢在别人前面拿到「已开放」的表单；
  4. 直接在页面里用 JS 填好答案（比模拟人手快几十倍），立即点击「提交」；
  5. 如果弹出阿里云智能验证码，自动点一下验证按钮；提交结果实时打印。

用法（建议 17:58 前把下面的 MY_INFO 改成自己的信息，再运行）：
  python 抢活动脚本.py              # 等到 18:00:00 自动抢
  python 抢活动脚本.py --now        # 立即执行一轮（错过时间点时用）
  python 抢活动脚本.py --test       # 只测试填表逻辑，不点提交（用公开问卷验证）
  python 抢活动脚本.py --peek       # 打开页面，打印题目结构后退出（不填写、不提交）

依赖：websocket-client（Anaconda 已自带）、requests；需要本机安装 Edge 或 Chrome。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import time
import urllib.request
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
from websocket import create_connection

# ============================== 需要你修改的配置 ==============================

URL = "https://www.wjx.top/vm/r68NMH9.aspx"

# 活动开放时间（北京时间）
START_TIME = dt.datetime(2026, 11, 17, 19, 30, 0)

# 你的个人信息：键名会在题干里做"包含匹配"，也会匹配输入框的 verify 属性
MY_INFO = {
    "姓名": "李应亮",
    "学号": "2670152",
    "年级": "研一",
    "学院": "机械工程与自动化学院",
    "专业": "机械工程",
    "班级": "机研2608",
    "手机": "17839765032",
    "电话": "17839765032",
    "邮箱": "3099834902@qq.com",
}

# 必填文本题没匹配上时填什么（留空则跳过并告警）
DEFAULT_TEXT = "无"

# 选择题优先选中的选项关键词（按顺序匹配，命中即选）
CHOICE_PREFER = ["研一", "是", "参加", "确认", "同意", "我同意"]

# 都没命中时：first = 选第一个选项；skip = 不选
CHOICE_FALLBACK = "first"

# 提前多少秒开始预热浏览器
PREWARM_SECONDS = 20

# 提交后等待结果的最长秒数
RESULT_TIMEOUT = 40

# 屏蔽统计/埋点请求，能让页面加载快一点（不影响功能）
BLOCK_TRACKERS = True

# 浏览器可执行文件路径（留空自动查找）
EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]

CDP_PORT = 9333
BROWSER_PROFILE = Path(__file__).with_name("edge_profile")

# ============================================================================


def log(msg: str) -> None:
    now = dt.datetime.now()
    print(f"[{now:%H:%M:%S}.{now.microsecond // 1000:03d}] {msg}", flush=True)


# ----------------------------- 浏览器（CDP 直连） -----------------------------


class Browser:
    def __init__(self, port: int = CDP_PORT, headless: bool = False, insecure: bool = False) -> None:
        self.port = port
        self.headless = headless
        self.insecure = insecure
        self.proc: subprocess.Popen | None = None
        self.ws = None
        self._msg_id = 0

    # ---- 启动 / 关闭 ----
    def start(self) -> None:
        exe = next((p for p in EDGE_CANDIDATES if os.path.exists(p)), None)
        if not exe:
            raise SystemExit("没有找到 Edge/Chrome，请手动修改 EDGE_CANDIDATES")
        BROWSER_PROFILE.mkdir(parents=True, exist_ok=True)
        args = [
            exe,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={BROWSER_PROFILE}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--disable-popup-blocking",
            "--window-size=1280,900",
            "about:blank",
        ]
        if self.headless:
            args.insert(-1, "--headless=new")
        if self.insecure:
            args.insert(-1, "--ignore-certificate-errors")
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        ws_url = None
        for _ in range(120):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=1) as r:
                    pages = [t for t in json.load(r) if t.get("type") == "page"]
                if pages:
                    ws_url = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            time.sleep(0.1)
        if not ws_url:
            raise SystemExit("浏览器调试端口未就绪，请检查是否有其它程序占用端口")
        self.ws = create_connection(ws_url, timeout=30, max_size=None)
        self.cmd("Page.enable")
        self.cmd("Runtime.enable")
        if BLOCK_TRACKERS:
            try:
                self.cmd("Network.enable")
                self.cmd(
                    "Network.setBlockedURLs",
                    urls=["*sojump*", "*aliyuncs*", "*google-analytics*",
                          "*hm.baidu*", "*cnzz*", "*tongji*"],
                )
            except Exception:
                pass

    def close(self) -> None:
        try:
            if self.ws:
                self.cmd("Browser.close")
        except Exception:
            pass
        time.sleep(0.3)
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    # ---- 基础命令 ----
    def cmd(self, method: str, **params) -> dict:
        self._msg_id += 1
        mid = self._msg_id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method} 失败: {msg['error']}")
                return msg.get("result", {})

    def eval(self, expression: str, timeout: int = 15_000):
        res = self.cmd(
            "Runtime.evaluate",
            expression=expression,
            returnByValue=True,
            awaitPromise=True,
            timeout=timeout,
        )
        result = res.get("result", {})
        if result.get("subtype") == "error":
            raise RuntimeError(result.get("description", "JS 执行出错"))
        if res.get("exceptionDetails"):
            raise RuntimeError(res["exceptionDetails"].get("text", "JS 执行出错"))
        return result.get("value")

    def navigate(self, url: str, timeout: float = 10.0) -> None:
        self.cmd("Page.navigate", url=url)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.eval("document.readyState === 'complete'", timeout=1500):
                    return
            except Exception:
                pass
            time.sleep(0.03)

    def wait_js(self, expression: str, timeout: float = 10.0, interval: float = 0.03) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.eval(expression, timeout=1500):
                    return True
            except Exception:
                pass
            time.sleep(interval)
        return False

    def screenshot(self, path: Path) -> None:
        data = self.cmd("Page.captureScreenshot", format="png").get("data")
        if data:
            import base64

            path.write_bytes(base64.b64decode(data))


# ------------------------------- 页面内填写逻辑 -------------------------------

FILL_JS = r"""
(cfg) => {
  const clean = (s) => (s || '').replace(/[\s\u00a0*：:]/g, '');
  const fields = Array.from(document.querySelectorAll('div.field[topic]'));
  const result = [];

  const matchText = (title, verify) => {
    for (const [key, value] of cfg.textRules) {
      if (!value) continue;
      if (title.includes(key) || (verify && verify.includes(key))) {
        return { key, value };
      }
    }
    return null;
  };

  for (const f of fields) {
    const topic = f.getAttribute('topic') || '';
    const type = f.getAttribute('type') || '';
    const req = f.getAttribute('req') === '1';
    const titleEl = f.querySelector('.topichtml') || f.querySelector('.field-label');
    const title = clean(titleEl ? titleEl.textContent : '').slice(0, 40);
    if (f.getAttribute('nhide') === '1' || f.style.display === 'none') {
      result.push({ topic, title, type, status: '跳过(隐藏题)' });
      continue;
    }

    // 填空 / 多行文本
    if (type === '1' || type === '2') {
      const el = f.querySelector(
        "input[type=text],input[type=tel],input[type=number],input[type=email],input[type=date],textarea"
      );
      if (!el) {
        result.push({ topic, title, type, status: '跳过(无输入框)' });
        continue;
      }
      const verify = el.getAttribute('verify') || '';
      const hit = matchText(title, verify);
      const value = hit ? hit.value : req ? cfg.defaultText : '';
      if (!value) {
        result.push({ topic, title, type, status: '跳过(无内容)' });
        continue;
      }
      el.focus();
      el.value = value;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      result.push({ topic, title, type, value, by: hit ? hit.key : '默认值' });
      continue;
    }

    // 下拉框
    const select = f.querySelector('select');
    if (select && select.options.length) {
      let idx = 1;
      for (const pref of cfg.choicePrefer) {
        const i = Array.from(select.options).findIndex((o) => clean(o.textContent).includes(pref));
        if (i > 0) { idx = i; break; }
      }
      select.selectedIndex = idx;
      select.dispatchEvent(new Event('change', { bubbles: true }));
      result.push({ topic, title, type, value: select.options[idx].textContent.trim() });
      continue;
    }

    // 单选 / 多选 / 量表
    const opts = Array.from(f.querySelectorAll('.ui-radio,.ui-checkbox'))
      .map((o) => {
        const inp = o.querySelector('input');
        const lab = o.querySelector('.label') || o.querySelector('label');
        return inp ? { inp, lab, text: clean(lab ? lab.textContent : '') } : null;
      })
      .filter(Boolean);

    if (!opts.length) {
      result.push({ topic, title, type, status: '跳过(不支持的题型)' });
      continue;
    }

    let chosen = null;
    for (const pref of cfg.choicePrefer) {
      const hit = opts.find((o) => o.text.includes(pref));
      if (hit) { chosen = hit; break; }
    }
    if (!chosen && cfg.choiceFallback === 'first') chosen = opts[0];
    if (!chosen) {
      result.push({ topic, title, type, status: '跳过(未选中)' });
      continue;
    }
    const isCheckbox = chosen.inp.type === 'checkbox';
    if (!isCheckbox) chosen.inp.checked = true;
    // 点一下选项文字，让问卷星自己的选中逻辑/样式同步（跳题等也才会生效）
    if (chosen.lab) chosen.lab.click();
    if (!chosen.inp.checked) {
      chosen.inp.checked = true;
      chosen.inp.dispatchEvent(new Event('change', { bubbles: true }));
    }
    result.push({ topic, title, type, value: chosen.text });
  }
  return result;
}
"""

CHECK_JS = r"""
(() => {
  const g = (id) => document.getElementById(id);
  const visible = (el) => !!el && getComputedStyle(el).display !== 'none' && el.offsetWidth > 0 && el.offsetHeight > 0;
  const err = g('ValError');
  let alertText = '';
  for (const el of document.querySelectorAll('.layui-layer-content,.layui-layer-msg')) {
    if (visible(el) && (el.innerText || '').trim()) { alertText = el.innerText.trim().slice(0, 120); break; }
  }
  return {
    url: location.href,
    ready: document.readyState,
    fields: document.querySelectorAll('div.field[topic]').length,
    submitReady: visible(g('ctlNext')),
    tip: g('divTip') ? (g('divTip').innerText || '').trim().slice(0, 120) : '',
    error: err ? (err.innerText || '').trim().slice(0, 200) : '',
    alertText,
    captcha: visible(g('captchaOut')) || visible(g('captchaWrap')),
    body: (document.body.innerText || '').slice(-300),
  };
})()
"""


def auto_click_buttons(b: Browser, keywords: list[str]) -> None:
    """在页面中从上到下查找包含关键词的按钮/单选框/标签并点击"""
    js = f"""
    (() => {{
        const keywords = {json.dumps(keywords)};
        // 查找所有可能的点击目标：按钮、单选复选框、label标签、链接、带点击角色的元素
        const selectors = 'button, input[type="button"], input[type="submit"], input[type="checkbox"], input[type="radio"], label, a, div[role="button"], span[role="checkbox"], .ui-checkbox, .ui-radio';
        const elements = Array.from(document.querySelectorAll(selectors));
        
        // 按照元素在页面中的纵向位置（从上到下）排序
        elements.sort((a, b) => {{
            const ra = a.getBoundingClientRect();
            const rb = b.getBoundingClientRect();
            return ra.top - rb.top;
        }});

        const clicked = [];
        for (const el of elements) {{
            const rect = el.getBoundingClientRect();
            // 必须是可见元素
            if (rect.width === 0 || rect.height === 0 || window.getComputedStyle(el).display === 'none' || window.getComputedStyle(el).visibility === 'hidden') {{
                continue;
            }}
            const text = (el.innerText || el.value || el.textContent || '').trim();
            for (const kw of keywords) {{
                if (text.includes(kw)) {{
                    try {{
                        el.click();
                        clicked.push(text.slice(0, 20) || kw);
                        break;
                    }} catch (e) {{}}
                }}
            }}
        }}
        return clicked.length > 0 ? "依次点击了: " + clicked.join(', ') : "未找到匹配的目标";
    }})()
    """
    try:
        res = b.eval(js)
        log(f"页面按钮检测: {res}")
    except Exception as e:
        log(f"点击按钮检测出错: {e}")


def fill_form(b: Browser) -> list:
    cfg = {
        "textRules": list(MY_INFO.items()),
        "defaultText": DEFAULT_TEXT,
        "choicePrefer": CHOICE_PREFER,
        "choiceFallback": CHOICE_FALLBACK,
    }
    return b.eval(f"({FILL_JS})({json.dumps(cfg)})") or []


def print_fill_report(rows: list) -> None:
    log(f"共解析到 {len(rows)} 道题：")
    for r in rows:
        status = r.get("status") or ""
        value = f"= {r['value']}" if "value" in r else status
        log(f"    [{r.get('type')}] {r.get('title')}  {value}")


# --------------------------------- 时间同步 ---------------------------------


def clock_offset() -> float:
    """返回 (服务端时间 - 本机时间) 的秒数，失败返回 0。"""
    for _ in range(3):
        try:
            t0 = time.time()
            r = requests.head(URL, timeout=5, allow_redirects=True,
                              headers={"User-Agent": "Mozilla/5.0"})
            t1 = time.time()
            date = r.headers.get("Date")
            if date:
                server = parsedate_to_datetime(date).timestamp()
                return server - (t0 + t1) / 2
        except Exception:
            pass
        time.sleep(0.5)
    return 0.0


def sleep_until(target_ts: float) -> None:
    while True:
        left = target_ts - time.time()
        if left <= 0:
            return
        if left > 0.25:
            time.sleep(min(left - 0.2, 1.0))
        elif left > 0.02:
            time.sleep(0.005)


# ------------------------------- 抢名额主流程 -------------------------------


def open_form(b: Browser, start_ts: float, offset: float) -> bool:
    """在开放时间点反复刷新，直到解析出题目。"""
    while True:
        try:
            # 跳过封面「立即报名」，省掉一次页面跳转
            b.eval("try{sessionStorage.setItem('skipfm','1')}catch(e){}", timeout=2000)
        except Exception:
            pass
        # 加时间戳参数，避免浏览器把「未开放」的页面缓存住
        try:
            b.cmd("Page.navigate", url=f"{URL}{'&' if '?' in URL else '?'}t={int(time.time() * 1000)}")
        except Exception:
            time.sleep(0.02)
            continue

        # DOM 一解析出题目就立刻返回，不等图片/统计脚本
        t_end = time.time() + 0.8
        while time.time() < t_end:
            try:
                if b.eval("document.querySelectorAll('div.field[topic]').length > 0", timeout=600):
                    return True
            except Exception:
                pass
            time.sleep(0.01)

        if time.time() + offset > start_ts + 30:
            return False


UNANSWERED_JS = r"""
(() => {
  const bad = [];
  for (const f of document.querySelectorAll('div.field[topic][req="1"]')) {
    if (f.getAttribute('nhide') === '1' || f.style.display === 'none') continue;
    const type = f.getAttribute('type');
    let ok = true;
    if (type === '1' || type === '2') {
      const el = f.querySelector('input[type=text],input[type=tel],input[type=number],input[type=email],textarea');
      ok = !!el && !!el.value.trim();
    } else if (f.querySelector('select')) {
      ok = f.querySelector('select').selectedIndex > 0;
    } else if (f.querySelector('.ui-radio,.ui-checkbox')) {
      ok = !!f.querySelector('input:checked');
    }
    if (!ok) {
      const t = f.querySelector('.topichtml') || f.querySelector('.field-label');
      bad.push(((t ? t.textContent : '') || '').trim().slice(0, 30));
    }
  }
  return bad;
})()
"""


def click_point(b: Browser, x: float, y: float) -> None:
    for kind in ("mousePressed", "mouseReleased"):
        b.cmd("Input.dispatchMouseEvent", type=kind, x=x, y=y,
              button="left", clickCount=1)


def handle_captcha(b: Browser) -> None:
    """阿里云智能验证：用真实鼠标点一下验证区域（多数情况一次点击即可通过）。"""
    box = b.eval(
        """(() => {
            const el = document.querySelector('#aliyunCaptcha-window-popup')
                    || document.querySelector('#aliyunCaptcha-captcha-body')
                    || document.querySelector('#captcha');
            if (!el) return null;
            const r = el.getBoundingClientRect();
            if (r.width < 10 || r.height < 10) return null;
            return { x: r.x, y: r.y, w: r.width, h: r.height };
        })()"""
    )
    if box:
        # 智能验证的勾选框通常在左下/左侧，点左侧中部最稳
        click_point(b, box["x"] + min(35, box["w"] / 2), box["y"] + box["h"] / 2)
        return
    btn = b.eval(
        """(() => {
            const b = document.getElementById('captchabtn');
            if (!b) return null;
            const r = b.getBoundingClientRect();
            return { x: r.x, y: r.y, w: r.width, h: r.height };
        })()"""
    )
    if btn:
        click_point(b, btn["x"] + btn["w"] / 2, btn["y"] + btn["h"] / 2)


def submit_and_watch(b: Browser) -> str:
    """点击提交并等待结果，返回成功/失败描述。"""
    clicked = False
    captcha_tries = 0
    warned = False
    deadline = time.time() + RESULT_TIMEOUT

    while time.time() < deadline:
        try:
            st = b.eval(CHECK_JS) or {}
        except Exception:
            time.sleep(0.03)
            continue

        body = st.get("body", "")
        if "提交成功" in body or "complete.aspx" in st.get("url", ""):
            return "成功：问卷已提交"

        if st.get("captcha"):
            if captcha_tries < 3:
                log("触发人机验证，自动点击验证框…")
                handle_captcha(b)
                captcha_tries += 1
                time.sleep(0.4)
                continue
            if not warned:
                log("★ 验证码需要人工拖动/点选，请立刻在浏览器窗口里完成验证！")
                warned = True
                deadline = time.time() + 180
            time.sleep(0.1)
            continue

        if not clicked and st.get("submitReady"):
            try:
                b.eval("document.getElementById('ctlNext').click()")
            except Exception:
                pass
            clicked = True
            log("已点击「提交」")
            time.sleep(0.1)
            continue

        err = st.get("error", "")
        if clicked and err and "安全校验" not in err and "验证" not in err:
            return f"失败：{err}"

        alert_text = st.get("alertText", "")
        if clicked and alert_text:
            return f"失败：{alert_text}（可能需要手动补填）"

        time.sleep(0.03)

    return "超时：未拿到明确结果，请查看浏览器窗口"


def ensure_form_visible(b: Browser) -> None:
    """个别情况下封面没被跳过，点一下「立即报名」把表单放出来。"""
    st = b.eval(CHECK_JS) or {}
    if st.get("submitReady") or not st.get("fields"):
        return
    try:
        b.eval(
            "(() => {const s=document.getElementById('slideChunk');"
            "if(s){s.click(); return true;} return false;})()"
        )
    except Exception:
        return
    # 点封面会触发一次整页刷新
    b.wait_js("document.querySelectorAll('div.field[topic]').length > 0", timeout=4, interval=0.02)
    b.wait_js("document.readyState === 'complete'", timeout=4, interval=0.02)


def run(args) -> None:
    start_ts = START_TIME.replace(tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp()
    offset = 0.0 if args.now else clock_offset()
    if offset:
        log(f"服务端时钟偏差 {offset:+.3f}s")
    log(f"目标：{URL}")
    log(f"开放时间：{START_TIME:%Y-%m-%d %H:%M:%S}（北京时间）")

    b = Browser(headless=args.headless, insecure=args.insecure)
    b.start()
    keep_open = False
    try:
        if args.test:
            test_fill(b)
            return
        if args.peek:
            b.navigate(URL)
            rows = b.eval(
                "Array.from(document.querySelectorAll('div.field[topic]')).map(f=>({"
                "topic:f.getAttribute('topic'),type:f.getAttribute('type'),"
                "title:((f.querySelector('.topichtml')||f.querySelector('.field-label')||{}).innerText||'').trim()}))"
            )
            log(f"页面题目（{len(rows or [])} 道）：")
            for r in rows or []:
                log(f"    [{r['type']}] {r['title']}")
            return

        if not args.now:
            open_in = start_ts - offset - time.time()
            if open_in > PREWARM_SECONDS:
                log(f"距开放还有 {open_in:.0f}s，先等一会儿…")
                sleep_until(start_ts - offset - PREWARM_SECONDS)
            log("预热浏览器（缓存页面与静态资源）…")
            b.navigate(URL)
            b.eval("try{sessionStorage.setItem('skipfm','1')}catch(e){}")
            sleep_until(start_ts - offset - 0.05)

        log("开始刷新抢表单…")
        if not open_form(b, start_ts, offset):
            log("页面一直没出题目，可能报名还没开放或名额已满")
            b.screenshot(Path(__file__).with_name("debug.png"))
            return
        log("表单已加载，开始填写…")

        ensure_form_visible(b)
        rows = fill_form(b)
        auto_click_buttons(b, ["同意", "点击同意", "开始报名", "立即报名", "提交", "确定", "确认", "下一步"])
        print_fill_report(rows)

        b.wait_js("document.readyState === 'complete'", timeout=3)

        # 复核必填项（页面 JS 初始化有可能把我们填的内容重置），缺了就补一次
        missing = b.eval(UNANSWERED_JS) or []
        if missing:
            log(f"有 {len(missing)} 道必填题未填：{'、'.join(missing)}，正在补填…")
            fill_form(b)
            missing = b.eval(UNANSWERED_JS) or []
            if missing:
                log(f"仍有必填题未填：{'、'.join(missing)}（可能会提交失败）")

        result = submit_and_watch(b)
        log(result)
        b.screenshot(Path(__file__).with_name("result.png"))
        log("截图已保存：result.png")

        if result.startswith("成功"):
            log("★ 抢到了！浏览器关闭")
        else:
            # 失败/超时就把浏览器留着，方便你手动补填后立刻再提交
            keep_open = True
            log("浏览器保持打开，可手动检查后点击「提交」")
            if args.keep:
                input("按回车关闭浏览器…")
                keep_open = False
    finally:
        if keep_open:
            log("脚本退出，浏览器继续运行（自行关闭即可）")
        else:
            b.close()


def test_fill(b: Browser) -> None:
    """在公开问卷上验证填写逻辑（不提交）。"""
    test_url = "https://ks.wjx.com/vm/wFu1Fws.aspx"
    b.navigate(test_url, timeout=20)
    count = b.eval("document.querySelectorAll('div.field[topic]').length")
    log(f"已打开测试问卷，题目数：{count}")
    rows = fill_form(b)
    print_fill_report(rows)
    checked = b.eval("document.querySelectorAll('input[type=radio]:checked,input[type=checkbox]:checked').length")
    log(f"已勾选选项数：{checked}")
    b.screenshot(Path(__file__).with_name("test_fill.png"))
    log("已填写（未提交），截图：test_fill.png")


def main() -> None:
    parser = argparse.ArgumentParser(description="问卷星抢名额脚本")
    parser.add_argument("--now", action="store_true", help="立即执行一轮，不等开放时间")
    parser.add_argument("--test", action="store_true", help="只验证填写逻辑，不提交")
    parser.add_argument("--peek", action="store_true", help="只打印题目结构")
    parser.add_argument("--headless", action="store_true", help="无头模式（验证码无法人工处理）")
    parser.add_argument("--insecure", action="store_true", help="忽略证书错误（仅调试用）")
    parser.add_argument("--keep", action="store_true", help="结束后停住，手动回车再关闭浏览器")
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()

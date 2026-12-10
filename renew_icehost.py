#!/usr/bin/env python3
"""
IceHost.pl 免费服 —— GitHub Actions 续期 + 保活
==============================================
在 GitHub runner 上：
  1. 用真 Chromium（手动起 + --remote-debugging-port，不带自动化标志）挂 CDP
  2. 过 Cloudflare + 面板自带 WAF，登录面板
  3. POST /api/client/freeservers/<uuid>/renew 续期 +6h（撞冷却则视为正常）
  4. 服务器不在 RUNNING 就用 WebSocket 发 start
  5. 可选 Telegram 通知

环境变量:
  必需  ICEHOST_EMAIL / ICEHOST_PW
  可选  TG_BOT_TOKEN / TG_CHAT_ID
  可选  ICEHOST_UUID (默认 7aaf1e7c)
"""
import os, sys, json, time, subprocess, urllib.request, urllib.parse, datetime, tempfile, shutil, re

UUID = os.environ.get("ICEHOST_UUID", "7aaf1e7c").strip()
FULL = os.environ.get("ICEHOST_FULL_UUID", "").strip()
BASE = "https://dash.icehost.pl"
EMAIL = os.environ.get("ICEHOST_EMAIL", "").strip()
PW = os.environ.get("ICEHOST_PW", "").strip()
TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TG_CHAT_ID", "").strip()
PROXY = os.environ.get("PROXY", "").strip()          # 例: socks5://127.0.0.1:1080
DEBUG = os.environ.get("DEBUG", "0") == "1"

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))
def bj():
    return datetime.datetime.now(TZ_CN).strftime("%m-%d %H:%M:%S")

LOG = []
def log(*a):
    s = " ".join(str(x) for x in a)
    LOG.append(s)
    print(s, flush=True)

def tg(text):
    if not TG_TOKEN or not TG_CHAT:
        return
    try:
        u = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage?chat_id={TG_CHAT}&text=" + urllib.parse.quote(text)
        urllib.request.urlopen(u, timeout=20).read()
    except Exception as e:
        log("TG 通知失败:", e)

def die(msg, code=1):
    log("FATAL:", msg)
    tg(f"❌ IceHost 续期失败: {msg}")
    sys.exit(code)


def main():
    if not EMAIL or not PW:
        die("缺少 ICEHOST_EMAIL / ICEHOST_PW")
    log(f"=== IceHost renew @ {bj()} (BJ) ===")

    # runner 出口 IP（诊断用）
    try:
        ip = urllib.request.urlopen("https://api.ipify.org", timeout=15).read().decode()
        log("runner IP:", ip)
    except Exception:
        log("runner IP: 取不到")
    if PROXY:
        try:
            out = subprocess.run(["curl", "-s", "--max-time", "20", "-x", PROXY, "https://api.ipify.org"],
                                 capture_output=True, text=True, timeout=30)
            log("proxy exit IP:", (out.stdout or "").strip() or f"(失败: {out.stderr.strip()[:80]})")
        except Exception as e:
            log("proxy exit IP: 检查失败", e)

    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        exe = p.chromium.executable_path
        log("chromium:", exe)
        prof = tempfile.mkdtemp(prefix="iceprof_")
        port = 9333
        env = dict(os.environ)
        for k in ("http_proxy","https_proxy","HTTP_PROXY","HTTPS_PROXY","all_proxy","ALL_PROXY"):
            env.pop(k, None)
        chrome_args = [
            exe, f"--remote-debugging-port={port}", f"--user-data-dir={prof}",
            "--no-sandbox", "--disable-dev-shm-usage", "--no-first-run", "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            f"--window-size=1440,900", "about:blank",
        ]
        if PROXY:
            # 只让面板走代理；Google reCAPTCHA 等直连（否则 grecaptcha 加载失败，登录提交会抛错）
            chrome_args.insert(-2, f"--proxy-server={PROXY}")
            chrome_args.insert(-2,
                "--proxy-bypass-list=*.google.com,*.gstatic.com,*.googleapis.com,*.recaptcha.net,localhost,127.0.0.1")
            log("browser proxy:", PROXY, "(google/reCAPTCHA 域走直连)")
        chrome = subprocess.Popen(chrome_args,
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        ok = False
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3) as r:
                    log("CDP:", json.load(r).get("Browser")); ok = True; break
            except Exception:
                time.sleep(1)
        if not ok:
            chrome.kill()
            die("Chrome/CDP 起不来")

        try:
            run(p, port)
        finally:
            try: chrome.kill()
            except Exception: pass
            shutil.rmtree(prof, ignore_errors=True)


def run(p, port):
    from playwright.sync_api import sync_playwright
    b = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
    ctx = b.contexts[0]
    page = ctx.new_page()
    cdp = ctx.new_cdp_session(page)

    def solve(page, budget=120):
        """穿透 shadow DOM 找 Turnstile iframe 并真点击"""
        def rects():
            try: doc = cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})
            except Exception: return []
            st = [doc["root"]]; out = []
            while st:
                n = st.pop()
                if n.get("nodeName") == "IFRAME":
                    a = dict(zip(n.get("attributes", [])[::2], n.get("attributes", [])[1::2]))
                    if "challenges.cloudflare.com" in (a.get("src") or ""):
                        out.append(n)
                for c in (n.get("children") or []): st.append(c)
                for s in (n.get("shadowRoots") or []): st.append(s)
                if n.get("contentDocument"): st.append(n["contentDocument"])
            res = []
            for n in out:
                try:
                    oid = cdp.send("DOM.resolveNode", {"nodeId": n["nodeId"]})["object"]["objectId"]
                    res.append(json.loads(cdp.send("Runtime.callFunctionOn", {"objectId": oid,
                      "functionDeclaration": "function(){var b=this.getBoundingClientRect();return JSON.stringify({x:b.x,y:b.y,w:b.width,h:b.height});}",
                      "returnByValue": True})["result"]["value"]))
                except Exception: pass
            return res
        t0 = time.time(); c = 0
        while time.time() - t0 < budget:
            page.wait_for_timeout(1500)
            if "Just a moment" not in page.title() and "Cierpliwo" not in page.title():
                return True
            hit = False
            for r in rects():
                if r["w"] > 5 and r["h"] > 5:
                    x, y = r["x"] + 25, r["y"] + r["h"] / 2
                    cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}); page.wait_for_timeout(150)
                    cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1}); page.wait_for_timeout(150)
                    cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})
                    c += 1; log(f"  cf click #{c}"); page.wait_for_timeout(4000); hit = True; break
            if not hit:
                page.wait_for_timeout(1500)
        return False

    def nav(url, wait=6000):
        page.goto(url, wait_until="domcontentloaded", timeout=90000)
        if "Just a moment" in page.title() or "Cierpliwo" in page.title():
            log("  CF 挑战中...")
            if not solve(page):
                log("  ⚠️ CF 挑战没能解决")
        page.wait_for_timeout(wait)

    def body():
        try: return " ".join((page.evaluate("document.body.innerText") or "").split())
        except Exception: return ""

    # 0) 站点可达性（CF 挑战最多解 3 轮；含 IceHost 自定义 "WAF Challange" 整站 managed challenge）
    def cf_blocked(t, txt=""):
        return ("Just a moment" in t or "Cierpliwo" in t
                or "WAF Challange" in t or "WAF Challange" in (txt or ""))
    ok_page = False
    waf_tries = 0
    for attempt in range(3):
        nav(BASE + "/auth/login", 6000)
        t = page.title()
        log(f"after login-page (try {attempt+1}):", page.url, "|", t)
        if not cf_blocked(t, body()):
            ok_page = True; break
        if "WAF Challange" in t or "WAF Challange" in body():
            # 整站 WAF managed challenge(refresh=360):收紧时等不过就 die,波动松了 360s 内自动 reload 放行
            waf_tries += 1
            if waf_tries >= 2:
                die(f"整站 WAF managed challenge 未过(等 2×360s),需 CF 信任波动/干净出口 title={t}")
            log(f"  -> WAF managed challenge,等 refresh(第 {waf_tries} 次,360s)")
            page.wait_for_timeout(360000)
            continue
        log("  -> CF 挑战，再解一轮")
        if solve(page, budget=150):
            page.wait_for_timeout(3000)
    if not ok_page:
        die(f"CF 挑战未通过 title={page.title()}")
    txt = body()
    if page.title().strip().endswith("- Block"):
        die(f"被面板 Block 挡住 (title={page.title()})")
    log("login page ok, fields:",
        json.dumps(page.evaluate("()=>[...document.querySelectorAll('input')].map(e=>e.name)"), ensure_ascii=False))

    # 1) 登录（最多 3 轮；解盾后必须等 CF 验证落地再提交，否则 POST 被静默丢弃）
    def wait_cf_ready(timeout=25):
        """坑2/坑14：整站挑战标题消失 ≠ CF 验证完成。等表单出现后再固定 8s，
        并轮询 cf-turnstile-response，给 CF 的 oneshot/token 回填留出时间。"""
        t0 = time.time()
        tok_len = -1
        while time.time() - t0 < timeout:
            try:
                has_form = page.evaluate("() => !!document.querySelector('input[name=username]')")
                tok_len = page.evaluate("""() => {
                    const e = document.querySelector('[name="cf-turnstile-response"]');
                    return e ? (e.value || '').length : -1;
                }""")
            except Exception:
                has_form, tok_len = False, -1
            if has_form and "Just a moment" not in page.title() and "Cierpliwo" not in page.title():
                break
            page.wait_for_timeout(1000)
        page.wait_for_timeout(8000)   # 关键：CF 验证需要时间，早提交等于没提交
        log("cf ready: form/token len =", tok_len)

    login_resps = []
    all_reqs = []
    def on_resp(r):
        try:
            if "google" in r.url or "tawk" in r.url:
                return
            if r.request.method in ("POST", "PUT"):
                try: b = r.text()[:300]
                except Exception: b = ""
                login_resps.append((r.status, r.request.method, r.url[:100], b))
        except Exception:
            pass
    def on_req(r):
        try:
            if "google" in r.url or "tawk" in r.url:
                return
            if r.method in ("POST", "PUT"):
                all_reqs.append((r.method, r.url[:100]))
        except Exception:
            pass
    page.on("response", on_resp)
    page.on("request", on_req)
    console = []
    page.on("console", lambda m: console.append(f"{m.type}: {m.text[:150]}"))
    login_ok = False
    for li in range(3):
        if "/auth/login" not in page.url:
            login_ok = True
            break
        if li > 0:
            log(f"  登录重试 #{li+1}：重新加载登录页")
            nav(BASE + "/auth/login", 6000)
            if "Just a moment" in page.title() or "Cierpliwo" in page.title():
                solve(page, budget=120)
        wait_cf_ready()                       # 每轮提交前都等 CF 落地
        try:
            page.click("input[name=username]")
            page.keyboard.type(EMAIL, delay=40)
            page.click("input[name=password]")
            page.keyboard.type(PW, delay=40)
            page.wait_for_timeout(600)
            log("input values:", json.dumps(page.evaluate(
                "()=>[...document.querySelectorAll('input')].map(e=>e.name+'='+e.value.slice(0,3)+'..')"
            ), ensure_ascii=False)[:200])
            # 先试回车（表单原生提交），再试点按钮
            page.keyboard.press("Enter")
            page.wait_for_timeout(9000)
            if "/auth/login" in page.url:
                log("回车没走，改点按钮")
                for sel in ["button:has-text('Zaloguj się do panelu')", "button[type=submit]",
                            "button:has-text('Zaloguj')"]:
                    try:
                        el = page.query_selector(sel)
                        if el:
                            el.click(force=True); log("clicked:", sel); break
                    except Exception:
                        continue
                page.wait_for_timeout(10000)
        except Exception as e:
            log(f"  第{li+1}轮填表异常: {str(e)[:120]}")
        log("after login:", page.url)
        log("POST reqs seen:", json.dumps(all_reqs[-5:], ensure_ascii=False)[:400])
        log("POST resps:", json.dumps(login_resps[-4:], ensure_ascii=False)[:600])
        log("console:", json.dumps(console[-8:], ensure_ascii=False)[:500])
        if "/auth/login" not in page.url:
            login_ok = True
            break
        log(f"  第{li+1}轮仍在登录页（POST 多半被 CF 静默丢弃），重试")
    if not login_ok:
        log("page text:", body()[:300])
        die("登录失败（3 轮均被 CF 静默丢弃 / 账号密码不对 / 出口被挡）")

    # 2) 打开服务器页，读续期前有效期
    nav(f"{BASE}/server/{UUID}", 7000)
    t = body()
    m = re.search(r"DATA WAŻNOŚCI:\s*([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:]{8})", t)
    v0 = m.group(1) if m else ""
    # 取完整 uuid（面板 API 给的是完整 uuid；页面文字里只有短 id）
    full = FULL
    if not full:
        try:
            js_info = page.evaluate("""async (u)=>{
              try{
                const r=await fetch('/api/client/servers/'+u,{headers:{'Accept':'application/json','X-Requested-With':'XMLHttpRequest'},credentials:'same-origin'});
                return await r.text();
              }catch(e){ return 'ERR '+e; }
            }""", UUID)
            mm = re.search(r'"uuid"\s*:\s*"([0-9a-fA-F-]{36})"', js_info)
            if mm:
                full = mm.group(1)
            else:
                log("server API 片段:", js_info[:200])
        except Exception as e:
            log("取完整 uuid 失败:", str(e)[:120])
    log("full uuid:", full or "(没拿到)")

    # 3) 续期
    if not full:
        log("⚠️ 拿不到完整 uuid，尝试用 short uuid 调接口")
        full = UUID
    js = """
    async (full) => {
      const m = document.cookie.match(/(?:^|;\\s*)XSRF-TOKEN=([^;]+)/);
      const tok = m ? decodeURIComponent(m[1]) : '';
      try {
        const r = await fetch('/api/client/freeservers/'+full+'/renew', {
          method:'POST', credentials:'same-origin',
          headers:{'X-XSRF-TOKEN':tok,'Accept':'application/json',
                   'X-Requested-With':'XMLHttpRequest','Content-Type':'application/json'}
        });
        let b=''; try{ b=await r.text(); }catch(e){}
        return JSON.stringify({status:r.status, body:b.slice(0,400)});
      } catch(e) { return JSON.stringify({err:String(e)}); }
    }
    """
    raw = page.evaluate(js, full)
    log("renew raw:", raw)
    try: rr = json.loads(raw)
    except Exception: rr = {"err": raw}
    st = rr.get("status"); bod = rr.get("body", "") or ""
    renewed = (st == 200 and "success" in bod)
    cooling = ("niedawno" in bod) or ("recently" in bod.lower())

    # 4) 读续期后有效期
    try:
        page.reload(wait_until="domcontentloaded", timeout=60000); page.wait_for_timeout(5000)
    except Exception: pass
    t2 = body()
    m3 = re.search(r"DATA WAŻNOŚCI:\s*([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:]{8})", t2)
    v1 = m3.group(1) if m3 else ""

    # 5) 保活：读服务器真实状态。⚠️ 面板是波兰语，爬页面找 "RUNNING" 找不到 → 走 Pterodactyl 式 API 直问
    state, cpu, ram = "", "", ""
    try:
        res = page.evaluate("""async (u)=>{
          try{
            const r=await fetch('/api/client/servers/'+u+'/resources',
              {headers:{'Accept':'application/json','X-Requested-With':'XMLHttpRequest'},credentials:'same-origin'});
            return await r.text();
          }catch(e){ return 'ERR '+e; }
        }""", full or UUID)
        log("resources API:", res[:300])
        at = (json.loads(res) or {}).get("attributes") or {}
        state = str(at.get("current_state") or at.get("status")
                    or (at.get("resources") or {}).get("state") or "").upper()
        rs = at.get("resources") or {}
        cpu = rs.get("cpu_absolute"); ram = rs.get("memory_bytes")
    except Exception as e:
        log("读状态失败:", str(e)[:120])
    if not state:                      # 兜底：老办法爬文字
        up = (t2 + " " + t).upper()
        for kw in ("RUNNING", "STARTING", "STOPPING", "STOPPED", "OFFLINE", "SUSPENDED"):
            if kw in up:
                state = kw
                break
    log("state:", state or "(没读到)", "| cpu:", cpu, "| ram:", ram)

    WSJS = """
    async (sig) => {
      try {
        const r = await fetch('/api/client/servers/UU/websocket'); const j = await r.json();
        if(!j.data||!j.data.socket) return 'no-socket';
        const ws = new WebSocket(j.data.socket); const tok=j.data.token;
        return await new Promise(res=>{
          const t=setTimeout(()=>res('timeout'),25000);
          ws.onopen=()=>ws.send(JSON.stringify({event:'auth',args:[tok]}));
          ws.onmessage=(ev)=>{ try{const mm=JSON.parse(ev.data);
            if(mm.event==='auth success') ws.send(JSON.stringify({event:'set state',args:[sig]}));
            if(mm.event==='status'){clearTimeout(t);res(mm.args[0]);}
          }catch(e){} };
          ws.onerror=()=>{clearTimeout(t);res('err');};
          ws.onclose=()=>{clearTimeout(t);res('closed');};
        });
      } catch(e){ return 'ERR '+e; }
    }
    """.replace("UU", UUID)

    started = ""
    if state and not any(x in state.upper() for x in ("RUNNING", "STARTING")):
        started = page.evaluate(WSJS, "start")
        log("server 不在运行 -> 已发 start:", started)

    # 6) 汇报：写清「续期结果 + 有效期 + 剩余 + 保活」，别只丢两个时间戳
    now = datetime.datetime.now(TZ_CN)

    def remain(v):
        try:
            d = datetime.datetime.strptime(v, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_CN)
            mn = int((d - now).total_seconds() // 60)
            return f"{mn // 60}小时{mn % 60}分" if mn >= 0 else f"已过期{-mn // 60}小时{-mn % 60}分"
        except Exception:
            return "?"

    def mem(b):
        try:
            b = float(b)
        except Exception:
            return "?"
        return f"{b / 1048576:.0f}MB" if b < 1073741824 else f"{b / 1073741824:.2f}GB"

    NAMES = {"RUNNING": "运行中 🟢", "STARTING": "启动中 🟡", "STOPPING": "停止中 🟡",
             "STOPPED": "已停止 🔴", "OFFLINE": "离线 🔴", "SUSPENDED": "已暂停 🔴"}
    srv = NAMES.get(state, state) if state else "没读到 ⚪"
    if state and cpu not in (None, "") and ram not in (None, ""):
        try:
            srv += f"（CPU {float(cpu):.1f}% / RAM {mem(ram)}）"
        except Exception:
            pass
    if not state:
        keep = "状态没读到 → 这轮保活空转 ⚠️"
    elif state in ("RUNNING", "STARTING"):
        keep = "无需动作（在线）"
    else:
        keep = f"不在运行 → 已发 start，回执 {started or '?'}"
    trig = "定时(schedule)" if os.environ.get("GITHUB_EVENT_NAME") == "schedule" else "手动"
    stamp = f"🕒 {now:%m-%d %H:%M} BJ ｜ {trig}触发"

    if renewed:
        msg = (f"✅ IceHost 续期成功（+6h）\n"
               f"有效期：{v1 or '?'}（之前 {v0 or '?'}）\n"
               f"剩余：{remain(v1)}\n"
               f"服务器：{srv}\n保活：{keep}\n{stamp}")
    elif cooling:
        cur = v1 or v0
        msg = (f"ℹ️ IceHost 冷却中（刚续过），有效期未变\n"
               f"有效期：{cur or '?'}\n剩余：{remain(cur)}\n"
               f"服务器：{srv}\n保活：{keep}\n{stamp}")
    else:
        msg = (f"❌ IceHost 续期失败\n"
               f"原因：{(bod or raw)[:200]}\n"
               f"有效期：{v1 or v0 or '?'}\n剩余：{remain(v1 or v0)}\n"
               f"服务器：{srv}\n保活：{keep}\n{stamp}")
    log(msg)
    # 定时触发：正常态(冷却)静默，避免每 2h 一条噪音。
    # 手动触发：总是推送 —— 手动就是为了看结果，否则你点了却什么都收不到。
    if (not cooling) or trig.startswith("手动"):
        tg(msg)
    if not renewed and not cooling:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        import traceback; traceback.print_exc()
        tg(f"❌ IceHost 脚本异常: {e}")
        sys.exit(1)

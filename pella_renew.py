# -*- coding: utf-8 -*-
"""
pella.app 免费服务器自动续期（纯 HTTP 版，2027-01 改版适配）

背景：pella.app 前端已从「Clerk 两步登录（邮箱 → Continue → 密码）」改成「单页表单（email + password → Log in）」，
      服务器页也从 `Your server expires in…` / `Claim 16 Hours` 改成 `Expires in …` / `Claimed`。
      旧的 pyppeteer + 选择器脚本全部失配（卡在“找不到 Continue 按钮”）。

本脚本不再用浏览器，全程走接口：
  1) 登录：POST https://clerk.pella.app/v1/client/sign_ins?_clerk_js_version=5.128.3
           form: identifier / password，必须带 Origin: https://www.pella.app
  2) 激活会话 + 取 JWT：/v1/client/sessions/{sid}/touch → /v1/client/sessions/{sid}/tokens
  3) 服务器列表：GET https://api.pella.app/user/servers （Authorization: Bearer <jwt>）
     返回里直接带 expiry 与每天两条 renew_links（含 claimed 标记）
  4) 领取：POST https://api.pella.app/server/renew?id=<renew链接里的32位id>  每次 +16 小时

环境变量：
  PELLA_EMAIL      必填
  PELLA_PASSWORD   必填
  PELLA_SERVER_ID  可选，只续指定服务器；不填则续该账号下所有 free 服务器
  TG_BOT_TOKEN     可选，失败/成功通知
  TG_CHAT_ID       可选

退出码：0 = 正常（含“今天已经领完了”）；1 = 出错（Actions 会标红，便于发现问题）
"""

import os
import sys
import time
import datetime as dt

import requests

CLERK_BASE = "https://clerk.pella.app"
API_BASE = "https://api.pella.app"
WEB_BASE = "https://www.pella.app"
CLERK_JS = "5.128.3"          # 页面上 clerk-js 版本，站点升级后可忽略差异
TIMEOUT = 30
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

EMAIL = os.environ.get("PELLA_EMAIL", "").strip()
PASSWORD = os.environ.get("PELLA_PASSWORD", "")          # 注意：末尾的点是密码的一部分，不要 strip
ONLY_SERVER = os.environ.get("PELLA_SERVER_ID", "").strip()
TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TG_CHAT_ID", "").strip()

DRY_RUN = "--dry-run" in sys.argv


def log(msg):
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def tg_send(text):
    if not (TG_TOKEN and TG_CHAT):
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            data={"chat_id": TG_CHAT, "text": text, "disable_web_page_preview": "true"},
            timeout=15,
        )
    except Exception as e:
        log(f"Telegram 通知失败（忽略）：{e}")


def base_headers(referer=None):
    h = {
        "Origin": WEB_BASE,
        "Referer": referer or f"{WEB_BASE}/login",
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
    }
    return h


# ---------------------------------------------------------------- 登录
def login(session):
    """返回 (session_id, jwt)。纯接口登录，无需浏览器 / 无需 Turnstile。"""
    url = f"{CLERK_BASE}/v1/client/sign_ins?_clerk_js_version={CLERK_JS}"
    last_err = None
    for attempt in range(1, 4):
        try:
            r = session.post(url, data={"identifier": EMAIL, "password": PASSWORD},
                             headers=base_headers(), timeout=TIMEOUT)
        except Exception as e:
            last_err = f"网络异常：{e}"
            log(f"登录第 {attempt} 次请求失败：{e}")
            time.sleep(3 * attempt)
            continue

        if r.status_code != 200:
            try:
                err = r.json().get("errors", [{}])[0].get("long_message", r.text[:200])
            except Exception:
                err = r.text[:200]
            last_err = f"HTTP {r.status_code} {err}"
            log(f"登录第 {attempt} 次失败：{last_err}")
            # 4xx 是账号/密码类问题，重试无意义且可能触发风控，直接放弃
            if 400 <= r.status_code < 500:
                raise RuntimeError(f"登录失败：{last_err}")
            time.sleep(3 * attempt)
            continue

        data = r.json()
        resp = data.get("response", {})
        sid = resp.get("created_session_id")
        status = resp.get("status")
        if not sid:
            last_err = f"未拿到 session（status={status}，可能需要验证码/二次验证）"
            log(f"登录第 {attempt} 次失败：{last_err}")
            time.sleep(3 * attempt)
            continue

        # 激活会话
        session.post(f"{CLERK_BASE}/v1/client/sessions/{sid}/touch?_clerk_js_version={CLERK_JS}",
                     headers=base_headers(), timeout=TIMEOUT)

        # 取 JWT
        t = session.post(f"{CLERK_BASE}/v1/client/sessions/{sid}/tokens?_clerk_js_version={CLERK_JS}",
                         headers=base_headers(), timeout=TIMEOUT)
        if t.status_code != 200 or not t.json().get("jwt"):
            last_err = f"取 token 失败：HTTP {t.status_code} {t.text[:200]}"
            log(last_err)
            time.sleep(3 * attempt)
            continue

        log(f"登录成功（session {sid[:12]}…，第 {attempt} 次尝试）")
        return sid, t.json()["jwt"]

    raise RuntimeError(f"登录最终失败：{last_err}")


# ---------------------------------------------------------------- 接口
def api(session, jwt, method, path, **kw):
    h = base_headers(f"{WEB_BASE}/home")
    h["Authorization"] = f"Bearer {jwt}"
    r = session.request(method, f"{API_BASE}{path}", headers=h, timeout=TIMEOUT, **kw)
    return r


def fetch_servers(session, jwt):
    r = api(session, jwt, "GET", "/user/servers")
    if r.status_code != 200:
        raise RuntimeError(f"拉服务器列表失败：HTTP {r.status_code} {r.text[:200]}")
    return r.json().get("servers", [])


def parse_expiry(s):
    """'18:55:20 04/01/2027' → datetime（DD/MM/YYYY）"""
    try:
        return dt.datetime.strptime(s, "%H:%M:%S %d/%m/%Y")
    except Exception:
        return None


def remain_text(exp):
    if not exp:
        return "未知"
    delta = exp - dt.datetime.now()
    total = int(delta.total_seconds())
    if total <= 0:
        return "已过期"
    d, rem = divmod(total, 86400)
    h, rem2 = divmod(rem, 3600)
    m = rem2 // 60
    return f"{d}天{h}小时{m}分"


def renew_id_of(link_url):
    return link_url.rstrip("/").rsplit("/", 1)[-1]


# ---------------------------------------------------------------- 主流程
def process_server(session, jwt, server):
    sid = server.get("id", "")
    name = server.get("name") or "Unnamed"
    tier = server.get("tier") or "?"
    status = server.get("status") or "?"
    exp = parse_expiry(server.get("expiry", ""))
    links = server.get("renew_links") or []
    pending = [x for x in links if not x.get("claimed")]

    log(f"服务器 {name}（{sid[:8]}… / {tier} / {status}）到期：{server.get('expiry')} → 剩余 {remain_text(exp)}")
    log(f"  今日续期链接 {len(links)} 条，未领取 {len(pending)} 条")

    if tier != "free":
        log("  非 free 方案，跳过")
        return 0, 0

    claimed_n = 0
    for x in pending:
        rid = renew_id_of(x.get("link", ""))
        if DRY_RUN:
            log(f"  [dry-run] 将领取 {rid[:8]}…（+{x.get('reward', 0)}h）")
            continue
        ok = False
        for attempt in range(1, 4):
            try:
                resp = api(session, jwt, "POST", f"/server/renew?id={rid}")
                if resp.status_code == 200:
                    log(f"  领取 {rid[:8]}… 成功（+{x.get('reward', 0)}h）：{resp.text[:120]}")
                    ok = True
                    claimed_n += 1
                    break
                log(f"  领取 {rid[:8]}… 第 {attempt} 次失败：HTTP {resp.status_code} {resp.text[:160]}")
            except Exception as e:
                log(f"  领取 {rid[:8]}… 第 {attempt} 次异常：{e}")
            time.sleep(2 * attempt)
        if not ok:
            log(f"  领取 {rid[:8]}… 最终失败")
        time.sleep(1)

    # 领完复查
    if claimed_n and not DRY_RUN:
        try:
            fresh = [s for s in fetch_servers(session, jwt) if s.get("id") == sid]
            if fresh:
                f = fresh[0]
                nexp = parse_expiry(f.get("expiry", ""))
                log(f"  续期后到期：{f.get('expiry')} → 剩余 {remain_text(nexp)}")
        except Exception as e:
            log(f"  复查失败（忽略）：{e}")

    return len(pending), claimed_n


def main():
    if not EMAIL or not PASSWORD:
        log("缺少 PELLA_EMAIL / PELLA_PASSWORD 环境变量")
        return 1

    session = requests.Session()
    session.headers.update({"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})

    try:
        sid_session, jwt = login(session)
    except Exception as e:
        log(str(e))
        tg_send(f"❌ pella 续期失败：登录失败\n{e}")
        return 1

    try:
        servers = fetch_servers(session, jwt)
    except Exception as e:
        log(str(e))
        tg_send(f"❌ pella 续期失败：读服务器列表失败\n{e}")
        return 1

    if ONLY_SERVER:
        servers = [s for s in servers if s.get("id") == ONLY_SERVER]
    if not servers:
        log("账号下没有匹配的服务器")
        tg_send("⚠️ pella 续期：账号下没找到服务器")
        return 1

    total_pending = total_claimed = 0
    for s in servers:
        try:
            p, c = process_server(session, jwt, s)
            total_pending += p
            total_claimed += c
        except Exception as e:
            log(f"处理服务器 {s.get('name')} 出错：{e}")

    log("=" * 46)
    if total_pending == 0:
        log("今天两条续期链接都已领过，无需操作（正常）")
    elif DRY_RUN:
        log(f"[dry-run] 共 {total_pending} 条待领，未实际执行")
    else:
        log(f"本次领取 {total_claimed}/{total_pending} 条，每条 +16h")

    if not DRY_RUN:
        if total_pending and total_claimed == 0:
            tg_send("❌ pella 续期：有可领链接但全部领取失败，请检查")
            return 1
        exp_txt = "；".join(
            f"{s.get('name') or 'Unnamed'}：{s.get('expiry')}" for s in servers)
        tg_send(f"✅ pella 续期完成\n领取 {total_claimed} 条（+16h/条）\n{exp_txt}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

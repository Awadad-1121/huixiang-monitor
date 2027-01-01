#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
回响数据（huixiangdata.com）新问卷监控脚本
------------------------------------------------
原理：轮询「数据宇宙」问卷市场的公开接口，对比本地状态文件，
      发现新出现的问卷就按配置的渠道推送通知。只依赖 Python 标准库。

接口：POST https://www.huixiangdata.com/questionnaire/api/v1/paper/market
      body: {"pageNum":1,"pageSize":100}   （公开可访问，无需登录）

常用命令：
    python3 huixiang_monitor.py --init          # 首次运行：只建立基线，不推送
    python3 huixiang_monitor.py                 # 检查一次（适合 crontab / 计划任务）
    python3 huixiang_monitor.py --loop          # 常驻，按 interval 轮询
    python3 huixiang_monitor.py --test-notify   # 测试通知渠道是否通
    python3 huixiang_monitor.py --dry-run       # 只看结果，不写状态、不推送
"""

import argparse
import html
import json
import os
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr

API_URL = "https://www.huixiangdata.com/questionnaire/api/v1/paper/market"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATE = os.path.join(BASE_DIR, "monitor_state.json")
DEFAULT_CONFIG = os.path.join(BASE_DIR, "monitor_config.json")
DEFAULT_LOG = os.path.join(BASE_DIR, "monitor.log")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")


# ---------------------------------------------------------------- 工具函数
def log(msg, log_file=DEFAULT_LOG, echo=True):
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    if echo:
        print(line, flush=True)
    if log_file:
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def to_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- 数据抓取
def fetch_page(page_num, page_size, timeout=20, retries=3):
    body = json.dumps({"pageNum": page_num, "pageSize": page_size}).encode()
    last_err = None
    for attempt in range(retries):
        req = urllib.request.Request(
            API_URL, data=body, method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/plain, */*",
                "User-Agent": UA,
                "Referer": "https://www.huixiangdata.com/dataUniverse",
                "Origin": "https://www.huixiangdata.com",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            if not raw.lstrip().startswith("{"):
                raise ValueError("返回内容不是 JSON，可能被拦截或接口变更")
            payload = json.loads(raw)
            if payload.get("code") != 200:
                raise ValueError("接口返回 code=%s message=%s"
                                 % (payload.get("code"), payload.get("message")))
            return payload.get("data") or {}
        except (urllib.error.URLError, ValueError, OSError) as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError("抓取失败：%s" % last_err)


def fetch_all(max_pages=20, page_size=100):
    """取回全部在架问卷，按 id 去重。"""
    items, seen = [], set()
    for page in range(1, max_pages + 1):
        data = fetch_page(page, page_size)
        records = data.get("records") or []
        for rec in records:
            rid = rec.get("id")
            if rid and rid not in seen:
                seen.add(rid)
                items.append(rec)
        total = int(to_float(data.get("total"), 0))
        if len(records) < page_size or len(items) >= total:
            break
    return items


# ---------------------------------------------------------------- 数据整理
def normalize(rec):
    return {
        "id": rec.get("id"),
        "title": (rec.get("publishName") or rec.get("paperName") or "未命名问卷").strip(),
        "price": to_float(rec.get("publishEachMoney")),            # 单价（元/份）
        "budget": to_float(rec.get("publishCountEachMoney")),      # 总预算（元）
        "num": int(to_float(rec.get("publishNum"), 0)),            # 招募份数
        "minutes": int(to_float(rec.get("standardAnswerTime"), 0) // 60) or None,
        "created_at": rec.get("createdAt") or "",
        "stop_at": rec.get("publishAutoStopTime") or "",
        "url": rec.get("publishWebUrl") or "",
        "type": rec.get("publishType") or "",
    }


def match_filters(item, filters):
    if item["price"] < to_float(filters.get("min_price"), 0):
        return False
    kws = [k for k in (filters.get("keywords") or []) if k]
    if kws and not any(k.lower() in item["title"].lower() for k in kws):
        return False
    bad = [k for k in (filters.get("exclude_keywords") or []) if k]
    if any(k.lower() in item["title"].lower() for k in bad):
        return False
    return True


def format_item(item, idx=None):
    head = "%s%s" % ("%d. " % idx if idx else "", item["title"])
    lines = [head]
    money = "单价 %s 元/份" % _trim(item["price"])
    if item["budget"]:
        money += "，总预算 %s 元" % _trim(item["budget"])
    if item["num"]:
        money += "，共 %d 份" % item["num"]
    lines.append(money)
    if item["minutes"]:
        lines.append("预计答题时长 约 %d 分钟" % item["minutes"])
    if item["stop_at"]:
        lines.append("截止时间 %s" % item["stop_at"])
    if item["created_at"]:
        lines.append("上线时间 %s" % item["created_at"])
    if item["url"]:
        lines.append("链接 %s" % item["url"])
    return "\n".join(lines)


def _trim(x):
    return ("%.2f" % x).rstrip("0").rstrip(".")


# ---------------------------------------------------------------- 通知渠道
def _status_of(out, ok_codes=(0, "0"), err_keys=("code", "errcode", "StatusCode", "status")):
    """解析渠道返回，判断是否成功。"""
    try:
        data = json.loads(out)
    except ValueError:
        return "可能失败", out[:200]
    code = None
    for k in err_keys:
        if k in data:
            code = data[k]
            break
    if code is None and isinstance(data.get("data"), dict):
        code = data["data"].get("code")
    if code in ok_codes:
        return "成功", "ok"
    msg = data.get("msg") or data.get("errmsg") or data.get("message") or out[:200]
    return "失败", "code=%s %s" % (code, msg)


def http_post_json(url, payload, timeout=15):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def notify_feishu(cfg, title, text):
    hook = cfg.get("feishu_webhook")
    if not hook:
        return "跳过", "未配置 feishu_webhook"
    card = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"template": "blue",
                       "title": {"tag": "plain_text", "content": title}},
            "elements": [{"tag": "div",
                          "text": {"tag": "lark_md", "content": text}}],
        },
    }
    try:
        return _status_of(http_post_json(hook, card))
    except (urllib.error.URLError, OSError) as exc:
        return "失败", str(exc)


def notify_wecom(cfg, title, text):
    hook = cfg.get("wecom_webhook")
    if not hook:
        return "跳过", "未配置 wecom_webhook"
    try:
        return _status_of(http_post_json(hook, {"msgtype": "markdown",
                                                "markdown": {"content": "**%s**\n%s" % (title, text)}}))
    except (urllib.error.URLError, OSError) as exc:
        return "失败", str(exc)


def notify_dingtalk(cfg, title, text):
    hook = cfg.get("dingtalk_webhook")
    if not hook:
        return "跳过", "未配置 dingtalk_webhook"
    try:
        return _status_of(http_post_json(hook, {"msgtype": "markdown",
                                                "markdown": {"title": title, "text": "### %s\n\n%s" % (title, text)}}))
    except (urllib.error.URLError, OSError) as exc:
        return "失败", str(exc)


def notify_serverchan(cfg, title, text):
    key = cfg.get("serverchan_key")
    if not key:
        return "跳过", "未配置 serverchan_key"
    if key.startswith("sctp"):
        digits = key[4:].split("T")[0].split("t")[0]
        url = "https://%s.push.ft07.com/send/%s.send" % (digits, key)
    else:
        url = "https://sctapi.ftqq.com/%s.send" % key
    try:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(
            {"title": title, "desp": text}).encode(), headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            out = resp.read().decode("utf-8", "replace")
        return _status_of(out)
    except (urllib.error.URLError, OSError) as exc:
        return "失败", str(exc)


def notify_bark(cfg, title, text):
    base = cfg.get("bark_url")
    if not base:
        return "跳过", "未配置 bark_url"
    try:
        payload = {"title": title, "body": text, "group": "回响问卷",
                   "icon": "https://www.huixiangdata.com/logo.png"}
        return _status_of(http_post_json(base.rstrip("/") + "/push", payload), ok_codes=(200, "200"))
    except (urllib.error.URLError, OSError) as exc:
        return "失败", str(exc)


def email_html(title, text):
    """把纯文本通知转成单列卡片式 HTML，链接做成可点按钮（手机邮件客户端也不塌架）"""
    esc = html.escape
    cards = []
    for block in text.split("\n\n"):
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        inner = ['<div style="font-size:15px;font-weight:600;color:#111111;'
                 'line-height:1.5;margin-bottom:6px">%s</div>' % esc(lines[0])]
        for line in lines[1:]:
            if line.startswith("链接 http"):
                url = line[3:].strip()
                inner.append(
                    '<div style="margin:10px 0 6px">'
                    '<a href="%s" target="_blank" rel="noopener" '
                    'style="display:inline-block;background:#1a73e8;color:#ffffff;'
                    'font-size:14px;line-height:1.2;padding:10px 20px;'
                    'border-radius:6px;text-decoration:none">打开问卷</a></div>'
                    % esc(url, quote=True))
                inner.append('<div style="font-size:12px;color:#9aa0a6;'
                             'word-break:break-all">%s</div>' % esc(url))
            else:
                inner.append('<div style="font-size:13px;color:#444444;'
                             'line-height:1.7">%s</div>' % esc(line))
        cards.append('<div style="background:#f8f9fa;border-radius:8px;'
                     'padding:12px 14px;margin:0 0 10px">%s</div>' % "".join(inner))
    return ('<div style="margin:0;padding:0;background:#ffffff">'
            '<div style="max-width:600px;margin:0 auto;padding:16px 14px;'
            "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif;"
            'color:#222222">'
            '<div style="font-size:16px;font-weight:700;margin-bottom:12px">%s</div>'
            '%s</div></div>') % (esc(title), "".join(cards))


def notify_email(cfg, title, text):
    em = cfg.get("email") or {}
    host, user, pwd = em.get("smtp_host"), em.get("user"), em.get("password")
    to = em.get("to") or []
    if not (host and user and pwd and to):
        return "跳过", "邮件配置不完整"
    port = int(em.get("smtp_port") or 465)
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = Header(title, "utf-8")
        msg["From"] = formataddr((str(Header("回响数据监控", "utf-8")), user))
        msg["To"] = ", ".join(to)
        msg.attach(MIMEText(text, "plain", "utf-8"))
        msg.attach(MIMEText(email_html(title, text), "html", "utf-8"))
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=20, context=ctx) as s:
                s.login(user, pwd)
                s.sendmail(user, to, msg.as_string())
        else:
            with smtplib.SMTP(host, port, timeout=20) as s:
                s.starttls(context=ctx)
                s.login(user, pwd)
                s.sendmail(user, to, msg.as_string())
        return "成功", "已发送给 %d 人" % len(to)
    except Exception as exc:  # noqa: BLE001
        return "失败", str(exc)


CHANNELS = {
    "feishu": notify_feishu,
    "wecom": notify_wecom,
    "dingtalk": notify_dingtalk,
    "serverchan": notify_serverchan,
    "bark": notify_bark,
    "email": notify_email,
}


def send_notify(cfg, title, text, log_file=DEFAULT_LOG):
    ncfg = cfg.get("notify") or {}
    names = ncfg.get("channels") or []
    if not names:
        log("未配置通知渠道，仅写入日志/控制台", log_file=log_file)
        return
    for name in names:
        fn = CHANNELS.get(name)
        if not fn:
            log("未知通知渠道：%s" % name, log_file=log_file)
            continue
        status, detail = fn(ncfg, title, text)
        log("通知[%s] %s %s" % (name, status, detail), log_file=log_file)


# ---------------------------------------------------------------- 主流程
def notified_ledger_path(state_path):
    return os.path.join(os.path.dirname(os.path.abspath(state_path)), "notified_ids.txt")


def load_notified_ledger(path):
    """已发过邮件的问卷 ID 台账，append-only，只增不减。"""
    ids = set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    ids.add(line.split()[0])
    except OSError:
        pass
    return ids


def append_notified_ledger(path, items):
    if not items:
        return
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(path, "a", encoding="utf-8") as f:
            for it in items:
                f.write("%s %s %s\n" % (it["id"], now, it.get("title", "")))
    except OSError as exc:
        log("写入通知台账失败：%s" % exc)


def run_once(cfg, state_path, init_mode=False, dry_run=False, log_file=DEFAULT_LOG):
    state = load_json(state_path, {"known": {}})
    known = state.get("known") or {}
    log_file = None if dry_run else log_file
    ledger_path = notified_ledger_path(state_path)
    ledger = load_notified_ledger(ledger_path)

    raw = fetch_all(page_size=int((cfg.get("fetch") or {}).get("page_size", 100)))
    items = [normalize(r) for r in raw if r.get("id")]
    items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    log("抓取到 %d 条在架问卷" % len(items), log_file=log_file)

    # 防重保护：状态文件丢失/被回退时（known 为空），不逐条发邮件，只重建基线
    if not known and not init_mode and items:
        init_mode = True
        log("状态文件为空（疑似丢失或被回退），本轮按初始化基线处理：只记录不推送", log_file=log_file)

    filters = cfg.get("filters") or {}
    fresh = [it for it in items
             if it["id"] not in known and it["id"] not in ledger]
    hit = [it for it in fresh if match_filters(it, filters)]
    log("新增 %d 条，命中筛选 %d 条" % (len(fresh), len(hit)), log_file=log_file)

    if hit and not init_mode:
        title = "回响数据｜%d 份新问卷上线" % len(hit)
        body = "\n\n".join(format_item(it, i + 1) for i, it in enumerate(hit))
        print("\n" + "=" * 52 + "\n" + title + "\n" + "=" * 52)
        print(body + "\n")
        if not dry_run:
            send_notify(cfg, title, body, log_file=log_file)
            append_notified_ledger(ledger_path, hit)
    elif init_mode:
        log("初始化基线：记录 %d 条，不推送" % len(items), log_file=log_file)
        if not dry_run:
            append_notified_ledger(ledger_path, items)

    if not dry_run:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for it in items:
            prev = known.get(it["id"])
            known[it["id"]] = {
                "title": it["title"],
                "first_seen": (prev or {}).get("first_seen", now),
                "created_at": it["created_at"],
                "stop_at": it["stop_at"],
                "notified": (prev or {}).get("notified", False) or
                            (it in hit and not init_mode),
            }
        state["known"] = known
        state["last_check"] = now
        state["last_count"] = len(items)
        save_json(state_path, state)
    return hit


def apply_env_overrides(cfg):
    """用环境变量覆盖敏感配置（供 GitHub Actions 等环境使用，避免明文入库）"""
    notify = cfg.setdefault("notify", {})
    em = notify.setdefault("email", {})
    if os.environ.get("MAIL_PASSWORD"):
        em["password"] = os.environ["MAIL_PASSWORD"]
    if os.environ.get("MAIL_USER"):
        em["user"] = os.environ["MAIL_USER"]
    if os.environ.get("MAIL_TO"):
        em["to"] = [x.strip() for x in os.environ["MAIL_TO"].split(",") if x.strip()]
    if os.environ.get("SMTP_HOST"):
        em["smtp_host"] = os.environ["SMTP_HOST"]
    if os.environ.get("SMTP_PORT"):
        em["smtp_port"] = int(os.environ["SMTP_PORT"])


def main():
    ap = argparse.ArgumentParser(description="回响数据新问卷监控")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="配置文件路径")
    ap.add_argument("--state", default=DEFAULT_STATE, help="状态文件路径")
    ap.add_argument("--log", default=DEFAULT_LOG, help="日志文件路径")
    ap.add_argument("--init", action="store_true", help="建立基线，不推送")
    ap.add_argument("--loop", action="store_true", help="常驻循环监控")
    ap.add_argument("--interval", type=int, default=0, help="轮询间隔秒数（默认取配置）")
    ap.add_argument("--dry-run", action="store_true", help="不写状态、不推送")
    ap.add_argument("--test-notify", action="store_true", help="测试通知渠道")
    ap.add_argument("--count-out", default="", help="把本轮新增数量写入指定文件（供 CI 循环判断）")
    args = ap.parse_args()

    cfg = load_json(args.config, {})
    apply_env_overrides(cfg)
    interval = args.interval or int(cfg.get("interval") or 600)

    if args.test_notify:
        log("发送测试通知…", log_file=args.log)
        send_notify(cfg, "回响数据监控｜测试通知",
                    "如果你看到这条消息，说明通知渠道配置成功。\n时间 %s"
                    % datetime.now().strftime("%Y-%m-%d %H:%M:%S"), log_file=args.log)
        return 0

    if not args.loop:
        try:
            new_hits = run_once(cfg, args.state, init_mode=args.init,
                                dry_run=args.dry_run, log_file=args.log)
        except RuntimeError as exc:
            log(str(exc), log_file=args.log)
            return 2
        # 供 CI 判断是否需要提交状态文件：只有发现新问卷才提交
        env_file = os.environ.get("GITHUB_ENV")
        if env_file:
            try:
                with open(env_file, "a", encoding="utf-8") as f:
                    f.write("NEW_FOUND=%d\n" % len(new_hits or []))
            except OSError:
                pass
        # 循环模式：把本轮新增数量写入指定文件，供外层脚本判断是否需要提交
        if args.count_out:
            try:
                with open(args.count_out, "w", encoding="utf-8") as f:
                    f.write("%d" % len(new_hits or []))
            except OSError:
                pass
        return 0

    log("开始常驻监控，间隔 %d 秒（Ctrl+C 退出）" % interval, log_file=args.log)
    while True:
        try:
            run_once(cfg, args.state, dry_run=args.dry_run, log_file=args.log)
        except RuntimeError as exc:
            log("本轮失败：%s" % exc, log_file=args.log)
        except KeyboardInterrupt:
            log("已退出", log_file=args.log)
            return 0
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            log("已退出", log_file=args.log)
            return 0


if __name__ == "__main__":
    sys.exit(main())

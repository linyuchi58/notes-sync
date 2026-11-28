#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
高鐵追票小幫手 (THSR Seat Watcher)
-----------------------------------
使用交通部 TDX 運輸資料流通服務的「高鐵對號座剩餘座位」開放資料，
在背景持續監看你想搭的車次，一有座位釋出就透過
網頁即時提示 / 桌面通知 / 聲音 / Email / 手機推播(ntfy) 通知你。

只需要 Python 3.8+，不用安裝任何套件。
執行：  python server.py          （第一次沒有 TDX 金鑰時會自動以示範資料運作）
參數：  --port 8765  --no-browser  --demo
"""
import argparse
import hashlib
import hmac
import ipaddress
import secrets
import shutil
import socket
import subprocess
import json
import os
import random
import smtplib
import ssl
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.header import Header
from email.utils import formataddr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

APP_VERSION = "1.1.0"
TZ = timezone(timedelta(hours=8))  # 台灣時間
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
WATCHES_PATH = os.path.join(DATA_DIR, "watches.json")
EVENTS_PATH = os.path.join(DATA_DIR, "events.json")
INDEX_PATH = os.path.join(HERE, "index.html")
SESS_PATH = os.path.join(DATA_DIR, "sessions.json")
STATIC = {"/icon-180.png": "image/png", "/icon-192.png": "image/png", "/icon-512.png": "image/png"}

TDX_TOKEN_URL = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
TDX_BASE = "https://tdx.transportdata.tw/api/basic"
BOOKING_URL = "https://irs.thsrc.com.tw/IMINT/?locale=tw"

# 高鐵車站（由北到南）
STATIONS = [
    ("0990", "南港"), ("1000", "台北"), ("1010", "板橋"), ("1020", "桃園"),
    ("1030", "新竹"), ("1035", "苗栗"), ("1040", "台中"), ("1043", "彰化"),
    ("1047", "雲林"), ("1050", "嘉義"), ("1060", "台南"), ("1070", "左營"),
]
STATION_NAME = dict(STATIONS)
STATION_ORDER = {sid: i for i, (sid, _) in enumerate(STATIONS)}

LEVEL_TEXT = {2: "尚有座位", 1: "座位有限", 0: "已售完", None: "無資料"}
BOOKING_OPEN_DAYS = 28  # 可訂 29 天內（含乘車當日）→ 今天 + 28 天

DEFAULT_CONFIG = {
    "tdx": {"client_id": "", "client_secret": ""},
    "demo": None,  # None = 沒有金鑰時自動示範
    "email": {
        "enabled": False, "smtp_host": "smtp.gmail.com", "smtp_port": 465,
        "security": "ssl", "username": "", "password": "", "sender": "", "to": "",
    },
    "ntfy": {"enabled": False, "server": "https://ntfy.sh", "topic": ""},
    "poll": {"today_sec": 60, "future_sec": 300},
    "remote": {"pw_salt": "", "pw_hash": "", "lan": False},
    "notify": {"cooldown_min": 10, "notify_soldout": False, "opening_reminder": True,
               "quiet_start": "", "quiet_end": ""},
}

SECRET_FIELDS = [("tdx", "client_secret"), ("email", "password")]


def now_tw():
    return datetime.now(TZ)


def today_str():
    return now_tw().strftime("%Y-%m-%d")


def norm_train(no):
    s = str(no or "").strip()
    return s.lstrip("0") or s


def disp_train(no):
    s = norm_train(no)
    return s.zfill(4) if s.isdigit() else s


def to_level(v):
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("available", "o", "2"):
        return 2
    if s in ("limited", "l", "1"):
        return 1
    if s in ("full", "x", "0", "soldout", "sold out"):
        return 0
    return None


def deep_merge(base, extra):
    out = json.loads(json.dumps(base))
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception:
        try:
            os.replace(path, path + ".broken")
        except Exception:
            pass
        return default


def save_json(path, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def log(*a):
    print(now_tw().strftime("[%H:%M:%S]"), *a, flush=True)


# ---------------------------------------------------------------------------
# TDX client
# ---------------------------------------------------------------------------
class TDXError(Exception):
    pass


class TDXClient:
    def __init__(self, cid, secret):
        self.cid, self.secret = cid, secret
        self.token, self.token_exp = None, 0
        self.lock = threading.Lock()
        self.calls = 0

    def _get_token(self, force=False):
        with self.lock:
            if not force and self.token and time.time() < self.token_exp - 300:
                return self.token
            body = urllib.parse.urlencode({
                "grant_type": "client_credentials",
                "client_id": self.cid, "client_secret": self.secret,
            }).encode()
            req = urllib.request.Request(TDX_TOKEN_URL, data=body, headers={
                "content-type": "application/x-www-form-urlencoded",
                "user-agent": "thsr-watcher/" + APP_VERSION})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    data = json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code in (400, 401):
                    raise TDXError("TDX 金鑰驗證失敗，請確認 Client Id / Client Secret 是否正確")
                raise TDXError("取得 TDX 授權失敗 (HTTP %s)" % e.code)
            except Exception as e:
                raise TDXError("連不上 TDX：%s" % e)
            self.token = data["access_token"]
            self.token_exp = time.time() + int(data.get("expires_in", 3600))
            return self.token

    def get(self, path, params=None, _retry=True):
        q = {"$format": "JSON"}
        q.update(params or {})
        url = TDX_BASE + path + "?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)
        token = self._get_token()
        req = urllib.request.Request(url, headers={
            "authorization": "Bearer " + token, "accept": "application/json",
            "user-agent": "thsr-watcher/" + APP_VERSION})
        self.calls += 1
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                raw = r.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            if e.code == 401 and _retry:
                self._get_token(force=True)
                return self.get(path, params, _retry=False)
            if e.code == 429:
                raise TDXError("TDX 呼叫太頻繁 (429)，已自動放慢")
            if e.code == 404:
                return None
            raise TDXError("TDX 回應錯誤 HTTP %s" % e.code)
        except TDXError:
            raise
        except Exception as e:
            raise TDXError("連線 TDX 失敗：%s" % e)

    # -- high level ---------------------------------------------------------
    def timetable(self, date, o, d):
        data = self.get("/v2/Rail/THSR/DailyTimetable/OD/%s/to/%s/%s" % (o, d, date))
        return parse_timetable(data)

    def seats_od(self, date, o, d):
        data = self.get("/v2/Rail/THSR/AvailableSeatStatus/Train/OD/%s/to/%s/TrainDate/%s" % (o, d, date))
        return parse_seats_od(data, o, d)

    def seats_board(self, o, d):
        data = self.get("/v2/Rail/THSR/AvailableSeatStatusList/%s" % o)
        return parse_board(data, o, d)

    def seats_all_od(self, date, trains):
        if not trains:
            return [], {}
        flt = " or ".join("TrainNo eq '%s'" % disp_train(t) for t in trains[:12])
        data = self.get("/v2/Rail/THSR/AvailableSeatStatus/Train/OD/TrainDate/%s" % date, {"$filter": flt})
        recs = data.get("AvailableSeats", []) if isinstance(data, dict) else (data or [])
        out = []
        for r in recs:
            out.append({"train": norm_train(r.get("TrainNo")),
                        "o": r.get("OriginStationID"), "d": r.get("DestinationStationID"),
                        "std": to_level(r.get("StandardSeatStatus")),
                        "biz": to_level(r.get("BusinessSeatStatus"))})
        return out, meta_of(data)


def meta_of(data):
    if isinstance(data, dict):
        return {"update": data.get("UpdateTime"), "src_update": data.get("SrcUpdateTime") or data.get("UpdateTime"),
                "interval": data.get("UpdateInterval")}
    return {}


def parse_timetable(data):
    rows = data if isinstance(data, list) else (data or {}).get("TrainTimetables", []) if isinstance(data, dict) else []
    out = []
    for r in rows or []:
        info = r.get("DailyTrainInfo") or r.get("TrainInfo") or {}
        o = r.get("OriginStopTime") or {}
        d = r.get("DestinationStopTime") or {}
        no = norm_train(info.get("TrainNo"))
        if not no:
            continue
        out.append({
            "train": no,
            "dep": (o.get("DepartureTime") or "")[:5],
            "arr": (d.get("ArrivalTime") or "")[:5],
            "dir": info.get("Direction"),
            "ending": ((info.get("EndingStationName") or {}).get("Zh_tw") or ""),
            "note": ((info.get("Note") or {}).get("Zh_tw") or "") if isinstance(info.get("Note"), dict) else (info.get("Note") or ""),
        })
    out.sort(key=lambda x: x["dep"])
    return out


def parse_seats_od(data, o, d):
    recs = data.get("AvailableSeats", data.get("Items", [])) if isinstance(data, dict) else (data or [])
    out = {}
    for r in recs or []:
        ro, rd = r.get("OriginStationID"), r.get("DestinationStationID")
        if ro and rd and (ro != o or rd != d):
            continue
        out[norm_train(r.get("TrainNo"))] = {
            "std": to_level(r.get("StandardSeatStatus")),
            "biz": to_level(r.get("BusinessSeatStatus")),
        }
    return out, meta_of(data)


def parse_board(data, o, d):
    recs = data.get("AvailableSeats", data.get("Items", [])) if isinstance(data, dict) else (data or [])
    out = {}
    for r in recs or []:
        if r.get("StationID") and r.get("StationID") != o:
            continue
        for s in r.get("StopStations") or []:
            if s.get("StationID") == d:
                out[norm_train(r.get("TrainNo"))] = {
                    "std": to_level(s.get("StandardSeatStatus")),
                    "biz": to_level(s.get("BusinessSeatStatus")),
                }
    return out, meta_of(data)


# ---------------------------------------------------------------------------
# Demo data source (no key needed) – lets you try every feature
# ---------------------------------------------------------------------------
class DemoClient:
    def __init__(self):
        self.calls = 0
        self.state = {}
        self.rng = random.Random()

    def _trains(self, date, o, d):
        south = STATION_ORDER[o] < STATION_ORDER[d]
        seed = random.Random(date + o + d)
        span = abs(STATION_ORDER[d] - STATION_ORDER[o]) * 11 + 10
        out, t = [], 6 * 60 + 15 + seed.randint(0, 20)
        base = 800 if south else 801
        n = 0
        while t < 23 * 60:
            no = str(base + n * 2 + (0 if n % 3 else 400))
            if not south and int(no) % 2 == 0:
                no = str(int(no) + 1)
            if south and int(no) % 2 == 1:
                no = str(int(no) + 1)
            dep = "%02d:%02d" % divmod(t, 60)
            a = t + span + seed.randint(0, 15)
            out.append({"train": no, "dep": dep, "arr": "%02d:%02d" % divmod(a % 1440, 60),
                        "dir": 0 if south else 1, "ending": "左營" if south else "南港", "note": ""})
            t += seed.choice([20, 25, 30, 35])
            n += 1
        return out

    def timetable(self, date, o, d):
        self.calls += 1
        return self._trains(date, o, d)

    def _seats(self, date, o, d):
        key = (date, o, d)
        st = self.state.get(key)
        trains = self._trains(date, o, d)
        if st is None:
            st = {}
            for t in trains:
                p = self.rng.random()
                st[t["train"]] = {"std": 0 if p < .72 else (1 if p < .87 else 2),
                                  "biz": 0 if p < .5 else (1 if p < .75 else 2)}
            self.state[key] = st
        else:
            for no, s in st.items():
                for k in ("std", "biz"):
                    r = self.rng.random()
                    if s[k] == 0 and r < .06:
                        s[k] = self.rng.choice([1, 1, 2])
                    elif s[k] > 0 and r < .15:
                        s[k] = 0
        return {k: dict(v) for k, v in st.items()}

    def seats_od(self, date, o, d):
        self.calls += 1
        ts = now_tw().replace(second=0, microsecond=0).isoformat()
        return self._seats(date, o, d), {"src_update": ts, "update": ts, "interval": 60}

    def seats_board(self, o, d):
        return self.seats_od(today_str(), o, d)

    def seats_all_od(self, date, trains):
        self.calls += 1
        out = []
        for t in trains:
            for i, (sid, _) in enumerate(STATIONS):
                for sid2, _ in STATIONS[i + 1:]:
                    out.append({"train": norm_train(t), "o": sid, "d": sid2,
                                "std": self.rng.choice([0, 0, 0, 1, 2]), "biz": self.rng.choice([0, 0, 1, 2])})
                    out.append({"train": norm_train(t), "o": sid2, "d": sid,
                                "std": self.rng.choice([0, 0, 0, 1, 2]), "biz": self.rng.choice([0, 0, 1, 2])})
        return out, {}


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
def in_quiet_hours(cfg):
    qs, qe = cfg["notify"].get("quiet_start"), cfg["notify"].get("quiet_end")
    if not qs or not qe:
        return False
    n = now_tw().strftime("%H:%M")
    return (qs <= n < qe) if qs < qe else (n >= qs or n < qe)


def send_email(cfg, subject, text, html):
    e = cfg["email"]
    to_list = [x.strip() for x in str(e.get("to") or "").replace(";", ",").split(",") if x.strip()]
    if not to_list:
        raise RuntimeError("還沒有填收件人 Email")
    if not e.get("smtp_host"):
        raise RuntimeError("還沒有填 SMTP 主機")
    sender = e.get("sender") or e.get("username")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = formataddr((str(Header("高鐵追票小幫手", "utf-8")), sender))
    msg["To"] = ", ".join(to_list)
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    port = int(e.get("smtp_port") or 465)
    sec = e.get("security") or ("ssl" if port == 465 else "starttls")
    ctx = ssl.create_default_context()
    if sec == "ssl":
        s = smtplib.SMTP_SSL(e["smtp_host"], port, timeout=30, context=ctx)
    else:
        s = smtplib.SMTP(e["smtp_host"], port, timeout=30)
        s.ehlo()
        if sec == "starttls":
            s.starttls(context=ctx)
            s.ehlo()
    try:
        if e.get("username"):
            s.login(e["username"], (e.get("password") or "").replace(" ", ""))
        s.sendmail(sender, to_list, msg.as_string())
    finally:
        try:
            s.quit()
        except Exception:
            pass


def send_ntfy(cfg, title, message, priority=5, tags=("train",)):
    n = cfg["ntfy"]
    if not n.get("topic"):
        raise RuntimeError("還沒有設定 ntfy 主題名稱")
    server = (n.get("server") or "https://ntfy.sh").rstrip("/")
    body = json.dumps({"topic": n["topic"], "title": title, "message": message,
                       "priority": priority, "tags": list(tags), "click": BOOKING_URL,
                       "actions": [{"action": "view", "label": "去訂票", "url": BOOKING_URL}]}).encode("utf-8")
    req = urllib.request.Request(server + "/", data=body, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def build_alert_mail(items, kind="release"):
    """items: list of dict(watch, train, dep, arr, std, biz, prev, split)"""
    first = items[0]
    w = first["watch"]
    route = "%s→%s" % (STATION_NAME.get(w["origin"], w["origin"]), STATION_NAME.get(w["dest"], w["dest"]))
    md = w["date"][5:].replace("-", "/")
    if kind == "opening":
        subject = "⏰ %s %s 再過幾分鐘開放訂位" % (md, route)
    elif kind == "release" and all(it.get("first") for it in items):
        subject = "🚄 現在就有位！%s %s 共 %d 班可訂（最早 %s）" % (md, route, len(items), items[0]["dep"])
    elif len(items) == 1 and kind == "release":
        it = items[0]
        subject = "🚄 有票了！%s %s %s次 %s 出發" % (md, route, disp_train(it["train"]), it["dep"])
    elif kind == "split":
        subject = "🔀 可分段購票：%s %s %s次" % (md, route, disp_train(first["train"]))
    elif kind == "soldout":
        subject = "已售完：%s %s %s次" % (md, route, disp_train(first["train"]))
    else:
        subject = "🚄 有票了！%s %s 共 %d 班釋出座位" % (md, route, len(items))
    lines, rows = [], []
    for it in items:
        s = "%s次 %s→%s  標準:%s 商務:%s" % (disp_train(it["train"]), it.get("dep", ""), it.get("arr", ""),
                                         LEVEL_TEXT.get(it.get("std")), LEVEL_TEXT.get(it.get("biz")))
        if it.get("split"):
            s += "  分段：" + it["split"]
        lines.append(s)
        color = lambda lv: {2: "#1a7f37", 1: "#b26a00", 0: "#8a8f98"}.get(lv, "#8a8f98")
        rows.append(
            "<tr><td style='padding:8px 12px;font-size:18px;font-weight:700'>%s</td>"
            "<td style='padding:8px 12px;font-size:16px'>%s → %s</td>"
            "<td style='padding:8px 12px;color:%s;font-weight:700'>標準 %s</td>"
            "<td style='padding:8px 12px;color:%s;font-weight:700'>商務 %s</td></tr>%s" % (
                esc(disp_train(it["train"])), esc(it.get("dep", "")), esc(it.get("arr", "")),
                color(it.get("std")), esc(LEVEL_TEXT.get(it.get("std"))),
                color(it.get("biz")), esc(LEVEL_TEXT.get(it.get("biz"))),
                ("<tr><td colspan=4 style='padding:0 12px 8px;color:#444'>分段組合：%s</td></tr>" % esc(it["split"])) if it.get("split") else ""))
    detected = now_tw().strftime("%H:%M:%S")
    data_t = first.get("src_update") or ""
    if kind == "opening":
        intro = "你追蹤的 %s %s 將在今晚 00:00 開放訂位，記得先登入高鐵 App / 網站準備。" % (w["date"], route)
    elif kind == "soldout":
        intro = "下列車次目前已售完，不用再試了，系統會繼續幫你盯著。"
    elif kind == "release" and all(it.get("first") for it in items):
        intro = "剛開始追蹤，這些車次目前就符合你的條件，可以直接去訂！之後有新的釋票會再通知你。"
    else:
        intro = "偵測到座位釋出！開放資料約有數分鐘延遲，座位可能很快被訂走，請立即嘗試訂票。"
    text = "%s\n\n乘車日：%s  %s\n%s\n\n偵測時間：%s  資料時間：%s\n訂票：%s\nT-EX 行動購票 App 通常最快。" % (
        intro, w["date"], route, "\n".join(lines), detected, data_t, BOOKING_URL)
    html = """<div style="font-family:-apple-system,'Segoe UI','Noto Sans TC','Microsoft JhengHei',sans-serif;max-width:560px;margin:auto;color:#1f2329">
<div style="background:#1f2329;color:#fff;padding:18px 20px;border-radius:12px 12px 0 0">
<div style="font-size:13px;opacity:.8">高鐵追票小幫手</div>
<div style="font-size:22px;font-weight:800;margin-top:4px">%s</div></div>
<div style="border:1px solid #e3e3e3;border-top:0;padding:16px 8px 20px;border-radius:0 0 12px 12px">
<p style="margin:0 12px 12px;font-size:15px">%s</p>
<p style="margin:0 12px 10px;font-size:15px"><b>%s</b>　%s%s%s</p>
<table style="border-collapse:collapse;width:100%%">%s</table>
<div style="margin:18px 12px 6px"><a href="%s" style="background:#f26a21;color:#fff;text-decoration:none;padding:12px 22px;border-radius:999px;font-weight:700;display:inline-block">立即前往高鐵訂票 →</a></div>
<p style="margin:12px 12px 0;color:#666;font-size:13px">偵測時間 %s ・ 資料來源時間 %s<br>小提醒：手機上用「T-EX 行動購票」App 訂通常最快；付款期限內完成付款才算訂到。</p>
</div></div>""" % (esc(subject), esc(intro), esc(w["date"]), esc(route),
                   ("　%d 位" % w["passengers"]) if (w.get("passengers") or 1) > 1 else "",
                   ("　（%s）" % esc(w["note"])) if w.get("note") else "", "".join(rows), BOOKING_URL,
                   esc(detected), esc(data_t))
    return subject, text, html


# ---------------------------------------------------------------------------
# Core watcher
# ---------------------------------------------------------------------------
class Watcher:
    def __init__(self, force_demo=False, cfg=None, watches=None, ev=None):
        self.lock = threading.RLock()
        self.cfg = deep_merge(DEFAULT_CONFIG, cfg if cfg is not None else load_json(CONFIG_PATH, {}))
        self.force_demo = force_demo
        self.watches = watches if watches is not None else load_json(WATCHES_PATH, [])
        if ev is None:
            ev = load_json(EVENTS_PATH, {"seq": 0, "events": [], "notified": {}, "reminded": {}})
        self.seq = ev.get("seq", 0)
        self.events = ev.get("events", [])
        self.notified = ev.get("notified", {})
        self.reminded = ev.get("reminded", {})
        self.groups = {}      # (date,o,d) -> {"trains":[], "seats":{}, "meta":{}, "checked":ts, "tt_at":ts, "error":...}
        self.wstate = {}      # watch id -> {train: {"std":lv,"biz":lv,"good":bool,"since":iso,"hist":[...]}}
        self.split_at = {}
        self.client = None
        self.client_sig = None
        self.last_tick = None
        self.last_error = None
        self.wake = threading.Event()
        self.started = now_tw().isoformat()
        self.notify_log = []
        for w in self.watches:
            w.setdefault("active", True)

    # ---- persistence ----
    def save_cfg(self):
        save_json(CONFIG_PATH, self.cfg)

    def save_watches(self):
        save_json(WATCHES_PATH, self.watches)

    def save_events(self):
        self.events = self.events[-600:]
        save_json(EVENTS_PATH, {"seq": self.seq, "events": self.events,
                                "notified": self.notified, "reminded": self.reminded})

    @property
    def demo(self):
        if self.force_demo:
            return True
        d = self.cfg.get("demo")
        if d is None:
            return not (self.cfg["tdx"].get("client_id") and self.cfg["tdx"].get("client_secret"))
        return bool(d)

    def get_client(self):
        sig = ("demo",) if self.demo else ("tdx", self.cfg["tdx"]["client_id"], self.cfg["tdx"]["client_secret"])
        if sig != self.client_sig:
            self.client = DemoClient() if self.demo else TDXClient(sig[1], sig[2])
            self.client_sig = sig
            self.groups.clear()
        return self.client

    def add_event(self, typ, msg, watch=None, train=None, extra=None):
        self.seq += 1
        e = {"id": self.seq, "ts": now_tw().isoformat(timespec="seconds"), "type": typ, "msg": msg}
        if watch:
            e.update({"watch": watch["id"], "date": watch["date"], "o": watch["origin"], "d": watch["dest"]})
        if train:
            e["train"] = train
        if extra:
            e.update(extra)
        self.events.append(e)
        return e

    # ---- helpers ----
    @staticmethod
    def booking_open_date(date):
        d = datetime.strptime(date, "%Y-%m-%d").date()
        return d - timedelta(days=BOOKING_OPEN_DAYS)

    def is_open(self, date):
        return self.booking_open_date(date) <= now_tw().date()

    def train_matches(self, w, t):
        if w.get("mode") == "trains":
            return t["train"] in [norm_train(x) for x in w.get("trains", [])]
        a, b = w.get("time_from") or "00:00", w.get("time_to") or "23:59"
        return a <= t["dep"] <= b

    def is_good(self, w, s):
        need = 2 if w.get("min_level") == "available" else 1
        seat = w.get("seat", "std")
        std, biz = s.get("std"), s.get("biz")
        if seat == "std":
            return std is not None and std >= need
        if seat == "biz":
            return biz is not None and biz >= need
        return (std is not None and std >= need) or (biz is not None and biz >= need)

    def departed(self, date, dep, margin_min=0):
        try:
            dt = datetime.strptime(date + " " + dep, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        except Exception:
            return False
        return dt <= now_tw() + timedelta(minutes=margin_min)

    # ---- polling ----
    def due_groups(self, force=False):
        today = today_str()
        due = {}
        for w in self.watches:
            if not w.get("active", True):
                continue
            key = (w["date"], w["origin"], w["dest"])
            g = self.groups.get(key) or {}
            interval = self.cfg["poll"]["today_sec"] if w["date"] == today else self.cfg["poll"]["future_sec"]
            interval = max(20, int(interval or 60))
            if g.get("backoff_until", 0) > time.time() and not force:
                continue
            if force or not g.get("checked_ts") or time.time() - g["checked_ts"] >= interval:
                due[key] = True
        return list(due.keys())

    def fetch_group(self, key):
        date, o, d = key
        client = self.get_client()
        g = self.groups.setdefault(key, {})
        if not g.get("trains") or time.time() - g.get("tt_ts", 0) > 6 * 3600:
            g["trains"] = client.timetable(date, o, d) or []
            g["tt_ts"] = time.time()
        if not self.is_open(date):
            g["seats"], g["meta"] = {}, {}
            g["not_open"] = True
        else:
            g["not_open"] = False
            seats, meta = client.seats_od(date, o, d)
            if date == today_str():
                try:
                    bseats, bmeta = client.seats_board(o, d)
                    # 取資料時間較新的來源；缺的車次互補
                    if bseats and (bmeta.get("src_update") or "") >= (meta.get("src_update") or ""):
                        merged = dict(seats)
                        merged.update(bseats)
                        seats, meta = merged, dict(bmeta, source="車站看板")
                    elif bseats:
                        for k, v in bseats.items():
                            seats.setdefault(k, v)
                except TDXError:
                    pass
            g["seats"], g["meta"] = seats, meta
        g["checked_ts"] = time.time()
        g["checked"] = now_tw().isoformat(timespec="seconds")
        g["error"] = None
        return g

    def tick(self, force=False):
        cfg = self.cfg
        with self.lock:
            self.expire_watches()
            keys = self.due_groups(force)
            self.opening_reminders()
        alerts = []  # (kind, watch, items)
        for key in keys:
            try:
                g = self.fetch_group(key)
            except TDXError as e:
                with self.lock:
                    g = self.groups.setdefault(key, {})
                    g["error"] = str(e)
                    g["checked_ts"] = time.time()
                    g["checked"] = now_tw().isoformat(timespec="seconds")
                    if "429" in str(e):
                        g["backoff_until"] = time.time() + 120
                    if self.last_error != str(e):
                        self.add_event("error", str(e))
                        self.save_events()
                    self.last_error = str(e)
                continue
            except Exception as e:
                traceback.print_exc()
                with self.lock:
                    self.groups.setdefault(key, {})["error"] = "內部錯誤：%s" % e
                continue
            with self.lock:
                self.last_error = None
                for w in self.watches:
                    if w.get("active", True) and (w["date"], w["origin"], w["dest"]) == key:
                        alerts.extend(self.evaluate(w, g))
        with self.lock:
            self.check_splits(alerts)
            self.last_tick = now_tw().isoformat(timespec="seconds")
            if alerts:
                self.save_events()
        if alerts:
            self.dispatch(alerts)

    def evaluate(self, w, g):
        out = []
        ws = self.wstate.setdefault(w["id"], {})
        first_run = not ws
        released, soldout = [], []
        for t in g.get("trains", []):
            if not self.train_matches(w, t):
                continue
            no = t["train"]
            s = g.get("seats", {}).get(no)
            if s is None:
                continue
            prev = ws.get(no)
            good = self.is_good(w, s)
            hist = (prev or {}).get("hist", [])
            ts = now_tw().isoformat(timespec="seconds")
            if prev is None or prev.get("std") != s.get("std") or prev.get("biz") != s.get("biz"):
                hist = (hist + [{"t": ts, "std": s.get("std"), "biz": s.get("biz")}])[-40:]
            since = prev.get("since") if prev and prev.get("good") == good else ts
            ws[no] = {"std": s.get("std"), "biz": s.get("biz"), "good": good, "since": since, "hist": hist}
            if self.departed(w["date"], t["dep"]):
                continue
            item = {"watch": w, "train": no, "dep": t["dep"], "arr": t["arr"], "std": s.get("std"), "first": prev is None,
                    "biz": s.get("biz"), "src_update": (g.get("meta") or {}).get("src_update")}
            if good and (prev is None or not prev.get("good")):
                label = "目前有位" if prev is None else "釋出座位"
                self.add_event("release", "%s次 %s 出發 %s（標準 %s／商務 %s）" % (
                    disp_train(no), t["dep"], label, LEVEL_TEXT[s.get("std")], LEVEL_TEXT[s.get("biz")]),
                    w, no, {"first": prev is None, "std": s.get("std"), "biz": s.get("biz"), "dep": t["dep"]})
                released.append(item)
            elif not good and prev is not None and prev.get("good"):
                self.add_event("soldout", "%s次 %s 出發 又售完了" % (disp_train(no), t["dep"]), w, no)
                soldout.append(item)
        if released:
            # cooldown filter
            cd = float(self.cfg["notify"].get("cooldown_min") or 0) * 60
            fresh = []
            for it in released:
                k = "%s|%s" % (w["id"], it["train"])
                if time.time() - self.notified.get(k, 0) >= cd:
                    self.notified[k] = time.time()
                    fresh.append(it)
            if fresh:
                out.append(("release", w, fresh))
        if soldout and self.cfg["notify"].get("notify_soldout"):
            out.append(("soldout", w, soldout))
        w["last_checked"] = g.get("checked")
        return out

    def check_splits(self, alerts):
        """分段購票建議：直達售完時，找同一班車在中途站拆兩段都有位的組合。"""
        client = self.client
        if client is None:
            return
        for w in self.watches:
            if not (w.get("active", True) and w.get("split")) or not self.is_open(w["date"]):
                continue
            key = (w["date"], w["origin"], w["dest"])
            g = self.groups.get(key)
            if not g or g.get("error"):
                continue
            last = self.split_at.get(w["id"], 0)
            if time.time() - last < max(300, self.cfg["poll"]["future_sec"]):
                continue
            ws = self.wstate.get(w["id"], {})
            full = [t for t in g.get("trains", []) if self.train_matches(w, t) and t["train"] in ws
                    and not ws[t["train"]]["good"] and not self.departed(w["date"], t["dep"])]
            if not full:
                continue
            self.split_at[w["id"]] = time.time()
            try:
                recs, _ = client.seats_all_od(w["date"], [t["train"] for t in full])
            except TDXError:
                continue
            by = {}
            for r in recs:
                by[(r["train"], r["o"], r["d"])] = r
            o, d = w["origin"], w["dest"]
            lo, hi = sorted([STATION_ORDER[o], STATION_ORDER[d]])
            mids = [sid for sid, _ in STATIONS if lo < STATION_ORDER[sid] < hi]
            found = []
            for t in full:
                for m in mids:
                    a, b = by.get((t["train"], o, m)), by.get((t["train"], m, d))
                    if a and b and self.is_good(w, a) and self.is_good(w, b):
                        k = "split|%s|%s|%s" % (w["id"], t["train"], m)
                        txt = "%s→%s ＋ %s→%s（同一班車，%s 換座位）" % (
                            STATION_NAME[o], STATION_NAME[m], STATION_NAME[m], STATION_NAME[d], STATION_NAME[m])
                        if time.time() - self.notified.get(k, 0) > 3600:
                            self.notified[k] = time.time()
                            self.add_event("split", "%s次 %s 可分段：%s" % (disp_train(t["train"]), t["dep"], txt), w, t["train"])
                            found.append({"watch": w, "train": t["train"], "dep": t["dep"], "arr": t["arr"],
                                          "std": a.get("std"), "biz": a.get("biz"), "split": txt})
                        break
            if found:
                alerts.append(("split", w, found[:6]))

    def opening_reminders(self):
        if not self.cfg["notify"].get("opening_reminder"):
            return
        n = now_tw()
        if not (n.hour == 23 and n.minute >= 50):
            return
        tomorrow = (n + timedelta(days=1)).date()
        for w in self.watches:
            if not w.get("active", True):
                continue
            if self.booking_open_date(w["date"]) == tomorrow and not self.reminded.get(w["id"]):
                self.reminded[w["id"]] = True
                self.add_event("info", "%s 的車票將於 00:00 開放訂位" % w["date"], w)
                self.save_events()
                threading.Thread(target=self._send_all, args=(build_alert_mail([{"watch": w, "train": "", "dep": "", "arr": ""}], "opening"),), daemon=True).start()

    def expire_watches(self):
        changed = False
        for w in self.watches:
            if not w.get("active", True):
                continue
            last = w.get("time_to") or "23:59"
            if w.get("mode") == "trains":
                g = self.groups.get((w["date"], w["origin"], w["dest"])) or {}
                deps = [t["dep"] for t in g.get("trains", []) if t["train"] in [norm_train(x) for x in w.get("trains", [])]]
                if deps:
                    last = max(deps)
            if self.departed(w["date"], last):
                w["active"] = False
                w["expired"] = True
                self.add_event("info", "%s 的車次都已發車，自動停止追蹤" % w["date"], w)
                changed = True
        if changed:
            self.save_watches()
            self.save_events()

    # ---- notify ----
    def dispatch(self, alerts):
        for kind, w, items in alerts:
            mail = build_alert_mail(items, kind)
            threading.Thread(target=self._send_all, args=(mail,), daemon=True).start()

    def _send_all(self, mail):
        subject, text, html = mail
        cfg = self.cfg
        quiet = in_quiet_hours(cfg)
        if cfg["email"].get("enabled"):
            try:
                send_email(cfg, subject, text, html)
                self._note("email", True, subject)
            except Exception as e:
                self._note("email", False, "Email 寄送失敗：%s" % e)
        if cfg["ntfy"].get("enabled"):
            try:
                parts = text.split("\n\n")
                send_ntfy(cfg, subject, "\n".join(parts[1:3]) if len(parts) > 2 else text,
                          priority=3 if quiet else 5)
                self._note("ntfy", True, subject)
            except Exception as e:
                self._note("ntfy", False, "手機推播失敗：%s" % e)

    def _note(self, ch, ok, msg):
        with self.lock:
            self.notify_log = (self.notify_log + [{"ts": now_tw().isoformat(timespec="seconds"), "ch": ch, "ok": ok, "msg": msg}])[-30:]
            if not ok:
                self.add_event("error", msg)
                self.save_events()
        log(("✔" if ok else "✘"), ch, msg)

    # ---- loop ----
    def run(self):
        log("背景監看已啟動")
        while True:
            try:
                self.tick()
            except Exception:
                traceback.print_exc()
            self.wake.wait(5)
            if self.wake.is_set():
                self.wake.clear()
                try:
                    self.tick(force=True)
                except Exception:
                    traceback.print_exc()

    # ---- API views ----
    def masked_cfg(self):
        c = json.loads(json.dumps(self.cfg))
        for a, b in SECRET_FIELDS:
            c[a][b + "_set"] = bool(c[a].get(b))
            c[a][b] = ""
        r = c.get("remote", {})
        c["remote"] = {"password_set": bool(r.get("pw_hash")), "lan": bool(r.get("lan"))}
        return c

    def snapshot(self, since=0):
        with self.lock:
            today = today_str()
            ws_out = []
            for w in self.watches:
                key = (w["date"], w["origin"], w["dest"])
                g = self.groups.get(key) or {}
                st = self.wstate.get(w["id"], {})
                trains = []
                for t in g.get("trains", []):
                    if not self.train_matches(w, t):
                        continue
                    s = st.get(t["train"]) or g.get("seats", {}).get(t["train"]) or {}
                    trains.append(dict(t, std=s.get("std"), biz=s.get("biz"),
                                       good=self.is_good(w, s) if s else False,
                                       since=s.get("since"), hist=s.get("hist", [])[-12:],
                                       departed=self.departed(w["date"], t["dep"])))
                interval = self.cfg["poll"]["today_sec"] if w["date"] == today else self.cfg["poll"]["future_sec"]
                ws_out.append(dict(w, trains=trains, checked=g.get("checked"), error=g.get("error"),
                                   meta=g.get("meta") or {}, not_open=g.get("not_open", not self.is_open(w["date"])),
                                   open_date=str(self.booking_open_date(w["date"])),
                                   next_in=max(0, int(interval - (time.time() - g.get("checked_ts", 0)))) if g.get("checked_ts") else 0))
            return {
                "version": APP_VERSION, "now": now_tw().isoformat(timespec="seconds"),
                "demo": self.demo, "config": self.masked_cfg(), "watches": ws_out,
                "events": [e for e in self.events if e["id"] > since][-200:],
                "seq": self.seq, "last_tick": self.last_tick, "last_error": self.last_error,
                "calls": getattr(self.client, "calls", 0), "notify_log": self.notify_log[-10:],
                "stations": STATIONS, "started": self.started, "booking_url": BOOKING_URL,
                "open_days": BOOKING_OPEN_DAYS,
            }

    def browse(self, date, o, d):
        client = self.get_client()
        trains = client.timetable(date, o, d) or []
        seats, meta, note = {}, {}, None
        if self.is_open(date):
            seats, meta = client.seats_od(date, o, d)
            if date == today_str():
                try:
                    b, bm = client.seats_board(o, d)
                    if b and (bm.get("src_update") or "") >= (meta.get("src_update") or ""):
                        seats.update(b)
                        meta = dict(bm, source="車站看板")
                except TDXError:
                    pass
        else:
            note = "這天的車票 %s 00:00 才開放訂位，可以先加入追蹤，開賣後自動幫你盯。" % self.booking_open_date(date)
        rows = []
        for t in trains:
            s = seats.get(t["train"], {})
            rows.append(dict(t, std=s.get("std"), biz=s.get("biz"), departed=self.departed(date, t["dep"])))
        return {"trains": rows, "meta": meta, "note": note, "demo": self.demo}

    def upsert_watch(self, data):
        o, d, date = data.get("origin"), data.get("dest"), data.get("date")
        if o not in STATION_NAME or d not in STATION_NAME or o == d:
            raise ValueError("起訖站不正確")
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except Exception:
            raise ValueError("日期格式不正確")
        mode = "trains" if data.get("mode") == "trains" else "window"
        trains = [norm_train(x) for x in data.get("trains") or [] if norm_train(x)]
        if mode == "trains" and not trains:
            raise ValueError("請至少選一個車次")
        w = {
            "id": data.get("id") or uuid.uuid4().hex[:8], "date": date, "origin": o, "dest": d,
            "mode": mode, "trains": trains,
            "time_from": data.get("time_from") or "00:00", "time_to": data.get("time_to") or "23:59",
            "seat": data.get("seat") if data.get("seat") in ("std", "biz", "any") else "std",
            "min_level": "available" if data.get("min_level") == "available" else "limited",
            "split": bool(data.get("split")), "note": str(data.get("note") or "")[:40],
            "passengers": max(1, min(10, int(data.get("passengers") or 1))),
            "active": True, "created": now_tw().isoformat(timespec="seconds"),
        }
        with self.lock:
            for i, x in enumerate(self.watches):
                if x["id"] == w["id"]:
                    w["created"] = x.get("created", w["created"])
                    self.watches[i] = w
                    self.wstate.pop(w["id"], None)
                    break
            else:
                self.watches.append(w)
            self.add_event("info", "開始追蹤 %s %s→%s%s" % (date, STATION_NAME[o], STATION_NAME[d],
                           "（%s）" % "、".join(disp_train(t) for t in trains) if mode == "trains" else "（%s–%s）" % (w["time_from"], w["time_to"])), w)
            self.save_watches()
            self.save_events()
        self.wake.set()
        return w


# ---------------------------------------------------------------------------
# Remote access: password login + sessions
# ---------------------------------------------------------------------------
SESSION_DAYS = 30
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
PROXY_HEADERS = ("X-Forwarded-For", "Forwarded", "X-Forwarded-Host", "X-Real-Ip",
                 "Tailscale-User-Login", "Cf-Connecting-Ip")


def hash_pw(pw, salt_hex):
    return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt_hex), 200000).hex()


class Sessions:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {k: v for k, v in load_json(SESS_PATH, {}).items() if v > time.time()}
        self.fails = {}

    def _key(self, token):
        return hashlib.sha256(token.encode()).hexdigest()

    def create(self):
        tok = secrets.token_urlsafe(32)
        with self.lock:
            self.data[self._key(tok)] = time.time() + SESSION_DAYS * 86400
            save_json(SESS_PATH, self.data)
        return tok

    def valid(self, tok):
        if not tok:
            return False
        exp = self.data.get(self._key(tok))
        return bool(exp and exp > time.time())

    def drop(self, tok):
        with self.lock:
            self.data.pop(self._key(tok or ""), None)
            save_json(SESS_PATH, self.data)

    def clear(self, keep=None):
        with self.lock:
            k = self._key(keep) if keep else None
            self.data = {x: v for x, v in self.data.items() if x == k}
            save_json(SESS_PATH, self.data)

    def throttled(self, ip):
        now = time.time()
        lst = [t for t in self.fails.get(ip, []) if now - t < 600]
        self.fails[ip] = lst
        return len(lst) >= 6

    def fail(self, ip):
        self.fails.setdefault(ip, []).append(time.time())


def local_ips():
    ips = set()
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect(("8.8.8.8", 80))
        ips.add(sk.getsockname()[0])
        sk.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    out = []
    for ip in sorted(ips):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.is_loopback:
            continue
        kind = "tailscale" if a in ipaddress.ip_network("100.64.0.0/10") else ("lan" if a.is_private else "other")
        out.append({"ip": ip, "kind": kind})
    return out


def tailscale_bin():
    for c in ("tailscale", r"C:\Program Files\Tailscale\tailscale.exe",
              "/Applications/Tailscale.app/Contents/MacOS/Tailscale", "/usr/local/bin/tailscale"):
        p = shutil.which(c) or (c if os.path.isfile(c) else None)
        if p:
            return p
    return None


def tailscale_info():
    exe = tailscale_bin()
    if not exe:
        return {"installed": False}
    info = {"installed": True}
    try:
        r = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=8)
        j = json.loads(r.stdout or "{}")
        me = j.get("Self") or {}
        info["running"] = j.get("BackendState") == "Running"
        info["dns"] = (me.get("DNSName") or "").rstrip(".")
        info["ips"] = me.get("TailscaleIPs") or []
    except Exception as e:
        info["error"] = str(e)
    try:
        r = subprocess.run([exe, "serve", "status", "--json"], capture_output=True, text=True, timeout=8)
        info["serving"] = bool((r.stdout or "").strip() not in ("", "{}", "null"))
    except Exception:
        pass
    return info


LOGIN_HTML = """<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>登入・高鐵追票小幫手</title>
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/icon-180.png">
<meta name="theme-color" content="#20252b"><meta name="apple-mobile-web-app-capable" content="yes">
<style>:root{color-scheme:light dark}body{margin:0;min-height:100vh;display:grid;place-items:center;background:light-dark(#f4f5f7,#121418);
font:16px/1.5 -apple-system,"Segoe UI","Noto Sans TC","PingFang TC","Microsoft JhengHei",sans-serif;color:light-dark(#1d2127,#e9ebee)}
form{background:light-dark(#fff,#1b1e24);border:1px solid light-dark(#e3e6ea,#2b3038);border-radius:18px;padding:26px;width:min(360px,90vw)}
.logo{display:flex;gap:10px;align-items:center;font-weight:800;font-size:20px;margin-bottom:18px}.logo img{width:36px;height:36px;border-radius:9px}
input{width:100%;box-sizing:border-box;min-height:48px;font-size:17px;border-radius:12px;border:1px solid light-dark(#d5d9de,#353b44);padding:10px 14px;background:light-dark(#f7f8fa,#20242b);color:inherit}
button{width:100%;margin-top:14px;min-height:48px;border:0;border-radius:999px;background:#f26a21;color:#fff;font-size:17px;font-weight:700}
#m{color:#d93025;min-height:1.5em;margin-top:10px;font-size:14px}</style></head><body>
<form id="f"><div class="logo"><img src="/icon-180.png" alt="">高鐵追票小幫手</div>
<label for="p" style="font-size:14px;opacity:.75">請輸入你在電腦上設定的「手機登入密碼」</label>
<input id="p" type="password" autocomplete="current-password" autofocus style="margin-top:6px">
<button>登入</button><div id="m"></div></form>
<script>document.getElementById('f').addEventListener('submit',async e=>{e.preventDefault();const m=document.getElementById('m');m.textContent='';
try{const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:document.getElementById('p').value})});
const j=await r.json();if(r.ok&&j.ok){location.replace('/')}else{m.textContent=j.error||'登入失敗'}}catch(x){m.textContent='連不上電腦，請確認追票程式還開著'}});</script></body></html>"""

NO_PW_HTML = """<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>尚未開啟遠端使用</title></head><body style="font:17px/1.6 sans-serif;padding:24px;max-width:520px;margin:auto">
<h2>還不能從這裡使用</h2><p>為了安全，請先在<b>電腦上</b>打開追票小幫手 → 右上角「設定」→「⑤ 手機遠端使用」設定一組登入密碼，再回來重新整理這頁。</p></body></html>"""

MANIFEST = {
    "name": "高鐵追票小幫手", "short_name": "追票", "start_url": "/", "scope": "/",
    "display": "standalone", "background_color": "#20252b", "theme_color": "#20252b", "lang": "zh-Hant",
    "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
              {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}],
}

# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
WATCHER = None
SESSIONS = None
BIND = {"host": "127.0.0.1", "port": 8765}


class Handler(BaseHTTPRequestHandler):
    server_version = "THSRWatcher/" + APP_VERSION

    def log_message(self, fmt, *args):
        pass

    def _host(self):
        h = (self.headers.get("Host") or "").strip().lower()
        if h.startswith("["):
            return h[1:h.find("]")] if "]" in h else h
        return h.split(":")[0]

    def _is_local(self):
        """本機直接開啟（不經過任何轉送）才免密碼。"""
        try:
            loop = ipaddress.ip_address(self.client_address[0].split("%")[0]).is_loopback
        except ValueError:
            loop = False
        if not loop or self._host() not in LOCAL_HOSTS:
            return False
        return not any(h in self.headers for h in PROXY_HEADERS)

    def _cookie(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "thsr_s":
                return v
        return None

    def _authed(self):
        return self._is_local() or SESSIONS.valid(self._cookie())

    def _redirect(self, to):
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        for c in getattr(self, "_set_cookies", []):
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path in STATIC:
            try:
                with open(os.path.join(HERE, u.path.lstrip("/")), "rb") as f:
                    return self._send(200, f.read(), STATIC[u.path])
            except FileNotFoundError:
                return self._send(404, {"error": "not found"})
        if u.path == "/manifest.webmanifest":
            return self._send(200, json.dumps(MANIFEST, ensure_ascii=False), "application/manifest+json; charset=utf-8")
        if u.path == "/login":
            if not WATCHER.cfg["remote"].get("pw_hash"):
                return self._send(403, NO_PW_HTML, "text/html; charset=utf-8")
            return self._send(200, LOGIN_HTML, "text/html; charset=utf-8")
        if not self._authed():
            if u.path.startswith("/api/"):
                return self._send(401, {"error": "請先登入", "login": True})
            return self._redirect("/login")
        if u.path == "/api/remote-info":
            r = WATCHER.cfg["remote"]
            return self._send(200, {"local": self._is_local(), "password_set": bool(r.get("pw_hash")),
                                    "lan": bool(r.get("lan")), "bind": BIND["host"], "port": BIND["port"],
                                    "ips": local_ips(), "tailscale": tailscale_info() if self._is_local() else None})
        if u.path in ("/", "/index.html"):
            try:
                with open(INDEX_PATH, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            except FileNotFoundError:
                return self._send(500, "index.html 不見了", "text/plain; charset=utf-8")
        if u.path == "/api/state":
            return self._send(200, WATCHER.snapshot(int(q.get("since") or 0)))
        if u.path == "/api/browse":
            try:
                date, o, d = q.get("date"), q.get("o"), q.get("d")
                if o not in STATION_NAME or d not in STATION_NAME or o == d:
                    raise ValueError("起訖站不正確")
                datetime.strptime(date or "", "%Y-%m-%d")
                return self._send(200, WATCHER.browse(date, o, d))
            except (TDXError, ValueError) as e:
                return self._send(400, {"error": str(e)})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._send(415, {"error": "json only"})
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 65536)
            data = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
        except Exception:
            return self._send(400, {"error": "bad json"})
        path = urllib.parse.urlparse(self.path).path
        W = WATCHER
        ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
        if path == "/api/login":
            r = W.cfg["remote"]
            if not r.get("pw_hash"):
                return self._send(403, {"error": "還沒有在電腦上設定手機登入密碼"})
            if SESSIONS.throttled(ip):
                return self._send(429, {"error": "嘗試太多次，請 10 分鐘後再試"})
            if not hmac.compare_digest(hash_pw(str(data.get("password") or ""), r["pw_salt"]), r["pw_hash"]):
                SESSIONS.fail(ip)
                time.sleep(0.8)
                return self._send(401, {"error": "密碼不對"})
            tok = SESSIONS.create()
            secure = "; Secure" if (self.headers.get("X-Forwarded-Proto") == "https") else ""
            self._set_cookies = ["thsr_s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s" % (tok, SESSION_DAYS * 86400, secure)]
            log("手機登入成功：", ip)
            return self._send(200, {"ok": True})
        if not self._authed():
            return self._send(401, {"error": "請先登入", "login": True})
        if path == "/api/logout":
            SESSIONS.drop(self._cookie())
            self._set_cookies = ["thsr_s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"]
            return self._send(200, {"ok": True})
        try:
            if path == "/api/remote":
                with W.lock:
                    r = W.cfg["remote"]
                    pw = data.get("new_password")
                    if pw is not None:
                        pw = str(pw)
                        if len(pw) < 6:
                            raise ValueError("密碼至少要 6 個字")
                        r["pw_salt"] = secrets.token_hex(16)
                        r["pw_hash"] = hash_pw(pw, r["pw_salt"])
                        SESSIONS.clear(keep=self._cookie())
                    if "lan" in data:
                        if not self._is_local():
                            raise ValueError("「區域網路模式」只能在電腦上切換")
                        if data["lan"] and not r.get("pw_hash"):
                            raise ValueError("請先設定登入密碼")
                        r["lan"] = bool(data["lan"])
                    W.save_cfg()
                need_restart = bool(r.get("lan")) != (BIND["host"] != "127.0.0.1")
                return self._send(200, {"ok": True, "restart": need_restart})
            if path == "/api/tailscale-serve":
                if not self._is_local():
                    raise ValueError("只能在電腦上執行")
                exe = tailscale_bin()
                if not exe:
                    raise ValueError("這台電腦還沒安裝 Tailscale")
                if not W.cfg["remote"].get("pw_hash"):
                    raise ValueError("請先設定手機登入密碼")
                try:
                    rr = subprocess.run([exe, "serve", "--bg", str(BIND["port"])], capture_output=True, text=True, timeout=25)
                    out = (rr.stdout + "\n" + rr.stderr).strip()
                except subprocess.TimeoutExpired as e:
                    out = ((e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")) + \
                          "\n（指令在等待你完成網頁上的確認，完成後再按一次）"
                return self._send(200, {"ok": True, "output": out[-1500:], "info": tailscale_info()})
            if path == "/api/config":
                data.pop("remote", None)
                with W.lock:
                    new = deep_merge(W.cfg, data)
                    for a, b in SECRET_FIELDS:  # 空白 = 保留舊的密碼
                        if not (data.get(a) or {}).get(b):
                            new[a][b] = W.cfg[a].get(b, "")
                        new[a].pop(b + "_set", None)
                    new["poll"]["today_sec"] = max(20, int(new["poll"].get("today_sec") or 60))
                    new["poll"]["future_sec"] = max(60, int(new["poll"].get("future_sec") or 300))
                    W.cfg = new
                    W.save_cfg()
                W.wake.set()
                return self._send(200, {"ok": True, "config": W.masked_cfg(), "demo": W.demo})
            if path == "/api/watch":
                return self._send(200, {"ok": True, "watch": W.upsert_watch(data)})
            if path == "/api/watch/delete":
                with W.lock:
                    W.watches = [w for w in W.watches if w["id"] != data.get("id")]
                    W.wstate.pop(data.get("id"), None)
                    W.save_watches()
                return self._send(200, {"ok": True})
            if path == "/api/watch/booked":
                with W.lock:
                    for w in W.watches:
                        if w["id"] == data.get("id"):
                            w["active"], w["booked"] = False, True
                            W.add_event("info", "已訂到票，停止追蹤 🎉", w)
                    W.save_watches()
                    W.save_events()
                return self._send(200, {"ok": True})
            if path == "/api/watch/toggle":
                with W.lock:
                    for w in W.watches:
                        if w["id"] == data.get("id"):
                            w["active"] = not w.get("active", True)
                            w.pop("expired", None)
                            w.pop("booked", None)
                    W.save_watches()
                W.wake.set()
                return self._send(200, {"ok": True})
            if path == "/api/check-now":
                W.wake.set()
                return self._send(200, {"ok": True})
            if path == "/api/events/clear":
                with W.lock:
                    W.events = []
                    W.save_events()
                return self._send(200, {"ok": True})
            if path == "/api/test-tdx":
                if W.demo:
                    return self._send(200, {"ok": True, "msg": "目前是示範模式（未使用真實資料）"})
                c = TDXClient(W.cfg["tdx"]["client_id"], W.cfg["tdx"]["client_secret"])
                rows = c.timetable(today_str(), "1000", "1070")
                seats, meta = c.seats_od(today_str(), "1000", "1070")
                return self._send(200, {"ok": True, "msg": "連線成功！今天台北→左營 %d 班、%d 班有座位資料，資料時間 %s" % (
                    len(rows), len(seats), meta.get("src_update") or "—")})
            if path == "/api/test-email":
                fake = {"id": "test", "date": today_str(), "origin": "1000", "dest": "1070", "note": "測試信"}
                subject, text, html = build_alert_mail([{"watch": fake, "train": "0803", "dep": "08:00", "arr": "09:45",
                                                         "std": 2, "biz": 1}], "release")
                send_email(W.cfg, "[測試] " + subject, text, html)
                return self._send(200, {"ok": True, "msg": "測試信已寄出，請到收件匣（或垃圾信件匣）確認"})
            if path == "/api/test-ntfy":
                send_ntfy(W.cfg, "[測試] 高鐵追票小幫手", "如果你看到這則通知，代表手機推播設定成功！")
                return self._send(200, {"ok": True, "msg": "已送出測試推播"})
        except (TDXError, ValueError, RuntimeError) as e:
            return self._send(400, {"error": str(e)})
        except smtplib.SMTPAuthenticationError:
            return self._send(400, {"error": "Email 登入失敗：Gmail 請使用「應用程式密碼」，不是一般登入密碼"})
        except Exception as e:
            traceback.print_exc()
            return self._send(400, {"error": "失敗：%s" % e})
        return self._send(404, {"error": "not found"})


def main():
    global WATCHER
    ap = argparse.ArgumentParser(description="高鐵追票小幫手")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--demo", action="store_true", help="強制使用示範資料")
    ap.add_argument("--lan", action="store_true", help="允許同一個 Wi-Fi 的手機連線（需先設定密碼）")
    args = ap.parse_args()
    os.makedirs(DATA_DIR, exist_ok=True)
    global SESSIONS
    WATCHER = Watcher(force_demo=args.demo)
    SESSIONS = Sessions()
    host = "127.0.0.1"
    if args.lan or WATCHER.cfg["remote"].get("lan"):
        if WATCHER.cfg["remote"].get("pw_hash"):
            host = "0.0.0.0"
        else:
            print("⚠ 要讓手機連線，請先在設定裡設定登入密碼；目前只允許本機使用。")
    httpd = None
    for port in range(args.port, args.port + 10):
        try:
            httpd = ThreadingHTTPServer((host, port), Handler)
            break
        except OSError:
            continue
    BIND.update(host=host, port=httpd.server_address[1] if httpd else args.port)
    if not httpd:
        print("找不到可用的連接埠，請關掉其他程式再試。")
        sys.exit(1)
    url = "http://127.0.0.1:%d/" % httpd.server_address[1]
    threading.Thread(target=WATCHER.run, daemon=True).start()
    print("=" * 56)
    print(" 🚄 高鐵追票小幫手 v%s 已啟動" % APP_VERSION)
    print(" 打開瀏覽器：%s" % url)
    print(" 模式：%s" % ("示範資料（請到「設定」填入 TDX 金鑰）" if WATCHER.demo else "TDX 即時資料"))
    if host == "0.0.0.0":
        for i in local_ips():
            print(" 手機（同一個 Wi-Fi）：http://%s:%d/" % (i["ip"], BIND["port"]))
    print(" 保持這個視窗開著，就會在背景持續幫你盯票。按 Ctrl+C 結束。")
    print("=" * 56)
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n掰掰，祝你買到票！")


if __name__ == "__main__":
    main()

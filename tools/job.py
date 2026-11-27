#!/usr/bin/env python3
"""Scheduled sync job. Reads an encrypted task list from the `data` branch,
runs one check pass, sends notifications, writes encrypted results back."""
import base64
import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "local"))
import server as S  # noqa: E402

S.log = lambda *a, **k: None  # keep public logs free of details

from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402

BRANCH = "data"
F_TASKS, F_STATE = "a.bin", "b.bin"
ITER = 150000


# ---------------------------------------------------------------- crypto
def _key(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, ITER, 32)


def enc(obj, pw):
    salt, nonce = os.urandom(16), os.urandom(12)
    ct = AESGCM(_key(pw, salt)).encrypt(nonce, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return json.dumps({"v": 1, "s": b(salt), "n": b(nonce), "c": b(ct)}).encode()


def dec(raw, pw):
    j = json.loads(raw)
    d = base64.b64decode
    return json.loads(AESGCM(_key(pw, d(j["s"]))).decrypt(d(j["n"]), d(j["c"]), None))


# ---------------------------------------------------------------- github
REPO = os.environ.get("GITHUB_REPOSITORY", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")


def gh(method, path, body=None):
    req = urllib.request.Request("https://api.github.com/repos/%s%s" % (REPO, path), method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"authorization": "Bearer " + TOKEN, "accept": "application/vnd.github+json",
                                          "x-github-api-version": "2022-11-28", "user-agent": "sync-job"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            t = r.read()
            return json.loads(t) if t else {}
    except urllib.error.HTTPError as e:
        if e.code in (404, 409):
            return None
        raise


def read_branch():
    ref = gh("GET", "/git/ref/heads/" + BRANCH)
    if not ref:
        return None, {}
    commit = gh("GET", "/git/commits/" + ref["object"]["sha"])
    tree = gh("GET", "/git/trees/" + commit["tree"]["sha"])
    files = {}
    for it in tree.get("tree", []):
        if it["path"] in (F_TASKS, F_STATE):
            blob = gh("GET", "/git/blobs/" + it["sha"])
            files[it["path"]] = {"sha": it["sha"], "raw": base64.b64decode(blob["content"])}
    return ref["object"]["sha"], files


def write_state(raw_state):
    for _ in range(3):
        ref = gh("GET", "/git/ref/heads/" + BRANCH)
        tasks_sha = None
        if ref:
            commit = gh("GET", "/git/commits/" + ref["object"]["sha"])
            tree = gh("GET", "/git/trees/" + commit["tree"]["sha"])
            tasks_sha = next((i["sha"] for i in tree.get("tree", []) if i["path"] == F_TASKS), None)
        blob = gh("POST", "/git/blobs", {"content": base64.b64encode(raw_state).decode(), "encoding": "base64"})
        items = [{"path": F_STATE, "mode": "100644", "type": "blob", "sha": blob["sha"]}]
        if tasks_sha:
            items.append({"path": F_TASKS, "mode": "100644", "type": "blob", "sha": tasks_sha})
        tree = gh("POST", "/git/trees", {"tree": items})
        c = gh("POST", "/git/commits", {"message": "sync", "tree": tree["sha"], "parents": []})
        if ref:
            # 只在分支沒被同時改動時才覆蓋，避免蓋掉手機剛存的清單
            again = gh("GET", "/git/ref/heads/" + BRANCH)
            if again and again["object"]["sha"] != ref["object"]["sha"]:
                continue
            if gh("PATCH", "/git/refs/heads/" + BRANCH, {"sha": c["sha"], "force": True}) is not None:
                return True
        else:
            if gh("POST", "/git/refs", {"ref": "refs/heads/" + BRANCH, "sha": c["sha"]}) is not None:
                return True
        time.sleep(1)
    return False


# ---------------------------------------------------------------- main
def env_cfg(prefs):
    e = os.environ.get
    port = int(e("MAIL_PORT") or 465)
    cfg = {
        "tdx": {"client_id": e("SRC_ID") or "", "client_secret": e("SRC_SECRET") or ""},
        "demo": False,
        "email": {"enabled": bool(e("MAIL_TO") and e("MAIL_USER")), "smtp_host": e("MAIL_HOST") or "smtp.gmail.com",
                  "smtp_port": port, "security": "ssl" if port == 465 else "starttls",
                  "username": e("MAIL_USER") or "", "password": e("MAIL_PASS") or "",
                  "sender": e("MAIL_USER") or "", "to": e("MAIL_TO") or ""},
        "ntfy": {"enabled": bool(e("PUSH_TOPIC")), "server": e("PUSH_SERVER") or "https://ntfy.sh", "topic": e("PUSH_TOPIC") or ""},
        "poll": {"today_sec": 60, "future_sec": 60},
        "notify": {"cooldown_min": 10, "notify_soldout": False, "opening_reminder": True, "quiet_start": "", "quiet_end": ""},
    }
    for k in ("cooldown_min", "notify_soldout", "opening_reminder", "quiet_start", "quiet_end"):
        if k in (prefs or {}):
            cfg["notify"][k] = prefs[k]
    return cfg


class AnonTDX(S.TDXClient):
    """Without keys TDX still answers (with a small quota)."""
    def _get_token(self, force=False):
        return None

    def get(self, path, params=None, _retry=True):
        q = {"$format": "JSON"}
        q.update(params or {})
        url = S.TDX_BASE + path + "?" + S.urllib.parse.urlencode(q, quote_via=S.urllib.parse.quote)
        req = urllib.request.Request(url, headers={"accept": "application/json", "user-agent": "sync-job"})
        self.calls += 1
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                raw = r.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise S.TDXError("HTTP %s" % e.code)
        except Exception as e:
            raise S.TDXError(str(e))


def main():
    pw = os.environ.get("APP_KEY")
    if not pw:
        print("not configured")
        return
    mode = os.environ.get("RUN_MODE", "")
    _, files = read_branch()
    tasks = dec(files[F_TASKS]["raw"], pw) if F_TASKS in files else {"watches": [], "prefs": {}}
    state = {}
    if F_STATE in files:
        try:
            state = dec(files[F_STATE]["raw"], pw)
        except Exception:
            state = {}
    prefs = tasks.get("prefs") or {}
    cfg = env_cfg(prefs)

    if mode == "test":
        fake = {"id": "test", "date": S.today_str(), "origin": "1000", "dest": "1070", "note": "測試"}
        subj, text, html = S.build_alert_mail([{"watch": fake, "train": "0803", "dep": "08:00", "arr": "09:45", "std": 2, "biz": 1}], "release")
        res = []
        if cfg["email"]["enabled"]:
            try:
                S.send_email(cfg, "[測試] " + subj, text, html)
                res.append("mail ok")
            except Exception as e:
                res.append("mail fail: %s" % type(e).__name__)
        if cfg["ntfy"]["enabled"]:
            try:
                S.send_ntfy(cfg, "[測試] 通知設定成功", "收到這則就代表手機推播 OK")
                res.append("push ok")
            except Exception as e:
                res.append("push fail: %s" % type(e).__name__)
        state["test_result"] = {"ts": S.now_tw().isoformat(timespec="seconds"), "result": res or ["no channel configured"]}
        write_state(enc(state, pw))
        print(", ".join(res) or "no channel")
        return

    watches = tasks.get("watches") or []
    expired = set(state.get("expired") or [])
    for w in watches:
        w.setdefault("active", True)
        if w["id"] in expired:
            w["active"], w["expired"] = False, True

    ev = {"seq": state.get("seq", 0), "events": state.get("events", []),
          "notified": state.get("notified", {}), "reminded": state.get("reminded", {})}
    W = S.Watcher(cfg=cfg, watches=watches, ev=ev)
    W.save_cfg = W.save_watches = W.save_events = lambda: None
    W.groups = {tuple(k.split("|")): v for k, v in (state.get("groups") or {}).items()}
    W.wstate = state.get("wstate") or {}
    W.split_at = state.get("split_at") or {}
    if not (cfg["tdx"]["client_id"] and cfg["tdx"]["client_secret"]):
        W.client, W.client_sig = AnonTDX("", ""), ("tdx", "", "")
    sent = []

    def dispatch(alerts):
        for kind, w, items in alerts:
            sent.append(kind)
            W._send_all(S.build_alert_mail(items, kind))
    W.dispatch = dispatch

    before = set(threading.enumerate())
    if any(w.get("active") for w in watches):
        W.tick(force=True)
    for t in threading.enumerate():
        if t not in before:
            t.join(60)

    ids = {w["id"] for w in watches}
    keys = {"%s|%s|%s" % (w["date"], w["origin"], w["dest"]) for w in watches}
    new_state = {
        "seq": W.seq, "events": W.events[-300:], "notified": W.notified, "reminded": W.reminded,
        "groups": {k: v for k, v in ({"|".join(kk): vv for kk, vv in W.groups.items()}).items() if k in keys},
        "wstate": {k: v for k, v in W.wstate.items() if k in ids},
        "split_at": {k: v for k, v in W.split_at.items() if k in ids},
        "expired": sorted(w["id"] for w in watches if w.get("expired")),
        "notify_log": W.notify_log[-10:], "test_result": state.get("test_result"),
        "last_error": W.last_error,
    }

    def sig(st):
        x = json.loads(json.dumps(st))
        for g in x.get("groups", {}).values():
            for k in ("checked", "checked_ts", "tt_ts", "meta"):
                g.pop(k, None)
        return hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()

    now = time.time()
    changed = sig(new_state) != state.get("sig")
    stale = now - (state.get("saved_ts") or 0) > 3600
    new_state.update(sig=sig(new_state), last_run=S.now_tw().isoformat(timespec="seconds"),
                     saved_ts=now if (changed or stale) else state.get("saved_ts"))
    if changed or stale:
        write_state(enc(new_state, pw))
    print("ok tasks=%d active=%d calls=%d alerts=%d saved=%s" % (
        len(watches), sum(1 for w in watches if w.get("active")), getattr(W.client, "calls", 0), len(sent), changed or stale))


if __name__ == "__main__":
    main()

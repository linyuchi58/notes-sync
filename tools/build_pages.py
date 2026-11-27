#!/usr/bin/env python3
"""Builds docs/index.html (phone/cloud UI) from local/index.html + tools/cloud_adapter.js."""
import json, os, re
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
src = open(os.path.join(ROOT, "local", "index.html"), encoding="utf-8").read()
adapter = open(os.path.join(ROOT, "tools", "cloud_adapter.js"), encoding="utf-8").read()

def R(a, b, count=1):
    global src
    assert src.count(a) == count, (src.count(a), a[:80])
    src = src.replace(a, b)

R("<title>高鐵追票小幫手</title>", """<title>Sync</title>
<link rel="manifest" href="manifest.webmanifest"><link rel="apple-touch-icon" href="icon-180.png">
<meta name="theme-color" content="#20252b"><meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Sync"><meta name="robots" content="noindex,nofollow">""")
# api -> adapter
src = re.sub(r"async function api\(path,body\)\{.*?\n\}\n", "const api=(p,b)=>window.CloudAPI(p,b);\n", src, count=1, flags=re.S)
assert "window.CloudAPI(p,b)" in src
# remove local settings JS block
src = re.sub(r"/\* ---------- settings ---------- \*/.*?(?=/\* ---------- loop ---------- \*/)", "", src, count=1, flags=re.S)
R("const hot=fresh.filter(e=>e.type==='release'||e.type==='split');", "const hot=fresh.filter(e=>(e.type==='release'||e.type==='split')&&!e.quiet);")
R("'與追票程式失去連線，請確認視窗沒有被關掉'", "'尚未解鎖，或暫時連不上 GitHub'")
R("`${S.demo?'示範模式':'即時資料'}・追蹤 ${act} 組・上次檢查 ${S.last_tick?hm(S.last_tick):'—'}${S.last_error?'・'+S.last_error:''}`",
  "`追蹤 ${act} 組・網頁檢查 ${S.last_tick?hm(S.last_tick):'—'}・雲端 ${S.cloud_run?hm(S.cloud_run):'—'}${S.cloud_running?'（執行中）':''}${S.last_error?'・'+S.last_error:''}`")
R("只要這個程式開著，關掉網頁也會繼續盯，並寄 Email / 推播給你。", "網頁開著時每分鐘直接檢查；關掉後雲端約每 5–15 分鐘檢查一次，並寄 Email／推播給你。")
R("w.checked?`${ago(w.checked)}檢查・${w.next_in}s 後再查`:'等待第一次檢查…'", "w.checked?`${ago(w.checked)}檢查`:'等待第一次檢查…'")
# settings dialog replacement
src = re.sub(r'<dialog id="dlg">.*?</dialog>', '''<dialog id="dlg"><form class="dlg" id="setForm" method="dialog">
  <h3>設定</h3>
  <fieldset><legend>雲端狀態</legend>
    <div class="sub" id="cInfo" style="font-size:14.5px"></div>
    <div class="row" style="margin-top:10px"><button type="button" class="btn sec sm" id="cRun" style="flex:0 0 auto">雲端立即檢查</button>
      <button type="button" class="btn sec sm" id="cTest" style="flex:0 0 auto">寄測試通知</button></div>
    <div class="sub" id="cLinks" style="margin-top:10px"></div>
  </fieldset>
  <fieldset><legend>通知偏好（加密存在雲端）</legend>
    <label for="nCool">同一班車重複通知的間隔（分鐘）</label><input id="nCool" type="number" min="0">
    <div class="row"><div><label for="qS">安靜時段開始</label><input id="qS" type="time"></div><div><label for="qE">安靜時段結束</label><input id="qE" type="time"></div></div>
    <div class="sub">安靜時段內手機推播不強制響鈴，Email 照常寄。</div>
    <label class="check"><input type="checkbox" id="nSold"> 有票又被訂走時也通知我</label>
    <label class="check"><input type="checkbox" id="nOpen"> 開賣前一晚 23:50 左右提醒我</label>
  </fieldset>
  <fieldset><legend>這支手機</legend>
    <label for="sRepo">Repo</label><input id="sRepo" disabled>
    <label for="sLive">網頁開著時每幾秒檢查一次</label><input id="sLive" type="number" min="30">
    <label for="sTid">TDX Client Id（選填，填了比較不會被限流）</label><input id="sTid" autocomplete="off">
    <label for="sTsec">TDX Client Secret</label><input id="sTsec" type="password" autocomplete="off">
    <div class="row" style="margin-top:10px"><button type="button" class="btn sec sm" id="cLogout" style="flex:0 0 auto">登出這台裝置</button></div>
  </fieldset>
  <div class="row" style="justify-content:flex-end">
    <button type="button" class="btn sec" id="setCancel" style="flex:0 0 auto">取消</button>
    <button type="submit" class="btn" style="flex:0 0 auto">儲存</button>
  </div>
</form></dialog>
<div id="lock" hidden style="position:fixed;inset:0;z-index:50;background:var(--bg);overflow:auto;display:grid;place-items:center;padding:20px">
<form id="lkForm" class="card" style="width:min(420px,100%)">
  <div class="logo" style="color:var(--ink);margin-bottom:6px"><i style="color:#fff">S</i>Sync</div>
  <div class="sub">第一次在這台裝置使用，請輸入連線資料（只存在這台裝置）。</div>
  <label for="lkRepo">Repo（帳號/名稱）</label><input id="lkRepo" autocomplete="off" autocapitalize="off">
  <label for="lkTok">GitHub 權杖</label><input id="lkTok" type="password" autocomplete="off">
  <label for="lkKey">通行密語</label><input id="lkKey" type="password" autocomplete="off">
  <details style="margin-top:10px"><summary class="sub">TDX 金鑰（選填）</summary>
    <label for="lkTid">Client Id</label><input id="lkTid" autocomplete="off">
    <label for="lkTsec">Client Secret</label><input id="lkTsec" type="password" autocomplete="off"></details>
  <button class="btn" id="lkBtn" style="width:100%;margin-top:16px">解鎖</button>
  <div id="lkMsg" style="color:var(--err);margin-top:10px;min-height:1.4em;font-size:14px"></div>
</form></div>''', src, count=1, flags=re.S)
assert 'id="lkForm"' in src
# fix [hidden] for lock (display:grid inline overrides) — handled by [hidden]{display:none!important}
R("@media(max-width:900px){.grid{grid-template-columns:minmax(0,1fr)}}", "@media(max-width:900px){.grid{grid-template-columns:minmax(0,1fr)}.grid>section:nth-child(2){order:-1}}")
# insert adapter before main script
R("<script>\n{\nconst $=s=>", "<script>\n" + adapter + "\n</script>\n<script>\n{\nconst $=s=>")
open(os.path.join(ROOT, "docs", "index.html"), "w", encoding="utf-8").write(src)
json.dump({"name": "Sync", "short_name": "Sync", "start_url": "./", "scope": "./", "display": "standalone",
           "background_color": "#20252b", "theme_color": "#20252b",
           "icons": [{"src": "icon-192.png", "sizes": "192x192", "type": "image/png"},
                     {"src": "icon-512.png", "sizes": "512x512", "type": "image/png"}]},
          open(os.path.join(ROOT, "docs", "manifest.webmanifest"), "w"), ensure_ascii=False)
open(os.path.join(ROOT, "docs", ".nojekyll"), "w").close()
print("built docs/index.html", len(src))

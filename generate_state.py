#!/usr/bin/env python3
"""Leo 显示助理后端：聚合天气/AQI/待办/股市状态/播报队列，JSON 给设备。
纯标准库。运行: python3 server.py [port]  默认 8078，绑 0.0.0.0 局域网。
数据文件（与本脚本同目录或环境变量指定）:
  snapshot.json  助手维护的简报/待办/触发位（沿用 leo-bridge 契约）
  outbox.json    播报队列 [{id, level:P0/P1/P2, title, text, expires_at}]
静默时段 22:30-08:00：alert 只上屏不发声（voice=false）。
"""
import json, os, subprocess, sys, threading, time, urllib.request
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT = os.environ.get("LEO_SNAPSHOT", os.path.join(BASE, "snapshot.json"))
OUTBOX = os.path.join(BASE, "outbox.json")
AUDIO_DIR = os.path.join(BASE, "audio")
LAT, LON = 41.81, 123.43  # 沈阳
CST = timezone(timedelta(hours=8))


_cache = {"weather": None, "aqi": None, "at": 0}
_mkt = {"data": None, "at": 0}
_lock = threading.Lock()

def now_cst():
    return datetime.now(CST)

def fetch_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "leo-display/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def weather_aqi():
    with _lock:
        if _cache["weather"] and time.time() - _cache["at"] < 1800:
            return _cache["weather"], _cache["aqi"]
    w = a = None
    try:
        d = fetch_json(
            f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}"
            "&current=temperature_2m,apparent_temperature,weather_code,is_day"
            "&hourly=temperature_2m&forecast_hours=18&timezone=Asia%2FShanghai")
        c = d["current"]
        hours = d.get("hourly", {})
        temps = hours.get("temperature_2m", [])[:18]
        w = {"temp": round(c["temperature_2m"]), "feels_like": round(c["apparent_temperature"]),
             "code": c["weather_code"], "is_day": bool(c.get("is_day", 1)),
             "hourly_temp": [round(t) for t in temps],
             "as_of": now_cst().isoformat(timespec="seconds"), "source": "Open-Meteo"}
    except Exception as e:
        w = {"error": str(e)}
    try:
        d = fetch_json(
            f"https://air-quality-api.open-meteo.com/v1/air-quality?latitude={LAT}&longitude={LON}"
            "&current=pm2_5,us_aqi&timezone=Asia%2FShanghai")
        c = d["current"]
        v = int(round(c["us_aqi"]))
        level = "优" if v <= 50 else "良" if v <= 100 else "轻度" if v <= 150 else "中度" if v <= 200 else "重度"
        a = {"value": v, "level": level, "pm2_5": round(c["pm2_5"]),
             "as_of": now_cst().isoformat(timespec="seconds"), "source": "Open-Meteo CAMS"}
    except Exception as e:
        a = {"error": str(e)}
    with _lock:
        if "error" not in (w or {}):
            _cache.update(weather=w, aqi=a, at=time.time())
        return (_cache["weather"] or w), (_cache["aqi"] or a)

def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def silent_now():
    n = now_cst()
    mins = n.hour * 60 + n.minute
    return mins >= 22 * 60 + 30 or mins < 8 * 60


INDICES=[("上证","1.000001"),("深成","0.399001"),("创业板","0.399006"),("沪深300","1.000300")]
SECTORS=[("银行","1.512800"),("证券","1.512880"),("半导体","1.512480"),("医药","1.512010"),
 ("消费","0.159928"),("新能源","1.516160"),("军工","1.512660"),("煤炭","1.515220"),
 ("电力","0.159611"),("地产","1.512200"),("酒","1.512690"),("芯片","0.159995")]
def quotes(secids):
    if not secids: return {}
    u=("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&fields=f12,f14,f2,f3&secids="
       +",".join(secids))
    req=urllib.request.Request(u,headers={"User-Agent":"Mozilla/5.0","Referer":"https://quote.eastmoney.com/"})
    with urllib.request.urlopen(req,timeout=8) as r:
        d=json.loads(r.read().decode())
    out={}
    for x in (d.get("data") or {}).get("diff") or []:
        out[x["f12"]]={"price":x.get("f2"),"pct":x.get("f3")}
    return out

def quotes_sina(secids):
    codes=[]
    for s in secids:
        mkt,code=s.split(".")
        codes.append(("sh" if mkt=="1" else "sz")+code)
    u="https://hq.sinajs.cn/list="+",".join(codes)
    req=urllib.request.Request(u,headers={"User-Agent":"Mozilla/5.0","Referer":"https://finance.sina.com.cn/"})
    with urllib.request.urlopen(req,timeout=8) as r:
        txt=r.read().decode("gbk","ignore")
    out={}
    for line in txt.splitlines():
        if '="' not in line: continue
        head,body=line.split('="',1); code=head[-6:]
        f=body.rstrip('";').split(",")
        try:
            prev=float(f[2]); price=float(f[3])
            if price>0 and prev>0:
                out[code]={"price":price,"pct":round((price-prev)/prev*100,2)}
        except Exception: pass
    return out
def market(snap):
    if _mkt["data"] and time.time()-_mkt["at"]<20: return _mkt["data"]
    pool=snap.get("pool",[]); holds=snap.get("holdings",[])
    secids=[s for _,s in INDICES]+[s for _,s in SECTORS]+[p["secid"] for p in pool if p.get("secid")]+[h["secid"] for h in holds if h.get("secid")]
    try: q=quotes(sorted(set(secids)))
    except Exception: q={}
    if not q:
        try: q=quotes_sina(sorted(set(secids)))
        except Exception: q={}
    def row(name,secid,note=""):
        code=secid.split(".")[-1] if secid else ""
        v=q.get(code,{})
        return {"name":name,"price":v.get("price"),"pct":v.get("pct"),"note":note}
    alerts=[]
    for a in snap.get("trade_alerts",[]):
        code=a.get("code",""); v=q.get(code,{})
        price=v.get("price"); trig=a.get("trigger") or 0
        dist=round((price-trig)/trig*100,2) if price and trig else None
        alerts.append({**a,"price":price,"pct":v.get("pct"),"dist_pct":dist})
    data={"indices":[row(n,s) for n,s in INDICES],
          "sectors":[row(n,s) for n,s in SECTORS],
          "pool":[row(p["name"],p.get("secid",""),p.get("note","")) for p in pool],
          "holdings":[row(h["name"],h.get("secid",""),h.get("note","")) for h in holds],
          "trade_alerts":alerts,
          "lamp":snap.get("lamp",{"state":"green","text":"无触发"})}
    if q: _mkt.update(data=data,at=time.time())
    return data

def build_state():
    snap = read_json(SNAPSHOT, {})
    w, a = weather_aqi()
    todos_lines = snap.get("todos", {}).get("lines", [])
    items = [{"text": t, "priority": i, "done": False} for i, t in enumerate(todos_lines[:3])]
    trig = snap.get("triggers", {}).get("lines", [])
    outbox = read_json(OUTBOX, [])
    alert = None
    now = now_cst()
    for item in outbox:
        exp = item.get("expires_at")
        if exp:
            try:
                if datetime.fromisoformat(exp) < now:
                    continue
            except Exception:
                pass
        alert = {"id": item.get("id"), "level": item.get("level", "P1"),
                 "title": item.get("title", ""), "text": item.get("text", ""),
                 "voice": bool(item.get("force_voice")) or not silent_now(),
                 "audio": f"/audio/{item.get('id')}.wav"}
        break
    return {
        "version": 1,
        "server_time": now.isoformat(timespec="seconds"),
        "silent": silent_now(),
        "weather": w, "aqi": a,
        "todo": {"items": items, "progress": {"done": 0, "total": len(items)},
                 "as_of": snap.get("as_of")},
        "stock": {"state": trig[0] if trig else "试点空仓",
                  "lines": trig, "index_series": [], "prev_close": None,
                  "trigger": None, "as_of": snap.get("as_of")},
        "brief": snap.get("brief", {}),
        "market": market(snap),
        "alert": alert,
    }


if __name__=="__main__":
    state=build_state()
    with open(os.path.join(BASE,"state"),"w",encoding="utf-8") as f:
        json.dump(state,f,ensure_ascii=False)
    print("state written", state["server_time"])

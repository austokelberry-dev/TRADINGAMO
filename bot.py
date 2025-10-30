#!/usr/bin/env python3
# TRADINGAO — Free fallbacks: Yahoo (stocks), Coinbase (crypto)

import os, time, json, argparse
from datetime import datetime, timedelta, timezone

import pandas as pd
import numpy as np
import requests
from requests.adapters import HTTPAdapter
try:
    from urllib3.util.retry import Retry
except Exception:
    from urllib3.util import Retry
from dotenv import load_dotenv
import yfinance as yf

# --- Load .env explicitly ---
load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), ".env"))

DEBUG = os.getenv("DEBUG","false").strip().lower() in {"1","true","yes","on","y"}

def getenv_str(k, default=""):
    v = os.getenv(k)
    return v if v is not None and v != "" else default
def getenv_int(k, d): 
    try: return int(getenv_str(k, str(d)))
    except: return d
def getenv_float(k, d): 
    try: return float(getenv_str(k, str(d)))
    except: return d
def getenv_bool(k, d=False):
    v = getenv_str(k, "")
    if v == "": return d
    return v.strip().lower() in {"1","true","yes","on","y"}
def parse_csv(s):
    return [t.strip().upper() for t in s.split(",") if t.strip()] if s else []

DISCORD_WEBHOOK_URL = getenv_str("DISCORD_WEBHOOK_URL","")
FINNHUB_API_KEY     = getenv_str("FINNHUB_API_KEY","").strip()

TICKERS_STOCK  = parse_csv(getenv_str("TICKERS_STOCK","AAPL,MSFT,NVDA,TSLA,AMZN,META,GOOGL,AMD,NFLX,MU,SOXL,TQQQ"))
TICKERS_CRYPTO = parse_csv(getenv_str("TICKERS_CRYPTO","BTC-USD,ETH-USD,SOL-USD,DOGE-USD,XRP-USD"))

POLL_SECONDS = getenv_int("POLL_SECONDS", 300)
STATE_FILE   = getenv_str("STATE_FILE", ".state.json")

EMA_SHORT  = getenv_int("EMA_SHORT", 9)
EMA_LONG   = getenv_int("EMA_LONG", 21)
RSI_LENGTH = getenv_int("RSI_LENGTH", 14)
RSI_MIN_BUY  = getenv_int("RSI_MIN_BUY", 41)
RSI_MAX_SELL = getenv_int("RSI_MAX_SELL", 60)
VOLUME_SPIKE_MULT   = getenv_float("VOLUME_SPIKE_MULT", 1.8)
SIGNAL_COOLDOWN_MIN = getenv_int("SIGNAL_COOLDOWN_MIN", 30)

DAILY_SUMMARY      = getenv_bool("DAILY_SUMMARY", True)
SUMMARY_TIME       = getenv_str("SUMMARY_TIME", "14:05")
SEND_EMPTY_SUMMARY = getenv_bool("SEND_EMPTY_SUMMARY", False)
SUMMARY_TITLE      = getenv_str("SUMMARY_TITLE", "TRADINGAO Daily Summary")

RISK_PER_TRADE_PCT = getenv_float("RISK_PER_TRADE_PCT", 0.5)
ACCOUNT_EQUITY     = getenv_float("ACCOUNT_EQUITY", 5000)
TP_MULT            = getenv_float("TP_MULT", 1.5)
SL_ATR_MULT        = getenv_float("SL_ATR_MULT", 1.0)
LOG_DIR            = getenv_str("LOG_DIR","logs")
PERF_FILE          = getenv_str("PERF_FILE",".performance.json")

NEWS_FILTER         = getenv_bool("NEWS_FILTER", True)
NEWS_LOOKBACK_HOURS = getenv_int("NEWS_LOOKBACK_HOURS", 12)

def make_http_session():
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0"})
    retry = Retry(total=3, backoff_factor=0.4,
                  status_forcelist=[429,500,502,503,504],
                  allowed_methods=["GET","HEAD"],
                  respect_retry_after_header=True,
                  raise_on_status=False)
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.mount("http://",  HTTPAdapter(max_retries=retry))
    return s
HTTP = make_http_session()

# ---------- Discord ----------
def post_discord(text: str) -> bool:
    if not DISCORD_WEBHOOK_URL:
        print("[WARN] No DISCORD_WEBHOOK_URL; skipping post.")
        return False
    try:
        r = HTTP.post(DISCORD_WEBHOOK_URL, json={"content": text}, timeout=15)
        if r.status_code // 100 != 2:
            print(f"[WARN] Discord non-2xx: {r.status_code} {r.text[:200]}")
            return False
        return True
    except Exception as e:
        print("[WARN] Discord post failed:", e); return False
def ping_discord(): post_discord("✅ TRADINGAO online: webhook OK.")

# ---------- State / perf ----------
def load_state(path=STATE_FILE):
    try:
        with open(path,"r") as f: return json.load(f)
    except: return {"last_signals": {}, "day_items": []}
def save_state(path, st):
    tmp = path + ".tmp"
    with open(tmp,"w") as f: json.dump(st,f,indent=2)
    os.replace(tmp,path)
def cooldown_ok(st, sym, minutes=SIGNAL_COOLDOWN_MIN):
    last = st.get("last_signals",{}).get(sym)
    if not last: return True
    t = datetime.fromisoformat(last)
    return (datetime.now(timezone.utc)-t) >= timedelta(minutes=minutes)
def mark_signal(st, sym): st.setdefault("last_signals",{})[sym]=datetime.now(timezone.utc).isoformat()
def load_perf():
    try:
        with open(PERF_FILE,"r") as f: return json.load(f)
    except: return {"trades":[]}
def save_perf(p): 
    with open(PERF_FILE,"w") as f: json.dump(p,f,indent=2)

# ---------- Free fallbacks ----------
def yahoo_interval_map(res: str):
    res=res.upper()
    if res in ("1","1M","1MIN"): return ("1m","1d")
    if res in ("5","5M","5MIN"): return ("5m","5d")
    if res in ("15","15M","15MIN"): return ("15m","5d")
    if res in ("60","1H","60M"): return ("60m","1mo")
    if res in ("D","1D","1440"): return ("1d","1y")
    return ("5m","5d")

def yahoo_candles(symbol: str, resolution: str, bars: int = 300):
    """
    Robust Yahoo fallback using Ticker.history (avoids scalar/index issues).
    Returns df with o,h,l,c,v indexed by UTC time, or None.
    """
    try:
        # Map our resolution to a safe Yahoo interval/period
        res = resolution.upper()
        if res in ("1","1M","1MIN"):
            interval, period = "1m", "1d"
        elif res in ("5","5M","5MIN"):
            interval, period = "5m", "5d"
        elif res in ("15","15M","15MIN"):
            interval, period = "15m", "5d"
        elif res in ("60","1H","60M"):
            interval, period = "60m", "1mo"
        elif res in ("D","1D","1440"):
            interval, period = "1d", "1y"
        else:
            interval, period = "5m", "5d"

        tk = yf.Ticker(symbol)
        df = tk.history(period=period, interval=interval, actions=False, auto_adjust=False, prepost=False)

        # Some yfinance versions return empty or bizarre frames; guard them
        if df is None or not isinstance(df, pd.DataFrame) or df.empty:
            print(f"[INFO] yahoo empty/bad for {symbol} {interval}/{period}")
            return None

        # If columns are MultiIndex (rare for single symbol), flatten
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [' '.join([c for c in col if c]).strip() for col in df.columns.values]

        # Normalize expected columns
        cols = {c.lower(): c for c in df.columns}
        need = ["open","high","low","close","volume"]
        if not all(n in cols for n in need):
            print(f"[INFO] yahoo missing cols for {symbol}: have {list(df.columns)}")
            return None

        df = df.tail(bars).copy()
        out = pd.DataFrame({
            "o": df[cols["open"]].astype(float),
            "h": df[cols["high"]].astype(float),
            "l": df[cols["low"]].astype(float),
            "c": df[cols["close"]].astype(float),
            "v": df[cols["volume"]].astype(float),
        })

        # Ensure UTC DateTimeIndex
        out.index = pd.to_datetime(out.index, utc=True)
        return out

    except Exception as e:
        print(f"[WARN] yahoo fetch {symbol} error: {e}")
        return None

def coinbase_granularity(resolution: str) -> int:
    res = resolution.upper()
    if res == "1": return 60
    if res in ("5","5M","5MIN"): return 300
    if res in ("15","15M","15MIN"): return 900
    if res in ("60","1H","60M"): return 3600
    if res in ("360","6H"): return 21600
    if res in ("D","1D","1440"): return 86400
    try:
        n=int(res)
        if n<=1: return 60
        if n<=5: return 300
        if n<=15: return 900
        if n<=60: return 3600
        if n<=360: return 21600
    except: pass
    return 300

def coinbase_candles(usd_pair: str, resolution: str, bars: int = 300):
    product = usd_pair.upper()  # e.g., BTC-USD
    gran = coinbase_granularity(resolution)
    limit = min(max(bars, 50), 300)
    url = f"https://api.exchange.coinbase.com/products/{product}/candles"
    r = HTTP.get(url, params={"granularity": gran}, timeout=15)
    if r.status_code != 200:
        print(f"[WARN] coinbase candle {usd_pair} HTTP {r.status_code} | {r.text[:200]}")
        return None
    try:
        raw = r.json()
        if not isinstance(raw,list) or not raw: return None
        raw = list(reversed(raw[:limit]))  # oldest->newest
        arr = np.array(raw, dtype=float)
        df = pd.DataFrame({
            "t": arr[:,0],
            "l": arr[:,1],
            "h": arr[:,2],
            "o": arr[:,3],
            "c": arr[:,4],
            "v": arr[:,5],
        })
        df["time"] = pd.to_datetime(df["t"], unit="s", utc=True)
        df.set_index("time", inplace=True)
        df.drop(columns=["t"], inplace=True)
        return df
    except Exception as e:
        print(f"[WARN] coinbase parse {usd_pair} error: {e}")
        return None

# ---------- Finnhub (will 403 on your plan) ----------
def finnhub_stock_candles(symbol: str, resolution: str, bars: int = 300):
    if not FINNHUB_API_KEY: return None
    now = datetime.now(timezone.utc)
    minutes = 1440 if resolution.upper()=="D" else int(resolution)
    span = minutes * bars
    _to = int(now.timestamp()); _from = _to - span*60
    url = "https://finnhub.io/api/v1/stock/candle"
    params = {"symbol": symbol, "resolution": resolution, "from": _from, "to": _to}
    r = HTTP.get(url, params=params, headers={"X-Finnhub-Token": FINNHUB_API_KEY}, timeout=12)
    if r.status_code != 200:
        print(f"[INFO] finnhub stock {symbol} HTTP {r.status_code} | {r.text[:120]}")
        return None
    data = r.json()
    if data.get("s") != "ok": return None
    df = pd.DataFrame({"t": data["t"], "o": data["o"], "h": data["h"], "l": data["l"], "c": data["c"], "v": data["v"]})
    df["time"] = pd.to_datetime(df["t"], unit="s", utc=True)
    df.set_index("time", inplace=True); df.drop(columns=["t"], inplace=True)
    return df

def finnhub_crypto_candles(usd_pair: str, resolution: str, bars: int = 300):
    if not FINNHUB_API_KEY: return None
    sym = f"COINBASE:{usd_pair.upper()}"
    now = datetime.now(timezone.utc)
    minutes = 1440 if resolution.upper()=="D" else int(resolution)
    span = minutes * bars
    _to = int(now.timestamp()); _from = _to - span*60
    url = "https://finnhub.io/api/v1/crypto/candle"
    params = {"symbol": sym, "resolution": resolution, "from": _from, "to": _to}
    r = HTTP.get(url, params=params, headers={"X-Finnhub-Token": FINNHUB_API_KEY}, timeout=12)
    if r.status_code != 200:
        print(f"[INFO] finnhub crypto {usd_pair} HTTP {r.status_code} | {r.text[:120]}")
        return None
    data = r.json()
    if data.get("s") != "ok": return None
    df = pd.DataFrame({"t": data["t"], "o": data["o"], "h": data["h"], "l": data["l"], "c": data["c"], "v": data["v"]})
    df["time"] = pd.to_datetime(df["t"], unit="s", utc=True)
    df.set_index("time", inplace=True); df.drop(columns=["t"], inplace=True)
    return df

# --- unified fetch with fallbacks (prefer free sources first) ---
USE_FINNHUB = os.getenv("USE_FINNHUB","false").strip().lower() in {"1","true","yes","on","y"}

def fetch_stock(sym: str, resolution="5", bars=300):
    return yahoo_candles(sym, resolution, bars)

def fetch_crypto(sym: str, resolution="5", bars=300):
    return coinbase_candles(sym, resolution, bars)

def fetch_candles_any(sym: str, resolution="5", bars=300):
    return fetch_crypto(sym, resolution, bars) if sym.endswith("-USD") else fetch_stock(sym, resolution, bars)

# ---------- Indicators ----------
def ema(s: pd.Series, span: int): return s.ewm(span=span, adjust=False).mean()
def rsi(series: pd.Series, length: int = 14):
    delta = series.diff()
    up   = (delta.clip(lower=0)).rolling(length).mean()
    down = (-delta.clip(upper=0)).rolling(length).mean()
    rs = up/(down.replace(0,np.nan))
    return 100 - (100/(1+rs))
def atr(df: pd.DataFrame, period: int = 14):
    tr1=(df["h"]-df["l"]).abs()
    tr2=(df["h"]-df["c"].shift()).abs()
    tr3=(df["l"]-df["c"].shift()).abs()
    tr=pd.concat([tr1,tr2,tr3],axis=1).max(axis=1)
    return tr.rolling(period).mean()
def build_indicators(df):
    out=df.copy()
    out["ema_s"]=ema(out["c"],EMA_SHORT)
    out["ema_l"]=ema(out["c"],EMA_LONG)
    out["rsi"]=rsi(out["c"],RSI_LENGTH)
    out["vol_avg"]=out["v"].rolling(EMA_LONG).mean()
    out["atr14"]=atr(out,14)
    return out
def breakout_setup(df,lookback=50):
    if df is None or len(df)<lookback+1: return False
    recent=df["c"].iloc[-lookback:]; last=df["c"].iloc[-1]
    return last>=recent.max()

# ---------- Signals ----------
def check_signals(sym, df):
    if df is None or df.empty or len(df)<max(EMA_LONG,RSI_LENGTH)+2: return []
    d=build_indicators(df).dropna()
    if d.empty: return []
    last=d.iloc[-1]; prev=d.iloc[-2]
    sigs=[]; cross_up=prev["ema_s"]<=prev["ema_l"] and last["ema_s"]>last["ema_l"]
    cross_dn=prev["ema_s"]>=prev["ema_l"] and last["ema_s"]<last["ema_l"]
    vol_spike= last["v"] >= VOLUME_SPIKE_MULT * (last["vol_avg"] if not pd.isna(last["vol_avg"]) else 1.0)
    if cross_up and last["rsi"]>=RSI_MIN_BUY and vol_spike:
        sigs.append({"type":"BUY","symbol":sym,"price":float(last["c"]),
                     "rsi":float(last["rsi"]),"ema_s":float(last["ema_s"]),
                     "ema_l":float(last["ema_l"]),"volume":int(last["v"]),
                     "vol_avg":float(last["vol_avg"]) if not pd.isna(last["vol_avg"]) else None,
                     "atr":float(last["atr14"]) if not pd.isna(last["atr14"]) else None})
    if cross_dn and last["rsi"]<=RSI_MAX_SELL and vol_spike:
        sigs.append({"type":"SELL","symbol":sym,"price":float(last["c"]),
                     "rsi":float(last["rsi"]),"ema_s":float(last["ema_s"]),
                     "ema_l":float(last["ema_l"]),"volume":int(last["v"]),
                     "vol_avg":float(last["vol_avg"]) if not pd.isna(last["vol_avg"]) else None,
                     "atr":float(last["atr14"]) if not pd.isna(last["atr14"]) else None})
    return sigs

def plan_trade(sig, df):
    atr14=sig.get("atr"); price=sig["price"]
    if atr14 is None or np.isnan(atr14) or atr14<=0: atr14=max(price*0.01,0.01)
    sl_dist=atr14*SL_ATR_MULT
    if sig["type"]=="BUY": sl=price-sl_dist; tp=price+TP_MULT*sl_dist
    else: sl=price+sl_dist; tp=price-TP_MULT*sl_dist
    risk_cash=max(1.0, ACCOUNT_EQUITY*(RISK_PER_TRADE_PCT/100.0))
    size=max(1, int(risk_cash/sl_dist))
    out=sig.copy(); out.update({"sl":float(sl),"tp":float(tp),"size":int(size)})
    return out

def fmt_signal(plan):
    arrow="🟢 BUY" if plan["type"]=="BUY" else "🔴 SELL"
    line1=f"{arrow} **{plan['symbol']}** x{plan['size']} @ **{plan['price']:.4f}**"
    line2=f"TP **{plan['tp']:.4f}** | SL **{plan['sl']:.4f}**"
    line3=f"EMA {EMA_SHORT}/{EMA_LONG}: {plan['ema_s']:.2f}/{plan['ema_l']:.2f} | RSI {RSI_LENGTH}={plan['rsi']:.1f}"
    if plan.get("vol_avg"): line3+=f" | Vol {plan['volume']:,} (avg {plan['vol_avg']:.0f})"
    return line1+"\n"+line2+"\n"+line3

# ---------- Logging / news / summary ----------
def ensure_log_dir():
    os.makedirs(LOG_DIR, exist_ok=True); return LOG_DIR
def append_symbol_log(symbol, text):
    with open(os.path.join(ensure_log_dir(), f"{symbol}.log"),"a") as f: f.write(text+"\n")

def recent_negative_news(symbol: str)->bool:
    if not NEWS_FILTER or symbol.endswith("-USD") or not FINNHUB_API_KEY: return False
    to_dt=datetime.utcnow(); from_dt=to_dt - timedelta(hours=NEWS_LOOKBACK_HOURS)
    url="https://finnhub.io/api/v1/company-news"
    params={"symbol":symbol,"from":from_dt.date().isoformat(),"to":to_dt.date().isoformat()}
    try:
        r=HTTP.get(url, params=params, headers={"X-Finnhub-Token": FINNHUB_API_KEY}, timeout=12)
        if r.status_code!=200: return False
        items=r.json()[:20]; bad=("fraud","probe","downgrade","misses","recall","lawsuit","cuts","halt","guidance cut","restatement","short seller")
        for it in items:
            h=(it.get("headline") or "").lower()
            if any(w in h for w in bad): return True
    except: pass
    return False

def build_summary_message(day_items):
    if not day_items: return f"**{SUMMARY_TITLE}**\n(no signals)"
    lines=[f"**{SUMMARY_TITLE}**"]; 
    for it in day_items[-50:]: lines.append(f"- {it['ts']} — {it['text']}")
    return "\n".join(lines)

def should_send_summary(now_local, key, st):
    try: hh,mm=[int(x) for x in SUMMARY_TIME.split(":")]
    except: return False
    target=now_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    window=timedelta(minutes=2)
    last=st.get(key)
    if abs(now_local-target)<=window:
        if last!=target.isoformat():
            st[key]=target.isoformat(); return True
    return False

# ---------- Main loop ----------
def run_once():
    st=load_state(STATE_FILE)
    all_syms=TICKERS_STOCK+TICKERS_CRYPTO
    print(f"[INFO] Scanning {len(all_syms)} symbols...")
    for sym in all_syms:
        try:
            df=fetch_candles_any(sym, resolution="5", bars=300)
            if df is None: 
                print(f"[INFO] no data for {sym} (skipping)"); 
                continue
            sigs=check_signals(sym, df)
            if not sigs: continue
            for sig in sigs:
                if not cooldown_ok(st, sym, SIGNAL_COOLDOWN_MIN): continue
                plan=plan_trade(sig, df)
                tags=[]
                if breakout_setup(df): tags.append("🚀 Breakout detected")
                if recent_negative_news(sym): tags.append("⚠️ News risk detected")
                text=("\n".join(tags)+("\n" if tags else ""))+fmt_signal(plan)
                post_discord(text)
                append_symbol_log(sym, f"{datetime.now().isoformat()} | {text}")
                st["day_items"].append({"ts": datetime.now().isoformat(timespec="seconds"), "text": text})
                mark_signal(st, sym)
        except Exception as e:
            print(f"[WARN] {sym} processing error: {e}")
    if DAILY_SUMMARY and should_send_summary(datetime.now(), "last_summary_sent", st):
        msg=build_summary_message(st.get("day_items",[]))
        if SEND_EMPTY_SUMMARY or st.get("day_items"):
            post_discord(msg); st["day_items"]=[]
    save_state(STATE_FILE, st)

if __name__=="__main__":
    ap=argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--ping-discord", action="store_true")
    ap.add_argument("--test-signal", action="store_true")
    ap.add_argument("--close-trade", nargs=3, metavar=("SYMBOL","SIDE","EXIT_PRICE"))
    ap.add_argument("--perf", action="store_true")
    a=ap.parse_args()
    if a.ping_discord: ping_discord(); raise SystemExit(0)
    if a.test_signal:
        demo={"type":"BUY","symbol":"NVDA","price":123.45,"rsi":55.0,"ema_s":120.0,"ema_l":118.0,"volume":1_000_000,"vol_avg":700_000,"atr":1.2}
        post_discord(fmt_signal(plan_trade(demo, pd.DataFrame({"h":[1,2],"l":[1,2],"c":[120,123],"v":[1,1]})))); raise SystemExit(0)
    if a.close_trade:
        sym,side,px=a.close_trade[0].upper(),a.close_trade[1].upper(),float(a.close_trade[2])
        p=load_perf(); p["trades"].append({"ts":datetime.now().isoformat(),"symbol":sym,"side":side,"exit":px}); save_perf(p)
        print(f"[INFO] Recorded close: {sym} {side} {px}"); raise SystemExit(0)
    if a.perf:
        p=load_perf(); print(f"Trades recorded: {len(p.get('trades',[]))}"); raise SystemExit(0)
    if a.once: run_once(); raise SystemExit(0)
    while True:
        run_once(); time.sleep(POLL_SECONDS)

# ===== OVERRIDE: force free sources only (no Finnhub) =====
def fetch_stock(sym: str, resolution="5", bars=300):
    # Yahoo only
    return yahoo_candles(sym, resolution, bars)

def fetch_crypto(sym: str, resolution="5", bars=300):
    # Coinbase only
    return coinbase_candles(sym, resolution, bars)

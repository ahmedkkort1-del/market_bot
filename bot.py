# -*- coding: utf-8 -*-
"""
Market analysis Telegram bot (info only, not financial advice).
Python 3.9+, standard library only. Free public data sources, no API keys:
  - Crypto: Binance public market data (data-api.binance.vision), fallback CoinGecko
  - Gold/Silver: Yahoo Finance chart endpoint (GC=F, SI=F), fallback gold-api.com
  - Fear & Greed: alternative.me
  - News: public RSS feeds (CoinDesk, Cointelegraph, BBC Business)

Settings come from environment variables (never write the token in this file):
  BOT_TOKEN        required, from BotFather
  OWNER_CHAT_ID    your Telegram chat id (send /id to the bot to see it). Reports,
                   alerts and commands are limited to this chat once it is set.
  REPORT_HOUR      hour of the daily report, Cairo time (default 9)
  ALERT_CRYPTO_PCT move in 1 hour that triggers a crypto alert (default 3)
  ALERT_METAL_PCT  move in 1 hour that triggers a gold/silver alert (default 1)
  PORT             set automatically by the host
"""
import json, os, re, sys, time, threading, traceback
import urllib.request, urllib.parse, urllib.error
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER = os.environ.get("OWNER_CHAT_ID", "").strip()
REPORT_HOUR = int(os.environ.get("REPORT_HOUR", "9"))
ALERT_CRYPTO = float(os.environ.get("ALERT_CRYPTO_PCT", "3"))
ALERT_METAL = float(os.environ.get("ALERT_METAL_PCT", "1"))
TG_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org")
BINANCE = os.environ.get("BINANCE_BASE", "https://data-api.binance.vision")
YAHOO = os.environ.get("YAHOO_BASE", "https://query1.finance.yahoo.com")
UA = {"User-Agent": "Mozilla/5.0 (compatible; MarketInfoBot/1.0)"}

try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:
    CAIRO = timezone(timedelta(hours=2))  # fallback, may be 1h off during summer time

COINS = {  # short name -> (Binance symbol, CoinGecko id, Arabic/English label)
    "btc": ("BTCUSDT", "bitcoin", "Bitcoin BTC"),
    "eth": ("ETHUSDT", "ethereum", "Ethereum ETH"),
    "bnb": ("BNBUSDT", "binancecoin", "BNB"),
    "sol": ("SOLUSDT", "solana", "Solana SOL"),
    "xrp": ("XRPUSDT", "ripple", "XRP"),
    "ada": ("ADAUSDT", "cardano", "Cardano ADA"),
    "doge": ("DOGEUSDT", "dogecoin", "Dogecoin DOGE"),
    "ton": ("TONUSDT", "the-open-network", "Toncoin TON"),
}
METALS = {"gold": ("GC=F", "XAU", "الذهب Gold"), "silver": ("SI=F", "XAG", "الفضة Silver")}
REPORT_COINS = ["btc", "eth", "sol", "bnb", "xrp"]
NEWS_FEEDS = [
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("BBC Business", "https://feeds.bbci.co.uk/news/business/rss.xml"),
]
DISCLAIMER = "⚠️ معلومات وتحليل فني فقط، مش نصيحة شراء أو بيع. القرار والمسؤولية عليك."


# ---------------------------------------------------------------- http utils
def http_get(url, timeout=15, tries=2):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = e
            time.sleep(1 + i)
    raise last


def get_json(url, **kw):
    return json.loads(http_get(url, **kw).decode("utf-8"))


_cache = {}
def cached(key, ttl, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (now, val)
    return val


# ---------------------------------------------------------------- indicators
def ema(values, n):
    if len(values) < n:
        return None
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    for v in values[n:]:
        e = v * k + e * (1 - k)
    return e


def rsi(values, n=14):
    if len(values) < n + 1:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = values[i] - values[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(values)):
        d = values[i] - values[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def pct(a, b):
    return None if not b else (a - b) / b * 100


def fmt_price(p):
    if p is None:
        return "?"
    if p >= 1000:
        return f"{p:,.0f}"
    if p >= 1:
        return f"{p:,.2f}"
    return f"{p:.4f}"


def fmt_pct(x):
    return "?" if x is None else f"{x:+.1f}%"


def analyze(closes, highs, lows, price):
    """Turn daily candles into a plain-language technical read."""
    out = {"price": price}
    out["rsi"] = rsi(closes)
    out["ema20"], out["ema50"], out["ema200"] = ema(closes, 20), ema(closes, 50), ema(closes, 200)
    out["chg7"] = pct(price, closes[-8]) if len(closes) >= 8 else None
    out["chg30"] = pct(price, closes[-31]) if len(closes) >= 31 else None
    out["sup"] = min(lows[-20:]) if len(lows) >= 5 else None
    out["res"] = max(highs[-20:]) if len(highs) >= 5 else None
    pts = 0
    if out["ema50"]:
        pts += 1 if price > out["ema50"] else -1
    if out["ema200"]:
        pts += 1 if price > out["ema200"] else -1
    if out["ema20"] and out["ema50"]:
        pts += 1 if out["ema20"] > out["ema50"] else -1
    if pts >= 2:
        out["trend"] = "صاعد 📈"
    elif pts <= -2:
        out["trend"] = "هابط 📉"
    else:
        out["trend"] = "عرضي/مختلط ↔️"
    r = out["rsi"]
    if r is None:
        out["rsi_note"] = ""
    elif r >= 70:
        out["rsi_note"] = "تشبع شراء (ممكن يهدّى)"
    elif r <= 30:
        out["rsi_note"] = "تشبع بيع (ممكن يرتد)"
    else:
        out["rsi_note"] = "محايد"
    return out


def line_for(label, a, chg24=None):
    p = a["price"]
    s = f"{label}: {fmt_price(p)}$"
    if chg24 is not None:
        s += f" ({fmt_pct(chg24)} 24س)"
    s += f"\n  الاتجاه: {a['trend']} | أسبوع {fmt_pct(a['chg7'])} | شهر {fmt_pct(a['chg30'])}"
    if a["rsi"] is not None:
        s += f"\n  RSI: {a['rsi']:.0f} ({a['rsi_note']})"
    if a["sup"] and a["res"]:
        s += f"\n  دعم 20 يوم: {fmt_price(a['sup'])} | مقاومة: {fmt_price(a['res'])}"
    return s


# ---------------------------------------------------------------- data: crypto
def crypto_snapshot(key):
    sym, cg, label = COINS[key]
    def fetch():
        try:
            k = get_json(f"{BINANCE}/api/v3/klines?symbol={sym}&interval=1d&limit=250")
            t = get_json(f"{BINANCE}/api/v3/ticker/24hr?symbol={sym}")
            closes = [float(c[4]) for c in k]
            highs = [float(c[2]) for c in k]
            lows = [float(c[3]) for c in k]
            price = float(t["lastPrice"])
            return label, analyze(closes, highs, lows, price), float(t["priceChangePercent"])
        except Exception:
            d = get_json("https://api.coingecko.com/api/v3/simple/price?ids=%s&vs_currencies=usd&include_24hr_change=true" % cg)
            price = d[cg]["usd"]
            a = {"price": price, "rsi": None, "chg7": None, "chg30": None, "sup": None,
                 "res": None, "trend": "غير متاح (مصدر احتياطي)", "rsi_note": ""}
            return label, a, d[cg].get("usd_24h_change")
    return cached("c_" + key, 120, fetch)


def crypto_price_only(key):
    sym, cg, _ = COINS[key]
    try:
        return float(get_json(f"{BINANCE}/api/v3/ticker/price?symbol={sym}")["price"])
    except Exception:
        return float(get_json("https://api.coingecko.com/api/v3/simple/price?ids=%s&vs_currencies=usd" % cg)[cg]["usd"])


# ---------------------------------------------------------------- data: metals
def metal_snapshot(key):
    ysym, gsym, label = METALS[key]
    def fetch():
        try:
            d = get_json(f"{YAHOO}/v8/finance/chart/{urllib.parse.quote(ysym)}?range=1y&interval=1d")
            res = d["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            rows = [(c, h, l) for c, h, l in zip(q["close"], q["high"], q["low"]) if c is not None]
            closes = [r[0] for r in rows]; highs = [r[1] for r in rows]; lows = [r[2] for r in rows]
            price = res["meta"].get("regularMarketPrice") or closes[-1]
            chg24 = pct(price, closes[-2]) if len(closes) >= 2 else None
            return label, analyze(closes, highs, lows, price), chg24
        except Exception:
            d = get_json(f"https://api.gold-api.com/price/{gsym}")
            a = {"price": d["price"], "rsi": None, "chg7": None, "chg30": None, "sup": None,
                 "res": None, "trend": "غير متاح (مصدر احتياطي)", "rsi_note": ""}
            return label, a, None
    return cached("m_" + key, 120, fetch)


def metal_price_only(key):
    ysym, gsym, _ = METALS[key]
    try:
        return float(get_json(f"https://api.gold-api.com/price/{gsym}")["price"])
    except Exception:
        return float(metal_snapshot(key)[1]["price"])


# ---------------------------------------------------------------- data: sentiment / news
def fear_greed():
    def fetch():
        d = get_json("https://api.alternative.me/fng/")["data"][0]
        return int(d["value"]), d["value_classification"]
    return cached("fng", 600, fetch)


def fng_text():
    try:
        v, c = fear_greed()
        ar = {"Extreme Fear": "خوف شديد", "Fear": "خوف", "Neutral": "محايد",
              "Greed": "طمع", "Extreme Greed": "طمع شديد"}.get(c, c)
        return f"مؤشر الخوف والطمع (كريبتو): {v}/100 - {ar}"
    except Exception:
        return "مؤشر الخوف والطمع: غير متاح دلوقتي"


def clean(t):
    t = re.sub(r"<[^>]+>", "", t or "")
    return re.sub(r"\s+", " ", t).strip()


def fetch_news(limit_per_feed=5):
    def fetch():
        items = []
        for name, url in NEWS_FEEDS:
            try:
                root = ET.fromstring(http_get(url))
                for it in root.iter("item"):
                    title = clean(it.findtext("title"))
                    if title:
                        items.append((name, title, clean(it.findtext("link"))))
                    if sum(1 for x in items if x[0] == name) >= limit_per_feed:
                        break
            except Exception:
                continue
        return items
    return cached("news", 600, fetch)


def news_text(keywords=None, n=6):
    items = fetch_news()
    if keywords:
        kw = [k.lower() for k in keywords]
        items = [i for i in items if any(k in i[1].lower() for k in kw)]
    if not items:
        return "مفيش أخبار متاحة دلوقتي."
    # interleave sources so one feed does not dominate
    by = {}
    for it in items:
        by.setdefault(it[0], []).append(it)
    mixed = []
    while any(by.values()) and len(mixed) < n:
        for k in list(by):
            if by[k] and len(mixed) < n:
                mixed.append(by[k].pop(0))
    return "\n".join(f"• [{s}] {t}\n  {l}" for s, t, l in mixed) + "\n(العناوين بالإنجليزي من المصدر)"


# ---------------------------------------------------------------- messages
def report_text():
    parts = [f"📊 تقرير السوق - {datetime.now(CAIRO).strftime('%Y-%m-%d %H:%M')} (القاهرة)", ""]
    parts.append("🪙 العملات الرقمية")
    for k in REPORT_COINS:
        try:
            label, a, c24 = crypto_snapshot(k)
            parts.append(line_for(label, a, c24))
        except Exception as e:
            parts.append(f"{COINS[k][2]}: البيانات مش متاحة دلوقتي")
    parts += ["", fng_text(), "", "🥇 المعادن"]
    for k in METALS:
        try:
            label, a, c24 = metal_snapshot(k)
            parts.append(line_for(label, a, c24))
        except Exception:
            parts.append(f"{METALS[k][2]}: البيانات مش متاحة دلوقتي")
    parts += ["", "📰 أهم الأخبار", news_text(n=5), "", DISCLAIMER]
    return "\n".join(parts)


def coin_text(key):
    label, a, c24 = crypto_snapshot(key)
    return line_for(label, a, c24) + "\n\n" + fng_text() + "\n\n" + DISCLAIMER


def metal_text(key):
    label, a, c24 = metal_snapshot(key)
    kw = ["gold", "ذهب"] if key == "gold" else ["silver"]
    kw += ["fed ", "inflation", "interest rate", "bullion"]
    return line_for(label, a, c24) + "\n\n📰 أخبار مرتبطة\n" + news_text(kw, n=4) + "\n\n" + DISCLAIMER


HELP = """أهلا! أنا بوت معلومات وتحليل السوق 🤖
/report تقرير شامل (كريبتو + ذهب + فضة + أخبار)
/btc /eth /sol /bnb /xrp /ada /doge /ton تحليل عملة
/coin اسم_العملة مثال: /coin sol
/gold تحليل الذهب
/silver تحليل الفضة
/news أهم الأخبار (/news bitcoin للفلترة)
/alerts إعدادات التنبيهات
/id يعرض رقم الشات بتاعك

بيوصلك تقرير يومي الساعة {h}:00 (القاهرة) وتنبيه لو في حركة كبيرة.
""" + DISCLAIMER


def handle_command(text):
    parts = text.strip().split()
    cmd = parts[0].split("@")[0].lower().lstrip("/")
    arg = parts[1].lower() if len(parts) > 1 else ""
    if cmd in ("start", "help"):
        return HELP.format(h=REPORT_HOUR)
    if cmd in ("report", "market"):
        return report_text()
    if cmd in COINS:
        return coin_text(cmd)
    if cmd == "coin":
        if arg in COINS:
            return coin_text(arg)
        return "العملات المتاحة: " + ", ".join(COINS)
    if cmd in METALS:
        return metal_text(cmd)
    if cmd == "news":
        return news_text([arg] if arg else None, n=8)
    if cmd == "alerts":
        return (f"تنبيه لو العملة اتحركت {ALERT_CRYPTO}% أو أكتر في ساعة، "
                f"والذهب/الفضة {ALERT_METAL}% أو أكتر في ساعة.\n"
                "بتتغير من متغيرات ALERT_CRYPTO_PCT و ALERT_METAL_PCT في إعدادات الاستضافة.")
    return "الأمر ده مش موجود. اكتب /help"


# ---------------------------------------------------------------- telegram
def tg(method, params=None, timeout=40):
    url = f"{TG_BASE}/bot{TOKEN}/{method}"
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(url, data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def send(chat_id, text):
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3900:
            chunks.append(cur); cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for c in chunks:
        if c.strip():
            try:
                tg("sendMessage", {"chat_id": chat_id, "text": c, "disable_web_page_preview": "true"})
            except Exception as e:
                print("send failed:", type(e).__name__, file=sys.stderr)


def process_update(u):
    m = u.get("message") or {}
    text = (m.get("text") or "").strip()
    chat_id = str((m.get("chat") or {}).get("id", ""))
    if not text.startswith("/") or not chat_id:
        return
    cmd = text.split()[0].split("@")[0].lower()
    if cmd == "/id":
        send(chat_id, f"رقم الشات بتاعك: {chat_id}\nحطه في متغير OWNER_CHAT_ID في إعدادات الاستضافة.")
        return
    if not OWNER:
        send(chat_id, f"البوت لسه مش مربوط بيك. رقم الشات بتاعك: {chat_id}\n"
                      "حطه في متغير OWNER_CHAT_ID في إعدادات الاستضافة وبعدين جرب تاني.")
        return
    if chat_id != OWNER:
        return  # ignore strangers
    try:
        send(chat_id, handle_command(text))
    except Exception:
        traceback.print_exc()
        send(chat_id, "حصل خطأ مؤقت وأنا بجيب البيانات. جرب كمان شوية.")


def poll_loop():
    offset = None
    while True:
        try:
            p = {"timeout": 30}
            if offset is not None:
                p["offset"] = offset
            for u in tg("getUpdates", p, timeout=45).get("result", []):
                offset = u["update_id"] + 1
                threading.Thread(target=process_update, args=(u,), daemon=True).start()
        except Exception as e:
            print("poll error:", type(e).__name__, file=sys.stderr)
            time.sleep(5)


# ---------------------------------------------------------------- alerts + daily report
hist = {}      # asset -> deque[(ts, price)]
last_alert = {}  # (asset, direction) -> ts
COOLDOWN = 3 * 3600


def check_alerts(now=None):
    """Compare current prices with ~60 min ago. Returns list of alert texts."""
    now = now or time.time()
    alerts = []
    assets = [(k, "c", ALERT_CRYPTO) for k in ("btc", "eth", "sol", "bnb", "xrp")] + \
             [(k, "m", ALERT_METAL) for k in METALS]
    for k, kind, thr in assets:
        try:
            p = crypto_price_only(k) if kind == "c" else metal_price_only(k)
        except Exception:
            continue
        dq = hist.setdefault(k, deque())
        dq.append((now, p))
        while dq and now - dq[0][0] > 2 * 3600:
            dq.popleft()
        base = None
        for ts, pr in dq:
            if now - ts <= 3600 + 300:
                base = (ts, pr); break
        if not base or now - base[0] < 1800:
            continue  # need at least ~30 min of history
        ch = pct(p, base[1])
        if ch is not None and abs(ch) >= thr:
            d = "up" if ch > 0 else "down"
            if now - last_alert.get((k, d), 0) > COOLDOWN:
                last_alert[(k, d)] = now
                name = COINS[k][2] if kind == "c" else METALS[k][2]
                arrow = "🚀" if ch > 0 else "🔻"
                alerts.append(f"{arrow} تنبيه حركة كبيرة: {name} {fmt_pct(ch)} في حوالي ساعة (السعر {fmt_price(p)}$)")
    return alerts


def scheduler_loop():
    last_report_day = None
    while True:
        try:
            if OWNER:
                for a in check_alerts():
                    send(OWNER, a + "\n" + "معلومة مش توصية. اكتب /report للتفاصيل.")
                now = datetime.now(CAIRO)
                if now.hour == REPORT_HOUR and last_report_day != now.date():
                    last_report_day = now.date()
                    send(OWNER, report_text())
        except Exception:
            traceback.print_exc()
        time.sleep(300)


# ---------------------------------------------------------------- tiny web server (host keep-alive)
class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "text/plain"); self.end_headers()
        self.wfile.write(b"ok")
    def do_HEAD(self):
        self.send_response(200); self.end_headers()
    def log_message(self, *a):
        pass


def main():
    if not TOKEN:
        print("BOT_TOKEN is not set. Add it in your hosting environment settings.", file=sys.stderr)
        sys.exit(1)
    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    port = int(os.environ.get("PORT", "10000"))
    print("bot started, owner set:", bool(OWNER), flush=True)
    HTTPServer(("0.0.0.0", port), Health).serve_forever()


if __name__ == "__main__":
    main()

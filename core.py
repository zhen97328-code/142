"""core.py — 台股分析核心（不依賴任何 UI），由 app.py 與 notify_job.py 共用"""
import json
import logging
import os
import tempfile
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from datetime import time as dtime
from urllib.parse import quote
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

logger = logging.getLogger("stockapp")

TZ = ZoneInfo("Asia/Taipei")
DATA_DIR = os.environ.get("STOCK_APP_DIR", "data")
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
MIN_AVG_VOLUME = 500_000  # 近 20 日均量（股）低於此值視為流動性不足，不列入掃描

POOL_OPTIONS = ["我的最愛", "成交值前N名", "最愛 + 成交值前N名"]
DEFAULT_SETTINGS = {
    "tg_chat": "",
    "interval": 30,
    "pool": "最愛 + 成交值前N名",
    "top_n": 50,
    "min_score": 4,
    "multiplier": 2.0,
}

# 常見股票備援對照表（API 無法連線時使用）
FALLBACK_NAME_TO_CODE = {
    "台積電": "2330", "聯發科": "2454", "鴻海": "2317", "國巨": "2327",
    "廣達": "2382", "台達電": "2308", "聯電": "2303", "中華電": "2412",
    "富邦金": "2881", "國泰金": "2882", "玉山金": "2884", "中信金": "2891",
    "長榮": "2603", "陽明": "2609", "萬海": "2615",
    "元大台灣50": "0050", "元大高股息": "0056",
}


# ============================================================
# 設定、密鑰、狀態儲存
# ============================================================
def get_secret(name: str, default: str = "") -> str:
    """依序讀取：環境變數 -> Streamlit secrets（.streamlit/secrets.toml 或雲端 Secrets）"""
    value = os.environ.get(name)
    if value:
        return value
    try:
        import streamlit as st

        value = st.secrets.get(name)
        if value:
            return str(value)
    except Exception:
        pass
    return default


_LOCK = threading.Lock()


def _state_file() -> str:
    return os.path.join(DATA_DIR, "app_state.json")


def load_state() -> dict:
    state = {
        "watchlist": [],  # [{"code": "2330", "name": "台積電"}]
        "settings": dict(DEFAULT_SETTINGS),
        "pushed": {"date": "", "codes": []},  # 當日已推播過的代號
        "closing_done": "",  # 已完成盤後總結的日期
        "last_run": {},  # 最近一次自動推播的結果
    }
    try:
        with open(_state_file(), "r", encoding="utf-8") as f:
            saved = json.load(f)
        state["watchlist"] = saved.get("watchlist", [])
        state["settings"].update(saved.get("settings", {}))
        for key in ("pushed", "closing_done", "last_run"):
            if key in saved:
                state[key] = saved[key]
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("讀取狀態檔失敗：%s", e)
    return state


def save_state(state: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with _LOCK:
        fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _state_file())  # 原子寫入，網頁與排程同時存取較安全


def update_state(fn) -> dict:
    state = load_state()
    fn(state)
    save_state(state)
    return state


def norm_code(code: str) -> str:
    c = code.strip().upper()
    for suffix in (".TWO", ".TW"):
        if c.endswith(suffix):
            return c[: -len(suffix)]
    return c


def add_favorite(code: str, name: str | None = None) -> bool:
    code = norm_code(code)
    state = load_state()
    if any(w["code"] == code for w in state["watchlist"]):
        return False
    state["watchlist"].append({"code": code, "name": name or code})
    save_state(state)
    return True


def remove_favorites(codes) -> None:
    codes = set(codes)
    update_state(
        lambda s: s.update(
            watchlist=[w for w in s["watchlist"] if w["code"] not in codes]
        )
    )


def save_settings(settings: dict) -> None:
    update_state(lambda s: s["settings"].update(settings))


def build_cfg() -> dict:
    """合併已儲存設定與密鑰（Token 只從環境變數 / secrets 讀取，不寫入檔案）"""
    s = load_state()["settings"]
    return {
        **s,
        "tg_token": get_secret("TELEGRAM_TOKEN"),
        "tg_chat": s.get("tg_chat") or get_secret("TELEGRAM_CHAT_ID"),
        "discord": get_secret("DISCORD_WEBHOOK"),
    }


# ============================================================
# 股票名稱 / 代號
# ============================================================
_STOCK_MAP_CACHE: dict[str, tuple[str, str]] | None = None


def get_tw_stock_directory() -> dict[str, tuple[str, str]]:
    """取得上市/上櫃「代號 -> (代號, 名稱)」對照表，當日快取"""
    global _STOCK_MAP_CACHE
    if _STOCK_MAP_CACHE is not None:
        return _STOCK_MAP_CACHE

    today_str = datetime.now(TZ).strftime("%Y-%m-%d")
    cache_file = os.path.join(DATA_DIR, "tw_stock_map_cache.json")

    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            cached = json.load(f)
        if cached.get("date") == today_str and cached.get("mapping"):
            _STOCK_MAP_CACHE = {k: tuple(v) for k, v in cached["mapping"].items()}
            return _STOCK_MAP_CACHE
    except Exception:
        pass

    mapping: dict[str, tuple[str, str]] = {}
    try:
        resp = requests.get(
            "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
            headers=HEADERS, timeout=6,
        )
        resp.raise_for_status()
        for row in resp.json():
            code = str(row.get("Code", "")).strip()
            name = str(row.get("Name", "")).strip()
            if code and name:
                mapping[code] = (code, name)
    except Exception:
        pass

    try:
        resp = requests.get(
            "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes",
            headers=HEADERS, timeout=6,
        )
        resp.raise_for_status()
        for row in resp.json():
            code = str(row.get("SecuritiesCompanyCode") or row.get("Code") or "").strip()
            name = str(row.get("CompanyName") or row.get("Name") or "").strip()
            if code and name:
                mapping.setdefault(code, (code, name))
    except Exception:
        pass

    for name, code in FALLBACK_NAME_TO_CODE.items():
        mapping.setdefault(code, (code, name))

    if mapping:
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(
                    {"date": today_str, "mapping": {k: list(v) for k, v in mapping.items()}},
                    f, ensure_ascii=False,
                )
        except Exception:
            pass

    _STOCK_MAP_CACHE = mapping
    return mapping


def resolve_stock_query(user_query: str):
    """名稱或代號 -> (code, name, suggestions)"""
    q = user_query.strip()
    if not q:
        return None, None, []

    base_code = norm_code(q)
    stock_map = get_tw_stock_directory()

    if base_code in stock_map:
        code, name = stock_map[base_code]
        return code, name, []

    # 純 ASCII 的英數字且含數字 -> 視為代號（中文名稱如「元大台灣50」不會被誤判）
    if base_code.isascii() and base_code.isalnum() and any(ch.isdigit() for ch in base_code):
        return q.upper(), None, []

    for code, name in stock_map.values():
        if name == q:
            return code, name, []

    matches = [(c, n) for c, n in stock_map.values() if q in n]
    if len(matches) == 1:
        return matches[0][0], matches[0][1], []
    if len(matches) > 1:
        matches.sort(key=lambda x: (0 if x[1].startswith(q) else 1, len(x[1])))
        return None, None, matches[:10]
    return None, None, []


# ============================================================
# 股價、技術分析、新聞
# ============================================================
def fetch_tw_stock_df(stock_code: str, start_date: str):
    """抓取上市 (.TW) 或上櫃 (.TWO) 歷史股價"""
    clean = stock_code.strip().upper()
    end_date = (datetime.now(TZ) + timedelta(days=1)).strftime("%Y-%m-%d")
    candidates = (
        [clean] if clean.endswith((".TW", ".TWO")) else [f"{clean}.TW", f"{clean}.TWO"]
    )
    for symbol in candidates:
        try:
            df = yf.Ticker(symbol).history(start=start_date, end=end_date)
        except Exception as e:
            logger.warning("%s 取得失敗：%s", symbol, e)
            continue
        if not df.empty:
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            return df, symbol
    return pd.DataFrame(), None


def compute_technical_analysis(df: pd.DataFrame, vol_multiplier: float = 2.0, recent_days: int = 30) -> dict:
    data = df.copy()
    data["MA5"] = data["Close"].rolling(window=5).mean()
    data["MA20"] = data["Close"].rolling(window=20).mean()
    data["Vol_MA20"] = data["Volume"].rolling(window=20).mean()
    data["Large_Buy"] = (data["Volume"] > data["Vol_MA20"] * vol_multiplier) & (
        data["Close"] > data["Open"]
    )

    cutoff = pd.Timestamp(datetime.now(TZ).replace(tzinfo=None) - timedelta(days=recent_days))
    if data.index.tz is not None:
        cutoff = cutoff.tz_localize(data.index.tz)
    recent_large_buy = data[data["Large_Buy"] & (data.index >= cutoff)]

    latest = data.iloc[-1]
    close = float(latest["Close"])
    opn = float(latest["Open"])
    ma5 = float(latest["MA5"]) if pd.notna(latest["MA5"]) else close
    ma20 = float(latest["MA20"]) if pd.notna(latest["MA20"]) else close
    vol = float(latest["Volume"])
    vol_ma20 = (
        float(latest["Vol_MA20"])
        if pd.notna(latest["Vol_MA20"]) and latest["Vol_MA20"] > 0
        else 0.0
    )
    vol_ratio = vol / vol_ma20 if vol_ma20 > 0 else 0.0
    is_large_buy = bool(vol_ma20 > 0 and vol > vol_ma20 * vol_multiplier and close > opn)

    if len(data) >= 11:
        prev_10_high = float(data["High"].iloc[-11:-1].max())
        prev_10_low = float(data["Low"].iloc[-11:-1].min())
    else:
        prev_10_high = float(data["High"].max())
        prev_10_low = float(data["Low"].min())

    advice = []
    if close > ma20 and ma5 > ma20:
        advice.append("🚀 技術面偏多：股價處於 20 日均線上方且短期均線向上，多方力道較強。")
    elif close < ma20:
        advice.append("⚠️ 技術面偏弱：股價跌破 20 日均線，短線需注意回檔風險或尋求底部支撐。")
    else:
        advice.append("⚖️ 技術面盤整：目前多空膠著，建議觀望或等待明確突破訊號。")
    if is_large_buy:
        advice.append("🔥 盤勢亮點：今日成交量大增且帶紅K，主力資金積極進駐！")

    return {
        "df": data,
        "recent_large_buy": recent_large_buy,
        "latest_date": data.index[-1].strftime("%Y-%m-%d"),
        "latest_close": close,
        "latest_vol": vol,
        "latest_vol_ma20": vol_ma20,
        "today_vol_ratio": vol_ratio,
        "is_today_large_buy": is_large_buy,
        "short_trend": "偏多" if close > ma5 else "偏空",
        "mid_trend": "多頭排列" if ma5 > ma20 else "空頭排列/盤整",
        "prev_10_high": round(prev_10_high, 2),
        "prev_10_low": round(prev_10_low, 2),
        "support_price": round(ma20, 2),
        "pullback_price": round(max(prev_10_low, ma20 * 0.98), 2),
        "breakout_price": round(max(prev_10_high * 1.005, close * 1.005), 2),
        "stop_support": round(ma20 * 0.97, 2),
        "stop_pullback": round(min(prev_10_low, ma20) * 0.98, 2),
        "stop_breakout": round(max(prev_10_high * 0.98, close * 0.96), 2),
        "advice": advice,
    }


def clean_rss_title(raw: str) -> str:
    if not raw:
        return "無標題"
    return raw.rsplit(" - ", 1)[0].strip() if " - " in raw else raw.strip()


def fetch_and_summarize_news(stock_code: str, stock_name: str | None = None, limit: int = 8) -> dict:
    base_name = stock_name if stock_name else stock_code

    # 鎖定核心營運與外資動態的搜尋關鍵字（利用 Google News OR 語法）
    focus_terms = "合作 OR 設廠 OR 擴廠 OR 訂單 OR 大單 OR 供應鏈 OR 外資 OR 外商 OR 結盟 OR 簽約"
    # 排除常見的無營養盤中速報或純數據播報
    exclude_terms = "-盤中速報 -焦點股 -漲停 -跌停 -三大法人買賣超"

    raw_query = f'"{base_name}" ({focus_terms}) {exclude_terms}'
    rss_url = (
        f"https://news.google.com/rss/search?q={quote(raw_query)}"
        "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    )

    # 主題分類關鍵字
    topic_rules = {
        "🤝 合作/結盟": ["合作", "結盟", "攜手", "簽約", "合資", "打入", "供應鏈", "夥伴"],
        "🏭 設廠/擴產": ["設廠", "擴廠", "建廠", "擴產", "新廠", "產能", "基地", "投產"],
        "📦 訂單/大單": ["訂單", "大單", "奪單", "拿下", "出貨", "長約", "採購", "挹注"],
        "🌐 外資/外商": ["外資", "外商", "國際大廠", "美系", "歐系", "日系", "輝達", "蘋果", "微軟", "谷歌", "亞馬遜", "目標價"],
    }

    positive = ["獲利", "營收創高", "買超", "利多", "看好", "突破", "擴產", "大單", "奪單", "合作", "設廠", "簽約", "打入", "調升"]
    negative = ["衰退", "利空", "賣超", "下修", "警告", "壓力", "虧損", "走弱", "砍單", "延後", "停工"]
    noise_words = ["盤中速報", "焦點股", "早盤", "午盤", "尾盤", "權證", "台指期"]

    candidates, pos, neg, error = [], 0, 0, None
    try:
        resp = requests.get(rss_url, headers=HEADERS, timeout=6)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)

        # 多抓一些（例如 30 則）來做精準過濾與排序
        for item in root.findall(".//item")[:30]:
            t = item.find("title")
            l = item.find("link")
            p = item.find("pubDate")
            title = clean_rss_title(t.text if t is not None else "")
            link = l.text.strip() if l is not None and l.text else "#"
            date = p.text[:16].strip() if p is not None and p.text else "近期"

            # 過濾掉沒有提到該公司名稱/代號，或屬於盤中雜訊的新聞
            if stock_name and stock_name not in title and stock_code not in title:
                continue
            if any(nw in title for nw in noise_words):
                continue

            # 計算主題命中權重與標籤
            tags = []
            weight = 0
            for tag_label, keywords in topic_rules.items():
                if any(k in title for k in keywords):
                    tags.append(tag_label)
                    weight += 2

            # 只保留至少命中一項重點主題的新聞
            if not tags:
                continue

            tag_prefix = " ".join(tags)
            candidates.append({
                "title": f"【{tag_prefix}】{title}",
                "raw_title": title,
                "link": link,
                "date": date,
                "weight": weight,
            })

        # 依照主題豐富度（權重）排序，取前 limit 則
        candidates.sort(key=lambda x: x["weight"], reverse=True)
        items = candidates[:limit]

        # 針對篩選後的精華新聞計算多空風向
        for it in items:
            rt = it["raw_title"]
            pos += any(k in rt for k in positive)
            neg += any(k in rt for k in negative)

    except Exception as e:
        error = str(e)
        items = []

    if pos > neg:
        sentiment = "🟢 偏向多方 / 實質利多居多"
    elif pos < neg:
        sentiment = "🔴 偏向空方 / 需留意營運風險"
    else:
        sentiment = "⚖️ 多空交雜 / 訊息中性"

    return {
        "items": items,
        "pos_count": pos,
        "neg_count": neg,
        "sentiment": sentiment,
        "error": error,
    }


# ============================================================
# 潛力股評分與掃描
# ============================================================
def get_top_turnover(n: int) -> list[tuple[str, str]]:
    """上市個股成交值前 N 名（排除 ETF）；失敗時改用內建熱門股"""
    try:
        resp = requests.get(
            "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
            headers=HEADERS, timeout=8,
        )
        resp.raise_for_status()
        rows = []
        for r in resp.json():
            code = str(r.get("Code", "")).strip()
            name = str(r.get("Name", "")).strip()
            if not (len(code) == 4 and code.isdigit()) or code.startswith("00"):
                continue
            try:
                value = float(str(r.get("TradeValue", "0")).replace(",", ""))
            except ValueError:
                value = 0.0
            rows.append((value, code, name))
        rows.sort(reverse=True)
        return [(c, nm) for _, c, nm in rows[:n]]
    except Exception as e:
        logger.warning("取得成交值排行失敗，改用內建熱門股：%s", e)
        return [(c, nm) for nm, c in FALLBACK_NAME_TO_CODE.items() if not c.startswith("00")]


def get_candidate_pool(mode: str, top_n: int) -> list[tuple[str, str]]:
    fav = [(w["code"], w["name"]) for w in load_state()["watchlist"]]
    if mode == "我的最愛":
        return fav
    top = get_top_turnover(top_n)
    if mode == "成交值前N名":
        return top
    merged = dict(fav)
    for c, nm in top:
        merged.setdefault(c, nm)
    return list(merged.items())


def score_stock(code: str, name: str, multiplier: float):
    """技術面打分；資料不足或流動性太低回傳 None"""
    start = (datetime.now(TZ) - timedelta(days=150)).strftime("%Y-%m-%d")
    df, _symbol = fetch_tw_stock_df(code, start_date=start)
    if df.empty or len(df) < 25:
        return None

    a = compute_technical_analysis(df, vol_multiplier=multiplier)
    d = a["df"]
    latest = d.iloc[-1]
    if a["latest_vol_ma20"] < MIN_AVG_VOLUME:
        return None

    close = a["latest_close"]
    ma5, ma20 = float(latest["MA5"]), float(latest["MA20"])
    chg = (close / float(d["Close"].iloc[-2]) - 1) * 100

    score, reasons = 0, []
    if close > ma20 and ma5 > ma20:
        score += 2
        reasons.append("多頭排列")
    if a["is_today_large_buy"]:
        score += 3
        reasons.append(f"今日爆量收紅({a['today_vol_ratio']:.1f}倍)")
    elif a["today_vol_ratio"] > 1.2 and close > float(latest["Open"]):
        score += 1
        reasons.append(f"量增收紅({a['today_vol_ratio']:.1f}倍)")
    n_recent = len(a["recent_large_buy"])
    if n_recent:
        score += min(n_recent, 2)
        reasons.append(f"近一月大買量{n_recent}次")
    if close >= a["prev_10_high"] * 0.98:
        score += 1
        reasons.append("逼近/突破10日高")
    gap = (close / ma20 - 1) * 100
    if gap > 12:
        score -= 1
        reasons.append(f"乖離20MA過大({gap:.0f}%)")

    return {
        "code": code, "name": name, "date": a["latest_date"],
        "close": round(close, 2), "chg": round(chg, 2), "score": score,
        "vol_ratio": round(a["today_vol_ratio"], 2),
        "reasons": "、".join(reasons) if reasons else "無明顯訊號",
        "breakout": a["breakout_price"], "stop": a["stop_breakout"],
    }


def scan_pool(pool, multiplier: float, workers: int = 6) -> pd.DataFrame:
    def work(item):
        code, name = item
        try:
            return score_stock(code, name, multiplier)
        except Exception as e:
            logger.warning("%s 掃描失敗：%s", code, e)
            return None

    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = [r for r in ex.map(work, pool) if r]
    df = pd.DataFrame(results)
    if df.empty:
        return df
    return df.sort_values(["score", "vol_ratio"], ascending=False).reset_index(drop=True)


# ============================================================
# 推播（Telegram / Discord）
# ============================================================
def send_telegram(token: str, chat_id: str, text: str) -> str:
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True},
            timeout=10,
        )
        return "Telegram ✅" if r.ok else f"Telegram ❌ {r.status_code} {r.text[:80]}"
    except Exception as e:
        return f"Telegram ❌ {e}"


def send_discord(webhook: str, text: str) -> str:
    try:
        r = requests.post(webhook, json={"content": text[:1900]}, timeout=10)
        return "Discord ✅" if r.ok else f"Discord ❌ {r.status_code} {r.text[:80]}"
    except Exception as e:
        return f"Discord ❌ {e}"


def push_message(text: str, cfg: dict) -> list[str]:
    results = []
    if cfg.get("tg_token") and cfg.get("tg_chat"):
        results.append(send_telegram(cfg["tg_token"], cfg["tg_chat"], text))
    if cfg.get("discord"):
        results.append(send_discord(cfg["discord"], text))
    return results or ["⚠️ 尚未設定任何推播管道"]


def format_signals(rows: list[dict], title: str) -> str:
    fav_codes = {w["code"] for w in load_state()["watchlist"]}
    lines = [f"📈 {title}｜{datetime.now(TZ):%m/%d %H:%M}"]
    for r in rows:
        star = "⭐" if r["code"] in fav_codes else ""
        lines.append(
            f"{star}{r['name']}({r['code']}) 收 {r['close']:.2f}"
            f"（{r['chg']:+.1f}%）分數 {r['score']}\n"
            f"  {r['reasons']}\n"
            f"  突破參考 {r['breakout']}｜停損參考 {r['stop']}"
        )
    lines.append("⚠️ 僅為技術面條件篩選，非投資建議")
    return "\n".join(lines)


def push_signals(cfg: dict, df: pd.DataFrame, dedupe: bool = True,
                 title: str = "潛力股訊號", require_today: bool = False):
    """從掃描結果挑出達標股票並推播，回傳 (達標 DataFrame, 推播結果訊息清單)"""
    if df.empty:
        return df, ["沒有可用資料"]
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    if require_today:  # 休市日資料日期不是今天，直接略過
        df = df[df["date"] == today]
    sig = df[df["score"] >= cfg["min_score"]]

    if dedupe:
        pushed = load_state()["pushed"]
        done = set(pushed["codes"]) if pushed.get("date") == today else set()
        sig = sig[~sig["code"].isin(done)]

    if sig.empty:
        return sig, ["沒有新的潛力股訊號"]

    top = sig.head(10)
    results = push_message(format_signals(top.to_dict("records"), title), cfg)

    if dedupe and any("✅" in r for r in results):  # 推播成功才記錄，失敗下一輪會重試
        codes = list(top["code"])

        def mark(s):
            if s["pushed"].get("date") != today:
                s["pushed"] = {"date": today, "codes": []}
            s["pushed"]["codes"] += codes

        update_state(mark)
    return sig, results


# ============================================================
# 排程判斷（notify_job.py 使用）
# ============================================================
def scheduled_run(cfg: dict, force: bool = False):
    """依目前時間決定要做什麼，回傳 (模式, 摘要文字)
    - 平日 09:10–13:30：盤中掃描（同一天不重複推播同一檔）
    - 平日 13:40–18:00：盤後總結（每天一次）
    """
    now = datetime.now(TZ)
    t = now.time()
    today = now.strftime("%Y-%m-%d")

    if force:
        mode, title, dedupe, req_today = "manual", "手動掃描", False, False
    elif now.weekday() >= 5:
        return "idle", "週末，略過"
    elif dtime(9, 10) <= t < dtime(13, 30):
        mode, title, dedupe, req_today = "intraday", "盤中潛力股訊號", True, True
    elif dtime(13, 40) <= t < dtime(18, 0) and load_state().get("closing_done") != today:
        mode, title, dedupe, req_today = "closing", "盤後潛力股總結", False, True
    else:
        return "idle", "非推播時段"

    pool = get_candidate_pool(cfg["pool"], cfg["top_n"])
    df = scan_pool(pool, cfg["multiplier"])
    sig, results = push_signals(cfg, df, dedupe=dedupe, title=title, require_today=req_today)

    if mode == "closing":
        update_state(lambda s: s.update(closing_done=today))

    summary = f"{title}：掃描 {len(df)} 檔，達標 {len(sig)} 檔｜" + "、".join(results)
    update_state(
        lambda s: s.update(last_run={"time": now.strftime("%Y-%m-%d %H:%M"), "summary": summary})
    )
    return mode, summary
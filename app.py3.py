"""app.py — 台股潛力股助手（Streamlit 介面）
啟動：streamlit run app.py
"""
from datetime import datetime, timedelta

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

import core

st.set_page_config(page_title="台股潛力股助手", page_icon="📈", layout="wide")
st.title("📈 台股潛力股助手")
st.caption("技術面條件篩選工具，不構成投資建議。")

state = core.load_state()
S = state["settings"]


# ------------------------------------------------------------
# 快取（避免每次操作都重抓資料）
# ------------------------------------------------------------
@st.cache_data(ttl=300, show_spinner=False)
def cached_history(code: str, start: str):
    return core.fetch_tw_stock_df(code, start)


@st.cache_data(ttl=900, show_spinner=False)
def cached_news(code: str, name: str | None):
    return core.fetch_and_summarize_news(code, stock_name=name, limit=6)


# ------------------------------------------------------------
# 側邊欄：掃描 / 推播設定
# ------------------------------------------------------------
with st.sidebar:
    st.header("⚙️ 掃描與推播設定")
    pool = st.selectbox(
        "掃描範圍",
        core.POOL_OPTIONS,
        index=core.POOL_OPTIONS.index(S["pool"]) if S["pool"] in core.POOL_OPTIONS else 2,
    )
    top_n = st.slider("成交值前 N 名", 10, 200, int(S["top_n"]), step=10)
    min_score = st.slider("最低分數（達標才推播）", 1, 8, int(S["min_score"]))
    multiplier = st.number_input("爆量倍數", 0.5, 20.0, float(S["multiplier"]), step=0.1)
    interval = st.slider("常駐模式：盤中掃描間隔（分）", 10, 120, int(S["interval"]), step=5)
    tg_chat = st.text_input("Telegram Chat ID", value=S.get("tg_chat", ""))

    if st.button("💾 儲存設定（排程程式會讀取）"):
        core.save_settings(
            {
                "pool": pool, "top_n": top_n, "min_score": min_score,
                "multiplier": multiplier, "interval": interval, "tg_chat": tg_chat.strip(),
            }
        )
        st.success("已儲存")

cfg = {
    "pool": pool, "top_n": top_n, "min_score": min_score,
    "multiplier": multiplier, "interval": interval,
    "tg_token": core.get_secret("TELEGRAM_TOKEN"),
    "tg_chat": tg_chat.strip() or core.get_secret("TELEGRAM_CHAT_ID"),
    "discord": core.get_secret("DISCORD_WEBHOOK"),
    "line_token": core.get_secret("LINE_CHANNEL_ACCESS_TOKEN"),
    "line_user": core.get_secret("LINE_USER_ID"),
}


# ------------------------------------------------------------
# 圖表與單檔分析
# ------------------------------------------------------------
def make_chart(a: dict, mult: float):
    d = a["df"].tail(180)
    recent = a["recent_large_buy"]

    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True, row_heights=[0.72, 0.28], vertical_spacing=0.03
    )
    fig.add_trace(
        go.Candlestick(
            x=d.index, open=d["Open"], high=d["High"], low=d["Low"], close=d["Close"],
            increasing_line_color="red", increasing_fillcolor="red",
            decreasing_line_color="green", decreasing_fillcolor="green",
            name="K線",
        ),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(x=d.index, y=d["MA5"], name="MA5", line=dict(color="darkorange", width=1.2)),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(x=d.index, y=d["MA20"], name="MA20", line=dict(color="royalblue", width=1.4)),
        row=1, col=1,
    )
    if not recent.empty:
        fig.add_trace(
            go.Scatter(
                x=recent.index, y=recent["Low"] * 0.985, mode="markers",
                marker=dict(symbol="triangle-up", size=12, color="red"),
                name=f"近一月大買量（>{mult}倍均量）",
            ),
            row=1, col=1,
        )

    colors = ["red" if c > o else "green" for c, o in zip(d["Close"], d["Open"])]
    fig.add_trace(
        go.Bar(x=d.index, y=d["Volume"] / 1000, marker_color=colors, opacity=0.5, name="成交量（張）"),
        row=2, col=1,
    )
    fig.add_trace(
        go.Scatter(x=d.index, y=d["Vol_MA20"] / 1000, name="均量 MA20", line=dict(color="purple", width=1.4)),
        row=2, col=1,
    )
    # 關閉縮放與平移：兩軸鎖定範圍，手機上滑動也不會被圖表攔截
    fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])], fixedrange=True)
    fig.update_yaxes(fixedrange=True)
    fig.update_layout(
        height=620, margin=dict(l=10, r=10, t=30, b=10),
        xaxis_rangeslider_visible=False,
        legend=dict(orientation="h", y=1.04),
        dragmode=False,
    )
    return fig


def render_stock(code: str, name: str | None, mult: float) -> bool:
    start = (datetime.now(core.TZ) - timedelta(days=400)).strftime("%Y-%m-%d")
    with st.spinner("取得資料中…"):
        df, symbol = cached_history(code, start)
    if df.empty or not symbol:
        st.error(f"找不到 {name or code} 的歷史股價資料，請確認代號是否正確。")
        return False

    a = core.compute_technical_analysis(df, vol_multiplier=mult)
    d = a["df"]
    chg = (a["latest_close"] / float(d["Close"].iloc[-2]) - 1) * 100 if len(d) > 1 else 0.0

    st.subheader(f"{name} ({symbol})" if name else symbol)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("最新收盤", f"{a['latest_close']:.2f}", f"{chg:+.2f}%", delta_color="inverse")
    c2.metric("今日量 / 近月均量", f"{a['today_vol_ratio']:.2f} 倍")
    c3.metric("短期趨勢 (MA5)", a["short_trend"])
    c4.metric("中期趨勢 (MA20)", a["mid_trend"])
    st.caption(f"資料日期：{a['latest_date']}｜近一月大買量訊號：{len(a['recent_large_buy'])} 次")

    st.plotly_chart(
        make_chart(a, mult),
        config={"displayModeBar": False, "scrollZoom": False, "doubleClick": False},
    )

    st.markdown("**🎯 動態進場 / 停損參考（僅供技術面參考）**")
    st.dataframe(
        pd.DataFrame(
            {
                "策略": ["均線支撐進場", "區間/均線回檔", "突破前高確認"],
                "參考進場價": [a["support_price"], a["pullback_price"], a["breakout_price"]],
                "參考停損價": [a["stop_support"], a["stop_pullback"], a["stop_breakout"]],
            }
        ),
        hide_index=True,
    )
    for line in a["advice"]:
        st.write(line)

    st.markdown("**📰 近期重大消息（合作 / 設廠擴產 / 訂單 / 外國大廠 / 外資）**")
    news = cached_news(code, name)
    if news["error"]:
        st.warning(f"新聞取得失敗：{news['error']}")
    else:
        st.caption(
            f"近 {news['days']} 天｜{news['sentiment']}"
            f"（利多 {news['pos_count']} 則 / 風險 {news['neg_count']} 則）"
            "｜依標題關鍵字篩選，僅供參考"
        )

        def news_line(it, with_source=True):
            src = f"　{it['source']}" if with_source and it.get("source") else ""
            tags = " ".join(it.get("tags", []))
            return f"- {tags}　[{it['title']}]({it['link']})　`{it['date']}`{src}"

        if news["items"]:
            st.markdown("**公司重大事件**")
            for it in news["items"]:
                st.markdown(news_line(it))
        else:
            st.write("近期沒有找到明確的合作、設廠或訂單消息。")

        if news["foreign"]:
            st.markdown("**🌏 外資與外國大廠動態**")
            for it in news["foreign"]:
                st.markdown(news_line(it))

        if news["others"]:
            with st.expander("其他一般新聞"):
                for it in news["others"]:
                    st.markdown(f"- [{it['title']}]({it['link']})　`{it['date']}`")
    return True


def scan_table(df: pd.DataFrame) -> pd.DataFrame:
    return df.rename(
        columns={
            "code": "代號", "name": "名稱", "date": "日期", "close": "收盤",
            "chg": "漲跌%", "score": "分數", "vol_ratio": "量比",
            "reasons": "訊號", "breakout": "突破參考", "stop": "停損參考",
        }
    )


# ------------------------------------------------------------
# 分頁
# ------------------------------------------------------------
tab_query, tab_fav, tab_scan, tab_push = st.tabs(
    ["🔍 查詢", "⭐ 我的最愛", "🚀 潛力股掃描", "🔔 推播狀態"]
)

# ---------- 查詢 ----------
with tab_query:
    with st.form("query_form"):
        c1, c2 = st.columns([4, 1])
        q = c1.text_input("股票名稱或代號", placeholder="例如：台積電、聯發科、2330")
        submitted = c2.form_submit_button("查詢")

    if submitted and q.strip():
        code, name, sugg = core.resolve_stock_query(q)
        st.session_state["sugg"] = [] if code else sugg
        if code:
            st.session_state["current"] = (code, name)
        elif not sugg:
            st.warning(f"找不到與「{q}」相符的股票")

    if st.session_state.get("sugg"):
        options = {f"{n}（{c}）": (c, n) for c, n in st.session_state["sugg"]}
        pick = st.selectbox("找到多檔相符，請選擇", list(options))
        if st.button("查看這檔"):
            st.session_state["current"] = options[pick]
            st.session_state["sugg"] = []
            st.rerun()

    cur = st.session_state.get("current")
    if cur:
        code, name = cur
        if render_stock(code, name, multiplier):
            in_fav = any(w["code"] == core.norm_code(code) for w in core.load_state()["watchlist"])
            if in_fav:
                st.success("⭐ 已在我的最愛")
            elif st.button("⭐ 加入我的最愛"):
                core.add_favorite(code, name)
                st.rerun()

# ---------- 我的最愛 ----------
with tab_fav:
    with st.form("add_form", clear_on_submit=True):
        a1, a2 = st.columns([4, 1])
        new_q = a1.text_input("新增股票", placeholder="名稱或代號")
        add_sub = a2.form_submit_button("新增")
    if add_sub and new_q.strip():
        code, name, sugg = core.resolve_stock_query(new_q)
        if code:
            if core.add_favorite(code, name):
                st.success(f"已加入：{name or code}")
            else:
                st.info("已經在清單中")
        elif sugg:
            st.warning("找到多檔，請輸入完整名稱或代號：" + "、".join(f"{n}({c})" for c, n in sugg[:6]))
        else:
            st.warning("找不到符合的股票")

    fav = core.load_state()["watchlist"]  # 新增後重新讀取
    if not fav:
        st.info("尚無最愛股票。可在上方新增，或到「查詢」頁加入。")
    else:
        names = {w["code"]: w["name"] for w in fav}
        fmt = lambda c: f"{names[c]}（{c}）"

        left, right = st.columns([1, 1])
        with left:
            st.dataframe(
                pd.DataFrame(fav).rename(columns={"code": "代號", "name": "名稱"}),
                hide_index=True,
            )
        with right:
            to_remove = st.multiselect("移除", list(names), format_func=fmt)
            if st.button("🗑️ 移除所選") and to_remove:
                core.remove_favorites(to_remove)
                st.rerun()
            if st.button("📊 快速總覽（掃描所有最愛）"):
                with st.spinner("掃描中…"):
                    ov = core.scan_pool([(w["code"], w["name"]) for w in fav], multiplier)
                if ov.empty:
                    st.warning("沒有取得可用資料（或流動性過低被排除）")
                else:
                    st.dataframe(scan_table(ov), hide_index=True)

        st.divider()
        view = st.selectbox("查看個股分析", list(names), format_func=fmt)
        render_stock(view, names[view], multiplier)

# ---------- 潛力股掃描 ----------
with tab_scan:
    st.write(
        f"目前設定：**{pool}**"
        + (f"（成交值前 {top_n} 名）" if pool != "我的最愛" else "")
        + f"｜最低分數 **{min_score}**｜爆量倍數 **{multiplier}**"
    )
    push_now = st.checkbox("掃描後同時推播結果")
    if st.button("🚀 立即掃描", type="primary"):
        items = core.get_candidate_pool(pool, top_n)
        if not items:
            st.warning("掃描範圍內沒有股票（最愛清單是空的？）")
        else:
            with st.spinner(f"掃描 {len(items)} 檔中，請稍候…"):
                df_scan = core.scan_pool(items, multiplier)
            st.session_state["scan_df"] = df_scan
            st.session_state["scan_time"] = datetime.now(core.TZ).strftime("%m/%d %H:%M")
            st.session_state["scan_push"] = None
            if push_now and not df_scan.empty:
                _, res = core.push_signals(cfg, df_scan, dedupe=False, title="潛力股掃描結果")
                st.session_state["scan_push"] = res

    df_scan = st.session_state.get("scan_df")
    if df_scan is not None:
        if df_scan.empty:
            st.warning("沒有取得可用資料")
        else:
            hit = df_scan[df_scan["score"] >= min_score]
            st.caption(f"掃描時間 {st.session_state['scan_time']}｜共 {len(df_scan)} 檔，達標 {len(hit)} 檔")
            if hit.empty:
                st.info("沒有股票達標，以下顯示分數最高的 10 檔")
                st.dataframe(scan_table(df_scan.head(10)), hide_index=True)
            else:
                st.dataframe(scan_table(hit), hide_index=True)
            if st.session_state.get("scan_push"):
                st.write("推播結果：" + "、".join(st.session_state["scan_push"]))

# ---------- 推播狀態 ----------
with tab_push:
    st.markdown("**推播管道（Token 只從環境變數或 secrets 讀取，不會寫入檔案）**")
    st.write(
        f"- LINE（Channel access token + User ID）：{'✅ 已設定' if cfg['line_token'] and cfg['line_user'] else '❌ 未設定'}\n"
        f"- Telegram Token：{'✅ 已設定' if cfg['tg_token'] else '➖ 未設定（選用）'}\n"
        f"- Telegram Chat ID：{'✅ 已設定' if cfg['tg_chat'] else '➖ 未設定（選用）'}\n"
        f"- Discord Webhook：{'✅ 已設定' if cfg['discord'] else '➖ 未設定（選用）'}"
    )
    if st.button("📨 測試推播"):
        st.write("、".join(core.push_message("✅ 股票推播測試成功", cfg)))

    st.divider()
    last = core.load_state().get("last_run") or {}
    if last:
        st.markdown(f"**最近一次自動推播**：{last.get('time', '')}")
        st.write(last.get("summary", ""))
    else:
        st.info("尚未有自動推播紀錄。請另外啟動排程程式：`python notify_job.py --loop`")

    with st.expander("排程怎麼跑？"):
        st.markdown(
            """
網頁本身不會在背景自動掃描，自動推播由 `notify_job.py` 負責，和這個網頁共用同一份最愛清單與設定：

- **常駐模式**：`python notify_job.py --loop`（每輪會重新讀取設定，網頁改完立即生效）
- **cron 模式**：每次執行只判斷一次目前時段，適合排程（見 README）
- **立即測試**：`python notify_job.py --force`

平日 09:10–13:30 盤中掃描（同一檔當天只推一次），13:40 之後推一次盤後總結。
"""
        )

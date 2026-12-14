"""🧱 連續壁頁籤

資料 (每個工地兩張分頁)
    {site}_連續壁單元   單元、X、Y、長度、寬度、角度、多邊形(JSON)、數字
    {site}_連續壁紀錄   單元、工序、開始時間、完成時間、機具班組、深度、計畫量、實際量、備註

一個單元的循環：挖掘 → 超音波 → 清槽換漿 → 吊放鋼筋籠 → 澆置混凝土 (可在設定改)
可開挖規則 (不需要先行/後行命名)：
    單元還沒開始，而且每個相鄰單元都是「還沒開始」或「已澆置且養護時間已到」。
    → 先行單元兩側都沒動，可以挖；後行單元要等兩側都澆置、養護完才可以挖。
"""
import io
import json
import datetime
import hashlib

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Taipei")
except Exception:  # pragma: no cover
    TZ = None

DEFAULT_STAGES = ["挖掘", "超音波", "清槽換漿", "吊放鋼筋籠", "澆置混凝土"]
DEFAULT_CURE_HOURS = 24
PANEL_COLUMNS = ["單元", "X", "Y", "長度", "寬度", "角度", "多邊形", "預定順序", "數字"]
REC_COLUMNS = ["單元", "工序", "開始時間", "完成時間", "機具班組", "深度", "計畫量", "實際量", "備註"]
TIME_FMT = "%Y-%m-%d %H:%M"
STAGE_COLORS = ["#F4A261", "#E9C46A", "#8AB17D", "#2A9D8F", "#264653", "#6D597A", "#B56576"]
NOT_STARTED_COLOR = "#D9D9D9"


def now_tw():
    n = datetime.datetime.now(TZ) if TZ else datetime.datetime.now()
    return n.replace(tzinfo=None, second=0, microsecond=0)


def _f(v):
    try:
        x = float(v)
        return x if np.isfinite(x) else None
    except Exception:
        return None


# ======================================================================
# 雲端讀寫
# ======================================================================
def panels_ws_name(site_id):
    return f"{site_id}_連續壁單元"


def records_ws_name(site_id):
    return f"{site_id}_連續壁紀錄"


@st.cache_data(ttl=300, show_spinner=False)
def load_panels(_ss, _get_ws, site_id):
    ws = _get_ws(_ss, panels_ws_name(site_id), PANEL_COLUMNS)
    if ws is None:
        return pd.DataFrame(columns=PANEL_COLUMNS)
    recs = ws.get_all_records()
    df = pd.DataFrame(recs)
    for c in PANEL_COLUMNS:
        if c not in df.columns:
            df[c] = "" if c in ("單元", "多邊形") else np.nan
    if df.empty:
        return pd.DataFrame(columns=PANEL_COLUMNS)
    df["單元"] = df["單元"].astype(str).str.upper().str.strip()
    for c in ["X", "Y", "長度", "寬度", "角度", "預定順序", "數字"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["多邊形"] = df["多邊形"].astype(str).replace({"": "[]", "nan": "[]"})
    return df[PANEL_COLUMNS]


def save_panels(ss, get_ws, site_id, df):
    ws = get_ws(ss, panels_ws_name(site_id), PANEL_COLUMNS)
    if ws is None:
        return False
    out = df[PANEL_COLUMNS].copy()
    out = out.astype(object).where(pd.notna(out), "")
    ws.clear()
    ws.update("A1", [PANEL_COLUMNS] + out.astype(str).values.tolist())
    load_panels.clear()
    return True


@st.cache_data(ttl=60, show_spinner=False)
def load_records(_ss, _get_ws, site_id):
    ws = _get_ws(_ss, records_ws_name(site_id), REC_COLUMNS)
    if ws is None:
        return pd.DataFrame(columns=REC_COLUMNS)
    df = pd.DataFrame(ws.get_all_records())
    for c in REC_COLUMNS:
        if c not in df.columns:
            df[c] = ""
    if df.empty:
        return pd.DataFrame(columns=REC_COLUMNS)
    df["單元"] = df["單元"].astype(str).str.upper().str.strip()
    return df[REC_COLUMNS]


def append_records(ss, get_ws, site_id, rows):
    ws = get_ws(ss, records_ws_name(site_id), REC_COLUMNS)
    if ws is None:
        return False
    ws.append_rows([[str(r.get(c, "") if r.get(c) is not None else "") for c in REC_COLUMNS] for r in rows],
                   value_input_option="USER_ENTERED")
    load_records.clear()
    return True


def delete_records(ss, get_ws, site_id, keep_df):
    """覆寫成保留的紀錄 (先寫新內容再清掉尾巴，不會整張清空)"""
    ws = get_ws(ss, records_ws_name(site_id), REC_COLUMNS)
    if ws is None:
        return False
    old_n = len(ws.get_all_values())
    vals = [REC_COLUMNS] + keep_df[REC_COLUMNS].astype(str).values.tolist()
    ws.update("A1", vals, value_input_option="USER_ENTERED")
    if old_n > len(vals):
        ws.batch_clear([f"A{len(vals) + 1}:I{old_n}"])
    load_records.clear()
    return True


# ======================================================================
# 狀態計算
# ======================================================================
def _poly(row):
    try:
        p = json.loads(row["多邊形"]) if isinstance(row["多邊形"], str) else []
        return np.asarray(p, float) if len(p) >= 2 else None
    except Exception:
        return None


def _seg_dist(P, A, B):
    """點集合 P 到線段 AB 的最短距離"""
    AB = B - A
    L2 = float(AB @ AB) or 1e-12
    t = np.clip(((P - A) @ AB) / L2, 0, 1)
    Q = A + t[:, None] * AB
    return np.hypot(P[:, 0] - Q[:, 0], P[:, 1] - Q[:, 1]).min()


def _poly_dist(p1, p2):
    d = np.inf
    for P, Q in ((p1, p2), (p2, p1)):
        n = len(Q)
        for i in range(n):
            d = min(d, _seg_dist(P, Q[i], Q[(i + 1) % n]))
    return d


@st.cache_data(show_spinner=False)
def compute_neighbors(panels_csv):
    """相鄰單元：兩個框的距離小於厚度的一半 (沒有框時，用最近的兩個單元)"""
    df = pd.read_csv(io.StringIO(panels_csv))
    names = df["單元"].astype(str).tolist()
    polys = [_poly(r) for _, r in df.iterrows()]
    nb = {n: set() for n in names}
    xy = df[["X", "Y"]].to_numpy(float)
    if all(p is not None and len(p) >= 3 for p in polys) and len(polys) > 1:
        thick = np.nanmedian(pd.to_numeric(df["寬度"], errors="coerce")) or 0
        L = pd.to_numeric(df["長度"], errors="coerce").fillna(0).to_numpy()
        tol = max(thick * 0.5, 1e-6)
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                if np.hypot(*(xy[i] - xy[j])) > (L[i] + L[j]) / 2 + 3 * tol:
                    continue
                if _poly_dist(polys[i], polys[j]) <= tol:
                    nb[names[i]].add(names[j]); nb[names[j]].add(names[i])
    elif len(xy) >= 2:
        # 沒有單元範圍 (只有編號標記)：編號通常沿著牆連續編，
        # 1) 同一組字首的相鄰編號互為鄰居 (距離太遠的不算，例如兩道不同的隔牆)
        # 2) 同一組頭尾夠近 → 外牆繞一圈接起來
        # 3) 一組的兩端 (例如內隔牆) 接到最近的別組單元 (T 形交接)
        # 4) 還是孤單的單元 → 最近的兩個
        import re as _re
        d = np.hypot(xy[:, None, 0] - xy[None, :, 0], xy[:, None, 1] - xy[None, :, 1])
        np.fill_diagonal(d, np.inf)
        idx = {n: i for i, n in enumerate(names)}

        def split(n):
            m = _re.match(r"^(.*?)(\d+)([A-Z]?)$", str(n))
            return (m.group(1), int(m.group(2))) if m else (str(n), None)
        chains = {}
        for n in names:
            pre, num = split(n)
            if num is not None:
                chains.setdefault(pre, []).append((num, n))
        cons = []
        for pre, lst in chains.items():
            lst.sort()
            cons += [d[idx[a], idx[b]] for (_, a), (_, b) in zip(lst[:-1], lst[1:])]
        med = float(np.median(cons)) if cons else float(np.median(d.min(axis=1)))
        cap = 2.2 * med

        def link(a, b):
            if a != b:
                nb[a].add(b); nb[b].add(a)
        for pre, lst in chains.items():
            for (_, a), (_, b) in zip(lst[:-1], lst[1:]):
                if d[idx[a], idx[b]] <= cap:
                    link(a, b)
            if len(lst) >= 3 and d[idx[lst[0][1]], idx[lst[-1][1]]] <= cap:
                link(lst[0][1], lst[-1][1])
        for pre, lst in chains.items():
            others = [i for n_, i in idx.items() if split(n_)[0] != pre]
            if not others:
                continue
            for _, n in lst:
                if len(nb[n]) <= 1:
                    i = idx[n]
                    j = others[int(np.argmin(d[i, others]))]
                    if d[i, j] <= cap:
                        link(n, names[j])
        for n in names:
            if not nb[n]:
                i = idx[n]
                for j in np.argsort(d[i])[:2]:
                    if d[i, j] <= cap:
                        link(n, names[j])
    return {k: sorted(v) for k, v in nb.items()}


def panel_status(panels, recs, stages, cure_hours, now):
    """每個單元：目前完成到第幾道工序、最後時間、澆置時間、狀態文字、是否可開挖"""
    recs = recs.copy()
    recs["_t"] = pd.to_datetime(recs["完成時間"], errors="coerce")
    recs["_s"] = pd.to_datetime(recs["開始時間"], errors="coerce")
    last = stages[-1]
    info = {}
    for name in panels["單元"]:
        r = recs[recs["單元"] == name]
        done = set(r["工序"])
        k = 0
        while k < len(stages) and stages[k] in done:
            k += 1
        cast = r.loc[r["工序"] == last, "_t"].max() if last in done else pd.NaT
        start = r["_s"].min()
        if pd.isna(start):
            start = r["_t"].min()
        info[name] = {
            "done_n": k, "started": len(r) > 0, "complete": last in done,
            "cast_time": cast, "start_time": start, "last_time": r["_t"].max(),
            "current": stages[k - 1] if k > 0 else "未開始",
            "next": stages[k] if k < len(stages) else None,
        }
    nb = compute_neighbors(panels[["單元", "X", "Y", "長度", "寬度", "多邊形"]].to_csv(index=False))
    for name, d in info.items():
        if d["complete"]:
            d["state"], d["ready"] = "✅ 完成", False
            continue
        if d["started"]:
            d["state"], d["ready"] = f"🔨 施作中 (已完成{d['current']})", False
            continue
        wait, blockers = 0.0, []
        for n in nb.get(name, []):
            o = info.get(n)
            if o is None or not o["started"]:
                continue
            if not o["complete"]:
                blockers.append(f"{n} 施作中")
            else:
                h = (now - o["cast_time"]).total_seconds() / 3600 if pd.notna(o["cast_time"]) else 1e9
                if h < cure_hours:
                    wait = max(wait, cure_hours - h)
                    blockers.append(f"{n} 養護中")
        both_cast = len(nb.get(name, [])) >= 2 and all(info.get(n, {}).get("complete") for n in nb.get(name, []))
        if blockers:
            d["ready"] = False
            d["state"] = "⏳ " + "、".join(blockers) + (f" (還要 {wait:.0f} 小時)" if wait > 0 else "")
        else:
            d["ready"] = True
            d["state"] = "🟢 可開挖" + (" (後行單元，兩側已完成)" if both_cast else "")
        d["neighbors"] = nb.get(name, [])
    for name, d in info.items():
        d.setdefault("neighbors", nb.get(name, []))
    # 公 / 母單元：依圖面預定順序判斷 (比兩側鄰居都早做 = 公單元/先行；都晚做 = 母單元/後行)
    seq = dict(zip(panels["單元"], pd.to_numeric(panels["預定順序"], errors="coerce"))) if "預定順序" in panels.columns else {}
    for name, d in info.items():
        q = seq.get(name)
        ns = [seq.get(n) for n in d["neighbors"]]
        if q is None or pd.isna(q) or not ns or any(x is None or pd.isna(x) for x in ns):
            d["kind"] = ""
        elif all(q < x for x in ns):
            d["kind"] = "公"
        elif all(q > x for x in ns):
            d["kind"] = "母"
        else:
            d["kind"] = "接續"
    # 母單元 (後行)：兩側都要澆置完、養護時間到，才算可開挖
    for name, d in info.items():
        if d["kind"] != "母" or d["started"]:
            continue
        waiting = []
        for n in d["neighbors"]:
            o = info.get(n, {})
            if not o.get("complete"):
                waiting.append(n)
            elif pd.notna(o.get("cast_time")) and (now - o["cast_time"]).total_seconds() / 3600 < cure_hours:
                waiting.append(f"{n}養護中")
        if waiting:
            d["ready"] = False
            d["state"] = "⏳ 母單元，等兩側先完成：" + "、".join(waiting)
    return info


# ======================================================================
# 地圖
# ======================================================================
def wall_figure(panels, info, stages, height=620, highlight_ready=True):
    fig = go.Figure()
    color_of = {"未開始": NOT_STARTED_COLOR}
    for i, s in enumerate(stages):
        color_of[s] = STAGE_COLORS[i % len(STAGE_COLORS)]
    shown = set()
    xy = {r["單元"]: (r["X"], r["Y"]) for _, r in panels.iterrows()}
    lx, ly = [], []
    for a, d in info.items():
        for n in d.get("neighbors", []):
            if a < n and a in xy and n in xy and _poly(panels[panels["單元"] == a].iloc[0]) is None:
                lx += [xy[a][0], xy[n][0], None]; ly += [xy[a][1], xy[n][1], None]
    if lx:
        fig.add_trace(go.Scatter(x=lx, y=ly, mode="lines", line=dict(color="#E3E3E3", width=10), hoverinfo="skip", showlegend=False))
    for _, r in panels.iterrows():
        d = info.get(r["單元"], {})
        cur = d.get("current", "未開始")
        col = color_of.get(cur, NOT_STARTED_COLOR)
        p = _poly(r)
        kind = d.get("kind", "")
        hover = f"<b>{r['單元']}</b>" + (f" ({kind}單元)" if kind else "") + f"<br>{d.get('state', '')}"
        if _f(r["長度"]):
            hover += f"<br>長 {r['長度'] / 1000:.2f} m"
        legend = "未開始" if cur == "未開始" else f"已完成到：{cur}"
        if p is not None and len(p) >= 3:
            xs = list(p[:, 0]) + [p[0, 0]]; ys = list(p[:, 1]) + [p[0, 1]]
            line = dict(color="#1B9E3E", width=3, dash="dash") if (highlight_ready and d.get("ready")) else dict(color="#555", width=1)
            fig.add_trace(go.Scatter(x=xs, y=ys, fill="toself", fillcolor=col, line=line, mode="lines",
                                     name=legend, legendgroup=legend, showlegend=legend not in shown,
                                     hoverinfo="text", hovertext=hover))
        else:
            fig.add_trace(go.Scatter(x=[r["X"]], y=[r["Y"]], mode="markers", marker=dict(size=24, color=col, symbol="square-x" if d.get("kind") == "公" else "square",
                                     line=dict(color="#1B9E3E" if d.get("ready") else "#555", width=3 if d.get("ready") else 1)),
                                     name=legend, legendgroup=legend, showlegend=legend not in shown, hoverinfo="text", hovertext=hover))
        shown.add(legend)
    fig.add_trace(go.Scatter(x=panels["X"], y=panels["Y"], mode="text", text=panels["單元"], textfont=dict(size=10, color="#111"),
                             hoverinfo="skip", showlegend=False))
    fig.update_layout(height=height, margin=dict(l=0, r=0, t=10, b=0), plot_bgcolor="white", dragmode="pan",
                      xaxis_visible=False, yaxis=dict(scaleanchor="x", scaleratio=1, visible=False),
                      legend=dict(orientation="h", y=-0.02))
    return fig


# ======================================================================
# PDF 報表 (自動排版)
# ======================================================================
@st.cache_resource(show_spinner=False)
def get_cjk_font():
    """PDF 用的中文字型 (跟樁位頁同一個檔案)"""
    import os
    import urllib.request
    import matplotlib.font_manager as fm
    path = "NotoSansCJKtc-Regular.otf"
    if not os.path.exists(path):
        try:
            urllib.request.urlretrieve("https://github.com/googlefonts/noto-cjk/raw/main/Sans/OTF/TraditionalChinese/NotoSansCJKtc-Regular.otf", path)
        except Exception:
            return None
    try:
        fm.fontManager.addfont(path)
        return fm.FontProperties(fname=path).get_name()
    except Exception:
        return None


def build_wall_pdf(panels, info, stages, title, info_lines, font_name=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Polygon as MplPolygon
    from matplotlib.lines import Line2D
    import pdf_layout as pl

    if font_name:
        plt.rcParams["font.family"] = font_name
    color_of = {"未開始": NOT_STARTED_COLOR}
    for i, s in enumerate(stages):
        color_of[s] = STAGE_COLORS[i % len(STAGE_COLORS)]

    legend_items = [("未開始", NOT_STARTED_COLOR, False)] + [(f"已完成到：{s}", color_of[s], False) for s in stages] + [("可開挖", "#1B9E3E", True)]
    has_kind = any(d.get("kind") == "公" for d in info.values())
    if has_kind:
        legend_items.append(("公單元 (先行)", "#999", None))
    text_specs = {"title": (title, 50, True, 1.2), "info": ("\n".join(info_lines), 32, False, 1.6), "legend": legend_items}
    sizes = {}
    for k, spec in text_specs.items():
        r = pl.render_text_png(k, spec, 1.0, 400, font_name, dpi=20)
        if r:
            sizes[k] = (r[1], r[2])

    xs = panels["X"].to_numpy(float); ys = panels["Y"].to_numpy(float)
    allp = [p for p in (_poly(r) for _, r in panels.iterrows()) if p is not None]
    if allp:
        a = np.vstack(allp); xs = np.r_[xs, a[:, 0]]; ys = np.r_[ys, a[:, 1]]
    x0, x1, y0, y1 = xs.min(), xs.max(), ys.min(), ys.max()
    dx, dy = max(x1 - x0, 1), max(y1 - y0, 1)
    x0 -= dx * 0.06; x1 += dx * 0.06; y0 -= dy * 0.06; y1 += dy * 0.06
    pts = np.column_stack([(panels["X"] - x0) / (x1 - x0), (panels["Y"] - y0) / (y1 - y0)])
    layout = pl.auto_layout(sizes, {"map_main": {"aspect": (x1 - x0) / (y1 - y0), "pts": pts, "hot": pts, "line": np.zeros((0, 2)), "cap": 0.0}})

    fig = plt.figure(figsize=(24, 16))
    b = layout["map_main"]
    ax = fig.add_axes([b["x"], 1 - b["y"] - b["h"], b["w"], b["h"]])
    # 只有編號標記 (沒有單元範圍) 時：方塊大小依單元間距放大，並用灰線連出牆的走向
    xy = {r["單元"]: (r["X"], r["Y"]) for _, r in panels.iterrows()}
    pt_per_unit = min(b["w"] * 24 * 72 / (x1 - x0), b["h"] * 16 * 72 / (y1 - y0))
    gaps = [np.hypot(xy[a][0] - xy[n][0], xy[a][1] - xy[n][1]) for a, d in info.items() for n in d.get("neighbors", []) if a in xy and n in xy]
    side_pt = float(np.clip(0.62 * (np.median(gaps) if gaps else (x1 - x0) / 30) * pt_per_unit, 10, 60))
    for a, d in info.items():
        for n in d.get("neighbors", []):
            if a < n and a in xy and n in xy:
                ax.plot([xy[a][0], xy[n][0]], [xy[a][1], xy[n][1]], color="#E3E3E3", lw=side_pt * 0.45, solid_capstyle="round", zorder=0)
    for _, r in panels.iterrows():
        d = info.get(r["單元"], {})
        col = color_of.get(d.get("current", "未開始"), NOT_STARTED_COLOR)
        p = _poly(r)
        ready = d.get("ready")
        if p is not None and len(p) >= 3:
            if d.get("kind") == "公":
                c4 = p[:4] if len(p) >= 4 else p
                ax.plot([c4[0][0], c4[2][0]], [c4[0][1], c4[2][1]], color="#999", lw=0.6, zorder=2.5)
                ax.plot([c4[1][0], c4[3][0]], [c4[1][1], c4[3][1]], color="#999", lw=0.6, zorder=2.5)
            ax.add_patch(MplPolygon(p, closed=True, facecolor=col, edgecolor="#1B9E3E" if ready else "#444",
                                    lw=2.5 if ready else 0.6, ls="--" if ready else "-"))
        else:
            ax.scatter([r["X"]], [r["Y"]], s=side_pt ** 2, marker="s", color=col, edgecolors="#1B9E3E" if ready else "#444",
                       linewidths=3 if ready else 0.8, zorder=2)
            if d.get("kind") == "公":   # 跟圖面一樣，公單元畫叉
                ax.scatter([r["X"]], [r["Y"]], s=(side_pt * 0.95) ** 2, marker="x", color="#999", linewidths=0.8, zorder=2.5)
    has_poly = any(p is not None for p in (_poly(r) for _, r in panels.iterrows()))
    fs = (9 if len(panels) > 120 else 12) if has_poly else float(np.clip(side_pt * 0.42, 7, 22))
    for _, r in panels.iterrows():
        d = info.get(r["單元"], {})
        dark = d.get("current") in stages[-2:]
        ax.text(r["X"], r["Y"], r["單元"], ha="center", va="center", fontsize=fs, fontweight="bold",
                color="white" if dark else "#111", zorder=3)
    ax.set_xlim(x0, x1); ax.set_ylim(y0, y1); ax.set_aspect("equal", adjustable="datalim"); ax.axis("off")
    for k in ("title", "info"):
        if k in layout:
            pl.draw_text_element(fig, k, text_specs[k], layout[k]["x"], layout[k]["y"], 1.0)
    if "legend" in layout:
        n_state = len(stages) + 1
        handles = [Line2D([], [], marker="s", linestyle="", markersize=18, markerfacecolor=c, markeredgecolor="#444") for _, c, h in legend_items[:n_state]]
        handles.append(Line2D([], [], color="#1B9E3E", lw=3, ls="--"))
        if has_kind:
            handles.append(Line2D([], [], marker="X", linestyle="", markersize=18, markerfacecolor="white", markeredgecolor="#999"))
        fig.legend(handles, [l for l, _, _ in legend_items], loc="upper left",
                   bbox_to_anchor=(layout["legend"]["x"], 1 - layout["legend"]["y"]), bbox_transform=fig.transFigure,
                   borderaxespad=0, fontsize=28)
    buf = io.BytesIO(); fig.savefig(buf, format="pdf", bbox_inches="tight")
    png = io.BytesIO(); fig.savefig(png, format="png", bbox_inches="tight", dpi=60)
    plt.close(fig)
    return buf.getvalue(), png.getvalue()


# ======================================================================
# 頁面
# ======================================================================
def render(ctx):
    ss, site_id, site_row, demo_mode = ctx["ss"], ctx["site_id"], ctx["site_row"], ctx["demo_mode"]
    get_ws, update_site_fields, si = ctx["get_ws"], ctx["update_site_fields"], ctx["si"]

    stages = [s.strip() for s in str(site_row.get("dw_stages", "") or "").split(",") if s.strip()] or DEFAULT_STAGES
    cure_hours = _f(site_row.get("dw_cure_hours")) or DEFAULT_CURE_HOURS
    last_stage = stages[-1]

    # ---------- 資料 (訪客模式用瀏覽器暫存) ----------
    panels_cloud = load_panels(ss, get_ws, site_id)
    recs_cloud = load_records(ss, get_ws, site_id)
    lk = f"dw_local_{site_id}"
    if demo_mode:
        if lk not in st.session_state:
            st.session_state[lk] = {"panels": panels_cloud.copy(), "recs": recs_cloud.copy()}
        panels = st.session_state[lk]["panels"]
        recs = st.session_state[lk]["recs"]
    else:
        st.session_state.pop(lk, None)
        panels, recs = panels_cloud, recs_cloud

    # ---------- 設定 ----------
    if not demo_mode:
        with st.expander("⚙️ 連續壁設定 (工序、養護時間)"):
            with st.form(f"dw_settings_{site_id}"):
                e_stages = st.text_input("工序 (依順序，用逗號分開)", value=",".join(stages))
                e_cure = st.number_input("先行單元澆置後，相鄰單元要等幾小時才能開挖", 0, 720, int(cure_hours))
                if st.form_submit_button("💾 儲存設定"):
                    new_st = [x.strip() for x in e_stages.replace("，", ",").split(",") if x.strip()]
                    if len(new_st) < 2:
                        st.error("至少要有兩道工序")
                    elif update_site_fields(ss, site_id, {"dw_stages": ",".join(new_st), "dw_cure_hours": int(e_cure)}):
                        st.success("✅ 已儲存"); st.rerun()

    # ---------- 匯入單元 ----------
    with st.expander("📐 連續壁單元圖 (上傳 DXF / 座標表)", expanded=panels.empty):
        if si is None:
            st.error("找不到 smart_import.py")
        else:
            st.caption("上傳畫有連續壁單元 (長方形框＋單元編號) 的 **DXF**，或單元座標表 (**Excel / CSV**：單元、X、Y；有兩端點 X1、Y1、X2、Y2 也可以)。")
            files = st.file_uploader("上傳單元圖", type=["dxf", "dwg", "csv", "xlsx", "xls", "pdf"], accept_multiple_files=True, key=f"dw_up_{site_id}")
            if files:
                feats, errs = [], []
                for f in files:
                    try:
                        feats.append(si.extract_features(f.name, f.getvalue()))
                    except si.ImportErrorFriendly as e:
                        errs.append(str(e))
                    except Exception as e:
                        errs.append(f"{f.name}：讀取失敗 ({type(e).__name__}: {e})")
                for e in errs:
                    st.error(e)
                if feats:
                    ck = f"dw_cand_{site_id}"
                    res = si.assemble_panels(feats, st.session_state.get(ck))
                    newp = res["panels"]
                    c1, c2, c3 = st.columns(3)
                    c1.metric("單元", f"{len(newp)} 個")
                    tot_len = pd.to_numeric(newp["長度"], errors="coerce").sum()
                    c2.metric("總長", f"{tot_len / 1000:.1f} m" if tot_len > 0 else "—")
                    if len(newp):
                        c3.metric("編號", f"{newp['單元'].iloc[0]} ~ {newp['單元'].iloc[-1]}")
                    for w in res["warnings"]:
                        st.warning(w)
                    with st.expander("🔎 判讀過程"):
                        for n in res["notes"]:
                            st.caption("• " + n)
                    if res["candidates"] and len(res["candidates"]) > 1:
                        st.selectbox("哪一組框是連續壁單元？", list(range(len(res["candidates"]))), index=res["chosen"] or 0, key=ck,
                                     format_func=lambda i: f"{res['candidates'][i]['desc']} ({res['candidates'][i]['n']} 個)")
                    if len(newp):
                        st.plotly_chart(wall_figure(newp, {}, stages, height=460, highlight_ready=False), width="stretch",
                                        config={"scrollZoom": True}, key=f"dw_prev_{site_id}")
                        if not recs.empty:
                            missing = sorted(set(recs["單元"]) - set(newp["單元"]))
                            if missing:
                                st.warning(f"已有施工紀錄、但新圖裡沒有的單元：{', '.join(missing[:30])}")
                        if demo_mode:
                            if st.button("👀 套用到這次瀏覽 (訪客模式不會寫入雲端)", key=f"dw_apply_{site_id}"):
                                st.session_state[lk]["panels"] = newp
                                st.rerun()
                        elif st.button("💾 存成這個工地的連續壁單元", type="primary", key=f"dw_save_{site_id}"):
                            save_panels(ss, get_ws, site_id, newp)
                            st.success(f"✅ 已儲存 {len(newp)} 個單元"); st.rerun()

    if panels.empty:
        st.info("這個工地還沒有連續壁單元資料，請先在上方上傳單元圖。")
        return

    now = now_tw()
    info = panel_status(panels, recs, stages, cure_hours, now)
    lens = pd.to_numeric(panels["長度"], errors="coerce")
    has_len = lens.notna().any() and lens.sum() > 0
    n_done = sum(1 for d in info.values() if d["complete"])
    n_wip = sum(1 for d in info.values() if d["started"] and not d["complete"])
    ready = [n for n, d in info.items() if d.get("ready")]
    done_len = sum(lens[panels["單元"] == n].sum() for n, d in info.items() if d["complete"]) if has_len else 0

    # ---------- 總覽 ----------
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("完成單元", f"{n_done} / {len(panels)}", f"{n_done / len(panels) * 100:.1f}%")
    if has_len:
        m2.metric("完成長度", f"{done_len / 1000:.1f} / {lens.sum() / 1000:.1f} m")
    m3.metric("施作中", f"{n_wip}")
    m4.metric("可開挖", f"{len(ready)}")
    plan = pd.to_numeric(recs["計畫量"], errors="coerce"); act = pd.to_numeric(recs["實際量"], errors="coerce")
    both = plan.notna() & act.notna() & (plan > 0)
    if both.any():
        m5.metric("超灌率", f"{(act[both].sum() / plan[both].sum() - 1) * 100:+.1f}%", help="(實際量 ÷ 計畫量 − 1)，只算兩個都有填的單元")

    # ---------- 地圖 ----------
    st.plotly_chart(wall_figure(panels, info, stages), width="stretch", config={"scrollZoom": True}, key=f"dw_map_{site_id}")
    st.caption("顏色＝已完成到哪道工序；綠色虛線框＝現在可以開挖的單元。")

    # ---------- 依預定順序建議 ----------
    seq = pd.to_numeric(panels.get("預定順序"), errors="coerce") if "預定順序" in panels.columns else pd.Series(dtype=float)
    if seq.notna().any():
        seq_of = dict(zip(panels["單元"], seq))
        ready_by_plan = sorted([n for n in ready if pd.notna(seq_of.get(n))], key=lambda n: seq_of[n])
        not_started = [n for n in panels["單元"] if not info[n]["started"] and pd.notna(seq_of.get(n))]
        next_plan = sorted(not_started, key=lambda n: seq_of[n])[:5]
        msg = "📌 **依圖面預定順序**，接下來輪到：" + "、".join(f"{n}(第{int(seq_of[n])})" for n in next_plan) if next_plan else "📌 預定順序的單元都已開始施作"
        if ready_by_plan:
            msg += "　｜　現在可開挖、順序最前面的是：**" + "、".join(ready_by_plan[:3]) + "**"
        st.info(msg)

    # ---------- 登錄 ----------
    st.markdown("### ✍️ 登錄工序")
    names = panels["單元"].tolist()
    order = {n: i for i, n in enumerate(names)}
    # 預設選：施作中的單元優先，其次可開挖
    wip = [n for n in names if info[n]["started"] and not info[n]["complete"]]
    pick = st.multiselect("單元 (可多選，例如同時做超音波)", names, default=[], key=f"dw_pick_{site_id}",
                          help="施作中：" + (", ".join(wip[:20]) or "無") + "；可開挖：" + (", ".join(ready[:20]) or "無"))
    if pick:
        nexts = [info[n]["next"] for n in pick if info[n]["next"]]
        default_stage = max(set(nexts), key=nexts.count) if nexts else stages[0]
    else:
        default_stage = stages[0]
    # 工序放在表單外：換工序時，下面的欄位 (開始時間、深度、混凝土量) 會馬上跟著變
    stage_key = f"dw_stage_{site_id}"
    if st.session_state.get(f"dw_pick_prev_{site_id}") != pick:      # 換了單元 → 工序自動跳到下一步
        st.session_state[stage_key] = default_stage
        st.session_state[f"dw_pick_prev_{site_id}"] = list(pick)
    stage = st.selectbox("工序", stages, key=stage_key)
    t_default = now.replace(minute=(now.minute // 10) * 10)
    with st.form(f"dw_log_{site_id}", clear_on_submit=False):
        c2, c3 = st.columns(2)
        d_ = c2.date_input("完成日期", value=t_default.date(), key=f"dw_d_{site_id}")
        t_ = c3.time_input("完成時間", value=t_default.time(), step=datetime.timedelta(minutes=10), key=f"dw_t_{site_id}")
        c4, c5 = st.columns(2)
        crew = c4.text_input("機具 / 班組 (選填)", value=st.session_state.get(f"dw_crew_{site_id}", ""))
        note = c5.text_input("備註 (選填)")
        start_s, depth, planv, actv = "", "", "", ""
        if stage == stages[0]:
            c6, c7, c8 = st.columns(3)
            use_start = c6.checkbox("填開挖開始時間 (算循環時間用)")
            sd = c7.date_input("開始日期", value=now.date())
            stt = c8.time_input("開始時間", value=datetime.time(8, 0), step=datetime.timedelta(minutes=10))
            depth = st.number_input("挖掘深度 (m，選填)", 0.0, 200.0, 0.0, 0.5)
            if use_start:
                start_s = datetime.datetime.combine(sd, stt).strftime(TIME_FMT)
        if stage == last_stage:
            c9, c10 = st.columns(2)
            planv = c9.number_input("混凝土計畫量 (m³，選填)", 0.0, 5000.0, 0.0, 0.5)
            actv = c10.number_input("混凝土實際量 (m³，選填)", 0.0, 5000.0, 0.0, 0.5)
        skip_ok = st.checkbox("允許跳過前面還沒登錄的工序", value=False)
        submitted = st.form_submit_button("✅ 登錄", type="primary")
    if submitted:
        if not pick:
            st.error("請先選單元")
        else:
            done_time = datetime.datetime.combine(d_, t_)
            si_ = stages.index(stage)
            errs, rows = [], []
            for n in pick:
                r = recs[recs["單元"] == n]
                if stage in set(r["工序"]):
                    errs.append(f"{n} 已經登錄過「{stage}」")
                    continue
                if si_ > 0 and not skip_ok and info[n]["done_n"] < si_:
                    errs.append(f"{n} 還沒登錄「{stages[info[n]['done_n']]}」")
                    continue
                if si_ == 0 and not info[n].get("ready", True) and not skip_ok:
                    errs.append(f"{n} 現在不建議開挖：{info[n]['state']}")
                    continue
                rows.append({"單元": n, "工序": stage, "開始時間": start_s, "完成時間": done_time.strftime(TIME_FMT),
                             "機具班組": crew, "深度": depth or "", "計畫量": planv or "", "實際量": actv or "", "備註": note})
            for e in errs:
                st.error("🛑 " + e)
            if rows:
                st.session_state[f"dw_crew_{site_id}"] = crew
                st.session_state.pop(f"dw_pick_prev_{site_id}", None)   # 下次畫面重新帶入「下一道工序」
                if demo_mode:
                    st.session_state[lk]["recs"] = pd.concat([recs, pd.DataFrame(rows)], ignore_index=True)
                    st.toast("👀 沙盒試用：只存在這次瀏覽")
                else:
                    append_records(ss, get_ws, site_id, rows)
                    st.toast(f"✅ 已登錄 {len(rows)} 筆")
                st.rerun()

    # ---------- 看板 ----------
    st.markdown("### 📋 單元看板")
    board = pd.DataFrame([{
        "單元": n, "公/母": info[n].get("kind", ""), "預定順序": (int(panels.loc[panels["單元"] == n, "預定順序"].iloc[0]) if "預定順序" in panels.columns and pd.notna(panels.loc[panels["單元"] == n, "預定順序"].iloc[0]) else None), "長度(m)": round(lens[panels["單元"] == n].iloc[0] / 1000, 2) if has_len and pd.notna(lens[panels["單元"] == n].iloc[0]) else None,
        "進度": info[n]["done_n"] / len(stages), "目前完成": info[n]["current"], "下一步": info[n]["next"] or "—",
        "最後時間": info[n]["last_time"].strftime(TIME_FMT) if pd.notna(info[n]["last_time"]) else "",
        "狀態": info[n]["state"], "相鄰": "、".join(info[n].get("neighbors", [])),
    } for n in names])
    flt = st.radio("顯示", ["全部", "施作中", "可開挖", "等待中", "完成"], horizontal=True, key=f"dw_flt_{site_id}")
    if flt == "施作中":
        board = board[board["狀態"].str.startswith("🔨")]
    elif flt == "可開挖":
        board = board[board["狀態"].str.startswith("🟢")]
    elif flt == "等待中":
        board = board[board["狀態"].str.startswith("⏳")]
    elif flt == "完成":
        board = board[board["狀態"].str.startswith("✅")]
    st.dataframe(board, hide_index=True, width="stretch",
                 column_config={"進度": st.column_config.ProgressColumn("進度", min_value=0, max_value=1, format="percent")})

    # ---------- 循環時間 ----------
    st.markdown("### ⏱️ 循環時間")
    cyc = []
    for n in names:
        d = info[n]
        if d["complete"] and pd.notna(d["start_time"]) and pd.notna(d["cast_time"]):
            cyc.append({"單元": n, "開始": d["start_time"], "澆置完成": d["cast_time"],
                        "循環(小時)": (d["cast_time"] - d["start_time"]).total_seconds() / 3600})
    rt = recs.copy(); rt["_t"] = pd.to_datetime(rt["完成時間"], errors="coerce")
    stage_dur = {}
    for n, g in rt.dropna(subset=["_t"]).groupby("單元"):
        tt = {r["工序"]: r["_t"] for _, r in g.iterrows()}
        for a, b in zip(stages[:-1], stages[1:]):
            if a in tt and b in tt and tt[b] >= tt[a]:
                stage_dur.setdefault(f"{a} → {b}", []).append((tt[b] - tt[a]).total_seconds() / 3600)
    cc1, cc2 = st.columns(2)
    if cyc:
        cdf = pd.DataFrame(cyc)
        cc1.metric("平均一個單元", f"{cdf['循環(小時)'].mean() / 24:.1f} 天", f"共 {len(cdf)} 個單元的平均", delta_color="off")
        # 推估完工：近 14 天每天完成幾個單元
        recent = cdf[cdf["澆置完成"] >= now - datetime.timedelta(days=14)]
        days = max((now - recent["澆置完成"].min()).total_seconds() / 86400, 1) if len(recent) else None
        if days and len(recent):
            rate = len(recent) / days
            remain = len(panels) - n_done
            eta = now + datetime.timedelta(days=remain / rate) if rate > 0 else None
            cc2.metric("推估完工日", eta.strftime("%Y-%m-%d") if eta else "—", f"近期每天約 {rate:.2f} 個單元", delta_color="off")
    else:
        cc1.caption("還沒有完整做完的單元 (需要從挖掘到澆置都有紀錄)。")
    if stage_dur:
        st.dataframe(pd.DataFrame([{"工序間隔": k, "平均(小時)": round(np.mean(v), 1), "最長(小時)": round(np.max(v), 1), "筆數": len(v)}
                                   for k, v in stage_dur.items()]), hide_index=True, width="stretch")

    # ---------- PDF ----------
    st.markdown("### 📄 連續壁進度 PDF")
    if st.button("🖼️ 產生 PDF", key=f"dw_pdf_btn_{site_id}"):
        roc = now.year - 1911
        title = f"{roc}/{now.month:02d}/{now.day:02d} 連續壁施作進度"
        lines = [f"完成單元 {n_done}/{len(panels)} ({n_done / len(panels) * 100:.1f}%)"]
        if has_len:
            lines.append(f"完成長度 {done_len / 1000:.1f}/{lens.sum() / 1000:.1f} m")
        lines += [f"施作中 {n_wip} 個：{'、'.join(wip[:8])}{' …' if len(wip) > 8 else ''}",
                  f"可開挖 {len(ready)} 個：{'、'.join(ready[:8])}{' …' if len(ready) > 8 else ''}"]
        if cyc:
            lines.append(f"平均循環 {pd.DataFrame(cyc)['循環(小時)'].mean() / 24:.1f} 天/單元")
        with st.spinner("繪製中..."):
            try:
                pdf, png = build_wall_pdf(panels, info, stages, title, lines, get_cjk_font())
                st.session_state[f"dw_pdf_{site_id}"] = (pdf, png, f"{site_id}_連續壁_{now:%Y%m%d}.pdf")
            except Exception as e:
                st.error(f"PDF 產生失敗：{e}")
    out = st.session_state.get(f"dw_pdf_{site_id}")
    if out:
        st.image(out[1], width="stretch")
        st.download_button("🔴 下載 PDF", out[0], out[2], type="primary", key=f"dw_pdf_dl_{site_id}")

    # ---------- 紀錄 / 刪除 ----------
    with st.expander("🗂️ 施工紀錄 / 刪除登錯的紀錄"):
        if recs.empty:
            st.caption("目前沒有紀錄。")
        else:
            show = recs.copy()
            show["_o"] = show["單元"].map(order).fillna(1e9)
            show = show.sort_values(["完成時間"], ascending=False).drop(columns="_o")
            st.dataframe(show, hide_index=True, width="stretch")
            opts = [f"{r['單元']}｜{r['工序']}｜{r['完成時間']}" for _, r in show.iterrows()]
            dels = st.multiselect("選擇要刪除的紀錄", opts, key=f"dw_del_{site_id}")
            conf = st.checkbox("我確認要刪除 (無法復原)", key=f"dw_delc_{site_id}")
            if st.button("🗑️ 刪除", disabled=not (dels and conf), key=f"dw_delb_{site_id}"):
                keys = set(dels)
                keep = recs[[f"{r['單元']}｜{r['工序']}｜{r['完成時間']}" not in keys for _, r in recs.iterrows()]]
                if demo_mode:
                    st.session_state[lk]["recs"] = keep.reset_index(drop=True)
                else:
                    delete_records(ss, get_ws, site_id, keep)
                st.success(f"✅ 已刪除 {len(dels)} 筆"); st.rerun()

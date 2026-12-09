"""PDF 報表排版：智慧自動排版 + 拖曳排版編輯器

座標系統：所有位置都用「整張圖的比例 (0~1)」，原點在左上角 (跟螢幕一樣)，
x 往右、y 往下。畫 PDF 時再轉成 matplotlib 的左下角原點。

layout = { 元素id: {"x":..., "y":..., "w":..., "h":...}, ... }
元素 id：
    title   大標題        info    資訊區         legend  圖例
    note_r  右側主標題    note_l  左側副標題
    map_main 全區圖       map_a   A機局部圖      map_b   B機局部圖
"""
import io
import base64

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D

FIG_W, FIG_H = 24.0, 16.0           # PDF 基準尺寸 (英吋)，實際會再乘上 fig_scale
FIG_ASPECT = FIG_W / FIG_H          # 1.5
MARGIN = 0.015                      # 四周留白 (比例)
GRID_X, GRID_Y = 180, 120           # 自動排版用的空間網格
PREVIEW_PX = 3000                   # 拖曳預覽整張圖的像素寬 (約螢幕寬 1500px × 2 倍高解析度)

TEXT_IDS = ["title", "info", "legend", "note_r", "note_l"]
LABELS = {
    "title": "大標題", "info": "資訊區", "legend": "圖例",
    "note_r": "右側主標題", "note_l": "左側副標題",
    "map_main": "全區圖", "map_a": "A機局部圖", "map_b": "B機局部圖",
}


def map_ids_for(has_a, has_b):
    if has_a and has_b:
        return ["map_a", "map_b"]
    if has_a:
        return ["map_a"]
    if has_b:
        return ["map_b"]
    return ["map_main"]


def layout_mode(has_a, has_b):
    return {(False, False): "main", (True, False): "a", (False, True): "b", (True, True): "ab"}[(bool(has_a), bool(has_b))]


# ------------------------------------------------------------------
# 文字 / 圖例：畫成透明 PNG，同時量出實際大小
# ------------------------------------------------------------------
def legend_handles(legend_items, marker_size):
    """legend_items: [(label, color, hollow_bool)], 另可用 ("__boundary__", color, None) 表示邊界線"""
    handles, labels = [], []
    ms = max(float(marker_size), 1.0) ** 0.5
    for label, color, hollow in legend_items:
        if label == "__boundary__":
            handles.append(Line2D([], [], color=color, lw=2))
            labels.append("開挖邊界")
        elif hollow:
            handles.append(Line2D([], [], marker="o", linestyle="", markersize=ms,
                                  markerfacecolor="none", markeredgecolor=color, markeredgewidth=1.5))
            labels.append(label)
        else:
            handles.append(Line2D([], [], marker="o", linestyle="", markersize=ms,
                                  markerfacecolor=color, markeredgecolor=color))
            labels.append(label)
    return handles, labels


def draw_text_element(fig, elem_id, spec, x, y_top_left, fig_scale, marker_size=180):
    """在 fig 上畫一個文字類元素，(x, y) 是左上角 (左上原點的比例座標)"""
    my = 1.0 - y_top_left
    if elem_id == "legend":
        handles, labels = legend_handles(spec, marker_size)
        if not handles:
            return None
        return fig.legend(handles, labels, loc="upper left", bbox_to_anchor=(x, my),
                          bbox_transform=fig.transFigure, borderaxespad=0.0,
                          fontsize=28 * fig_scale, markerscale=1.5)
    text, size, bold, linespacing = spec
    if not str(text).strip():
        return None
    return fig.text(x, my, text, fontsize=size * fig_scale, fontweight="bold" if bold else "normal",
                    linespacing=linespacing, ha="left", va="top")


def render_text_png(elem_id, spec, fig_scale, marker_size=180, font_name=None, dpi=None):
    """回傳 (png_bytes, w比例, h比例)；內容是空的就回傳 None"""
    if font_name:
        plt.rcParams["font.family"] = font_name
    fw, fh = FIG_W * fig_scale, FIG_H * fig_scale
    fig = plt.figure(figsize=(fw, fh))
    try:
        artist = draw_text_element(fig, elem_id, spec, 0.0, 0.0, fig_scale, marker_size)
        if artist is None:
            return None
        fig.canvas.draw()
        bb = artist.get_window_extent(fig.canvas.get_renderer())
        w = bb.width / fig.dpi / fw
        h = bb.height / fig.dpi / fh
        buf = io.BytesIO()
        # 預覽畫布約 1500px 寬，乘 2 給高解析度螢幕；跟 fig_scale 無關，換算成每英吋點數
        if dpi is None:
            dpi = PREVIEW_PX / fw
        fig.savefig(buf, format="png", dpi=dpi, transparent=True, bbox_inches="tight", pad_inches=0)
        return buf.getvalue(), float(w), float(h)
    finally:
        plt.close(fig)


def render_map_png(draw_fn, box_w, box_h, fig_scale, font_name=None, px_width=None):
    """把一張樁位圖畫成 PNG (給拖曳編輯器預覽用)。draw_fn(ax) 由主程式提供。"""
    if font_name:
        plt.rcParams["font.family"] = font_name
    w_in = max(box_w * FIG_W * fig_scale, 0.5)
    h_in = max(box_h * FIG_H * fig_scale, 0.5)
    fig = plt.figure(figsize=(w_in, h_in))
    try:
        ax = fig.add_axes([0, 0, 1, 1])
        draw_fn(ax)
        buf = io.BytesIO()
        if px_width is None:
            px_width = min(max(box_w * PREVIEW_PX, 600), PREVIEW_PX)
        fig.savefig(buf, format="png", dpi=max(px_width / w_in, 4), transparent=True)
        return buf.getvalue()
    finally:
        plt.close(fig)


# ------------------------------------------------------------------
# 智慧自動排版
# ------------------------------------------------------------------
def _fit_maps(map_specs, x0, y0, x1, y1, cap_h):
    """把 1~2 張圖依原始長寬比放到最大，靠右對齊。回傳 {id: box}"""
    ids = list(map_specs.keys())
    W, H = x1 - x0, y1 - y0
    gap = 0.02
    k = FIG_ASPECT  # 比例座標 w/h 轉實際長寬比要乘 1.5
    if len(ids) == 1:
        a = map_specs[ids[0]]["aspect"]
        c = cap_h.get(ids[0], 0.0)
        h_av = H - c
        hm = min(h_av, W * k / a)
        wm = a * hm / k
        return {ids[0]: {"x": x1 - wm, "y": y0 + (h_av - hm) / 2, "w": wm, "h": hm}}

    ia, ib = ids
    aa, ab = map_specs[ia]["aspect"], map_specs[ib]["aspect"]
    ca, cb = cap_h.get(ia, 0.0), cap_h.get(ib, 0.0)
    # 方案 1：左右並排 (同高度)
    h_av = H - max(ca, cb)
    hs = max(min(h_av, (W - gap) * k / (aa + ab)), 0.01)
    wa, wb = aa * hs / k, ab * hs / k
    side = {
        ia: {"x": x1 - wa - gap - wb, "y": y0 + (h_av - hs) / 2, "w": wa, "h": hs},
        ib: {"x": x1 - wb, "y": y0 + (h_av - hs) / 2, "w": wb, "h": hs},
    }
    side_area = wa * hs + wb * hs
    # 方案 2：上下疊放 (同寬度)
    wm = max(min(W, (H - ca - cb - gap) / (k / aa + k / ab)), 0.01)
    ha, hb = wm * k / aa, wm * k / ab
    stack = {
        ia: {"x": x1 - wm, "y": y0, "w": wm, "h": ha},
        ib: {"x": x1 - wm, "y": y0 + ha + ca + gap, "w": wm, "h": hb},
    }
    stack_area = wm * ha + wm * hb
    return side if side_area >= stack_area else stack


def _cells(v, n):
    return int(np.clip(np.floor(v * n), 0, n - 1))


class _Grid:
    def __init__(self):
        self.occ = np.zeros((GRID_Y, GRID_X), dtype=np.int32)

    def mark_rect(self, b, pad=0.0):
        xa = _cells(b["x"] - pad, GRID_X); xb = _cells(b["x"] + b["w"] + pad, GRID_X)
        ya = _cells(b["y"] - pad, GRID_Y); yb = _cells(b["y"] + b["h"] + pad, GRID_Y)
        self.occ[ya:yb + 1, xa:xb + 1] = 1

    def mark_points(self, fx, fy, r):
        if len(fx) == 0:
            return
        ix = np.clip(np.floor(np.asarray(fx) * GRID_X).astype(int), 0, GRID_X - 1)
        iy = np.clip(np.floor(np.asarray(fy) * GRID_Y).astype(int), 0, GRID_Y - 1)
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                self.occ[np.clip(iy + dy, 0, GRID_Y - 1), np.clip(ix + dx, 0, GRID_X - 1)] = 1

    def find_spot(self, w, h, target_x, target_y):
        """找一個放得下 (w,h) 且最靠近目標左上角的空位；找不到回傳 None"""
        cw = int(np.ceil(w * GRID_X)) + 2   # +2 = 左右各留一格
        ch = int(np.ceil(h * GRID_Y)) + 2
        m_x, m_y = _cells(MARGIN, GRID_X), _cells(MARGIN, GRID_Y)
        if cw > GRID_X - 2 * m_x or ch > GRID_Y - 2 * m_y:
            return None
        S = np.zeros((GRID_Y + 1, GRID_X + 1), dtype=np.int64)
        S[1:, 1:] = self.occ.cumsum(0).cumsum(1)
        ys = np.arange(m_y, GRID_Y - m_y - ch + 1)
        xs = np.arange(m_x, GRID_X - m_x - cw + 1)
        if len(ys) == 0 or len(xs) == 0:
            return None
        Y, X = np.meshgrid(ys, xs, indexing="ij")
        tot = S[Y + ch, X + cw] - S[Y, X + cw] - S[Y + ch, X] + S[Y, X]
        free = tot == 0
        if not free.any():
            return None
        px = (X + 1) / GRID_X
        py = (Y + 1) / GRID_Y
        dist = np.hypot((px - target_x) * FIG_ASPECT, py - target_y)
        dist[~free] = np.inf
        k = np.unravel_index(np.argmin(dist), dist.shape)
        return float(px[k]), float(py[k])


def auto_layout(text_sizes, map_specs):
    """
    text_sizes: {id: (w, h)}  只放有內容的文字元素 (title/info/legend/note_r/note_l)
    map_specs: {map_id: {"aspect": 資料寬/高,
                         "pts": Nx2 (0~1, y 往上) 所有樁,
                         "hot": Nx2 今日樁 (有標籤，要多留空間),
                         "line": Nx2 邊界取樣點,
                         "cap": 圖下方標題高度 (比例)}}
    """
    layout = {}
    m = MARGIN
    tw, th = text_sizes.get("title", (0.0, 0.0))
    if "title" in text_sizes:
        layout["title"] = {"x": m, "y": m, "w": tw, "h": th}
    top = m + th + 0.012 if "title" in text_sizes else m
    cap_h = {k: v.get("cap", 0.0) for k, v in map_specs.items()}

    side_ids = [i for i in ["info", "legend"] if i in text_sizes]
    col_w = max([text_sizes[i][0] for i in side_ids] + [0.0]) + 0.02

    for attempt in range(3):
        # attempt 0：圖盡量放大，文字塞進圖裡的空白處
        # attempt 1：左邊讓出一欄給資訊區/圖例
        # attempt 2：再縮一點
        x0 = m if attempt == 0 else m + col_w * (1.0 if attempt == 1 else 1.15)
        maps = _fit_maps(map_specs, x0, top, 1 - m, 1 - m, cap_h)
        grid = _Grid()
        if "title" in layout:
            grid.mark_rect(layout["title"], pad=0.005)
        for mid, b in maps.items():
            spec = map_specs[mid]
            for key, r in (("pts", 1), ("hot", 4), ("line", 0)):
                arr = spec.get(key)
                if arr is None or len(arr) == 0:
                    continue
                arr = np.asarray(arr, dtype=float)
                grid.mark_points(b["x"] + arr[:, 0] * b["w"], b["y"] + (1 - arr[:, 1]) * b["h"], r)
            if cap_h.get(mid, 0) > 0:
                grid.mark_rect({"x": b["x"], "y": b["y"] + b["h"], "w": b["w"], "h": cap_h[mid]}, pad=0.003)

        placed, ok = {}, True
        targets = {
            "info": lambda w, h: (m, top),
            "legend": lambda w, h: (m, 1 - m - h),
            "note_r": lambda w, h: (1 - m - w, top),
            "note_l": lambda w, h: (m, 0.5 - h / 2),
        }
        for tid in ["info", "legend", "note_r", "note_l"]:
            if tid not in text_sizes:
                continue
            w, h = text_sizes[tid]
            tx, ty = targets[tid](w, h)
            spot = grid.find_spot(w, h, tx, ty)
            if spot is None:
                if tid in ("info", "legend"):
                    ok = False
                    break
                spot = (min(max(tx, m), 1 - m - w), min(max(ty, m), 1 - m - h))
            b = {"x": spot[0], "y": spot[1], "w": w, "h": h}
            placed[tid] = b
            grid.mark_rect(b, pad=0.006)
        if ok or attempt == 2:
            if not ok:  # 最後一次還是放不下：資訊區/圖例直接擺在左欄
                for tid in ["info", "legend", "note_r", "note_l"]:
                    if tid in text_sizes and tid not in placed:
                        w, h = text_sizes[tid]
                        tx, ty = targets[tid](w, h)
                        placed[tid] = {"x": tx, "y": ty, "w": w, "h": h}
            layout.update(maps)
            layout.update(placed)
            return layout
    return layout


def merge_layout(manual, auto, present_ids):
    """手動排版裡沒有的元素 (例如剛填了副標題) 用自動排版補上；
    文字元素的寬高一律用最新量測值 (字變多時框也跟著變)。"""
    out = {}
    for eid in present_ids:
        a = auto.get(eid)
        mm = manual.get(eid) if manual else None
        if mm is None:
            if a is not None:
                out[eid] = dict(a)
            continue
        b = {"x": float(mm["x"]), "y": float(mm["y"]), "w": float(mm.get("w", 0)), "h": float(mm.get("h", 0))}
        if eid in TEXT_IDS and a is not None:
            b["w"], b["h"] = a["w"], a["h"]
        out[eid] = b
    return out


# ------------------------------------------------------------------
# 拖曳排版編輯器 (Streamlit components v2)
# ------------------------------------------------------------------
_EDITOR_CSS = """
.pl-wrap { width: 100%; font-family: sans-serif; }
.pl-canvas { position: relative; width: 100%; background: #fff; border: 1px solid #ccc;
             box-shadow: 0 1px 4px rgba(0,0,0,.15); overflow: hidden; touch-action: none; user-select: none; }
.pl-item { position: absolute; box-sizing: border-box; border: 1.5px dashed rgba(30,110,220,.55);
           cursor: move; background: rgba(30,110,220,.03); }
.pl-item { z-index: 2; }
.pl-item.map { border-color: rgba(220,90,30,.6); background: rgba(220,90,30,.03); z-index: 1; }
.pl-item:hover, .pl-item.active { border-style: solid; border-width: 2px; }
.pl-item.active { z-index: 50; }
.pl-item img { width: 100%; height: 100%; object-fit: contain; pointer-events: none; display: block; }
.pl-tag { position: absolute; left: -1px; top: -16px; font-size: 11px; line-height: 15px; padding: 0 5px;
          background: rgba(30,110,220,.85); color: #fff; border-radius: 3px 3px 0 0; white-space: nowrap;
          pointer-events: none; }
.pl-item.map .pl-tag { background: rgba(220,90,30,.9); }
.pl-cap { position: absolute; left: 0; right: 0; text-align: center; font-weight: bold; color: #222;
          pointer-events: none; white-space: nowrap; }
.pl-handle { position: absolute; right: -7px; bottom: -7px; width: 14px; height: 14px; background: #dc5a1e;
             border: 2px solid #fff; border-radius: 50%; cursor: nwse-resize; box-shadow: 0 0 2px rgba(0,0,0,.5); }
.pl-hint { font-size: 12px; color: #666; margin-top: 4px; }
"""

_EDITOR_JS = """
export default function(component) {
  const { data, parentElement, setTriggerValue } = component;
  if (!data) return;
  let wrap = parentElement.querySelector('.pl-wrap');
  if (!wrap) { wrap = document.createElement('div'); wrap.className = 'pl-wrap'; parentElement.appendChild(wrap); }
  wrap.innerHTML = '';
  const canvas = document.createElement('div'); canvas.className = 'pl-canvas';
  wrap.appendChild(canvas);
  const hint = document.createElement('div'); hint.className = 'pl-hint';
  hint.textContent = '拖曳框框移動位置；圖面右下角的橘色圓點可以縮放。放開滑鼠就會套用。';
  wrap.appendChild(hint);

  const aspect = data.aspect || 1.5;
  const W = () => canvas.clientWidth || 800;
  const setH = () => { canvas.style.height = (W() / aspect) + 'px'; };
  setH();

  const state = {};
  const els = {};
  const clamp = (v, lo, hi) => Math.min(Math.max(v, lo), hi);

  function place(id) {
    const b = state[id], el = els[id], w = W(), h = W() / aspect;
    el.style.left = (b.x * w) + 'px'; el.style.top = (b.y * h) + 'px';
    el.style.width = (b.w * w) + 'px'; el.style.height = (b.h * h) + 'px';
    const cap = el.querySelector('.pl-cap');
    if (cap) { cap.style.top = (b.h * h + 2) + 'px'; cap.style.fontSize = Math.max(9, (data.cap_pt || 60) / 72 * w / 24) + 'px'; }
  }
  function send() {
    const out = {};
    for (const id in state) out[id] = { x: state[id].x, y: state[id].y, w: state[id].w, h: state[id].h };
    setTriggerValue('changed', out);
  }

  (data.items || []).forEach((it) => {
    state[it.id] = { x: it.x, y: it.y, w: it.w, h: it.h };
    const el = document.createElement('div');
    el.className = 'pl-item' + (it.kind === 'map' ? ' map' : '');
    if (it.img) { const img = document.createElement('img'); img.src = 'data:image/png;base64,' + it.img; el.appendChild(img); }
    const tag = document.createElement('div'); tag.className = 'pl-tag'; tag.textContent = it.label; el.appendChild(tag);
    if (it.caption) { const c = document.createElement('div'); c.className = 'pl-cap'; c.textContent = it.caption; el.appendChild(c); }
    canvas.appendChild(el); els[it.id] = el;
    place(it.id);

    el.addEventListener('pointerdown', (e) => {
      if (e.target.classList.contains('pl-handle')) return;
      e.preventDefault();
      el.setPointerCapture(e.pointerId); el.classList.add('active');
      const sx = e.clientX, sy = e.clientY, b0 = { ...state[it.id] };
      const w = W(), h = W() / aspect;
      const move = (m) => {
        const b = state[it.id];
        b.x = clamp(b0.x + (m.clientX - sx) / w, 0, Math.max(0, 1 - b.w));
        b.y = clamp(b0.y + (m.clientY - sy) / h, 0, Math.max(0, 1 - b.h));
        place(it.id);
      };
      const up = () => {
        el.removeEventListener('pointermove', move); el.removeEventListener('pointerup', up);
        el.classList.remove('active');
        if (state[it.id].x !== b0.x || state[it.id].y !== b0.y) send();
      };
      el.addEventListener('pointermove', move); el.addEventListener('pointerup', up);
    });

    if (it.resizable) {
      const hd = document.createElement('div'); hd.className = 'pl-handle'; el.appendChild(hd);
      hd.addEventListener('pointerdown', (e) => {
        e.preventDefault(); e.stopPropagation();
        hd.setPointerCapture(e.pointerId); el.classList.add('active');
        const sx = e.clientX, b0 = { ...state[it.id] };
        const w = W(), ratio = b0.h / b0.w;
        const move = (m) => {
          const b = state[it.id];
          b.w = clamp(b0.w + (m.clientX - sx) / w, 0.08, Math.min(1 - b0.x, (1 - b0.y) / ratio));
          b.h = b.w * ratio;
          place(it.id);
        };
        const up = () => {
          hd.removeEventListener('pointermove', move); hd.removeEventListener('pointerup', up);
          el.classList.remove('active');
          if (state[it.id].w !== b0.w) send();
        };
        hd.addEventListener('pointermove', move); hd.addEventListener('pointerup', up);
      });
    }
  });

  if (typeof ResizeObserver !== 'undefined') {
    const ro = new ResizeObserver(() => { setH(); for (const id in state) place(id); });
    ro.observe(canvas);
    return () => ro.disconnect();
  }
}
"""

_editor = None


def layout_editor(items, key, on_change, cap_pt=60.0):
    """items: [{id,label,kind:'map'|'text',x,y,w,h,img(base64),caption,resizable}]"""
    global _editor
    if _editor is None:
        import streamlit as st
        _editor = st.components.v2.component("pile_pdf_layout_editor", css=_EDITOR_CSS, js=_EDITOR_JS)
    return _editor(data={"aspect": FIG_ASPECT, "items": items, "cap_pt": cap_pt},
                   key=key, on_changed_change=on_change)


def b64(png_bytes):
    return base64.b64encode(png_bytes).decode("ascii") if png_bytes else ""

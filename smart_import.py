"""一鍵匯入樁位圖：上傳一個 (或幾個) 檔案，自動判斷格式、找出樁位與樁號、開挖邊界。

支援格式
    .csv / .xlsx / .xls   樁位座標表 (樁號、X、Y；TWD97 的 E/N 也可以)、或 AutoCAD「資料萃取」匯出的表
    .dxf                  自動找出「哪一種符號是樁」(圖塊 / 圓 / 點 / 小矩形) 並配對旁邊的樁號文字
    .dwg                  主機上有 dwg2dxf (LibreDWG) 或 ODA File Converter 時自動轉 DXF，否則提示另存 DXF
    .pdf                  CAD 直接輸出的向量 PDF (掃描檔不行)
    .ifc                  BIM 模型裡的 IfcPile

主要入口
    feats = extract_features(filename, data)        # 讀檔，抽出文字 / 符號群組 / 多段線 (可快取)
    result = assemble(feats_list, choices)          # 依自動判斷或使用者指定的選項，組出樁位表與邊界
"""
import io
import json
import os
import re
import shutil
import subprocess
import tempfile

import numpy as np
import pandas as pd

LABEL_RE = re.compile(r"^([A-Z]{1,4})[-_]?(\d{1,5})([A-Z]?)$")
NUM_RE = re.compile(r"^(\d{1,4})$")
BOUNDARY_KEYWORDS = ["邊界", "開挖", "擋土", "連續壁", "地界", "基地", "BOUNDARY", "EXCAV", "OUTLINE", "DW", "SHEET"]

PILE_COLUMNS = ["樁號", "X", "Y", "數字"]


class ImportErrorFriendly(Exception):
    """可以直接顯示給使用者看的錯誤訊息"""


# ======================================================================
# 共用小工具
# ======================================================================
def _clean_text(s):
    s = str(s or "")
    s = re.sub(r"\\[A-Za-z][^;\\]*;", "", s)   # MTEXT 格式碼 \fArial; \H2.5; ...
    s = s.replace("{", "").replace("}", "").replace("\\P", "\n")
    return s


def _label_key(t):
    """回傳 (群組名稱, 正規化後的樁號)；不像樁號就回傳 None"""
    t = re.sub(r"\s+", "", str(t)).upper()
    m = LABEL_RE.match(t)
    if m:
        return m.group(1), t
    m = NUM_RE.match(t)
    if m:
        return "#", t
    return None


def _num_of(label):
    m = re.search(r"(\d+)", str(label))
    return int(m.group(1)) if m else 0


def _nn_spacing(pts):
    """點和點之間「最近鄰距離」的中位數 (估計樁距)"""
    pts = np.asarray(pts, dtype=float)
    n = len(pts)
    if n < 2:
        return 0.0
    if n > 3000:
        pts = pts[np.random.default_rng(0).choice(n, 3000, replace=False)]
        n = len(pts)
    best = np.full(n, np.inf)
    step = 1000
    for i in range(0, n, step):
        d = np.hypot(pts[i:i + step, None, 0] - pts[None, :, 0], pts[i:i + step, None, 1] - pts[None, :, 1])
        idx = np.arange(i, min(i + step, n))
        d[np.arange(len(idx)), idx] = np.inf
        best[i:i + step] = d.min(axis=1)
    best = best[np.isfinite(best) & (best > 0)]
    return float(np.median(best)) if len(best) else 0.0


def _greedy_match(sym_pts, lab_pts, radius):
    """每個符號配一個最近的樁號文字 (一對一)，回傳 {符號index: 文字index}"""
    sym_pts = np.asarray(sym_pts, dtype=float)
    lab_pts = np.asarray(lab_pts, dtype=float)
    if len(sym_pts) == 0 or len(lab_pts) == 0:
        return {}
    k = min(4, len(lab_pts))
    pairs = []
    step = 800
    for i in range(0, len(sym_pts), step):
        d = np.hypot(sym_pts[i:i + step, None, 0] - lab_pts[None, :, 0], sym_pts[i:i + step, None, 1] - lab_pts[None, :, 1])
        nearest = np.argsort(d, axis=1)[:, :k]
        for r in range(d.shape[0]):
            for j in nearest[r]:
                if d[r, j] <= radius:
                    pairs.append((d[r, j], i + r, int(j)))
    pairs.sort()
    used_s, used_l, out = set(), set(), {}
    for dist, si, lj in pairs:
        if si in used_s or lj in used_l:
            continue
        used_s.add(si); used_l.add(lj); out[si] = lj
    return out


def _label_offset(sym_pts, lab_pts):
    """估計「樁號文字通常寫在樁的哪個方向」(例如右上方 350mm)。
    用互為最近的 符號-文字 配對，取位移向量的中位數；之後先把文字移回去再配對，
    就不會因為文字比較靠近隔壁那支樁而配錯。"""
    sym_pts = np.asarray(sym_pts, float); lab_pts = np.asarray(lab_pts, float)
    if len(sym_pts) < 3 or len(lab_pts) < 3:
        return np.zeros(2)
    s = sym_pts if len(sym_pts) <= 3000 else sym_pts[np.random.default_rng(0).choice(len(sym_pts), 3000, replace=False)]
    l = lab_pts if len(lab_pts) <= 3000 else lab_pts[np.random.default_rng(1).choice(len(lab_pts), 3000, replace=False)]
    d = np.hypot(s[:, None, 0] - l[None, :, 0], s[:, None, 1] - l[None, :, 1])
    s2l = d.argmin(axis=1); l2s = d.argmin(axis=0)
    mutual = [(i, j) for i, j in enumerate(s2l) if l2s[j] == i]
    if len(mutual) < 3:
        return np.zeros(2)
    vec = np.array([l[j] - s[i] for i, j in mutual])
    off = np.median(vec, axis=0)
    # 位移要夠一致才採用 (大部分文字都在同一個方向)
    spread = np.median(np.hypot(vec[:, 0] - off[0], vec[:, 1] - off[1]))
    return off if spread < 0.5 * np.hypot(*off) else np.zeros(2)


def _empty_feats(kind, name):
    return {
        "kind": kind, "name": name,
        "texts": pd.DataFrame(columns=["X", "Y", "text"]),
        "symbols": {},        # key -> {"desc", "pts": Nx2, "labels": list|None}
        "polys": [],          # [{"layer", "pts": [(x,y)...], "closed"}]
        "table": None,        # 已經是樁位表 (CSV/IFC) 時直接放這裡
        "boundary_only": False,
        "notes": [],
    }


# ======================================================================
# 1) 表格：CSV / Excel
# ======================================================================
NAME_KEYS = ["樁號", "樁名", "編號", "點號", "點名", "名稱", "內容", "單元", "NO", "NAME", "ID", "PILE", "POINT", "LABEL", "TAG"]


def _axis_of(col):
    raw = re.sub(r"\s+", "", str(col)).upper()
    if not raw:
        return None
    inner = re.findall(r"[\(（\[]([^\)）\]]*)[\)）\]]", raw)
    stripped = re.sub(r"[\(（\[][^\)）\]]*[\)）\]]", "", raw)
    for c in [raw, stripped] + inner:
        a = _axis_of_one(c)
        if a:
            return a
    return None


def _axis_of_one(c):
    if not c:
        return None
    if c in ("X", "E", "EAST", "EASTING", "X座標", "E座標", "位置X", "東距", "橫座標") or c.startswith("X(") or c.startswith("E(") \
            or "東" in c or re.search(r"(^|[^A-Z])X$", c):
        return "x"
    if c in ("Y", "N", "NORTH", "NORTHING", "Y座標", "N座標", "位置Y", "北距", "縱座標") or c.startswith("Y(") or c.startswith("N(") \
            or "北" in c or re.search(r"(^|[^A-Z])Y$", c):
        return "y"
    return None


def _is_name_col(col):
    c = re.sub(r"\s+", "", str(col)).upper()
    return any(k in c for k in NAME_KEYS)


def _read_raw_table(name, data):
    ext = os.path.splitext(name)[1].lower()
    if ext in (".xlsx", ".xlsm", ".xls"):
        try:
            sheets = pd.read_excel(io.BytesIO(data), header=None, sheet_name=None)
        except ImportError:
            raise ImportErrorFriendly("讀不了舊版 .xls 檔，請在 Excel 另存成 .xlsx 或 .csv 再上傳。")
        # 挑最像座標表的工作表 (數字最多的那張)
        best, best_n = None, -1
        for _, df in sheets.items():
            n = pd.to_numeric(df.stack(), errors="coerce").notna().sum() if not df.empty else 0
            if n > best_n:
                best, best_n = df, n
        return best if best is not None else pd.DataFrame()
    for enc in ("utf-8-sig", "cp950", "big5", "utf-16"):
        try:
            return pd.read_csv(io.BytesIO(data), header=None, encoding=enc, sep=None, engine="python",
                               skip_blank_lines=True, on_bad_lines="skip")
        except Exception:
            continue
    raise ImportErrorFriendly("讀不了這個 CSV，請確認是文字格式的 CSV (逗號或 Tab 分隔)。")


def _table_features(name, data):
    feats = _empty_feats("table", name)
    raw = _read_raw_table(name, data)
    if raw is None or raw.empty:
        raise ImportErrorFriendly(f"{name}：表格是空的。")
    raw = raw.dropna(how="all").dropna(axis=1, how="all").reset_index(drop=True)

    # 找表頭列：前 30 列裡，同時有 X 類、Y 類欄名的那一列
    header_row = None
    for i in range(min(30, len(raw))):
        cells = [str(v) for v in raw.iloc[i].tolist()]
        axes = [_axis_of(c) for c in cells]
        if "x" in axes and "y" in axes:
            header_row = i
            break
    if header_row is not None:
        df = raw.iloc[header_row + 1:].copy()
        df.columns = [str(c).strip() for c in raw.iloc[header_row].tolist()]
    else:
        df = raw.copy()
        df.columns = [f"欄{i+1}" for i in range(df.shape[1])]
    df = df.reset_index(drop=True)
    cols = list(df.columns)

    # --- AutoCAD 資料萃取表 (名稱 / 內容 / 位置 X / 位置 Y)：當成圖面處理 ---
    norm = {re.sub(r"\s+", "", c): c for c in cols}
    if "名稱" in norm and "位置X" in norm and "位置Y" in norm:
        cn, cx, cy = norm["名稱"], norm["位置X"], norm["位置Y"]
        ct = norm.get("內容")
        df[cx] = pd.to_numeric(df[cx], errors="coerce"); df[cy] = pd.to_numeric(df[cy], errors="coerce")
        df = df.dropna(subset=[cx, cy])
        is_text = df[cn].astype(str).isin(["文字", "多行文字", "TEXT", "MTEXT", "Text", "MText"])
        if ct is not None:
            t = df[is_text & df[ct].notna()]
            rows = []
            for _, r in t.iterrows():
                for line in _clean_text(r[ct]).split("\n"):
                    if line.strip():
                        rows.append((float(r[cx]), float(r[cy]), line.strip()))
            feats["texts"] = pd.DataFrame(rows, columns=["X", "Y", "text"])
        sym = df[~is_text]
        for bname, g in sym.groupby(sym[cn].astype(str)):
            if len(g) >= 3:
                feats["symbols"][f"圖塊:{bname}"] = {"desc": f"圖塊「{bname}」", "pts": g[[cx, cy]].to_numpy(float), "labels": None}
        if not feats["symbols"]:
            # 只有文字沒有符號 → 舊版「排樁座標.csv」：依樁號順序連成開挖邊界
            feats["boundary_only"] = True
            lab = feats["texts"].copy()
            lab["key"] = lab["text"].map(_label_key)
            lab = lab[lab["key"].notna()]
            if not lab.empty:
                lab["n"] = lab["text"].map(_num_of)
                lab = lab.sort_values("n")
                feats["polys"].append({"layer": f"{name} (依樁號順序連線)", "pts": list(zip(lab["X"], lab["Y"])), "closed": True})
            feats["notes"].append(f"{name}：只有文字沒有樁位符號，當成開挖邊界 (依樁號順序連線)。")
        return feats

    # --- 一般座標表 ---
    xcols = [c for c in cols if _axis_of(c) == "x"]
    ycols = [c for c in cols if _axis_of(c) == "y"]
    namecol = next((c for c in cols if _is_name_col(c) and _axis_of(c) is None), None)
    if not xcols or not ycols:
        # 沒有表頭：數字最多的兩欄當 X、Y，第一個「像樁號」的文字欄當樁號
        numeric = [c for c in cols if pd.to_numeric(df[c], errors="coerce").notna().mean() > 0.8]
        if len(numeric) < 2:
            raise ImportErrorFriendly(f"{name}：找不到 X、Y 座標欄位。請確認表格有「樁號、X、Y」三欄。")
        xcols, ycols = [numeric[0]], [numeric[1]]
        for c in cols:
            if c in numeric:
                continue
            if df[c].astype(str).map(_label_key).notna().mean() > 0.5:
                namecol = c
                break
        feats["notes"].append(f"{name}：沒有表頭，判斷「{xcols[0]}」是 X、「{ycols[0]}」是 Y。")
    X = pd.concat([pd.to_numeric(df[c], errors="coerce") for c in xcols], axis=1).mean(axis=1)   # 連續壁兩端點 → 取中點
    Y = pd.concat([pd.to_numeric(df[c], errors="coerce") for c in ycols], axis=1).mean(axis=1)
    if len(xcols) > 1:
        feats["notes"].append(f"{name}：有 {len(xcols)} 組座標 (例如連續壁單元兩端)，取中點當位置。")
    labels = df[namecol].astype(str).str.strip().str.upper().str.replace(r"\s+", "", regex=True) if namecol else pd.Series([""] * len(df))
    tab = pd.DataFrame({"樁號": labels.values, "X": X.values, "Y": Y.values}).dropna(subset=["X", "Y"])
    tab = tab[tab["樁號"].ne("NAN")]

    # TWD97 常見：X 欄放的是 N (約 2,4xx,xxx~2,8xx,xxx)，Y 欄放 E → 自動對調
    if len(tab):
        mx, my = tab["X"].median(), tab["Y"].median()
        if 2.3e6 < mx < 2.9e6 and 1.0e5 < my < 4.0e5 or 2.3e9 < mx < 2.9e9 and 1.0e8 < my < 4.0e8:
            tab["X"], tab["Y"] = tab["Y"].values, tab["X"].values
            feats["notes"].append(f"{name}：X 欄看起來是北距 (N)，已自動和 Y 對調成 E/N。")
    feats["table"] = tab.reset_index(drop=True)
    if not namecol:
        feats["notes"].append(f"{name}：沒有樁號欄，會自動編號。")
    return feats


# ======================================================================
# 2) DXF / DWG
# ======================================================================
def _dwg_to_dxf(data):
    exe = shutil.which("dwg2dxf")
    oda = shutil.which("ODAFileConverter")
    if not exe and not oda:
        raise ImportErrorFriendly("這台主機沒有 DWG 轉檔工具。請在 AutoCAD 用「另存新檔 → DXF」(建議 2013 版本) 後上傳 DXF。")
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "in.dwg")
        with open(src, "wb") as f:
            f.write(data)
        if exe:
            dst = os.path.join(td, "out.dxf")
            subprocess.run([exe, "-y", "-o", dst, src], capture_output=True, timeout=180)
        else:
            outdir = os.path.join(td, "out"); os.makedirs(outdir)
            subprocess.run([oda, td, outdir, "ACAD2013", "DXF", "0", "1", "in.dwg"], capture_output=True, timeout=180)
            dst = os.path.join(outdir, "in.dxf")
        if not os.path.exists(dst):
            raise ImportErrorFriendly("DWG 轉 DXF 失敗，請在 AutoCAD 另存成 DXF 後上傳。")
        with open(dst, "rb") as f:
            return f.read()


def _load_dxf(data):
    import ezdxf
    from ezdxf import recover
    with tempfile.NamedTemporaryFile(suffix=".dxf", delete=False) as tmp:
        tmp.write(data)
        path = tmp.name
    try:
        try:
            return ezdxf.readfile(path)
        except Exception:
            doc, _ = recover.readfile(path)
            return doc
    finally:
        try:
            os.remove(path)
        except Exception:
            pass


LABEL_TAGS = ["編號", "樁號", "單元", "名稱", "NO", "NUM", "ID", "NAME", "TAG", "LABEL", "PILE", "PANEL"]
SEQ_TAGS = ["順序", "次序", "施工順序", "SEQ", "ORDER", "STEP"]


def _pick_attribs(attribs):
    """圖塊屬性裡挑出「編號」和「施工順序」。
    屬性名稱 (tag) 有 編號/NO 的優先當編號；有 順序/SEQ 的當施工順序，避免把順序誤當編號。"""
    items = []
    for a in attribs:
        try:
            items.append((str(a.dxf.tag).upper(), _clean_text(a.dxf.text).strip()))
        except Exception:
            continue
    seq = None
    for tag, txt in items:
        if any(k in tag for k in SEQ_TAGS):
            m = re.search(r"\d+", txt)
            if m:
                seq = int(m.group(0))
                break
    lab = None
    for tag, txt in items:
        if any(k in tag for k in LABEL_TAGS) and not any(k in tag for k in SEQ_TAGS):
            k = _label_key(txt)
            if k:
                lab = k[1]
                break
    if lab is None:
        for tag, txt in items:
            if any(k in tag for k in SEQ_TAGS):
                continue
            k = _label_key(txt)
            if k:
                lab = k[1]
                break
    return lab, seq


def _dxf_features(name, data):
    feats = _empty_feats("dxf", name)
    doc = _load_dxf(data)
    msp = doc.modelspace()

    texts, inserts, circles, points, polys = [], {}, {}, {}, []
    size_memo = {}

    def block_size(name, depth=0):
        """圖塊裡 (含巢狀圖塊) 一共有幾個圖元，用來判斷是不是「整張圖被包成圖塊」"""
        if name in size_memo:
            return size_memo[name]
        size_memo[name] = 0
        try:
            blk = doc.blocks.get(name)
        except Exception:
            blk = None
        if blk is None:
            return 0
        n = len(blk)
        if depth < 6:
            for sub in blk.query("INSERT"):
                n += block_size(sub.dxf.name, depth + 1)
        size_memo[name] = n
        return n

    def walk(entities, depth):
        for e in entities:
            try:
                t = e.dxftype()
                if t in ("TEXT", "MTEXT", "ATTRIB"):
                    content = e.plain_text() if t == "MTEXT" and hasattr(e, "plain_text") else e.dxf.text
                    ins = e.dxf.insert
                    for line in _clean_text(content).split("\n"):
                        if line.strip():
                            texts.append((ins.x, ins.y, line.strip()))
                elif t == "INSERT":
                    bname = e.dxf.name
                    # 整張圖被包成圖塊 (可能包好幾層，或外部參考)：拆開往裡面找
                    if block_size(bname) > 60 and depth < 5:
                        walk(e.virtual_entities(), depth + 1)
                        continue
                    if bname.startswith("*"):  # 匿名圖塊 (標註、填充) 不是樁
                        continue
                    ins = e.dxf.insert
                    lab, seq = _pick_attribs(getattr(e, "attribs", []) or [])
                    inserts.setdefault(bname, []).append((ins.x, ins.y, lab, seq))
                elif t == "CIRCLE":
                    c = e.dxf.center
                    key = (e.dxf.layer, round(float(e.dxf.radius), 1))
                    circles.setdefault(key, []).append((c.x, c.y))
                elif t == "POINT":
                    p = e.dxf.location
                    points.setdefault(e.dxf.layer, []).append((p.x, p.y))
                elif t == "LWPOLYLINE":
                    pts = [(float(p[0]), float(p[1])) for p in e.get_points()]
                    if len(pts) >= 2:
                        polys.append({"layer": e.dxf.layer, "pts": pts, "closed": bool(e.closed) or pts[0] == pts[-1]})
                elif t == "POLYLINE":
                    pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in e.vertices]
                    if len(pts) >= 2:
                        polys.append({"layer": e.dxf.layer, "pts": pts, "closed": bool(e.is_closed) or pts[0] == pts[-1]})
            except Exception:
                continue

    walk(msp, 0)

    feats["texts"] = pd.DataFrame(texts, columns=["X", "Y", "text"])
    for bname, lst in inserts.items():
        if len(lst) >= 3:
            arr = np.array([(x, y) for x, y, _, _ in lst], dtype=float)
            labs = [l for _, _, l, _ in lst]
            seqs = [q for _, _, _, q in lst]
            feats["symbols"][f"圖塊:{bname}"] = {
                "desc": f"圖塊「{bname}」", "pts": arr,
                "labels": labs if sum(1 for l in labs if l) >= 0.5 * len(labs) else None,
                "seqs": seqs if sum(1 for q in seqs if q is not None) >= 0.5 * len(seqs) else None,
            }
    for (layer, r), lst in circles.items():
        if len(lst) >= 3:
            feats["symbols"][f"圓:{layer}:{r}"] = {"desc": f"圖層「{layer}」上半徑 {r} 的圓", "pts": np.array(lst, float), "labels": None}
    for layer, lst in points.items():
        if len(lst) >= 3:
            feats["symbols"][f"點:{layer}"] = {"desc": f"圖層「{layer}」上的點", "pts": np.array(lst, float), "labels": None}

    # 小的封閉多段線 (方形樁、連續壁單元)：依圖層+大小分組，取中心點
    small = {}
    big = []
    for p in polys:
        a = np.array(p["pts"], float)
        w, h = float(np.ptp(a[:, 0])), float(np.ptp(a[:, 1]))
        p["diag"] = float(np.hypot(w, h))
        if p["closed"] and 3 <= len(a) <= 8:
            key = (p["layer"], round(max(w, h), -1) if max(w, h) >= 100 else round(max(w, h), 1), round(min(w, h), -1) if min(w, h) >= 100 else round(min(w, h), 1))
            small.setdefault(key, []).append((a[:, 0].mean(), a[:, 1].mean()))
        big.append(p)
    for (layer, w, h), lst in small.items():
        if len(lst) >= 3:
            feats["symbols"][f"框:{layer}:{w}x{h}"] = {"desc": f"圖層「{layer}」上 {w}×{h} 的方框 (方樁/連續壁單元)", "pts": np.array(lst, float), "labels": None}
    feats["polys"] = big
    return feats


# ======================================================================
# 3) PDF (向量圖)
# ======================================================================
def _pdf_features(name, data):
    try:
        import pymupdf as fitz
    except Exception:
        import fitz
    feats = _empty_feats("pdf", name)
    doc = fitz.open(stream=data, filetype="pdf")
    best = None
    for pno, page in enumerate(doc):
        words = page.get_text("words")
        n_lab = sum(1 for w in words if _label_key(w[4]))
        if best is None or n_lab > best[0]:
            best = (n_lab, pno)
    if best is None:
        raise ImportErrorFriendly(f"{name}：PDF 沒有任何頁面。")
    page = doc[best[1]]
    words = page.get_text("words")
    if not words:
        raise ImportErrorFriendly(f"{name}：這份 PDF 讀不到文字，可能是掃描檔 (圖片)。請改用 CAD 直接輸出的 PDF、DXF 或樁位座標表。")
    feats["texts"] = pd.DataFrame([((w[0] + w[2]) / 2, -(w[1] + w[3]) / 2, w[4]) for w in words], columns=["X", "Y", "text"])
    if len(doc) > 1:
        feats["notes"].append(f"{name}：共 {len(doc)} 頁，使用樁號最多的第 {best[1] + 1} 頁。")

    circles, boxes = {}, {}
    for d in page.get_drawings():
        items = d.get("items", [])
        r = d.get("rect")
        if r is None or not items:
            continue
        w, h = r.width, r.height
        kinds = {it[0] for it in items}
        cx, cy = (r.x0 + r.x1) / 2, -(r.y0 + r.y1) / 2
        if kinds <= {"c"} and len(items) >= 2 and w > 0 and 0.8 < w / max(h, 1e-6) < 1.25 and w < 40:
            circles.setdefault(round(w, 1), []).append((cx, cy))
        elif (kinds <= {"re"} or kinds <= {"l"} and len(items) == 4 and d.get("closePath", True)) and 0 < max(w, h) < 40:
            boxes.setdefault((round(w, 1), round(h, 1)), []).append((cx, cy))
        elif kinds & {"l"} and max(w, h) >= 40:
            pts = []
            for it in items:
                if it[0] == "l":
                    p1, p2 = it[1], it[2]
                    if not pts or (abs(pts[-1][0] - p1.x) > 1e-3 or abs(pts[-1][1] + p1.y) > 1e-3):
                        pts.append((p1.x, -p1.y))
                    pts.append((p2.x, -p2.y))
            if len(pts) >= 3:
                closed = bool(d.get("closePath")) or (abs(pts[0][0] - pts[-1][0]) < 1 and abs(pts[0][1] - pts[-1][1]) < 1)
                a = np.array(pts)
                feats["polys"].append({"layer": f"PDF 線條 (顏色 {d.get('color')})", "pts": pts, "closed": closed,
                                       "diag": float(np.hypot(np.ptp(a[:, 0]), np.ptp(a[:, 1])))})
    for r_, lst in circles.items():
        if len(lst) >= 3:
            feats["symbols"][f"圓:pdf:{r_}"] = {"desc": f"直徑 {r_}pt 的圓", "pts": np.array(lst, float), "labels": None}
    for (w, h), lst in boxes.items():
        if len(lst) >= 3:
            feats["symbols"][f"框:pdf:{w}x{h}"] = {"desc": f"{w}×{h}pt 的方框", "pts": np.array(lst, float), "labels": None}
    feats["notes"].append(f"{name}：PDF 只有圖紙座標，位置是相對的 (可以畫進度圖，但不是 TWD97 實際座標)。")
    return feats


# ======================================================================
# 4) IFC
# ======================================================================
def _ifc_features(name, data):
    try:
        import ifcopenshell
        import ifcopenshell.util.placement as up
    except Exception:
        raise ImportErrorFriendly("主機沒有安裝 ifcopenshell，請在 requirements.txt 加入 ifcopenshell。")
    feats = _empty_feats("ifc", name)
    with tempfile.NamedTemporaryFile(suffix=".ifc", delete=False) as tmp:
        tmp.write(data)
        path = tmp.name
    try:
        f = ifcopenshell.open(path)
    finally:
        try:
            os.remove(path)
        except Exception:
            pass
    elems = []
    for t in ("IfcPile", "IfcDeepFoundation"):
        try:
            elems += list(f.by_type(t))
        except Exception:
            pass
    if not elems:
        # 有些模型把樁畫成柱或一般構件，只要名稱有 樁/PILE 也收
        for t in ("IfcColumn", "IfcBuildingElementProxy", "IfcFooting"):
            try:
                elems += [e for e in f.by_type(t) if re.search(r"樁|PILE", f"{e.Name or ''}{getattr(e, 'ObjectType', '') or ''}", re.I)]
            except Exception:
                pass
    if not elems:
        raise ImportErrorFriendly(f"{name}：IFC 模型裡找不到樁 (IfcPile)。")
    seen, rows = set(), []
    for e in elems:
        if e.id() in seen:
            continue
        seen.add(e.id())
        try:
            m = up.get_local_placement(e.ObjectPlacement)
            x, y = float(m[0][3]), float(m[1][3])
        except Exception:
            continue
        lab = None
        for cand in (getattr(e, "Tag", None), e.Name):
            k = _label_key(cand or "")
            if k:
                lab = k[1]
                break
        rows.append((lab or "", x, y))
    feats["table"] = pd.DataFrame(rows, columns=["樁號", "X", "Y"])
    feats["notes"].append(f"{name}：從 IFC 讀到 {len(rows)} 支樁。")
    return feats


# ======================================================================
# 入口：讀檔抽特徵
# ======================================================================
SUPPORTED_EXT = ["dxf", "dwg", "csv", "txt", "xlsx", "xlsm", "xls", "pdf", "ifc"]


def extract_features(name, data):
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    if ext == "dwg":
        return _dxf_features(name, _dwg_to_dxf(data))
    if ext == "dxf":
        return _dxf_features(name, data)
    if ext in ("csv", "txt", "xlsx", "xlsm", "xls"):
        return _table_features(name, data)
    if ext == "pdf":
        return _pdf_features(name, data)
    if ext == "ifc":
        return _ifc_features(name, data)
    raise ImportErrorFriendly(f"{name}：不支援的檔案格式 (.{ext})。")


# ======================================================================
# 自動判斷：哪一種符號是樁、配哪一組文字、哪條線是開挖邊界
# ======================================================================
def label_groups(texts):
    """把文字依「樣式」分組，例如 P1~P262 是一組、BC1~BC6 是一組"""
    if texts is None or texts.empty:
        return {}
    keys = texts["text"].map(_label_key)
    groups = {}
    for idx, k in keys.items():
        if k:
            groups.setdefault(k[0], []).append(idx)
    return groups


def _group_display(g):
    return "純數字 (1, 2, 3…)" if g == "#" else f"{g} 開頭 ({g}1, {g}2…)"


def score_candidates(feats):
    """回傳候選清單 (依分數由高到低)。每個候選 = 一種「樁位符號 + 樁號文字」的組合"""
    texts = feats["texts"]
    groups = label_groups(texts)
    # 只試數量前 3 名的文字群組，純數字放最後 (常常是標高、尺寸)
    gorder = sorted(groups.keys(), key=lambda g: (g == "#", -len(groups[g])))[:3]
    cands = []
    for skey, sym in feats["symbols"].items():
        pts = sym["pts"]
        n = len(pts)
        if sym.get("labels"):
            got = sum(1 for l in sym["labels"] if l)
            cands.append({"symbol": skey, "group": "__attr__", "n": n, "matched": got, "score": got * (got / n) * 1.05,
                          "desc": f"{sym['desc']} (圖塊屬性內含樁號)"})
            continue
        spacing = _nn_spacing(pts)
        for g in gorder:
            lab = texts.loc[groups[g], ["X", "Y"]].to_numpy(float)
            off = _label_offset(pts, lab)
            lab = lab - off
            d1 = []
            for i in range(0, n, 800):
                d = np.hypot(pts[i:i + 800, None, 0] - lab[None, :, 0], pts[i:i + 800, None, 1] - lab[None, :, 1])
                d1.append(d.min(axis=1))
            d1 = np.concatenate(d1)
            radius = 3.0 * float(np.median(d1)) + 1e-9
            if spacing > 0:
                radius = min(radius, 1.5 * spacing) if np.median(d1) < spacing else radius
            m = _greedy_match(pts, lab, radius)
            matched = len(m)
            if matched == 0:
                continue
            prec = matched / n
            rec = matched / len(lab)
            score = matched * prec * (0.6 + 0.4 * rec) * (0.7 if g == "#" else 1.0)
            cands.append({"symbol": skey, "group": g, "n": n, "matched": matched, "score": score, "radius": radius, "offset": off.tolist(),
                          "desc": f"{sym['desc']} ＋ 樁號文字 {_group_display(g)}"})
    for g in gorder:
        m = len(groups[g])
        if m >= 3:
            cands.append({"symbol": "__text__", "group": g, "n": m, "matched": m, "score": m * 0.8 * (0.7 if g == "#" else 1.0),
                          "desc": f"沒有符號，直接用文字 {_group_display(g)} 的位置當樁位"})
    for skey, sym in feats["symbols"].items():
        n = len(sym["pts"])
        cands.append({"symbol": skey, "group": None, "n": n, "matched": 0, "score": n * 0.3,
                      "desc": f"{sym['desc']} (不配樁號，自動編號)"})
    cands.sort(key=lambda c: -c["score"])
    return cands


def _poly_inside_frac(loop, pts):
    """樁位有多少比例在這個封閉多邊形裡面或線上附近"""
    from matplotlib.path import Path
    if len(loop) < 3 or len(pts) == 0:
        return 0.0
    path = Path(np.asarray(loop, float))
    return float(path.contains_points(np.asarray(pts, float), radius=1e-6).mean())


def boundary_candidates(feats_list, pile_pts):
    """回傳開挖邊界候選 (依圖層分組)，分數高的在前面"""
    pile_pts = np.asarray(pile_pts, float) if len(pile_pts) else np.zeros((0, 2))
    if len(pile_pts):
        px0, py0 = pile_pts.min(axis=0); px1, py1 = pile_pts.max(axis=0)
        pdiag = float(np.hypot(px1 - px0, py1 - py0)) or 1.0
        spacing = _nn_spacing(pile_pts) or pdiag / 50
    else:
        pdiag, spacing = 1.0, 1.0
    by_layer = {}
    for feats in feats_list:
        for p in feats["polys"]:
            if len(p["pts"]) < 3:
                continue
            if feats.get("boundary_only"):
                by_layer.setdefault(p["layer"], []).append(p)
                continue
            if p.get("diag", 0) < 0.2 * pdiag:
                continue
            by_layer.setdefault(p["layer"], []).append(p)
    out = []
    for layer, ps in by_layer.items():
        loops = [p["pts"] for p in ps]
        allp = np.vstack([np.asarray(l, float) for l in loops])
        bx0, by0 = allp.min(axis=0); bx1, by1 = allp.max(axis=0)
        score = 0.0
        if len(pile_pts):
            # 範圍要跟樁位差不多大
            ix = max(0, min(bx1, px1) - max(bx0, px0)) * max(0, min(by1, py1) - max(by0, py0))
            ua = (bx1 - bx0) * (by1 - by0) + (px1 - px0) * (py1 - py0) - ix
            iou = ix / ua if ua > 0 else 0
            # 樁要在邊界裡面，或沿著邊界排
            inside = max(_poly_inside_frac(l, pile_pts) for l in loops) if any(len(l) >= 3 for l in loops) else 0
            near = 0.0
            seg_pts = allp
            if len(seg_pts) and len(pile_pts) <= 4000:
                d = np.hypot(pile_pts[:, None, 0] - seg_pts[None, :, 0], pile_pts[:, None, 1] - seg_pts[None, :, 1]).min(axis=1)
                near = float((d < 3 * spacing).mean())
            score = iou * (0.5 + 0.5 * max(inside, near))
        if len(pile_pts) and score <= 0.02:
            # 跟樁位完全不重疊 (例如圖面是局部座標、座標表是 TWD97)：不能當邊界
            out.append({"layer": layer, "loops": loops, "score": -1.0, "n": len(ps), "offside": True})
            continue
        if any(k in str(layer).upper() for k in BOUNDARY_KEYWORDS):
            score += 0.3
        if all(p["closed"] for p in ps):
            score += 0.05
        if len(ps) > 20:
            score *= 0.5   # 一個圖層上幾十條線，多半是格線或配筋，不是邊界
        out.append({"layer": layer, "loops": loops, "score": score, "n": len(ps)})
    out.sort(key=lambda c: -c["score"])
    return out


# ======================================================================
# 自動編號 (沒有樁號文字時)
# ======================================================================
def _project_on_loop(pts, loop):
    """每支樁投影到邊界線上：回傳 (沿線距離, 到線的距離)。邊界整理成從左上角開始、順時針。"""
    L = np.asarray(loop, float)
    if len(L) >= 2 and np.allclose(L[0], L[-1]):
        L = L[:-1]
    area = 0.5 * np.sum(L[:, 0] * np.roll(L[:, 1], -1) - np.roll(L[:, 0], -1) * L[:, 1])
    if area > 0:                     # 逆時針 → 反過來變順時針
        L = L[::-1]
    k = int(np.argmin(L[:, 0] - L[:, 1]))   # 最靠左上的角
    L = np.roll(L, -k, axis=0)
    A = L; B = np.roll(L, -1, axis=0)
    seg = B - A
    seg_len = np.hypot(seg[:, 0], seg[:, 1]); seg_len[seg_len == 0] = 1e-9
    cum = np.concatenate([[0], np.cumsum(seg_len)[:-1]])
    P = np.asarray(pts, float)
    t = ((P[:, None, 0] - A[None, :, 0]) * seg[None, :, 0] + (P[:, None, 1] - A[None, :, 1]) * seg[None, :, 1]) / (seg_len[None, :] ** 2)
    t = np.clip(t, 0, 1)
    qx = A[None, :, 0] + t * seg[None, :, 0]; qy = A[None, :, 1] + t * seg[None, :, 1]
    d = np.hypot(P[:, None, 0] - qx, P[:, None, 1] - qy)
    j = d.argmin(axis=1)
    r = np.arange(len(P))
    return cum[j] + t[r, j] * seg_len[j], d[r, j]


def auto_number(df, method="rows", prefix="P", start=1, loops=None):
    df = df.copy().reset_index(drop=True)
    if df.empty:
        return df
    pts = df[["X", "Y"]].to_numpy(float)
    if method == "loop" and loops:
        big = max(loops, key=lambda l: len(l))
        arc, dist = _project_on_loop(pts, big)
        sp = _nn_spacing(pts) or 1.0
        on_line = dist < 3 * sp
        # 外圍的樁沿邊界順時針編號，裡面的樁接在後面 (由上而下、由左而右)
        o1 = np.where(on_line)[0][np.argsort(arc[on_line], kind="stable")]
        rest = np.where(~on_line)[0]
        row = np.round(-pts[rest, 1] / (sp * 0.6))
        o2 = rest[np.lexsort((pts[rest, 0], row))]
        order = np.concatenate([o1, o2])
    elif method == "loop":
        c = pts.mean(axis=0)
        ang = np.arctan2(pts[:, 1] - c[1], pts[:, 0] - c[0])
        # 從左上角開始、順時針
        start_i = int(np.argmin(pts[:, 0] - pts[:, 1]))
        ang = (ang[start_i] - ang) % (2 * np.pi)
        order = np.argsort(ang, kind="stable")
    else:
        sp = _nn_spacing(pts) or 1.0
        row = np.round(-pts[:, 1] / (sp * 0.6))
        order = np.lexsort((pts[:, 0], row))
    df = df.iloc[order].reset_index(drop=True)
    df["樁號"] = [f"{prefix}{i}" for i in range(start, start + len(df))]
    return df


# ======================================================================
# 組出結果
# ======================================================================
def _feats_piles(feats, cand):
    """依候選組合抽出單一檔案的樁位 (樁號可能是空的)"""
    if feats["table"] is not None:
        return feats["table"][["樁號", "X", "Y"]].copy(), {}
    if cand is None:
        return pd.DataFrame(columns=["樁號", "X", "Y"]), {}
    texts = feats["texts"]
    groups = label_groups(texts)
    info = {}
    if cand["symbol"] == "__text__":
        idx = groups.get(cand["group"], [])
        t = texts.loc[idx]
        df = pd.DataFrame({"樁號": t["text"].map(lambda s: _label_key(s)[1]).values, "X": t["X"].values, "Y": t["Y"].values})
        return df, info
    sym = feats["symbols"][cand["symbol"]]
    pts = sym["pts"]
    labs = [""] * len(pts)
    if cand["group"] == "__attr__":
        labs = [l or "" for l in sym["labels"]]
    elif cand["group"]:
        idx = groups.get(cand["group"], [])
        lab_pts = texts.loc[idx, ["X", "Y"]].to_numpy(float) - np.asarray(cand.get("offset", [0, 0]), float)
        m = _greedy_match(pts, lab_pts, cand.get("radius", np.inf))
        lab_txt = texts.loc[idx, "text"].map(lambda s: _label_key(s)[1]).tolist()
        for si, lj in m.items():
            labs[si] = lab_txt[lj]
        info["unmatched_labels"] = [lab_txt[j] for j in range(len(lab_txt)) if j not in set(m.values())]
    return pd.DataFrame({"樁號": labs, "X": pts[:, 0], "Y": pts[:, 1]}), info


def assemble(feats_list, symbol_choice=None, boundary_choice=None, numbering="auto", number_prefix="P"):
    """
    feats_list: extract_features() 的結果 (可以多個檔案)
    symbol_choice: 第一個圖面檔要用的候選 index (None = 自動挑分數最高的)
    boundary_choice: 邊界候選 index (None = 自動；-1 = 不要邊界)
    numbering: 'auto' / 'rows' (由上而下、由左而右) / 'loop' (沿外圍順時針)
    """
    notes, warnings = [], []
    piles_parts = []
    drawing_cands = None
    chosen = None
    has_table = any(f["table"] is not None for f in feats_list)
    for feats in feats_list:
        notes += feats["notes"]
        if feats.get("boundary_only"):
            continue
        if has_table and feats["table"] is None:
            # 同時上傳座標表和圖面：樁位以座標表為準，圖面只拿來找開挖邊界
            notes.append(f"{feats['name']}：已有座標表，這個圖面只用來找開挖邊界。")
            continue
        cand = None
        if feats["table"] is None:
            cands = score_candidates(feats)
            if drawing_cands is None:
                drawing_cands = cands
                i = symbol_choice if (symbol_choice is not None and 0 <= symbol_choice < len(cands)) else 0
                cand = cands[i] if cands else None
                chosen = i if cands else None
            else:
                cand = cands[0] if cands else None
            if cand is None:
                warnings.append(f"{feats['name']}：找不到任何像樁位的符號或樁號文字。")
                continue
            notes.append(f"{feats['name']}：使用「{cand['desc']}」，{cand['n']} 個符號、配到 {cand['matched']} 個樁號。")
        part, info = _feats_piles(feats, cand)
        if info.get("unmatched_labels"):
            ul = info["unmatched_labels"]
            warnings.append(f"有 {len(ul)} 個樁號文字找不到對應的樁位符號：{', '.join(ul[:15])}" + (" …" if len(ul) > 15 else ""))
        piles_parts.append(part)

    piles = pd.concat(piles_parts, ignore_index=True) if piles_parts else pd.DataFrame(columns=["樁號", "X", "Y"])
    piles = piles.dropna(subset=["X", "Y"])
    piles["樁號"] = piles["樁號"].fillna("").astype(str).str.strip().str.upper()

    # 同一個位置重複的符號 (例如圖塊裡又畫了一個圓) 只留一個
    if len(piles) > 1:
        sp = _nn_spacing(piles[["X", "Y"]].to_numpy(float)) or 1.0
        key = (np.round(piles["X"] / (sp * 0.05)).astype(int).astype(str) + "_" + np.round(piles["Y"] / (sp * 0.05)).astype(int).astype(str))
        piles = piles.assign(_k=key).sort_values("樁號", ascending=False).drop_duplicates("_k").drop(columns="_k")

    # 樁號重複
    labeled = piles[piles["樁號"] != ""]
    dup = labeled[labeled.duplicated("樁號", keep="first")]
    if len(dup):
        warnings.append(f"有 {len(dup)} 個樁號重複出現 (只保留第一個)：{', '.join(sorted(set(dup['樁號']))[:15])}")
        piles = pd.concat([labeled.drop_duplicates("樁號"), piles[piles["樁號"] == ""]], ignore_index=True)

    # 沒有樁號 → 自動編號
    n_blank = int((piles["樁號"] == "").sum())
    used_numbering = None
    if len(piles) and n_blank == len(piles):
        used_numbering = numbering
    elif n_blank:
        warnings.append(f"有 {n_blank} 支樁旁邊找不到樁號，已自動編成 U1、U2…，可以之後在試算表修改。")
        blank = auto_number(piles[piles["樁號"] == ""], "rows", "U", 1)
        piles = pd.concat([piles[piles["樁號"] != ""], blank], ignore_index=True)

    # 單位：樁距小於 20 代表是公尺 (座標表、TWD97) → 換成公釐，跟 DXF 一致
    scale = 1.0
    if len(piles) >= 2:
        sp = _nn_spacing(piles[["X", "Y"]].to_numpy(float))
        kinds = {f["kind"] for f in feats_list}
        if "pdf" in kinds and sp > 0:
            scale = 1200.0 / sp
        elif 0 < sp < 20:
            scale = 1000.0
            notes.append("座標看起來是公尺，已換算成公釐 (跟 DXF 圖面一致)。")
    piles["X"] = piles["X"].astype(float) * scale
    piles["Y"] = piles["Y"].astype(float) * scale

    # 開挖邊界
    bcands = boundary_candidates(feats_list, piles[["X", "Y"]].to_numpy(float) / scale if len(piles) else [])
    loops = []
    bchosen = None
    if boundary_choice != -1 and bcands:
        bi = boundary_choice if (boundary_choice is not None and 0 <= boundary_choice < len(bcands)) else 0
        if boundary_choice is not None or bcands[bi]["score"] >= 0.25:
            loops = [[(x * scale, y * scale) for x, y in l] for l in bcands[bi]["loops"]]
            bchosen = bi
            notes.append(f"開挖邊界：使用「{bcands[bi]['layer']}」({len(loops)} 條線)。")
    if bchosen is None:
        if bcands and all(c.get("offside") for c in bcands if any(k in str(c["layer"]).upper() for k in BOUNDARY_KEYWORDS)) \
                and any(any(k in str(c["layer"]).upper() for k in BOUNDARY_KEYWORDS) for c in bcands):
            warnings.append("圖面上有邊界線，但位置跟樁位對不起來 (座標系統不同，例如圖面是局部座標、座標表是 TWD97)，所以沒有套用。")
        else:
            notes.append("沒有自動找到開挖邊界線 (可以在下方手動選一個圖層，或不畫邊界)。")

    # 全部沒有樁號時，依邊界或位置自動編號
    if used_numbering is not None:
        method = numbering
        if method == "auto":
            method = "rows"
            if loops and len(piles) >= 4:
                pp = piles[["X", "Y"]].to_numpy(float)
                sp = _nn_spacing(pp) or 1.0
                big = max(loops, key=lambda l: len(l))
                _, d = _project_on_loop(pp, big)
                if (d < 3 * sp).mean() > 0.5:   # 一半以上的樁沿著邊界排 (排樁/連續壁) → 沿外圍編號
                    method = "loop"
        piles = auto_number(piles, method, number_prefix or "P", 1, loops)
        used_numbering = method
        warnings.append(f"檔案裡沒有樁號，已自動編號 ({'沿外圍順時針' if method == 'loop' else '由上而下、由左而右'})。")

    piles["數字"] = piles["樁號"].map(_num_of).astype(int)
    piles = piles.sort_values(["數字", "樁號"]).reset_index(drop=True)[PILE_COLUMNS]

    return {
        "piles": piles,
        "loops": loops,
        "notes": notes,
        "warnings": warnings,
        "symbol_cands": drawing_cands or [],
        "symbol_chosen": chosen,
        "boundary_cands": bcands,
        "boundary_chosen": bchosen,
        "numbering": used_numbering,
        "scale": scale,
    }


# ======================================================================
# 連續壁單元：矩形框 (厚度固定、長度不一) + 單元編號
# ======================================================================
PANEL_COLUMNS = ["單元", "X", "Y", "長度", "寬度", "角度", "多邊形", "預定順序", "數字"]


def _rect_info(pts):
    """封閉多段線 → (中心X, 中心Y, 長邊, 短邊, 長邊角度)"""
    a = np.asarray(pts, float)
    if len(a) >= 2 and np.allclose(a[0], a[-1]):
        a = a[:-1]
    c = a.mean(axis=0)
    # 用主軸方向估計長邊 (對旋轉的矩形也成立)
    cov = np.cov((a - c).T) if len(a) >= 3 else np.eye(2)
    w, v = np.linalg.eigh(cov)
    ax = v[:, np.argmax(w)]
    ang = float(np.degrees(np.arctan2(ax[1], ax[0])))
    # 厚度、長度用面積和周長反推：矩形和 L 形角隅單元都適用
    #   面積 A = t × (中心線長)，半周長 hp = 中心線長 + t  →  t = (hp − √(hp² − 4A)) / 2
    x, y = a[:, 0], a[:, 1]
    A = abs(0.5 * np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y))
    hp = 0.5 * np.sum(np.hypot(np.diff(np.r_[x, x[0]]), np.diff(np.r_[y, y[0]])))
    disc = max(hp * hp - 4 * A, 0.0)
    W = (hp - disc ** 0.5) / 2
    L = A / W if W > 0 else 0.0
    # 中心點用面積重心 (L 形的頂點平均會偏)
    cr = x * np.roll(y, -1) - np.roll(x, -1) * y
    if abs(cr.sum()) > 1e-9:
        c = np.array([np.sum((x + np.roll(x, -1)) * cr), np.sum((y + np.roll(y, -1)) * cr)]) / (3 * cr.sum())
    return float(c[0]), float(c[1]), float(L), float(W), ang


def panel_candidates(feats):
    """把圖面上「厚度一樣、長度不一」的細長封閉框分組，每組都可能是連續壁單元"""
    groups = {}
    for p in feats.get("polys", []):
        if not p.get("closed") or not (4 <= len(p["pts"]) <= 9):
            continue
        cx, cy, L, W, ang = _rect_info(p["pts"])
        if W <= 0 or L / W < 1.1:          # 單元是細長的 (正方形的多半是樁或柱)
            continue
        wkey = round(W, -1) if W >= 100 else round(W, 2)
        groups.setdefault((p["layer"], wkey), []).append({"pts": p["pts"], "X": cx, "Y": cy, "長度": L, "寬度": W, "角度": ang})
    out = []
    for (layer, w), lst in groups.items():
        if len(lst) >= 3:
            out.append({"key": f"{layer}|{w}", "layer": layer, "width": w, "items": lst,
                        "desc": f"圖層「{layer}」上厚度 {w} 的長方形框", "n": len(lst)})
    out.sort(key=lambda c: -c["n"])
    return out


def assemble_panels(feats_list, cand_choice=None):
    """回傳 dict：panels (DataFrame)、candidates、chosen、notes、warnings"""
    notes, warnings = [], []
    rows = []
    cands_all = []
    chosen = None
    for feats in feats_list:
        notes += feats["notes"]
        if feats["table"] is not None:
            # 座標表：可能是中心點，或兩端點 (已在讀表時取中點)
            t = feats["table"]
            for _, r in t.iterrows():
                rows.append({"單元": r["樁號"], "X": r["X"], "Y": r["Y"], "長度": np.nan, "寬度": np.nan, "角度": np.nan, "多邊形": "[]", "預定順序": np.nan})
            continue
        texts = feats["texts"]
        groups = label_groups(texts)
        cands = []
        # (1) 長方形框 (+ 旁邊的編號文字)
        for c in panel_candidates(feats):
            pts = np.array([[it["X"], it["Y"]] for it in c["items"]])
            best = None
            for g, idx in groups.items():
                lab = texts.loc[idx, ["X", "Y"]].to_numpy(float)
                radius = float(np.median([it["長度"] for it in c["items"]])) * 0.75
                m = _greedy_match(pts, lab, radius)
                if best is None or len(m) > len(best[1]):
                    best = (g, m, idx)
            n_lab = len(best[1]) if best else 0
            cands.append(dict(c, kind="rect", match=best, n_lab=n_lab, score=n_lab + 0.3 * c["n"],
                              desc=f"{c['desc']}，配到 {n_lab} 個編號"))
        # (2) 帶「編號」屬性的圖塊 (例如 NO 圖塊：編號＋順序)，當成單元位置
        for skey, sym in feats["symbols"].items():
            if sym.get("labels"):
                n_lab = sum(1 for l in sym["labels"] if l)
                cands.append({"kind": "attr", "key": skey, "sym": sym, "n": len(sym["pts"]), "n_lab": n_lab, "score": n_lab * 1.01,
                              "desc": f"{sym['desc']} (屬性內含單元編號{'與施工順序' if sym.get('seqs') else ''})，{n_lab} 個"})
        cands.sort(key=lambda c: -c["score"])
        if not cands_all:
            cands_all = cands
        if cands:
            i = cand_choice if (cand_choice is not None and 0 <= cand_choice < len(cands)) else 0
            chosen = i
            c = cands[i]
            if c["kind"] == "attr":
                sym = c["sym"]
                seqs = sym.get("seqs") or [None] * len(sym["pts"])
                for (x, y), lab, q in zip(sym["pts"], sym["labels"], seqs):
                    rows.append({"單元": lab or "", "X": x, "Y": y, "長度": np.nan, "寬度": np.nan, "角度": np.nan,
                                 "多邊形": "[]", "預定順序": q if q is not None else np.nan})
                notes.append(f"{feats['name']}：使用「{c['desc']}」。")
                if sym.get("seqs"):
                    notes.append("圖塊裡有「順序」屬性，已存成每個單元的預定施工順序。")
                warnings.append("這張圖的單元是用編號標記表示，沒有畫出每個單元的範圍，所以單元會畫成方塊、沒有長度。"
                                "相鄰單元依編號順序和標記位置自動判斷。")
            else:
                g, m, idx = c["match"] if c["match"] else (None, {}, [])
                labels = [""] * len(c["items"])
                if m:
                    lab_txt = texts.loc[idx, "text"].map(lambda s_: _label_key(s_)[1]).tolist()
                    for si_, lj in m.items():
                        labels[si_] = lab_txt[lj]
                notes.append(f"{feats['name']}：使用「{c['desc']}」。")
                for it, lab in zip(c["items"], labels):
                    rows.append({"單元": lab, "X": it["X"], "Y": it["Y"], "長度": it["長度"], "寬度": it["寬度"], "角度": it["角度"],
                                 "多邊形": json.dumps([[round(x, 3), round(y, 3)] for x, y in it["pts"]]), "預定順序": np.nan})
        else:
            # 沒有框：退回「只用編號文字的位置」
            if groups:
                g = max(groups, key=lambda k: (k != "#", len(groups[k])))
                t = texts.loc[groups[g]]
                for _, r in t.iterrows():
                    rows.append({"單元": _label_key(r["text"])[1], "X": r["X"], "Y": r["Y"], "長度": np.nan, "寬度": np.nan, "角度": np.nan,
                                 "多邊形": "[]", "預定順序": np.nan})
                warnings.append(f"{feats['name']}：找不到單元的長方形框，先用編號文字的位置當單元位置 (沒有長度)。")
    df = pd.DataFrame(rows, columns=["單元", "X", "Y", "長度", "寬度", "角度", "多邊形", "預定順序"])
    if df.empty:
        return {"panels": df.assign(數字=[]), "candidates": cands_all, "chosen": chosen, "notes": notes,
                "warnings": warnings + ["沒有判讀到任何連續壁單元。"]}
    df["單元"] = df["單元"].fillna("").astype(str).str.upper()
    blank = df["單元"] == ""
    if blank.any():
        if blank.all():
            df = auto_number(df.rename(columns={"單元": "樁號"}), "rows", "D", 1).rename(columns={"樁號": "單元"})
            warnings.append("圖面上沒有單元編號，已自動編成 D1、D2…")
        else:
            nb = auto_number(df[blank].rename(columns={"單元": "樁號"}), "rows", "U", 1).rename(columns={"樁號": "單元"})
            df = pd.concat([df[~blank], nb], ignore_index=True)
            warnings.append(f"有 {int(blank.sum())} 個單元找不到編號，已自動編成 U1、U2…")
    dup = df[df.duplicated("單元", keep="first")]
    if len(dup):
        warnings.append(f"有 {len(dup)} 個單元編號重複 (只保留第一個)：{', '.join(sorted(set(dup['單元']))[:15])}")
        df = df.drop_duplicates("單元")
    # 公尺 → 公釐 (跟樁位一致)
    sp = _nn_spacing(df[["X", "Y"]].to_numpy(float))
    if 0 < sp < 20:
        f = 1000.0
        df["X"] *= f; df["Y"] *= f; df["長度"] *= f; df["寬度"] *= f
        df["多邊形"] = df["多邊形"].map(lambda s: json.dumps([[x * f, y * f] for x, y in json.loads(s)]))
        notes.append("座標看起來是公尺，已換算成公釐。")
    df["數字"] = df["單元"].map(_num_of).astype(int)
    df = df.sort_values(["數字", "單元"]).reset_index(drop=True)[PANEL_COLUMNS]
    return {"panels": df, "candidates": cands_all, "chosen": chosen, "notes": notes, "warnings": warnings}

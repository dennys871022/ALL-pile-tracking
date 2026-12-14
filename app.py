import streamlit as st
import pandas as pd
import numpy as np
import plotly.express as px
import plotly.graph_objects as go
import re
import os
import io
import json
import tempfile
import datetime
import hmac
import hashlib
import xlsxwriter.utility
import gspread
from oauth2client.service_account import ServiceAccountCredentials
try:
    import smart_import as si   # 一鍵匯入：DXF/DWG/PDF/Excel/CSV/IFC 自動判讀
except Exception:
    si = None
try:
    import pdf_layout as pl   # PDF 智慧排版 + 拖曳編輯器 (同一個資料夾的 pdf_layout.py)
except Exception:
    pl = None

try:
    import matplotlib.pyplot as plt
    MATPLOTLIB_READY = True
except ImportError:
    MATPLOTLIB_READY = False

try:
    from adjustText import adjust_text
    ADJUSTTEXT_READY = True
except ImportError:
    ADJUSTTEXT_READY = False

try:
    import ezdxf
    EZDXF_READY = True
except ImportError:
    EZDXF_READY = False

st.set_page_config(page_title="樁位進度管理系統 (多工地版)", layout="wide")
st.title("🏗️ 樁位進度管理系統")

# ============================================================
# 基礎 session_state
# ============================================================
for key, default in [
    ('sel_a', []), ('sel_b', []),
    ('site_dxf_cache', {}), ('site_boundary_cache', {}),
]:
    if key not in st.session_state:
        st.session_state[key] = default

# 管理員密碼改由 Streamlit Secrets 讀取 (admin_password = "...")，不再寫死在公開的程式碼裡
def _get_admin_password():
    try:
        return str(st.secrets.get("admin_password", "") or "")
    except Exception:
        return ""

ADMIN_PASSWORD = _get_admin_password()

st.sidebar.markdown("### 🔒 系統權限")
pwd = st.sidebar.text_input("輸入管理員密碼解鎖編輯模式", type="password")
if ADMIN_PASSWORD and pwd and hmac.compare_digest(pwd, ADMIN_PASSWORD):
    demo_mode = False
    st.sidebar.success("🔓 已解鎖管理員模式")
else:
    demo_mode = True
    if not ADMIN_PASSWORD:
        st.sidebar.warning("⚠️ 尚未在 Secrets 設定 admin_password，目前只能使用訪客模式。")
    elif pwd:
        st.sidebar.error("❌ 密碼錯誤")
    else:
        st.sidebar.caption("👀 目前為訪客模式 (唯讀沙盒)")

# ============================================================
# Google Sheets 連線 (只開試算表本身，不綁定固定工作表)
# ============================================================
def _load_gs_secrets():
    """
    支援三種 secrets 寫法，自動判斷使用哪一種：
    1) [connections.gsheets] 攤平格式：
         [connections.gsheets]
         spreadsheet = "https://docs.google.com/..."
         type = "service_account"
         private_key = "..."
         ...(其餘服務帳號欄位)
    2) [gcp_service_account] TOML 表格 (推薦，最不容易踩換行/跳脫字元的雷)：
         sheet_url = "https://docs.google.com/..."
         [gcp_service_account]
         type = "service_account"
         private_key = "-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----\n"
         ...
    3) 舊版：sheet_url + gcp_service_account = 整包 JSON 字串包在三引號內 (最容易因換行格式出錯，不建議)
    回傳 (creds_dict, sheet_url)
    """
    try:
        if "connections" in st.secrets and "gsheets" in st.secrets["connections"]:
            cfg = dict(st.secrets["connections"]["gsheets"])
            sheet_url = cfg.pop("spreadsheet", None) or cfg.pop("sheet_url", None)
            if sheet_url:
                return cfg, sheet_url
    except Exception:
        pass
    try:
        if "gcp_service_account" in st.secrets and not isinstance(st.secrets["gcp_service_account"], str):
            creds_dict = dict(st.secrets["gcp_service_account"])
            sheet_url = st.secrets["sheet_url"]
            if creds_dict and sheet_url:
                return creds_dict, sheet_url
    except Exception:
        pass
    creds_dict = json.loads(st.secrets["gcp_service_account"])
    sheet_url = st.secrets["sheet_url"]
    return creds_dict, sheet_url

@st.cache_resource
def get_gs_client():
    try:
        scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
        creds_dict, sheet_url = _load_gs_secrets()
        creds = ServiceAccountCredentials.from_json_keyfile_dict(creds_dict, scope)
        client = gspread.authorize(creds)
        ss = client.open_by_url(sheet_url)
        return ss
    except Exception as e:
        st.error(f"雲端連線異常: {e}")
        return None

ss = get_gs_client()

@st.cache_resource(show_spinner=False)
def _open_ws_cached(_ss, name, header):
    """工作表物件快取：避免每次畫面重跑都重新向 Google 查詢分頁清單 (吃 API 讀取次數)。
    發生例外時不會被快取，下次會重試。"""
    try:
        return _ss.worksheet(name)
    except gspread.exceptions.WorksheetNotFound:
        ws = _ss.add_worksheet(title=name, rows=500, cols=max(10, len(header)))
        ws.append_row(list(header))
        return ws

def get_ws(ss, name, header):
    """取得指定名稱的工作表，不存在就自動建立並寫入表頭"""
    if ss is None:
        return None
    try:
        return _open_ws_cached(ss, name, tuple(header))
    except Exception as e:
        st.error(f"工作表存取失敗 ({name}): {e}")
        return None

# ============================================================
# 工地清單 (每個工地一列設定資料)
# ============================================================
SITE_LIST_WS = "工地清單"
SITE_COLUMNS = [
    'site_id', 'site_name', 'total_piles', 'pile_number_prefix',
    'dxf_pile_source', 'dxf_pile_block', 'dxf_boundary_layer', 'match_radius', 'dxf_label_pattern',
    'pdf_loc_note_right', 'pdf_loc_note_left', 'pdf_week_est',
    'dxf_drive_file_id', 'work_types', 'dw_stages', 'dw_cure_hours'
]
SITE_DEFAULTS = {
    'total_piles': 262, 'pile_number_prefix': '', 'dxf_pile_source': 'block', 'dxf_pile_block': 'HH3', 'dxf_boundary_layer': '開挖邊界',
    'match_radius': 800, 'dxf_label_pattern': '', 'pdf_loc_note_right': '', 'pdf_loc_note_left': '', 'pdf_week_est': 20,
    'dxf_drive_file_id': '', 'work_types': '樁', 'dw_stages': '', 'dw_cure_hours': 24
}
WORK_TYPE_OPTIONS = ['樁', '連續壁']
PILE_SOURCE_LABELS = {
    'block': '圖塊 (INSERT Block，未分解)',
    'circle': '圓形 (CIRCLE，分解後常見)',
    'point': '點 (POINT，分解後常見)',
    'text': '文字本身位置 (沒有另外的幾何符號，直接拿文字座標當樁位)'
}

@st.cache_data(ttl=60)
def load_sites(_ss):
    ws = get_ws(_ss, SITE_LIST_WS, SITE_COLUMNS)
    if ws is None:
        return pd.DataFrame(columns=SITE_COLUMNS)
    records = ws.get_all_records()
    if not records:
        return pd.DataFrame(columns=SITE_COLUMNS)
    df = pd.DataFrame(records)
    for c in SITE_COLUMNS:
        if c not in df.columns:
            df[c] = SITE_DEFAULTS.get(c, '')
    return df

def add_site(ss, site_dict):
    ws = get_ws(ss, SITE_LIST_WS, SITE_COLUMNS)
    if ws is None:
        return
    header = ws.row_values(1)
    changed = False
    for c in SITE_COLUMNS:
        if c not in header:
            header.append(c)
            changed = True
    if changed:
        ws.update('A1', [header])
    row = [str(site_dict.get(c, SITE_DEFAULTS.get(c, ''))) for c in header]
    ws.append_row(row)
    load_sites.clear()

def update_site_fields(ss, site_id, updates):
    """一次更新工地清單裡指定工地的多個欄位 (依實際表頭欄位定位)。
    整批只讀 2 次、寫 1 次，避免一個欄位打一次 API 撞到 Google 每分鐘讀取上限。"""
    ws = get_ws(ss, SITE_LIST_WS, SITE_COLUMNS)
    if ws is None or not updates:
        return False
    header = ws.row_values(1)
    changed = False
    for field in updates:
        if field not in header:
            header.append(field)
            changed = True
    if changed:
        ws.update('A1', [header])
    id_col = header.index('site_id') + 1
    id_values = ws.col_values(id_col)
    row_num = None
    for i, v in enumerate(id_values[1:], start=2):
        if str(v).strip() == str(site_id).strip():
            row_num = i
            break
    if row_num is None:
        st.error(f"在工地清單找不到工地代碼 {site_id}")
        return False
    batch = []
    for field, value in updates.items():
        col_letter = xlsxwriter.utility.xl_col_to_name(header.index(field))
        batch.append({'range': f"{col_letter}{row_num}", 'values': [[str(value)]]})
    ws.batch_update(batch)
    load_sites.clear()
    return True

def update_site_field(ss, site_id, field, value):
    """更新單一欄位 (保留舊函式名稱相容)"""
    return update_site_fields(ss, site_id, {field: value})

df_sites = load_sites(ss)

st.markdown("### 🏢 選擇工地")
site_names = df_sites['site_name'].tolist() if not df_sites.empty else []
choice_options = site_names + (["➕ 新增工地"] if not demo_mode else [])

if not choice_options:
    st.warning("目前雲端還沒有任何工地資料。")
    if demo_mode:
        st.info("請輸入管理員密碼後即可新增第一個工地。")
        st.stop()
    else:
        choice_options = ["➕ 新增工地"]

sel_site_name = st.selectbox("工地", choice_options, key="site_selector")

if sel_site_name == "➕ 新增工地":
    st.markdown("#### ➕ 新增工地設定")
    with st.form("new_site"):
        n_id = st.text_input("工地代碼 (英數字，如 CDC / TPE01，用於雲端分頁命名，建立後不可更改)")
        n_name = st.text_input("工地顯示名稱 (如：CDC中間樁與共構樁)")
        n_types = st.multiselect("這個工地有哪些工項？", WORK_TYPE_OPTIONS, default=['樁'])
        n_total = st.number_input("樁位總支數", 1, 5000, 262)
        n_prefix = st.text_input("樁號字首 (通常留空即可，會自動從解析出的樁號偵測；只有偵測錯誤時才手動指定覆寫)", value="")
        n_source = st.selectbox("樁位在DXF裡是用什麼畫的？", list(PILE_SOURCE_LABELS.keys()), format_func=lambda k: PILE_SOURCE_LABELS[k])
        n_block = st.text_input("圖塊名稱 / 圖層名稱 (依上面選的類型而定)", value="HH3",
                                 help="選「圖塊」：填CAD裡樁位符號的Block名稱。\n選「圓形」或「點」(通常是圖塊分解後的情況)：填這些圓形/點所在的圖層(Layer)名稱。\n選「文字本身位置」：這欄不用填。若用舊版CSV匯入，對應原本 名稱=='HH3' 那個篩選值。")
        n_layer = st.text_input("DXF 開挖邊界圖層(Layer)名稱 (沒有邊界線可留空)", value="開挖邊界",
                                 help="CAD 裡畫開挖邊界線的圖層名稱，程式會抓這個圖層裡的封閉多邊形。留空就不畫邊界。")
        n_radius = st.number_input("樁號文字比對半徑 (CAD單位)", 10, 100000, 800,
                                    help="樁位符號會抓「距離內最近的文字」當作樁號，這裡設定搜尋半徑。")
        n_pattern = st.text_input("樁號文字格式規則 (正規表示式，選填)", value="",
                                   help="如果樁位符號旁邊同時有好幾行不同文字(例如樁號+標高)，填這個可以指定「正確樁號長什麼樣子」，避免抓錯行。例如樁號都是P開頭+數字，填 ^P\\d+$")
        n_right = st.text_input("PDF 右側標題預設文字", value="")
        n_left = st.text_input("PDF 左側標題預設文字", value="")
        n_week = st.number_input("本週預計完成支數 (預設值)", 0, 1000, 20)
        if st.form_submit_button("建立工地"):
            if not n_id or not n_name:
                st.error("工地代碼與名稱不可空白")
            elif not df_sites.empty and n_id in df_sites['site_id'].astype(str).values:
                st.error("這個工地代碼已經存在了")
            else:
                add_site(ss, {
                    'site_id': n_id, 'site_name': n_name, 'total_piles': int(n_total), 'pile_number_prefix': n_prefix,
                    'dxf_pile_source': n_source, 'dxf_pile_block': n_block, 'dxf_boundary_layer': n_layer, 'match_radius': int(n_radius),
                    'dxf_label_pattern': n_pattern,
                    'pdf_loc_note_right': n_right, 'pdf_loc_note_left': n_left, 'pdf_week_est': int(n_week),
                    'work_types': ','.join(n_types or ['樁'])
                })
                st.success(f"✅ 工地「{n_name}」已建立，重新整理頁面後即可從下拉選單選取。")
                st.rerun()
    st.stop()

site_row = df_sites[df_sites['site_name'] == sel_site_name].iloc[0]
site_id = str(site_row['site_id'])
TOTAL_PILES = int(site_row['total_piles']) if str(site_row['total_piles']).strip() else 262
DXF_PILE_SOURCE = str(site_row.get('dxf_pile_source', '') or 'block').strip() or 'block'
DXF_PILE_BLOCK = str(site_row['dxf_pile_block']) if str(site_row.get('dxf_pile_block', '')).strip() else 'HH3'
DXF_BOUNDARY_LAYER = str(site_row.get('dxf_boundary_layer', '') or '').strip()
MATCH_RADIUS = float(site_row['match_radius']) if str(site_row['match_radius']).strip() else 800
DXF_LABEL_PATTERN = str(site_row.get('dxf_label_pattern', '') or '').strip()
PILE_PREFIX = str(site_row.get('pile_number_prefix', '') or '').strip().upper()

# 切換工地時清掉上一個工地的 A/B 機截圖選取，避免統計帶到別的工地
if st.session_state.get('_sel_site') != site_id:
    st.session_state.sel_a = []
    st.session_state.sel_b = []
    st.session_state.pop('pdf_out', None)
    st.session_state.pop('xlsx_out', None)
    st.session_state['_sel_site'] = site_id

# ============================================================
# 工項頁籤：樁 / 連續壁 (依工地設定的工項顯示)
# ============================================================
WORK_TYPES = [w for w in str(site_row.get('work_types', '') or '樁').replace('，', ',').split(',') if w.strip() in WORK_TYPE_OPTIONS] or ['樁']
if not demo_mode:
    with st.expander("🧩 這個工地的工項"):
        _wt = st.multiselect("工項 (勾選的才會出現頁籤)", WORK_TYPE_OPTIONS, default=WORK_TYPES, key=f"wt_{site_id}")
        if st.button("💾 儲存工項", key=f"wt_save_{site_id}") and _wt:
            if update_site_fields(ss, site_id, {'work_types': ','.join(_wt)}):
                st.rerun()
if len(WORK_TYPES) > 1:
    work_page = st.segmented_control("工項", ["🔩 樁", "🧱 連續壁"], default="🔩 樁", key=f"work_page_{site_id}") or "🔩 樁"
else:
    work_page = "🧱 連續壁" if WORK_TYPES == ['連續壁'] else "🔩 樁"

if work_page == "🧱 連續壁":
    st.caption(f"📍 目前工地：**{sel_site_name}** (代碼: {site_id})　工項：連續壁")
    import wall_page
    wall_page.render({'ss': ss, 'site_id': site_id, 'site_row': site_row, 'demo_mode': demo_mode,
                      'get_ws': get_ws, 'update_site_fields': update_site_fields, 'si': si})
    st.stop()

st.caption(f"📍 目前工地：**{sel_site_name}** (代碼: {site_id})　樁位總支數：{TOTAL_PILES if TOTAL_PILES > 0 else '依樁位圖自動計算'}")

if not demo_mode:
    with st.expander("⚙️ 編輯此工地的 DXF 讀取設定"):
        with st.form(f"edit_site_{site_id}"):
            e_total = st.number_input("樁位總支數", 1, 5000, min(max(int(TOTAL_PILES), 1), 5000))
            e_prefix = st.text_input("樁號字首 (留空=自動從樁位資料偵測；目前偵測到的值顯示在下方，只有偵測錯時才手動填覆寫)", value=str(site_row.get('pile_number_prefix', '') or ''))
            st.caption(f"目前實際套用的字首：「{PILE_PREFIX}」" if PILE_PREFIX else "目前實際套用的字首：（無，純數字樁號）")
            e_source = st.selectbox("樁位在DXF裡是用什麼畫的？", list(PILE_SOURCE_LABELS.keys()),
                                     index=list(PILE_SOURCE_LABELS.keys()).index(DXF_PILE_SOURCE) if DXF_PILE_SOURCE in PILE_SOURCE_LABELS else 0,
                                     format_func=lambda k: PILE_SOURCE_LABELS[k])
            e_block = st.text_input("圖塊名稱 / 圖層名稱 (依上面選的類型而定，選「文字本身位置」則不用填)", value=DXF_PILE_BLOCK)
            e_layer = st.text_input("DXF 開挖邊界圖層(Layer)名稱 (沒有邊界線可留空)", value=DXF_BOUNDARY_LAYER)
            e_radius = st.number_input("樁號文字比對半徑 (CAD單位)", 10, 100000, int(MATCH_RADIUS))
            e_pattern = st.text_input("樁號文字格式規則 (正規表示式，選填)", value=DXF_LABEL_PATTERN,
                                       help="如果樁位符號旁邊有好幾行不同文字，填這個指定正確樁號的格式，例如 ^P\\d+$ 代表P開頭+數字。留空則維持「純抓最近文字」。")
            if st.form_submit_button("💾 儲存設定"):
                ok = update_site_fields(ss, site_id, {
                    'total_piles': e_total,
                    'pile_number_prefix': e_prefix,
                    'dxf_pile_source': e_source,
                    'dxf_pile_block': e_block,
                    'dxf_boundary_layer': e_layer,
                    'match_radius': e_radius,
                    'dxf_label_pattern': e_pattern,
                })
                if ok:
                    st.success("✅ 已更新，重新整理套用新設定")
                    st.rerun()

HIST_WS_NAME = f"{site_id}_施工明細"
SETTINGS_WS_NAME = f"{site_id}_系統設定"
EXTRA_WS_NAME = f"{site_id}_額外樁位"
HIST_COLUMNS = ['樁號', '施工日期', '機台', '施作順序', 'X', 'Y']
EXTRA_COLUMNS = ['樁號', 'X', 'Y']

def _records_to_hist_df(records):
    if not records:
        return pd.DataFrame(columns=HIST_COLUMNS)
    df = pd.DataFrame(records)
    for c in HIST_COLUMNS:
        if c not in df.columns:
            df[c] = ''
    df['樁號'] = df['樁號'].astype(str).str.upper().str.strip()
    return df

def fetch_history_fresh(ss, ws_name):
    """直接向雲端讀最新施工明細 (不經快取)，寫入前用來做重複檢查與順序編號"""
    ws = get_ws(ss, ws_name, HIST_COLUMNS)
    if ws is None:
        return pd.DataFrame(columns=HIST_COLUMNS)
    try:
        return _records_to_hist_df(ws.get_all_records())
    except Exception as e:
        st.error(f"讀取施工明細失敗: {e}")
        return pd.DataFrame(columns=HIST_COLUMNS)

@st.cache_data(ttl=60, show_spinner=False)
def load_history(_ss, ws_name):
    """施工明細快取 60 秒：拉滑桿、點地圖不會每次都重讀整張表。寫入後會主動清除。"""
    return fetch_history_fresh(_ss, ws_name)

# ============================================================
# 樁位/邊界資料來源：DXF 自動讀取 或 舊版 CSV 上傳
# ============================================================
def _load_dxf_doc(file_bytes):
    """
    容錯讀取 DXF：優先用標準讀取，失敗或發現結構問題就改用 ezdxf.recover
    (Revit/Civil3D 等第三方軟體匯出的DXF常有非標準結構，recover模式會自動修復再讀取)
    """
    with tempfile.NamedTemporaryFile(suffix='.dxf', delete=False) as tmp:
        tmp.write(file_bytes)
        tmp_path = tmp.name
    try:
        try:
            doc = ezdxf.readfile(tmp_path)
        except Exception:
            from ezdxf import recover
            doc, auditor = recover.readfile(tmp_path)
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
    return doc

@st.cache_data(show_spinner="🔍 掃描 DXF 內容中...")
def scan_dxf_summary(file_bytes):
    """掃描DXF，列出每個圖層上各種圖元的數量、以及每個圖層上INSERT圖塊的名稱與數量，供使用者對照設定"""
    doc = _load_dxf_doc(file_bytes)
    msp = doc.modelspace()
    layer_entity_counter = {}
    insert_block_counter = {}
    for e in msp:
        try:
            layer = e.dxf.layer
        except Exception:
            layer = '(無圖層)'
        et = e.dxftype()
        key = (layer, et)
        layer_entity_counter[key] = layer_entity_counter.get(key, 0) + 1
        if et == 'INSERT':
            try:
                bkey = (layer, e.dxf.name)
                insert_block_counter[bkey] = insert_block_counter.get(bkey, 0) + 1
            except Exception:
                pass
    df_layer = pd.DataFrame(
        [{'圖層': k[0], '圖元類型': k[1], '數量': v} for k, v in layer_entity_counter.items()]
    ).sort_values(['圖層', '數量'], ascending=[True, False])
    df_block = pd.DataFrame(
        [{'圖層': k[0], '圖塊名稱': k[1], '數量': v} for k, v in insert_block_counter.items()]
    ).sort_values('數量', ascending=False)
    return df_layer, df_block

def parse_dxf(file_bytes, pile_source, pile_block, boundary_layer, match_radius=800, label_pattern=''):
    """
    讀取 DXF：
    - pile_source == 'block' : 抓指定「圖塊(Block)」的插入點當樁位 (pile_block = 圖塊名稱，支援部分包含比對)
    - pile_source == 'circle': 抓指定「圖層」上的圓形(CIRCLE)圓心當樁位 (pile_block = 圖層名稱；留空則不篩選圖層)
    - pile_source == 'point' : 抓指定「圖層」上的點(POINT)當樁位 (pile_block = 圖層名稱；留空則不篩選圖層)
    - pile_source == 'text'  : 沒有另外的幾何符號，直接把文字本身的座標當樁位
    再抓「距離最近的文字」當樁號 (text 模式除外，樁號就是文字內容本身)。
    如果同一個樁位符號旁邊有好幾行不同文字 (例如樁號+標高兩行都貼在一起)，
    可用 label_pattern (正規表示式，如 ^P\\d+$) 指定「正確樁號長什麼樣子」，
    程式會優先在符合格式的文字裡挑最近的，避免抓錯成旁邊不相干的文字。
    boundary_layer 留空則不畫開挖邊界。
    """
    doc = _load_dxf_doc(file_bytes)
    msp = doc.modelspace()

    texts = []
    for e in msp.query('TEXT MTEXT'):
        try:
            if e.dxftype() == 'MTEXT':
                content = e.plain_text() if hasattr(e, 'plain_text') else e.text
                ins = e.dxf.insert
            else:
                content = e.dxf.text
                ins = e.dxf.insert
            texts.append((ins.x, ins.y, str(content)))
        except Exception:
            continue
    texts_df = pd.DataFrame(texts, columns=['X', 'Y', '內容'])

    label_pattern = (label_pattern or '').strip()
    label_re = None
    if label_pattern:
        try:
            label_re = re.compile(label_pattern, re.IGNORECASE)
        except re.error:
            label_re = None

    pile_block = (pile_block or '').strip()

    if pile_source == 'text':
        # 沒有幾何符號，文字本身的位置就是樁位，文字內容就是樁號
        if texts_df.empty:
            piles_df = pd.DataFrame(columns=['X', 'Y', '樁號', '數字'])
        else:
            piles_df = texts_df.rename(columns={'內容': '樁號'}).copy()
            piles_df['樁號'] = piles_df['樁號'].astype(str).str.strip().str.upper()
            if label_re is not None:
                piles_df = piles_df[piles_df['樁號'].apply(lambda t: bool(label_re.search(t)))]
            else:
                piles_df = piles_df[piles_df['樁號'].str.contains(r'\d', regex=True, na=False)]
            piles_df['數字'] = piles_df['樁號'].str.extract(r'(\d+)').fillna(0).astype(int)
            piles_df = piles_df.drop_duplicates(subset=['樁號']).dropna(subset=['X', 'Y']).sort_values('數字').reset_index(drop=True)
    else:
        piles = []
        if pile_source == 'block':
            all_inserts = list(msp.query('INSERT'))
            pb_norm = pile_block.upper()
            exact = [e for e in all_inserts if getattr(e.dxf, 'name', '').strip().upper() == pb_norm]
            candidates = exact if exact else [e for e in all_inserts if pb_norm in getattr(e.dxf, 'name', '').strip().upper()]
            for e in candidates:
                try:
                    ins = e.dxf.insert
                    piles.append((ins.x, ins.y))
                except Exception:
                    continue
        elif pile_source == 'circle':
            for e in msp.query('CIRCLE'):
                try:
                    if (not pile_block) or e.dxf.layer.strip() == pile_block:
                        c = e.dxf.center
                        piles.append((c.x, c.y))
                except Exception:
                    continue
        elif pile_source == 'point':
            for e in msp.query('POINT'):
                try:
                    if (not pile_block) or e.dxf.layer.strip() == pile_block:
                        loc = e.dxf.location
                        piles.append((loc.x, loc.y))
                except Exception:
                    continue

        piles_df = pd.DataFrame(piles, columns=['X', 'Y'])

        texts_match_mask = None
        if label_re is not None and not texts_df.empty:
            texts_match_mask = texts_df['內容'].apply(lambda t: bool(label_re.search(str(t))))

        def get_nearest_text(px, py):
            if texts_df.empty:
                return "未命名"
            dist = np.sqrt((texts_df['X'] - px) ** 2 + (texts_df['Y'] - py) ** 2)
            # 如果有指定格式規則，優先在符合格式的候選文字裡挑最近的
            if texts_match_mask is not None and texts_match_mask.any():
                dist_matched = dist[texts_match_mask]
                idx = dist_matched.idxmin()
                if dist_matched[idx] < match_radius:
                    return str(texts_df.loc[idx, '內容']).strip()
            idx = dist.idxmin()
            if dist[idx] < match_radius:
                return str(texts_df.loc[idx, '內容']).strip()
            return "未命名"

        if not piles_df.empty:
            piles_df['樁號'] = piles_df.apply(lambda r: get_nearest_text(r['X'], r['Y']), axis=1)
            piles_df['樁號'] = piles_df['樁號'].astype(str).str.strip().str.upper()
            piles_df['數字'] = piles_df['樁號'].str.extract(r'(\d+)').fillna(0).astype(int)
            piles_df = piles_df.drop_duplicates(subset=['樁號']).dropna(subset=['X', 'Y']).sort_values('數字').reset_index(drop=True)
        else:
            piles_df = pd.DataFrame(columns=['X', 'Y', '樁號', '數字'])

    loops = []
    boundary_layer = (boundary_layer or '').strip()
    if boundary_layer:
        for e in msp.query('LWPOLYLINE'):
            try:
                if e.dxf.layer == boundary_layer:
                    pts = [(p[0], p[1]) for p in e.get_points()]
                    if pts:
                        loops.append(pts)
            except Exception:
                continue
        for e in msp.query('POLYLINE'):
            try:
                if e.dxf.layer == boundary_layer:
                    pts = [(v.dxf.location.x, v.dxf.location.y) for v in e.vertices]
                    if pts:
                        loops.append(pts)
            except Exception:
                continue

    return piles_df, loops

def parse_legacy_csv(boundary_file, pile_file, pile_block):
    """舊版 CSV 匯入路徑 (相容舊工地資料)"""
    try:
        try:
            df_b = pd.read_csv(boundary_file, encoding='utf-8')
        except Exception:
            boundary_file.seek(0)
            df_b = pd.read_csv(boundary_file, encoding='big5')
        x_col = next((c for c in df_b.columns if 'X' in c.upper() or '座標' in c), None)
        y_col = next((c for c in df_b.columns if 'Y' in c.upper() or '座標' in c), None)
        text_col = next((c for c in df_b.columns if '內容' in c or '值' in c or '樁號' in c), None)
        df_b['樁號'] = df_b[text_col].apply(lambda x: re.sub(r'\\[^;]+;|[{}]', '', str(x)).strip().upper())
        df_b = df_b[df_b['樁號'].str.match(r'^P\d+$')]
        df_b['數字'] = df_b['樁號'].str.extract(r'(\d+)').astype(int)
        df_b['X'] = pd.to_numeric(df_b[x_col], errors='coerce')
        df_b['Y'] = pd.to_numeric(df_b[y_col], errors='coerce')
        df_b = df_b.dropna(subset=['X', 'Y']).sort_values('數字')
        loop_pts = list(zip(df_b['X'], df_b['Y']))
        loops = [loop_pts] if loop_pts else []
    except Exception as e:
        st.error(f"邊界CSV讀取失敗: {e}")
        loops = []

    try:
        try:
            df_p = pd.read_csv(pile_file, encoding='utf-8')
        except Exception:
            pile_file.seek(0)
            df_p = pd.read_csv(pile_file, encoding='big5')
        texts = df_p[df_p['名稱'].isin(['文字', '多行文字']) & df_p['內容'].notnull()][['內容', '位置 X', '位置 Y']].copy()
        texts.rename(columns={'位置 X': 'X', '位置 Y': 'Y'}, inplace=True)
        texts.dropna(subset=['X', 'Y'], inplace=True)

        piles = df_p[df_p['名稱'] == pile_block][['位置 X', '位置 Y']].copy()
        piles.rename(columns={'位置 X': 'X', '位置 Y': 'Y'}, inplace=True)
        piles.dropna(subset=['X', 'Y'], inplace=True)

        def get_nearest_text(px, py):
            if len(texts) == 0:
                return "未命名"
            dist = np.sqrt((texts['X'] - px) ** 2 + (texts['Y'] - py) ** 2)
            idx = dist.idxmin()
            if dist[idx] < 800:
                return str(texts.loc[idx, '內容']).strip()
            return "未命名"

        piles['樁號'] = piles.apply(lambda r: get_nearest_text(r['X'], r['Y']), axis=1)
        piles['樁號'] = piles['樁號'].astype(str).str.strip().str.upper()
        piles['數字'] = piles['樁號'].str.extract(r'(\d+)').fillna(0).astype(int)
        piles_df = piles.drop_duplicates(subset=['樁號']).dropna(subset=['X', 'Y']).sort_values('數字').reset_index(drop=True)
    except Exception as e:
        st.error(f"樁位CSV讀取失敗: {e}")
        piles_df = pd.DataFrame(columns=['X', 'Y', '樁號', '數字'])

    return piles_df, loops

# ============================================================
# 樁位/邊界資料永久儲存 (解析完存進試算表，之後直接讀取，不用每次重傳DXF)
# ============================================================
PILE_DATA_COLUMNS = ['樁號', 'X', 'Y', '數字']
BOUNDARY_COLUMNS = ['loop_index', 'points_json']

def save_piles_to_sheet(ss, site_id, piles_df):
    ws = get_ws(ss, f"{site_id}_樁位資料", PILE_DATA_COLUMNS)
    if ws is None:
        return
    ws.clear()
    if piles_df is None or piles_df.empty:
        ws.append_row(PILE_DATA_COLUMNS)
    else:
        rows = [PILE_DATA_COLUMNS] + piles_df[PILE_DATA_COLUMNS].astype(str).values.tolist()
        ws.append_rows(rows)
    load_piles_from_sheet.clear()

@st.cache_data(ttl=300)
def load_piles_from_sheet(_ss, site_id):
    ws = get_ws(_ss, f"{site_id}_樁位資料", PILE_DATA_COLUMNS)
    if ws is None:
        return pd.DataFrame(columns=['X', 'Y', '樁號', '數字'])
    records = ws.get_all_records()
    if not records:
        return pd.DataFrame(columns=['X', 'Y', '樁號', '數字'])
    df = pd.DataFrame(records)
    df['X'] = pd.to_numeric(df['X'], errors='coerce')
    df['Y'] = pd.to_numeric(df['Y'], errors='coerce')
    df['數字'] = pd.to_numeric(df['數字'], errors='coerce').fillna(0).astype(int)
    df['樁號'] = df['樁號'].astype(str).str.strip().str.upper()
    return df.dropna(subset=['X', 'Y']).sort_values('數字').reset_index(drop=True)

def save_boundary_to_sheet(ss, site_id, loops):
    ws = get_ws(ss, f"{site_id}_邊界", BOUNDARY_COLUMNS)
    if ws is None:
        return
    ws.clear()
    rows = [BOUNDARY_COLUMNS]
    for i, loop in enumerate(loops or []):
        pts = [[round(float(x), 2), round(float(y), 2)] for x, y in loop]
        rows.append([str(i), json.dumps(pts)])
    if len(rows) == 1:
        ws.append_row(BOUNDARY_COLUMNS)
    else:
        ws.append_rows(rows)
    load_boundary_from_sheet.clear()

@st.cache_data(ttl=300)
def load_boundary_from_sheet(_ss, site_id):
    ws = get_ws(_ss, f"{site_id}_邊界", BOUNDARY_COLUMNS)
    if ws is None:
        return []
    records = ws.get_all_records()
    loops = []
    for r in records:
        try:
            pts = json.loads(r['points_json'])
            loops.append([(p[0], p[1]) for p in pts])
        except Exception:
            continue
    return loops

@st.cache_data(show_spinner="🔍 判讀檔案中...", max_entries=20)
def _si_extract(name, data):
    return si.extract_features(name, data)

def render_smart_import():
    """一鍵匯入：上傳檔案 → 自動判讀 → 預覽 → (有需要再微調) → 存檔"""
    if si is None:
        st.error("找不到 smart_import.py，請確認檔案有上傳到 GitHub。")
        return
    st.caption("支援 **DXF、DWG、PDF (CAD 直接輸出的)、Excel / CSV 樁位座標表、IFC**。"
               "可以一次選多個檔案，例如「座標表 ＋ 有開挖邊界的 DXF」。")
    files = st.file_uploader("上傳圖檔或樁位座標表", type=si.SUPPORTED_EXT, accept_multiple_files=True, key=f"smart_up_{site_id}")
    if not files:
        return
    feats_list, errors = [], []
    for f in files:
        try:
            feats_list.append(_si_extract(f.name, f.getvalue()))
        except si.ImportErrorFriendly as e:
            errors.append(str(e))
        except Exception as e:
            errors.append(f"{f.name}：讀取失敗 ({type(e).__name__}: {e})")
    for e in errors:
        st.error(e)
    if not feats_list:
        return

    k_sym, k_bnd, k_num, k_pre = (f"si_sym_{site_id}", f"si_bnd_{site_id}", f"si_num_{site_id}", f"si_pre_{site_id}")
    file_sig = "|".join(f"{f.name}:{f.size}" for f in files)
    if st.session_state.get(f"si_files_{site_id}") != file_sig:   # 換了檔案 → 選項回到自動
        for k in (k_sym, k_bnd, k_num):
            st.session_state.pop(k, None)
        st.session_state[f"si_files_{site_id}"] = file_sig

    sym_choice = st.session_state.get(k_sym)
    bnd_choice = st.session_state.get(k_bnd)
    numbering = st.session_state.get(k_num, "auto")
    prefix = st.session_state.get(k_pre, "P")
    try:
        res = si.assemble(feats_list, sym_choice, bnd_choice, numbering, prefix)
    except Exception as e:
        st.error(f"判讀失敗：{type(e).__name__}: {e}")
        return
    piles, loops = res["piles"], res["loops"]

    c1, c2, c3 = st.columns(3)
    c1.metric("樁位", f"{len(piles)} 支")
    c2.metric("開挖邊界", f"{len(loops)} 條")
    if len(piles):
        c3.metric("樁號範圍", f"{piles['樁號'].iloc[0]} ~ {piles['樁號'].iloc[-1]}")
    for w in res["warnings"]:
        st.warning(w)
    with st.expander("🔎 判讀過程", expanded=False):
        for n in res["notes"]:
            st.caption("• " + n)

    if len(piles):
        fig_pre = go.Figure()
        for lp in loops:
            xs = [p[0] for p in lp] + [lp[0][0]]; ys = [p[1] for p in lp] + [lp[0][1]]
            fig_pre.add_trace(go.Scatter(x=xs, y=ys, mode="lines", line=dict(color="#BBBBBB", width=2), hoverinfo="skip", showlegend=False))
        auto_named = piles["樁號"].str.match(r"^U\d+$")
        fig_pre.add_trace(go.Scatter(
            x=piles["X"], y=piles["Y"], mode="markers+text" if len(piles) <= 600 else "markers",
            text=piles["樁號"], textposition="top right", textfont=dict(size=9),
            marker=dict(size=7, color=np.where(auto_named, "#E4572E", "#1F77B4")),
            hovertext=piles["樁號"], hoverinfo="text", showlegend=False))
        fig_pre.update_layout(height=520, margin=dict(l=0, r=0, t=10, b=0), plot_bgcolor="white",
                              xaxis_visible=False, yaxis=dict(scaleanchor="x", scaleratio=1, visible=False), dragmode="pan")
        st.plotly_chart(fig_pre, width="stretch", config={"scrollZoom": True}, key=f"si_preview_{site_id}")
        if auto_named.any():
            st.caption("🟠 橘色是找不到樁號、系統自動編號的樁。")

    with st.expander("🛠️ 判讀不對？在這裡調整", expanded=bool(res["warnings"])):
        sc = res["symbol_cands"]
        if sc:
            opts = list(range(len(sc)))
            st.selectbox("哪一種符號是樁？", opts, index=res["symbol_chosen"] or 0, key=k_sym,
                         format_func=lambda i: f"{sc[i]['desc']}　→ {sc[i]['n']} 個，配到 {sc[i]['matched']} 個樁號")
        bc = res["boundary_cands"]
        b_opts = [-1] + list(range(len(bc)))
        b_idx = b_opts.index(res["boundary_chosen"]) if res["boundary_chosen"] is not None else 0
        st.selectbox("開挖邊界用哪一組線？", b_opts, index=b_idx, key=k_bnd,
                     format_func=lambda i: "不畫開挖邊界" if i == -1 else f"{bc[i]['layer']} ({bc[i]['n']} 條線)" + ("　⚠️ 位置跟樁位對不起來" if bc[i].get("offside") else ""))
        if res["numbering"] is not None:
            cn1, cn2 = st.columns([2, 1])
            cn1.radio("自動編號方式", ["auto", "rows", "loop"], horizontal=True, key=k_num,
                      format_func=lambda m: {"auto": "自動", "rows": "由上而下、由左而右", "loop": "沿外圍順時針"}[m])
            cn2.text_input("樁號開頭", value=prefix, key=k_pre)

    if len(piles) == 0:
        st.error("沒有判讀到任何樁位，請在上面的「判讀不對？」換一種符號試試，或改上傳樁位座標表。")
        return

    # 判讀結果有變就放進暫存，下方會出現「💾 存成永久資料」
    res_sig = hashlib.md5((file_sig + piles.to_csv(index=False) + json.dumps(loops)).encode("utf-8")).hexdigest()
    if st.session_state.get(f"si_applied_{site_id}") != res_sig:
        st.session_state.site_dxf_cache[site_id] = piles
        st.session_state.site_boundary_cache[site_id] = loops
        st.session_state[f"si_applied_{site_id}"] = res_sig
        st.rerun()

df_base_raw = load_piles_from_sheet(ss, site_id)
boundary_loops = load_boundary_from_sheet(ss, site_id)
if df_base_raw.empty:
    df_base_raw = st.session_state.site_dxf_cache.get(site_id, pd.DataFrame(columns=['X', 'Y', '樁號', '數字']))
    boundary_loops = st.session_state.site_boundary_cache.get(site_id, [])

with st.expander("📐 樁位圖 / 邊界圖 資料來源設定", expanded=df_base_raw.empty):
    st.caption("解析完成後，記得按「💾 存成永久資料」寫入試算表，之後開這個工地就會自動讀取，不用再重傳DXF/CSV。")
    import_mode = st.radio("匯入方式", ["📥 一鍵匯入 (自動判讀)", "🛠️ 進階：DXF 手動設定", "📊 舊版 CSV (排樁座標.csv + 中間樁.csv)"],
                           horizontal=True, key=f"import_mode_{site_id}")

    if import_mode.startswith("📥"):
        render_smart_import()
    elif import_mode.startswith("🛠️"):
        if not EZDXF_READY:
            st.error("尚未安裝 ezdxf 套件，請在 requirements.txt 加入 `ezdxf` 後重新部署。")
        dxf_file = st.file_uploader("上傳工地 DXF 圖檔", type=['dxf'], key=f"dxf_up_{site_id}")
        if dxf_file is not None and EZDXF_READY:
            c_scan, c_parse = st.columns(2)
            if c_scan.button("🔍 掃描這份DXF的圖層/圖塊清單"):
                with st.spinner("掃描中..."):
                    try:
                        df_layer_scan, df_block_scan = scan_dxf_summary(dxf_file.getvalue())
                        st.session_state[f'scan_layer_{site_id}'] = df_layer_scan
                        st.session_state[f'scan_block_{site_id}'] = df_block_scan
                    except Exception as e:
                        st.error(f"掃描失敗: {e}")

            df_layer_scan = st.session_state.get(f'scan_layer_{site_id}')
            df_block_scan = st.session_state.get(f'scan_block_{site_id}')

            if df_layer_scan is not None:
                st.markdown("**各圖層的圖元數量：**")
                st.dataframe(df_layer_scan, width='stretch', height=200)

                st.markdown("**直接套用，不用打字/複製貼上 (避免打錯字)：**")
                if demo_mode:
                    st.caption("👀 訪客模式只能查看掃描結果，套用設定需要管理員密碼。")

                layer_options = sorted(df_layer_scan['圖層'].unique().tolist())
                cL1, cL2 = st.columns(2)
                with cL1:
                    pick_layer_for_pile = st.selectbox("選一個圖層 → 套用為「圖塊名稱/圖層名稱」欄位 (適用圓形/點模式)", [''] + layer_options, key=f"pick_layer_pile_{site_id}")
                    if pick_layer_for_pile and not demo_mode and st.button("✅ 套用為樁位圖層", key=f"apply_layer_pile_{site_id}"):
                        update_site_field(ss, site_id, 'dxf_pile_block', pick_layer_for_pile)
                        st.success(f"已套用：{pick_layer_for_pile}")
                        st.rerun()
                with cL2:
                    pick_layer_for_boundary = st.selectbox("選一個圖層 → 套用為「開挖邊界圖層」", [''] + layer_options, key=f"pick_layer_boundary_{site_id}")
                    if pick_layer_for_boundary and not demo_mode and st.button("✅ 套用為邊界圖層", key=f"apply_layer_boundary_{site_id}"):
                        update_site_field(ss, site_id, 'dxf_boundary_layer', pick_layer_for_boundary)
                        st.success(f"已套用：{pick_layer_for_boundary}")
                        st.rerun()

                st.markdown("**各圖層裡的圖塊(INSERT)名稱與數量：**")
                if df_block_scan is None or df_block_scan.empty:
                    st.caption("這份DXF裡沒有任何圖塊(INSERT)，如果樁位是圓形/點，請用上面的圖層清單選取。")
                else:
                    st.dataframe(df_block_scan, width='stretch', height=200)
                    block_options = df_block_scan['圖塊名稱'].unique().tolist()
                    pick_block = st.selectbox("選一個圖塊名稱 → 套用為「圖塊名稱」欄位 (適用圖塊模式)", [''] + block_options, key=f"pick_block_{site_id}")
                    if pick_block and not demo_mode and st.button("✅ 套用為樁位圖塊", key=f"apply_block_{site_id}"):
                        update_site_field(ss, site_id, 'dxf_pile_block', pick_block)
                        st.success(f"已套用：{pick_block}")
                        st.rerun()

            if c_parse.button("🔄 從 DXF 重新解析樁位與邊界"):
                with st.spinner("解析 DXF 中..."):
                    try:
                        piles_df, loops = parse_dxf(dxf_file.getvalue(), DXF_PILE_SOURCE, DXF_PILE_BLOCK, DXF_BOUNDARY_LAYER, MATCH_RADIUS, DXF_LABEL_PATTERN)
                        st.session_state.site_dxf_cache[site_id] = piles_df
                        st.session_state.site_boundary_cache[site_id] = loops
                        if piles_df.empty:
                            st.warning("⚠️ 解析完成，但讀到 0 支樁位，請先用左邊「掃描」按鈕確認圖層/圖塊名稱有沒有打對。")
                        else:
                            st.success(f"✅ 解析完成(暫存)：讀到 {len(piles_df)} 支樁位、{len(loops)} 條邊界線。確認沒問題後，記得往下按「💾 存成永久資料」，不然重新整理頁面就會消失。")
                        st.rerun()
                    except Exception as e:
                        st.error(f"DXF 解析失敗: {e}")
    else:
        c_up1, c_up2 = st.columns(2)
        boundary_csv = c_up1.file_uploader("排樁座標.csv (開挖邊界)", type=['csv'], key=f"bcsv_{site_id}")
        pile_csv = c_up2.file_uploader("中間樁.csv (樁位)", type=['csv'], key=f"pcsv_{site_id}")
        if boundary_csv is not None and pile_csv is not None:
            if st.button("🔄 從 CSV 重新解析樁位與邊界"):
                with st.spinner("解析 CSV 中..."):
                    piles_df, loops = parse_legacy_csv(boundary_csv, pile_csv, DXF_PILE_BLOCK)
                st.session_state.site_dxf_cache[site_id] = piles_df
                st.session_state.site_boundary_cache[site_id] = loops
                st.success(f"✅ 解析完成(暫存)：讀到 {len(piles_df)} 支樁位、{len(loops)} 條邊界線。確認沒問題後，記得往下按「💾 存成永久資料」，不然重新整理頁面就會消失。")
                st.rerun()

    pending_piles = st.session_state.site_dxf_cache.get(site_id)
    pending_loops = st.session_state.site_boundary_cache.get(site_id)
    if pending_piles is not None and not pending_piles.empty:
        st.info(f"📋 本次瀏覽器暫存了新解析結果：{len(pending_piles)} 支樁位、{len(pending_loops or [])} 條邊界線，尚未寫入試算表。")

        # 換圖前檢查：已經登錄過的樁號，在這次新解析的結果裡還找不找得到
        try:
            _hist_for_check = load_history(ss, HIST_WS_NAME)
            logged_piles = set(p for p in _hist_for_check['樁號'].astype(str).str.upper().str.strip() if p)
        except Exception:
            logged_piles = set()

        new_pile_set = set(pending_piles['樁號'].astype(str).str.upper().str.strip().values)
        missing_after_update = logged_piles - new_pile_set
        if missing_after_update:
            st.warning(
                f"⚠️ 換圖提醒：已經登錄過施工紀錄的 {len(missing_after_update)} 個樁號，在這次新解析的結果裡找不到對應樁位，"
                f"存檔後這些樁號會從地圖上消失(登錄紀錄本身不會被刪除，只是沒有座標可以顯示)。\n\n"
                f"找不到的樁號：{', '.join(sorted(missing_after_update)[:30])}" + (" ..." if len(missing_after_update) > 30 else "")
            )

        if not demo_mode and st.button("💾 存成永久資料 (寫入試算表，之後開網頁自動讀取，不用再重傳)", type="primary", key=f"save_persist_{site_id}"):
            with st.spinner("寫入試算表中..."):
                save_piles_to_sheet(ss, site_id, pending_piles)
                save_boundary_to_sheet(ss, site_id, pending_loops or [])
                if int(site_row.get('total_piles') or 0) != len(pending_piles):
                    update_site_fields(ss, site_id, {'total_piles': len(pending_piles)})   # 總支數跟著新圖更新
                del st.session_state.site_dxf_cache[site_id]
                if site_id in st.session_state.site_boundary_cache:
                    del st.session_state.site_boundary_cache[site_id]
            st.success("✅ 已存成永久資料，之後開這個工地會自動讀取，不用再上傳DXF/CSV。")
            st.rerun()

    if not df_base_raw.empty or boundary_loops:
        st.caption(f"✅ 目前使用永久資料：{len(df_base_raw)} 支樁位、{len(boundary_loops)} 條邊界線")

# ============================================================
# 額外樁位 (人工補充，取代舊版寫死的座標公式)
# ============================================================
@st.cache_data(ttl=30)
def load_extra_piles(_ss, ws_name):
    ws = get_ws(_ss, ws_name, EXTRA_COLUMNS)
    if ws is None:
        return pd.DataFrame(columns=EXTRA_COLUMNS)
    records = ws.get_all_records()
    if not records:
        return pd.DataFrame(columns=EXTRA_COLUMNS)
    return pd.DataFrame(records)

def save_extra_piles(ss, ws_name, df):
    ws = get_ws(ss, ws_name, EXTRA_COLUMNS)
    if ws is None:
        return
    ws.clear()
    rows = [EXTRA_COLUMNS] + df[EXTRA_COLUMNS].astype(str).values.tolist()
    ws.append_rows(rows)
    load_extra_piles.clear()

df_extra = load_extra_piles(ss, EXTRA_WS_NAME)

with st.expander("➕ 額外樁位管理 (DXF/CSV 抓不到、需人工補充的樁位，如場外預留樁)", expanded=False):
    edited_extra = st.data_editor(
        df_extra if not df_extra.empty else pd.DataFrame(columns=EXTRA_COLUMNS),
        num_rows="dynamic", width='stretch', key=f"extra_editor_{site_id}",
        disabled=demo_mode
    )
    if not demo_mode:
        if st.button("💾 儲存額外樁位設定"):
            save_extra_piles(ss, EXTRA_WS_NAME, edited_extra.dropna(subset=['樁號']))
            st.success("✅ 已儲存")
            st.rerun()
    else:
        st.caption("👀 訪客模式無法編輯，僅供預覽")

if not df_extra.empty:
    df_extra_clean = df_extra.copy()
    df_extra_clean['X'] = pd.to_numeric(df_extra_clean['X'], errors='coerce')
    df_extra_clean['Y'] = pd.to_numeric(df_extra_clean['Y'], errors='coerce')
    df_extra_clean['樁號'] = df_extra_clean['樁號'].astype(str).str.strip().str.upper()
    df_extra_clean = df_extra_clean.dropna(subset=['X', 'Y'])
    df_extra_clean['數字'] = df_extra_clean['樁號'].str.extract(r'(\d+)').fillna(0).astype(int)
    df_base = pd.concat([df_base_raw, df_extra_clean[['X', 'Y', '樁號', '數字']]], ignore_index=True)
else:
    df_base = df_base_raw.copy()

if not df_base.empty:
    df_base = df_base.drop_duplicates(subset=['樁號']).dropna(subset=['X', 'Y']).sort_values('數字').reset_index(drop=True)

def infer_pile_prefix(df_b):
    """從實際解析出來的樁號自動推斷字首規律 (取出現次數最多的英文字首)，不用手動填兩次"""
    if df_b is None or df_b.empty:
        return ''
    prefixes = df_b['樁號'].astype(str).str.extract(r'^([A-Za-z\-]*)\d+')[0].fillna('')
    prefixes = prefixes[prefixes != '']
    if prefixes.empty:
        return ''
    mode = prefixes.mode()
    return mode.iloc[0] if not mode.empty else ''

if not PILE_PREFIX:
    PILE_PREFIX = infer_pile_prefix(df_base)

# 工地清單的總支數沒填或填 0 時，改用樁位圖實際解析出的支數 (避免推算登錄的輸入框出錯)
if TOTAL_PILES <= 0 and df_base is not None and not df_base.empty:
    TOTAL_PILES = len(df_base)
TOTAL_PILES = max(int(TOTAL_PILES), 1)

# 因為樁位與邊界現在來自同一份 DXF (同一個座標系統)，不再需要舊版那段
# 手動校正 P1 vs 中間樁1號 座標偏移的 hack。若你的樁位/邊界仍分屬不同來源檔案
# 導致座標系統不一致，可在下面自行加回一段座標平移邏輯。

# ============================================================
# 每工地系統設定 (PDF排版/字體大小等)
# ============================================================
def load_settings(ss, ws_name, site_row):
    default_settings = {
        "pdf_loc_note_right": str(site_row.get('pdf_loc_note_right', '')),
        "pdf_loc_note_left": str(site_row.get('pdf_loc_note_left', '')),
        "pdf_week_est": int(site_row['pdf_week_est']) if str(site_row.get('pdf_week_est', '')).strip() else 20,
        "fig_scale": 1.5, "marker_size": 180, "lbl_fontsize": 18, "text_offset": 20,
        "pos_title_y": 0.90, "pos_info_x": 0.05, "pos_info_y": 0.85,
        "pos_loc_x": 0.70, "pos_loc_y": 0.95, "pos_loc_x_left": 0.22, "pos_loc_y_left": 0.55,
        "pos_leg_x": 0.00, "pos_leg_y": 0.00,
        "pos_img_a_x": 0.35, "pos_img_a_y": 0.10, "pos_img_a_w": 0.30,
        "pos_img_b_x": 0.68, "pos_img_b_y": 0.10, "pos_img_b_w": 0.30,
        "layout_auto": 1, "layout_json": ""
    }
    ws = get_ws(ss, ws_name, ['Key', 'Value'])
    if ws is None:
        return default_settings
    try:
        records = ws.get_all_records()
        loaded = {}
        for r in records:
            k = r.get('Key'); v = r.get('Value')
            if k in default_settings:
                if isinstance(default_settings[k], int):
                    loaded[k] = int(float(v))
                elif isinstance(default_settings[k], float):
                    loaded[k] = float(v)
                else:
                    loaded[k] = str(v)
        return {**default_settings, **loaded}
    except Exception:
        return default_settings

def save_settings(ss, ws_name, settings_dict):
    ws = get_ws(ss, ws_name, ['Key', 'Value'])
    if ws is None:
        return
    ws.clear()
    out = [['Key', 'Value']]
    for k, v in settings_dict.items():
        out.append([k, str(v)])
    ws.append_rows(out)

if 'ui_settings' not in st.session_state or st.session_state.get('ui_settings_site') != site_id:
    st.session_state.ui_settings = load_settings(ss, SETTINGS_WS_NAME, site_row)
    st.session_state.ui_settings_site = site_id
s = st.session_state.ui_settings

# PDF 排版：手動拖曳過的排版 (依 全區/A/B/AB 四種模式各存一份) + 是否自動排版
# 換工地、或舊的瀏覽器分頁還沒有這兩個值時，都從設定重新讀取
if st.session_state.get('pdf_layout_site') != site_id or 'pdf_layouts' not in st.session_state or 'pdf_auto' not in st.session_state:
    try:
        _lj = json.loads(s.get('layout_json') or '{}')
        st.session_state.pdf_layouts = _lj if isinstance(_lj, dict) else {}
    except Exception:
        st.session_state.pdf_layouts = {}
    _la = s.get('layout_auto', 1)
    try:
        st.session_state.pdf_auto = bool(int(float(_la))) if str(_la).strip() != '' else True
    except Exception:
        st.session_state.pdf_auto = True
    st.session_state.pdf_layout_site = site_id

if "pdf_loc_note_right" not in st.session_state or st.session_state.get('_last_site') != site_id:
    st.session_state["pdf_loc_note_right"] = s['pdf_loc_note_right']
    st.session_state["pdf_loc_note_left"] = s['pdf_loc_note_left']
    st.session_state["pdf_week_est"] = int(s.get('pdf_week_est', 20))
    st.session_state['_last_site'] = site_id

# ============================================================
# 施工明細 (每工地各自一張分頁)
# ============================================================
sh_main = get_ws(ss, HIST_WS_NAME, HIST_COLUMNS)
df_history_cloud = load_history(ss, HIST_WS_NAME).copy()

if 'df_history_local' not in st.session_state or st.session_state.get('_hist_site') != site_id or not demo_mode:
    st.session_state.df_history_local = df_history_cloud.copy()
    st.session_state['_hist_site'] = site_id

df_history_full = (st.session_state.df_history_local if demo_mode else df_history_cloud).copy()
if not df_history_full.empty:
    df_history_full['施工日期_DT'] = pd.to_datetime(df_history_full['施工日期'], errors='coerce')
else:
    df_history_full['施工日期_DT'] = pd.Series(dtype='datetime64[ns]')

# ============================================================
# 樁號區間解析 (通用版：任何「英文字首+數字」區間都支援)
# ============================================================
def parse_range_generic(raw_str, total_piles, default_prefix=''):
    """
    解析樁號區間文字。如果輸入本身已經帶字首 (如 BC1-BC6、A1) 就照原樣使用；
    如果輸入是純數字 (如 27-30、65)，且工地本身有預設字首，會自動補上，
    不用每次都手動打字首。
    """
    default_prefix = (default_prefix or '').strip().upper()
    plist = []
    if raw_str:
        pts = re.split(r'[,\s]+', raw_str.strip())
        for pt in pts:
            if not pt:
                continue
            if '-' in pt:
                m = re.match(r'^([A-Za-z]*)(\d+)-([A-Za-z]*)(\d+)$', pt.upper())
                if m:
                    p1, n1, p2, n2 = m.groups()
                    prefix = p1 or p2 or default_prefix
                    n1, n2 = int(n1), int(n2)
                    if prefix:
                        for n in range(min(n1, n2), max(n1, n2) + 1):
                            plist.append(f"{prefix}{n}")
                    else:
                        if n1 <= n2:
                            for n in range(n1, n2 + 1):
                                plist.append(f"{n}")
                        else:
                            for n in range(n1, total_piles + 1):
                                plist.append(f"{n}")
                            for n in range(1, n2 + 1):
                                plist.append(f"{n}")
            else:
                token = pt.upper()
                if default_prefix and re.match(r'^\d+$', token):
                    token = f"{default_prefix}{token}"
                plist.append(token)
    return list(dict.fromkeys(plist))

st.markdown("### 📝 進度登錄")
c1, c2, c3 = st.columns([1, 1, 2])
work_date = c1.date_input("日期")
machine = c2.radio("機台", ["A車", "B車"], horizontal=True)
mode = c3.radio("模式", ["4支一循環", "2支一循環", "單支施作"], horizontal=True)
step = 4 if "4支" in mode else (2 if "2支" in mode else 1)

def save_data(piles, hist_df):
    if not piles:
        return
    m_data = hist_df[hist_df['機台'] == machine]
    seq = pd.to_numeric(m_data['施作順序'], errors='coerce').max() if not m_data.empty else 0
    seq = 0 if pd.isna(seq) else int(seq)
    new_d = []
    for p in piles:
        p = p.upper().strip()
        if p not in hist_df['樁號'].values:
            seq += 1
            if df_base is not None and not df_base.empty:
                b = df_base[df_base['樁號'] == p]
                x, y = (b['X'].iloc[0], b['Y'].iloc[0]) if not b.empty else (0, 0)
            else:
                x, y = 0, 0
            new_d.append([p, str(work_date), machine, int(seq), float(x), float(y)])
    if new_d:
        if demo_mode:
            new_df = pd.DataFrame(new_d, columns=HIST_COLUMNS)
            st.session_state.df_history_local = pd.concat([st.session_state.df_history_local, new_df], ignore_index=True)
            st.toast("👀 沙盒試用：已模擬寫入網頁暫存變數，後台無變動。")
            st.rerun()
        else:
            if sh_main is not None:
                sh_main.append_rows(new_d)
                load_history.clear()
                st.toast(f"✅ 已登錄 {len(new_d)} 支")
                st.rerun()

def process_and_save(plist):
    if not plist:
        return
    clean_plist = list(dict.fromkeys([p.upper().strip() for p in plist if p and p.strip()]))

    # 1) 樁號必須存在於樁位圖 (防止打錯字，例如 P1O、P2600 被默默寫成座標 0,0)
    if df_base is not None and not df_base.empty:
        valid_piles = set(df_base['樁號'].astype(str).str.upper().str.strip())
        unknown = [p for p in clean_plist if p not in valid_piles]
        if unknown:
            unk_str = ", ".join(unknown[:30]) + (" ..." if len(unknown) > 30 else "")
            st.error(f"🛑 **登錄暫停！** 以下 {len(unknown)} 個樁號不在這個工地的樁位圖上：【 **{unk_str}** 】\n\n"
                     f"請確認是否打錯字。如果是圖上沒有的樁 (例如場外預留樁)，請先到上方「➕ 額外樁位管理」補上座標。")
            return
    else:
        st.warning("⚠️ 這個工地還沒有樁位圖資料，無法檢查樁號是否打錯，紀錄會以座標 (0,0) 寫入。")

    # 2) 重複檢查：管理員模式寫入前重新讀一次雲端最新資料，避免兩人同時登錄造成重複或順序號衝突
    hist_now = df_history_full if demo_mode else fetch_history_fresh(ss, HIST_WS_NAME)
    existing_piles = set(hist_now['樁號'].values)
    duplicates = [p for p in clean_plist if p in existing_piles]
    if duplicates:
        dup_str = ", ".join(duplicates)
        st.error(f"🛑 **登錄暫停！** 檢測到以下樁號已存在於資料庫中：【 **{dup_str}** 】\n\n為避免資料異常，已暫停本次寫入，請修改確認後再重新登錄。")
    else:
        save_data(clean_plist, hist_now)

def renumber_sequences(df):
    """依 機台 → 施工日期 → 原施作順序 重新編排連號 (刪除紀錄後不會跳號)"""
    if df.empty:
        return df
    df = df.copy()
    df['_dt'] = pd.to_datetime(df['施工日期'], errors='coerce')
    df['_seq'] = pd.to_numeric(df['施作順序'], errors='coerce')
    df = df.sort_values(['機台', '_dt', '_seq'], na_position='last')
    df['施作順序'] = df.groupby('機台').cumcount() + 1
    return df.drop(columns=['_dt', '_seq']).sort_index()

def delete_history_records(piles_to_delete, renumber=True):
    """刪除指定樁號的施工紀錄。先覆寫新內容、再清掉多出來的尾巴列，過程中不會出現整張表被清空的空窗。"""
    targets = set(p.upper().strip() for p in piles_to_delete)
    if demo_mode:
        local = st.session_state.df_history_local
        local = local[~local['樁號'].isin(targets)]
        if renumber:
            local = renumber_sequences(local)
        st.session_state.df_history_local = local.reset_index(drop=True)
        st.toast("👀 沙盒試用：僅刪除網頁暫存資料，後台無變動。")
        return True
    if sh_main is None:
        return False
    all_values = sh_main.get_all_values()
    if not all_values:
        return False
    header = all_values[0]
    old_rows = all_values[1:]
    if '樁號' not in header:
        st.error("施工明細表頭找不到「樁號」欄位，無法刪除。")
        return False
    df_all = pd.DataFrame(old_rows, columns=header)
    df_keep = df_all[~df_all['樁號'].astype(str).str.upper().str.strip().isin(targets)]
    if renumber and {'機台', '施作順序', '施工日期'}.issubset(df_keep.columns):
        df_keep = renumber_sequences(df_keep)
    new_rows = df_keep.astype(str).values.tolist()
    sh_main.update('A1', [header] + new_rows, value_input_option='USER_ENTERED')
    if len(old_rows) > len(new_rows):
        first_blank = len(new_rows) + 2
        last_row = len(old_rows) + 1
        last_col = xlsxwriter.utility.xl_col_to_name(len(header) - 1)
        sh_main.batch_clear([f"A{first_blank}:{last_col}{last_row}"])
    load_history.clear()
    return True

t1, t2 = st.tabs(["🎯 推算", "✏️ 手動"])
with t1:
    with st.form("a"):
        cc1, cc2, cc3 = st.columns(3)
        prefix_hint = f"（目前工地字首：{PILE_PREFIX}）" if PILE_PREFIX else "（目前工地無字首，純數字）"
        st.caption(f"樁號格式 {prefix_hint}")
        sp = cc1.number_input("起始號碼 (不含字首)", 1, TOTAL_PILES, 1)
        dr = cc2.radio("方向", ["遞增", "遞減"])
        ct = cc3.number_input("數量", 1, 200, 10)
        if st.form_submit_button("執行登錄"):
            plist = []
            cur = sp
            for _ in range(int(ct)):
                if 1 <= cur <= TOTAL_PILES:
                    plist.append(f"{PILE_PREFIX}{cur}")
                cur = cur + step if dr == "遞增" else cur - step
            process_and_save(plist)

with t2:
    with st.form("m"):
        raw = st.text_input("區間 (支援直接輸入文字與數字，例如 A1-A3, BC1-BC6, 27-30, P1-P50)")
        if st.form_submit_button("執行登錄"):
            process_and_save(parse_range_generic(raw, TOTAL_PILES, PILE_PREFIX))

with st.expander("🗑️ 刪除 / 更正登錄紀錄 (登錯樁號時使用)", expanded=False):
    if df_history_full.empty:
        st.caption("目前沒有任何登錄紀錄。")
    else:
        _h = df_history_full.copy()
        _h['_seq_num'] = pd.to_numeric(_h['施作順序'], errors='coerce')
        _h = _h.sort_values(['施工日期_DT', '_seq_num'], ascending=False, na_position='last')
        latest_day = _h['施工日期'].iloc[0]
        latest_day_piles = _h[_h['施工日期'] == latest_day]['樁號'].tolist()
        st.caption(f"最近一天登錄 ({latest_day})：{', '.join(latest_day_piles[:40])}" + (" ..." if len(latest_day_piles) > 40 else ""))
        all_logged = _h['樁號'].tolist()
        to_delete = st.multiselect("選擇要刪除的樁號 (可直接打字搜尋)", all_logged, key=f"del_sel_{site_id}")
        do_renumber = st.checkbox("刪除後重新編排施作順序 (避免跳號)", value=True, key=f"del_renum_{site_id}")
        confirm_del = st.checkbox("我確認要刪除以上紀錄 (刪除後無法復原)", key=f"del_confirm_{site_id}")
        if st.button("🗑️ 刪除選取紀錄", disabled=not (to_delete and confirm_del), key=f"del_btn_{site_id}"):
            if delete_history_records(to_delete, do_renumber):
                st.success(f"✅ 已刪除 {len(to_delete)} 筆紀錄")
                st.rerun()
        if demo_mode:
            st.caption("👀 訪客模式刪除只影響網頁暫存，不會動到雲端資料。")

st.divider()

st.markdown("### 🔍 歷史狀態查詢 (時光機)")
df_history_plot = df_history_full.copy()
pdf_report_date = datetime.date.today()
selected_query_date = "最新進度 (預設)"

if not df_history_full.empty:
    unique_dates = sorted(df_history_full['施工日期'].dropna().unique(), reverse=True)
    unique_dates.insert(0, "最新進度 (預設)")
    selected_query_date = st.selectbox("選擇日期 (下方數據、地圖與報表將同步時光倒流至該日狀態)：", unique_dates, key="query_date_picker")

    if selected_query_date != "最新進度 (預設)":
        target_dt = pd.to_datetime(selected_query_date)
        pdf_report_date = target_dt.date()
        df_history_plot = df_history_full[df_history_full['施工日期_DT'] <= target_dt].copy()

        df_date_filtered = df_history_full[df_history_full['施工日期'] == selected_query_date]
        q_a = len(df_date_filtered[df_date_filtered['機台'].astype(str).str.upper().str.contains('A')])
        q_b = len(df_date_filtered[df_date_filtered['機台'].astype(str).str.upper().str.contains('B')])
        st.info(f"📅 【{selected_query_date} 當日施作明細】 共 {len(df_date_filtered)} 支 (A機：{q_a} 支，B機：{q_b} 支)")
        with st.expander("點擊展開當日打設清單"):
            st.dataframe(df_date_filtered[['樁號', '機台', '施作順序', '施工日期']], width='stretch')

total_done_auto = len(df_history_plot)
total_perc = (total_done_auto / TOTAL_PILES) * 100 if TOTAL_PILES > 0 else 0
today_done_auto_a = today_done_auto_b = cum_done_a = cum_done_b = this_week_done_a = this_week_done_b = 0
week_start_str = ""
today_state_key = ""

if not df_history_plot.empty:
    latest_dt = df_history_plot['施工日期_DT'].max()
    today_data = df_history_plot[df_history_plot['施工日期_DT'] == latest_dt]
    today_done_auto_a = len(today_data[today_data['機台'].astype(str).str.upper().str.contains('A')])
    today_done_auto_b = len(today_data[today_data['機台'].astype(str).str.upper().str.contains('B')])

    cum_done_a = len(df_history_plot[df_history_plot['機台'].astype(str).str.upper().str.contains('A')])
    cum_done_b = len(df_history_plot[df_history_plot['機台'].astype(str).str.upper().str.contains('B')])

    today_state_key = latest_dt.strftime('%m/%d')
    monday = latest_dt - pd.Timedelta(days=latest_dt.weekday())
    this_week_data = df_history_plot[df_history_plot['施工日期_DT'] >= monday]

    if not this_week_data.empty:
        earliest_this_week = this_week_data['施工日期_DT'].min()
        week_start_str = f"{earliest_this_week.year-1911}/{earliest_this_week.month:02d}/{earliest_this_week.day:02d}"
        this_week_done_a = len(this_week_data[this_week_data['機台'].astype(str).str.upper().str.contains('A')])
        this_week_done_b = len(this_week_data[this_week_data['機台'].astype(str).str.upper().str.contains('B')])
    else:
        week_start_str = f"{monday.year-1911}/{monday.month:02d}/{monday.day:02d}"

def process_status_logic(df_hist, df_b):
    if df_b is None or df_b.empty:
        return pd.DataFrame(columns=['X', 'Y', '樁號', '狀態', '標籤', '純順序', 'is_horizontal'])

    plot_df = df_b[['樁號', 'X', 'Y', '數字']].copy().sort_values('數字').reset_index(drop=True)
    dx = plot_df['X'].diff().bfill(); dy = plot_df['Y'].diff().bfill()
    dx_fwd = (plot_df['X'].shift(-1) - plot_df['X']).ffill(); dy_fwd = (plot_df['Y'].shift(-1) - plot_df['Y']).ffill()
    plot_df['is_horizontal'] = (dx + dx_fwd).abs() >= (dy + dy_fwd).abs()

    if df_hist.empty:
        plot_df['狀態'] = '未完成'; plot_df['標籤'] = plot_df['樁號']; plot_df['純順序'] = ""
        return plot_df

    hist = df_hist.copy()
    hist['標籤'] = hist.apply(lambda r: f"{r['樁號']}({str(r.get('機台','A'))[0]}{int(r.get('施作順序',0))})", axis=1)
    hist['純順序'] = hist.apply(lambda r: f"({str(r.get('機台','A'))[0]}{int(r.get('施作順序',0))})", axis=1)

    max_date = hist['施工日期_DT'].max(); monday_dt = max_date - pd.Timedelta(days=max_date.weekday())
    hist['狀態'] = hist['施工日期_DT'].apply(lambda dt: '未完成' if pd.isna(dt) else ('[已完成]' if dt < monday_dt else dt.strftime('%m/%d')))

    plot_df = plot_df.merge(hist[['樁號', '狀態', '標籤', '純順序']], on='樁號', how='left')
    plot_df['狀態'] = plot_df['狀態'].fillna('未完成'); plot_df['標籤'] = plot_df['標籤'].fillna(plot_df['樁號']); plot_df['純順序'] = plot_df['純順序'].fillna("")
    return plot_df

df_p = process_status_logic(df_history_plot, df_base)

def get_local_stats(sel_list, p_df):
    if not sel_list or p_df.empty:
        return 0, 0
    sub = p_df[p_df['樁號'].isin(sel_list)]
    total = len(sub)
    done = len(sub[sub['狀態'] != '未完成'])
    return done, total

def _typical_spacing(p_df):
    """相鄰樁 (依樁號順序) 的中位距離，用來決定自動截圖要往外多留多少"""
    if p_df is None or len(p_df) < 2:
        return 1000.0
    d = np.hypot(np.diff(p_df['X'].to_numpy(float)), np.diff(p_df['Y'].to_numpy(float)))
    d = d[d > 0]
    return float(np.median(d)) if len(d) else 1000.0

def auto_machine_ranges(hist, p_df, basis='week'):
    """依本日/本週施作位置，自動框出 A機、B機 各自的作業範圍 (含周邊未施作的樁當參考)"""
    if hist is None or hist.empty or p_df is None or p_df.empty:
        return [], []
    hist = hist.dropna(subset=['施工日期_DT'])
    if hist.empty:
        return [], []
    latest = hist['施工日期_DT'].max()
    monday = latest - pd.Timedelta(days=latest.weekday())
    week_rows = hist[hist['施工日期_DT'] >= monday]
    day_rows = hist[hist['施工日期_DT'] == latest]
    spacing = _typical_spacing(p_df)
    out = []
    for key in ['A', 'B']:
        rows = day_rows if basis == 'day' else week_rows
        mrows = rows[rows['機台'].astype(str).str.upper().str.contains(key)]
        if mrows.empty and basis == 'day':   # 這台今天沒做，改抓它本週的位置
            mrows = week_rows[week_rows['機台'].astype(str).str.upper().str.contains(key)]
        work = p_df[p_df['樁號'].isin(mrows['樁號'])]
        if work.empty:
            out.append([])
            continue
        x0, x1 = work['X'].min(), work['X'].max()
        y0, y1 = work['Y'].min(), work['Y'].max()
        margin = max(0.25 * max(x1 - x0, y1 - y0), 4 * spacing)
        inside = p_df[(p_df['X'] >= x0 - margin) & (p_df['X'] <= x1 + margin) &
                      (p_df['Y'] >= y0 - margin) & (p_df['Y'] <= y1 + margin)]
        out.append(inside['樁號'].tolist())
    return out[0], out[1]

st.divider()

if not df_p.empty:
    fig_web = px.scatter(df_p, x='X', y='Y', text='標籤', color='狀態', color_discrete_map={'未完成': '#696969', '[已完成]': '#FFB6C1'}, custom_data=['樁號'])
    fig_web.update_traces(selector=dict(name='未完成'), marker=dict(symbol='circle-open', size=16, line=dict(width=2, color='#A9A9A9')), textposition='top right')
    fig_web.update_traces(selector=lambda t: t.name != '未完成', marker=dict(symbol='circle', size=16, line=dict(width=1, color='white')), textposition='top right')
else:
    fig_web = go.Figure()

for loop_pts in boundary_loops:
    if not loop_pts:
        continue
    xs = [p[0] for p in loop_pts]; ys = [p[1] for p in loop_pts]
    if (xs[0], ys[0]) != (xs[-1], ys[-1]):
        xs.append(xs[0]); ys.append(ys[0])
    fig_web.add_trace(
        go.Scatter(x=xs, y=ys, mode='lines',
                   line=dict(color='#D3D3D3', width=2),
                   name='開挖邊界', hoverinfo='skip', showlegend=False)
    )

fig_web.update_layout(xaxis_visible=False, yaxis=dict(scaleanchor="x", scaleratio=1, visible=False), height=900, plot_bgcolor='white', dragmode='pan')

st.subheader("🗺️ 網頁選取區 (框選或輸入以擷取局部圖)")
try:
    selection_event = st.plotly_chart(fig_web, width='stretch', config={'scrollZoom': True}, on_select="rerun", selection_mode=('box', 'lasso'))
    selected_piles = [pt["customdata"][0] for pt in selection_event["selection"]["points"]] if selection_event and "selection" in selection_event and selection_event["selection"]["points"] else []
except Exception:
    selected_piles = []

if selected_piles:
    st.success(f"🎯 畫面上滑鼠目前已選取： **{len(selected_piles)}** 支樁位")
else:
    st.caption("💡 提示：請在地圖上方拉框選取，或直接使用下方文字輸入範圍。")

st.markdown("#### ⚙️ 分配 PDF 局部截圖範圍")
c_btn1, c_btn2, c_btn3 = st.columns([1.5, 2, 1])

with c_btn1:
    st.markdown("**👉 方式一：將【滑鼠框選】的範圍分配給**")
    cb1, cb2 = st.columns(2)
    if cb1.button("📌 A機 (框選)"): st.session_state.sel_a = selected_piles; st.rerun()
    if cb2.button("📌 B機 (框選)"): st.session_state.sel_b = selected_piles; st.rerun()

with c_btn2:
    st.markdown("**👉 方式二：將【文字輸入】的範圍分配給**")
    manual_raw = st.text_input("輸入樁號區間 (如: 27-30, BC1-BC6, A1)", label_visibility="collapsed")
    cb3, cb4 = st.columns(2)
    if cb3.button("📌 A機 (輸入)"): st.session_state.sel_a = parse_range_generic(manual_raw, TOTAL_PILES, PILE_PREFIX); st.rerun()
    if cb4.button("📌 B機 (輸入)"): st.session_state.sel_b = parse_range_generic(manual_raw, TOTAL_PILES, PILE_PREFIX); st.rerun()

with c_btn3:
    st.markdown("**🗑️ 重新設定**")
    if st.button("清除所有截圖", width='stretch'): st.session_state.sel_a = []; st.session_state.sel_b = []; st.rerun()

# ---------- PDF 圖面範圍：手動截圖 > 自動 (依施作位置分 A/B 機) > 全區 ----------
PDF_RANGE_OPTIONS = ["🤖 自動：本週施作位置 (分A/B機)", "🤖 自動：本日施作位置 (分A/B機)", "🗺️ 全區圖"]
pdf_range_mode = st.radio("📄 PDF 圖面範圍 (沒有手動截圖時使用)", PDF_RANGE_OPTIONS, horizontal=True, key="pdf_range_mode")
manual_sel = bool(st.session_state.sel_a) or bool(st.session_state.sel_b)
if manual_sel:
    eff_sel_a, eff_sel_b = list(st.session_state.sel_a), list(st.session_state.sel_b)
    st.info(f"✋ PDF 使用【手動截圖】：A機 {len(eff_sel_a)} 支 | B機 {len(eff_sel_b)} 支　(按「清除所有截圖」可回到自動範圍)")
elif pdf_range_mode == PDF_RANGE_OPTIONS[2]:
    eff_sel_a, eff_sel_b = [], []
    st.info("🗺️ PDF 使用【全區圖】")
else:
    _basis = 'day' if pdf_range_mode == PDF_RANGE_OPTIONS[1] else 'week'
    eff_sel_a, eff_sel_b = auto_machine_ranges(df_history_plot, df_p, _basis)
    if eff_sel_a or eff_sel_b:
        st.info(f"🤖 PDF 自動依{'本日' if _basis == 'day' else '本週'}施作位置截圖：A機範圍 {len(eff_sel_a)} 支 | B機範圍 {len(eff_sel_b)} 支")
    else:
        st.info("🗺️ 這段期間沒有施作紀錄，PDF 先使用全區圖")

local_a_done, local_a_total = get_local_stats(eff_sel_a, df_p)
local_b_done, local_b_total = get_local_stats(eff_sel_b, df_p)

if not df_history_plot.empty or not df_p.empty:
    st.sidebar.markdown("### 📄 PDF 報表文字內容")
    st.sidebar.text_input("右側主標題", key="pdf_loc_note_right")
    st.sidebar.text_input("左側副標題", key="pdf_loc_note_left")
    st.sidebar.number_input("本週預計完成 (支)", key="pdf_week_est", step=1)
    show_seq = st.sidebar.checkbox("🔢 PDF 圖上顯示施作順序 (機台+順序號)", value=True)
    use_adjust_text = st.sidebar.checkbox("🧲 自動防重疊 (adjustText)", value=True,
                                           help="關掉後改用左側「文字離圓圈距離」等手動設定固定擺放文字位置，adjustText有時候在樁位很密集時反而會讓字疊在一起。")

    with st.sidebar.expander("🎛️ 圓圈與文字大小 (進階)", expanded=False):
        with st.form("geom"):
            fig_scale = st.slider("排樁間距拉開倍率", 1.0, 5.0, float(s['fig_scale']), 0.1)
            marker_size = st.slider("圓圈大小", 50, 400, int(s['marker_size']), 10)
            lbl_fontsize = st.slider("樁號文字大小", 8, 40, int(s['lbl_fontsize']), 1)
            text_offset = st.slider("文字離圓圈距離", 5, 60, int(s['text_offset']), 1)
            st.form_submit_button("🔄 套用")

    # ---------- 共用：狀態顏色、圖面範圍 ----------
    def state_colors(global_df):
        states = ['未完成', '[已完成]'] + sorted([st_ for st_ in global_df['狀態'].unique() if st_ not in ['未完成', '[已完成]']])
        colors = {'未完成': '#808080', '[已完成]': '#FFB6C1'}
        pal = px.colors.qualitative.Plotly
        color_idx = 0
        for s_glob in states:
            if s_glob not in colors:
                colors[s_glob] = pal[color_idx % len(pal)]
                color_idx += 1
        return states, colors

    def _closed_loop(loop_pts):
        xs = [p[0] for p in loop_pts]; ys = [p[1] for p in loop_pts]
        if (xs[0], ys[0]) != (xs[-1], ys[-1]):
            xs.append(xs[0]); ys.append(ys[0])
        return np.array(xs, dtype=float), np.array(ys, dtype=float)

    def map_limits(target_df, global_df):
        """回傳 (x0, x1, y0, y1, is_local)。PDF 和拖曳預覽都用同一套範圍，位置才會一致。"""
        if not target_df.empty and len(target_df) < len(global_df):
            x_min, x_max = target_df['X'].min(), target_df['X'].max()
            y_min, y_max = target_df['Y'].min(), target_df['Y'].max()
            pad_x = max((x_max - x_min) * 0.2, 500)
            pad_y = max((y_max - y_min) * 0.2, 500)
            return x_min - pad_x, x_max + pad_x, y_min - pad_y, y_max + pad_y, True
        xs, ys = [], []
        if not target_df.empty:
            xs.append(target_df['X'].to_numpy(dtype=float)); ys.append(target_df['Y'].to_numpy(dtype=float))
        for loop_pts in boundary_loops:
            if loop_pts:
                lx, ly = _closed_loop(loop_pts); xs.append(lx); ys.append(ly)
        if not xs:
            return 0.0, 1.0, 0.0, 1.0, False
        ax_ = np.concatenate(xs); ay_ = np.concatenate(ys)
        x_min, x_max, y_min, y_max = ax_.min(), ax_.max(), ay_.min(), ay_.max()
        dx = max(x_max - x_min, 1.0); dy = max(y_max - y_min, 1.0)
        return x_min - dx * 0.1, x_max + dx * 0.1, y_min - dy * 0.1, y_max + dy * 0.1, False

    def draw_pdf_axis(ax, target_df, global_df, scale_factor=1.0, show_seq=True, use_adjust_text=True):
        label_texts = []
        label_points_x = []
        label_points_y = []

        if target_df.empty and not boundary_loops:
            ax.axis('off')
            return

        x0, x1, y0, y1, is_local = map_limits(target_df, global_df)
        for loop_pts in boundary_loops:
            if not loop_pts:
                continue
            loop_x, loop_y = _closed_loop(loop_pts)
            if is_local:
                mask = (loop_x >= x0) & (loop_x <= x1) & (loop_y >= y0) & (loop_y <= y1)
                if not mask.any():
                    continue
            ax.plot(loop_x, loop_y, color='#E0E0E0', linewidth=2, zorder=1)

        states, colors = state_colors(global_df)
        msize = marker_size * scale_factor ** 2   # scale_factor 是「直徑」倍率，面積要平方
        fsize = lbl_fontsize * scale_factor
        offset = text_offset * scale_factor

        for state in states:
            sub = target_df[target_df['狀態'] == state]
            if sub.empty:
                continue
            c = colors[state]
            if state == '未完成':
                ax.scatter(sub['X'], sub['Y'], facecolors='none', edgecolors=c, s=msize, lw=1.5, zorder=2)
            else:
                ax.scatter(sub['X'], sub['Y'], color=c, s=msize, zorder=3)
                if state == today_state_key:
                    for _, row in sub.iterrows():
                        p = row['樁號']; s_txt = row['純順序']
                        combo = f"{p}\n{s_txt}" if (show_seq and s_txt) else p
                        if ADJUSTTEXT_READY and use_adjust_text:
                            t = ax.text(row['X'], row['Y'], combo, fontsize=fsize,
                                        fontweight='bold', color='black', ha='center', va='center', zorder=5)
                        else:
                            if row['is_horizontal']:
                                t = ax.text(row['X'], row['Y'] + offset, combo, fontsize=fsize,
                                            fontweight='bold', color='black', ha='center', va='bottom', zorder=5)
                            else:
                                t = ax.text(row['X'] - offset, row['Y'], combo, fontsize=fsize,
                                            fontweight='bold', color='black', ha='right', va='center', zorder=5)
                        label_texts.append(t)
                        label_points_x.append(row['X'])
                        label_points_y.append(row['Y'])

        ax.set_xlim(x0, x1)
        ax.set_ylim(y0, y1)
        ax.set_aspect('equal', adjustable='datalim')
        ax.axis('off')

        if ADJUSTTEXT_READY and use_adjust_text and label_texts:
            adjust_text(
                label_texts,
                x=label_points_x, y=label_points_y,
                ax=ax,
                arrowprops=dict(arrowstyle='-', color='gray', lw=0.7, alpha=0.8),
                expand_text=(1.5, 1.8),
                expand_points=(2.2, 2.5),
                force_text=(0.6, 0.9),
                force_points=(0.8, 1.0),
                lim=2000,
            )

    if MATPLOTLIB_READY and pl is not None:
        @st.cache_resource
        def setup_chinese_font():
            import urllib.request
            import matplotlib.font_manager as fm
            font_path = 'NotoSansCJKtc-Regular.otf'
            if not os.path.exists(font_path):
                try:
                    url = "https://github.com/googlefonts/noto-cjk/raw/main/Sans/OTF/TraditionalChinese/NotoSansCJKtc-Regular.otf"
                    urllib.request.urlretrieve(url, font_path)
                except Exception:
                    pass
            if os.path.exists(font_path):
                fm.fontManager.addfont(font_path)
                return fm.FontProperties(fname=font_path).get_name()
            return None

        font_name = setup_chinese_font()

        # ---------- PDF 文字內容 ----------
        roc_y = pdf_report_date.year - 1911
        pdf_title_date = f"{roc_y}/{pdf_report_date.month:02d}/{pdf_report_date.day:02d}"
        a_pct_str = f" ({(local_a_done/local_a_total)*100:.2f}%)" if local_a_total > 0 else ""
        b_pct_str = f" ({(local_b_done/local_b_total)*100:.2f}%)" if local_b_total > 0 else ""
        info_lines = [
            f"本週預計完成 {st.session_state.pdf_week_est} 支",
            f"{week_start_str}至{pdf_title_date}",
            f"本週累積 A機:{this_week_done_a}支 B機:{this_week_done_b}支",
            f"該日完成 A機:{today_done_auto_a}支 B機:{today_done_auto_b}支",
            f"選取區 A機:{local_a_done}/{local_a_total}{a_pct_str}",
            f"    B機:{local_b_done}/{local_b_total}{b_pct_str}",
            f"總累積完成 {total_done_auto} 支 ({total_done_auto}/{TOTAL_PILES}, {total_perc:.2f}%)",
            f"各別累積 A機:{cum_done_a}支 B機:{cum_done_b}支"
        ]
        _states, _colors = state_colors(df_p)
        legend_items = []
        if boundary_loops:
            legend_items.append(("__boundary__", '#E0E0E0', None))
        for _st in _states:
            if _st == '未完成':
                legend_items.append(("未完成", _colors[_st], True))
            else:
                legend_items.append(((f"{_st} 樁號 ○ 施作順序" if show_seq else f"{_st} 樁號"), _colors[_st], False))

        text_specs = {
            'title': (f"{pdf_title_date} 施作進度回報", 50, True, 1.2),
            'info': ("\n".join(info_lines), 35, False, 1.6),
            'legend': legend_items,
            'note_r': (str(st.session_state.pdf_loc_note_right or ''), 55, True, 1.2),
            'note_l': (str(st.session_state.pdf_loc_note_left or ''), 55, True, 1.2),
        }
        MAP_CAPTIONS = {'map_a': "A機作業區", 'map_b': "B機作業區"}

        @st.cache_data(show_spinner=False, max_entries=64)
        def _measure_text(elem_id, spec_json, fs, msize, _font):
            spec = json.loads(spec_json)
            if elem_id == 'legend':
                spec = [tuple(x) for x in spec]
            else:
                spec = tuple(spec)
            res = pl.render_text_png(elem_id, spec, fs, msize, _font)
            if res is None:
                return None
            png, w, h = res
            return pl.b64(png), w, h

        has_a, has_b = bool(eff_sel_a), bool(eff_sel_b)
        lay_mode = pl.layout_mode(has_a, has_b)
        map_ids = pl.map_ids_for(has_a, has_b)

        def map_target(mid):
            if mid == 'map_a':
                return df_p[df_p['樁號'].isin(eff_sel_a)]
            if mid == 'map_b':
                return df_p[df_p['樁號'].isin(eff_sel_b)]
            return df_p

        text_meas = {}
        for tid in pl.TEXT_IDS:
            r = _measure_text(tid, json.dumps(text_specs[tid], ensure_ascii=False), float(fig_scale), int(marker_size), font_name)
            if r is not None:
                text_meas[tid] = r
        cap_meas = _measure_text('title', json.dumps(["A機作業區", 40, True, 1.2], ensure_ascii=False), float(fig_scale), int(marker_size), font_name)
        cap_h = (cap_meas[2] + 0.01) if cap_meas else 0.04

        def _norm_pts(df_, lim):
            if df_.empty:
                return np.zeros((0, 2))
            x0, x1, y0, y1 = lim
            return np.column_stack([(df_['X'].to_numpy(float) - x0) / (x1 - x0), (df_['Y'].to_numpy(float) - y0) / (y1 - y0)])

        map_specs = {}
        for mid in map_ids:
            tdf = map_target(mid)
            x0, x1, y0, y1, is_local = map_limits(tdf, df_p)
            lim = (x0, x1, y0, y1)
            line_pts = []
            for loop_pts in boundary_loops:
                if not loop_pts:
                    continue
                lx, ly = _closed_loop(loop_pts)
                for i in range(len(lx) - 1):  # 邊界線段取樣，讓排版知道線在哪
                    n = int(max(abs(lx[i+1]-lx[i]) / (x1-x0), abs(ly[i+1]-ly[i]) / (y1-y0)) * 150) + 2
                    t = np.linspace(0, 1, n)
                    line_pts.append(np.column_stack([lx[i] + (lx[i+1]-lx[i]) * t, ly[i] + (ly[i+1]-ly[i]) * t]))
            if line_pts:
                lp = np.vstack(line_pts)
                lp = np.column_stack([(lp[:, 0] - x0) / (x1 - x0), (lp[:, 1] - y0) / (y1 - y0)])
                lp = lp[(lp[:, 0] >= 0) & (lp[:, 0] <= 1) & (lp[:, 1] >= 0) & (lp[:, 1] <= 1)]
            else:
                lp = np.zeros((0, 2))
            map_specs[mid] = {
                'aspect': (x1 - x0) / (y1 - y0) if (y1 - y0) else 1.5,
                'pts': _norm_pts(tdf, lim),
                'hot': _norm_pts(tdf[tdf['狀態'] == today_state_key], lim) if today_state_key else np.zeros((0, 2)),
                'line': lp,
                'cap': cap_h if mid in MAP_CAPTIONS else 0.0,
            }

        _pile_spacing = _typical_spacing(df_p)

        def zoom_k(mid, box_w, box_h):
            """局部圖放大後，圓圈和樁號字跟著放大 (最多 2.5 倍)，全區圖維持原大小"""
            if mid == 'map_main':
                return 1.0
            x0, x1, y0, y1, _ = map_limits(map_target(mid), df_p)
            w_pt = box_w * 24 * fig_scale * 72
            h_pt = box_h * 16 * fig_scale * 72
            pt_per_unit = min(w_pt / max(x1 - x0, 1e-9), h_pt / max(y1 - y0, 1e-9))
            spacing_pt = _pile_spacing * pt_per_unit
            base_d = max(float(marker_size), 1.0) ** 0.5
            return float(np.clip(0.55 * spacing_pt / base_d, 1.0, 2.5))

        auto_lay = pl.auto_layout({k: (v[1], v[2]) for k, v in text_meas.items()}, map_specs)
        present_ids = list(text_meas.keys()) + map_ids
        manual_lay = st.session_state.pdf_layouts.get(lay_mode)
        if st.session_state.pdf_auto or not manual_lay:
            pdf_layout = {k: auto_lay[k] for k in present_ids if k in auto_lay}
        else:
            pdf_layout = pl.merge_layout(manual_lay, auto_lay, present_ids)

        # ---------- 拖曳排版編輯器 ----------
        st.divider()
        st.markdown("### 🖱️ PDF 排版 (直接拖曳)")
        lc1, lc2 = st.columns([1, 3])
        if lc1.button("✨ 自動排版", key="auto_layout_btn", help="依樁位分布自動找空白處擺放標題、資訊區、圖例"):
            st.session_state.pdf_auto = True
            st.session_state.pdf_layouts.pop(lay_mode, None)
            st.rerun()
        if st.session_state.pdf_auto or not manual_lay:
            lc2.caption("🤖 目前：自動排版（資料或選取區變動時會自動重新擺放）。拖曳任何一個框就會切換成手動。")
        else:
            lc2.caption("✋ 目前：手動排版。要記住這個排版，請按左側「💾 記憶當前排版與標題」。")

        @st.cache_data(show_spinner=False, max_entries=16)
        def _map_preview(mid, sig, w, h, fs, _font, _draw):
            return pl.b64(pl.render_map_png(_draw, w, h, fs, _font))

        editor_items = []
        for eid in present_ids:
            b = pdf_layout.get(eid)
            if b is None:
                continue
            item = {'id': eid, 'label': pl.LABELS.get(eid, eid), 'x': b['x'], 'y': b['y'], 'w': b['w'], 'h': b['h']}
            if eid in text_meas:
                item.update(kind='text', img=text_meas[eid][0], resizable=False)
            else:
                tdf = map_target(eid)
                pw, ph = round(b['w'], 3), round(b['h'], 3)   # 用實際框的大小畫預覽，圓圈/字的比例才會跟 PDF 一樣
                kz = zoom_k(eid, pw, ph)
                sig = hashlib.md5(repr((eid, tdf[['樁號', '狀態', '純順序']].to_csv(index=False), len(boundary_loops),
                                        fig_scale, marker_size, lbl_fontsize, text_offset, show_seq, today_state_key, kz)).encode()).hexdigest()
                # 今日樁號不多時，預覽也開防重疊，才會跟 PDF 長得一樣；太多時為了速度先關掉
                _n_lbl = int((tdf['狀態'] == today_state_key).sum()) if today_state_key else 0
                _pv_adjust = bool(use_adjust_text and _n_lbl <= 60)
                img = _map_preview(eid, sig + str(_pv_adjust), pw, ph, float(fig_scale), font_name,
                                   lambda ax, _t=tdf, _k=kz, _ad=_pv_adjust: draw_pdf_axis(ax, _t, df_p, _k, show_seq, _ad))
                item.update(kind='map', img=img, resizable=True, caption=MAP_CAPTIONS.get(eid, ''))
            editor_items.append(item)

        editor_key = f"pdf_layout_editor_{site_id}_{lay_mode}"

        def _on_layout_changed(_key=editor_key, _mode=lay_mode, _base=pdf_layout):
            val = st.session_state.get(_key)
            changed = val.get('changed') if hasattr(val, 'get') else getattr(val, 'changed', None)
            if not changed:
                return
            new_lay = {k: dict(v) for k, v in _base.items()}
            for k, v in changed.items():
                new_lay[k] = {kk: float(v[kk]) for kk in ('x', 'y', 'w', 'h')}
            st.session_state.pdf_layouts[_mode] = new_lay
            st.session_state.pdf_auto = False

        pl.layout_editor(editor_items, key=editor_key, on_change=_on_layout_changed, cap_pt=40)

        def create_pdf_figure():
            if font_name: plt.rcParams['font.family'] = font_name
            fig = plt.figure(figsize=(24 * fig_scale, 16 * fig_scale))
            for mid in map_ids:
                b = pdf_layout.get(mid)
                if b is None:
                    continue
                ax = fig.add_axes([b['x'], 1 - b['y'] - b['h'], b['w'], b['h']])
                draw_pdf_axis(ax, map_target(mid), df_p, zoom_k(mid, b['w'], b['h']), show_seq, use_adjust_text)
                if mid in MAP_CAPTIONS:
                    fig.text(b['x'] + b['w'] / 2, 1 - (b['y'] + b['h'] + 0.004), MAP_CAPTIONS[mid],
                             fontsize=40 * fig_scale, fontweight='bold', ha='center', va='top')
            for tid in text_meas:
                b = pdf_layout.get(tid)
                if b is not None:
                    pl.draw_text_element(fig, tid, text_specs[tid], b['x'], b['y'], fig_scale, marker_size)
            return fig

        if st.sidebar.button("💾 記憶當前排版與標題 (永久儲存)"):
            new_s = {
                "pdf_loc_note_right": st.session_state.pdf_loc_note_right,
                "pdf_loc_note_left": st.session_state.pdf_loc_note_left,
                "pdf_week_est": st.session_state.pdf_week_est,
                "fig_scale": fig_scale, "marker_size": marker_size, "lbl_fontsize": lbl_fontsize, "text_offset": text_offset,
                "layout_auto": 1 if st.session_state.pdf_auto else 0,
                "layout_json": json.dumps(st.session_state.pdf_layouts, ensure_ascii=False),
            }
            if demo_mode:
                st.sidebar.warning("👀 沙盒試用：設定僅變更於當前瀏覽器，未寫入雲端檔案。")
                s.update(new_s)
            else:
                save_settings(ss, SETTINGS_WS_NAME, new_s)
                st.session_state.ui_settings = {**s, **new_s}
                st.sidebar.success("✅ 設定已寫入雲端永久記憶")

        # PDF 只在按下按鈕時才產生 (matplotlib + adjustText 很耗時，不再每次拉滑桿/點地圖就重畫)
        _sig_src = repr((
            site_id, str(selected_query_date), sorted(eff_sel_a), sorted(eff_sel_b),
            show_seq, use_adjust_text, st.session_state.pdf_loc_note_right, st.session_state.pdf_loc_note_left,
            st.session_state.pdf_week_est, fig_scale, marker_size, lbl_fontsize, text_offset,
            json.dumps(pdf_layout, sort_keys=True),
            len(df_history_plot), df_p[['樁號', '狀態', '標籤']].to_csv(index=False) if not df_p.empty else '',
            len(boundary_loops),
        ))
        pdf_sig = hashlib.md5(_sig_src.encode('utf-8')).hexdigest()

        st.divider()
        st.markdown("### 📄 PDF 報表")
        if ADJUSTTEXT_READY and use_adjust_text:
            st.caption("✅ 文字防重疊模組 (adjustText) 已啟用")
        elif ADJUSTTEXT_READY and not use_adjust_text:
            st.caption("🔧 文字防重疊模組已手動關閉，目前使用左側「文字離圓圈距離」等手動設定固定擺放")
        else:
            st.caption("⚠️ 文字防重疊模組 (adjustText) 未安裝成功，目前使用備援手動偏移。請確認 requirements.txt 內有 adjustText 並重新 Reboot App。")

        has_local_download = bool(eff_sel_a) or bool(eff_sel_b)
        gen_label = "🖼️ 產生 / 更新 PDF (局部圖)" if has_local_download else "🖼️ 產生 / 更新 PDF (全區圖)"
        if st.button(gen_label, type="primary", key="gen_pdf_btn"):
            with st.spinner("繪製 PDF 中 (樁位多時需要幾秒)..."):
                pdf_fig = create_pdf_figure()
                buf_pdf = io.BytesIO(); pdf_fig.savefig(buf_pdf, format='pdf', bbox_inches='tight')
                buf_png = io.BytesIO(); pdf_fig.savefig(buf_png, format='png', bbox_inches='tight', dpi=60)
                plt.close(pdf_fig)
            st.session_state.pdf_out = {
                'sig': pdf_sig, 'pdf': buf_pdf.getvalue(), 'png': buf_png.getvalue(),
                'name': f"{site_id}_Plan_{pdf_report_date}.pdf",
            }

        pdf_out = st.session_state.get('pdf_out')
        if pdf_out:
            if pdf_out['sig'] != pdf_sig:
                st.warning("⚠️ 資料或排版設定已變更，下面是舊的預覽。請按上方按鈕重新產生。")
            st.image(pdf_out['png'], width='stretch')
            st.sidebar.markdown("### 📥 下載區")
            st.sidebar.download_button("🔴 下載 PDF 報表", pdf_out['pdf'], pdf_out['name'], type="primary")
            if pdf_out['sig'] != pdf_sig:
                st.sidebar.caption("⚠️ 這份 PDF 不是最新設定，請到主畫面重新產生。")
        else:
            st.caption("💡 調整好左側排版後，按上方按鈕產生 PDF 預覽與下載檔。")

    def xl_gen(h_df, p_df):
        out = io.BytesIO()
        with pd.ExcelWriter(out, engine='xlsxwriter') as wr:
            h_df.to_excel(wr, sheet_name='施工明細', index=False)
            wb = wr.book; ws = wb.add_worksheet('全區進度圖'); ch = wb.add_chart({'type': 'scatter'})
            col = 10; states = ['未完成', '[已完成]'] + sorted([st_ for st_ in p_df['狀態'].unique() if st_ not in ['未完成', '[已完成]']])
            colors = {'未完成': '#696969', '[已完成]': '#FFB6C1'}; pal = ['#1f77b4', '#ff7f0e', '#2ca02c', '#d62728', '#9467bd', '#8c564b', '#e377c2']; ci = 0
            for st_ in states:
                sub = p_df[p_df['狀態'] == st_].reset_index(drop=True)
                if sub.empty:
                    continue
                sub[['X', 'Y', '標籤']].to_excel(wr, sheet_name='全區進度圖', startcol=col, index=False)
                mc = colors.get(st_, pal[ci % len(pal)])
                if st_ not in colors: ci += 1
                sd = {'name': st_, 'categories': ['全區進度圖', 1, col, len(sub), col], 'values': ['全區進度圖', 1, col+1, len(sub), col+1], 'marker': {'type': 'circle', 'size': 6, 'fill': {'color': mc}, 'border': {'color': mc}}}
                if st_ == '未完成': sd['marker']['fill'] = {'none': True}
                if st_ != '未完成': sd['data_labels'] = {'custom': [{'value': f'=全區進度圖!${xlsxwriter.utility.xl_col_to_name(col+2)}${ri+2}'} for ri in range(len(sub))], 'position': 'above', 'font': {'size': 8}}
                ch.add_series(sd); col += 4
            ch.set_x_axis({'visible': False}); ch.set_y_axis({'visible': False}); ws.insert_chart('B2', ch)
        return out.getvalue()

    # Excel 也改成按了才產生
    xl_sig = hashlib.md5(repr((site_id, str(selected_query_date), len(df_history_plot),
                               df_p[['樁號', '狀態', '標籤']].to_csv(index=False) if not df_p.empty else '')).encode('utf-8')).hexdigest()
    if st.sidebar.button("🟢 產生 Excel (全區報表)", key="gen_xlsx_btn"):
        with st.spinner("產生 Excel 中..."):
            st.session_state.xlsx_out = {
                'sig': xl_sig, 'data': xl_gen(df_history_plot.drop(columns=['施工日期_DT'], errors='ignore'), df_p),
                'name': f"{site_id}_Report_{pdf_report_date}.xlsx",
            }
    xlsx_out = st.session_state.get('xlsx_out')
    if xlsx_out:
        st.sidebar.download_button("⬇️ 下載 Excel", xlsx_out['data'], xlsx_out['name'])
        if xlsx_out['sig'] != xl_sig:
            st.sidebar.caption("⚠️ 資料已變更，這份 Excel 不是最新的，請重新產生。")

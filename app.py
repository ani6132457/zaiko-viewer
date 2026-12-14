import streamlit as st
import pandas as pd
import glob
import os
import html
import re
import json
import math
import requests
import hmac
import threading
import time
import random
import uuid
import numpy as np
from concurrent.futures import ThreadPoolExecutor, as_completed
import streamlit.components.v1 as components
from datetime import datetime, timedelta, timezone
from pandas.tseries.offsets import DateOffset

# 追加（オーバーレイ表示用）
import base64
import io

# 追加（発注履歴スプレッドシート連携用）
import gspread
from google.oauth2.service_account import Credentials as GoogleCredentials

# 追加（値札シール作成タブ）
from nefuda_label import render_nefuda_tab, render_stockdown_tab


# ==========================
# Tempostar CSV 読み込み
# ==========================
@st.cache_data
def load_tempostar_data(file_paths):
    dfs = []
    for path in file_paths:
        df = pd.read_csv(path, encoding="cp932")
        df["元ファイル"] = os.path.basename(path)
        dfs.append(df)

    all_df = pd.concat(dfs, ignore_index=True)

    # 数値列を明示的に変換
    for col in ["増減値", "変動後"]:
        if col in all_df.columns:
            all_df[col] = (
                pd.to_numeric(all_df[col], errors="coerce")
                .fillna(0)
                .astype(int)
            )
    return all_df


# ==========================
# 商品画像マスタ読み込み
# ==========================
@st.cache_data
def load_image_master():
    folder = "商品画像URLマスタ"
    paths = glob.glob(os.path.join(folder, "*.csv"))

    if not paths:
        return {}

    dfs = []
    for p in paths:
        df = pd.read_csv(p, encoding="cp932")
        if "商品管理番号（商品URL）" in df.columns and "商品画像パス1" in df.columns:
            dfs.append(df[["商品管理番号（商品URL）", "商品画像パス1"]])

    if not dfs:
        return {}

    merged = pd.concat(dfs, ignore_index=True)
    merged["商品管理番号（商品URL）"] = merged["商品管理番号（商品URL）"].astype(str).str.strip()
    merged["商品画像パス1"] = merged["商品画像パス1"].astype(str).str.strip()

    return dict(zip(merged["商品管理番号（商品URL）"], merged["商品画像パス1"]))


# ==========================
# SKUマスター自動読み込み（CS品番 ⇔ 弊社SKU）
# ==========================
@st.cache_data
def load_sku_master():
    """
    「SKUマスター」フォルダ内のCSV（列: CS品番, SKU）を自動読み込みし、
    納品推奨数システムに渡すための [{"cs_no":..., "sku":...}, ...] を返す。
    """
    folder = "SKUマスター"
    paths = glob.glob(os.path.join(folder, "*.csv"))
    if not paths:
        return []

    dfs = []
    for p in paths:
        try:
            df = pd.read_csv(p, encoding="cp932")
        except UnicodeDecodeError:
            df = pd.read_csv(p, encoding="utf-8-sig")
        if "CS品番" in df.columns and "SKU" in df.columns:
            dfs.append(df[["CS品番", "SKU"]])

    if not dfs:
        return []

    merged = pd.concat(dfs, ignore_index=True)
    merged["CS品番"] = merged["CS品番"].astype(str).str.strip()
    merged["SKU"] = merged["SKU"].astype(str).str.strip()
    merged = merged[(merged["CS品番"] != "") & (merged["SKU"] != "")]
    merged = merged.drop_duplicates(subset=["CS品番"], keep="last")

    return [
        {"cs_no": row["CS品番"], "sku": row["SKU"]}
        for _, row in merged.iterrows()
    ]


# ==========================
# アップロードCSVの柔軟読み込み（エンコーディング自動判定）
# ==========================
def read_csv_flexible(uploaded_file):
    """
    Streamlitのアップロードファイル（cp932 / utf-8-sig どちらもあり得る）を
    順番に試して読み込む。全部失敗したらNoneを返す。
    """
    raw = uploaded_file.getvalue()
    for enc in ("cp932", "utf-8-sig", "utf-8"):
        try:
            return pd.read_csv(io.BytesIO(raw), encoding=enc)
        except (UnicodeDecodeError, pd.errors.ParserError):
            continue
    return None


# ==========================
# テンポスター現在庫マップ（商品コード＝SKU → 現在庫）
# ==========================
@st.cache_data
def get_tempostar_stock_map(file_paths):
    """
    全期間のTempostar CSVから、商品コードごとの最新の「変動後」在庫数を計算する。
    （フィルター期間に関わらず、常に最新の在庫を反映するため全ファイルを対象にする）
    """
    if not file_paths:
        return {}

    df_all = load_tempostar_data(tuple(sorted(file_paths)))

    if "商品コード" not in df_all.columns or "変動後" not in df_all.columns:
        return {}

    df_all = df_all.copy()
    df_all["商品コード"] = df_all["商品コード"].astype(str).str.strip()

    # ファイル名の日付順に並べ替えてから、SKUごとに最後の値（＝最新在庫）を取る
    df_all["_日付"] = df_all["元ファイル"].astype(str).str.extract(r"(\d{8})")
    df_all = df_all.sort_values("_日付")

    stock = (
        df_all.groupby("商品コード", dropna=False)["変動後"]
        .last()
        .to_dict()
    )
    return {k: int(v) for k, v in stock.items()}


@st.cache_data
def get_all_sku_snapshot(file_paths):
    """
    全期間のTempostar CSVから、商品コードごとに最新の商品情報・在庫を1行にまとめる。
    絞り込み期間内に一度もCSVに登場しない（＝その期間は動きが無かった）商品も含め、
    「現時点で存在する全SKU」を常に拾えるようにするためのもの。
    """
    if not file_paths:
        return pd.DataFrame()

    df_all = load_tempostar_data(tuple(sorted(file_paths)))
    if "商品コード" not in df_all.columns:
        return pd.DataFrame()

    df_all = df_all.copy()
    df_all["商品コード"] = df_all["商品コード"].astype(str).str.strip()
    df_all["_日付"] = df_all["元ファイル"].astype(str).str.extract(r"(\d{8})")
    df_all = df_all.sort_values("_日付")

    agg = {}
    for col in ["商品基本コード", "商品名", "属性1名", "属性2名", "変動後"]:
        if col in df_all.columns:
            agg[col] = "last"

    snap = df_all.groupby("商品コード", dropna=False).agg(agg).reset_index()

    if "変動後" in snap.columns:
        snap = snap.rename(columns={"変動後": "現在庫"})
        snap["現在庫"] = pd.to_numeric(snap["現在庫"], errors="coerce").fillna(0).astype(int)
    else:
        snap["現在庫"] = 0

    return snap


# ==========================
# テンポスター日別売上マップ（SKU → [{d:'YYYYMMDD', q:数量}, ...]）
# ==========================
@st.cache_data
def get_tempostar_sales_map(file_paths):
    """
    全期間のTempostar CSVから、商品コード（SKU）×日付ごとの売上個数を集計する。
    納品推奨数システム側で任意の期間を選んで自社売上個数を合算できるようにするため、
    日別の時系列データとして返す。
    """
    if not file_paths:
        return {}

    df_all = load_tempostar_data(tuple(sorted(file_paths)))

    required = {"商品コード", "増減値"}
    if not required.issubset(df_all.columns):
        return {}

    df_all = df_all.copy()
    df_all["商品コード"] = df_all["商品コード"].astype(str).str.strip()
    df_all["_日付"] = df_all["元ファイル"].astype(str).str.extract(r"(\d{8})")

    if "更新理由" in df_all.columns:
        df_sales = df_all[df_all["更新理由"].astype(str).str.contains("受注取込", na=False)].copy()
    else:
        df_sales = df_all.copy()

    df_sales["売上個数"] = -df_sales["増減値"]
    df_sales = df_sales[df_sales["売上個数"] > 0]

    df_sales = df_sales.dropna(subset=["_日付"])
    grouped = (
        df_sales.groupby(["商品コード", "_日付"])["売上個数"]
        .sum()
        .reset_index()
        .sort_values(["商品コード", "_日付"], kind="stable")
    )

    # 1行ずつ DataFrame を回すと遅いため、列をリストにしてまとめて組み立てる
    sales_map = {}
    for sku, d, q in zip(grouped["商品コード"].tolist(), grouped["_日付"].tolist(), grouped["売上個数"].astype(int).tolist()):
        sales_map.setdefault(sku, []).append({"d": d, "q": q})
    return sales_map


# ==========================
# ZOZO：月初の在庫日報の蓄積（在庫日報から消えた商品の表示・ZOZOの月別販売数）
# ==========================
# ZOZOの在庫日報は「在庫0かつ直近30日の販売0」の商品が載らなくなるため、月初の在庫日報をフォルダに貯めて、
# 一度でも載った商品を消えないようにする。各月初の「直近30日販売数」は前月の販売数として月別グラフに使う。
ZOZO_DAILY_FOLDER = "ZOZO在庫日報"
ZOZO_DISCONTINUED_FILE = os.path.join(ZOZO_DAILY_FOLDER, "取扱終了リスト.json")
_ZOZO_DAILY_RE = re.compile(r"在庫日報_(\d{4})_(\d{1,2})_(\d{1,2})\.csv$")
ZOZO_MONTHLY_MAX_DAY = 10   # 月別販売数に使うのは、その月の10日までの在庫日報（月初のもの）


def zozo_daily_date_from_name(name: str):
    """ファイル名（在庫日報_2026_11_02.csv）から日付を読む。形が違えば None。"""
    m = _ZOZO_DAILY_RE.search(os.path.basename(str(name)))
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        return None


def list_zozo_daily_files() -> list:
    """フォルダの在庫日報を [(日付, パス), ...]（日付の古い順）で返す。"""
    if not os.path.isdir(ZOZO_DAILY_FOLDER):
        return []
    out = []
    for path in glob.glob(os.path.join(ZOZO_DAILY_FOLDER, "*.csv")):
        d = zozo_daily_date_from_name(path)
        if d:
            out.append((d, path))
    return sorted(out)


@st.cache_data(show_spinner=False)
def build_zozo_archive(files_key: tuple) -> dict:
    """蓄積した在庫日報から、納品推奨数システムに渡すデータを作る。
    files_key: ((パス, 更新時刻, 'YYYY-MM-DD'), ...)（日付の古い順。更新時刻はファイルが変わった時に作り直すため）
    戻り値: {"items": {CS品番: 商品情報（最後に載っていた在庫日報の内容）},
             "monthly": {CS品番: {"YYYY-MM": 販売数}}, "months": [...], "src": {"YYYY-MM": "11/2"}}"""
    items, monthly, src = {}, {}, {}
    first_of_month = {}   # "YYYY-MM" → (日付, DataFrame)：その月で一番早い（10日まで）の在庫日報
    col_map = {"name": "商品名", "color": "カラー", "size": "サイズ", "brand_no": "ブランド品番",
               "maker_no": "メーカー品番", "category": "親商品タイプ", "firstSaleDate": "初回販売開始設定日"}
    for path, _mtime, ds in files_key:
        try:
            with open(path, "rb") as f:
                df = _read_csv_bytes_as_str(f.read())
        except OSError:
            continue
        if df is None:
            continue
        df.columns = [str(c).strip() for c in df.columns]
        if "CS品番" not in df.columns:
            continue
        df["CS品番"] = df["CS品番"].fillna("").astype(str).str.strip()
        df = df[df["CS品番"] != ""]
        # 商品情報は新しい在庫日報の内容で上書きしていく（古い順に読んでいるため）
        cols = {k: v for k, v in col_map.items() if v in df.columns}
        for rec in df[["CS品番"] + list(cols.values())].fillna("").to_dict("records"):
            info = {k: str(rec[v]).strip() for k, v in cols.items()}
            info["last"] = ds
            items[rec["CS品番"]] = info
        d = datetime.strptime(ds, "%Y-%m-%d").date()
        ym = f"{d.year}-{d.month:02d}"
        if d.day <= ZOZO_MONTHLY_MAX_DAY and ym not in first_of_month and "直近30日販売数" in df.columns:
            first_of_month[ym] = (d, df)
    # 月初の在庫日報の「直近30日販売数」＝前月の販売数
    for ym, (d, df) in sorted(first_of_month.items()):
        prev = pd.Timestamp(d).replace(day=1) - pd.Timedelta(days=1)
        pm = f"{prev.year}-{prev.month:02d}"
        src[pm] = f"{d.month}/{d.day}"
        sold = _to_int_series(df["直近30日販売数"])
        for cs, v in zip(df["CS品番"], sold):
            slot = monthly.setdefault(cs, {})
            slot[pm] = slot.get(pm, 0) + int(v)
    return {"items": items, "monthly": monthly, "months": sorted(src), "src": src}


def load_zozo_discontinued() -> list:
    """取扱終了にした商品の一覧 [{cs, name, color, size, at}, ...]"""
    try:
        with open(ZOZO_DISCONTINUED_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return [x for x in data if isinstance(x, dict) and x.get("cs")]
    except (OSError, ValueError):
        return []


def save_zozo_discontinued(items: list):
    os.makedirs(ZOZO_DAILY_FOLDER, exist_ok=True)
    tmp = ZOZO_DISCONTINUED_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ZOZO_DISCONTINUED_FILE)


def render_zozo_daily_archive_controls():
    """ZOZO機能の上部：取扱終了の受け取り、月初の在庫日報の保存欄、取扱終了にした商品の一覧。
    戻り値: (蓄積データ, 取扱終了にしたCS品番のリスト)"""
    jst_now = datetime.now(timezone(timedelta(hours=9)))

    # --- 納品推奨数システムの「⋯ → 取扱終了にする」を受け取る（HTMLツールが下の隠し欄に書き込む） ---
    cmd_raw = st.session_state.get("zozo_tool_cmd", "")
    if cmd_raw:
        try:
            cmd = json.loads(cmd_raw)
        except ValueError:
            cmd = None
        if isinstance(cmd, dict) and cmd.get("a") == "end" and cmd.get("cs") \
                and cmd.get("t") != st.session_state.get("zozo_tool_cmd_last"):
            lst = load_zozo_discontinued()
            if cmd["cs"] not in {x["cs"] for x in lst}:
                lst.append({
                    "cs": str(cmd["cs"]), "name": str(cmd.get("name", "")),
                    "color": str(cmd.get("color", "")), "size": str(cmd.get("size", "")),
                    "at": jst_now.strftime("%Y-%m-%d %H:%M"),
                })
                save_zozo_discontinued(lst)
            st.session_state["zozo_tool_cmd_last"] = cmd.get("t")
        st.session_state["zozo_tool_cmd"] = ""   # 受け取ったら空にする（ウィジェットを作る前なので変更できる）
    st.markdown(
        "<style>.st-key-zozo_tool_cmd{position:absolute!important;left:-10000px!important;height:0!important;"
        "overflow:hidden!important;margin:0!important;}</style>",
        unsafe_allow_html=True,
    )
    st.text_input("zozo_tool_cmd", key="zozo_tool_cmd", label_visibility="collapsed")

    # --- 月初の在庫日報の保存 ---
    files = list_zozo_daily_files()
    this_month = (jst_now.year, jst_now.month)
    has_this_month = any((d.year, d.month) == this_month and d.day <= ZOZO_MONTHLY_MAX_DAY for d, _ in files)
    if files and not has_this_month:
        st.warning(f"📥 今月（{jst_now.month}月）の月初の在庫日報がまだ保存されていません。下の「月初の在庫日報の保存」から保存してください。")
    elif not files:
        st.info("📥 月初の在庫日報を保存すると、在庫日報から消えた商品（在庫0・直近30日の販売0）も表示され、グラフでZOZOの月別販売数が見られるようになります。")

    msg = st.session_state.pop("zozo_daily_save_msg", None)
    if msg:
        (st.success if msg[0] == "ok" else st.error)(msg[1])

    label = "📥 月初の在庫日報の保存"
    if files:
        label += f"（保存済み {len(files)}件：{files[0][0]:%Y/%m/%d} 〜 {files[-1][0]:%Y/%m/%d}）"
    with st.expander(label, expanded=not files):
        st.caption(
            f"ファイル名が「在庫日報_YYYY_MM_DD.csv」の在庫日報を『{ZOZO_DAILY_FOLDER}』フォルダに保存します（複数まとめて選べます）。"
            f"月別販売数には、各月{ZOZO_MONTHLY_MAX_DAY}日までの一番早い在庫日報の「直近30日販売数」を、前月分として使います。"
        )
        ver = st.session_state.get("zozo_daily_up_ver", 0)
        ups = st.file_uploader(
            "在庫日報CSV（月初のもの）", type="csv", accept_multiple_files=True, key=f"zozo_daily_up_{ver}"
        )
        # 複数ファイルはアップロードが少しずつ終わるため、全部そろってから「保存する」で保存する
        if st.button(f"💾 保存する（{len(ups)}件）" if ups else "💾 保存する", disabled=not ups, key=f"zozo_daily_save_btn_{ver}"):
            saved, errors = [], []
            os.makedirs(ZOZO_DAILY_FOLDER, exist_ok=True)
            for f in ups:
                d = zozo_daily_date_from_name(f.name)
                if d is None:
                    errors.append(f"{f.name}：ファイル名が「在庫日報_YYYY_MM_DD.csv」の形ではありません")
                    continue
                raw = f.getvalue()
                df = _read_csv_bytes_as_str(raw)
                if df is None or not {"CS品番", "直近30日販売数"}.issubset({str(c).strip() for c in df.columns}):
                    errors.append(f"{f.name}：在庫日報の形（CS品番・直近30日販売数の列）ではありません")
                    continue
                with open(os.path.join(ZOZO_DAILY_FOLDER, f"在庫日報_{d:%Y_%m_%d}.csv"), "wb") as out:
                    out.write(raw)
                saved.append(f"{d:%Y/%m/%d}" + ("" if d.day <= ZOZO_MONTHLY_MAX_DAY else "（月初ではないため、月別販売数には使いません）"))
            if errors:
                st.session_state["zozo_daily_save_msg"] = ("err", "保存できなかったファイルがあります：\n" + "\n".join(errors)
                                                           + ("\n\n保存したもの：" + "、".join(saved) if saved else ""))
            else:
                st.session_state["zozo_daily_save_msg"] = ("ok", "✅ 保存しました：" + "、".join(saved))
            st.session_state["zozo_daily_up_ver"] = ver + 1   # アップロード欄を空に戻す
            st.rerun()
        if files:
            months_text = "、".join(f"{d:%Y/%m/%d}" for d, _ in files[-24:])
            st.caption(f"保存済み：{months_text}" + (" …" if len(files) > 24 else ""))

    archive = build_zozo_archive(tuple((path, os.path.getmtime(path), d.isoformat()) for d, path in files))

    # --- 取扱終了にした商品（元に戻せる） ---
    disc = load_zozo_discontinued()
    if disc:
        with st.expander(f"🚫 取扱終了にした商品（{len(disc)}件）"):
            st.caption("納品推奨数システムの「⋯ → 取扱終了にする」で非表示にした商品です。選んで元に戻せます。")
            labels = {x["cs"]: f"{x['cs']}　{x.get('name', '')[:30]}　{x.get('color', '')} {x.get('size', '')}（{x.get('at', '')}）" for x in disc}
            rv = st.session_state.get("zozo_disc_ver", 0)
            sel = st.multiselect("元に戻す商品", list(labels), format_func=lambda k: labels.get(k, k), key=f"zozo_disc_sel_{rv}")
            if st.button("↩️ 選んだ商品を元に戻す", disabled=not sel, key=f"zozo_disc_btn_{rv}"):
                save_zozo_discontinued([x for x in disc if x["cs"] not in set(sel)])
                st.session_state["zozo_disc_ver"] = rv + 1
                st.rerun()
    return archive, [x["cs"] for x in disc]


# ==========================
# 日別在庫履歴（納品推奨数システムの在庫推移グラフ用）
# ==========================
@st.cache_data
def get_tempostar_stock_history_map(file_paths):
    """
    全期間のTempostar CSVから、商品コードごとの日別在庫（変動後）推移を作る。
    戻り値: { 商品コード: [{"d": "YYYYMMDD", "stock": 在庫数}, ...] }（日付昇順）
    """
    if not file_paths:
        return {}

    df_all = load_tempostar_data(tuple(sorted(file_paths)))
    required = {"商品コード", "変動後"}
    if not required.issubset(df_all.columns):
        return {}

    df_all = df_all.copy()
    df_all["商品コード"] = df_all["商品コード"].astype(str).str.strip()
    df_all["_日付"] = df_all["元ファイル"].astype(str).str.extract(r"(\d{8})")
    df_all = df_all.dropna(subset=["_日付", "変動後"])

    # その日の最後の変動後を採用（同じ日の中はファイル内の並び順のまま）
    grouped = (
        df_all.sort_values("_日付", kind="stable")
        .drop_duplicates(subset=["商品コード", "_日付"], keep="last")
        .sort_values(["商品コード", "_日付"], kind="stable")
    )

    # 1行ずつ DataFrame を回すと遅いため、列をリストにしてまとめて組み立てる
    history_map = {}
    for sku, d, v in zip(grouped["商品コード"].tolist(), grouped["_日付"].tolist(), grouped["変動後"].astype(int).tolist()):
        history_map.setdefault(sku, []).append({"d": d, "stock": v})
    return history_map


# ==========================
# 売上個数予想（去年の「翌日」を起点にした期間集計）
# ==========================
def default_forecast_range():
    """
    「去年の翌日」を起点にしたデフォルト期間（1ヶ月分）を返す。
    例）今日が2026/08/08なら、去年の同日は2025/08/08、その翌日である
    2025/08/09を起点日とし、そこから1ヶ月後までをデフォルト範囲にする。
    """
    today = datetime.now().date()
    try:
        last_year_today = today.replace(year=today.year - 1)
    except ValueError:
        # うるう年の2/29対応
        last_year_today = today.replace(year=today.year - 1, day=28)
    start = last_year_today + timedelta(days=1)
    end = (pd.Timestamp(start) + DateOffset(months=1)).date()
    return start, end


def compute_forecast_map(sales_map, start_date, end_date):
    """
    get_tempostar_sales_map() が返す日別売上データから、
    指定期間内の合計を商品コードごとに集計する。
    戻り値: { 商品コード: 期間内合計売上個数 }
    """
    if not sales_map or start_date is None or end_date is None or start_date > end_date:
        return {}
    s = start_date.strftime("%Y%m%d")
    e = end_date.strftime("%Y%m%d")
    result = {}
    for sku, entries in sales_map.items():
        total = sum(item["q"] for item in entries if s <= item["d"] <= e)
        if total > 0:
            result[sku] = total
    return result


def compute_stock_days_remaining(current_stock: float, total_sales: float, period_days: int):
    """
    在庫残日数を計算する。
    戻り値: (残日数(float or None), 表示ラベル(str))
      - 現在庫が0以下                → (0.0, "在庫切れ")
      - 集計期間中の売上個数合計が0   → (None, "実績なし")
      - それ以外                    → (残日数, "{n}日" 形式の文字列は呼び出し側で整形)
    """
    try:
        current_stock = float(current_stock)
    except (TypeError, ValueError):
        current_stock = 0.0
    try:
        total_sales = float(total_sales)
    except (TypeError, ValueError):
        total_sales = 0.0

    if current_stock <= 0:
        return 0.0, "在庫切れ"
    if total_sales <= 0 or period_days <= 0:
        return None, "実績なし"

    one_day_avg = total_sales / period_days
    if one_day_avg <= 0:
        return None, "実績なし"

    days_remaining = current_stock / one_day_avg
    return days_remaining, f"{int(round(days_remaining))}日"


# ==========================
# 楽天RMS 在庫API 2.0 連携
# ==========================
# ※ manageNumber（商品管理番号）＝ Tempostarの「商品基本コード」
#    variantId（楽天SKU）＝ Tempostarの「商品コード」 と同一の運用であることを前提にしています。
# ※ エンドポイント/リクエスト形式は在庫更新用の bulk-upsert と対になる一括取得APIを想定しています。
#    実際にRMSの管理画面（WEB APIサービス配下のAPIドキュメント）で最終確認のうえご利用ください。
RAKUTEN_INVENTORY_BULK_GET_URL = "https://api.rms.rakuten.co.jp/es/2.0/inventories/bulk-get"
RAKUTEN_BATCH_SIZE = 100
RAKUTEN_MAX_WORKERS = 8  # 並列で投げるバッチ数（楽天側のレート制限に応じて調整可）
RAKUTEN_MAX_RETRIES = 4  # 429（レート制限）時の最大リトライ回数
RAKUTEN_RETRY_BASE_WAIT = 2.0  # リトライ時の待機秒数の基準（指数バックオフ: 2s, 4s, 8s, 16s...）


@st.cache_data
def get_rakuten_sku_pairs(file_paths):
    """
    Tempostar CSV全体から (商品基本コード=manageNumber, 商品コード=variantId) の
    重複なしペア一覧を作る。楽天APIへ問い合わせる対象リストとして使う。
    """
    if not file_paths:
        return tuple()

    df_all = load_tempostar_data(tuple(sorted(file_paths)))
    required = {"商品コード", "商品基本コード"}
    if not required.issubset(df_all.columns):
        return tuple()

    pairs = (
        df_all[["商品基本コード", "商品コード"]]
        .astype(str)
        .apply(lambda s: s.str.strip())
        .drop_duplicates()
    )
    pairs = pairs[(pairs["商品基本コード"] != "") & (pairs["商品コード"] != "")]
    return tuple(
        (row["商品基本コード"], row["商品コード"]) for _, row in pairs.iterrows()
    )


def _rakuten_auth_header():
    try:
        rakuten_secrets = st.secrets.get("rakuten", {})
    except Exception:
        rakuten_secrets = {}
    service_secret = rakuten_secrets.get("service_secret")
    license_key = rakuten_secrets.get("license_key")
    if not service_secret or not license_key:
        return None
    token = base64.b64encode(f"{service_secret}:{license_key}".encode("utf-8")).decode("utf-8")
    return f"ESA {token}"


# ---- バックグラウンド更新用の共有キャッシュ（プロセス内メモリ上に保持） ----
# st.cache_data（同期・画面ブロック型）ではなく、別スレッドで取得して
# 終わったものから順に反映する方式にすることで、取得中も画面操作をブロックしない。
#
# 注意: 通常のモジュール直下の変数（例: _state = {...}）は、Streamlitが
# スクリプトを再実行するたびに再代入されて中身が消えてしまう。
# st.cache_resource を使うことで、rerunをまたいでプロセス内に持続させている。


@st.cache_resource
def _get_rakuten_bg_container():
    return {
        "lock": threading.Lock(),
        "map": {},
        "errors": [],
        "fetched_at": None,   # 表示用の "HH:MM:SS"
        "fetched_ts": 0.0,    # TTL判定用のUNIX時刻
        "fetching": False,
        "fetching_started_ts": 0.0,
    }


def _rakuten_fetch_worker(state, pairs, auth_header):
    stock_map = {}
    errors = []
    try:
        headers = {
            "Authorization": auth_header,
            "Content-Type": "application/json; charset=utf-8",
        }
        batches = [pairs[i:i + RAKUTEN_BATCH_SIZE] for i in range(0, len(pairs), RAKUTEN_BATCH_SIZE)]

        def fetch_batch(batch):
            body = {"inventories": [{"manageNumber": mn, "variantId": vid} for mn, vid in batch]}
            last_exc = None
            for attempt in range(RAKUTEN_MAX_RETRIES + 1):
                resp = requests.post(RAKUTEN_INVENTORY_BULK_GET_URL, headers=headers, json=body, timeout=15)
                if resp.status_code == 429:
                    last_exc = requests.exceptions.HTTPError(
                        f"429 Too Many Requests（{attempt + 1}回目）", response=resp
                    )
                    if attempt < RAKUTEN_MAX_RETRIES:
                        # Retry-Afterヘッダーがあればそれを優先、なければ指数バックオフ＋ランダムな揺らぎ
                        retry_after = resp.headers.get("Retry-After")
                        if retry_after:
                            try:
                                wait_sec = float(retry_after)
                            except ValueError:
                                wait_sec = RAKUTEN_RETRY_BASE_WAIT * (2 ** attempt)
                        else:
                            wait_sec = RAKUTEN_RETRY_BASE_WAIT * (2 ** attempt)
                        wait_sec += random.uniform(0, 0.5)  # 複数バッチが同時に再送されるのを避ける
                        time.sleep(wait_sec)
                        continue
                    break
                resp.raise_for_status()
                return resp.json()
            raise last_exc

        with ThreadPoolExecutor(max_workers=RAKUTEN_MAX_WORKERS) as executor:
            future_to_idx = {executor.submit(fetch_batch, b): i for i, b in enumerate(batches)}
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                try:
                    res_json = future.result()
                    for item in res_json.get("inventories", []):
                        vid = item.get("variantId")
                        qty = item.get("quantity")
                        if vid is not None and qty is not None:
                            stock_map[str(vid)] = int(qty)
                except Exception as e:
                    errors.append(f"{idx + 1}件目バッチ: {e}")
    except Exception as e:
        # 想定外のエラーが起きても「取得中」のまま固まらないよう、必ずここを通す
        errors.append(f"予期しないエラー: {e}")
    finally:
        with state["lock"]:
            state["map"] = stock_map
            state["errors"] = errors
            state["fetched_at"] = datetime.now().strftime("%H:%M:%S")
            state["fetched_ts"] = time.time()
            state["fetching"] = False


def get_rakuten_stock_state(pairs, force=False):
    """
    楽天RMS 在庫API 2.0 の在庫データを取得する（非ブロッキング）。
    ・裏側のスレッドで取得し、取得中もその場では待たずに現在キャッシュされている値を返す
    ・取得が完了すると、次にこの関数が呼ばれた（＝次の画面操作でrerunされた）タイミングで新しい値に切り替わる
    ・時間経過による自動再取得は行わない。force=Trueの時だけ取得を開始する
      （呼び出し側で「このセッションでまだ取得していない＝ページ再読み込み直後」または
      「手動更新ボタンが押された」場合にforce=Trueを渡す想定）
    戻り値: (stock_map, errors, fetched_at表示文字列, fetching中かどうか)

    認証情報は .streamlit/secrets.toml に以下の形式で設定してください。
        [rakuten]
        service_secret = "..."
        license_key = "..."
    """
    auth_header = _rakuten_auth_header()
    if not auth_header or not pairs:
        return {}, [], None, False

    state = _get_rakuten_bg_container()

    with state["lock"]:
        # 何らかの理由でスレッドが完了せず「取得中」のまま固まった場合の自己回復
        # （429リトライ時の待機（最大30秒程度×複数バッチ）も考慮し、5分を大きく超えたら異常とみなす）
        if state["fetching"] and (time.time() - state["fetching_started_ts"]) > 300:
            state["fetching"] = False
            state["errors"] = ["前回の取得が完了しないまま長時間経過したため、状態をリセットしました。"]

        already_fetching = state["fetching"]
        should_start = force and not already_fetching

        if should_start:
            state["fetching"] = True
            state["fetching_started_ts"] = time.time()

        result = (
            dict(state["map"]),
            list(state["errors"]),
            state["fetched_at"],
            state["fetching"],
        )

    if should_start:
        t = threading.Thread(target=_rakuten_fetch_worker, args=(state, pairs, auth_header), daemon=True)
        t.start()

    return result


# ==========================
# Amazon SP-API（FBA在庫）連携
# ==========================
# ※ Amazonの出品者SKU ＝ Tempostarの「商品コード」と同一の運用であることを前提にしています。
# ※ Amazon公式のベストプラクティスとして、getInventorySummariesは1日に複数回呼ぶことは
#    推奨されていない（1日1回程度のスナップショット取得が想定されている）ため、
#    楽天と異なり自動更新の間隔を長め（20時間）にしています。手動更新ボタンはいつでも押せます。
# ※ FBA在庫APIは楽天よりレート制限が厳しめのため、並列数を低めに設定しています。
AMAZON_LWA_TOKEN_URL = "https://api.amazon.com/auth/o2/token"
AMAZON_SPAPI_ENDPOINT = "https://sellingpartnerapi-fe.amazon.com"  # 日本を含む極東リージョン
AMAZON_MARKETPLACE_ID_JP = "A1VC38T7YXB528"
AMAZON_INVENTORY_BATCH_SIZE = 50
AMAZON_MAX_WORKERS = 2
AMAZON_MAX_RETRIES = 4
AMAZON_RETRY_BASE_WAIT = 3.0
AMAZON_TTL_SECONDS = 20 * 60 * 60  # 20時間


@st.cache_data
def get_amazon_sku_list(file_paths):
    """Tempostar CSV全体から商品コード（＝Amazon出品者SKU）の重複なし一覧を作る。"""
    if not file_paths:
        return tuple()
    df_all = load_tempostar_data(tuple(sorted(file_paths)))
    if "商品コード" not in df_all.columns:
        return tuple()
    skus = df_all["商品コード"].astype(str).str.strip()
    skus = skus[skus != ""].drop_duplicates()
    return tuple(sorted(skus.tolist()))


def _amazon_credentials():
    try:
        amazon_secrets = st.secrets.get("amazon", {})
    except Exception:
        amazon_secrets = {}
    client_id = amazon_secrets.get("client_id")
    client_secret = amazon_secrets.get("client_secret")
    refresh_token = amazon_secrets.get("refresh_token")
    if not client_id or not client_secret or not refresh_token:
        return None
    return {"client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token}


def _amazon_credentials_diagnosis():
    """
    認証情報が読めない場合に、具体的に何が原因かを切り分けるための診断メッセージを返す。
    問題なければ None を返す。
    """
    try:
        top_level_keys = list(st.secrets.keys())
    except Exception as e:
        return f"st.secrets自体の読み込みに失敗しています（TOMLの書式エラーの可能性）: {e}"

    if "amazon" not in top_level_keys:
        return (
            f"Secretsに [amazon] セクションが見つかりません。"
            f"実際に読み込めているセクション名: {top_level_keys}"
        )

    try:
        amazon_secrets = st.secrets.get("amazon", {})
    except Exception as e:
        return f"[amazon] セクションの読み込みに失敗しています: {e}"

    missing = [
        name for name, val in [
            ("client_id", amazon_secrets.get("client_id")),
            ("client_secret", amazon_secrets.get("client_secret")),
            ("refresh_token", amazon_secrets.get("refresh_token")),
        ] if not val
    ]
    if missing:
        return f"[amazon] セクションはありますが、次の項目が空または未設定です: {', '.join(missing)}"

    return None


def _amazon_get_access_token(creds):
    """リフレッシュトークンからアクセストークン（有効期限約1時間）を取得する。"""
    resp = requests.post(
        AMAZON_LWA_TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": creds["refresh_token"],
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
        },
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


@st.cache_resource
def _get_amazon_bg_container():
    return {
        "lock": threading.Lock(),
        "map": {},  # { SKU: {"fulfillable":n, "inbound":n, "reserved":n, "unfulfillable":n} }
        "errors": [],
        "fetched_at": None,
        "fetched_ts": 0.0,
        "fetching": False,
        "fetching_started_ts": 0.0,
    }


def _amazon_fetch_worker(state, skus, creds):
    stock_map = {}
    errors = []
    try:
        access_token = _amazon_get_access_token(creds)
        headers = {
            "x-amz-access-token": access_token,
            "Content-Type": "application/json",
            "User-Agent": "InventoryDashboard/1.0 (Language=Python)",
        }
        batches = [skus[i:i + AMAZON_INVENTORY_BATCH_SIZE] for i in range(0, len(skus), AMAZON_INVENTORY_BATCH_SIZE)]

        def fetch_batch(batch):
            params = {
                "details": "true",
                "granularityType": "Marketplace",
                "granularityId": AMAZON_MARKETPLACE_ID_JP,
                "marketplaceIds": AMAZON_MARKETPLACE_ID_JP,
                "sellerSkus": ",".join(batch),
            }
            last_exc = None
            for attempt in range(AMAZON_MAX_RETRIES + 1):
                resp = requests.get(
                    f"{AMAZON_SPAPI_ENDPOINT}/fba/inventory/v1/summaries",
                    headers=headers, params=params, timeout=15,
                )
                if resp.status_code == 429:
                    last_exc = requests.exceptions.HTTPError(
                        f"429 Too Many Requests（{attempt + 1}回目）", response=resp
                    )
                    if attempt < AMAZON_MAX_RETRIES:
                        wait_sec = AMAZON_RETRY_BASE_WAIT * (2 ** attempt) + random.uniform(0, 0.5)
                        time.sleep(wait_sec)
                        continue
                    break
                resp.raise_for_status()
                return resp.json()
            raise last_exc

        with ThreadPoolExecutor(max_workers=AMAZON_MAX_WORKERS) as executor:
            future_to_idx = {executor.submit(fetch_batch, b): i for i, b in enumerate(batches)}
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                try:
                    res_json = future.result()
                    summaries = res_json.get("payload", {}).get("inventorySummaries", [])
                    for item in summaries:
                        sku = item.get("sellerSku")
                        if not sku:
                            continue
                        detail = item.get("inventoryDetails", {}) or {}
                        reserved = detail.get("reservedQuantity", {})
                        stock_map[str(sku)] = {
                            "fulfillable": detail.get("fulfillableQuantity", 0),
                            "inbound": (
                                detail.get("inboundWorkingQuantity", 0)
                                + detail.get("inboundShippedQuantity", 0)
                                + detail.get("inboundReceivingQuantity", 0)
                            ),
                            "reserved": reserved.get("totalReservedQuantity", 0) if isinstance(reserved, dict) else 0,
                            "unfulfillable": detail.get("totalUnfulfillableQuantity", 0),
                        }
                except Exception as e:
                    errors.append(f"{idx + 1}件目バッチ: {e}")
    except Exception as e:
        # LWAトークン取得失敗など、想定外のエラーが起きても「取得中」のまま固まらないようにする
        errors.append(f"予期しないエラー: {e}")
    finally:
        with state["lock"]:
            state["map"] = stock_map
            state["errors"] = errors
            state["fetched_at"] = datetime.now().strftime("%H:%M:%S")
            state["fetched_ts"] = time.time()
            state["fetching"] = False


def get_amazon_fba_stock_state(skus, force=False):
    """
    Amazon FBA在庫（getInventorySummaries）を取得する（非ブロッキング）。
    Amazon公式ベストプラクティスに従い、自動更新は約20時間に1回。手動更新ボタンでいつでも即時取得できる。
    戻り値: (stock_map, errors, fetched_at表示文字列, fetching中かどうか)

    認証情報は .streamlit/secrets.toml に以下の形式で設定してください。
        [amazon]
        client_id = "..."
        client_secret = "..."
        refresh_token = "..."
    """
    creds = _amazon_credentials()
    if not creds or not skus:
        return {}, [], None, False

    state = _get_amazon_bg_container()

    with state["lock"]:
        if state["fetching"] and (time.time() - state["fetching_started_ts"]) > 300:
            state["fetching"] = False
            state["errors"] = ["前回の取得が完了しないまま長時間経過したため、状態をリセットしました。"]

        is_stale = (time.time() - state["fetched_ts"]) > AMAZON_TTL_SECONDS
        already_fetching = state["fetching"]
        should_start = (force or is_stale) and not already_fetching

        if should_start:
            state["fetching"] = True
            state["fetching_started_ts"] = time.time()

        result = (
            dict(state["map"]),
            list(state["errors"]),
            state["fetched_at"],
            state["fetching"],
        )

    if should_start:
        t = threading.Thread(target=_amazon_fetch_worker, args=(state, skus, creds), daemon=True)
        t.start()

    return result



def render_rakuten_refresh_control(fetched_at, fetching, errors, key):
    """
    検索条件などの近くに置く、楽天在庫の状態表示＋手動更新ボタン。
    非ブロッキング取得なので、押してもすぐ手が離せる（裏で取得が進み、
    完了すると次の画面操作で自動的に新しい値に切り替わる）。
    普段の画面がログ的な文言で煩雑にならないよう、取得中である旨のみ常時表示し、
    最終取得時刻やエラーの詳細は「📋 ログ」ボタンの中に畳んでおく。
    """
    c1, c2 = st.columns([5, 2])
    with c1:
        if fetching:
            st.caption("📦 楽天在庫を裏で取得中…（そのまま操作を続けられます。完了後、次の操作で反映されます）")
        if fetched_at or errors:
            log_container = st.popover("📋 ログ") if hasattr(st, "popover") else st.expander("📋 ログ")
            with log_container:
                st.caption(f"最終取得: {fetched_at}" if fetched_at else "最終取得: 未取得")
                if errors:
                    st.caption("⚠️ 一部取得エラー")
                    for e in errors:
                        st.code(e, language=None)
    with c2:
        if st.button("🔄 楽天在庫を更新", key=f"rakuten_refresh_{key}", disabled=fetching, use_container_width=True):
            st.session_state["rakuten_force_refresh"] = True
            st.rerun()


def render_amazon_refresh_control(fetched_at, fetching, errors, key):
    """
    Amazon FBA在庫の状態表示＋手動更新ボタン。楽天と同じく非ブロッキング。
    Amazon公式の推奨（1日1回程度）に沿って、自動更新は約20時間間隔にしている。
    """
    c1, c2 = st.columns([5, 2])
    with c1:
        if fetching:
            st.caption("📦 Amazon FBA在庫を裏で取得中…（そのまま操作を続けられます。完了後、次の操作で反映されます）")
        elif fetched_at:
            st.caption(f"📦 Amazon FBA在庫 最終取得: {fetched_at}（自動更新は約20時間おき。Amazon推奨により頻繁な手動更新は控えめに）")
        else:
            st.caption("📦 Amazon FBA在庫：未取得")
        if errors:
            st.caption(f"⚠️ 一部取得エラー: {errors[0]}")
    with c2:
        if st.button("🔄 Amazon在庫を更新", key=f"amazon_refresh_{key}", disabled=fetching, use_container_width=True):
            st.session_state["amazon_force_refresh"] = True
            st.rerun()


# ==========================
# HTML テーブル生成（商品コードクリック対応）
# ==========================
# ==========================
# Amazon機能（FBA業務支援／テンポスター×FBA在庫比較）
# ==========================
# sku_master.xlsx（列: AmazonSKU, テンポスターSKU, …）を置くフォルダ。見つからなければタブ内でアップロードする。
FBA_SKU_MASTER_FOLDER = "amazon用SKUマスター"
FBA_SKU_MASTER_FILE = "sku_master.xlsx"
FBA_COMPARE_HTML = "FBA在庫比較.html"


@st.cache_data(show_spinner=False)
def _read_fba_sku_master(raw: bytes) -> pd.DataFrame:
    df = pd.read_excel(io.BytesIO(raw), dtype=str)
    for c in ("AmazonSKU", "テンポスターSKU"):
        if c in df.columns:
            df[c] = df[c].str.strip()
    return df


def load_fba_sku_master():
    """(DataFrame or None, 読み込み元の説明) を返す。
    「amazon用SKUマスター」フォルダの sku_master.xlsx → 同フォルダ内の他の .xlsx → タブでアップロードしたファイル の順に探す。"""
    path = os.path.join(FBA_SKU_MASTER_FOLDER, FBA_SKU_MASTER_FILE)
    if not os.path.exists(path):
        others = sorted(
            p for p in glob.glob(os.path.join(FBA_SKU_MASTER_FOLDER, "*.xlsx"))
            if not os.path.basename(p).startswith("~$")  # Excelで開いている時の一時ファイルは除く
        )
        path = others[-1] if others else None
    if path:
        with open(path, "rb") as f:
            return _read_fba_sku_master(f.read()), path
    raw = st.session_state.get("fba_sku_master_upload")
    if raw:
        return _read_fba_sku_master(raw), "アップロードしたファイル"
    return None, ""


def fba_amazon_to_tempostar(df_master) -> dict:
    if df_master is None or not {"AmazonSKU", "テンポスターSKU"}.issubset(df_master.columns):
        return {}
    m = df_master.dropna(subset=["AmazonSKU", "テンポスターSKU"])
    m = m[(m["AmazonSKU"] != "") & (m["テンポスターSKU"] != "")]
    m = m.drop_duplicates(subset=["AmazonSKU"], keep="first")
    return dict(zip(m["AmazonSKU"], m["テンポスターSKU"]))


@st.cache_data(show_spinner=False)
def build_fba_compare_payload(paths_with_mtime: tuple, latest_ymd: str, trend_start_ymd: str,
                              trend_file_dates: tuple, master_items: tuple, data_version: int = 0) -> str:
    """FBA在庫比較HTMLに注入するデータ（JSON文字列）。他タブと同じキャッシュ済み集計を流用する。
    引数にファイルの更新時刻を含めるのは、同じ名前のCSVが取得し直されたときに作り直すため。"""
    paths = [p for p, _ in paths_with_mtime]  # 他タブと同じ引数の形（list）で呼んでキャッシュを共有する
    stock_map = get_tempostar_stock_map(paths)
    snap = get_all_sku_snapshot(paths)
    # 在庫推移グラフ用：テンポスター機能のグラフと同じ「直近1年の推移」と「日ごとの内訳」
    trend_map, event_map = get_stock_trend_and_event_maps(paths_with_mtime, trend_start_ymd, STOCK_EVENT_MAP_VERSION)

    def _s(v):
        return "" if v is None or (isinstance(v, float) and math.isnan(v)) else str(v).strip()

    # ts: {商品コード: [現在庫, 商品基本コード, 属性1名, 属性2名]}／names: {商品基本コード: 商品名}
    ts, names = {}, {}
    if not snap.empty:
        cols = [c if c in snap.columns else None for c in ("商品コード", "商品基本コード", "商品名", "属性1名", "属性2名")]
        recs = snap[[c for c in cols if c]].to_dict("records")
        for r in recs:
            code = _s(r.get("商品コード"))
            if not code:
                continue
            base = _s(r.get("商品基本コード"))
            ts[code] = [int(stock_map.get(code, 0)), base, _s(r.get("属性1名")), _s(r.get("属性2名"))]
            if base and base not in names:
                names[base] = _s(r.get("商品名"))
    for code, v in stock_map.items():
        if code and code not in ts:
            ts[code] = [int(v), "", "", ""]

    img_master = load_image_master()
    base_url = "https://image.rakuten.co.jp/hype/cabinet"
    img = {b: base_url + img_master[b] for b in names if img_master.get(b)}

    # 推移は [日付, 在庫] の配列にして軽くする
    trend = {code: [[p["date"], p["value"]] for p in pts] for code, pts in trend_map.items() if pts}

    payload = {
        "ts": ts, "names": names, "img": img,
        "trend": trend, "events": event_map, "fileDates": list(trend_file_dates),
        "master": dict(master_items),
        "meta": {"latest": f"{latest_ymd[:4]}-{latest_ymd[4:6]}-{latest_ymd[6:]}"},
    }
    # 商品名などに "</script>" が含まれても壊れないようにする
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


@st.cache_resource(show_spinner=False, max_entries=1)   # 大きな文字列なので、呼ぶたびに複製しないよう cache_resource（最新の1つだけ持つ）
def build_stockdown_payload(paths_with_mtime: tuple, latest_ymd: str) -> str:
    """在庫下げCSV作成タブに渡すテンポスターのデータ（JSON文字列）。
    {"ts": {商品コード: [現在庫, 商品基本コード, 属性1名, 属性2名]}, "names": {商品基本コード: 商品名}, "latest": "YYYY-MM-DD"}"""
    paths = [p for p, _ in paths_with_mtime]
    stock_map = get_tempostar_stock_map(paths)
    snap = get_all_sku_snapshot(paths)

    def _s(v):
        return "" if v is None or (isinstance(v, float) and math.isnan(v)) else str(v).strip()

    ts, names = {}, {}
    if not snap.empty:
        cols = [c for c in ("商品コード", "商品基本コード", "商品名", "属性1名", "属性2名") if c in snap.columns]
        for r in snap[cols].to_dict("records"):
            code = _s(r.get("商品コード"))
            if not code:
                continue
            base = _s(r.get("商品基本コード"))
            ts[code] = [int(stock_map.get(code, 0)), base, _s(r.get("属性1名")), _s(r.get("属性2名"))]
            if base and base not in names:
                names[base] = _s(r.get("商品名"))
    for code, v in stock_map.items():
        if code and code not in ts:
            ts[code] = [int(v), "", "", ""]
    latest = f"{latest_ymd[:4]}-{latest_ymd[4:6]}-{latest_ymd[6:]}" if latest_ymd else ""
    return json.dumps({"ts": ts, "names": names, "latest": latest}, ensure_ascii=False, separators=(",", ":"))


def render_stockdown_csv_tab(file_infos):
    """在庫下げCSV作成タブ：品番を入れると楽天の選択肢が並び、数量を入れてテンポスター用の在庫下げCSVを作る。"""
    if file_infos:
        paths_with_mtime = tuple((fi["path"], os.path.getmtime(fi["path"])) for fi in file_infos)
        latest_ymd = max(fi["date"] for fi in file_infos).strftime("%Y%m%d")
        payload = build_stockdown_payload(paths_with_mtime, latest_ymd)
    else:
        payload = json.dumps({"ts": {}, "names": {}, "latest": ""})
    render_stockdown_tab(_rakuten_auth_header, payload)


def _fba_generate_auto_print_html(df):
    """ピッキングリスト（旧FBA業務支援アプリと同じ内容。表示と同時に印刷ダイアログを開く）"""
    df = df[df["SKU"].notna() & df["商品名_x"].notna()]
    df = df.sort_values("SKU")
    out = """
    <html><head><meta charset='utf-8'>
    <script>window.onload = function() { window.print(); }</script>
    <style>
    body { font-family: 'Yu Gothic', sans-serif; font-size: 10pt; }
    table { width: 100%; border-collapse: collapse; page-break-after: always; }
    th, td { border: 1px solid #333; padding: 4px; }
    th { background-color: #f0f0f0; }
    td.wrap { word-wrap: break-word; white-space: normal; }
    td.nowrap { white-space: nowrap; }
    </style></head><body>
    <h3>ピッキングリスト</h3>
    <table>
    <tr>
        <th style='width:15%'>SKU</th>
        <th style='width:30%'>商品名</th>
        <th style='width:10%'>ASIN</th>
        <th style='width:10%'>FNSKU</th>
        <th style='width:10%'>数量</th>
        <th style='width:10%'>タイプ1</th>
        <th style='width:15%'>タイプ2</th>
    </tr>
    """
    for _, row in df.iterrows():
        t1 = row["タイプ1"] if pd.notna(row.get("タイプ1")) else ""
        t2 = row["タイプ2"] if pd.notna(row.get("タイプ2")) else ""
        asin = row["ASIN"] if pd.notna(row.get("ASIN")) else ""
        fnsku = row["FNSKU"] if pd.notna(row.get("FNSKU")) else ""
        out += (
            f"<tr><td>{row['SKU']}</td><td class='wrap'>{row['商品名_x']}</td><td>{asin}</td><td>{fnsku}</td>"
            f"<td>{row['数量']}</td><td class='nowrap'>{t1}</td><td class='nowrap'>{t2}</td></tr>"
        )
    out += f"</table><!-- {uuid.uuid4()} --></body></html>"
    return out


def _fba_safe_negate(value):
    try:
        return -int(value)
    except Exception:
        return ""


def render_fba_support_tab(df_master):
    """FBA業務支援アプリ（CSV出力＋印刷表示）を移植したもの。処理内容は旧アプリと同じ。"""
    if df_master is None:
        st.info("sku_master.xlsx を読み込むと使えます（このタブの上で読み込めます）。")
        return

    uploaded_file = st.file_uploader("CSVファイルをアップロードしてください", type="csv", key="fba_support_csv")
    if not uploaded_file:
        return

    # アップロードCSV読み込み（6行目がヘッダー）。UTF-8で読めなければShift-JISで読む
    raw = uploaded_file.getvalue()
    df_csv = None
    for enc in ("utf-8-sig", "cp932"):
        try:
            df_csv = pd.read_csv(io.BytesIO(raw), skiprows=5, encoding=enc)
            break
        except UnicodeDecodeError:
            continue
    if df_csv is None or "SKU" not in df_csv.columns:
        st.error("CSVを読み込めませんでした。6行目に「SKU」「数量」などの見出しがあるCSVか確認してください。")
        return
    df_csv["SKU"] = df_csv["SKU"].astype(str).str.strip()

    merged_df = df_csv.merge(df_master, left_on="SKU", right_on="AmazonSKU", how="left")
    # 旧アプリは商品名がCSV・マスタの両方にある前提（→「商品名_x」）。片方にしか無い場合も動くようにする
    if "商品名_x" not in merged_df.columns and "商品名" in merged_df.columns:
        merged_df["商品名_x"] = merged_df["商品名"]

    # Excelの IF＋XLOOKUP と同じロジック
    merged_df["商品コード"] = merged_df.apply(
        lambda row: "" if row["SKU"] == "" else (row["テンポスターSKU"] if pd.notna(row["テンポスターSKU"]) else row["SKU"]),
        axis=1,
    )

    stock_df = merged_df[["商品コード", "数量"]].copy()
    stock_df["数量"] = stock_df["数量"].apply(_fba_safe_negate)
    stock_df = stock_df.replace(["nan", "NaN", np.nan], "").astype(str)
    stock_df = stock_df[~((stock_df["商品コード"] == "") & (stock_df["数量"] == ""))]
    stock_df = stock_df.rename(columns={"数量": "想定在庫数"})

    csv_bytes = stock_df.to_csv(index=False).encode("cp932")
    now = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d_%H-%M")
    st.download_button(
        "📥 在庫アップロードCSVダウンロード", csv_bytes,
        file_name=f"在庫アップロードデータ_{now}.csv", mime="text/csv", key="fba_support_dl",
    )

    st.subheader("🖨 ワンクリック印刷：ピッキングリスト")
    if st.button("📄 ピッキングリストを印刷", key="fba_support_print"):
        components.html(_fba_generate_auto_print_html(merged_df), height=1500, scrolling=True)


def render_fba_compare_tab(file_infos, df_master):
    """テンポスター × FBA 在庫比較（HTML/JSツール埋め込み。FBAのCSVはHTML内で読み込む）"""
    if not os.path.exists(FBA_COMPARE_HTML):
        st.error(f"『{FBA_COMPARE_HTML}』が見つかりません。app.py と同じフォルダに配置してください。")
        return

    # テンポスター機能のグラフと同じ範囲（直近1年）・同じ引数で集計して、キャッシュを共有する
    paths_with_mtime = tuple((fi["path"], os.path.getmtime(fi["path"])) for fi in file_infos)
    min_date = min(fi["date"] for fi in file_infos)
    max_date = max(fi["date"] for fi in file_infos)
    latest_ymd = max_date.strftime("%Y%m%d")
    trend_start_date = max(min_date, (pd.Timestamp(max_date) - DateOffset(years=1)).date())
    trend_file_dates = tuple(fi["date"].strftime("%Y-%m-%d") for fi in file_infos if trend_start_date <= fi["date"] <= max_date)
    master_items = tuple(sorted(fba_amazon_to_tempostar(df_master).items()))
    if df_master is None:
        st.caption("ℹ️ sku_master.xlsx が未読み込みのため、Amazon SKUをそのまま商品コードとして照合します。")

    with perf("　Amazon内訳：在庫比較のデータ作成"):
        payload = build_fba_compare_payload(
            paths_with_mtime, latest_ymd, trend_start_date.strftime("%Y%m%d"), trend_file_dates, master_items,
            STOCK_EVENT_MAP_VERSION,
        )

    with open(FBA_COMPARE_HTML, "r", encoding="utf-8") as f:
        html_content = f.read()
    # 本体スクリプトが動く前に注入データを読み込ませるため、<head>の直後に挿入
    with perf("　Amazon内訳：発注履歴の注文日"):
        order_events = build_order_events_all([p for p, _ in paths_with_mtime], list(trend_file_dates))
    order_json = json.dumps(order_events, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_content = html_content.replace(
        "<head>",
        f"<head><script>window.__FBA_DATA__ = {payload}; window.__ORDER_EVENTS__ = {order_json};</script>",
        1,
    )

    if hasattr(st, "iframe"):
        st.iframe(html_content, height="content", width="stretch")
    else:
        components.html(html_content, height=2600, scrolling=True)


def render_amazon_tab(file_infos):
    df_master, master_src = load_fba_sku_master()
    if df_master is not None:
        st.caption(f"sku_master：{len(df_master):,}件（{master_src}）")
    else:
        st.warning(f"『{FBA_SKU_MASTER_FOLDER}』フォルダに sku_master.xlsx が見つかりません。下で一時的にアップロードすることもできます。")
        up = st.file_uploader(
            "sku_master.xlsx をアップロード（列：AmazonSKU, テンポスターSKU …）", type=["xlsx"], key="fba_sku_master_uploader"
        )
        if up is not None:
            st.session_state["fba_sku_master_upload"] = up.getvalue()
            df_master, master_src = load_fba_sku_master()
            st.caption(f"sku_master：{len(df_master):,}件（{master_src}）")

    tab_support, tab_compare = st.tabs(["📤 FBA業務支援アプリ（CSV出力＋印刷表示）", "📦 テンポスター×FBA在庫比較"])
    with tab_support:
        render_fba_support_tab(df_master)
    with tab_compare:
        render_fba_compare_tab(file_infos, df_master)


# ==========================
# 売上個数一覧用：他モールCSV（ZOZO在庫日報／Amazon在庫補充レポート）の読み込み
# ==========================
def _read_csv_bytes_as_str(raw: bytes):
    """アップロードCSVを文字列のまま読む（UTF-8 → BOM付きUTF-8 → Shift-JIS の順に試す）。
    品番・SKUの先頭0などが消えないよう、全列を文字列として読み込む。"""
    for enc in ("utf-8-sig", "utf-8", "cp932"):
        try:
            return pd.read_csv(io.BytesIO(raw), encoding=enc, dtype=str)
        except (UnicodeDecodeError, pd.errors.ParserError):
            continue
    return None


def _to_int_series(s: pd.Series) -> pd.Series:
    return (
        pd.to_numeric(s.fillna("").astype(str).str.replace(",", "", regex=False).str.strip(), errors="coerce")
        .fillna(0)
        .astype(int)
    )


@st.cache_data(show_spinner=False)
def parse_zozo_daily_report(raw: bytes, sku_master_items: tuple):
    """ZOZOの在庫日報CSVを、テンポスターの商品コード（SKU）単位に集計する。
    紐付けは SKUマスター（CS品番 → SKU）。1つのSKUに複数のCS品番が紐づく場合は合算する。
    戻り値: (結果dict or None, エラーメッセージ or None)
      結果dict: {"stock": {SKU: 販売可能数合計}, "sales30": {SKU: 直近30日販売数},
                 "rows": CSVの行数, "unmapped": SKUマスターに無かったCS品番の件数}"""
    df = _read_csv_bytes_as_str(raw)
    if df is None:
        return None, "CSVを読み込めませんでした。"
    df.columns = [str(c).strip() for c in df.columns]
    need = ["CS品番", "販売可能数合計", "直近30日販売数"]
    missing = [c for c in need if c not in df.columns]
    if missing:
        return None, f"在庫日報CSVに次の列が見つかりません: {', '.join(missing)}"

    df["CS品番"] = df["CS品番"].fillna("").astype(str).str.strip()
    df = df[df["CS品番"] != ""].copy()
    rows = len(df)

    cs2sku = {str(cs).strip(): str(sku).strip() for cs, sku in sku_master_items if cs and sku}
    df["_SKU"] = df["CS品番"].map(cs2sku)
    unmapped = int(df["_SKU"].isna().sum())
    df = df.dropna(subset=["_SKU"])

    df["販売可能数合計"] = _to_int_series(df["販売可能数合計"])
    df["直近30日販売数"] = _to_int_series(df["直近30日販売数"])
    g = df.groupby("_SKU")[["販売可能数合計", "直近30日販売数"]].sum()

    return {
        "stock": {k: int(v) for k, v in g["販売可能数合計"].items()},
        "sales30": {k: int(v) for k, v in g["直近30日販売数"].items()},
        "rows": rows,
        "unmapped": unmapped,
    }, None


@st.cache_data(show_spinner=False)
def parse_fba_replenishment_report(raw: bytes, master_items: tuple):
    """Amazonの在庫補充レポートCSVを、テンポスターの商品コード（SKU）単位に集計する。
    紐付けは sku_master.xlsx（AmazonSKU → テンポスターSKU）。マスターに無いSKUは、
    「テンポスター×FBA在庫比較」と同じくAmazon SKUをそのまま商品コードとして扱う。
    戻り値: (結果dict or None, エラーメッセージ or None)
      結果dict: {"stock": {SKU: 販売可能な商品の合計}, "sales30": {SKU: 過去30日販売数},
                 "rows": CSVの行数, "converted": sku_masterで変換できた件数}"""
    df = _read_csv_bytes_as_str(raw)
    if df is None:
        return None, "CSVを読み込めませんでした。"
    df.columns = [str(c).strip() for c in df.columns]
    need = ["Merchant SKU", "販売可能な商品の合計", "過去30日間に販売されたユニット数"]
    missing = [c for c in need if c not in df.columns]
    if missing:
        return None, f"在庫補充レポートCSVに次の列が見つかりません: {', '.join(missing)}"

    df["Merchant SKU"] = df["Merchant SKU"].fillna("").astype(str).str.strip()
    df = df[df["Merchant SKU"] != ""].copy()
    rows = len(df)

    a2t = dict(master_items)
    mapped = df["Merchant SKU"].map(a2t)
    converted = int(mapped.notna().sum())
    df["_SKU"] = mapped.fillna(df["Merchant SKU"]).astype(str).str.strip()

    df["販売可能な商品の合計"] = _to_int_series(df["販売可能な商品の合計"])
    df["過去30日間に販売されたユニット数"] = _to_int_series(df["過去30日間に販売されたユニット数"])
    g = df.groupby("_SKU")[["販売可能な商品の合計", "過去30日間に販売されたユニット数"]].sum()

    return {
        "stock": {k: int(v) for k, v in g["販売可能な商品の合計"].items()},
        "sales30": {k: int(v) for k, v in g["過去30日間に販売されたユニット数"].items()},
        "rows": rows,
        "converted": converted,
    }, None


# ==========================
# 他モールCSV（ZOZO在庫日報／Amazon在庫補充レポート）の共通アップロード欄
# ==========================
# 売上個数一覧・発注推奨一覧のどちらでアップロードしても、両方のタブで同じCSVを使う。
# アップロードされたファイルは session_state に保存し、アップロード欄の代わりに
# 「読込済み：ファイル名 ✕」を表示する（✕で解除すると、アップロード欄に戻る）。
_SHARED_CSV_SPECS = {
    "zozo": {
        "label": "📦 ZOZO 在庫日報CSV（任意）",
        "help": "アップロードすると「ZOZO 30日販売」「ZOZO在庫」の列を表示します。SKUマスター（CS品番→SKU）で紐付けます。売上個数一覧・発注推奨一覧で共通です。",
    },
    "fba": {
        "label": "🛒 Amazon 在庫補充レポートCSV（任意）",
        "help": "アップロードすると「Amazon 30日販売」「Amazon FBA在庫」の列を表示します。sku_master.xlsx（AmazonSKU→テンポスターSKU）で紐付けます。売上個数一覧・発注推奨一覧で共通です。",
    },
}


def _render_shared_csv_slot(kind: str, tab_key: str):
    """1つ分のアップロード欄（または読込済み表示）を描画し、保存済みの {name, bytes} を返す。"""
    spec = _SHARED_CSV_SPECS[kind]
    store_key = f"shared_csv_{kind}"
    ver_key = f"shared_csv_{kind}_ver"
    stored = st.session_state.get(store_key)

    if stored:
        st.markdown(f"**{spec['label']}**")
        c1, c2 = st.columns([5, 1])
        with c1:
            st.success(f"✅ 読込済み：{stored['name']}")
        with c2:
            if st.button("✕ 解除", key=f"shared_csv_clear_{kind}_{tab_key}", use_container_width=True):
                st.session_state.pop(store_key, None)
                # アップロード欄を作り直して、前のファイルが残らないようにする
                st.session_state[ver_key] = st.session_state.get(ver_key, 0) + 1
                st.rerun()
        return stored

    up = st.file_uploader(
        spec["label"],
        type="csv",
        key=f"shared_csv_up_{kind}_{tab_key}_{st.session_state.get(ver_key, 0)}",
        help=spec["help"],
    )
    if up is not None:
        st.session_state[store_key] = {"name": up.name, "bytes": up.getvalue()}
        st.rerun()   # もう一方のタブにも反映させるため、画面を作り直す
    return None


def render_shared_csv_uploaders(tab_key: str):
    """ZOZO・Amazonのアップロード欄を横並びで描画し、集計済みのデータを返す。
    戻り値: (zozo_data or None, fba_data or None)
      各dataは parse_zozo_daily_report / parse_fba_replenishment_report の結果dict。"""
    u1, u2 = st.columns(2)
    with u1:
        zozo_stored = _render_shared_csv_slot("zozo", tab_key)
    with u2:
        fba_stored = _render_shared_csv_slot("fba", tab_key)

    zozo_data, fba_data = None, None
    if zozo_stored:
        sku_master_items = tuple((d["cs_no"], d["sku"]) for d in load_sku_master())
        if not sku_master_items:
            u1.warning("『SKUマスター』フォルダにCSV（列名: CS品番, SKU）が無いため、ZOZOのデータを紐付けできません。")
        else:
            zozo_data, zozo_err = parse_zozo_daily_report(zozo_stored["bytes"], sku_master_items)
            if zozo_err:
                u1.error(zozo_err)
    if fba_stored:
        df_fba_master, _ = load_fba_sku_master()
        fba_master_items = tuple(sorted(fba_amazon_to_tempostar(df_fba_master).items()))
        fba_data, fba_err = parse_fba_replenishment_report(fba_stored["bytes"], fba_master_items)
        if fba_err:
            u2.error(fba_err)
        elif df_fba_master is None:
            u2.caption("ℹ️ sku_master.xlsx が見つからないため、Amazon SKUをそのまま商品コードとして照合しています。")
    return zozo_data, fba_data


def other_csv_notes(zozo_data, fba_data, all_codes: set) -> str:
    """他モールCSVの取り込み状況（紐付けできなかった件数など）を1行の文字列にする。"""
    notes = []
    if zozo_data:
        not_in_ts = sum(1 for k in zozo_data["stock"] if k not in all_codes)
        note = f"ZOZO在庫日報：{zozo_data['rows']:,}行"
        if zozo_data["unmapped"]:
            note += f"（SKUマスター未登録のCS品番 {zozo_data['unmapped']:,}件は除外）"
        if not_in_ts:
            note += f"／テンポスターに無い商品コード {not_in_ts:,}件"
        notes.append(note)
    if fba_data:
        not_in_ts = sum(1 for k in fba_data["stock"] if k not in all_codes)
        note = f"Amazon在庫補充レポート：{fba_data['rows']:,}行（sku_masterで変換 {fba_data['converted']:,}件）"
        if not_in_ts:
            note += f"／テンポスターに無い商品コード {not_in_ts:,}件"
        notes.append(note)
    return " ｜ ".join(notes)


def make_html_table(df: pd.DataFrame) -> str:
    thead = "<thead><tr>" + "".join(
        f"<th>{html.escape(str(c))}</th>" for c in df.columns
    ) + "</tr></thead>"

    body_rows = []
    for _, row in df.iterrows():
        tds = []
        for col in df.columns:
            val = row[col]

            if col == "商品コード":
                code = html.escape(str(val))
                # ★同じタブで開く（新規タブにならないように）
                link = (
                    f"<a href='?sku={code}' target='_self' "
                    f"style='color:#0073e6; text-decoration:none;'>{code}</a>"
                )
                tds.append(f"<td>{link}</td>")

            elif col == "画像":
                tds.append(f"<td>{val}</td>")

            # ★HTMLをそのまま表示する列（ここに「現在庫」も追加）
            elif col in ["発注推奨数", "指定日売上個数(昨年売上個数)", "現在庫"]:
                tds.append(f"<td>{val}</td>")

            else:
                tds.append(f"<td>{html.escape(str(val))}</td>")

        body_rows.append("<tr>" + "".join(tds) + "</tr>")

    return f"""
    <table class="sku-table">
      {thead}
      <tbody>{"".join(body_rows)}</tbody>
    </table>
    """


# ==========================
# インタラクティブ結果テーブル（HTML/JS埋め込み）
# 一覧のチェック状態とグラフモーダルの開閉を同一JS内で完結させることで、
# 閉じる操作（✕ボタン／モーダル外クリック／ESCキーのいずれ）に関わらず
# チェックが必ず連動して外れるようにする。
# ==========================

def compute_stock_trend_map(df_main: pd.DataFrame, sku_col: str = "商品コード") -> dict:
    """SKUごとの在庫推移（日付・在庫数）をグラフ用に事前集計する。1日1点（その日の最後の変動後）。"""
    if df_main is None or df_main.empty:
        return {}
    if "変動後" not in df_main.columns or "元ファイル" not in df_main.columns:
        return {}

    has_time = "更新日時" in df_main.columns
    df = df_main[[sku_col, "元ファイル", "変動後"] + (["更新日時"] if has_time else [])].copy()
    df["日付"] = pd.to_datetime(df["元ファイル"].astype(str).str.extract(r"(\d{8})")[0], format="%Y%m%d", errors="coerce")
    df["変動後"] = pd.to_numeric(df["変動後"], errors="coerce")
    df = df.dropna(subset=["日付", "変動後"])
    df[sku_col] = df[sku_col].astype(str).str.strip()
    # その日の最後の変動後（更新日時が一番新しい行）を採用する
    df = df.sort_values(["日付", "更新日時"] if has_time else ["日付"], kind="stable")
    df = df.drop_duplicates(subset=[sku_col, "日付"], keep="last")
    df = df.sort_values([sku_col, "日付"], kind="stable")

    trend_map = {}
    skus = df[sku_col].tolist()
    dates = df["日付"].dt.strftime("%Y-%m-%d").tolist()
    values = df["変動後"].astype(int).tolist()
    for sku, d, v in zip(skus, dates, values):
        trend_map.setdefault(sku, []).append({"date": d, "value": v})
    return trend_map


def compute_stock_event_map(df_main: pd.DataFrame, sku_col: str = "商品コード") -> dict:
    """SKUごと・日付ごとに、在庫変動の内訳（更新理由別）をグラフ用に事前集計する。
    戻り値: {sku: {"YYYY-MM-DD": {"s": 売上数, "c": [[ユーザー名, 回数, 増減合計], ...], "o": その他の増減合計}}}
      s: 受注取込の増減値の合計の符号を反転したもの（＝純粋な売上数）。受注取込が無い日は含めない。
      c: 在庫CSV取込をユーザー名ごとにまとめたもの（回数＝CSV行数）。
      op / on: 上記以外（WEB画面など）の増減値の「プラス分の合計」「マイナス分の合計」。該当が無ければ含めない。
      m: 上記以外（WEB画面・受注修正など、人が手で変えたもの）を、更新理由・ユーザーごとにまとめたもの
         [[更新理由, ユーザー名, 回数, 増減合計], ...]。グラフで「誰が変えたか」を出すのに使う。"""
    if df_main is None or df_main.empty:
        return {}
    need = {"更新理由", "増減値", "元ファイル"}
    if not need.issubset(df_main.columns):
        return {}

    cols = [sku_col, "元ファイル", "更新理由", "増減値"] + (["ユーザー"] if "ユーザー" in df_main.columns else [])
    df = df_main[cols].copy()
    df["日付"] = pd.to_datetime(df["元ファイル"].astype(str).str.extract(r"(\d{8})")[0], format="%Y%m%d", errors="coerce")
    df["増減値"] = pd.to_numeric(df["増減値"], errors="coerce")
    df = df.dropna(subset=["日付", "増減値"])
    df["更新理由"] = df["更新理由"].astype(str).str.strip()
    if "ユーザー" not in df.columns:
        df["ユーザー"] = ""
    df["ユーザー"] = df["ユーザー"].fillna("").astype(str).str.strip().replace("", "不明")
    df[sku_col] = df[sku_col].astype(str).str.strip()
    df["_d"] = df["日付"].dt.strftime("%Y-%m-%d")

    kind = pd.Series("o", index=df.index)
    kind[df["更新理由"].str.contains("在庫CSV取込", na=False)] = "c"
    kind[df["更新理由"].str.contains("受注取込", na=False)] = "s"   # 両方含む場合は受注取込を優先（従来と同じ）

    event_map = {}

    def _slot(sku, d):
        return event_map.setdefault(sku, {}).setdefault(d, {})

    sales = df[kind == "s"].groupby([sku_col, "_d"])["増減値"].sum()
    for (sku, d), v in sales.items():
        _slot(sku, d)["s"] = int(-v)

    csv_g = df[kind == "c"].groupby([sku_col, "_d", "ユーザー"])["増減値"].agg(["size", "sum"])
    for (sku, d, user), row in zip(csv_g.index, csv_g.itertuples(index=False)):
        _slot(sku, d).setdefault("c", []).append([user, int(row[0]), int(row[1])])

    oth = df[kind == "o"].copy()
    oth["_pos"] = oth["増減値"].where(oth["増減値"] > 0, 0)
    oth["_neg"] = oth["増減値"].where(oth["増減値"] < 0, 0)
    oth_g = oth.groupby([sku_col, "_d"])[["_pos", "_neg"]].sum()
    for (sku, d), row in zip(oth_g.index, oth_g.itertuples(index=False)):
        pos, neg = int(row[0]), int(row[1])
        if pos or neg:
            slot = _slot(sku, d)
            if pos:
                slot["op"] = pos
            if neg:
                slot["on"] = neg

    # 手動の変更（WEB画面・受注修正など）を、更新理由・ユーザーごとに（増減0の行は除く）
    man = oth[oth["増減値"] != 0]
    man_g = man.groupby([sku_col, "_d", "更新理由", "ユーザー"])["増減値"].agg(["size", "sum"])
    for (sku, d, reason, user), row in zip(man_g.index, man_g.itertuples(index=False)):
        _slot(sku, d).setdefault("m", []).append([reason, user, int(row[0]), int(row[1])])

    return event_map


# 在庫推移・内訳の集計の版番号。集計の中身（compute_stock_trend_map / compute_stock_event_map）を変えた時は
# この数字を1つ上げる。キャッシュは呼び出し側の関数しか見ないため、上げないと古い集計結果が使われ続ける。
#   2: 内訳に手動変更の「誰が・何の理由で」（m）を追加
STOCK_EVENT_MAP_VERSION = 2


@st.cache_data(show_spinner=False)
def get_stock_trend_and_event_maps(all_paths_with_mtime: tuple, start_yyyymmdd: str, data_version: int = STOCK_EVENT_MAP_VERSION):
    """在庫推移マップと内訳マップを計算して返す。CSVが変わらない限り結果を使い回す
    （検索や日付変更のたびに再計算しないため）。引数にファイルの更新時刻を含めるのは、
    同じ名前のCSVが取得し直されたときにキャッシュを無効にするため。
    CSVは、売上マップ・在庫履歴マップと同じ「全ファイル」の読み込み結果を共有して、
    start_yyyymmdd 以降の日付だけ使う（同じCSVを何度も読み直さない）。"""
    paths = tuple(sorted(p for p, _ in all_paths_with_mtime))
    if not paths:
        return {}, {}
    df = load_tempostar_data(paths)
    ymd = df["元ファイル"].astype(str).str.extract(r"(\d{8})")[0]
    df = df[ymd >= start_yyyymmdd]
    return compute_stock_trend_map(df), compute_stock_event_map(df)


def filter_trend_map(trend_map: dict, skus) -> dict:
    """トレンドマップから、指定SKU群だけを抜き出す（不要なSKUの埋め込みを避けて軽量化）。"""
    sku_set = {str(s).strip() for s in skus if pd.notna(s)}
    return {k: v for k, v in trend_map.items() if k in sku_set}


def render_interactive_sku_table(
    df_view: pd.DataFrame,
    trend_map: dict,
    columns: list,
    key: str,
    sku_col: str = "商品コード",
    default_sort_key: str = None,
    default_sort_dir: str = "desc",
    page_size: int = 100,
    height: int = 900,
    auto_height: bool = False,
    event_map: dict = None,
    file_dates: list = None,
):
    """
    一覧表示＋行クリックでの在庫推移グラフ表示を、HTML/JSで完結させて描画する。
    columns: [{"key": "列名", "label": "表示名", "type": "image|number|order|status|text"}, ...]
    auto_height: Trueの場合、テーブル内部のスクロールを無くし、コンテンツの高さに
                 埋め込み全体（iframe）を自動追従させる（＝スクロールバーが1つだけになる）。
    """
    if df_view is None or df_view.empty:
        st.info("表示できるデータがありません。")
        return

    col_keys = [c["key"] for c in columns if c["key"] in df_view.columns]
    # 下段表示用の列（前年売上など）も一緒に渡す
    col_keys += [c["sub"] for c in columns if c.get("sub") and c["sub"] in df_view.columns and c["sub"] not in col_keys]
    df_data = df_view[col_keys].copy()

    # NaN/NaT を JSON 変換可能な None に変換
    records = json.loads(df_data.where(pd.notnull(df_data), None).to_json(orient="records", force_ascii=False))

    trend_json = json.dumps(trend_map, ensure_ascii=False)
    events_json = json.dumps(event_map or {}, ensure_ascii=False)
    file_dates_json = json.dumps(sorted(file_dates or []), ensure_ascii=False)
    data_json = json.dumps(records, ensure_ascii=False)
    columns_json = json.dumps(columns, ensure_ascii=False)

    default_sort_key = default_sort_key or (col_keys[0] if col_keys else "")

    html_template = r"""
<style>
  @import url('https://fonts.googleapis.com/css2?family=M+PLUS+Rounded+1c:wght@500;700;800&family=Noto+Sans+JP:wght@400;500;700&display=swap');
  :root {
    --ink: #2A2440;
    --ink-soft: #74708C;
    --accent: #FF6B4A;
    --accent-soft: #FFE7DE;
    --violet: #7B5FFF;
    --violet-soft: #EDE9FF;
    --coral: #FF4D6D;
    --sun: #FF9F1C;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: 'Noto Sans JP', -apple-system, BlinkMacSystemFont, "Segoe UI", Meiryo, sans-serif; color: var(--ink); }
  .wrap { background:#fff; border-radius:18px; box-shadow:0 4px 16px rgba(42,36,64,0.10); overflow:hidden; }
  .scroll-area { max-height: __TABLE_MAXH__px; overflow-y: auto; overflow-x: auto; }
  .scroll-area.auto-h { max-height: none; overflow-y: visible; }
  table.sku-table { border-collapse: collapse; font-size: 13px; width: 100%; background:#fff; }
  .sku-table th { background:var(--violet-soft); color:var(--violet); font-size:12px; font-weight:700;
    font-family: 'M PLUS Rounded 1c', sans-serif; letter-spacing:0.03em; padding:8px 8px; border-bottom:2px solid #fff; white-space:normal; line-height:1.35;
    position: sticky; top: 0; z-index: 2; cursor: pointer; user-select: none; }
  .sku-table th .arrow { margin-left:3px; opacity:0.45; font-size:10px; }
  .sku-table th .th-ctl { white-space:nowrap; }
  .scroll-area { overflow-x:hidden !important; }   /* 横スクロールは出さない（列の幅で画面に収める） */
  .sku-table td.one-line { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .sku-table td.name-cell { overflow:hidden; }
  .sku-table.squeezed td { overflow:hidden; text-overflow:ellipsis; }
  /* 詰め表示：列が多くて画面に収まらない時だけ、文字を一回り小さく・余白を狭くする（画像の大きさは変えない） */
  .sku-table.dense { font-size:11.5px; }
  .sku-table.dense th { font-size:10.5px; padding:6px 5px; }
  .sku-table.dense td { padding:7px 5px; }
  .sku-table.dense td.emph-violet, .sku-table.dense td.emph-blue { font-size:13px; }
  .sku-table.dense .order-col { padding:2px 8px; font-size:11.5px; min-width:30px; }
  .sku-table.dense .stock-danger, .sku-table.dense .stock-warn { font-size:10.5px; }
  .sku-table.dense .ordered-badge { font-size:10px; padding:1px 6px; }
  .sku-table.dense .prev-line { font-size:10px; }
  /* 表の上のツールバー（左：かけているフィルター／右：表示する列） */
  .tbl-toolbar { display:flex; align-items:center; gap:8px; padding:8px 14px; background:#FAF9FF; border-bottom:1px solid #f1eefc; }
  .tbl-toolbar .filter-chips { flex:1; padding:0; background:transparent; border:0; }
  .tbl-toolbar .colvis-btn { margin-left:auto; border:1px solid #DDD7F5; background:#fff; color:var(--violet); border-radius:999px;
    padding:4px 12px; font-size:12px; font-weight:600; cursor:pointer; font-family:inherit; white-space:nowrap; }
  .tbl-toolbar .colvis-btn:hover { background:var(--violet-soft); }
  .tbl-toolbar .colvis-btn.on { background:var(--violet); border-color:var(--violet); color:#fff; }
  .colvis-menu { width:240px; }
  .sku-table td.no-rows { text-align:center; color:var(--ink-soft); padding:28px 10px; cursor:default; }
  /* 見出しの「▼」フィルターボタン */
  .sku-table th .fbtn { margin-left:2px; border:1px solid transparent; background:transparent; color:var(--violet); border-radius:6px;
    cursor:pointer; font-size:10px; padding:1px 4px; opacity:0.55; font-family:inherit; vertical-align:middle; }
  .sku-table th .fbtn:hover { opacity:1; background:#fff; border-color:#D9D1FF; }
  .sku-table th .fbtn.on { opacity:1; background:var(--accent); color:#fff; }
  /* かけているフィルターの札 */
  .filter-chips { display:none; flex-wrap:wrap; align-items:center; gap:6px 8px; padding:10px 14px; background:#FFF8F5;
    border-bottom:1px solid #FFE1D6; font-size:12px; }
  .filter-chips .fc-title { font-weight:700; color:var(--accent); }
  .filter-chips .fc-chip { display:inline-flex; align-items:center; gap:4px; background:#fff; border:1px solid #FFD2C2; border-radius:999px;
    padding:2px 4px 2px 10px; color:var(--ink); white-space:nowrap; }
  .filter-chips .fc-chip b { color:var(--accent); font-weight:700; }
  .filter-chips .fc-chip button { border:0; background:transparent; color:var(--ink-soft); cursor:pointer; font-size:11px; padding:0 4px; border-radius:999px; }
  .filter-chips .fc-chip button:hover { background:var(--accent-soft); color:var(--accent); }
  .filter-chips .fc-clear { margin-left:auto; border:1px solid #FFD2C2; background:#fff; color:var(--accent); border-radius:999px;
    padding:3px 12px; font-size:12px; font-weight:600; cursor:pointer; font-family:inherit; }
  .filter-chips .fc-clear:hover { background:var(--accent-soft); }
  /* フィルターのメニュー（Amazon機能の在庫比較と同じ形） */
  .fmenu { display:none; position:absolute; z-index:3000; width:280px; background:#fff; border:1px solid #DDD7F5; border-radius:12px;
    box-shadow:0 10px 30px rgba(42,36,64,0.18); padding:10px; font-size:12.5px; color:var(--ink); }
  .fmenu .sorts { display:flex; flex-direction:column; gap:2px; padding-bottom:8px; border-bottom:1px solid #f1eefc; margin-bottom:8px; }
  .fmenu .sorts button { text-align:left; border:0; background:transparent; padding:5px 8px; border-radius:6px; cursor:pointer; font-family:inherit; font-size:12.5px; color:var(--ink); }
  .fmenu .sorts button:hover { background:var(--violet-soft); }
  .fmenu .flabel { font-size:11px; color:var(--ink-soft); margin-bottom:4px; }
  .fmenu .range { display:flex; gap:6px; align-items:center; margin-bottom:8px; }
  .fmenu .range input { width:100%; border:1px solid #DDD7F5; border-radius:6px; padding:5px 7px; font-family:inherit; font-size:12px; }
  .fmenu .fblank { display:flex; align-items:center; gap:6px; font-size:12px; color:var(--ink-soft); margin-bottom:4px; cursor:pointer; }
  .fmenu .fsearch { width:100%; border:1px solid #DDD7F5; border-radius:6px; padding:6px 8px; font-family:inherit; font-size:12px; margin-bottom:6px; }
  .fmenu .vals { max-height:240px; overflow-y:auto; border:1px solid #f1eefc; border-radius:8px; padding:4px 0; }
  .fmenu .vals label { display:flex; align-items:center; gap:6px; padding:3px 8px; cursor:pointer; white-space:nowrap; }
  .fmenu .vals label span:first-of-type { overflow:hidden; text-overflow:ellipsis; }
  .fmenu .vals label:hover { background:#F7F5FF; }
  .fmenu .vals .cnt { margin-left:auto; color:var(--ink-soft); font-size:11px; padding-left:8px; }
  .fmenu .vals .all { font-weight:700; border-bottom:1px solid #f1eefc; margin-bottom:2px; }
  .fmenu .vals .more { color:var(--ink-soft); padding:4px 8px; font-size:11px; }
  .fmenu .fbtns { display:flex; justify-content:flex-end; gap:6px; margin-top:10px; }
  .fmenu .fbtns button { border:1px solid #DDD7F5; background:#fff; color:var(--ink); border-radius:999px; padding:4px 12px; cursor:pointer; font-family:inherit; font-size:12px; }
  .fmenu .fbtns .clear { margin-right:auto; color:var(--ink-soft); }
  .fmenu .fbtns .ok { background:var(--violet); border-color:var(--violet); color:#fff; font-weight:700; }
  .fmenu .fbtns .ok:hover { background:#6A4EF0; }
  .sku-table thead.stuck th { box-shadow: 0 3px 6px -2px rgba(42,36,64,0.18); }
  .sku-table th.sorted .arrow { opacity:1; color: var(--accent); }
  .sku-table td { padding:9px 8px; border-bottom:1px solid #f1eefc; vertical-align:middle; color:var(--ink); }
  .sku-table tbody tr { cursor:pointer; }
  .sku-table td.cell-text-select { cursor:text; }
  .sku-table tbody tr:hover { background:var(--accent-soft); }
  .sku-table tbody tr.selected { background:var(--violet-soft); }
  .sku-table img { max-height:56px; width:auto; display:block; margin:auto; border-radius:8px; }
  .sku-table td.num, .sku-table th.num { text-align:right; font-variant-numeric: tabular-nums; white-space:nowrap; }
  .sku-table th.num { white-space:normal; }   /* 数値の列も、見出しは2行まで折り返す */
  /* 数値の下段（前年売上と前年差） */
  .sku-table .prev-line { font-size:11px; font-weight:500; color:#8F8AA6; margin-top:2px; white-space:nowrap; }
  .sku-table .prev-diff.up { color:#1E9E5A; font-weight:700; }
  .sku-table .prev-diff.down { color:#E5484D; font-weight:700; }
  .sku-table .prev-diff.flat { color:#8F8AA6; }
  /* 強調列（売上個数合計・現在庫など）：太字・少し大きめ＋列全体にごく薄い色 */
  .sku-table td.emph-violet { font-weight:800; font-size:15px; color:#4B2FD6; background:rgba(123,95,255,0.07); }
  .sku-table th.emph-violet { background:#E2DAFF; color:#4B2FD6; }
  .sku-table td.emph-blue   { font-weight:800; font-size:15px; color:#1C6FD1; background:rgba(46,140,255,0.07); }
  .sku-table th.emph-blue   { background:#DCEBFF; color:#1C6FD1; }
  .sku-table tbody tr:hover td.emph-violet, .sku-table tbody tr:hover td.emph-blue,
  .sku-table tbody tr.selected td.emph-violet, .sku-table tbody tr.selected td.emph-blue { background:transparent; }
  /* 状態列の「📦 10/15 注文済」 */
  .ordered-badge { display:inline-block; margin-top:3px; font-size:11px; font-weight:700; white-space:nowrap;
    color:#B35A00; background:#FFF1DC; border:1px solid #FFD8A8; border-radius:10px; padding:1px 8px; }
  .sku-table td.name-cell { }
  .name-clamp {
    display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical;
    overflow:hidden; line-height:1.35em; max-height:2.7em;
  }
  .stock-danger { color:var(--coral); font-size:12px; font-weight:700; white-space:nowrap; }
  .stock-warn   { color:var(--sun); font-size:12px; font-weight:700; white-space:nowrap; }
  @keyframes badge-pop {
    0%   { transform: scale(0.6); opacity: 0; }
    70%  { transform: scale(1.08); opacity: 1; }
    100% { transform: scale(1); }
  }
  .order-col { display:inline-block; font-family:'M PLUS Rounded 1c', sans-serif; font-weight:800; background:var(--accent-soft); color:var(--accent);
    padding:3px 12px; border-radius:20px; border:2px solid #ffd9cc; min-width:40px; text-align:center; animation: badge-pop 0.35s ease; }
  .pager { display:flex; align-items:center; gap:10px; padding:12px 14px; font-size:13px; color:var(--ink-soft);
    border-top:1px solid #f1eefc; background:#fafaff; }
  .pager button { border:2px solid var(--violet-soft); background:#fff; color: var(--violet); border-radius:999px; padding:5px 14px;
    font-size:13px; font-weight:600; cursor:pointer; }
  .pager button:hover:not(:disabled) { background: var(--violet-soft); }
  .pager button:disabled { opacity:0.4; cursor:default; }
  .pager .info { margin-left:auto; color:var(--ink-soft); }

  .modal-backdrop { display:none; position:fixed; inset:0; background:rgba(42,36,64,0.55); z-index:999; }
  .modal-backdrop.open { display:block; }
  .modal-box-wrap { display:none; position:absolute; left:0; width:100%; z-index:1000; text-align:center; }
  .modal-box-wrap.open { display:block; }
  .modal-box { display:inline-block; text-align:left; background:#fff; border-radius:20px; width:min(940px, 95vw);
    overflow:visible; padding:18px 20px 20px 20px; box-shadow:0 16px 44px rgba(42,36,64,0.28); }
  .modal-box h4 { margin:0 0 10px 0; font-size:15px; font-family:'M PLUS Rounded 1c', sans-serif; color:var(--ink); }
  .modal-close { float:right; border:none; background:var(--violet-soft); color:var(--violet); border-radius:999px; padding:5px 14px;
    cursor:pointer; font-weight:600; font-size:13px; }
  .no-data { color:var(--ink-soft); font-size:13px; padding:20px 0; }
  /* グラフ画面：タイトル（商品名）の下の SKU・カラー・サイズ */
  .modal-meta { display:flex; flex-wrap:wrap; gap:6px; margin:-4px 0 12px 0; }
  .modal-meta span { font-size:12px; color:#2A2440; background:#F4F2FB; border:1px solid #E6E1F7; border-radius:999px; padding:2px 10px; white-space:nowrap; }
  .modal-meta span b { font-weight:500; color:#74708C; margin-right:6px; }
  .modal-meta .meta-sku { user-select:all; cursor:text; font-variant-numeric:tabular-nums; }

  .axis-label { font-size:10px; fill:var(--ink-soft); }
  .grid-line { stroke:#f1eefc; stroke-width:1; }
  .chart-dot { transition: r 0.12s ease, fill 0.12s ease; }
  .chart-wrap { position:relative; }
  .chart-tooltip {
    position:absolute; display:none; background:var(--ink); color:#fff; font-size:12px;
    padding:6px 10px; border-radius:8px; pointer-events:none; white-space:nowrap;
    transform:translate(-50%, -100%); margin-top:-10px; z-index:10; line-height:1.5;
  }
  .chart-tooltip:after {
    content:""; position:absolute; top:100%; left:50%; transform:translateX(-50%);
    border:5px solid transparent; border-top-color:var(--ink);
  }
  .chart-tooltip.below { transform:translate(-50%, 0); margin-top:10px; }
  .chart-tooltip.below:after { top:auto; bottom:100%; border-top-color:transparent; border-bottom-color:var(--ink); }
  .order-label { cursor:pointer; }
  .order-label:hover text { fill:#B34A00; text-decoration:underline; }
  .period-bar { display:flex; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:12px; }
  .period-btn { border:2px solid var(--violet-soft); background:#fff; color:var(--violet); border-radius:999px;
    padding:5px 16px; font-size:12px; font-weight:600; cursor:pointer; }
  .period-btn.active { background:var(--accent); border-color:var(--accent); color:#fff; font-weight:700; }
  .period-sep { color:#ccc; margin:0 2px; }
  .period-custom { display:flex; align-items:center; gap:6px; font-size:12px; color:var(--ink-soft); }
  .period-custom input[type="date"] { border:2px solid var(--violet-soft); border-radius:8px; padding:4px 6px; font-size:12px; }
  .period-apply { border:2px solid var(--accent); background:#fff; color:var(--accent); border-radius:999px;
    padding:4px 14px; font-size:12px; font-weight:600; cursor:pointer; }
  .period-apply:hover { background:var(--accent-soft); }
  @keyframes aurapulse { 0%,100% { transform:scale(0.85); opacity:0.95; } 50% { transform:scale(1.3); opacity:0.5; } }
  .chart-aura { transform-box:fill-box; transform-origin:center; animation:aurapulse 2.2s ease-in-out infinite; pointer-events:none; }
  @media (prefers-reduced-motion: reduce) { .chart-aura { animation:none; } }
  .chart-legend { font-size:11px; color:var(--ink-soft); margin-top:6px; }
  .period-summary { display:none; flex-wrap:wrap; gap:6px 10px; align-items:center; margin:-4px 0 12px 0; padding:8px 12px;
    background:var(--violet-soft); border-radius:12px; font-size:12px; line-height:1.6; color:var(--ink); }
  .period-summary .ps-title { font-weight:700; color:var(--violet); font-family:'M PLUS Rounded 1c', sans-serif; }
  .period-summary .ps-item { background:#fff; border-radius:999px; padding:2px 10px; white-space:nowrap; }
  .period-summary .ps-empty { color:var(--ink-soft); }
</style>

<div class="wrap">
  <div class="scroll-area __SCROLL_AREA_EXTRA_CLASS__">
    <table class="sku-table" id="tbl___KEY__">
      <thead><tr id="thead___KEY__"></tr></thead>
      <tbody id="tbody___KEY__"></tbody>
    </table>
  </div>
  <div class="pager">
    <button id="prev___KEY__">← 前へ</button>
    <button id="next___KEY__">次へ →</button>
    <span id="pageinfo___KEY__"></span>
    <span class="info" id="totalinfo___KEY__"></span>
  </div>
</div>

<div class="modal-backdrop" id="backdrop___KEY__"></div>
<div class="modal-box-wrap" id="modalwrap___KEY__">
  <div class="modal-box">
    <button class="modal-close" id="closebtn___KEY__">✕ 閉じる</button>
    <h4 id="modaltitle___KEY__"></h4>
    <div class="modal-meta" id="modalmeta___KEY__"></div>
    <div class="period-bar" id="periodbar___KEY__">
      <button class="period-btn" data-preset="1">1ヶ月</button>
      <button class="period-btn" data-preset="3">3ヶ月</button>
      <button class="period-btn" data-preset="6">6ヶ月</button>
      <button class="period-btn" data-preset="12">1年</button>
      <span class="period-sep">|</span>
      <span class="period-custom">
        <input type="date" id="periodstart___KEY__">
        <span>〜</span>
        <input type="date" id="periodend___KEY__">
        <button class="period-apply" id="periodapply___KEY__">適用</button>
      </span>
    </div>
    <div class="period-summary" id="periodsummary___KEY__"></div>
    <div id="chartarea___KEY__"></div>
  </div>
</div>

<script>
(function() {
  const KEY = "__KEY__";
  const DATA = __DATA_JSON__;
  const TREND = __TREND_JSON__;
  const EVENTS = __EVENTS_JSON__;
  const FILE_DATES = __FILE_DATES_JSON__;   // CSVを取得済みの日付（変動が無い日を前日の在庫で埋める対象）
  const COLUMNS = __COLUMNS_JSON__;
  const SKU_COL = __SKU_COL_JSON__;
  const PAGE_SIZE = __PAGE_SIZE__;

  let sortKey = __DEFAULT_SORT_KEY_JSON__;
  let sortDir = __DEFAULT_SORT_DIR_JSON__;

  // 検索などで表が作り直されても、並び替え（列・昇順/降順）を維持するため、ブラウザ（タブを閉じるまで）に保存する
  const SORT_STORAGE_KEY = "zv_sort_" + KEY;
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(SORT_STORAGE_KEY) || "null");
    if (saved && (saved.dir === "asc" || saved.dir === "desc") &&
        COLUMNS.some(function(c) { return c.key === saved.key; })) {
      sortKey = saved.key;
      sortDir = saved.dir;
    }
  } catch (e) { /* 保存領域が使えない環境では、毎回デフォルトの並び順に戻るだけ */ }
  function saveSort() {
    try { window.sessionStorage.setItem(SORT_STORAGE_KEY, JSON.stringify({ key: sortKey, dir: sortDir })); } catch (e) {}
  }
  let page = 1;
  let selectedSku = null;
  let sortedData = DATA.slice();

  const thead = document.getElementById("thead_" + KEY);
  const tbody = document.getElementById("tbody_" + KEY);
  const prevBtn = document.getElementById("prev_" + KEY);
  const nextBtn = document.getElementById("next_" + KEY);
  const pageinfo = document.getElementById("pageinfo_" + KEY);
  const totalinfo = document.getElementById("totalinfo_" + KEY);
  const backdrop = document.getElementById("backdrop_" + KEY);
  const modalWrap = document.getElementById("modalwrap_" + KEY);
  const closeBtn = document.getElementById("closebtn_" + KEY);
  const modalTitle = document.getElementById("modaltitle_" + KEY);
  const chartArea = document.getElementById("chartarea_" + KEY);
  const periodBar = document.getElementById("periodbar_" + KEY);
  const periodStartInput = document.getElementById("periodstart_" + KEY);
  const periodEndInput = document.getElementById("periodend_" + KEY);
  const periodApplyBtn = document.getElementById("periodapply_" + KEY);
  const periodSummary = document.getElementById("periodsummary_" + KEY);

  let currentPoints = [];

  function fmtNum(v) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v);
    if (isNaN(n)) return "—";
    return n.toLocaleString("ja-JP");
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function(c) {
      return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c];
    });
  }

  // 数値の下段：「前年 12（+7）」。前年がnull（在庫なし）なら「前年 -」
  function prevLineHtml(cur, prev) {
    if (prev === null || prev === undefined || prev === "") return '<div class="prev-line">前年 -</div>';
    const d = (Number(cur) || 0) - (Number(prev) || 0);
    const cls = d > 0 ? "up" : (d < 0 ? "down" : "flat");
    const dt = d > 0 ? "+" + fmtNum(d) : (d < 0 ? "−" + fmtNum(Math.abs(d)) : "±0");
    return '<div class="prev-line">前年 ' + fmtNum(prev) + '<span class="prev-diff ' + cls + '">（' + dt + '）</span></div>';
  }

  function cellHtml(col, val) {
    if (col.type === "image") {
      if (!val) return "";
      return '<img loading="lazy" src="' + escapeHtml(val) + '">';
    }
    if (col.type === "number") {
      return fmtNum(val);
    }
    if (col.type === "order") {
      return '<span class="order-col">' + fmtNum(val) + '</span>';
    }
    if (col.type === "status") {
      if (!val) return "";
      const parts = String(val).split("｜");
      const main = parts[0];
      const cls = main.indexOf("在庫切れ") >= 0 ? "stock-danger"
                : (main.indexOf("在庫少") >= 0 ? "stock-warn" : "");
      let html = main ? '<span class="' + cls + '">' + escapeHtml(main) + '</span>' : "";
      if (parts[1]) html += (html ? "<br>" : "") + '<span class="ordered-badge">' + escapeHtml(parts[1]) + '</span>';
      return html;
    }
    if (col.type === "alert") {
      if (!val) return "";
      const cls = String(val).indexOf("無くなりました") >= 0 ? "stock-danger"
                : (String(val).indexOf("以内") >= 0 ? "stock-warn" : "");
      return '<span class="' + cls + '">' + escapeHtml(val) + '</span>';
    }
    if (val === null || val === undefined) return "";
    if (col.key === "商品名") {
      return '<div class="name-clamp" title="' + escapeHtml(val) + '">' + escapeHtml(val) + '</div>';
    }
    return escapeHtml(val);
  }

  // ================== 列の幅（全件の中で一番長い値に合わせて決め、以後は固定） ==================
  // ページに表示中の100件だけで幅を決めると、並べ替え・ページ送り・フィルターのたびに幅が変わるため。
  const measureCtx = document.createElement("canvas").getContext("2d");
  const measureCache = {};
  function textW(text, font) {
    const k = font + "\u0001" + text;
    if (measureCache[k] === undefined) { measureCtx.font = font; measureCache[k] = measureCtx.measureText(String(text)).width; }
    return measureCache[k];
  }
  const F_BODY = "400 13px 'Noto Sans JP', sans-serif";
  const F_EMPH = "800 15px 'Noto Sans JP', sans-serif";
  const F_ORDER = "800 13px 'M PLUS Rounded 1c', sans-serif";
  const F_SMALL_B = "700 12px 'Noto Sans JP', sans-serif";
  const F_TINY = "500 11px 'Noto Sans JP', sans-serif";
  const F_TINY_B = "700 11px 'Noto Sans JP', sans-serif";
  const F_HEAD = "700 12px 'M PLUS Rounded 1c', sans-serif";

  // ================== 表示する列（ボタンで選べる。標準は全部表示） ==================
  const COLVIS_STORAGE_KEY = "zv_hidden_cols_" + KEY;
  let HIDDEN = [];
  try {
    const savedH = JSON.parse(window.sessionStorage.getItem(COLVIS_STORAGE_KEY) || "null");
    if (Array.isArray(savedH)) HIDDEN = savedH.filter(function(k) { return COLUMNS.some(function(c) { return c.key === k; }); });
  } catch (e) {}
  function visCols() { return COLUMNS.filter(function(c) { return HIDDEN.indexOf(c.key) < 0; }); }

  // ================== 列の幅：横スクロールを出さず、表を画面の幅ぴったりに収める ==================
  // 1) 全件の中で一番長い値に合わせた幅（理想の幅）を求める。並べ替え・ページ送り・フィルターでは変わらない
  // 2) 画面に収まらない時は、次の順に縮める
  //    ① 商品名（2行で表示。最低10文字ぶんは残す。2行を超える分は「…」）
  //    ② 長い見出しを2行にする
  //    ③ それでも収まらない時は、詰め表示（文字を一回り小さく）にして①②をやり直す
  //    ④ 文字の列（商品コード・商品名以外）を1行のまま縮める（はみ出す分は「…」、全文はカーソルを合わせると表示）
  //    ⑤ とても狭い画面の時だけ、画像・商品名以外の列を同じ割合で縮める（はみ出す文字は「…」。文字の列は2行にしない）
  // 列の幅が変わるのは、ブラウザの窓の大きさや表示する列を変えた時だけ
  // 列ごとの幅の材料（全件から一度だけ測る。通常の文字の大きさでの値）
  const CTL_W = 34;   // 見出しの並べ替え矢印＋フィルターボタン
  const colInfoCache = {};
  function headTextW(label) { return textW(label, F_HEAD) + label.length * 0.36; }
  function colInfo(col) {
    if (colInfoCache[col.key]) return colInfoCache[col.key];
    let info;
    if (col.type === "image") {
      info = { image: true };
    } else {
      const font = col.emph ? F_EMPH : (col.type === "order" ? F_ORDER : F_BODY);
      let maxW = 0;
      for (let i = 0; i < DATA.length; i++) {
        const row = DATA[i], v = row[col.key];
        let cw;
        if (col.type === "number") cw = textW(fmtNum(v), font);
        else if (col.type === "order") cw = textW(fmtNum(v), F_ORDER) + 32;
        else if (col.type === "status" || col.type === "alert") {
          const parts = String(v || "").split("｜");
          cw = Math.max(textW(parts[0] || "", F_SMALL_B), parts[1] ? textW(parts[1], F_TINY_B) + 20 : 0);
        } else cw = textW(v === null || v === undefined ? "" : v, F_BODY);
        if (col.sub) {
          const prev = row[col.sub];
          let t = "前年 -";
          if (prev !== null && prev !== undefined && prev !== "") {
            const d = (Number(v) || 0) - (Number(prev) || 0);
            t = "前年 " + fmtNum(prev) + "（" + (d > 0 ? "+" + fmtNum(d) : (d < 0 ? "−" + fmtNum(-d) : "±0")) + "）";
          }
          cw = Math.max(cw, textW(t, F_TINY_B));
        }
        if (cw > maxW) maxW = cw;
      }
      const isName = col.key === "商品名";
      // 見出しを2行にする時の分け方：「見出し／矢印・ボタン」か、「見出しの前半／後半＋矢印・ボタン」のうち狭い方
      const chars = Array.from(col.label);
      let two = Math.max(headTextW(col.label), CTL_W);
      // ブラウザが実際に改行できる位置だけで分ける（英数字の途中、「ー」や小さい文字・閉じかっこの前では改行されない）
      const alnum = /[A-Za-z0-9]/, noStart = /[ーッャュョァィゥェォっゃゅょぁぃぅぇぉ）」』、。・]/;
      for (let k = 1; k < chars.length; k++) {
        if (alnum.test(chars[k - 1]) && alnum.test(chars[k])) continue;
        if (noStart.test(chars[k])) continue;
        const a = chars.slice(0, k).join("").trim(), b = chars.slice(k).join("").trim();
        if (a && b) two = Math.min(two, Math.max(headTextW(a), headTextW(b) + CTL_W));
      }
      two += 4;   // 文字幅の測り誤差のゆとり
      info = {
        content: isName ? Math.min(maxW, 300) : maxW,          // 商品名は2行で表示するので上限300px
        head1: headTextW(col.label) + CTL_W,                    // 見出し1行
        head2: two,                                             // 見出し2行
        nameMin: isName ? textW("商品名商品名商品名商", F_BODY) : 0,   // 商品名は最低10文字ぶん
      };
    }
    colInfoCache[col.key] = info;
    return info;
  }

  const tableEl0 = document.getElementById("tbl_" + KEY);
  const wrapEl = document.querySelector(".wrap");
  const CHK = 32;
  // dense＝詰め表示（文字を一回り小さく、余白を狭く）。scaleは文字の大きさの比率
  function planWidths(cols, avail, dense) {
    const s = dense ? 0.88 : 1;
    const pad = dense ? 14 : 22;
    const IMG = 64;
    const infos = cols.map(colInfo);
    const w = infos.map(function(x) { return x.image ? IMG : Math.ceil(Math.max(x.head1 * s, x.content * s) + pad); });
    const sum = function() { return CHK + w.reduce(function(a, b) { return a + b; }, 0); };
    // ① 商品名を縮める（最低10文字ぶん。見出しは2行まで）
    cols.forEach(function(col, i) {
      if (col.key !== "商品名" || sum() <= avail) return;
      const floor = Math.ceil(Math.max(infos[i].nameMin * s, infos[i].head2 * s) + pad);
      w[i] = Math.max(Math.min(floor, w[i]), w[i] - (sum() - avail));
    });
    // ② 長い見出しを2行にする（縮められる分の多い列から、同じ割合で）
    if (sum() > avail) {
      const room = cols.map(function(col, i) {
        const x = infos[i];
        if (x.image || col.key === "商品名") return 0;
        return Math.max(0, w[i] - Math.ceil(Math.max(x.head2 * s, x.content * s) + pad));
      });
      const totalRoom = room.reduce(function(a, b) { return a + b; }, 0);
      if (totalRoom > 0) {
        const ratio = Math.min(1, (sum() - avail) / totalRoom);
        cols.forEach(function(col, i) { w[i] = Math.floor(w[i] - room[i] * ratio); });
      }
    }
    return { w: w, fits: sum() <= avail, sum: sum() };
  }
  function applyColWidths() {
    const cols = visCols();
    const avail = Math.floor(wrapEl.clientWidth || document.documentElement.clientWidth) - 2;
    lastAvail = wrapEl.clientWidth;
    let dense = false;
    let plan = planWidths(cols, avail, false);
    // ③ それでも収まらない時は、詰め表示（文字を一回り小さく）にして①②をやり直す
    if (!plan.fits) { dense = true; plan = planWidths(cols, avail, true); }
    const w = plan.w;
    const total = function() { return CHK + w.reduce(function(a, b) { return a + b; }, 0); };
    let squeezed = false;
    // ④ 文字の列（商品コード・商品名以外）を、見出しが2行で収まる幅まで縮める（1行のまま、はみ出す分は「…」）
    if (total() > avail) {
      const s = 0.88, pad = 14;
      const idx = [], room = [];
      cols.forEach(function(col, i) {
        if (col.type !== "text" || col.key === "商品名" || col.key === SKU_COL) return;
        const floor = Math.ceil(colInfo(col).head2 * s + pad);
        if (w[i] > floor) { idx.push(i); room.push(w[i] - floor); }
      });
      const totalRoom = room.reduce(function(a, b) { return a + b; }, 0);
      if (totalRoom > 0) {
        const ratio = Math.min(1, (total() - avail) / totalRoom);
        idx.forEach(function(i, k) { w[i] = Math.floor(w[i] - room[k] * ratio); });
      }
    }
    // ⑤ 最終手段（とても狭い画面）：画像・商品名・商品コード以外の列を同じ割合で縮める（見出しが3行以上になることがある）
    if (total() > avail) {
      squeezed = true;
      const flexIdx = [], fixedW = [];
      // 画像・商品名・商品コードは縮めない（商品コードは欠けると困るため）
      cols.forEach(function(col, i) { if (col.type === "image" || col.key === "商品名" || col.key === SKU_COL) fixedW.push(w[i]); else flexIdx.push(i); });
      const fixedTotal = CHK + fixedW.reduce(function(a, b) { return a + b; }, 0);
      const flexTotal = flexIdx.reduce(function(a, i) { return a + w[i]; }, 0);
      const ratio = Math.max(0.2, (avail - fixedTotal) / flexTotal);
      flexIdx.forEach(function(i) { w[i] = Math.max(24, Math.floor(w[i] * ratio)); });
    }

    let cg = tableEl0.querySelector("colgroup");
    if (!cg) { cg = document.createElement("colgroup"); tableEl0.insertBefore(cg, tableEl0.firstChild); }
    cg.innerHTML = '<col style="width:' + CHK + 'px">' + w.map(function(x) { return '<col style="width:' + x + 'px">'; }).join("");
    tableEl0.style.tableLayout = "fixed";
    tableEl0.style.width = "100%";
    tableEl0.style.minWidth = "0";
    tableEl0.classList.toggle("dense", dense);
    tableEl0.classList.toggle("squeezed", squeezed);
  }
  // ブラウザの窓の大きさが変わった時だけ、幅を決め直す
  let resizeTimer = null, lastAvail = null;
  window.addEventListener("resize", function() {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function() {
      const a = wrapEl.clientWidth;
      if (a !== lastAvail) { lastAvail = a; applyColWidths(); }
    }, 120);
  });

  // ---------- 表示する列のボタン（表の右上） ----------
  const toolbar = document.createElement("div");
  toolbar.className = "tbl-toolbar";
  toolbar.innerHTML = '<button class="colvis-btn" type="button">⚙️ 表示する列</button>';
  wrapEl.insertBefore(toolbar, wrapEl.firstChild);
  const colvisBtn = toolbar.querySelector(".colvis-btn");
  const colvisMenu = document.createElement("div");
  colvisMenu.className = "fmenu colvis-menu";
  document.body.appendChild(colvisMenu);
  function updateColvisBtn() {
    colvisBtn.textContent = HIDDEN.length ? "⚙️ 表示する列（" + HIDDEN.length + "列を非表示）" : "⚙️ 表示する列";
    colvisBtn.classList.toggle("on", HIDDEN.length > 0);
  }
  function closeColvis() { colvisMenu.style.display = "none"; }
  function openColvis() {
    let h = '<div class="flabel">表示する列を選んでください</div><div class="vals">';
    COLUMNS.forEach(function(col, i) {
      h += '<label><input type="checkbox" data-i="' + i + '"' + (HIDDEN.indexOf(col.key) < 0 ? " checked" : "") + '> <span>' + escapeHtml(col.label) + '</span></label>';
    });
    h += '</div><div class="fbtns"><button class="clear">すべて表示</button><button class="ok">閉じる</button></div>';
    colvisMenu.innerHTML = h;
    colvisMenu.querySelectorAll("input[data-i]").forEach(function(cb) {
      cb.addEventListener("change", function() {
        const k = COLUMNS[Number(cb.dataset.i)].key;
        HIDDEN = HIDDEN.filter(function(x) { return x !== k; });
        if (!cb.checked) HIDDEN.push(k);
        if (HIDDEN.length >= COLUMNS.length) { HIDDEN.pop(); cb.checked = true; }   // 1列は残す
        onColvisChanged();
      });
    });
    colvisMenu.querySelector(".clear").addEventListener("click", function() { HIDDEN = []; onColvisChanged(); openColvis(); });
    colvisMenu.querySelector(".ok").addEventListener("click", closeColvis);
    colvisMenu.style.display = "block";
    const r = colvisBtn.getBoundingClientRect();
    colvisMenu.style.left = Math.max(8, r.right + window.scrollX - colvisMenu.offsetWidth) + "px";
    colvisMenu.style.top = (r.bottom + window.scrollY + 4) + "px";
  }
  function onColvisChanged() {
    try { window.sessionStorage.setItem(COLVIS_STORAGE_KEY, JSON.stringify(HIDDEN)); } catch (e) {}
    updateColvisBtn();
    applyColWidths();
    renderHead();
    renderBody();
  }
  colvisBtn.addEventListener("click", function(e) {
    e.stopPropagation();
    if (colvisMenu.style.display === "block") closeColvis(); else openColvis();
  });
  document.addEventListener("mousedown", function(e) {
    if (colvisMenu.style.display === "block" && !colvisMenu.contains(e.target) && e.target !== colvisBtn) closeColvis();
  });
  updateColvisBtn();

  // ================== フィルター ==================
  // FILTERS = { 列名: {t:"range", min, max, blank} | {t:"vals", vals:[...]} }
  // 検索し直しやタブ切り替えで表が作り直されても残るよう、並べ替えと同じくブラウザに保存する
  const FILTER_STORAGE_KEY = "zv_filter_" + KEY;
  let FILTERS = {};
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(FILTER_STORAGE_KEY) || "null");
    if (saved && typeof saved === "object") {
      Object.keys(saved).forEach(function(k) { if (COLUMNS.some(function(c) { return c.key === k; })) FILTERS[k] = saved[k]; });
    }
  } catch (e) {}
  function saveFilters() {
    try { window.sessionStorage.setItem(FILTER_STORAGE_KEY, JSON.stringify(FILTERS)); } catch (e) {}
  }
  const isNumCol = function(col) { return col.type === "number" || col.type === "order"; };
  const isBlank = function(v) { return v === null || v === undefined || v === ""; };
  const BLANK_LABEL = "（空欄）";

  // 状態列は「在庫切れ／在庫少／注文済」の札で絞り込む（1つの行に複数付くことがある）
  function statusTags(v) {
    const s = String(v || "");
    const tags = [];
    if (s.indexOf("在庫切れ") >= 0) tags.push("在庫切れ");
    if (s.indexOf("在庫少") >= 0) tags.push("在庫少");
    if (s.indexOf("注文済") >= 0) tags.push("注文済");
    if (!tags.length) tags.push("（なし）");
    return tags;
  }
  function valuesOf(col, v) {
    if (col.type === "status") return statusTags(v);
    return [isBlank(v) ? BLANK_LABEL : String(v)];
  }
  function rowMatches(row) {
    for (let i = 0; i < COLUMNS.length; i++) {
      const col = COLUMNS[i], f = FILTERS[col.key];
      if (!f) continue;
      const v = row[col.key];
      if (f.t === "range") {
        if (isBlank(v)) { if (!f.blank) return false; continue; }
        const n = Number(v);
        if (f.min !== null && f.min !== undefined && n < f.min) return false;
        if (f.max !== null && f.max !== undefined && n > f.max) return false;
      } else if (f.t === "vals") {
        const set = f.vals;
        if (!valuesOf(col, v).some(function(x) { return set.indexOf(x) >= 0; })) return false;
      }
    }
    return true;
  }
  function filterText(col, f) {
    if (f.t === "range") {
      const a = (f.min !== null && f.min !== undefined) ? fmtNum(f.min) : "";
      const b = (f.max !== null && f.max !== undefined) ? fmtNum(f.max) : "";
      // 空欄（—）は含めるのが標準。外している時だけ札に書く
      return (a && b ? a + "〜" + b : (a ? a + "以上" : (b ? b + "以下" : "すべて"))) + (f.blank ? "" : "・空欄（—）除く");
    }
    const vs = f.vals;
    return vs.length <= 3 ? vs.join("、") : vs.slice(0, 3).join("、") + " ほか" + (vs.length - 3) + "件";
  }

  // 表の上：かけているフィルターの札
  const chipBar = document.createElement("div");
  chipBar.className = "filter-chips";
  toolbar.insertBefore(chipBar, toolbar.firstChild);
  function renderChips() {
    const keys = Object.keys(FILTERS);
    if (!keys.length) { chipBar.style.display = "none"; chipBar.innerHTML = ""; return; }
    chipBar.style.display = "flex";
    chipBar.innerHTML = '<span class="fc-title">🔽 絞り込み中</span>' + keys.map(function(k) {
      const col = COLUMNS.find(function(c) { return c.key === k; });
      return '<span class="fc-chip"><b>' + escapeHtml(col ? col.label : k) + '</b> ' + escapeHtml(filterText(col || {}, FILTERS[k])) +
        '<button data-k="' + escapeHtml(k) + '" title="このフィルターを解除">✕</button></span>';
    }).join("") + '<button class="fc-clear">すべて解除</button>';
    chipBar.querySelectorAll(".fc-chip button").forEach(function(b) {
      b.addEventListener("click", function() { delete FILTERS[b.dataset.k]; onFiltersChanged(); });
    });
    chipBar.querySelector(".fc-clear").addEventListener("click", function() { FILTERS = {}; onFiltersChanged(); });
  }
  function onFiltersChanged() {
    saveFilters();
    page = 1;
    applySort();
    renderHead();
    renderChips();
    renderBody();
    if (typeof scheduleSticky === "function") scheduleSticky();
  }

  // 見出しの「▼」で開くメニュー
  const fmenu = document.createElement("div");
  fmenu.className = "fmenu";
  document.body.appendChild(fmenu);
  let fmenuKey = null;
  function closeFilterMenu() { fmenu.style.display = "none"; fmenu.innerHTML = ""; fmenuKey = null; }

  function openFilterMenu(col, anchor) {
    if (fmenuKey === col.key) { closeFilterMenu(); return; }
    fmenuKey = col.key;
    const cur = FILTERS[col.key];
    let html = '<div class="sorts">' +
      '<button data-s="asc">' + (isNumCol(col) ? "↑ 小さい順に並べ替え" : "↑ 昇順に並べ替え") + '</button>' +
      '<button data-s="desc">' + (isNumCol(col) ? "↓ 大きい順に並べ替え" : "↓ 降順に並べ替え") + '</button></div>';
    let counts = null, allVals = null;
    if (isNumCol(col)) {
      const hasBlank = DATA.some(function(r) { return isBlank(r[col.key]); });
      html += '<div class="flabel">数値の範囲</div><div class="range">' +
        '<input type="number" class="fmin" placeholder="下限" value="' + (cur && cur.t === "range" && cur.min != null ? cur.min : "") + '">' +
        '<span>〜</span>' +
        '<input type="number" class="fmax" placeholder="上限" value="' + (cur && cur.t === "range" && cur.max != null ? cur.max : "") + '"></div>' +
        (hasBlank ? '<label class="fblank"><input type="checkbox" class="fblankchk"' + (!cur || cur.blank ? " checked" : "") + '> 空欄（—）の行も含める</label>' : "");
    } else {
      counts = {};
      DATA.forEach(function(r) { valuesOf(col, r[col.key]).forEach(function(x) { counts[x] = (counts[x] || 0) + 1; }); });
      allVals = Object.keys(counts).sort(function(a, b) {
        if (a === BLANK_LABEL) return 1; if (b === BLANK_LABEL) return -1;
        return a.localeCompare(b, "ja", { numeric: true });
      });
      html += '<input type="text" class="fsearch" placeholder="値を検索…">' + '<div class="vals"></div>';
    }
    html += '<div class="fbtns"><button class="clear">解除</button><button class="cancel">キャンセル</button><button class="ok">OK</button></div>';
    fmenu.innerHTML = html;

    // 値のチェックリスト（多い時は検索で絞る。表示は先頭300件まで）
    let checked = null;
    if (allVals) {
      checked = {};
      allVals.forEach(function(v) { checked[v] = !cur || cur.t !== "vals" || cur.vals.indexOf(v) >= 0; });
      const valsEl = fmenu.querySelector(".vals");
      const searchEl = fmenu.querySelector(".fsearch");
      const LIMIT = 300;
      function shownVals() {
        const q = searchEl.value.trim().toLowerCase();
        return q ? allVals.filter(function(v) { return v.toLowerCase().indexOf(q) >= 0; }) : allVals;
      }
      function drawVals() {
        const shown = shownVals();
        const allOn = shown.length > 0 && shown.every(function(v) { return checked[v]; });
        let h = '<label class="all"><input type="checkbox" class="vall"' + (allOn ? " checked" : "") + '> ' +
          (searchEl.value.trim() ? "（検索結果をすべて選択）" : "（すべて選択）") + '</label>';
        shown.slice(0, LIMIT).forEach(function(v, i) {
          h += '<label><input type="checkbox" data-i="' + i + '"' + (checked[v] ? " checked" : "") + '> <span>' + escapeHtml(v) + '</span><span class="cnt">' + counts[v] + '</span></label>';
        });
        if (shown.length > LIMIT) h += '<div class="more">ほか ' + (shown.length - LIMIT).toLocaleString("ja-JP") + ' 件（検索で絞り込んでください）</div>';
        if (!shown.length) h += '<div class="more">該当する値がありません</div>';
        valsEl.innerHTML = h;
        valsEl.querySelector(".vall").addEventListener("change", function(e) {
          const on = e.target.checked;
          if (searchEl.value.trim()) {
            // 検索中は、検索結果だけを選択（それ以外は外す）＝Excelと同じ動き
            allVals.forEach(function(v) { checked[v] = false; });
          }
          shownVals().forEach(function(v) { checked[v] = on; });
          drawVals();
        });
        valsEl.querySelectorAll("input[data-i]").forEach(function(cb) {
          cb.addEventListener("change", function() { checked[shown[Number(cb.dataset.i)]] = cb.checked; drawVals(); });
        });
      }
      searchEl.addEventListener("input", drawVals);
      drawVals();
      setTimeout(function() { searchEl.focus(); }, 0);
    }

    fmenu.querySelectorAll(".sorts button").forEach(function(b) {
      b.addEventListener("click", function() {
        sortKey = col.key; sortDir = b.dataset.s; saveSort();
        closeFilterMenu(); page = 1; applySort(); renderHead(); renderBody();
      });
    });
    fmenu.querySelector(".clear").addEventListener("click", function() { delete FILTERS[col.key]; closeFilterMenu(); onFiltersChanged(); });
    fmenu.querySelector(".cancel").addEventListener("click", closeFilterMenu);
    function applyMenu() {
      if (isNumCol(col)) {
        const a = fmenu.querySelector(".fmin").value, b = fmenu.querySelector(".fmax").value;
        const blankEl = fmenu.querySelector(".fblankchk");
        const blank = blankEl ? blankEl.checked : true;
        const min = a === "" ? null : Number(a), max = b === "" ? null : Number(b);
        if (min === null && max === null && blank) delete FILTERS[col.key];
        else FILTERS[col.key] = { t: "range", min: min, max: max, blank: blank };
      } else {
        const sel = allVals.filter(function(v) { return checked[v]; });
        if (sel.length === allVals.length) delete FILTERS[col.key];
        else FILTERS[col.key] = { t: "vals", vals: sel };
      }
      closeFilterMenu();
      onFiltersChanged();
    }
    fmenu.querySelector(".ok").addEventListener("click", applyMenu);
    fmenu.querySelectorAll(".range input").forEach(function(inp) {
      inp.addEventListener("keydown", function(e) { if (e.key === "Enter") applyMenu(); });
    });

    // 見出しのボタンの下に出す（画面の右端からはみ出さないように）
    fmenu.style.display = "block";
    const r = anchor.getBoundingClientRect();
    const mw = fmenu.offsetWidth;
    let left = r.right + window.scrollX - mw;
    if (left < 8) left = Math.min(r.left + window.scrollX, document.documentElement.clientWidth - mw - 8);
    fmenu.style.left = Math.max(8, left) + "px";
    fmenu.style.top = (r.bottom + window.scrollY + 4) + "px";
  }
  document.addEventListener("mousedown", function(e) {
    if (fmenuKey && !fmenu.contains(e.target) && !(e.target.closest && e.target.closest(".fbtn"))) closeFilterMenu();
  });
  document.addEventListener("keydown", function(e) { if (e.key === "Escape" && fmenuKey) closeFilterMenu(); });

  function renderHead() {
    thead.innerHTML = "";
    const chkTh = document.createElement("th");
    thead.appendChild(chkTh);
    visCols().forEach(function(col) {
      const th = document.createElement("th");
      if (isNumCol(col)) th.classList.add("num");
      if (col.emph) th.classList.add("emph-" + col.emph);
      const label = document.createElement("span");
      label.textContent = col.label;
      th.appendChild(label);
      const arrow = document.createElement("span");
      arrow.className = "arrow";
      if (col.key === sortKey) {
        th.classList.add("sorted");
        arrow.textContent = sortDir === "asc" ? "▲" : "▼";
      } else {
        arrow.textContent = "⇅";
      }
      // 矢印とフィルターボタンは離れないよう1つにまとめる（見出しが2行になっても一緒に動く）
      const ctl = document.createElement("span");
      ctl.className = "th-ctl";
      th.appendChild(ctl);
      ctl.appendChild(arrow);
      if (col.type !== "image") {
        const fb = document.createElement("button");
        fb.className = "fbtn" + (FILTERS[col.key] ? " on" : "");
        fb.title = "絞り込み・並べ替え";
        fb.textContent = FILTERS[col.key] ? "▼●" : "▼";
        fb.addEventListener("click", function(e) { e.stopPropagation(); openFilterMenu(col, fb); });
        ctl.appendChild(fb);
      }
      th.addEventListener("click", function() {
        if (sortKey === col.key) {
          sortDir = sortDir === "asc" ? "desc" : "asc";
        } else {
          sortKey = col.key;
          sortDir = isNumCol(col) ? "desc" : "asc";
        }
        saveSort();
        page = 1;
        applySort();
        renderHead();
        renderBody();
      });
      thead.appendChild(th);
    });
  }

  function applySort() {
    sortedData = DATA.filter(rowMatches).sort(function(a, b) {
      let av = a[sortKey], bv = b[sortKey];
      if (av === null || av === undefined) av = "";
      if (bv === null || bv === undefined) bv = "";
      let cmp;
      if (typeof av === "number" || typeof bv === "number") {
        cmp = (Number(av) || 0) - (Number(bv) || 0);
      } else {
        cmp = String(av).localeCompare(String(bv), "ja");
      }
      return sortDir === "asc" ? cmp : -cmp;
    });
  }

  function totalPages() {
    return Math.max(1, Math.ceil(sortedData.length / PAGE_SIZE));
  }

  function renderBody() {
    const tp = totalPages();
    if (page > tp) page = tp;
    const startIdx = (page - 1) * PAGE_SIZE;
    const pageRows = sortedData.slice(startIdx, startIdx + PAGE_SIZE);

    tbody.innerHTML = "";
    pageRows.forEach(function(row) {
      const tr = document.createElement("tr");
      const sku = String(row[SKU_COL] || "").trim();
      const isChecked = sku === selectedSku;
      if (isChecked) tr.classList.add("selected");
      const chkTd = document.createElement("td");
      chkTd.style.textAlign = "center";
      chkTd.innerHTML = '<input type="checkbox" class="row-chk" ' + (isChecked ? "checked" : "") + ' tabindex="-1" style="pointer-events:none;">';
      tr.appendChild(chkTd);
      visCols().forEach(function(col) {
        const td = document.createElement("td");
        if (col.type === "number" || col.type === "order") td.classList.add("num");
        if (col.emph) td.classList.add("emph-" + col.emph);
        if (col.key === "商品名") td.classList.add("name-cell");
        if (col.type === "text") {
          td.classList.add("cell-text-select");
          if (col.key !== "商品名") {
            td.classList.add("one-line");   // 文字の列は2行にしない（収まらない時は「…」、全文はカーソルを合わせると表示）
            const tv = row[col.key];
            if (tv !== null && tv !== undefined) td.title = String(tv);
          }
        }
        td.innerHTML = cellHtml(col, row[col.key]) + (col.sub ? prevLineHtml(row[col.key], row[col.sub]) : "");
        tr.appendChild(td);
      });
      tr.addEventListener("click", function(e) {
        // 商品コード・商品名などテキスト列の上でのクリックは、
        // ダブルクリックによるテキスト選択・コピー操作の邪魔になるためグラフ表示を開かない
        if (e.target.closest(".cell-text-select")) return;
        openModal(sku, tr);
      });
      tbody.appendChild(tr);
    });

    pageinfo.textContent = "ページ " + page + " / " + tp;
    totalinfo.textContent = "全 " + sortedData.length.toLocaleString("ja-JP") + " 件" +
      (Object.keys(FILTERS).length ? "（絞り込み前 " + DATA.length.toLocaleString("ja-JP") + " 件）" : "");
    if (!sortedData.length) {
      tbody.innerHTML = '<tr><td colspan="' + (visCols().length + 1) + '" class="no-rows">条件に合う商品がありません（上の「すべて解除」でフィルターを外せます）</td></tr>';
    }
    prevBtn.disabled = page <= 1;
    nextBtn.disabled = page >= tp;
  }

  // その他の増減を「+55 / −3」の形にする（0の側は出さない）。どちらも0なら空文字
  function otherPosNegText(pos, neg) {
    const parts = [];
    if (pos) parts.push("+" + fmtNum(pos));
    if (neg) parts.push("−" + fmtNum(Math.abs(neg)));
    return parts.join(" / ");
  }

  function signed(n) { return (n > 0 ? "+" : "") + fmtNum(n); }
  // 手動の在庫変更（WEB画面・受注修正など）の表示名
  const MANUAL_ICON = { "WEB画面": "✋", "受注修正": "🔁" };
  function manualLabel(reason) { return (MANUAL_ICON[reason] || "🔧") + " " + escapeHtml(reason); }

  // 指定期間の内訳を集計する（startStr〜endStr、両端含む）
  function summarizeEvents(sku, startStr, endStr) {
    const days = EVENTS[sku] || {};
    let sales = 0, hasSales = false, otherPos = 0, otherNeg = 0;
    const users = {};
    const manual = {};   // 手動の変更：更新理由・ユーザーごと
    Object.keys(days).forEach(function(d) {
      if (d < startStr || d > endStr) return;
      const e = days[d];
      if (e.s !== undefined) { sales += e.s; hasSales = true; }
      if (e.op !== undefined) otherPos += e.op;
      if (e.on !== undefined) otherNeg += e.on;
      (e.m || []).forEach(function(m) {
        const k = m[0] + "\u0001" + m[1];
        if (!manual[k]) manual[k] = { reason: m[0], user: m[1], n: 0, delta: 0 };
        manual[k].n += m[2];
        manual[k].delta += m[3];
      });
      (e.c || []).forEach(function(c) {
        if (!users[c[0]]) users[c[0]] = { n: 0, delta: 0 };
        users[c[0]].n += c[1];
        users[c[0]].delta += c[2];
      });
    });
    return { sales: sales, hasSales: hasSales, otherPos: otherPos, otherNeg: otherNeg, users: users, manual: manual };
  }

  function renderPeriodSummary(startStr, endStr) {
    const r = summarizeEvents(selectedSku, startStr, endStr);
    const items = [];
    if (r.hasSales) items.push('<span class="ps-item">🛒 売上: <b>' + fmtNum(r.sales) + '個</b></span>');
    Object.keys(r.users).forEach(function(u) {
      items.push('<span class="ps-item">📥 在庫CSV取込 ' + escapeHtml(u) + '×' + r.users[u].n + '回（' + signed(r.users[u].delta) + '）</span>');
    });
    const manualKeys = Object.keys(r.manual || {});
    manualKeys.forEach(function(k) {
      const m = r.manual[k];
      items.push('<span class="ps-item">' + manualLabel(m.reason) + ' ' + escapeHtml(m.user) + '×' + m.n + '回（' + signed(m.delta) + '）</span>');
    });
    // 名前付きの内訳が無い古いデータだけ、従来どおり合計で出す
    const otherText = manualKeys.length ? "" : otherPosNegText(r.otherPos, r.otherNeg);
    if (otherText) items.push('<span class="ps-item">🔧 その他の増減: <b>' + otherText + '</b></span>');
    periodSummary.innerHTML = '<span class="ps-title">📊 期間合計（' + escapeHtml(startStr) + ' 〜 ' + escapeHtml(endStr) + '）</span>' +
      (items.length ? items.join("") : '<span class="ps-empty">この期間の内訳データはありません</span>');
    periodSummary.style.display = "flex";
  }

  // チップ用：その日の内訳（HTML）
  function dayEventLines(sku, dateStr) {
    const e = (EVENTS[sku] || {})[dateStr];
    if (!e) return "";
    const lines = [];
    if (e.s !== undefined) lines.push("🛒 売上: " + fmtNum(e.s) + "個");
    (e.c || []).forEach(function(c) {
      lines.push("📥 在庫CSV取込: " + escapeHtml(c[0]) + (c[1] > 1 ? "×" + c[1] + "回" : "") + "（" + signed(c[2]) + "）");
    });
    if (e.m && e.m.length) {
      const byReason = {};
      e.m.forEach(function(m) { (byReason[m[0]] = byReason[m[0]] || []).push(m); });
      Object.keys(byReason).forEach(function(reason) {
        lines.push(manualLabel(reason) + "：" + byReason[reason].map(function(m) {
          return escapeHtml(m[1]) + " " + signed(m[3]) + (m[2] > 1 ? "（" + m[2] + "回）" : "");
        }).join("／"));
      });
    } else {
      const ot = otherPosNegText(e.op || 0, e.on || 0);
      if (ot) lines.push("🔧 その他: " + ot);
    }
    if (!lines.length) return "";
    return '<div style="margin-top:4px;padding-top:4px;border-top:1px solid rgba(255,255,255,0.3);">' +
      '<span style="opacity:0.7;">この日の内訳</span><br>' + lines.join("<br>") + "</div>";
  }

  // 「📦注文」ラベル用：その日の注文内容（HTML）
  function orderTipHtml(sku, dateStr) {
    const od = ((EVENTS[sku] || {})[dateStr] || {}).od || [];
    if (!od.length) return "";
    const byDate = {};
    od.forEach(function(o) { (byDate[o[0]] = byDate[o[0]] || []).push(o); });
    return Object.keys(byDate).map(function(d) {
      return '<b>📦 ' + escapeHtml(d) + ' 注文</b><br>' + byDate[d].map(function(o) {
        return escapeHtml(o[1] || "属性未記入") + (o[2] !== null && o[2] !== "" ? "：" + escapeHtml(o[2]) + "個" : "") +
          (o[3] ? '<span style="opacity:0.75;">（' + escapeHtml(o[3]) + '）</span>' : "");
      }).join("<br>");
    }).join('<div style="height:4px;"></div>');
  }

  function buildChartSvg(points) {
    const anyOrder = points.some(function(p) { return (((EVENTS[selectedSku] || {})[p.date] || {}).od || []).length > 0; });
    const ORDER_ROW = anyOrder ? 28 : 0;   // 札の段の高さ（グラフ本体と日付の目盛りの間）
    // グラフ画面にスクロールが出ないよう、本体の高さは控えめにする
    const W = 860, H = 350 + ORDER_ROW, padL = 56, padR = 24, padT = 18, padB = 40 + ORDER_ROW;
    const plotBottom = H - padB;
    const innerW = W - padL - padR, innerH = H - padT - padB;
    const values = points.map(function(p) { return p.value; });
    let vMin = Math.min.apply(null, values), vMax = Math.max.apply(null, values);
    if (vMin === vMax) { vMin -= 1; vMax += 1; }
    const pad = (vMax - vMin) * 0.1;
    vMin -= pad; vMax += pad;

    function xAt(i) {
      if (points.length <= 1) return padL + innerW / 2;
      return padL + (innerW * i) / (points.length - 1);
    }
    function yAt(v) {
      return padT + innerH - ((v - vMin) / (vMax - vMin)) * innerH;
    }

    let gridSvg = "";
    const gridN = 4;
    for (let g = 0; g <= gridN; g++) {
      const yy = padT + (innerH * g) / gridN;
      const val = vMax - ((vMax - vMin) * g) / gridN;
      gridSvg += '<line class="grid-line" x1="' + padL + '" y1="' + yy + '" x2="' + (W - padR) + '" y2="' + yy + '"></line>';
      gridSvg += '<text class="axis-label" x="' + (padL - 8) + '" y="' + (yy + 4) + '" text-anchor="end">' + Math.round(val) + '</text>';
    }

    let pathD = "";
    let pointsSvg = "";        // 変動があった点（手前に描く・反応エリア大）
    let filledSvg = "";        // 変動が無かった日の点（奥に描く・反応エリア小）
    let auraSvg = "";
    let hasAura = false, hasManualAura = false, hasFilled = false, hasOrder = false, orderSvg = "", orderLabelSvg = "";
    let prevVal = null;
    points.forEach(function(p, i) {
      const x = xAt(i), y = yAt(p.value);
      pathD += (i === 0 ? "M" : "L") + x + "," + y + " ";
      let diffText;
      if (prevVal !== null) {
        const d = p.value - prevVal;
        diffText = d > 0 ? ("+" + d) : String(d);
      } else {
        diffText = "—";
      }
      prevVal = p.value;
      const ev = (EVENTS[selectedSku] || {})[p.date];
      if (ev && ev.od && ev.od.length) {
        // 注文日：オレンジの縦の点線と、上端に「注文」ラベル
        hasOrder = true;
        orderSvg += '<line x1="' + x + '" y1="' + padT + '" x2="' + x + '" y2="' + (plotBottom + 4) + '" stroke="#FF8A3D" stroke-width="1.5" stroke-dasharray="4 3" opacity="0.85" pointer-events="none"></line>';
        // 「📦注文」の文字にカーソルを合わせると、その日の注文内容（属性・注文数）を表示する
        orderLabelSvg += '<g class="order-label" data-date="' + escapeHtml(p.date) + '">' +
          '<rect x="' + (x - 26) + '" y="' + (plotBottom + 4) + '" width="52" height="20" rx="6" fill="#FFF1DC" stroke="#FFD8A8"></rect>' +
          '<text x="' + x + '" y="' + (plotBottom + 18) + '" text-anchor="middle" font-size="11" font-weight="700" fill="#E26A12" pointer-events="none">📦注文</text></g>';
      }
      const hasCsvEv = !!(ev && ev.c && ev.c.length);
      const hasManualEv = !!(ev && ((ev.m && ev.m.length) || ev.op || ev.on));
      if (hasCsvEv) {
        hasAura = true;
        auraSvg += '<circle class="chart-aura" cx="' + x + '" cy="' + y + '" r="17" fill="url(#aura_' + KEY + ')"></circle>' +
          '<circle class="chart-aura-ring" cx="' + x + '" cy="' + y + '" r="8.5" fill="none" stroke="#2EC5FF" stroke-width="1.5" opacity="0.9" pointer-events="none"></circle>';
      }
      if (hasManualEv) {
        hasManualAura = true;
        auraSvg += (hasCsvEv ? '' : '<circle class="chart-aura" cx="' + x + '" cy="' + y + '" r="17" fill="url(#aura2_' + KEY + ')"></circle>') +
          '<circle class="chart-aura-ring" cx="' + x + '" cy="' + y + '" r="' + (hasCsvEv ? 12.5 : 8.5) + '" fill="none" stroke="#FF9F1C" stroke-width="1.8" opacity="0.95" pointer-events="none"></circle>';
      }
      const real = p.real !== false;
      if (!real) hasFilled = true;
      const baseR = real ? 4.5 : 3;
      const hitR = real ? 12 : 4;   // 変動の無い日の点は反応エリアを小さくして、変動のある点にカーソルが合いやすくする
      const pointSvg = '<circle class="chart-dot" cx="' + x + '" cy="' + y + '" r="' + baseR + '" fill="#7B5FFF"' + (real ? "" : ' opacity="0.55"') + ' data-r="' + baseR + '"></circle>' +
        '<circle class="chart-hit" cx="' + x + '" cy="' + y + '" r="' + hitR + '" fill="transparent" style="cursor:pointer" ' +
        'data-date="' + escapeHtml(p.date) + '" data-value="' + p.value + '" data-diff="' + escapeHtml(diffText) + '" data-real="' + (real ? "1" : "0") + '"></circle>';
      if (real) pointsSvg += pointSvg; else filledSvg += pointSvg;
    });

    // 各月の最初の点（＝その月の1日。CSVが無い日はその月で一番早い日）を探す
    const monthStarts = [];
    let prevYm = null;
    points.forEach(function(p, i) {
      const ym = p.date.slice(0, 7);
      if (ym !== prevYm) {
        if (i > 0 || p.date.slice(8, 10) === "01") monthStarts.push(i);   // 期間の初日が月の途中なら、その月は除く
        prevYm = ym;
      }
    });
    const labelY = plotBottom + ORDER_ROW + 20;
    const labelStep = Math.max(1, Math.ceil(monthStarts.length / 12));   // 13ヶ月以上の時はラベルを間引く
    let monthLinesSvg = "", xLabelsSvg = "";
    const labeledXs = [];
    monthStarts.forEach(function(i, k) {
      const x = xAt(i);
      monthLinesSvg += '<line x1="' + x + '" y1="' + padT + '" x2="' + x + '" y2="' + plotBottom + '" stroke="#B9B3D6" stroke-width="1" stroke-dasharray="3 4" pointer-events="none"></line>';
      if (k % labelStep !== 0) return;
      const y = Number(points[i].date.slice(0, 4)), m = Number(points[i].date.slice(5, 7));
      const text = (m === 1 || labeledXs.length === 0) ? (y + "/" + m + "/1") : (m + "/1");
      xLabelsSvg += '<text class="axis-label" x="' + x + '" y="' + labelY + '" text-anchor="middle">' + text + '</text>';
      labeledXs.push(x);
    });
    // 月の1日が1つも無い（期間が短い）時は、期間の最初と最後の日付を出す
    if (labeledXs.length === 0 && points.length) {
      [0, points.length - 1].forEach(function(i, k) {
        if (k === 1 && i === 0) return;
        const d = points[i].date;
        xLabelsSvg += '<text class="axis-label" x="' + xAt(i) + '" y="' + labelY + '" text-anchor="' + (k === 0 ? "start" : "end") + '">' +
          Number(d.slice(5, 7)) + "/" + Number(d.slice(8, 10)) + '</text>';
      });
    }

    return '<div class="chart-wrap">' +
      '<svg viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto;display:block;">' +
      gridSvg +
      '<defs><radialGradient id="aura_' + KEY + '">' +
        '<stop offset="0" stop-color="#2EC5FF" stop-opacity="0.75"></stop>' +
        '<stop offset="0.55" stop-color="#2EC5FF" stop-opacity="0.28"></stop>' +
        '<stop offset="1" stop-color="#2EC5FF" stop-opacity="0"></stop></radialGradient>' +
      '<radialGradient id="aura2_' + KEY + '">' +
        '<stop offset="0" stop-color="#FF9F1C" stop-opacity="0.75"></stop>' +
        '<stop offset="0.55" stop-color="#FF9F1C" stop-opacity="0.28"></stop>' +
        '<stop offset="1" stop-color="#FF9F1C" stop-opacity="0"></stop></radialGradient></defs>' +
      '<path d="' + pathD + '" fill="none" stroke="#7B5FFF" stroke-width="2"></path>' +
      monthLinesSvg + orderSvg + auraSvg + filledSvg + pointsSvg + xLabelsSvg + orderLabelSvg +
      '</svg>' +
      '<div class="chart-tooltip"></div>' +
      '</div>' +
      '<div class="chart-legend">' +
        (hasOrder ? '<span style="color:#E26A12;">┆ オレンジの点線＝発注履歴の注文日（下の「📦注文」にカーソルを合わせると属性・注文数を表示）</span>' + (hasAura || hasManualAura || hasFilled ? '　／　' : '') : '') +
        [
          hasAura ? '<span style="color:#1C9BD1;">◎ 青いオーラ＝その日に在庫CSV取込があった点</span>' : '',
          hasManualAura ? '<span style="color:#E8890C;">◎ オレンジのオーラ＝その日にWEB画面などで手動の在庫変更があった点</span>' : '',
          hasFilled ? '薄い小さな点＝在庫の変動がなかった日' : '',
        ].filter(Boolean).join('　／　') +
      '</div>';
  }

  function wireChartHover() {
    const hits = chartArea.querySelectorAll(".chart-hit");
    const wrap = chartArea.querySelector(".chart-wrap");
    const tooltip = chartArea.querySelector(".chart-tooltip");
    chartArea.querySelectorAll(".order-label").forEach(function(lab) {
      lab.addEventListener("mouseenter", function() {
        if (!tooltip || !wrap) return;
        tooltip.innerHTML = orderTipHtml(selectedSku, lab.dataset.date);
        tooltip.classList.remove("below");
        tooltip.style.display = "block";
        const r = lab.getBoundingClientRect();
        const wrapRect = wrap.getBoundingClientRect();
        const half = tooltip.offsetWidth / 2;
        let left = r.left - wrapRect.left + r.width / 2;
        left = Math.max(half + 4, Math.min(wrapRect.width - half - 4, left));
        tooltip.style.left = left + "px";
        tooltip.style.top = (r.top - wrapRect.top) + "px";
      });
      lab.addEventListener("mouseleave", function() {
        if (!tooltip) return;
        tooltip.style.display = "none";
        tooltip.classList.remove("below");
      });
    });
    hits.forEach(function(hit) {
      const dot = hit.previousElementSibling;
      hit.addEventListener("mouseenter", function() {
        dot.setAttribute("r", "6.5");
        dot.setAttribute("fill", "#FF6B4A");
        if (tooltip && wrap) {
          tooltip.classList.remove("below");
          tooltip.innerHTML = hit.dataset.date + "<br>在庫: " + hit.dataset.value + "（前回比 " + hit.dataset.diff + "）" +
            (hit.dataset.real === "0" ? '<div style="opacity:0.7;margin-top:2px;">この日は在庫の変動なし</div>' : "") +
            dayEventLines(selectedSku, hit.dataset.date);
          tooltip.style.display = "block";
          const hitRect = hit.getBoundingClientRect();
          const wrapRect = wrap.getBoundingClientRect();
          const half = tooltip.offsetWidth / 2;
          let left = hitRect.left - wrapRect.left + hitRect.width / 2;
          left = Math.max(half + 4, Math.min(wrapRect.width - half - 4, left));
          tooltip.style.left = left + "px";
          tooltip.style.top = (hitRect.top - wrapRect.top) + "px";
        }
      });
      hit.addEventListener("mouseleave", function() {
        dot.setAttribute("r", dot.dataset.r || "4.5");
        dot.setAttribute("fill", "#7B5FFF");
        if (tooltip) tooltip.style.display = "none";
      });
    });
  }

  // 変動があった日の点に、取得済みで変動が無かった日を前日の在庫数で埋めた系列を作る
  function buildSeries(rawPoints) {
    if (!rawPoints || rawPoints.length === 0) return [];
    const byDate = {};
    rawPoints.forEach(function(p) { byDate[p.date] = p.value; });
    const first = rawPoints[0].date;
    const dateSet = {};
    rawPoints.forEach(function(p) { dateSet[p.date] = true; });
    FILE_DATES.forEach(function(d) { if (d >= first) dateSet[d] = true; });
    const dates = Object.keys(dateSet).sort();
    const out = [];
    let last = null;
    dates.forEach(function(d) {
      if (byDate[d] !== undefined) {
        last = byDate[d];
        out.push({ date: d, value: last, real: true });
      } else if (last !== null) {
        out.push({ date: d, value: last, real: false });
      }
    });
    return out;
  }

  function subtractMonths(dateStr, months) {
    const d = new Date(dateStr + "T00:00:00");
    d.setMonth(d.getMonth() - months);
    return d.toISOString().slice(0, 10);
  }

  function drawChartForRange(startStr, endStr) {
    const filtered = currentPoints.filter(function(p) { return p.date >= startStr && p.date <= endStr; });
    renderPeriodSummary(startStr, endStr);
    if (filtered.length === 0) {
      chartArea.innerHTML = '<div class="no-data">この期間の在庫推移データがありません。</div>';
    } else {
      chartArea.innerHTML = buildChartSvg(filtered);
      wireChartHover();
    }
  }

  function setActivePresetButton(months) {
    periodBar.querySelectorAll(".period-btn").forEach(function(b) {
      b.classList.toggle("active", months !== null && String(months) === b.dataset.preset);
    });
  }

  function applyPreset(months) {
    if (currentPoints.length === 0) return;
    const maxDateStr = currentPoints[currentPoints.length - 1].date;
    const minDateStr = currentPoints[0].date;
    let startStr = subtractMonths(maxDateStr, months);
    if (startStr < minDateStr) startStr = minDateStr;
    periodStartInput.value = startStr;
    periodEndInput.value = maxDateStr;
    setActivePresetButton(months);
    drawChartForRange(startStr, maxDateStr);
  }

  periodBar.querySelectorAll(".period-btn").forEach(function(btn) {
    btn.addEventListener("click", function() {
      applyPreset(Number(btn.dataset.preset));
    });
  });

  periodApplyBtn.addEventListener("click", function() {
    const s = periodStartInput.value, e = periodEndInput.value;
    if (!s || !e || s > e) return;
    setActivePresetButton(null);
    drawChartForRange(s, e);
  });

  function positionModalNear(rowEl) {
    const wrap = modalWrap;
    // 枠の中のスクロールが無い表（ページ全体の1本スクロール）では、
    // 親ページで今見えている範囲（固定タブの下〜画面下端）の中央にグラフを出す
    if (AUTO_H) {
      const frame = findSelfIframe();
      if (frame) {
        const fr = frame.getBoundingClientRect();
        const bar = parentTopBar();
        const viewH = window.parent.innerHeight;
        const visTop = Math.max(0, bar - fr.top);               // この表の中での、見えている範囲の上端
        const visH = Math.max(0, viewH - Math.max(bar, fr.top)); // 見えている範囲の高さ
        const boxH = wrap.firstElementChild ? wrap.firstElementChild.offsetHeight : 0;
        let top = visTop + Math.max(10, (visH - boxH) / 2);
        const maxTop = document.documentElement.scrollHeight - boxH - 10;
        if (maxTop > 0) top = Math.min(top, maxTop);
        wrap.style.top = Math.max(0, top) + "px";
        return;
      }
    }
    if (!rowEl) {
      wrap.style.top = "40px";
      return;
    }
    const rect = rowEl.getBoundingClientRect();
    const scrollY = window.pageYOffset || document.documentElement.scrollTop || 0;
    let top = scrollY + rect.top - 20;
    if (top < scrollY + 10) top = scrollY + 10;
    wrap.style.top = top + "px";
  }

  // グラフ画面：タイトル下の SKU・カラー・サイズ（空の項目は出さない）
  function metaChipsHtml(sku, color, size) {
    const esc_ = function(v) { return String(v).replace(/[&<>"']/g, function(c) { return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]; }); };
    const items = [];
    if (sku) items.push('<span class="meta-sku" title="ダブルクリックで選択してコピーできます"><b>SKU</b>' + esc_(sku) + '</span>');
    if (color) items.push('<span><b>カラー</b>' + esc_(color) + '</span>');
    if (size) items.push('<span><b>サイズ</b>' + esc_(size) + '</span>');
    return items.join("");
  }

  function openModal(sku, rowEl) {
    selectedSku = sku;
    renderBody();
    // タイトルは商品名、その下に SKU・カラー（属性2名）・サイズ（属性1名）
    const row = DATA.find(function(r) { return String(r[SKU_COL] || "").trim() === sku; }) || {};
    modalTitle.textContent = "📈 " + (row["商品名"] || "在庫推移");
    const metaEl = document.getElementById("modalmeta_" + KEY);
    if (metaEl) metaEl.innerHTML = metaChipsHtml(sku, row["属性2名"] || "", row["属性1名"] || "");
    currentPoints = buildSeries(TREND[sku] || []);
    if (currentPoints.length === 0) {
      periodBar.style.display = "none";
      periodSummary.style.display = "none";
      chartArea.innerHTML = '<div class="no-data">選択したSKUの在庫推移データがありません。</div>';
    } else {
      periodBar.style.display = "flex";
      const minDateStr = currentPoints[0].date;
      const maxDateStr = currentPoints[currentPoints.length - 1].date;
      periodStartInput.min = minDateStr;
      periodStartInput.max = maxDateStr;
      periodEndInput.min = minDateStr;
      periodEndInput.max = maxDateStr;
      applyPreset(12); // デフォルト：過去1年
    }
    backdrop.classList.add("open");
    modalWrap.classList.add("open");
    positionModalNear(rowEl);
    document.body.setAttribute("tabindex", "-1");
    document.body.focus();
  }

  function closeModal() {
    backdrop.classList.remove("open");
    modalWrap.classList.remove("open");
    selectedSku = null;
    renderBody();
  }

  closeBtn.addEventListener("click", closeModal);
  backdrop.addEventListener("click", closeModal);
  modalWrap.addEventListener("click", function(e) {
    if (e.target === modalWrap) closeModal();
  });
  document.addEventListener("keydown", function(e) {
    if (e.key === "Escape" && backdrop.classList.contains("open")) closeModal();
  });

  // ---------- 枠の中のスクロールが無い時（ページ全体の1本スクロール）の補助 ----------
  // この表は Streamlit の中に高さいっぱいで埋め込まれ、スクロールは親ページ側で起きるため、CSSの sticky が効かない。
  // 親ページのスクロール位置から「見出しが画面上端（固定タブの下）に来る位置」を計算して、見出しをずらして表示する。
  const AUTO_H = __AUTO_H__;
  function findSelfIframe() {
    try {
      const frames = window.parent.document.querySelectorAll("iframe");
      for (let i = 0; i < frames.length; i++) if (frames[i].contentWindow === window) return frames[i];
    } catch (e) {}
    return null;
  }
  function parentTopBar() {
    // 親ページで画面上部に固定表示されているタブ列の下端（無ければ0）
    let bottom = 0;
    try {
      const pdoc = window.parent.document;
      pdoc.querySelectorAll('[role="tablist"]').forEach(function(list) {
        const r = list.getBoundingClientRect();
        if (r.height > 0 && r.top >= -1 && r.top < 200 && r.bottom < 260 &&
            window.parent.getComputedStyle(list).position === "fixed") {
          bottom = Math.max(bottom, r.bottom);
        }
      });
    } catch (e) {}
    return bottom;
  }
  function parentScroller() {
    try {
      const pdoc = window.parent.document;
      const cands = pdoc.querySelectorAll('[data-testid="stMain"], [data-testid="stAppViewContainer"], section.main');
      for (let i = 0; i < cands.length; i++) {
        const el = cands[i], oy = window.parent.getComputedStyle(el).overflowY;
        if ((oy === "auto" || oy === "scroll") && el.scrollHeight > el.clientHeight + 1) return el;
      }
    } catch (e) {}
    return null;
  }
  const tableEl = document.getElementById("tbl_" + KEY);
  let stickyRaf = 0;
  function updateStickyHead() {
    stickyRaf = 0;
    const frame = findSelfIframe();
    const thead = tableEl && tableEl.tHead;
    if (!frame || !thead) return;
    const fr = frame.getBoundingClientRect();
    if (fr.height === 0) return;   // タブが非表示の間は何もしない
    const tr = tableEl.getBoundingClientRect();
    const headH = thead.offsetHeight;
    let off = parentTopBar() - (fr.top + tr.top);
    off = Math.max(0, Math.min(off, tr.height - headH));
    const val = off > 0 ? "translateY(" + off + "px)" : "";
    thead.querySelectorAll("th").forEach(function(th) { th.style.transform = val; });
    thead.classList.toggle("stuck", off > 0);
  }
  function scheduleSticky() { if (!stickyRaf) stickyRaf = requestAnimationFrame(updateStickyHead); }
  function scrollToTableTop() {
    // ページを切り替えたら、表の先頭（見出しのすぐ下）が見える位置まで戻す
    const frame = findSelfIframe();
    if (!frame) return;
    const target = frame.getBoundingClientRect().top + tableEl.getBoundingClientRect().top - parentTopBar() - 8;
    if (target >= 0) return;   // すでに表の先頭が見えている
    try {
      const sc = parentScroller();
      if (sc) sc.scrollTop += target; else window.parent.scrollBy(0, target);
    } catch (e) {}
  }
  if (AUTO_H) {
    try {
      window.parent.addEventListener("scroll", scheduleSticky, true);
      window.parent.addEventListener("resize", scheduleSticky);
      // 画面の再実行でこの表が作り直される時は、親ページに付けた処理を外す
      window.addEventListener("pagehide", function() {
        try {
          window.parent.removeEventListener("scroll", scheduleSticky, true);
          window.parent.removeEventListener("resize", scheduleSticky);
        } catch (e) {}
      });
    } catch (e) {}
    setInterval(scheduleSticky, 400);
  }

  prevBtn.addEventListener("click", function() { if (page > 1) { page--; renderBody(); if (AUTO_H) { scrollToTableTop(); scheduleSticky(); } } });
  nextBtn.addEventListener("click", function() { if (page < totalPages()) { page++; renderBody(); if (AUTO_H) { scrollToTableTop(); scheduleSticky(); } } });

  applyColWidths();
  applySort();
  renderHead();
  renderChips();
  renderBody();
  // Webフォントの読み込みが終わったら、文字幅を測り直して列の幅を決め直す（1回だけ）
  try {
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(function() {
        Object.keys(measureCache).forEach(function(k) { delete measureCache[k]; });
        Object.keys(colInfoCache).forEach(function(k) { delete colInfoCache[k]; });
        applyColWidths();
      });
    }
  } catch (e) {}
})();
</script>
"""

    html_out = (
        html_template
        .replace("__KEY__", key)
        .replace("__TABLE_MAXH__", str(max(height - 120, 300)))
        .replace("__SCROLL_AREA_EXTRA_CLASS__", "auto-h" if auto_height else "")
        .replace("__AUTO_H__", "true" if auto_height else "false")
        .replace("__DATA_JSON__", data_json)
        .replace("__TREND_JSON__", trend_json)
        .replace("__EVENTS_JSON__", events_json)
        .replace("__FILE_DATES_JSON__", file_dates_json)
        .replace("__COLUMNS_JSON__", columns_json)
        .replace("__SKU_COL_JSON__", json.dumps(sku_col, ensure_ascii=False))
        .replace("__PAGE_SIZE__", str(int(page_size)))
        .replace("__DEFAULT_SORT_KEY_JSON__", json.dumps(default_sort_key, ensure_ascii=False))
        .replace("__DEFAULT_SORT_DIR_JSON__", json.dumps(default_sort_dir, ensure_ascii=False))
    )

    if auto_height:
        # テーブル内部のスクロールを無くした分、埋め込み全体をコンテンツの高さに
        # 自動追従させないと、内容が枠からはみ出て見切れてしまう。
        if hasattr(st, "iframe"):
            st.iframe(html_out, height="content", width="stretch")
        else:
            components.html(html_out, height=max(height, 1200), scrolling=True)
    else:
        components.html(html_out, height=height, scrolling=False)



# ==========================
# Main
# ==========================
def inject_scroll_preserver():
    """
    全タブ・全操作共通：rerun（画面全体の再実行）が起きても、
    直前のスクロール位置をできるだけ早いタイミングで復元する。
    ・sessionStorage（ブラウザタブを閉じるまで保持）に現在位置を保存
    ・rerun後、DOMの再描画をMutationObserverで検知し、即座に位置を書き戻す
    ・追加パッケージ不要（st.components.v1.htmlのiframe経由でwindow.parentを操作）
    """
    scroll_js = """
    <script>
    (function() {
      try {
        var win = window.parent;
        var doc = win.document;
        var STORAGE_KEY = "app_scroll_y";

        function getScrollY() {
          return win.scrollY || doc.documentElement.scrollTop || doc.body.scrollTop || 0;
        }
        function setScrollY(y) {
          win.scrollTo(0, y);
          doc.documentElement.scrollTop = y;
          doc.body.scrollTop = y;
        }

        // --- 復元 ---
        var savedY = parseInt(win.sessionStorage.getItem(STORAGE_KEY) || "0", 10);
        if (savedY > 0) {
          var start = Date.now();
          var applied = false;

          var observer = new MutationObserver(function() {
            var maxScroll = Math.max(
              doc.documentElement.scrollHeight,
              doc.body.scrollHeight
            ) - win.innerHeight;
            if (maxScroll >= savedY - 5 || Date.now() - start > 1500) {
              setScrollY(savedY);
              applied = true;
            }
            if (Date.now() - start > 1500) {
              observer.disconnect();
            }
          });
          observer.observe(doc.body, { childList: true, subtree: true });

          // 念のため即時にも一度試す
          setScrollY(savedY);

          // 保険：一定時間後に必ず監視を止める
          setTimeout(function() { observer.disconnect(); }, 1500);
        }

        // --- 保存（ユーザーがスクロールするたびに更新） ---
        var saveTimer = null;
        win.addEventListener("scroll", function() {
          clearTimeout(saveTimer);
          saveTimer = setTimeout(function() {
            win.sessionStorage.setItem(STORAGE_KEY, String(getScrollY()));
          }, 120);
        }, true);
      } catch (e) {
        // クロスオリジン等で失敗しても、アプリ本体には影響させない
      }
    })();
    </script>
    """
    components.html(scroll_js, height=0)


# ==========================
# 発注履歴スプレッドシート連携
# ==========================
ORDER_HISTORY_SPREADSHEET_ID = "19ss5Y5QUjSwPM8KP1kDrjkDsbn1rEMWWqKwXIowOXr8"
ORDER_HISTORY_EDIT_URL = f"https://docs.google.com/spreadsheets/d/{ORDER_HISTORY_SPREADSHEET_ID}/edit?gid=0#gid=0"

GOOGLE_SHEETS_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]


@st.cache_resource(show_spinner=False)
def get_gspread_client():
    """secrets.toml の [gcp_service_account] を使ってGoogle Sheets APIクライアントを作る。"""
    try:
        if "gcp_service_account" not in st.secrets:
            return None, "st.secretsに [gcp_service_account] が見つかりません。secrets.tomlの設定をご確認ください。"
        creds_dict = dict(st.secrets["gcp_service_account"])
        creds = GoogleCredentials.from_service_account_info(creds_dict, scopes=GOOGLE_SHEETS_SCOPES)
        client = gspread.authorize(creds)
        return client, None
    except Exception as e:
        return None, f"Google Sheets認証でエラーが発生しました: {e}"


@st.cache_data(ttl=60, show_spinner=False)
def load_order_history_sheet(spreadsheet_id: str, _cache_bust: int = 0) -> tuple:
    """
    発注履歴スプレッドシートの1枚目のシートを読み込んでDataFrameで返す。
    戻り値: (DataFrame, エラーメッセージ or None)
    """
    client, err = get_gspread_client()
    if client is None:
        return pd.DataFrame(), err
    try:
        sh = client.open_by_key(spreadsheet_id)
        ws = sh.get_worksheet(0)
        records = ws.get_all_records()
        df = pd.DataFrame(records)
        return df, None
    except gspread.exceptions.APIError as e:
        return pd.DataFrame(), f"スプレッドシートの読み込みに失敗しました（APIエラー）: {e}"
    except Exception as e:
        return pd.DataFrame(), f"スプレッドシートの読み込みに失敗しました: {e}"


# ==========================
# 発注履歴 → 発注推奨一覧（注文済表示・グラフの注文日）
# ==========================
# スプレッドシートの列：発注日付 / 商品番号（＝商品基本コード）/ 属性（カラー・サイズ）/ 注文数 / 備考
def parse_order_history(df_hist: pd.DataFrame) -> pd.DataFrame:
    """発注履歴シートを、[日付(date), 基本コード, 属性, 注文数, 備考] に整える。読めない行は除外。"""
    cols = ["日付", "基本コード", "属性", "注文数", "備考"]
    if df_hist is None or df_hist.empty or not {"発注日付", "商品番号"}.issubset(df_hist.columns):
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame()
    df["日付"] = pd.to_datetime(df_hist["発注日付"].astype(str).str.strip(), errors="coerce").dt.date
    code = df_hist["商品番号"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    df["基本コード"] = code
    df["属性"] = df_hist["属性"].astype(str).str.strip() if "属性" in df_hist.columns else ""
    df["注文数"] = df_hist["注文数"].astype(str).str.strip() if "注文数" in df_hist.columns else ""
    df["備考"] = df_hist["備考"].astype(str).str.strip() if "備考" in df_hist.columns else ""
    df = df[df["日付"].notna() & (df["基本コード"] != "") & (df["基本コード"].str.lower() != "nan")]
    return df[cols]


def load_order_history_orders():
    """発注履歴スプレッドシートを読み込み、parse_order_history で整えて返す。戻り値: (orders, エラー or None)"""
    hist_df, err = load_order_history_sheet(
        ORDER_HISTORY_SPREADSHEET_ID, st.session_state.get("order_history_cache_bust", 0)
    )
    return parse_order_history(hist_df), err


def build_order_events_all(file_paths, file_dates) -> dict:
    """HTMLツール（ZOZO・Amazon）のグラフ用：発注履歴の注文日を、全SKU分の
    {SKU: {日付: {"od": [[注文日, 属性, 注文数, 備考], ...]}}} にして返す（注文がある基本コードのSKUだけ）。"""
    try:
        orders, _ = load_order_history_orders()
        if orders.empty or not file_paths:
            return {}
        snap = get_all_sku_snapshot(list(file_paths))
        if snap.empty or not {"商品コード", "商品基本コード"}.issubset(snap.columns):
            return {}
        bases = set(orders["基本コード"])
        codes = snap["商品コード"].astype(str).str.strip()
        base_col = snap["商品基本コード"].astype(str).str.strip()
        mask = base_col.isin(bases)
        return add_order_events({}, dict(zip(codes[mask], base_col[mask])), orders, file_dates)
    except Exception:
        return {}   # 発注履歴が読めなくても、グラフ本体は表示する


def prev_year_sales_values(codes, sales_last: dict, history_map: dict, start, end) -> list:
    """前年同期間の売上の表示値をSKUごとに返す。
      売上あり → その数／売上なし・期間中に在庫あり → 0／期間中ずっと在庫なし（未登録含む） → None（「-」と表示）
    在庫の有無は、テンポスターの日別在庫（変動後）で判定する。期間の初日時点の在庫か、期間中のどこかで在庫が1以上なら「在庫あり」。"""
    import bisect
    s_ymd, e_ymd = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    out = []
    for code in codes:
        code = str(code).strip()
        sold = int(sales_last.get(code, 0) or 0)
        if sold > 0:
            out.append(sold)
            continue
        hist = history_map.get(code) or []
        days = [h["d"] for h in hist]
        i = bisect.bisect_right(days, s_ymd)          # 期間の初日以前で最後の記録
        had = i > 0 and int(hist[i - 1]["stock"]) > 0
        if not had:
            j = bisect.bisect_right(days, e_ymd)
            had = any(int(h["stock"]) > 0 for h in hist[i:j])
        out.append(0 if had else None)
    return out


def build_sales_csv(file_infos, start, end, include_zero=True):
    """売上個数一覧のCSV（1商品1行）を作る。売上個数の多い順。
    include_zero=True なら、指定期間中に在庫があった（期間中に一度でも在庫が1以上あった）のに売れなかった商品も、売上0で入れる。
    戻り値: (CSVのbytes（UTF-8・BOM付き）, 行数, 期間内のCSVの日数, 期間内でCSVが無い日のリスト)"""
    in_range = [fi for fi in file_infos if start <= fi["date"] <= end]
    have = {fi["date"] for fi in in_range}
    missing = [start + timedelta(days=i) for i in range((end - start).days + 1)
               if (start + timedelta(days=i)) not in have]
    if not in_range:
        return None, 0, 0, missing

    def _sales(files):
        if not files:
            return {}
        df = load_tempostar_data([fi["path"] for fi in files])
        if "更新理由" in df.columns:
            df = df[df["更新理由"].astype(str).str.contains("受注取込", na=False)]
        if not {"商品コード", "増減値"}.issubset(df.columns):
            return {}
        codes = df["商品コード"].astype(str).str.strip()
        return (-pd.to_numeric(df["増減値"], errors="coerce").fillna(0).groupby(codes).sum()).to_dict()

    sales = {k: int(v) for k, v in _sales(in_range).items() if v > 0}
    all_paths = [fi["path"] for fi in file_infos]
    history_map = get_tempostar_stock_history_map(all_paths)
    if include_zero:
        # 期間中に在庫があった商品（prev_year_sales_values は「売上なし・期間中に在庫あり」を0で返す）
        snap_codes = get_all_sku_snapshot(all_paths)["商品コード"].astype(str).str.strip()
        rest = [c for c in snap_codes.unique() if c and c not in sales]
        for code, v in zip(rest, prev_year_sales_values(rest, {}, history_map, start, end)):
            if v == 0:
                sales[code] = 0
    if not sales:
        return b"", 0, len(have), missing

    # 前年同期間（期間をそのまま1年前にずらす）。在庫が無かった商品は空欄
    last_start = (pd.Timestamp(start) - DateOffset(years=1)).date()
    last_end = (pd.Timestamp(end) - DateOffset(years=1)).date()
    sales_last = _sales([fi for fi in file_infos if last_start <= fi["date"] <= last_end])

    snap = get_all_sku_snapshot(all_paths).copy()
    snap["商品コード"] = snap["商品コード"].astype(str).str.strip()
    out = pd.DataFrame({"商品コード": list(sales.keys()), "売上個数": list(sales.values())})
    info_cols = [c for c in ["商品基本コード", "商品名", "属性1名", "属性2名", "現在庫"] if c in snap.columns]
    out = out.merge(snap[["商品コード"] + info_cols].drop_duplicates("商品コード"), on="商品コード", how="left")
    out["前年同期間の売上個数"] = prev_year_sales_values(
        out["商品コード"], sales_last, history_map, last_start, last_end
    )
    out["前年同期間の売上個数"] = out["前年同期間の売上個数"].astype("Int64")   # 在庫が無かった商品は空欄
    if "現在庫" in out.columns:
        out["現在庫"] = pd.to_numeric(out["現在庫"], errors="coerce").astype("Int64")
    cols = ["商品コード", "商品基本コード", "商品名", "属性1名", "属性2名", "売上個数", "前年同期間の売上個数", "現在庫"]
    out = out[[c for c in cols if c in out.columns]].sort_values(["売上個数", "商品コード"], ascending=[False, True])
    data = out.to_csv(index=False).encode("utf-8-sig")
    return data, len(out), len(have), missing


def _sales_csv_dialog_body(file_infos, min_date, max_date):
    """売上個数のCSVダウンロード画面の中身（期間は一覧の検索とは別に設定する）"""
    st.caption("指定した期間の売上個数を、1商品1行で書き出します（一覧の検索条件・フィルターとは関係なく全商品が対象）。")
    # 初期値：前月の1日〜末日（データの範囲に収める）
    first_this = max_date.replace(day=1)
    def_end = first_this - timedelta(days=1)
    def_start = def_end.replace(day=1)
    if def_end < min_date:
        def_start, def_end = min_date, max_date
    def_start = max(def_start, min_date)

    # 初期値は session_state に入れる（「先月」などのボタンから書き換えるため、value= は使わない）
    for k, v in (("sales_csv_start", def_start), ("sales_csv_end", def_end)):
        cur = st.session_state.get(k)
        if cur is None or not (min_date <= cur <= max_date):
            st.session_state[k] = v
    c1, c2 = st.columns(2)
    with c1:
        d_start = st.date_input("開始日", min_value=min_date, max_value=max_date, key="sales_csv_start")
    with c2:
        d_end = st.date_input("終了日", min_value=min_date, max_value=max_date, key="sales_csv_end")

    # よく使う期間（押すと開始日・終了日に入る）
    def _set(a, b):
        st.session_state["sales_csv_start"], st.session_state["sales_csv_end"] = max(a, min_date), min(b, max_date)
        st.session_state.pop("sales_csv_result", None)
    q1, q2, q3, q4 = st.columns(4)
    q1.button("先月", on_click=_set, args=(def_start, def_end), use_container_width=True, key="sales_csv_q_lastm")
    q2.button("今月", on_click=_set, args=(first_this, max_date), use_container_width=True, key="sales_csv_q_thism")
    q3.button("直近30日", on_click=_set, args=(max_date - timedelta(days=29), max_date), use_container_width=True, key="sales_csv_q_30")
    q4.button("直近1年", on_click=_set, args=(max_date - timedelta(days=364), max_date), use_container_width=True, key="sales_csv_q_1y")
    st.caption(f"データがある期間：{min_date:%Y/%m/%d} 〜 {max_date:%Y/%m/%d}　｜　売上は一覧と同じく「受注取込」の個数です。")

    include_zero = st.checkbox(
        "売上0の商品も含める（期間中に在庫があったのに売れなかった商品）", value=True, key="sales_csv_zero"
    )

    if d_start > d_end:
        st.error("開始日が終了日より後になっています。")
        return

    period_key = (d_start.isoformat(), d_end.isoformat(), include_zero)
    res = st.session_state.get("sales_csv_result")
    if res and res["key"] != period_key:
        res = None   # 期間を変えたら作り直す

    if st.button("📄 CSVを作成", type="primary", use_container_width=True, key="sales_csv_make"):
        with st.spinner("集計中…（期間が長いと少し時間がかかります）"):
            data, n, days, missing = build_sales_csv(file_infos, d_start, d_end, include_zero)
        res = {"key": period_key, "data": data, "n": n, "days": days, "missing": missing}
        st.session_state["sales_csv_result"] = res

    if res:
        if res["data"] is None:
            st.error("この期間のテンポスターのCSVがありません。")
            return
        if res["missing"]:
            ms = res["missing"]
            st.warning(f"期間内でCSVが無い日が {len(ms)} 日あります（その日の売上は含まれません）："
                       + "、".join(f"{d:%m/%d}" for d in ms[:10]) + (" …" if len(ms) > 10 else ""))
        if res["n"] == 0:
            st.info("この期間に該当する商品はありません。")
            return
        st.success(f"✅ {res['n']:,} 商品（{d_start:%Y/%m/%d}〜{d_end:%Y/%m/%d}・CSV {res['days']} 日分）")
        kw = {}
        try:
            import inspect
            if "on_click" in inspect.signature(st.download_button).parameters:
                kw["on_click"] = "ignore"   # ダウンロードしても画面を作り直さない
        except Exception:
            pass
        st.download_button(
            "⬇️ ダウンロード",
            data=res["data"],
            file_name=f"売上個数_{d_start:%Y%m%d}-{d_end:%Y%m%d}.csv",
            mime="text/csv",
            use_container_width=True,
            key="sales_csv_dl",
            **kw,
        )


if hasattr(st, "dialog"):
    _sales_csv_dialog = st.dialog("📥 売上個数のCSVダウンロード", width="large")(_sales_csv_dialog_body)
else:
    _sales_csv_dialog = None


def latest_order_date_map(orders: pd.DataFrame, since, until) -> dict:
    """since〜until（両端含む）に注文がある基本コード → 一番新しい注文日。"""
    if orders.empty:
        return {}
    o = orders[(orders["日付"] >= since) & (orders["日付"] <= until)]
    return o.groupby("基本コード")["日付"].max().to_dict()


def add_order_events(event_map: dict, sku_to_base: dict, orders: pd.DataFrame, file_dates) -> dict:
    """グラフ用の内訳マップに、注文日のイベント（od）を足した新しいdictを返す（元のキャッシュは変更しない）。
    注文日がCSVの無い日（グラフに点が無い日）の場合は、その日以降で一番近いCSVの日に寄せる。"""
    if orders.empty or not sku_to_base:
        return event_map
    import bisect
    dates = sorted(file_dates or [])
    by_base = {}
    for r in orders.itertuples(index=False):
        d = r.日付.strftime("%Y-%m-%d")
        i = bisect.bisect_left(dates, d)
        if i >= len(dates):
            continue   # グラフの範囲より後の注文
        attr = "" if r.属性 in ("", "nan") else r.属性
        qty = "" if r.注文数 in ("", "nan") else r.注文数
        note = "" if r.備考 in ("", "nan") else r.備考
        by_base.setdefault(r.基本コード, []).append(
            (dates[i], [f"{r.日付.month}/{r.日付.day}", attr, qty, note])
        )
    out = dict(event_map)
    for sku, base in sku_to_base.items():
        items = by_base.get(base)
        if not items:
            continue
        days = dict(out.get(sku, {}))
        for snap, entry in items:
            slot = dict(days.get(snap, {}))
            slot["od"] = list(slot.get("od", [])) + [entry]
            days[snap] = slot
        out[sku] = days
    return out


@st.fragment
def render_order_history_tab():
    st.markdown("### 📋 発注履歴")
    st.caption(
        "このタブは発注履歴スプレッドシートのプレビューです。実際の編集（関数式の入力なども含む）は "
        "Googleスプレッドシート本体で行ってください。"
    )

    col_a, col_b = st.columns([1, 5])
    with col_a:
        st.link_button("📝 編集する（新しいタブで開く）", ORDER_HISTORY_EDIT_URL, use_container_width=True)
    with col_b:
        if st.button("🔄 最新の内容に更新", key="order_history_refresh"):
            st.session_state["order_history_cache_bust"] = st.session_state.get("order_history_cache_bust", 0) + 1

    cache_bust = st.session_state.get("order_history_cache_bust", 0)
    df_history, err = load_order_history_sheet(ORDER_HISTORY_SPREADSHEET_ID, cache_bust)

    if err:
        st.error(err)
        return

    if df_history.empty:
        st.info("発注履歴データがまだありません（またはシートが空です）。")
        return

    # ---------- 検索 ----------
    search_text = st.text_input("🔎 検索（全列を対象に部分一致）", "", key="order_history_search")

    # ---------- 列ごとの絞り込み ----------
    with st.expander("🔽 列で絞り込み", expanded=False):
        filter_cols = st.multiselect(
            "絞り込みたい列を選択",
            df_history.columns.tolist(),
            key="order_history_filter_cols",
        )
        active_filters = {}
        for col in filter_cols:
            uniq_vals = df_history[col].dropna().unique().tolist()
            if len(uniq_vals) > 300:
                st.caption(f"「{col}」は値の種類が多すぎるため（{len(uniq_vals)}種）絞り込み対象外です。検索窓をご利用ください。")
                continue
            uniq_vals = sorted(uniq_vals, key=str)
            selected = st.multiselect(f"「{col}」の値", uniq_vals, key=f"order_history_filter_val_{col}")
            if selected:
                active_filters[col] = selected

    df_filtered = df_history
    for col, vals in active_filters.items():
        df_filtered = df_filtered[df_filtered[col].isin(vals)]

    if search_text:
        mask = df_filtered.apply(
            lambda row: row.astype(str).str.contains(search_text, case=False, na=False, regex=False).any(),
            axis=1,
        )
        df_filtered = df_filtered[mask]

    if len(df_filtered) != len(df_history):
        st.caption(f"{len(df_history):,} 行中 {len(df_filtered):,} 行を表示（最大1分キャッシュ・手動更新ボタンで即時反映）")
    else:
        st.caption(f"{len(df_history):,} 行を読み込みました（最大1分キャッシュ・手動更新ボタンで即時反映）")

    # スクロールを二重にしないため、全行が収まる高さを動的に計算して表示する
    row_height = 35
    table_height = row_height * (len(df_filtered) + 1) + 3
    st.dataframe(
        df_filtered,
        hide_index=True,
        use_container_width=True,
        height=table_height,
    )



# ==========================
# 各モールCSV自動取得（GitHub Actions 連携）
# ==========================
# 仕組み: このタブのボタン → GitHub API で Actions のワークフローを実行 →
#         Actions 上でテンポスターから在庫変動ログを取得 → CSVをリポジトリにコミット →
#         Streamlit Cloud が自動で更新され、アプリに反映される。
#
# 必要な secrets（Streamlit の Secrets に設定）:
#   [fetch_tab]
#   password = "このタブを開くためのパスワード"
#   [github]
#   token    = "github_pat_..."   # 対象リポジトリの Actions: Read and write 権限のみ
#   repo     = "オーナー名/リポジトリ名"
#   branch   = "main"                    # 省略可
#   workflow = "tempostar_stock.yml"     # 省略可
JST = timezone(timedelta(hours=9))
FETCH_TAB_MAX_FAILS = 5      # パスワードを間違えられる回数（同一セッション内）
FETCH_MAX_DAYS = 14          # 1回の依頼で取得できる最大日数
FETCH_HISTORY_DAYS = 14      # 取得状況の一覧に出す日数
_WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]


def _fetch_github_cfg():
    """secrets から GitHub 連携設定を読む。未設定なら None。"""
    try:
        gh = st.secrets.get("github", {})
        token = gh.get("token")
        repo = gh.get("repo")
        if not token or not repo:
            return None
        return {
            "token": str(token),
            "repo": str(repo),
            "branch": str(gh.get("branch", "main")),
            "workflow": str(gh.get("workflow", "tempostar_stock.yml")),
        }
    except Exception:
        return None


def _read_fetch_password():
    """secrets からタブのパスワードを読む。戻り値: (パスワード, 読めなかった理由)。
    読めなかったときは、原因が分かるよう理由を区別して返す（値そのものは一切含めない）。"""
    try:
        section = st.secrets["fetch_tab"]
    except KeyError:
        return "", "Secrets は読み込めていますが、[fetch_tab] というセクションが見つかりません（セクション名の綴りを確認してください）。"
    except FileNotFoundError:
        return "", "Secrets が読み込めていません（Secrets が1件も設定されていない状態です）。"
    except Exception as e:
        return "", (
            f"Secrets の読み込み中にエラーが発生しました（{type(e).__name__}）。"
            "TOML の書式（引用符の閉じ忘れ・セクション名の重複など）を確認してください。"
            "詳しい内容は Manage app の Logs で確認できます。"
        )

    try:
        value = section["password"]
    except KeyError:
        return "", "[fetch_tab] はありますが、password という項目がありません。"
    except Exception as e:
        return "", f"[fetch_tab] の中身を読み込めませんでした（{type(e).__name__}）。password = \"...\" の形式になっているか確認してください。"

    value = str(value)
    if not value.strip():
        return "", "[fetch_tab] の password が空になっています。"
    return value, ""


def _visible_secret_sections() -> str:
    """診断用：いま読めている Secrets のセクション名（名前のみ。値は絶対に出さない）。"""
    try:
        names = [str(k) for k in st.secrets.keys()]
    except Exception:
        return "（取得できませんでした）"
    return "、".join(names) if names else "（1件も読めていません）"


def _read_fetch_password_with_retry(tries: int = 3, wait: float = 1.5):
    """再デプロイ直後など Secrets の反映が遅れている場合に備え、読めなければ少し待って再試行する。
    パスワードが読めたときは待たない（通常時の速度は変わらない）。"""
    value, reason = _read_fetch_password()
    for _ in range(tries - 1):
        if value:
            break
        time.sleep(wait)
        value, reason = _read_fetch_password()
    return value, reason


def _fetch_tab_unlocked() -> bool:
    """パスワード認証。secrets にパスワードが無い場合は使用不可（安全側に倒す）。"""
    expected, reason = _read_fetch_password_with_retry()
    if not expected:
        st.error(
            f"このタブは使用できません。{reason}"
            "Streamlit の Secrets に [fetch_tab] password を設定してください。"
        )
        st.caption(
            f"いま読めている Secrets のセクション: {_visible_secret_sections()}"
            "（名前のみ表示・値は表示しません）"
        )
        st.caption(
            "取得完了後に出る場合は、結果ファイルの保存でアプリが再起動中で、"
            "Secrets の反映が間に合っていない可能性があります。1分ほど待ってから下のボタンを押してください。"
        )
        if st.button("🔄 再読み込み", key="fetch_tab_reload_secrets"):
            st.rerun()
        return False

    if st.session_state.get("fetch_tab_ok"):
        return True

    fails = st.session_state.get("fetch_tab_fails", 0)
    if fails >= FETCH_TAB_MAX_FAILS:
        st.error("パスワードを規定回数間違えたため、ロックしました。ページを再読み込みしてやり直してください。")
        return False

    with st.form("fetch_tab_login"):
        entered = st.text_input("パスワード", type="password")
        submitted = st.form_submit_button("開く")
    if submitted:
        if hmac.compare_digest(entered.encode("utf-8"), expected.encode("utf-8")):
            st.session_state["fetch_tab_ok"] = True
            st.session_state["fetch_tab_fails"] = 0
            st.rerun()
        else:
            fails += 1
            st.session_state["fetch_tab_fails"] = fails
            remaining = FETCH_TAB_MAX_FAILS - fails
            if remaining > 0:
                st.error(f"パスワードが違います（あと{remaining}回）")
            else:
                st.rerun()  # 入力欄を消して、ロック表示に切り替える
    return False


def _fetched_dates() -> set:
    """カレントフォルダにある tempostar_stock_YYYYMMDD.csv の日付一覧。"""
    dates = set()
    for path in glob.glob("tempostar_stock_*.csv"):
        m = re.search(r"tempostar_stock_(\d{8})\.csv$", os.path.basename(path))
        if m:
            try:
                dates.add(datetime.strptime(m.group(1), "%Y%m%d").date())
            except ValueError:
                pass
    return dates


def _gh_headers(cfg: dict) -> dict:
    return {
        "Authorization": f"Bearer {cfg['token']}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _gh_error_message(resp) -> str:
    hints = {
        401: "トークンが無効、または期限切れの可能性があります。",
        403: "トークンの権限が足りない可能性があります（Actions: Read and write が必要です）。",
        404: "リポジトリ名またはワークフローのファイル名が違う可能性があります（トークンの対象リポジトリも確認してください）。",
        422: "ブランチ名が違う、またはワークフローが workflow_dispatch に対応していない可能性があります。",
    }
    detail = ""
    try:
        detail = str(resp.json().get("message", ""))
    except Exception:
        pass
    text = f"GitHub がエラーを返しました（HTTP {resp.status_code}）。{hints.get(resp.status_code, '')}"
    if detail:
        text += f"（{detail}）"
    return text


def _gh_dispatch(cfg: dict, dates: list):
    """ワークフローを実行する。戻り値: (成功したか, エラーメッセージ)"""
    url = f"https://api.github.com/repos/{cfg['repo']}/actions/workflows/{cfg['workflow']}/dispatches"
    try:
        resp = requests.post(
            url,
            headers=_gh_headers(cfg),
            json={"ref": cfg["branch"], "inputs": {"dates": ",".join(dates)}},
            timeout=20,
        )
    except requests.RequestException as e:
        return False, f"GitHub に接続できませんでした: {e}"
    if resp.status_code == 204:
        return True, ""
    return False, _gh_error_message(resp)


@st.cache_data(ttl=8, show_spinner=False)
def _gh_recent_runs(cfg: dict, limit: int = 5, event: str = ""):
    """直近の実行履歴（手動・毎日2時の自動の両方。event="schedule" なら自動だけ）。
    短時間キャッシュ（タブを開いていない操作で毎回API呼び出しが走らないように）。"""
    url = f"https://api.github.com/repos/{cfg['repo']}/actions/workflows/{cfg['workflow']}/runs"
    params = {"per_page": limit}
    if event:
        params["event"] = event
    try:
        resp = requests.get(
            url,
            headers=_gh_headers(cfg),
            params=params,
            timeout=15,
        )
    except requests.RequestException as e:
        return [], f"GitHub に接続できませんでした: {e}"
    if resp.status_code != 200:
        return [], _gh_error_message(resp)
    runs = []
    for r in resp.json().get("workflow_runs", []):
        runs.append(
            {
                "id": r.get("id"),
                "status": r.get("status"),
                "conclusion": r.get("conclusion"),
                "created_at": r.get("created_at"),
                "url": r.get("html_url"),
                "event": r.get("event"),
            }
        )
    return runs, ""


def _run_is_active(run: dict) -> bool:
    return run.get("status") != "completed"


def _run_status_label(run: dict) -> str:
    status, conclusion = run.get("status"), run.get("conclusion")
    if status in ("queued", "waiting", "requested", "pending"):
        return "⏳ 待機中"
    if status == "in_progress":
        return "🔄 実行中"
    if status == "completed":
        return {
            "success": "✅ 成功",
            "failure": "❌ 失敗",
            "cancelled": "⚪ キャンセル",
            "timed_out": "❌ 時間切れ",
        }.get(conclusion, f"⚪ 完了（{conclusion}）")
    return str(status or "不明")


def _run_started_label(run: dict) -> str:
    try:
        dt = datetime.strptime(run["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return dt.astimezone(JST).strftime("%m/%d %H:%M")
    except Exception:
        return "—"


def _update_fetch_polling(active: bool):
    """自動更新（10秒ごと）の開始・停止を切り替える。切り替え時は画面全体を1回更新する。"""
    polling = st.session_state.get("fetch_polling", False)
    # 依頼直後は GitHub 側に実行が登録されるまで少し時間がかかるため、しばらくは待つ
    waiting = st.session_state.get("fetch_poll_until", 0) > time.time()
    if active and not polling:
        # 別の人が実行した分など、実行中のものを見つけたら自動更新を始める
        st.session_state["fetch_polling"] = True
        st.rerun()
    elif not active and polling and not waiting:
        st.session_state["fetch_polling"] = False
        st.rerun()


def _render_fetch_runs_panel(cfg: dict):
    """実行状況の表示。実行中は 10 秒ごとに自動更新し、終わったら画面全体を更新する。"""
    runs, err = _gh_recent_runs(cfg)
    if err:
        st.warning(err)
        _update_fetch_polling(False)
        return
    if not runs:
        st.caption("まだ実行履歴がありません。")
        _update_fetch_polling(False)
        return

    for r in runs:
        kind = "⏰ 自動" if r.get("event") == "schedule" else "👆 手動"
        st.markdown(
            f"- {_run_status_label(r)}　{kind}　{_run_started_label(r)} 開始　[GitHubで詳細を見る]({r['url']})"
        )
    _update_fetch_polling(any(_run_is_active(r) for r in runs))


def _render_fetch_runs(cfg: dict):
    every = "10s" if st.session_state.get("fetch_polling") else None
    if hasattr(st, "fragment"):
        st.fragment(run_every=every)(_render_fetch_runs_panel)(cfg)
    else:
        _render_fetch_runs_panel(cfg)


def render_fetch_tab():
    st.subheader("各モールCSV自動取得")
    if not _fetch_tab_unlocked():
        return

    cfg = _fetch_github_cfg()
    today = datetime.now(JST).date()
    yesterday = today - timedelta(days=1)
    fetched = _fetched_dates()

    st.markdown("### 🏬 Tempostar 在庫変動ログ")
    st.caption(
        "GitHub Actions 上でテンポスターにログインし、指定した日の在庫変動ログ（CSV）を取得して保存します。"
        "取得が終わるとアプリが自動で更新され、データに反映されます（更新に1〜2分かかります）。"
        "更新中も、開いていたタブと検索条件は引き継がれます。当日分は取得できません（前日まで）。"
    )

    # ---------- 取得状況 ----------
    st.markdown("**取得状況（直近）**")
    rows = []
    for i in range(FETCH_HISTORY_DAYS):
        d = yesterday - timedelta(days=i)
        rows.append(
            {
                "日付": f"{d.strftime('%Y-%m-%d')}（{_WEEKDAYS_JA[d.weekday()]}）",
                "状態": "✅ 取得済み" if d in fetched else "⚠️ 未取得",
            }
        )
    missing = sum(1 for r in rows if r["状態"].startswith("⚠️"))
    st.caption(f"直近{FETCH_HISTORY_DAYS}日のうち未取得: {missing}日")
    st.dataframe(pd.DataFrame(rows), hide_index=True)

    if cfg is None:
        st.error(
            "GitHub 連携の設定がありません。Streamlit の Secrets に [github] の token と repo を設定してください。"
        )
        return

    # ---------- 毎日2時の自動取得 ----------
    last_auto, auto_err = _gh_recent_runs(cfg, limit=1, event="schedule")
    if last_auto:
        r = last_auto[0]
        last_text = f"前回：{_run_started_label(r)} 開始 {_run_status_label(r)}"
    elif auto_err:
        last_text = "前回の結果を取得できませんでした"
    else:
        last_text = "まだ自動実行されていません"
    st.info(
        f"⏰ 自動取得：毎日 1:13・3:13・5:13・6:43・8:13 の5回（{last_text}）\n\n"
        "前日から7日前までのうち、まだ取得していない日をまとめて取得します。"
        "GitHubの混雑で開始が数時間遅れたり飛ばされたりすることがあるため、朝までに5回実行しています（取得済みの日は飛ばします）。"
    )
    if last_auto and last_auto[0].get("conclusion") in ("failure", "timed_out"):
        st.warning("前回の自動取得が失敗しています。取得できなかった日は、次の自動取得の回で自動的にやり直します。"
                   "急ぐ場合は、下から手動で取得してください。")

    # ---------- 取得の依頼 ----------
    st.markdown("**取得する期間（手動）**")
    picked = st.date_input(
        "開始日 → 終了日（1日だけなら同じ日を選択）",
        value=(yesterday, yesterday),
        min_value=yesterday - timedelta(days=365),
        max_value=yesterday,
        key="fetch_date_range",
    )
    if isinstance(picked, (tuple, list)):
        if len(picked) == 2:
            start, end = picked
        elif len(picked) == 1:
            start = end = picked[0]
        else:
            start = end = yesterday
    else:
        start = end = picked

    all_days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    too_many = len(all_days) > FETCH_MAX_DAYS
    overwrite = st.checkbox("取得済みの日も再取得する（上書き）", value=False, key="fetch_overwrite")
    targets = list(all_days) if overwrite else [d for d in all_days if d not in fetched]
    skipped = [] if overwrite else [d for d in all_days if d in fetched]

    if too_many:
        st.error(f"一度に取得できるのは{FETCH_MAX_DAYS}日までです（{len(all_days)}日選択中）。期間を短くしてください。")
        targets = []
    else:
        if targets:
            st.info(
                f"取得する日（{len(targets)}日）: " + "、".join(d.strftime("%m/%d") for d in targets)
                + ("　※1日あたり数分かかります" if len(targets) > 1 else "")
            )
        else:
            st.info("選択した日はすべて取得済みです。再取得する場合は上のチェックを入れてください。")
        if skipped:
            st.caption("取得済みのためスキップ: " + "、".join(d.strftime("%m/%d") for d in skipped))

    # 実行中のものがあるときは新しい依頼を出さない（GitHub側で待ち行列の古い依頼が取り消されるため）
    runs, _err = _gh_recent_runs(cfg)
    running = any(_run_is_active(r) for r in runs)
    if running:
        st.warning("現在、取得を実行中です。終わってから次の依頼を出してください。")

    if st.button("▶ 取得を開始", type="primary", disabled=(not targets or running), key="fetch_start"):
        ok, msg = _gh_dispatch(cfg, [d.isoformat() for d in targets])
        if ok:
            _gh_recent_runs.clear()
            st.session_state["fetch_polling"] = True
            st.session_state["fetch_poll_until"] = time.time() + 45
            st.success("取得を依頼しました。完了まで数分かかります（下の実行状況が自動で更新されます）。")
        else:
            st.error(msg)

    # ---------- 実行状況 ----------
    st.markdown("**実行状況**")
    if st.button("🔄 状況を更新", key="fetch_refresh"):
        _gh_recent_runs.clear()
    _render_fetch_runs(cfg)

    if st.button("🔒 ロックする", key="fetch_lock"):
        st.session_state["fetch_tab_ok"] = False
        st.rerun()


# ==========================
# 再起動（再デプロイ・再接続）されても、操作中の状態を引き継ぐ
# ==========================
# 取得したCSVの自動保存などでアプリが再起動されると、新しいセッションになり、
# 検索条件やタブが初期化されてしまう。そこで、画面のURL（クエリパラメータ）に
# 検索条件を、ブラウザ（sessionStorage）に開いていたタブを記録しておき、再起動後に復元する。
# ※ パスワード認証の状態（fetch_tab_ok 等）は、安全のため記録しない。
_PERSIST_STATE_KEYS = [
    "sku_applied", "restock_applied", "alert_applied",
    "sku_keyword", "sku_start_date", "sku_end_date", "sku_seen_max", "sku_min_sales", "sku_forecast_start", "sku_forecast_end",
    "rs_keyword", "rs_min_sales", "rs_months", "rs_target_days", "rs_max_stock", "rs_forecast_start", "rs_forecast_end",
    "alert_keyword", "alert_months", "alert_days",
    "order_history_search",
]
_PERSIST_QP = "zv"


def _encode_ui_state() -> str:
    """検索条件などを、URLに載せられる短い文字列にする。"""
    data = {}
    for k in _PERSIST_STATE_KEYS:
        if k not in st.session_state:
            continue
        v = st.session_state[k]
        if isinstance(v, datetime):
            v = {"__d": v.date().isoformat()}
        elif hasattr(v, "isoformat") and not isinstance(v, str):      # date
            v = {"__d": v.isoformat()}
        elif isinstance(v, (bool, int, float, str)) or v is None:
            pass
        else:
            continue
        data[k] = v
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_ui_state(text: str) -> dict:
    try:
        raw = base64.urlsafe_b64decode(text.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def restore_ui_state_from_url(min_date=None, max_date=None):
    """新しいセッションの最初の1回だけ、URLに記録された検索条件を session_state に戻す。
    ウィジェットが作られる前（デフォルト値の設定より前）に呼ぶこと。"""
    if st.session_state.get("_zv_restored"):
        return
    st.session_state["_zv_restored"] = True
    try:
        text = st.query_params.get(_PERSIST_QP, "")
    except Exception:
        return
    if not text:
        return
    for k, v in _decode_ui_state(text).items():
        if k not in _PERSIST_STATE_KEYS or k in st.session_state:
            continue
        if isinstance(v, dict) and "__d" in v:
            try:
                v = datetime.strptime(v["__d"], "%Y-%m-%d").date()
            except Exception:
                continue
            # 日付入力の範囲外だとエラーになるため、データの範囲内に収める
            if k in ("sku_start_date", "sku_end_date") and min_date and max_date:
                v = min(max(v, min_date), max_date)
        st.session_state[k] = v


def save_ui_state_to_url():
    """現在の検索条件をURLに記録する（変化があったときだけ。画面の再実行は起きない）。"""
    try:
        enc = _encode_ui_state()
        if st.query_params.get(_PERSIST_QP, "") != enc:
            st.query_params[_PERSIST_QP] = enc
    except Exception:
        pass


def inject_restock_scroll_keeper():
    """すべてのタブで、スクロール位置を覚えておき、他のタブから戻ってきた時に書き戻す。
    Streamlitのタブは切り替えると中身が非表示になり、ページの高さが変わって位置がリセットされるため。
    「選択中で見えているタブの組み合わせ」（例：ZOZO機能＞納品推奨数システム）ごとに位置を覚える。
    処理は親ページ（Streamlit本体）側に1回だけ組み込む（画面の再実行で消えないようにするため）。"""
    js = """
    <script>
    (function() {
      try {
        var win = window.parent, doc = win.document;
        if (win.__zvTabScrollKeeper3) return;
        win.__zvTabScrollKeeper3 = true;
        win.__zvTabScrollKeeper2 = true;   // 旧版（発注推奨一覧・売上個数一覧だけ）は組み込まない
        var code = '(' + function() {
          var savedY = {}, lastKey = null, ignoreUntil = 0;

          // 今見えている画面の名前：選択中で表示されているタブの名前を、外側から順につなげたもの
          function viewKey() {
            var tabs = document.querySelectorAll('[role="tab"][aria-selected="true"]'), out = [];
            for (var i = 0; i < tabs.length; i++) {
              if (tabs[i].getClientRects().length > 0) out.push((tabs[i].textContent || "").trim());
            }
            return out.join(" > ");
          }
          function scroller() {
            var cands = document.querySelectorAll('[data-testid="stMain"], [data-testid="stAppViewContainer"], section.main');
            for (var i = 0; i < cands.length; i++) {
              var el = cands[i], oy = getComputedStyle(el).overflowY;
              if ((oy === "auto" || oy === "scroll") && el.scrollHeight > el.clientHeight + 1) return el;
            }
            return null;
          }
          function getY() { var sc = scroller(); return sc ? sc.scrollTop : (window.scrollY || document.documentElement.scrollTop || 0); }
          function setY(y) { var sc = scroller(); if (sc) sc.scrollTop = y; else window.scrollTo(0, y); }

          // タブを押した直後は、高さが変わって位置がずれるので覚えない
          document.addEventListener("click", function(e) {
            if (e.target && e.target.closest && e.target.closest('[role="tab"]')) ignoreUntil = Date.now() + 400;
          }, true);
          window.addEventListener("scroll", function() {
            if (Date.now() < ignoreUntil) return;
            var k = viewKey();
            if (k && k === lastKey) savedY[k] = getY();
          }, true);

          setInterval(function() {
            var k = viewKey();
            if (k === lastKey) return;
            if (lastKey !== null && k && savedY[k] != null) {
              var y = savedY[k];
              ignoreUntil = Date.now() + 1200;
              // 中身が描画し直されて高さが確定するまで、何回か書き戻す
              [0, 60, 150, 300, 600, 1000].forEach(function(t) { setTimeout(function() { if (viewKey() === k) setY(y); }, t); });
            }
            lastKey = k;
          }, 150);
        } + ')();';
        var sc = doc.createElement("script");
        sc.textContent = code;
        doc.head.appendChild(sc);
      } catch (e) { /* 失敗してもアプリ本体には影響させない */ }
    })();
    </script>
    """
    components.html(js, height=0)


def inject_tab_restorer():
    """開いているタブ（外側・内側とも）をブラウザに記録し、再起動後に同じタブを開き直す。"""
    js = """
    <script>
    (function() {
      try {
        var win = window.parent, doc = win.document;
        if (win.__zvTabRestorer) return;
        win.__zvTabRestorer = true;
        var KEY = "zv_tabs";
        function load() { try { return JSON.parse(win.sessionStorage.getItem(KEY) || "{}"); } catch (e) { return {}; } }
        function save(m) { try { win.sessionStorage.setItem(KEY, JSON.stringify(m)); } catch (e) {} }
        function label(t) { return (t.textContent || "").trim(); }
        function sig(list) { return Array.prototype.map.call(list.querySelectorAll('[role="tab"]'), label).join("|"); }

        // --- 記録：タブがクリックされたら、全タブ列の「選択中のタブ」を保存 ---
        function snapshot() {
          var m = load();
          doc.querySelectorAll('[role="tablist"]').forEach(function(list) {
            var sel = list.querySelector('[role="tab"][aria-selected="true"]');
            if (sel) m[sig(list)] = label(sel);
          });
          save(m);
        }
        doc.addEventListener("click", function(e) {
          if (e.target && e.target.closest && e.target.closest('[role="tab"]')) {
            userActed = true;
            setTimeout(snapshot, 60);
          }
        }, true);

        // --- 復元：タブ列が現れたら、保存済みのタブを開く（約8秒間、ユーザーが触るまで） ---
        var userActed = false, start = Date.now();
        function restore() {
          if (userActed || Date.now() - start > 8000) return false;
          var m = load();
          doc.querySelectorAll('[role="tablist"]').forEach(function(list) {
            var want = m[sig(list)];
            if (!want) return;
            var tabs = list.querySelectorAll('[role="tab"]');
            for (var i = 0; i < tabs.length; i++) {
              if (label(tabs[i]) === want) {
                if (tabs[i].getAttribute("aria-selected") !== "true") tabs[i].click();
                break;
              }
            }
          });
          return true;
        }
        var timer = setInterval(function() { if (!restore()) clearInterval(timer); }, 300);
      } catch (e) { /* 失敗してもアプリ本体には影響させない */ }
    })();
    </script>
    """
    components.html(js, height=0)


# ==========================
# 起動時の読み込み画面（ゲームのロード画面風）
# ==========================
_BOOT_CAT_SVG = """
<svg class="zv-cat-svg" viewBox="0 0 130 74" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
  <ellipse class="zv-cat-shadow" cx="62" cy="70" rx="40" ry="4" fill="#2A2440" opacity="0.18"/>
  <g class="zv-cat-body" fill="#0b0a12" stroke="#0b0a12">
    <g transform="translate(30,32)"><path class="zv-tail" d="M0,0 C-14,-4 -22,-16 -14,-27" fill="none" stroke-width="5.5" stroke-linecap="round"/></g>
    <g transform="translate(84,44)"><line class="zv-leg zv-leg-a" x1="0" y1="0" x2="0" y2="22" stroke-width="6" stroke-linecap="round"/></g>
    <g transform="translate(38,44)"><line class="zv-leg zv-leg-a" x1="0" y1="0" x2="0" y2="22" stroke-width="6" stroke-linecap="round"/></g>
    <ellipse cx="60" cy="36" rx="31" ry="13" stroke="none"/>
    <g transform="translate(74,44)"><line class="zv-leg zv-leg-b" x1="0" y1="0" x2="0" y2="22" stroke-width="6" stroke-linecap="round"/></g>
    <g transform="translate(48,44)"><line class="zv-leg zv-leg-b" x1="0" y1="0" x2="0" y2="22" stroke-width="6" stroke-linecap="round"/></g>
    <circle cx="96" cy="27" r="12" stroke="none"/>
    <polygon points="87,20 89,5 99,15" stroke="none"/>
    <polygon points="98,15 108,5 108,21" stroke="none"/>
  </g>
</svg>
"""

_BOOT_CSS = """
<style>
.zv-boot { position:fixed; inset:0; z-index:100000; display:flex; align-items:center; justify-content:center;
  background-color:#F6F2FF;
  background-image: radial-gradient(#DDD4FF 2.2px, transparent 2.7px), linear-gradient(160deg,#F6F2FF 0%,#FFF1EA 100%);
  background-size: 22px 22px, 100% 100%;
  font-family:'M PLUS Rounded 1c','Noto Sans JP',sans-serif; color:#2A2440; }
.zv-boot-inner { width:min(560px, 86vw); text-align:center; position:relative; }
.zv-logo { font-weight:800; font-size:30px; letter-spacing:.14em; background:linear-gradient(90deg,#7B5FFF,#FF6B4A);
  -webkit-background-clip:text; background-clip:text; color:transparent; }
.zv-logo small { display:block; font-size:12px; font-weight:700; letter-spacing:.3em; color:#74708C; -webkit-text-fill-color:#74708C; margin-top:6px; }
.zv-now { margin-top:46px; font-weight:800; font-size:15px; letter-spacing:.22em; color:#2A2440; }
.zv-now .zv-dots::after { content:""; animation:zvdots 1.4s steps(4,end) infinite; }
@keyframes zvdots { 0%{content:""} 25%{content:"."} 50%{content:".."} 75%{content:"..."} }
.zv-track { position:relative; margin-top:64px; height:22px; }
.zv-gauge { position:absolute; left:0; right:0; bottom:0; height:22px; border-radius:999px; background:#fff;
  border:3px solid #7B5FFF; box-shadow:0 6px 18px rgba(123,95,255,.22); overflow:hidden; }
.zv-gauge i { display:block; height:100%; border-radius:999px;
  background:repeating-linear-gradient(45deg,#FF9F1C 0 12px,#FF6B4A 12px 24px); background-size:34px 34px;
  animation: zvfill .8s cubic-bezier(.22,.8,.3,1) forwards, zvflow .9s linear infinite; }
@keyframes zvflow { from{background-position:0 0} to{background-position:34px 0} }
.zv-cat { position:absolute; bottom:21px; width:96px; height:56px; margin-left:-60px;
  animation: zvcat .8s cubic-bezier(.22,.8,.3,1) forwards; }
.zv-cat-svg { width:100%; height:100%; overflow:visible; animation:zvbob .34s ease-in-out infinite; filter:drop-shadow(0 2px 0 rgba(11,10,18,.15)); }
@keyframes zvbob { 0%,100%{transform:translateY(0)} 50%{transform:translateY(-3px)} }
.zv-leg { animation:zvleg .34s ease-in-out infinite; }
.zv-leg-a { animation-delay:0s; } .zv-leg-b { animation-delay:-.17s; }
@keyframes zvleg { 0%,100%{transform:rotate(38deg)} 50%{transform:rotate(-38deg)} }
.zv-tail { animation:zvtail .5s ease-in-out infinite alternate; transform-origin:0 0; }
@keyframes zvtail { from{transform:rotate(-8deg)} to{transform:rotate(10deg)} }
.zv-pct { margin-top:12px; text-align:right; font-weight:800; font-size:13px; color:#FF6B4A; }
.zv-stage { margin-top:6px; font-size:13px; font-weight:700; color:#74708C; text-align:center; }
.zv-tips { position:relative; height:44px; margin-top:34px; }
.zv-tip { position:absolute; left:0; right:0; padding:10px 14px; background:rgba(255,255,255,.75); border:2px dashed #CFC3FF;
  border-radius:14px; font-size:12.5px; opacity:0; animation:zvtip 12s infinite; }
.zv-tip:nth-child(2){ animation-delay:4s } .zv-tip:nth-child(3){ animation-delay:8s }
@keyframes zvtip { 0%{opacity:0;transform:translateY(6px)} 4%,30%{opacity:1;transform:none} 34%,100%{opacity:0} }
</style>
"""

_BOOT_TIPS = [
    "💡 TIPS：在庫推移グラフの青いオーラは、その日に在庫CSV取込があった印です",
    "💡 TIPS：タブは画面の上に固定されているので、どこからでもすぐ切り替えられます",
    "💡 TIPS：納品推奨数システムは、CSVエクスポート → インポートで入力内容を引き継げます",
]

_BOOT = {"ph": None, "pct": 0}


def _boot_render(pct: int, label: str):
    """読み込み画面を描画する。ゲージとネコは、前回の位置から今回の位置まで走って移動する。"""
    ph = _BOOT.get("ph")
    if ph is None:
        return
    prev = _BOOT.get("pct", 0)
    _BOOT["pct"] = pct
    anim_css = (
        "<style>"
        f"@keyframes zvfill{{from{{width:{prev}%}}to{{width:{pct}%}}}}"
        f"@keyframes zvcat{{from{{left:{prev}%}}to{{left:{pct}%}}}}"
        "</style>"
    )
    tips = "".join(f'<div class="zv-tip">{t}</div>' for t in _BOOT_TIPS)
    html_ = (
        _BOOT_CSS + anim_css +
        '<div class="zv-boot"><div class="zv-boot-inner">'
        '<div class="zv-logo">ZAIKO VIEWER<small>在庫ビューアー</small></div>'
        '<div class="zv-now">NOW LOADING<span class="zv-dots"></span></div>'
        '<div class="zv-track">'
        f'<div class="zv-cat">{_BOOT_CAT_SVG}</div>'
        '<div class="zv-gauge"><i></i></div></div>'
        f'<div class="zv-pct">{pct}%</div>'
        f'<div class="zv-stage">{html.escape(label)}</div>'
        f'<div class="zv-tips">{tips}</div>'
        '</div></div>'
    )
    # 先頭に改行や字下げがあるとMarkdownのコードブロック扱いになるため、行頭の空白を除去する
    html_ = "\n".join(line.strip() for line in html_.splitlines() if line.strip())
    ph.markdown(html_, unsafe_allow_html=True)


# ==========================
# 処理時間の計測（URLに ?debug=1 を付けた時だけ）
# ==========================
_PERF = {"rows": None, "t0": 0.0}


def _perf_enabled() -> bool:
    try:
        return st.query_params.get("debug", "") == "1"
    except Exception:
        return False


class perf:
    """with perf("ラベル"): ... の中の処理時間を記録する（計測オフの時は何もしない）。"""
    def __init__(self, label: str):
        self.label = label

    def __enter__(self):
        self.t = time.perf_counter()
        return self

    def __exit__(self, *exc):
        if _PERF["rows"] is not None:
            _PERF["rows"].append((self.label, time.perf_counter() - self.t))
        return False


def _render_perf_report():
    rows = _PERF["rows"]
    if rows is None:
        return
    total = time.perf_counter() - _PERF["t0"]
    with st.expander(f"⏱ 処理時間（デバッグ表示）：合計 {total:.2f} 秒", expanded=True):
        st.caption("Python側の計算時間です（ブラウザでの描画時間は含みません）。このまま画面のスクリーンショットを送ってください。")
        df = pd.DataFrame(
            [{"処理": label, "秒": round(sec, 2), "割合": f"{sec / total * 100:.0f}%" if total > 0 else ""} for label, sec in rows]
        )
        st.dataframe(df, hide_index=True, use_container_width=True)


def _boot_step(pct: int, label: str):
    _boot_render(pct, label)


def _boot_clear():
    ph = _BOOT.get("ph")
    if ph is not None:
        ph.empty()
    _BOOT["ph"] = None
    _BOOT["pct"] = 0


def main():
    """起動直後（このブラウザセッションで初回）だけ、ゲームのロード画面風の読み込み画面を出す。"""
    st.set_page_config(page_title="Tempostar 売上集計", layout="wide")
    if not st.session_state.get("_zv_booted"):
        st.session_state["_zv_booted"] = True
        # URLに検索条件が記録されている＝操作中に再起動（再接続）された場合は、猫の画面を出さずに静かに復元する
        restoring = False
        try:
            restoring = bool(st.query_params.get(_PERSIST_QP, ""))
        except Exception:
            pass
        if not restoring:
            _BOOT["ph"] = st.empty()
            _BOOT["pct"] = 0
            _boot_render(8, "起動しています…")
    if _perf_enabled():
        _PERF["rows"], _PERF["t0"] = [], time.perf_counter()
    else:
        _PERF["rows"] = None
    try:
        _main_impl()
    finally:
        _boot_clear()
        save_ui_state_to_url()
        _render_perf_report()


def _main_impl():
    inject_scroll_preserver()
    inject_tab_restorer()
    inject_restock_scroll_keeper()

    # ---------- CSV 一覧 ----------
    _boot_step(20, "在庫変動ログのファイルを確認中…")
    raw_paths = sorted(glob.glob("tempostar_stock_*.csv"))
    if not raw_paths:
        st.error("tempostar_stock_*.csv がありません。")
        return

    file_infos = []
    pat = re.compile(r"tempostar_stock_(\d{8})")

    for path in raw_paths:
        name = os.path.basename(path)
        m = pat.search(name)
        if m:
            d = datetime.strptime(m.group(1), "%Y%m%d").date()
            file_infos.append({"date": d, "path": path, "name": name})

    if not file_infos:
        st.error("tempostar_stock_YYYYMMDD.csv 形式のファイルがありません。")
        return

    all_dates = sorted({fi["date"] for fi in file_infos})
    min_date, max_date = min(all_dates), max(all_dates)

    # ---------- グラフ用：直近1年分の在庫推移データ（タブの絞り込みとは独立） ----------
    trend_start_date = max(min_date, (pd.Timestamp(max_date) - DateOffset(years=1)).date())
    trend_files = [fi for fi in file_infos if trend_start_date <= fi["date"] <= max_date]
    trend_paths = sorted(fi["path"] for fi in trend_files)
    _boot_step(40, "在庫の推移を読み込み・集計中…")
    with perf("共通：在庫推移・内訳の集計"):
        full_trend_map, full_event_map = get_stock_trend_and_event_maps(
            tuple((fi["path"], os.path.getmtime(fi["path"])) for fi in file_infos),
            trend_start_date.strftime("%Y%m%d"),
            STOCK_EVENT_MAP_VERSION,
        )
    trend_file_dates = [fi["date"].strftime("%Y-%m-%d") for fi in trend_files]

    # ---------- 楽天在庫（RMS 在庫API 2.0・非ブロッキング背景取得） ----------
    # 自動取得は「このブラウザセッションでまだ取得していない時（＝開いた直後やF5直後）」のみ。
    # それ以外は手動更新ボタンを押さない限り、取得済みの値をそのまま使い続ける。
    all_paths_for_rakuten = tuple(sorted(fi["path"] for fi in file_infos))
    _boot_step(62, "楽天・Amazonの在庫を確認中…")
    manual_refresh = st.session_state.pop("rakuten_force_refresh", False)
    need_session_fetch = not st.session_state.get("rakuten_session_fetched", False)
    st.session_state["rakuten_session_fetched"] = True

    with perf("共通：楽天在庫の確認"):
        if _rakuten_auth_header() is None:
            rakuten_stock_map, rakuten_errors, rakuten_fetched_at, rakuten_fetching = {}, [], None, False
        else:
            rakuten_pairs = get_rakuten_sku_pairs(all_paths_for_rakuten)
            rakuten_stock_map, rakuten_errors, rakuten_fetched_at, rakuten_fetching = get_rakuten_stock_state(
                rakuten_pairs, force=(manual_refresh or need_session_fetch)
            )

    # ---------- Amazon FBA在庫（SP-API） ----------
    # いったん停止中（取得自体を行わない）。FBA在庫は売上個数一覧タブで在庫補充レポートCSVから表示する。
    # 再開するときは get_amazon_fba_stock_state() の呼び出しを戻す。
    amazon_stock_map, amazon_errors, amazon_fetched_at, amazon_fetching = {}, [], None, False


    # ---------- 売上個数予想用：全期間の日別売上マップ（1回だけ計算） ----------
    _boot_step(80, "売上データを集計中…")
    with perf("共通：日別売上の集計"):
        all_sales_map = get_tempostar_sales_map(all_paths_for_rakuten)

    # ---------- 再起動前の検索条件を復元（ウィジェット作成・デフォルト設定より前に行う） ----------
    restore_ui_state_from_url(min_date, max_date)

    # ---------- 初期フィルタ（セッション） ----------
    default_forecast_start, default_forecast_end = default_forecast_range()

    default_start = max_date - timedelta(days=30)
    if default_start < min_date:
        default_start = min_date

    # フィルター入力値を session_state のフラットなキーで管理
    # （st.form 内で key= に渡すことで value= の上書き問題を回避）
    if "sku_applied" not in st.session_state:
        st.session_state["sku_applied"] = False
    if "restock_applied" not in st.session_state:
        st.session_state["restock_applied"] = True
    if "alert_applied" not in st.session_state:
        st.session_state["alert_applied"] = True

    # 売上個数タブ用デフォルト
    if "sku_keyword" not in st.session_state:
        st.session_state["sku_keyword"] = ""
    if "sku_start_date" not in st.session_state:
        st.session_state["sku_start_date"] = default_start
    if "sku_end_date" not in st.session_state:
        st.session_state["sku_end_date"] = max_date
    # 新しい日の在庫変動ログを取得したら（手動・自動とも）、集計期間の終了日を最新日にし、
    # 開始日も同じ日数だけ進める（期間の長さを保つ）。最後に見た最新日は URL にも記録して、再起動後も判定できるようにする。
    seen_max = st.session_state.get("sku_seen_max")
    if seen_max != max_date:
        cur_s, cur_e = st.session_state["sku_start_date"], st.session_state["sku_end_date"]
        if cur_e < max_date:
            span = max(cur_e - cur_s, timedelta(0))
            st.session_state["sku_end_date"] = max_date
            st.session_state["sku_start_date"] = max(min_date, max_date - span)
        st.session_state["sku_seen_max"] = max_date
    if "sku_min_sales" not in st.session_state:
        st.session_state["sku_min_sales"] = 0
    if "sku_forecast_start" not in st.session_state:
        st.session_state["sku_forecast_start"] = default_forecast_start
    if "sku_forecast_end" not in st.session_state:
        st.session_state["sku_forecast_end"] = default_forecast_end

    # 発注推奨タブ用デフォルト
    if "rs_keyword" not in st.session_state:
        st.session_state["rs_keyword"] = ""
    if "rs_min_sales" not in st.session_state:
        st.session_state["rs_min_sales"] = 0
    if "rs_months" not in st.session_state:
        st.session_state["rs_months"] = 1
    if "rs_target_days" not in st.session_state:
        st.session_state["rs_target_days"] = 30
    if "rs_max_stock" not in st.session_state:
        st.session_state["rs_max_stock"] = 999999
    if "rs_forecast_start" not in st.session_state:
        st.session_state["rs_forecast_start"] = default_forecast_start
    if "rs_forecast_end" not in st.session_state:
        st.session_state["rs_forecast_end"] = default_forecast_end

    # 在庫アラートタブ用デフォルト
    if "alert_keyword" not in st.session_state:
        st.session_state["alert_keyword"] = ""
    if "alert_months" not in st.session_state:
        st.session_state["alert_months"] = 1
    if "alert_days" not in st.session_state:
        st.session_state["alert_days"] = 14


    # ==========================
    # CSS
    # ==========================
    st.markdown(
        """
<style>
@import url('https://fonts.googleapis.com/css2?family=M+PLUS+Rounded+1c:wght@500;700;800&family=Noto+Sans+JP:wght@400;500;700&display=swap');

:root {
    --ink: #2A2440;
    --ink-soft: #74708C;
    --bg: #F5F4FF;
    --surface: #FFFFFF;
    --accent: #FF6B4A;       /* メインのポップカラー（タンジェリン） */
    --accent-soft: #FFE7DE;
    --violet: #7B5FFF;       /* サブアクセント */
    --violet-soft: #EDE9FF;
    --mint: #17B890;         /* 在庫あり／OK */
    --mint-soft: #DFF7EF;
    --sun: #FF9F1C;          /* 在庫少／注意 */
    --sun-soft: #FFF1DC;
    --coral: #FF4D6D;        /* 在庫切れ／危険 */
    --coral-soft: #FFE3E8;
}

/* ===== ページ全体 ===== */
[data-testid="stAppViewContainer"] {
    background-color: var(--bg);
    background-image: radial-gradient(#E3DBFF 2px, transparent 2.5px);
    background-size: 22px 22px;
    font-family: 'Noto Sans JP', sans-serif;
    color: var(--ink);
}
[data-testid="stHeader"] { background: #ffffff; border-bottom: 1px solid #e0e4ea; }

h1, h2, h3, h4,
.filter-card h3, .alert-filter-card h3,
.nav-group-label, .dropdown-item,
.metric-chip strong, .metric-chip-danger strong,
.alert-hero h2, .alert-metric-chip strong {
    font-family: 'M PLUS Rounded 1c', sans-serif;
}

/* ===== サイドパネル（フィルター列） ===== */
.filter-card {
    background: var(--surface);
    border: 2px solid var(--violet-soft);
    border-radius: 18px;
    padding: 20px 18px 24px 18px;
    margin-bottom: 16px;
    box-shadow: 0 4px 14px rgba(123,95,255,0.10);
}
.filter-card h3 {
    margin: 0 0 14px 0;
    font-size: 15px;
    font-weight: 700;
    color: var(--violet);
    letter-spacing: 0.01em;
}

/* ===== テーブル共通 ===== */
.sku-table {
    border-collapse: collapse;
    font-size: 13px;
    width: 100%;
    background: var(--surface);
    border-radius: 16px;
    overflow: hidden;
    box-shadow: 0 4px 16px rgba(42,36,64,0.08);
}
.sku-table th {
    background: var(--violet-soft);
    color: var(--violet);
    font-size: 12px;
    font-weight: 700;
    font-family: 'M PLUS Rounded 1c', sans-serif;
    letter-spacing: 0.03em;
    padding: 12px 10px;
    border-bottom: 2px solid #ffffff;
    white-space: nowrap;
}
.sku-table td {
    padding: 9px 10px;
    border-bottom: 1px solid #f1eefc;
    vertical-align: middle;
    color: var(--ink);
}
.sku-table tbody tr:hover { background: var(--accent-soft); }
.sku-table img { max-height: 64px; width: auto; display: block; margin: auto; border-radius: 8px; }

/* 列幅 */
.sku-table td:nth-child(1), .sku-table th:nth-child(1) { width: 76px; text-align: center; }
.sku-table td:nth-child(2), .sku-table th:nth-child(2),
.sku-table td:nth-child(3), .sku-table th:nth-child(3) { width: 120px; white-space: nowrap; }
.sku-table td:nth-child(4) {
    max-width: 380px;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}
.sku-table td:nth-child(5), .sku-table th:nth-child(5),
.sku-table td:nth-child(6), .sku-table th:nth-child(6) { width: 100px; }
.sku-table td:nth-child(7), .sku-table th:nth-child(7),
.sku-table td:nth-child(8), .sku-table th:nth-child(8),
.sku-table td:nth-child(9), .sku-table th:nth-child(9),
.sku-table td:nth-child(10), .sku-table th:nth-child(10) {
    width: 100px; text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums;
}

/* 数値強調 */
.sku-table td:nth-child(3)  { font-weight: 600; font-size: 13px; color: var(--ink); }
.sku-table td:nth-child(7),
.sku-table td:nth-child(8)  { font-weight: 700; font-size: 15px; color: var(--ink); }
.sku-table td:nth-child(9)  { font-weight: 700; font-size: 15px; }

/* 商品コードリンク */
.sku-table a { color: var(--violet); text-decoration: none; font-weight: 700; }
.sku-table a:hover { text-decoration: underline; }

/* ヘッダー固定 */
.sku-table thead th { position: sticky; top: 0; z-index: 2; }

/* 発注推奨バッジ */
@keyframes badge-pop {
    0%   { transform: scale(0.6); opacity: 0; }
    70%  { transform: scale(1.08); opacity: 1; }
    100% { transform: scale(1); }
}
.sku-table td .order-col {
    display: inline-block;
    font-family: 'M PLUS Rounded 1c', sans-serif;
    font-weight: 800;
    background: var(--accent-soft);
    color: var(--accent);
    padding: 3px 12px;
    border-radius: 20px;
    border: 2px solid #ffd9cc;
    font-size: 14px;
    min-width: 48px;
    text-align: center;
    animation: badge-pop 0.35s ease;
}

/* 在庫ステータスラベル */
.sku-table .stock-danger { color: var(--coral); font-size: 11px; font-weight: 700; }
.sku-table .stock-warn   { color: var(--sun); font-size: 11px; font-weight: 700; }

/* ===== タブ（画面上部固定＋ポップなピル型タブ） ===== */
/* Streamlit標準ヘッダーを非表示にして、タブの固定表示と被らないようにする */
[data-testid="stHeader"] {
    display: none;
}
/* 固定する2段のタブ（外側＋内側）の高さぶん、本文を下げる */
:root {
    --tabbar-outer-h: 56px;
    --tabbar-inner-h: 50px;
}
[data-testid="stMainBlockContainer"] {
    padding-top: calc(var(--tabbar-outer-h) + var(--tabbar-inner-h) + 18px) !important;
}

/* 大分類（外側）タブ：画面最上部に固定表示 */
[data-testid="stTabs"] [role="tablist"] {
    position: fixed;
    top: 0;
    left: 0;
    right: 0;
    z-index: 9999;
    height: var(--tabbar-outer-h);
    box-sizing: border-box;
    align-items: center;
    background: linear-gradient(90deg, #7B5FFF 0%, #B25FD8 45%, #FF6B4A 100%);
    box-shadow: 0 4px 14px rgba(42,36,64,0.18);
    padding: 0 3rem;
    gap: 6px;
}
/* 内側（機能）タブ：外側タブのすぐ下に、同じく固定表示 */
[data-testid="stTabs"] [role="tabpanel"] [role="tablist"],
[data-testid="stTabs"] [data-testid="stTabPanel"] [role="tablist"] {
    top: var(--tabbar-outer-h);
    z-index: 9998;
    height: var(--tabbar-inner-h);
    background: linear-gradient(90deg, #EDE9FF 0%, #FFE9E0 100%);
    box-shadow: 0 4px 12px rgba(42,36,64,0.08);
    border-top: 1px solid var(--violet-soft);
    border-bottom: 2px solid var(--violet-soft);
    margin: 0;
}

[data-testid="stTab"] {
    font-family: 'M PLUS Rounded 1c', sans-serif !important;
    border-radius: 999px !important;
    padding: 9px 22px !important;
    transition: background 0.15s ease, color 0.15s ease;
}
[data-testid="stTab"] p {
    font-size: 14px !important;
    font-weight: 700 !important;
}
/* 外側タブ（グラデーションの上）：白い文字、選択中は白いピル */
[data-testid="stTabs"] [role="tablist"] [data-testid="stTab"] p { color: rgba(255,255,255,0.88) !important; }
[data-testid="stTabs"] [role="tablist"] [data-testid="stTab"]:hover { background: rgba(255,255,255,0.20) !important; }
[data-testid="stTabs"] [role="tablist"] [data-testid="stTab"]:hover p { color: #ffffff !important; }
[data-testid="stTabs"] [role="tablist"] [data-testid="stTab"][aria-selected="true"] {
    background: #ffffff !important;
    box-shadow: 0 3px 10px rgba(42,36,64,0.18);
}
[data-testid="stTabs"] [role="tablist"] [data-testid="stTab"][aria-selected="true"] p { color: var(--violet) !important; }
/* 内側タブ（淡い背景の上）：濃い文字、選択中はオレンジのピル */
[data-testid="stTabs"] [role="tabpanel"] [role="tablist"] [data-testid="stTab"] p,
[data-testid="stTabs"] [data-testid="stTabPanel"] [role="tablist"] [data-testid="stTab"] p { color: var(--ink-soft) !important; }
[data-testid="stTabs"] [role="tabpanel"] [role="tablist"] [data-testid="stTab"]:hover,
[data-testid="stTabs"] [data-testid="stTabPanel"] [role="tablist"] [data-testid="stTab"]:hover { background: rgba(255,255,255,0.7) !important; }
[data-testid="stTabs"] [role="tabpanel"] [role="tablist"] [data-testid="stTab"]:hover p,
[data-testid="stTabs"] [data-testid="stTabPanel"] [role="tablist"] [data-testid="stTab"]:hover p { color: var(--violet) !important; }
[data-testid="stTabs"] [role="tabpanel"] [role="tablist"] [data-testid="stTab"][aria-selected="true"],
[data-testid="stTabs"] [data-testid="stTabPanel"] [role="tablist"] [data-testid="stTab"][aria-selected="true"] {
    background: var(--accent) !important;
    box-shadow: 0 3px 10px rgba(255,107,74,0.30);
}
[data-testid="stTabs"] [role="tabpanel"] [role="tablist"] [data-testid="stTab"][aria-selected="true"] p,
[data-testid="stTabs"] [data-testid="stTabPanel"] [role="tablist"] [data-testid="stTab"][aria-selected="true"] p { color: #ffffff !important; }
/* 選択中を示す下線は、ピルで分かるので非表示にする */
.react-aria-SelectionIndicator,
[data-baseweb="tab-highlight"] {
    display: none !important;
}

/* ===== ボタン操作などの再計算中：画面の一番上に細い光のバーを流す（画面は覆わない） ===== */
[data-testid="stStatusWidget"] { display: none !important; }
[data-testid="stElementContainer"]:has(.zv-topbar) { position: absolute; width: 0; height: 0; margin: 0; padding: 0; }
.zv-topbar {
    position: fixed; top: 0; left: 0; right: 0; height: 3px; z-index: 999999;
    display: none; overflow: hidden; pointer-events: none;
    background: rgba(123,95,255,0.12);
}
[data-testid="stApp"][data-test-script-state="running"] .zv-topbar,
[data-testid="stApp"]:has([data-testid="stStatusWidget"]) .zv-topbar {
    display: block;
    animation: zvbarfade .2s ease .3s both;   /* 一瞬で終わる処理では出さないよう、0.3秒待ってから表示 */
}
[data-testid="stApp"]:has(.zv-boot) .zv-topbar { display: none !important; }
@keyframes zvbarfade { from { opacity: 0; } to { opacity: 1; } }
.zv-topbar::before {
    content: ""; position: absolute; top: 0; bottom: 0; left: -40%; width: 40%;
    background: linear-gradient(90deg, rgba(123,95,255,0) 0%, #7B5FFF 30%, #FF6B4A 70%, rgba(255,159,28,0) 100%);
    box-shadow: 0 0 8px rgba(255,107,74,0.6);
    animation: zvbarflow 1.1s ease-in-out infinite;
}
@keyframes zvbarflow { 0% { left: -40%; } 100% { left: 100%; } }
@media (prefers-reduced-motion: reduce) { .zv-topbar::before { animation-duration: 2.4s; } }

/* Streamlit標準の「再計算中は古い表示を薄くする」動きを止める（画面は普通に見えたまま） */
[data-stale="true"], .stale-element {
    opacity: 1 !important; transition: none !important; filter: none !important;
}

/* ===== メトリクスバー ===== */
.metric-bar {
    display: flex;
    gap: 12px;
    margin-bottom: 14px;
    flex-wrap: wrap;
}
.metric-chip {
    background: var(--surface);
    border: 2px solid var(--violet-soft);
    border-radius: 999px;
    padding: 8px 18px;
    font-size: 13px;
    color: var(--ink-soft);
    box-shadow: 0 2px 8px rgba(123,95,255,0.08);
}
.metric-chip strong { color: var(--violet); font-size: 16px; margin-left: 4px; }

/* ===== 在庫下げチェックタブ：異常時に赤く強調するためのスタイル ===== */
.metric-chip-danger {
    background: var(--coral-soft);
    border: 2px solid #ffc3cf;
    border-radius: 999px;
    padding: 8px 18px;
    font-size: 13px;
    color: #a1354b;
    box-shadow: 0 2px 8px rgba(255,77,109,0.10);
}
.metric-chip-danger strong { color: var(--coral); font-size: 16px; margin-left: 4px; }
.stockcheck-error-banner {
    background: var(--coral-soft);
    border: 2px solid #ffc3cf;
    border-left: 8px solid var(--coral);
    border-radius: 16px;
    padding: 14px 18px;
    margin: 10px 0 16px 0;
    color: #a1354b;
    font-weight: 700;
    font-size: 14px;
}
.stockcheck-ok-banner {
    background: var(--mint-soft);
    border: 2px solid #b7ecd9;
    border-left: 8px solid var(--mint);
    border-radius: 16px;
    padding: 14px 18px;
    margin: 10px 0 16px 0;
    color: #12805f;
    font-weight: 700;
    font-size: 14px;
}

/* ===== 在庫アラートタブ専用スタイル（他タブと視覚的に区別するため） ===== */
.alert-hero {
    background: linear-gradient(135deg, var(--sun-soft) 0%, var(--accent-soft) 100%);
    border: 2px solid #ffd9a6;
    border-left: 8px solid var(--sun);
    border-radius: 18px;
    padding: 18px 22px;
    margin-bottom: 18px;
    box-shadow: 0 4px 14px rgba(255,159,28,0.14);
}
.alert-hero h2 {
    margin: 0 0 6px 0;
    font-size: 21px;
    font-weight: 800;
    color: #b2650a;
    letter-spacing: 0.01em;
}
.alert-hero p {
    margin: 0;
    font-size: 13px;
    color: #8a6a3f;
}
.alert-filter-card {
    background: #fffaf2;
    border: 2px solid #ffd9a6;
    border-radius: 18px;
    padding: 20px 18px 24px 18px;
    margin-bottom: 16px;
    box-shadow: 0 4px 14px rgba(255,159,28,0.10);
}
.alert-filter-card h3 {
    margin: 0 0 14px 0;
    font-size: 15px;
    font-weight: 700;
    color: #b2650a;
    letter-spacing: 0.01em;
}
.alert-metric-bar { display: flex; gap: 12px; margin-bottom: 14px; flex-wrap: wrap; }
.alert-metric-chip {
    background: var(--sun-soft);
    border: 2px solid #ffd9a6;
    border-radius: 999px;
    padding: 8px 18px;
    font-size: 13px;
    color: #8a6a3f;
    box-shadow: 0 2px 8px rgba(255,159,28,0.10);
}
.alert-metric-chip strong { color: #b2650a; font-size: 16px; margin-left: 4px; }
.alert-empty-ok {
    background: var(--mint-soft);
    border: 2px solid #b7ecd9;
    border-left: 8px solid var(--mint);
    border-radius: 18px;
    padding: 16px 20px;
    color: #12805f;
    font-weight: 600;
    margin-top: 8px;
}

/* ===== 検索欄・詳細条件・CSVアップロード欄：白いカードにして、背景の水玉から浮かせる ===== */
[data-testid="stForm"] {
    background: var(--surface) !important;
    border: 2px solid var(--violet-soft) !important;
    border-radius: 18px !important;
    box-shadow: 0 4px 14px rgba(123,95,255,0.10);
    padding: 18px 20px !important;
}
[data-testid="stExpander"] details {
    background: var(--surface) !important;
    border: 1.5px solid var(--violet-soft) !important;
    border-radius: 14px !important;
}
[data-testid="stExpander"] summary {
    background: #FAF9FF;
    border-radius: 14px;
}
[data-testid="stExpander"] details[open] summary {
    border-radius: 14px 14px 0 0;
    border-bottom: 1px solid var(--violet-soft);
}
[data-testid="stFileUploader"] {
    background: var(--surface);
    border: 2px solid var(--violet-soft);
    border-radius: 18px;
    padding: 12px 14px 14px 14px;
    box-shadow: 0 4px 14px rgba(123,95,255,0.10);
}

/* 楽天在庫の「📋 ログ」ボタンが「📋 ロ…」と切れないようにする */
[data-testid="stPopover"] button,
[data-testid="stPopoverButton"] {
    min-width: 110px !important;
    white-space: nowrap !important;
}
[data-testid="stPopover"] button p,
[data-testid="stPopoverButton"] p {
    overflow: visible !important;
    text-overflow: clip !important;
    white-space: nowrap !important;
}

/* ===== Streamlit標準ウィジェット ===== */
.stButton > button, .stDownloadButton > button {
    border-radius: 999px !important;
    border: 2px solid var(--violet-soft) !important;
    color: var(--violet) !important;
    font-weight: 700 !important;
    font-family: 'M PLUS Rounded 1c', sans-serif !important;
}
.stButton > button:hover, .stDownloadButton > button:hover {
    border-color: var(--accent) !important;
    color: var(--accent) !important;
    background: var(--accent-soft) !important;
}
[data-testid="stTextInput"] input,
[data-testid="stNumberInput"] input,
[data-testid="stDateInput"] input,
[data-baseweb="select"] > div {
    border-radius: 12px !important;
    border-color: var(--violet-soft) !important;
}
[data-testid="stFileUploaderDropzone"] {
    border-radius: 18px !important;
    border: 2px dashed var(--violet-soft) !important;
    background: #fbfaff !important;
}
[data-testid="stCheckbox"] label, [data-testid="stRadio"] label {
    font-family: 'M PLUS Rounded 1c', sans-serif;
}
</style>
""",
        unsafe_allow_html=True,
    )

    # 再計算中に画面の一番上へ出す細い光のバー（表示/非表示はCSS側で、スクリプトの実行状態に連動）
    st.markdown('<div class="zv-topbar"></div>', unsafe_allow_html=True)

        # ==========================
    # タブ（タブ名と中身を一致させる）
    # ==========================
    def render_restock_tab(file_infos, min_date, max_date, rakuten_stock_map, rakuten_fetching, rakuten_errors, rakuten_fetched_at, all_sales_map, amazon_stock_map, amazon_fetching, amazon_errors, amazon_fetched_at):
        # --- 発注推奨一覧タブ ---
        # 絞り込み条件は上部（キーワード常時表示＋詳細条件は開閉式）、一覧は画面幅いっぱい。
        # ZOZO・Amazonの在庫補充用CSVは売上個数一覧と共通。集計期間が1ヶ月の時だけ、
        # その販売数・在庫を発注推奨数の計算に加味し、列も表示する（それ以外は非表示）。

        # ---------- 他モールCSV（売上個数一覧・発注推奨一覧で共通。一番上に表示） ----------
        zozo_data, fba_data = render_shared_csv_uploaders("restock")

        # ---------- 絞り込み条件（上部） ----------
        cur_months = st.session_state.get("rs_months", 1)
        cur_target = st.session_state.get("rs_target_days", 30)
        detail_label = f"⚙️ 詳細条件（集計期間：直近{cur_months}ヶ月 ｜ 確保したい在庫：{cur_target}日分）"

        with st.form("restock_form"):
            k1, k2 = st.columns([5, 1])
            with k1:
                st.text_input(
                    "キーワード（商品コード / 商品基本コード / 商品名）",
                    key="rs_keyword",
                    placeholder="入力して Enter でも検索できます",
                )
            with k2:
                st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
                submit_restock = st.form_submit_button("🔎 この条件で表示", use_container_width=True)

            with st.expander(detail_label, expanded=True):
                # 売上個数・現在庫での絞り込みは、一覧の見出しの「▼」フィルターで行う
                d1, d3, d5, d6 = st.columns(4)
                with d1:
                    months_choices = [1, 2, 3, 4, 5, 6]
                    if st.session_state["rs_months"] not in months_choices:
                        st.session_state["rs_months"] = 1
                    st.selectbox("集計期間（直近◯ヶ月）", months_choices, key="rs_months")
                with d3:
                    st.number_input("確保したい在庫日数", min_value=1, max_value=365, key="rs_target_days")
                with d5:
                    st.date_input("売上個数予想 開始日", key="rs_forecast_start")
                with d6:
                    st.date_input("売上個数予想 終了日", key="rs_forecast_end")
                st.caption(
                    f"データ最終日：{max_date} ｜ 売上個数予想の期間のデフォルトは「去年の翌日から1ヶ月」 ｜ "
                    "ZOZO・Amazonは集計期間が1ヶ月の時だけ発注推奨数に加味します"
                )

        rc, _ = st.columns([3, 2])
        with rc:
            render_rakuten_refresh_control(
                rakuten_fetched_at, rakuten_fetching, rakuten_errors, key="restock"
            )

        if submit_restock:
            st.session_state["restock_applied"] = True

        # ---------- 一覧（画面幅いっぱい） ----------
        if not st.session_state["restock_applied"]:
            st.info("上で条件を設定して『この条件で表示』を押してください。")
            return

        keyword_r         = st.session_state["rs_keyword"]
        restock_months    = int(st.session_state["rs_months"])
        target_days       = int(st.session_state["rs_target_days"])
        forecast_start_r  = st.session_state["rs_forecast_start"]
        forecast_end_r    = st.session_state["rs_forecast_end"]
        forecast_map_r    = compute_forecast_map(all_sales_map, forecast_start_r, forecast_end_r)

        # ZOZO・Amazonを加味するのは、集計期間が1ヶ月の時だけ（CSVの販売数が直近30日のため）
        use_other = restock_months == 1
        zozo_on = bool(use_other and zozo_data)
        fba_on = bool(use_other and fba_data)

        end_r = max_date
        start_r = (pd.Timestamp(max_date) - pd.DateOffset(months=restock_months)).date()
        if start_r < min_date:
            start_r = min_date

        restock_files = [fi for fi in file_infos if start_r <= fi["date"] <= end_r]
        if not restock_files:
            st.warning(f"直近{restock_months}ヶ月（{start_r} ～ {end_r}）にCSVがありません。")
            return

        def _kw_filter(df):
            if not keyword_r:
                return df
            cond = False
            for col in ["商品コード", "商品基本コード", "商品名"]:
                if col in df.columns:
                    cond |= df[col].astype(str).str.contains(keyword_r, case=False, na=False)
            return df[cond]

        # --- 全SKUのベース（最新の商品情報・現在庫）。ZOZO・Amazonだけで売れている商品も拾えるようにする ---
        base = get_all_sku_snapshot([fi["path"] for fi in file_infos]).copy()
        if base.empty:
            st.error("Tempostar CSV から商品情報を読み取れませんでした。")
            return
        base["商品コード"] = base["商品コード"].astype(str).str.strip()
        all_codes = set(base["商品コード"])
        base = _kw_filter(base)

        # --- テンポスターの売上（集計期間内の受注取込） ---
        df_restock = load_tempostar_data([fi["path"] for fi in restock_files])
        if "更新理由" in df_restock.columns:
            df_sales_recent = df_restock[df_restock["更新理由"] == "受注取込"].copy()
        else:
            df_sales_recent = df_restock.copy()
        if "商品コード" in df_sales_recent.columns and "増減値" in df_sales_recent.columns:
            df_sales_recent["商品コード"] = df_sales_recent["商品コード"].astype(str).str.strip()
            ts_sales = (-df_sales_recent.groupby("商品コード")["増減値"].sum()).to_dict()
        else:
            ts_sales = {}

        # --- 前年同期間のテンポスター売上（集計期間をそのまま1年前にずらした期間） ---
        last_start_r = (pd.Timestamp(start_r) - DateOffset(years=1)).date()
        last_end_r = (pd.Timestamp(end_r) - DateOffset(years=1)).date()
        last_files_r = [fi for fi in file_infos if last_start_r <= fi["date"] <= last_end_r]
        ts_sales_last = {}
        if last_files_r:
            df_last_r = load_tempostar_data([fi["path"] for fi in last_files_r])
            if "更新理由" in df_last_r.columns:
                df_last_r = df_last_r[df_last_r["更新理由"] == "受注取込"]
            if {"商品コード", "増減値"}.issubset(df_last_r.columns):
                codes_last = df_last_r["商品コード"].astype(str).str.strip()
                ts_sales_last = (-df_last_r.groupby(codes_last)["増減値"].sum()).to_dict()

        sales_recent = base
        codes_r = sales_recent["商品コード"]
        sales_recent["売上個数合計"] = codes_r.map(ts_sales).fillna(0).astype(int).clip(lower=0)
        sales_recent["前年売上"] = prev_year_sales_values(
            codes_r, ts_sales_last, get_tempostar_stock_history_map([fi["path"] for fi in file_infos]),
            last_start_r, last_end_r,
        )
        sales_recent["現在庫"] = pd.to_numeric(sales_recent["現在庫"], errors="coerce").fillna(0).astype(int)

        # 楽天在庫（RMS 在庫API 2.0・リアルタイム取得）
        sales_recent["楽天在庫"] = codes_r.map(rakuten_stock_map)

        # ZOZO・Amazon（集計期間1ヶ月かつCSVがある時だけ）
        if zozo_on:
            sales_recent["ZOZO 30日販売"] = codes_r.map(zozo_data["sales30"])
            sales_recent["ZOZO在庫"] = codes_r.map(zozo_data["stock"])
        if fba_on:
            sales_recent["Amazon 30日販売"] = codes_r.map(fba_data["sales30"])
            sales_recent["Amazon FBA在庫"] = codes_r.map(fba_data["stock"])

        def _num(col):
            if col not in sales_recent.columns:
                return pd.Series(0, index=sales_recent.index)
            return pd.to_numeric(sales_recent[col], errors="coerce").fillna(0)

        # 売上個数予想（去年翌日を起点にした期間集計）
        sales_recent["売上個数予想"] = codes_r.map(forecast_map_r).fillna(0).astype(int)

        # --- 全体での1日あたり売上・在庫（表示している項目だけで計算） ---
        period_days = max((end_r - start_r).days + 1, 1)
        other_sales30 = _num("ZOZO 30日販売") + _num("Amazon 30日販売")
        daily_avg = sales_recent["売上個数合計"] / period_days + other_sales30 / 30
        total_stock = _num("現在庫") + _num("ZOZO在庫") + _num("Amazon FBA在庫")
        total_sales = sales_recent["売上個数合計"] + other_sales30   # 状態・一覧に出すかの判定用

        # 一覧に出す商品：期間中に売上がある商品（テンポスター・ZOZO・Amazonのいずれか）
        # （売上個数・現在庫での絞り込みは、一覧の見出しの「▼」フィルターで行う）
        keep = total_sales > 0

        # ZOZO・Amazonを加味している時は、テンポスター単体の売上を別列にして、
        # 「売上個数合計」はテンポスター＋ZOZO＋Amazonの合計にする
        if zozo_on or fba_on:
            sales_recent["テンポスター売上"] = sales_recent["売上個数合計"]
            sales_recent["売上個数合計"] = total_sales.round().astype(int)

        # 発注推奨数 ＝ 1日あたり売上 × 確保したい在庫日数 － 在庫
        diff = (daily_avg * target_days - total_stock).fillna(0)
        sales_recent["発注推奨数"] = diff.where(diff > 0, 0).round().astype(int)

        # 在庫残日数（在庫 ÷ 1日あたり売上）
        def _days_label(stock, avg):
            if stock <= 0:
                return "在庫切れ"
            if avg <= 0:
                return "実績なし"
            return f"{int(round(stock / avg))}日"
        sales_recent["在庫残日数"] = [_days_label(s, a) for s, a in zip(total_stock, daily_avg)]

        def _status(s, v):
            if s <= 0: return "🔴 在庫切れ"
            if s <= 10 or s < v: return "🟡 在庫少"
            return ""
        sales_recent["状態"] = [_status(s, v) for s, v in zip(total_stock, total_sales)]

        # 画像
        img_master = load_image_master()
        base_url = "https://image.rakuten.co.jp/hype/cabinet"

        def to_img_url(code):
            key = str(code).strip()
            rel = img_master.get(key, "")
            return (base_url + rel) if rel else ""

        sales_recent["画像"] = sales_recent["商品基本コード"].apply(to_img_url)

        restock_view = sales_recent[keep & (sales_recent["発注推奨数"] > 0)].copy()
        restock_view = restock_view.sort_values("発注推奨数", ascending=False)

        # --- 発注履歴：今日から1ヶ月以内に注文がある商品に「📦 10/15 注文済」を付ける ---
        # 発注履歴は商品基本コード単位のため、その基本コードのすべてのSKUに付く（一番新しい注文日を表示）
        hist_df, hist_err = load_order_history_sheet(
            ORDER_HISTORY_SPREADSHEET_ID, st.session_state.get("order_history_cache_bust", 0)
        )
        orders = parse_order_history(hist_df)
        today = datetime.now(timezone(timedelta(hours=9))).date()   # 日本時間の今日
        since = (pd.Timestamp(today) - pd.DateOffset(months=1)).date()
        ordered_map = latest_order_date_map(orders, since, today)
        if ordered_map and not restock_view.empty:
            base_codes = restock_view["商品基本コード"].astype(str).str.strip()
            def _with_order(status, base):
                d = ordered_map.get(base)
                if d is None:
                    return status
                return f"{status}｜📦 {d.month}/{d.day} 注文済"
            restock_view["状態"] = [_with_order(st_, b) for st_, b in zip(restock_view["状態"], base_codes)]

        if zozo_on or fba_on:
            parts_sales = ["テンポスター"] + (["ZOZO"] if zozo_on else []) + (["Amazon"] if fba_on else [])
            parts_stock = ["現在庫"] + (["ZOZO在庫"] if zozo_on else []) + (["FBA在庫"] if fba_on else [])
            st.info(
                f"発注目安：直近 1 ヶ月（{start_r} ～ {end_r}）の売上（{'＋'.join(parts_sales)}）と、"
                f"在庫（{'＋'.join(parts_stock)}）から計算 ｜ 目標在庫 {target_days} 日分"
            )
        else:
            st.info(f"発注目安：直近 {restock_months} ヶ月（{start_r} ～ {end_r}）の売上から計算 ｜ 目標在庫 {target_days} 日分")
        if (zozo_data or fba_data) and not use_other:
            st.caption(f"ℹ️ ZOZO・Amazonは集計期間が1ヶ月の時だけ加味します（今は{restock_months}ヶ月のため、項目と計算から外しています）。")

        if restock_view.empty:
            st.success("✅ 発注推奨の商品はありません。")
            return

        restock_columns = [
            {"key": "画像", "label": "画像", "type": "image"},
            {"key": "商品コード", "label": "商品コード", "type": "text"},
            {"key": "商品基本コード", "label": "商品基本コード", "type": "text"},
            {"key": "商品名", "label": "商品名", "type": "text"},
            {"key": "属性1名", "label": "属性1名", "type": "text"},
            {"key": "属性2名", "label": "属性2名", "type": "text"},
            {"key": "テンポスター売上", "label": "テンポスター売上", "type": "number"},
            {"key": "ZOZO 30日販売", "label": "ZOZO 30日販売", "type": "number"},
            {"key": "Amazon 30日販売", "label": "Amazon 30日販売", "type": "number"},
            {"key": "売上個数合計", "label": "売上個数合計", "type": "number", "emph": "violet"},
            {"key": "売上個数予想", "label": "売上個数予想", "type": "number"},
            {"key": "現在庫", "label": "現在庫", "type": "number", "emph": "blue"},
            {"key": "楽天在庫", "label": "楽天在庫", "type": "number"},
            {"key": "ZOZO在庫", "label": "ZOZO在庫", "type": "number"},
            {"key": "Amazon FBA在庫", "label": "Amazon FBA在庫", "type": "number"},
            {"key": "状態", "label": "状態", "type": "status"},
            {"key": "在庫残日数", "label": "在庫残日数", "type": "text"},
            {"key": "発注推奨数", "label": "発注推奨数", "type": "order"},
        ]
        restock_columns = [c for c in restock_columns if c["key"] in restock_view.columns]
        prev_target = "テンポスター売上" if "テンポスター売上" in restock_view.columns else "売上個数合計"
        restock_columns = [dict(c, sub="前年売上") if c["key"] == prev_target else c for c in restock_columns]
        df_view_r = restock_view[[c["key"] for c in restock_columns] + ["前年売上"]].copy()

        st.markdown(
            f'<div class="metric-bar">'
            f'<div class="metric-chip">抽出SKU数<strong>{len(df_view_r):,}</strong></div>'
            f'<div class="metric-chip">集計期間<strong>{start_r} ～ {end_r}</strong></div>'
            f'<div class="metric-chip">前年同期間<strong>{last_start_r} ～ {last_end_r}</strong></div>'
            f'<div class="metric-chip">売上個数予想の期間<strong>{forecast_start_r} ～ {forecast_end_r}</strong></div>'
            f'</div>',
            unsafe_allow_html=True,
        )

        if zozo_on or fba_on:
            note = other_csv_notes(zozo_data if zozo_on else None, fba_data if fba_on else None, all_codes)
            st.caption("📎 " + note + "　※ ZOZO・Amazonの販売数はCSVの直近30日の値です。")

        if not rakuten_stock_map and not rakuten_fetching:
            st.caption("ℹ️ 楽天在庫が空欄の場合は、`.streamlit/secrets.toml` に楽天APIの認証情報が未設定か、取得エラーが発生しています。")
        if hist_err:
            st.caption(f"ℹ️ 発注履歴を読み込めなかったため、注文済の表示はしていません（{hist_err}）")

        trend_map_r = filter_trend_map(full_trend_map, df_view_r["商品コード"])
        # グラフに発注履歴の注文日（属性・注文数）を重ねる
        sku_to_base_r = dict(zip(
            df_view_r["商品コード"].astype(str).str.strip(),
            restock_view.loc[df_view_r.index, "商品基本コード"].astype(str).str.strip(),
        ))
        event_map_r = add_order_events(
            filter_trend_map(full_event_map, df_view_r["商品コード"]), sku_to_base_r, orders, trend_file_dates
        )

        render_interactive_sku_table(
            df_view_r,
            trend_map_r,
            restock_columns,
            key="restock",
            event_map=event_map_r,
            file_dates=trend_file_dates,
            default_sort_key="発注推奨数",
            default_sort_dir="desc",
            page_size=100,
            auto_height=True,
        )

    def render_alert_tab(file_infos, min_date, max_date, rakuten_stock_map, rakuten_fetching, rakuten_errors, rakuten_fetched_at, amazon_stock_map, amazon_fetching, amazon_errors, amazon_fetched_at):
        # --- 在庫アラートタブ ---
        # 発注推奨一覧タブの絞り込み条件とは独立して、全SKUから在庫切れ間近の商品を拾う。
        st.markdown(
            '<div class="alert-hero">'
            '<h2>⚠️ 在庫アラート</h2>'
            '<p>在庫切れ・在庫切れ間近のSKUを一覧で確認できます。他のタブとは独立した絞り込み条件です。</p>'
            '</div>',
            unsafe_allow_html=True,
        )

        _filter_spacer_l, filter_col, _filter_spacer_r = st.columns([1, 2, 1])
        with filter_col:
            st.caption(f"データ最終日：{max_date}")

            with st.form("alert_form"):
                f1, f2, f3, f4 = st.columns([2, 1, 1, 1])
                with f1:
                    st.text_input(
                        "キーワード",
                        key="alert_keyword",
                    )
                with f2:
                    months_choices_a = [1, 2, 3, 4, 5, 6]
                    cur_months_a = st.session_state["alert_months"]
                    if cur_months_a not in months_choices_a:
                        cur_months_a = 1
                    st.selectbox(
                        "集計期間（直近◯ヶ月）",
                        months_choices_a,
                        index=months_choices_a.index(cur_months_a),
                        key="alert_months",
                    )
                with f3:
                    st.number_input(
                        "在庫残日数",
                        min_value=1,
                        max_value=365,
                        key="alert_days",
                    )
                with f4:
                    st.write("")
                    st.write("")
                    submit_alert = st.form_submit_button("🔎 この条件で表示", use_container_width=True)


        if submit_alert:
            st.session_state["alert_applied"] = True

        _results_spacer_l, results_col, _results_spacer_r = st.columns([1, 18, 1])
        with results_col:
            if not st.session_state.get("alert_applied"):
                st.info("上の条件を設定して『この条件で表示』を押してください。")
            else:
                keyword_a  = st.session_state["alert_keyword"]
                alert_months = int(st.session_state["alert_months"])
                alert_days   = int(st.session_state["alert_days"])

                end_a = max_date
                start_a = (pd.Timestamp(max_date) - pd.DateOffset(months=alert_months)).date()
                if start_a < min_date:
                    start_a = min_date

                alert_files = [fi for fi in file_infos if start_a <= fi["date"] <= end_a]
                if not alert_files:
                    st.warning(f"直近{alert_months}ヶ月（{start_a} ～ {end_a}）にCSVがありません。")
                else:
                    alert_paths = [fi["path"] for fi in alert_files]
                    df_alert = load_tempostar_data(alert_paths)

                    if keyword_a:
                        cond_a = False
                        for col in ["商品コード", "商品基本コード", "商品名"]:
                            if col in df_alert.columns:
                                cond_a |= df_alert[col].astype(str).str.contains(keyword_a, case=False, na=False)
                        df_alert = df_alert[cond_a]

                    # 在庫は全SKUを対象にするため、更新理由に関わらず全行から現在庫（テンポスター側）を取る
                    if "変動後" in df_alert.columns:
                        stock_group_a = (
                            df_alert.groupby("商品コード", dropna=False)["変動後"]
                            .last()
                            .reset_index()
                            .rename(columns={"変動後": "現在庫"})
                        )
                        stock_group_a["現在庫"] = (
                            pd.to_numeric(stock_group_a["現在庫"], errors="coerce").fillna(0).astype(int)
                        )
                    else:
                        stock_group_a = pd.DataFrame(columns=["商品コード", "現在庫"])

                    # 商品名等のマスタ情報は全行から取得（受注取込以外の行しかないSKUも拾えるように）
                    agg_master_a = {
                        "商品基本コード": "last",
                        "商品名": "last",
                        "属性1名": "last",
                        "属性2名": "last",
                    }
                    agg_master_a = {k: v for k, v in agg_master_a.items() if k in df_alert.columns}
                    master_a = (
                        df_alert.groupby("商品コード", dropna=False).agg(agg_master_a).reset_index()
                    )

                    # 売上個数合計は「受注取込」行のみから集計
                    if "更新理由" in df_alert.columns:
                        df_sales_a = df_alert[df_alert["更新理由"] == "受注取込"].copy()
                    else:
                        df_sales_a = df_alert.copy()

                    if not df_sales_a.empty and "増減値" in df_sales_a.columns:
                        sales_sum_a = (
                            df_sales_a.groupby("商品コード", dropna=False)["増減値"].sum()
                            .reset_index().rename(columns={"増減値": "増減値合計"})
                        )
                        sales_sum_a["売上個数合計"] = -sales_sum_a["増減値合計"]
                        sales_sum_a["売上個数合計"] = sales_sum_a["売上個数合計"].clip(lower=0).astype(int)
                    else:
                        sales_sum_a = pd.DataFrame(columns=["商品コード", "売上個数合計"])

                    alert_view = master_a.merge(stock_group_a, on="商品コード", how="left")
                    alert_view = alert_view.merge(sales_sum_a[["商品コード", "売上個数合計"]], on="商品コード", how="left")
                    alert_view["現在庫"] = pd.to_numeric(alert_view["現在庫"], errors="coerce").fillna(0).astype(int)
                    alert_view["売上個数合計"] = pd.to_numeric(alert_view["売上個数合計"], errors="coerce").fillna(0).astype(int)

                    # 楽天(リアルタイム)在庫があればそちらを優先し、無ければテンポスターの現在庫にフォールバックする
                    # （納品推奨数システムの「楽天リアルタイム在庫」と同じ考え方で、表示は1つの「現在庫」列に統合する）
                    rakuten_lookup_a = {}
                    if rakuten_stock_map:
                        rakuten_lookup_a = {str(k).strip(): v for k, v in rakuten_stock_map.items() if v is not None}

                    tempostar_stock_before_merge_a = alert_view.set_index(
                        alert_view["商品コード"].astype(str).str.strip()
                    )["現在庫"].to_dict()

                    def _merge_stock(row):
                        key = str(row["商品コード"]).strip()
                        if key in rakuten_lookup_a:
                            return rakuten_lookup_a[key]
                        return row["現在庫"]

                    alert_view["現在庫"] = alert_view.apply(_merge_stock, axis=1)
                    alert_view["現在庫"] = pd.to_numeric(alert_view["現在庫"], errors="coerce").fillna(0).astype(int)

                    fallback_count_a = sum(
                        1 for k in tempostar_stock_before_merge_a if k not in rakuten_lookup_a
                    )
                    stock_source_label_a = "楽天(リアルタイム)" if rakuten_lookup_a else "テンポスター(フォールバック)"

                    img_master_a = load_image_master()
                    base_url_a = "https://image.rakuten.co.jp/hype/cabinet"

                    def to_img_url_a(code):
                        key = str(code).strip()
                        rel = img_master_a.get(key, "")
                        return (base_url_a + rel) if rel else ""

                    alert_view["画像"] = alert_view["商品基本コード"].apply(to_img_url_a)

                    period_days_a = max((end_a - start_a).days + 1, 1)

                    def _alert_row(row):
                        days, label = compute_stock_days_remaining(
                            row["現在庫"], row["売上個数合計"], period_days_a
                        )
                        return pd.Series({"在庫残日数": label, "_days_num": days})

                    alert_calc = alert_view.apply(_alert_row, axis=1)
                    alert_view = pd.concat([alert_view, alert_calc], axis=1)

                    # アラート対象：現在庫が0以下、または在庫残日数が指定日数以内
                    is_out = alert_view["現在庫"] <= 0
                    is_low = alert_view["_days_num"].notna() & (alert_view["_days_num"] <= alert_days)
                    alert_view = alert_view[is_out | is_low].copy()

                    # 在庫切れSKUについては、実際に在庫が0になった日付をトレンド履歴から逆算する
                    # （直近1年分のトレンドデータを使うため、アラート集計期間より過去まで遡って判定できる）
                    trend_map_a = filter_trend_map(full_trend_map, alert_view["商品コード"])

                    def _find_zero_date(sku):
                        points = trend_map_a.get(str(sku).strip(), [])
                        zero_date = None
                        for p in reversed(points):
                            if p["value"] <= 0:
                                zero_date = p["date"]
                            else:
                                break
                        return zero_date

                    def _alert_message(row):
                        if row["現在庫"] <= 0:
                            zero_date = _find_zero_date(row["商品コード"])
                            if zero_date:
                                md = pd.to_datetime(zero_date).strftime("%m/%d")
                                return f"{md}に在庫が無くなりました"
                            return "在庫が無くなりました"
                        days = row["_days_num"]
                        if days is not None and days <= alert_days:
                            return f"{max(math.ceil(days), 1)}日以内に在庫が無くなりそうです"
                        return ""

                    def _alert_date(row):
                        if row["現在庫"] <= 0:
                            zero_date = _find_zero_date(row["商品コード"])
                            if zero_date:
                                return pd.to_datetime(zero_date).date()
                            return end_a  # トレンド履歴が無く特定できない場合のフォールバック
                        days = row["_days_num"]
                        if days is None:
                            return None
                        return end_a + pd.Timedelta(days=days)

                    st.markdown(
                        f'<div class="alert-metric-bar" style="margin-top:10px;">'
                        f'<div class="alert-metric-chip">🔎 アラート条件<strong style="font-size:13px;">'
                        f'現在庫が0以下、または直近{alert_months}ヶ月の売れ行きで在庫残{alert_days}日以内</strong></div>'
                        f'</div>',
                        unsafe_allow_html=True,
                    )

                    if alert_view.empty:
                        st.markdown(
                            '<div class="alert-empty-ok">✅ 対象の商品はありません。</div>',
                            unsafe_allow_html=True,
                        )
                    else:
                        alert_view["アラート"] = alert_view.apply(_alert_message, axis=1)
                        alert_view["予測在庫切れ日"] = alert_view.apply(_alert_date, axis=1)
                        alert_view = alert_view.sort_values(
                            by="_days_num", na_position="first"
                        )

                        display_cols_a = [
                            "画像", "商品コード", "商品基本コード", "商品名", "属性1名", "属性2名",
                            "売上個数合計", "現在庫",
                            "予測在庫切れ日", "アラート",
                        ]
                        display_cols_a = [c for c in display_cols_a if c in alert_view.columns]
                        df_view_a = alert_view[display_cols_a].copy()

                        st.markdown(
                            f'<div class="alert-metric-bar">'
                            f'<div class="alert-metric-chip">対象SKU数<strong>{len(df_view_a):,}</strong></div>'
                            f'<div class="alert-metric-chip">集計期間<strong>{start_a} ～ {end_a}</strong></div>'
                            f'<div class="alert-metric-chip">指定日数<strong>{alert_days}日以内</strong></div>'
                            f'</div>',
                            unsafe_allow_html=True,
                        )

                        alert_columns = [
                            {"key": "画像", "label": "画像", "type": "image"},
                            {"key": "商品コード", "label": "商品コード", "type": "text"},
                            {"key": "商品基本コード", "label": "商品基本コード", "type": "text"},
                            {"key": "商品名", "label": "商品名", "type": "text"},
                            {"key": "属性1名", "label": "属性1名", "type": "text"},
                            {"key": "属性2名", "label": "属性2名", "type": "text"},
                            {"key": "売上個数合計", "label": "売上個数合計", "type": "number"},
                            {"key": "現在庫", "label": "現在庫", "type": "number"},
                            {"key": "予測在庫切れ日", "label": "予測在庫切れ日", "type": "text"},
                            {"key": "アラート", "label": "アラート", "type": "alert"},
                        ]
                        alert_columns = [c for c in alert_columns if c["key"] in df_view_a.columns]

                        if "予測在庫切れ日" in df_view_a.columns:
                            df_view_a["予測在庫切れ日"] = df_view_a["予測在庫切れ日"].apply(
                                lambda d: d.strftime("%Y-%m-%d") if pd.notnull(d) else ""
                            )

                        render_interactive_sku_table(
                            df_view_a,
                            trend_map_a,
                            alert_columns,
                            key="alert",
                            event_map=filter_trend_map(full_event_map, df_view_a["商品コード"]),
                            file_dates=trend_file_dates,
                            default_sort_key="現在庫",
                            default_sort_dir="asc",
                            page_size=100,
                            auto_height=True,
                        )

    def render_sales_tab(file_infos, min_date, max_date, rakuten_stock_map, rakuten_fetching, rakuten_errors, rakuten_fetched_at, all_sales_map, amazon_stock_map, amazon_fetching, amazon_errors, amazon_fetched_at):
        # --- 売上個数一覧タブ ---
        # 絞り込み条件は上部に横並びで置き、一覧は画面幅いっぱいに表示する（列を見やすくするため）

        # ---------- 他モールCSV（売上個数一覧・発注推奨一覧で共通。一番上に表示） ----------
        zozo_data, fba_data = render_shared_csv_uploaders("sales")

        # ---------- 絞り込み条件（上部） ----------
        # キーワードと検索ボタンは常に表示し、それ以外は「⚙️ 詳細条件」の中に開閉式でまとめる。
        # 閉じていても分かるよう、詳細条件の見出しに現在の集計期間を表示する。
        cur_start = st.session_state.get("sku_start_date")
        cur_end = st.session_state.get("sku_end_date")
        detail_label = f"⚙️ 詳細条件（集計期間：{cur_start} ～ {cur_end}）"

        with st.form("sku_form"):
            k1, k2 = st.columns([5, 1])
            with k1:
                st.text_input(
                    "キーワード（商品コード / 商品基本コード / 商品名）",
                    key="sku_keyword",
                    placeholder="入力して Enter でも検索できます",
                )
            with k2:
                st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
                submit_sku = st.form_submit_button("🔎 この条件で表示", use_container_width=True)

            with st.expander(detail_label, expanded=True):
                # 今年売上での絞り込みは、一覧の見出しの「▼」フィルターで行う
                d1, d2, d4, d5 = st.columns(4)
                with d1:
                    st.date_input("開始日", key="sku_start_date", min_value=min_date, max_value=max_date)
                with d2:
                    st.date_input("終了日", key="sku_end_date", min_value=min_date, max_value=max_date)
                with d4:
                    st.date_input("売上個数予想 開始日", key="sku_forecast_start")
                with d5:
                    st.date_input("売上個数予想 終了日", key="sku_forecast_end")
                st.caption(
                    f"データ期間：{min_date} ～ {max_date} ｜ 売上個数予想の期間のデフォルトは「去年の翌日から1ヶ月」"
                )

        rc, _gap, dlc = st.columns([3, 1, 1])
        with rc:
            render_rakuten_refresh_control(
                rakuten_fetched_at, rakuten_fetching, rakuten_errors, key="sales"
            )
        with dlc:
            # CSVダウンロード：押すとポップアップで期間を設定して書き出す（検索の期間とは別）
            if st.button("📥 CSVダウンロード", use_container_width=True, key="sales_csv_open"):
                st.session_state.pop("sales_csv_result", None)
                if _sales_csv_dialog is not None:
                    _sales_csv_dialog(file_infos, min_date, max_date)
                else:
                    st.session_state["sales_csv_inline"] = True
        if _sales_csv_dialog is None and st.session_state.get("sales_csv_inline"):
            with st.container(border=True):
                _sales_csv_dialog_body(file_infos, min_date, max_date)

        if submit_sku:
            # 開始・終了日の順序を自動補正
            if st.session_state["sku_start_date"] > st.session_state["sku_end_date"]:
                st.session_state["sku_start_date"], st.session_state["sku_end_date"] = (
                    st.session_state["sku_end_date"], st.session_state["sku_start_date"]
                )
            st.session_state["sku_applied"] = True

        # ---------- 一覧（画面幅いっぱい） ----------
        if not st.session_state["sku_applied"]:
            st.info("上で条件を設定して『この条件で表示』を押してください。")
            return

        start_date     = st.session_state["sku_start_date"]
        end_date       = st.session_state["sku_end_date"]
        keyword        = st.session_state["sku_keyword"]
        forecast_start_s = st.session_state["sku_forecast_start"]
        forecast_end_s   = st.session_state["sku_forecast_end"]
        forecast_map_s   = compute_forecast_map(all_sales_map, forecast_start_s, forecast_end_s)

        # 今年ファイル
        main_files = [fi for fi in file_infos if start_date <= fi["date"] <= end_date]
        if not main_files:
            st.error("選択範囲のCSVがありません。")
            return

        main_paths = [fi["path"] for fi in main_files]
        df_main = load_tempostar_data(main_paths)

        # SKU正規化
        if "商品コード" in df_main.columns:
            df_main["商品コード"] = df_main["商品コード"].astype(str).str.strip()

        # 昨年同期間ファイル
        last_start = (pd.Timestamp(start_date) - DateOffset(years=1)).date()
        last_end = (pd.Timestamp(end_date) - DateOffset(years=1)).date()
        last_files = [fi for fi in file_infos if last_start <= fi["date"] <= last_end]

        df_last = None
        if last_files:
            last_paths = [fi["path"] for fi in last_files]
            df_last = load_tempostar_data(last_paths)
            if "商品コード" in df_last.columns:
                df_last["商品コード"] = df_last["商品コード"].astype(str).str.strip()

        # ---- デバッグ表示 ----
        st.caption(
            f"集計期間：{start_date} ～ {end_date} ｜ 昨年同期間：{last_start} ～ {last_end} ｜ "
            f"今年CSV件数：{len(main_files)} ｜ 昨年CSV件数：{len(last_files)}"
        )
        if len(last_files) == 0:
            st.warning("昨年同期間のCSVが見つかりません。tempostar_stock_YYYYMMDD.csv の昨年分も同じフォルダに必要です。")

        # キーワード絞り込み（今年）
        if keyword:
            cond = False
            for col in ["商品コード", "商品基本コード", "商品名"]:
                if col in df_main.columns:
                    cond |= df_main[col].astype(str).str.contains(keyword, case=False, na=False)
            df_main = df_main[cond]

        # キーワード絞り込み（昨年）
        if df_last is not None and keyword:
            cond_last = False
            for col in ["商品コード", "商品基本コード", "商品名"]:
                if col in df_last.columns:
                    cond_last |= df_last[col].astype(str).str.contains(keyword, case=False, na=False)
            df_last = df_last[cond_last]

        required = {"商品コード", "商品基本コード", "増減値"}
        if not required.issubset(df_main.columns):
            st.error("Tempostar CSV に『商品コード』『商品基本コード』『増減値』が必要です。")
            return

        # --- 全SKUのベース（売上が0件のSKUや、期間内に動きが無い商品も含める）---
        all_paths_for_snapshot = [fi["path"] for fi in file_infos]
        sales_grouped = get_all_sku_snapshot(all_paths_for_snapshot).copy()

        if sales_grouped.empty:
            st.error("Tempostar CSV から商品情報を読み取れませんでした。")
            return

        # 他モールCSVの「テンポスターに無い商品コード」の件数を数えるため、絞り込み前の全SKUを控えておく
        all_codes = set(sales_grouped["商品コード"].astype(str).str.strip())

        # キーワード絞り込み（全SKUベース側にも適用）
        if keyword:
            cond_base = False
            for col in ["商品コード", "商品基本コード", "商品名"]:
                if col in sales_grouped.columns:
                    cond_base |= sales_grouped[col].astype(str).str.contains(keyword, case=False, na=False)
            sales_grouped = sales_grouped[cond_base]

        # --- 売上集計（今年）---
        if "更新理由" in df_main.columns:
            df_sales_main = df_main[df_main["更新理由"].astype(str).str.contains("受注取込", na=False)].copy()
        else:
            df_sales_main = df_main.copy()

        sales_sum_main = (
            df_sales_main.groupby("商品コード", dropna=False)["増減値"]
            .sum()
            .reset_index()
            .rename(columns={"増減値": "増減値合計"})
        )
        sales_grouped = sales_grouped.merge(sales_sum_main, on="商品コード", how="left")
        sales_grouped["増減値合計"] = sales_grouped["増減値合計"].fillna(0)
        sales_grouped["売上個数合計"] = (-sales_grouped["増減値合計"]).astype(int)

        # --- 売上集計（昨年）---
        if df_last is not None and {"商品コード", "増減値"}.issubset(df_last.columns):
            if "更新理由" in df_last.columns:
                df_sales_last = df_last[
                    df_last["更新理由"].astype(str).str.contains("受注取込", na=False)
                ].copy()
            else:
                df_sales_last = df_last.copy()

            df_sales_last["商品コード"] = df_sales_last["商品コード"].astype(str).str.strip()

            last_grouped = (
                df_sales_last.groupby("商品コード", dropna=False)["増減値"]
                .sum()
                .reset_index()
            )
            last_grouped["昨年売上個数"] = -last_grouped["増減値"]
            last_grouped = last_grouped.drop(columns=["増減値"])

            sales_grouped = sales_grouped.merge(last_grouped, on="商品コード", how="left")

        sales_grouped["昨年売上個数"] = (
            pd.to_numeric(
                sales_grouped["昨年売上個数"]
                if "昨年売上個数" in sales_grouped.columns
                else pd.Series(0, index=sales_grouped.index),
                errors="coerce"
            )
            .fillna(0)
            .astype(int)
        )

        sales_grouped["現在庫"] = (
            pd.to_numeric(sales_grouped["現在庫"], errors="coerce")
            .fillna(0)
            .astype(int)
        )

        codes_s = sales_grouped["商品コード"].astype(str).str.strip()

        # 楽天在庫（RMS 在庫API 2.0・リアルタイム取得）
        sales_grouped["楽天在庫"] = codes_s.map(rakuten_stock_map)

        # ZOZO（在庫日報CSV）：アップロードされている時だけ
        # ※ テンポスターの受注取込にZOZOの注文は含まれないため、今年売上とは別の列で表示する
        if zozo_data:
            sales_grouped["ZOZO 30日販売"] = codes_s.map(zozo_data["sales30"])
            sales_grouped["ZOZO在庫"] = codes_s.map(zozo_data["stock"])

        # Amazon（在庫補充レポートCSV）：アップロードされている時だけ
        if fba_data:
            sales_grouped["Amazon 30日販売"] = codes_s.map(fba_data["sales30"])
            sales_grouped["Amazon FBA在庫"] = codes_s.map(fba_data["stock"])

        # 売上個数予想（去年翌日を起点にした期間集計）
        sales_grouped["売上個数予想"] = codes_s.map(forecast_map_s).fillna(0).astype(int)


        sales_grouped = sales_grouped.sort_values("売上個数合計", ascending=False)

        # 画像列（URL形式で直接返す）
        img_master = load_image_master()
        base_url = "https://image.rakuten.co.jp/hype/cabinet"

        def to_img_url_s(code):
            key = str(code).strip()
            rel = img_master.get(key, "")
            return (base_url + rel) if rel else ""

        sales_grouped["画像"] = sales_grouped["商品基本コード"].apply(to_img_url_s)

        # 今年・前年を別列で保持
        sales_grouped["今年売上"] = sales_grouped["売上個数合計"].astype(int)
        sales_grouped["前年売上"] = prev_year_sales_values(
            sales_grouped["商品コード"].astype(str).str.strip(),
            dict(zip(sales_grouped["商品コード"].astype(str).str.strip(), sales_grouped["昨年売上個数"].astype(int))),
            get_tempostar_stock_history_map(all_paths_for_snapshot),
            last_start, last_end,
        )

        # 不要列を落とす
        sales_grouped = sales_grouped.drop(
            columns=["売上個数合計", "昨年売上個数", "増減値合計",
                     "指定日売上個数(昨年売上個数)"], errors="ignore"
        )

        # 列の並び：商品情報 → 販売数（テンポスター → 他モール → 予想） → 在庫（テンポスター → 各モール）
        sales_columns = [
            {"key": "画像", "label": "画像", "type": "image"},
            {"key": "商品コード", "label": "商品コード", "type": "text"},
            {"key": "商品基本コード", "label": "商品基本コード", "type": "text"},
            {"key": "商品名", "label": "商品名", "type": "text"},
            {"key": "属性1名", "label": "属性1名", "type": "text"},
            {"key": "属性2名", "label": "属性2名", "type": "text"},
            {"key": "今年売上", "label": "今年売上", "type": "number", "emph": "violet", "sub": "前年売上"},
            {"key": "ZOZO 30日販売", "label": "ZOZO 30日販売", "type": "number"},
            {"key": "Amazon 30日販売", "label": "Amazon 30日販売", "type": "number"},
            {"key": "売上個数予想", "label": "売上個数予想", "type": "number"},
            {"key": "現在庫", "label": "現在庫", "type": "number", "emph": "blue"},
            {"key": "楽天在庫", "label": "楽天在庫", "type": "number"},
            {"key": "ZOZO在庫", "label": "ZOZO在庫", "type": "number"},
            {"key": "Amazon FBA在庫", "label": "Amazon FBA在庫", "type": "number"},
        ]
        sales_columns = [c for c in sales_columns if c["key"] in sales_grouped.columns]
        df_view = sales_grouped[[c["key"] for c in sales_columns] + ["前年売上"]]

        chips = [
            f'<div class="metric-chip">SKU数<strong>{len(df_view):,}</strong></div>',
            f'<div class="metric-chip">集計期間<strong>{start_date} ～ {end_date}</strong></div>',
            f'<div class="metric-chip">売上個数予想の期間<strong>{forecast_start_s} ～ {forecast_end_s}</strong></div>',
        ]
        st.markdown(f'<div class="metric-bar">{"".join(chips)}</div>', unsafe_allow_html=True)

        # 他モールCSVの取り込み状況（紐付けできなかった件数など）
        notes_text = other_csv_notes(zozo_data, fba_data, all_codes)
        if notes_text:
            st.caption(
                "📎 " + notes_text +
                "　※ ZOZO・Amazonの販売数はCSVの直近30日の値です（上の集計期間とは別）。"
            )

        if not rakuten_stock_map and not rakuten_fetching:
            st.caption("ℹ️ 楽天在庫が空欄の場合は、`.streamlit/secrets.toml` に楽天APIの認証情報が未設定か、取得エラーが発生しています。")

        trend_map_s = filter_trend_map(full_trend_map, df_view["商品コード"])
        # グラフに発注履歴の注文日（属性・注文数）を重ねる（発注推奨一覧と同じ）
        orders_s, _ = load_order_history_orders()
        event_map_s = add_order_events(
            filter_trend_map(full_event_map, df_view["商品コード"]),
            dict(zip(df_view["商品コード"].astype(str).str.strip(), df_view["商品基本コード"].astype(str).str.strip())),
            orders_s, trend_file_dates,
        )

        render_interactive_sku_table(
            df_view,
            trend_map_s,
            sales_columns,
            key="sales",
            event_map=event_map_s,
            file_dates=trend_file_dates,
            default_sort_key="今年売上",
            default_sort_dir="desc",
            page_size=100,
            auto_height=True,
        )

        # --------------------------------------------------
        # タブ2：在庫少商品（発注目安）
        # --------------------------------------------------

    def render_delivery_tab(file_infos, rakuten_stock_map, rakuten_errors, rakuten_fetching, rakuten_fetched_at):
        # --- 納品推奨数システム（HTMLツール埋め込み＋テンポスター在庫連携）---
        html_path = "納品推奨数システムv5.html"
        if not os.path.exists(html_path):
            st.error(
                f"『{html_path}』が見つかりません。app.py と同じフォルダに配置してください。"
            )
            return

        render_rakuten_refresh_control(
            rakuten_fetched_at, rakuten_fetching, rakuten_errors, key="delivery"
        )

        # 月初の在庫日報の蓄積（保存欄・取扱終了の受け取り）
        with perf("　ZOZO内訳：月初の在庫日報の蓄積"):
            zozo_archive, zozo_discontinued = render_zozo_daily_archive_controls()

        sku_master = load_sku_master()
        all_paths = [fi["path"] for fi in file_infos]
        sales_map = get_tempostar_sales_map(all_paths)
        tempostar_stock_map = get_tempostar_stock_map(all_paths)
        with perf("　ZOZO内訳：日別在庫履歴"):
            stock_history_map = get_tempostar_stock_history_map(all_paths)

        # 売上個数予想（発注推奨一覧タブと同じ期間設定を流用。デフォルトは去年翌日から1ヶ月）
        forecast_default_start, forecast_default_end = default_forecast_range()
        forecast_start_d = st.session_state.get("rs_forecast_start", forecast_default_start)
        forecast_end_d = st.session_state.get("rs_forecast_end", forecast_default_end)
        forecast_map_d = compute_forecast_map(sales_map, forecast_start_d, forecast_end_d)

        if rakuten_stock_map:
            # SKUごとに楽天在庫を優先し、楽天側にデータがないSKUだけテンポスター在庫で補完する
            stock_map = dict(tempostar_stock_map)
            stock_map.update(rakuten_stock_map)
            fallback_count = len(set(tempostar_stock_map) - set(rakuten_stock_map))
            stock_source_label = "楽天(リアルタイム)"
            if fallback_count > 0:
                st.caption(
                    f"ℹ️ 楽天側に在庫データがない{fallback_count}SKUは、テンポスターの在庫で補完しています。"
                )
        else:
            stock_map = tempostar_stock_map
            stock_source_label = "テンポスター(フォールバック)"
            if rakuten_fetching:
                st.info("📦 楽天在庫を裏で取得中です。取得完了までテンポスターの在庫データで表示しています。")
            elif rakuten_errors:
                st.warning(
                    "楽天在庫の取得に失敗したため、テンポスターの在庫データで表示しています。"
                    f"（エラー: {rakuten_errors[0]}）"
                )
            elif _rakuten_auth_header() is None:
                st.info(
                    "楽天APIの認証情報（`.streamlit/secrets.toml`）が未設定のため、"
                    "テンポスターの在庫データで表示しています。"
                )

        if not sku_master:
            st.warning(
                "『SKUマスター』フォルダにCSV（列名: CS品番, SKU）が見つからないため、"
                "在庫連携なしで表示します。"
            )

        # 在庫推移グラフ用（テンポスター機能のグラフと同じ内容）：
        # 日ごとの内訳（直近1年）・CSVのある日・発注履歴の注文日。SKUマスターにあるSKUだけに絞って軽くする
        zozo_skus = {str(d.get("sku", "")).strip() for d in sku_master if d.get("sku")}
        all_file_dates = sorted(fi["date"].strftime("%Y-%m-%d") for fi in file_infos)
        stock_events = {k: v for k, v in full_event_map.items() if k in zozo_skus}
        with perf("　ZOZO内訳：発注履歴の注文日"):
            order_events = {k: v for k, v in build_order_events_all(all_paths, all_file_dates).items() if k in zozo_skus}
        stock_events_json = json.dumps(stock_events, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        order_events_json = json.dumps(order_events, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        zozo_archive_json = json.dumps(zozo_archive, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

        with open(html_path, "r", encoding="utf-8") as f:
            html_content = f.read()

        injected_script = (
            "<script>"
            f"window.__SKU_MASTER__ = {json.dumps(sku_master, ensure_ascii=False)};"
            f"window.__TEMPOSTAR_STOCK__ = {json.dumps(stock_map, ensure_ascii=False)};"
            f"window.__STOCK_SOURCE_LABEL__ = {json.dumps(stock_source_label, ensure_ascii=False)};"
            f"window.__TEMPOSTAR_SALES__ = {json.dumps(sales_map, ensure_ascii=False)};"
            f"window.__STOCK_HISTORY__ = {json.dumps(stock_history_map, ensure_ascii=False)};"
            f"window.__FORECAST_SALES__ = {json.dumps(forecast_map_d, ensure_ascii=False)};"
            f"window.__STOCK_EVENTS__ = {stock_events_json};"
            f"window.__FILE_DATES__ = {json.dumps(all_file_dates)};"
            f"window.__ORDER_EVENTS__ = {order_events_json};"
            f"window.__ZOZO_ARCHIVE__ = {zozo_archive_json};"
            f"window.__ZOZO_DISCONTINUED__ = {json.dumps(zozo_discontinued, ensure_ascii=False)};"
            "</script>"
        )
        # 本体スクリプトが動く前に注入データを読み込ませるため、<script>タグの直前に挿入
        html_content = html_content.replace("<script>", injected_script + "<script>", 1)

        st.caption(
            f"在庫データソース：{stock_source_label} ｜ SKUマスター {len(sku_master)}件 ｜ "
            f"在庫データ {len(stock_map)}SKU分 ｜ "
            f"売上データ {len(sales_map)}SKU分（期間は画面上部で指定可） ｜ "
            f"売上個数予想：{forecast_start_d} ～ {forecast_end_d}"
        )
        # 固定height + scrolling=False だと、内容が高さを超えたときに
        # 下側が完全に見切れて（スクロールしても）復帰できなくなるため、
        # コンテンツの高さに自動追従する st.iframe（対応していれば）を使う。
        # 未対応の古いStreamlitでは、フォールバックとして高さに余裕を持たせたcomponents.htmlを使う。
        if hasattr(st, "iframe"):
            st.iframe(html_content, height="content", width="stretch")
        else:
            components.html(html_content, height=2600, scrolling=True)

    def render_stock_check_tab():
        # --- 在庫下げチェックタブ（HTML/JS埋め込み） ---
        # ファイルアップロード・ユーザー選択・集計・表示まで全てブラウザ内で完結させ、
        # SKUマスターだけサーバー側から自動注入する。
        html_path = "在庫下げチェック.html"
        if not os.path.exists(html_path):
            st.error(
                f"『{html_path}』が見つかりません。app.py と同じフォルダに配置してください。"
            )
            return

        sku_master = load_sku_master()
        if not sku_master:
            st.warning(
                "『SKUマスター』フォルダにCSV（列名: CS品番, SKU）が見つからないため、"
                "在庫下げチェックを実行できません。"
            )

        with open(html_path, "r", encoding="utf-8") as f:
            html_content = f.read()

        injected_script = (
            "<script>"
            f"window.__SKU_MASTER__ = {json.dumps(sku_master, ensure_ascii=False)};"
            "</script>"
        )
        # 本体スクリプトが動く前に注入データを読み込ませるため、<head>の直後に挿入
        html_content = html_content.replace("<head>", "<head>" + injected_script, 1)

        if hasattr(st, "iframe"):
            st.iframe(html_content, height="content", width="stretch")
        else:
            components.html(html_content, height=2600, scrolling=True)

    # ---------- タブ構成：大分類（テンポスター／ZOZO）→ 各機能タブ ----------
    _boot_step(92, "画面を組み立て中…")
    tab_group_tempostar, tab_group_zozo, tab_group_amazon, tab_group_nefuda, tab_group_sage, tab_group_fetch = st.tabs(
        ["🏬 テンポスター機能", "📦 ZOZO機能", "🛒 Amazon機能", "🏷️ 値札シール", "📉 在庫下げCSV作成", "🌐 各モールCSV自動取得"]
    )

    with tab_group_tempostar:
        tab_restock, tab_alert, tab_sales, tab_orderhistory = st.tabs(
            ["🛒 発注推奨一覧", "🚨 在庫アラート", "📊 売上個数一覧", "🗂️ 発注履歴"]
        )

        with tab_restock:
            with perf("テンポスター：発注推奨一覧"):
                render_restock_tab(file_infos, min_date, max_date, rakuten_stock_map, rakuten_fetching, rakuten_errors, rakuten_fetched_at, all_sales_map, amazon_stock_map, amazon_fetching, amazon_errors, amazon_fetched_at)

        with tab_alert:
            with perf("テンポスター：在庫アラート"):
                render_alert_tab(file_infos, min_date, max_date, rakuten_stock_map, rakuten_fetching, rakuten_errors, rakuten_fetched_at, amazon_stock_map, amazon_fetching, amazon_errors, amazon_fetched_at)

        with tab_sales:
            with perf("テンポスター：売上個数一覧"):
                render_sales_tab(file_infos, min_date, max_date, rakuten_stock_map, rakuten_fetching, rakuten_errors, rakuten_fetched_at, all_sales_map, amazon_stock_map, amazon_fetching, amazon_errors, amazon_fetched_at)

        with tab_orderhistory:
            with perf("テンポスター：発注履歴"):
                render_order_history_tab()

    with tab_group_zozo:
        tab_delivery, tab_stockcheck = st.tabs(
            ["📥 納品推奨数システム", "🧮 在庫下げチェック"]
        )

        with tab_delivery:
            with perf("ZOZO：納品推奨数システム"):
                render_delivery_tab(file_infos, rakuten_stock_map, rakuten_errors, rakuten_fetching, rakuten_fetched_at)

        with tab_stockcheck:
            with perf("ZOZO：在庫下げチェック"):
                render_stock_check_tab()

    with tab_group_amazon:
        with perf("Amazon機能"):
            render_amazon_tab(file_infos)

    with tab_group_nefuda:
        with perf("値札シール"):
            render_nefuda_tab(_rakuten_auth_header)

    with tab_group_sage:
        with perf("在庫下げCSV作成"):
            render_stockdown_csv_tab(file_infos)

    with tab_group_fetch:
        with perf("各モールCSV自動取得"):
            render_fetch_tab()


if __name__ == "__main__":
    main()
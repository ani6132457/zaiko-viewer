# -*- coding: utf-8 -*-
"""
値札シール作成タブ（HTML版）

旧「値札シール作成エクセル(xlsm)」の置き換え。
  - 楽天RMS 商品検索API(HYPE)で全商品の選択肢を裏で取得し、ファイルに保存して1週間使う
  - 画面(nefuda_label.html)は品番を入れた瞬間に選択肢を展開。入力はすべてブラウザ内で完結
  - LDW140Y(A4 / 28×14mm / 7列×20段=140面)の配置で印刷

バーコード(CODE39)の中身:
  "O"(ブランド固定) + カテゴリ2文字 + 年2桁 + 金額5桁 + 月日4桁
  例) O CP 26 00500 1129 → OCP26005001129
"""
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
import streamlit as st
import streamlit.components.v1 as components

JST = timezone(timedelta(hours=9))
RAKUTEN_ITEM_SEARCH_URL = "https://api.rms.rakuten.co.jp/es/2.0/items/search"
SEARCH_HITS = 100          # 1回あたりの取得件数（APIの上限）
SEARCH_WAIT = 0.4          # 1回ごとの待ち秒数（楽天のレート制限への配慮。ゆっくりでよい）
CACHE_DAYS = 7             # 選択肢データを持っておく日数（過ぎたら裏で取り直す）
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(_BASE_DIR, "nefuda_label.html")
CACHE_VERSION = 3          # 保存データの形式（選択肢を項目別に持つ＋各バリエーションのSKU番号）
CACHE_PATH = os.path.join(_BASE_DIR, "nefuda_variations_cache.json")  # 取得結果の保存先（.gitignore対象）

# 旧エクセル「ブランド・カテゴリ変換表」のカテゴリ
CATEGORIES = [
    ("TS", "Tシャツ"), ("LT", "ロンT"), ("PS", "ポロシャツ"), ("SH", "カジュアルシャツ"),
    ("SW", "セーター"), ("CG", "カーディガン"), ("FP", "フルジップパーカー"),
    ("PP", "プルオーバーパーカー"), ("HZ", "ハーフジップ"), ("HE", "ヘンリー"),
    ("MN", "モックネック"), ("TJ", "トラックジャケット"), ("CP", "キャップ"),
    ("NP", "ニットキャップ"), ("HT", "ハット"), ("HG", "ハンチング"),
    ("BL", "ボトムス ロング"), ("BS", "ボトムス ショート"), ("OH", "アウター高価格"),
    ("OL", "アウター低価格"), ("BR", "ブレスレット"), ("NE", "ネックレス"),
    ("KH", "キーホルダー"), ("CO", "香水"), ("WA", "財布"), ("KC", "キーケース"),
    ("RG", "指輪"), ("SM", "水着"), ("BA", "バッグ"), ("BE", "ベルト"),
    ("FW", "靴・サンダル"), ("AC", "その他アクセサリー"), ("VE", "ベスト"),
]

# 2段目から省く選択肢名(大文字小文字は区別しない)
DROP_VALUES = {"ONESIZE"}


# --------------------------------------------------------------
# 楽天RMS 商品APIの応答 → 2段目の候補
# --------------------------------------------------------------
def build_variation_parts(item: dict):
    """
    商品1件の情報から、ブロック表示用に選択肢を項目別に分けて返す。
      {"a": ["サイズ", "カラー"],              # 項目名（ブロック名）
       "v": [["普通サイズ", "A"], ...],         # 楽天ページの並び順のバリエーション
       "s": ["7987662X11Y13", ...]}             # 各バリエーションのSKU番号（在庫下げCSV用。vと同じ並び）
    SKU番号はシステム連携用SKU番号（テンポスターの商品コード）。SKU管理番号と違う場合は [連携用, 管理番号] の2つを持つ。
    ONESIZE などの省く値は "" にし、全部が "" の項目はブロックごと消す。
    """
    selectors = item.get("variantSelectors") or []
    variants = item.get("variants") or {}

    axes = []  # (key, 表示名, {値: 並び順})
    for sel in selectors:
        key = sel.get("key")
        name = str(sel.get("displayName") or key or "").strip() or "選択肢"
        values = [v.get("displayValue") for v in (sel.get("values") or [])]
        axes.append((key, name, {val: i for i, val in enumerate(values)}))
    if not axes:  # 選択肢の定義が無い場合は selectorValues のキーから作る
        keys = []
        for v in variants.values():
            for k in ((v or {}).get("selectorValues") or {}):
                if k not in keys:
                    keys.append(k)
        axes = [(k, str(k), {}) for k in keys]

    rows = []
    for idx, (sku_key, v) in enumerate(variants.items()):
        sv = (v or {}).get("selectorValues") or {}
        vals, sort_key = [], []
        for key, _name, pos in axes:
            val = sv.get(key)
            sort_key.append(pos.get(val, 9999) if val is not None else 9999)
            val = "" if val is None else str(val).strip()
            vals.append("" if val.upper() in DROP_VALUES else val)
        vv0 = v or {}
        m = str(vv0.get("merchantDefinedSkuId") or vv0.get("merchantDefinedSKUId") or "").strip()   # システム連携用SKU番号
        k = str(vv0.get("skuManageNumber") or sku_key or "").strip()  # SKU管理番号
        sid = [m, k] if (m and k and m != k) else (m or k)
        rows.append((tuple(sort_key), idx, vals, sid))
    rows.sort(key=lambda r: (r[0], r[1]))

    # 全バリエーションで空の項目（ONESIZEだけ等）は落とす
    keep = [i for i in range(len(axes)) if any(r[2][i] for r in rows)]
    names = [axes[i][1] for i in keep]
    # 項目名の重複を避ける
    seen = {}
    for i, n in enumerate(names):
        if n in seen:
            seen[n] += 1
            names[i] = f"{n}{seen[n]}"
        else:
            seen[n] = 1

    out, sids, dup = [], [], set()
    for _, _, vals, sid in rows:
        vv = [vals[i] for i in keep]
        t = tuple(vv)
        if t not in dup:
            dup.add(t)
            out.append(vv)
            sids.append(sid)
    return {"a": names, "v": out, "s": sids}


def _error_detail(resp) -> str:
    """楽天が返したエラー理由を短く取り出す。"""
    try:
        body = resp.json()
        errs = body.get("errors") or body.get("Errors") or body
        return json.dumps(errs, ensure_ascii=False)[:300]
    except ValueError:
        return (resp.text or "")[:300]


def fetch_all_variations(auth_header: str, progress=None):
    """
    商品検索APIで全商品を取得し {品番: {"a": 項目名, "v": バリエーション}} を返す。
    offset方式は1万件までしか取れないため、cursorMark方式（続きから取得）で全件を回す。
    progress(取得済み件数, 全件数) を渡すと途中経過を知らせる。失敗したら例外を投げる。
    """
    headers = {"Authorization": auth_header}
    result, cursor, total, done = {}, "*", None, 0
    while True:
        # ※ cursorMark 使用時は sortKey / sortOrder を付けるとエラー(IE1004)になる
        params = {"hits": SEARCH_HITS, "cursorMark": cursor}
        resp = None
        for attempt in range(6):
            try:
                resp = requests.get(RAKUTEN_ITEM_SEARCH_URL, headers=headers, params=params, timeout=60)
            except requests.RequestException:
                time.sleep(3 * (attempt + 1))
                continue
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 * (2 ** attempt))
                continue
            break
        if resp is None:
            raise RuntimeError("楽天APIに接続できませんでした（通信エラーが続きました）")
        if resp.status_code != 200:
            raise RuntimeError(f"楽天APIエラー（HTTP {resp.status_code}）: {_error_detail(resp)}")

        body = resp.json()
        if total is None:
            total = body.get("numFound")
        results = body.get("results") or []
        for r in results:
            item = r.get("item", r) if isinstance(r, dict) else {}
            mn = str(item.get("manageNumber") or "").strip()
            if mn:
                result[mn] = build_variation_parts(item)
        done += len(results)
        if progress:
            progress(done, total)

        next_cursor = body.get("nextCursorMark")
        if not results or not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
        time.sleep(SEARCH_WAIT)
    return result


def _load_cache_file():
    """前回の取得結果を読み込む。無い・壊れている場合は (None, None)。"""
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if saved.get("version") == CACHE_VERSION:
            return saved["data"], datetime.fromisoformat(saved["fetched_at"])
        if saved.get("version") == 2:
            # 1つ前の形式（SKU番号なし）は、取り直しが終わるまで値札シール用に使う（取得日を古くして自動で取り直させる）
            return saved["data"], datetime(2000, 1, 1, tzinfo=JST)
        return None, None  # それより古い形式は使わない
    except Exception:  # noqa: BLE001
        return None, None


def _save_cache_file(data, fetched_at):
    try:
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": CACHE_VERSION, "fetched_at": fetched_at.isoformat(), "data": data},
                      f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, CACHE_PATH)
    except Exception:  # noqa: BLE001
        pass  # 保存できなくても画面はそのまま使える（次回起動時に取り直すだけ）


# --------------------------------------------------------------
# 裏で取得して持っておく（画面をブロックしない）
# --------------------------------------------------------------
# メモリ節約のため、楽天データはPythonの辞書のままでは持たず、画面にそのまま渡せるJSON文字列にして持つ。
#   json_full：SKU番号あり（在庫下げCSV作成用）、json_nos：SKU番号なし（値札シール用）
#   画面のHTMLも、データ・状態表示・日付が同じ間は作り直さずに使い回す（html_cache）。
def _to_json(v) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def _set_data(store, data, fetched_at):
    if data is None:
        full = nos = None
        count, has_sku = 0, False
    else:
        count = len(data)
        has_sku = any("s" in v for v in list(data.values())[:50])
        full = _to_json(data)
        nos = _to_json({k: {"a": v.get("a", []), "v": v.get("v", [])} for k, v in data.items()})
    store.update(json_full=full, json_nos=nos, count=count, has_sku=has_sku, fetched_at=fetched_at,
                 ver=store.get("ver", 0) + 1, html_cache={})


@st.cache_resource
def _store():
    store = {"fetching": False, "error": None, "progress": (0, None), "lock": threading.Lock()}
    data, fetched_at = _load_cache_file()
    _set_data(store, data, fetched_at)
    del data   # 辞書は捨てて、文字列だけ残す
    return store


def _worker(store, auth_header):
    try:
        store["progress"] = (0, None)
        def _progress(done, total):
            store["progress"] = (done, total)
        data = fetch_all_variations(auth_header, progress=_progress)
        now = datetime.now(JST)
        _save_cache_file(data, now)
        _set_data(store, data, now)
        store["error"] = None
        del data
    except Exception as e:  # noqa: BLE001
        store["error"] = str(e)
    finally:
        store["fetching"] = False


def _ensure_fetch(auth_header, force=False):
    store = _store()
    with store["lock"]:
        if store["fetching"]:
            return store
        stale = (
            store["fetched_at"] is None
            or datetime.now(JST) - store["fetched_at"] > timedelta(days=CACHE_DAYS)
        )
        if force or (stale and store["error"] is None):
            store["fetching"] = True
            threading.Thread(target=_worker, args=(store, auth_header), daemon=True).start()
    return store


# --------------------------------------------------------------
# 画面
# --------------------------------------------------------------
def build_html(var_map_json, status_text) -> str:
    """var_map_json：楽天データのJSON文字列（無いときは None）"""
    with open(HTML_PATH, "r", encoding="utf-8") as f:
        page = f.read()
    def js(v):
        return json.dumps(v, ensure_ascii=False).replace("</", "<\\/")
    return (
        page.replace("__VAR_MAP__", var_map_json or "{}")
        .replace("__CATEGORIES__", js(CATEGORIES))
        .replace("__STATUS__", js(status_text))
        .replace("__TODAY__", js(datetime.now(JST).strftime("%Y-%m-%d")))
    )


def _rakuten_tab(auth_header_func, key, make_html, height, need_sku=False, extra_key=""):
    """楽天データを使うタブの共通部分：裏での取得・状態表示・画面の埋め込み。
    make_html(var_map_json, status_text) で画面のHTMLを作る（var_map_json は楽天データのJSON文字列か None）。
    need_sku=True のときはSKU番号が入ったデータが必要。"""
    auth = auth_header_func()
    if auth is None:
        st.error("楽天APIの認証情報（[rakuten] service_secret / license_key）が設定されていません。")
        return

    # このタブの中だけを再実行する（アプリ全体を読み直さない）
    store = _ensure_fetch(auth)
    run_every = 2 if store["fetching"] else None

    @st.fragment(run_every=run_every)
    def _body():
        s = _store()
        if run_every and not s["fetching"]:
            st.rerun()  # 取得が終わったら1回だけ全体を再実行して、定期更新を止める
        c1, c2 = st.columns([1, 5])
        with c1:
            if st.button("🔄 楽天データを更新", key=f"{key}_refresh", disabled=s["fetching"]):
                s["error"] = None
                _ensure_fetch(auth, force=True)
                st.rerun()  # 取得の進み具合を見るため、アプリ全体を1回だけ再実行
        # SKU番号を持っていない古い形式のデータか
        has_data = s["json_full"] is not None
        has_sku = has_data and s["has_sku"]
        with c2:
            if s["fetching"]:
                done, total = s["progress"]
                prog = f"{done:,} / {total:,}件" if total else f"{done:,}件"
                if need_sku and not has_sku:
                    old = "（取得が終わるまでは、テンポスターの在庫データから選択肢を出します）"
                else:
                    old = "（前回のデータで入力できます）" if has_data else "（取得が終わるまで2段目は手入力になります）"
                st.info(f"楽天から全商品の選択肢を取得中です… {prog}　数分かかります{old}")
            elif s["error"]:
                st.error(f"楽天データの取得に失敗しました。{s['error']}")
            elif has_data:
                nxt = s["fetched_at"] + timedelta(days=CACHE_DAYS)
                st.caption(
                    f"楽天データ：{s['count']:,}商品（{s['fetched_at']:%m/%d %H:%M} 取得・次回の自動更新 {nxt:%m/%d}ごろ）。"
                    "新商品が出ないときは「楽天データを更新」を押してください（数分かかります）。"
                )

        data_json = s["json_full"] if need_sku else s["json_nos"]
        if need_sku and not has_sku:
            data_json = None   # SKU番号の無いデータでは在庫下げCSVを作れない
        if data_json is None and s["fetching"]:
            status = "楽天データ取得中…"
        elif data_json is None:
            status = "楽天データなし"
        else:
            status = f"楽天データ {s['count']:,}商品"

        # 同じデータ・状態・日付なら、前に作ったHTMLを使い回す（大きな文字列を毎回作らない）
        ck = (key, s["ver"], status, datetime.now(JST).strftime("%Y-%m-%d"), extra_key)
        cache = s["html_cache"]
        page = cache.get(ck)
        if page is None:
            for k in [k for k in cache if k[0] == key]:
                del cache[k]   # このタブの古いHTMLは捨てる
            page = make_html(data_json, status)
            cache[ck] = page
        components.html(page, height=height, scrolling=True)

    _body()


def render_nefuda_tab(auth_header_func):
    if not os.path.exists(HTML_PATH):
        st.error("『nefuda_label.html』が見つかりません。app.py と同じフォルダに置いてください。")
        return
    _rakuten_tab(auth_header_func, "nefuda", build_html, 1500)


# --------------------------------------------------------------
# 在庫下げCSV作成タブ（品番→楽天の選択肢→数量→テンポスター用の在庫下げCSV）
# --------------------------------------------------------------
SAGE_HTML_PATH = os.path.join(_BASE_DIR, "zaiko_sage.html")


def render_stockdown_tab(auth_header_func, ts_payload_json: str):
    """ts_payload_json: {"ts": {商品コード: [現在庫, 商品基本コード, 属性1名, 属性2名]}, "names": {商品基本コード: 商品名}, "latest": "YYYY-MM-DD"}"""
    if not os.path.exists(SAGE_HTML_PATH):
        st.error("『zaiko_sage.html』が見つかりません。app.py と同じフォルダに置いてください。")
        return

    def _make(var_map_json, status):
        with open(SAGE_HTML_PATH, "r", encoding="utf-8") as f:
            page = f.read()
        def js(v):
            return json.dumps(v, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        return (
            page.replace("__VAR_MAP__", var_map_json or "{}")
            .replace("__TS_DATA__", ts_payload_json.replace("</", "<\\/"))
            .replace("__STATUS__", js(status))
            .replace("__TODAY__", js(datetime.now(JST).strftime("%Y-%m-%d")))
        )

    import hashlib
    ts_key = hashlib.md5(ts_payload_json.encode("utf-8")).hexdigest()   # テンポスターのデータが変わったらHTMLを作り直す
    _rakuten_tab(auth_header_func, "sage", _make, 1500, need_sku=True, extra_key=ts_key)

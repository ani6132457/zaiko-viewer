# -*- coding: utf-8 -*-
"""
値札シール作成タブ（HTML版）

旧「値札シール作成エクセル(xlsm)」の置き換え。
  - 楽天RMS 商品検索API(HYPE)で全商品の選択肢を裏で取得し、1日キャッシュ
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
CACHE_HOURS = 24           # 選択肢データを持っておく時間
HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nefuda_label.html")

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
def build_variation_names(item: dict):
    """
    商品1件の情報から、楽天ページの選択肢の並び順で
    「選択肢1 選択肢2」の文字列リストを作る（ONESIZEは省く）。
    """
    selectors = item.get("variantSelectors") or []
    variants = item.get("variants") or {}

    order = []
    for sel in selectors:
        key = sel.get("key")
        values = [v.get("displayValue") for v in (sel.get("values") or [])]
        order.append((key, {val: i for i, val in enumerate(values)}))

    rows = []
    for idx, (_sku, v) in enumerate(variants.items()):
        sv = (v or {}).get("selectorValues") or {}
        parts, sort_key = [], []
        if order:
            for key, pos in order:
                val = sv.get(key)
                if val is None:
                    continue
                sort_key.append(pos.get(val, 9999))
                if str(val).strip().upper() in DROP_VALUES:
                    continue
                parts.append(str(val).strip())
        else:
            parts = [str(x).strip() for x in sv.values()
                     if str(x).strip().upper() not in DROP_VALUES]
        rows.append((tuple(sort_key), idx, " ".join(p for p in parts if p)))

    rows.sort()
    names, seen = [], set()
    for _, _, name in rows:
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _error_detail(resp) -> str:
    """楽天が返したエラー理由を短く取り出す。"""
    try:
        body = resp.json()
        errs = body.get("errors") or body.get("Errors") or body
        return json.dumps(errs, ensure_ascii=False)[:300]
    except ValueError:
        return (resp.text or "")[:300]


def fetch_all_variations(auth_header: str):
    """
    商品検索APIで全商品を取得し {品番: [2段目の候補,...]} を返す。
    失敗したら例外を投げる。
    """
    headers = {"Authorization": auth_header}
    result, offset, total = {}, 0, None
    while True:
        params = {"hits": SEARCH_HITS, "offset": offset}
        resp = None
        for attempt in range(5):
            resp = requests.get(RAKUTEN_ITEM_SEARCH_URL, headers=headers, params=params, timeout=30)
            if resp.status_code == 429:
                time.sleep(2 * (2 ** attempt))
                continue
            break
        if resp.status_code != 200:
            raise RuntimeError(f"楽天APIエラー（HTTP {resp.status_code}）: {_error_detail(resp)}")

        body = resp.json()
        if total is None:
            total = body.get("numFound")
        results = body.get("results") or body.get("items") or []
        for r in results:
            item = r.get("item", r) if isinstance(r, dict) else {}
            mn = str(item.get("manageNumber") or "").strip()
            if mn:
                result[mn] = build_variation_names(item)

        offset += SEARCH_HITS
        if not results or len(results) < SEARCH_HITS:
            break
        if total is not None and offset >= int(total):
            break
        time.sleep(0.3)  # レート制限への配慮
    return result


# --------------------------------------------------------------
# 裏で取得して持っておく（画面をブロックしない）
# --------------------------------------------------------------
@st.cache_resource
def _store():
    return {"data": None, "fetched_at": None, "fetching": False, "error": None, "lock": threading.Lock()}


def _worker(store, auth_header):
    try:
        data = fetch_all_variations(auth_header)
        store["data"] = data
        store["fetched_at"] = datetime.now(JST)
        store["error"] = None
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
            or datetime.now(JST) - store["fetched_at"] > timedelta(hours=CACHE_HOURS)
        )
        if force or (stale and store["error"] is None):
            store["fetching"] = True
            threading.Thread(target=_worker, args=(store, auth_header), daemon=True).start()
    return store


# --------------------------------------------------------------
# 画面
# --------------------------------------------------------------
def build_html(var_map, status_text) -> str:
    with open(HTML_PATH, "r", encoding="utf-8") as f:
        page = f.read()
    def js(v):
        return json.dumps(v, ensure_ascii=False).replace("</", "<\\/")
    return (
        page.replace("__VAR_MAP__", js(var_map or {}))
        .replace("__CATEGORIES__", js(CATEGORIES))
        .replace("__STATUS__", js(status_text))
        .replace("__TODAY__", js(datetime.now(JST).strftime("%Y-%m-%d")))
    )


def render_nefuda_tab(auth_header_func):
    if not os.path.exists(HTML_PATH):
        st.error("『nefuda_label.html』が見つかりません。app.py と同じフォルダに置いてください。")
        return

    auth = auth_header_func()
    if auth is None:
        st.error("楽天APIの認証情報（[rakuten] service_secret / license_key）が設定されていません。")
        return

    # 値札タブの中だけを再実行する（アプリ全体を読み直さない）
    store = _ensure_fetch(auth)
    run_every = 2 if store["fetching"] else None

    @st.fragment(run_every=run_every)
    def _body():
        s = _store()
        if run_every and not s["fetching"]:
            st.rerun()  # 取得が終わったら1回だけ全体を再実行して、定期更新を止める
        c1, c2 = st.columns([1, 5])
        with c1:
            if st.button("🔄 楽天データを更新", key="nefuda_refresh", disabled=s["fetching"]):
                s["error"] = None
                _ensure_fetch(auth, force=True)
                st.rerun()  # 取得の進み具合を見るため、アプリ全体を1回だけ再実行
        with c2:
            if s["fetching"]:
                st.info("楽天から全商品の選択肢を取得中です…（初回は数十秒かかります。入力は先に始められます）")
            elif s["error"]:
                st.error(f"楽天データの取得に失敗しました。{s['error']}")
            elif s["data"] is not None:
                st.caption(
                    f"楽天データ：{len(s['data'])}商品（{s['fetched_at']:%m/%d %H:%M} 取得）。"
                    "今日登録した新商品が出ないときは「楽天データを更新」を押してください。"
                )

        if s["fetching"]:
            status = "楽天データ取得中…"
        elif s["data"] is None:
            status = "楽天データなし（2段目は手入力）"
        else:
            status = f"楽天データ {len(s['data'])}商品"

        components.html(build_html(s["data"], status), height=1500, scrolling=True)

    _body()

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
CACHE_VERSION = 2          # 保存データの形式（選択肢を項目別に持つ）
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
       "v": [["普通サイズ", "A"], ...]}         # 楽天ページの並び順のバリエーション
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
    for idx, (_sku, v) in enumerate(variants.items()):
        sv = (v or {}).get("selectorValues") or {}
        vals, sort_key = [], []
        for key, _name, pos in axes:
            val = sv.get(key)
            sort_key.append(pos.get(val, 9999) if val is not None else 9999)
            val = "" if val is None else str(val).strip()
            vals.append("" if val.upper() in DROP_VALUES else val)
        rows.append((tuple(sort_key), idx, vals))
    rows.sort()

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

    out, dup = [], set()
    for _, _, vals in rows:
        vv = [vals[i] for i in keep]
        t = tuple(vv)
        if t not in dup:
            dup.add(t)
            out.append(vv)
    return {"a": names, "v": out}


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
        if saved.get("version") != CACHE_VERSION:
            return None, None  # 古い形式は使わない（自動で取り直す）
        return saved["data"], datetime.fromisoformat(saved["fetched_at"])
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
@st.cache_resource
def _store():
    data, fetched_at = _load_cache_file()
    return {"data": data, "fetched_at": fetched_at, "fetching": False, "error": None,
            "progress": (0, None), "lock": threading.Lock()}


def _worker(store, auth_header):
    try:
        store["progress"] = (0, None)
        def _progress(done, total):
            store["progress"] = (done, total)
        data = fetch_all_variations(auth_header, progress=_progress)
        now = datetime.now(JST)
        store["data"] = data
        store["fetched_at"] = now
        store["error"] = None
        _save_cache_file(data, now)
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
                done, total = s["progress"]
                prog = f"{done:,} / {total:,}件" if total else f"{done:,}件"
                old = "（前回のデータで入力できます）" if s["data"] else "（取得が終わるまで2段目は手入力になります）"
                st.info(f"楽天から全商品の選択肢を取得中です… {prog}　数分かかります{old}")
            elif s["error"]:
                st.error(f"楽天データの取得に失敗しました。{s['error']}")
            elif s["data"] is not None:
                nxt = s["fetched_at"] + timedelta(days=CACHE_DAYS)
                st.caption(
                    f"楽天データ：{len(s['data']):,}商品（{s['fetched_at']:%m/%d %H:%M} 取得・次回の自動更新 {nxt:%m/%d}ごろ）。"
                    "新商品が出ないときは「楽天データを更新」を押してください（数分かかります）。"
                )

        if s["data"] is None and s["fetching"]:
            status = "楽天データ取得中…"
        elif s["data"] is None:
            status = "楽天データなし（2段目は手入力）"
        else:
            status = f"楽天データ {len(s['data']):,}商品"

        components.html(build_html(s["data"], status), height=1500, scrolling=True)

    _body()

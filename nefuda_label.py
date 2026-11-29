# -*- coding: utf-8 -*-
"""
値札シール作成タブ

旧「値札シール作成エクセル(xlsm)」の置き換え。
  1. カテゴリ・金額・品番を入れる
  2. 楽天RMS 商品API(HYPE)から選択肢を取り、バリエーションの数だけ行に展開
  3. 1段目・2段目・枚数を表で編集
  4. LDW140Y(A4 / 28×14mm / 7列×20段=140面)の配置でブラウザから印刷

バーコード(CODE39)の中身:
  "O"(ブランド固定) + カテゴリ2文字 + 年2桁 + 金額5桁 + 月日4桁
  例) O CP 26 00500 1129 → OCP26005001129
"""
import json
import time
import html as _html
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components

JST = timezone(timedelta(hours=9))
BRAND_CODE = "O"
RAKUTEN_ITEM_URL = "https://api.rms.rakuten.co.jp/es/2.0/items/manage-numbers/{}"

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
CATEGORY_CODES = [c for c, _ in CATEGORIES]
CATEGORY_LABELS = {c: f"{c}（{n}）" for c, n in CATEGORIES}

# 2段目から省く選択肢名(大文字小文字は区別しない)
DROP_VALUES = {"ONESIZE"}

COLUMNS = ["カテゴリ", "金額", "1段目", "2段目", "枚数"]


# --------------------------------------------------------------
# 楽天RMS 商品API
# --------------------------------------------------------------
def fetch_rakuten_variations(manage_number: str, auth_header: str):
    """
    品番(商品管理番号)から、2段目に使う選択肢名のリストを返す。
    戻り値: (names: list[str] | None, error: str | None)
      names が None のときは楽天に見つからなかった/取得失敗。
    """
    url = RAKUTEN_ITEM_URL.format(quote(manage_number, safe=""))
    headers = {"Authorization": auth_header}
    resp = None
    for attempt in range(4):
        try:
            resp = requests.get(url, headers=headers, timeout=20)
        except requests.RequestException as e:
            return None, f"通信エラー（{type(e).__name__}）"
        if resp.status_code == 429:
            time.sleep(2 * (2 ** attempt))
            continue
        break

    if resp is None:
        return None, "応答なし"
    if resp.status_code == 404:
        return None, "楽天に登録がありません"
    if resp.status_code != 200:
        return None, f"楽天APIエラー（HTTP {resp.status_code}）"

    try:
        item = resp.json()
    except ValueError:
        return None, "楽天APIの応答を読めませんでした"

    return build_variation_names(item), None


def build_variation_names(item: dict):
    """
    RMS 商品API(2.0)の応答から、楽天ページの選択肢の並び順で
    「選択肢1 選択肢2」の文字列リストを作る。
    """
    selectors = item.get("variantSelectors") or []
    variants = item.get("variants") or {}

    # 選択肢ごとの表示順(楽天ページの並び)
    order = []
    for sel in selectors:
        key = sel.get("key")
        values = [v.get("displayValue") for v in (sel.get("values") or [])]
        order.append((key, {val: i for i, val in enumerate(values)}))

    rows = []
    for idx, (_sku, v) in enumerate(variants.items()):
        sv = v.get("selectorValues") or {}
        parts, sort_key = [], []
        for key, pos in order:
            val = sv.get(key)
            if val is None:
                continue
            sort_key.append(pos.get(val, 9999))
            if str(val).strip().upper() in DROP_VALUES:
                continue
            parts.append(str(val).strip())
        # 選択肢の定義が無い場合は selectorValues の並びのまま使う
        if not order:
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


# --------------------------------------------------------------
# バーコード・ラベル生成
# --------------------------------------------------------------
def normalize_price(value) -> str:
    """金額を5桁ゼロ埋め。不正なら空文字。"""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    s = str(value).strip().replace(",", "").replace("円", "")
    if s == "":
        return ""
    try:
        n = int(float(s))
    except ValueError:
        return ""
    if n < 0 or n > 99999:
        return ""
    return f"{n:05d}"


def make_barcode_value(category: str, price, print_date) -> str:
    p = normalize_price(price)
    cat = str(category or "").strip().upper()
    if not p or cat not in CATEGORY_CODES:
        return ""
    return f"{BRAND_CODE}{cat}{print_date:%y}{p}{print_date:%m%d}"


def _to_count(value) -> int:
    try:
        if value is None or (isinstance(value, float) and pd.isna(value)):
            return 0
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def build_labels(df: pd.DataFrame, print_date):
    """表の各行を枚数分に展開したラベルのリストと、問題のある行の一覧を返す。"""
    labels, problems = [], []
    for i, row in df.iterrows():
        count = _to_count(row.get("枚数"))
        if count == 0:
            continue
        code = make_barcode_value(row.get("カテゴリ"), row.get("金額"), print_date)
        if not code:
            problems.append(f"{i + 1}行目（{row.get('1段目') or ''} {row.get('2段目') or ''}）: カテゴリか金額が不正です")
            continue
        l1 = "" if pd.isna(row.get("1段目")) else str(row.get("1段目"))
        l2 = "" if pd.isna(row.get("2段目")) else str(row.get("2段目"))
        labels.extend([{"code": code, "l1": l1, "l2": l2}] * count)
    return labels, problems


PRINT_HTML = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<style>
  @page { size: A4 portrait; margin: 0; }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; font-family: "Yu Gothic", "游ゴシック", "Hiragino Sans", "Meiryo", sans-serif; }
  .toolbar { padding: 8px 4px; display: flex; gap: 8px; align-items: center; flex-wrap: wrap; font-size: 14px; }
  .toolbar button { font-size: 14px; padding: 6px 14px; cursor: pointer; }
  .note { color: #666; font-size: 12px; }
  .pages { display: flex; flex-direction: column; gap: 12px; }
  .page {
    width: 210mm; height: 297mm; padding: 8.5mm 7mm; background: #fff;
    display: grid; grid-template-columns: repeat(7, 28mm); grid-template-rows: repeat(20, 14mm);
    overflow: hidden; page-break-after: always; break-after: page;
  }
  .page:last-child { page-break-after: auto; break-after: auto; }
  .label { width: 28mm; height: 14mm; padding: 0.6mm 1mm 0.4mm; display: flex; flex-direction: column; align-items: center; overflow: hidden; }
  .bc { width: 100%; height: 7.4mm; display: block; }
  .txt { width: 100%; text-align: center; white-space: nowrap; overflow: hidden; line-height: 1.15; }
  .l1 { height: 3.0mm; font-size: 6pt; }
  .l2 { height: 3.2mm; font-size: 8pt; }
  @media screen {
    body { background: #e9e9e9; }
    .pages { zoom: __ZOOM__; }
    .page { box-shadow: 0 0 4px rgba(0,0,0,.25); }
    .label { outline: 1px dashed #ccc; outline-offset: -1px; }
  }
  @media print {
    .toolbar { display: none; }
    .pages { gap: 0; }
  }
</style></head>
<body>
<div class="toolbar">
  <button onclick="window.print()">🖨️ 印刷</button>
  <button onclick="openTab()">↗️ 別タブで開いて印刷</button>
  <span id="info"></span>
  <span class="note">印刷設定：用紙A4・倍率100%（実際のサイズ）・余白なし・ヘッダーとフッターOFF</span>
</div>
<div class="pages" id="pages"></div>
<script>
const LABELS = __LABELS__;
const PER_PAGE = 140;
const MIN_PT = { l1: 3.5, l2: 4.0 };

// CODE39 パターン（9要素: 棒・空白の交互、1=太）
const C39 = {
 "0":"000110100","1":"100100001","2":"001100001","3":"101100000","4":"000110001",
 "5":"100110000","6":"001110000","7":"000100101","8":"100100100","9":"001100100",
 "A":"100001001","B":"001001001","C":"101001000","D":"000011001","E":"100011000",
 "F":"001011000","G":"000001101","H":"100001100","I":"001001100","J":"000011100",
 "K":"100000011","L":"001000011","M":"101000010","N":"000010011","O":"100010010",
 "P":"001010010","Q":"000000111","R":"100000110","S":"001000110","T":"000010110",
 "U":"110000001","V":"011000001","W":"111000000","X":"010010001","Y":"110010000",
 "Z":"011010000","-":"010000101",".":"110000100"," ":"011000100","*":"010010100"
};
const WIDE = 3;
function code39svg(text) {
  const s = "*" + text + "*";
  let x = 0, rects = "";
  for (let i = 0; i < s.length; i++) {
    const p = C39[s[i]];
    if (!p) continue;
    for (let j = 0; j < 9; j++) {
      const w = p[j] === "1" ? WIDE : 1;
      if (j % 2 === 0) rects += `<rect x="${x}" y="0" width="${w}" height="10"/>`;
      x += w;
    }
    x += 1; // 文字間の細い空白
  }
  x -= 1;
  return `<svg class="bc" viewBox="0 0 ${x} 10" preserveAspectRatio="none" xmlns="http://www.w3.org/2000/svg"><g fill="#000" shape-rendering="crispEdges">${rects}</g></svg>`;
}
function esc(t) { const d = document.createElement("div"); d.textContent = t; return d.innerHTML; }

function render() {
  const root = document.getElementById("pages");
  root.innerHTML = "";
  const pages = Math.max(1, Math.ceil(LABELS.length / PER_PAGE));
  const cache = {};
  for (let p = 0; p < pages; p++) {
    const page = document.createElement("div");
    page.className = "page";
    let h = "";
    for (let i = 0; i < PER_PAGE; i++) {
      const lb = LABELS[p * PER_PAGE + i];
      if (!lb) { h += '<div class="label"></div>'; continue; }
      if (!cache[lb.code]) cache[lb.code] = code39svg(lb.code);
      h += `<div class="label">${cache[lb.code]}<div class="txt l1">${esc(lb.l1)}</div><div class="txt l2">${esc(lb.l2)}</div></div>`;
    }
    page.innerHTML = h;
    root.appendChild(page);
  }
  // はみ出す文字を自動で縮める
  for (const cls of ["l1", "l2"]) {
    document.querySelectorAll("." + cls).forEach(el => {
      if (!el.textContent) return;
      let pt = parseFloat(getComputedStyle(el).fontSize) * 0.75; // px→pt
      while (el.scrollWidth > el.clientWidth + 0.5 && pt > MIN_PT[cls]) {
        pt -= 0.25;
        el.style.fontSize = pt + "pt";
      }
    });
  }
  document.getElementById("info").textContent =
    `ラベル ${LABELS.length}枚 ／ 用紙 ${LABELS.length ? pages : 0}枚（LDW140Y・140面）`;
}
function openTab() {
  const docHtml = "<!DOCTYPE html>" + document.documentElement.outerHTML;
  const w = window.open(URL.createObjectURL(new Blob([docHtml], {type: "text/html"})), "_blank");
  if (!w) alert("ポップアップがブロックされました。ブラウザの設定で許可してください。");
}
render();
</script>
</body></html>
"""


def build_print_html(labels, zoom=0.6) -> str:
    # </script> 混入対策
    data = json.dumps(labels, ensure_ascii=False).replace("</", "<\\/")
    return PRINT_HTML.replace("__LABELS__", data).replace("__ZOOM__", str(zoom))


# --------------------------------------------------------------
# 画面
# --------------------------------------------------------------
def _empty_df():
    return pd.DataFrame({c: pd.Series(dtype="object") for c in COLUMNS})


def _state():
    if "nefuda_df" not in st.session_state:
        st.session_state["nefuda_df"] = _empty_df()
        st.session_state["nefuda_ver"] = 0
    return st.session_state


def render_nefuda_tab(auth_header_func):
    ss = _state()
    st.subheader("🏷️ 値札シール作成")
    st.caption(
        "品番を入れると楽天（HYPE）の選択肢から2段目を自動で入れます。"
        "入った内容は下の表で自由に直せます。用紙は LDW140Y（28×14mm・140面）です。"
    )

    # ---- ① 商品を追加 ----
    with st.form("nefuda_add", clear_on_submit=False):
        c1, c2, c3 = st.columns([2, 1, 3])
        with c1:
            cat = st.selectbox("カテゴリ", CATEGORY_CODES, format_func=lambda c: CATEGORY_LABELS[c],
                               index=CATEGORY_CODES.index("CP"))
        with c2:
            price = st.number_input("金額（円）", min_value=0, max_value=99999, step=10, value=0)
        with c3:
            codes_text = st.text_area(
                "品番（複数ある場合は1行に1つ）", height=100,
                placeholder="7988215\n7988120",
            )
        add_rakuten = st.form_submit_button("🔎 楽天から取得して追加", type="primary")

    if add_rakuten:
        codes = [c.strip() for c in codes_text.splitlines() if c.strip()]
        if not codes:
            st.warning("品番を入力してください。")
        elif price <= 0:
            st.warning("金額を入力してください。")
        else:
            auth = auth_header_func()
            if auth is None:
                st.error("楽天APIの認証情報（[rakuten] service_secret / license_key）が設定されていません。")
            else:
                new_rows, msgs = [], []
                with st.spinner("楽天から選択肢を取得中…"):
                    for code in codes:
                        names, err = fetch_rakuten_variations(code, auth)
                        if names is None or len(names) == 0:
                            # 未登録などは空の行を1行出して手入力
                            new_rows.append({"カテゴリ": cat, "金額": int(price), "1段目": code, "2段目": "", "枚数": None})
                            msgs.append(f"{code}: {err or '選択肢がありません'} → 2段目は手入力してください")
                        else:
                            for n in names:
                                new_rows.append({"カテゴリ": cat, "金額": int(price), "1段目": code, "2段目": n, "枚数": None})
                            msgs.append(f"{code}: {len(names)}件")
                cur = ss.get("nefuda_edited", ss["nefuda_df"])
                ss["nefuda_df"] = pd.concat([cur, pd.DataFrame(new_rows, columns=COLUMNS)], ignore_index=True)
                ss["nefuda_ver"] += 1
                ss["nefuda_msgs"] = msgs
                st.rerun()

    for m in ss.pop("nefuda_msgs", []):
        (st.warning if "手入力" in m else st.success)(m)

    # ---- ② 表で編集 ----
    st.markdown("##### 内容の確認・編集")
    st.caption("枚数が空欄・0の行は印刷しません。行の追加（表の下の＋）・削除（行を選んでDelete）もできます。")
    edited = st.data_editor(
        ss["nefuda_df"],
        key=f"nefuda_editor_{ss['nefuda_ver']}",
        num_rows="dynamic",
        width="stretch",
        hide_index=False,
        column_config={
            "カテゴリ": st.column_config.SelectboxColumn("カテゴリ", options=CATEGORY_CODES, required=True, width="small"),
            "金額": st.column_config.NumberColumn("金額", min_value=0, max_value=99999, step=1, format="%d", width="small"),
            "1段目": st.column_config.TextColumn("1段目"),
            "2段目": st.column_config.TextColumn("2段目"),
            "枚数": st.column_config.NumberColumn("枚数", min_value=0, max_value=9999, step=1, format="%d", width="small"),
        },
    )
    ss["nefuda_edited"] = edited

    b1, b2, _ = st.columns([1, 1, 4])
    with b1:
        if st.button("🗑️ 全部クリア", key="nefuda_clear"):
            ss["nefuda_df"] = _empty_df()
            ss.pop("nefuda_edited", None)
            ss["nefuda_ver"] += 1
            st.rerun()
    with b2:
        print_date = st.date_input("印刷日", value=datetime.now(JST).date(), key="nefuda_date")

    # ---- ③ 印刷 ----
    labels, problems = build_labels(edited, print_date)
    for p in problems:
        st.error(p)
    st.markdown("##### 印刷プレビュー")
    if not labels:
        st.info("枚数を入れるとプレビューが表示されます。")
        return
    sample = labels[0]["code"]
    st.caption(f"バーコード例：{sample}（O＋カテゴリ＋年2桁＋金額5桁＋月日4桁）")
    pages = -(-len(labels) // 140)
    components.html(build_print_html(labels), height=min(1000, 120 + pages * 680), scrolling=True)

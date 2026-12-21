"""status_log.csv と state.json から、Web ページ（docs/index.html）が読む docs/data.json を作る。

店ごとに、台の状態（稼働中なら排出カードの弾、ほかはオフライン・カード切れ停止中など）が
変わった時刻と、そのときの全台の状態を並べる（新しい順）。通知はしない。

店名は state.json の all に暗号化して覚えているので、Secrets の STORES がないと読めない
（ないときは「店名不明」とハッシュを出す）。公式サイトに載っている愛知・岐阜の全店を出し、
どの店を見張っているか（見張り中 ○）は出さない。

環境変数
  STATE_FILE / STATUS_LOG_FILE  読むファイル（既定：state.json / status_log.csv）
  SITE_DATA_FILE                書くファイル（既定：docs/data.json）
  SITE_DAYS                     何日分の履歴を出すか（既定：14）
"""

import base64
import csv
import datetime
import hashlib
import json
import os

from watch import _keystream

STATE_FILE = os.environ.get("STATE_FILE", "state.json")
STATUS_LOG_FILE = os.environ.get("STATUS_LOG_FILE", "status_log.csv")
SITE_DATA_FILE = os.environ.get("SITE_DATA_FILE", os.path.join("docs", "data.json"))
SITE_DAYS = float(os.environ.get("SITE_DAYS") or 14)
GONE = "（一覧から消えた）"
MACHINE_GONE = "（台が消えた）"


def dec_store(k, e):
    """state.json の n から (店名, 住所) を戻す。鍵が違えば None。"""
    try:
        b = base64.b64decode(e)
        t = bytes(x ^ y for x, y in zip(b, _keystream(k, len(b)))).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if hashlib.sha256(t.encode("utf-8")).hexdigest()[:16] != k:
        return None
    name, _, addr = t.partition("|")
    return name, addr


def chip(status, cards):
    """台 1 つ分の表示。稼働中なら弾（全角の数字は半角に）、ほかは状態そのもの。"""
    if status == "稼働中":
        c = (cards or "").translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        return c.replace("・", ":") if c else "稼働中"
    return status or "表示なし"


def build():
    with open(STATE_FILE, encoding="utf-8") as f:
        state = json.load(f)
    all_st = state.get("all", {})

    # 記録を頭から順にたどり、店ごとに「変わった時刻とそのときの全台の状態」を作る
    machines = {}   # 店 → {台: [状態, 排出カード]}
    snaps = {}      # 店 → [(時刻, [表示, ...])]
    listed = {}
    pref_of = {}
    with open(STATUS_LOG_FILE, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    group = None
    for i, r in enumerate(rows):
        k, t, no = r["店（ハッシュ）"], r["確認した時刻"], r["台"]
        pref_of[k] = r["県"]
        m = machines.setdefault(k, {})
        after = r["今の状態"]
        if after == GONE:
            listed[k] = False
            m.pop(no, None)
        elif after == MACHINE_GONE:
            m.pop(no, None)
        else:
            listed[k] = True
            cards = r["排出カード"] or (m.get(no) or [None, ""])[1]
            m[no] = [after, cards]
        # 同じ店・同じ時刻の行をまとめ終えたら、そのときの全台を残す
        nxt = rows[i + 1] if i + 1 < len(rows) else None
        if not nxt or nxt["店（ハッシュ）"] != k or nxt["確認した時刻"] != t:
            if listed.get(k):
                row = [chip(*m[n]) for n in sorted(m, key=lambda x: int(x) if x.isdigit() else 999)]
            else:
                row = ["一覧になし"]
            snaps.setdefault(k, []).append((t, row))

    checked = state.get("all_checked_at", "")
    try:
        since = (datetime.datetime.strptime(checked, "%Y-%m-%d %H:%M") - datetime.timedelta(days=SITE_DAYS)).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        since = ""

    stores = []
    for k in set(snaps) | set(all_st):
        v = all_st.get(k, {})
        got = dec_store(k, v.get("n", "")) if v.get("n") else None
        name, addr = got if got else (f"店名不明（{k[:6]}）", "")
        hist = [[t, row] for t, row in reversed(snaps.get(k, [])) if t >= since]
        last = snaps.get(k, [])[-1:] or [("", ["表示なし"])]
        stores.append({
            "k": k,
            "name": name,
            "addr": addr,
            "pref": v.get("p") or pref_of.get(k, ""),
            "listed": listed.get(k, v.get("listed", True)),
            "now": last[0][1],
            "changed": last[0][0],
            "hist": hist,
        })
    stores.sort(key=lambda s: (s["pref"], not s["listed"], s["name"]))
    data = {"checked_at": checked, "days": SITE_DAYS, "stores": stores}

    os.makedirs(os.path.dirname(SITE_DATA_FILE) or ".", exist_ok=True)
    tmp = SITE_DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    os.replace(tmp, SITE_DATA_FILE)
    print(f"Web ページのデータ：{len(stores)} 店（{SITE_DATA_FILE}）", flush=True)


if __name__ == "__main__":
    build()

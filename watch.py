"""アイカツ！アンコール公式サイトの取扱店舗の「台ごとの最終更新」を見張り、意味のある更新だけ Discord に知らせる。

知らせるもの
  - 久しぶりの更新：台の最終更新が、前回の記録から MIN_GAP_HOURS 時間以上たって新しくなった
  - 台データ復活：一覧から消えていた店（台のデータがない店は公式サイトの検索に出ない）が、新しい最終更新で戻ってきた
  - 台データ新規：見張っている地域に、見張り始めてから初めて載った店
  - 台が増えた、排出されるカード（弾）が変わった
知らせないもの（history.csv に記録だけ。2 つ目のチャンネル DISCORD_WEBHOOK_URL_ALL には流す）
  - 短い間隔の更新、台が消えた、店が一覧から消えた
2026-11-25 13:30 から公式サイトに最終更新の時刻が出なくなった。時刻がない間は、店が載った・消えた、台数、弾の変化だけを見る。
夜（QUIET_START 時〜QUIET_END 時）は調べて記録するが、通知はためておき、朝に 1 通で送る。

環境変数
  STORES               見張る店名や地名。1 行に 1 つ。「愛知県小牧市」のように県名で始めると、その県だけで探す
  DISCORD_WEBHOOK_URL  Discord の Webhook の URL（GitHub の Secrets に入れる）
  MIN_GAP_HOURS        何時間以上ぶりの更新で知らせるか（既定：36）
  QUIET_START / QUIET_END  通知をためておく時間帯（既定：22 と 8。日本時間）
  STATE_FILE           前回の状態（既定：state.json）
  HISTORY_FILE         すべての変化の記録（既定：history.csv）
  DRY_RUN=1            Discord に送らず、送る内容を画面に出す（この PC で試すとき）
  NOTIFY_TEST=1        変化がなくても、今の状態を Discord に送る（手動の動作確認）
  FAKE_NOW             試験用。今の時刻（日本時間、"YYYY-MM-DD HH:MM"）

公開リポジトリのログは誰でも見られるので、DRY_RUN でないときは店名をログに出さない。
状態ファイルと記録にも店名は書かず、店名と住所のハッシュだけを書く。
"""

import base64
import csv
import datetime
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://dcd.aikatsu.com/encore/shoplist/list.php"
UA = "Mozilla/5.0 (compatible; aikatsu-shop-watch)"
DRY_RUN = os.environ.get("DRY_RUN") == "1"
NOTIFY_TEST = os.environ.get("NOTIFY_TEST") == "1"
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
HISTORY_FILE = os.environ.get("HISTORY_FILE", "history.csv")
STATUS_LOG_FILE = os.environ.get("STATUS_LOG_FILE", "status_log.csv")
STATUS_LOG_PREFS = [x.strip() for x in os.environ.get("STATUS_LOG_PREFS", "愛知県,岐阜県").split(",") if x.strip()]
# Yahoo! リアルタイム検索（X の投稿）で、見張っている地域の「アイカツ」の投稿を昼の 30 分ごとに拾う。
# 地域の言葉は公開のログに出ないよう Secrets の YRT_WORDS に入れる（カンマか改行区切り）
YRT_WORDS = [w.strip() for w in re.split(r"[,\n、]", os.environ.get("YRT_WORDS", "")) if w.strip()]
# ファンの投稿（地域の言葉で当たったもの、📣）も拾うか。2026-11-30 にユーザーの希望で止めた（店の公式だけ）。拾うなら YRT_FAN=1
YRT_FAN = os.environ.get("YRT_FAN") == "1"
YRT_ACCOUNTS = [a.strip().lstrip("@") for a in re.split(r"[,\n、\s]+", os.environ.get("YRT_ACCOUNTS", "")) if a.strip()]   # 店の公式 X アカウント（Secrets）
YRT_URL = "https://search.yahoo.co.jp/realtime/search"
YRT_SKIP = re.compile(r"譲|求|交換|買取|取引|定価|送料|ガチャ|ガシャポン|チャーム|ヘアコーム|缶バッジ|アクスタ|アクリル")
MIN_GAP_HOURS = float(os.environ.get("MIN_GAP_HOURS") or 36)
QUIET_START = int(os.environ.get("QUIET_START") or 22)
QUIET_END = int(os.environ.get("QUIET_END") or 8)
MAX_PAGES = 20
GONE_AFTER_MISSES = 3      # 続けて 3 回（約 30 分）一覧に出なかったら「消えた」とみなす（一時的な表示の乱れで復活を誤報しないため）
FAIL_REPORT_AT = 6         # 続けて 6 回（約 1 時間）読めなかったら 1 回だけ知らせる
JST = datetime.timezone(datetime.timedelta(hours=9))
DISCLAIMER = "※更新＝筐体が通信した合図です。入荷・再開の可能性がありますが、断定はできません。"


def log(msg):
    print(msg, flush=True)


def now_jst():
    fake = os.environ.get("FAKE_NOW")
    if fake:
        return datetime.datetime.strptime(fake, "%Y-%m-%d %H:%M").replace(tzinfo=JST)
    return datetime.datetime.now(JST)


# ---------- 公式サイトを読む ----------

def fetch(params):
    url = BASE + "?" + urllib.parse.urlencode(params)
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"公式サイトを読めませんでした：{type(last).__name__}")


def text(s):
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def parse_stores(page):
    """1 ページ分の店の一覧を返す。[{name, address, machines: [{no, updated, cards}]}]"""
    stores = []
    blocks = re.split(r'<div class="modal detail modalFilterCol" id="store_\d+">', page)[1:]
    for b in blocks:
        name = re.search(r'class="storeColName">(.*?)</h3>', b, re.S)
        addr = re.search(r'class="storeColAddress">(.*?)</p>', b, re.S)
        machines = []
        for item in re.split(r'<li class="runningItem">', b)[1:]:
            no = re.search(r'class="runningItemNum"><span class="num">(\d+)', item)
            upd = re.search(r'最終更新：<span title="([^"]*)"', item)
            cards = [text(c) for c in re.findall(r'<li class="runningCardItem[^"]*">(.*?)</li>', item, re.S)]
            # 台の状態（2026-11-25 14 時台から表示）：「排出されるカード」なら稼働中、ほかは「オフライン」「カード切れ停止中」など
            lab = re.search(r'<div class="runningCard(?:\s[^"]*)?">(.*?)</div>', item, re.S)
            label = text(lab.group(1)) if lab else ""
            status = "稼働中" if label == "排出されるカード" else label
            machines.append({
                "no": no.group(1) if no else str(len(machines) + 1),
                "updated": upd.group(1) if upd else "",
                "cards": [c for c in cards if c],
                "status": status,
            })
        if name:
            stores.append({"name": text(name.group(1)), "address": text(addr.group(1)) if addr else "", "machines": machines})
    return stores


PREFS = ("北海道 青森県 岩手県 宮城県 秋田県 山形県 福島県 茨城県 栃木県 群馬県 埼玉県 千葉県 東京都 神奈川県 "
         "新潟県 富山県 石川県 福井県 山梨県 長野県 岐阜県 静岡県 愛知県 三重県 滋賀県 京都府 大阪府 兵庫県 "
         "奈良県 和歌山県 鳥取県 島根県 岡山県 広島県 山口県 徳島県 香川県 愛媛県 高知県 福岡県 佐賀県 "
         "長崎県 熊本県 大分県 宮崎県 鹿児島県 沖縄県").split()


def split_pref(query):
    """「愛知県小牧市」のように県名で始まっていれば、県の番号と残りの言葉に分ける（苫小牧市などを除くため）。"""
    for i, name in enumerate(PREFS, 1):
        if query.startswith(name):
            return f"{i:02d}", query[len(name):].strip()
    return "", query


def search(query):
    """検索結果の店を返す。ページの形が想定と違う、件数が合わないときは例外にする（誤って「消えた」と判断しないため）。"""
    pref, free = split_pref(query)
    found, total = [], None
    for p in range(1, MAX_PAGES + 1):
        page = fetch({"free": free, "pref": pref, "city": "", "p": p})
        if p == 1:
            m = re.search(r'class="resultColMsg">[^<]*<span class="data">(\d+)</span>件', page)
            if not m:
                raise RuntimeError("公式サイトのページの形がいつもと違います")
            total = int(m.group(1))
        found += parse_stores(page)
        if f"p={p + 1}'" not in page and f"p={p + 1}\"" not in page:
            break
    uniq = {}
    for s in found:
        uniq.setdefault((s["name"], s["address"]), s)
    found = list(uniq.values())
    if len(found) < total:
        raise RuntimeError(f"件数が合いません（{total} 件のはずが {len(found)} 件）")
    exact = [s for s in found if s["name"] == free]
    return exact or found


# ---------- 表示 ----------

def key_of(store):
    return hashlib.sha256((store["name"] + "|" + store["address"]).encode("utf-8")).hexdigest()[:16]


def qkey_of(query):
    return hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]


def _keystream(k, n):
    """店名を state.json（公開）に暗号化して覚えるための鍵の列。鍵は Secrets の STORES から作る。"""
    key = hashlib.sha256(("names|" + os.environ.get("STORES", "")).encode("utf-8")).digest()
    out, i = b"", 0
    while len(out) < n:
        out += hashlib.sha256(key + k.encode("utf-8") + i.to_bytes(4, "big")).digest()
        i += 1
    return out[:n]


def enc_name(k, store):
    b = (store["name"] + "|" + store["address"]).encode("utf-8")
    return base64.b64encode(bytes(x ^ y for x, y in zip(b, _keystream(k, len(b))))).decode("ascii")


def dec_name(k, e):
    """一覧から消えた店の名前を出すため。鍵が違えば None（ハッシュで確かめる）。"""
    try:
        b = base64.b64decode(e)
        t = bytes(x ^ y for x, y in zip(b, _keystream(k, len(b)))).decode("utf-8")
        if hashlib.sha256(t.encode("utf-8")).hexdigest()[:16] == k:
            return t.split("|")[0]
    except (ValueError, UnicodeDecodeError):
        pass
    return None


def cards_of(store):
    return {m["no"]: "・".join(m["cards"]) for m in store["machines"] if m["cards"]}


def parse_time(t):
    try:
        return datetime.datetime.strptime(t, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def gap_hours(before, after):
    a, b = parse_time(before), parse_time(after)
    return (b - a).total_seconds() / 3600 if a and b else None


def gap_text(h):
    if h is None:
        return "間隔不明"
    return f"{h:.1f}時間ぶり" if h < 72 else f"約{h / 24:.1f}日ぶり"


def short_time(t):
    m = re.match(r"\d{4}-(\d\d)-(\d\d) (\d\d:\d\d)", t or "")
    return f"{int(m.group(1))}/{int(m.group(2))} {m.group(3)}" if m else (t or "なし")


def latest(times):
    ts = [t for t in times if parse_time(t)]
    return max(ts) if ts else ""


def describe(ev, names):
    """通知 1 件分の文。ev は店名を含まない（夜の間 state.json にためておくため）。店名はその回に読んだ一覧から引く。"""
    name = names.get(ev["k"], "（店名不明）")
    kind = ev["kind"]
    if kind == "update":
        parts = [f"{m['no']}台目：{short_time(m['before'])} → {short_time(m['after'])}、{gap_text(m['gap'])}" for m in ev["machines"]]
        return f"🟢 **{name}**（{'／'.join(parts)}）"
    if kind == "revived":
        if ev.get("running") is not None and all(not m["after"] for m in ev["machines"]):
            when = "一覧に戻ったあと、稼働中になりました" if ev.get("late") else "稼働中の台あり"
            nos = "・".join(f"{no}台目" for no in ev["running"])
            return f"🔁 **{name}** 台データ復活（{when}：{nos}。前回の最終更新 {short_time(ev['before'])}）"
        if all(not m["after"] for m in ev["machines"]):
            return f"🔁 **{name}** 台データ復活（{len(ev['machines'])}台。前回の最終更新 {short_time(ev['before'])}。今は公式に時刻の表示なし）"
        parts = [f"{m['no']}台目：{short_time(m['after'])}" for m in ev["machines"]]
        return f"🔁 **{name}** 台データ復活（{gap_text(ev['gap'])}。前回の最終更新 {short_time(ev['before'])} → {'／'.join(parts)}）"
    if kind == "new":
        parts = [f"{m['no']}台目：{short_time(m['after'])}" for m in ev["machines"]]
        return f"🆕 **{name}** 台データ新規掲載（{len(ev['machines'])}台。{'／'.join(parts)}）"
    if kind == "machine_back":
        parts = [f"{m['no']}台目：{short_time(m['before'])} → {short_time(m['after'])}、{gap_text(m['gap'])}" for m in ev["machines"]]
        return f"🔁 **{name}** 消えていた台が戻りました（{'／'.join(parts)}）"
    if kind == "added":
        parts = [f"{m['no']}台目：{short_time(m['after'])}" for m in ev["machines"]]
        return f"➕ **{name}** 台が増えました（{'／'.join(parts)}）"
    if kind == "restock":
        parts = [f"{m['no']}台目" + (f"（{m['after']}）" if m["after"] else "") + ("（閉店前はカード切れ停止中、開店で稼働中）" if m.get("overnight") else "")
                 for m in ev["machines"]]
        return f"✨ **{name}** カード切れ停止中 → **稼働中**：{'／'.join(parts)}　カードが補充されたかもしれません"
    if kind == "cards":
        parts = [f"{m['no']}台目：{m['before']} → **{m['after']}**" for m in ev["machines"]]
        return f"🆙 **{name}** 排出されるカードが変わりました（{'／'.join(parts)}）"
    if kind == "fail":
        return f"⚠️ 公式サイトを読めない状態が続いています（{ev['since']} から）。この間の変化は、読めるようになってから知らせます。"
    if kind == "recovered":
        return "✅ 公式サイトを読めるようになりました。"
    if kind == "no_time":
        return ("⚠️ 公式サイトの取扱店舗に、台ごとの「最終更新」の時刻が表示されなくなりました。"
                "表示が戻るまで、更新（🟢）の通知はできません。店が載った・消えた（🔁 🆕）、台数（➕）、排出カードの弾（🆙）の変化は引き続き見ます。")
    if kind == "time_back":
        return "✅ 公式サイトに「最終更新」の時刻が戻りました。更新の通知を再開します。"
    return ""


# ---------- 記録と送信 ----------

def write_history(rows):
    if not rows:
        return
    new = not os.path.exists(HISTORY_FILE)
    with open(HISTORY_FILE, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["記録した時刻", "店（ハッシュ）", "台", "前回の更新", "今回の更新", "間隔（時間）", "種類（・通知＝知らせた）"])
        w.writerows(rows)


def write_status_log(rows):
    if not rows:
        return
    new = not os.path.exists(STATUS_LOG_FILE)
    with open(STATUS_LOG_FILE, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["確認した時刻", "前回の確認", "県", "店（ハッシュ）", "台", "前の状態", "今の状態", "排出カード", "見張り中"])
        w.writerows(rows)


def log_all_status(state, checked_at, watched):
    """愛知・岐阜の全店・全台の状態（稼働中／オフライン／カード切れ停止中など）の変わり目を status_log.csv に残す。
    後で開店・閉店の時刻やカード切れの長さを調べるため。通知はしない。読めなかった県は飛ばす（消えたことにしない）。"""
    all_st = state.setdefault("all", {})
    prev_check = state.get("all_checked_at", "")
    first = not all_st
    rows = []
    for pref_name in STATUS_LOG_PREFS:
        try:
            stores = search(pref_name)
        except RuntimeError as e:
            log(f"状態の記録：{pref_name} を読めませんでした（{e}）")
            continue
        seen = set()
        for s in stores:
            k = key_of(s)
            seen.add(k)
            now_s = {m["no"]: (m.get("status") or "表示なし") for m in s["machines"]}
            now_c = cards_of(s)
            mark = "○" if k in watched else ""
            old = all_st.get(k)

            def row(no, before, after):
                rows.append([checked_at, prev_check, pref_name, k, no, before, after, now_c.get(no, ""), mark])

            if old is None or not old.get("listed", True):
                for no, x in now_s.items():
                    row(no, "（初回）" if first else "（一覧に出た）", x)
            else:
                for no, x in now_s.items():
                    b = old["s"].get(no)
                    if b is None:
                        row(no, "（台が出た）", x)
                    elif b != x:
                        row(no, b, x)
                for no, b in old["s"].items():
                    if no not in now_s:
                        row(no, b, "（台が消えた）")
            all_st[k] = {"s": now_s, "p": pref_name, "listed": True, "n": enc_name(k, s)}
        for k, v in all_st.items():
            if v.get("p") == pref_name and v.get("listed", True) and k not in seen:
                for no, b in v["s"].items():
                    rows.append([checked_at, prev_check, pref_name, k, no, b, "（一覧から消えた）", "", "○" if k in watched else ""])
                v["listed"] = False
    state["all_checked_at"] = checked_at
    return rows


def yrt_check(state, now, quiet):
    """Yahoo! リアルタイム検索で「アイカツ（地域の言葉のどれか）」を 1 回だけ検索し、前回より新しい投稿の行を返す。
    昼（夜の時間帯の外）の 30 分ごとに 1 回だけ。最初の回は基準にするだけ。読めなくても見張りは止めない。"""
    if not ((YRT_WORDS and YRT_FAN) or YRT_ACCOUNTS) or quiet:
        return []
    bucket = now.strftime("%Y-%m-%d %H") + (":00" if now.minute < 30 else ":30")
    y = state.setdefault("yrt", {})
    if y.get("bucket") == bucket:
        return []
    y["bucket"] = bucket
    # 店の公式アカウント（10 件ずつまとめて）の「アイカツ」の投稿と、地域の言葉がある「アイカツ」の投稿
    queries = [("store", "アイカツ (" + " OR ".join("ID:" + a for a in YRT_ACCOUNTS[i:i + 10]) + ")")
               for i in range(0, len(YRT_ACCOUNTS), 10)]
    if YRT_WORDS and YRT_FAN:
        queries.append(("area", "アイカツ (" + " OR ".join(YRT_WORDS) + ")"))
    got = []   # (種類, 投稿)
    for qi, (kind, query) in enumerate(queries):
        if qi:
            time.sleep(2)
        try:
            req = urllib.request.Request(YRT_URL + "?" + urllib.parse.urlencode({"p": query}), headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                page = r.read().decode("utf-8", "replace")
            data = json.loads(re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page, re.S).group(1))
            got += [(kind, e) for e in data["props"]["pageProps"]["pageData"]["timeline"]["entry"]]
        except Exception as e:  # 形が変わった、読めないなど。見張りは止めない
            log(f"リアルタイム検索を読めませんでした（{kind}、{type(e).__name__}）")
    if not got:
        return []
    first = "last_ts" not in y
    last_ts = int(y.get("last_ts", 0))
    seen = set(y.get("seen", []))
    accounts = {a.lower() for a in YRT_ACCOUNTS}
    new, picked = [], set()
    for kind, e in got:
        i = str(e.get("id"))
        if i in seen or i in picked or int(e.get("createdAt", 0)) <= last_ts:
            continue
        picked.add(i)
        # 店のアカウントの投稿は、地域の言葉の検索で当たっても 🏪 として扱う
        new.append(("store" if (e.get("screenName") or "").lower() in accounts else kind, e))
    y["seen"] = list(dict.fromkeys([str(e.get("id")) for _, e in got] + y.get("seen", [])))[:400]
    y["last_ts"] = max([int(e.get("createdAt", 0)) for _, e in got] + [last_ts])
    log(f"リアルタイム検索 {len(got)} 件、新しい投稿 {len(new)} 件" + ("（最初の回は基準にするだけ）" if first else ""))
    if first:
        return []
    lines = []
    for kind, e in sorted(new, key=lambda x: int(x[1].get("createdAt", 0))):
        body = re.sub(r"\s+", " ", e.get("displayText", "").replace("\tSTART\t", "").replace("\tEND\t", "")).strip()
        if kind == "area" and (YRT_SKIP.search(body) or not any(w in body for w in YRT_WORDS)):
            continue
        when = datetime.datetime.fromtimestamp(int(e["createdAt"]), JST).strftime("%m/%d %H:%M")
        url = (e.get("url") or "").split("?")[0]
        limit = 160 if kind == "store" else 100
        short = body if len(body) <= limit else body[:limit] + "…"
        mark = "🏪" if kind == "store" else "📣"
        lines.append(f"{mark} **{e.get('name', '')}**（{when}）{short}\n<{url}>")
    return lines


def send(content, env="DISCORD_WEBHOOK_URL"):
    if DRY_RUN:
        log(f"---- Discord（{env}）に送る内容 ----\n" + content)
        return
    url = os.environ.get(env, "").strip()
    if not url:
        raise RuntimeError(f"{env} が設定されていません")
    body = json.dumps({"content": content[:1990], "allowed_mentions": {"parse": []}}).encode("utf-8")
    for i in range(3):
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=30):
                return
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(3)
                continue
            raise RuntimeError(f"Discord への送信に失敗しました（{e.code}）")
    raise RuntimeError("Discord への送信に失敗しました（混雑）")


def send_chunks(header, lines, footer, env="DISCORD_WEBHOOK_URL"):
    """見出し＋本文の行＋断り書きを、2000 文字以内に分けて送る。"""
    chunks, cur = [], header
    for line in lines:
        if len(cur) + 1 + len(line) > 1800:
            chunks.append(cur)
            cur = header + "（続き）"
        cur += "\n" + line
    chunks.append(cur + ("\n" + footer if footer else ""))
    for c in chunks:
        send(c, env)
        time.sleep(1)
    return len(chunks)


# すべての更新を送る 2 つ目のチャンネル（DISCORD_WEBHOOK_URL_ALL）に載せる記録の種類と印
LOG_MARKS = {"更新": "・", "更新・通知": "🟢", "復活・通知": "🔁", "新規・通知": "🆕", "台が増えた・通知": "➕", "台が戻った・通知": "🔁",
             "弾が変わった・通知": "🆙", "台が戻った（時刻なし）": "↩️", "台が消えた": "➖", "一覧から消えた": "➖",
             "カード切れ→稼働・通知": "✨", "状態が変わった": "🔸", "一覧に戻った（稼働中なし）": "↩️"}


def describe_log(rows, names):
    """history の行（店名なし）から、2 つ目のチャンネル用の行を店ごとに作る。"""
    by_store = {}
    for r in rows:
        by_store.setdefault(r[1], []).append(r)
    lines = []
    for k, rs in by_store.items():
        order = "🔁🆕✨🆙➕🟢↩️➖🔸・"
        mark = min((LOG_MARKS[r[6]] for r in rs), key=lambda m: order.find(m) if m in order else 99)
        parts = []
        for r in rs:
            _, _, no, before, after, gap, kind = r
            who = f"{no}台目" if no else "全台"
            g = "" if gap == "" else f"、{gap_text(float(gap))}"
            if kind == "新規・通知":
                parts.append(f"新規掲載 {short_time(after)}")
            elif kind == "台が増えた・通知":
                parts.append(f"{who} 増えた {short_time(after)}")
            elif kind == "一覧に戻った（稼働中なし）":
                parts.append("一覧に戻った（稼働中の台なし、または夜。昼に稼働中になったら復活として知らせます）")
            elif kind == "復活・通知" and not after:
                parts.append(f"復活（前回 {short_time(before)}。今は公式に時刻の表示なし）")
            elif kind == "復活・通知":
                parts.append(f"復活 {short_time(before)} → {short_time(after)}{g}")
            elif kind == "台が戻った・通知":
                parts.append(f"{who} 戻った {short_time(before)} → {short_time(after)}{g}")
            elif kind == "台が戻った（時刻なし）":
                parts.append(f"{who} 戻った（前回 {short_time(before)}。今は時刻の表示なし）")
            elif kind in ("カード切れ→稼働・通知", "状態が変わった"):
                parts.append(f"{who} {before} → {after}")
            elif kind == "弾が変わった・通知":
                parts.append(f"{who} 排出カード {before} → {after}")
            elif kind == "台が消えた":
                parts.append(f"{who} 消えた（前回 {short_time(before)}）")
            elif kind == "一覧から消えた":
                parts.append(f"一覧から消えた（前回の最終更新 {short_time(before)}）")
            else:
                parts.append(f"{who} {short_time(before)} → {short_time(after)}{g}")
        lines.append(f"{mark} **{names.get(k, '（店名不明）')}**（{'／'.join(parts)}）")
    return lines


# ---------- 状態 ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    stores = state.get("stores", {})
    migrated = "queries" not in state
    # 古い形（店ごとに {台: 時刻} だけ）を新しい形に直す
    for k, v in list(stores.items()):
        if "m" not in v:
            stores[k] = {"m": v, "listed": True, "miss": 0, "q": ""}
    state["stores"] = stores
    state.setdefault("queries", [])
    state.setdefault("pending", [])
    state.setdefault("fail", 0)
    state.setdefault("fail_since", "")
    state.pop("missing", None)
    return state, migrated


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, STATE_FILE)


# ---------- 本体 ----------

def main():
    queries = [q.strip() for q in re.split(r"[\n,，]", os.environ.get("STORES", "")) if q.strip()]
    if not queries:
        log("STORES（見張る店名）が設定されていません")
        return 1

    state, migrated = load_state()
    st = state["stores"]
    now = now_jst()
    checked_at = now.strftime("%Y-%m-%d %H:%M")
    quiet = (now.hour >= QUIET_START or now.hour < QUIET_END) if QUIET_START != QUIET_END else False

    events, history, info_lines, test_lines = [], [], [], []
    names = {}
    errors = 0
    seen_machines = timeless = 0
    now_status = {}   # 1 時間ごとの「稼働中の店」の一覧用：{店: (店名, [(台, 状態, 弾)])}
    # 時刻の表示が消えていた間の更新は見えていないので、表示が戻った最初の回は 🟢（36 時間以上ぶり）を出さない
    was_no_time = bool(state.get("no_time"))
    for qi, q in enumerate(queries, 1):
        qk = qkey_of(q)
        try:
            stores = search(q)
        except RuntimeError as e:
            errors += 1
            log(f"{qi} 件目：{e}")
            continue

        keys_now = {key_of(s) for s in stores}
        # 前の形の状態から移ったときは、もう載っている店がある地域は見張り済みとみなす
        if migrated and qk not in state["queries"] and any(k in st for k in keys_now):
            state["queries"].append(qk)
        baseline = qk not in state["queries"]
        log(f"{qi} 件目：{len(stores)} 店" + ("（見張り開始）" if baseline else ""))

        if baseline:
            if stores:
                info_lines.append(f"👀 見張りに加えました：" + "、".join(f"**{s['name']}**（{len(s['machines'])}台）" for s in stores))
            else:
                info_lines.append(f"👀 見張りに加えました：「{q}」は今、公式サイトに台のデータが載っていません。載ったら知らせます。")

        for s in stores:
            k = key_of(s)
            names[k] = s["name"]
            now_status[k] = (s["name"], [(m["no"], m.get("status") or "表示なし", "・".join(m["cards"])) for m in s["machines"]])
            now_m = {m["no"]: m["updated"] for m in s["machines"]}
            raw_m = dict(now_m)
            old = st.get(k)
            now_c = cards_of(s)
            old_c = old.get("c") if old else None
            now_s = {m["no"]: m["status"] for m in s["machines"] if m.get("status")}
            old_s = old.get("s") if old else None
            keep = {"n": enc_name(k, s), "c": {**(old_c or {}), **now_c}, "s": {**(old_s or {}), **now_s}}
            # 昼（夜の時間帯の外）に最後に見たとき「カード切れ停止中」だった台。夜中の 0:20・5:00 のまとめ処理をはさんでも、
            # 朝に稼働中になったら補充とみなすため（夜の状態の変化は ✨ 🔁 の判断に使わない）
            kire_mark = set(old.get("kire_mark", [])) if old else set()
            if old and old.get("kire_mark"):
                keep["kire_mark"] = sorted(kire_mark)
            # 公式サイトに時刻が出ていない台（2026-11-25 13:30 から全台で表示が消えた）は「更新なし」とみなし、
            # 覚えている時刻をそのまま使う（空で上書きすると、36 時間の判定や復活の判定ができなくなるため）
            seen_machines += len(now_m)
            timeless += sum(1 for t in now_m.values() if not t)
            if old is not None:
                known = {**old.get("gone_m", {}), **old["m"]}
                now_m = {no: (t or known.get(no, "")) for no, t in now_m.items()}
            if NOTIFY_TEST:
                test_lines.append(f"🧪 **{s['name']}**（" + "／".join(f"{m['no']}台目：{short_time(m['updated'])}" for m in s["machines"]) + "）")

            if old is None:
                if not baseline:
                    ms = [{"no": no, "after": t} for no, t in now_m.items()]
                    events.append({"kind": "new", "k": k, "machines": ms})
                    history.append([checked_at, k, "", "", latest(now_m.values()), "", "新規・通知"])
                st[k] = {"m": now_m, "listed": True, "miss": 0, "q": qk, **keep}
                continue

            if not old.get("listed", True):
                prev_all = {**old.get("gone_m", {}), **old["m"]}
                before = latest(prev_all.values())
                after = latest(now_m.values())
                newer = [{"no": no, "after": t} for no, t in now_m.items() if t and t > prev_all.get(no, "")]
                no_time_store = bool(raw_m) and all(not t for t in raw_m.values())
                running = [no for no, x in now_s.items() if x == "稼働中"]
                status_known = any(now_s.values())
                if not newer and no_time_store and old.get("gone_at") and (running or not status_known) and not quiet:
                    # 公式サイトに時刻が出ていない間は、一覧に戻って稼働中の台があることを復活として知らせる
                    events.append({"kind": "revived", "k": k, "before": before, "gap": None,
                                   "machines": [{"no": no, "after": ""} for no in raw_m], "running": running})
                    history.append([checked_at, k, "", before, "", "", "復活・通知"])
                elif not newer and no_time_store and old.get("gone_at"):
                    # 戻ったが稼働中の台がない、または夜（0:20 のまとめ処理などで一斉に稼働中になる）。更新ログだけにして、
                    # 昼に台が稼働中になったら復活として知らせる
                    history.append([checked_at, k, "", before, "", "", "一覧に戻った（稼働中なし）"])
                    keep["wait_run"] = {"since": checked_at, "before": before}
                elif newer:
                    gap = gap_hours(before, after)
                    events.append({"kind": "revived", "k": k, "before": before, "gap": gap, "machines": newer})
                    history.append([checked_at, k, "", before, after, "" if gap is None else f"{gap:.1f}", "復活・通知"])
                else:
                    # 最終更新が前と同じまま戻った＝表示の乱れなど。知らせない
                    history.append([checked_at, k, "", before, after, "", "再掲載（更新なし）"])
                st[k] = {"m": now_m, "listed": True, "miss": 0, "q": qk, **keep}
                continue

            ups, added, back = [], [], []
            # 店は載ったまま一部の台だけ消えることがある。消えた台の最後の時刻を覚えておき、
            # 同じ時刻で戻ったら知らせない（表示の乱れ）、新しい時刻で戻ったら「戻った」として知らせる
            gone_m = dict(old.get("gone_m", {}))
            for no, t in now_m.items():
                before = old["m"].get(no)
                if before is None:
                    last = gone_m.pop(no, None)
                    if last is None:
                        added.append({"no": no, "after": t})
                        history.append([checked_at, k, no, "", t, "", "台が増えた・通知"])
                    elif t and t > last:
                        gap = gap_hours(last, t)
                        back.append({"no": no, "before": last, "after": t, "gap": gap})
                        history.append([checked_at, k, no, last, t, "" if gap is None else f"{gap:.1f}", "台が戻った・通知"])
                    elif not raw_m.get(no):
                        # 時刻が出ていない間は、消えていた台が戻ったこと自体を記録してログに流す（表示の乱れとは見分けられないので大事な通知にはしない）
                        history.append([checked_at, k, no, last, "", "", "台が戻った（時刻なし）"])
                    else:
                        history.append([checked_at, k, no, last, t, "", "台の再掲載（更新なし）"])
                elif t != before:
                    gap = gap_hours(before, t)
                    notify = gap is not None and gap >= MIN_GAP_HOURS and not was_no_time
                    if notify:
                        ups.append({"no": no, "before": before, "after": t, "gap": gap})
                    history.append([checked_at, k, no, before, t, "" if gap is None else f"{gap:.1f}", "更新・通知" if notify else "更新"])
            for no in old["m"]:
                if no not in now_m:
                    gone_m[no] = old["m"][no]
                    history.append([checked_at, k, no, old["m"][no], "", "", "台が消えた"])
            if ups:
                events.append({"kind": "update", "k": k, "machines": ups})
            if back:
                events.append({"kind": "machine_back", "k": k, "machines": back})
            if added:
                events.append({"kind": "added", "k": k, "machines": added})
            # 排出されるカード（弾）の変化。初めて見る店・台は基準にするだけ
            cards_changed = []
            if old_c is not None:
                for no, c in now_c.items():
                    if no in old_c and c != old_c[no]:
                        cards_changed.append({"no": no, "before": old_c[no], "after": c})
                        history.append([checked_at, k, no, old_c[no], c, "", "弾が変わった・通知"])
            if cards_changed:
                events.append({"kind": "cards", "k": k, "machines": cards_changed})
            # 台の状態の変化。カード切れ停止中 → 稼働中 は補充の合図なので大事な方へ（夜は朝にまとめる）。ほかは更新ログだけ
            restocked = []
            for no, stt in now_s.items():
                prev = old_s.get(no) if old_s else None
                if prev is not None and stt != prev:
                    was_kire = "カード切れ" in prev or no in kire_mark
                    if not quiet and stt == "稼働中" and was_kire:
                        restocked.append({"no": no, "before": prev, "after": now_c.get(no, ""), "overnight": "カード切れ" not in prev})
                        history.append([checked_at, k, no, prev, stt, "", "カード切れ→稼働・通知"])
                    else:
                        history.append([checked_at, k, no, prev, stt, "", "状態が変わった"])
                if not quiet:
                    if "カード切れ" in stt:
                        kire_mark.add(no)
                    elif stt == "稼働中":
                        kire_mark.discard(no)
            if kire_mark:
                keep["kire_mark"] = sorted(kire_mark)
            else:
                keep.pop("kire_mark", None)
            if restocked:
                events.append({"kind": "restock", "k": k, "machines": restocked})
            # 戻ったときに稼働中の台がなかった店：昼に台が稼働中に変わったら、ここで復活として知らせる。
            # 夜（0:20 のまとめ処理など）に付いた「稼働中」が朝まで残っているだけのときは知らせない（2026-12-04 に誤報が出た）
            wait = old.get("wait_run")
            if wait:
                running = [no for no, x in now_s.items()
                           if x == "稼働中" and old_s and old_s.get(no) not in (None, "稼働中")]
                if running and not quiet:
                    events.append({"kind": "revived", "k": k, "before": wait.get("before", ""), "gap": None,
                                   "machines": [{"no": no, "after": ""} for no in running], "running": running, "late": True})
                    history.append([checked_at, k, "", wait.get("before", ""), "", "", "復活・通知"])
                else:
                    keep["wait_run"] = wait
            st[k] = {"m": now_m, "listed": True, "miss": 0, "q": qk, **keep}
            if gone_m:
                st[k]["gone_m"] = gone_m

        # この地域の店で、今回の一覧に出なかった店
        for k, v in st.items():
            if v.get("q") == qk and v.get("listed", True) and k not in keys_now:
                v["miss"] = v.get("miss", 0) + 1
                if v["miss"] >= GONE_AFTER_MISSES:
                    v["listed"] = False
                    v["gone_at"] = checked_at
                    history.append([checked_at, k, "", latest(v["m"].values()), "", "", "一覧から消えた"])
        if qk not in state["queries"]:
            state["queries"].append(qk)

    # 愛知・岐阜の全台の状態の変わり目を記録（通知はしない）
    status_rows = log_all_status(state, checked_at, set(st)) if STATUS_LOG_PREFS else []
    log(f"状態の記録 {len(status_rows)} 行")

    # 公式サイトで最終更新の時刻が表示されなくなった／戻ったら、1 回だけ知らせる
    if not errors and seen_machines:
        no_time_now = timeless == seen_machines
        if no_time_now and not state.get("no_time"):
            state["no_time"] = checked_at
            events.append({"kind": "no_time", "k": ""})
        elif not no_time_now and state.get("no_time"):
            state.pop("no_time", None)
            events.append({"kind": "time_back", "k": ""})

    # 読めなかった回の数え方（失敗を「変化なし」とは言わない）
    if errors:
        if state["fail"] == 0:
            state["fail_since"] = checked_at
        state["fail"] += 1
        if state["fail"] == FAIL_REPORT_AT:
            events.append({"kind": "fail", "k": "", "since": short_time(state["fail_since"] + ":00")})
    else:
        if state["fail"] >= FAIL_REPORT_AT:
            events.append({"kind": "recovered", "k": ""})
        state["fail"] = 0
        state["fail_since"] = ""

    for k, v in st.items():
        if k not in names and v.get("n"):
            n = dec_name(k, v["n"])
            if n:
                names[k] = n

    log(f"変化 {len(history)} 件、通知 {len(events)} 件" + ("（夜なのでためる）" if quiet else ""))

    # 夜はためておき、朝に送る
    sent = 0
    if quiet:
        state["pending"] += events
    else:
        held = state["pending"]
        state["pending"] = []
        lines = [describe(ev, names) for ev in held + events]
        lines = [x for x in lines if x]
        if lines:
            header = f"**公式更新ウォッチ（{now.strftime('%H:%M')}時点）**" + ("　※夜の間の分も含みます" if held else "")
            footer = DISCLAIMER if any(ev["kind"] not in ("fail", "recovered", "no_time", "time_back") for ev in held + events) else ""
            sent += send_chunks(header, lines, footer)
    # 2 つ目のチャンネル：36 時間以内も含むすべての最終更新の変化（設定されているときだけ）
    if os.environ.get("DISCORD_WEBHOOK_URL_ALL", "").strip() or (DRY_RUN and os.environ.get("DRY_RUN_ALL") == "1"):
        log_rows = [r for r in history if r[6] in LOG_MARKS]
        if not state.get("all_v2"):
            send("**このチャンネルの使い方**" + ("（変更しました）" if state.get("all_started") else "") + "\n"
                 "見張っている店の変化をすべて送ります。公式サイトに最終更新の時刻が出なくなったため（11/25 13:30 から）、"
                 "今は 🔁 店が一覧に戻った、↩️ 台が戻った、🆕 新規掲載、➕ 台が増えた、➖ 台・店が一覧から消えた、🆙 排出カード（弾）が変わった、を流します。"
                 "時刻の表示が戻ったら、🟢 36 時間以上ぶりと ・ ふつうの更新も流します。夜 22 時〜8 時の分は朝にまとめて送ります。",
                 "DISCORD_WEBHOOK_URL_ALL")
            state["all_started"] = state.get("all_started") or checked_at
            state["all_v2"] = checked_at
            sent += 1
        if quiet:
            state.setdefault("pending_all", []).extend(log_rows)
        else:
            held_all = state.get("pending_all", [])
            state["pending_all"] = []
            lines = describe_log(held_all + log_rows, names)
            if lines:
                header = f"**公式更新ログ（{now.strftime('%H:%M')}時点）**" + ("　※夜の間の分も含みます" if held_all else "")
                sent += send_chunks(header, lines, "", "DISCORD_WEBHOOK_URL_ALL")
    # X の投稿（Yahoo! リアルタイム検索）。見張っている地域の言葉がある「アイカツ」の投稿を、大事な方へ
    yrt_lines = yrt_check(state, now, quiet)
    if yrt_lines:
        sent += send_chunks(f"**X の投稿（Yahoo! リアルタイム検索、{now.strftime('%H:%M')}時点）**", yrt_lines,
                            "※投稿の内容は確かめていません。", "DISCORD_WEBHOOK_URL")

    # 1 時間ごとに、今稼働中の台がある店の一覧を更新ログに出す（夜 22〜8 時は出さない）
    hour_key = now.strftime("%Y-%m-%d %H")
    if (os.environ.get("DISCORD_WEBHOOK_URL_ALL", "").strip() or (DRY_RUN and os.environ.get("DRY_RUN_ALL") == "1"))             and not quiet and now_status and state.get("hourly_last") != hour_key:
        run_lines, kire_lines, off_n, run_n = [], [], 0, 0
        for k, (name, ms) in now_status.items():
            running = [(no, c) for no, x, c in ms if x == "稼働中"]
            kire = [no for no, x, c in ms if "カード切れ" in x]
            off_n += sum(1 for no, x, c in ms if x not in ("稼働中",) and "カード切れ" not in x)
            run_n += len(running)
            if running:
                cards = sorted(set(c for _, c in running if c))
                run_lines.append(f"▶ **{name}**（{'・'.join(no + '台目' for no, _ in running)}" + (f"：{'／'.join(cards)}" if cards else "") + f"／全{len(ms)}台）")
            if kire:
                kire_lines.append(f"⛔ **{name}**（{'・'.join(no + '台目' for no in kire)} カード切れ停止中）")
        head = (f"**稼働中の店（{now.strftime('%H:%M')}時点）**　稼働中 {len(run_lines)} 店・{run_n} 台／カード切れ停止中 {len(kire_lines)} 店／オフラインほか {off_n} 台"
                + ("　※一部の地域を読めませんでした" if errors else ""))
        sent += send_chunks(head, (run_lines or ["（稼働中の店はありません）"]) + kire_lines, "", "DISCORD_WEBHOOK_URL_ALL")
        state["hourly_last"] = hour_key

    # 見張りを加えたときと動作確認は、夜でもすぐ送る（手で操作したときなので）
    if info_lines:
        sent += send_chunks("**見張りの設定**", info_lines, "")
    if NOTIFY_TEST:
        sent += send_chunks(f"**動作確認（{now.strftime('%H:%M')}時点）**　今の最終更新", test_lines or ["（載っている店はありません）"], "")
    log(f"送った通知 {sent} 通")

    # 送れたあとで記録と状態を保存する（送信に失敗したら、次の回にもう一度判定して送る）
    write_history(history)
    write_status_log(status_rows)
    save_state(state)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as e:
        log(str(e))
        sys.exit(1)

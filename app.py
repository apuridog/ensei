import copy
import re
import time
import unicodedata
import urllib.parse
from datetime import date as date_cls, datetime, timedelta

import requests
import streamlit as st

try:
    import jpholiday  # 祝日の自動判定用（requirements.txt に追加）
except ImportError:
    jpholiday = None

st.set_page_config(page_title="遠征告知ツール", page_icon="🏀", layout="centered")
st.markdown("""<style>
@media (max-width: 640px) {
  .block-container {padding-top: 2.2rem !important; padding-left: .8rem !important; padding-right: .8rem !important;}
  h1 {font-size: 1.55rem !important;}
  h2 {font-size: 1.2rem !important;}
  h3 {font-size: 1.05rem !important;}
  [data-testid="stVerticalBlock"] {gap: .6rem;}
}
</style>""", unsafe_allow_html=True)
st.title("🏀 遠征告知作成ツール")
st.markdown("[📝 完成した告知文へ ↓](#announce)")


def check_password():
    """Secrets に APP_PASSWORD があれば合言葉を聞く。一度入れたらURLに印がつくので、
    そのURLをブックマーク・チームで共有すれば次から入力不要。"""
    import hashlib
    try:
        pw = st.secrets.get("APP_PASSWORD")
    except Exception:
        pw = None
    if not pw:
        return
    token = hashlib.sha256(f"ensei:{pw}".encode()).hexdigest()[:16]
    if st.session_state.get("_authed") or st.query_params.get("k") == token:
        st.session_state["_authed"] = True
        st.query_params["k"] = token
        return
    entered = st.text_input("合言葉", type="password", placeholder="チームの合言葉を入力")
    if entered:
        if entered == pw:
            st.session_state["_authed"] = True
            st.query_params["k"] = token
            st.rerun()
        st.error("合言葉が違います")
    st.caption("合言葉を入れたあとのページをブックマークすると、次からは入力しなくて大丈夫です")
    st.stop()


check_password()

# ==========================================
# 定数
# ==========================================
WEEKDAYS = ["月", "火", "水", "木", "金", "土", "日"]
GENDERS = ["男子", "女子", "男女"]
AGE_GROUPS = ["U10", "U12", "U13", "U14", "U15", "U12/14", "U12/15", "その他（手入力）"]
PARKING_OPTIONS = ["無し（近隣コインパーキング等を利用）", "有り", "未定"]
VENUE_SUFFIX = r"(?:中学校|小学校|高等学校|高校|大学|体育館|スポーツセンター|総合体育館|アリーナ|ドーム|武道館|センター)"
TIME_RE = r"(\d{1,2})\s*[:：]\s*(\d{2})"
SHINJUKU_BUFFER = 10  # 新宿集合＝乗る電車の発車時刻の10分前

# NAVITIME API（RapidAPI経由。Secrets に RAPIDAPI_KEY を入れると有効）
SPOT_HOST = "navitime-spot.p.rapidapi.com"             # 会場名 → 住所・緯度経度
ROUTE_HOST = "navitime-route-totalnavi.p.rapidapi.com"  # 乗換検索（ドアtoドア）
SHINJUKU_COORD = "35.6876,139.7005"   # 新宿駅南口
TOKYO_COORD = "35.6812,139.7671"      # 会場検索で東京周辺を優先するための基準点
BUS_WALK_MIN = 15   # 駅から会場まで徒歩これ以上なら「バスが早いかも」と知らせる
BUS_COLOR = "#E8A33D"
QUOTA_STOP = 20   # 無料枠（月500回）の残りがこの回数以下になったら自動検索を止める
API_NAMES = {SPOT_HOST: "住所検索（NAVITIME Spot）", ROUTE_HOST: "電車検索（NAVITIME Route）"}


def load_contacts():
    """緊急連絡先は Streamlit の Secrets の [contacts] から読む（公開リポジトリに電話番号を置かない）。"""
    contacts = {}
    try:
        if "contacts" in st.secrets:
            contacts = {str(k): str(v) for k, v in st.secrets["contacts"].items()}
    except Exception:
        pass
    contacts["その他"] = ""
    return contacts


CONTACTS = load_contacts()

# ==========================================
# 初期値
# ==========================================
DEFAULTS = {
    "target_date": date_cls.today(),
    "venue_name": "",
    "address": "",
    "use_shinjuku": True,
    "time_shinjuku": "6:50",
    "time_local": "7:50",
    "match_start": "",
    "match_end": "",
    "gender": "男子",
    "age_group": "U10",
    "age_custom": "",
    "fee_option": "無し",
    "fee": "1,000円",
    "parking_status": PARKING_OPTIONS[0],
    "parking_notes": "",
    "venue_notes": "",
    "extra_notes": "",
    "train_dep": "",
    "venue_coord": None,   # (緯度, 経度)
    "venue_cands": [],     # 会場検索の候補
    "route_key": None,     # 前回電車を検索した条件
    "show_train": True,
    "use_bus": False,
    "bus_from": "", "bus_line": "", "bus_dep": "", "bus_to": "", "bus_arr": "", "bus_walk": 3,
}
for k, v in DEFAULTS.items():
    st.session_state.setdefault(k, v)


# ==========================================
# ヘルパー
# ==========================================
def norm_time(text):
    """'７：５０' や '7:5O' などを '7:50' にそろえる。読めなければ None。"""
    if not text:
        return None
    text = text.translate(str.maketrans("０１２３４５６７８９：", "0123456789:"))
    m = re.search(TIME_RE, text)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return f"{h}:{mi:02}"


def guess_date(month, day, weekday=None, year=None):
    """年が無い日付を補う。曜日が書かれていれば曜日が合う年を優先し、
    無ければ「今日以降で一番近い日」にする（12月に1月の案内を貼っても来年になる）。"""
    if year:
        try:
            return date_cls(year, month, day)
        except ValueError:
            return None
    today = date_cls.today()
    candidates = []
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            candidates.append(date_cls(y, month, day))
        except ValueError:
            pass
    if weekday in WEEKDAYS:
        matched = [d for d in candidates if WEEKDAYS[d.weekday()] == weekday]
        if matched:
            future = [d for d in matched if d >= today]
            return future[0] if future else matched[-1]
    future = [d for d in candidates if d >= today]
    return future[0] if future else None


def shift_time(t, minutes):
    """'7:50' を minutes 分ずらす。読めなければ None。"""
    t = norm_time(t)
    if not t:
        return None
    h, m = map(int, t.split(":"))
    total = min(max(h * 60 + m + minutes, 0), 23 * 60 + 59)
    return f"{total // 60}:{total % 60:02}"


def update_shinjuku():
    """乗る電車の発車時刻が入ったら、その10分前を新宿集合にする。"""
    t = shift_time(st.session_state.get("train_dep", ""), -SHINJUKU_BUFFER)
    if t:
        st.session_state.time_shinjuku = t


def normalize_text(text):
    return text.translate(str.maketrans(
        "０１２３４５６７８９：／～－−（）ＵｕＡＢ", "0123456789:/〜--()UuAB"))


def parse_text(text):
    """文章から項目を読み取る（APIキーが無いときの簡易版）。読み取れた項目だけ dict で返す。"""
    t = normalize_text(text)
    r = {}

    # 日付：2027年1月23日(土)、9月26日（土）、1/10 など。「U12/15」は日付と誤読しない
    m = re.search(r"(?<![\dUu/\-])(?:(\d{4})\s*[年/.]\s*)?(\d{1,2})\s*[月/]\s*(\d{1,2})日?\s*(?:\(\s*([月火水木金土日])[^)]*\))?", t)
    if m:
        d = guess_date(int(m.group(2)), int(m.group(3)), m.group(4), int(m.group(1)) if m.group(1) else None)
        if d:
            r["date"] = d

    # 試合時間：9:00-17:00、8:00〜12:30
    m = re.search(TIME_RE + r"\s*[~〜\-ー]\s*" + TIME_RE, t)
    if m:
        r["match_start"] = f"{int(m.group(1))}:{m.group(2)}"
        r["match_end"] = f"{int(m.group(3))}:{m.group(4)}"

    m = re.search(r"新宿[^\n]*?" + TIME_RE, t)
    if m:
        r["time_shinjuku"] = f"{int(m.group(1))}:{m.group(2)}"
    m = re.search(r"(?:現地|開場)[^\n]*?" + TIME_RE, t)
    if m:
        r["time_local"] = f"{int(m.group(1))}:{m.group(2)}"

    # 会場名：「会場ー○○」「会場：○○」を優先し、無ければ学校名・体育館名を探す
    m = re.search(r"会場\s*[ー:\-は]?\s*([^\s()【】<>＜＞]+)", t)
    if not m:
        m = re.search(r"([^\s()【】<>＜＞・:、,]+" + VENUE_SUFFIX + r")", t)
    if m:
        r["venue_name"] = m.group(1)

    # 住所：都道府県から始まり番地（数字）を含むもの。「千葉県船橋市で活動」は拾わない
    m = re.search(r"((?:東京都|北海道|(?:大阪|京都)府|[一-龥]{2,3}県)[一-龥々ヶァ-ヴーの]*\d[\d\-丁目番地号の]*)", t)
    if m:
        r["address"] = m.group(1)

    # カテゴリー：男子U12、U-15女子、U12/15 など
    m = re.search(r"(男子|女子|男女)?\s*U\s*-?\s*(\d{2})(?:\s*/\s*(?:U\s*-?\s*)?(\d{2}))?\s*(男子|女子|男女)?", t, re.IGNORECASE)
    if m:
        r["gender"] = m.group(1) or m.group(4)
        r["age_group"] = f"U{m.group(2)}" + (f"/{m.group(3)}" if m.group(3) else "")

    # 参加費
    m = re.search(r"参加費[^\n]*?([\d,]+\s*円)", t)
    if m:
        r["fee"] = m.group(1).replace(" ", "")
    elif re.search(r"参加費[^\n]*?(無料|無し|なし)", t):
        r["fee"] = "無し"

    # 駐車場
    if re.search(r"駐車(場|スペース)[^\n]*?(ございません|ありません|無し|なし|不可)", t):
        r["parking"] = "無し"
    elif re.search(r"駐車(場|スペース)[^\n]*?(あり|有り|ございます|可)", t):
        r["parking"] = "有り"
    return r


# ---------- NAVITIME API（会場の住所・乗る電車） ----------
def rapid_key():
    try:
        return st.secrets.get("RAPIDAPI_KEY")
    except Exception:
        return None


@st.cache_resource
def quota_store():
    """APIごとの今月の残り回数（RapidAPIの応答ヘッダーから記録。全利用者で共有）。"""
    return {}


class QuotaLow(Exception):
    pass


def quota_ok(host):
    q = quota_store().get(host)
    if not q or q["remaining"] > QUOTA_STOP:
        return True
    # 止めてから1日たったら1回だけ確認する（枠がリセットされていれば再開）
    return time.time() - q["at"] > 24 * 3600


def rapid_get(host, path, params, key):
    if not quota_ok(host):
        raise QuotaLow(f"{API_NAMES[host]}の今月の無料枠が残りわずかなので、自動検索を止めています")
    r = requests.get(f"https://{host}{path}", params=params, timeout=20,
                     headers={"X-RapidAPI-Key": key, "X-RapidAPI-Host": host})
    h = {k.lower(): v for k, v in r.headers.items()}
    if "x-ratelimit-requests-remaining" in h:
        try:
            quota_store()[host] = {"remaining": int(h["x-ratelimit-requests-remaining"]),
                                   "limit": int(h.get("x-ratelimit-requests-limit", 0)),
                                   "at": time.time()}
        except ValueError:
            pass
    if r.status_code == 403:
        raise RuntimeError(f"{API_NAMES[host]}が使えません。RapidAPIでこのサービスの Basic（無料）プランに申し込んでいるか確認してください")
    if r.status_code == 429:
        raise RuntimeError(f"{API_NAMES[host]}の今月の無料枠を使い切りました（来月また使えます）")
    r.raise_for_status()
    return r.json()


def short_err(e):
    if isinstance(e, requests.RequestException):
        return "通信エラー"
    return str(e)


def quota_caption():
    q = quota_store()
    parts = [f"{API_NAMES[h].split('（')[0]} 残り{v['remaining']}回" for h, v in q.items()]
    return "今月の無料枠：" + "／".join(parts) if parts else ""


@st.cache_data(ttl=7 * 24 * 3600, show_spinner=False)
def search_spot(word, _key, near=TOKYO_COORD):
    """会場名・バス停名からスポットを検索（同じ名前は1週間キャッシュして回数を節約）。"""
    data = rapid_get(SPOT_HOST, "/spot", {"word": word, "coord": near,
                                          "consider_distance": "true", "limit": 5}, _key)
    out = []
    for it in data.get("items", []):
        c = it.get("coord") or {}
        if c.get("lat") is None:
            continue
        out.append({"name": it.get("name", ""), "address": it.get("address_name") or "",
                    "coord": (c["lat"], c["lon"])})
    return out


def hm(iso):
    """'2027-01-23T07:42:00+09:00' → '7:42'"""
    t = datetime.fromisoformat(iso)
    return f"{t.hour}:{t.minute:02}"


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def nfkc(x):
    """「ＪＲ山手線」→「JR山手線」のように全角英数字をそろえる。"""
    return unicodedata.normalize("NFKC", x) if isinstance(x, str) else x


def _ride_info(sec, prev_point, next_point):
    tr = sec.get("transport") or {}
    dest = (tr.get("destination") or {}).get("name")
    if not dest:
        for ln in tr.get("links") or []:
            dest = (ln.get("destination") or {}).get("name")
            if dest:
                break
    names = [c.get("name") for c in tr.get("calling_at") or []]
    # 乗った駅を除き、降りる駅を含めた駅数（Googleマップと同じ数え方）
    stops = [n for n in names if n != prev_point.get("name")]
    if names and next_point.get("name") not in stops:
        stops.append(next_point.get("name"))
    return {"kind": "ride", "line": nfkc(tr.get("name") or sec.get("line_name", "")),
            "color": tr.get("color"), "dest": nfkc(dest), "type": nfkc(tr.get("type")),
            "getoff": nfkc(tr.get("getoff")), "platform": nfkc(prev_point.get("start_platform")),
            "arr_platform": nfkc(next_point.get("goal_platform")),
            "stops": len(stops) if names else None,
            "minutes": sec.get("time") or 0, "from_time": sec["from_time"], "to_time": sec["to_time"]}


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def find_train(lat, lon, date_iso, arrive, _key):
    """新宿駅南口から会場に arrive までに着く経路のうち、移動時間が一番短いものを返す。"""
    h, m = map(int, arrive.split(":"))
    data = rapid_get(ROUTE_HOST, "/route_transit", {
        "start": SHINJUKU_COORD, "goal": f"{lat},{lon}",
        "goal_time": f"{date_iso}T{h:02}:{m:02}:00", "limit": 5,
        "order": "time", "options": "railway_calling_at"}, _key)
    best = None
    for item in data.get("items", []):
        secs = item.get("sections", [])
        moves = [i for i, sec in enumerate(secs) if "from_time" in sec]
        if not moves or all(secs[i].get("move") == "walk" for i in moves):
            continue
        steps, legs, first_dep, board, walk_start, walk_end = [], [], None, "", 0, 0
        last = len(secs) - 1
        for i, sec in enumerate(secs):
            prev_s = secs[i - 1] if i > 0 else {}
            next_s = secs[i + 1] if i < last else {}
            is_ride = lambda x: "from_time" in x and x.get("move") != "walk"
            if "from_time" not in sec:                       # 地点
                if i == 0:
                    steps.append({"kind": "start", "name": "新宿駅南口", "time": next_s.get("from_time")})
                elif i == last:
                    steps.append({"kind": "goal", "time": prev_s.get("to_time")})
                else:
                    steps.append({"kind": "station", "name": nfkc(sec.get("name", "")),
                                  "arr": prev_s.get("to_time") if is_ride(prev_s) else None,
                                  "dep": next_s.get("from_time") if is_ride(next_s) else None,
                                  "color": ((next_s if is_ride(next_s) else prev_s).get("transport") or {}).get("color"),
                                  "exit": nfkc(sec.get("gateway")) if is_ride(prev_s) and not is_ride(next_s) else None})
                continue
            if sec.get("move") == "walk":
                if sec.get("time"):
                    steps.append({"kind": "walk", "minutes": sec["time"]})
                if first_dep is None:
                    walk_start += sec.get("time", 0)          # 南口 → 乗る駅
                elif i == moves[-1]:
                    walk_end = sec.get("time", 0)             # 降りた駅 → 会場
                continue
            ride = _ride_info(sec, prev_s, next_s)
            steps.append(ride)
            frm, to = nfkc(prev_s.get("name", "")), nfkc(next_s.get("name", ""))
            legs.append(f"{ride['line']}　{frm} {hm(sec['from_time'])}発 → {to} {hm(sec['to_time'])}着")
            if first_dep is None:
                first_dep, board = sec["from_time"], frm
        leave_iso, arrive_iso = secs[moves[0]]["from_time"], secs[moves[-1]]["to_time"]
        duration = (datetime.fromisoformat(arrive_iso) - datetime.fromisoformat(leave_iso)).total_seconds()
        at_shinjuku = board in ("新宿", "新宿駅")
        dep = hm(first_dep)
        fare = ((item.get("summary") or {}).get("move") or {}).get("fare") or {}
        cand = {"leave_iso": leave_iso, "duration": duration, "dep": dep, "arrive": hm(arrive_iso),
                "board": board or "新宿", "at_shinjuku": at_shinjuku, "walk_start": walk_start,
                # 新宿駅から乗るなら「発車の10分前」、別の駅（新宿三丁目など）なら「南口を出る10分前」
                "meet": shift_time(dep if at_shinjuku else hm(leave_iso), -SHINJUKU_BUFFER),
                "legs": legs, "walk_end": walk_end, "steps": steps,
                "fare": int(fare.get("unit_48") or fare.get("unit_0") or 0) or None,
                "first_line": legs[0].split("　")[0] if legs else ""}
        # 移動時間が短い順。同じなら新宿を遅く出られる方
        if best is None or (duration, -datetime.fromisoformat(leave_iso).timestamp()) < \
                (best["duration"], -datetime.fromisoformat(best["leave_iso"]).timestamp()):
            best = cand
    return best


def _route_image_version():
    import os
    return os.path.getmtime(os.path.join(os.path.dirname(os.path.abspath(__file__)), "route_image.py"))


@st.cache_data(show_spinner=False, max_entries=50)
def route_png(route, title, address, date_label, meet_label, meet_time=None, version=None):
    # 更新後も古い画像コードが残らないよう、毎回読み直す（結果はキャッシュ）
    import importlib
    import route_image
    importlib.reload(route_image)
    return route_image.render_route(route, title, address, date_label, meet_label, meet_time)


def params_for_yahoo(d, arrive_hm, to):
    p = {"from": "新宿駅", "to": to, "type": "4"}  # type=4：到着時刻指定
    t = norm_time(arrive_hm)
    if t:
        hh, mm = t.split(":")
        p.update({"y": d.year, "m": f"{d.month:02}", "d": f"{d.day:02}", "hh": f"{int(hh):02}",
                  "m1": mm[0], "m2": mm[1]})
    return p


def iso_at(d, hm_text):
    h, m = map(int, norm_time(hm_text).split(":"))
    return f"{d.isoformat()}T{h:02}:{m:02}:00+09:00"


def add_bus(d, bus, venue_coord, key):
    """電車＋バスの経路を作る。電車はバス停まで（バス発車の2分前に着く）を自動検索し、
    そのあとに手入力のバス区間と徒歩をつなげる。"""
    near = f"{venue_coord[0]},{venue_coord[1]}"
    stops = search_spot(bus["from"], key, near)
    if not stops:
        raise RuntimeError(f"バス停「{bus['from']}」が見つかりません。名前を確認してください")
    blat, blon = stops[0]["coord"]
    train = find_train(blat, blon, d.isoformat(), shift_time(bus["dep"], -2), key)
    if not train:
        raise RuntimeError("バスに間に合う電車が見つかりませんでした")
    r = dict(train)
    steps = [dict(x) for x in train["steps"]]
    dep_iso, arr_iso = iso_at(d, bus["dep"]), iso_at(d, bus["arr"])
    goal_iso = (datetime.fromisoformat(arr_iso) + timedelta(minutes=bus["walk"])).isoformat()
    steps[-1] = {"kind": "station", "name": bus["from"], "arr": None, "dep": dep_iso,
                 "color": BUS_COLOR, "bus": True}
    bus_min = int((datetime.fromisoformat(arr_iso) - datetime.fromisoformat(dep_iso)).total_seconds() // 60)
    steps += [{"kind": "ride", "line": bus["line"] or "路線バス", "color": BUS_COLOR, "dest": bus.get("dest"),
               "minutes": bus_min, "bus": True},
              {"kind": "station", "name": bus["to"], "arr": arr_iso, "dep": None, "color": BUS_COLOR, "bus": True}]
    if bus["walk"]:
        steps.append({"kind": "walk", "minutes": bus["walk"]})
    steps.append({"kind": "goal", "time": goal_iso})
    r.update(steps=steps, arrive=hm(goal_iso), walk_end=bus["walk"], has_bus=True,
             legs=train["legs"] + [f"{bus['line'] or '路線バス'}　{bus['from']} {norm_time(bus['dep'])}発 → "
                                   f"{bus['to']} {norm_time(bus['arr'])}着"])
    return r


def lookup_venue():
    """会場名が変わったら住所と緯度経度を自動で入れる。"""
    ss = st.session_state
    ss.venue_cands, ss.venue_coord, ss.route_key = [], None, None
    key, word = rapid_key(), (ss.get("venue_name") or "").strip()
    if not key or not word:
        return
    try:
        cands = search_spot(word, key)
    except Exception as e:
        ss["_venue_msg"] = ("warning", f"住所を自動で取れませんでした：{short_err(e)}。手入力してください。")
        return
    if not cands:
        ss.address = ""
        ss["_venue_msg"] = ("warning", "会場が見つかりませんでした。住所を手入力してください。")
        return
    ss.venue_cands = cands
    ss.venue_pick = 0
    ss.address, ss.venue_coord = cands[0]["address"], cands[0]["coord"]


def pick_venue():
    ss = st.session_state
    c = ss.venue_cands[ss.venue_pick]
    ss.address, ss.venue_coord, ss.route_key = c["address"], c["coord"], None


LABELS = {"date": "日付", "venue_name": "会場名", "address": "住所", "time_shinjuku": "新宿集合",
          "time_local": "現地集合", "match_start": "試合開始", "match_end": "試合終了",
          "gender": "性別", "age_group": "年代", "fee": "参加費", "parking": "駐車場",
          "parking_notes": "駐車場の注意点", "venue_notes": "会場注意事項", "extra_notes": "その他"}


def apply_result(r):
    """読み取り結果を入力欄に反映する（ウィジェットを描く前に呼ぶこと）。"""
    ss = st.session_state
    for k in ("date", "venue_name", "time_shinjuku", "time_local", "match_start", "match_end",
              "parking_notes", "venue_notes", "extra_notes"):
        if k in r:
            val = r[k]
            if k in ("time_shinjuku", "time_local", "match_start", "match_end"):
                val = norm_time(val) or val
            ss["target_date" if k == "date" else k] = val
    # 会場が変わったら住所・緯度経度を取り直す（案内に住所があればそれを優先）
    if "venue_name" in r:
        text_address = r.get("address")
        ss.address = ""
        lookup_venue()
        if text_address:
            ss.address = text_address
    # 別の遠征なので、集合時間はこちらで決め直す
    if "date" in r or "venue_name" in r:
        if "time_local" not in r:
            ss.time_local = ""
        ss.train_dep, ss.time_shinjuku, ss.route_key = "", "", None
    if "time_shinjuku" in r:
        ss.use_shinjuku = True
    if r.get("gender") in GENDERS:
        ss.gender = r["gender"]
    if r.get("age_group"):
        age = r["age_group"].upper().replace("-", "")
        if age in AGE_GROUPS:
            ss.age_group = age
        else:
            ss.age_group, ss.age_custom = "その他（手入力）", age
    if r.get("fee"):
        if r["fee"] in ("無し", "なし", "無料"):
            ss.fee_option = "無し"
        else:
            ss.fee_option, ss.fee = "有り（手入力）", r["fee"]
    if r.get("parking") == "無し":
        ss.parking_status = PARKING_OPTIONS[0]
    elif r.get("parking") == "有り":
        ss.parking_status = "有り"
    return [LABELS[k] for k in LABELS if k in r]


def reset_form():
    for k, v in DEFAULTS.items():
        st.session_state[k] = v
    st.session_state["pasted_text"] = ""
    st.session_state["venue_cands"], st.session_state["venue_coord"] = [], None


# ==========================================
# 0. 案内文から自動入力
# ==========================================
with st.expander("🪄 案内文から自動入力", expanded=True):
    st.text_area("案内文を貼り付け", height=100, key="pasted_text",
                 placeholder="LINEやメールで届いた案内文をそのまま貼り付け")
    c1, c2 = st.columns(2)
    run = c1.button("✨ 自動入力", type="primary", width="stretch")
    c2.button("↩️ 入力をリセット", on_click=reset_form, width="stretch")

if run:
    text = st.session_state.get("pasted_text", "")
    if not text.strip():
        st.warning("案内文を貼り付けてください。")
    else:
        found = apply_result(parse_text(text))
        if found:
            st.success("読み込み完了：" + "・".join(found))
            st.info("現地集合の時間を入れてください。乗る電車と新宿集合は自動で計算されます。", icon="👀")
        else:
            st.warning("読み取れる項目が見つかりませんでした。")


# ==========================================
# 1. 会場・住所
# ==========================================
st.subheader("1. 会場・住所")
API_KEY = rapid_key()
venue_name = st.text_input("会場名", key="venue_name", on_change=lookup_venue, placeholder="例：江東区立亀戸中学校",
                           help="入力してEnterを押すと住所が自動で入ります")
if "_venue_msg" in st.session_state:
    kind, msg = st.session_state.pop("_venue_msg")
    getattr(st, kind)(msg)
cands = st.session_state.venue_cands
if len(cands) > 1:
    st.selectbox("候補が複数あります。正しい会場を選んでください", range(len(cands)), key="venue_pick",
                 format_func=lambda i: f"{cands[i]['name']}（{cands[i]['address']}）", on_change=pick_venue)
address = st.text_input("会場住所", key="address", placeholder="例：東京都江東区亀戸9-2-2")
st.link_button(
    "📍 Googleマップで確認",
    "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(address or venue_name or "体育館"),
)
if not API_KEY:
    st.caption("※ APIキー未設定のため、住所の自動入力と電車の自動計算はオフです")
elif quota_caption():
    st.caption("📊 " + quota_caption() + f"（残り{QUOTA_STOP}回で自動停止・超えても課金はされません）")

# ==========================================
# 2. 日時・スケジュール
# ==========================================
st.subheader("2. 日時・集合")
col1, col2 = st.columns([2, 1])
with col1:
    date = st.date_input("試合日程", key="target_date", format="YYYY/MM/DD")
holiday_name = jpholiday.is_holiday_name(date) if jpholiday else None
with col2:
    st.write("")
    # 日付が変わるたびに自動判定の結果で初期化される
    is_holiday = st.checkbox("祝日マーク", value=bool(holiday_name), key=f"holiday_{date}")
if holiday_name:
    st.caption(f"🎌 {holiday_name}（自動判定）")
if date < date_cls.today():
    st.warning("⚠️ 試合日が過去の日付になっています。")

use_shinjuku = st.checkbox("新宿駅南口での集合あり", key="use_shinjuku")
col4, col5, col6 = st.columns(3)
with col4:
    time_local = st.text_input("現地集合 集合時間", key="time_local")
with col5:
    match_start = st.text_input("試合開始予定", key="match_start")
with col6:
    match_end = st.text_input("試合終了予定", key="match_end")

time_shinjuku = ""
route = None
if use_shinjuku:
    st.markdown("**🚃 乗る電車と新宿駅南口の集合時間**")
    st.caption("※ 自動で調べるのは電車と徒歩だけです。バスは自動では出ないので、駅から遠い会場は下の「🚌 バスを使う」で入れてください。")
    arrive = norm_time(time_local)
    ss = st.session_state
    if API_KEY and arrive and ss.venue_coord:
        lat, lon = ss.venue_coord
        try:
            with st.spinner("乗換を検索中…"):
                route = find_train(lat, lon, date.isoformat(), arrive, API_KEY)
        except Exception as e:
            route = False
            st.warning(f"電車を自動で調べられませんでした：{short_err(e)}。下のYahoo!乗換案内で調べてください。")
        # ---- バス（駅から遠い会場） ----
        if route:
            alight = next((x["name"] for x in reversed(route["steps"]) if x["kind"] == "station"), "")
            long_walk = route["walk_end"] >= BUS_WALK_MIN
            if long_walk and not ss.use_bus:
                st.warning(f"🚌 {alight}駅から会場まで徒歩 約{route['walk_end']}分です。バスを使うと早いかもしれません。")
            with st.expander("🚌 バスを使う（バス停と時刻を入れると、電車・集合時間・画像に反映）",
                             expanded=long_walk or ss.use_bus):
                yparams = {"from": f"{alight}駅" if alight else "新宿駅", "to": address or venue_name, "type": "4",
                           "y": date.year, "m": f"{date.month:02}", "d": f"{date.day:02}",
                           "hh": f"{int(arrive.split(':')[0]):02}", "m1": arrive.split(":")[1][0],
                           "m2": arrive.split(":")[1][1]}
                st.link_button(f"① {yparams['from']} → 会場 のバスをYahoo!乗換案内で調べる",
                               "https://transit.yahoo.co.jp/search/result?" + urllib.parse.urlencode(yparams))
                st.caption("② 調べたバスの内容を入れてください（新宿からバス停までの電車は自動で計算します）")
                b1, b2 = st.columns(2)
                b1.text_input("乗るバス停", key="bus_from", placeholder="例：祖師ヶ谷大蔵駅")
                b2.text_input("バスの路線・系統（任意）", key="bus_line", placeholder="例：小田急バス 渋24")
                b3, b4, b5 = st.columns(3)
                b3.text_input("発車時刻", key="bus_dep", placeholder="例 8:12")
                b4.text_input("降りるバス停", key="bus_to", placeholder="例：総合運動場")
                b5.text_input("到着時刻", key="bus_arr", placeholder="例 8:25")
                st.number_input("降りてから会場まで徒歩（分）", min_value=0, max_value=60, key="bus_walk")
                st.checkbox("このバスを使う", key="use_bus")
            if ss.use_bus:
                bus = {"from": ss.bus_from.strip(), "line": ss.bus_line.strip(), "dep": ss.bus_dep,
                       "to": ss.bus_to.strip(), "arr": ss.bus_arr, "walk": int(ss.bus_walk or 0)}
                if not (bus["from"] and bus["to"] and norm_time(bus["dep"]) and norm_time(bus["arr"])):
                    st.info("乗るバス停・発車時刻・降りるバス停・到着時刻を入れてください。", icon="🚌")
                else:
                    try:
                        with st.spinner("バス停までの電車を検索中…"):
                            route = add_bus(date, bus, ss.venue_coord, API_KEY)
                    except Exception as e:
                        st.warning(f"バスの経路を作れませんでした：{short_err(e)}")
        bus_cond = tuple(ss.get(k) for k in ("use_bus", "bus_from", "bus_dep", "bus_to", "bus_arr", "bus_walk")) \
            if ss.get("use_bus") else None
        cond = (lat, lon, date.isoformat(), arrive, bus_cond)
        if route and ss.route_key != cond:
            # 条件が変わったときだけ上書き（手で直した時刻は消さない）
            ss.route_key = cond
            ss.train_dep = route["dep"]
            ss.time_shinjuku = route["meet"]
        if route:
            kind = "電車＋バス" if route.get("has_bus") else "移動時間が一番短い経路"
            st.success(f"【目安】{route['board']} {route['dep']}発 → 会場 {route['arrive']}着（現地集合 {arrive} に間に合う、{kind}）")
            notes = []
            if not route["at_shinjuku"]:
                notes.append(f"新宿駅南口から{route['board']}駅まで徒歩 約{route['walk_start']}分"
                             f"（集合時間は南口を出る{SHINJUKU_BUFFER}分前にしています）")
            st.caption("  \n".join(notes + route["legs"] + ([f"徒歩 約{route['walk_end']}分で会場"] if route["walk_end"] else [])
                                    + (["※ 運賃は電車のみ（バス代は別）"] if route.get("has_bus") else [])))
            # 実際の電車に合わせる（時刻・番線）
            # 無料のNAVITIMEは平均所要時間による「目安の時刻」なので、実際の電車の時刻・番線を
            # Googleマップ／Yahoo!乗換案内で見て入れてもらう。入れた内容は画像と集合時間に反映。
            route = copy.deepcopy(route)
            steps_ = route["steps"]
            ride_idx = [i for i, x in enumerate(steps_) if x["kind"] == "ride" and not x.get("bus")]
            if ride_idx:
                pk = abs(hash(str(cond))) % 10**8
                confirmed = ss.get(f"pf_{pk}_ok", False)
                if not confirmed:
                    st.warning("⚠️ 上の時刻は**目安**です（平均所要時間で計算しているので、実際にはその時刻の電車がないことがあります）。"
                               "下の「🚉 実際の電車に合わせる」で、本当の時刻と番線を入れてください。")
                with st.expander("🚉 実際の電車に合わせる（時刻・番線）― 画像と集合時間に反映", expanded=not confirmed):
                    gq = {"api": "1", "origin": "新宿駅", "destination": address or venue_name, "travelmode": "transit"}
                    l1, l2 = st.columns(2)
                    l1.link_button("🗺️ Googleマップで見る", "https://www.google.com/maps/dir/?" + urllib.parse.urlencode(gq),
                                   width="stretch")
                    l2.link_button("🟩 Yahoo!乗換案内で見る",
                                   "https://transit.yahoo.co.jp/search/result?" + urllib.parse.urlencode(params_for_yahoo(date, arrive, address or venue_name)),
                                   width="stretch")
                    st.caption("同じ乗り換えの電車の「発車・到着時刻」「行き先」「番線」を入れてください（番線は数字だけでOK、空欄なら画像に出ません）。")
                    for n, i in enumerate(ride_idx):
                        x = steps_[i]
                        j = next((k for k in range(i - 1, -1, -1) if steps_[k]["kind"] in ("station", "start")), None)
                        k2 = next((k for k in range(i + 1, len(steps_)) if steps_[k]["kind"] in ("station", "goal")), None)
                        frm = steps_[j]["name"] if j is not None else ""
                        to = steps_[k2].get("name", "会場") if k2 is not None else ""
                        st.markdown(f"**{n + 1}. {x['line']}**　{frm} → {to}")
                        c1, c2 = st.columns(2)
                        dep_t = c1.text_input(f"{frm} 発車時刻", value=hm(x["from_time"]), key=f"pf_{pk}_{n}_dep")
                        x["platform"] = nfkc(c2.text_input(f"{frm}で乗る番線", value=x.get("platform") or "",
                                                           key=f"pf_{pk}_{n}_on", placeholder="例 15")).strip()
                        x["dest"] = nfkc(st.text_input("行き先", value=x.get("dest") or "", key=f"pf_{pk}_{n}_dest",
                                                       placeholder="例 取手")).strip().removesuffix("行") or None
                        c3, c4 = st.columns(2)
                        arr_t = c3.text_input(f"{to} 到着時刻", value=hm(x["to_time"]), key=f"pf_{pk}_{n}_arr")
                        x["arr_platform"] = nfkc(c4.text_input(f"{to}に着く番線", value=x.get("arr_platform") or "",
                                                               key=f"pf_{pk}_{n}_off", placeholder="例 10")).strip()
                        # 入れた時刻を経路に反映
                        if norm_time(dep_t):
                            x["from_time"] = iso_at(date, dep_t)
                            if j is not None and steps_[j]["kind"] == "station":
                                steps_[j]["dep"] = x["from_time"]
                        if norm_time(arr_t):
                            x["to_time"] = iso_at(date, arr_t)
                            if k2 is not None and steps_[k2]["kind"] == "station":
                                steps_[k2]["arr"] = x["to_time"]
                        x["minutes"] = max(int((datetime.fromisoformat(x["to_time"]) -
                                                datetime.fromisoformat(x["from_time"])).total_seconds() // 60), 0)
                    st.checkbox("実際の時刻を確認した（画像の「目安」の表示が消えます）", key=f"pf_{pk}_ok")
                # 出発（南口）と到着（会場）の時刻も合わせる
                first, last = steps_[ride_idx[0]], steps_[ride_idx[-1]]
                if steps_[0]["kind"] == "start":
                    steps_[0]["time"] = (datetime.fromisoformat(first["from_time"]) -
                                         timedelta(minutes=route.get("walk_start") or 0)).isoformat()
                if not route.get("has_bus") and steps_[-1]["kind"] == "goal":
                    steps_[-1]["time"] = (datetime.fromisoformat(last["to_time"]) +
                                          timedelta(minutes=route.get("walk_end") or 0)).isoformat()
                route["confirmed"] = confirmed
                route["dep"] = hm(first["from_time"])
                route["arrive"] = hm(steps_[-1]["time"])
                # 1本目の発車時刻を変えたら、新宿集合も決め直す（新宿駅から乗るなら発車10分前、それ以外は南口を出る10分前）
                dep0 = hm(first["from_time"])
                if ss.get(f"_dep0_{pk}") != dep0:
                    if ss.get(f"_dep0_{pk}") is not None:
                        ss.train_dep = dep0
                        ss.time_shinjuku = shift_time(dep0 if route["at_shinjuku"] else hm(steps_[0]["time"]),
                                                      -SHINJUKU_BUFFER)
                    ss[f"_dep0_{pk}"] = dep0
            # 経路の画像（LINEで送れる）
            try:
                date_label = f"{date.month}/{date.day}({WEEKDAYS[date.weekday()]})"
                meet = norm_time(ss.get("time_shinjuku", ""))
                meet_label = f"新宿駅南口 {meet} 集合 ／ 現地集合 {arrive}" if meet else f"現地集合 {arrive}"
                png = route_png(route, venue_name or "会場", address, date_label, meet_label, meet,
                                _route_image_version())
                with st.expander("📷 経路の画像（タップで表示・LINEで送れます）", expanded=False):
                    st.image(png, width="stretch")
                    st.download_button("⬇️ 画像を保存", png, file_name=f"経路_{date.month}-{date.day}.png",
                                       mime="image/png", width="stretch")
                    st.caption("スマホでは画像を長押しして「写真に保存」でもOKです")
            except Exception as e:
                st.caption(f"（経路の画像を作れませんでした：{e}）")
        elif route is None:
            st.warning("現地集合に間に合う電車が見つかりませんでした。下のYahoo!乗換案内で調べてください。")
    elif API_KEY and arrive and not ss.venue_coord:
        st.info("会場名を入れてEnterを押すと、住所と電車を自動で調べます。", icon="🚃")

    col7, col8 = st.columns(2)
    with col7:
        st.text_input("乗る電車の発車時刻", key="train_dep", on_change=update_shinjuku,
                      placeholder="例 7:12")
    with col8:
        time_shinjuku = st.text_input(f"新宿駅南口 集合時間（発車{SHINJUKU_BUFFER}分前）",
                                      key="time_shinjuku")
    st.checkbox("告知文に乗る電車を載せる", key="show_train")

    params = {"from": "新宿駅", "to": address or venue_name, "type": "4"}  # type=4：到着時刻指定
    if arrive:
        hh, mm = arrive.split(":")
        params.update({"y": date.year, "m": f"{date.month:02}", "d": f"{date.day:02}",
                       "hh": f"{int(hh):02}", "m1": mm[0], "m2": mm[1]})
    st.link_button("🟩 Yahoo!乗換案内で確認",
                   "https://transit.yahoo.co.jp/search/result?" + urllib.parse.urlencode(params))

# 時刻の入力チェック
bad = [label for label, val, on in [
    ("新宿集合", time_shinjuku, use_shinjuku and bool(time_shinjuku.strip())),
    ("現地集合", time_local, bool(time_local.strip())),
    ("試合開始", match_start, bool(match_start.strip())),
    ("試合終了", match_end, bool(match_end.strip())),
] if on and norm_time(val) is None]
if not time_local.strip():
    st.info("現地集合の時間を入れてください。", icon="⏰")
elif bad:
    st.warning("⚠️ 時刻の形式を確認してください（例 7:50）：" + "、".join(bad))
else:
    to_min = lambda t: int(norm_time(t).split(":")[0]) * 60 + int(norm_time(t).split(":")[1])
    if use_shinjuku and time_shinjuku.strip() and to_min(time_shinjuku) >= to_min(time_local):
        st.warning("⚠️ 新宿集合が現地集合より後になっています。")
    if match_start.strip() and to_min(time_local) > to_min(match_start):
        st.warning("⚠️ 現地集合が試合開始より後になっています。")
    if match_start.strip() and match_end.strip() and to_min(match_start) >= to_min(match_end):
        st.warning("⚠️ 試合終了が試合開始より前になっています。")


# ==========================================
# 3〜5. カテゴリー・参加費／駐車場・注意事項／緊急連絡先（折りたたみ）
# ==========================================
st.subheader("3. その他の項目")
ss = st.session_state
_age = ss.get("age_custom") if ss.get("age_group") == "その他（手入力）" else ss.get("age_group")
_fee = ss.get("fee") if ss.get("fee_option") == "有り（手入力）" else "無し"
_contact = ss.get("contact_choice") or (list(CONTACTS)[0] if CONTACTS else "")
st.caption(f"今の設定：{ss.get('gender', '')}{_age or ''}／参加費 {_fee}／駐車場 {str(ss.get('parking_status', '')).split('（')[0]}"
           f"／連絡先 {_contact}　（変えるときはタップして開く）")

with st.expander("👥 カテゴリー・参加費"):
    col7, col8 = st.columns(2)
    with col7:
        gender = st.selectbox("性別", GENDERS, key="gender")
    with col8:
        age_group = st.selectbox("年代", AGE_GROUPS, key="age_group")
    if age_group == "その他（手入力）":
        age_group = st.text_input("年代（手入力）", key="age_custom", placeholder="例：U11")
    fee_option = st.radio("参加費", ["無し", "有り（手入力）"], horizontal=True, key="fee_option")
    fee = st.text_input("金額", key="fee") if fee_option == "有り（手入力）" else "無し"

with st.expander("🅿️ 駐車場・注意事項"):
    parking_status = st.radio("駐車場の有無", PARKING_OPTIONS, horizontal=True, key="parking_status")
    parking_notes = st.text_input("駐車場の注意点（任意）", key="parking_notes")
    venue_notes = st.text_area("会場の注意事項（任意）", key="venue_notes", placeholder="例：上履き必須、観覧は2階のみ")
    extra_notes = st.text_area("その他の連絡（任意）", key="extra_notes", placeholder="例：昼食持参、白黒ユニフォーム")

with st.expander("📞 緊急連絡先"):
    if len(CONTACTS) == 1:
        st.caption("※ 連絡先が未登録です（StreamlitのSecretsに [contacts] を登録すると選べるようになります）")
    contact_choice = st.selectbox("担当者を選択", list(CONTACTS.keys()), key="contact_choice")
    col9, col10 = st.columns(2)
    default_name = "" if contact_choice == "その他" else contact_choice
    with col9:
        # 担当者を切り替えると名前・電話番号も切り替わる
        contact_name = st.text_input("担当者名", default_name, key=f"cname_{contact_choice}")
    with col10:
        contact_phone = st.text_input("電話番号", CONTACTS.get(contact_choice, ""), key=f"cphone_{contact_choice}")

# ==========================================
# 告知文の組み立て
# ==========================================
day_of_week = WEEKDAYS[date.weekday()] + ("・祝" if is_holiday else "")
fmt = lambda t: norm_time(t) or t  # 全角や「7：50」も揃えて出力

lines = [f"【{date.month}/{date.day}({day_of_week}) {venue_name}】", "", "＜集合時間＞"]
if use_shinjuku:
    train_line = []
    if st.session_state.show_train and norm_time(st.session_state.train_dep):
        via = f"（{route['first_line']}）" if route and route["dep"] == norm_time(st.session_state.train_dep) else ""
        board = route["board"] if via else "新宿"
        train_line = [f"　※{board} {norm_time(st.session_state.train_dep)}発の電車に乗ります{via}"]
    lines += [f"①新宿駅南口 集合時間 {fmt(time_shinjuku) if time_shinjuku.strip() else '（調整中）'}"] + train_line + [f"②現地集合 集合時間 {fmt(time_local)}",
              "ノートのコメント欄に移動方法をお願いします。"]
else:
    lines += [f"・現地集合 集合時間 {fmt(time_local)}"]
lines += ["", "＜カテゴリー＞", f"{gender}{age_group}",
          "", "＜試合時間（予定）＞",
          f"・{fmt(match_start)}~{fmt(match_end)}" if match_start.strip() or match_end.strip() else "・（調整中）",
          "", "＜参加費＞", fee,
          "", "＜試合会場＞", f"・{venue_name}"]
if address:
    lines.append(address)
lines += ["", "＜駐車場＞", f"・{parking_status}"]
if parking_notes:
    lines.append(f"※{parking_notes}")
if venue_notes.strip():
    lines += ["", "＜会場注意事項＞", venue_notes.strip()]
if extra_notes.strip():
    lines += ["", "＜その他＞", extra_notes.strip()]
lines += ["", "＜緊急連絡先＞", f"・{contact_name}", contact_phone,
          "＊当日急な体調不良やトラブルなどありましたらご連絡ください。"]
result_text = "\n".join(lines)

st.divider()
st.subheader("📝 完成した告知文", anchor="announce")
st.caption("右上のアイコンでコピーできます")
st.code(result_text, language=None)

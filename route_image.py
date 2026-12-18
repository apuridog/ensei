"""乗換経路を Google マップ風の縦長画像（PNG）にする。LINE でそのまま送れるサイズ。"""
import io
import os
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

W = 1080                      # 画像の横幅（px）
PAD = 56                      # 左右の余白
LINE_X = 120                  # 路線の縦線の x 座標
TEXT_X = 190                  # 駅名などの文字の開始位置
RIGHT = W - PAD               # 時刻の右端
INK, SUB, BG, RULE = (32, 33, 36), (95, 99, 104), (255, 255, 255), (225, 227, 230)
WALK_GRAY = (189, 193, 198)

FONT_DIRS = [
    "/usr/share/fonts/opentype/noto",            # Debian / Streamlit Cloud（packages.txt: fonts-noto-cjk）
    "/usr/share/fonts/noto-cjk",
    "/System/Library/Fonts",                     # Mac でローカル実行したとき
]


def _font(size, bold=False):
    names = (["NotoSansCJK-Bold.ttc", "NotoSansCJKjp-Bold.otf", "ヒラギノ角ゴシック W6.ttc"] if bold else
             ["NotoSansCJK-Regular.ttc", "NotoSansCJKjp-Regular.otf", "ヒラギノ角ゴシック W3.ttc"])
    for d in FONT_DIRS:
        for n in names:
            p = os.path.join(d, n)
            if os.path.exists(p):
                return ImageFont.truetype(p, size, index=0)
    raise FileNotFoundError("日本語フォントが見つかりません（packages.txt に fonts-noto-cjk が必要です）")


def _color(c, default=(120, 124, 130)):
    if not c:
        return default
    c = str(c).lstrip("#")
    try:
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return default


def _hm(iso):
    if not iso:
        return ""
    t = datetime.fromisoformat(iso)
    return f"{t.hour}:{t.minute:02}"


def _minutes(a, b):
    return int((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() // 60)


def _plat(v):
    """'3' → '3番線'。'3番線' や '2番のりば' はそのまま。"""
    v = (v or "").strip()
    if not v:
        return ""
    return v if v.endswith(("番線", "のりば", "ホーム")) else f"{v}番線"


def _fit(draw, text, font, max_w):
    """長すぎる文字列は末尾を「…」で切る。"""
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


def render_route(route, title, address, date_label, meet_label="", meet_time=None):
    """route["steps"]（find_train が返す）から PNG のバイト列を作る。"""
    f_title, f_big = _font(46, True), _font(40, True)
    f_name, f_body, f_small, f_pill = _font(36, True), _font(31), _font(27), _font(29, True)
    steps = route["steps"]
    img = Image.new("RGB", (W, 6000), BG)
    d = ImageDraw.Draw(img)

    # ---------- ヘッダー ----------
    y = 52
    total = _minutes(steps[0]["time"], steps[-1]["time"])
    h, m = divmod(total, 60)
    d.text((PAD, y), f"{h}時間{m}分" if h else f"{m}分", font=f_title, fill=INK)
    if not route.get("confirmed"):
        tag = "時刻は目安"
        tx = PAD + d.textlength(f"{h}時間{m}分" if h else f"{m}分", font=f_title) + 24
        tw = d.textlength(tag, font=f_small) + 28
        d.rounded_rectangle((tx, y + 8, tx + tw, y + 50), 10, fill=(255, 243, 224))
        d.text((tx + 14, y + 13), tag, font=f_small, fill=(217, 108, 0))
    y += 70
    start_label = f"{meet_time}集合" if meet_time else f"{_hm(steps[0]['time'])}発"
    sub = f"{date_label}　{start_label} → {_hm(steps[-1]['time'])}着"
    if route.get("fare"):
        sub += f"　IC {route['fare']:,}円" + ("＋バス代" if route.get("has_bus") else "")
    d.text((PAD, y), sub, font=f_body, fill=SUB)
    y += 56
    # 乗る路線のチップ
    x = PAD
    for s in steps:
        if s["kind"] != "ride":
            continue
        label = s["line"]
        w = d.textlength(label, font=f_pill) + 36
        if x + w > RIGHT:
            break
        d.rounded_rectangle((x, y, x + w, y + 50), 12, fill=_color(s.get("color")))
        d.text((x + 18, y + 7), label, font=f_pill, fill=(255, 255, 255))
        x += w + 16
    y += 76
    if meet_label:
        d.rounded_rectangle((PAD, y, RIGHT, y + 64), 14, fill=(232, 240, 254))
        d.text((PAD + 22, y + 13), meet_label, font=f_body, fill=(25, 103, 210))
        y += 88
    d.line((PAD, y, RIGHT, y), fill=RULE, width=2)
    y += 36

    # ---------- タイムライン ----------
    nodes = []      # 駅の丸の位置（縦線を引くため）
    for i, s in enumerate(steps):
        if s["kind"] == "start":
            d.ellipse((LINE_X - 14, y + 8, LINE_X + 14, y + 36), outline=INK, width=6)
            d.text((TEXT_X, y), s["name"], font=f_name, fill=INK)
            t = f"{meet_time}集合" if meet_time else _hm(s["time"]) + "発"
            d.text((RIGHT - d.textlength(t, font=f_big), y - 2), t, font=f_big, fill=INK)
            nodes.append((y + 22, None))
            y += 80
        elif s["kind"] == "walk":
            y0 = y
            y += 18
            d.text((TEXT_X, y), f"徒歩 {s['minutes']}分", font=f_body, fill=SUB)
            y += 64
            for yy in range(y0 + 6, y, 22):        # 点線
                d.ellipse((LINE_X - 6, yy, LINE_X + 6, yy + 12), fill=WALK_GRAY)
            d.line((TEXT_X, y - 8, RIGHT, y - 8), fill=RULE, width=2)
            y += 20
        elif s["kind"] == "station":
            col = _color(s.get("color"))
            d.ellipse((LINE_X - 22, y, LINE_X + 22, y + 44), fill=BG, outline=col, width=7)
            nodes.append((y + 22, col))
            name = s["name"] if s.get("bus") or s["name"].endswith("駅") else s["name"] + "駅"
            if s.get("bus") and not name.endswith(("駅", "停", "前")):
                name += "（バス停）"
            d.text((TEXT_X, y), _fit(d, name, f_name, RIGHT - TEXT_X - 260), font=f_name, fill=INK)
            times = []
            if s.get("arr"):
                times.append(_hm(s["arr"]) + "着")
            if s.get("dep"):
                times.append(_hm(s["dep"]) + "発")
            t = " / ".join(times)
            d.text((RIGHT - d.textlength(t, font=f_big), y - 2), t, font=f_big, fill=INK)
            y += 70
            if s.get("exit"):
                d.text((TEXT_X, y - 12), f"出口：{s['exit']}", font=f_small, fill=SUB)
                y += 34
        elif s["kind"] == "ride":
            col = _color(s.get("color"))
            ride_top = nodes[-1][0] if nodes else y
            y += 6
            label = s["line"]
            w = d.textlength(label, font=f_pill) + 36
            d.rounded_rectangle((TEXT_X, y, TEXT_X + w, y + 50), 12, fill=col)
            d.text((TEXT_X + 18, y + 7), label, font=f_pill, fill=(255, 255, 255))
            if s.get("dest"):
                d.text((TEXT_X + w + 18, y + 8), _fit(d, f"{s['dest']}行", f_body, RIGHT - TEXT_X - w - 18),
                       font=f_body, fill=INK)
            y += 66
            on, off = _plat(s.get("platform")), _plat(s.get("arr_platform"))
            plat = (f"{on}発 → {off}着" if on and off else f"{on}発" if on else f"{off}着" if off else None)
            info = "・".join(x for x in (plat, s.get("type"),
                                          s.get("getoff") and f"おすすめ車両 {s['getoff']}") if x)
            if info:
                d.text((TEXT_X, y), info, font=f_small, fill=SUB)
                y += 44
            stops = (f"{s['stops']}駅（{s['minutes']}分）" if s.get("stops") else
                     f"バス {s['minutes']}分" if s.get("bus") else f"{s['minutes']}分乗車")
            d.text((TEXT_X, y), stops, font=f_small, fill=SUB)
            y += 56
            # 次の駅の丸まで縦線を引く（丸より先に描くので、あとで丸を上書き）
            s["_bar"] = (ride_top, col)
        elif s["kind"] == "goal":
            # 赤いピン
            d.ellipse((LINE_X - 20, y, LINE_X + 20, y + 40), fill=(234, 67, 53))
            d.polygon([(LINE_X - 15, y + 30), (LINE_X + 15, y + 30), (LINE_X, y + 60)], fill=(234, 67, 53))
            d.ellipse((LINE_X - 7, y + 13, LINE_X + 7, y + 27), fill=BG)
            d.text((TEXT_X, y), _fit(d, title, f_name, RIGHT - TEXT_X - 200), font=f_name, fill=INK)
            t = _hm(s["time"]) + "着"
            d.text((RIGHT - d.textlength(t, font=f_big), y - 2), t, font=f_big, fill=INK)
            y += 62
            if address:
                d.text((TEXT_X, y), _fit(d, address, f_body, RIGHT - TEXT_X), font=f_body, fill=SUB)
                y += 52
            y += 20

    # 乗車区間の縦線：「乗る駅の丸」から「降りる駅の丸」まで
    st_nodes = [n for n in nodes if n[1] is not None]
    ride_steps = [s for s in steps if s["kind"] == "ride"]
    k = 0
    for s in ride_steps:
        top, col = s["_bar"]
        # top より下で最初の駅の丸が降車駅
        bottom = next((ny for ny, c in st_nodes if ny > top + 30), None)
        if bottom:
            d.rectangle((LINE_X - 9, top + 22, LINE_X + 9, bottom - 22), fill=col)
            # 丸を描き直して線の上に出す
            for ny, c in st_nodes:
                if ny in (top, bottom):
                    d.ellipse((LINE_X - 22, ny - 22, LINE_X + 22, ny + 22), fill=BG, outline=c, width=7)
        k += 1

    y += 10
    note = ("※ 時刻は当日の運行状況で変わることがあります" if route.get("confirmed") else
            "※ 時刻は目安です。実際の電車は乗換案内で確認してください")
    d.text((PAD, y), note, font=f_small, fill=SUB if route.get("confirmed") else (217, 108, 0))
    y += 60
    out = img.crop((0, 0, W, y))
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()

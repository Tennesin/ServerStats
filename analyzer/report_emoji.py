"""Этап 5: раздел «Эмодзи» для HTML-отчётов. Показывается только если в файле есть данные об эмодзи."""
import pandas as pd

from avatars import fetch_emoji, fetch_sticker
from emoji_tools import ORIGIN_MARK, display_unicode, info_map, sticker_info_map
from report_html import Raw, _bad, _link, card, esc, h2, num, pct, table, ul

STYLE = """<style>
img.emo{display:inline-block;width:24px;height:24px;max-width:none;margin:0 6px 0 0;border:0;
border-radius:0;background:none;vertical-align:middle}
img.stk{display:inline-block;width:40px;height:40px;max-width:none;margin:0 8px 0 0;border:0;
border-radius:4px;background:none;vertical-align:middle;object-fit:contain}
.emo-u{font-size:22px;line-height:1;margin-right:6px;vertical-align:middle;
font-family:"Apple Color Emoji","Segoe UI Emoji","Noto Color Emoji",sans-serif}
.emo-name{vertical-align:middle}
.ext{color:var(--muted);font-size:12px;vertical-align:middle}
.bar{display:inline-block;height:8px;background:var(--accent);border-radius:4px;vertical-align:middle}
.chip{display:inline-block;margin:2px 14px 2px 0}
</style>"""

TOP_HEAD = ["№", "Эмодзи", "Использований", "Доля", "", "Людей", "Из них в «только эмодзи»"]
TOP_NUM = (0, 2, 3, 5, 6)

class EmojiImages:
    """Скачивает картинки кастомных эмодзи и стикеров."""

    def __init__(self, enabled: bool = True, limit: int = 400, max_fail_streak: int = 5):
        self.enabled = enabled
        self.limit = limit
        self.max_fail_streak = max_fail_streak
        self.cache: dict = {}
        self.fetched = 0
        self.fail_streak = 0

    def get(self, key: str, fmt: str = ""):
        if not self.enabled:
            return None
        if key.startswith("c:"):
            fetcher = fetch_emoji
        elif key.startswith("s:") and fmt.lower() != "lottie":      # у Lottie-стикеров картинки нет
            fetcher = fetch_sticker
        else:
            return None
        if key in self.cache:
            return self.cache[key]
        if self.fetched >= self.limit:
            return None
        self.fetched += 1
        uri = fetcher(key[2:])
        self.cache[key] = uri
        if uri:
            self.fail_streak = 0
        else:
            self.fail_streak += 1
            if self.fail_streak >= self.max_fail_streak:
                self.enabled = False          # похоже, нет сети: дальше не пытаемся
        return uri

def emoji_html(key: str, info: dict, imgs: EmojiImages) -> Raw:
    name, _anim, ext = info.get(key, ("", 0, 0))
    tail = ' <span class="ext">(внешний)</span>' if ext else ""
    if key.startswith("c:"):
        uri = imgs.get(key)
        pic = f'<img class="emo" alt="" src="{uri}">' if uri else ""
        return Raw(f'{pic}<span class="emo-name">{esc(":" + (name or key[2:]) + ":")}</span>{tail}')
    return Raw(f'<span class="emo-u">{esc(display_unicode(key[2:]))}</span>{tail}')

def _top_rows(df, info, imgs, n: int) -> list:
    if df is None or df.empty:
        return []
    top = df.head(n)
    mx = float(top["uses"].max()) or 1.0
    rows = []
    for i, (key, r) in enumerate(top.iterrows(), start=1):
        w = 120 * float(r["uses"]) / mx
        rows.append([i, emoji_html(key, info, imgs), int(r["uses"]), pct(r["share"]),
                     Raw(f'<span class="bar" style="width:{w:.0f}px"></span>'),
                     int(r["users"]), int(r["only_uses"])])
    return rows

def build_server_emoji_html(ds, em, um, linked, imgs) -> str:
    if not em or not em.get("available"):
        return ""
    info = info_map(ds.emoji_info)
    b = [STYLE, h2("Эмодзи", em["rel"])]

    b.append('<div class="cards">' + "".join([
        card("Эмодзи использовано", num(em["uses"]), f"разных: {em['distinct']}"),
        card("Сообщений «только эмодзи»", num(em["only_msgs"]), f"{pct(em['only_share'])} от всех"),
        card("Людей с эмодзи", num(em["users_with"]), pct(em["users_with_share"])),
    ]) + "</div>")

    if em["empty"]:
        b.append('<div class="box">Эмодзи в сообщениях за период не найдено.</div>')
    else:
        b.append("<h3>Из чего состоят эмодзи</h3>")
        b.append(table(["Тип", "Разных", "Использований", "Доля"],
                       [[name, d, num(u), pct(s)] for name, d, u, s in em["categories"]],
                       num_cols=(1, 2, 3)))

        b.append("<h3>Самые частые эмодзи (все)</h3>")
        b.append(table(TOP_HEAD, _top_rows(em["top"], info, imgs, 15), num_cols=TOP_NUM))

        if em["top_own"] is not None and len(em["top_own"]):
            b.append("<h3>Свои кастомные эмодзи</h3>")
            b.append(table(TOP_HEAD, _top_rows(em["top_own"], info, imgs, 10), num_cols=TOP_NUM))
        if em["top_ext"] is not None and len(em["top_ext"]):
            b.append("<h3>Внешние кастомные эмодзи (внешний)</h3>")
            b.append(table(TOP_HEAD, _top_rows(em["top_ext"], info, imgs, 10), num_cols=TOP_NUM))

        b.append("<h3>Самые массовые (по числу людей)</h3>")
        b.append(table(TOP_HEAD, _top_rows(em["top_users"], info, imgs, 15), num_cols=TOP_NUM))

        lv = em.get("lovers")
        if lv is not None and len(lv):
            b.append("<h3>Любители эмодзи</h3>")
            b.append('<p class="muted">Только люди с достаточным числом сообщений; '
                     "порядок — по числу эмодзи на одно сообщение.</p>")
            rows = []
            for i, (uid, r) in enumerate(lv.iterrows(), start=1):
                fav = emoji_html(r["emoji_top_key"], info, imgs) if r["emoji_top_key"] else "—"
                rows.append([i, _link(uid, r["name"], linked), int(r["messages"]),
                             f"{r['emoji_per_msg']:.2f}", pct(r["emoji_only_share"]), fav,
                             r["reliability"]])
            b.append(table(["№", "Пользователь", "Сообщений", "Эмодзи на сообщение",
                            "Доля «только эмодзи»", "Любимый эмодзи", "Достоверность"],
                           rows, num_cols=(0, 2, 3, 4)))

    b.append('<div class="box muted"><b>Как читать:</b><ul>'
             + "".join(f"<li>{esc(x)}</li>" for x in em["rel"]["notes"]) + "</ul></div>")
    return "".join(b)

def build_user_emoji_html(ds, uid, um, em, imgs) -> str:
    if not em or not em.get("available") or uid not in um.index:
        return ""
    r = um.loc[uid]
    if _bad(r["emoji_uses"]):
        return ""
    info = info_map(ds.emoji_info)
    uses = int(r["emoji_uses"])
    b = [STYLE, h2("Эмодзи")]
    b.append('<div class="cards">' + "".join([
        card("Эмодзи использовано", num(uses), f"разных: {int(r['emoji_distinct'])}"),
        card("Эмодзи на сообщение", num(r["emoji_per_msg"], 2)),
        card("Сообщений «только эмодзи»", num(r["emoji_only_msgs"]), pct(r["emoji_only_share"])),
        card("Сообщений с текстом", num(r["content_msgs"]), "не только эмодзи"),
        card("Дней с текстом", num(r["content_days"]), f"из {int(r['active_days'])} активных"),
    ]) + "</div>")

    mine = ds.emoji_user[ds.emoji_user["uid"] == uid]
    if uses == 0 or mine.empty:
        b.append("<p>Эмодзи за период не использовал(а).</p>")
        return "".join(b)

    g = mine.groupby("key").agg(n=("n", "sum"))
    g["only"] = mine[mine["only"] == 1].groupby("key")["n"].sum().reindex(g.index).fillna(0)
    g = g.sort_values("n", ascending=False, kind="stable")
    rows = [[i, emoji_html(key, info, imgs), int(x["n"]), pct(x["n"] / uses), int(x["only"])]
            for i, (key, x) in enumerate(g.head(8).iterrows(), start=1)]
    b.append("<h3>Любимые эмодзи</h3>")
    b.append(table(["№", "Эмодзи", "Использований", "Доля", "Из них в «только эмодзи»"],
                   rows, num_cols=(0, 2, 3, 4)))
    if len(g) > 8:
        b.append(f'<p class="muted">Показаны 8 из {len(g)} разных эмодзи.</p>')
    if r["reliability"] == "низкая":
        b.append('<p class="muted">Данных об этом человеке мало: доли ориентировочные.</p>')
    return "".join(b)

# ---------- Стикеры ----------

STICKER_HEAD = ["№", "Стикер", "Использований", "Доля", "", "Людей", "Из них без текста"]
STICKER_NUM = (0, 2, 3, 5, 6)

def _sticker_info(ds) -> dict:
    """Информация о стикерах: из сообщений + каталог (там у своих стикеров есть имя даже без использований)."""
    info = sticker_info_map(ds.sticker_info)
    cat = getattr(ds, "sticker_catalog", None)
    if cat is not None and len(cat):
        for key, name, fmt in zip(cat["key"], cat["name"], cat["format"]):
            info[key] = (name, fmt, 0)
    return info

def _cat_info(ds) -> dict:
    """Информация об эмодзи: из сообщений + каталог (у своих эмодзи есть имя даже без использований)."""
    info = info_map(ds.emoji_info)
    cat = getattr(ds, "emoji_catalog", None)
    if cat is not None and len(cat):
        for key, name, anim in zip(cat["key"], cat["name"], cat["animated"]):
            info[key] = (name, int(anim), 0)
    return info

def sticker_html(key: str, sinfo: dict, imgs: EmojiImages) -> Raw:
    name, fmt, origin = sinfo.get(key, ("", "", 1))
    uri = imgs.get(key, fmt)
    pic = f'<img class="stk" alt="" src="{uri}">' if uri else ""
    mark = ORIGIN_MARK.get(origin, "")
    tail = f' <span class="ext">{esc(mark.strip())}</span>' if mark else ""
    return Raw(f'{pic}<span class="emo-name">{esc(name or key[2:])}</span>{tail}')

def _sticker_rows(df, sinfo, imgs, n: int) -> list:
    if df is None or df.empty:
        return []
    top = df.head(n)
    mx = float(top["uses"].max()) or 1.0
    rows = []
    for i, (key, r) in enumerate(top.iterrows(), start=1):
        w = 120 * float(r["uses"]) / mx
        rows.append([i, sticker_html(key, sinfo, imgs), int(r["uses"]), pct(r["share"]),
                     Raw(f'<span class="bar" style="width:{w:.0f}px"></span>'),
                     int(r["users"]), int(r["only_uses"])])
    return rows

def build_server_sticker_html(ds, st, um, linked, imgs) -> str:
    if not st or not st.get("available"):
        return ""
    sinfo = _sticker_info(ds)
    b = [STYLE, h2("Стикеры", st["rel"])]
    b.append('<div class="cards">' + "".join([
        card("Стикеров использовано", num(st["uses"]), f"разных: {st['distinct']}"),
        card("Сообщений без текста", num(st["only_msgs"]), f"{pct(st['only_share'])} от всех"),
        card("Людей со стикерами", num(st["users_with"]), pct(st["users_with_share"])),
    ]) + "</div>")

    if st["empty"]:
        b.append('<div class="box">Стикеров в сообщениях за период не найдено.</div>')
    else:
        b.append("<h3>Из чего состоят стикеры</h3>")
        b.append(table(["Тип", "Разных", "Использований", "Доля"],
                       [[name, d, num(u), pct(s)] for name, d, u, s in st["categories"]],
                       num_cols=(1, 2, 3)))
        b.append("<h3>Самые частые стикеры (все)</h3>")
        b.append(table(STICKER_HEAD, _sticker_rows(st["top"], sinfo, imgs, 15), num_cols=STICKER_NUM))
        for title, key in (("Свои стикеры", "top_own"), ("Внешние стикеры (внешний)", "top_ext"),
                           ("Стандартные стикеры Discord", "top_std")):
            df = st.get(key)
            if df is not None and len(df):
                b.append(f"<h3>{title}</h3>")
                b.append(table(STICKER_HEAD, _sticker_rows(df, sinfo, imgs, 10), num_cols=STICKER_NUM))
        b.append("<h3>Самые массовые (по числу людей)</h3>")
        b.append(table(STICKER_HEAD, _sticker_rows(st["top_users"], sinfo, imgs, 15), num_cols=STICKER_NUM))

        lv = st.get("lovers")
        if lv is not None and len(lv):
            b.append("<h3>Любители стикеров</h3>")
            b.append('<p class="muted">Только люди с достаточным числом сообщений; '
                     "порядок - по числу стикеров на одно сообщение.</p>")
            rows = []
            for i, (uid, r) in enumerate(lv.iterrows(), start=1):
                fav = sticker_html(r["st_top_key"], sinfo, imgs) if r["st_top_key"] else "—"
                rows.append([i, _link(uid, r["name"], linked), int(r["messages"]),
                             f"{r['st_per_msg']:.2f}", pct(r["st_only_share"]), fav, r["reliability"]])
            b.append(table(["№", "Пользователь", "Сообщений", "Стикеров на сообщение",
                            "Доля «без текста»", "Любимый стикер", "Достоверность"],
                           rows, num_cols=(0, 2, 3, 4)))

    b.append('<div class="box muted"><b>Как читать:</b><ul>'
             + "".join(f"<li>{esc(x)}</li>" for x in st["rel"]["notes"]) + "</ul></div>")
    return "".join(b)

def build_user_sticker_html(ds, uid, um, st, imgs) -> str:
    """Личный блок: показывается, только если человек использовал стикеры."""
    if not st or not st.get("available") or uid not in um.index:
        return ""
    r = um.loc[uid]
    if _bad(r["st_uses"]) or int(r["st_uses"]) == 0:
        return ""
    sinfo = _sticker_info(ds)
    uses = int(r["st_uses"])
    b = [STYLE, h2("Стикеры")]
    b.append('<div class="cards">' + "".join([
        card("Стикеров использовано", num(uses), f"разных: {int(r['st_distinct'])}"),
        card("Стикеров на сообщение", num(r["st_per_msg"], 2)),
        card("Сообщений без текста", num(r["st_only_msgs"]), pct(r["st_only_share"])),
    ]) + "</div>")

    mine = ds.sticker_user[ds.sticker_user["uid"] == uid]
    g = mine.groupby("key").agg(n=("n", "sum"))
    g["only"] = mine[mine["only"] == 1].groupby("key")["n"].sum().reindex(g.index).fillna(0)
    g = g.sort_values("n", ascending=False, kind="stable")
    rows = [[i, sticker_html(key, sinfo, imgs), int(x["n"]), pct(x["n"] / uses), int(x["only"])]
            for i, (key, x) in enumerate(g.head(8).iterrows(), start=1)]
    b.append("<h3>Любимые стикеры</h3>")
    b.append(table(["№", "Стикер", "Использований", "Доля", "Из них без текста"],
                   rows, num_cols=(0, 2, 3, 4)))
    if len(g) > 8:
        b.append(f'<p class="muted">Показаны 8 из {len(g)} разных стикеров.</p>')
    if r["reliability"] == "низкая":
        b.append('<p class="muted">Данных об этом человеке мало: доли ориентировочные.</p>')
    return "".join(b)

# ---------- Каталог: все эмодзи и стикеры сервера ----------

def _d(v) -> str:
    return "—" if v is None or pd.isna(v) else f"{v:%d.%m.%Y}"

def _catalog_section(ds, cm: dict, kind: str, imgs: EmojiImages) -> str:
    emoji = kind == "emoji"
    info = _cat_info(ds) if emoji else _sticker_info(ds)
    show = (lambda k: emoji_html(k, info, imgs)) if emoji else (lambda k: sticker_html(k, info, imgs))
    word = "эмодзи" if emoji else "стикеров"
    b = [STYLE, h2("Эмодзи сервера: полный список" if emoji else "Стикеры сервера: полный список", cm["rel"])]
    multi = len(cm["blocks"]) > 1

    if emoji and cm.get("custom_total") is not None and cm.get("text_total"):
        tt = cm["text_total"]
        b.append("<p>" + esc(
            f"Из всех эмодзи в тексте: обычные (Unicode) {pct((tt - cm['custom_total']) / tt)}, "
            f"кастомные {pct(cm['custom_total'] / tt)}; эмодзи из списка сервера - "
            f"{pct(cm['own_total'] / tt)} всех использований.") + "</p>")

    for blk in cm["blocks"]:
        if multi:
            b.append(f"<h3>{esc(blk['server'])}</h3>")
        c = blk["conc"]
        b.append('<div class="cards">' + "".join([
            card(f"{word.capitalize()} на сервере", num(blk["count"]), f"создано за период: {blk['new']}"),
            card("Использовалось", num(blk["used"]), pct(blk["used"] / blk["count"]) if blk["count"] else "—"),
            card("Не использовалось", num(blk["unused"]), pct(blk["unused_share"])),
            card("Использований", num(blk["uses"]),
                 f"текст {num(blk['text'])}, реакции {num(blk['rx'])}" if emoji else ""),
        ]) + "</div>")

        lines = []
        ex = blk["extra"]
        if emoji:
            lines.append(f"Анимированных: {ex['animated']}, статичных: {ex['static']}, "
                         f"управляемых интеграцией: {ex['managed']}.")
        else:
            lines.append("Форматы: " + ", ".join(f"{k} - {v}" for k, v in ex["formats"].items()) + ".")
        if c["total"] > 0:
            lines.append(f"Концентрация: индекс Джини {c['gini']:.2f} (0 - все {word} используются поровну, "
                         f"1 - используется один); топ-1: {pct(c['top1'])}, топ-3: {pct(c['top3'])}, "
                         f"топ-5: {pct(c['top5'])} всех использований.")
            lines.append(f"50% использований дают {c['for50']} шт., 80% - {c['for80']} шт. "
                         f"из {blk['count']}.")
        else:
            lines.append(f"За период ни один из {word} сервера не использовался.")
        if blk["gone"]:
            lines.append(f"Удалено с сервера: {blk['gone']} шт., из них использовалось в периоде: "
                         f"{blk['gone_used']} (они показаны в таблице со статусом «удалён»).")
        b.append(ul(lines))

        t = blk["table"]
        used = t[t["total"] > 0]
        if len(used):
            rows = []
            for i, (key, r) in enumerate(used.head(100).iterrows(), start=1):
                if emoji:
                    rows.append([i, show(key), r["status"], int(r["text"]), int(r["rx"]), int(r["total"]),
                                 pct(r["share"]), int(r["users"]), _d(r["created"])])
                else:
                    rows.append([i, show(key), r["status"], int(r["total"]), pct(r["share"]),
                                 int(r["users"]), _d(r["created"])])
            if emoji:
                b.append(table(["№", "Эмодзи", "Статус", "В тексте", "В реакциях", "Всего", "Доля",
                                "Людей (в тексте)", "Создан"], rows, num_cols=(0, 3, 4, 5, 6, 7)))
            else:
                b.append(table(["№", "Стикер", "Статус", "Использований", "Доля", "Людей", "Создан"],
                               rows, num_cols=(0, 3, 4, 5)))
            if len(used) > 100:
                b.append(f'<p class="muted">Показаны 100 из {len(used)}; полный список - в сводном xlsx.</p>')

        if blk["unused_keys"]:
            b.append(f"<h4>Не использовались за период ({len(blk['unused_keys'])})</h4>")
            keys = blk["unused_keys"][:60]
            chips = "".join(f'<span class="chip">{show(k)}</span>' for k in keys)
            b.append(f"<p>{chips}</p>")
            if len(blk["unused_keys"]) > len(keys):
                b.append(f'<p class="muted">Показаны {len(keys)} из {len(blk["unused_keys"])}; '
                         "полный список - в сводном xlsx.</p>")

    b.append('<div class="box muted"><b>Как читать:</b><ul>'
             + "".join(f"<li>{esc(x)}</li>" for x in cm["rel"]["notes"]) + "</ul></div>")
    return "".join(b)

def build_server_catalog_html(ds, ec, sc, imgs) -> str:
    parts = []
    if ec and ec.get("available"):
        parts.append(_catalog_section(ds, ec, "emoji", imgs))
    if sc and sc.get("available"):
        parts.append(_catalog_section(ds, sc, "sticker", imgs))
    return "".join(parts)
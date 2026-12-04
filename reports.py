"""Построение отчётов (xlsx и txt) из ScanResult. С Discord напрямую не работает."""
import io
from typing import Optional
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import xlsxwriter

from config import (
    AUDIT_LABELS, AUDIT_RETENTION_DAYS, CHANNEL_GONE_MARK, CHANNEL_KIND_LABELS, DATE_FMT, MAX_LIST_ROWS,
    MAX_MATRIX_COLS, NAME_WIDTH, PERMISSION_LABELS, REACTION_LABELS, SORT_LABELS, TZ, TZ_NAME, clean,
    fit_name, fmt_list, fmt_num,
)
from scanner import ScanParams, ScanResult, ScanState, chan_label

TOP_CHANNELS = 15
TOP_USERS = 10
TABLE_USERS = 15
MATRIX_USERS = 30
COMPARE_ROWS = 500

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
KIND_RU = {"owner": "Основатель", "admin": "Админ"}
EVENT_LABELS = {
    "admin_grant": "Выдана админская роль",
    "admin_revoke": "Снята админская роль",
    "owner_transfer": "Передача прав Основателя",
}
AUDIT_STATUS = {
    "off": "журнал аудита не собирался",
    "ok": "собран",
    "denied": "нет доступа: боту нужно право «Просмотр журнала аудита»",
    "failed": "сбор прервался ошибкой, данные неполные",
    "partial": "собран не по всем серверам (подробности на листе «Служебное»)",
}
AUDIT_UNKNOWN_ACTOR = "(автор не определён)"
MODE_TITLES = {
    "days": "по дням",
    "weeks": "по неделям (в шапке — понедельник недели)",
    "months": "по месяцам",
}

# ---------- Агрегация ----------

@dataclass
class Agg:
    order: list
    totals: dict
    per_user: dict
    names: dict
    usernames: dict = field(default_factory=dict)
    merged: bool = False
    staff: Optional[object] = None
    staff_servers: dict = field(default_factory=dict)
    present: set = field(default_factory=set)
    presence_servers: dict = field(default_factory=dict)

    def name_of(self, uid: int) -> str:
        nick = self.names.get(uid, str(uid))
        if self.merged:
            return nick                      # суммарная статистика: просто ник
        original = self.usernames.get(uid)
        return f"{nick} [{original}]" if original else nick

    def role_of(self, uid: int) -> str:
        """Должность для колонки «Роль»; в суммарном файле — по каждому серверу."""
        if self.staff_servers:
            return ", ".join(
                f"{KIND_RU[i.members[uid].kind]} ({srv})"
                for srv, i in self.staff_servers.items() if uid in i.members
            )
        if self.staff and uid in self.staff.members:
            return KIND_RU[self.staff.members[uid].kind]
        return ""

    def status_of(self, uid: int) -> str:
        """Одиночный отчёт: «Присутствует» / «Нет в сервере».
        Суммарный: список серверов, где человек сейчас есть, иначе «-»."""
        if self.merged:
            here = [srv for srv, ids in self.presence_servers.items() if uid in ids]
            return ", ".join(here) if here else "-"
        return "Присутствует" if uid in self.present else "Нет в сервере"

def aggregate(params: ScanParams, result: ScanResult) -> Agg:
    per_user: dict[int, dict[date, int]] = defaultdict(dict)
    totals: dict[int, int] = defaultdict(int)
    for (uid, day), n in result.user_day.items():
        per_user[uid][day] = n
        totals[uid] += n
    names = result.names

    def nm(uid):
        return names.get(uid, str(uid)).casefold()

    if params.sort_key == "name":
        order = sorted(totals, key=lambda u: (nm(u), u))
    else:
        order = sorted(totals, key=lambda u: (-totals[u], nm(u), u))
    return Agg(order, totals, per_user, names, result.usernames, result.merged,
               result.staff, result.staff_servers,
               present=result.present, presence_servers=result.presence_servers)

def period_text(params: ScanParams) -> str:
    s = params.start_date.strftime(DATE_FMT) if params.start_date else "с начала истории"
    e = params.end_date.strftime(DATE_FMT) if params.end_date else "по сегодня"
    if params.period_label:
        return f"{params.period_label} ({s} — {e})"
    return f"{s} — {e}"

def prev_period_text(params: ScanParams) -> str:
    pr = params.prev_range
    return f"{pr[0].strftime(DATE_FMT)} — {pr[1].strftime(DATE_FMT)}" if pr else ""

def staff_blocks(result: ScanResult, guild_name: str) -> list:
    """[(название сервера, StaffInfo)] — один блок для сервера или по блоку на каждый в сумме."""
    if result.staff_servers:
        return list(result.staff_servers.items())
    return [(guild_name, result.staff)] if result.staff else []

def staff_rows(agg: Agg, result: ScanResult, srv: str, info):
    """Сортировка: основатель первым, затем админы по убыванию сообщений.
    Возвращает ([(uid, member, сообщений)], всего сообщений на сервере)."""
    if result.merged:
        def msgs(uid): return result.user_server.get((uid, srv), 0)
        total = sum(n for (_u, s), n in result.user_server.items() if s == srv)
    else:
        def msgs(uid): return agg.totals.get(uid, 0)
        total = sum(agg.totals.values())
    rows = [(uid, mb, msgs(uid)) for uid, mb in info.members.items()]
    rows.sort(key=lambda r: (r[1].kind != "owner", -r[2], r[1].name.casefold()))
    return rows, total

def staff_label(mb) -> str:
    return f"{mb.name} [{mb.username}]" if mb.username else mb.name

def event_text(e) -> str:
    base = EVENT_LABELS.get(e.kind, e.kind)
    return f"{base} «{e.role}»" if e.role else base

def event_person(agg: Agg, result: ScanResult, uid: int) -> str:
    if not uid:
        return "-"
    return clean(result.event_names.get(uid) or agg.names.get(uid) or str(uid))

def write_admin_events(ws, F, row: int, agg: Agg, result: ScanResult, srv: str) -> int:
    """Список «Событие | Дата | Участник | Участник 2» под блоком сервера. Возвращает следующую строку."""
    ws.merge_range(row, 0, row, 3, f"Ключевые события администрации: {srv}", F["section"])
    row += 1
    if result.audit_mode == "off":
        ws.write_string(row, 0, "События не собирались: журнал аудита отключён или не собирался.", F["note"])
        return row + 2
    events = [e for e in result.admin_events if (not result.merged) or e.server == srv]
    if not events:
        ws.write_string(row, 0, "За выбранный период ключевых событий не найдено.", F["note"])
        return row + 2
    for c, h in enumerate(["Событие", "Дата", "Участник", "Участник 2"]):
        ws.write_string(row, c, h, F["head"])
    row += 1
    for e in events:
        ws.write_string(row, 0, clean(event_text(e)), F["text"])
        ws.write_datetime(row, 1, e.day, F["date"])
        ws.write_string(row, 2, event_person(agg, result, e.uid), F["text"])
        ws.write_string(row, 3, event_person(agg, result, e.uid2), F["text"])
        row += 1
    ws.write_string(row, 0, "Участник — кому выдали / у кого сняли роль (при передаче — прежний основатель); "
                            "Участник 2 — кто это сделал (при передаче — новый основатель); «-» — неизвестно.",
                    F["note"])
    return row + 2

# ---------- Детализация матрицы ----------

def bucket_of(day: date, mode: str) -> date:
    if mode == "weeks":
        return day - timedelta(days=day.weekday())
    if mode == "months":
        return day.replace(day=1)
    return day

def next_bucket(b: date, mode: str) -> date:
    if mode == "days":
        return b + timedelta(days=1)
    if mode == "weeks":
        return b + timedelta(days=7)
    return (b.replace(day=28) + timedelta(days=4)).replace(day=1)

def make_buckets(first: date, last: date, mode: str) -> list[date]:
    out, b, end = [], bucket_of(first, mode), bucket_of(last, mode)
    while b <= end:
        out.append(b)
        b = next_bucket(b, mode)
    return out

def pick_detail(requested: str, first: date, last: date):
    span = (last - first).days + 1
    if requested in ("days", "weeks", "months"):
        mode, reason = requested, "задано вручную"
    else:
        mode = "days" if span <= 90 else "weeks" if span <= 730 else "months"
        reason = f"выбрано автоматически (период {span} дн.)"
    buckets = make_buckets(first, last, mode)
    while len(buckets) > MAX_MATRIX_COLS and mode != "months":
        mode = "weeks" if mode == "days" else "months"
        reason = f"укрупнено, чтобы матрица не вышла за {MAX_MATRIX_COLS} столбцов"
        buckets = make_buckets(first, last, mode)
    return mode, buckets, reason

# ---------- Excel ----------

def make_formats(wb):
    border = {"border": 1, "border_color": "#D9D9D9", "valign": "vcenter"}
    return {
        "head": wb.add_format({"bold": True, "bg_color": "#1F4E78", "font_color": "#FFFFFF",
                               "border": 1, "align": "center", "valign": "vcenter", "text_wrap": True}),
        "text": wb.add_format({**border}),
        "int": wb.add_format({**border, "num_format": "#,##0"}),
        "dec": wb.add_format({**border, "num_format": "0.00"}),
        "pct": wb.add_format({**border, "num_format": "0.0%"}),
        "delta": wb.add_format({**border, "num_format": "+#,##0;-#,##0;0"}),
        "delta_pct": wb.add_format({**border, "num_format": "+0.0%;-0.0%;0.0%"}),
        "date": wb.add_format({**border, "num_format": "dd.mm.yyyy", "align": "center"}),
        "cell": wb.add_format({**border, "align": "center"}),
        "tot_text": wb.add_format({"bold": True, "bg_color": "#F2F2F2", "border": 1, "valign": "vcenter"}),
        "tot_int": wb.add_format({"bold": True, "bg_color": "#F2F2F2", "border": 1,
                                  "num_format": "#,##0", "valign": "vcenter"}),
        "tot_cell": wb.add_format({"bold": True, "bg_color": "#F2F2F2", "border": 1,
                                   "align": "center", "valign": "vcenter"}),
        "banner": wb.add_format({"bold": True, "bg_color": "#FFC7CE", "font_color": "#9C0006",
                                 "valign": "vcenter"}),
        "bold": wb.add_format({"bold": True}),
        "section": wb.add_format({"bold": True, "bg_color": "#DDEBF7"}),
        "note": wb.add_format({"italic": True, "font_color": "#666666"}),
        "wrap": wb.add_format({"text_wrap": True, "valign": "top"}),
    }

def sheet_summary(wb, F, agg: Agg, params, state, name_w):
    order, totals, per_user = agg.order, agg.totals, agg.per_user
    grand_total = sum(totals.values())
    ws = wb.add_worksheet("Сводка")
    top = 0
    if state.cancelled:
        ws.merge_range(0, 0, 0, 8, "⚠ Сбор остановлен вручную: данные НЕПОЛНЫЕ.", F["banner"])
        top = 1
    headers = ["№", "Пользователь", "ID", "Сообщений", "Дней с сообщениями",
               "Среднее в активный день", "Первая дата", "Последняя дата", "Доля от всех", "Роль",
               "Статус"]
    for c, h in enumerate(headers):
        ws.write_string(top, c, h, F["head"])
    ws.set_row(top, 32)
    ws.set_column(0, 0, 6)
    ws.set_column(1, 1, name_w)
    ws.set_column(2, 2, 21)
    ws.set_column(3, 5, 14)
    ws.set_column(6, 7, 14)
    ws.set_column(8, 8, 12)
    ws.set_column(9, 9, 28)
    ws.set_column(10, 10, 40 if agg.merged else 16)

    for i, uid in enumerate(order, start=1):
        r = top + i
        days = per_user[uid]
        n = totals[uid]
        ws.write_number(r, 0, i, F["int"])
        ws.write_string(r, 1, clean(agg.name_of(uid)), F["text"])
        ws.write_string(r, 2, str(uid), F["text"])
        ws.write_number(r, 3, n, F["int"])
        ws.write_number(r, 4, len(days), F["int"])
        ws.write_number(r, 5, n / len(days), F["dec"])
        ws.write_datetime(r, 6, min(days), F["date"])
        ws.write_datetime(r, 7, max(days), F["date"])
        ws.write_number(r, 8, n / grand_total if grand_total else 0, F["pct"])
        ws.write_string(r, 9, agg.role_of(uid), F["text"])
        ws.write_string(r, 10, clean(agg.status_of(uid)), F["text"])
    if order:
        last_row = top + len(order)
        ws.autofilter(top, 0, last_row, len(headers) - 1)
        tr = last_row + 2
        ws.write_string(tr, 1, "ВСЕГО", F["tot_text"])
        ws.write_number(tr, 3, grand_total, F["tot_int"])
        ws.write_string(tr, 2, f"пользователей: {len(order)}", F["tot_text"])
    else:
        ws.write_string(top + 1, 1, "Сообщений за выбранный период не найдено.")
    ws.freeze_panes(top + 1, 2)

def sheet_matrix(wb, F, agg: Agg, params, name_w) -> str:
    order, totals, per_user = agg.order, agg.totals, agg.per_user
    grand_total = sum(totals.values())
    wm = wb.add_worksheet("Матрица")
    all_days = [d for u in order for d in per_user[u]]
    if not all_days:
        wm.write_string(0, 0, "Сообщений за выбранный период не найдено.")
        return "матрица пуста"
    mode, buckets, reason = pick_detail(params.detail, min(all_days), max(all_days))
    col_of = {b: 2 + i for i, b in enumerate(buckets)}
    head_fmt = wb.add_format({
        "bold": True, "bg_color": "#1F4E78", "font_color": "#FFFFFF", "border": 1,
        "align": "center", "valign": "vcenter", "rotation": 90,
        "num_format": "mm.yyyy" if mode == "months" else "dd.mm.yy",
    })
    wm.set_row(0, 62)
    wm.write_string(0, 0, "Пользователь", F["head"])
    wm.write_string(0, 1, "Итого", F["head"])
    for b in buckets:
        wm.write_datetime(0, col_of[b], b, head_fmt)
    wm.set_column(0, 0, name_w)
    wm.set_column(1, 1, 10)
    wm.set_column(2, 1 + len(buckets), 8 if mode == "months" else 5.5)

    col_sums = defaultdict(int)
    for i, uid in enumerate(order, start=1):
        wm.write_string(i, 0, clean(agg.name_of(uid)), F["text"])
        wm.write_number(i, 1, totals[uid], F["int"])
        row_vals: dict[date, int] = defaultdict(int)
        for day, n in per_user[uid].items():
            row_vals[bucket_of(day, mode)] += n
        for b, n in row_vals.items():
            wm.write_number(i, col_of[b], n, F["cell"])
            col_sums[b] += n
    tr = len(order) + 1
    wm.write_string(tr, 0, "ВСЕГО", F["tot_text"])
    wm.write_number(tr, 1, grand_total, F["tot_int"])
    for b in buckets:
        if col_sums[b]:
            wm.write_number(tr, col_of[b], col_sums[b], F["tot_cell"])
        else:
            wm.write_blank(tr, col_of[b], None, F["tot_cell"])
    wm.conditional_format(1, 2, len(order), 1 + len(buckets), {
        "type": "2_color_scale", "min_color": "#FFFFFF", "max_color": "#2E9E5B",
    })
    wm.freeze_panes(1, 2)
    return f"{MODE_TITLES[mode]}; {reason}; столбцов: {len(buckets)}"

def sheet_daily(wb, F, agg: Agg, name_w) -> bool:
    wl = wb.add_worksheet("По дням (список)")
    for c, h in enumerate(["Пользователь", "ID", "Дата", "Сообщений"]):
        wl.write_string(0, c, h, F["head"])
    wl.set_column(0, 0, name_w)
    wl.set_column(1, 1, 21)
    wl.set_column(2, 3, 13)
    r = 0
    truncated = False
    for uid in agg.order:
        nm = clean(agg.name_of(uid))
        for day, n in sorted(agg.per_user[uid].items()):
            if r >= MAX_LIST_ROWS:
                truncated = True
                break
            r += 1
            wl.write_string(r, 0, nm, F["text"])
            wl.write_string(r, 1, str(uid), F["text"])
            wl.write_datetime(r, 2, day, F["date"])
            wl.write_number(r, 3, n, F["int"])
        if truncated:
            break
    wl.autofilter(0, 0, max(r, 1), 3)
    wl.freeze_panes(1, 0)
    return truncated

def sheet_analytics(wb, F, agg: Agg, result: ScanResult, params: ScanParams, name_w):
    ws = wb.add_worksheet("Аналитика")
    ws.set_column(0, 0, max(name_w, 38))
    ws.set_column(1, 26, 11)
    grand = sum(agg.totals.values())
    if not grand:
        ws.write_string(0, 0, "Сообщений за выбранный период не найдено.")
        return

    row = 0

    def section(text, note=None):
        nonlocal row
        ws.merge_range(row, 0, row, 8, text, F["section"])
        row += 1
        if note:
            ws.write_string(row, 0, note, F["note"])
            row += 1

    def lab(cid):
        return clean(result.channel_names.get(cid, str(cid)))

    chan_total: dict = defaultdict(int)
    chan_auth: dict = defaultdict(set)
    user_chan: dict = defaultdict(dict)
    for (uid, cid), n in result.user_channel.items():
        chan_total[cid] += n
        chan_auth[cid].add(uid)
        user_chan[uid][cid] = n
    by_count = sorted(agg.totals, key=lambda u: (-agg.totals[u], agg.name_of(u).casefold()))

    # 1. Топ каналов
    section(f"1. Топ каналов (до {TOP_CHANNELS})")
    for c, t in enumerate(["Канал", "Сообщений", "Доля", "Авторов"]):
        ws.write_string(row, c, t, F["head"])
    head_row = row
    row += 1
    first = row
    top = sorted(chan_total, key=lambda c: (-chan_total[c], lab(c).casefold()))[:TOP_CHANNELS]
    for cid in top:
        ws.write_string(row, 0, lab(cid), F["text"])
        ws.write_number(row, 1, chan_total[cid], F["int"])
        ws.write_number(row, 2, chan_total[cid] / grand, F["pct"])
        ws.write_number(row, 3, len(chan_auth[cid]), F["int"])
        row += 1
    if top:
        chart = wb.add_chart({"type": "bar"})
        chart.add_series({
            "categories": ["Аналитика", first, 0, row - 1, 0],
            "values": ["Аналитика", first, 1, row - 1, 1],
            "fill": {"color": "#2E7BB8"}, "gap": 50,
        })
        chart.set_legend({"none": True})
        chart.set_title({"name": "Топ каналов по сообщениям"})
        chart.set_y_axis({"reverse": True})
        chart.set_size({"width": 560, "height": 380})
        ws.insert_chart(head_row, 5, chart)
    row = max(row, head_row + 20) + 1

    # 2. Кто где пишет
    section(f"2. Кто где пишет (топ-{TOP_USERS} пользователей, по 3 главных канала)")
    for uid in by_count[:TOP_USERS]:
        ws.write_string(row, 0, clean(agg.name_of(uid)), F["tot_text"])
        ws.write_number(row, 1, agg.totals[uid], F["tot_int"])
        ws.write_blank(row, 2, None, F["tot_text"])
        row += 1
        for cid, n in sorted(user_chan[uid].items(), key=lambda kv: -kv[1])[:3]:
            ws.write_string(row, 0, "    " + lab(cid), F["text"])
            ws.write_number(row, 1, n, F["int"])
            ws.write_number(row, 2, n / agg.totals[uid], F["pct"])
            row += 1
    row += 1

    # 3. Тепловая карта
    section("3. Активность по дням недели и часам", f"Часовой пояс: {TZ_NAME}")
    ws.write_string(row, 0, "День \\ час", F["head"])
    for hr in range(24):
        ws.write_number(row, 1 + hr, hr, F["head"])
    row += 1
    r0 = row
    for wd in range(7):
        ws.write_string(row, 0, WEEKDAYS[wd], F["text"])
        for hr in range(24):
            ws.write_number(row, 1 + hr, result.heat.get((wd, hr), 0), F["cell"])
        row += 1
    ws.conditional_format(r0, 1, row - 1, 24, {
        "type": "2_color_scale", "min_color": "#FFFFFF", "max_color": "#E4572E",
    })
    row += 1

    # 4. Ответы
    total_replies = sum(result.replies.values())
    section("4. Ответы (reply)",
            "Вложения не считаются: для них нужен привилегированный интент Message Content.")
    ws.write_string(row, 0, "Ответов всего", F["tot_text"])
    ws.write_number(row, 1, total_replies, F["tot_int"])
    ws.write_number(row, 2, total_replies / grand, wb.add_format(
        {"bold": True, "bg_color": "#F2F2F2", "border": 1, "num_format": "0.0%"}))
    row += 1
    for c, t in enumerate(["Пользователь", "Сообщений", "Ответов", "Доля ответов"]):
        ws.write_string(row, c, t, F["head"])
    row += 1
    for uid in by_count[:TABLE_USERS]:
        rep = result.replies.get(uid, 0)
        ws.write_string(row, 0, clean(agg.name_of(uid)), F["text"])
        ws.write_number(row, 1, agg.totals[uid], F["int"])
        ws.write_number(row, 2, rep, F["int"])
        ws.write_number(row, 3, rep / agg.totals[uid], F["pct"])
        row += 1
    row += 1

    # 5. Динамика
    prev = result.prev
    if prev is not None:
        prev_tot: dict = defaultdict(int)
        for (uid, _d), n in prev.user_day.items():
            prev_tot[uid] += n
        section("5. Динамика к предыдущему периоду",
                f"Сейчас: {period_text(params)}. Раньше: {prev_period_text(params)} "
                "(такой же длины). «Новый» — не писал в прошлом периоде, «не писал» — "
                "писал раньше, но не сейчас; это не то же самое, что вступление/уход с сервера.")
        for c, t in enumerate(["Пользователь", "Сейчас", "Раньше", "Изменение", "Изм., %", "Статус"]):
            ws.write_string(row, c, t, F["head"])
        row += 1
        cur_sum, prev_sum = sum(agg.totals.values()), sum(prev_tot.values())
        ws.write_string(row, 0, "ВСЕГО", F["tot_text"])
        ws.write_number(row, 1, cur_sum, F["tot_int"])
        ws.write_number(row, 2, prev_sum, F["tot_int"])
        ws.write_number(row, 3, cur_sum - prev_sum, F["delta"])
        if prev_sum:
            ws.write_number(row, 4, (cur_sum - prev_sum) / prev_sum, F["delta_pct"])
        else:
            ws.write_blank(row, 4, None, F["tot_text"])
        ws.write_blank(row, 5, None, F["tot_text"])
        row += 1
        uids = set(agg.totals) | set(prev_tot)
        ranked = sorted(uids, key=lambda u: (-agg.totals.get(u, 0), -prev_tot.get(u, 0),
                                             agg.name_of(u).casefold()))
        for uid in ranked[:COMPARE_ROWS]:
            cur, old = agg.totals.get(uid, 0), prev_tot.get(uid, 0)
            ws.write_string(row, 0, clean(agg.name_of(uid)), F["text"])
            ws.write_number(row, 1, cur, F["int"])
            ws.write_number(row, 2, old, F["int"])
            ws.write_number(row, 3, cur - old, F["delta"])
            if old:
                ws.write_number(row, 4, (cur - old) / old, F["delta_pct"])
            else:
                ws.write_blank(row, 4, None, F["text"])
            status = "новый" if (cur and not old) else "не писал" if (old and not cur) else ""
            ws.write_string(row, 5, status, F["cell"])
            row += 1
        if len(ranked) > COMPARE_ROWS:
            ws.write_string(row, 0, f"… показаны первые {COMPARE_ROWS} из {len(ranked)}", F["note"])
            row += 1
        row += 1

    # 6. Серверы (только в суммарном файле)
    if result.user_server:
        srv_total: dict = defaultdict(int)
        srv_auth: dict = defaultdict(set)
        for (uid, srv), n in result.user_server.items():
            srv_total[srv] += n
            srv_auth[srv].add(uid)
        servers = sorted(srv_total, key=lambda s: (-srv_total[s], s.casefold()))
        section("6. Рейтинг серверов")
        for c, t in enumerate(["Сервер", "Сообщений", "Доля", "Авторов"]):
            ws.write_string(row, c, t, F["head"])
        row += 1
        for srv in servers:
            ws.write_string(row, 0, clean(srv), F["text"])
            ws.write_number(row, 1, srv_total[srv], F["int"])
            ws.write_number(row, 2, srv_total[srv] / grand, F["pct"])
            ws.write_number(row, 3, len(srv_auth[srv]), F["int"])
            row += 1
        row += 1
        section(f"7. Пользователь × сервер (топ-{MATRIX_USERS} пользователей)")
        ws.write_string(row, 0, "Пользователь", F["head"])
        for j, srv in enumerate(servers[:25]):
            ws.write_string(row, 1 + j, clean(srv), F["head"])
        ws.set_row(row, 48)
        row += 1
        m0 = row
        for uid in by_count[:MATRIX_USERS]:
            ws.write_string(row, 0, clean(agg.name_of(uid)), F["text"])
            for j, srv in enumerate(servers[:25]):
                n = result.user_server.get((uid, srv), 0)
                if n:
                    ws.write_number(row, 1 + j, n, F["cell"])
                else:
                    ws.write_blank(row, 1 + j, None, F["cell"])
            row += 1
        if row > m0:
            ws.conditional_format(m0, 1, row - 1, min(25, len(servers)), {
                "type": "2_color_scale", "min_color": "#FFFFFF", "max_color": "#2E9E5B",
            })
        if len(servers) > 25:
            ws.write_string(row, 0, f"… показаны первые 25 серверов из {len(servers)}", F["note"])
            row += 1

def sheet_staff(wb, F, agg: Agg, result: ScanResult, guild_name: str, name_w):
    ws = wb.add_worksheet("Администрация")
    ws.set_column(0, 0, max(name_w, 40))
    ws.set_column(1, 1, 21)
    ws.set_column(2, 2, 30)
    ws.set_column(3, 3, 40)
    ws.set_column(4, 5, 14)
    blocks = staff_blocks(result, guild_name)
    if not blocks:
        ws.write_string(0, 0, "Данные об администрации не собраны.")
        return

    row = 0
    for srv, info in blocks:
        rows, total = staff_rows(agg, result, srv, info)
        ws.merge_range(row, 0, row, 5, f"Сервер: {srv}", F["section"])
        row += 1
        for c, h in enumerate(["Пользователь", "ID", "Должность", "Роли администрации",
                               "Сообщений", "Доля от всех"]):
            ws.write_string(row, c, h, F["head"])
        row += 1
        staff_sum = 0
        for uid, mb, n in rows:
            staff_sum += n
            ws.write_string(row, 0, clean(staff_label(mb)), F["text"])
            ws.write_string(row, 1, str(uid), F["text"])
            ws.write_string(row, 2, KIND_RU[mb.kind], F["text"])
            ws.write_string(row, 3, clean(", ".join(mb.roles) or "—"), F["text"])
            ws.write_number(row, 4, n, F["int"])
            ws.write_number(row, 5, n / total if total else 0, F["pct"])
            row += 1
        ws.write_string(row, 0, f"Администрация всего: {len(rows)} чел.", F["tot_text"])
        ws.write_blank(row, 1, None, F["tot_text"])
        ws.write_blank(row, 2, None, F["tot_text"])
        ws.write_blank(row, 3, None, F["tot_text"])
        ws.write_number(row, 4, staff_sum, F["tot_int"])
        ws.write_number(row, 5, staff_sum / total if total else 0, F["pct"])
        row += 1
        ws.write_string(row, 0, "Остальные участники", F["text"])
        for c in (1, 2, 3):
            ws.write_blank(row, c, None, F["text"])
        ws.write_number(row, 4, total - staff_sum, F["int"])
        ws.write_number(row, 5, (total - staff_sum) / total if total else 0, F["pct"])
        row += 1
        if info.unmatched_roles:
            ws.write_string(row, 0, "Не найдены роли из ADMIN_ROLES: " + ", ".join(info.unmatched_roles), F["note"])
            row += 1
        if info.partial:
            ws.write_string(row, 0, "Список участников мог загрузиться не полностью.", F["note"])
            row += 1
        row += 1
        row = write_admin_events(ws, F, row, agg, result, srv)

def roles_blocks(result: ScanResult, guild_name: str) -> list:
    """[(название сервера, RolesInfo)] — один блок для сервера или по блоку на каждый в сумме."""
    if result.roles_servers:
        return list(result.roles_servers.items())
    return [(guild_name, result.roles)] if result.roles else []

def role_flags(r) -> str:
    bits = []
    if r.hoist:
        bits.append("показывается отдельной группой")
    if r.mentionable:
        bits.append("можно упоминать")
    if r.managed:
        bits.append("управляется интеграцией или ботом")
    return "; ".join(bits) or "—"

def sheet_roles(wb, F, result: ScanResult, guild_name: str):
    """Лист «Роли»: люди и их роли, боты и их роли, таблица «Роли / Цвет»."""
    ws = wb.add_worksheet("Роли")
    ws.set_column(0, 0, 36)
    ws.set_column(1, 1, 28)
    ws.set_column(2, 2, 21)
    ws.set_column(3, 3, 14)
    ws.set_column(4, 4, 80)
    blocks = roles_blocks(result, guild_name)
    if not blocks:
        ws.write_string(0, 0, "Данные о ролях не собраны.")
        return

    swatches: dict = {}                       # цвет -> формат ячейки с заливкой

    def swatch(value: int):
        fmt = swatches.get(value)
        if fmt is None:
            r, g, b = (value >> 16) & 255, (value >> 8) & 255, value & 255
            dark = (0.299 * r + 0.587 * g + 0.114 * b) < 150
            fmt = swatches[value] = wb.add_format({
                "bg_color": f"#{value:06X}", "font_color": "#FFFFFF" if dark else "#000000",
                "border": 1, "border_color": "#D9D9D9", "valign": "vcenter", "align": "center"})
        return fmt

    row = 0

    def member_table(title: str, members: dict, empty_text: str):
        nonlocal row
        ws.merge_range(row, 0, row, 4, title, F["section"])
        row += 1
        if not members:
            ws.write_string(row, 0, empty_text, F["note"])
            row += 2
            return
        for c, h in enumerate(["Ник на сервере", "Оригинальный ник", "ID", "Ролей", "Роли"]):
            ws.write_string(row, c, h, F["head"])
        row += 1
        items = sorted(members.items(), key=lambda kv: (-kv[1].top_pos, kv[1].name.casefold()))
        for uid, mb in items:
            ws.write_string(row, 0, clean(mb.name), F["text"])
            ws.write_string(row, 1, clean(mb.username), F["text"])
            ws.write_string(row, 2, str(uid), F["text"])
            ws.write_number(row, 3, len(mb.roles), F["int"])
            ws.write_string(row, 4, clean(", ".join(mb.roles) or "—"), F["text"])
            row += 1
        row += 1

    for srv, info in blocks:
        ws.merge_range(row, 0, row, 4, f"Сервер: {srv}", F["bold"])
        row += 1
        if info.partial:
            ws.write_string(row, 0, "Список участников мог загрузиться не полностью.", F["note"])
            row += 1

        member_table(f"1. Пользователи и их роли ({len(info.members)})", info.members,
                     "Пользователей не найдено.")
        member_table(f"2. Боты на сервере ({len(info.bots)})", info.bots,
                     "Ботов на сервере нет. Их сообщения в статистику не входят.")

        ws.merge_range(row, 0, row, 4, f"3. Роли / Цвет ({len(info.roles)})", F["section"])
        row += 1
        for c, h in enumerate(["Роль", "Цвет (HEX)", "ID роли", "Участников (с ботами)", "Особенности"]):
            ws.write_string(row, c, h, F["head"])
        ws.set_row(row, 32)
        row += 1
        for r in info.roles:                      # порядок как в Discord: сверху самые высокие
            ws.write_string(row, 0, clean(r.name), F["text"])
            if r.color:
                ws.write_string(row, 1, f"#{r.color:06X}", swatch(r.color))
            else:
                ws.write_string(row, 1, "— (не задан)", F["cell"])
            ws.write_string(row, 2, str(r.id), F["text"])
            ws.write_number(row, 3, r.members, F["int"])
            ws.write_string(row, 4, role_flags(r), F["text"])
            row += 1
        ws.write_string(row, 0, "Роли идут сверху вниз по иерархии Discord. Роль @everyone не показана.",
                        F["note"])
        row += 3

def sheet_role_perms(wb, F, result: ScanResult, guild_name: str):
    """Лист «Права ролей»: матрица «Роли / Права», + — право есть, - — нет."""
    ws = wb.add_worksheet("Права ролей")
    ws.set_column(0, 0, 36)
    ws.set_column(1, 120, 4.6)
    blocks = roles_blocks(result, guild_name)
    if not blocks:
        ws.write_string(0, 0, "Данные о ролях не собраны.")
        return

    border = {"border": 1, "border_color": "#D9D9D9", "align": "center", "valign": "vcenter"}
    head_rot = wb.add_format({"bold": True, "bg_color": "#1F4E78", "font_color": "#FFFFFF", "border": 1,
                              "align": "center", "valign": "bottom", "rotation": 90})
    plus = wb.add_format({**border, "bold": True, "font_color": "#1E8E3E"})
    minus = wb.add_format({**border, "font_color": "#B0B0B0"})

    row = 0
    for srv, info in blocks:
        ws.merge_range(row, 0, row, 8, f"Сервер: {srv}", F["section"])
        row += 1
        names = info.perm_order
        ws.write_string(row, 0, "Роль / Права", F["head"])
        for c, code in enumerate(names, start=1):
            ws.write_string(row, c, PERMISSION_LABELS.get(code, code), head_rot)
        ws.set_row(row, 175)
        row += 1
        rows = list(info.roles) + ([info.everyone] if info.everyone else [])
        for r in rows:
            label = "@everyone (базовые права)" if r is info.everyone else r.name
            ws.write_string(row, 0, clean(label), F["text"])
            for c, code in enumerate(names, start=1):
                if code in r.perms:
                    ws.write_string(row, c, "+", plus)
                else:
                    ws.write_string(row, c, "-", minus)
            row += 1
        ws.write_string(row, 0, "+ право включено у роли, - нет. Роль с правом «Администратор» "
                                "фактически имеет все права, но здесь отмечены только явно включённые.",
                        F["note"])
        row += 3

# ---------- Каналы ----------

def channels_blocks(result: ScanResult, guild_name: str) -> list:
    """[(название сервера, {id: ChannelInfo})] — один блок для сервера или по блоку на каждый в сумме."""
    if result.channels_servers:
        return list(result.channels_servers.items())
    return [(guild_name, result.channels_info)] if result.channels_info else []

def _chan_sort_key(ch, by_id: dict) -> tuple:
    """Порядок как в Discord: без категории, затем категории с их каналами; ветки сразу под родителем."""
    if ch.parent_id:
        p = by_id.get(ch.parent_id)
        base = (_chan_sort_key(p, by_id) if (p is not None and not p.parent_id)
                else (10 ** 6, 0, 2, 0, 0, ch.parent_id))
        return base + (1, ch.created.timestamp() if ch.created else 0, ch.id)
    if ch.kind == "category":
        return (ch.position, ch.id, 0, 0, 0, ch.id)
    cat = by_id.get(ch.category_id) if ch.category_id else None
    voice = 1 if ch.kind in ("voice", "stage") else 0
    return (cat.position if cat else -1, ch.category_id or 0, 1, voice, ch.position, ch.id)

def _perm_list(codes: list) -> str:
    return ", ".join(PERMISSION_LABELS.get(c, c) for c in codes) or "—"

def _ow_who(o) -> str:
    return ("Роль " if o.kind == "role" else "Участник ") + o.name

def _ow_text(ch) -> str:
    """Явные права ролей и участников в канале одним текстом (по строке на роль / участника)."""
    if not ch.has_snapshot:
        return "нет данных (выполните -sync)"
    if ch.parent_id:
        return "— (ветка: права берутся от родительского канала)"
    if not ch.overwrites:
        return "—"
    lines = []
    for o in sorted(ch.overwrites, key=lambda x: (x.kind != "role", x.name.casefold())):
        parts = []
        if o.allow:
            parts.append("разрешено: " + _perm_list(o.allow))
        if o.deny:
            parts.append("запрещено: " + _perm_list(o.deny))
        lines.append(f"{_ow_who(o)} — " + ("; ".join(parts) if parts else "без явных изменений"))
    return "\n".join(lines)

def _chan_state(ch) -> str:
    if not ch.has_snapshot:
        return "Нет данных снимка (выполните -sync)"
    if ch.present:
        return "Есть"
    return "Удалён" + (f" (замечено ≈ {ch.gone:%d.%m.%Y})" if ch.gone else "")

def _chan_features(ch) -> str:
    bits = []
    if ch.nsfw:
        bits.append("возрастное ограничение 18+")
    if ch.slowmode:
        bits.append(f"медленный режим {ch.slowmode} с")
    if ch.kind in ("voice", "stage"):
        if ch.bitrate:
            bits.append(f"битрейт {ch.bitrate // 1000} кбит/с")
        if ch.user_limit:
            bits.append(f"лимит {ch.user_limit} чел.")
    if ch.synced is True:
        bits.append("права синхронизированы с категорией")
    elif ch.synced is False:
        bits.append("права отличаются от категории")
    if ch.parent_id:
        if ch.archived:
            bits.append("архивирована")
        if ch.locked:
            bits.append("закрыта")
        if ch.auto_archive:
            bits.append(f"автоархив через {ch.auto_archive / 60:g} ч")
        if ch.owner_name:
            bits.append(f"автор: {ch.owner_name}")
    if ch.excluded:
        bits.append("исключён из статистики правилами")
    return "\n".join(bits) or "—"

def sheet_channels(wb, F, result: ScanResult, guild_name: str):
    """Лист «Каналы»: все известные боту каналы, категории и ветки со всеми сведениями и явными правами."""
    ws = wb.add_worksheet("Каналы")
    heads = ["Канал", "Тип", "Состояние", "Категория / родитель", "ID", "Создан", "Сообщений за период",
             "Авторов", "Тема", "Особенности", "Права ролей и участников в канале (явные)"]
    for c, w in enumerate([38, 18, 26, 28, 21, 17, 12, 10, 40, 40, 80]):
        ws.set_column(c, c, w)
    blocks = channels_blocks(result, guild_name)
    if not blocks:
        ws.write_string(0, 0, "Данные о каналах не собраны.")
        return

    base = {"border": 1, "border_color": "#D9D9D9", "valign": "top"}
    red = {"font_color": "#9C0006", "bg_color": "#FFEFEF"}
    wrap = wb.add_format({**base, "text_wrap": True})
    wrap_gone = wb.add_format({**base, "text_wrap": True, **red})
    num = wb.add_format({**base, "num_format": "#,##0"})
    num_gone = wb.add_format({**base, "num_format": "#,##0", **red})

    tot: dict = defaultdict(int)
    auth: dict = defaultdict(set)
    for (uid, cid), n in result.user_channel.items():
        tot[cid] += n
        auth[cid].add(uid)

    row = 0
    for srv, chans in blocks:
        gone_n = sum(1 for c in chans.values() if not c.present)
        ws.merge_range(row, 0, row, len(heads) - 1, f"Сервер: {srv}", F["section"])
        row += 1
        ws.write_string(row, 0, f"Каналов, категорий и веток: {len(chans)}; "
                                f"из них удалено из Discord: {gone_n}", F["note"])
        row += 1
        for c, h in enumerate(heads):
            ws.write_string(row, c, h, F["head"])
        ws.set_row(row, 34)
        row += 1
        for ch in sorted(chans.values(), key=lambda x: _chan_sort_key(x, chans)):
            tf, nf = (wrap_gone, num_gone) if not ch.present else (wrap, num)
            name = ch.name if ch.kind == "category" else ch.label
            if ch.has_snapshot and not ch.present:
                name += CHANNEL_GONE_MARK
            where = (f"ветка канала «{ch.parent_name}»" if ch.parent_id and ch.parent_name
                     else ch.category_name or "—")
            ws.write_string(row, 0, clean(name), tf)
            ws.write_string(row, 1, CHANNEL_KIND_LABELS.get(ch.kind, ch.kind), tf)
            ws.write_string(row, 2, _chan_state(ch), tf)
            ws.write_string(row, 3, clean(where), tf)
            ws.write_string(row, 4, str(ch.id), tf)
            ws.write_string(row, 5, f"{ch.created:%d.%m.%Y %H:%M}" if ch.created else "—", tf)
            if ch.kind == "category":
                ws.write_string(row, 6, "—", tf)
                ws.write_string(row, 7, "—", tf)
            else:
                ws.write_number(row, 6, tot.get(ch.id, 0), nf)
                ws.write_number(row, 7, len(auth.get(ch.id, ())), nf)
            ws.write_string(row, 8, clean(ch.topic) or "—", tf)
            ws.write_string(row, 9, clean(_chan_features(ch)), tf)
            ws.write_string(row, 10, clean(_ow_text(ch)), tf)
            row += 1
        row += 1
        for line in (
            "Красным выделены каналы и ветки, которых уже нет в Discord (по последнему снимку; дата — когда бот "
            "это заметил, она приблизительная). Их сообщения в статистику входят.",
            "Показаны только права, явно заданные внутри канала. Итоговые права человека зависят ещё от прав "
            "ролей сервера (лист «Права ролей») и от прав категории.",
            "Сообщения и авторы — за выбранный период. Время создания — по ID канала (часовой пояс "
            f"{TZ_NAME}).",
        ):
            ws.write_string(row, 0, line, F["note"])
            row += 1
        row += 2

def sheet_channel_perms(wb, F, result: ScanResult, guild_name: str):
    """Лист «Права каналов»: плоский список «канал -> роль / участник -> разрешено / запрещено» (для фильтра)."""
    ws = wb.add_worksheet("Права каналов")
    heads = ["Канал", "Тип канала", "Состояние", "Кому", "Роль / участник", "Разрешено", "Запрещено"]
    for c, w in enumerate([38, 18, 24, 12, 28, 70, 70]):
        ws.set_column(c, c, w)
    blocks = channels_blocks(result, guild_name)
    if not blocks:
        ws.write_string(0, 0, "Данные о каналах не собраны.")
        return

    base = {"border": 1, "border_color": "#D9D9D9", "valign": "top"}
    red = {"font_color": "#9C0006", "bg_color": "#FFEFEF"}
    wrap = wb.add_format({**base, "text_wrap": True})
    wrap_gone = wb.add_format({**base, "text_wrap": True, **red})

    row = 0
    for srv, chans in blocks:
        ws.merge_range(row, 0, row, len(heads) - 1, f"Сервер: {srv}", F["section"])
        row += 1
        for c, h in enumerate(heads):
            ws.write_string(row, c, h, F["head"])
        ws.set_row(row, 24)
        row += 1
        start = row
        for ch in sorted(chans.values(), key=lambda x: _chan_sort_key(x, chans)):
            if ch.parent_id or not ch.overwrites:
                continue
            tf = wrap if ch.present else wrap_gone
            name = ch.name if ch.kind == "category" else ch.label
            if not ch.present:
                name += CHANNEL_GONE_MARK
            for o in sorted(ch.overwrites, key=lambda x: (x.kind != "role", x.name.casefold())):
                ws.write_string(row, 0, clean(name), tf)
                ws.write_string(row, 1, CHANNEL_KIND_LABELS.get(ch.kind, ch.kind), tf)
                ws.write_string(row, 2, _chan_state(ch), tf)
                ws.write_string(row, 3, "Роль" if o.kind == "role" else "Участник", tf)
                ws.write_string(row, 4, clean(o.name), tf)
                ws.write_string(row, 5, clean(_perm_list(o.allow)), tf)
                ws.write_string(row, 6, clean(_perm_list(o.deny)), tf)
                row += 1
        if row == start:
            ws.write_string(row, 0, "Явных прав в каналах не найдено (или снимок каналов ещё не сохранён: "
                                    "выполните -sync).", F["note"])
            row += 1
        row += 2

def sheet_audit(wb, F, agg: Agg, result: ScanResult, params: ScanParams, name_w):
    """Лист «Аудит»: сводка по журналу аудита (действия администрации)."""
    ws = wb.add_worksheet("Аудит")
    ws.set_column(0, 0, max(name_w, 38))
    ws.set_column(1, 1, 34)
    ws.set_column(2, 5, 16)
    row = 0

    def section(text, note=None):
        nonlocal row
        ws.merge_range(row, 0, row, 5, text, F["section"])
        row += 1
        if note:
            ws.write_string(row, 0, note, F["note"])
            row += 1

    def head(titles):
        nonlocal row
        for c, t in enumerate(titles):
            ws.write_string(row, c, t, F["head"])
        row += 1

    def line(label, value):
        nonlocal row
        ws.write_string(row, 0, label, F["bold"])
        if isinstance(value, (int, float)):
            ws.write_number(row, 1, value, F["int"])
        else:
            ws.write_string(row, 1, clean(str(value)), F["text"])
        row += 1

    def actor(uid):
        if not uid:
            return AUDIT_UNKNOWN_ACTOR
        return clean(result.audit_names.get(uid) or agg.names.get(uid) or str(uid))

    total = result.audit_total
    units_total = sum(result.audit_units.values())

    # 1. Сводка
    section("1. Сводка", f"Период: {period_text(params)}. Discord хранит журнал аудита около "
                         f"{AUDIT_RETENTION_DAYS} дней.")
    line("Статус", AUDIT_STATUS.get(result.audit_mode, result.audit_mode))
    line("Записей учтено", total)
    line("Затронуто объектов (сообщений, участников и т. п.)", units_total)
    line("Типов действий", len(result.audit_actions))
    line("Участников совершили действия", len({u for (u, _c) in result.audit_user_action if u}))
    if result.audit_first:
        line("Первая запись", result.audit_first.strftime(DATE_FMT))
    if result.audit_last:
        line("Последняя запись", result.audit_last.strftime(DATE_FMT))
    line("Пропущено (автомодерация и др. из AUDIT_SKIP_ACTIONS)", result.audit_skipped)
    line("Записей без известного автора", result.audit_unknown_actor)
    if result.audit_truncated:
        line("⚠ Внимание", "Достигнут лимит числа записей: данные неполные.")
    row += 1

    if not total:
        ws.write_string(row, 0, "Записей журнала аудита за выбранный период не найдено.")
        return

    # 2. По типам действий
    section("2. По типам действий",
            "«Объектов» — сколько всего затронуто: Discord склеивает подряд идущие удаления сообщений "
            "в одну запись, поэтому сообщений обычно больше, чем записей.")
    head(["Действие", "Код", "Записей", "Доля", "Объектов"])
    by_action = sorted(result.audit_actions.items(), key=lambda it: (-it[1], it[0]))
    for code, n in by_action:
        ws.write_string(row, 0, AUDIT_LABELS.get(code, code), F["text"])
        ws.write_string(row, 1, code, F["text"])
        ws.write_number(row, 2, n, F["int"])
        ws.write_number(row, 3, n / total, F["pct"])
        ws.write_number(row, 4, result.audit_units.get(code, n), F["int"])
        row += 1
    ws.write_string(row, 0, "ВСЕГО", F["tot_text"])
    ws.write_blank(row, 1, None, F["tot_text"])
    ws.write_number(row, 2, total, F["tot_int"])
    ws.write_blank(row, 3, None, F["tot_text"])
    ws.write_number(row, 4, units_total, F["tot_int"])
    row += 2

    # 3. По дням
    section("3. По дням", "Дни — по часовому поясу " + TZ_NAME + ". Дни без записей не показаны.")
    head(["Дата", "Записей"])
    for day, n in sorted(result.audit_day.items()):
        ws.write_datetime(row, 0, day, F["date"])
        ws.write_number(row, 1, n, F["int"])
        row += 1
    row += 1

    # Подготовка данных по участникам
    a_total: dict = defaultdict(int)
    a_units: dict = defaultdict(int)
    per_actor: dict = defaultdict(list)
    for (uid, code), n in result.audit_user_action.items():
        a_total[uid] += n
        per_actor[uid].append((code, n, result.audit_user_units.get((uid, code), n)))
    for (uid, _code), u in result.audit_user_units.items():
        a_units[uid] += u
    ranked = sorted(a_total, key=lambda u: (-a_total[u], actor(u).casefold(), u))

    # 4. Кто сколько действий совершил
    section("4. Кто сколько действий совершил")
    head(["Пользователь", "ID", "Записей", "Доля", "Объектов", "Типов действий"])
    for uid in ranked:
        ws.write_string(row, 0, actor(uid), F["text"])
        ws.write_string(row, 1, str(uid) if uid else "—", F["text"])
        ws.write_number(row, 2, a_total[uid], F["int"])
        ws.write_number(row, 3, a_total[uid] / total, F["pct"])
        ws.write_number(row, 4, a_units[uid], F["int"])
        ws.write_number(row, 5, len(per_actor[uid]), F["int"])
        row += 1
    row += 1

    # 5. Кто что сделал
    section("5. Кто что сделал", "Участники — по убыванию числа записей, внутри — по убыванию действий.")
    head(["Пользователь", "Действие", "Записей", "Объектов"])
    for uid in ranked:
        for code, n, units in sorted(per_actor[uid], key=lambda it: (-it[1], it[0])):
            ws.write_string(row, 0, actor(uid), F["text"])
            ws.write_string(row, 1, AUDIT_LABELS.get(code, code), F["text"])
            ws.write_number(row, 2, n, F["int"])
            ws.write_number(row, 3, units, F["int"])
            row += 1

def sheet_info(wb, F, guild_name, params, state, matrix_note, truncated, merged=False):
    wi = wb.add_worksheet("Служебное")
    wi.set_column(0, 0, 40)
    wi.set_column(1, 1, 90)
    info = [
        ("Сервер", guild_name),
        ("Период", period_text(params)),
        ("Суммарный файл", "да" if merged else "нет"),
    ]
    if params.compare:
        info.append(("Сравнение с периодом", prev_period_text(params)))
    info += [
        ("Часовой пояс", TZ_NAME),
        ("Фильтр: пользователь", params.user.display_name if params.user else "все"),
        ("Фильтр: канал", chan_label(params.channel) if params.channel else "все"),
        ("Порядок пользователей", SORT_LABELS[params.sort_key]),
        ("Матрица", matrix_note),
        ("Сформирован", datetime.now(TZ).strftime("%d.%m.%Y %H:%M")),
        ("Каналов и веток обработано", f"{state.channels_done} из {state.total_channels}"),
        ("Не читались (в периоде там нет сообщений)", fmt_num(state.inactive)),
        ("Просмотрено сообщений", fmt_num(state.seen)),
        ("Учтено сообщений", fmt_num(state.counted)),
        ("Что считается", "Обычные сообщения и ответы людей; боты и системные сообщения не учитываются."),
        ("Реакции", REACTION_LABELS.get(params.reactions, params.reactions)),
    ]
    if params.reactions != "off":
        info.append(("Сообщений с реакциями", fmt_num(state.reaction_msgs)))
        if params.reactions == "full":
            info.append(("Запросов «кто поставил реакцию»", fmt_num(state.reaction_requests)))
    if params.compare:
        info.append(("Про просмотренные", "Счётчики сообщений включают и предыдущий период (его тоже приходится читать)."))
    if state.cancelled:
        info.append(("⚠ Внимание", "Сбор остановлен вручную: данные НЕПОЛНЫЕ."))
    if truncated:
        info.append(("⚠ Внимание", f"Лист «По дням (список)» обрезан до {fmt_num(MAX_LIST_ROWS)} строк (лимит Excel)."))
    for note in state.notes:
        info.append(("Примечание", note))
    row = 0
    for k, v in info:
        wi.write_string(row, 0, k, F["bold"])
        wi.write_string(row, 1, clean(v), F["wrap"])
        row += 1

    def section(title: str, items: list[str]):
        nonlocal row
        if not items:
            return
        row += 1
        wi.write_string(row, 0, f"{title} ({len(items)})", F["section"])
        wi.write_blank(row, 1, None, F["section"])
        for it in items:
            row += 1
            wi.write_string(row, 1, clean(it))
        row += 1

    section("Исключено по правилам (вместе с ветками)", state.excluded)
    section("Правила исключения, которые ни с чем не совпали", state.unused_rules)
    section("Нет доступа", state.skipped)
    section("Ошибки чтения", state.failed)

def build_xlsx(guild_name: str, params: ScanParams, state: ScanState, result: ScanResult) -> bytes:
    agg = aggregate(params, result)
    buf = io.BytesIO()
    wb = xlsxwriter.Workbook(buf, {
        "in_memory": True,
        "strings_to_numbers": False,
        "strings_to_formulas": False,
        "strings_to_urls": False,
    })
    F = make_formats(wb)
    name_w = min(45, max(14, max((len(agg.name_of(u)) for u in agg.order), default=14) + 2))

    sheet_summary(wb, F, agg, params, state, name_w)
    matrix_note = sheet_matrix(wb, F, agg, params, name_w)
    truncated = sheet_daily(wb, F, agg, name_w)
    sheet_analytics(wb, F, agg, result, params, name_w)
    sheet_staff(wb, F, agg, result, guild_name, name_w)
    sheet_roles(wb, F, result, guild_name)
    sheet_role_perms(wb, F, result, guild_name)
    sheet_channels(wb, F, result, guild_name)
    sheet_channel_perms(wb, F, result, guild_name)
    if result.audit_mode != "off":
        sheet_audit(wb, F, agg, result, params, name_w)
    sheet_info(wb, F, guild_name, params, state, matrix_note, truncated, agg.merged)

    wb.close()
    return buf.getvalue()

# ---------- Текстовый отчёт ----------

def build_report(guild_name: str, params: ScanParams, state: ScanState, result: ScanResult) -> str:
    agg = aggregate(params, result)
    order, totals, per_user = agg.order, agg.totals, agg.per_user
    name_of = agg.name_of

    lines = [
        "=== ОТЧЕТ ПО СООБЩЕНИЯМ СЕРВЕРА ===",
        f"Сервер: {guild_name}",
        f"Период: {period_text(params)} (часовой пояс: {TZ_NAME})",
        f"Фильтры: пользователь = {params.user.display_name if params.user else 'все'}, "
        f"канал = {chan_label(params.channel) if params.channel else 'все'}",
        f"Порядок пользователей: {SORT_LABELS[params.sort_key]}; даты — по возрастанию",
        f"Сформирован: {datetime.now(TZ).strftime('%d.%m.%Y %H:%M')}",
        f"Обработано каналов и веток: {state.channels_done} из {state.total_channels}; "
        f"просмотрено сообщений: {fmt_num(state.seen)}; учтено: {fmt_num(state.counted)}",
        "Учитываются обычные сообщения и ответы людей (боты и системные сообщения не считаются).",
    ]
    if state.cancelled:
        lines.append("!!! Сбор остановлен вручную: данные НЕПОЛНЫЕ.")
    for note in state.notes:
        lines.append(f"Примечание: {note}")
    if state.excluded:
        lines.append(f"Исключено по правилам, вместе с ветками ({len(state.excluded)}): {fmt_list(state.excluded)}")
    if state.unused_rules:
        lines.append(f"Правила исключения без совпадений ({len(state.unused_rules)}): {fmt_list(state.unused_rules)}")
    if state.inactive:
        lines.append(f"Не читались (в периоде там нет сообщений): {state.inactive}")
    if state.skipped:
        lines.append(f"Нет доступа к ({len(state.skipped)}): {fmt_list(state.skipped)}")
    if state.failed:
        lines.append(f"Ошибка чтения ({len(state.failed)}): {fmt_list(state.failed)}")
    lines.append("")

    for srv, info in staff_blocks(result, guild_name):
        rows, total = staff_rows(agg, result, srv, info)
        lines.append(f"--- АДМИНИСТРАЦИЯ: {srv} ---")
        staff_sum = 0
        for uid, mb, n in rows:
            staff_sum += n
            roles = f" ({', '.join(mb.roles)})" if mb.roles else ""
            lines.append(f"  {KIND_RU[mb.kind]}: {staff_label(mb)} (ID {uid}){roles} — сообщений: {n}")
        share = f"{staff_sum / total * 100:.1f}%" if total else "0%"
        lines.append(f"  Всего: {len(rows)} чел., сообщений: {staff_sum} ({share} от всех)")
        if info.unmatched_roles:
            lines.append(f"  Не найдены роли из ADMIN_ROLES: {', '.join(info.unmatched_roles)}")
        lines.append("")

    if not order:
        lines.append("Сообщений за выбранный период не найдено.")
        return "\n".join(lines) + "\n"

    lines.append("--- ИТОГО ПО ПОЛЬЗОВАТЕЛЯМ ---")
    lines.append(f"{'№':>4}  {'Пользователь':<{NAME_WIDTH}}  {'ID':<20}  {'Сообщений':>10}  {'Дней':>5}")
    lines.append("-" * (4 + 2 + NAME_WIDTH + 2 + 20 + 2 + 10 + 2 + 5))
    for i, uid in enumerate(order, start=1):
        lines.append(
            f"{i:>4}  {fit_name(name_of(uid)):<{NAME_WIDTH}}  {uid:<20}  "
            f"{totals[uid]:>10}  {len(per_user[uid]):>5}"
        )
    lines.append(f"{'':>4}  {'ВСЕГО':<{NAME_WIDTH}}  {'':<20}  {sum(totals.values()):>10}")
    lines.append("")

    lines.append("--- ПОДРОБНО ПО ДНЯМ ---")
    for uid in order:
        lines.append("")
        lines.append(f"{name_of(uid)} (ID {uid}) — всего {totals[uid]}, дней с сообщениями: {len(per_user[uid])}")
        for day, n in sorted(per_user[uid].items()):
            lines.append(f"    {day.strftime(DATE_FMT)} | {n}")

    return "\n".join(lines) + "\n"
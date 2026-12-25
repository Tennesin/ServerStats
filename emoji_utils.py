"""Разбор эмодзи в тексте сообщения. Про Discord и файлы этот модуль ничего не знает."""
import re
from urllib.parse import urlsplit

import emoji as _lib

# <:имя:123> и анимированные <a:имя:123>
CUSTOM_RE = re.compile(r"<(a?):(\w{1,32}):(\d{15,25})>")

# Быстрая отсечка: эмодзи всегда содержит символ с кодом >= U+203C (или это кастомный <:..:>).
# Обычный русский/английский текст сюда не попадает и тяжёлую библиотеку не вызывает.
_MAYBE = re.compile("[\u203c-\U0010ffff]|<a?:")

_SKIN = re.compile("[\U0001F3FB-\U0001F3FF]")      # оттенки кожи
_VS = re.compile("[\uFE0E\uFE0F]")                  # селекторы вариации
_GENDER = re.compile("\u200d[\u2640\u2642]$")       # 🤷‍♂️ / 🤷‍♀️ -> 🤷  (не нужно — удалите эту строку и её вызов)
_JUNK = re.compile("[\\s\u200d\uFE0E\uFE0F]")       # остатки, которые не считаются текстом

def normalize_unicode(ch: str) -> str:
    """Сливает вариации одного эмодзи: без оттенков кожи, без FE0F, без гендерного суффикса."""
    s = _SKIN.sub("", ch)
    s = _VS.sub("", s)
    return _GENDER.sub("", s)

def parse_emoji(text: str):
    """Возвращает (found, only)."""
    if not text or not _MAYBE.search(text):
        return [], False

    found = [(f"c:{m.group(3)}", m.group(2), bool(m.group(1)), int(m.group(3)))
             for m in CUSTOM_RE.finditer(text)]
    rest = CUSTOM_RE.sub(" ", text)

    lst = _lib.emoji_list(rest)
    pos, parts = 0, []
    for it in lst:
        found.append(("u:" + normalize_unicode(it["emoji"]), "", False, 0))
        parts.append(rest[pos:it["match_start"]])
        pos = it["match_end"]
    parts.append(rest[pos:])

    if not found:
        return [], False
    return found, _JUNK.sub("", "".join(parts)) == ""

# ---------- Длина сообщения и ссылки ----------

# [текст](адрес): в длину идёт только «текст»
_MASKED = re.compile(
    r"\[([^\[\]\n]+)\]\(\s*<?(https?://(?:[^\s<>()]|\([^\s<>()]*\))+)>?(?:\s+\"[^\"]*\")?\s*\)", re.I)
# Обычная ссылка или ссылка в <скобках> (без предпросмотра)
_BARE = re.compile(r"<(https?://[^\s<>]+)>|(https?://[^\s<>]+)", re.I)
# Всё, что в тексте выглядит длинным, а на экране является одним объектом
_TOKEN = re.compile(
    r"<a?:\w{1,32}:\d{15,25}>"              # серверный эмодзи
    r"|<(?:@[!&]?|#)\d{15,25}>"             # человек, роль, канал
    r"|<t:-?\d+(?::[tTdDfFsSR])?>"          # метка времени
    r"|</[\w\- ]{1,100}:\d{15,25}>"         # упоминание слеш-команды
    r"|@everyone|@here")
_GIF_HOSTS = ("tenor.com", "giphy.com", "klipy.com")

def _is_gif_link(url: str) -> bool:
    try:
        p = urlsplit(url)
        host = p.hostname or ""
    except ValueError:
        return False
    return p.path.lower().endswith(".gif") or any(host == d or host.endswith("." + d) for d in _GIF_HOSTS)

def measure_text(text: str) -> tuple:
    """(символов, обычных ссылок, гифок ссылкой).
    Эмодзи, упоминание и метка времени считаются за 1 символ, ссылка за 0."""
    if not text:
        return 0, 0, 0
    urls = []

    def masked(m):
        urls.append(m.group(2))
        return m.group(1)

    def bare(m):
        if m.group(1):
            urls.append(m.group(1))
            return ""
        url, tail = m.group(2), ""
        while url and url[-1] in ".,;:!?)]'\"|*~":      # знаки после ссылки остаются текстом
            if url[-1] == ")" and url.count("(") >= url.count(")"):
                break
            url, tail = url[:-1], url[-1] + tail
        urls.append(url)
        return tail

    text = _MASKED.sub(masked, text)
    text = _BARE.sub(bare, text)
    text = _TOKEN.sub("x", text)

    if _MAYBE.search(text):                              # каждый Unicode-эмодзи -> один символ
        pos, parts = 0, []
        for it in _lib.emoji_list(text):
            parts.append(text[pos:it["match_start"]] + "x")
            pos = it["match_end"]
        parts.append(text[pos:])
        text = "".join(parts)

    gifs = sum(1 for u in urls if _is_gif_link(u))
    return len(text.strip()), len(urls) - gifs, gifs
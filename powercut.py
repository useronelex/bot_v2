import asyncio
import copy
import hashlib
import json
import logging
import os
import random
import re
import threading
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache

import httpx
import stats
from bs4 import BeautifulSoup
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.error import RetryAfter

logger = logging.getLogger("powercut")

# ──────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = int(os.environ.get("POWERCUT_CHAT_ID"))
ADMIN_USER_ID = int(os.environ.get("ADMIN_USER_ID") or "0")
ADMIN_QUEUE = "2.1"  # зміни графіка цієї черги дублюються адміну в особисті
CHANNEL = os.environ.get("POWERCUT_CHANNEL", "pat_cherkasyoblenergo")
# Бот парсить УСІ черги (для сторінки), а в групи й користувачам (сповіщення, /graph) виводить лише ці.
# Змінити можна тут або змінною POWERCUT_QUEUES на Render, напр.: 1.1,2.1,3.1,4.2
DISPLAY_QUEUES = ["2.1", "3.1"]
QUEUES = tuple(q.strip() for q in os.environ.get("POWERCUT_QUEUES", ",".join(DISPLAY_QUEUES)).split(",") if q.strip())
# Інтервал опитування t.me/s: 30 с (раніше 10) — менше шансів на 429/бан; змінюється POWERCUT_POLL_SEC
POLL_INTERVAL = max(5.0, float(os.environ.get("POWERCUT_POLL_SEC") or "30"))
STATE_PATH = os.environ.get("POWERCUT_STATE_PATH", "powercut_state.json")
NOTIFY_ON_FIRST_RUN = os.environ.get("POWERCUT_NOTIFY_FIRST_RUN", "0") == "1"
PAGE_URL = os.environ.get("POWERCUT_PAGE_URL", "").strip()  # без значення за замовчуванням: порожньо = кнопки/команди сторінки вимкнені
MINIAPP_URL = os.environ.get("POWERCUT_MINIAPP_URL", "")  # https://t.me/<бот>/<короткa_назва> — для кнопки в групах
BUTTON_ENABLED = os.environ.get("POWERCUT_BUTTON", "1") == "1"  # кнопка "Відкрити графік" під повідомленнями з графіком
PAGE_MSG_TTL = int(os.environ.get("POWERCUT_PAGE_TTL") or "60")  # через скільки сек. прибрати повідомлення з кнопкою (0 = не прибирати)
ALERT_MAX_AGE = 36 * 3600  # про нерозпізнані пости сповіщаємо лише якщо вони свіжіші за цей вік (сек)
ALERT_AFTER_SEC = 300  # якщо канал недоступний стільки часів поспіль — сповістити адміна

URL = f"https://t.me/s/{CHANNEL}"

try:
    from zoneinfo import ZoneInfo
    KYIV = ZoneInfo("Europe/Kyiv")
except Exception:  # немає tzdata
    KYIV = timezone(timedelta(hours=3))

MONTHS = {
    "січня": 1, "лютого": 2, "березня": 3, "квітня": 4, "травня": 5, "червня": 6,
    "липня": 7, "серпня": 8, "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12,
}
MONTH_NAMES = {v: k for k, v in MONTHS.items()}

_DATE_TEXT = re.compile(r"(\d{1,2})\s+(" + "|".join(MONTHS) + r")", re.IGNORECASE)
_DATE_NUM = re.compile(r"(\d{1,2})\.(\d{2})\.(\d{4})")
_QUEUE_LINE = re.compile(r"^\s*(\d\.\d)\s+(.*)$")
_INTERVAL = re.compile(r"(\d{1,2}):(\d{2})\s*(?:[-–—]|до)\s*(\d{1,2}):(\d{2})")

# ── Фільтр територій: беремо лише блоки, що стосуються МОЇХ філій ──
# Обленерго інколи публікує в одному пості кілька блоків (область + окремі графіки для Умані тощо).
# Список "чужих" міст не ведемо: чужий блок розпізнаємо за формою заголовка (філія / ВСП / для споживачів…).
MY_AREAS = re.compile(
    os.environ.get("POWERCUT_MY_AREAS", r"Шпол|\bЧеркаси\b|Черкаськ\w*\s+(?:міськ|енергетичн)"), re.IGNORECASE
)
_SCOPED = re.compile(r"філі|ВСП|району|для споживачів|індивідуальн", re.IGNORECASE)
_EXCEPT = re.compile(r"\b(?:крім|окрім|за винятком)\b", re.IGNORECASE)


def _is_mine(head: str) -> bool:
    m = _EXCEPT.search(head)
    if m:  # "по області, крім …" — мій, якщо моїх філій після "крім" немає
        return not MY_AREAS.search(head[m.end():])
    if MY_AREAS.search(head):  # явно названо мою філію
        return True
    return not _SCOPED.search(head)  # назв немає: загальний блок мій, "для споживачів/філій …" — чужий


def _select_blocks(text: str) -> tuple[list[list[str]], int, bool]:
    """(блоки для моїх філій, усього блоків, чи є конфлікт однакових черг).
    Блок = послідовність рядків-черг; заголовок = 2 останні рядки перед ним (від емодзі 🔹 не залежимо)."""
    text = re.sub(r"[–—−]", "-", text)
    blocks: list[tuple[str, list[str]]] = []
    prev: list[str] = []  # непорожні рядки, що не є чергами
    cur: list[str] | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        m = _QUEUE_LINE.match(line)
        if m and _INTERVAL.search(m.group(2)):
            if cur is None:
                cur = []
                blocks.append((" ".join(prev[-2:]), cur))
            cur.append(line)
        else:
            cur = None
            prev.append(line.strip())
    hits = [lines for head, lines in blocks if _is_mine(head)]
    seen: set[str] = set()
    for lines in hits:
        qs = {_QUEUE_LINE.match(l).group(1) for l in lines}
        if seen & qs:
            return hits, len(blocks), True
        seen |= qs
    return hits, len(blocks), False


def _my_text(text: str) -> str:
    """Лишає з повідомлення лише блоки з чергами, що стосуються моїх філій.
    Конфлікт (однакові черги в кількох блоках) → порожній рядок, графік не публікуємо.
    Викликається лише з parse_message, який кешується, тож лог пишеться раз на унікальний текст."""
    hits, total, conflict = _select_blocks(text)
    if len(hits) < total:
        logger.info("Пропущено блоків для інших філій: %d", total - len(hits))
    if conflict:
        logger.warning("Неоднозначне повідомлення: однакові черги в кількох блоках — пропускаю")
        return ""
    return "\n".join(l for lines in hits for l in lines)


# статус для /health
_status = {"started": None, "last_ok": None, "last_error": None, "restarts": 0}

# кеш останньої успішної вичитки каналу (використовує /graph, щоб не ходити в t.me зайвий раз)
_cache: dict = {"texts": None, "ts": 0.0}
CACHE_MAX_AGE = 120        # сек: старіший кеш не використовуємо
GRAPH_COOLDOWN = 10        # сек: мінімальна пауза між відповідями /graph в одному чаті
_last_graph: dict[int, float] = {}

# облік повідомлень, які надіслав цей модуль (для /del); bot.py веде свій — додається через add_registry()
_sent: dict[int, deque] = defaultdict(lambda: deque(maxlen=200))
_extra_registries: list = []


# стек повідомлень зберігаємо на диск (том /data), щоб /del і /clean працювали після редеплою
SENT_PATH = os.path.join(os.path.dirname(STATE_PATH) or ".", "sent_messages.json")
_last_sent_dump = ""


def _load_sent_file() -> dict:
    try:
        with open(SENT_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_saved_sent = _load_sent_file()


def _restore(registry: dict, idx: int) -> None:
    for cid, ids in _saved_sent.get(str(idx), {}).items():
        registry.setdefault(int(cid), deque(maxlen=200)).extend(ids)


def _save_sent() -> None:
    """Зберегти стеки повідомлень (свій + підключені), лише якщо щось змінилось."""
    global _last_sent_dump
    try:
        data = {str(i): {str(c): list(dq) for c, dq in list(reg.items())}
                for i, reg in enumerate([_sent, *_extra_registries])}
        dump = json.dumps(data, ensure_ascii=False)
        if dump == _last_sent_dump:
            return
        tmp = SENT_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(dump)
        os.replace(tmp, SENT_PATH)
        _last_sent_dump = dump
    except Exception as e:
        logger.warning(f"Не вдалося зберегти стек повідомлень: {e}")


_restore(_sent, 0)


def _record(chat_id: int, message_id: int) -> None:
    _sent[chat_id].append(message_id)
    _save_sent()


def add_registry(registry: dict) -> None:
    """Підключити чужий облік повідомлень бота ({chat_id: deque[message_id]}), напр. bot._sent_messages."""
    if registry not in _extra_registries:
        _extra_registries.append(registry)
        _restore(registry, len(_extra_registries))


class _RateLimited(Exception):
    def __init__(self, retry_after: float):
        super().__init__(f"429, retry after {retry_after}s")
        self.retry_after = retry_after


# ──────────────────────────────────────────
# ПАРСИНГ
# ──────────────────────────────────────────
def _now_kyiv() -> datetime:
    return datetime.now(KYIV)


_MONTHS_RE = "|".join(MONTHS)
# 1) "ГПВ на 19 листопада" (але не "станом на 18 листопада")
_DATE_ON = re.compile(r"(?<!станом )\bна\s+(\d{1,2})\s+(" + _MONTHS_RE + r")\b", re.IGNORECASE)
# 2) дата, після якої йде "з 00:00", "діятимуть", "будуть застосовані" тощо
_DATE_ACTION = re.compile(
    r"(\d{1,2})\s+(" + _MONTHS_RE + r")\b(?:(?!\d{1,2}\s+(?:" + _MONTHS_RE + r")\b)[^.\n]){0,40}?"
    r"(?:\bз\s+\d{1,2}[:.]\d{2}|діят|будут|застосов|запровадж)",
    re.IGNORECASE,
)
_FIRST_ROW = re.compile(r"(?m)^\s*\d\.\d\s+.*\d{1,2}:\d{2}")


def _mk_date(day: int, month: int, today: date) -> date:
    year = today.year
    if month == 1 and today.month == 12:
        year += 1
    elif month == 12 and today.month == 1:
        year -= 1
    return date(year, month, day)


def _parse_date(text: str, today: date) -> date | None:
    """Дата графіка. Пріоритет: "на N місяця" → "N місяця діятимуть/з 00:00" → остання дата до першої черги
    → перша дата в тексті → числова dd.mm.yyyy. Так згадка іншої дати у вступі не збиває день графіка."""
    row = _FIRST_ROW.search(text)
    head = text[: row.start()] if row else text
    cands = [m.groups() for m in _DATE_ON.finditer(text)][:1]
    cands += [m.groups() for m in _DATE_ACTION.finditer(text)][:1]
    cands += [m.groups() for m in _DATE_TEXT.finditer(head)][-1:]
    cands += [m.groups() for m in _DATE_TEXT.finditer(text)][:1]
    for d, mon in cands:
        try:
            return _mk_date(int(d), MONTHS[mon.lower()], today)
        except ValueError:
            continue
    m = _DATE_NUM.search(text)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    return None


def _normalize(pairs: list[list[int]]) -> list[list[int]]:
    """Сортує інтервали й зливає ті, що перетинаються або йдуть впритул."""
    out: list[list[int]] = []
    for s, e in sorted(p for p in pairs if p[0] < p[1]):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def _parse_message(text: str, today: date) -> tuple[date, dict[str, list[list[int]]]] | None:
    """Повертає (дата, {черга: [[початок_хв, кінець_хв], ...]}) лише для потрібних черг."""
    day = _parse_date(text, today)
    if not day:
        return None
    queues: dict[str, list[list[int]]] = {}
    for line in _my_text(text).splitlines():
        m = _QUEUE_LINE.match(line)
        if not m:
            continue
        pairs = []
        for h1, m1, h2, m2 in _INTERVAL.findall(m.group(2)):
            h1, m1, h2, m2 = int(h1), int(m1), int(h2), int(m2)
            if h1 <= 24 and h2 <= 24 and m1 < 60 and m2 < 60:
                start, end = h1 * 60 + m1, h2 * 60 + m2
                if end == 0 and start > 0:  # "23:00 - 00:00" → кінець о півночі
                    end = 1440
                elif 0 < end < start:  # інтервал через північ ("22:00 - 02:00"): на цю добу рахуємо до 24:00
                    end = 1440
                pairs.append([start, end])
        if pairs:
            queues.setdefault(m.group(1), []).extend(pairs)
    queues = {q: _normalize(p) for q, p in queues.items()}
    return (day, queues) if queues else None


@lru_cache(maxsize=512)
def _parse_message_cached(text: str, today: date):
    return _parse_message(text, today)


def parse_message(text: str, today: date) -> tuple[date, dict[str, list[list[int]]]] | None:
    """Те саме, що _parse_message, але результат кешується за (текст, день): опитування каналу повторює
    ті самі повідомлення щоразу, а розбирати їх заново немає потреби. Віддаємо копію, щоб ніхто не зіпсував кеш."""
    return copy.deepcopy(_parse_message_cached(text, today))


def build_current_ts(msgs: list[tuple[str, float | None]], today: date):
    """Те саме, що build_current, але ще повертає час публікації повідомлення для кожної дати/черги."""
    current: dict[date, dict[str, list[list[int]]]] = {}
    times: dict[date, dict[str, float | None]] = {}
    for text, ts in msgs:
        parsed = parse_message(text, today)
        if parsed:
            d, queues = parsed
            current.setdefault(d, {}).update(queues)
            for q in queues:
                times.setdefault(d, {})[q] = ts
    return current, times


def build_current(texts: list[str], today: date) -> dict[date, dict[str, list[list[int]]]]:
    """Останнє (найновіше) повідомлення для дати перекриває попередні — по кожній черзі."""
    return build_current_ts([(t, None) for t in texts], today)[0]


# ──────────────────────────────────────────
# ФОРМАТУВАННЯ
# ──────────────────────────────────────────
def _t(x: int) -> str:
    return f"{x // 60:02d}:{x % 60:02d}"


def _fmt(intervals: list[list[int]] | None) -> str:
    if intervals is None:
        return "—"
    if not intervals:
        return "відключень немає"
    return ", ".join(f"{_t(s)}–{_t(e)}" for s, e in intervals)


def _fmt_date(d: date) -> str:
    return f"{d.day} {MONTH_NAMES[d.month]}"


def fmt_new(d: date, queues: dict, title: str = "⚡ Графік відключень на") -> str:
    lines = [f"{title} {_fmt_date(d)}", ""]
    lines += [f"{q}: {_fmt(queues[q])}" for q in QUEUES if q in queues]
    return "\n".join(lines)


def fmt_changed(d: date, old: dict, new: dict, diff: list[str]) -> str:
    lines = [f"🔄 Зміна графіка на {_fmt_date(d)}", ""]
    for q in diff:
        lines += [f"{q}:", f"  було: {_fmt(old.get(q))}", f"  стало: {_fmt(new.get(q))}", ""]
    same = [q for q in QUEUES if (q in new or q in old) and q not in diff]
    if same:
        lines.append("Без змін: " + ", ".join(same))
    return "\n".join(lines).strip()


# ──────────────────────────────────────────
# МИНУЛЕ НЕ ВАЖЛИВЕ: порівнюємо лише те, що ще не відбулося
# ──────────────────────────────────────────
def _cmp(intervals, d: date, today: date, now_min: int):
    """Для порівняння: сьогодні — лише від поточної хвилини, майбутні дні — повністю."""
    if intervals is None:
        return []
    if d > today:
        return [list(x) for x in intervals]
    return [[max(s, now_min), e] for s, e in intervals if e > now_min]


def _not_past(intervals, d: date, today: date, now_min: int):
    """Для показу: відкидаємо лише інтервали, що повністю закінчилися (триваючі лишаємо цілими)."""
    if intervals is None:
        return None
    if d > today:
        return [list(x) for x in intervals]
    return [list(x) for x in intervals if x[1] > now_min]


# ──────────────────────────────────────────
# СТАН
# ──────────────────────────────────────────
def _load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            st = json.load(f)
        st.setdefault("schedules", {})
        st.setdefault("initialized", True)
        return st
    except FileNotFoundError:
        return {"initialized": False, "schedules": {}}
    except Exception as e:
        logger.error(f"Не вдалося прочитати стан, починаю з нуля: {e}")
        return {"initialized": False, "schedules": {}}


def _save_state(state: dict) -> None:
    try:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, STATE_PATH)
    except Exception as e:
        logger.error(f"Не вдалося зберегти стан: {e}")


# ──────────────────────────────────────────
# МЕРЕЖА / TELEGRAM
# ──────────────────────────────────────────
async def _fetch_messages(client: httpx.AsyncClient) -> list[tuple[str, float | None]]:
    """[(текст, час_публікації_unix | None), ...] від найстарішого до найновішого."""
    r = await client.get(URL)
    if r.status_code == 429:
        try:
            ra = float(r.headers.get("Retry-After", "60"))
        except ValueError:
            ra = 60.0
        raise _RateLimited(ra)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    msgs: list[tuple[str, float | None]] = []

    def _text(el) -> str:
        for br in el.find_all("br"):
            br.replace_with("\n")
        return el.get_text()

    for wrap in soup.select("div.tgme_widget_message"):
        el = wrap.select_one(".tgme_widget_message_text")
        if not el:
            continue
        ts = None
        t = wrap.select_one("a.tgme_widget_message_date time[datetime]") or wrap.select_one("time[datetime]")
        if t:
            try:
                ts = datetime.fromisoformat(t["datetime"]).timestamp()
            except Exception:
                ts = None
        msgs.append((_text(el), ts))
    if not msgs:  # запасний розбір без часу
        msgs = [(_text(el), None) for el in soup.select("div.tgme_widget_message_text")]
    if not msgs:
        raise RuntimeError("На сторінці каналу не знайдено повідомлень")
    return msgs


async def _fetch_texts(client: httpx.AsyncClient) -> list[str]:
    return [t for t, _ in await _fetch_messages(client)]


def _page_markup(private: bool):
    """Кнопка «Відкрити графік»: у приваті — міні-застосунок, у групах (Telegram не дозволяє web_app) — посилання."""
    if not BUTTON_ENABLED or not (PAGE_URL or MINIAPP_URL):
        return None
    label = "📊 Відкрити графік"
    if private:
        btn = InlineKeyboardButton(label, web_app=WebAppInfo(url=PAGE_URL))
    else:
        btn = InlineKeyboardButton(label, url=MINIAPP_URL or PAGE_URL)
    return InlineKeyboardMarkup([[btn]])


async def _send(bot: Bot, chat_id: int, text: str, reply_markup=None) -> bool:
    for _ in range(3):
        try:
            sent = await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
            _record(chat_id, sent.message_id)
            return True
        except RetryAfter as e:
            ra = e.retry_after
            await asyncio.sleep((ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 1)
        except Exception as e:
            logger.error(f"Помилка відправки в {chat_id}: {e}")
            await asyncio.sleep(2)
    return False


# ──────────────────────────────────────────
# СПОВІЩЕННЯ АДМІНУ ПРО НЕРОЗПІЗНАНІ ГРАФІКИ
# ──────────────────────────────────────────
# Тривога лише там, де формат справді схожий на графік, але розібрати його не вдалося.
# Звичайні новини, ГОП для бізнесу та графіки лише для інших філій (напр. Умань) — це НЕ тривога.
_HOURLY_LINE = re.compile(r"(?m)^\W*\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}\s+\d(?:\s*(?:,|та|і)\s*\d)*\s*черг")
_QUEUE_START = re.compile(r"(?m)^\s*\d\.\d\s+\S")


@lru_cache(maxsize=256)
def _diagnose(text: str, today: date) -> str | None:
    """Причина, чому пост ВИГЛЯДАЄ як графік, але не розпізнаний. None — розпізнано або це не графік."""
    if _parse_message_cached(text, today) is not None:
        return None
    norm = re.sub(r"[–—−]", "-", text)
    rows = [l for l in norm.splitlines() if (m := _QUEUE_LINE.match(l)) and _INTERVAL.search(m.group(2))]
    if rows:
        if _parse_date(text, today) is None:
            return "є рядки з чергами, але не знайдено дату"
        _, _, conflict = _select_blocks(text)
        if conflict:
            return "однакові черги в кількох блоках (неоднозначно)"
        return None  # усі блоки для інших філій (напр. лише Умань) — очікувано, не тривога
    if len(_HOURLY_LINE.findall(norm)) >= 3:
        return "графік у іншому форматі: по годинах («00:00-01:00 6 та 1 черги»)"
    starts = _QUEUE_START.findall(norm)
    if len(starts) >= 3 and re.search(r"відключ|електропостач", norm, re.IGNORECASE):
        return "є рядки з номерами черг, але формат часу не розпізнано"
    return None


async def _check_unrecognized(bot: Bot, msgs: list[tuple[str, float | None]], state: dict, today: date) -> None:
    """Сповіщає адміна (один раз на пост) про свіжі пости, схожі на графік, але нерозпізнані."""
    alerted: list[str] = state.setdefault("alerted", [])
    now = time.time()
    dirty = False
    for text, ts in msgs:
        if ts is None or now - ts > ALERT_MAX_AGE:
            continue
        reason = _diagnose(text, today)
        if not reason:
            continue
        key = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
        if key in alerted:
            continue
        logger.warning("Нерозпізнаний графік: %s", reason)
        if ADMIN_USER_ID:
            body = f"⚠️ Не вдалося розпізнати графік: {reason}.\nГрафік у боті НЕ оновлено.\n\n{text[:1500]}"
            if not await _send(bot, ADMIN_USER_ID, body):
                continue  # не вдалося надіслати — спробуємо наступного циклу
        alerted.append(key)
        dirty = True
    if dirty:
        del alerted[:-100]
        _save_state(state)


async def _process(bot: Bot, texts: list[str], state: dict, today: date, now_min: int | None = None) -> None:
    if now_min is None:
        kn = _now_kyiv()
        now_min = kn.hour * 60 + kn.minute
    schedules: dict = state["schedules"]

    for k in list(schedules):  # прибираємо минулі дні
        try:
            if date.fromisoformat(k) < today:
                del schedules[k]
        except ValueError:
            del schedules[k]

    first_run = not state.get("initialized")
    dirty = False

    for d, queues in sorted(build_current(texts, today).items()):
        if d < today:
            continue
        key = d.isoformat()
        old = schedules.get(key)
        admin_msg = None

        if old is None:
            if first_run and not NOTIFY_ON_FIRST_RUN:
                schedules[key] = queues
                dirty = True
                continue
            shown = {q: _not_past(iv, d, today, now_min) for q, iv in queues.items() if q in QUEUES}
            if not any(shown.values()):  # увесь графік уже в минулому — просто запам'ятовуємо
                schedules[key] = queues
                dirty = True
                continue
            msg = fmt_new(d, shown)
            if ADMIN_QUEUE in shown:
                admin_msg = fmt_new(d, {ADMIN_QUEUE: shown[ADMIN_QUEUE]})
        else:
            diff = [
                q for q in QUEUES
                if q in queues and _cmp(old.get(q), d, today, now_min) != _cmp(queues[q], d, today, now_min)
            ]
            if not diff:
                # змінилося лише минуле (або нічого) — тихо оновлюємо збережені дані, без сповіщення
                merged = {**old, **queues}
                if merged != old:
                    schedules[key] = merged
                    dirty = True
                continue
            names = [q for q in QUEUES if q in old or q in queues]
            old_show = {q: _not_past(old.get(q), d, today, now_min) for q in names}
            new_show = {q: _not_past(queues.get(q, old.get(q)), d, today, now_min) for q in names}
            msg = fmt_changed(d, old_show, new_show, diff)
            if ADMIN_QUEUE in diff:
                admin_msg = fmt_changed(d, {ADMIN_QUEUE: old_show.get(ADMIN_QUEUE)}, {ADMIN_QUEUE: new_show.get(ADMIN_QUEUE)}, [ADMIN_QUEUE])

        if await _send(bot, CHAT_ID, msg, _page_markup(CHAT_ID > 0)):
            if admin_msg and ADMIN_USER_ID and ADMIN_USER_ID != CHAT_ID:
                await _send(bot, ADMIN_USER_ID, admin_msg, _page_markup(True))
            logger.info(f"Надіслано сповіщення про графік на {key}")
            schedules[key] = {**(old or {}), **queues}
            dirty = True
        else:
            logger.error(f"Не вдалося надіслати сповіщення на {key}, повторю наступного циклу")

    if first_run:
        state["initialized"] = True
        dirty = True
    if dirty:
        _save_state(state)


# ──────────────────────────────────────────
# КОМАНДА /graph (тільки адмін)
# ──────────────────────────────────────────
async def current_schedules_text(only_queue: str | None = None) -> str:
    """Поточні графіки (на сьогодні й далі) одним текстом. Бере кеш парсера або свіжу вичитку."""
    texts = _cache["texts"] if time.time() - _cache["ts"] <= CACHE_MAX_AGE else None
    if texts is None:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                 "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
        async with httpx.AsyncClient(headers=headers, timeout=15, follow_redirects=True) as client:
            texts = await _fetch_texts(client)
    today = _now_kyiv().date()
    current = {}
    for d, qs in build_current(texts, today).items():
        shown = {q: iv for q, iv in qs.items() if q in QUEUES and (only_queue is None or q == only_queue)}
        if d >= today and shown:
            current[d] = shown
    if not current:
        return "Актуальних графіків для черг " + ", ".join((only_queue,) if only_queue else QUEUES) + " у каналі не знайдено."
    return "\n\n".join(fmt_new(d, q, "📋 Поточний графік на") for d, q in sorted(current.items()))


async def _delete_quietly(msg) -> None:
    try:
        await msg.delete()
    except Exception:
        pass  # немає права видаляти або повідомлення вже зникло


async def _notice(bot, chat_id: int, text: str, ttl: int = 5) -> None:
    """Коротке службове повідомлення, яке саме зникає."""
    try:
        m = await bot.send_message(chat_id=chat_id, text=text)
        await asyncio.sleep(ttl)
        await bot.delete_message(chat_id=chat_id, message_id=m.message_id)
    except Exception:
        pass


async def cmd_graph(update, context) -> None:
    """/graph — доступна всім. Команду користувача видаляємо, графік надсилаємо в той самий чат."""
    msg = update.effective_message
    if not msg:
        return
    chat_id = msg.chat_id
    stats.track(update.effective_user, "graph")
    await _delete_quietly(msg)

    now = time.time()
    if now - _last_graph.get(chat_id, 0) < GRAPH_COOLDOWN:
        return  # захист від спаму: мовчки ігноруємо
    _last_graph[chat_id] = now
    try:
        text = await current_schedules_text(ADMIN_QUEUE if ADMIN_USER_ID and chat_id == ADMIN_USER_ID else None)
    except Exception as e:
        logger.error(f"/graph: {e}")
        await _notice(context.bot, chat_id, "Не вдалося отримати графік, спробуйте за хвилину.")
        return
    chat = update.effective_chat
    markup = _page_markup(chat is not None and chat.type == "private")
    sent = await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
    _record(chat_id, sent.message_id)


async def cmd_del(update, context) -> None:
    """/del — видалити останнє повідомлення бота в цьому чаті (графік, сповіщення, відео). Доступна всім."""
    msg = update.effective_message
    if not msg:
        return
    chat_id = msg.chat_id
    stats.track(update.effective_user, "del")
    await _delete_quietly(msg)

    registries = [_sent, *_extra_registries]
    for _ in range(5):
        best = None  # (message_id, registry)
        for reg in registries:
            dq = reg.get(chat_id)
            if dq:
                mid = max(dq)
                if best is None or mid > best[0]:
                    best = (mid, reg)
        if best is None:
            break
        mid, reg = best
        try:
            reg[chat_id].remove(mid)
        except ValueError:
            pass
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=mid)
            return
        except Exception as e:  # вже видалено вручну / надто старе — пробуємо попереднє
            logger.warning(f"/del: не вдалося видалити {mid}: {e}")
    await _notice(context.bot, chat_id, "Немає повідомлень бота для видалення.")


_bg_tasks: set = set()


async def _delete_later(bot, chat_id: int, message_id: int, ttl: float) -> None:
    await asyncio.sleep(ttl)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def cmd_web(update, context) -> None:
    """/web — команду видаляємо, натомість кидаємо кнопку, що відкриває сторінку у вбудованому браузері."""
    msg = update.effective_message
    if not msg:
        return
    chat_id = msg.chat_id
    stats.track(update.effective_user, "web")
    chat = update.effective_chat
    await _delete_quietly(msg)

    if not (PAGE_URL or MINIAPP_URL):
        await _notice(context.bot, chat_id, "Сторінка графіка не налаштована (змінна POWERCUT_PAGE_URL).")
        return
    label = "📊 Відкрити графік"
    if chat is not None and chat.type == "private" and PAGE_URL:
        button = InlineKeyboardButton(label, web_app=WebAppInfo(url=PAGE_URL))  # міні-застосунок у приваті
    else:
        # у групах web_app-кнопки Telegram не дозволяє; пряме посилання на міні-застосунок відкриє його як застосунок
        button = InlineKeyboardButton(label, url=MINIAPP_URL or PAGE_URL)
    sent = await context.bot.send_message(
        chat_id=chat_id, text="⚡ Графік відключень", reply_markup=InlineKeyboardMarkup([[button]])
    )
    _record(chat_id, sent.message_id)
    if PAGE_MSG_TTL > 0:  # у фоні, щоб не тримати вебхук відкритим
        task = asyncio.create_task(_delete_later(context.bot, chat_id, sent.message_id, PAGE_MSG_TTL))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)


# ──────────────────────────────────────────
# ГОЛОВНИЙ ЦИКЛ
# ──────────────────────────────────────────
async def _monitor(bot: Bot) -> None:
    global _state_ref
    state = _load_state()
    _state_ref = state
    _publish_api_from_state(state)
    fails = 0
    rl_hits = 0  # підряд 429 від t.me: пауза росте вдвічі
    fail_since: float | None = None
    alerted = False
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Cache-Control": "no-cache",
        "Accept-Language": "uk,en;q=0.8",
    }
    logger.info(f"Моніторинг запущено: {URL} | черги={QUEUES} | чат={CHAT_ID} | інтервал={POLL_INTERVAL}с")

    async with httpx.AsyncClient(headers=headers, timeout=15, follow_redirects=True) as client:
        while True:
            delay = POLL_INTERVAL * random.uniform(0.8, 1.2)
            _save_sent()  # підхоплює і відео з bot.py, які пишуть у свій реєстр напряму
            try:
                msgs = await _fetch_messages(client)
                texts = [t for t, _ in msgs]
                _cache["texts"], _cache["ts"] = texts, time.time()
                _publish_api(msgs)
                if fails:
                    logger.info(f"Канал знову доступний після {fails} помилок")
                fails, fail_since, rl_hits = 0, None, 0
                _status["last_ok"] = time.time()
                if alerted and ADMIN_USER_ID:
                    await _send(bot, ADMIN_USER_ID, "✅ Моніторинг каналу відновлено.")
                alerted = False
                kn = _now_kyiv()
                await _process(bot, texts, state, kn.date(), kn.hour * 60 + kn.minute)
                try:
                    await _check_unrecognized(bot, msgs, state, kn.date())
                except Exception as e:  # діагностика не має валити моніторинг
                    logger.error(f"Помилка перевірки нерозпізнаних постів: {e}")
            except asyncio.CancelledError:
                raise
            except _RateLimited as e:
                fails += 1
                fail_since = fail_since or time.time()
                rl_hits += 1
                delay = min(max(e.retry_after, 60) * 2 ** (rl_hits - 1), 900)
                logger.warning(f"t.me обмежив запити ({rl_hits} підряд), пауза {delay:.0f}с")
            except Exception as e:
                fails += 1
                fail_since = fail_since or time.time()
                _status["last_error"] = f"{type(e).__name__}: {e}"
                delay = min(POLL_INTERVAL * 2 ** min(fails, 6), 120)
                logger.warning(f"Помилка опитування ({fails}): {e}")

            if fail_since and not alerted and ADMIN_USER_ID and time.time() - fail_since >= ALERT_AFTER_SEC:
                alerted = await _send(
                    bot, ADMIN_USER_ID,
                    f"⚠️ Не вдається прочитати канал {CHANNEL} вже понад {ALERT_AFTER_SEC // 60} хв.\n"
                    f"Остання помилка: {_status['last_error']}",
                )
            await asyncio.sleep(delay)


async def _supervisor() -> None:
    """Перезапускає моніторинг після будь-якого збою."""
    backoff = 5
    while True:
        started = time.monotonic()
        try:
            async with Bot(BOT_TOKEN) as bot:
                await _monitor(bot)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _status["last_error"] = f"{type(e).__name__}: {e}"
            _status["restarts"] += 1
            logger.error(f"Моніторинг впав, перезапуск через {backoff}с: {e}", exc_info=True)
        if time.monotonic() - started > 60:
            backoff = 5
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 300)


def _thread_main() -> None:
    while True:  # на випадок, якщо впаде навіть сам asyncio.run
        try:
            asyncio.run(_supervisor())
        except Exception as e:
            logger.error(f"Потік powercut впав, перезапуск: {e}", exc_info=True)
            time.sleep(5)


_thread: threading.Thread | None = None


def start_in_background() -> None:
    """Запускає моніторинг в окремому потоці зі своїм event loop."""
    global _thread
    if _thread and _thread.is_alive():
        return
    if not BOT_TOKEN:
        logger.warning("BOT_TOKEN не встановлено — powercut не запущено")
        return
    _status["started"] = time.time()
    _thread = threading.Thread(target=_thread_main, name="powercut", daemon=True)
    _thread.start()


# ──────────────────────────────────────────
# ДАНІ ДЛЯ ВЕБ-СТОРІНКИ (/api/schedule)
# ──────────────────────────────────────────
_api: dict = {"data": None}
_state_ref: dict | None = None  # посилання на стан моніторингу (тут зберігаємо історію минулих інтервалів)


def _remember_past(today: date, now_min: int, current: dict) -> dict:
    """Якщо канал прибрав інтервал, який уже закінчився, — лишаємо його в історії (для кола на сторінці).
    Інтервали, прибрані до свого завершення (справжня зміна графіка), НЕ зберігаються."""
    st = _state_ref
    if st is None:
        return {}
    hist = st.setdefault("hist", {})
    key = today.isoformat()
    for k in [k for k in hist if k < key]:
        del hist[k]
    prev = st.get("schedules", {}).get(key) or {}
    new = current.get(today, {})
    h = hist.setdefault(key, {})
    changed = False
    for q, ivs in prev.items():
        for iv in ivs:
            if iv[1] <= now_min and iv not in new.get(q, []) and iv not in h.setdefault(q, []):
                h[q].append(list(iv))
                changed = True
    if changed:
        _save_state(st)
    return h


def _ms(ts: float | None) -> int | None:
    return int(ts * 1000) if ts else None


def _qkey(q: str) -> tuple:
    return tuple(int(x) for x in q.split("."))


def build_api(current: dict, times: dict, today: date, checked_at: float | None, hist: dict | None = None) -> dict:
    days: dict = {}
    for d, qs in sorted(current.items()):
        if d < today or d > today + timedelta(days=2):
            continue
        days[d.isoformat()] = {
            q: {
                "slots": [{"s": s, "e": e, "t": "off"} for s, e in iv],
                "updatedAt": _ms(times.get(d, {}).get(q)),
            }
            for q, iv in qs.items()
        }
    if hist:  # інтервали, що вже відбулись, але яких канал більше не публікує (він обрізає минулі години)
        day = days.setdefault(today.isoformat(), {})
        for q, ivs in hist.items():
            rec = day.setdefault(q, {"slots": [], "updatedAt": None})
            have = {(x["s"], x["e"]) for x in rec["slots"]}
            rec["slots"] += [{"s": a, "e": b, "t": "off"} for a, b in ivs if (a, b) not in have]
            rec["slots"].sort(key=lambda x: x["s"])
    found = {q for qs in days.values() for q in qs}
    return {
        "today": today.isoformat(),
        "queues": sorted(set(QUEUES) | found, key=_qkey),
        "displayQueues": list(QUEUES),
        "days": days,
        "checkedAt": _ms(checked_at),
        "pollSec": POLL_INTERVAL,
    }


def _publish_api(msgs: list[tuple[str, float | None]]) -> None:
    try:
        kn = _now_kyiv()
        today = kn.date()
        current, times = build_current_ts(msgs, today)
        hist = _remember_past(today, kn.hour * 60 + kn.minute, current)
        _api["data"] = build_api(current, times, today, time.time(), hist)
    except Exception as e:
        logger.warning(f"Не вдалося оновити дані для веб-сторінки: {e}")


def _publish_api_from_state(state: dict) -> None:
    """Одразу після старту (до першої вичитки каналу) віддаємо те, що збережено в стані."""
    try:
        today = _now_kyiv().date()
        current = {date.fromisoformat(k): v for k, v in state.get("schedules", {}).items()}
        _api["data"] = build_api(current, {}, today, None, state.get("hist", {}).get(today.isoformat()))
    except Exception as e:
        logger.warning(f"Не вдалося підготувати дані зі стану: {e}")


def api_data() -> dict:
    data = _api["data"]
    out = dict(data) if data else {
        "today": _now_kyiv().date().isoformat(), "queues": sorted(QUEUES, key=_qkey), "displayQueues": list(QUEUES), "days": {},
        "checkedAt": None, "pollSec": POLL_INTERVAL,
    }
    out["ready"] = bool(data)
    out["serverTime"] = int(time.time() * 1000)
    return out


def status() -> dict:
    return {
        "running": bool(_thread and _thread.is_alive()),
        "last_ok_sec_ago": round(time.time() - _status["last_ok"]) if _status["last_ok"] else None,
        "last_error": _status["last_error"],
        "restarts": _status["restarts"],
        "miniapp_url": MINIAPP_URL or None,  # якщо None — кнопка /web у групі веде на звичайний сайт
    }


if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
    asyncio.run(_supervisor())

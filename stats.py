"""Статистика використання бота (лише для адміна): хто і скільки разів що викликав."""
import json
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

ADMIN_USER_ID = int(os.environ.get("ADMIN_USER_ID") or "0")
STATS_PATH = os.path.join(os.path.dirname(os.environ.get("POWERCUT_STATE_PATH", "")) or ".", "stats.json")

_lock = threading.Lock()


def _load() -> dict:
    try:
        with open(STATS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_users: dict = _load()  # {user_id: {"name": str, "last": ts, "counts": {action: n}}}


def track(user, action: str) -> None:
    """Зарахувати використання action користувачем (telegram User)."""
    if not user:
        return
    try:
        with _lock:
            u = _users.setdefault(str(user.id), {"counts": {}})
            u["name"] = f"@{user.username}" if user.username else (user.full_name or str(user.id))
            u["last"] = int(time.time())
            u["counts"][action] = u["counts"].get(action, 0) + 1
            tmp = STATS_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_users, f, ensure_ascii=False)
            os.replace(tmp, STATS_PATH)
    except Exception as e:
        logger.warning(f"Не вдалося зберегти статистику: {e}")


async def cmd_stats(update, context) -> None:
    """/stats — лише адмін. Відповідь іде в особисті адміну."""
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or not ADMIN_USER_ID or user.id != ADMIN_USER_ID:
        return
    try:
        await msg.delete()
    except Exception:
        pass
    with _lock:
        users = json.loads(json.dumps(_users))
    if not users:
        await context.bot.send_message(ADMIN_USER_ID, "Статистика поки порожня.")
        return
    totals: dict = {}
    for u in users.values():
        for a, n in u["counts"].items():
            totals[a] = totals.get(a, 0) + n
    lines = ["📊 Статистика", "Всього: " + " · ".join(f"{a} {n}" for a, n in sorted(totals.items(), key=lambda x: -x[1])), ""]
    ranked = sorted(users.items(), key=lambda x: -sum(x[1]["counts"].values()))[:20]
    for i, (uid, u) in enumerate(ranked, 1):
        c = " · ".join(f"{a} {n}" for a, n in sorted(u["counts"].items(), key=lambda x: -x[1]))
        lines.append(f"{i}. {u.get('name', uid)} ({uid}): {c}")
    if len(users) > 20:
        lines.append(f"… і ще {len(users) - 20} користувачів")
    await context.bot.send_message(ADMIN_USER_ID, "\n".join(lines))

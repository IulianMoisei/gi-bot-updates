"""Persistent world-boss cooldowns: 60 minutes for a hit, 10 for a miss."""
import logging
import re
import secrets
import threading
import time

LOG = logging.getLogger(__name__)
# Same official WellDungeon community as the verified guild tax receipts.
GAME_VK_ID = -182985865
COOLDOWN_SECONDS = 60 * 60
MISS_COOLDOWN_SECONDS = 10 * 60
CHAT_START = 2000000000
# Serialize timer replacement and notification dispatch, without holding the
# shared database lock across any VK requests.
_DISPATCH_LOCK = threading.RLock()

_NUMBER = r"\d+(?:[., \u00a0\u202f]\d{3})*"
# Different game classes/clients use either "повреждений / здоровье" or
# "урона / HP босса". Match the full attack + damage + cumulative + HP
# structure in both forms, without depending on the name, skill or effect.
# A VK mention can itself contain a comma in the player's display name.
_PLAYER = r"(?P<name>\[id\d+\|[^\]\r\n]{1,140}\]|[^\r\n]{1,160}?)"
_DAMAGE_WORD = r"(?:урон(?:а)?|повреждени(?:е|я|й))"
_HEALTH_LABEL = r"(?:здоровье(?:\s+босса)?|(?:[HН][PР]|ХП)\s+босса)"
_HIT = re.compile(
    r"^🗡\ufe0f?\s*" + _PLAYER + r",\s*применив\s+.+?,?\s*"
    r"Вы\s+нанесли\s+(?P<damage>" + _NUMBER + r")\s+" + _DAMAGE_WORD + r"!\s*"
    # The cumulative damage caption changes independently of the attack.
    # Require a labelled numeric total, but do not hardcode the label:
    # "за бой", "в сумме" and other game wording are equivalent here.
    r"\(\s*[^\W\d_][^():\r\n]{0,59}:\s*" + _NUMBER + r"\s*\)\s*"
    r"💔\ufe0f?\s*Текущее\s+" + _HEALTH_LABEL + r":\s*(?P<hp>" + _NUMBER + r")\s*/\s*"
    r"(?P<maxhp>" + _NUMBER + r")\s*$",
    re.IGNORECASE | re.DOTALL,
)
# Require the full game miss message and the explicit ten-minute cooldown,
# not unrelated combat misses or text copied by a player.
_MISS = re.compile(
    r"^❌\ufe0f?\s*" + _PLAYER + r",\s*Вы\s+ударили\s+мимо!\s*"
    r"Попробуйте\s+ещ[её]\s+раз\s+чуть\s+позже\s*"
    r"\(через\s+10\s+минут\)\.?$",
    re.IGNORECASE,
)
_MENTION = re.compile(r"\[id(\d+)\|([^\]]+)\]", re.IGNORECASE)


def _integer(value):
    try:
        return int(value)
    except (ValueError, TypeError, OverflowError):
        return 0


def _number(value):
    return int(re.sub(r"[^0-9]", "", value))


def parse_hit(text):
    """Match the stable success-log structure, not any specific skill or damage."""
    match = _HIT.fullmatch(str(text or "").strip())
    if not match:
        return None
    try:
        damage = _number(match["damage"])
        hp = _number(match["hp"])
        maxhp = _number(match["maxhp"])
    except ValueError:
        return None
    if damage <= 0 or maxhp <= 0 or hp > maxhp:
        return None
    return _player_identity(match["name"])


def _player_identity(name):
    name = name.strip()
    mention = _MENTION.fullmatch(name)
    owner = int(mention[1]) if mention else None
    label = mention[2] if mention else name
    # Prevent any additional VK mentions or formatting in the display label.
    label = re.sub(r"[\[\]|\r\n]", "", label).strip()[:80] or "Игрок"
    return owner, label


def parse_attempt(text):
    """Return player identity and the cooldown for an authenticated attempt."""
    hit = parse_hit(text)
    if hit is not None:
        return (*hit, COOLDOWN_SECONDS)
    miss = _MISS.fullmatch(str(text or "").strip())
    if miss is not None:
        return (*_player_identity(miss["name"]), MISS_COOLDOWN_SECONDS)
    return None


def ensure_schema(db, lock):
    with lock:
        db.execute("""
            CREATE TABLE IF NOT EXISTS guild_world_boss_timers (
                vk_id INTEGER PRIMARY KEY,
                peer_id INTEGER NOT NULL,
                player_name TEXT NOT NULL,
                hit_at INTEGER NOT NULL,
                due_at INTEGER NOT NULL,
                random_id INTEGER NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0,
                retry_at INTEGER NOT NULL DEFAULT 0
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS guild_world_boss_due
            ON guild_world_boss_timers(sent, due_at, retry_at)
        """)
        # Older releases stored the guild chat as the delivery destination.
        # Migrate only unsent timers, preserving the original due time and
        # preventing already-delivered notifications from being replayed.
        old_targets = db.execute("""
            SELECT vk_id FROM guild_world_boss_timers
            WHERE sent=0 AND peer_id<>vk_id
        """).fetchall()
        db.executemany("""
            UPDATE guild_world_boss_timers
            SET peer_id=vk_id, random_id=?, retry_at=0
            WHERE vk_id=? AND sent=0 AND peer_id<>vk_id
        """, [(secrets.randbelow(2147483646) + 1, uid) for (uid,) in old_targets])
        db.commit()


def _tag(uid, name):
    return f"[id{uid}|{name}]"


def _remaining_text(seconds):
    seconds = max(0, int(seconds))
    minutes, seconds = divmod(seconds, 60)
    if seconds:
        return f"{minutes} мин. {seconds} сек." if minutes else f"{seconds} сек."
    return f"{minutes} мин."


def handle_forward(db, lock, message, reply, *, now=None):
    """Return True only for a recognized official forwarded attack log.

    Accept original immediate forwards only; no pasted text, replies, or
    nested player wrappers. A tagged original must belong to the forwarder.
    Timer identity is the VK player, shared between group chat and DM.
    The start confirmation goes to the origin, but the due reminder is always
    sent to the player's own DM by the guild community.
    """
    uid = _integer(message.get("from_id"))
    peer = _integer(message.get("peer_id"))
    if uid <= 0 or peer <= 0 or (peer < CHAT_START and peer != uid):
        return False
    forwards = message.get("fwd_messages")
    if not isinstance(forwards, list) or not forwards:
        return False
    now = int(time.time()) if now is None else int(now)
    matches = []
    bad_owner = False
    bad_time = False
    for node in forwards[:100]:
        if not isinstance(node, dict) or _integer(node.get("from_id")) != GAME_VK_ID:
            continue
        attempt = parse_attempt(node.get("text"))
        if attempt is None:
            continue
        owner, label, cooldown = attempt
        if owner is not None and owner != uid:
            bad_owner = True
            continue
        stamp = _integer(node.get("date"))
        if stamp <= 0 or stamp > now + 60:
            bad_time = True
            continue
        matches.append((stamp, label, cooldown))
    if not matches:
        if bad_owner:
            reply("❌ Перешли свой лог удара или промаха по мировому боссу.")
            return True
        if bad_time:
            reply("❌ Не удалось определить время удара. Перешли оригинальный лог из игры.")
            return True
        return False

    stamp, label, cooldown = max(matches, key=lambda attempt: (attempt[0], attempt[2]))
    due = stamp + cooldown
    with _DISPATCH_LOCK, lock:
        previous = db.execute(
            "SELECT hit_at, due_at, sent FROM guild_world_boss_timers WHERE vk_id=?", (uid,)
        ).fetchone()
        # A second forward to another peer, or a stale original, must never
        # restart / move the active timer or resend its completion alert.
        if previous is not None:
            previous_at, previous_due, previous_sent = map(int, previous)
            if stamp < previous_at:
                return True
            if stamp == previous_at:
                # A same-second result must not shorten a proven successful hit.
                # If both outcomes were forwarded separately, prefer the longer
                # cooldown, without a second overdue alert for a completed timer.
                if due <= previous_due or (previous_sent and due <= now):
                    return True
        db.execute("""
            INSERT INTO guild_world_boss_timers
              (vk_id, peer_id, player_name, hit_at, due_at, random_id, sent, retry_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, 0)
            ON CONFLICT(vk_id) DO UPDATE SET
              peer_id=excluded.peer_id, player_name=excluded.player_name,
              hit_at=excluded.hit_at, due_at=excluded.due_at,
              random_id=excluded.random_id, sent=0, retry_at=0
        """, (uid, uid, label, stamp, due, secrets.randbelow(2147483646) + 1))
        db.commit()

    remaining = max(0, min(cooldown, due - now))
    if remaining:
        outcome = "❌ Промах!\n" if cooldown == MISS_COOLDOWN_SECONDS else ""
        destination = "\n🔔 Напоминание — в ЛС сообщества." if peer >= CHAT_START else ""
        reply(outcome + "⏱ Таймер мирового босса запущен\n"
              f"👤 {_tag(uid, label)}\n"
              f"⚔️ До следующего удара: {_remaining_text(remaining)}" + destination)
    # Already expired: the worker emits the same completion alert immediately.
    return True


def send_due(vk, db, lock, *, now=None):
    """Send only personal DMs; retry failures with the same VK random_id."""
    now = int(time.time()) if now is None else int(now)
    with lock:
        due_ids = db.execute("""
            SELECT vk_id FROM guild_world_boss_timers
            WHERE sent=0 AND due_at<=? AND retry_at<=?
            ORDER BY due_at LIMIT 100
        """, (now, now)).fetchall()
    for (uid,) in due_ids:
        with _DISPATCH_LOCK:
            with lock:
                row = db.execute("""
                    SELECT player_name, hit_at, random_id
                    FROM guild_world_boss_timers
                    WHERE vk_id=? AND sent=0 AND due_at<=? AND retry_at<=?
                """, (uid, now, now)).fetchone()
            if row is None:
                continue
            name, stamp, random_id = row
            message = f"⚔️ Пора бить мирового босса!\n👤 {_tag(uid, name)}"
            # Persist the next retry time before attempting the send; on
            # process restart VK's same random_id also protects against replay.
            with lock:
                db.execute("""
                    UPDATE guild_world_boss_timers SET retry_at=?
                    WHERE vk_id=? AND hit_at=?
                """, (now + 30, uid, stamp))
                db.commit()
            try:
                # Use player ID directly even if a legacy database row was
                # not migrated. Never fall back to a public guild chat.
                result = vk.messages.send(
                    peer_id=uid, message=message, random_id=random_id,
                    disable_mentions=0,
                )
                if result is None or result is False:
                    raise RuntimeError("no VK send confirmation")
            except Exception:
                LOG.warning("World boss reminder failed uid=%s; retrying", uid, exc_info=True)
                continue
            with lock:
                db.execute("""
                    UPDATE guild_world_boss_timers SET sent=1
                    WHERE vk_id=? AND hit_at=?
                """, (uid, stamp))
                db.commit()


def monitor_loop(vk, db, lock):
    """One local DB polling worker; no calls to the game API."""
    while True:
        try:
            send_due(vk, db, lock)
        except Exception:
            LOG.exception("World boss reminder worker failed")
        time.sleep(2)

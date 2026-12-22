# -*- coding: utf-8 -*-
"""Track authenticated WellDungeon profile replies, history and stat deltas."""
import json
import re
import time

PROFILE = re.compile(r'([^\r\n,:]{1,100}),\s*Ваш профиль\s*:', re.I)
FIELDS = {
    'character_class': r'Класс\s*:\s*([^\r\n]+)',
    'game_guild': r'Гильдия\s*:\s*([^\r\n]+)',
    'karma': r'(?:Очень\s+)?(?:положительная|отрицательная|нейтральная)\s+карма',
    'level': r'Уровень\s*:\s*(\d+)',
    'achievements': r'Достижений\s*:\s*(\d+)',
}
STAT_PATTERNS = {
    'gold': r'🌕\s*([\d\s\u00a0]+)', 'shards': r'💎\s*([\d\s\u00a0]+)',
    'strength': r'👊\s*([\d\s\u00a0]+)',
    'agility': r'(?:🖐️?|🤚|✋)\s*([\d\s\u00a0]+)',
    'endurance': r'(?:❤️|❤)\s*([\d\s\u00a0]+)',
    'luck': r'🍀\s*([\d\s\u00a0]+)',
    'attack': r'(?:🗡️?|⚔️?)\s*([\d\s\u00a0]+)',
    'armor': r'🛡️?\s*([\d\s\u00a0]+)',
}
LABELS = {'level':'💀 Уровень','achievements':'🎉 Достижения', 'gold':'🌕 Золото',
          'shards':'💎 Осколки','strength':'👊 Сила','agility':'🖐 Ловкость',
          'endurance':'❤️ Выносливость','luck':'🍀 Удача',
          'attack':'🗡 Атака','armor':'🛡 Броня',
          'character_class':'👤 Класс','game_guild':'👥 Гильдия','karma':'😇 Карма'}
# Caps for the next level. Reference: 416 -> 417 = 2586 / 1293.
# Each next level: +6 combined strength+agility, +3 endurance.
CAP_REFERENCE_LEVEL = 416
CAP_REFERENCE_SHARED = 2586
CAP_REFERENCE_ENDURANCE = 1293

def caps_for_next_level(level):
    level = int(level)
    if level < 1:
        raise ValueError('level must be positive')
    delta = level - CAP_REFERENCE_LEVEL
    shared = CAP_REFERENCE_SHARED + 6 * delta
    endurance = CAP_REFERENCE_ENDURANCE + 3 * delta
    if shared < 0 or endurance < 0:
        raise ValueError('no valid cap for this level')
    return shared, endurance

def is_profile_request(text):
    '''Recognize message buttons, textual @mentions and [club...|...] mentions.'''
    cleaned = re.sub(r'^\s*(?:(?:@[-\w.]+|\[club\d+\|[^\]]+\])\s*)+', '', text or '', flags=re.I)
    cleaned = re.sub(r'^\s*/', '', cleaned).strip()
    return bool(re.fullmatch(r'мой\s+профиль[.!?]?', cleaned, flags=re.I))


def norm(value):
    return ' '.join(str(value).casefold().replace('ё','е').split())

def _integer(s):
    return int(re.sub(r'[^0-9]', '', s))

def parse_profile(message):
    """Return snapshot only if recognizable as a complete profile."""
    m=PROFILE.search(message or '')
    if not m:
        return None
    result={'game_nickname': re.sub(r'^[^\w]+','',m.group(1)).strip()}
    for key, pattern in FIELDS.items():
        found=re.search(pattern,message,re.I)
        if found:
            if key=='karma': result[key]=found.group(0).strip()
            else: result[key]=found.group(1).strip()
    for key, pattern in STAT_PATTERNS.items():
        found=re.search(pattern,message)
        if found: result[key]=_integer(found.group(1))
    for key in ('level','achievements'):
        if key in result: result[key]=int(result[key])
    if 'game_guild' in result:
        raw_guild=result['game_guild'].rstrip()
        # Game app displays guild rank as a trailing emblem: 🌟 GM, ⭐ officer.
        rank=re.search(r'(🌟|⭐)\s*$',raw_guild)
        result['guild_rank']='gm' if rank and rank.group(1)=='🌟' else ('officer' if rank else 'member')
        result['game_guild']=re.sub(r'[🌟⭐✨👑\s]+$', '',raw_guild).strip()
    if not result.get('game_nickname') or not result.get('game_guild') or 'level' not in result:
        return None
    if not all(k in result for k in ('strength','agility','endurance')):
        return None
    return result

def ensure_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS guild_player_profiles(
        guild_id INTEGER NOT NULL, vk_id INTEGER NOT NULL,
        game_guild TEXT NOT NULL, game_level INTEGER,
        game_nickname TEXT, observed_at INTEGER NOT NULL,
        PRIMARY KEY(guild_id,vk_id))''')
    cols={row[1] for row in db.execute('PRAGMA table_info(guild_player_profiles)')}
    for col, sqltype in [('game_nickname','TEXT'),('snapshot_json','TEXT')]:
        if col not in cols: db.execute('ALTER TABLE guild_player_profiles ADD COLUMN '+col+' '+sqltype)
    db.execute('''CREATE TABLE IF NOT EXISTS guild_profile_requests(
        guild_id INTEGER NOT NULL, vk_id INTEGER NOT NULL,
        requested_at INTEGER NOT NULL, PRIMARY KEY(guild_id,vk_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS guild_profile_history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        vk_id INTEGER NOT NULL, observed_at INTEGER NOT NULL, snapshot_json TEXT NOT NULL)''')

def record_request(db,lock,gid,uid):
    with lock:
        ensure_schema(db)
        db.execute('''INSERT INTO guild_profile_requests(guild_id,vk_id,requested_at)
            VALUES(?,?,?) ON CONFLICT(guild_id,vk_id)
            DO UPDATE SET requested_at=excluded.requested_at''',(int(gid),int(uid),int(time.time())))
        db.commit()

def _fmt(value):
    return f'{value:,}'.replace(',',' ') if isinstance(value,int) else str(value)

def difference_message(old,new,uid=None,observed_at=None):
    if old is None:
        return None
    date=time.strftime('%Y-%m-%d %H:%M:%S',time.localtime(observed_at)) if observed_at is not None else 'прошлого профиля'
    header=f'Изменения с {date}'
    if uid is not None:header=f'[id{int(uid)}|{header}]'
    lines=[]
    for group in ((('level','💀'),('armor','🛡')),
                  (('strength','👊'),('agility','🖐'),('endurance','❤'),('luck','🍀')),
                  (('gold','🌕'),('shards','💎'))):
        values=[]
        for key,emoji in group:
            before,after=old.get(key),new.get(key)
            if isinstance(before,int) and isinstance(after,int) and before!=after:
                values.append(f'{after-before:+d}{emoji}')
        if values:lines.append(' '.join(values))
    return header+'\n'+'\n'.join(lines or ['Без изменений'])

def cap_totals(snapshot):
    """Strength and agility share a cap; endurance has a separate cap."""
    return (int(snapshot['strength']) + int(snapshot['agility']), int(snapshot['endurance']))

def cap_changes(old,new):
    if not old or not all(k in old for k in ('strength','agility','endurance')):
        return None
    a,b=cap_totals(old)
    c,d=cap_totals(new)
    return c-a,d-b

def hunter_cost_for_increase(current, count):
    """Buying stat value N costs 10*N hunter reputation; buy current+1..current+count."""
    current, count = int(current), max(0, int(count))
    return 10 * (count * current + count * (count + 1) // 2)


def hunter_cheapest_shared(strength, agility, count):
    """Distribute purchases towards the lower stat first, minimizing total cost."""
    strength, agility, count = int(strength), int(agility), max(0, int(count))
    if strength > agility:
        strength, agility = agility, strength
    catchup = min(count, agility - strength)
    cost = hunter_cost_for_increase(strength, catchup)
    strength += catchup
    count -= catchup
    # Remaining points can be split as evenly as possible across equal stats.
    a, b = divmod(count, 2)
    cost += hunter_cost_for_increase(strength, a + b)
    cost += hunter_cost_for_increase(agility, a)
    return cost


def progress_message(snapshot):
    """Show stat shortfalls and hunter-reputation costs for any supported level."""
    if isinstance(snapshot, str):
        snapshot = parse_profile(snapshot)
    if not snapshot:
        return None
    level = int(snapshot['level'])
    shared_now, endurance_now = cap_totals(snapshot)
    try:
        shared_cap, endurance_cap = caps_for_next_level(level)
    except ValueError:
        return None
    missing_shared = max(0, shared_cap - shared_now)
    missing_endurance = max(0, endurance_cap - endurance_now)
    strength = int(snapshot['strength'])
    agility = int(snapshot['agility'])
    endurance = int(snapshot['endurance'])
    cost_optimal = hunter_cheapest_shared(strength, agility, missing_shared)
    cost_strength = hunter_cost_for_increase(strength, missing_shared)
    cost_agility = hunter_cost_for_increase(agility, missing_shared)
    cost_endurance = hunter_cost_for_increase(endurance, missing_endurance)
    return (f'{VK_NAME_PLACEHOLDER}, до следующего уровня нужно набрать:\n'
            f'👊+🖐: {missing_shared}\n'
            f'🏹{cost_optimal} - 👊+🖐 равномерно,\n'
            f'🏹{cost_strength} - только 👊сила,\n'
            f'🏹{cost_agility} - только 🖐ловкость\n'
            f'❤: {missing_endurance}\n'
            f'🏹{cost_endurance} репутации')

VK_NAME_PLACEHOLDER = '{VK_NAME}'

def observe(db,lock,gid,game_message,reply_vk_id=None):
    snapshot=parse_profile(game_message)
    if snapshot is None:return None
    now=int(time.time())
    with lock:
        ensure_schema(db)
        # One unambiguous requester in the same guild chat, not a forward or player copy.
        pending=db.execute('''SELECT vk_id FROM guild_profile_requests
            WHERE guild_id=? AND requested_at BETWEEN ? AND ?''',
            (int(gid),now-120,now)).fetchall()
        if not pending:return None
        # When WD actually replies to a requester, use that explicit identity;
        # otherwise never guess among several simultaneous requesters.
        if reply_vk_id is not None and int(reply_vk_id)>0:
            matched=[int(row[0]) for row in pending if int(row[0])==int(reply_vk_id)]
            if not matched:return None
            uid=matched[0]
        else:
            if len(pending)!=1:return None
            uid=int(pending[0][0])
        oldrow=db.execute('SELECT snapshot_json,observed_at FROM guild_player_profiles WHERE guild_id=? AND vk_id=?',(gid,uid)).fetchone()
        old=None
        if oldrow and oldrow[0]:
            try:old=json.loads(oldrow[0])
            except (ValueError,TypeError):pass
        encoded=json.dumps(snapshot,ensure_ascii=False)
        db.execute('''INSERT INTO guild_player_profiles
            (guild_id,vk_id,game_guild,game_level,game_nickname,observed_at,snapshot_json)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(guild_id,vk_id) DO UPDATE SET
            game_guild=excluded.game_guild,game_level=excluded.game_level,
            game_nickname=excluded.game_nickname,observed_at=excluded.observed_at,
            snapshot_json=excluded.snapshot_json''',
            (gid,uid,snapshot['game_guild'],snapshot['level'],snapshot['game_nickname'],now,encoded))
        db.execute('INSERT INTO guild_profile_history(guild_id,vk_id,observed_at,snapshot_json) VALUES(?,?,?,?)',
                   (gid,uid,now,encoded))
        db.execute('DELETE FROM guild_profile_requests WHERE guild_id=? AND vk_id=?',(gid,uid))
        db.commit()
    return {'uid':uid,'snapshot':snapshot,'changes':difference_message(old,snapshot,uid,oldrow[1] if oldrow else None),
            'progress':progress_message(snapshot)}

def is_outside(db,lock,gid,uid,own_guild):
    # Use the latest verified game observation for route selection.

    # Inspection/board observations are roster-only, so previously this function
    # ignored a later inspection and incorrectly selected GuildWarehouseDelivery.
    # An unlinked game nickname is never assigned to a VK user speculatively.
    # Unknown/ambiguous identity defaults to the safer external delivery route.
    with lock:
        ensure_schema(db)
        profile=db.execute('''SELECT game_guild,game_nickname,observed_at
            FROM guild_player_profiles WHERE guild_id=? AND vk_id=?''',(gid,uid)).fetchone()
        candidates=[]
        if profile and profile[0]:
            candidates.append((int(profile[2] or 0), 0, str(profile[0])))
        has_roster=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='observed_guild_players'").fetchone()
        if has_roster:
            # VK ID is authoritative. If the roster has not linked the VK ID,
            # an exact game nickname may be used only for a known profile user.
            verified=db.execute('''SELECT game_guild,updated_at FROM observed_guild_players
                WHERE chat_guild_id=? AND vk_id=? AND game_guild IS NOT NULL''',(gid,uid)).fetchall()
            if verified:
                for r in verified:
                    candidates.append((int(r[1] or 0),1,str(r[0])))
            elif profile and profile[1]:
                rows=db.execute('''SELECT nickname,game_guild,updated_at
                    FROM observed_guild_players WHERE chat_guild_id=? AND game_guild IS NOT NULL''',(gid,)).fetchall()
                matches=[r for r in rows if norm(r[0])==norm(profile[1])]
                # More than one match is ambiguous; never assert membership.
                if len(matches)==1:
                    r=matches[0]
                    candidates.append((int(r[2] or 0),1,str(r[1])))
        if not candidates:
            return True
        # More recently observed game guild wins; roster wins ties so a fresh
        # inspection can override a profile captured in the same second.
        latest=max(candidates,key=lambda x:(x[0],x[1]))
        return norm(latest[2].rstrip(' 🌟⭐✨👑')) != norm(own_guild)

def unique_nickname(db,lock,gid,nickname):
    with lock:
        ensure_schema(db)
        rows=db.execute('SELECT vk_id,game_nickname FROM guild_player_profiles WHERE guild_id=? AND game_nickname IS NOT NULL',(gid,)).fetchall()
    matches=[int(r[0]) for r in rows if norm(r[1])==norm(nickname)]
    return matches[0] if len(matches)==1 else None

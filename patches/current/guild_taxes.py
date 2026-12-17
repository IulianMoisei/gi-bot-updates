"""Guild tax ledger: separate from bank currency and warehouse inventory."""
import datetime as dt
import hashlib
import json
import re
from zoneinfo import ZoneInfo

DEFAULT_BANDS = [[30, 5], [100, 10], [200, 15], [250, 20], [300, 25]]
GAME_VK_ID = -182985865
_READY = set()


def ensure_schema(db, lock):
    with lock:
        if id(db) in _READY:
            return
        db.executescript("""
        CREATE TABLE IF NOT EXISTS guild_tax_rules (
          guild_id INTEGER PRIMARY KEY,
          bands TEXT NOT NULL, interpolate INTEGER NOT NULL DEFAULT 1,
          gold_rate INTEGER NOT NULL DEFAULT 100,
          gold_cap INTEGER NOT NULL DEFAULT 50000,
          bag_rep INTEGER NOT NULL DEFAULT 10);
        CREATE TABLE IF NOT EXISTS guild_tax_receipts (
          guild_id INTEGER NOT NULL, source_key TEXT NOT NULL,
          player_id INTEGER NOT NULL, week TEXT NOT NULL,
          kind TEXT NOT NULL, amount INTEGER NOT NULL,
          operator_id INTEGER NOT NULL, created_at TEXT NOT NULL,
          PRIMARY KEY(guild_id,source_key));
        CREATE TABLE IF NOT EXISTS guild_tax_rep_snapshots (
          guild_id INTEGER NOT NULL, player_id INTEGER NOT NULL,
          last_total INTEGER NOT NULL, PRIMARY KEY(guild_id,player_id));
        """)
        db.commit()
        _READY.add(id(db))


def rules(db, gid):
    row = db.execute("SELECT bands,interpolate,gold_rate,gold_cap,bag_rep FROM guild_tax_rules WHERE guild_id=?", (gid,)).fetchone()
    if not row:
        return dict(bands=DEFAULT_BANDS, interpolate=True, gold_rate=100, gold_cap=50000, bag_rep=10)
    return dict(bands=json.loads(row[0]), interpolate=bool(row[1]),
                gold_rate=int(row[2]), gold_cap=int(row[3]), bag_rep=int(row[4]))


def save_rules(db, lock, gid, **updates):
    with lock:
        cfg = rules(db, gid)
        cfg.update(updates)
        db.execute("""INSERT INTO guild_tax_rules VALUES(?,?,?,?,?,?)
          ON CONFLICT(guild_id) DO UPDATE SET bands=excluded.bands,
            interpolate=excluded.interpolate,gold_rate=excluded.gold_rate,
            gold_cap=excluded.gold_cap,bag_rep=excluded.bag_rep""",
            (gid, json.dumps(cfg['bands']), int(cfg['interpolate']),
             cfg['gold_rate'], cfg['gold_cap'], cfg['bag_rep']))
        db.commit()


def elite_due(level, cfg):
    if not level:
        return 0
    points = sorted((int(level),int(rep)) for level,rep in cfg['bands'])
    if level < points[0][0]:
        return 0
    prior_level, prior_rep = points[0]
    for next_level, next_rep in points[1:]:
        if level < next_level:
            if not cfg['interpolate']:
                return prior_rep
            return prior_rep + (next_rep-prior_rep)*(level-prior_level)//(next_level-prior_level)
        prior_level, prior_rep = next_level, next_rep
    return prior_rep


def current_week():
    try:
        now = dt.datetime.now(ZoneInfo('Europe/Warsaw')).date()
    except Exception:
        now = dt.datetime.now(dt.timezone.utc).date()
    return (now - dt.timedelta(days=now.weekday())).isoformat()


def player_level(db, gid, uid):
    try:
        row=db.execute("""SELECT game_level FROM observed_guild_players
          WHERE chat_guild_id=? AND vk_id=? AND game_level IS NOT NULL
          ORDER BY updated_at DESC LIMIT 1""",(gid,uid)).fetchone()
        return int(row[0]) if row else None
    except Exception:
        return None


def account_text(db, lock, gid, uid):
    ensure_schema(db,lock)
    with lock:
        cfg=rules(db,gid)
        level=player_level(db,gid,uid)
        totals=dict(db.execute("""SELECT kind,SUM(amount) FROM guild_tax_receipts
          WHERE guild_id=? AND player_id=? AND week=? GROUP BY kind""",
          (gid,uid,current_week())).fetchall())
    gold=int(totals.get('gold',0))
    elite=int(totals.get('rep',0))
    goal_gold=min(level*cfg['gold_rate'],cfg['gold_cap']) if level else None
    goal_elite=elite_due(level,cfg) if level else None
    start=dt.date.fromisoformat(current_week())
    end=start+dt.timedelta(days=6)
    period=start.strftime('%Y.%m.%d')+'-'+end.strftime('%d' if (start.year,start.month)==(end.year,end.month) else '%m.%d' if start.year==end.year else '%Y.%m.%d')
    remaining=max(0,goal_elite-elite) if goal_elite is not None else None
    bag=max(1,int(cfg['bag_rep']))
    bags=(remaining+bag-1)//bag if remaining is not None else '?'
    return (f'💰 Налоговый счёт за неделю с {period}\n'
        f'💀 Уровень: {level or "неизвестен"}\n'
        f'🏅 Элитки: {elite}/{goal_elite if goal_elite is not None else "?"}\n'
        f'🪙 Золото: {gold}/{goal_gold if goal_gold is not None else "?"}\n\n'
        f'📌Осталось сдать:\n'
        f'🏅 Элитки: {remaining if remaining is not None else "?"}/{bags} 📦мэт\n'
        f'🪙 Золото:{max(0,goal_gold-gold) if goal_gold is not None else "?"}🌕')


def receipt_text(db, lock, gid, uid, kind, amount):
    week=current_week()
    start_date=dt.date.fromisoformat(week)
    end_date=start_date+dt.timedelta(days=6)
    period=start_date.strftime('%Y.%m.%d')+'-'+end_date.strftime('%d' if (start_date.year,start_date.month)==(end_date.year,end_date.month) else '%m.%d' if start_date.year==end_date.year else '%Y.%m.%d')
    with lock:
        level=player_level(db,gid,uid)
        totals=dict(db.execute("SELECT kind,SUM(amount) FROM guild_tax_receipts WHERE guild_id=? AND player_id=? AND week=? GROUP BY kind",(gid,uid,week)).fetchall())
        name='Игрок'
        try:
            row=db.execute("SELECT nickname FROM observed_guild_players WHERE chat_guild_id=? AND vk_id=? AND nickname IS NOT NULL ORDER BY updated_at DESC LIMIT 1",(gid,uid)).fetchone()
            if row and row[0]:
                name=re.sub(r'[\[\]|\r\n]','',str(row[0])).strip() or name
        except Exception:
            pass
    return (f'💰 Налоговый счёт за неделю с {period}\n'
            f'🏧[id{uid}|{name}], налоговый счет пополнен на {amount}{"🌕" if kind=="gold" else "🏅"}\n'
            f'💀 Уровень: {level or "неизвестен"}\n'
            f'Баланс: {int(totals.get("gold",0))}🌕 ⠀{int(totals.get("rep",0))}🏅')


def settings_text(db,lock,gid):
    ensure_schema(db,lock)
    with lock:
        cfg=rules(db,gid)
    bands=' '.join(f'{rep}/{level}' for level,rep in cfg['bands'])
    return (f'⚙️ Настройки налогов\n'
        f'🏅 Уровни: {bands}\n'
        f'📈 Между порогами: {"плавный рост" if cfg["interpolate"] else "только пороги"}\n'
        f'🪙 За уровень: {cfg["gold_rate"]}; максимум: {cfg["gold_cap"]}\n'
        f'📦 1 мешок: {cfg["bag_rep"]} репутации\n\n'
        'ГМ/Кодер в ЛС:\n'
        '/налог уровни репа 5/30 10/100 15/200 20/250 25/300\n'
        '/налог шаг 0 (без промежуточного роста), /налог шаг 1 (плавно)\n'
        '/налог золото 100\n/налог лимит золото 50000\n'
        'Для подтверждения: перешли один оригинальный игровой лог '
        'WellDungeon с подписью /налог VK_ID. Игрок: /налог с игровым логом.')


WAREHOUSE_VK_ID = -183040898

def trusted_sender(message):
    return GAME_VK_ID

def allowed_source(node):
    sender=int(node.get('from_id') or 0)
    parsed=parse_log(str(node.get('text') or ''))
    if sender==WAREHOUSE_VK_ID:return bool(parsed and parsed[0] in ('bag','gold'))
    return sender==GAME_VK_ID and bool(parsed and parsed[0] in ('exchange','counter'))


def originals(message):
    result=[]
    nodes=list(message.get('fwd_messages') or [])
    if message.get('reply_message'):
        nodes.append(message['reply_message'])
    for node in nodes[:20]:
        if not isinstance(node,dict):
            continue
        if not allowed_source(node):
            continue
        text=str(node.get('text') or '')
        stamp=int(node.get('date') or 0)
        mid=int(node.get('id') or node.get('conversation_message_id') or 0)
        if text and (stamp or mid):
            result.append((text,stamp,mid))
    return result


def parse_log(text):
    lower=text.casefold()
    if re.search(r'вы\s+(?:взяли|получили)\s+со\s+склада',lower):
        return None
    if re.search(r'меш(?:ок|ка|ков)\s+элитных\s+трофеев',lower):
        if not re.search(r'вы\s+положили\s+на\s+склад',lower):
            return None
        match=(re.search(r'(\d+)\s*[*×xх]?\s*меш(?:ок|ка|ков)\s+элитных\s+трофеев',lower)
               or re.search(r'меш(?:ок|ка|ков)\s+элитных\s+трофеев\s*[:—-]?\s*(\d+)',lower))
        if match and 1<=int(match[1])<=999:
            return 'bag',int(match[1])
    match=re.search(r'положил[аи]?\s+([\d\s]+)\s+золота\s+в\s+казну',lower)
    if match:
        amount=int(match[1].replace(' ',''))
        if 1<=amount<=10000000:
            return 'gold',amount
    match=re.search(r'вы\s+успешно\s+обменяли\s+элитные\s+трофеи\s*\((\d+)\)\s+на\s+репутацию\s+гильдии',lower)
    if match and 1<=int(match[1])<=100000:return 'exchange',int(match[1])
    match=re.search(r'элитных\s+трофеев\s+сдано\s+в\s+гильдию\s*:\s*(\d+)',lower)
    if match:
        return 'counter',int(match[1])
    return None


def player_from_log(db,gid,message,command):
    matched=re.fullmatch(r'/?налог\s+(\d{5,12})',command,re.I)
    if matched:
        return int(matched[1])
    reply=message.get('reply_message') or {}
    if int(reply.get('from_id') or 0)>0:
        return int(reply['from_id'])
    for body,stamp,mid in originals(message):
        for node in list(message.get('fwd_messages') or []) + [reply]:
            if not isinstance(node,dict) or node.get('text') != body:
                continue
            peer=int(node.get('peer_id') or message.get('peer_id') or 0)
            cmid=int(node.get('conversation_message_id') or node.get('id') or 0)
            if peer>=2000000000 and cmid:
                try:
                    row=db.execute("SELECT actor_vk_id FROM guild_currency_ops WHERE guild_id=? AND source_key=? AND kind='treasury' AND status='completed'",(gid,f'vk:{peer}:{cmid}')).fetchone()
                    if row and row[0]: return int(row[0])
                except Exception:
                    pass
                try:
                    row=db.execute("SELECT owner_vk_id FROM guild_wd_warehouse_events WHERE guild_id=? AND source_key=? AND kind='deposit' AND status IN ('credited','staff_no_balance_change')",(gid,f'vk:{peer}:{cmid}')).fetchone()
                    if row and row[0]: return int(row[0])
                except Exception:
                    pass
        match=re.search(r'^\s*([^\n,]{2,100}),\s*Вы\b',body,re.I)
        if match:
            head=match[1]
            mention=re.search(r'\[id(\d+)\|[^]]+\]',head,re.I)
            if mention: return int(mention[1])
            def norm(value):
                return re.sub(r'[^\w\s-]','',str(value)).strip().casefold().replace('ё','е')
            nick=norm(head)
            candidates=set()
            for sql in ("SELECT vk_id,nickname FROM observed_guild_players WHERE chat_guild_id=? AND vk_id>0", "SELECT vk_id,game_nickname FROM guild_player_profiles WHERE guild_id=? AND vk_id>0"):
                try:
                    candidates.update(int(row[0]) for row in db.execute(sql,(gid,)) if nick and norm(row[1])==nick)
                except Exception:
                    pass
            if len(candidates)==1: return candidates.pop()
    return None


def accept_log(db,lock,gid,actor,message,command,admin=False):
    ensure_schema(db,lock)
    with lock:
        nodes=list(message.get('fwd_messages') or [])+[message.get('reply_message') or {}]
        if any(int(n.get('from_id') or 0)==WAREHOUSE_VK_ID and re.search(r'вы\s+(?:взяли|получили)\s+со\s+склада',str(n.get('text') or ''),re.I) for n in nodes):
            return '❌ Взятие со склада не считается сдачей налога.'
        entries=originals(message)
        if len(entries)!=1:
            nodes=list(message.get('fwd_messages') or [])+[message.get('reply_message') or {}]
            authors=sorted({int(n.get('from_id') or 0) for n in nodes if isinstance(n,dict) and n.get('from_id')})
            return f'❌ Лог не прошёл проверку. Допустимые ID: {GAME_VK_ID}, {WAREHOUSE_VK_ID}; полученные ID: {authors}; подходящих логов: {len(entries)}.'
        body,stamp,mid=entries[0]
        if parse_log(body) and parse_log(body)[0]=='exchange':
            # Anonymous private exchange receipts cannot establish ownership in a forward.
            # Require the original game reply to identify its recipient.
            nodes=list(message.get('fwd_messages') or [])+[message.get('reply_message') or {}]
            owners={int((n.get('reply_message') or {}).get('from_id') or 0) for n in nodes if n.get('text')==body and int(n.get('from_id') or 0)==trusted_sender(message)}
            owners={x for x in owners if x>0}
            if len(owners)>1:return '❌ Неоднозначный владелец лога.'
            target=owners.pop() if owners else actor
        else:
            target=player_from_log(db,gid,message,command)
        if not target:
            return '❌ Не найден игрок. Перешли лог с подписью /налог VK_ID.'
        if not admin and target!=actor:
            return '⛔ Можно сдавать налог только по своему логу.'
        if not db.execute('SELECT 1 FROM members WHERE guild_id=? AND vk_id=?',(gid,target)).fetchone():
            return '❌ Игрок не зарегистрирован в этой ГИ.'
        body,stamp,mid=entries[0]
        parsed=parse_log(body)
        if not parsed:
            return '❌ Не подтверждена сдача элитных трофеев или золота; ничего не начислено.'
        kind,number=parsed
        is_bag=kind=='bag'
        key=hashlib.sha256(f'{trusted_sender(message)}|{stamp}|{mid}|{body}'.encode()).hexdigest()
        legacy_key=hashlib.sha256(f'{-183040898}|{stamp}|{mid}|{body}'.encode()).hexdigest()
        if db.execute('SELECT 1 FROM guild_tax_receipts WHERE guild_id=? AND source_key IN (?,?)',(gid,key,legacy_key)).fetchone():
            return '♻️ Этот лог уже учтён. Повторного начисления нет.'
        if kind=='counter':
            row=db.execute('SELECT last_total FROM guild_tax_rep_snapshots WHERE guild_id=? AND player_id=?',(gid,target)).fetchone()
            if row is None:
                db.execute('INSERT INTO guild_tax_rep_snapshots VALUES(?,?,?)',(gid,target,number))
                db.commit()
                return 'ℹ️ Первая запись элитных трофеев сохранена как исходная. Начисления нет.'
            if number<=row[0]:
                return '⚠️ Счётчик элитных трофеев не вырос, начисление не сделано.'
            amount=number-row[0]
            db.execute('UPDATE guild_tax_rep_snapshots SET last_total=? WHERE guild_id=? AND player_id=?',(number,gid,target))
            kind='rep'
        elif kind=='exchange':
            amount=number
            kind='rep'
        elif kind=='bag':
            amount=number*rules(db,gid)['bag_rep']
            kind='rep'
        else:
            amount=number
        # Reclassify the exact previously credited wallet transaction.
        if kind=='gold' or is_bag:
            node=(list(message.get('fwd_messages') or [])+[message.get('reply_message') or {}])
            keys=set()
            for n in node:
                if n.get('text')!=body or not allowed_source(n):
                    continue
                peer=int(n.get('peer_id') or message.get('peer_id') or 0)
                cmid=int(n.get('conversation_message_id') or n.get('id') or 0)
                if peer>=2000000000 and cmid:
                    keys.add(f'vk:{peer}:{cmid}')
            try:
                db.execute('BEGIN IMMEDIATE')
                table='guild_wd_warehouse_events' if is_bag else 'guild_currency_ops'
                columns='owner_vk_id,slot,amount,status,quantity' if is_bag else 'actor_vk_id,currency_slot,amount,status,game_amount,game_currency'
                expected_status='credited' if is_bag else 'completed'
                expected_kind='deposit' if is_bag else 'treasury'
                expected_number=number if is_bag else amount
                # A forwarded VK message may carry global id instead of chat cmid.
                # Prefer exact source; otherwise require a unique same-player,
                # same-amount journal entry close to the original event timestamp.
                matches=[]
                for candidate in keys:
                    row=db.execute(f"SELECT {columns} FROM {table} WHERE guild_id=? AND source_key=? AND kind=?",(gid,candidate,expected_kind)).fetchone()
                    if row and int(row[0] or 0)==target and int(row[4] or 0)==expected_number and (is_bag or row[5]=='золото'):
                        matches.append((candidate,row))
                if not matches and stamp and is_bag:
                    import guild_market_controls
                    item=guild_market_controls.quote('Мешок элитных трофеев',gid)
                    if item:
                        rows=db.execute("SELECT source_key,owner_vk_id,slot,amount,status,quantity FROM guild_wd_warehouse_events WHERE guild_id=? AND kind='deposit' AND owner_vk_id=? AND item_id=? AND quantity=? AND ABS(CAST(strftime('%s',created_at) AS INTEGER)-?)<=10",(gid,target,int(item['item_id']),number,stamp)).fetchall()
                        matches=[(r[0],tuple(r)[1:]) for r in rows]
                if not matches and stamp and not is_bag:
                    rows=db.execute("SELECT source_key,actor_vk_id,currency_slot,amount,status,game_amount,game_currency FROM guild_currency_ops WHERE guild_id=? AND kind='treasury' AND actor_vk_id=? AND game_amount=? AND game_currency='золото' AND ABS(COALESCE(CAST(strftime('%s',created_at) AS INTEGER),CAST(created_at AS INTEGER))-?)<=10",(gid,target,amount,stamp)).fetchall()
                    matches=[(r[0],tuple(r)[1:]) for r in rows]
                if is_bag and matches:
                    import guild_market_controls
                    item=guild_market_controls.quote('Мешок элитных трофеев',gid)
                    matches=[(k,r) for k,r in matches if item and db.execute('SELECT 1 FROM guild_wd_warehouse_events WHERE guild_id=? AND source_key=? AND item_id=?',(gid,k,int(item['item_id']))).fetchone()]
                if len(matches)!=1:
                    db.rollback()
                    return '❌ Не удалось однозначно найти исходную операцию. Баланс не изменён.'
                src,op=matches[0]
                staff_free=is_bag and op[3]=='staff_no_balance_change' and op[2] is not None and float(op[2])==0
                valid=op[3]==expected_status or staff_free
                if not valid:
                    db.rollback()
                    return '❌ Не найдена соответствующая банковская операция или она уже переведена в налог.'
                reward=float(op[2])
                if not staff_free:
                    fields={0:'balance_shards',1:'balance1',2:'balance2',3:'balance3'}
                    field=fields[int(op[1])]
                    if reward<=0:
                        db.rollback()
                        return '❌ Некорректная сумма банковской операции.'
                    db.execute(f'UPDATE members SET {field}=ROUND({field}-?,2) WHERE guild_id=? AND vk_id=?',(reward,gid,target))
                table='guild_wd_warehouse_events' if is_bag else 'guild_currency_ops'
                db.execute(f"UPDATE {table} SET status='tax_reclassified' WHERE guild_id=? AND source_key=?",(gid,src))
                db.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',(gid,actor,'tax_wallet_reclassification',f'{src}; player={target}; slot={op[1]}; debit={reward}; gold={amount}'))
                db.execute('INSERT INTO guild_tax_receipts VALUES(?,?,?,?,?,?,?,?)',(gid,key,target,current_week(),kind,amount,actor,dt.datetime.now(dt.timezone.utc).isoformat()))
                col='tax_trophies' if is_bag else 'tax_gold'
                db.execute(f'UPDATE members SET {col}={col}+? WHERE guild_id=? AND vk_id=?',(amount,gid,target))
                db.commit()
            except Exception:
                db.rollback()
                return '❌ Не удалось перевести баланс в налог. Изменения отменены.'
            return receipt_text(db,lock,gid,target,kind,amount)
        db.execute('INSERT INTO guild_tax_receipts VALUES(?,?,?,?,?,?,?,?)',
                   (gid,key,target,current_week(),kind,amount,actor,
                    dt.datetime.now(dt.timezone.utc).isoformat()))
        # Never change balance_shards or balance1/2/3.
        col='tax_gold' if kind=='gold' else 'tax_trophies'
        db.execute(f'UPDATE members SET {col}={col}+? WHERE guild_id=? AND vk_id=?',
                   (amount,gid,target))
        db.commit()
    return receipt_text(db,lock,gid,target,kind,amount)


def handle(db,lock,gid,actor,message,admin):
    """Return user response for tax commands, or None for other commands."""
    command=str(message.get('text') or '').strip()
    if command.casefold()=='мой налог':return None
    lower=command.casefold().lstrip('/')
    if not (lower in ('налог','мой налог','налоги') or lower.startswith('налог ')):
        return None
    ensure_schema(db,lock)
    if lower in ('налог','мой налог'):
        if lower=='налог' and (message.get('fwd_messages') or message.get('reply_message')):
            return accept_log(db,lock,gid,actor,message,command,admin)
        if lower=='налог':return None
        return account_text(db,lock,gid,actor)
    if lower in ('налог настройки','налог помощь'):
        return settings_text(db,lock,gid)
    if not admin:
        return '⛔ Управлять налогами может только ГМ или Кодер.'
    match=re.fullmatch(r'/?налог\s+уровни\s+репа\s+(.+)',command,re.I)
    if match:
        data=match[1].split()
        mode=None
        if data and data[-1] in ('0','1'):
            mode=bool(int(data.pop()))
        bands=[]
        for part in data:
            p=re.fullmatch(r'(\d{1,5})/(\d{1,5})',part)
            if not p:
                return '❌ Пример: /налог уровни репа 5/30 10/100 15/200 20/250 25/300'
            amount,level=map(int,p.groups())
            if not (1<=level<=100000 and 0<=amount<=10000):
                return '❌ Порог или сумма вне диапазона.'
            bands.append([level,amount])
        if not bands or bands!=sorted(bands) or len({x[0] for x in bands})!=len(bands) or len(bands)>25:
            return '❌ Уровни должны строго возрастать.'
        save_rules(db,lock,gid,bands=bands,**({'interpolate':mode} if mode is not None else {}))
        return '✅ Уровни налогов сохранены.\n'+settings_text(db,lock,gid)
    match=re.fullmatch(r'/?налог\s+шаг\s+([01])',command,re.I)
    if match:
        save_rules(db,lock,gid,interpolate=bool(int(match[1])))
        return '✅ '+('Плавный рост включён.' if match[1]=='1' else 'Плавный рост отключён.')
    match=re.fullmatch(r'/?налог\s+золото\s+(\d{1,7})',command,re.I)
    if match:
        save_rules(db,lock,gid,gold_rate=int(match[1]))
        return '✅ Золотой налог за уровень: '+match[1]
    match=re.fullmatch(r'/?налог\s+лимит\s+золото\s+(\d{1,9})',command,re.I)
    if match:
        save_rules(db,lock,gid,gold_cap=int(match[1]))
        return '✅ Максимальный золотой налог: '+match[1]
    if (re.fullmatch(r'/?налог\s+\d{5,12}',command,re.I)
        or lower=='налог') and originals(message):
        return accept_log(db,lock,gid,actor,message,command,admin)
    if lower=='налоги':
        with lock:
            users=db.execute('SELECT vk_id FROM members WHERE guild_id=? ORDER BY vk_id LIMIT 60',(gid,)).fetchall()
        lines=['📋 Налоговые счета:']
        for (uid,) in users:
            lvl=player_level(db,gid,int(uid))
            cfg=rules(db,gid)
            goals=(elite_due(lvl,cfg),min(lvl*cfg['gold_rate'],cfg['gold_cap'])) if lvl else ('?','?')
            lines.append(f'[id{uid}|Игрок] · ур. {lvl or "?"} · элитки {goals[0]} · золото {goals[1]}')
        return '\n'.join(lines)[:3900]
    return settings_text(db,lock,gid)

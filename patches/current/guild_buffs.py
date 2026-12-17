# -*- coding: utf-8 -*-
"""WellDungeon guild buff service. Uses the guild SQLite file and a single WD API call per job.
Money units are *guild shards* (balance_shards); reserve is denominated in same units.
No external action is retried on uncertain network failures.
"""
from __future__ import annotations
import json, re, time, logging, threading, math
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
from typing import Optional
import requests

LOG=logging.getLogger('guildbot.buffs')
WORK_LOCKS={}
CODER_IDS=set()
WORK_LOCKS_GUARD=threading.Lock()
API_BASE='https://welldungeon.online/api/v1'
_WD_RATE_LOCK=threading.Lock()
_WD_NEXT_CALL=0.0

def _wd_rate_limit():
    """Stay below 3 requests/second/IP for this module, including read calls."""
    global _WD_NEXT_CALL
    with _WD_RATE_LOCK:
        now=time.monotonic()
        wait=max(0.0,_WD_NEXT_CALL-now)
        if wait:time.sleep(wait)
        _WD_NEXT_CALL=time.monotonic()+0.40

EFFECTS={
 'а':('BlessOfAttack','⚔ Атака','apo'),'з':('BlessOfDefense','🛡 Защита','apo'),
 'у':('BlessOfLuck','🍀 Удача','apo'),'г':('BlessOfGoblin','👺 Гоблин','apo'),
 'м':('BlessOfGnome','⛏ Гном','apo'),'э':('BlessOfElf','🧝 Эльф','apo'),
 'д':('BlessOfDemon','😈 Демон','apo'),'ч':('BlessOfHuman','👤 Человек','apo'),
 'н':('BlessOfUndead','💀 Нежить','apo'),'о':('BlessOfOrk','👹 Орк','apo'),
 'с':('BlessOfEvent','❄ Зима','apo'),
 'свет':('BlessOfLight','🌟 Свет','pal'),
 'чистка':('BlessClear','✨ Чистка','pal'),
 'огонь':('BlessOfFire','🔥 Огонь','pal'),
 'респ':('Resurrect','🕊 Воскрешение','pal'),
 'дн':('CurseOfUnluck','☠ Неудача','dark'),
 'дб':('CurseOfPain','🩸 Боль','dark'),
 'дд':('CurseOfLoot','💰 Добыча','dark'),
}
# BlessOfEvent is not confirmed supported by the older trade bot; disable it.
EFFECTS.pop('с',None)
# Race effects require an Apostle OF THE SPECIFIED RACE. A generic Apostle
# is not sufficient. Only confirmed WD character race fields are trusted.
RACE_CODES = {
 'г': 'гоблин', 'м': 'гном', 'э': 'эльф', 'д': 'демон',
 'ч': 'человек', 'н': 'нежить', 'о': 'орк',
}
RACE_NAMES = {
 'гоблин': ('гоблин','goblin'), 'гном': ('гном','gnome'),
 'эльф': ('эльф','elf'), 'демон': ('демон','demon'),
 'человек': ('человек','human'), 'нежить': ('нежить','undead'),
 'орк': ('орк','orc','ork'),
}
PROFILE_REFRESH_SECONDS = 30 * 60  # Scheduled refresh of executor races, voices, class and cooldowns.
RACE_PROFILE_CACHE = {}
RACE_PROFILE_LOCK = threading.Lock()


def _parse_race_names(value):
 """Find named WD races in a profile value; never interpret numeric IDs as races."""
 seen=[]
 queue=[value]
 for _ in range(100):
  if not queue:break
  item=queue.pop(0)
  if isinstance(item,dict):
   # Some character responses represent a race as a profile card object.
   queue.extend(v for k,v in item.items() if str(k).casefold() in
    ('name','title','label','value','text','description','race','race_name',
     'races','base_race','primary_race','secondary_race','first','second',
     'race1','race2','race_1','race_2','primary','secondary','base',
     'first_race','second_race','main_race','permanent_races','permanent'))
  elif isinstance(item,(list,tuple)):
   queue.extend(item)
  elif isinstance(item,str):
   norm=item.casefold().replace('ё','е')
   matches=[]
   for race,aliases in RACE_NAMES.items():
    for alias in aliases:
     match=re.search(r'(?<![а-яa-z])'+re.escape(alias)+r'(?![а-яa-z])',norm)
     if match:matches.append((match.start(),race))
   for _,race in sorted(matches):
    if race not in seen:seen.append(race)
 return tuple(seen)


def _character_races(info):
 """Find permanent races in WD profile fields without mixing in temporary buffs.

 Handles object fields and flattened profile rows such as
 ['Раса', 'Гном / Эльф'] or {'name': 'Расы', 'value': '...'}.
 A response containing three races without a permanent/temporary marker is
 ambiguous and must not be used to select a race-buff worker.
 """
 if not isinstance(info,dict):return ()
 queue=[info]
 visited=set()
 candidates=[]
 excluded=('баф','эффект','buff','effect','временн','temporary','active','bonus')
 race_labels=('раса','расы','race','racial')
 permanent=('основн','постоянн','базов','родн','main','base','primary','native','permanent','original')
 def consider(value, priority):
  names=_parse_race_names(value)
  if 1<=len(names)<=2:candidates.append((priority,names))
 def is_race_label(label):
  label=str(label).casefold().replace('ё','е')
  return any(q in label for q in race_labels) and not any(q in label for q in excluded)
 for _ in range(500):
  if not queue:break
  obj=queue.pop(0)
  if id(obj) in visited:continue
  visited.add(id(obj))
  if isinstance(obj,(list,tuple)):
   # Some WD responses provide profile rows as arrays rather than dicts.
   if len(obj)>=2 and isinstance(obj[0],str) and is_race_label(obj[0]):
    consider(obj[1:], 0 if any(x in obj[0].casefold() for x in permanent) else 2)
   queue.extend(v for v in obj if isinstance(v,(dict,list,tuple)))
   continue
  if not isinstance(obj,dict):continue
  lowered={str(k).strip().casefold().replace('ё','е'):v for k,v in obj.items()}
  # Explicitly separate race_1 and race_2 when they are supplied.
  first=next((lowered[k] for k in ('race_1','race1','primary_race','main_race','base_race','first_race','раса1','раса_1') if k in lowered),None)
  second=next((lowered[k] for k in ('race_2','race2','secondary_race','second_race','раса2','раса_2') if k in lowered),None)
  if first is not None or second is not None:
   consider([first,second],0)
  for key,val in lowered.items():
   if key in ('permanent_races','native_races','base_races'):
    consider(val,0)
   if is_race_label(key):
    prio=0 if any(x in key for x in permanent) else 2
    consider(val,prio)
  label=' '.join(str(lowered.get(k,'')) for k in ('name','title','label','key','field','caption'))
  if is_race_label(label):
   prio=0 if any(x in label.casefold() for x in permanent) else 1
   for key in ('value','text','description','content','values','items','data'):
    if key in lowered:consider(lowered[key],prio)
  # Some WD responses put permanent races in the character class field,
  # e.g. "заклейбю до смерти (26), гоблин+гном". Only examine that
  # explicitly labelled field; a narrative/active buff is not a race.
  for class_key in ('class_name','classname','class_title','class_display','class_text',
                    'profession','class_description','класс','class'):
   class_value=lowered.get(class_key)
   if isinstance(class_value,str):
    m=re.search(r',\s*([^,;\n]+)\s*$',class_value)
    if m:
     parts=[p.strip(' .!') for p in re.split(r'\s*[/+\\–—-]\s*',m.group(1))]
     if 1<=len(parts)<=2 and all(len(_parse_race_names(part))==1 for part in parts):
      consider(m.group(1),1)
  # Profile cards can have a label "Класс" and a value with race suffix.
  if re.search(r'(^|\s)(класс|class)($|\s)',label,re.I):
   for field_key in ('value','text','content'):
    class_value=lowered.get(field_key)
    if not isinstance(class_value,str):continue
    m=re.search(r',\s*([^,;\n]+)\s*$',class_value)
    if m:
     parts=[p.strip(' .!') for p in re.split(r'\s*[/+\\–—-]\s*',m.group(1))]
     if 1<=len(parts)<=2 and all(len(_parse_race_names(part))==1 for part in parts):
      consider(m.group(1),1)
  # Avoid scanning unrelated messages, descriptions, and active effects.
  for key,val in lowered.items():
   if not isinstance(val,(dict,list,tuple)):continue
   if any(x in key for x in excluded):continue
   if key in ('character','player','profile','data','info','result','result_data',
              'character_info','player_info','character_profile','fields',
              'stats','characteristics','attributes','details','profile_fields',
              'sections','cards','profile_data','character_data','rows',
              'permanent_races','native_races','base_races',
              'properties','additional','parameters','game','personage') or is_race_label(key):
    queue.append(val)
 if not candidates:return ()
 candidates.sort(key=lambda t:(-len(t[1]),t[0]))
 return candidates[0][1]


# Verified in-chat WellDungeon profile is a secondary source when the API
# omits permanent races or the voice balance. It must be associated with the
# owner by the already authenticated guild_player_profiles.observe() routine.
def _profile_text_races_and_voices(text):
 """Extract up to two explicitly labelled permanent races and Ancient Voices.

 WD can put the two permanent races on separate labelled rows. Do not lose
 the first one when the second appears, and never take the temporary third.
 """
 text=str(text or '').replace('\r','')
 races=[]; voice_count=None
 rows=text.split('\n')
 ignore=re.compile(r'временн|эффект|баф|дополнительн|треть[яю]|extra|temporary|buff',re.I)
 for i,line in enumerate(rows):
  line=line.strip()
  m=re.search(r'(?:^|[|•\s])(?:(?:первая|вторая|1-я|2-я|основные|основная|базовая|базовые)\s+)?рас[аы]\s*[:：—-]\s*(.*)$',line,re.I)
  if m and not ignore.search(line):
   value=m.group(1).strip()
   if not value and i+1<len(rows):
    next_line=rows[i+1].strip()
    if not ignore.search(next_line):value=next_line
   found=_parse_race_names(value)
   # Three unqualified races are ambiguous: don't assume which is temporary.
   if 1<=len(found)<=2:
    for race in found:
     if race not in races:races.append(race)
  # In actual WD chat profiles races are appended to the class line:
  # 👤Класс: заколебу до смерти (26), гоблин+гном
  # Only parse the suffix of a clearly labelled class, not the class name.
  class_line=re.search(r'\bкласс\s*[:：—-]\s*[^\n]*?[,;]\s*(.+)$',line,re.I)
  if class_line and not ignore.search(line):
   suffix=class_line.group(1).strip()
   listed=_parse_race_names(suffix)
   # Accept only an explicit one/two-race suffix (not descriptions).
   parts=[p.strip(' .!') for p in re.split(r'\s*[/+\\–—-]\s*',suffix)]
   if 1<=len(parts)<=2 and len(listed)==len(parts) and all(_parse_race_names(part) for part in parts):
    races=list(listed)
  v=re.search(r'(?:голос(?:а|ов|ы)?(?:\s+древних)?|древних\s+голос(?:а|ов|ы)?)\s*[:：—-]\s*(\d{1,7})\b',line,re.I)
  if v:voice_count=int(v.group(1))
 if len(races)>2:return (),voice_count
 return tuple(races),voice_count


def observe_verified_profile(db, lock, gid, uid, message):
 """Store only data from a verified WellDungeon profile, not a player paste.

 Caller MUST pass a profile already authenticated and matched to its requester
 by guild_player_profiles.observe().
 """
 races,voices=_profile_text_races_and_voices(message)
 level_match=re.search(r'(?:уровень\s*[:：—-]?\s*|💀\s*)(\d{1,5})\b',str(message),re.I)
 level=int(level_match.group(1)) if level_match else None
 if not re.search(r'\bкласс\s*[:：—-]',str(message),re.I):races=()
 if not races and voices is None and not level:return False
 with lock:
  db.execute("""CREATE TABLE IF NOT EXISTS guild_buff_verified_profiles (
    guild_id INTEGER NOT NULL, uid INTEGER NOT NULL,
    races_json TEXT NOT NULL DEFAULT '[]', voices INTEGER,
    updated INTEGER NOT NULL, PRIMARY KEY(guild_id,uid))""")
  if level:
   db.execute('CREATE TABLE IF NOT EXISTS guild_buff_verified_levels (guild_id INTEGER, uid INTEGER, level INTEGER, PRIMARY KEY(guild_id,uid))')
   db.execute('INSERT INTO guild_buff_verified_levels VALUES(?,?,?) ON CONFLICT(guild_id,uid) DO UPDATE SET level=excluded.level',(int(gid),int(uid),level))
  # A partial new profile shouldn't erase previously verified races/voices.
  existing=db.execute('SELECT races_json,voices FROM guild_buff_verified_profiles WHERE guild_id=? AND uid=?',
                      (int(gid),int(uid))).fetchone()
  if existing:
   try:previous=tuple(json.loads(existing[0]))
   except (ValueError,TypeError):previous=()
   if not races:
    races=previous
   if len(previous)==2 and len(races)==1 and not re.search(r'\bкласс\s*[:：—-]',str(message),re.I):
    races=previous
   # A fully identified and authenticated class line is authoritative even
   # when the character has since changed the number of permanent races.
   if voices is None:voices=existing[1]
  db.execute("""INSERT INTO guild_buff_verified_profiles (guild_id,uid,races_json,voices,updated)
    VALUES(?,?,?,?,?) ON CONFLICT(guild_id,uid) DO UPDATE SET
    races_json=excluded.races_json, voices=excluded.voices, updated=excluded.updated""",
    (int(gid),int(uid),json.dumps(races,ensure_ascii=False),voices,int(time.time())))
  db.commit()
 # Bust read cache to show the newly verified data on the next /апо голоса.
 with PROFILE_CACHE_LOCK:PROFILE_CACHE.clear()
 with RACE_PROFILE_LOCK:RACE_PROFILE_CACHE.clear()
 return True


def _profile_snapshot(db, gid, uid):
 try:
  row=db.execute('SELECT races_json,voices,updated FROM guild_buff_verified_profiles WHERE guild_id=? AND uid=?',
                 (int(gid),int(uid))).fetchone()
 except Exception:return (),None,0
 if not row:return (),None,0
 try:races=tuple(json.loads(row[0]))
 except (ValueError,TypeError):races=()
 return races,row[1],int(row[2])


# Temporary third race is an independently verified, expiring status. It is
# never inserted into the two permanent race slots.
EXTRA_RACE_SECONDS = 2 * 60 * 60


def _extra_race_snapshot(db, gid, uid, now=None):
 now=int(time.time()) if now is None else int(now)
 try:
  row=db.execute('SELECT race,expires_at FROM guild_buff_extra_races '
                 'WHERE guild_id=? AND uid=? AND expires_at>?',
                 (int(gid),int(uid),now)).fetchone()
 except Exception:
  return None,0
 return (str(row[0]),int(row[1])) if row else (None,0)


def _format_remaining(seconds):
 seconds=max(0,int(seconds))
 return f'{seconds//3600}ч {seconds%3600//60}м' if seconds>=3600 else f'{seconds//60}м {seconds%60:02d}с'


def _verified_extra_race_forward(message, official_sender, requested, target_uid, now=None):
 """Return (race, start_at) only for an authentic forwarded WD race event.

 The VK server's forward metadata (from_id,date) is the trust anchor. Text
 typed by a player is NEVER accepted as confirmation of a temporary race.
 """
 now=int(time.time()) if now is None else int(now)
 reply=message.get('reply_message') or {}
 forwarded=list(message.get('fwd_messages') or [])+list(reply.get('fwd_messages') or [])
 if int(reply.get('from_id') or 0)==int(official_sender):
  forwarded.append(reply)
 for fwd in forwarded:
  if not isinstance(fwd,dict) or int(fwd.get('from_id') or 0)!=int(official_sender):
   continue
  text=str(fwd.get('text') or '')
  normalized=text.casefold().replace('ё','е')
  # The message must be evidence of a newly APPLIED race-related effect, not
  # just a profile or somebody's quote of the race name.
  if not re.search(r'рас[ауые]|racial',normalized):continue
  if not re.search(r'получ|добав|налож|примен|эффект|благослов|стал|появил',normalized):continue
  races=_parse_race_names(text)
  if requested:
   if requested not in races:continue
   race=requested
  elif len(races)==1:
   race=races[0]
  else:
   continue
  mentions={int(x) for x in re.findall(r'\[id(\d+)\|',text)}
  if mentions and int(target_uid) not in mentions:continue
  timestamp=int(fwd.get('date') or 0)
  # An untrusted or expired timestamp must not grant two new hours.
  if not timestamp or timestamp>now+90 or timestamp+EXTRA_RACE_SECONDS<=now:
   continue
  return race,timestamp
 return None,0


def _record_extra_race(db, lock, gid, uid, race, started):
 if race not in RACE_NAMES:raise ValueError('unsupported race')
 expires=int(started)+EXTRA_RACE_SECONDS
 with lock:
  db.execute("""INSERT INTO guild_buff_extra_races
    (guild_id,uid,race,started_at,expires_at)
    VALUES(?,?,?,?,?) ON CONFLICT(guild_id,uid) DO UPDATE SET
    race=excluded.race,started_at=excluded.started_at,expires_at=excluded.expires_at""",
    (int(gid),int(uid),race,int(started),expires))
  db.commit()
 return expires


def _race_schema_hints(info):
 """Return field paths only, never profile values or secret tokens."""
 found=[];queue=[('$',info)]
 for _ in range(120):
  if not queue or len(found)>=50:break
  path,item=queue.pop(0)
  if isinstance(item,dict):
   for k,v in item.items():
    name=str(k)[:45]
    path2=f'{path}.{name}'
    if len(found)<50:found.append(path2)
    if isinstance(v,(dict,list)) and path.count('.')<5:
     queue.append((path2,v))
  elif isinstance(item,list):
   for v in item[:3]:
    if isinstance(v,(dict,list)):queue.append((path+'[]',v))
 return ', '.join(found)[:1600]


def _character_race(info):
 """Backward-compatible display helper: two permanent races as a string."""
 races=_character_races(info)
 return ' / '.join(races) if races else None


def _token_race(token):
 """Cache read-only character checks; do not cache network failures for long."""
 import hashlib
 key=hashlib.sha256(token.encode('utf-8')).hexdigest()
 now=time.monotonic()
 with RACE_PROFILE_LOCK:
  cached=RACE_PROFILE_CACHE.get(key)
  if cached and now-cached[0] < cached[2]:return cached[1]
 info=_api('GetCharacterInfo',token)
 race=_character_races(info) if _result_ok(info) else ()
 with RACE_PROFILE_LOCK:
  if len(RACE_PROFILE_CACHE)>400:RACE_PROFILE_CACHE.clear()
  RACE_PROFILE_CACHE[key]=(time.monotonic(),race,PROFILE_REFRESH_SECONDS if race else 60)
 return race



def _effective_races(api_races, stored_races, stored_at, now=None):
 """Use complete current API race pair when available; fall back to verified profile.

 A single API race must not overwrite an authenticated two-race profile:
 that could be only the first of a character's races. A fresh complete
 pair updates the display and selection uniformly for every apostle.
 """
 saved=tuple(dict.fromkeys(r for r in (stored_races or ()) if r in RACE_NAMES))
 api=tuple(dict.fromkeys(r for r in (api_races or ()) if r in RACE_NAMES))
 # GetCharacterInfo may expose an active racial blessing as a race.
 # Only an authenticated game profile establishes permanent races.
 if len(saved)==2:return saved
 if len(api)==2:return api
 return saved


def _race_workers_available(workers,code,verified_races=None,temporary_races=None,verified_times=None):
 """Return matching VK IDs and number with unverified races.

 Called OUTSIDE the shared database lock to avoid blocking all commands
 during a WellDungeon request. `workers` is a snapshot of active apostles.
 """
 expected=RACE_CODES[code]
 verified_races=verified_races or {}
 temporary_races=temporary_races or {}
 verified_times=verified_times or {}
 matched=set();unknown=0
 for row in workers:
  stored=tuple(verified_races.get(int(row['uid']),()))
  api_races=() if len(stored)==2 else _token_race(str(row['token']))
  actual=_effective_races(api_races,stored,verified_times.get(int(row['uid']),0))
  if expected in actual or expected==temporary_races.get(int(row['uid'])):matched.add(int(row['uid']))
  elif not actual:unknown+=1
 return matched,unknown

ROLES={'apo':('апостол',), 'light':('воплощение света',),
       'cross':('крестоносец',), 'pal':('паладин',),
       'dark':('чернокнижник','жнец душ','повелитель мрака')}


def schema(db,lock):
 with lock:
  db.executescript('''
  CREATE TABLE IF NOT EXISTS guild_buff_settings (
   guild_id INTEGER PRIMARY KEY, salary_percent INTEGER NOT NULL DEFAULT 50,
   gold_per_shard INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 0,
   treasury_shards INTEGER NOT NULL DEFAULT 0);
  CREATE TABLE IF NOT EXISTS guild_buff_prices (
   guild_id INTEGER NOT NULL, code TEXT NOT NULL, price INTEGER NOT NULL,
   PRIMARY KEY(guild_id,code));
  CREATE TABLE IF NOT EXISTS guild_buff_workers (
   guild_id INTEGER NOT NULL, uid INTEGER NOT NULL, token TEXT NOT NULL,
   role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 0, ring INTEGER NOT NULL DEFAULT 0,
   reserve INTEGER NOT NULL DEFAULT 0, earned_total INTEGER NOT NULL DEFAULT 0,
   updated INTEGER NOT NULL, PRIMARY KEY(guild_id,uid));
  CREATE TABLE IF NOT EXISTS guild_buff_jobs (
   id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
   buyer INTEGER NOT NULL, code TEXT NOT NULL, effect TEXT NOT NULL,
   target INTEGER NOT NULL, price INTEGER NOT NULL,
   status TEXT NOT NULL DEFAULT 'queued', worker INTEGER,
   ring_requested INTEGER NOT NULL DEFAULT 0, ring_deadline INTEGER NOT NULL DEFAULT 0,
   error TEXT, created INTEGER NOT NULL, updated INTEGER NOT NULL);
  CREATE INDEX IF NOT EXISTS idx_guild_buff_jobs_status ON guild_buff_jobs(guild_id,status,id);
  CREATE TABLE IF NOT EXISTS guild_buff_cooldowns (
    guild_id INTEGER NOT NULL, scope TEXT NOT NULL, actor_id INTEGER NOT NULL,
    ready_at INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (guild_id,scope,actor_id));
  CREATE TABLE IF NOT EXISTS guild_buff_extra_races (
    guild_id INTEGER NOT NULL, uid INTEGER NOT NULL, race TEXT NOT NULL,
    started_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
    PRIMARY KEY (guild_id,uid));
  CREATE TABLE IF NOT EXISTS guild_buff_verified_profiles (
   guild_id INTEGER NOT NULL, uid INTEGER NOT NULL,
   races_json TEXT NOT NULL DEFAULT '[]', voices INTEGER,
   updated INTEGER NOT NULL, PRIMARY KEY(guild_id,uid));
  CREATE TABLE IF NOT EXISTS guild_buff_voice_blocks (
   guild_id INTEGER NOT NULL, uid INTEGER NOT NULL,
   ready_at INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
   PRIMARY KEY(guild_id,uid));
  CREATE TABLE IF NOT EXISTS guild_buff_salary_audit (
   job_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
   worker INTEGER NOT NULL, gold INTEGER NOT NULL,
   reason TEXT NOT NULL, recorded_at INTEGER NOT NULL);
  CREATE INDEX IF NOT EXISTS idx_guild_buff_salary_audit_worker
   ON guild_buff_salary_audit(guild_id,worker);
  CREATE TABLE IF NOT EXISTS guild_buff_payouts (
   id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, uid INTEGER NOT NULL,
   reserve_amount INTEGER NOT NULL, gold_amount INTEGER NOT NULL,
   status TEXT NOT NULL, detail TEXT, created INTEGER NOT NULL);
  ''')
  db.executescript('''
  CREATE TABLE IF NOT EXISTS guild_buff_wallet_gold (
    guild_id INTEGER NOT NULL, uid INTEGER NOT NULL, gold INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id,uid));
  CREATE TABLE IF NOT EXISTS guild_buff_chat (
    guild_id INTEGER PRIMARY KEY, peer_id INTEGER NOT NULL, connected INTEGER NOT NULL DEFAULT 1);
  ''')
  worker_cols={x[1] for x in db.execute('PRAGMA table_info(guild_buff_workers)')}
  if 'last_used' not in worker_cols:
   db.execute('ALTER TABLE guild_buff_workers ADD COLUMN last_used INTEGER NOT NULL DEFAULT 0')
   db.execute('UPDATE guild_buff_workers SET last_used=updated WHERE token!=""')
  columns={x[1] for x in db.execute('PRAGMA table_info(guild_buff_jobs)')}
  price_columns={x[1] for x in db.execute('PRAGMA table_info(guild_buff_prices)')}
  if 'unit' not in price_columns:
   db.execute("ALTER TABLE guild_buff_prices ADD COLUMN unit TEXT NOT NULL DEFAULT 'legacy'")
  if 'batch_id' not in columns:
   db.execute("ALTER TABLE guild_buff_jobs ADD COLUMN batch_id TEXT")
  if 'target_name' not in columns:
   db.execute("ALTER TABLE guild_buff_jobs ADD COLUMN target_name TEXT")
  db.execute('''CREATE TABLE IF NOT EXISTS guild_buff_batch_notices (batch_id TEXT PRIMARY KEY, created_at INTEGER NOT NULL)''')
  if 'next_attempt_at' not in columns:
   db.execute('ALTER TABLE guild_buff_jobs ADD COLUMN next_attempt_at INTEGER NOT NULL DEFAULT 0')
  for key in ('ring_requested','ring_deadline'):
   if key not in columns:db.execute(f'ALTER TABLE guild_buff_jobs ADD COLUMN {key} INTEGER NOT NULL DEFAULT 0')
  db.executescript('''
  CREATE TABLE IF NOT EXISTS guild_buff_units_migration (
   guild_id INTEGER PRIMARY KEY, migrated INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT '');
  ''')
  for gidrow in db.execute('SELECT DISTINCT guild_id FROM guild_buff_workers').fetchall():
   gid=int(gidrow[0])
   done=db.execute('SELECT 1 FROM guild_buff_units_migration WHERE guild_id=?',(gid,)).fetchone()
   if done:continue
   rate=_gold_rate(db,gid)
   if rate>0 and rate%100==0:
    factor=rate//100
    db.execute('UPDATE guild_buff_workers SET reserve=reserve*?,earned_total=earned_total*? WHERE guild_id=?',(factor,factor,gid))
    db.execute('INSERT INTO guild_buff_units_migration VALUES(?,1,?)',(gid,f'Legacy shards converted at {rate} gold/100 shards'))
   else:
    db.execute('INSERT INTO guild_buff_units_migration VALUES(?,0,?)',(gid,'Static rate missing; legacy reserves blocked for review'))
  db.commit()


def _getcfg(db,gid):
 r=db.execute('SELECT * FROM guild_buff_settings WHERE guild_id=?',(gid,)).fetchone()
 return r if r else {'salary_percent':100,'gold_per_shard':0,'enabled':1}



def _gold_rate(db,gid):
 """Existing guild static rate, gold per 100 shards."""
 row=db.execute('SELECT settings FROM guilds WHERE id=?',(gid,)).fetchone()
 if not row:return 0
 try:return int(json.loads(row['settings']).get('book_static_gold_per_100') or 0)
 except (ValueError,TypeError,KeyError):return 0


def _legacy_reserve_blocked(db,gid):
 row=db.execute('SELECT migrated FROM guild_buff_units_migration WHERE guild_id=?',(gid,)).fetchone()
 return bool(row and not int(row['migrated']))


def _is_coder(uid,coder_ids):
 return uid in (coder_ids or set())


def _is_connected(db,gid,peer):
 row=db.execute('SELECT peer_id,connected FROM guild_buff_chat WHERE guild_id=?',(gid,)).fetchone()
 return bool(row and row['connected'] and int(row['peer_id'])==int(peer))


def _shard_amount(gold, rate):
 """Gold converted to shards, shown to hundredths without hiding small prices."""
 if rate <= 0:
  return 'курс не установлен'
 return f'{(Decimal(str(gold))*Decimal(100)/Decimal(rate)).quantize(Decimal("0.01"), rounding=ROUND_CEILING):.2f}💎'


def _spend_gold(db,gid,uid,amount,free=False):
 """Reserve payment ONCE when accepting a batch of buffs.

 The public bank (/инфо) displays members.balance_shards. Prefer debiting
 that same ledger, and use any saved gold change only for the shortfall.
 All paid orders are charged during queue insertion, not when buffs succeed.
 This function is called under the guild DB lock, before the same commit
 that creates the order batch. No existing order is recharged by this fix.
 """
 if free:
  return True,{'free':True,'gold':int(amount),'shards_debited':Decimal('0.00')}
 rate=_gold_rate(db,gid)
 if rate<=0:return False,'Сначала задай статичный курс: /курс 100=75000'
 if amount<=0:return False,'Цена не задана.'
 gold_needed=Decimal(int(amount))
 row=db.execute('SELECT gold FROM guild_buff_wallet_gold WHERE guild_id=? AND uid=?',(gid,uid)).fetchone()
 gold=Decimal(str(row['gold'])) if row else Decimal(0)
 wallet=db.execute('SELECT balance_shards FROM members WHERE guild_id=? AND vk_id=?',(gid,uid)).fetchone()
 shards=Decimal(str(wallet['balance_shards'])) if wallet else Decimal(0)
 shards=shards.quantize(Decimal('0.01'))
 gold_per_cent=Decimal(rate)/Decimal(10000)
 available=gold + shards*Decimal(rate)/Decimal(100)
 if available < gold_needed:
  shortage=gold_needed-available
  return False,(f'Недостаточно средств для бафа.\n'
                f'💰 Стоимость: {int(amount):,} золота ({_shard_amount(amount,rate)}).\n'
                f'💳 У тебя: {gold:g} золота + {shards:.2f}💎 '
                f'(всего {available:.2f} золота).\n'
                f'➕ Нужно пополнить ещё: {shortage:.2f} золота '
                f'({_shard_amount(shortage,rate)}).')
 # Spend visible guild shards first, down to 0.01💎 precision.
 # Only if they cannot fully cover the purchase, consume stored gold change.
 desired_cents=int((gold_needed/gold_per_cent).to_integral_value(rounding=ROUND_CEILING))
 available_cents=max(0,int(shards*100))
 spent_cents=min(available_cents,desired_cents)
 shards_debited=Decimal(spent_cents)/Decimal(100)
 gold_after=gold + Decimal(spent_cents)*gold_per_cent - gold_needed
 if gold_after < 0:
  # This is possible only when the shard part is insufficient: use gold
  # remaining in the internal wallet. If insufficient, refuse rather than
  # create a negative balance (protect against floating-point edge cases).
  if gold_after < Decimal('-0.000001'):
   return False,'Недостаточно доступных средств для оплаты.'
  gold_after=Decimal(0)
 if spent_cents:
  changed=db.execute('UPDATE members SET balance_shards=ROUND(balance_shards-?,2) '
   'WHERE guild_id=? AND vk_id=? AND balance_shards+0.000001>=?',
   (float(shards_debited),gid,uid,float(shards_debited))).rowcount
  if not changed:return False,'Недостаточно доступного баланса ГИ.'
 db.execute('INSERT INTO guild_buff_wallet_gold(guild_id,uid,gold) VALUES(?,?,?) '
            'ON CONFLICT(guild_id,uid) DO UPDATE SET gold=excluded.gold',
            (gid,uid,float(gold_after)))
 return True,{'free':False,'gold':int(amount),'shards_debited':shards_debited,
              'shards_before':shards,'shards_after':shards-shards_debited,
              'gold_after':gold_after}


def _refund_gold(db,gid,uid,amount):
 """Refund a failed buff to the visible guild bank where possible.

 A shard holds rate/100 gold, and the bank supports 0.01 shards.
 Refund in exact cents without creating money: if rounding UP costs a
 little extra gold, take that difference from existing wallet change.
 Otherwise round DOWN and retain the remaining value in the gold wallet.
 Called exactly once, inside the transaction that changes queued/processing
 -> failed. Legacy orders are not charged or refunded again at startup.
 Returns a short transparent receipt. No balance can become negative.
 """
 amount=Decimal(str(amount))
 if amount<=0:return ''
 rate=_gold_rate(db,gid)
 has_member=db.execute('SELECT balance_shards FROM members WHERE guild_id=? AND vk_id=?',(gid,uid)).fetchone()
 if not has_member or rate<=0:
  db.execute('INSERT INTO guild_buff_wallet_gold(guild_id,uid,gold) VALUES(?,?,?) '
             'ON CONFLICT(guild_id,uid) DO UPDATE SET gold=gold+excluded.gold',(gid,uid,float(amount)))
  return f'💰 Возврат {amount:g} золота в остаток оплаты бафов.'
 step=Decimal(rate)/Decimal(10000)
 wallet=db.execute('SELECT gold FROM guild_buff_wallet_gold WHERE guild_id=? AND uid=?',(gid,uid)).fetchone()
 existing=Decimal(str(wallet['gold'])) if wallet else Decimal(0)
 cents_floor=int((amount/step).to_integral_value(rounding=ROUND_DOWN))
 cents_ceil=int((amount/step).to_integral_value(rounding=ROUND_CEILING))
 overpay=Decimal(cents_ceil)*step-amount
 if overpay<=existing:
  cents=cents_ceil
  new_gold=existing-overpay
 else:
  cents=cents_floor
  new_gold=existing+amount-Decimal(cents)*step
 db.execute('UPDATE members SET balance_shards=ROUND(balance_shards+?,2) '
            'WHERE guild_id=? AND vk_id=?',(float(Decimal(cents)/100),gid,uid))
 db.execute('INSERT INTO guild_buff_wallet_gold(guild_id,uid,gold) VALUES(?,?,?) '
            'ON CONFLICT(guild_id,uid) DO UPDATE SET gold=excluded.gold',(gid,uid,float(new_gold)))
 receipt=f'💰 Возврат +{Decimal(cents)/100:.2f}💎 на баланс ГИ.' if cents else '💰 Возврат в золотой остаток.'
 if new_gold!=existing:receipt+=f' Золотой остаток: {new_gold:g}.'
 return receipt


def _payout_recipient(vk, uid):
 """Show the actual VK name while keeping a clickable and stable user id."""
 uid=int(uid)
 display=_vk_name_map(vk,[uid]).get(uid)
 if not display:
  # Do not impersonate an arbitrary person when the VK profile is unavailable.
  display=f'VK ID {uid}'
 display=display.replace('|',' ').replace(']',' ').replace('[',' ')[:90]
 return f'[id{uid}|{display}]'


def _send_coder_payout(vk,coder_ids,payout,uid,gold):
 label='Я оплачиваю'
 keyboard=json.dumps({'inline':True,'buttons':[[{'action':{'type':'text','label':label,'payload':json.dumps({'apo_payout':int(payout)})},'color':'positive'}]]},ensure_ascii=False)
 recipient=_payout_recipient(vk,uid)
 msg=(f'💰 ЗАЯВКА НА ВЫВОД ЗОЛОТА #{payout}\n'
      f'👤 Получатель: {recipient}\n'
      f'🌕 К выплате: {gold:,} золота\n'
      'Нажми «Я оплачиваю» для перевода через WellDungeon. Не отправляй золото вручную перед нажатием.')
 delivered=0
 for coder in sorted(coder_ids or []):
  try:
   vk.messages.send(peer_id=int(coder),random_id=__import__('random').randint(1,2147483647),message=msg,keyboard=keyboard,disable_mentions=1)
   delivered+=1
  except Exception:LOG.exception('BUFF PAYOUT coder notice failed id=%s',payout)
 return delivered

def _api(method,token,params=None,mutating=False):
 """Use bounded retries for read-only calls only; never retry a buff/transfer.

 Network failure and HTTP 429/5xx are temporary errors, not invalid tokens.
 Avoid including tokens, request values or response bodies in logs.
 """
 values={'token':token,**(params or {})}
 attempts=1 if mutating or method not in ('TokenInfo','GetCharacterInfo') else 3
 for attempt in range(attempts):
  try:
   _wd_rate_limit()
   response=requests.post(f'{API_BASE}/{method}',data=values,timeout=(5,25) if mutating else (4,12))
   if not mutating and response.status_code==405:
    response=requests.get(f'{API_BASE}/{method}',params=values,timeout=(4,12))
   code=response.status_code
   if code==429 or code>=500:
    result={'result':0,'_temporary':True,'_uncertain':mutating,
            'error':{'code':'HTTP_'+str(code),'message':'Сервер WellDungeon временно недоступен или ограничивает запросы.'}}
   elif code>=400:
    return {'result':0,'error':{'code':'HTTP_'+str(code),'message':'WellDungeon отклонил запрос HTTP '+str(code)}}
   else:
    try:
     data=response.json()
     if not isinstance(data,dict):
      result={'result':0,'_temporary':True,'_uncertain':mutating,
              'error':{'code':'INVALID_RESPONSE','message':'WellDungeon вернул некорректный ответ.'}}
     else:
      if (not mutating and method in ('TokenInfo','GetCharacterInfo')
          and data.get('result') in (0,False)
          and isinstance(data.get('error'),dict)
          and str(data['error'].get('code','')).upper()=='TOO_MANY_REQUESTS'):
       result={'result':0,'_temporary':True,'error':data['error']}
      else:
       return data
    except ValueError:
     result={'result':0,'_temporary':True,'_uncertain':mutating,
             'error':{'code':'INVALID_JSON','message':'WellDungeon вернул не-JSON ответ.'}}
  except requests.RequestException as exc:
   # No full exception string: proxy/HTTP errors sometimes leak token URLs.
   LOG.warning('WD %s request failed (%s), attempt %d/%d',method,type(exc).__name__,attempt+1,attempts)
   result={'result':0,'_temporary':True,'_uncertain':mutating,
           'error':{'code':'NETWORK_ERROR','message':'Нет соединения с WellDungeon ('+type(exc).__name__+').'}}
  if attempt<attempts-1:
   time.sleep(0.7*(attempt+1))
 return result


def _validation_error(data,stage):
 """Distinguish temporary network problems and actual token rejection."""
 if data.get('_temporary'):
  return (f'⚠️ Временная ошибка проверки {stage}. Токен не признан недействительным и не сохранён.\n'
          +_wd_error_report(data))
 return f'{stage}: '+_wd_error_report(data)


def _approved_role(info):
 """Resolve a WellDungeon buff role from actual class fields only.

 GetCharacterInfo may return the class as a numeric ID rather than a
 Russian title (e.g. 18 is Apostle). Do not scan unrelated numeric fields:
 VK IDs, levels, inventory item IDs and voice counts are not classes.
 """
 class_keys = {
  'class', 'class_id', 'class_number', 'class_num', 'classid',
  'class_name', 'class_title', 'character_class', 'character_class_id',
  'character_class_number', 'profession', 'profession_id',
  'profession_name', 'profession_number', 'role', 'role_id',
  'category', 'category_id', 'social_category', 'specialization',
  'specialization_id', 'spec', 'archetype', 'class1', 'class2', 'class3',
  'first_class', 'second_class', 'third_class', 'classes',
  'professions', 'class_path', 'profession_path'
 }
 numeric = {4:'pal', 9:'dark', 10:'cross', 11:'light',
            18:'apo', 20:'dark', 21:'dark'}
 # Specific classes should win over an ancestor class on a multi-class path.
 priority = ('apo', 'light', 'cross', 'dark', 'pal')
 labels = {
  'apo': ('апостол',),
  'light': ('воплощение света',),
  'cross': ('крестоносец',),
  'dark': ('повелитель мрака', 'жнец душ', 'чернокнижник'),
  'pal': ('паладин',),
 }
 found = set()
 visited = 0
 def collect(value):
  nonlocal visited
  pending = [value]
  while pending and visited < 300:
   obj = pending.pop(0)
   visited += 1
   if isinstance(obj, dict):
    for key, val in obj.items():
     normalized_key = str(key).casefold()
     if normalized_key in class_keys:
      pending.append(val)
     elif normalized_key in ('id', 'number', 'name', 'title', 'value', 'code'):
      # Only called from a known class field; this may be a class object.
      pending.append(val)
   elif isinstance(obj, (tuple, list)):
    pending.extend(obj)
   elif isinstance(obj, (int, str)) and not isinstance(obj, bool):
    raw = str(obj).strip().casefold().replace('ё', 'е')
    if raw.isdecimal():
     role = numeric.get(int(raw))
     if role: found.add(role)
    else:
     for role, synonyms in labels.items():
      if any(re.search(r'(?<![а-яa-z])' + re.escape(word) + r'(?![а-яa-z])', raw)
             for word in synonyms):
       found.add(role)

 pending = [info]
 seen = 0
 while pending and seen < 500:
  item = pending.pop(0)
  seen += 1
  if isinstance(item, dict):
   for key, value in item.items():
    if str(key).casefold() in class_keys:
     collect(value)
    elif isinstance(value, (dict, list, tuple)):
     pending.append(value)
  elif isinstance(item, (list, tuple)):
   pending.extend(item)
 for role in priority:
  if role in found:
   return role
 return None



def _voices(info):
 fields={'voices','voice','votes','vote','social_voices','social_votes',
         'social_effect_voices','social_effect_votes','blessing_voices','buff_voices'}
 pending=[info]
 while pending:
  obj=pending.pop(0)
  if isinstance(obj,dict):
   for k,v in obj.items():
    if str(k).lower() in fields:
     try:return max(0,int(v))
     except (ValueError,TypeError):pass
    if isinstance(v,(dict,list)):pending.append(v)
  elif isinstance(obj,list):pending+=obj
 return None


# Display names only. A missing class/voice/cooldown field is never guessed.
ROLE_TITLES = {'apo': 'Апостол', 'cross': 'Крестоносец',
               'light': 'Воплощение света', 'pal': 'Паладин', 'dark': 'Дебафер'}
PROFILE_CACHE = {}
PROFILE_CACHE_LOCK = threading.Lock()
# Limit the rate of profile refreshes. The WD API allows at most 3 rps per IP.
_PROFILE_START_LOCK = threading.Lock()
_PROFILE_LAST_START = [0.0]
VK_DISPLAY_CACHE = {}
VK_DISPLAY_CACHE_LOCK = threading.Lock()


def _class_display(info, fallback):
 """Use the specific WD class, not the broad 'dark' group where possible."""
 labels = {4:'Паладин', 9:'Чернокнижник', 10:'Крестоносец',
           11:'Воплощение света', 18:'Апостол', 20:'Жнец душ', 21:'Повелитель мрака'}
 keys = {'class','class_id','class_number','class_num','classid','class_name',
         'class_title','character_class','character_class_id','profession',
         'profession_id','profession_name','classes','professions','class_path'}
 values = []
 queue = [info]
 for _ in range(160):
  if not queue:break
  obj=queue.pop(0)
  if isinstance(obj,dict):
   for k,v in obj.items():
    if str(k).casefold() in keys:
     values.append(v)
    elif isinstance(v,(dict,list)):
     queue.append(v)
  elif isinstance(obj,(list,tuple)):
   queue.extend(obj)
 found=[]
 for value in values:
  sub=[value]
  for _ in range(40):
   if not sub:break
   obj=sub.pop(0)
   if isinstance(obj,dict):sub.extend(v for k,v in obj.items() if str(k).lower() in ('id','number','name','title','value','code','class','class_id','class_name'))
   elif isinstance(obj,(tuple,list)):sub.extend(obj)
   else:
    raw=str(obj).strip().lower().replace('ё','е')
    if raw.isdigit() and int(raw) in labels:found.append(labels[int(raw)])
    else:
     for label in labels.values():
      if label.lower().replace('ё','е') in raw:found.append(label)
 # More specific than base class, then prefer saved verified category.
 for name in ('Апостол','Воплощение света','Крестоносец','Повелитель мрака','Жнец душ','Чернокнижник','Паладин'):
  if name in found:return name
 return ROLE_TITLES.get(str(fallback).strip().lower(), 'Класс не определён')


def _cooldown_display(info):
 """Only use explicitly identified remaining cooldown keys. No assumptions."""
 keys={'social_cooldown_remaining','social_effect_cooldown_remaining',
       'buff_cooldown_remaining','blessing_cooldown_remaining',
       'social_cd_remaining','buff_cd_remaining'}
 queue=[info]
 for _ in range(100):
  if not queue:break
  obj=queue.pop(0)
  if isinstance(obj,dict):
   for k,v in obj.items():
    if str(k).lower() in keys:
     try:
      secs=max(0,int(v))
      if secs==0:return 'готов'
      if secs>=3600:return f'{secs//3600}ч {(secs%3600)//60}м'
      if secs>=60:return f'{secs//60}м {secs%60}с'
      return f'{secs}с'
     except (ValueError,TypeError):pass
    if isinstance(v,(dict,list)):queue.append(v)
  elif isinstance(obj,list):queue.extend(obj)
 return 'нет данных'


def _vk_name_map(vk, ids):
 """One batched VK request; fallback remains a clickable profile link."""
 result={}
 try:
  profiles=vk.users.get(user_ids=','.join(str(x) for x in ids),fields='first_name,last_name')
  if isinstance(profiles,list):
   for entry in profiles:
    uid=int(entry.get('id',0))
    name=' '.join(str(entry.get(x,'')).strip() for x in ('first_name','last_name')).strip()
    if uid>0 and name:result[uid]=name
 except Exception:
  LOG.warning('APO VK display names unavailable')
 return result


# Official WellDungeon API v1 error identifiers and user-safe guidance.
# Never infer a precise cooldown or active target effect solely from CONDITIONS_NOT_MET.
WD_ERROR_GUIDE = {
 'INVALID_TOKEN': ('Токен отозван, неактивен или не найден.', 'Создайте новый WD-токен и подключите его заново.'),
 'FORBIDDEN_SCOPE': ('Недостаточно разрешений токена.', 'Перевыпустите токен с разрешениями для нужного действия.'),
 'UNKNOWN_METHOD': ('Такой метод WellDungeon API не существует.', 'Обратитесь к кодеру для проверки версии API.'),
 'VALIDATION_ERROR': ('Некорректные или отсутствующие параметры.', 'Проверьте команду и параметры запроса.'),
 'TARGET_NOT_FOUND': ('Игрок, предмет или эффект не найден.', 'Проверьте VK ID цели и данные эффекта.'),
 'INSUFFICIENT_VOICES': ('Для бафа не хватает голосов.', 'Пополните голоса исполнителя.'),
 'ON_COOLDOWN': ('Действие ещё на перезарядке.', 'Дождитесь окончания КД; точное время известно только из ответа WD.'),
 'CONDITIONS_NOT_MET': ('Условия применения не выполнены.', 'Проверьте уровень, класс и активные эффекты цели; точная причина зависит от текста WD.'),
 'INVENTORY_ERROR': ('Ошибка инвентаря.', 'Проверьте наличие предмета, место и ограничения передачи.'),
 'GUILD_PERMISSION_DENIED': ('Недостаточно гильдейских прав.', 'Проверьте ранг и разрешения на операции со складом.'),
 'INTERNAL_ERROR': ('Внутренняя ошибка сервера WellDungeon.', 'Попробуйте позже; при повторении сообщите кодеру.'),
 'UNDER_CONSTRUCTION': ('Метод WellDungeon временно недоступен.', 'Дождитесь включения метода разработчиками игры.'),
 'WRONG_IP': ('IP адрес бота отсутствует в белом списке токена.', 'Перевыпустите токен с подходящим белым списком IP.'),
 'TOO_MANY_REQUESTS': ('Превышен лимит запросов WellDungeon.', 'Уменьшите частоту запросов и попробуйте позже.'),
}


def _wd_error_parts(outcome):
 """Normalize documented API errors; preserve the detailed response when present."""
 if not isinstance(outcome,dict):
  return 'INVALID_RESPONSE', 'Некорректный ответ API', {}
 error=outcome.get('error') or {}
 if isinstance(error,dict):
  code=str(error.get('code') or 'ERROR').upper().strip()
  detail=error.get('message') or error.get('detail') or error.get('description') or outcome.get('message') or ''
  fields=error
 else:
  code=str(error or 'ERROR').upper().strip()
  detail=outcome.get('message') or ''
  fields={}
 return _safe_wd_error_text(code,100),_safe_wd_error_text(detail,650),fields


def _wd_error_report(outcome, include_hint=True):
 code, detail, fields=_wd_error_parts(outcome)
 title, advice=WD_ERROR_GUIDE.get(code,('Ошибка WellDungeon API.','Проверьте ответ игры и обратитесь к кодеру.'))
 parts=[f'{code} — {title}']
 if detail and detail.casefold() not in (code.casefold(),title.casefold()):
  parts.append('Ответ игры: '+detail)
 for key in ('cooldown_remaining','remaining_seconds','retry_after','seconds_left'):
  value=fields.get(key,outcome.get(key))
  if isinstance(value,(int,float)) and not isinstance(value,bool) and 0<=value<10**8:
   parts.append(f'{key}={int(value)}с')
 if include_hint:parts.append('Что делать: '+advice)
 return '\n'.join(parts)[:1450]


def _short_wd_failure(outcome):
 """Concise player-facing error; preserve the full WD response separately in the DB and logs."""
 code, detail, _fields = _wd_error_parts(outcome)
 # WD often wraps its concrete explanation in this boilerplate.
 detail = re.sub(r'^\s*Не удалось применить эффект\.\s*Сообщение\s*:\s*',
                 'Не удалось применить эффект. ', detail, flags=re.I)
 detail = re.sub(r'^\s*Сообщение\s*:\s*', '', detail, flags=re.I).strip()
 if detail:
  # The exact WD message is the most useful part, especially for target-effect cooldowns.
  return _safe_wd_error_text(detail, 600)
 title = WD_ERROR_GUIDE.get(code, ('Неизвестная ошибка WellDungeon.', ''))[0]
 return f'{code}: {title}'


def _safe_wd_error_text(value, limit=900):
 """Keep the WD error detail while removing credentials and control characters."""
 if value is None:return ''
 txt=str(value)
 txt=re.sub(r'wd1_[A-Za-z0-9_-]+','[WD-токен скрыт]',txt)
 txt=re.sub(r'(?i)(token\s*[=:]\s*)[^\s,}]+',r'\1[скрыт]',txt)
 txt=re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]',' ',txt)
 return txt[:limit]


def _wd_rejection(outcome):
 """Show exact API code, supplied WD message, and official error guidance."""
 return _wd_error_report(outcome)


def _last_failures(db,gid,worker_ids):
 """Last rejected job per worker, including target and failure time."""
 if not worker_ids:return {}
 placeholders=','.join('?' for _ in worker_ids)
 rows=db.execute(
  f"""SELECT worker,target,effect,error,updated,id
  FROM guild_buff_jobs WHERE guild_id=? AND worker IN ({placeholders})
  AND status IN ('failed','uncertain') ORDER BY updated DESC,id DESC LIMIT 300""",
  (gid,*worker_ids)).fetchall()
 result={}
 for r in rows:
  key=int(r['worker'])
  if key not in result:result[key]=dict(r)
 return result


def _observed_cooldown(entry):
 """Use a WD-reported cooldown duration from the last rejection, never guess one."""
 if not entry:return None
 detail=str(entry.get('error') or '')
 match=re.search(r'(?:cooldown_remaining|remaining_seconds|retry_after|seconds_left)=(\d+)с',detail,re.I)
 if not match:return None
 elapsed=max(0,int(time.time())-int(entry['updated']))
 left=max(0,int(match.group(1))-elapsed)
 if left==0:return None  # Another cause may now apply; don't assert readiness.
 if left>=3600:return f'{left//3600}ч {(left%3600)//60}м'
 if left>=60:return f'{left//60}м {left%60}с'
 return f'{left}с'


def _failure_brief(entry):
 if not entry:return ''
 error=_safe_wd_error_text(entry.get('error') or 'без пояснения',380)
 when=time.strftime('%d.%m %H:%M',time.localtime(int(entry['updated'])))
 return f'\n⚠ Последний отказ #{entry["id"]} ({when}), цель [id{entry["target"]}|игрок]: {error}'


def _job_log_lines(db,gid,limit=8):
 """Admin-visible recent attempts; no tokens or full account diagnostics."""
 rows=db.execute("""SELECT id,worker,target,effect,status,error,updated
  FROM guild_buff_jobs WHERE guild_id=? AND status IN ('failed','uncertain')
  ORDER BY updated DESC,id DESC LIMIT ?""",(gid,limit)).fetchall()
 if not rows:return '📋 Отказов по бафам ещё нет.'
 chunks=['📋 ПОСЛЕДНИЕ ОТКАЗЫ WELL DUNGEON']
 for r in rows:
  stamp=time.strftime('%d.%m %H:%M',time.localtime(int(r['updated'])))
  cause=_safe_wd_error_text(r['error'] or 'без пояснения',430)
  chunks.append(f'\n#{r["id"]} • {stamp} • {r["status"]}\n'
   f'Исполнитель: [id{r["worker"]}|VK] → Цель: [id{r["target"]}|VK]\n'
   f'Эффект: {r["effect"]}\nПричина: {cause}')
 return '\n'.join(chunks)[:3900]


def _character_level(info):
 """Read explicitly labelled character levels, never party or item levels."""
 keys={'level','characterlevel','playerlevel','lvl','уровень','ур','charlevel'}
 skip=('party','partner','target','enemy','pet','item','inventory','guild','effect','buff','skill','напарник','питомец','предмет')
 def norm(v):return re.sub(r'[\s_-]+','',str(v).casefold())
 def number(v):
  if isinstance(v,bool):return None
  if isinstance(v,dict):
   for k in ('value','current','number','text'):
    if k in v:
     n=number(v[k])
     if n:return n
   return None
  m=re.fullmatch(r'\s*(?:💀\s*)?(\d{1,5})\s*(?:💀|ур\.?)?\s*',str(v))
  return int(m.group(1)) if m and int(m.group(1))>0 else None
 queue=[info]
 for _ in range(500):
  if not queue:break
  obj=queue.pop(0)
  if isinstance(obj,dict):
   for k,v in obj.items():
    if norm(k) in keys:
     n=number(v)
     if n:return n
   if any(norm(obj.get(k,'')) in keys for k in ('name','title','label','key','field')):
    for k in ('value','text','content'):
     n=number(obj.get(k))
     if n:return n
   queue.extend(v for k,v in obj.items() if isinstance(v,(dict,list)) and not any(x in str(k).casefold() for x in skip))
  elif isinstance(obj,list):
   if len(obj)>=2 and norm(obj[0]) in keys:
    n=number(obj[1])
    if n:return n
   queue.extend(v for v in obj if isinstance(v,(dict,list)))
 return None


def _worker_display_info(token,role,force=False):
 """Cache successfully obtained WD executor data for 30 minutes."""
 key=__import__('hashlib').sha256(token.encode('utf-8')).hexdigest()
 now=time.monotonic()
 with PROFILE_CACHE_LOCK:
  item=PROFILE_CACHE.get(key)
  if not force and item and now-item[0]<item[2]:return item[1]
 # At most 2 concurrent refreshes. Start them 0.38s apart so this
 # command does not burst beyond the WD API's documented request limit.
 with _PROFILE_START_LOCK:
  delay=max(0.0, _PROFILE_LAST_START[0]+0.38-time.monotonic())
  if delay:time.sleep(delay)
  _PROFILE_LAST_START[0]=time.monotonic()
 info=_api('GetCharacterInfo',token)
 if _result_ok(info):
  race=_character_race(info)
  if role=='apo' and not race:
   LOG.warning('WD RACE UNKNOWN; GetCharacterInfo field paths only: %s',_race_schema_hints(info))
  result=(_class_display(info,role),_voices(info),_cooldown_display(info),race,_character_level(info))
  if race:
   import hashlib
   race_key=hashlib.sha256(token.encode('utf-8')).hexdigest()
   races=_character_races(info)
   with RACE_PROFILE_LOCK:
    RACE_PROFILE_CACHE[race_key]=(time.monotonic(),races,PROFILE_REFRESH_SECONDS if races else 60)
 else:
  result=(_class_display({},role),None,'нет данных',None,None)
  if force:return result
 with PROFILE_CACHE_LOCK:
  if len(PROFILE_CACHE)>250:PROFILE_CACHE.clear()
  PROFILE_CACHE[key]=(time.monotonic(),result,PROFILE_REFRESH_SECONDS if _result_ok(info) else 60)
 return result


def _workers_list(vk, rows, latest=None, cooldowns=None, voice_blocks=None, profile_db=None, profile_gid=None):
 """Display performers by class, with ring and cooldown tracked by the bot.

 A successful GetCharacterInfo and no recorded cooldown are not proof that
 a particular target can be buffed. Never fabricate a WD cooldown duration.
 """
 latest=latest or {}
 cooldowns=cooldowns or {}
 voice_blocks=voice_blocks or {}
 if not rows:return 'Исполнители ещё не подключены.'
 uids=tuple(sorted(int(r['uid']) for r in rows))
 with VK_DISPLAY_CACHE_LOCK:
  cached=VK_DISPLAY_CACHE.get(uids)
 if cached and time.monotonic()-cached[0]<180:
  names=cached[1]
 else:
  names=_vk_name_map(vk,uids)
  if names:
   with VK_DISPLAY_CACHE_LOCK:
    if len(VK_DISPLAY_CACHE)>100:VK_DISPLAY_CACHE.clear()
    VK_DISPLAY_CACHE[uids]=(time.monotonic(),names)
 # Fetch cached character info with bounded concurrency instead of
 # making one full network roundtrip per worker serially.
 unique={(str(r['token']),str(r['role'])) for r in rows if r['token']}
 with ThreadPoolExecutor(max_workers=2) as pool:
  futures={key:pool.submit(_worker_display_info,*key) for key in unique}
  profiles={key:future.result() for key,future in futures.items()}
 groups=[
  ('Апостол','🌟 АПОСТОЛЫ'),
  ('Воплощение света','✨ ВОПЛОЩЕНИЯ СВЕТА'),
  ('Чернокнижник','🌀 ЧЕРНОКНИЖНИКИ'),
  ('Крестоносец','🛡 КРЕСТОНОСЦЫ'),
  ('Паладин','☀ ПАЛАДИНЫ'),
  ('Жнец душ','☠ ЖНЕЦЫ ДУШ'),
  ('Повелитель мрака','🌑 ПОВЕЛИТЕЛИ МРАКА'),
  ('Дебафер','🌘 ДЕБАФЕРЫ'),
 ]
 verified_profiles={}
 for row in rows:
  if str(row['role'])=='apo':
   verified_profiles[int(row['uid'])]=_profile_snapshot(profile_db,profile_gid,int(row['uid'])) if profile_db is not None else ((),None,0)
 collected={name:[] for name,_ in groups}
 now=int(time.time())
 for row in rows:
  uid=int(row['uid'])
  name=names.get(uid,'Профиль')
  safe_name=str(name).replace('|',' ').replace(']',' ')[:65]
  role=str(row['role'])
  token=str(row['token'] or '')
  title,voices,api_cd,race,level=(profiles[(token,role)] if token else
                       (_class_display({},role),None,'нет данных',None,None))
  if role=='apo':
   saved_races,saved_voices,saved_at=verified_profiles.get(uid,((),None,0))
   effective=_effective_races(_parse_race_names(race),saved_races,saved_at)
   race=' / '.join(effective) if effective else None
   # Prefer fresh verified profile values if API omits voices.
   if voices is None and saved_voices is not None and time.time()-saved_at<PROFILE_REFRESH_SECONDS:voices=saved_voices
  remaining=max(0,int(cooldowns.get(uid,0))-now)
  if remaining:
   cd_text=_cooldown_wait_text(remaining)
   on_cd=True
  elif api_cd not in ('нет данных','готов'):
   cd_text=str(api_cd)
   on_cd=True
  else:
   # A checkmark means no cooldown is currently registered by this bot.
   # The API does not guarantee there is no hidden game-side cooldown.
   cd_text='✅'
   on_cd=False
  active=bool(row['active']) and bool(token)
  ready=active and voices is not None and voices>0 and not on_cd and int(voice_blocks.get(uid,0))<=now
  voice_text=str(voices) if voices is not None else 'нет данных'
  icon='💍' if bool(row['ring']) else '👤'
  name_link=f'[id{uid}|{safe_name}]'
  status=('🚫Не на смене' if not active else '🚫Пустой' if voices==0 else '⏳'+cd_text if on_cd else '⏳КД голосов' if int(voice_blocks.get(uid,0))>now else '❔Нет данных' if voices is None else '✅Готов')
  if role=='apo':
   extra,expires=_extra_race_snapshot(profile_db,profile_gid,uid,now) if profile_db is not None else (None,0)
   race_text=(race or 'расы неизвестны').replace(' / ','-')
   if extra:race_text+=f' + {extra} (доп.)'
   detail=f'{icon}{name_link} ({race_text}): {voice_text}'
   if not active:detail+=' | 🚫Не на смене'
   group='Апостол'
  elif role in ('pal','cross','light'):
   if level is None and profile_db is not None:
    try:
     saved_level=profile_db.execute('SELECT level FROM guild_buff_verified_levels WHERE guild_id=? AND uid=?',(profile_gid,uid)).fetchone()
     if saved_level:level=int(saved_level[0])
    except Exception:pass
   short=title.replace('Воплощение света','Воплощение')
   detail=f'👤{short} {name_link} ({level if level is not None else "?"}💀): {voice_text} 🗳 | {status}'
   group='Паладин'
  else:
   detail=f'👤{name_link}: {status}'
   group='Чернокнижник'
  collected.setdefault(group,[]).append((voices if voices is not None else -1,detail))
 out=[]
 for group,heading in [('Апостол','✨Голоса у апостолов:'),('Чернокнижник','🌀Чернокнижники:'),('Паладин','☀️Паладины:')]:
  performers=collected.get(group,[])
  if performers:out.append(heading+'\n'+'\n'.join(detail for _,detail in sorted(performers,key=lambda x:-x[0])))
 return '\n\n'.join(out)[:3900]


def _refresh_my_races(db,lock,gid,uid,send):
 with lock:
  row=db.execute('SELECT token,role FROM guild_buff_workers WHERE guild_id=? AND uid=?',(gid,uid)).fetchone()
 if not row or not row['token']:
  send('⛔ Команда доступна всем подключённым исполнителям.');return True
 _,voices,_,race,level=_worker_display_info(row['token'],str(row['role']),force=True)
 saved,_,stamp=_profile_snapshot(db,gid,uid)
 current=_effective_races(_parse_race_names(race),saved,stamp)
 if not current:send('⚠️ Постоянные расы не подтверждены. Вызови «Мой профиль» в ГИ-чате и повтори команду.'+(f' Уровень: {level}💀.' if level else ''));return True
 send(('✅ Расы обновлены: ' if len(current)==2 else '⚠️ Определена только одна раса. Вызови «Мой профиль» в ГИ-чате. Текущие данные: ')+' / '.join(current))
 return True


def _token_check(token,uid):
 info=_api('TokenInfo',token)
 if not _result_ok(info):
  return None,_validation_error(info,'TokenInfo')
 owner=info.get('user_vk_id')
 if owner is None or int(owner)!=uid:
  return None,'Нельзя подключать токен другого игрока: VK ID владельца не совпадает или неизвестен.'
 rights=set(info.get('rights') or [])
 if not {'social_effects_player_to_player','character_info'}.issubset(rights):
  return None,'Нужны права social_effects_player_to_player и character_info.'
 char=_api('GetCharacterInfo',token)
 if not _result_ok(char):
  return None,_validation_error(char,'GetCharacterInfo')
 role=_approved_role(char)
 if not role:
  return None,'Класс исполнителя не подтверждён: токен не подключён (проверь класс в GetCharacterInfo).'
 return role,None


def parse_orders(text):
 raw=text.lower().strip()
 s=raw.lstrip('/')
 m=re.fullmatch(r'баф\s+([^\s]+).*',s)
 if m:
  codes=[]
  # Honor first four *letters* and optional + ring preference.
  payload=m.group(1).replace('+','')[:4]
  for ch in payload:
   if ch in EFFECTS:codes.append(ch)
  # Race first within the same order, preserving relative order otherwise.
  return sorted(codes,key=lambda c:0 if c in RACE_CODES else 1)
 m=re.fullmatch(r'дбаф\s+([нбд]).*',s)
 if m:return ['д'+m.group(1)]
 if raw in ('/свет','/чистка','/огонь'):
  return [s]
 m=re.fullmatch(r'респ\s+(\d{1,5})',s)
 if m:return ['респ:'+m.group(1)]
 return []


def _price(db,gid,code):
 key='респ' if code.startswith('респ:') else code
 row=db.execute("SELECT price FROM guild_buff_prices WHERE guild_id=? AND code=? AND unit='gold'",(gid,key)).fetchone()
 if not row:return 0
 if key=='респ':return int(row['price'])*int(code.split(':')[1])
 return int(row['price'])


def _shards_display(gold,rate):
 if rate<=0:return 'курс не установлен'
 value=Decimal(str(gold))*Decimal(100)/Decimal(rate)
 return f'{value.quantize(Decimal("0.01"), rounding=ROUND_CEILING):.2f}💎'


def _prices_text(rows,rate):
 lines=['💰 ЦЕНЫ БАФОВ ГИЛЬДИИ', '🌕 Золото / 💎 Осколки']
 for row in rows:
  price=int(row['price'])
  lines.append(f'• {_label(row["code"])} — {price:,} 🌕 / {_shards_display(price,rate)}')
 return '\n'.join(lines)


def _label(code):
 key='респ' if code.startswith('респ:') else code
 label=EFFECTS[key][1]
 return label+(' '+code.split(':')[1]+' ур.' if key=='респ' and ':' in code else '')


def _worker(db,gid,code,ring_requested=False,ring_deadline=0,target=None,now=None,allowed_uids=None):
 """Select an eligible worker, excluding known cooldowns. Never retry a blocked worker early."""
 now=int(time.time()) if now is None else int(now)
 key='респ' if code.startswith('респ:') else code
 role=EFFECTS[key][2]
 if key=='свет':allowed=('light',)
 elif key in ('огонь','респ'):allowed=('cross',)
 elif key=='чистка':allowed=('pal','light','cross')
 else:allowed=(role,)
 if target is not None:
  target_until=db.execute(
   'SELECT ready_at FROM guild_buff_cooldowns WHERE guild_id=? AND scope="target" AND actor_id=?',
   (gid,int(target))).fetchone()
  if target_until and int(target_until[0])>now:return None
 placeholders=','.join('?' for _ in allowed)
 # Pick the eligible apostle with the oldest *last assigned job*, not the
 # oldest updated timestamp. updated has one-second precision and often ties
 # for fast batches ("баф азум"), causing the same VK ID to win repeatedly.
 # Job ids are strictly ordered even when requests arrive within one second.
 clause=(f'SELECT w.* FROM guild_buff_workers AS w WHERE w.guild_id=? '
         f'AND w.active=1 AND w.token!="" AND w.role IN ({placeholders}) '
         f'AND NOT EXISTS (SELECT 1 FROM guild_buff_cooldowns AS c '
         f' WHERE c.guild_id=w.guild_id AND c.scope="worker" '
         f' AND c.actor_id=w.uid AND c.ready_at>?)'
         f' AND NOT EXISTS (SELECT 1 FROM guild_buff_voice_blocks AS b '
         f' WHERE b.guild_id=w.guild_id AND b.uid=w.uid AND b.ready_at>?)')
 args=(gid,*allowed,now,now)
 if allowed_uids is not None:
  if not allowed_uids:return None
  clause+=' AND w.uid IN ('+','.join('?' for _ in allowed_uids)+')'
  args=(*args,*sorted(allowed_uids))
 rotation_order=(' ORDER BY COALESCE((SELECT MAX(j.id) FROM guild_buff_jobs AS j '
                 ' WHERE j.guild_id=w.guild_id AND j.worker=w.uid),0) ASC, '
                 'w.uid ASC LIMIT 1')
 if ring_requested and now<ring_deadline:
  row=db.execute(clause+' AND w.ring=1'+rotation_order,args).fetchone()
  if row:return row
  # While the ring priority window is active, wait for ring performers.
  return None
 return db.execute(clause+' ORDER BY '
       'COALESCE((SELECT MAX(j.id) FROM guild_buff_jobs AS j '
       'WHERE j.guild_id=w.guild_id AND j.worker=w.uid),0) ASC, '
       'w.uid ASC LIMIT 1',args).fetchone()


def _race_target_conflict(outcome):
 """Recognize a race-effect conflict at the TARGET, not worker cooldown.

 Retrying with a different apostle cannot remove an existing racial
 blessing or change the target's innate races. WD is authoritative here.
 """
 code, detail, _=_wd_error_parts(outcome)
 if code!='CONDITIONS_NOT_MET':return None
 t=detail.casefold().replace('ё','е')
 if ('расов' in t and ('уже наложен' in t or 'уже действует' in t)):
  return 'На цели уже действует другое расовое благословение.'
 if ('раса' in t or 'расы' in t) and ('уже имеющ' in t or 'уже есть' in t):
  return 'У цели уже есть эта раса; повторный расовый баф не требуется.'
 return None


def _cooldown_details(outcome):
 """Only treat a rejection as cooldown if the API says so explicitly.
 Returns (scope, seconds, message), or None. Unknown duration -> conservative
 60 s retry, NOT a claim that the actual game cooldown is 60 s.
 """
 code, detail, fields=_wd_error_parts(outcome)
 text=detail.casefold()
 cooldown_words=('кд','кулдаун','перезаряд','отката','осталось ждать',
                 'оставшееся время','после предыдущего','через определенное время',
                 'через определённое время','cooldown','следующ')
 if code!='ON_COOLDOWN' and not (code=='CONDITIONS_NOT_MET' and any(x in text for x in cooldown_words)):
  return None
 seconds=None
 for field in ('cooldown_remaining','remaining_seconds','retry_after','seconds_left','remaining','cooldown'):
  value=fields.get(field,outcome.get(field))
  if isinstance(value,(int,float)) and not isinstance(value,bool) and 0<=value<86400:
   seconds=int(math.ceil(value));break
 if seconds is None:
  mins=re.search(r'(\d+)\s*(?:мин(?:ут[аы]?)?|min(?:utes?)?)',text)
  secs=re.search(r'(\d+)\s*(?:сек(?:унд[аы]?)?|с\b|sec(?:onds?)?)',text)
  if mins or secs:seconds=(int(mins.group(1))*60 if mins else 0)+(int(secs.group(1)) if secs else 0)
 if seconds is None:
  m=re.search(r'(?:через|осталось|wait|after)\s*(\d+)\s*(?:s|seconds?)\b',text)
  if m:seconds=int(m.group(1))
 # A target-only cooldown often appears as 'social effects after the previous one'.
 # A bare ON_COOLDOWN is treated as the current worker cooldown, allowing others to work.
 target_specific=(
  any(x in text for x in ('цель уже','цель получала','цель уже получала','на игрока','игрок уже',
                         'социальные эффекты можно накладывать только через',
                         'социальные эффекты можно накладывать только после',
                         'эффекты можно накладывать только через',
                         'после предыдущего'))
 )
 scope='target' if target_specific else 'worker'
 wait=max(1,min(86400,60 if seconds is None else seconds))
 return scope,wait,detail


def _cooldown_wait_text(wait):
 if wait>=3600:return f'{wait//3600} ч {(wait%3600)//60} мин'
 if wait>=60:return f'{wait//60} мин {wait%60} сек'
 return f'{wait} сек'


def _result_ok(x):
 return x.get('result') is True or x.get('result')==1


def _err(x):
 e=x.get('error') or 'неизвестная ошибка'
 return _wd_rejection(x)


def _restore_unpaid_coder_orders(db,gid,uid):
 """One-off, idempotent backfill for successful coder-funded (free) orders.

 Old queue code credited zero gold when the BUYER was the coder even when
 the actual executor was an ordinary worker. Work only from saved successful
 job records and a per-job audit key. Must be called under database lock.
 """
 if int(uid) in CODER_IDS or not CODER_IDS:
  return 0,0
 coder_ids=sorted(int(i) for i in CODER_IDS)
 placeholders=','.join('?' for _ in coder_ids)
 rows=db.execute(f"""SELECT j.id,j.price FROM guild_buff_jobs j
   LEFT JOIN guild_buff_salary_audit a ON a.job_id=j.id
   WHERE j.guild_id=? AND j.worker=? AND j.status='done'
    AND j.buyer IN ({placeholders}) AND a.job_id IS NULL""",
   (int(gid),int(uid),*coder_ids)).fetchall()
 amount=0
 count=0
 for row in rows:
  job_id=int(row['id'])
  price=max(0,int(row['price']))
  inserted=db.execute("""INSERT OR IGNORE INTO guild_buff_salary_audit
    (job_id,guild_id,worker,gold,reason,recorded_at)
    VALUES(?,?,?,?,?,?)""",
    (job_id,int(gid),int(uid),price,'legacy_coder_order_backfill',int(time.time()))).rowcount
  if inserted:
   amount+=price;count+=1
 if amount:
  db.execute("""UPDATE guild_buff_workers
    SET reserve=reserve+?,earned_total=earned_total+?
    WHERE guild_id=? AND uid=?""",(amount,amount,int(gid),int(uid)))
 if count:db.commit()
 return count,amount


def _missing_apostle_voices(outcome):
 """Detect documented insufficient-voice codes and WD's specific ancient voice text.

 Never interpret generic CONDITIONS_NOT_MET as a voice error unless the server
 explicitly mentions voice currency. Mutating API calls are not retried blindly.
 """
 code, detail, _=_wd_error_parts(outcome)
 if code=='INSUFFICIENT_VOICES':return True
 text=detail.casefold().replace('ё','е')
 return code=='CONDITIONS_NOT_MET' and any(x in text for x in (
  'голос древних', 'голоса древних', 'голосов древних',
  'не хватает голос', 'недостаточно голос', 'голоса закончились',
  'нет голосов'))


def _batch_complete_message(db, job, now):
 """One completion announcement per batch, even across restarts/retries."""
 try:batch_id=job['batch_id']
 except (KeyError,IndexError):batch_id=None
 if not batch_id:return None
 rows=db.execute('SELECT status FROM guild_buff_jobs WHERE batch_id=?',(batch_id,)).fetchall()
 if not rows or any(r['status'] in ('queued','processing','uncertain') for r in rows):return None
 done=sum(r['status']=='done' for r in rows)
 if done<=0:return None
 inserted=db.execute('INSERT OR IGNORE INTO guild_buff_batch_notices(batch_id,created_at) VALUES(?,?)',(batch_id,now)).rowcount
 if not inserted:return None
 try:target_name=str(job['target_name'] or '').replace('|',' ').replace(']',' ').replace('\n',' ').strip()
 except (KeyError,IndexError):target_name=''
 target_name=target_name[:85] or 'получателю'
 target=int(job['target'])
 return f'✅ Бафы применены к [id{target}|{target_name}].' if done==len(rows) else f'✅ Бафы применены к [id{target}|{target_name}]: {done} из {len(rows)}.'

BUFF_ORDER_TTL_SECONDS = 10 * 60


def expire_stale_buff_jobs(db, lock, gid, send=None, now=None):
 """Expire after ten minutes and refund once, including legacy unverified jobs.

 A network timeout does not prove a buff failed. We nonetheless refund on
 expiry according to the guild's explicit policy, without retrying the effect.
 The terminal *_refunded status is the idempotency marker.
 """
 now=int(time.time() if now is None else now)
 notices=[]
 with lock:
  rows=db.execute("""SELECT * FROM guild_buff_jobs
      WHERE guild_id=? AND ((status IN ('queued','uncertain') AND created<=?)
      OR status='expired_unverified') ORDER BY id""",
      (gid,now-BUFF_ORDER_TTL_SECONDS)).fetchall()
  for job in rows:
   old=job['status']
   status='expired' if old=='queued' else 'expired_unverified_refunded'
   changed=db.execute("""UPDATE guild_buff_jobs SET status=?,updated=?,error=COALESCE(error,?)
      WHERE id=? AND status=?""",(status,now,'Истекло 10 минут',job['id'],old)).rowcount
   if not changed:continue
   receipt=(_refund_gold(db,gid,int(job['buyer']),job['price'])
            if int(job['buyer']) not in CODER_IDS else 'Заказ Кодера без оплаты.')
   notices.append(f'⌛ Баф №{job["id"]} убран из очереди. '+
                  (receipt or 'Оплата возвращена.')+
                  (' ⚠️ WellDungeon не подтвердил результат; эффект мог примениться.'
                   if old!='queued' else ''))
  db.commit()
 if send:
  for msg in notices:
   try:send(msg)
   except Exception:LOG.exception('BUFF stale-order notice failed guild=%s',gid)
 return len(notices)


def process_queue(db,lock,gid,send):
 """Process jobs once ready; cooldowns keep payment reserved and jobs queued.

 Network-uncertain mutating API calls are never automatically repeated.
 """
 with WORK_LOCKS_GUARD:
  work_lock=WORK_LOCKS.setdefault(gid,threading.Lock())
 if not work_lock.acquire(False):return
 try:
  expire_stale_buff_jobs(db,lock,gid,send)
  while True:
   # Snapshot the necessary tokens, then check racial classes OUTSIDE sqlite
   # lock. API requests can take seconds and must never block banking commands.
   with lock:
    now=int(time.time())
    candidates=db.execute('''SELECT * FROM guild_buff_jobs WHERE guild_id=? AND status="queued"
       AND next_attempt_at<=? ORDER BY created,
       CASE WHEN code IN ('г','м','э','д','ч','н','о') THEN 0 ELSE 1 END, id
       LIMIT 100''' ,(gid,now)).fetchall()
    apostles=db.execute("""SELECT uid,token FROM guild_buff_workers
       WHERE guild_id=? AND active=1 AND token!="" AND role='apo'""" ,(gid,)).fetchall() if any(j['code'] in RACE_CODES for j in candidates) else []
   if not candidates:break
   verified_races={}
   verified_times={}
   temporary_races={}
   for apostle in apostles:
    uid=int(apostle['uid'])
    saved,_,saved_at= _profile_snapshot(db,gid,uid)
    if saved:
     verified_races[uid]=saved
     verified_times[uid]=saved_at
    extra,_=_extra_race_snapshot(db,gid,uid)
    if extra:temporary_races[uid]=extra
   race_choices={}
   for code in {j['code'] for j in candidates if j['code'] in RACE_CODES}:
    race_choices[code]=_race_workers_available(apostles,code,verified_races,temporary_races,verified_times)
   with lock:
    job=None;worker=None;no_race=None
    now=int(time.time())
    for candidate in candidates:
     # The race buff must finish before the other effects of its batch.
     if candidate['code'] not in RACE_CODES:
      prior=db.execute('''SELECT 1 FROM guild_buff_jobs WHERE guild_id=?
        AND buyer=? AND target=? AND created=? AND code IN ('г','м','э','д','ч','н','о')
        AND (status IN ('processing','uncertain') OR (status='queued' AND next_attempt_at<=?)) LIMIT 1''',
        (gid,candidate['buyer'],candidate['target'],candidate['created'],now)).fetchone()
      if prior:continue
     allowed=None
     if candidate['code'] in RACE_CODES:
      matched,unknown=race_choices[candidate['code']]
      if not matched:
       if unknown:
        # Network/data uncertainty: retain payment, retry in one minute.
        db.execute("""UPDATE guild_buff_jobs SET next_attempt_at=?,updated=?,error='RACE_UNKNOWN'
           WHERE id=? AND status='queued'""" ,(now+60,now,candidate['id']))
       else:
        no_race=candidate
        break
       continue
      allowed=matched
     candidate_worker=_worker(db,gid,candidate['code'],candidate['ring_requested'],
                              candidate['ring_deadline'],candidate['target'],now,
                              allowed_uids=allowed)
     if candidate_worker:
      job,worker=candidate,candidate_worker
      break
    if no_race is not None:
     # Confirmed lack of an appropriate apostle: fail ONLY this race job.
     # No API mutation is attempted; a non-free order is refunded exactly once.
     changed=db.execute("""UPDATE guild_buff_jobs
        SET status='failed',error=?,updated=? WHERE id=? AND status='queued'""" ,
        ('NO_RACE_PERFORMER',now,no_race['id'])).rowcount
     receipt=(_refund_gold(db,gid,no_race['buyer'],no_race['price'])
              if changed and no_race['buyer'] not in CODER_IDS else '')
     completion=_batch_complete_message(db,no_race,now) if changed else None
     db.commit()
     if changed:
      msg=(f'❌ Нет Апостола нужной расы '
           f'({RACE_CODES[no_race["code"]]}) на смене. '
           'Расовый баф не выполнен.'
           + ('\n'+receipt if receipt else ''))
      try:send(msg)
      except Exception:LOG.exception('BUFF SEND race missing job=%s',no_race['id'])
     if completion:
      try:send(completion)
      except Exception:LOG.exception('BUFF SEND race completion failed')
     continue
    if job is None:
     db.commit()
     break
    updated=db.execute('UPDATE guild_buff_jobs SET status="processing",worker=?,updated=? '
                       'WHERE id=? AND status="queued"',(worker['uid'],now,job['id'])).rowcount
    if not updated:continue
    db.execute('UPDATE guild_buff_workers SET updated=? WHERE guild_id=? AND uid=?',
               (now,gid,worker['uid']))
    db.commit()
   outcome=_api('ApplySocialEffectToPlayer',worker['token'],
                {'player_id':int(job['target']),'type':job['effect']},mutating=True)
   now=int(time.time())
   if not _result_ok(outcome):
    LOG.warning('BUFF WD rejected guild=%s job=%s worker=%s target=%s effect=%s result=%s',
      gid,job['id'],worker['uid'],job['target'],job['effect'],
      _safe_wd_error_text(json.dumps({k:v for k,v in outcome.items() if k not in ('token','authorization')},ensure_ascii=False,default=str),1800))
   if _result_ok(outcome):
    import hashlib
    cache_key=hashlib.sha256(str(worker['token']).encode('utf-8')).hexdigest()
    with PROFILE_CACHE_LOCK:
     PROFILE_CACHE.pop(cache_key,None)
   with lock:
    if _result_ok(outcome):
     wage=0 if worker['uid'] in CODER_IDS else int(job['price'])
     db.execute('UPDATE guild_buff_workers SET reserve=reserve+?,earned_total=earned_total+? '
                'WHERE guild_id=? AND uid=?',(wage,wage,gid,worker['uid']))
     # Mark successful coder orders as already credited, so the historical
     # backfill never re-adds them after a restart.
     if job['buyer'] in CODER_IDS:
      db.execute('''INSERT OR IGNORE INTO guild_buff_salary_audit
         (job_id,guild_id,worker,gold,reason,recorded_at)
         VALUES(?,?,?,?,?,?)''',
         (job['id'],gid,worker['uid'],wage,'success',now))
     db.execute('UPDATE guild_buff_workers SET last_used=? WHERE guild_id=? AND uid=?',
                (now,gid,worker['uid']))
     db.execute('INSERT OR IGNORE INTO guild_buff_settings(guild_id) VALUES(?)',(gid,))
     db.execute('UPDATE guild_buff_jobs SET status="done",updated=?,error=NULL WHERE id=?',(now,job['id']))
     msg=None if job['batch_id'] else f'✅ Баф применён к [id{int(job["target"])}|получателю].'
    elif outcome.get('_uncertain'):
     db.execute('UPDATE guild_buff_jobs SET status="uncertain",error=?,updated=? WHERE id=?',
                (_err(outcome),now,job['id']))
     # Avoid one identical warning for every effect in the same order batch.
     already=db.execute('''SELECT 1 FROM guild_buff_jobs
       WHERE guild_id=? AND batch_id=? AND id<>? AND status='uncertain'
       LIMIT 1''',(gid,job['batch_id'],job['id'])).fetchone() if job['batch_id'] else None
     msg=(None if already else
       '⚠️ WellDungeon не подтвердил ответ на баф. Автоповтор отключён. '
       'Заявка исчезнет из очереди через 10 минут; проверь игровой журнал. '
       'Оплата удержана до сверки.')
    elif job['code'] in ('а','з','у','г','м','э','д','ч','н','о') and _missing_apostle_voices(outcome):
     # Worker has insufficient Voices of the Ancients: another apostle may
     # complete this exact order. Keep payment reserved; do not mark failed.
     # Block this specific worker briefly to avoid immediately selecting them
     # again (and hammering WD) while their voice count remains stale.
     retry_at=now+90
     db.execute('''INSERT INTO guild_buff_voice_blocks(guild_id,uid,ready_at,reason)
       VALUES (?,?,?,?) ON CONFLICT(guild_id,uid) DO UPDATE SET
       ready_at=excluded.ready_at,reason=excluded.reason''',
       (gid,int(worker['uid']),retry_at,_safe_wd_error_text(_err(outcome),350)))
     # Clear cached voice count so /апо голоса refreshes from WD.
     import hashlib
     token_key=hashlib.sha256(str(worker['token']).encode('utf-8')).hexdigest()
     with PROFILE_CACHE_LOCK:
      PROFILE_CACHE.pop(token_key,None)
     alternative=_worker(db,gid,job['code'],job['ring_requested'],
                         job['ring_deadline'],job['target'],now)
     next_attempt=now if alternative else retry_at
     db.execute('''UPDATE guild_buff_jobs SET status='queued',worker=NULL,
       next_attempt_at=?,error=?,updated=? WHERE id=?''',
       (next_attempt,_err(outcome),now,job['id']))
     # Internal reassignment is silent: the buyer only sees the original
     # queue and cost receipt, not implementation details.
     msg=None
    elif (cooldown:=_cooldown_details(outcome)) is not None:
     scope,wait,reason=cooldown
     actor_id=int(job['target']) if scope=='target' else int(worker['uid'])
     ready_at=now+wait+2  # small buffer against server clock/rounding
     db.execute('''INSERT INTO guild_buff_cooldowns(guild_id,scope,actor_id,ready_at,reason)
       VALUES (?,?,?,?,?) ON CONFLICT(guild_id,scope,actor_id) DO UPDATE SET
       ready_at=MAX(ready_at,excluded.ready_at),reason=excluded.reason''',
       (gid,scope,actor_id,ready_at,_safe_wd_error_text(reason,500)))
     # Worker cooldown: other workers may handle this same job immediately.
     # Target cooldown: wait for that target's WD timer; no other performer can bypass it.
     next_attempt=ready_at if scope=='target' else now
     db.execute('UPDATE guild_buff_jobs SET status="queued",worker=NULL,next_attempt_at=?,error=?,updated=? WHERE id=?',
                (next_attempt,_err(outcome),now,job['id']))
     if scope=='target':
      msg=(f'⏳ Расовый баф или другой эффект ожидает КД цели: {_cooldown_wait_text(wait)}. '
           f'Заказ остаётся в очереди, оплата сохранена.')
     else:
      msg=(f'⏳ Исполнитель на КД ({_cooldown_wait_text(wait)}). '
           f'Ищем другого свободного; если никого нет — ожидаем. Оплата сохранена.')
    else:
     # A known race conflict is FINAL for this effect. Another apostle
     # cannot override an existing race blessing on the target.
     conflict=_race_target_conflict(outcome) if job['code'] in RACE_CODES else None
     receipt=(_refund_gold(db,gid,job['buyer'],job['price'])
              if job['buyer'] not in CODER_IDS else '')
     db.execute('UPDATE guild_buff_jobs SET status="failed",error=?,updated=? WHERE id=?',
                (_err(outcome),now,job['id']))
     reason=conflict or _short_wd_failure(outcome)
     msg=f'❌ Баф не выполнен.\n{reason}'
     if receipt:msg+='\n'+receipt
    completion=_batch_complete_message(db,job,now)
    db.commit()
   if msg:
    try:send(msg)
    except Exception:LOG.exception('BUFF SEND failed job=%s',job['id'])
   if completion:
    try:send(completion)
    except Exception:LOG.exception('BUFF SEND completion failed job=%s',job['id'])
 finally:work_lock.release()


def _queue_text(db,gid):
 """Display persisted cooldown wait without exposing worker tokens."""
 now=int(time.time())
 rows=db.execute('SELECT id,code,status,target,next_attempt_at,error FROM guild_buff_jobs '
                 'WHERE guild_id=? AND status IN ("queued","processing","uncertain") '
                 'ORDER BY id LIMIT 15',(gid,)).fetchall()
 if not rows:return 'Очередь пуста.'
 lines=['⌛ Очередь:']
 for row in rows:
  status=row['status']
  if status=='queued':
   until=int(row['next_attempt_at'] or 0)
   target_cd=db.execute('SELECT ready_at FROM guild_buff_cooldowns WHERE guild_id=? AND scope="target" AND actor_id=?',
                        (gid,int(row['target']))).fetchone()
   if target_cd:until=max(until,int(target_cd[0]))
   if row['error']=='RACE_UNKNOWN':
    status='⏳ Раса Апостолов не подтверждена через WellDungeon; проверка повторится'
   elif until>now:status='⏳ КД: '+_cooldown_wait_text(until-now)
   else:
    worker=_worker(db,gid,row['code'],target=row['target'],now=now)
    status='⌛ ожидание свободного исполнителя' if not worker else '⌛ ожидает выполнения'
  elif status=='processing':status='🔄 выполняется'
  elif status=='uncertain':status='⚠ нужна проверка ГМ'
  lines.append(f'#{row["id"]} {_label(row["code"])} — {status}')
 return '\n'.join(lines)


def _launch(db,lock,gid,send):
 threading.Thread(target=process_queue,args=(db,lock,gid,send),daemon=True,name='GuildBuffQueue').start()


def _refresh_executor_profiles(db,lock):
 """Read-only periodic refresh for all registered buff performers.

 Network calls happen without the shared database lock; requests obey
 the existing WellDungeon rate limiter. No messages are posted to chat.
 """
 with lock:
  rows=db.execute('SELECT DISTINCT token,role FROM guild_buff_workers '
                  'WHERE token!="" AND active=1').fetchall()
 unique={(str(row['token']),str(row['role'])) for row in rows if row['token']}
 # Two concurrent requests max; global WD request throttle remains active.
 with ThreadPoolExecutor(max_workers=2) as pool:
  futures=[pool.submit(_worker_display_info,token,role) for token,role in unique]
  for future in futures:
   try:future.result()
   except Exception:LOG.exception('WD background executor profile refresh failed')


def monitor_loop(db,lock,guilds,send_to_guild):
 """Resumes pending jobs and expires idle tokens."""
 last_cleanup=0
 last_profiles_refresh=0
 refresh_thread=None
 while True:
  try:
   if time.time()-last_profiles_refresh >= PROFILE_REFRESH_SECONDS:
    last_profiles_refresh=time.time()
    # Never block the dispatcher or ordinary user commands on WD.
    if refresh_thread is None or not refresh_thread.is_alive():
     refresh_thread=threading.Thread(target=_refresh_executor_profiles,args=(db,lock),
       daemon=True,name='GuildBuffProfilesRefresh')
     refresh_thread.start()
   if time.time()-last_cleanup >= 1800:
    removed=cleanup_inactive_tokens(db,lock)
    if removed:LOG.info('Expired inactive WD credentials: %s',removed)
    last_cleanup=time.time()
   for row in guilds():
    gid=int(row['id']);peer=int(row['chat_peer'])
    expire_stale_buff_jobs(db,lock,gid,lambda msg,p=peer:send_to_guild(p,msg))
    with lock:
     pending=db.execute('SELECT 1 FROM guild_buff_jobs WHERE guild_id=? AND status="queued" LIMIT 1',(gid,)).fetchone()
    if pending:
     _launch(db,lock,gid,lambda message,p=peer:send_to_guild(p,message))
  except Exception:
   LOG.exception('Guild buff dispatcher loop failed')
  time.sleep(30)


TOKEN_GUIDE=(
 '🔐 ПОДКЛЮЧЕНИЕ ТОКЕНА КОЛОДЦА\n\n'
 '1️⃣ Открой https://welldungeon.online и войди в аккаунт.\n'
 '2️⃣ Перейди в Журнал → API → Создать новый токен.\n'
 '3️⃣ Выбери права «Информация по персонажу» (character_info) и «Наложение социальных эффектов» (social_effects_player_to_player).\n'
 '4️⃣ Создай токен и скопируй полностью (wd1_...).\n'
 '5️⃣ Отправь его отдельным сообщением именно в этот личный диалог с кодером.\n'
 '6️⃣ После проверки зайди в ГИ-чат и напиши /апо хочу на цепь.\n'
 '   Либо ГМ/кодер подключит тебя: /апо добавить ответом на сообщение, по ссылке VK или VK ID.\n\n'
 '⚠️ Не публикуй токен в общем чате.\n'
 '⌛ Через 30 дней без успешных бафов токен удаляется.'
)


def cleanup_inactive_tokens(db,lock,now=None):
 # Delete only idle secrets; preserve earnings and history.
 now=int(time.time() if now is None else now)
 with lock:
  changed=db.execute("UPDATE guild_buff_workers SET token='',active=0,ring=0,updated=? WHERE token!='' AND COALESCE(NULLIF(last_used,0),updated)<=?",(now,now-30*86400)).rowcount
  db.commit()
 return changed


def activate_verified(db,lock,gid,uid):
 """Activate an existing personal token only if WellDungeon verifies it now."""
 cleanup_inactive_tokens(db,lock)
 with lock:
  row=db.execute('SELECT token FROM guild_buff_workers WHERE guild_id=? AND uid=?',(int(gid),int(uid))).fetchone()
 token=(row['token'] if row else '') or ''
 if not token:
  return False
 role,error=_token_check(token,int(uid))
 if error:
  LOG.warning('Existing buff credential invalid guild=%s uid=%s: %s',gid,uid,error)
  return False
 now=int(time.time())
 with lock:
  db.execute('UPDATE guild_buff_workers SET active=1,role=?,updated=? WHERE guild_id=? AND uid=? AND token=?',
             (role,now,int(gid),int(uid),token))
  db.commit()
 return True


def activate_existing_warehouse_token(db,lock,gid,uid):
 """Connect to buffs using an existing credential or the SAME token as warehouse.

 A token is only attached to the VK owner returned by TokenInfo, after checking
 buff rights and the character role. Neither the warehouse token nor the .env
 file is modified. Token is never included in a chat response or a log.
 """
 if activate_verified(db,lock,gid,uid):
  return True,'personal'
 if int(uid) not in CODER_IDS:
  return False,'Личный WD-токен не подключён. Для автобафов отправь свой токен кодеру в ЛС.'
 try:
  # Use exactly the resolver that performs warehouse delivery, not GB bot data.
  import guild_warehouse_orders
  with lock:
   count=int(db.execute('SELECT COUNT(*) FROM guilds').fetchone()[0])
  token=guild_warehouse_orders.resolve_token(int(gid),count)
 except Exception:
  LOG.exception('Could not resolve warehouse credential for guild=%s',gid)
  return False,'Не удалось получить токен склада из настроек гильдии.'
 if not token:
  return False,('Токен склада не найден. Проверь WD_GUILD_TOKEN_'+str(gid)+
                ' или WD_TOKEN (если гильдия одна) в .env.')
 role,error=_token_check(token,int(uid))
 if error:
  LOG.info('Warehouse credential rejected for guild=%s uid=%s (validation failed)',gid,uid)
  return False,'Личный WD-токен не подтверждён. Отправь свой токен кодеру в ЛС.'
 now=int(time.time())
 with lock:
  # Keep worker earnings, ring and job history: update credential fields only.
  db.execute("""INSERT INTO guild_buff_workers(guild_id,uid,token,role,active,updated,last_used)
                VALUES(?,?,?,?,1,?,?)
                ON CONFLICT(guild_id,uid) DO UPDATE SET
                  token=excluded.token,role=excluded.role,
                  active=1,updated=excluded.updated""",
             (int(gid),int(uid),token,role,now,now))
  db.commit()
 return True,'warehouse'


def _apo_target(vk, message, arguments):
 """Resolve target from a reply, VK id, VK mention or VK profile URL."""
 args=(arguments or '').strip()
 reply=message.get('reply_message') or {}
 if not args:
  try:
   reply_uid=int(reply.get('from_id') or 0)
   return (reply_uid,None) if reply_uid>0 else (None,'Ответь на сообщение игрока или укажи ссылку VK / VK ID.')
  except (TypeError,ValueError):
   return None,'Не удалось определить автора сообщения.'
 # Accept bare numeric VK ID, VK id123, VK markdown mention and official VK URLs.
 if re.fullmatch(r'\d{1,15}',args):return int(args),None
 m=re.fullmatch(r'(?:id)(\d{1,15})',args,re.I)
 if m:return int(m.group(1)),None
 m=re.fullmatch(r'\[id(\d{1,15})\|[^\]\n]+\]',args,re.I)
 if m:return int(m.group(1)),None
 m=re.fullmatch(r'(?:https?://)?(?:www\.|m\.)?(?:vk\.com|vkontakte\.ru)/(?:@)?([A-Za-z0-9_.]+)(?:/)?(?:\?.*)?',args,re.I)
 if not m:return None,'Укажи ссылку vk.com/id123, vk.com/username, VK ID или ответь на сообщение.'
 screen=m.group(1)
 direct=re.fullmatch(r'id(\d{1,15})',screen,re.I)
 if direct:return int(direct.group(1)),None
 try:
  result=vk.utils.resolveScreenName(screen_name=screen)
  if result and result.get('type')=='user' and int(result.get('object_id') or 0)>0:
   return int(result['object_id']),None
  return None,'Ссылка не ведёт на профиль пользователя VK.'
 except Exception:
  return None,'Не удалось определить VK ID по ссылке. Попробуй ссылку vk.com/id123.'


def chat(vk,m,g,db,lock,send,has,member,wd_token,coder_ids=None):
 """Public guild commands. No token handling in a public chat."""
 global CODER_IDS
 CODER_IDS=set(coder_ids or ())
 text=(m.get('text') or '').strip(); low=text.casefold();uid=int(m['from_id']);gid=int(g['id']);peer=int(m['peer_id'])
 # A mistakenly posted token is checked only for its actual VK owner. Never quote it.
 # Attempt to delete the exposed message for everyone (VK may reject this).
 if re.fullmatch(r'wd1_[A-Za-z0-9_\-]{20,}',text):
  try:
   message_id=int(m.get('id') or 0)
   if message_id:
    vk.messages.delete(message_ids=message_id,delete_for_all=1)
  except Exception:
   LOG.warning('Could not delete a public WD token guild=%s uid=%s; user should revoke the exposed token',gid,uid)
  send('⚠️ WD-токен был опубликован в общем чате. Даже если бот удалил сообщение, перевыпусти токен после подключения.')
  register_private_token(text,uid,g,db,lock,send,member,coder_ids=coder_ids,activate=True)
  return True
 if low in ('/токен колодца','токен колодца'):
  send('🔐 Напиши /токен колодца в личный диалог [id621499736|кодеру]. Там получишь инструкцию и отправишь WD-токен.');return True
 add_match=re.fullmatch(r'/апо добавить(?:\s+(.+))?',text,re.I|re.S)
 if add_match:
  if uid not in CODER_IDS and not has(gid,uid,'ГМ'):
   send('⛔ Команда доступна только ГМ или Кодеру.');return True
  target,error=_apo_target(vk,m,add_match.group(1))
  if error:send('❌ '+error+'\nПримеры: /апо добавить (ответом), /апо добавить https://vk.com/id123, /апо добавить 123');return True
  ok,detail=activate_existing_warehouse_token(db,lock,gid,target)
  if ok:
   with lock:rr=db.execute('SELECT role,token FROM guild_buff_workers WHERE guild_id=? AND uid=?',(gid,target)).fetchone()
   title=_worker_display_info(rr['token'],rr['role'])[0] if rr and rr['token'] else 'не определён'
   send(f'✅ [id{target}|Исполнитель] подключён и вышел на смену.\n⭐ Класс автобафа: {title}')
  else:send('❌ '+detail+'\nМожно также подключить личный WD-токен в ЛС кодера.')
  return True
 if low.startswith(('/апо токен','/баф токен')):
  send('🔐 WD-токены нельзя отправлять в ГИ-чат. Передай токен [id621499736|кодеру] в личные сообщения VK.');return True
 if low.startswith('/апо подключение'):
  if uid not in CODER_IDS and not has(gid,uid,'ГМ'):send('⛔ Только ГМ или Кодер.');return True
  parts=text.split(None,2)
  if len(parts)<3 or parts[2].strip().casefold()!=str(g['name']).casefold():send(f'Формат: /апо подключение {g["name"]}');return True
  with lock:
   db.execute('INSERT INTO guild_buff_chat(guild_id,peer_id,connected) VALUES(?,?,1) ON CONFLICT(guild_id) DO UPDATE SET peer_id=excluded.peer_id,connected=1',(gid,peer));db.commit()
  send('✅ Бафы Happy Wolves подключены к этому ГИ-чату.');return True
 if low.startswith(('/баф токен','/баф цена','/баф процент','/баф курс','/баф вкл','/баф выкл','/баф вывод','/баф работа')):
  send('Эти команды заменены. Справка: /апо');return True
 if low=='/апо хочу на цепь':
  changed,detail=activate_existing_warehouse_token(db,lock,gid,uid)
  send('✅ Ты на смене. WD-токен подключён.' if changed else '❌ '+detail)
  return True
 if not _is_connected(db,gid,peer):
  if low=='/апо' or parse_orders(text):send(f'⛔ Сначала подключи сервис: /апо подключение {g["name"]}');return True
  return False
 if low=='/апо обновить расы':return _refresh_my_races(db,lock,gid,uid,send)
 if low=='/апо':
  send(
   '⭐ БАФЫ ГИЛЬДИИ HAPPY WOLVES\n\n'
   '✨ Баф заказывается командой «баф ****», до 4 букв.\n'
   '🔹 г — гоблин, м — гном.\n'
   '🍀 «+» после буквы — приоритет кольца святости на 5 минут.\n'
   '🔸 Пример: баф ча+у+з+\n\n'
   '⚙ Команды апостолов:\n'
   '🔶 /апо мои бафы — личная история.\n'
   '🔶 /апо голоса — исполнители, КД и последние отказы.\n'
   '🔶 /апо обновить расы — обновить свои расы.\n'
   '🔶 /апо логи — последние ошибки WellDungeon (ГМ/Кодер).\n'
   '🔶 /апо очередь — заявки.\n'
   '🔶 /апо кольцо да / нет — отметка своего кольца.\n'
   '🔶 /апо зп — заработок, золото и 💎.\n'
   '🔶 /апо вывод золото — заявка кодеру.\n'
   '🔶 /апо вывод баланс — зачисление 💎 в ГИ.\n\n'
   '⚫ Команды чернокнижников:\n'
   '◾ дбаф н — неудача.\n'
   '◾ дбаф б — боль.\n'
   '◾ дбаф д — добыча.\n\n'
   '⚪ Команды воплощений:\n'
   '▫ /свет — очищение светом.\n'
   '▫ /чистка — очищение.\n'
   '▫ /огонь — очищение огнём.\n'
   '▫ /респ УРОВЕНЬ — воскрешение.\n\n'
   '📡 Управление:\n'
   '🔶 /апо хочу на цепь — включить проверенный токен и выйти на смену.\n'
   '🔶 /апо цены — цены в золоте / 💎.\n'
   '🔶 /апо перекличка — исполнители (ГМ).\n'
   '🔶 /апо сброс — очередь (ГМ).\n'
   '\n'
   'ℹ Подключение исполнителя:\n'
   '0️⃣ /токен колодца — в ЛС кодера: инструкция и проверка токена.\n'
   '1️⃣ Передать WD-токен [id621499736|кодеру] в личные сообщения VK.\n'
   '2️⃣ После проверки: /апо хочу на цепь (сам) или /апо добавить (ответом, по ссылке VK или VK ID; ГМ/Кодер).\n'
   '👤 [id621499736|Кодер] — связаться лично.\n'
   '⚠ Не публикуйте токены в ГИ-чате.'
  );return True
 if low.startswith('/апо цена '):
  send('⛔ Цены меняет только Кодер в ЛС сообщества.');return True
 if low=='/апо цены':
  with lock:
   rows=db.execute("SELECT code,price FROM guild_buff_prices WHERE guild_id=? AND price>0 AND unit='gold' ORDER BY code",(gid,)).fetchall()
   rate=_gold_rate(db,gid)
  send(_prices_text(rows,rate) if rows else '💰 Цены ещё не установлены.');return True
 if low in ('/апо зп','/апо вывод баланс','/апо вывод золото','/апо мои бафы','/апо хочу на цепь'):
  # The same safe reserve and payout handlers work in the guild chat.
  return dm(vk,m,g,db,lock,send,has,member,wd_token,coder_ids=CODER_IDS)
 if low in ('/апо кольцо да','/апо кольцо нет'):
  with lock:
   changed=db.execute('UPDATE guild_buff_workers SET ring=?,updated=? WHERE guild_id=? AND uid=? AND token!=""',(1 if low.endswith('да') else 0,int(time.time()),gid,uid)).rowcount
   db.commit()
  send(('💍 Кольцо святости: '+('✅ Есть' if low.endswith('да') else '❌ Нет')) if changed else '⛔ Сначала подключи WD-токен через кодера.');return True
 if low=='/апо очередь':
  with lock:message=_queue_text(db,gid)
  send(message);return True
 if low=='/апо голоса':
  with lock:
   rows=db.execute('SELECT uid,role,active,token,ring FROM guild_buff_workers WHERE guild_id=? ORDER BY role,uid',(gid,)).fetchall()
   cds=db.execute('SELECT actor_id,ready_at FROM guild_buff_cooldowns WHERE guild_id=? AND scope="worker" AND ready_at>?',(gid,int(time.time()))).fetchall()
   cooldowns={int(r['actor_id']):int(r['ready_at']) for r in cds}
   vblocks=db.execute('SELECT uid,ready_at FROM guild_buff_voice_blocks WHERE guild_id=? AND ready_at>?',(gid,int(time.time()))).fetchall()
   voice_blocks={int(r['uid']):int(r['ready_at']) for r in vblocks}
  send(_workers_list(vk,rows,cooldowns=cooldowns,voice_blocks=voice_blocks,profile_db=db,profile_gid=gid));return True
 if low in ('/апо логи','/апо лог','/апо ошибки'):
  if uid not in CODER_IDS and not has(gid,uid,'ГМ'):
   send('⛔ Логи бафов доступны только ГМ и Кодеру.');return True
  with lock:message=_job_log_lines(db,gid)
  send(message);return True
 mm=re.fullmatch(r'/апо уволить\s+(\d{1,15})',low)
 if mm:
  if uid not in CODER_IDS and not has(gid,uid,'ГМ'):send('⛔ Только ГМ или Кодер.');return True
  target=int(mm.group(1))
  with lock:
   changed=db.execute('UPDATE guild_buff_workers SET active=0,token="",updated=? WHERE guild_id=? AND uid=?',(int(time.time()),gid,target)).rowcount;db.commit()
  send('✅ Исполнитель отключён. Его зарплата сохранена.' if changed else '❌ Исполнитель не найден.');return True
 if low=='/апо перекличка':
  if uid not in CODER_IDS and not has(gid,uid,'ГМ'):send('⛔ Только ГМ или Кодер.');return True
  with lock:rows=db.execute('SELECT uid,role,active FROM guild_buff_workers WHERE guild_id=? ORDER BY role,uid',(gid,)).fetchall()
  send('📡 Перекличка:\n'+'\n'.join(f'[id{r["uid"]}|Игрок] — {r["role"]}, {"✅" if r["active"] else "💤"}' for r in rows) if rows else 'Исполнителей пока нет.');return True
 if low=='/апо сброс':
  if uid not in CODER_IDS and not has(gid,uid,'ГМ'):send('⛔ Только ГМ или Кодер.');return True
  with lock:
   rows=db.execute('SELECT id,buyer,price FROM guild_buff_jobs WHERE guild_id=? AND status="queued"',(gid,)).fetchall()
   for r in rows:
    db.execute('UPDATE guild_buff_jobs SET status="cancelled",updated=? WHERE id=?',(int(time.time()),r['id']))
    if int(r['buyer']) not in CODER_IDS:_refund_gold(db,gid,r['buyer'],int(r['price']))
   db.commit()
  send(f'✅ Отменено ожидающих заказов: {len(rows)}. Оплаты возвращены.');return True
 if low.startswith(('/баф цена','/баф процент','/баф курс','/баф вкл','/баф выкл','/баф вывод','/баф работа','/баф токен')):
  send('Команды заменены на /апо. Для справки: /апо');return True
 # /доп раса registers a third TEMPORARY race that WD has ALREADY added.
 # It is not a paid order. Its two-hour timer starts at the official WD
 # event timestamp, not when the command is sent or the bot restarts.
 race_cmd=re.fullmatch(r'/доп\s+раса(?:\s+([а-яё]+))?\s*',low,re.I)
 if race_cmd:
  requested=tuple(_parse_race_names(race_cmd.group(1))) if race_cmd.group(1) else ()
  if race_cmd.group(1) and len(requested)!=1:
   send('❌ Укажи одну расу: /доп раса гном.');return True
  official=int(m.get('_official_wd_sender') or 0)
  if not official:
   send('❌ Не удалось подтвердить отправителя WellDungeon.');return True
  race,started=_verified_extra_race_forward(m,official,requested[0] if requested else None,uid)
  if not race:
   send('📨 Ответь командой /доп раса на официальное сообщение WellDungeon о получении дополнительной расы (не старше 2 часов). Можно указать расу: /доп раса гном.')
   return True
  with lock:
   worker=db.execute('SELECT role,active FROM guild_buff_workers WHERE guild_id=? AND uid=?',
                     (gid,uid)).fetchone()
  if not worker or str(worker['role'])!='apo':
   send('❌ Дополнительная раса доступна в списке только зарегистрированным Апостолам.');return True
  expiry=_record_extra_race(db,lock,gid,uid,race,started)
  send(f'✅ Дополнительная раса: {race}.\n⏱ Осталось {_format_remaining(expiry-int(time.time()))} (2 часа с момента игрового события).\n⭐ Раса добавлена в /апо голоса.')
  return True
 codes=parse_orders(text)
 if not codes:return False
 if uid not in CODER_IDS and not member(gid,uid):send('⛔ Игрок не состоит в гильдии.');return True
 reply=m.get('reply_message') or {};target=int(reply.get('from_id') or uid)
 if target<=0 or (target!=uid and not member(gid,target)):send('⛔ Получатель должен быть участником гильдии.');return True
 with lock:
  prices=[_price(db,gid,c) for c in codes]
  if any(p<=0 for p in prices):send('⛔ Не установлена цена: '+', '.join(_label(c) for c,p in zip(codes,prices) if p<=0));return True
  total=sum(prices)
  ok,value=_spend_gold(db,gid,uid,total,uid in CODER_IDS)
  if not ok:send('❌ '+str(value));return True
  pattern=re.search(r'баф\s+(\S+)',low)
  raw_spec=pattern.group(1) if pattern else ''
  ring_flags={ch:bool(suffix) for ch,suffix in re.findall(r'([гмэдчноазу])(\+?)',raw_spec)}
  import uuid
  batch_id=uuid.uuid4().hex
  batch_created=int(time.time())
  # The target name is presentation only, never used for identity or payment.
  display_name=_vk_name_map(vk,[target]).get(target,'получателю')[:85]
  ids=[]
  for code,price in zip(codes,prices):
   key='респ' if code.startswith('респ:') else code
   ring=int(bool(ring_flags.get(code)))
   row=db.execute('INSERT INTO guild_buff_jobs(guild_id,buyer,code,effect,target,price,ring_requested,ring_deadline,created,updated,batch_id,target_name) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(gid,uid,code,EFFECTS[key][0],target,price,ring,batch_created+300 if ring else 0,batch_created,batch_created,batch_id,display_name))
   ids.append(row.lastrowid)
  db.commit()
 # Show the actual bank transaction in the same response as the order.
 # This makes it possible to reconcile /инфо with the charged batch.
 receipt=''
 if value.get('free'):
  receipt='\n👑 Бесплатный заказ кодера — списания нет.'
 else:
  receipt=(f'\n💳 Списано: {value["shards_debited"]:.2f}💎 из банка ГИ.'
           f'\n💎 Баланс: {value["shards_before"]:.2f} → {value["shards_after"]:.2f}💎.')
  if value['gold_after']:
   receipt+=f'\n🌕 Золотой остаток бафов: {value["gold_after"]:.2f}.'
 send('⌛ '+str(len(ids))+' баф(а) добавлено в очередь.'
      +f'\n💰 Стоимость: {total} золота.'+receipt)
 _launch(db,lock,gid,send)
 return True



def register_private_token(text, uid, g, db, lock, send, member, coder_ids=None, activate=False):
 """Owner-checked WD worker onboarding through personal VK messages to the coder.
 No secrets are included in responses or logs; a token is never accepted from a guild chat.
 Returns True if the incoming message is a token registration attempt.
 """
 candidate=(text or '').strip()
 if not re.fullmatch(r'wd1_[A-Za-z0-9_\-]+',candidate):
  return False
 uid=int(uid)
 gid=int(g['id']) if g else 0
 if not gid:
  send('⛔ Не удалось определить гильдию для подключения токена.')
  return True
 role,error=_token_check(candidate,uid)
 if error:
  send('❌ Подключение отклонено: '+error+'\nТокен не сохранён.')
  return True
 active_flag=int(bool(activate))
 with lock:
  db.execute('INSERT INTO guild_buff_workers(guild_id,uid,token,role,active,updated,last_used) VALUES(?,?,?,?,?,?,?) '
             'ON CONFLICT(guild_id,uid) DO UPDATE SET token=excluded.token,role=excluded.role,active=excluded.active,updated=excluded.updated,last_used=excluded.last_used',
             (gid,uid,candidate,role,active_flag,int(time.time()),int(time.time())))
  db.commit()
 send('✅ WD-токен проверен и подключён к бафам гильдии.\n'
      f'👤 Исполнитель: [id{uid}|открыть профиль]\n'
      f'⭐ Класс: {_class_display({},role)}\n'
      + ('✅ Ты уже на смене и можешь выполнять бафы.\n' if activate else '💤 Токен сохранён. Ты пока не на смене.\n✅ Для выхода на смену: /апо хочу на цепь.\n')
      + '💍 Кольцо: /апо кольцо да или /апо кольцо нет.\n'
      + '🔐 Токен в ответе не показывается.')
 return True


def dm(vk,m,g,db,lock,send,has,member,wd_token,coder_ids=None):
 """Private APO controls and a human-confirmed gold payout."""
 global CODER_IDS
 CODER_IDS=set(coder_ids or ())
 text=(m.get('text') or '').strip();low=text.casefold();uid=int(m['from_id']);gid=int(g['id'])
 if not low.startswith('/апо') and not low.startswith('я оплачиваю'):return False
 if low=='/апо обновить расы':return _refresh_my_races(db,lock,gid,uid,send)
 if low=='/апо':
  send('⭐ АПО — ЛИЧНЫЙ КАБИНЕТ\n\n'
       '💰 /апо зп — заработок и резерв\n'
       '💰 /апо вывод золото — заявка на оплату\n'
       '💎 /апо вывод баланс — перевод в баланс ГИ\n'
       '💍 /апо кольцо да / нет — отметить своё кольцо (в ГИ-чате)\n'
       '⚙ /апо цены — публичный прайс\n'
       '🔐 /токен колодца — напиши команду в ЛС кодеру, не сообществу.\n'
       '👤 [id621499736|Кодер] — написать лично.');return True
 if low.startswith('/апо цена '):
  if uid not in CODER_IDS:
   send('⛔ Настройка цен доступна только Кодеру в ЛС сообщества.');return True
  mm=re.fullmatch(r'/апо цена\s+(апо|дбаф|свет|чистка|огонь|респ)\s+(\d{1,9})',low)
  if not mm:
   send('⚙ Формат: /апо цена апо 150, /апо цена дбаф 150, /апо цена респ 150 либо /апо цена свет 150.');return True
  category,price=mm.group(1),int(mm.group(2))
  if price<=0:send('⛔ Цена должна быть положительной.');return True
  if category=='апо':codes=[k for k,v in EFFECTS.items() if v[2]=='apo']
  elif category=='дбаф':codes=[k for k,v in EFFECTS.items() if v[2]=='dark']
  else:codes=[category]
  with lock:
   for code in codes:
    db.execute("INSERT INTO guild_buff_prices(guild_id,code,price,unit) VALUES(?,?,?,'gold') ON CONFLICT(guild_id,code) DO UPDATE SET price=excluded.price,unit='gold'",(gid,code,price))
   db.commit()
  send(f'✅ Цена {category}: {price:,} 🌕. Изменено бафов: {len(codes)}.');return True
 if low=='/апо миграция':
  if uid not in CODER_IDS:send('⛔ Только Кодер.');return True
  with lock:
   row=db.execute('SELECT migrated FROM guild_buff_units_migration WHERE guild_id=?',(gid,)).fetchone()
   if not row:send('✅ Миграция старых зарплат не требуется.');return True
   if row['migrated']:send('✅ Старый резерв уже переведён в золото.');return True
   rate=_gold_rate(db,gid)
   if rate<=0 or rate%100:send('⛔ Сначала установи статичный курс /курс 100=75000.');return True
   factor=rate//100
   db.execute('UPDATE guild_buff_workers SET reserve=reserve*?,earned_total=earned_total*? WHERE guild_id=?',(factor,factor,gid))
   db.execute('UPDATE guild_buff_units_migration SET migrated=1,detail=? WHERE guild_id=?',(f'Manual conversion at {rate} gold/100 shards',gid));db.commit()
  send('✅ Старые резервные суммы конвертированы в золото по статичному курсу.');return True
 if low.startswith('/апо добавить '):
  if uid not in CODER_IDS:send('⛔ Токены работников регистрирует только Кодер.');return True
  mm=re.fullmatch(r'/апо добавить\s+(\d{1,15})\s+(wd1_\S+)',text,re.I)
  if not mm:send('Формат (только ЛС боту): /апо добавить VK_ID wd1_...');return True
  player=int(mm.group(1));token=mm.group(2)
  role,error=_token_check(token,player)
  if error:send('❌ Не удалось подключить исполнителя: '+error);return True
  with lock:
   db.execute('INSERT INTO guild_buff_workers(guild_id,uid,token,role,active,updated,last_used) VALUES(?,?,?,?,0,?,?) ON CONFLICT(guild_id,uid) DO UPDATE SET token=excluded.token,role=excluded.role,active=0,updated=excluded.updated,last_used=excluded.last_used',(gid,player,token,role,int(time.time()),int(time.time())))
   db.commit()
  send(f'✅ Токен игрока [id{player}|проверен], роль: {role}. Для активации в ГИ-чате: /апо добавить {player}.');return True
 if low in ('/апо зп','/апо резерв'):
  with lock:
   recovered,recovered_gold=_restore_unpaid_coder_orders(db,gid,uid)
   row=db.execute('SELECT reserve,earned_total FROM guild_buff_workers WHERE guild_id=? AND uid=?',(gid,uid)).fetchone()
   done=db.execute('''SELECT COUNT(*) FROM guild_buff_jobs
      WHERE guild_id=? AND worker=? AND status='done' ''',(gid,uid)).fetchone()[0]
   rate=_gold_rate(db,gid)
  if row:
   msg=(f'💰 ЗАРПЛАТА АПО\n'
        f'✅ Успешных бафов в истории: {done}\n'
        f'🌕 Заработано всего: {row["earned_total"]:,} золота\n'
        f'🏦 Доступно на вывод: {row["reserve"]:,} золота\n'
        f'💎 В баланс ГИ: {_shards_display(int(row["reserve"]),rate)} (по статичному курсу; начисление до 0.01💎)')
   if recovered:
    msg+=f'\n🔄 Учтены ранее неоплаченные бафы: {recovered} (+{recovered_gold} 🌕).'
   if uid in CODER_IDS:
    msg+='\nℹ️ Кодеру вознаграждение не начисляется (правило владельца бота).'
   send(msg)
  else:send('💰 Зарплаты пока нет.')
  return True
 if low=='/апо вывод баланс':
  with lock:
   if _legacy_reserve_blocked(db,gid):send('⛔ Резерв прежней версии требует миграции: установи статичный курс и обратись к кодеру.');return True
   row=db.execute('SELECT reserve FROM guild_buff_workers WHERE guild_id=? AND uid=?',(gid,uid)).fetchone()
   reserve=int(row['reserve']) if row else 0;rate=_gold_rate(db,gid)
   if rate<=0:send('⛔ Установи статичный курс гильдии.');return True
   # Amount of shards exact to 0.01; never pay more gold than the reserve contains.
   hundredths=int((Decimal(reserve)*Decimal(10000)/Decimal(rate)).to_integral_value(rounding=ROUND_DOWN))
   if hundredths<1:
    send('🏦 Недостаточно резерва для 0.01💎. Остаток сохранён.');return True
   count=Decimal(hundredths)/Decimal(100)
   gold_paid=Decimal(hundredths)*Decimal(rate)/Decimal(10000)
   # Reserve has integer gold units; keep fractional gold change safe in reserve
   # by converting only a number of cents whose gold cost is an integer.
   while hundredths>0 and gold_paid!=gold_paid.to_integral_value():
    hundredths-=1
    count=Decimal(hundredths)/Decimal(100)
    gold_paid=Decimal(hundredths)*Decimal(rate)/Decimal(10000)
   if hundredths<1:
    send('🏦 Курс не позволяет перевести 0.01💎 без дробного золота. Остаток сохранён.');return True
   gold=int(gold_paid)
   changed=db.execute('UPDATE guild_buff_workers SET reserve=reserve-? WHERE guild_id=? AND uid=? AND reserve>=?',(gold,gid,uid,gold)).rowcount
   if not changed:db.rollback();send('❌ Резерв изменился, попробуй снова.');return True
   changed=db.execute('UPDATE members SET balance_shards=ROUND(balance_shards+?,2) WHERE guild_id=? AND vk_id=?',(float(count),gid,uid)).rowcount
   if not changed:
    db.rollback();send('❌ У тебя нет баланса участника в ГИ.');return True
   db.execute('INSERT INTO guild_buff_payouts(guild_id,uid,reserve_amount,gold_amount,status,created) VALUES(?,?,?,?,?,?)',(gid,uid,gold,0,'guild_done',int(time.time())))
   db.commit()
  send(f'✅ {gold} 🌕 из резерва зачислено в баланс ГИ: +{count:.2f}💎.');return True
 if low=='/апо вывод золото':
  with lock:
   if _legacy_reserve_blocked(db,gid):send('⛔ Резерв прежней версии требует миграции: установи статичный курс и обратись к кодеру.');return True
   row=db.execute('SELECT reserve FROM guild_buff_workers WHERE guild_id=? AND uid=?',(gid,uid)).fetchone()
   reserve=int(row['reserve']) if row else 0
   if reserve<=0:send('❌ На резерве нет средств.');return True
   db.execute('UPDATE guild_buff_workers SET reserve=reserve-? WHERE guild_id=? AND uid=?',(reserve,gid,uid))
   payout=db.execute('INSERT INTO guild_buff_payouts(guild_id,uid,reserve_amount,gold_amount,status,created) VALUES(?,?,?,?,?,?)',(gid,uid,reserve,reserve,'requested',int(time.time()))).lastrowid
   db.commit()
  delivered=_send_coder_payout(vk,CODER_IDS,payout,uid,reserve)
  if not delivered:
   with lock:
    db.execute('UPDATE guild_buff_payouts SET status="failed",detail="VK notice not delivered" WHERE id=?',(payout,))
    db.execute('UPDATE guild_buff_workers SET reserve=reserve+? WHERE guild_id=? AND uid=?',(reserve,gid,uid));db.commit()
   send('❌ Не удалось отправить заявку кодеру. Зарплата осталась на резерве.');return True
  send(f'⌛ Заявка #{payout} на выплату {reserve} 🌕 отправлена кодеру.');return True
 if low in ('/апо мои бафы','/апо голоса','/апо очередь','/апо хочу на цепь'):
  if low=='/апо хочу на цепь':
   changed,detail=activate_existing_warehouse_token(db,lock,gid,uid)
   if changed:
    with lock:rr=db.execute('SELECT role,token FROM guild_buff_workers WHERE guild_id=? AND uid=?',(gid,uid)).fetchone()
    title=_worker_display_info(rr['token'],rr['role'])[0] if rr and rr['token'] else 'не определён'
    send(f'✅ Ты на смене. WD-токен подключён.\n⭐ Класс автобафа: {title}')
   else:send('❌ '+detail)
   return True
  if low=='/апо мои бафы':
   with lock:rows=db.execute('SELECT id,code,status FROM guild_buff_jobs WHERE guild_id=? AND worker=? ORDER BY id DESC LIMIT 10',(gid,uid)).fetchall()
   send('✨ Мои бафы:\n'+'\n'.join(f'#{r["id"]} {_label(r["code"])} — {r["status"]}' for r in rows) if rows else 'Выполненных бафов пока нет.');return True
  if low=='/апо очередь':
   with lock:message=_queue_text(db,gid)
   send(message);return True
  with lock:row=db.execute('SELECT token FROM guild_buff_workers WHERE guild_id=? AND uid=?',(gid,uid)).fetchone()
  voices=_voices(_api('GetCharacterInfo',row['token'])) if row and row['token'] else None
  send('🗳 Мои голоса: '+(str(voices) if voices is not None else 'данные недоступны'));return True
 # A mutating API request must NEVER be repeated after an unknown network result.
 # Permit reconciliation only when the coder has checked the actual WD transfer
 # history. Explicitly record the operator's attestation in the payout audit.
 matched=re.fullmatch(r'/апо выплата (?:статус|проверить)\s+(\d+)',low)
 if matched:
  if uid not in CODER_IDS:send('⛔ Только Кодер.');return True
  ident=int(matched.group(1))
  with lock:
   payout_row=db.execute('SELECT uid,gold_amount,status,detail FROM guild_buff_payouts WHERE id=? AND guild_id=?',(ident,gid)).fetchone()
  if not payout_row:send('❌ Заявка не найдена.');return True
  statuses={'requested':'ожидает оплаты','paying':'запрос отправлялся, требуется проверка','uncertain':'результат перевода не подтверждён','paid':'перевод подтверждён API','failed':'ошибка до оплаты','guild_done':'зачислено в банк ГИ'}
  recipient=_payout_recipient(vk,int(payout_row['uid']))
  info=str(payout_row['detail'] or '').strip()[:180]
  send(f'💰 Заявка №{ident}\n👤 Получатель: {recipient}\n🌕 Сумма: {int(payout_row["gold_amount"]):,} золота\n📋 Статус: {statuses.get(payout_row["status"],payout_row["status"])}'+(f'\n🔎 {info}' if info else '')+('\n⚠️ Сначала сверь перевод в игровом журнале. Автоматический повтор запрещён.' if payout_row['status'] in ('uncertain','paying') else ''))
  return True
 matched=re.fullmatch(r'/апо выплата (подтверждена|не прошла)\s+(\d+)',low)
 if matched:
  if uid not in CODER_IDS:send('⛔ Только Кодер.');return True
  decision,ident=matched.group(1),int(matched.group(2))
  with lock:
   payout_row=db.execute('SELECT uid,gold_amount,status FROM guild_buff_payouts WHERE id=? AND guild_id=?',(ident,gid)).fetchone()
   if not payout_row:send('❌ Заявка не найдена.');return True
   if payout_row['status'] not in ('uncertain','paying'):
    send('⚠️ Эта заявка не ожидает ручной сверки.');return True
   if decision=='подтверждена':
    # Coder states the payment is verified in WD. Reserve already removed.
    changed=db.execute("UPDATE guild_buff_payouts SET status='paid',detail=? WHERE id=? AND guild_id=? AND status IN ('uncertain','paying')",
      (f'Coder {uid} verified transfer in WD log at {int(time.time())}',ident,gid)).rowcount
    if changed:
     db.execute('UPDATE guild_buff_workers SET earned_total=MAX(0,earned_total-?) WHERE guild_id=? AND uid=?',
       (int(payout_row['gold_amount']),gid,int(payout_row['uid'])))
   else:
    # Never retry automatically. This command is safe ONLY after manual
    # verification that WD did not transfer gold.
    changed=db.execute("UPDATE guild_buff_payouts SET status='requested',detail=? WHERE id=? AND guild_id=? AND status IN ('uncertain','paying')",
      (f'Coder {uid} verified NO transfer in WD log at {int(time.time())}',ident,gid)).rowcount
   db.commit()
  if not changed:send('⚠️ Статус заявки уже изменился.');return True
  if decision=='подтверждена':send(f'✅ Заявка №{ident} закрыта после ручной сверки с игровым журналом. Повторного перевода нет.')
  else:send(f'✅ Заявка №{ident} разблокирована ПОСЛЕ подтверждения, что перевода не было. Теперь кнопку «Я оплачиваю» можно нажать повторно.')
  return True
 if low.startswith('я оплачиваю') or low.startswith('/апо оплатить'):
  if uid not in CODER_IDS:send('⛔ Только Кодер.');return True
  payload=m.get('payload') or ''
  try:
   pay=json.loads(payload) if isinstance(payload,str) else payload
   ident=int(pay.get('apo_payout',0))
  except (ValueError,TypeError,AttributeError):ident=0
  if not ident:
   mm=re.search(r'(\d+)',text)
   ident=int(mm.group(1)) if mm else 0
  if not ident:send('❌ Не найден номер заявки.');return True
  with lock:
   row=db.execute('SELECT id,uid,gold_amount,status FROM guild_buff_payouts WHERE id=? AND guild_id=?',(ident,gid)).fetchone()
   if not row:send('❌ Заявка не найдена.');return True
   if row['status']!='requested':
    send(f'⚠️ Заявка №{ident} не отправлена повторно: статус {row["status"]}. Используй /апо выплата статус {ident}. При неизвестном результате сначала проверь журнал WellDungeon.')
    return True
   gold=int(row['gold_amount'])
   if gold<100 or gold>10000000:
    send('❌ WellDungeon разрешает переводы золота от 100 до 10 000 000.');return True
   import guild_warehouse_orders
   token=guild_warehouse_orders.resolve_token(gid,int(db.execute('SELECT COUNT(*) FROM guilds').fetchone()[0]))
   if not token:
    send('❌ WD-токен для перевода золота не настроен. Заявка сохранена.');return True
   # Claim before network call: repeated button presses cannot transfer twice.
   changed=db.execute("UPDATE guild_buff_payouts SET status='paying',detail='API transfer started' WHERE id=? AND guild_id=? AND status='requested'",(ident,gid)).rowcount
   db.commit()
  if not changed:send('⚠️ Выплата уже обрабатывается.');return True
  result=_api('TransferGoldToPlayer',token,{'player_id':int(row['uid']),'count':gold},mutating=True)
  success=_result_ok(result)
  uncertain=bool(result.get('_uncertain'))
  with lock:
   if success:
    db.execute("UPDATE guild_buff_payouts SET status='paid',detail='Confirmed WD transfer' WHERE id=? AND status='paying'",(ident,))
    # The reserve was subtracted when the request was made; preserve its accounting.
    # Reset displayed period earnings but do not erase per-job salary audit.
    db.execute('UPDATE guild_buff_workers SET earned_total=MAX(0,earned_total-?) WHERE guild_id=? AND uid=?',(gold,gid,int(row['uid'])))
   elif uncertain:
    db.execute("UPDATE guild_buff_payouts SET status='uncertain',detail=? WHERE id=? AND status='paying'",(_safe_wd_error_text(_err(result),220),ident))
   else:
    db.execute("UPDATE guild_buff_payouts SET status='requested',detail=? WHERE id=? AND status='paying'",(_safe_wd_error_text(_err(result),220),ident))
   db.commit()
  if success:send(f'✅ Переведено {gold:,} золота {_payout_recipient(vk,int(row["uid"]))}. Выплата подтверждена WellDungeon. Заявка закрыта.');return True
  if uncertain:send(f'⚠️ Заявка №{ident}: WellDungeon не подтвердил результат перевода. Автоповтор отключён, чтобы не перевести золото дважды.\n📋 /апо выплата статус {ident}\nПроверь игровой журнал: если перевод был — /апо выплата подтверждена {ident}; если точно не было — /апо выплата не прошла {ident}.');return True
  send('❌ WellDungeon отклонил перевод: '+_short_wd_failure(result)+' Заявка остаётся доступной после исправления причины.');return True
 send('Команда не найдена. Справка: /апо')
 return True

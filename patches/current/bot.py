"""Universal WellDungeon guild VK bot. DM keyboards; chat commands only."""
import json, logging, os, re, sqlite3, threading, time, random, unicodedata, hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.longpoll import VkLongPoll, VkEventType
from dotenv import load_dotenv
import requests
import market_items
import guild_warehouse
import guild_deposit_guard
import guild_price_view
import guild_balance_deposits
import guild_wd_warehouse_ledger
import guild_limit_autoreturn
import guild_player_profiles
import guild_roster_stats
import guild_taxes
import guild_world_boss
import guild_courier_transfers
import guild_wd_chat_monitor
import guild_warehouse_orders
import guild_tenant
import guild_book_preorders
import guild_trade_queue
import guild_virtual_book_reserve
guild_virtual_book_reserve.install()
import guild_trade_shop
import guild_trade_admin
import guild_trade_deposits
import guild_trade_log_guard
import guild_bank_operations
import guild_bank_list
import guild_capital
import guild_auction_adjustments as auction_changes
import guild_market_controls
import guild_buffs
import guild_receipt_fix
# Safe, idempotent resolver improvements for authenticated WD item transfers.
# The wallet ledger and its deduplication guarantees remain unchanged.
guild_receipt_fix.install()

ROOT = Path(__file__).parent
load_dotenv(ROOT / '.env')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
LOG=logging.getLogger('guildbot')
# Config is normally read from .env. Legacy config.json can be used ONLY
# when it explicitly refers to the same VK community, never another bot.
TOKEN=os.getenv('VK_GROUP_TOKEN','').strip()
if not TOKEN:
 try:
  _legacy=json.loads((ROOT/'config.json').read_text(encoding='utf-8-sig'))
  _legacy_group=int(_legacy.get('group_id') or 0)
  _wanted_group=int(os.getenv('VK_GROUP_ID') or 232814401)
  if _legacy_group == _wanted_group:
   TOKEN=str(_legacy.get('group_token') or '').strip()
   if TOKEN:
    LOG.info('VK group credentials loaded from compatible local config.json')
  elif _legacy.get('group_token'):
   LOG.warning('Ignoring unrelated config.json (group ID mismatch). Restore .env from your guild bot backup.')
 except (OSError, ValueError, TypeError):
  pass
CODER_USER_TOKEN=os.getenv('VK_CODER_USER_TOKEN','').strip()
WD_TOKEN=os.getenv('WD_TOKEN','')
WD_NOTIFICATIONS=os.getenv('WD_NOTIFICATIONS','1')=='1'
# Dedicated fast cadence for the shared GetSystemMessages feed. One poller handles
# all categories: no overlapping workers or duplicate requests per event type.
# 1.5 seconds ≈ 0.67 API requests/s, leaving room for other WellDungeon calls.
WD_POLL_SECONDS=max(1.0, float(os.getenv('WD_FAST_POLL_SECONDS','1.5')))
GROUP=int(os.getenv('VK_GROUP_ID','232814401'))
if GROUP == 236983089:
 LOG.warning('Guild bot configured with trade community ID %s; verify VK_GROUP_ID and token', GROUP)
CODER={621499736} | {int(s) for s in os.getenv('CODER_VK_IDS','').split(',') if s.strip().isdigit()}
DB=sqlite3.connect(ROOT/'guilds.sqlite3', check_same_thread=False)
DB.row_factory=sqlite3.Row
LOCK=threading.RLock()
CATS=['Активки','Пассивки','Адмы','Ингредиенты','Стройка','Карты','Кольца','Снаряжение','Питомцы','Души']
DEFAULTS={'riddles':True,'notices':False,'multi_currency':False,'shards_enabled':False,'guild_price_percent':90,'warehouse_prefix':'хочу','command_prefix':'банк','balance_command':'/инфо','tax_separate':True,'tax_cumulative':False,'tax_gold_elites':True,'access_withdraw':True,'access_books':True,'access_transfer':True,'access_gold_to_currency':True,'access_currency_to_gold':False,'access_merchants':True,'access_other_guilds':True,'shard_price':520,'auction_discount':10,'auction_scan_hours':15,'warehouse_commission':5,'warehouse_custodians':[],'gm_balance_deduct':True,'currency_names':['💳 Валюта','💰 Вторая','🔴 Третья'],'category_currency':{c:1 for c in CATS},'item_limits':{},'role_permissions':{}}
# Seven configurable notification groups. Arena/ruler/healer share G.N.P.
# Warehouse balance credits are NOT a subscription category: they continue
# to be processed from verified guild-chat events independently of this menu.
NOTICE_TYPES = [
 ('boss','💀 Боссы'),
 ('war','⚔️ Войны'),
 ('board','📋 Доска'),
 ('loot','🎒 Добыча'),
 ('auction','🔨 Аукцион'),
 ('ship','⛵ Корабль'),
 ('gnp','🏆 Г.Н.П. (Э.А / П.Г / П.Л)'),
]

NOTICE_KEYS = {'notice_'+code for code,_ in NOTICE_TYPES}

with LOCK:
 DB.executescript('''
 CREATE TABLE IF NOT EXISTS guilds (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, chat_peer INTEGER NOT NULL UNIQUE, settings TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS members (guild_id INTEGER NOT NULL, vk_id INTEGER NOT NULL, role TEXT NOT NULL DEFAULT 'Игрок', balance1 INTEGER NOT NULL DEFAULT 0,balance2 INTEGER NOT NULL DEFAULT 0,balance3 INTEGER NOT NULL DEFAULT 0,tax_gold INTEGER NOT NULL DEFAULT 0,tax_trophies INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(guild_id,vk_id));
 CREATE TABLE IF NOT EXISTS prefs (vk_id INTEGER PRIMARY KEY, guild_id INTEGER, screen TEXT DEFAULT 'home');
 CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, time TEXT DEFAULT CURRENT_TIMESTAMP, guild_id INTEGER, actor INTEGER, action TEXT, details TEXT);
 CREATE TABLE IF NOT EXISTS incoming (peer INTEGER, cmid INTEGER, PRIMARY KEY(peer,cmid));
 CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS sent_wd_notices (guild_id INTEGER NOT NULL, kind TEXT NOT NULL, body_hash TEXT NOT NULL, sent_at INTEGER NOT NULL, PRIMARY KEY(guild_id,kind,body_hash));
 CREATE TABLE IF NOT EXISTS mailing_preferences (guild_id INTEGER NOT NULL, vk_id INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(guild_id,vk_id));
 CREATE TABLE IF NOT EXISTS guild_summons (guild_id INTEGER PRIMARY KEY, message_text TEXT NOT NULL, attachments_json TEXT NOT NULL DEFAULT '[]', author_vk_id INTEGER NOT NULL, saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
 ''')
 # Non-destructive migration: preserve existing summon content and other guild data.
 # Store 💎 independently from the three custom currency balances.
 # Reusing balance1 would silently reinterpret existing Wolves/etc. as shards.
 _member_columns={row[1] for row in DB.execute('PRAGMA table_info(members)')}
 if 'balance_shards' not in _member_columns:
  DB.execute('ALTER TABLE members ADD COLUMN balance_shards INTEGER NOT NULL DEFAULT 0')
 _summon_columns={row[1] for row in DB.execute('PRAGMA table_info(guild_summons)')}
 for _column in ('source_peer_id','source_conversation_message_id','source_message_id'):
  if _column not in _summon_columns:
   DB.execute('ALTER TABLE guild_summons ADD COLUMN '+_column+' INTEGER')
 guild_balance_deposits.ensure_schema(DB)
 guild_wd_warehouse_ledger.ensure_schema(DB)
 guild_warehouse_orders.ensure_schema(DB)
 guild_book_preorders.ensure_schema(DB)
 guild_trade_queue.schema(DB)
 guild_trade_log_guard.schema(DB)
 guild_trade_deposits.schema(DB)
 guild_courier_transfers.ensure_schema(DB)
 guild_player_profiles.ensure_schema(DB)
 guild_bank_operations.ensure_schema(DB)
 auction_changes.ensure_schema(DB)
 auction_changes.merge_legacy_report_baselines(DB)
 DB.execute('CREATE TABLE IF NOT EXISTS guild_payment (guild_id INTEGER PRIMARY KEY, expires INTEGER NOT NULL)')
 guild_market_controls.ensure_schema(DB)
 guild_buffs.schema(DB,LOCK)
 guild_world_boss.ensure_schema(DB,LOCK)
 DB.commit()

def fetch(query,params=()):
 with LOCK:return DB.execute(query,params).fetchone()
def allrows(query,params=()):
 with LOCK:return DB.execute(query,params).fetchall()
def execute(query,params=()):
 with LOCK:
  cur=DB.execute(query,params);DB.commit();return cur

def _notice_default(cfg,key):
 if key=='notice_gnp' and key not in cfg:
  # Backward-compatible migration of three previously independent options.
  return any(bool(cfg.get('notice_'+k, cfg.get('notices', False)))
             for k in ('arena','ruler','healer'))
 return bool(cfg.get('notices',False))

def jcfg(g):
 d=json.loads(g['settings'])
 for k,v in DEFAULTS.items():d.setdefault(k,v)
 for key in NOTICE_KEYS:
  d.setdefault(key, _notice_default(d,key))
 return d

def toggle_setting(gid, key, observed_rev, uid):
 """One DB transaction per click; reject callbacks from outdated panels."""
 with LOCK:
  row=DB.execute('SELECT settings FROM guilds WHERE id=?',(gid,)).fetchone()
  if row is None:raise ValueError('Guild not found')
  cfg=json.loads(row['settings'])
  if key in NOTICE_KEYS and key not in cfg:
   cfg[key]=_notice_default(cfg,key)
  current_rev=int(cfg.get('_rev',0))
  if observed_rev is None or observed_rev != current_rev:
   LOG.info('STALE BUTTON guild=%s key=%s old_rev=%s latest=%s',gid,key,observed_rev,current_rev)
   return False, bool(cfg.get(key)), current_rev
  cfg[key]=not bool(cfg.get(key))
  if key=='shards_enabled' and cfg[key]:
   # Shards are the main currency: activating shards makes every custom
   # currency inactive while preserving names, balances and configuration.
   cfg['multi_currency']=False
   cfg['category_currency']={category:1 for category in CATS}
  elif key=='multi_currency':
   if cfg[key]:
    # Multiple currencies and shards-only are mutually exclusive.
    cfg['shards_enabled']=False
   else:
    # Returning to the primary currency restores shards-only mode.
    cfg['shards_enabled']=True
    cfg['category_currency']={category:1 for category in CATS}
  cfg['_rev']=current_rev+1
  DB.execute('UPDATE guilds SET settings=? WHERE id=?',(json.dumps(cfg,ensure_ascii=False),gid))
  DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
             (gid,uid,'toggle:'+key,json.dumps({'value':cfg[key],'rev':cfg['_rev']},ensure_ascii=False)))
  DB.commit()
  return True, cfg[key], cfg['_rev']

def active_currency_numbers(settings):
 """Shard mode overrides all custom currencies; only active custom slots otherwise."""
 if settings.get('shards_enabled', False):
  return [1]
 names=settings.get('currency_names') or DEFAULTS['currency_names']
 configured={int(x) for x in settings.get('currency_configured', []) if str(x) in ('1','2','3')}
 active=[1]
 if not settings.get('multi_currency',False):
  return active
 for number in (2,3):
  value=names[number-1] if len(names)>=number else None
  if value and (number in configured or value!=DEFAULTS['currency_names'][number-1]):
   active.append(number)
 return active

def update_choice(gid, field, value, observed_rev, uid):
 """Atomically update a single nested category or tax setting.
 Refuse an outdated menu action, so a stale panel cannot unexpectedly toggle a different state.
 """
 with LOCK:
  row=DB.execute('SELECT settings FROM guilds WHERE id=?',(gid,)).fetchone()
  if not row:raise ValueError('Guild not found')
  d=json.loads(row['settings'])
  rev=int(d.get('_rev',0))
  if observed_rev != rev:
   LOG.info('CHOICE REFRESHED guild=%s field=%s old=%s new=%s',gid,field,observed_rev,rev)
   return False
  if field.startswith('cat:'):
   category=field[4:]
   if category not in CATS:raise ValueError('Invalid category')
   if d.get('shards_enabled', False):
    # In shards-only mode even an old inline button cannot enable a custom slot.
    return False
   active=active_currency_numbers(d)
   assignments=d.setdefault('category_currency',{})
   old=int(assignments.get(category,1))
   assignments[category]=active[(active.index(old)+1)%len(active)] if old in active else 1
   result=assignments[category]
  elif field=='tax_cumulative':
   guild_taxes.ensure_schema(DB,LOCK)
   guild_taxes.set_mode(DB,gid,bool(value))
   d[field]=bool(value)
   result=d[field]
  else:raise ValueError('Invalid choice')
  d['_rev']=rev+1
  DB.execute('UPDATE guilds SET settings=? WHERE id=?',(json.dumps(d,ensure_ascii=False),gid))
  DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
             (gid,uid,'choice:'+field,json.dumps({'value':result,'rev':d['_rev']},ensure_ascii=False)))
  DB.commit()
  LOG.info('CHOICE SAVED guild=%s actor=%s field=%s value=%s rev=%s',gid,uid,field,result,d['_rev'])
  return True

def savecfg(gid, d, uid, action):
 with LOCK:
  old=DB.execute('SELECT settings FROM guilds WHERE id=?',(gid,)).fetchone()
  d['_rev']=int(json.loads(old['settings']).get('_rev',0))+1 if old else 1
  DB.execute('UPDATE guilds SET settings=? WHERE id=?',(json.dumps(d,ensure_ascii=False),gid))
  DB.commit()
 execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',(gid,uid,action,json.dumps(d,ensure_ascii=False)))

# Guild-scoped balance command. Do not change the bank or warehouse prefix.
_BALANCE_COMMAND_RE = re.compile(r'/[а-яёa-z][а-яёa-z0-9_-]{1,29}', re.I)
_BALANCE_SETTING_RE = re.compile(r'^/префикс\s+баланс(?:\s+(.*))?$', re.I|re.S)
_BALANCE_RESERVED = frozenset((
 'апо аук баф валюта версия выдать гильдии гильдия голос доп жор заказ заказы '
 'исключить кодер команды комиссия курс лимит меню мой налог налоги начать '
 'обновить огонь оплата отмена отменить подключить помощь помощь_банка префикс призыв '
 'рассылка регистрация свет склад список ссылки старт start токен цена чистка '
 'гм офицер разжаловать модератор игрок начислить списать получить передать выдача '
 'пополнение пополнить положить корректировка корректирока цены изменить сокр забрать'
).split())

def balance_command(cfg):
 value=str(cfg.get('balance_command') or '/инфо').strip().casefold()
 return value if _BALANCE_COMMAND_RE.fullmatch(value) else '/инфо'

def balance_prefix_setting(g,uid,text):
 """Return a reply for the exact setting command, or None for other text."""
 match=_BALANCE_SETTING_RE.fullmatch(text.strip())
 if not match:return None
 gid=int(g['id'])
 if not has(gid,uid,'ГМ'):
  return '⛔ Изменять команду баланса могут только ГМ и Кодер.'
 raw=(match.group(1) or '').strip().casefold()
 if not raw:
  return f'🏧 Текущая команда баланса: {balance_command(jcfg(g))}\nФормат: /префикс баланс /инфо'
 value='/инфо' if raw=='сброс' else raw
 if not _BALANCE_COMMAND_RE.fullmatch(value):
  return '❌ Команда должна начинаться с / и содержать 2–30 букв, цифр, дефисов или _. Например: /префикс баланс /инфо'
 with LOCK:
  fresh=DB.execute('SELECT * FROM guilds WHERE id=?',(gid,)).fetchone()
  if fresh is None:return '❌ Гильдия не найдена.'
  cfg=jcfg(fresh)
  dynamic={str(cfg.get(k) or '').strip().casefold().lstrip('/') for k in ('warehouse_prefix','command_prefix')}
  if str(cfg.get('warehouse_prefix') or '').casefold()=='хочу':dynamic.add('зочу')
  if value[1:] in _BALANCE_RESERVED or value[1:] in dynamic:
   return '❌ Эта команда уже используется. Выбери другое название.'
  # Update only this key and revision, in the same transaction as the audit.
  stored=json.loads(fresh['settings'])
  stored['balance_command']=value
  stored['_rev']=int(stored.get('_rev',0))+1
  try:
   DB.execute('UPDATE guilds SET settings=? WHERE id=?',(json.dumps(stored,ensure_ascii=False),gid))
   DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
              (gid,uid,'balance_command',json.dumps({'value':value},ensure_ascii=False)))
   DB.commit()
  except Exception:
   DB.rollback();LOG.exception('Balance command setting failed guild=%s',gid)
   return '❌ Не удалось сохранить команду баланса.'
 return f'✅ Команда баланса изменена.\n🏧 Теперь: {value}'

def mailing_enabled(gid,uid):
 row=fetch('SELECT enabled FROM mailing_preferences WHERE guild_id=? AND vk_id=?',(gid,uid))
 return bool(row['enabled']) if row is not None else True

def set_mailing(gid,uid,enabled):
 execute('INSERT INTO mailing_preferences(guild_id,vk_id,enabled) VALUES(?,?,?) ON CONFLICT(guild_id,vk_id) DO UPDATE SET enabled=excluded.enabled',(gid,uid,int(enabled)))

def set_tax_multiplier(gid, target, gold, trophies, actor):
 # Coefficients are not tax payments: only manual adjustments to the future calculation.
 # 1.0 / 1.0 means no manual adjustment.
 with LOCK:
  DB.execute('CREATE TABLE IF NOT EXISTS tax_multipliers (guild_id INTEGER NOT NULL, vk_id INTEGER NOT NULL, gold REAL NOT NULL DEFAULT 1.0, trophies REAL NOT NULL DEFAULT 1.0, updated_by INTEGER NOT NULL, PRIMARY KEY(guild_id,vk_id))')
  if gold==1.0 and trophies==1.0:
   DB.execute('DELETE FROM tax_multipliers WHERE guild_id=? AND vk_id=?',(gid,target))
  else:
   DB.execute('INSERT INTO tax_multipliers(guild_id,vk_id,gold,trophies,updated_by) VALUES(?,?,?,?,?) ON CONFLICT(guild_id,vk_id) DO UPDATE SET gold=excluded.gold,trophies=excluded.trophies,updated_by=excluded.updated_by',(gid,target,gold,trophies,actor))
  DB.commit()

def tax_multiplier_rows(gid):
 with LOCK:
  DB.execute('CREATE TABLE IF NOT EXISTS tax_multipliers (guild_id INTEGER NOT NULL, vk_id INTEGER NOT NULL, gold REAL NOT NULL DEFAULT 1.0, trophies REAL NOT NULL DEFAULT 1.0, updated_by INTEGER NOT NULL, PRIMARY KEY(guild_id,vk_id))')
  DB.commit()
  return DB.execute('SELECT vk_id,gold,trophies FROM tax_multipliers WHERE guild_id=? ORDER BY vk_id',(gid,)).fetchall()

def read_multiplier_command(text):
 m=re.fullmatch(r'/налог\\s+личные\\s+множители(?:\\s+(\\d+))?\\s*=\\s*(\\d+(?:[.,]\\d+)?)\\s*/\\s*(\\d+(?:[.,]\\d+)?)',text.strip(),re.I)
 if not m:return None
 target=int(m.group(1)) if m.group(1) else None
 gold=float(m.group(2).replace(',','.'))
 trophy=float(m.group(3).replace(',','.'))
 if gold>10 or trophy>10:return None
 return target,gold,trophy

def personal_tax_command(vk,m,g,uid):
 txt=str(m.get('text') or '').strip()
 if not has(g['id'],uid,'ГМ'):return '⛔ Только ГМ или Кодер.'
 match=re.fullmatch(r'/налог\s+(личные\s+множители|добавить)\s*(.*?)\s*=\s*([+-]?\d+(?:[.,]\d+)?)\s*/\s*([+-]?\d+(?:[.,]\d+)?)\s*(.*?)',txt,re.I)
 if not match:return 'Формат: /налог личные множители = 1/1 или /налог добавить = +2/+30. Ответь игроку, перешли сообщение или добавь ссылку VK.'
 mode='add' if match[1].casefold()=='добавить' else 'multipliers'
 arg=(match[2] or match[5]).strip()
 if match[2] and match[5]:return '❌ Укажи только одну ссылку.'
 target=None
 if arg:
  link=re.fullmatch(r'https?://(?:m\.)?vk\.(?:com|ru)/([\w.]+)/*',arg,re.I)
  if link:
   try:
    found=vk.utils.resolveScreenName(screen_name=link[1]);target=int(found['object_id']) if found.get('type')=='user' else None
   except Exception:pass
  else:target=parse_id(arg)
 else:
  nodes=[m.get('reply_message') or {}]+list(m.get('fwd_messages') or [])
  ids={int(n.get('from_id') or 0) for n in nodes if int(n.get('from_id') or 0)>0}
  if len(ids)==1:target=ids.pop()
 if not target or not member(g['id'],target):return '❌ Не удалось определить зарегистрированного игрока этой ГИ.'
 try:
  if mode=='add':
   gold,rep=int(match[3]),int(match[4])
   if max(abs(gold),abs(rep))>1000000000:raise ValueError()
  else:
   gold,rep=(float(match[i].replace(',','.')) for i in (3,4))
   if not (0<=gold<=10 and 0<=rep<=10):raise ValueError()
 except ValueError:return '❌ Некорректные значения: множители 0–10, корректировки целыми числами.'
 mid=m.get('conversation_message_id') or m.get('id')
 if mode=='add' and not mid:return '❌ Нет ID сообщения для защиты от повторного начисления.'
 source=f'manual:{m.get("peer_id",uid)}:{mid}'
 return f'[id{target}|{vname(vk,target)}]\n'+guild_taxes.manual_change(DB,LOCK,g['id'],uid,target,mode,gold,rep,source)

def ensure_bank_account(gid, uid):
 """Create a zero-balance account for a VK participant in a connected guild chat.

 INSERT OR IGNORE preserves existing balance, permissions and role. Never
 authorize bank mutations from account existence alone.
 """
 try:
  gid=int(gid);uid=int(uid)
 except (ValueError,TypeError):return False
 if gid<=0 or uid<=0:return False
 with LOCK:
  try:
   DB.execute("INSERT OR IGNORE INTO members(guild_id,vk_id,role) VALUES(?,?,?)",
              (gid,uid,'Кодер' if uid in CODER else 'Игрок'))
   DB.commit()
  except Exception:
   LOG.exception('AUTO BANK ACCOUNT failed guild=%s uid=%s',gid,uid)
   return False
 return True

def member(gid,uid):return fetch('SELECT * FROM members WHERE guild_id=? AND vk_id=?',(gid,uid))
def role(gid,uid):
 if uid in CODER:return 'Кодер'
 m=member(gid,uid);return m['role'] if m else None

def bank_staff(gid,uid):
 # 'Офицер' is the guild's alternative name for the existing Модератор rank.
 return str(role(gid,uid) or '').strip().casefold() in ('кодер','гм','модератор','офицер')

def has(gid,uid,need='ГМ'):
 return {'Игрок':0,'Модератор':1,'ГМ':2,'Кодер':3}.get(role(gid,uid),-1)>={'Модератор':1,'ГМ':2,'Кодер':3}[need]

def fit_keyboard_rows(rows, inline=False):
 # VK inline keyboards: at most 5 rows. Keep a final Back button on its own row.
 max_rows = 5 if inline else 10
 if len(rows) <= max_rows:
  return rows
 last_back = bool(rows and len(rows[-1]) == 1 and rows[-1][0][1] in ('home', 'settings', 'guild_settings', 'global', 'currency', 'tax', 'help', 'limits', 'limits_categories', 'access', 'notice_settings')) and str(rows[-1][0][0]).startswith('⬅️')
 content_rows = rows[:-1] if last_back else rows
 buttons = [b for row in content_rows for b in row]
 available = max_rows - (1 if last_back else 0)
 # 2 buttons per row keeps text legible. Use more only when strictly necessary.
 per_row = max(2, (len(buttons) + available - 1) // available)
 if per_row > 5:
  raise ValueError('Too many VK keyboard buttons; screen needs pagination')
 packed = [buttons[i:i+per_row] for i in range(0,len(buttons),per_row)]
 if last_back:packed.append(rows[-1])
 if len(packed)>max_rows:
  raise ValueError(f'VK keyboard has {len(packed)} rows (maximum {max_rows})')
 LOG.info('Keyboard compacted from %s to %s rows',len(rows),len(packed))
 return packed

def kb(rows, inline=False):
 rows=fit_keyboard_rows(rows,inline)
 if any(len(row)>5 for row in rows):
  raise ValueError('VK keyboard row has more than 5 buttons')
 buttons=[]
 for row in rows:
  buttons.append([{'action':{'type':'callback' if inline else 'text','label':label,'payload':json.dumps({'u':code},ensure_ascii=False)},'color':color} for label,code,color in row])
 return json.dumps({'inline':inline,'buttons':buttons},ensure_ascii=False)

def button(name,code,color='secondary'):return (name,code,color)
def back(dest='home'):return [[button('⬅️ Назад',dest)]]
def togg(name,key,cfg):return button(name,'toggle:'+key+':'+str(cfg.get('_rev',0)),'positive' if cfg.get(key) else 'negative')

BOTTOM_KEYBOARD = None

def send(vk,peer,text,rows=None,persistent=False,enable_mentions=False):
 kw={'peer_id':peer,'random_id':random.randint(1,2147483647),'message':text[:4000],'disable_mentions':0 if enable_mentions else 1}
 if rows is not None:
  kw['keyboard']=kb(rows,inline=not persistent)
 try:return vk.messages.send(**kw)
 except Exception:LOG.exception('VK SEND failed peer=%s',peer)

def edit_menu(vk,peer,cmid,text,rows=None):
 params={'peer_id':peer,'cmid':cmid,'message':text[:4000],'disable_mentions':1}
 if rows is not None:params['keyboard']=kb(rows,inline=True)
 try:return vk.messages.edit(**params)
 except Exception:
  LOG.exception('VK PANEL EDIT FAILED peer=%s cmid=%s; sending a fresh panel',peer,cmid)
  return send(vk,peer,text,rows)


# Persistent keyboard for every registered guild chat. URL buttons open a page;
# callback buttons do not create a message in the chat; text buttons do.
GUILD_CHAT_LINKS = (
 ('🌠Экспедиции ↗', 'https://vk.ru/@order_ofliberty-ekspedicii-kolodca'),
 ('🎴События ↗', 'https://vk.ru/@shaden87-sobytiya'),
 ('✨Достижения ↗', 'https://vk.ru/@hornyapostol-dostizheniya'),
 ('✨Страницы ↗', 'https://vk.ru/@shad_death-eventwithbook'),
 ('⚔️Гайд по классам ↗', 'https://vk.ru/@78332541-nahui-ti-eto-chitaesh'),
 ('⛵Бот на Корабль ↗', 'https://vk.ru/kolodecshipinfo'),
)

def guild_chat_keyboard():
 """VK bottom keyboard: only main actions, links are shown on demand in chat."""
 def link(label,url):
  return {'action': {'type':'open_link','label':label,'link':url}}
 def text_button(label):
  return {'action': {'type':'text','label':label,'payload':json.dumps({'guild_button':label},ensure_ascii=False)},'color':'secondary'}
 def silent(label,code,color='secondary'):
  return {'action': {'type':'callback','label':label,'payload':json.dumps({'guild_chat':code},ensure_ascii=False)},'color':color}
 buttons=[
  [link('👤Профиль ↗','https://vk.ru/app6987489'),text_button('🕍Замок')],
  [silent('📦 Склад 📦','warehouse','positive'),silent('📚 Книги 📚','books','positive')],
  [silent('Курс 💎/🌕','rate'),text_button('Мой профиль'),text_button('📦Призыв'),text_button('🌐Ссылки')],
 ]
 return json.dumps({'one_time':False,'inline':False,'buttons':buttons},ensure_ascii=False)


def guild_links_keyboard():
 """Inline URLs: pressing a URL opens the site, no chat text is sent."""
 rows=[]
 for first,second in ((0,1),(2,3),(4,5)):
  row=[]
  for index in (first,second):
   label,url=GUILD_CHAT_LINKS[index]
   row.append({'action':{'type':'open_link','label':label,'link':url}})
  rows.append(row)
 return json.dumps({'inline':True,'buttons':rows},ensure_ascii=False)


def show_guild_links(vk,peer):
 """Send a panel of actual VK open_link buttons; clicks send no messages."""
 return vk.messages.send(peer_id=peer,random_id=random.randint(1,2147483647),
                         message='📖 Вот что у меня есть:',
                         keyboard=guild_links_keyboard(),disable_mentions=1)

def refresh_guild_chat_keyboard(vk,peer):
 """Send a normal VK chat keyboard; message reads exactly 'Ок'."""
 return vk.messages.send(peer_id=peer,random_id=random.randint(1,2147483647),
                         message='Ок',keyboard=guild_chat_keyboard(),disable_mentions=1)

def current_shard_rate_text(guild_id=None):

 """Show verified recent quotes only; explain why a scan did not provide them."""
 rate_line = ''
 if guild_id is not None:
  row = fetch('SELECT settings FROM guilds WHERE id=?',(int(guild_id),))
  if row:
   try:
    fixed = int(json.loads(row['settings']).get('book_static_gold_per_100') or 0)
    if fixed > 0:
     rate_line = f'\n\nСтатичный курс 100💎=> {fixed:,}🌕'.replace(',', ' ')
   except (ValueError,TypeError,KeyError):pass
 def append_fixed(text):return text+rate_line
 info={}
 try:
  info=json.loads((ROOT/'market_shard_rate.json').read_text(encoding='utf-8'))
 except (OSError, ValueError):pass
 try:
  checked=int(info.get('checked_at') or 0)
  buy=int(info.get('buy_gold_per_100') or 0)
  sell=int(info.get('sell_gold_per_100') or 0)
  age=int(time.time())-checked
  if checked>0 and 0<=age<=180 and buy>0 and sell>0:
   return (f'Текущий курс осколков\n\n'
           f'Покупка 100💎=> {buy:,}🌕\n\n'
           f'Продажа 100💎=> {sell:,}🌕').replace(',', ' ')+rate_line
 except (ValueError, TypeError):pass
 details=''
 try:
  status=json.loads((ROOT/'market_shard_rate_status.json').read_text(encoding='utf-8'))
  error=str(status.get('last_error') or '')[:180]
  last=int(status.get('last_attempt_at') or 0)
  if error:
   details='\nПоследняя ошибка: '+error
   if last: details+=' (проверка '+datetime.fromtimestamp(last).strftime('%H:%M:%S')+')'
 except (OSError, ValueError, TypeError):pass
 if checked:
  stamp=datetime.fromtimestamp(checked).strftime('%d.%m.%Y %H:%M:%S')
  return append_fixed('💎/🌕 Курс устарел (последний: '+stamp+').\nПоказать его как текущий нельзя.'+details)
 return append_fixed('💎/🌕 Курс пока не получен.\nСбор цен предметов и сбор курса — отдельные проверки.'+details)

def guild_chat_callback_payload(value):
 if isinstance(value,dict): payload=value
 else:
  try:payload=json.loads(value or '{}')
  except (ValueError,TypeError):return None
 return payload.get('guild_chat') if isinstance(payload,dict) else None

def set_bottom_keyboard(vk,uid):
 """Sets a permanent one-button keyboard. All section controls remain inline."""
 return send(vk,uid,'🖥️ Клавиатура гильдии обновлена.',[[button('🖥️ Главное меню гильдии','home')]],persistent=True)

def show(vk,peer,text,rows=None,persistent=False):
 return send(vk,peer,text,rows,False)

def vname(vk,uid):
 try:
  u=vk.users.get(user_ids=uid)[0]
  return (u['first_name']+' '+u['last_name'])[:90]
 except Exception:return str(uid)


# Warehouse limits UI. Never claim a current quantity if the API request failed.
def limit_normalize(value):
 return re.sub(r'\s+',' ',re.sub(r'^книга\s*-\s*','',str(value).strip(),flags=re.I)).casefold().replace('ё','е')

def limit_category_icon(cat):
 return {'Активки':'📕','Пассивки':'📘','Адмы':'🔔','Ингредиенты':'🌿','Стройка':'🪵','Карты':'🗺','Кольца':'💍','Снаряжение':'🛡','Питомцы':'🐾','Души':'🍥'}.get(cat,'📦')

def warehouse_counts_for_guild(g):
 try:
  count=len(allrows('SELECT id FROM guilds'))
  token=guild_warehouse_orders.resolve_token(g['id'],count)
  if not token:return {},False
  # Price screens may use a short-lived cached stock snapshot; do not block
  # the whole chat for 17 seconds if WellDungeon has a network outage.
  # Strict delivery requests use their own live validation and full timeout.
  return guild_warehouse.read_inventory_counts(token,str(g['id']),ttl=30,timeout=(2,3))
 except Exception:
  LOG.exception('WAREHOUSE LIMIT VIEW failed guild=%s',g['id'])
  return {},False

def limit_resolve_category(title):
 """Return category only for an unambiguous item. Prefer actual user's catalog."""
 cleaned=limit_normalize(title)
 try:
  catalog=guild_warehouse._catalog()
  matches={guild_warehouse._category(iid,name,cat) for iid,(name,cat) in catalog.items() if limit_normalize(name)==cleaned}
  matches.intersection_update(CATS)
  if len(matches)==1:return matches.pop()
  if len(matches)>1:return None
 except Exception:LOG.exception('LIMIT catalog category lookup failed')
 known_ingredients={'адский гриб','адский корень','болотник','камнецвет','первозданная вода','пещерный корень','рыбий жир','сверкающая чешуя','чистая первозданная вода','рыбий глаз','необычная ракушка','необычный цветок','кровавый гриб','сквернолист','чернильник','корень знаний'}
 if cleaned in known_ingredients:return 'Ингредиенты'
 if cleaned.startswith('карта '):return 'Карты'
 if 'кольцо' in cleaned:return 'Кольца'
 if cleaned.startswith('душа '):return 'Души'
 if 'адмов' in cleaned:return 'Адмы'
 if cleaned in {'бревно','доска','железная руда','железный слиток','камень','каменный блок','лен','ткань'}:return 'Стройка'
 return None

def warehouse_limit_display(cfg):
 """List registered warehouse products, not every item from LibItems.

 Individual limits override category limits. A wildcard category limit
 applies to registered items only; it does not populate the menu with
 thousands of unrelated LibItems records.
 """
 configured=cfg.get('item_limits') or {}
 if not isinstance(configured,dict):configured={}
 normalized={}
 configured_items={}
 def display_name(name):
  # The equipped copy is not a separate user-facing product label.
  return re.sub(r'^\s*\(надето\)\s*', '', str(name), flags=re.I).strip()
 for key,value in configured.items():
  if not isinstance(key,str) or '/' not in key:continue
  cat,name=key.split('/',1)
  if not name.strip():continue
  try:amount=int(value)
  except (TypeError,ValueError):continue
  normalized[(limit_normalize(cat),limit_normalize(name))]=amount
  if name.strip()!='*' and cat in CATS+['Прочее']:
   visible=display_name(name)
   configured_items[(cat,limit_normalize(visible))]=(cat,visible)

 def effective(cat,name):
  # Explicit -1 means no limit even when a category wildcard exists.
  choices=[(cat,name),(cat,'*')]
  if cat in ('Активки','Пассивки'):
   choices.append(('Книги','*'))
  for group,item in choices:
   key=(limit_normalize(group),limit_normalize(item))
   if key in normalized:return normalized[key]
  return -1

 items=dict(configured_items)
 warning=''
 try:
  # managed_items contains products actually registered in this guild's
  # warehouse/trade catalog. libitems is the full game-wide dictionary.
  dbfile=guild_warehouse.ROOT/'managed_market.sqlite3'
  if dbfile.is_file():
   with sqlite3.connect(f'file:{dbfile.as_posix()}?mode=ro', uri=True, timeout=2) as conn:
    rows=conn.execute('SELECT item_id,title,category FROM managed_items').fetchall()
   for iid,name,raw_cat in rows:
    visible=display_name(name)
    if not visible:continue
    cat=guild_warehouse._category(int(iid),str(name),str(raw_cat).capitalize())
    if cat not in CATS:cat='Прочее'
    key=(cat,limit_normalize(visible))
    items.setdefault(key,(cat,visible))
  else:
   warning='⚠️ Реестр предметов недоступен. Показаны сохранённые лимиты.'
 except (sqlite3.Error,OSError,ValueError,TypeError):
  LOG.exception('Warehouse managed items lookup failed')
  warning='⚠️ Не удалось открыть реестр предметов. Показаны сохранённые лимиты.'

 limited=[];unlimited=[]
 # Hide these soul consumables in the limits menu only.
 # Do not change their registry entries or warehouse enforcement rules.
 # Hide all soul resources: Soul Flask, elemental Soul Shards and Soul items.
 # Only the limits display is filtered; real limits and accounting stay unchanged.
 # The soul section shows exactly these seven player-requested items.
 allowed_souls={'душа времени','душа змея','душа крови','душа огня',
                'душа проклятых','душа смерти','душа ярости'}
 # Always display these seven specifically requested souls even if the
 # managed-items registry has not been refreshed. Display only: no stock edit.
 for soul_name in sorted(allowed_souls):
  items.setdefault(('Души',limit_normalize(soul_name)),('Души',soul_name.title()))
 for cat,name in items.values():
  normalized_name=limit_normalize(name).lstrip('🍥').strip()
  if (cat=='Души' or normalized_name.startswith('душа ') or
      'осколок души' in normalized_name or normalized_name=='флакон души') and normalized_name not in allowed_souls:
   continue
  amount=effective(cat,name)
  if amount>=0:limited.append((cat,name,amount))
  else:unlimited.append((cat,name))
 sorter=lambda row:(CATS.index(row[0]) if row[0] in CATS else len(CATS),limit_normalize(row[1]))
 limited.sort(key=sorter)
 unlimited.sort(key=sorter)
 return limited,unlimited,warning


def money_fmt(value):
 """Display integer or fractional guild balances without losing kopeck-like 1/100 units."""
 try:
  amount=Decimal(str(value if value is not None else 0)).quantize(Decimal('0.01'),rounding=ROUND_HALF_UP)
 except (InvalidOperation, ValueError):
  amount=Decimal('0')
 value=f'{amount:,.2f}'.replace(',', ' ').replace('.', ',')
 return value.rstrip('0').rstrip(',') if ',' in value else value


def payment_state(g):
 if guild_tenant.is_home(g['id']):return -1
 row=fetch('SELECT expires FROM guild_payment WHERE guild_id=?',(g['id'],))
 return int(row[0]) if row else 0

def payment_screen(g,uid):
 from datetime import timezone,timedelta
 expires=payment_state(g)
 status='Навсегда' if expires==-1 else (datetime.fromtimestamp(expires,timezone(timedelta(hours=3))).strftime('%Y-%m-%d %H:%M:%S')+' (МСК)' if expires else 'Не оплачен')
 title='📝 Раздел оплаты бота.\n⌛ Бот активен: '+status if expires==-1 else '📝 Раздел оплаты бота.\n⌛ Бот активен до: '+status
 if expires!=-1 and expires<=time.time():title+='\n🔴 Срок оплаты истёк.'
 title+='\nРеквизиты для оплаты и стоимость можно узнать у [id621499736|кодера].'
 rows=[]
 if uid in CODER:
  gid=int(g['id'])
  rows=[[button(label,f'payment:{gid}:{delta}','positive') for label,delta in [('+1 день',1),('+10 дней',10),('+30 дней',30)]],[button('+Навсегда',f'payment:{gid}:forever','positive')],[button(label,f'payment:{gid}:{delta}','negative') for label,delta in [('-1 день',-1),('-10 дней',-10),('-30 дней',-30)]]]
 return title,rows+back('home')

def payment_change(g,uid,code):
 if uid not in CODER:return '⛔ Только Кодер может менять срок оплаты.'
 parts=code.split(':')
 if len(parts)!=3 or parts[1]!=str(g['id']) or parts[2] not in ('1','10','30','-1','-10','-30','forever'):return '❌ Некорректная кнопка оплаты.'
 with LOCK:
  old=payment_state(g)
  if old==-1:return '♾️ Бессрочный доступ сохранён.'
  now=int(time.time());delta=parts[2]
  new=-1 if delta=='forever' else max(0,(max(now,old) if int(delta)>0 else old)+int(delta)*86400)
  DB.execute('INSERT INTO guild_payment(guild_id,expires) VALUES(?,?) ON CONFLICT(guild_id) DO UPDATE SET expires=excluded.expires',(g['id'],new))
  DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',(g['id'],uid,'payment_change',json.dumps({'old':old,'new':new})))
  DB.commit()
 return '✅ Срок оплаты обновлён.'

def screen(g,uid,which,vk=None):
 if which=='payment':return payment_screen(g,uid)
 cfg=jcfg(g); name=g['name'];admin=has(g['id'],uid,'ГМ')
 header=f'🏰 {name}\n'
 if which=='home':return f'🖥️ Главное меню гильдии {name}',[[button('👤 Профиль','profile'),button('⚙️ Настройки','settings')],[button('💳 Оплата','payment'),button('ℹ️ Помощь','help')]]
 if which=='profile':
  m=member(g['id'],uid)
  r=role(g['id'],uid) or 'Игрок'
  if r=='Модератор':r='Офицер'
  full_name=vname(vk,uid) if vk is not None else str(uid)
  # A guild may have separate nicknames; absent a custom nickname, use first VK name.
  nickname=(full_name.split(' ')[0] if full_name else str(uid))
  b1=m['balance1'] if m else 0
  b2=m['balance2'] if m else 0
  b3=m['balance3'] if m else 0
  bsh=m['balance_shards'] if m else 0
  tg=m['tax_gold'] if m else 0
  tt=m['tax_trophies'] if m else 0
  tax_type='Раздельный' if cfg.get('tax_separate',True) else 'Совместный'
  tax_method='Накопительный' if cfg.get('tax_cumulative',False) else 'Разовый'
  # No tax calculation is implemented yet; do not invent a quota or a collection status.
  goal_gold=cfg.get('tax_goal_gold')
  goal_trophies=cfg.get('tax_goal_trophies')
  gold_view=f'{tg} / {goal_gold}' if isinstance(goal_gold,int) else f'{tg} / —'
  trophy_view=f'{tt} / {goal_trophies}' if isinstance(goal_trophies,int) else f'{tt} / —'
  # Display only currencies actually added by the guild. Default names such as
  # "🔴 Третья" are placeholders, not an enabled third currency.
  currency_names=list(cfg.get('currency_names') or DEFAULTS['currency_names'])
  currency_configured={int(n) for n in cfg.get('currency_configured', []) if str(n) in ('1','2','3')}
  balances=(b1,b2,b3)
  balance_parts=[f'{money_fmt(bsh)}💎']
  for index in range(3):
   raw=currency_names[index] if len(currency_names)>index else None
   if not raw:
    continue
   # Support existing guilds whose names predate currency_configured.
   if (index+1 not in currency_configured and
       str(raw)==DEFAULTS['currency_names'][index]):
    continue
   symbol=str(raw).split(' ',1)[0]
   balance_parts.append(f'{money_fmt(balances[index])}{symbol}')
  balance_text=', '.join(balance_parts)
  mentions=f'[id{uid}|{full_name}]'
  nick_mention=f'[id{uid}|{nickname}]'
  body=(f'🗃️Досье на {mentions} из гильдии {name}:\n'
        f'⠀👤Известен под именем {nick_mention}\n'
        f'⠀🪪Должность: {r}\n'
        f'⠀🏧Баланс: {balance_text}\n\n'
        f'🏦Налоги:\n'
        f'⠀⚠️Сбор налогов не идёт (расчёт пока не подключён)\n'
        f'⠀ℹ️ {tax_type} / {tax_method}\n'
        f'⠀🔸Баланс: {gold_view}🌕\n'
        f'⠀⠀⠀⠀⠀⠀ {trophy_view}🏅\n\n'
        f'🔔Подписки:\n⠀' + ('✅ Рассылка гильдии' if mailing_enabled(g["id"],uid) else '❌ Рассылка гильдии отключена'))
  return body,back()
 if which=='help':return '🆘 Раздел помощи',[[button('🆘 Общие положения','help_general'),button('💰 Налоги','help_taxes')],[button('📘 Общие команды','help_commands'),button('👮 Админ. команды','help_admin')],[button('ℹ️ Доп. команды','help_more'),button('📚 Жор книг','help_books')]]+back()
 if which=='help_general':return ('В боте предусмотрены:\n🔹 Склад с валютой и настройкой категорий\n🔹 Настройки гильдии\n🔹 Счётчик налогов\n🔹 Прогресс профиля\n🔹 Ответы на загадки'),back('help')
 if which=='help_taxes':return ('💰 Налоги собираются еженедельно с 08:00 субботы до 23:59 воскресенья.\nРазовый — сброс по окончании срока; накопительный — перенос остатка и долга.\nТочные значения нормы задаются ГМ.'),back('help')
 if which=='help_commands':
  prefix=cfg.get('command_prefix') or 'Банк'
  return (f'📘 Общие команды:\n{prefix} регистрация — регистрация в чате гильдии\n{balance_command(cfg)} — проверить баланс и должность\nцена ПРЕДМЕТ — рыночная цена (без /)\n{prefix} начислить СУММА [ВАЛЮТА] — ответом, пересылом или ссылкой (ГМ/Кодер/Офицер)\n{prefix} списать СУММА [ВАЛЮТА] — списать в минус (ГМ/Офицер/Кодер)\n{prefix} баланс гм вкл/выкл — списание при выдаче руководству (ГМ/Кодер)\n{prefix} корректировка — текущие цены и изменения (ГМ/офицер/Кодер)\n{prefix} цены [КАТЕГОРИЯ] — капитал склада и цены (включая 🍥 Души)\n{prefix} изменить цену ПРЕДМЕТ 5000/аук — ГМ и Кодер\n{prefix} изменить цены КАТЕГОРИЯ 5000/аук — ГМ и Кодер\n{prefix} сокр ПРЕДМЕТ = СОКРАЩЕНИЕ — ГМ и Кодер\n{prefix} сокр расправа — добавить короткое название (ГМ/Кодер)\nчистыми з100 / о100 — сумма передачи\nгрязными з4000 / о500 — сумма получения\n/меню — открыть меню в ЛС\n/обновить клавиатуру — восстановить меню.'),back('help')
 if which=='help_admin':return ('👮 Команды Кодера (в чате):\n/подключить гильдию НАЗВАНИЕ — подключение текущей беседы\n/гм ссылка/пересыл/ответом — назначить ГМ этой гильдии\n\n👑 Команды ГМ (в чате):\n/офицер ссылка/пересыл/ответом — назначить Офицера\n/разжаловать ссылка/пересыл/ответом — сбросить должность\n/префикс ТЕКСТ — изменить префикс\n/префикс баланс /инфо — сменить команду баланса (ГМ/Кодер)\n/комиссия вкл или выкл — компенсация комиссии вывода\n\n📩 Команды через группу ГИ:\n/лимит предметов ПРЕДМЕТ/ЛИМИТ — задать лимит (строки через перенос)\n/рассылка ТЕКСТ — отправить объявление подписанным игрокам данной гильдии'),back('help')
 if which=='help_more':return ('ℹ️ Дополнительные команды:\n/лимит предметов — задать лимиты склада\n/обновить клавиатуру — восстановить ЛС-меню\nУправление валютой и складом появится после подключения индивидуального API-токена гильдии.'),back('help')
 if which=='help_books':return ('📚 Жор книг — список книг и интересов участников.\n/жор — список книг и количество игроков.\n+жор НАЗВАНИЕ — добавить книгу в личный список.\n-жор НАЗВАНИЕ — убрать книгу из личного списка.\nМожно указать несколько книг через запятую.\nПример: +жор рассечение, слабое исцеление\n\nВажно: в боте есть система заказов, поэтому эта функция необязательна.'),back('help')
 if which=='settings':return header+'⚙️ Настройки гильдии'+('' if admin else '\nТолько просмотр, изменения доступны ГМ.'),[[button('🔔 Получать рассылки: '+('Вкл' if mailing_enabled(g['id'],uid) else 'Выкл'),'mailing_toggle','positive' if mailing_enabled(g['id'],uid) else 'negative')],[button('⚙️ Настройка гильдии','guild_settings')]]+back()
 if which=='guild_settings':return header+'⚙️ Список настроек',[[button('🌐 Глобальные настройки','global')],[button('💳 Валюта','currency'),button('💰 Налоги','tax')],[button('📦 Лимиты','limits')],[button('🚧 Доступы','access')]]+back('settings')
 if which=='global':
  return (header+'🌐 Глобальные настройки\\n❓ Ответы на загадки: '+('🟢 Вкл' if cfg.get('riddles') else '🔴 Выкл'),
   [[button('🛒 Префикс склада','prefix_warehouse'),button('🔑 Префикс команд','prefix_command'),button('🏧 Баланс','prefix_balance')],
    [button('💸 Скидка аукциона','auction'),button('💎 Цена 1 осколка','shard')],
    [button('👌 Комиссия склада','commission'),togg('❓ Ответы на загадки','riddles',cfg)],
    [button('📢 Уведомления','notice_settings')]]+back('guild_settings'))
 if which=='notice_settings':
  enabled=sum(bool(cfg.get('notice_'+code,False)) for code,_ in NOTICE_TYPES)
  rows=[[togg(label,'notice_'+code,cfg) for code,label in NOTICE_TYPES[i:i+2]]
        for i in range(0,len(NOTICE_TYPES),2)]
  return (f'📢 Уведомления гильдии\nВключено: {enabled} из {len(NOTICE_TYPES)}.\n'
          '🟢 Получать события, 🔴 Не получать.', rows+back('global'))

 if which=='currency':
  mode=('💎 Основная валюта: осколки. Добавленные валюты временно не используются.'
        if cfg.get('shards_enabled') else
        '🏦 Добавленные валюты доступны в зависимости от выбранного режима.')
  return header+'💳 Настройки валюты\n'+mode,[[togg('💎 Выкл осколки' if cfg.get('shards_enabled') else '💎 Вкл осколки','shards_enabled',cfg)],[togg('🏦 Несколько валют','multi_currency',cfg)],[button('📝 Названия/смайлики валют','currency_names')],[button('📚 Категории предметов','categories')]]+back('guild_settings')
 if which=='currency_names':
  names=cfg.get('currency_names', DEFAULTS['currency_names'])
  configured=cfg.get('currency_configured', [])
  # Existing placeholder names are not user-configured currencies.
  # Legacy custom names remain visible even before currency_configured existed.
  current_rows=[]
  for i, value in enumerate(names[:3]):
   if not value:continue
   explicitly_set=(i+1 in configured or str(i+1) in configured)
   legacy_custom=(value != DEFAULTS['currency_names'][i])
   if explicitly_set or legacy_custom:
    current_rows.append(f'{i+1}. {value}')
  current='\n'.join(current_rows) if current_rows else 'Пока нет добавленных валют.'
  return ('📝 Раздел изменения названия и смайлика валюты.\n\n'
          '🔶 Команда: /валюта НОМЕР = НАЗВАНИЕ/СМАЙЛИК\n'
          '🔸 НОМЕР — номер валюты: 1, 2 или 3.\n'
          '🔸 НАЗВАНИЕ — название валюты.\n'
          '🔸 СМАЙЛИК — значок валюты, принимается после символа /.\n'
          '❗ Пробел между / и смайликом не требуется.\n\n'
          'Пример: /валюта 1 = Золото/🪙\n'
          'Отключение дополнительной валюты: /валюта 3 = -\n'
          'Основную валюту №1 отключить нельзя. Балансы не удаляются.\n\n'
          'Текущие валюты:\n'+current+'\n\n'
          '◼️ Требуемая роль: ГМ и выше.'),back('currency')
 if which in ('categories','categories:2'):
  # VK inline keyboards allow at most five rows. Two pages keep category
  # buttons wide enough to tap and leave a persistent navigation row.
  icons=['📕','📘','🔔','🪴','🪵','🗺️','💍','🛡️','🐾','🍥']
  colors={1:'⬜',2:'🟩',3:'🟥'}
  vk_colors={1:'secondary',2:'positive',3:'negative'}
  shards_only=bool(cfg.get('shards_enabled',False))
  active=active_currency_numbers(cfg)
  names=cfg.get('currency_names') or DEFAULTS['currency_names']
  def currency_title(slot):
   name=names[slot-1] if len(names)>=slot else None
   parts=str(name or '').split(' ',1)
   return (parts[1] if len(parts)==2 else (parts[0] if parts else 'Валюта'))
  legend=('💎 — Осколки (основная валюта)\n'
          'Другие валюты сохранены, но отключены в режиме осколков.'
          if shards_only else
          '\n'.join(f'{colors[n]} — {currency_title(n)} (валюта №{n})' for n in active))
  assignments=cfg.get('category_currency') or {}
  page=2 if which=='categories:2' else 1
  offset=(page-1)*5
  rows=[]
  for j in range(offset,min(offset+5,len(CATS))):
   cat=CATS[j]
   try:slot=int(assignments.get(cat,1))
   except (ValueError,TypeError):slot=1
   if slot not in active:slot=1
   if shards_only:
    label=f'{icons[j]} {cat} · 💎 Осколки'
    action='categories:2' if page==2 else 'categories'
    rows.append([button(label,action,'secondary')])
   else:
    label=f'{icons[j]} {cat} · {colors[slot]} {currency_title(slot)} ({slot})'
    rows.append([button(label,'cat:'+cat+':'+str(cfg.get('_rev',0)),vk_colors[slot])])
  # Five category rows plus navigation would exceed VK's five-row limit.
  # Pack two categories per row, then one navigation row and one back row.
  packed=[r[0] for r in rows]
  rows=[[packed[i],packed[i+1]] if i+1<len(packed) else [packed[i]]
        for i in range(0,len(packed),2)]
  rows.append([button('◀ Стр. 1','categories') if page==2 else button('Стр. 2 ▶','categories:2')])
  return 'Выбор валюты для категорий (стр. '+str(page)+'/2):\n'+legend,rows+back('currency')
 if which=='tax':
  guild_taxes.ensure_schema(DB,LOCK)
  with LOCK:
   mode=DB.execute('SELECT cumulative FROM guild_tax_mode WHERE guild_id=?',(g['id'],)).fetchone()
  cumulative=bool(mode and mode[0])
  return (header+'💰 Налоговая служба\n📅 Учёт по неделям.\n🏅 Элитки и 🪙 золото отдельно.\nСбор из подтверждённых логов ГМ.',[
    [button('📋 Налоговые счета','tax_list'),button('⚙️ Настройки','tax_rules')],
    [button('📌 Льготы/Штрафы','tax_penalties')],
    [button('Разовый','tax_once:'+str(cfg.get('_rev',0)),'negative' if cumulative else 'positive'),button('Накопительный','tax_acc:'+str(cfg.get('_rev',0)),'positive' if cumulative else 'negative')]
   ]+back('guild_settings'))
 if which=='tax_rules':return guild_taxes.settings_text(DB,LOCK,g['id']),back('tax')
 if which=='tax_account':return guild_taxes.account_text(DB,LOCK,g['id'],uid),back('tax')
 if which=='tax_list':
  answer=guild_taxes.handle(DB,LOCK,g['id'],uid,{'text':'/налоги'},has(g['id'],uid,'ГМ'))
  return answer or 'Налоговая ведомость недоступна.',back('tax')
 if which=='tax_penalties':
  rows=tax_multiplier_rows(g['id'])
  lines=['🌟 Список людей, имеющих персональные налоговые множители:']
  if not rows:lines.append('Нет ручных льгот или штрафов.')
  for item in rows:
   person=item['vk_id']
   label=vname(vk,person) if vk else str(person)
   lines.append(f'└ {item["gold"]:g}🌕  {item["trophies"]:g}🏅: [id{person}|{label}]')
  lines.extend(['','ℹ️ ГМ и Кодер: ответом, пересылом или со ссылкой VK:',
   '/налог личные множители = 1/1',
   'Золото/репа: 0 — освобождение, 1 — стандарт, больше 1 — штраф.',
   '/налог добавить = +2/+30',
   'Плюс начисляет, минус списывает уплаченный налог текущей недели.'])
  return '\n'.join(lines)[:3900],back('tax')
 if which=='limits':
  return header+'📦 Настройка лимитов склада:',[[button('📦 Посмотреть лимиты','limits_categories')],[button('📦 Лимит предметов на складе','limits_edit')]]+back('guild_settings')
 if which=='limits_categories' or which.startswith(('limits_page:','limits_cat:')):
  # One-click read-only view. Never call WellDungeon for admin settings.
  # Page size prevents VK from truncating a message with a large LibItems catalog.
  page=int(which.split(':',1)[1]) if which.startswith('limits_page:') and which.split(':',1)[1].isdigit() else 0
  limited,unlimited,warning=warehouse_limit_display(cfg)
  records=[('✅',cat,name,f'{qty} шт.') for cat,name,qty in limited]
  records += [('➖',cat,name,'без лимита') for cat,name in unlimited]
  batch=20
  total_pages=max(1,(len(records)+batch-1)//batch)
  page=min(page,total_pages-1)
  subset=records[page*batch:(page+1)*batch]
  lines=['📦 Лимиты склада',
         f'✅ С лимитом: {len(limited)}   ➖ Без лимита: {len(unlimited)}',
         f'📄 Страница {page+1}/{total_pages}','']
  previous=None
  for icon,cat,name,value in subset:
   group=('✅ Установленные лимиты' if icon=='✅' else '➖ Предметы без лимита')
   if group!=previous:lines.extend([group]);previous=group
   lines.append(f'{icon} {limit_category_icon(cat)}{name} — {value}')
  if not subset:lines.append('Список предметов пуст.')
  if warning:lines.extend(['',warning])
  lines.extend(['','ℹ️ Значение -1 = без лимита. Это настройки, не остаток склада.'])
  buttons=[]
  nav=[]
  if page>0:nav.append(button('◀️ Назад','limits_page:'+str(page-1)))
  if page+1<total_pages:nav.append(button('Вперёд ▶️','limits_page:'+str(page+1)))
  if nav:buttons.append(nav)
  buttons+=back('limits')
  return '\n'.join(lines)[:3900],buttons
 if which=='limits_edit':
  return ('📦 Раздел настройки лимитов склада:\n'
   '🔶 Команда: /лимит предметов (перенос строки)\n'
   '    предмет/лимит\n    предмет/лимит\n\n'
   'ℹ️ Можно вводить несколько разных предметов сразу\n'
   'ℹ️ Установить -1 для отключения\n'
   '❗ Также можно задать одинаковый лимит сразу для всей категории предметов.\n'
   'Доступные категории: '+', '.join("'"+c.lower()+"'" for c in CATS)+'.'),back('limits')
 if which=='access':
  opts=[('📦 Взятие со склада','access_withdraw'),('📚 Выдача книг','access_books'),('💳 Передача валюты','access_transfer'),('🪙 Золото ➡️ Валюта','access_gold_to_currency'),('💳 Валюта ➡️ Золото','access_currency_to_gold'),('🏰 Другие гильдии','access_other_guilds')]
  return header+'📦 Состояние доступности склада\n🟢 — разрешено, 🔴 — запрещено\nВыдача разрешена только при наличии средств и подтверждённого остатка склада.',[[togg(n,k,cfg)] for n,k in opts]+back('guild_settings')
 if which=='prefix_warehouse':
  return (f'🛒 Префикс склада гильдии «{name}»\n'
          f'Текущее значение: {cfg["warehouse_prefix"]}\n\n'
          'Чтобы изменить, напиши в ЛС сообщества:\n'
          '/префикс склада НОВЫЙ\n'
          'Например: /префикс склада хочу'),back('global')
 if which=='prefix_command':
  return (f'🔑 Префикс команд гильдии «{name}»\n'
          f'Текущее значение: {cfg["command_prefix"]}\n\n'
          'Чтобы изменить, напиши в ЛС сообщества:\n'
          '/префикс команд НОВЫЙ\n'
          'Например: /префикс команд банк'),back('global')
 if which=='prefix_balance':
  return (f'🏧 Команда баланса гильдии «{name}»\n'
          f'Текущее значение: {balance_command(cfg)}\n\n'
          'Изменить: /префикс баланс /инфо\n'
          'Сбросить: /префикс баланс сброс\n'
          'Доступно ГМ и Кодеру в чате или ЛС сообщества.'),back('global')
 if which=='auction':
  discount=int(cfg.get('auction_discount',10))
  slices=int(cfg.get('auction_scan_hours',15))//3
  slices=max(1,min(24,slices))
  return (f'📝 Раздел изменения скидки аукциона.\n\n'
          f'🔷Текущая скидка: {discount}%\n'
          f'🔷Текущий срез: {slices} ({slices} × 3 = {slices*3} часов)\n\n'
          '🔶Команда: /скидка аукциона ЧИСЛО\n'
          'Положительное число снижает цену, отрицательное повышает.\n'
          'Пример: 5 — дешевле на 5%; -5 — дороже на 5%; 0 — без изменения.\n\n'
          '🔶Команда: /срез аукциона 5\n'
          'Снимок цен сохраняется раз в 3 часа, последние 24 снимка.\n'
          'Число 5 — среднее последних 5 снимков и публикация\n'
          'корректировки в гильдейский чат каждые 15 часов.\n'
          'В скобках показывается изменение относительно предыдущей публикации.\n'
          'Для автоматических сообщений включи уведомление «Аукцион».\n\n'
          '🔐 Требуемая роль: ГМ и выше.'),back('global')
 if which=='shard':
  return (f'📝 Раздел изменения цены осколков.\n\n'
          f'🔹 Текущая цена: {int(cfg.get("shard_price",520))}\n\n'
          '🔶 Команда: /цена осколка = ЦЕНА\n'
          '  🔸 Цена — стоимость одного осколка в гильдейской валюте.\n'
          '  ❗ Цена ОДНОГО осколка.\n\n'
          '🔐 Требуемая роль: ГМ и выше.'),back('global')
 if which=='commission':
  return (f'📝 Раздел изменения комиссии склада.\n\n'
          f'🔹 Текущая комиссия: {cfg.get("warehouse_commission",5)}%\n\n'
          '🔶 Команда: /комиссия склада = ПРОЦЕНТ\n'
          '  🔸 ПРОЦЕНТ — процент от цены предмета, который склад забирает себе.\n\n'
          '🔐 Требуемая роль: ГМ и выше.'),back('global')
 return screen(g,uid,'home',vk)

def current_guild(uid):
 # Coder has global access without a row in members. Keep a stable default
 # even if prefs was never set or was removed during a database migration.
 p=fetch('SELECT guild_id FROM prefs WHERE vk_id=?',(uid,))
 if p and p['guild_id']:
  g=fetch('SELECT * FROM guilds WHERE id=?',(p['guild_id'],))
  if g and (member(g['id'],uid) or uid in CODER):return g
 if uid in CODER:
  g=fetch('SELECT * FROM guilds ORDER BY id LIMIT 1')
  if g:
   execute('INSERT INTO prefs(vk_id,guild_id,screen) VALUES(?,?,?) ON CONFLICT(vk_id) DO UPDATE SET guild_id=excluded.guild_id',(uid,g['id'],'home'))
  return g
 rows=allrows('SELECT g.* FROM guilds g JOIN members m ON m.guild_id=g.id WHERE m.vk_id=?',(uid,))
 return rows[0] if len(rows)==1 else None

def choose_guild(vk,uid,edit_cmid=None):
 gs=allrows('SELECT g.* FROM guilds g JOIN members m ON m.guild_id=g.id WHERE m.vk_id=?',(uid,))
 if uid in CODER:gs=allrows('SELECT * FROM guilds ORDER BY id')
 if not gs:
  message=('👑 Вы Кодер. Регистрация не требуется.\n\n'
           'Гильдия пока не подключена. Добавь бота в её чат и напиши:\n'
           '/подключить гильдию НАЗВАНИЕ') if uid in CODER else '❌ Вы не зарегистрированы в этой гильдии'
  return edit_menu(vk,uid,edit_cmid,message) if edit_cmid else send(vk,uid,message)
 return (edit_menu(vk,uid,edit_cmid,'🏰 Выбери гильдию:',[[button(g['name'],'select:'+str(g['id']))] for g in gs][:15]) if edit_cmid else send(vk,uid,'🏰 Выбери гильдию:',[[button(g['name'],'select:'+str(g['id']))] for g in gs][:15]))

def coder_market_command(vk,peer,uid,txt):
 """Private messages only. Catalog changes require a Coder."""
 t=txt.strip()
 if not re.match(r'^/?(?:аук\b|обновить\s+либитемс\b)',t,re.I):return False
 if uid not in CODER:
  send(vk,peer,'⛔ Только Кодер может управлять рынком.');return True
 try:
  if re.fullmatch(r'/?обновить\s+либитемс\s*',t,re.I):
   n,added=market_items.update_libitems(WD_TOKEN)
   send(vk,peer,f'✅ LibItems обновлён: {n} предметов, новых ID: {added}.\nВ категорийный рынок новые предметы не добавляются автоматически.')
   return True
  if re.fullmatch(r'/?аук\s+(?:категории|помощь)\s*',t,re.I):
   send(vk,peer,'📦 Категории: '+', '.join(market_items.CATEGORIES.values())+'\n'
        'Добавить: /аук добавить КАТЕГОРИЯ ССЫЛКА1, ССЫЛКА2, ...\n'
        'Удалить: /аук удалить КАТЕГОРИЯ ССЫЛКА\n'
        'Установить цену вручную: /аук цена ID СУММА (можно ссылку вместо ID)\n'
        'Переименовать: /аук название ID | НАЗВАНИЕ\n'
        'Короткие фразы: /аук алиас ID | му, мощный\n'
        'Посмотреть: /аук список [КАТЕГОРИЯ]\n'
        'Обновить справочник: /обновить либитемс')
   return True
  if re.fullmatch(r'/?аук\s+статус\s*',t,re.I):
   total,priced,lib=market_items.status()
   st=market_items.market_status()
   send(vk,peer,f'📦 Новый каталог: {total} предметов\n✍️ Ручные цены: {priced}\n📚 LibItems: {lib}\n🌐 Сбор: {st.get("state","не запускался")}\nОбработано: {st.get("scanned",0)}/{total}\nИсторий: {st.get("with_history",0)}\nОшибок: {st.get("errors",0)}\n{st.get("message","")}')
   return True
  if re.match(r'^/?аук\s+список(?:\s|$)',t,re.I):
   cat=re.sub(r'^/?аук\s+список\s*','',t,flags=re.I).strip()
   arr=market_items.list_items(cat or None)
   lines=[f'{x["item_id"]} — {market_items.display_icon(x)} {x["title"]} [{market_items.CATEGORIES[x["category"]]}] — {x["price"] if x["price"] is not None else "нет цены"}' for x in arr]
   send(vk,peer,('📦 Предметов: '+str(len(arr))+'\n'+'\n'.join(lines[:45]))[:3700]);return True
  m=re.fullmatch(r'/?аук\s+добавить\s+(\S+)\s+(.+)',t,re.I|re.S)
  if m:
   added=market_items.add_many(m.group(1),m.group(2))
   newly=sum(not old for _,_,old in added)
   moved=len(added)-newly
   details='\n'.join(f'• {iid} — {title}' for iid,title,_ in added[:25])
   if len(added)>25:details+=f'\n… и ещё {len(added)-25}'
   send(vk,peer,(f'✅ Категория «{market_items.CATEGORIES[market_items.category(m.group(1))]}»\n'
       f'Новых: {newly}; уже были: {moved}; уникальных ID: {len(added)}\n'
       f'{details}\nРучные цены сохранены.')[:3800])
   return True
  m=re.fullmatch(r'/?аук\s+удалить\s+(\S+)\s+(\S+)\s*',t,re.I)
  if m:
   removed=market_items.remove(m.group(1),m.group(2))
   send(vk,peer,'✅ Удалён из нового каталога.' if removed else 'Предмет в указанной категории не найден.');return True
  m=re.fullmatch(r'/?аук\s+цена\s+(\S+)\s+(\d{1,13})\s*',t,re.I)
  if m:
   iid,price=market_items.set_price(m.group(1),m.group(2))
   send(vk,peer,f'✅ Цена ID {iid}: {price}');return True
  m=re.fullmatch(r'/?аук\s+алиас\s+(\S+)\s*\|\s*(.+)',t,re.I|re.S)
  if m:
   iid,aliases=market_items.set_aliases(m.group(1),m.group(2))
   send(vk,peer,f'✅ ID {iid}: короткие фразы — '+', '.join(aliases));return True
  m=re.fullmatch(r'/?аук\s+название\s+(\S+)\s*\|\s*(.+)',t,re.I|re.S)
  if m:
   iid,title=market_items.rename(m.group(1),m.group(2))
   send(vk,peer,f'✅ ID {iid}: {title}');return True
  send(vk,peer,'ℹ️ Напиши /аук помощь для списка команд.');return True
 except (ValueError,RuntimeError,requests.RequestException) as exc:
  # Do not print private URLs/tokens from errors.
  send(vk,peer,'❌ '+(str(exc) if isinstance(exc,ValueError) else 'Не удалось обновить справочник, проверь WD_TOKEN и подключение к API.'))
  return True

def auction_settings_command(vk,peer,uid,g,txt,respond,in_chat=False):
 """Guild-scoped auction commands in DM or guild chat; GMs and Coder only."""
 raw=txt.strip()
 if not re.match(r'^/?(?:скидка|срез)\s+аукциона(?:\s|=|$)',raw,re.I):
  return False
 if not has(g['id'],uid,'ГМ'):
  respond('⛔ Требуемая роль: ГМ и выше.');return True
 m=re.fullmatch(r'/?(скидка|срез)\s+аукциона\s*(?:=\s*)?([+-]?\d{1,3})\s*',raw,re.I)
 if not m:
  respond('Формат: /скидка аукциона -5 (дороже на 5%), /скидка аукциона 5 (дешевле на 5%) или /срез аукциона 5');return True
 kind=m.group(1).casefold();value=int(m.group(2))
 if kind=='скидка' and not -100<=value<=100:
  respond('⛔ Скидка должна быть от -100 до 100%. Отрицательное число увеличивает цену.');return True
 if kind=='срез' and not 1<=value<=24:
  respond('⛔ Срез должен быть от 1 до 24 (от 3 до 72 часов).');return True
 fresh=fetch('SELECT * FROM guilds WHERE id=?',(g['id'],))
 settings=jcfg(fresh)
 if kind=='скидка':
  settings['auction_discount']=value
  action='auction_discount'
  effect=(f'Цена гильдии дороже аукциона на {-value}%.' if value<0
          else f'Цена гильдии дешевле аукциона на {value}%.' if value>0
          else 'Цена гильдии равна аукционной цене.')
  msg=f'✅ Скидка аукциона установлена: {value}%. {effect} Капитал склада рассчитывается без скидки.'
 else:
  settings['auction_scan_hours']=3*value
  action='auction_scan_hours'
  msg=f'✅ Срез аукциона: {value} × 3 = {value*3} часов. Корректировки публикуются в чат с выбранным интервалом.'
 savecfg(g['id'],settings,uid,action)
 if in_chat:
  respond(msg)
 else:
  title,buttons=screen(fetch('SELECT * FROM guilds WHERE id=?',(g['id'],)),uid,'auction',vk)
  respond(msg+'\n\n'+title,buttons)
 return True


def handle_limits_command(vk, peer, uid, g, txt, respond):
 """Process warehouse limits from PM or an attached guild chat."""
 cfg=jcfg(g)
 if not has(g['id'],uid,'ГМ'):return respond('⛔ Нужны права ГМ.')
 lines=[line.strip() for line in txt.splitlines()[1:] if line.strip()]
 if not lines:
  return respond('🔶 Команда: /лимит предметов\nАдский гриб/10\nАдский корень/10\nили: Ингредиенты/Адский гриб/10\nЗначение -1 отключает лимит.')
 if len(lines)>100:return respond('❌ Максимум 100 строк за раз.')
 changes={};errors=[]
 for line in lines:
  try:
   parts=[p.strip() for p in line.rsplit('/',2)]
   if len(parts)==3:
    cat,title,raw=parts
    cat=next((c for c in CATS if c.casefold()==cat.casefold()),None)
   elif len(parts)==2:
    title,raw=parts;cat=limit_resolve_category(title)
   else:raise ValueError('Формат')
   n=int(raw)
   if cat is None:raise ValueError('Категория не распознана; укажи Категория/Предмет/Лимит')
   if not title or len(title)>100 or n < -1 or n>1000000:raise ValueError('Неправильное название или лимит')
   # Normalize known historical typo in the market catalog; all five small
   # ring names from /лимит предметов must match their price cards.
   if cat=='Кольца' and limit_normalize(title)=='малое кольцо концентраций':
    title='Малое кольцо концентрации'
   changes[cat+'/'+title]=n
  except (ValueError,TypeError) as exc:errors.append(line[:70]+' — '+str(exc))
 if errors:
  return respond('❌ Лимиты не изменены. Исправь строки:\n'+'\n'.join(errors[:12]))
 # Read the newest settings under lock: don't replace a concurrent edit
 # with a stale snapshot carried by the current VK event.
 with LOCK:
  newest=DB.execute('SELECT settings FROM guilds WHERE id=?',(g['id'],)).fetchone()
  if newest is None:return respond('❌ Гильдия не найдена.')
  latest=json.loads(newest['settings'])
  stored=latest.get('item_limits') or {}
  if not isinstance(stored,dict):stored={}
  # Drop obsolete spelling if the corrected canonical ring is supplied.
  if 'Кольца/Малое кольцо концентрации' in changes or 'Кольца/малое кольцо концентрации' in changes:
   for key in list(stored):
    if str(key).casefold()=='кольца/малое кольцо концентраций':
     stored.pop(key,None)
  stored.update(changes)
  latest['item_limits']=stored
  savecfg(g['id'],latest,uid,'limits')
 details='\n'.join(f'• {key.split("/",1)[1]}: {value} шт.' if value>=0 else f'• {key.split("/",1)[1]}: без лимита' for key,value in changes.items())
 return respond(f'✅ Лимиты сохранены: {len(changes)}\n{details}\nЗначение -1 отключает ограничение.')

_QUOTE_REFRESH=ThreadPoolExecutor(max_workers=2,thread_name_prefix='QuoteStockRefresh')
_QUOTE_REFRESH_LOCK=threading.Lock()
_QUOTE_REFRESH_PENDING=set()
_QUOTE_REFRESH_LAST={}
def _refresh_quote_stock(g):
 key=str(g['id'])
 try:warehouse_counts_for_guild(g)
 finally:
  with _QUOTE_REFRESH_LOCK:_QUOTE_REFRESH_PENDING.discard(key)
def _schedule_quote_stock(g):
 key=str(g['id']);now=time.monotonic()
 with _QUOTE_REFRESH_LOCK:
  if key in _QUOTE_REFRESH_PENDING or now-_QUOTE_REFRESH_LAST.get(key,-1000)<30:return
  _QUOTE_REFRESH_PENDING.add(key);_QUOTE_REFRESH_LAST[key]=now
  _QUOTE_REFRESH.submit(_refresh_quote_stock,g)

def unified_order_list(vk,m,g):
 uid=int(m['from_id']); gid=int(g['id']); peer=int(m['peer_id'])
 if uid not in CODER:return send(vk,peer,'⛔ Список заказов доступен Кодеру.')
 with LOCK:
  modern=DB.execute("SELECT * FROM guild_trade_orders WHERE guild_id=? AND status IN ('open','requested','processing','uncertain') ORDER BY id",(gid,)).fetchall()
  legacy=DB.execute("SELECT * FROM guild_book_preorders WHERE guild_id=? AND status IN ('pending','ready','reserving','sending','uncertain','returning') ORDER BY id",(gid,)).fetchall()
 if not modern and not legacy:return send(vk,peer,'📦 Список заказов\nАктивных заказов нет.')
 counts,available=fast_quote_stock(g)
 entries=[];shortages={}
 with LOCK:
  if available:
   for iid in {int(r['item_id']) for r in (*modern,*legacy)}:
    shortages[iid]=guild_trade_queue.total_shortage(DB,gid,iid,counts.get(iid,0))
  for r in modern:
   rem=max(0,int(r['quantity'])-int(r['delivered']))
   if not rem:continue
   collected,_=guild_trade_queue.progress(DB,r,counts if available else None)
   status={'requested':'в очереди выдачи','processing':'выдаётся','uncertain':'ожидает подтверждения'}.get(r['status'])
   status=status or ('готов к выдаче' if collected==rem else 'в сборке')
   entries.append((int(r['id']),int(r['vk_id']),str(r['title']),rem,collected,status,'Торгового логова',int(r['item_id'])))
  for r in legacy:
   rem=max(0,int(r['quantity'])-int(r['delivered_quantity']))
   if not rem:continue
   collected=min(rem,max(0,int(r['reserved_quantity'])))
   status={'ready':'готов к выдаче','reserving':'резервируется','sending':'выдаётся','uncertain':'ожидает подтверждения','returning':'возвращается'}.get(r['status'],'в сборке')
   entries.append((int(r['id']),int(r['vk_id']),str(r['item_title']),rem,collected,status,'ГИ',int(r['item_id'])))
 names={}; page='📦 Список заказов'
 for oid,owner,title,rem,collected,status,source,iid in sorted(entries,key=lambda r:(r[0],r[6])):
  if owner not in names:names[owner]=vname(vk,owner).replace('|',' ').replace(']',' ')
  missing=str(shortages[iid])+' шт.' if iid in shortages else 'неизвестно'
  block=f'\n\n🛒 Заказ {source} №{oid} {status}: {title} — {rem} шт.\nНе хватает: {missing}\nЗаказчик [id{owner}|{names[owner]}].'
  if len(page)+len(block)>3800:send(vk,peer,page);page='📦 Список заказов (продолжение)'
  page+=block
 return send(vk,peer,page)

def fast_quote_stock(g):
 # Cache helpers are optional across warehouse module versions.
 key=str(g['id'])
 cache=getattr(guild_warehouse,'_inventory_cache',None)
 cache_lock=getattr(guild_warehouse,'_lock',None)
 if isinstance(cache,dict) and cache_lock is not None:
  with cache_lock:
   hit=cache.get(key)
   if hit and time.monotonic()-hit[0]<30:return hit[1],True
 saved=getattr(guild_warehouse,'_saved_inventory_counts',None)
 if callable(saved):
  try:
   counts,available=saved(key)
   if available:
    _schedule_quote_stock(g)
    return counts,True
  except Exception:
   LOG.warning('Quote snapshot unavailable; using public warehouse reader',exc_info=True)
 return warehouse_counts_for_guild(g)

def guild_market_price(query,g,*,fast=True,viewer_uid=None):
 """Read-only quote with real warehouse inventory (if available)."""
 # Upgrade the historical typo before quoting. It previously made the
 # configured ring limit invisible to price, warehouse and auto-return.
 with LOCK:
  current=DB.execute('SELECT settings FROM guilds WHERE id=?',(g['id'],)).fetchone()
  if current is not None:
   stored=json.loads(current['settings'])
   limits=stored.get('item_limits') or {}
   if isinstance(limits,dict):
    bad=[k for k in limits if str(k).casefold()=='кольца/малое кольцо концентраций']
    canonical='Кольца/Малое кольцо концентрации'
    if bad:
     if not any(str(k).casefold()==canonical.casefold() for k in limits):
      limits[canonical]=limits[bad[-1]]
     for key in bad:limits.pop(key,None)
     stored['item_limits']=limits
     stored['_rev']=int(stored.get('_rev',0))+1
     DB.execute('UPDATE guilds SET settings=? WHERE id=?',(json.dumps(stored,ensure_ascii=False),g['id']))
     DB.commit()
 fresh=fetch('SELECT * FROM guilds WHERE id=?',(g['id'],))
 cfg=jcfg(fresh or g)
 # Guild-wide discount, independent of personal shop status.
 patron_active=guild_tenant.is_home(g['id'])
 item,error=guild_market_controls.quote_any_item(query,int(g["id"]))
 if item is None:
  if error=='ambiguous':
   choices=guild_market_controls.human_price_options(query,int(g['id']))
   counts,available=fast_quote_stock(g) if fast else warehouse_counts_for_guild(g)
   answers=[]
   for title,_ in choices:
    variant,_=guild_market_controls.quote_any_item(title,int(g['id']))
    if variant:
     quote_text=guild_price_view.format_guild_quote(title,cfg,counts,available,guild_id=int(g['id']),resolved_item=variant,patron_active=patron_active)
     answers.append(f'🔹 {title}\n'+str(quote_text or 'Цена не установлена'))
   return '\n\n'.join(answers) if answers else '❌ Цена не установлена.'
  return '❌ Предмет не найден в каталоге WellDungeon. Проверь название.'
 counts,available=fast_quote_stock(g) if fast else warehouse_counts_for_guild(g)
 return guild_price_view.format_guild_quote(query,cfg,counts,available,guild_id=int(g["id"]),resolved_item=item,patron_active=patron_active)

def dm(vk,m,edit_cmid=None):
 uid=int(m['from_id']);peer=int(m['peer_id']);txt=(m.get('text') or '').strip();t=txt.lower()
 if t in ('/токен колодца','токен колодца'):
  return send(vk,peer,'🔐 Напиши команду /токен колодца в личные сообщения [id621499736|кодеру]. Подключение токенов выполняется только там.')
  # GUILD_AUTOUPDATER_V1: local packages, coder-only, private messages.
 if t == '/обновить' or t.startswith('/обновить '):
  import guild_updater
  if uid not in CODER:
   return send(vk,peer,'⛔ Команда доступна только Кодеру.')
  parts=txt.split(maxsplit=1)
  if len(parts)==1:
   # GUILD_AUTOUPDATER_LATEST_V1
   try:
    result=guild_updater.request_latest(__import__('pathlib').Path(__file__).resolve().parent,uid)
    if result is None:
     return send(vk,peer,'✅ Новых обновлений нет. Уже установлена последняя версия.')
    return send(vk,peer,'📦 Обновление '+result+' принято. Установка и перезапуск запускаются управляющим процессом.')
   except Exception as exc:
    return send(vk,peer,'❌ Автообновление: '+str(exc)[:240])
  try:
   guild_updater.request(__import__('pathlib').Path(__file__).resolve().parent,parts[1].strip(),uid)
   return send(vk,peer,'✅ Пакет принят. Управляющий процесс остановит бота и применит обновление.')
  except Exception as exc:
   return send(vk,peer,'❌ Обновление не принято: '+str(exc)[:240])
 if t in ('/кодер','кодер'):
  return send(vk,peer,(f'👑 Кодер подтверждён. VK ID: {uid}. Группа: {GROUP}.' if uid in CODER else f'⛔ VK ID {uid} не назначен Кодером.'))
 if t.startswith(('/налог личные множители','/налог добавить')):
  tax_g=current_guild(uid)
  if not tax_g:return send(vk,peer,'❌ Выбери гильдию.')
  return send(vk,peer,personal_tax_command(vk,m,tax_g,uid))
 if (t in ('налог','/налог','/мой налог','/налоги','налоги')
      or t.startswith('/налог ') or t.startswith('налог ')) and not t.startswith('/налог личные множители'):
  tax_g=current_guild(uid)
  if not tax_g:return send(vk,peer,'❌ Выбери гильдию для налогового счёта.')
  if t in ('/мой налог',):return send(vk,peer,guild_taxes.account_text(DB,LOCK,int(tax_g['id']),uid))
  tax_message=dict(m,_verified_tax_sender=-182985865)
  tax_result=guild_taxes.handle(DB,LOCK,int(tax_g['id']),uid,tax_message,has(int(tax_g['id']),uid,'ГМ'))
  if tax_result:return send(vk,peer,tax_result)
  if t in ('налог','/налог'):return
 if t=='/заказы':
  order_g=current_guild(uid)
  if not order_g:return send(vk,peer,'❌ Выбери гильдию.')
  try:return unified_order_list(vk,m,order_g)
  except Exception:
   LOG.exception('Private order list failed')
   return send(vk,peer,'❌ Не удалось получить список заказов.')
 if coder_market_command(vk,peer,uid,txt):return
 if re.match(r'^/?цена(?:\s|$)',txt,re.I):
  item=re.sub(r'^/?цена\s*','',txt,count=1,flags=re.I).strip()
  g_price=current_guild(uid)
  if not item:return send(vk,peer,'Формат: Цена название предмета')
  if g_price:answer=guild_market_price(item,g_price,viewer_uid=uid)
  else:
   answer=market_items.format_price(item) or '❌ Для цены предметов из полного каталога сначала зарегистрируйся в ГИ.'
  return send(vk,peer,answer)
 def emit(vk,peer,text,rows=None):
  return edit_menu(vk,peer,edit_cmid,text,rows) if edit_cmid else send(vk,peer,text,rows)

 pay=m.get('payload');code=None
 if pay:
  try:code=(pay if isinstance(pay,dict) else json.loads(pay)).get('u')
  except Exception:pass
 text_map={
  '🖥️главное меню гильдии':'home','главное меню гильдии':'home','⬅️ назад':'home','назад':'home',
  'профиль':'profile','👤 профиль':'profile',
  'настройки':'settings','⚙️ настройки':'settings',
  'оплата':'payment','💳 оплата':'payment','/оплата':'payment',
  'помощь':'help','ℹ️ помощь':'help'
 }
 code=code or text_map.get(t)
 if t in ('/гильдии','/гильдия'):return choose_guild(vk,uid,edit_cmid)
 # VK's initial 'Начать' button can send text without a slash.
 if t in ('начать','start','/start','/начать') and not edit_cmid:set_bottom_keyboard(vk,uid);code='home'
 if code and code.startswith('select:'):
  gid=int(code.split(':')[1]);g=fetch('SELECT * FROM guilds WHERE id=?',(gid,))
  if not g or (not member(gid,uid) and uid not in CODER):return emit(vk,peer,'❌Вы не зарегистрированы в этой гильдии')
  execute('INSERT INTO prefs(vk_id,guild_id,screen) VALUES(?,?,?) ON CONFLICT(vk_id) DO UPDATE SET guild_id=excluded.guild_id,screen=excluded.screen',(uid,gid,'home'))
  title,rows=screen(g,uid,'home',vk);return emit(vk,peer,title,rows)
 g=current_guild(uid)
 if g:
  bank_text,prefixed=chat_prefix_command(txt,jcfg(g).get('command_prefix','банк'))
  if prefixed and manual_bank_command(vk,m,g,jcfg(g),bank_text):return
 # Private-only automatic registration: a WD token never belongs in the guild chat.
 if txt.startswith('wd1_'):
  return send(vk,peer,'🔐 WD-токен для АПО отправляй только [id621499736|кодеру] в личные сообщения VK.\nПосле проверки кодер подключит тебя к системе. В ЛС сообщества WD-токены больше не принимаются.')
 if g and (txt.lower().startswith(('/баф','/апо','я оплачиваю')) or ((m.get('payload') or '').find('apo_payout') >= 0 if isinstance(m.get('payload'),str) else False)):
  if guild_buffs.dm(vk,m,g,DB,LOCK,lambda message:send(vk,peer,message),has,member,WD_TOKEN,coder_ids=CODER):return
 if not g:return choose_guild(vk,uid,edit_cmid) if uid in CODER else send(vk,peer,'❌Вы не зарегистрированы в этой гильдии')
 balance_reply=balance_prefix_setting(g,uid,txt)
 if balance_reply is not None:return emit(vk,peer,balance_reply)
 if code=='payment' or (code and code.startswith('payment:')):
  notice=payment_change(g,uid,code)+'\n\n' if code.startswith('payment:') else ''
  title,rows=payment_screen(g,uid)
  return emit(vk,peer,notice+title,rows)
 if book_interest(vk,m,g):return
 if t in ('/старт','/меню','/обновить клавиатуту','/обновить клавиатуру'):
  if not edit_cmid and t in ('/меню','/старт','/обновить клавиатуту','/обновить клавиатуру'):set_bottom_keyboard(vk,uid)
  code='home'
 lower=txt.casefold()
 if lower == '/рассылка' or lower.startswith('/рассылка ' ) or lower.startswith('/рассылка\n'):
  if not has(g['id'],uid,'ГМ'):
   return send(vk,peer,'⛔ Рассылку может отправлять только ГМ или Кодер.')
  body=txt[len('/рассылка'):].strip()
  if not body:
   return send(vk,peer,'Формат: /рассылка ТЕКСТ ОБЪЯВЛЕНИЯ')
  if len(body)>2800:
   return send(vk,peer,'⛔ Объявление слишком длинное (максимум 2800 символов).')
  members=allrows('SELECT vk_id FROM members WHERE guild_id=? ORDER BY vk_id',(g['id'],))
  recipients={int(x['vk_id']) for x in members}
  allowed=[x for x in sorted(recipients) if mailing_enabled(g['id'],x)]
  if len(allowed)>1000:
   return send(vk,peer,'⛔ Слишком много адресатов. Для крупных гильдий требуется очередь рассылки.')
  sent=failed=0
  for target in allowed:
   try:
    result=vk.messages.send(peer_id=target,random_id=random.randint(1,2147483647),message=f'📢 Объявление гильдии «{g["name"]}»\n\n{body}',disable_mentions=1)
    if result:sent+=1
    else:failed+=1
   except Exception:
    failed+=1
    LOG.warning('Mail delivery error guild=%s recipient=%s',g['id'],target)
   time.sleep(0.4)
  execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',(g['id'],uid,'guild_mailing',json.dumps({'sent':sent,'failed':failed,'eligible':len(allowed)},ensure_ascii=False)))
  return send(vk,peer,f'📢 Рассылка завершена.\n✅ Доставлено: {sent}\n❌ Не доставлено: {failed}\nОтключившим рассылку сообщения не отправлялись.')
 if t.startswith('/лимит предметов'):
  return handle_limits_command(vk,peer,uid,g,txt,lambda message: emit(vk,peer,message))
 if auction_settings_command(vk,peer,uid,g,txt,lambda message,rows=None:emit(vk,peer,message,rows)):
  return
 if t.startswith('/валюта'):
  if not has(g['id'],uid,'ГМ'):
   return emit(vk,peer,'⛔ Требуемая роль: ГМ и выше.')
  remove=re.fullmatch(r'/валюта\s+([123])\s*=\s*-\s*',txt,flags=re.I)
  match=re.fullmatch(r'/валюта\s+([123])\s*=\s*([^/\n]{1,50})/([^/\n]{1,16})',txt,flags=re.I)
  if not remove and not match:
   return emit(vk,peer,'Формат: /валюта 1 = Золото/🪙\nОтключение: /валюта 3 = -')
  number=int((remove or match).group(1))
  if remove and number==1:
   return emit(vk,peer,'⛔ Основная валюта №1 обязательна и не может быть отключена.')
  if match:
   title=match.group(2).strip();symbol=match.group(3).strip()
   if not title or not symbol or any(ch.isspace() for ch in symbol):
    return emit(vk,peer,'Укажи название и значок. Например: /валюта 2 = Черепа/☠️')
   if any(unicodedata.category(ch)=='Cc' for ch in title+symbol) or len(symbol)>12:
    return emit(vk,peer,'Недопустимые символы или слишком длинный смайлик.')
  with LOCK:
   fresh=DB.execute('SELECT settings FROM guilds WHERE id=?',(g['id'],)).fetchone()
   cfg_new=json.loads(fresh['settings'])
   names=list(cfg_new.get('currency_names',DEFAULTS['currency_names']))
   while len(names)<3:names.append(DEFAULTS['currency_names'][len(names)])
   names[number-1]=None if remove else symbol+' '+title
   cfg_new['currency_names']=names
   configured={int(n) for n in cfg_new.get('currency_configured', []) if str(n) in ('1','2','3')}
   if remove:configured.discard(number)
   else:configured.add(number)
   cfg_new['currency_configured']=sorted(configured)
   if remove:
    # Disabled currencies are not selectable by item categories. Account balances
    # remain untouched so that re-enabling does not destroy existing value.
    catmap=cfg_new.get('category_currency',{})
    for category,selected in catmap.items():
     if str(selected)==str(number):catmap[category]=1
    cfg_new['category_currency']=catmap
   cfg_new['_rev']=int(cfg_new.get('_rev',0))+1
   DB.execute('UPDATE guilds SET settings=? WHERE id=?',(json.dumps(cfg_new,ensure_ascii=False),g['id']))
   DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
              (g['id'],uid,'currency_disable' if remove else 'currency_name',
               json.dumps({'number':number,'disabled':bool(remove)},ensure_ascii=False)))
   DB.commit()
  refreshed=fetch('SELECT * FROM guilds WHERE id=?',(g['id'],))
  title_text,buttons=screen(refreshed,uid,'currency_names',vk)
  return emit(vk,peer,('✅ Валюта отключена.\n\n' if remove else '✅ Валюта обновлена.\n\n')+title_text,buttons)
 if t.startswith('/префикс склада ') or t.startswith('/префикс команд '):
  if not has(g['id'],uid,'ГМ'):
   return emit(vk,peer,'⛔ Изменять префиксы могут только ГМ и Кодер.')
  match=re.fullmatch(r'/префикс (склада|команд) (.+)',txt,flags=re.I)
  if not match:return emit(vk,peer,'Формат: /префикс склада хочу')
  section,value=match.group(1).casefold(),match.group(2).strip().casefold()
  if not re.fullmatch(r'[а-яёa-z0-9_-]{2,20}',value):
   return emit(vk,peer,'Префикс: от 2 до 20 букв/цифр, без пробелов.')
  fresh=fetch('SELECT * FROM guilds WHERE id=?',(g['id'],))
  config=jcfg(fresh)
  key='warehouse_prefix' if section=='склада' else 'command_prefix'
  if '/'+value==balance_command(config):
   return emit(vk,peer,'❌ Этот префикс уже используется командой баланса.')
  config[key]=value
  savecfg(g['id'],config,uid,'update_'+key)
  LOG.info('PREFIX SAVED guild=%s actor=%s key=%s',g['id'],uid,key)
  title,rows=screen(fetch('SELECT * FROM guilds WHERE id=?',(g['id'],)),uid,
                    'prefix_warehouse' if section=='склада' else 'prefix_command',vk)
  return emit(vk,peer,'✅ Префикс обновлён.\n\n'+title,rows)
 if t.startswith('/комиссия склада'):
  if not has(g['id'],uid,'ГМ'):
   return emit(vk,peer,'⛔ Требуемая роль: ГМ и выше.')
  match=re.fullmatch(r'/комиссия\s+склада\s*=\s*(\d{1,3})',txt,flags=re.I)
  if not match:
   return emit(vk,peer,'Формат: /комиссия склада = 5')
  value=int(match.group(1))
  if not 0<=value<=100:
   return emit(vk,peer,'⛔ Комиссия должна быть от 0 до 100%.')
  fresh=fetch('SELECT * FROM guilds WHERE id=?',(g['id'],))
  config=jcfg(fresh)
  config['warehouse_commission']=value
  savecfg(g['id'],config,uid,'warehouse_commission')
  LOG.info('COMMISSION SAVED guild=%s actor=%s percent=%s',g['id'],uid,value)
  title,rows=screen(fetch('SELECT * FROM guilds WHERE id=?',(g['id'],)),uid,'commission',vk)
  return emit(vk,peer,'✅ Комиссия склада сохранена.\n\n'+title,rows)
 if t.startswith('/цена осколка'):
  if not has(g['id'],uid,'ГМ'):
   return emit(vk,peer,'⛔ Требуемая роль: ГМ и выше.')
  mprice=re.fullmatch(r'/цена\s+осколка\s*=\s*(\d{1,9})',txt,flags=re.I)
  if not mprice:
   return emit(vk,peer,'Формат: /цена осколка = 520')
  value=int(mprice.group(1))
  if value<=0 or value>100000000:
   return emit(vk,peer,'⛔ Цена должна быть от 1 до 100000000.')
  fresh=fetch('SELECT * FROM guilds WHERE id=?',(g['id'],))
  config=jcfg(fresh)
  config['shard_price']=value
  savecfg(g['id'],config,uid,'shard_price')
  title,rows=screen(fetch('SELECT * FROM guilds WHERE id=?',(g['id'],)),uid,'shard',vk)
  return emit(vk,peer,'✅ Цена осколка сохранена.\n\n'+title,rows)
 if t.startswith('префикс '):
  return emit(vk,peer,'Для смены префикса напиши: /префикс склада хочу\n'
                       'Или: /префикс команд банк')
 if t.startswith('/налог личные множители'):
  if not has(g['id'],uid,'ГМ'):return emit(vk,peer,'⛔ Требуемая роль: ГМ и выше.')
  parsed=read_multiplier_command(txt)
  if not parsed or parsed[0] is None:
   return emit(vk,peer,'Формат: /налог личные множители ID = 1.5/0.5')
  target,gold,trophies=parsed
  if target in CODER:return emit(vk,peer,'⛔ Нельзя изменять коэффициенты Кодера.')
  if not member(g['id'],target):return emit(vk,peer,'❌ Игрок не зарегистрирован в этой гильдии.')
  set_tax_multiplier(g['id'],target,gold,trophies,uid)
  return emit(vk,peer,f'✅ Множители сохранены: [id{target}|игрок] — {gold:g}🌕 / {trophies:g}🏅')
 if code is None:return emit(vk,peer,'🖥️ Нажми «Главное меню гильдии» или напиши /меню.')
 if code=='mailing_toggle':
  # Every registered guild member, and the global Coder, controls their own delivery.
  set_mailing(g['id'],uid,not mailing_enabled(g['id'],uid))
  title,rows=screen(g,uid,'settings',vk)
  return emit(vk,peer,title,rows)
 cfg=jcfg(g)
 if code.startswith('toggle:') or code.startswith('cat:') or code.startswith(('tax_acc:','tax_once:')) or code in ('tax_acc','tax_once'):
  if not has(g['id'],uid,'ГМ'):return emit(vk,peer,'⛔ Только ГМ или Кодер может изменять настройки.')
  if code.startswith('toggle:'):
   parts=code.split(':')
   k=parts[1]
   if k not in (NOTICE_KEYS | {'riddles','notices','multi_currency','shards_enabled','tax_gold_elites','access_withdraw','access_books','access_transfer','access_gold_to_currency','access_currency_to_gold','access_merchants','access_other_guilds'}):return emit(vk,peer,'Неизвестная настройка.')
   revision=int(parts[2]) if len(parts)>2 and parts[2].isdigit() else None
   changed, value, revision=toggle_setting(g['id'],k,revision,uid)
   LOG.info('SETTING %s guild=%s actor=%s key=%s value=%s revision=%s',
            'SAVED' if changed else 'REFRESHED',g['id'],uid,k,value,revision)
   code=('notice_settings' if k in NOTICE_KEYS else {'riddles':'global','notices':'notice_settings','multi_currency':'currency','shards_enabled':'currency','tax_gold_elites':'tax'}.get(k,'access'))
   g=fetch('SELECT * FROM guilds WHERE id=?',(g['id'],))
   cfg=jcfg(g)
   title,rows=screen(g,uid,code,vk)
   return emit(vk,peer,title,rows)
  elif code.startswith('cat:'):
   parts=code.rsplit(':',1)
   category_code=parts[0]
   rev=int(parts[1]) if len(parts)>1 and parts[1].isdigit() else None
   update_choice(g['id'],category_code,None,rev,uid)
   category_name=category_code[4:]
   code='categories:2' if category_name in CATS[5:] else 'categories'
  else:
   parts=code.rsplit(':',1)
   rev=int(parts[1]) if len(parts)>1 and parts[1].isdigit() else None
   update_choice(g['id'],'tax_cumulative',parts[0]=='tax_acc',rev,uid)
   guild_taxes.snapshot_tax_goals(DB,LOCK)
   code='tax'
  g=fetch('SELECT * FROM guilds WHERE id=?',(g['id'],))
  title,rows=screen(g,uid,code,vk)
  return emit(vk,peer,title,rows)
 if code=='noop':return emit(vk,peer,'⚠️ Функция ещё не реализована.')
 if code in ('home','profile','help','settings','guild_settings','global','notice_settings','currency','currency_names','categories','categories:2','tax','tax_rules','tax_account','tax_list','tax_penalties','limits','limits_categories','limits_edit','access','help_general','help_taxes','help_commands','help_admin','help_more','help_books','prefix_warehouse','prefix_command','prefix_balance','auction','shard','commission') or code.startswith('limits_page:') or code.startswith('limits_cat:'):
  title,rows=screen(g,uid,code,vk);execute('INSERT INTO prefs(vk_id,guild_id,screen) VALUES(?,?,?) ON CONFLICT(vk_id) DO UPDATE SET screen=excluded.screen',(uid,g['id'],code));return emit(vk,peer,title,rows)
 return emit(vk,peer,'Неизвестная кнопка. /меню')

# All hints are in guild_hints.py: exact matches, safe partial 🛑,
# and legacy page riddles. No import commands and no installer required.
import guild_hints
import guild_rune_square

def solve_page_riddle(message):
 return guild_hints.lookup(message)

_WD_VK_ID=None

def official_wd_sender(vk):
 global _WD_VK_ID
 if _WD_VK_ID is not None:return _WD_VK_ID
 supplied=os.getenv('WD_VK_GROUP_ID','').lstrip('-')
 if supplied.isdigit():
  _WD_VK_ID=-int(supplied)
  return _WD_VK_ID
 try:
  found=vk.utils.resolveScreenName(screen_name='welldungeon')
  if found and found.get('type')=='group':
   _WD_VK_ID=-int(found['object_id'])
   return _WD_VK_ID
 except Exception:LOG.warning('Could not verify vk.ru/welldungeon group sender; specify WD_VK_GROUP_ID')
 return None

def tax_game_sender(vk):
 try:
  found=vk.utils.resolveScreenName(screen_name='welldungeon')
  if found and found.get('type')=='group':return -int(found['object_id'])
 except Exception:pass
 return official_wd_sender(vk)

def _hint_payloads(message):
 """Only puzzle forwards attached to THIS message; never follow reply_message."""
 stack=list((message.get('fwd_messages') or [])[:12])
 seen=set()
 for _ in range(24):
  if not stack:break
  node=stack.pop(0)
  if not isinstance(node,dict) or id(node) in seen:continue
  seen.add(id(node))
  try:author=int(node.get('from_id') or 0)
  except (TypeError,ValueError):author=0
  content=str(node.get('text') or '')
  if author<0 and content:yield content
  stack.extend((node.get('fwd_messages') or [])[:12])

def _hint_delete_confirmed(result, cmid=None, mid=None):
 """VK messages.delete normally returns a mapping of message IDs to 1/0."""
 if result is True or (type(result) is int and result == 1):
  return True
 if isinstance(result,dict):
  for ident in (cmid,mid):
   if ident is not None and str(ident) in result and result[str(ident)] in (1,True):
    return True
  data=result.get('response')
  if data is not None:
   return _hint_delete_confirmed(data,cmid,mid)
 return False


def _delete_forwarded_hint(vk, message):
 """Delete only top-level chat message; never its forwarded source or bot's reply."""
 try:
  peer=int(message.get('peer_id') or 0)
  mid=int(message.get('id') or 0)
  cmid=int(message.get('conversation_message_id') or 0)
 except (ValueError,TypeError):
  LOG.warning('HINT_DELETE_INVALID_IDS keys=%s',list(message.keys()))
  return False
 if not message.get('fwd_messages') or peer<2000000000:
  LOG.info('HINT_DELETE_SKIP peer=%s reason=no_forward_or_not_chat',peer)
  return False
 if not mid and not cmid:
  LOG.error('HINT_DELETE_NO_IDS peer=%s',peer)
  return False
 LOG.warning('HINT_DELETE_ATTEMPT peer=%s mid=%s cmid=%s author=%s running_file=%s',
             peer,mid,cmid,message.get('from_id'),__file__)
 if not cmid and mid:
  try:
   obj=vk.messages.getById(message_ids=str(mid))
   for item in (obj.get('items') or []) if isinstance(obj,dict) else []:
    if int(item.get('id') or 0)==mid and int(item.get('peer_id') or 0)==peer:
     cmid=int(item.get('conversation_message_id') or 0)
     break
  except Exception as exc:
   LOG.warning('HINT_DELETE_RESOLVE_FAILED peer=%s err=%s',peer,exc)
 attempts=[]
 if cmid:
  attempts.append(('cmid', {'peer_id':peer,'cmids':str(cmid),'delete_for_all':1}))
 if mid:
  attempts.append(('id', {'message_ids':str(mid),'delete_for_all':1}))
 for mode,args in attempts:
  try:
   response=vk.messages.delete(**args)
   LOG.warning('HINT_DELETE_RESPONSE mode=%s peer=%s response=%r',mode,peer,response)
   if _hint_delete_confirmed(response,cmid,mid):
    LOG.warning('HINT_DELETE_SUCCESS mode=%s peer=%s mid=%s cmid=%s',mode,peer,mid,cmid)
    return True
  except Exception as exc:
   LOG.warning('HINT_DELETE_FAILED mode=%s peer=%s error=%s',mode,peer,exc)
   error_code=getattr(exc,'code',None)
   if error_code == 15 or 'Access denied' in str(exc) or 'access denied' in str(exc).lower():
    LOG.error('HINT_DELETE_NO_PERMISSION: community token cannot delete this user message '
              'for everyone. Add community with moderation rights / verify permissions in VK chat. '
              'Code cannot bypass VK permissions. peer=%s',peer)
 LOG.error('HINT_DELETE_UNDELETED peer=%s mid=%s cmid=%s; '+
           'check HINT_DELETE_FAILED or HINT_DELETE_RESPONSE above',peer,mid,cmid)
 return False

def _hint_send_confirmed(result,peer):
 if isinstance(result,dict):
  if 'response' in result:return _hint_send_confirmed(result['response'],peer)
  if result.get('error') or result.get('error_code'):return False
  try:
   return int(result.get('peer_id') or 0)==peer and (int(result.get('conversation_message_id') or 0)>0 or int(result.get('message_id') or 0)>0)
  except (TypeError,ValueError):return False
 if isinstance(result,list):return any(_hint_send_confirmed(row,peer) for row in result)
 return isinstance(result,int) and not isinstance(result,bool) and result>0

def _hint_verify_history(vk, peer, body, started, random_id, source_cmid):
 # Match the actual outgoing community message, never a user's copy.
 readers=[(vk,peer)]
 fallback=_wd_personal_history_reader(peer)
 if fallback:readers.append(fallback)
 for delay in (0,0.3,0.7):
  if delay:time.sleep(delay)
  for api,read_peer in readers:
   try:
    data=api.messages.getHistory(peer_id=read_peer,count=30)
    for row in data.get('items',[]):
     if int(row.get('peer_id') or 0)!=read_peer or int(row.get('from_id') or 0)!=-GROUP:continue
     if int(row.get('date') or 0)<started or int(row.get('conversation_message_id') or 0)<=source_cmid:continue
     if row.get('text')!=body:continue
     rid=int(row.get('random_id') or 0)
     if rid and rid!=random_id:continue
     return True
   except Exception as exc:
    LOG.debug('Hint history verification unavailable peer=%s error=%s',peer,type(exc).__name__)
 return False

def try_forwarded_riddle(vk,m,g,cfg):
 """Process puzzle forwards, then try to delete only the forwarded wrapper."""
 latest=fetch('SELECT * FROM guilds WHERE id=?',(g['id'],))
 if latest is None or not jcfg(latest).get('riddles',True):return False
 answer=None
 direct_forward=bool(m.get('fwd_messages'))
 for text in _hint_payloads(m):
  answer=solve_page_riddle(text)
  if answer:break
 if not answer:
  raw=str(m.get('text') or '')
  # Игрок может скопировать текст загадки вместо пересылки сообщения.
  # Не реагируем на короткие обычные реплики и команды.
  if not direct_forward and not raw.lstrip().startswith('/') and len(raw.strip()) >= 90:
   answer=solve_page_riddle(raw)
  elif 'символы:' in raw.casefold() and ('■' in raw or '□' in raw):
   answer=guild_hints.lookup_cave(raw)
 if not answer:return False
 sender=int(m.get('from_id') or 0)
 if sender<=0:return False
 try:name=vk.users.get(user_ids=sender)[0].get('first_name') or str(sender)
 except Exception:name=str(sender)
 name=str(name).replace('[','').replace(']','').replace('|','').replace('\n',' ').strip() or str(sender)
 LOG.warning('HINT_DELETE RECOGNIZED chat=%s mid=%s cmid=%s forwarded=%s type=%s',
             m.get('peer_id'),m.get('id'),m.get('conversation_message_id'),direct_forward,type(answer).__name__)
 peer=int(m['peer_id'])
 body=f'[id{sender}|{name}],\n{answer.strip()}' if str(answer).startswith('🚩 ') else f'[id{sender}|{name}], {answer.strip()}'
 # VK group chat sends may return message_id=0; peer_ids returns per-peer
 # delivery metadata including conversation_message_id instead.
 try:
  started=int(time.time()); rid=random.randint(1,2147483647)
  sent=vk.messages.send(peer_ids=str(peer),random_id=rid,message=body[:4000],disable_mentions=1)
 except Exception:
  LOG.exception('HINT_SEND_API_FAILED peer=%s',peer)
  sent=None
 confirmed=_hint_send_confirmed(sent,peer)
 if not confirmed and direct_forward:
  confirmed=_hint_verify_history(vk,peer,body[:4000],started,rid,int(m.get('conversation_message_id') or 0))
 LOG.info('HINT_SEND_RESULT peer=%s confirmed=%s response=%r',peer,confirmed,sent)

 if confirmed:
  if direct_forward:
   removed=_delete_forwarded_hint(vk,m)
   LOG.warning('HINT_DELETE FINISHED chat=%s id=%s deleted=%s',m.get('peer_id'),m.get('id'),removed)
  return True
 LOG.error('HINT_DELETE SEND_FAILED chat=%s id=%s; forward left untouched',m.get('peer_id'),m.get('id'))
 return True

def is_guild_links_request(text):
    """VK may prepend @club<ID> when a persistent keyboard sends text."""
    value = (text or '').strip()
    # Covers VK mention in plain and bracketed notation.
    value = re.sub(r'^\s*(?:@(?:club|public)\d+|\[(?:club|public)\d+\|[^\]]+\])\s*', '', value, flags=re.I)
    value = re.sub(r'\s+', '', value).casefold()
    return value in ('🌐ссылки', 'ссылки', '/ссылки')


def _summon_attachments(message):
 """Keep only VK attachments that can be safely reused by messages.send."""
 result=[]
 for att in (message.get('attachments') or []):
  kind=str(att.get('type',''))
  if kind not in ('photo','video','doc','audio','wall','poll'):continue
  data=att.get(kind) or {}
  owner=data.get('owner_id');aid=data.get('id')
  if owner is None or aid is None:continue
  try:owner=int(owner);aid=int(aid)
  except (ValueError,TypeError):continue
  ref=f'{kind}{owner}_{aid}'
  access=data.get('access_key')
  if access and re.fullmatch(r'[a-zA-Z0-9_-]{1,200}',str(access)):
   ref+='_'+str(access)
  result.append(ref)
 return result[:10]


def _summon_command_text(text):
 """Remove the optional @club mention VK prepends to chat-keyboard text."""
 value=re.sub(r'^\s*(?:@(?:club|public)\d+|\[(?:club|public)\d+\|[^\]]+\])\s*','',str(text or ''),flags=re.I)
 return re.sub(r'\s+','',value).casefold()


def _summon_reply_source(vk, m, peer):
 """Resolve the *chat message* replied to, including wrappers containing forwards.

 VK event payloads sometimes omit reply_message IDs. Request the full command
 message by its conversation ID and read its reply_message object instead.
 We never substitute a forwarded message from a different conversation for the
 local wrapper: VK needs a message it can actually forward from this chat.
 """
 reply=m.get('reply_message') or {}
 candidates=[reply] if isinstance(reply,dict) and reply else []
 cmid=m.get('conversation_message_id')
 if cmid:
  try:
   data=vk.messages.getByConversationMessageId(peer_id=int(peer),conversation_message_ids=[int(cmid)])
   items=(data or {}).get('items') or []
   if items and isinstance(items[0],dict):
    full_reply=items[0].get('reply_message') or {}
    if isinstance(full_reply,dict) and full_reply:
     candidates.insert(0,full_reply)
  except Exception:
   LOG.exception('SUMMON: unable to fetch complete replied-to message peer=%s cmid=%s',peer,cmid)
 # Some VK events include the global message ID but omit a usable reply object.
 mid=m.get('id')
 if mid and not candidates:
  try:
   data=vk.messages.getById(message_ids=[int(mid)])
   items=(data or {}).get('items') or []
   if items and isinstance(items[0],dict):
    full_reply=items[0].get('reply_message') or {}
    if isinstance(full_reply,dict) and full_reply:
     candidates.insert(0,full_reply)
  except Exception:
   LOG.exception('SUMMON: unable to fetch reply by global ID peer=%s mid=%s',peer,mid)
 for obj in candidates:
  try:
   obj_peer=int(obj.get('peer_id') or peer)
   obj_cmid=int(obj.get('conversation_message_id') or 0)
   obj_mid=int(obj.get('id') or 0)
   obj_author=int(obj.get('from_id') or 0)
  except (ValueError,TypeError):continue
  if obj_peer==int(peer) and (obj_cmid>0 or obj_mid>0):
   return obj,obj_cmid,obj_mid,obj_author
 return None


def guild_summon(vk,m,g):
 """Keep original VK message identity; button forwards it with original author."""
 peer=int(m['peer_id']);uid=int(m['from_id'])
 cmd=_summon_command_text(m.get('text'))
 if cmd=='/призыв':
  if not has(g['id'],uid,'ГМ'):
   return send(vk,peer,'⛔ Сохранять призыв может только ГМ или Кодер.')
  resolved=_summon_reply_source(vk,m,peer)
  if not resolved:
   return send(vk,peer,'❌ Не удалось получить ID сообщения, на которое дан ответ. Перешли оригинальное сообщение в чат отдельной пересылкой и ответь на эту пересылку командой /призыв.')
  original,source_cmid,source_mid,source_author=resolved
  source_peer=peer
  # Forward the local message wrapper if it contains a nested forwarded message.
  # The original author remains visible inside its forwarded-message card.
  # Preserve the previous text and attachments for diagnostics/compatibility,
  # but DO NOT copy them when players press the keyboard button.
  content=str(original.get('text') or '').strip()
  attachments=_summon_attachments(original)
  execute('INSERT INTO guild_summons(guild_id,message_text,attachments_json,author_vk_id,saved_at,source_peer_id,source_conversation_message_id,source_message_id) '
          'VALUES(?,?,?,?,CURRENT_TIMESTAMP,?,?,?) '
          'ON CONFLICT(guild_id) DO UPDATE SET '
          'message_text=excluded.message_text, attachments_json=excluded.attachments_json, '
          'author_vk_id=excluded.author_vk_id, saved_at=CURRENT_TIMESTAMP, '
          'source_peer_id=excluded.source_peer_id, '
          'source_conversation_message_id=excluded.source_conversation_message_id, '
          'source_message_id=excluded.source_message_id',
          (g['id'],content,json.dumps(attachments,ensure_ascii=False),source_author,source_peer,source_cmid or None,source_mid or None))
  return send(vk,peer,'✅ Призыв сохранён. Кнопка 📦Призыв пересылает исходное сообщение (или сообщение с вложенной пересылкой).')
 if cmd in ('📦призыв','призыв'):
  saved=fetch('SELECT source_peer_id,source_conversation_message_id,source_message_id '
              'FROM guild_summons WHERE guild_id=?',(g['id'],))
  if not saved:
   return send(vk,peer,'📦 Призыв не настроен. ГМ или Кодер должен ответить /призыв на исходное сообщение.')
  source_peer=saved['source_peer_id']
  cmid=saved['source_conversation_message_id']
  mid=saved['source_message_id']
  if source_peer is None or (cmid is None and mid is None):
   return send(vk,peer,'📦 Старый призыв сохранён только как текст. Ответь /призыв на оригинал ещё раз.')
  # VK will display the original author's name inside the forwarded-message card.
  # The outer message is still sent by the community, as required by VK API.
  forward={'peer_id':int(source_peer),'is_reply':False}
  if cmid is not None:
   forward['conversation_message_ids']=[int(cmid)]
  else:
   forward['message_ids']=[int(mid)]
  try:
   return vk.messages.send(peer_id=peer,random_id=random.randint(1,2147483647),
                           forward=json.dumps(forward,ensure_ascii=False))
  except Exception:
   LOG.exception('FORWARD SAVED SUMMON FAILED guild=%s source_peer=%s',g['id'],source_peer)
   return send(vk,peer,'❌ Не удалось переслать исходное сообщение. Проверь, что оно не удалено и бот имеет доступ к нему.')
 return None

def chat_prefix_command(text, prefix):
 """Resolve the configured whole-word chat prefix, preserving original args.

 A prefix is scoped to its OWN guild chat; e.g. `Банк цена озеро` behaves
 exactly like `цена озеро`, but a nickname starting with `банк` is ignored.
 """
 prefix=str(prefix or '').strip()
 original=str(text or '').strip()
 if not prefix or not original:return original,False
 match=re.match(r'^/?'+re.escape(prefix)+r'(?:\s+(.+))?$', original,flags=re.I|re.S)
 if not match:return original,False
 cmd=(match.group(1) or '').strip()
 return ('/'+cmd.lstrip('/') if cmd else '/помощь_банка'),True


def manual_wallet(settings, desired_slot=None):
 """Return immutable SQL column + public symbol for one active balance slot."""
 shards=bool(settings.get('shards_enabled',False)) or not settings.get('multi_currency',False)
 if shards:
  if desired_slot not in (None,0,1):raise ValueError('Сейчас активны только осколки 💎.')
  return 0,'balance_shards','💎'
 slot=1 if desired_slot is None else desired_slot
 if slot not in active_currency_numbers(settings):
  raise ValueError('Эта валюта не добавлена или сейчас отключена.')
 columns={1:'balance1',2:'balance2',3:'balance3'}
 names=settings.get('currency_names') or DEFAULTS['currency_names']
 name=str(names[slot-1]).strip() if len(names)>=slot else ''
 symbol=name.split(' ',1)[0] if name else '💳'
 return slot,columns[slot],symbol



def _currency_label_and_icon(settings, slot):
 """Extract the explicitly configured guild label and its symbol."""
 names=settings.get('currency_names') or DEFAULTS['currency_names']
 raw=str(names[slot-1] or '').strip() if len(names)>=slot else ''
 parts=raw.split(' ',1)
 icon=parts[0] if parts else ''
 title=parts[1].strip() if len(parts)>1 else raw
 return title, icon


def _wallet_selector(settings, selector):
 """Select currency by its number, configured name or emoji; inactive ones are forbidden."""
 value=str(selector or '').strip()
 if not value:return None
 normalized=re.sub(r'\s+',' ',value.casefold().replace('ё','е'))
 shards=bool(settings.get('shards_enabled',False)) or not settings.get('multi_currency',False)
 if shards:
  if normalized in ('0','1','осколок','осколки','💎'):
   return 0
  raise ValueError('Сейчас активны только осколки 💎 (валюта №1).')
 if normalized in ('💎','осколки','осколок','0'):
  raise ValueError('Осколки отключены. Укажи добавленную валюту.')
 if normalized.isdigit():
  slot=int(normalized)
  if slot not in (1,2,3):raise ValueError('Номер валюты должен быть 1, 2 или 3.')
  if slot not in active_currency_numbers(settings):
   raise ValueError('Эта валюта не добавлена или сейчас отключена.')
  return slot
 matches=[]
 for slot in active_currency_numbers(settings):
  title,icon=_currency_label_and_icon(settings,slot)
  names=settings.get('currency_names') or DEFAULTS['currency_names']
  full=str(names[slot-1] or '').strip() if len(names)>=slot else ''
  aliases={a for a in (title,icon,full) if a}
  aliases={re.sub(r'\s+',' ',a.casefold().replace('ё','е')) for a in aliases}
  if normalized in aliases:matches.append(slot)
 if len(matches)==1:return matches[0]
 if len(matches)>1:raise ValueError('Такое название встречается у нескольких валют. Используй номер 1, 2 или 3.')
 raise ValueError('Валюта не найдена или не используется. Укажи номер либо название добавленной валюты.')


def _visible_info_wallets(settings):
 """Show only currencies assigned to item categories in THIS guild."""
 shards=bool(settings.get('shards_enabled',False)) or not settings.get('multi_currency',False)
 if shards:return [(0,'balance_shards','💎')]
 active=set(active_currency_numbers(settings))
 assignments=settings.get('category_currency') or {}
 normalized={str(k).casefold().replace('ё','е'):v for k,v in assignments.items()}
 used=set()
 for category in CATS:
  try:slot=int(normalized.get(category.casefold().replace('ё','е'),1))
  except (ValueError,TypeError):slot=1
  used.add(slot if slot in active else 1)
 columns={1:'balance1',2:'balance2',3:'balance3'}
 result=[]
 for slot in sorted(used):
  _,icon=_currency_label_and_icon(settings,slot)
  result.append((slot,columns[slot],icon))
 return result or [(1,'balance1',_currency_label_and_icon(settings,1)[1])]


def guild_info_text(vk, guild, target, settings):
 """Account snapshot for /инфо, using the same actual member balances as the DM profile."""
 gid=int(guild['id'])
 ensure_bank_account(gid,target)
 person=member(gid,target)
 if person is None:return None
 displayed=vname(vk,target)
 balances=[]
 for _,column,icon in _visible_info_wallets(settings):
  amount=person[column] if person is not None else 0
  balances.append(f'{money_fmt(amount)}{icon}')
 status=role(gid,target) or 'Игрок'
 rank='👑' if status in ('Кодер','ГМ') else ('🛡️' if status=='Модератор' else '👤')
 if status=='Модератор':status='Офицер'
 return f'[id{target}|{displayed}] имеет на счету\n'+', '.join(balances)+f'\nРоль: {rank}{status}'


def manual_bank_command(vk, message, guild, settings, text):
 """Manual balance operations authorized by GM/Coder in the connected chat.

 Money movement requires a reply to a REGISTERED member and an authentic
 positive VK message id. Single-transaction unique key prevents replay.
 """
 match=re.fullmatch(r'/(начислить|списать)(?:\s+(.*))?',text,re.I|re.S)
 if not match:return False
 action=match.group(1).casefold();args=(match.group(2) or '').strip()
 uid=int(message['from_id']);peer=int(message['peer_id']);gid=int(guild['id'])
 if action=='списать' and not bank_staff(gid,uid):
  send(vk,peer,'⛔ Списывать баланс могут только ГМ, офицер и Кодер.');return True
 if action=='начислить' and not bank_staff(gid,uid):
  send(vk,peer,'⛔ Начислять баланс могут только ГМ, офицер и Кодер.');return True
 # A VK reply_message is supplied by VK for a reply in the CURRENT conversation.
 # Its nested peer_id may be a user dialog ID (including the command author's ID)
 # instead of the outer guild chat peer. Comparing those IDs rejects valid
 # self-replies. The outer message peer is already tied to this guild in chat().
 try:target,args=guild_trade_admin.target_args(vk,message,args)
 except Exception as exc:
  send(vk,peer,'❌ '+(str(exc) if isinstance(exc,ValueError) else 'Не удалось определить игрока VK.'));return True
 # First word is amount; the rest may be a currency slot, name or emoji.
 parsed=re.fullmatch(r'(\d{1,9}(?:[.,]\d{1,2})?)(?:\s+(.+))?',args,re.S)
 if not parsed:
  send(vk,peer,'Формат (ответом игроку): Банк начислить 1000\n'
               'Дробная сумма: Банк начислить 10.5 или 10,5\n'
               'Выбор валюты: Банк начислить 10.5 2\n'
               'Или: Банк начислить 10.5 Котики');return True
 try:
  amount=Decimal(parsed.group(1).replace(',', '.')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
 except InvalidOperation:
  send(vk,peer,'❌ Некорректная сумма. Используй 10.5 или 10,5.');return True
 if not Decimal('0')<amount<=Decimal('100000000'):
  send(vk,peer,'❌ Сумма должна быть больше 0 и не превышать 100 000 000.');return True
 # SQLite INTEGER-affinity columns accept REAL values for fractional balances.
 # Use SQL ROUND in updates to avoid floating-point accumulation drift.
 amount_sql=float(amount)
 try:
  requested_slot=_wallet_selector(settings,parsed.group(2))
  slot,column,icon=manual_wallet(settings,requested_slot)
 except ValueError as exc:
  send(vk,peer,'❌ '+str(exc));return True
 cmid=int(message.get('conversation_message_id') or message.get('id') or 0)
 if cmid<=0:
  send(vk,peer,'❌ Не найден ID сообщения VK. Операция не выполнена.');return True
 key=f'vk:{peer}:{cmid}'
 try:actor_name=vname(vk,uid)
 except Exception:actor_name='администратор'
 try:
  with LOCK:
   DB.execute('BEGIN IMMEDIATE')
   DB.execute("""CREATE TABLE IF NOT EXISTS guild_manual_balance_ops (
    guild_id INTEGER NOT NULL, source_key TEXT NOT NULL,
    actor_vk_id INTEGER NOT NULL, target_vk_id INTEGER NOT NULL,
    action TEXT NOT NULL, currency_slot INTEGER NOT NULL,
    amount NUMERIC NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(guild_id,source_key))""")
   old=DB.execute('SELECT 1 FROM guild_manual_balance_ops WHERE guild_id=? AND source_key=?',(gid,key)).fetchone()
   if old:
    DB.commit()
    send(vk,peer,'ℹ️ Эта операция уже была обработана, повторного начисления нет.')
    return True
   DB.execute('INSERT OR IGNORE INTO members(guild_id,vk_id,role) VALUES(?,?,?)',(gid,target,'Кодер' if target in CODER else 'Гость'))
   if action=='списать':
    # Staff are explicitly allowed to debit any registered balance below zero.
    cursor=DB.execute(f'UPDATE members SET {column}=ROUND({column}-?,2) '
                      f'WHERE guild_id=? AND vk_id=?',
                      (amount_sql,gid,target))
   else:
    cursor=DB.execute(f'UPDATE members SET {column}=ROUND({column}+?,2) '
                      f'WHERE guild_id=? AND vk_id=?',(amount_sql,gid,target))
   if cursor.rowcount!=1:
    DB.rollback()
    send(vk,peer,'❌ Недостаточно средств для списания или игрок не найден.');return True
   DB.execute('INSERT INTO guild_manual_balance_ops '
              '(guild_id,source_key,actor_vk_id,target_vk_id,action,currency_slot,amount) '
              'VALUES (?,?,?,?,?,?,?)',(gid,key,uid,target,action,slot,amount_sql))
   DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
              (gid,uid,'manual_balance_'+action,
               json.dumps({'target':target,'slot':slot,'amount':str(amount),'source':key},ensure_ascii=False)))
   total=DB.execute(f'SELECT {column} FROM members WHERE guild_id=? AND vk_id=?',(gid,target)).fetchone()[0]
   if guild_tenant.is_home(gid):guild_trade_admin.enqueue(DB,gid,key,target,action,money_fmt(amount),icon,uid,actor_name)
   DB.commit()
 except Exception:
  with LOCK:
   if DB.in_transaction:DB.rollback()
  LOG.exception('MANUAL BALANCE ERROR guild=%s source=%s',gid,key)
  send(vk,peer,'❌ Не удалось изменить баланс. Проверь logs/bot.log.');return True
 symbol='+' if action=='начислить' else '−'
 send(vk,peer,f'✅ [id{target}|{vname(vk,target).replace(chr(124), chr(32)).replace(chr(93), chr(32))}]: {symbol}{money_fmt(amount)}{icon}\n🏧 Баланс: {money_fmt(total)}{icon}')
 return True


def guild_market_admin_command(vk,m,g,cfg,txt,was_prefixed):
 """Guild-only prices, shortcuts and category-capital commands."""
 if not was_prefixed:return False
 uid=int(m['from_id']);peer=int(m['peer_id']);gid=int(g['id'])
 raw=txt.strip().lstrip('/')
 def message(x):send(vk,peer,x)
 if re.fullmatch(r'цены(?:\s+.*)?',raw,re.I|re.S):
  if not member(gid,uid) and uid not in CODER:
   message('❌ Вы не зарегистрированы в этой гильдии.');return True
  arg=re.sub(r'^цены\s*','',raw,count=1,flags=re.I).strip()
  if arg:
   try:guild_market_controls.category_ids(arg)
   except ValueError as exc:message(str(exc));return True
  counts,available=warehouse_counts_for_guild(g)
  report=guild_market_controls.category_report(gid,arg or None,counts,available,cfg)
  # VK 4000-char limit: split between item lines, retaining all prices.
  if len(report)<=3800:message(report)
  else:
   lines=report.splitlines();parts=[];part=''
   for line in lines:
    if part and len(part)+len(line)+1>3700:
     parts.append(part);part=''
    part+=(('\n' if part else '')+line)
   if part:parts.append(part)
   for i,chunk in enumerate(parts,1):message(f'Страница {i}/{len(parts)}\n'+chunk)
  return True
 if not re.match(r'^(?:изменить\s+(?:цену|цены|название)|сокр)(?:\s|$)',raw,re.I):
  return False
 if not has(gid,uid,'ГМ'):
  message('⛔ Изменять цены и сокращения могут только ГМ и Кодер.');return True
 try:
  # «Банк сокр расправа»: choose the uniquely resolved item and add
  # «расправа» as a guild-only alias. Explicit: «Банк сокр расправа = рсп».
  if re.match(r'^сокр(?:\s|$)',raw,re.I):
   body=re.sub(r'^сокр\s*','',raw,count=1,flags=re.I).strip()
   if not body:
    raise ValueError('Формат: Банк сокр расправа\nИли: Банк сокр расправа = рсп')
   if re.match(r'^удалить(?:\s|$)',body,re.I):
    alias=re.sub(r'^удалить\s*','',body,count=1,flags=re.I).strip()
    with LOCK:
     DB.execute('BEGIN IMMEDIATE')
     try:
      removed=guild_market_controls.remove_shortcut(DB,gid,alias)
      if removed:
       DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
                  (gid,uid,'guild_shortcut_removed',json.dumps({'alias':alias},ensure_ascii=False)))
      DB.commit()
     except Exception:DB.rollback();raise
    message('✅ Сокращение удалено.' if removed else 'ℹ️ Такого сокращения в этой гильдии нет.')
    return True
   parts=re.split(r'\s*=\s*',body,maxsplit=1)
   if len(parts)==2:
    left,right=(x.strip() for x in parts)
    item=guild_market_controls.quote_any_item(left,gid)[0]
    alias=right
    if not item:
     # Also accept the reverse order: «Банк сокр рсп = расправа».
     item=guild_market_controls.quote_any_item(right,gid)[0]
     alias=left
   else:
    item=guild_market_controls.quote_any_item(body,gid)[0]
    alias=body
    if not item and " " in body:
     full,alias=body.rsplit(None,1)
     item=guild_market_controls.quote_any_item(full,gid)[0]
   if not item:
    raise ValueError('Предмет не найден или название неоднозначно. Укажи полное название или ID.')
   with LOCK:
    DB.execute('BEGIN IMMEDIATE')
    try:
     alias=guild_market_controls.add_shortcut(DB,gid,item,alias)
     DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
       (gid,uid,'guild_item_shortcut',json.dumps({'item_id':item['item_id'],'alias':alias},ensure_ascii=False)))
     DB.commit()
    except Exception:DB.rollback();raise
   message(f'✅ {item["title"]}\nСокращение: {alias}\nТеперь доступны: цена {alias}, хочу {alias}.')
   return True
  if re.match(r'^изменить\s+название(?:\s|$)',raw,re.I):
   message('⛔ Переименование отключено. Используй «Банк сокр расправа = рсп».')
   return True
  # «Банк изменить цены книги 5000» and «... книги аук».
  bulk=re.fullmatch(r'изменить\s+цены\s+(.+?)(?:\s*=\s*|\s+)(аук|аукцион|авто|\d[\d\s]*(?:[.,]\d{1,2})?)',raw,re.I|re.S)
  if bulk:
   category=bulk.group(1).strip();cats=guild_market_controls.category_ids(category)
   price=guild_market_controls.parse_price(bulk.group(2))
   with LOCK:
    DB.execute('BEGIN IMMEDIATE')
    try:
     guild_market_controls.set_category_price(DB,gid,cats,price)
     DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
       (gid,uid,'guild_category_price',json.dumps({'categories':cats,'price':str(price) if price is not None else 'аук'},ensure_ascii=False)))
     DB.commit()
    except Exception:DB.rollback();raise
   message(f'✅ {category.capitalize()}: '+('автоматическая цена по аукциону' if price is None else f'фиксированная цена {guild_market_controls.fmt(price)} за предмет')+f'.\nКатегорий обновлено: {len(cats)}.')
   return True
  # «Банк изменить цену расправа 5000» (single item).
  single=re.fullmatch(r'изменить\s+цену\s+(?:предмета\s+)?(.+?)(?:\s*=\s*|\s+)(аук|аукцион|авто|\d[\d\s]*(?:[.,]\d{1,2})?)',raw,re.I|re.S)
  if single:
   item=guild_market_controls.quote(single.group(1).strip(),gid)
   if not item:raise ValueError('Предмет не найден или название неоднозначно.')
   price=guild_market_controls.parse_price(single.group(2))
   with LOCK:
    DB.execute('BEGIN IMMEDIATE')
    try:
     guild_market_controls.set_item_price(DB,gid,int(item['item_id']),price)
     DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
       (gid,uid,'guild_item_price',json.dumps({'item_id':item['item_id'],'price':str(price) if price is not None else 'аук'},ensure_ascii=False)))
     DB.commit()
    except Exception:DB.rollback();raise
   message(f'✅ {item["title"]}: '+('аукционная цена' if price is None else f'фиксированная цена {guild_market_controls.fmt(price)}')+'.')
   return True
  message('Формат:\nБанк изменить цену расправа 5000\n'
          'Банк изменить цену расправа аук\n'
          'Банк изменить цены книги 5000\n'
          'Банк изменить цены книги аук\n'
          'Банк сокр расправа\n'
          'Банк сокр расправа = рсп\n'
          'Банк сокр удалить рсп')
 except ValueError as exc:message('❌ '+str(exc))
 except Exception:
  LOG.exception('Guild market command failed guild=%s actor=%s',gid,uid)
  message('❌ Не удалось сохранить изменения. Проверь logs/bot.log.')
 return True


def book_interest(vk,m,g):
 txt=(m.get('text') or '').strip();uid=int(m['from_id']);peer=int(m['peer_id']);gid=int(g['id'])
 match=re.fullmatch(r'(/жор|[+-]жор)(?:\s+(.*))?',txt,re.I|re.S)
 if not match:return False
 if not member(gid,uid) and uid not in CODER:
  send(vk,peer,'❌ Вы не зарегистрированы в этой ГИ.');return True
 cmd=match[1].casefold();arg=(match[2] or '').strip()
 if cmd=='/жор' and arg:
  send(vk,peer,'Формат: /жор');return True
 items={}
 if cmd!='/жор':
  names=[x.strip() for x in arg.split(',') if x.strip()]
  if not names or len(names)>50:
   send(vk,peer,'Формат: +жор Рассечение, Слабое исцеление (до 50 книг)');return True
  for name in names:
   item=market_items.quote(name)
   if not item or not (str(item['title']).casefold().startswith('книга') or int(item['item_id']) in market_items.ACTIVE_BOOK_IDS or int(item['item_id']) in market_items.PASSIVE_BOOK_IDS):
    send(vk,peer,'❌ Книга не найдена или название неоднозначно: '+name);return True
   items[int(item['item_id'])]=re.sub(r'^Книга\s*[-–—:]\s*','',str(item['title']),flags=re.I)
 with LOCK:
  DB.execute('CREATE TABLE IF NOT EXISTS guild_book_interests (guild_id INTEGER NOT NULL, vk_id INTEGER NOT NULL, item_id INTEGER NOT NULL, title TEXT NOT NULL, PRIMARY KEY(guild_id,vk_id,item_id))')
  if cmd=='+жор':
   DB.executemany('INSERT OR IGNORE INTO guild_book_interests VALUES(?,?,?,?)',[(gid,uid,i,t) for i,t in items.items()])
  elif cmd=='-жор':
   DB.executemany('DELETE FROM guild_book_interests WHERE guild_id=? AND vk_id=? AND item_id=?',[(gid,uid,i) for i in items])
  rows=DB.execute('SELECT MIN(b.title),COUNT(*) FROM guild_book_interests b JOIN members m ON m.guild_id=b.guild_id AND m.vk_id=b.vk_id WHERE b.guild_id=? GROUP BY b.item_id ORDER BY MIN(b.title)',(gid,)).fetchall()
  DB.commit()
 if cmd=='/жор':
  lines=['📚 Жор книг '+g['name'],'➖➖➖➖➖➖➖➖➖']+[f'📘 {r[0]} — 👤 {r[1]}' for r in rows]
  if not rows:lines.append('Список пока пуст.')
  chunk=''
  for line in lines:
   if len(chunk)+len(line)>3000:send(vk,peer,chunk);chunk=''
   chunk+=(('\n' if chunk else '')+line)
  if chunk:send(vk,peer,chunk)
 else:send(vk,peer,('✅ Добавлено в список: ' if cmd=='+жор' else '✅ Удалено из списка: ')+', '.join(items.values()))
 return True

def chat(vk,m):
 uid=int(m['from_id']);peer=int(m['peer_id']);txt=(m.get('text') or '').strip();lower=txt.casefold();g=fetch('SELECT * FROM guilds WHERE chat_peer=?',(peer,))
 if uid>0 and lower=='/мой налог':
  if not g:return send(vk,peer,'❌ Эта беседа не подключена к ГИ.')
  try:
   answer=guild_taxes.account_text(DB,LOCK,int(g['id']),uid)
   return send(vk,peer,answer)
  except Exception:
   LOG.exception('Personal tax account failed')
   return send(vk,peer,'❌ Ошибка налогового счёта. Проверь logs/bot.log.')
 if g and uid>0:
  import guild_patron
  patron_reply=guild_patron.command(vk,m,DB,LOCK,CODER) if guild_tenant.is_home(g['id']) else None
  if patron_reply is not None:return send(vk,peer,patron_reply)
  # A VK chat participant automatically receives a bank account.
  ensure_bank_account(g['id'],uid)
  balance_reply=balance_prefix_setting(g,uid,txt)
  if balance_reply is not None:return send(vk,peer,balance_reply)
  if book_interest(vk,m,g):return
  import guild_trader_hint
  if lower in ('/комиссия вкл','/комиссия выкл'):
   if not has(g['id'],uid,'ГМ') and uid not in CODER:return send(vk,peer,'⛔ Только ГМ и Кодер.')
   cfg=jcfg(g);cfg['withdraw_commission_enabled']=lower.endswith('вкл');savecfg(g['id'],cfg,uid,'withdraw_commission')
   return send(vk,peer,'✅ Комиссия вывода '+('включена' if cfg['withdraw_commission_enabled'] else 'выключена'))
  hint=guild_trader_hint.calculate(txt)
  if hint:return send(vk,peer,hint)
  hint=guild_trader_hint.forward_quote(m,lambda name:guild_market_price(name,g,fast=True,viewer_uid=m.get("from_id")),jcfg(g))
  if hint:return send(vk,peer,hint)
  reply=m.get('reply_message') or {}
  try: reply_uid=int(reply.get('from_id') or 0)
  except (TypeError,ValueError): reply_uid=0
  if reply_uid>0:ensure_bank_account(g['id'],reply_uid)
  if lower.startswith(('/налог личные множители','/налог добавить')):return send(vk,peer,personal_tax_command(vk,m,g,uid))
  if (lower in ('/налог','налог','/мой налог','/налоги','налоги')
      or lower.startswith('/налог ') or lower.startswith('налог ')) and not lower.startswith('/налог личные множители'):
   if lower=='/мой налог':
    try:return send(vk,peer,guild_taxes.account_text(DB,LOCK,int(g['id']),uid))
    except Exception:
     LOG.exception('Personal tax account failed')
     return send(vk,peer,'❌ Не удалось прочитать налоговый счёт. Проверь logs/bot.log.')
   tax_message=dict(m,_verified_tax_sender=-182985865)
   answer=guild_taxes.handle(DB,LOCK,int(g['id']),uid,tax_message,has(g['id'],uid,'ГМ'))
   if answer:return send(vk,peer,answer)
   if lower in ('налог','/налог'):return
  if guild_buffs.chat(vk,m,g,DB,LOCK,lambda message:send(vk,peer,message),has,member,WD_TOKEN,coder_ids=CODER):return
 # No account balance can be credited from ordinary player messages, forwarded
 # logs, direct messages or unregistered chats. Only ORIGINAL game messages
 # in this guild's connected chat qualify as possible deposit confirmations.
 if uid < 0:
  # A verified game-bot profile is allowed to be a reply; money/warehouse logs
  # still require an original, non-replied, non-forwarded game message.
  if g and uid == official_wd_sender(vk) and not m.get('fwd_messages'):
   try:
    observed=guild_player_profiles.observe(DB,LOCK,int(g['id']),txt,
                  reply_vk_id=(m.get('reply_message') or {}).get('from_id'))
    if observed:
     # This message was authenticated as a WellDungeon reply and mapped to
     # the exact requesting VK ID. Use the same evidence for Apostle races.
     try:
      guild_buffs.observe_verified_profile(DB,LOCK,int(g['id']),int(observed['uid']),txt)
     except Exception:
      LOG.exception('WD Apostle profile sync failed guild=%s',g['id'])
     # Keep the observed guild roster current after a verified WD profile.
     # The roster is informational; never alter member permissions or wallets.
     try:
      guild_roster_stats.from_profile(DB,LOCK,int(g['id']),observed['snapshot'],observed['uid'])
     except Exception:
      LOG.exception('Guild roster profile update failed guild=%s',g['id'])
     # First profile is stored silently. Never send None as VK message:
     # doing so used to raise TypeError and skip the level-cap reply.
     profile_lines=[]
     if observed.get('changes'):
      profile_lines.append(str(observed['changes']).strip())
     if observed.get('progress'):
      name = vname(vk,observed['uid']).replace('|',' ').replace(']',' ').replace('[',' ').replace('\n',' ')
      profile_lines.append(str(observed['progress']).replace('{VK_NAME}',
          f'[id{observed["uid"]}|{name}]').strip())
     for profile_line in profile_lines:send(vk,peer,profile_line)
   except Exception:
    LOG.exception('WD profile observation/progress failed guild=%s',g['id'])
  # Verified inspection and board results can supply a guild and/or level.
  # No message is sent for observation; unknown levels never erase known ones.
  if g and uid == official_wd_sender(vk) and not m.get('fwd_messages'):
   try:
    guild_roster_stats.observe_inspect_or_board(DB,LOCK,int(g['id']),txt)
   except Exception:
    LOG.exception('Guild roster inspection update failed guild=%s',g['id'])
  if g and uid == official_wd_sender(vk) and not m.get('fwd_messages') and not m.get('reply_message'):
   # WD confirms direct deposits/withdrawals in the actual game log, e.g.
   # 'Юлиан, Вы положили на склад: 📘1*Упорность!' / 'Вы взяли со склада'.
   # Only this original, authenticated message may change the guild wallet.
   event_cmid=int(m.get('conversation_message_id') or m.get('id') or 0)
   # Incoming trade receipts share the exact same bank/courier ledger with the
   # coder's authenticated WD dialogue. This prevents two wallet credits when
   # the same WD confirmation appears in both channels.
   try:
    trade_in=guild_trade_deposits.process_original(vk,DB,LOCK,int(g['id']),jcfg(g),m,CODER,official_wd_sender(vk)) if guild_tenant.is_home(g['id']) else None
    if trade_in is not None:
     state=trade_in.get('status')
     if state=='credited':
      reward=trade_in.get('reward',trade_in.get('amount'))
      symbol=trade_in.get('icon',trade_in.get('symbol','💎'))
      return send(vk,peer,f'✅ Пополнение: [id{trade_in["uid"]}|Игрок] +{money_fmt(reward)}{symbol}\n🏧 Баланс: {money_fmt(trade_in["balance"])}{symbol}')
     if state in ('review','manual_review','uncertain','error'):
      LOG.warning('Unconfirmed trade receipt guild=%s reason=%s',g['id'],trade_in.get('reason'))
      return
     if state=='limit_return_confirmed':
      return send(vk,peer,f'📦 Превышение лимита: {trade_in.get("item")} — {trade_in.get("quantity")} шт. возвращено.')
     return
   except Exception as exc:
    LOG.error('Trade original receipt error type=%s',type(exc).__name__)
    return
   # Prepaid shop deliveries/returns must never be charged by the normal WD ledger again.
   try:
    if event_cmid:
     trade_log=guild_trade_log_guard.match(vk,DB,LOCK,int(g['id']),f'vk:{peer}:{event_cmid}',txt,CODER,game_date=int(m.get('date') or 0) or None)
     if trade_log=='matched':return
     if trade_log=='review':return
   except Exception:
    LOG.exception('Trade log guard error')
    return
   # Confirmations of a failed external return restored to the warehouse
   # must not credit the token owner's personal balance.
   try:
    if guild_limit_autoreturn.consume_restoration_log(
        DB,LOCK,int(g['id']),f'vk:{peer}:{event_cmid}',txt,vk,CODER):
     return
   except Exception:
    LOG.exception('Configured cap restoration reconciliation failed guild=%s',g['id'])
    return
   # Configured warehouse caps are different from WD's own cap warnings.
   # Return new excess deposits before preorders or money-accounting handlers.
   try:
    def return_notice(status,details,uid,title,qty):
     if status=='returned':
      send(vk,peer,f'✅ [id{uid}|Игрок], возврат сверх лимита: {title} — {qty} шт. Без списания баланса.')
     else:
      send(vk,peer,f'⚠️ [id{uid}|Игрок], возврат {title} — {qty} шт. требует проверки Кодера. Повторно не сдавайте.')
    cap_result=guild_limit_autoreturn.on_verified_deposit(
      vk,DB,LOCK,int(g['id']),f'vk:{peer}:{event_cmid}',jcfg(g),txt,CODER,
      notify=return_notice,origin="gi")
    if cap_result is not None:
     status=cap_result['status']
     if status=='auto_queued':
      return send(vk,peer,'📦 Превышение лимита склада: автовозврат поставлен в очередь.')
     if status=='shop_ready':
      uid=int(cap_result['uid']);oid=int(cap_result['order_id'])
      display='Игрок'
      try:
       users=vk.users.get(user_ids=uid)
       if users: display=(str(users[0].get('first_name') or '')+' '+str(users[0].get('last_name') or '')).strip() or display
      except Exception: pass
      return send(vk,peer,f'[id{uid}|{display}], превышение лимита\nДля возврата заберите предметы через ЛС лавки (Забрать {cap_result['item']} - {cap_result['quantity']})')
     if status=='returned':
      return send(vk,peer,'✅ Превышение лимита склада\n📦 '
         +str(cap_result['item'])+': '+str(cap_result['quantity'])+' шт. возвращено игроку.')
     if status=='awaiting_api':
      return send(vk,peer,'⌛ Возврат сверх лимита ожидает восстановления WellDungeon. '
         'Начисление заблокировано; будет предпринята повторная проверка API без повторного списания. ')
     if status in ('review','uncertain'):
      LOG.warning('Limit return unresolved guild=%s reason=%s',g['id'],cap_result.get('reason'))
      return send(vk,peer,'⚠️ Проверка лимита: '+str(cap_result.get('reason') or 'Требуется сверка Кодера. Баланс не начислен.'))
     return
    # Ignore the matching authenticated confirmation of our own auto-return.
    # This is NOT a paid warehouse withdrawal.
    if guild_limit_autoreturn.consume_return_log(
        DB,LOCK,int(g['id']),f'vk:{peer}:{event_cmid}',txt,vk,CODER):
     return
   except Exception:
    LOG.exception('Configured warehouse cap return failed guild=%s',g['id'])
    return
   # Only original game-bot warehouse deposits may advance the paid order FIFO.
   try:
    guild_book_preorders.on_verified_deposit(vk,DB,LOCK,int(g['id']),f'vk:{peer}:{event_cmid}',txt,CODER)
   except Exception:
    LOG.exception('Preorder WD deposit queue failed guild=%s',g['id'])
   # WD cap warnings are game-authenticated and cannot change balances.
   # Store the warning before the automatic return log arrives.
   try:
    if guild_wd_warehouse_ledger.observe_limit_warning(
       DB,LOCK,int(g['id']),f'vk:{peer}:{event_cmid}',txt):
     return
   except Exception:
    LOG.exception('Could not record WD warehouse cap warning guild=%s',g['id'])
    return
   # Original WD item transfers: courier-to-recipient debit, player-to-courier credit.
   # Never process player text, forwards or messages from an unrelated VK group.
   try:
    courier_result=guild_courier_transfers.process_event(
     vk,DB,LOCK,int(g['id']),f'vk:{peer}:{event_cmid}',jcfg(g),txt,coder_ids=CODER)
   except Exception:
    LOG.exception('WD COURIER accounting failed guild=%s cmid=%s',g['id'],event_cmid)
    return send(vk,peer,'⚠️ Ошибка учёта передачи. Баланс не изменён. Проверь logs/bot.log.')
   try:
    if guild_tenant.is_home(g['id']):guild_trade_deposits.note_original(DB,LOCK,int(g['id']),f'vk:{peer}:{event_cmid}',m,official_wd_sender(vk))
   except Exception:
    LOG.exception('Trade deposit receipt evidence failed')
   if courier_result['status'] != 'ignored':
    courier_status=courier_result['status']
    if courier_status in ('credited','debited'):
     ledger_uid=int(courier_result['uid'])
     delta='+' if courier_status=='credited' else '-'
     user_label=vname(vk,ledger_uid).replace(chr(124),' ').replace(chr(93),' ')
     return send(vk,peer,
       f'✅ {"Пополнение" if courier_status=="credited" else "Выдача"} по передаче книги\n'
       f'[id{ledger_uid}|{user_label}]: {delta}{money_fmt(courier_result["amount"])}{courier_result["symbol"]}\n'
       f'📚 {courier_result["item"]}: {courier_result["quantity"]} шт.\n'
       f'🏧 Баланс: {money_fmt(courier_result["balance"])}{courier_result["symbol"]}')
    if courier_status=='limit_return_awaiting_log':
     # The API accepted the request; this is not proof of receipt.
     item_name=str(courier_result.get('item') or 'Предмет')
     quantity=int(courier_result.get('quantity') or 1)
     return send(vk,peer,f'📦 Запрос на возврат принят игрой\n'
       f'{item_name}: {quantity} шт.\n'
       f'⏳ Ожидается подтверждение Воплощения Смотрителя.')
    if courier_status=='limit_return_confirmed':
     # Success reported by TransferItemToPlayer API (result=1); no watcher log required.
     item_name=str(courier_result.get('item') or 'Предмет')
     quantity=int(courier_result.get('quantity') or 1)
     recipient_id=int(courier_result['uid'])
     recipient_name=str(courier_result.get('recipient_name') or '').strip()
     # Parse a native VK mention or an accidental id-prefixed name.
     m_mention=re.fullmatch(r'\[id\d+\|([^\]]+)\]',recipient_name,re.I)
     if m_mention:
      recipient_name=m_mention.group(1)
     recipient_name=re.sub(r'^\s*(?:id\s*'+str(recipient_id)+r'|id\d{5,12})\s*[-:|,]*\s*','',recipient_name,flags=re.I)
     recipient_name=re.sub(r'[\[\]\|\r\n]+',' ',recipient_name).strip()
     if not recipient_name or recipient_name.casefold()=='игрок':
      try: recipient_name=str(vname(vk,recipient_id)).strip()
      except Exception: recipient_name=''
     recipient_name=re.sub(r'^\s*id\d{5,12}\s*[-:|,]*\s*','',recipient_name,flags=re.I)
     recipient_name=re.sub(r'[\[\]\|\r\n]+',' ',recipient_name).strip()
     if recipient_name:
      # Native VK mention: only the name is rendered, ID is not user-visible.
      recipient_label=f'[id{recipient_id}|{recipient_name}]'
      # Enable parsing this one mention; all unrelated send() calls retain disable_mentions=1.
      enable_mentions=True
     else:
      recipient_label='игроку'
      enable_mentions=False
     return send(vk,peer,f'📦 Превышение лимита склада\n'
       f'✅ Предмет возвращён {"игроку " if enable_mentions else ""}{recipient_label}\n'
       f'{item_name}: {quantity} шт.',enable_mentions=enable_mentions)
    if courier_status in ('review','unconfirmed','uncertain'):
     LOG.warning('WD COURIER requires review guild=%s cmid=%s reason=%s',
                 g['id'],event_cmid,courier_result.get('reason'))
     return
    # already_credited: custodian deposited a previously paid transfer;
    # duplicate: one game action emitted more than one confirmation.
    return
   try:
    ledger_result=guild_wd_warehouse_ledger.process_event(
     vk,DB,LOCK,int(g['id']),f'vk:{peer}:{event_cmid}',jcfg(g),txt,coder_ids=CODER)
   except Exception:
    LOG.exception('WD WAREHOUSE ledger failed guild=%s cmid=%s',g['id'],event_cmid)
    return send(vk,peer,'⚠️ Ошибка учёта складского события. Баланс не изменён. Проверь logs/bot.log.')
   if ledger_result['status']!='ignored':
    status=ledger_result['status']
    if status in ('credited','debited'):
     ledger_uid=int(ledger_result['uid'])
     delta='+' if status=='credited' else '-'
     field={0:'balance_shards',1:'balance1',2:'balance2',3:'balance3'}[ledger_result['slot']]
     wallet=fetch(f'SELECT {field} FROM members WHERE guild_id=? AND vk_id=?',(g['id'],ledger_uid))
     balance=money_fmt(wallet[0]) if wallet else '?'
     item=ledger_result['item']
     item_icon=market_items.display_icon(market_items.quote(item) or {'title':item,'category':'','item_id':0})
     return send(vk,peer,(f'✅ {"Пополнение" if status=="credited" else "Списание"} по игровому логу\n'
                          f'[id{ledger_uid}|{vname(vk,ledger_uid).replace(chr(124)," ").replace(chr(93)," ")}]: '
                          f'{delta}{money_fmt(ledger_result["amount"])}{ledger_result["symbol"]}\n'
                          f'{item_icon} {item}: {ledger_result["quantity"]} шт.\n'
                          f'🏧 Баланс: {balance}{ledger_result["symbol"]}'))
    if status=='limit_return':
     return send(vk,peer,'✅ Превышение лимита склада: предмет возвращён игроку.')
    if status=='limit_deposit_review':
     return
    if status=='review':
     LOG.warning('WD WAREHOUSE log awaiting reconciliation guild=%s source=vk:%s:%s reason=%s',
                 g['id'],peer,event_cmid,ledger_result.get('reason'))
     return
    # 'already_charged' is expected for a bot-initiated warehouse delivery.
    # Do NOT run the older deposit parser too; it could credit the same event.
    return
   event= guild_balance_deposits.parse_authenticated_game_text(txt)
   cmid=int(m.get('conversation_message_id') or m.get('id') or 0)
   if event and cmid > 0:
    source=f'vk:{peer}:{cmid}'
    result=guild_balance_deposits.process_verified_chat_event(
     DB,LOCK,int(g['id']),source,jcfg(g),event,coder_ids=CODER,guild_vk=vk)
    if result['status']=='credited' and jcfg(g).get('notice_deposit', jcfg(g).get('notices', False)):
     icon=market_items.display_icon(event['item'])
     amount=f'{result["amount"]:,}'.replace(',',' ')
     return send(vk,peer, f'💳 Пополнение личного баланса\n'
                 f'[id{result["owner"]}|{vname(vk,result["owner"]).replace(chr(124), chr(32)).replace(chr(93), chr(32))}]: +{amount}{result["currency"]}\n'
                 f'📦 {icon}{result["item"]}: {result["quantity"]} шт.\n'
                 f'✅ Внесение на склад подтверждено')
    if result['status']=='review_required':
     LOG.warning('WAREHOUSE BALANCE pending review guild=%s event=%s reason=%s',g['id'],source,result.get('reason'))
   # Original official WD money events: direct treasury deposits or transfers
   # to a registered custodian. Never credit from a player message or forward.
   try:
    credited=guild_bank_operations.process_official_money_event(
      vk,m,g,jcfg(g),DB,LOCK,member,CODER,vname)
    if credited.get('status')=='credited':
     return send(vk,peer,
       f'✅ {guild_bank_operations.who(vk,credited["uid"],vname)}: +'
       f'{money_fmt(credited["reward"])}{credited["icon"]}\n'
       f'🏧 Баланс: {money_fmt(credited["balance"])}{credited["icon"]}')
    if credited.get('status')=='manual_review':
     LOG.warning('WD MONEY review guild=%s reason=%s',g['id'],credited.get('reason'))
   except Exception:
    LOG.exception('WD MONEY handler failed guild=%s',g['id'])
  # Оригинальное сообщение игры (не пересылка) тоже может содержать загадку.
  # Только подтверждённое сообщество WellDungeon, без удаления сообщений.
  if g and uid == official_wd_sender(vk) and jcfg(g).get('riddles', True):
   try:
    hint=solve_page_riddle(txt)
    if hint:
     send(vk,peer,'🧩 Подсказка к событию Колодца:\n\n'+str(hint).strip())
   except Exception:
    LOG.exception('WD ORIGINAL RIDDLE handler failed peer=%s',peer)
  return
 if re.match(r'^/?аук\s+(?:добавить|удалить|цена|название|алиас|список|помощь)|^/?обновить\s+либитемс',txt,re.I):
  if uid in CODER:return send(vk,peer,'🔒 Управление предметами доступно только в ЛС сообщества.')
  return
 if lower.startswith('/подключить гильдию '):
  if uid not in CODER:return send(vk,peer,'⛔ Подключать гильдии может только Кодер.')
  if g:return send(vk,peer,'Гильдия уже подключена: '+g['name'])
  name=txt[len('/подключить гильдию '):].strip()[:80]
  if not name:return send(vk,peer,'Укажи название гильдии.')
  if any(str(row['name']).strip().casefold()==name.casefold() for row in allrows('SELECT name FROM guilds')):return send(vk,peer,'❌ Гильдия с таким названием уже подключена.')
  gid=execute('INSERT INTO guilds(name,chat_peer,settings) VALUES(?,?,?)',(name,peer,json.dumps(DEFAULTS,ensure_ascii=False))).lastrowid
  execute('INSERT INTO members(guild_id,vk_id,role) VALUES(?,?,?)',(gid,uid,'Кодер'))
  # Attach the persistent guild-chat keyboard immediately after a new guild is linked.
  return vk.messages.send(peer_id=peer,random_id=random.randint(1,2147483647),
       message=f'✅ Гильдия «{name}» подключена.\nРегистрация: Банк регистрация.\nВосстановить кнопки: /обновить клавиатуру.\nМеню настроек — в ЛС сообщества.',
       keyboard=guild_chat_keyboard(),disable_mentions=1)
 if not g:return
 # Public read-only guild directory (including guilds observed outside our own).
 # Dispatch before the bank-prefix parser and generic unknown-command fallback.
 roster_cmd=re.fullmatch(r'/?список\s+гильдий(?:\s+(.+?))?\s*',txt,re.I|re.S)
 if roster_cmd:
  try:
   listing=guild_roster_stats.show(DB,LOCK,int(g['id']),(roster_cmd.group(1) or '').strip())
   return send(vk,peer,listing)
  except Exception:
   LOG.exception('Guild roster list failed guild=%s actor=%s',g['id'],uid)
   return send(vk,peer,'❌ Не удалось показать список гильдий. Проверь журнал бота.')
 # Handle puzzle forwards before command dispatch; never treat them as game logs.
 # Rune square: process direct game forwards before generic riddle hints.
 # Only a complete 9-button state produces a concrete sequence.
 try:
  rune_answer=guild_rune_square.handle(m)
  if rune_answer:
   return send(vk,peer,rune_answer)
 except Exception:
  LOG.exception('RUNE_AUTO handler failed peer=%s',peer)
 if try_forwarded_riddle(vk,m,g,jcfg(g)):return
 # PREORDER-FIX-V3 START
 # Handle orders BEFORE generic bank-prefix commands and early non-slash returns.
 # This branch must be in chat(vk,m), not a helper with a similar cfg=jcfg(g) line.
 if uid>0 and g:
  import guild_chat_trade
  if guild_tenant.is_home(g['id']) and guild_chat_trade.dispatch(vk,m,g,DB,LOCK,CODER,jcfg):return
 preorder_match=re.fullmatch(r'/?заказать\s+(.+)',txt,re.I|re.S)
 if preorder_match:
  try:
   return guild_book_preorders.create(
    vk,m,g,jcfg(g),preorder_match.group(1).strip(),DB,LOCK,member,CODER,
    staff_for=bank_staff,has=has,vname=vname,fmt=money_fmt,role_for=role)
  except Exception:
   LOG.exception('Preorder command failed guild=%s actor=%s',g['id'],uid)
   return send(vk,peer,'❌ Не удалось оформить заказ. Проверь logs/bot.log.')
 cancel_match=re.fullmatch(r'/отменить\s+(\d+)',txt,re.I)
 if cancel_match:
  try:return guild_book_preorders.cancel(vk,m,g,int(cancel_match.group(1)),DB,LOCK,CODER)
  except Exception:
   LOG.exception('Preorder cancellation failed guild=%s actor=%s',g['id'],uid)
   return send(vk,peer,'❌ Не удалось отменить заказ. Проверь logs/bot.log.')
 if re.fullmatch(r'/заказы',txt,re.I):
  try:return unified_order_list(vk,m,g)
  except Exception:
   LOG.exception('Preorder list failed guild=%s',g['id'])
   return send(vk,peer,'❌ Не удалось получить список заказов.')
 issue_match=re.fullmatch(r'/заказ\s+выдать\s+(\d+)',txt,re.I)
 if issue_match:
  try:return guild_book_preorders.fulfill(vk,m,g,int(issue_match.group(1)),DB,LOCK,CODER)
  except Exception:
   LOG.exception('Preorder full delivery failed guild=%s',g['id'])
   return send(vk,peer,'❌ Не удалось обработать выдачу заказа.')
 # PREORDER-FIX-V3 END
 # The stable book rate belongs to this guild, not to the global market.
 if re.match(r'^/курс(?:\s|$)',txt,re.I):
  if not has(g['id'],uid,'ГМ'):
   return send(vk,peer,'⛔ Менять статичный курс могут только ГМ и Кодер.')
  match=re.fullmatch(r'/курс\s+100\s*=\s*([0-9][0-9\s]{0,11}|авто|выкл)',txt,re.I)
  if not match:
   return send(vk,peer,'Формат: /курс 100=75000\nОтключить: /курс 100=авто')
  raw=match.group(1).strip().lower()
  new_rate=0 if raw in ('авто','выкл') else int(raw.replace(' ',''))
  if new_rate and not 100<=new_rate<=1000000000:
   return send(vk,peer,'❌ Курс должен быть от 100 до 1 000 000 000 золота за 100💎.')
  with LOCK:
   try:
    DB.execute('BEGIN IMMEDIATE')
    row=DB.execute('SELECT settings FROM guilds WHERE id=?',(int(g['id']),)).fetchone()
    if not row:
     DB.rollback();return send(vk,peer,'❌ Гильдия не найдена.')
    updated=json.loads(row['settings'])
    if new_rate:updated['book_static_gold_per_100']=new_rate
    else:updated.pop('book_static_gold_per_100',None)
    DB.execute('UPDATE guilds SET settings=? WHERE id=?',(json.dumps(updated,ensure_ascii=False),int(g['id'])))
    DB.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
               (int(g['id']),uid,'book_static_rate_change',json.dumps({'gold_per_100':new_rate},ensure_ascii=False)))
    DB.commit()
   except Exception:
    DB.rollback();LOG.exception('Unable to set book rate');return send(vk,peer,'❌ Не удалось сохранить курс.')
  if new_rate:
   return send(vk,peer,'✅ Статичный курс книг сохранён: 100💎 => '+f'{new_rate:,}'.replace(',',' ')+'🌕\nОн действует при пополнении и выдаче книг. Рыночные курсы не изменены.')
  return send(vk,peer,'✅ Статичный курс отключён. Книги снова рассчитываются по рыночному курсу продажи.')
 if guild_player_profiles.is_profile_request(txt):
  guild_player_profiles.record_request(DB,LOCK,int(g['id']),uid)
 cfg=jcfg(g)
 # The guild-specific warehouse prefix ('хочу' by default) is independent
 # of the bank administration command prefix ('банк' by default).
 warehouse_prefix=str(cfg.get('warehouse_prefix') or 'хочу').strip()
 # An exact alternative is allowed only for the default warehouse prefix:
 # a common VK/mobile typo «зочу». Custom prefixes remain guild-specific.
 warehouse_names=[warehouse_prefix] if warehouse_prefix else []
 if warehouse_prefix.casefold()=='хочу':warehouse_names.append('зочу')
 warehouse_match=(re.match(r'^/?(?:'+ '|'.join(re.escape(name) for name in warehouse_names)+r')(?:\s+(.*))?$',txt,re.I|re.S)
                  if warehouse_names else None)
 txt,was_prefixed=chat_prefix_command(txt,cfg.get('command_prefix','банк'))
 lower=txt.casefold()
 # The roster is obtained from the *linked guild chat*, not from shop registrations.
 # Do not silently list everyone from the DB if VK denies the chat membership call.
 # Handle 'Банк список' after guild command-prefix parsing, before generic dispatch.
 # Never use the generic unknown-command fallback for this command.
 if was_prefixed and lower.strip() == '/список':
  if not has(g['id'],uid,'ГМ'):
   return send(vk,peer,'⛔ Команда «Банк список» доступна только ГМ и Кодеру.')
  try:
   wallets=_visible_info_wallets(cfg)
   guild_chat_peer=int(g['chat_peer'] or 0)
   if guild_chat_peer<2000000000:
    return send(vk,peer,'❌ У гильдии не настроена беседа VK. Список банка нельзя проверить.')
   try:
    members_response=vk.messages.getConversationMembers(peer_id=guild_chat_peer)
    participants={int(item.get('member_id') or 0) for item in members_response.get('items',[]) if int(item.get('member_id') or 0)>0}
   except Exception:
    LOG.exception('BANK LIST failed to verify VK chat members guild=%s',g['id'])
    return send(vk,peer,'❌ Не удалось проверить участников беседы ГИ через VK. Список банка не показан, чтобы не включить пользователей лавки.')
   if not participants:
    return send(vk,peer,'❌ VK не вернул участников беседы ГИ. Проверь доступ сообщества к беседе.')
   pages=guild_bank_list.build_pages(DB,int(g['id']),cfg,wallets,vk,vname,money_fmt,allowed_vk_ids=participants)
   for page in pages:
    send(vk,peer,page)
  except Exception:
   LOG.exception('BANK LIST failed guild=%s actor=%s',g['id'],uid)
   return send(vk,peer,'❌ Не удалось вывести балансы. Проверь logs/bot.log.')
  return
 if guild_market_admin_command(vk,m,g,cfg,txt,was_prefixed):return
 if lower in ('/обновить клавиатуру','/обновить клавиатуту'):
  return refresh_guild_chat_keyboard(vk,peer)
 # VK persistent keyboards reliably deliver text buttons as MESSAGE_NEW.
 # Open the links panel in response to that text; its URL buttons never post text.
 if is_guild_links_request(txt):
  return show_guild_links(vk,peer)
 if _summon_command_text(txt) in ('/призыв','📦призыв','призыв'):
  return guild_summon(vk,{**m,'text':txt} if was_prefixed else m,g)
 if lower=='/регистрация':
  if uid in CODER:return send(vk,peer,'👑 Вы Кодер. Регистрация в гильдиях для вас не требуется.')
  if member(g['id'],uid):return send(vk,peer,'✅ Вы уже зарегистрированы в гильдии «'+g['name']+'».')
  execute('INSERT INTO members(guild_id,vk_id,role) VALUES(?,?,?)',(g['id'],uid,'Игрок'))
  return send(vk,peer,'✅ Регистрация в гильдии «'+g['name']+'» завершена. Меню доступно в ЛС сообщества: /меню')
 # Guild-scoped GM warehouse charging toggle. Only GM/Coder may change it.
 if was_prefixed and re.fullmatch(r'/баланс\s+гм\s+(?:вкл|выкл)',lower,re.I):
  if not has(g['id'],uid,'ГМ'):
   return send(vk,peer,'⛔ Настройка доступна только ГМ и Кодеру.')
  enabled=lower.endswith('вкл')
  fresh=fetch('SELECT * FROM guilds WHERE id=?',(g['id'],))
  updated=jcfg(fresh)
  updated['gm_balance_deduct']=enabled
  savecfg(g['id'],updated,uid,'gm_balance_deduct')
  return send(vk,peer,'✅ Списание стоимости при выдаче со склада для ГМ и офицеров '
              + ('включено. Возможен отрицательный баланс.' if enabled else
                 'выключено. Выдача предметов не уменьшает их личный баланс.'))
 if was_prefixed and re.fullmatch(r'/баланс\s+гм(?:\s+.*)?',lower,re.I):
  return send(vk,peer,'Формат: Банк баланс гм вкл / Банк баланс гм выкл')
 # On-demand adjustment is read-only on the live market dataset. It does not
 # replace the 3-hour scan cadence and never edits balances or manual catalog.
 if was_prefixed and re.fullmatch(r'/корректир(?:овка|ока)',lower,re.I):
  if not bank_staff(g['id'],uid):
   return send(vk,peer,'⛔ Корректировка доступна ГМ, офицеру и Кодеру.')
  try:
   with AUCTION_REPORT_DISPATCH_LOCK:
    return manual_auction_correction(vk,g,uid)
  except Exception:
   LOG.exception('Manual auction correction failed guild=%s',g['id'])
   return send(vk,peer,'❌ Не удалось сформировать корректировку. Проверь logs/bot.log.')
 # Two-wallet transfers require the command to be a reply in the same chat.
 if was_prefixed:
  m_transfer=re.fullmatch(r'/передать(?:\s+(.*))?',txt,re.I|re.S)
  if m_transfer:
   return guild_bank_operations.transfer(vk,m,g,cfg,m_transfer.group(1) or '',
      DB,LOCK,member,CODER,vname,_wallet_selector,manual_wallet)
 # Direct delivery from the guild warehouse, paid with the same guild
 # internal currency and tariff that verified deposit events credit.
 warehouse_request = (warehouse_match.group(1) or '') if warehouse_match else None
 bank_delivery = re.fullmatch(r'/(?:выдача|получить)(?:\s+(.*))?',txt,re.I|re.S) if was_prefixed else None
 if bank_delivery:
  warehouse_request=bank_delivery.group(1) or ''
 if warehouse_request is not None:
  # Accept either «хочу золото 112» or «хочу 112 золота»; both are
  # currency withdrawals, never item names. The last optional argument
  # selects the source guild wallet (e.g. «2» or «Котики»).
  money_name=r'(?:золото|золота|золоту|золотом|🌕|осколки|осколков|осколка|осколок|осколками|💎)'
  amount_name=r'\d{1,7}'
  money_req=(re.fullmatch(r'\s*('+money_name+r')\s+('+amount_name+r')(?:\s+(.+))?\s*',warehouse_request,re.I|re.S)
             or re.fullmatch(r'\s*('+amount_name+r')\s*('+money_name+r')(?:\s+(.+))?\s*',warehouse_request,re.I|re.S))
  if money_req:
   gold_forms={'золото','золота','золоту','золотом','🌕'}
   first=money_req.group(1).casefold()
   currency_first=not first.isdecimal()
   currency_text=first if currency_first else money_req.group(2).casefold()
   currency='золото' if currency_text in gold_forms else 'осколки'
   amount=money_req.group(2) if currency_first else money_req.group(1)
   return guild_bank_operations.withdraw(vk,m,g,cfg,currency,
       amount,money_req.group(3),DB,LOCK,member,CODER,vname,
       _wallet_selector,manual_wallet)
 if warehouse_request is not None:
  return guild_warehouse_orders.process(
   vk,m,g,cfg,warehouse_request,DB,LOCK,member,has,vname,money_fmt,CODER,role_for=role,staff_for=bank_staff)
 # Bank 'пополнение' is informational: money is credited only after an
 # original authenticated WD warehouse deposit confirmation in this chat.
 if was_prefixed and re.fullmatch(r'/(?:пополнение|пополнить|положить)(?:\s+.*)?',txt,re.I|re.S):
  return send(vk,peer,'📦 Пополнение склада\nПередай предмет в склад гильдии через WellDungeon. '
                   'После подтверждённого игрового лога в этом чате бот начислит внутреннюю валюту '
                   'соответствующей категории по тарифу пополнения и комиссии склада. '
                   'Сообщение само по себе баланс не пополняет.')
 # These three commands were removed from the guild prefix on request.
 # /цена remains a standalone market command, /инфо replaces balance lookup.
 if was_prefixed and (lower in ('/помощь_банка','/помощь','/команды','/баланс')
                      or re.match(r'^/цена(?:\s|$)',lower)):
  return
 if lower==balance_command(cfg) and (not was_prefixed or lower=='/инфо'):
  # VK has already bound this direct reply to the enclosing guild chat.
  # Do not compare reply_message.peer_id with the chat peer: VK sometimes
  # supplies the author's dialog peer there, especially for replies to self.
  reply=m.get('reply_message') or {}
  target=int(reply.get('from_id') or uid)
  if target<=0:return send(vk,peer,'❌ Не удалось определить игрока.')
  if target!=uid and not has(g['id'],uid,'ГМ'):
   return send(vk,peer,'⛔ Чужой баланс доступен только ГМ или Кодеру.')
  ensure_bank_account(g['id'],target)
  info=guild_info_text(vk,g,target,cfg)
  if info:
   try:info+=guild_book_preorders.info_summary(DB,int(g['id']),target)
   except Exception:LOG.exception('Preorder info render failed guild=%s',g['id'])
  return send(vk,peer,info or '❌ Не удалось открыть баланс. Попробуйте позже.')
 # Legacy /баланс without the prefix is no longer used either.
 if lower in ('/баланс','/инфо'):return
 if manual_bank_command(vk,m,g,cfg,txt):return
 if auction_settings_command(vk,peer,uid,g,txt,lambda message,rows=None:send(vk,peer,message),in_chat=True):
  return
 # Auction prices: text command in guild chat, no buttons.
 if lower in ('/аук статус','аук статус'):
  total,priced,lib=market_items.status()
  st=market_items.market_status()
  return send(vk,peer,f'📦 Предметов: {total}\n💰 Ручные цены Кодера: {priced}\n📚 LibItems: {lib}\nСбор: {st.get("state","не запускался")}\nОбработано: {st.get("scanned",0)}/{total}\nИсторий: {st.get("with_history",0)}\nОшибок: {st.get("errors",0)}')
 if re.match(r'^/?цена(?:\s|$)',txt,flags=re.I):
  if not member(g['id'],uid) and uid not in CODER:return send(vk,peer,'❌Вы не зарегистрированы в этой гильдии')
  item=re.sub(r'^/?цена\s*','',txt,count=1,flags=re.I).strip()
  answer=guild_market_price(item,g,viewer_uid=uid) if item else None
  if answer:return send(vk,peer,answer)
  return
 if not txt.startswith('/'):return
 if not member(g['id'],uid) and uid not in CODER:return send(vk,peer,'❌Вы не зарегистрированы в этой гильдии')
 if lower=='/рассылка' or lower.startswith(('/рассылка ','/рассылка\n')):return send(vk,peer,'📩 Отправь команду в ЛС сообщества ГИ.')
 if lower.startswith('/налог личные множители'):
  if not has(g['id'],uid,'ГМ'):return send(vk,peer,'⛔ Требуемая роль: ГМ и выше.')
  parsed=read_multiplier_command(txt)
  if not parsed:return send(vk,peer,'Формат ответом игроку: /налог личные множители = 1.5/0.5')
  target,gold,trophies=parsed
  if target is None:
   reply=m.get('reply_message') or {}
   target=reply.get('from_id')
  if not target:return send(vk,peer,'Ответь на сообщение игрока или укажи его ID.')
  target=int(target)
  if target in CODER:return send(vk,peer,'⛔ Нельзя изменять множители Кодера.')
  if not member(g['id'],target):return send(vk,peer,'❌ Игрок не зарегистрирован в этой гильдии.')
  set_tax_multiplier(g['id'],target,gold,trophies,uid)
  return send(vk,peer,f'✅ Множители обновлены: [id{target}|игрок] — {gold:g}🌕 / {trophies:g}🏅')
 if lower=='/меню':return send(vk,peer,'🖥️ Меню управления доступно в ЛС сообщества; кнопки чата: /обновить клавиатуру.')
 role_cmd=re.fullmatch(r'/(гм|офицер|разжаловать|модератор|игрок)(?:\s+(.*))?',txt,re.I|re.S)
 if role_cmd:
  cmd=role_cmd[1].casefold();arg=(role_cmd[2] or '').strip()
  if cmd=='гм' and uid not in CODER:return send(vk,peer,'⛔ Только Кодер может назначить ГМ.')
  if cmd!='гм' and not has(g['id'],uid,'ГМ'):return send(vk,peer,'⛔ Нужны права ГМ.')
  try:
   target,rest=guild_trade_admin.target_args(vk,m,arg)
   if rest:raise ValueError('Укажи только ссылку игрока.')
  except Exception:return send(vk,peer,'❌ Ответь игроку, перешли его сообщение или укажи ссылку VK.')
  if not member(g['id'],target):return send(vk,peer,'❌ Игрок не зарегистрирован в этой ГИ.')
  if target in CODER:return send(vk,peer,'⛔ Нельзя менять должность Кодера.')
  if uid not in CODER and has(g['id'],target,'ГМ'):return send(vk,peer,'⛔ Только Кодер может менять должность ГМ.')
  newrole='ГМ' if cmd=='гм' else ('Модератор' if cmd in ('офицер','модератор') else 'Игрок')
  execute('UPDATE members SET role=? WHERE guild_id=? AND vk_id=?',(newrole,g['id'],target))
  name=vname(vk,target)
  if not name or name==str(target):name='Игрок'
  name=name.replace('[','').replace(']','').replace('|',' ')
  label=f'[id{target}|{name}]'
  if newrole=='Игрок':
   return send(vk,peer,f'📉 {label}, вы скатились с карьерной лестницы!\n👤 Новая должность: Игрок.')
  title='Офицер' if newrole=='Модератор' else 'ГМ'
  icon='🛡️' if newrole=='Модератор' else '👑'
  return send(vk,peer,f'🎉 {label}, вы поднялись по карьерной лестнице!\n{icon} Новая должность: {title}.')
 if lower.startswith('/префикс '):
  if not has(g['id'],uid,'ГМ'):return send(vk,peer,'⛔ Нужны права ГМ.')
  value=txt.split(maxsplit=1)[1].strip();
  if value.casefold().startswith('команд '):value=value[7:].strip()
  if not re.fullmatch(r'[\wа-яА-ЯёЁ-]{2,20}',value):return send(vk,peer,'Префикс: 2–20 букв/цифр, без пробелов.')
  if '/'+value.casefold()==balance_command(cfg):return send(vk,peer,'❌ Этот префикс уже используется командой баланса.')
  cfg['command_prefix']=value.casefold();savecfg(g['id'],cfg,uid,'prefix');return send(vk,peer,'✅ Новый префикс: '+value)
 if lower.startswith('/склад ник '):
  if not has(g['id'],uid,'ГМ'):
   return send(vk,peer,'⛔ Только ГМ или Кодер.')
  match=re.fullmatch(r'/склад\s+ник\s+(\d{1,15})\s+([^\r\n]{2,90})',txt,re.I)
  if not match:
   return send(vk,peer,'Формат: /склад ник VK_ID Игровое имя')
  target=int(match.group(1));nickname=guild_wd_warehouse_ledger._norm(match.group(2))
  if not member(g['id'],target) and target not in CODER:
   return send(vk,peer,'❌ Игрок должен быть зарегистрирован в ГИ.')
  with LOCK:
   guild_wd_warehouse_ledger.ensure_schema(DB)
   current=DB.execute('SELECT vk_id FROM guild_warehouse_actor_aliases WHERE guild_id=? AND nickname=?',
                      (int(g['id']),nickname)).fetchone()
   if current and int(current[0])!=target:
    return send(vk,peer,'⛔ Это игровое имя уже закреплено за другим игроком.')
   DB.execute('INSERT OR IGNORE INTO guild_warehouse_actor_aliases(guild_id,nickname,vk_id) VALUES(?,?,?)',
              (int(g['id']),nickname,target))
   DB.commit()
  return send(vk,peer,'✅ Игровое имя привязано. Теперь складские логи можно сопоставлять с этим VK ID.')
 if lower=='/склад начисления':
  if not has(g['id'],uid,'ГМ'):return send(vk,peer,'⛔ Просмотр журнала начислений доступен ГМ и Кодеру.')
  records=allrows('''SELECT kind,owner_vk_id,item_id,quantity,amount,currency_slot,status,reason
                     FROM guild_deposit_events WHERE guild_id=?
                     ORDER BY created_at DESC,source_key DESC LIMIT 12''',(g['id'],))
  if not records:return send(vk,peer,'📋 Склад: начислений и ожидающих событий пока нет.')
  lines=['📋 Последние операции склада:']
  symbols={0:'💎',1:'①',2:'②',3:'③'}
  for row in records:
   mark={'credited':'✅','pending_custodian_deposit':'🕓','completed':'☑️','review_required':'⚠️'}.get(row['status'],'▫️')
   entry=f'{mark} {row["status"]}: ID {row["item_id"]}, {row["quantity"]} шт.'
   if row['amount'] is not None:entry+=f', +{row["amount"]}{symbols.get(row["currency_slot"], "")}'
   if row['owner_vk_id']:entry+=f' (VK {row["owner_vk_id"]})'
   lines.append(entry)
  return send(vk,peer,'\n'.join(lines))
 if lower.startswith('/склад хранитель'):
  if not has(g['id'],uid,'ГМ'):return send(vk,peer,'⛔ Настраивать хранителей может только ГМ или Кодер.')
  matches=re.fullmatch(r'/склад\s+хранитель(?:\s+([+-])\s*(\d{1,15}))?\s*',txt,re.I)
  if not matches:
   return send(vk,peer,'Формат: /склад хранитель + ID\nУдалить: /склад хранитель - ID\nПосмотреть: /склад хранитель')
  op,target=matches.groups()
  custodians={int(v) for v in cfg.get('warehouse_custodians',[]) if str(v).isdigit() and int(v)>0}
  if op and target:
   target=int(target)
   if op=='+':
    if not member(g['id'],target) and target not in CODER:
     return send(vk,peer,'❌ Хранитель должен быть участником этой гильдии.')
    custodians.add(target)
   else:custodians.discard(target)
   if len(custodians)>20:return send(vk,peer,'⛔ Максимум 20 хранителей.')
   cfg['warehouse_custodians']=sorted(custodians)
   savecfg(g['id'],cfg,uid,'warehouse_custodians')
  listing=', '.join(f'[id{x}|{x}]' for x in sorted(custodians)) or 'не назначены'
  return send(vk,peer,'📦 Хранители склада: '+listing+'\n'
                    'Только подтверждённое внесение предмета на склад начисляет баланс.\n'
                    'Передача предмета хранителю сама по себе баланс не пополняет.')
 if lower == '/склад авто статус':
  if not has(g['id'],uid,'ГМ'):return send(vk,peer,'⛔ Нужны права ГМ.')
  return send(vk,peer,guild_deposit_guard.diagnostic_text())
 if lower.startswith('/лимит предметов'):
  return send(vk,peer,'📩 Отправь команду в ЛС сообщества ГИ.')
 if was_prefixed:
  return send(vk,peer,'❓ Неизвестная команда гильдии.')


def parse_id(value):
 m=re.fullmatch(r'(?:\[id|id)?(\d{1,15})(?:\|[^\]]+\])?',value)
 return int(m.group(1)) if m else None

WD_HTTP = requests.Session()  # reuse TCP/TLS connections to lower polling latency

def wd_api_messages(from_id=None):
 """GetSystemMessages from documentation: up to 50 records, ascending ID."""
 params={}
 if WD_TOKEN:params['token']=WD_TOKEN
 if from_id is not None:params['from_id']=from_id
 response=WD_HTTP.get('https://welldungeon.online/api/v1/GetSystemMessages',params=params,timeout=(2.5,5))
 response.raise_for_status()
 data=response.json()
 if data.get('result')!=1:raise RuntimeError('GetSystemMessages error: '+str(data.get('error',{}).get('code','unknown')))
 return data.get('messages',[])

def notice_kind(text):
 """Classify system-feed messages; only known event-wording is forwarded."""
 t = str(text).casefold()
 # Specific matches first, so generic words do not override more specific events.
 if any(w in t for w in ('аукцион', 'торги', 'выставлен лот', 'лот продан', 'чёрный рынок', 'черный рынок')):
  return 'auction'
 if any(w in t for w in ('звание героя', 'элитной арене', 'элитная арена')):
  return 'gnp'
 if any(w in t for w in ('правителем города', 'нового правителя города', 'становится правителем',
                         'правитель получает', 'правитель города')):
  return 'gnp'
 if any(w in t for w in ('придворным лекарем', 'лекарем на следующие сутки', 'придворный лекарь')):
  return 'gnp'
 if any(w in t for w in ('корабль', 'корабля', 'корабле', 'корабли', 'кораблём', 'кораблем', 'затонувший корабль')):
  return 'ship'
 if any(w in t for w in ('босс', 'возрожда', 'демонический кузнец', 'мирового босса',
                         'терпит поражение от группы игроков')):
  return 'boss'
 if any(w in t for w in ('осад', 'войн', 'битва гильдий', 'гильдейская битва', 'захват замка')):
  return 'war'
 if any(w in t for w in ('доск', 'задани', 'контракт')):
  return 'board'
 if any(w in t for w in ('добыча', 'добычу', 'добычи', 'добыт', 'трофей', 'трофеи',
                         'найден клад', 'нашёл клад', 'нашел клад')):
  return 'loot'
 return None

def format_notice_text(body, kind):
 # Keep only the game event text without an extra service header.
 lines=[line.strip() for line in str(body).splitlines()]
 lines=[line for line in lines if line]
 return '\n'.join(lines).strip()[:3500]

def is_forest_respawn(text):
 """Prioritise respawns in Темнолесье before general event notifications."""
 t=str(text).casefold()
 return ('темнолес' in t and ('возрожда' in t or 'появля' in t))

# Prevent identical system messages from being forwarded repeatedly when the game
# provides multiple IDs for the same announcement or a poll is retried/restarted.
# Persist the fingerprint across restarts; a real recurrence after 5 minutes may send.
NOTICE_DUPLICATE_SECONDS = 300

def should_send_notice(guild_id, kind, body):
 text=format_notice_text(body,kind)
 digest=hashlib.sha256(text.casefold().encode('utf-8')).hexdigest()
 now=int(time.time())
 with LOCK:
  row=DB.execute('SELECT sent_at FROM sent_wd_notices WHERE guild_id=? AND kind=? AND body_hash=?',
                 (guild_id,kind,digest)).fetchone()
  if row and now-int(row['sent_at']) < NOTICE_DUPLICATE_SECONDS:
   return False
 return True

def record_sent_notice(guild_id, kind, body):
 digest=hashlib.sha256(format_notice_text(body,kind).casefold().encode('utf-8')).hexdigest()
 with LOCK:
  DB.execute('INSERT INTO sent_wd_notices(guild_id,kind,body_hash,sent_at) VALUES(?,?,?,?) '
             'ON CONFLICT(guild_id,kind,body_hash) DO UPDATE SET sent_at=excluded.sent_at',
             (guild_id,kind,digest,int(time.time())))
  DB.commit()

def wd_notice_loop(vk):
 """Low-latency single poller: forest boss respawns are dispatched first."""
 LOG.info('Fast WD events polling enabled: every %.2f s (all event types)',WD_POLL_SECONDS)
 failures=0
 while True:
  loop_started=time.monotonic()
  try:
   setting=fetch("SELECT value FROM meta WHERE key='wd_last_id'")
   cursor=int(setting['value']) if setting else None
   messages=wd_api_messages(cursor)
   if cursor is None:
    latest=max((int(m['id']) for m in messages),default=0)
    execute("INSERT OR REPLACE INTO meta(key,value) VALUES('wd_last_id',?)",(str(latest),))
    LOG.info('WD cursor seeded=%s; historical events not replayed',latest)
   else:
    new_messages=sorted((m for m in messages if int(m.get('id',0))>cursor),key=lambda m:int(m['id']))
    # Forest boss respawns must not wait for unrelated notifications within
    # the same batch (e.g. arena or auctions). All messages are still processed.
    priority=[m for m in new_messages if is_forest_respawn(m.get('text','')) and notice_kind(m.get('text',''))=='boss']
    ordinary=[m for m in new_messages if m not in priority]
    for message in priority+ordinary:
     mid=int(message['id'])
     body=str(message.get('text','')).strip()
     kind=notice_kind(body)
     if kind:
      for g in allrows('SELECT * FROM guilds'):
       # Use latest persisted choice per guild, never a startup snapshot.
       if not jcfg(g).get('notice_'+kind,False):continue
       if not should_send_notice(g['id'],kind,body):
        LOG.info('WD DUPLICATE SKIPPED guild=%s event=%s type=%s',g['id'],mid,kind)
        continue
       try:
        vk.messages.send(peer_id=int(g['chat_peer']),random_id=random.randint(1,2147483647),message=format_notice_text(body,kind),disable_mentions=1)
        record_sent_notice(g['id'],kind,body)
        if is_forest_respawn(body):LOG.info('FOREST RESPAWN SENT guild=%s event=%s',g['id'],mid)
        else:LOG.info('WD SENT guild=%s event=%s type=%s',g['id'],mid,kind)
       except Exception as exc:
        LOG.warning('WD SEND FAILED guild=%s event=%s error=%s',g['id'],mid,type(exc).__name__)
    if new_messages:
     # Persist once after the whole batch so prioritization doesn't drop
     # lower IDs; all event kinds share the same cursor.
     newest=max(int(m['id']) for m in new_messages)
     execute("INSERT OR REPLACE INTO meta(key,value) VALUES('wd_last_id',?)",(str(newest),))
   if failures:
    LOG.info('WD connection restored after %d failed checks',failures)
   failures=0
  except Exception as exc:
   # Do not print requests exceptions: their URL can contain the WD token.
   failures+=1
   delay=min(90.0, max(WD_POLL_SECONDS,2.0*(2**min(failures-1,5))))
   LOG.warning('WD polling temporarily unavailable (%s). Retry in %.1f s; attempt=%d',type(exc).__name__,delay,failures)
   time.sleep(delay)
   continue
  elapsed=time.monotonic()-loop_started
  time.sleep(max(0.0,WD_POLL_SECONDS-elapsed))

# Guild-chat callback actions must never wait for slow WellDungeon API calls.
# Always acknowledge VK first; process the work separately and report failures.
_CHAT_BUTTON_ACTIVE = set()
_CHAT_BUTTON_LOCK = threading.Lock()

def process_guild_chat_button(vk, peer, uid, code):
 key=(peer,code)
 with _CHAT_BUTTON_LOCK:
  if key in _CHAT_BUTTON_ACTIVE:
   LOG.info('CHAT BUTTON already in progress peer=%s code=%s',peer,code)
   return
  _CHAT_BUTTON_ACTIVE.add(key)
 try:
  guild=fetch('SELECT id FROM guilds WHERE chat_peer=?',(peer,))
  if not guild:
   message='📦 Склад недоступен: этот чат ещё не подключён к гильдейскому боту.' if code in ('warehouse','books') else 'Гильдия ещё не подключена.'
   vk.messages.send(peer_id=peer,random_id=random.randint(1,2147483647),message=message,disable_mentions=1)
   return
  LOG.info('CHAT BUTTON START peer=%s uid=%s code=%s',peer,uid,code)
  if code=='rate':
   pages=[current_shard_rate_text(guild['id'])]
  elif code in ('warehouse','books'):
   cfgrow=fetch('SELECT settings FROM guilds WHERE id=?',(guild['id'],))
   settings=json.loads(cfgrow['settings']) if cfgrow else {}
   guild_count=len(allrows('SELECT id FROM guilds'))
   guild_key=str(guild['id'])
   guild_token=guild_warehouse_orders.resolve_token(guild['id'],guild_count)
   if not guild_token:
    pages=['📚 Книгохранилище недоступно: для каждой гильдии нужен собственный WD-токен с правом чтения склада.' if code=='books' else '📦 Склад этой гильдии не подключён. Для каждой гильдии нужен собственный WD-токен с правом чтения склада.']
   else:
    pages=(guild_warehouse.read_books(guild_token,cache_key=guild_key) if code=='books'
           else guild_warehouse.read_warehouse(guild_token,settings,cache_key=guild_key))
  else:
   return
  for page in pages:
   vk.messages.send(peer_id=peer,random_id=random.randint(1,2147483647),message=page,disable_mentions=1)
  LOG.info('CHAT BUTTON DONE peer=%s code=%s pages=%s',peer,code,len(pages))
 except Exception:
  LOG.exception('CHAT BUTTON FAILED peer=%s code=%s',peer,code)
  try:
   vk.messages.send(peer_id=peer,random_id=random.randint(1,2147483647),message=('📚 Не удалось получить список книг. Проверь права WD-токена и logs/bot.log.' if code=='books'
            else '📦 Не удалось получить данные склада. Проверь права WD-токена и logs/bot.log.' if code=='warehouse'
            else 'Не удалось получить курс. Проверь журнал бота.'),disable_mentions=1)
  except Exception:
   LOG.exception('CHAT BUTTON error response failed peer=%s',peer)
 finally:
  with _CHAT_BUTTON_LOCK:
   _CHAT_BUTTON_ACTIVE.discard(key)

AUCTION_REPORT_DISPATCH_LOCK=threading.RLock()

def manual_auction_correction(vk,g,uid):
 """Manual market report from confirmed saved market history, rate-limited.

 This never triggers an API scrape or modifies member balances. Manual and
 automatic reports share their last-published prices to avoid repeats.
 """
 gid=int(g['id']);peer=int(g['chat_peer']);now=int(time.time())
 with LOCK:
  auction_changes.ensure_manual_schema(DB)
  row=DB.execute('SELECT last_sent_at FROM guild_auction_manual_state WHERE guild_id=?',(gid,)).fetchone()
  if row and now-int(row[0])<60:
   return send(vk,peer,f'⏳ Корректировка уже опубликована. Повтори через {60-(now-int(row[0]))} сек.')
  old={int(x):Decimal(str(y)) for x,y in DB.execute(
   'SELECT item_id,discounted_gold FROM guild_auction_last_reported WHERE guild_id=?',(gid,))}
  if not old:
   old={int(x):Decimal(str(y)) for x,y in DB.execute(
    'SELECT item_id,discounted_gold FROM guild_auction_manual_prices WHERE guild_id=?',(gid,))}
 items=[x for x in market_items.list_items() if guild_market_controls.price_for(gid,x)[0] is None]
 if not items:return send(vk,peer,'⚠️ Автоматических аукционных цен в гильдии нет (все предметы имеют фиксированную цену).')
 prices=guild_capital.average_gold_prices([x['item_id'] for x in items])
 if not prices:return send(vk,peer,'⚠️ Нет сохранённых рыночных цен за последние 18 часов. Обнови сбор данных аукциона.')
 cfg=jcfg(fetch('SELECT * FROM guilds WHERE id=?',(gid,)))
 data={int(x['item_id']):{
  'title':str(x['title']).removeprefix('Книга - '),
  'category':x['category'],
  'category_title':market_items.CATEGORIES.get(x['category'],x['category']),
  'category_icon':{'активки':'📕','пассивки':'📘','адмы':'🔔','ингредиенты':'🌿',
                   'стройка':'🪵','карты':'🗺️','кольца':'💍','снаряжение':'🛡️',
                   'питомцы':'🐾','души':'🍥'}.get(x['category'],'📦'),
  'item_icon':market_items.display_icon(x)} for x in items}
 pages,reported=auction_changes.build_manual_report(data,prices,old,int(cfg.get('auction_discount',10)))
 if not pages:
  # Do not repost the entire correction when prices have not changed.
  return send(vk,peer,'✅ Новых изменений цен нет.')
 try:
  for page in pages:
   # Unlike send(), this propagates VK errors: never record an unsent report.
   vk.messages.send(peer_id=peer,random_id=random.randint(1,2147483647),
                    message=page,disable_mentions=1)
 except Exception:
  LOG.exception('Manual auction correction delivery failed guild=%s',gid)
  return  # Do not mark as sent when the report did not go through.
 with LOCK:
  DB.execute('BEGIN IMMEDIATE')
  auction_changes.save_manual_report(DB,gid,reported,now)
  DB.commit()
 LOG.info('Manual auction correction guild=%s by=%s pages=%s',gid,uid,len(pages))


def auction_price_report_loop(vk):
 """One low-frequency worker for all guilds; read-only market and reporting DB."""
 LOG.info('Auction report worker started: 3-hour snapshots, last 24 per guild')
 while True:
  try:
   guilds=allrows('SELECT * FROM guilds')
   with LOCK:
    due_ids={int(g['id']) for g in guilds if auction_changes.needs_scan(DB,int(g['id']))}
   items=market_items.list_items() if due_ids else []
   # Average gold prices come from confirmed current market history.
   prices=guild_capital.average_gold_prices([x['item_id'] for x in items]) if items else {}
   item_map={int(x['item_id']):{
     'title':str(x['title']).removeprefix('Книга - '),
     'category':x['category'],
     'category_title':market_items.CATEGORIES.get(x['category'],x['category']),
     'category_icon':{'активки':'📕','пассивки':'📘','адмы':'🔔','ингредиенты':'🌿','стройка':'🪵','карты':'🗺️','кольца':'💍','снаряжение':'🛡️','питомцы':'🐾','души':'🍥'}.get(x['category'],'📦'),
     'item_icon':market_items.display_icon(x)} for x in items}
   for g in guilds:
    gid=int(g['id'])
    cfg=jcfg(g)
    discount=int(cfg.get('auction_discount',10))
    slice_count=max(1,min(24,int(cfg.get('auction_scan_hours',15))//3))
    if gid in due_ids and prices:
     with LOCK:
      if auction_changes.record_scan(DB,gid,prices,discount):DB.commit()
    # Never send a report built exclusively from stale old snapshots.
    if not prices:continue
    # Sending corrections respects each guild's auction notification toggle.
    # Even with notices off, local snapshots keep accumulating (max 24).
    with LOCK:
     DB.execute('CREATE TABLE IF NOT EXISTS guild_auction_frozen (guild_id INTEGER,item_id INTEGER,avg_gold TEXT,PRIMARY KEY(guild_id,item_id))')
     exists=DB.execute('SELECT 1 FROM guild_auction_frozen WHERE guild_id=? LIMIT 1',(gid,)).fetchone()
     due=auction_changes.is_report_due(DB,gid,slice_count)
     if not exists or due:
      means=auction_changes.averaged_latest_scans(DB,gid,slice_count)
      auction_changes.freeze_prices(DB,gid,means or prices)
      if due and not cfg.get('notice_auction',False):auction_changes.mark_report_sent(DB,gid,{})
      DB.commit()
    if not cfg.get('notice_auction',False):continue
    auto_items={iid:meta for iid,meta in item_map.items()
                if guild_market_controls.price_for(gid, {'item_id':iid,'category':meta['category']})[0] is None}
    # Fixed categories do not generate false market-price change notices.
    if not auto_items:continue
    with AUCTION_REPORT_DISPATCH_LOCK:
     with LOCK:
      prepared=auction_changes.prepare_report(DB,gid,auto_items,discount,slice_count)
     if prepared is None:continue
     messages,new_prices=prepared
     try:
      for page in messages:
       vk.messages.send(peer_id=int(g['chat_peer']),random_id=random.randint(1,2147483647),
                        message=page,disable_mentions=1)
       time.sleep(0.4)
     except Exception:
      LOG.exception('Auction report sending failed guild=%s; will retry',gid)
      continue
     # Advance the scheduling baseline even when nothing changed, silently.
     with LOCK:
      auction_changes.mark_report_sent(DB,gid,new_prices)
      DB.commit()
     if messages:
      LOG.info('Auction adjustment guild=%s pages=%d prices=%d',gid,len(messages),len(new_prices))
  except Exception:
   LOG.exception('Auction report worker error; next check in 60 seconds')
  time.sleep(60)



# The authentic GB bot (server_temnolese.py) stores its personal VK token in
# vk_personal_auth.db, decrypted using vk_personal_auth.key (Fernet). It does NOT
# store this token in trade_bot.sqlite3. Read the original files in-place,
# never copy secrets into the guild bot database, logs, or replacement ZIP.

def _gb_personal_sources():
 """Find GB personal authorization in a regular folder or original GB ZIP.

 The current guild folder is checked first for a previously installed pair;
 any unreadable location is skipped rather than disabling the whole feature.
 """
 sources=[]
 for name in ('GB_BOT_SOURCE_PATH','GB_BOT_DIR','GB_BOT_ZIP_PATH'):
  value=os.getenv(name,'').strip().strip('"').strip("'")
  if value:
   sources.append(Path(os.path.expandvars(value)).expanduser())
 for d in (ROOT,ROOT.parent,ROOT.parent.parent,Path.home()/'Desktop',
           Path.home()/'OneDrive'/'Desktop',Path.home()/'Documents'):
  sources.append(d)
  for folder in ('GB bot','ГБ бот','ГБ БОТ','GB Bot'):
   sources.append(d/folder)
  for archive in ('GB bot.zip','ГБ бот.zip','GB_bot.zip'):
   sources.append(d/archive)
 result=[];seen=set()
 for p in sources:
  name=str(p)
  if name not in seen:
   seen.add(name)
   result.append(p)
 return result


def _gb_personal_auth_bytes(path):
 """Read encrypted GB auth bytes; never return a plaintext secret."""
 if path.is_dir():
  for root in (path,path/'GB bot',path/'ГБ бот'):
   dbfile=root/'vk_personal_auth.db'
   keyfile=root/'vk_personal_auth.key'
   if dbfile.is_file() and keyfile.is_file():
    return dbfile.read_bytes(),keyfile.read_bytes(),str(root)
 elif path.is_file() and path.suffix.lower()=='.zip':
  import zipfile
  with zipfile.ZipFile(path) as archive:
   entries=set(archive.namelist())
   candidates=[name for name in entries if name.endswith('/vk_personal_auth.db') or name=='vk_personal_auth.db']
   for name in candidates:
    prefix=name[:-len('vk_personal_auth.db')]
    key=prefix+'vk_personal_auth.key'
    if key in entries:
     return archive.read(name),archive.read(key),str(path)
 return None


def _gb_auth_decrypt(db_bytes,key_bytes, coder_ids):
 """Decrypt from an in-memory SQLite DB; no Windows temp files or file locks.

 Returns the matched personal VK token only in process memory.
 """
 from cryptography.fernet import Fernet
 con=sqlite3.connect(':memory:')
 try:
  con.deserialize(db_bytes)
  rows=con.execute('SELECT user_id,encrypted_token FROM personal_vk_auth').fetchall()
 finally:
  con.close()
 coder_ids={int(x) for x in coder_ids}
 for uid, encrypted in rows:
  if int(uid) not in coder_ids:
   continue
  token=Fernet(key_bytes.strip()).decrypt(bytes(encrypted)).decode('utf-8').strip()
  if token and not token.startswith('wd1_'):
   return token
 return ''


def _gb_personal_token():
 """Obtain coder's VK token from the original GB encrypted auth, no temp files.

 Never print or log the token itself. A wrong/non-coder token is rejected later
 by the VK API user ID check.
 """
 if CODER_USER_TOKEN:return CODER_USER_TOKEN,'manual','VK_CODER_USER_TOKEN'
 if os.getenv('VK_PERSONAL_MESSAGES_TOKEN','').strip():
  return os.environ['VK_PERSONAL_MESSAGES_TOKEN'].strip(),'manual','VK_PERSONAL_MESSAGES_TOKEN'
 for path in _gb_personal_sources():
  try:
   payload=_gb_personal_auth_bytes(path)
  except (OSError, PermissionError) as exc:
   LOG.warning('CODER PERSONAL DM AUTH source unreadable (%s) at %s; trying next source',type(exc).__name__,path.name)
   continue
  except Exception as exc:
   LOG.warning('CODER PERSONAL DM AUTH source failed (%s) at %s; trying next source',type(exc).__name__,path.name)
   continue
  if payload is None:continue
  db_bytes,key_bytes,source=payload
  try:
   token=_gb_auth_decrypt(db_bytes,key_bytes,CODER)
   if token:
    return token,'gb_personal_auth',source
   LOG.warning('CODER PERSONAL DM AUTH: no coder account record in %s; trying next source',path.name)
  except Exception as exc:
   LOG.warning('CODER PERSONAL DM AUTH decrypt failed (%s) source=%s; trying next source',type(exc).__name__,path.name)
 return '','missing_gb_personal_auth',''

_CODER_DM_LOCK=threading.RLock()
_CODER_DM_SEEN={}
_CODER_DM_WAITING={}
_CODER_DM_STARTED=int(time.time())


def _coder_dm_claim(sender,message_id,date=0):
 """Deduplicate cross-worker LongPoll and history polling, ignore old messages."""
 if int(date or 0) and int(date)<_CODER_DM_STARTED-5:return False
 if int(message_id)<=0:return False
 with _CODER_DM_LOCK:
  now=time.monotonic()
  if len(_CODER_DM_SEEN)>3000:
   for k,v in list(_CODER_DM_SEEN.items()):
    if now-v>7200:_CODER_DM_SEEN.pop(k,None)
  identity=(int(sender),int(message_id))
  if identity in _CODER_DM_SEEN:return False
  _CODER_DM_SEEN[identity]=now
  return True


def _coder_dm_process(api, sender, body):
 """Handle a player's direct message, never logs token content."""
 sender=int(sender)
 text=str(body or '').strip()
 if not text:return
 def reply(message):
  api.messages.send(peer_id=sender,random_id=random.randint(1,2147483647),message=message,dont_parse_links=1)
 command=text.casefold()
 if command in ('/токен колодца','токен колодца'):
  with _CODER_DM_LOCK:_CODER_DM_WAITING[sender]=time.monotonic()+1800
  reply(guild_buffs.TOKEN_GUIDE)
  LOG.info('CODER PERSONAL DM GUIDE sent user_id=%d',sender)
  return
 if command in ('/отмена','отмена'):
  with _CODER_DM_LOCK:was_waiting=_CODER_DM_WAITING.pop(sender,None)
  if was_waiting:reply('✅ Отменено. Чтобы начать снова, напиши /токен колодца.')
  return
 if text.startswith('wd1_'):
  # The player already knows how to obtain a token: no /токен колодца pre-step.
  if not re.fullmatch(r'wd1_[A-Za-z0-9_\-]{20,}',text):
   reply('❌ Неверный формат WD-токена. Пришли его целиком без пробелов.')
   return
  g=current_guild(sender)
  try:
   result=guild_buffs.register_private_token(text,sender,g,DB,LOCK,reply,member,coder_ids=CODER,activate=True)
   if result:
    with _CODER_DM_LOCK:_CODER_DM_WAITING.pop(sender,None)
   LOG.info('CODER PERSONAL DM token checked user_id=%d (value hidden)',sender)
  except Exception as exc:
   LOG.error('CODER PERSONAL DM token verification error type=%s (value hidden)',type(exc).__name__)
   reply('❌ Не удалось проверить WD-токен. Попробуй позже.')


def _coder_dm_history_worker(api,owner,stop_event):
 """GB bot-style fallback for cases where VK user LongPoll omits incoming events.

 Only the most recent direct-message conversations, and only messages created
 after startup, are considered; no message bodies are logged.
 """
 while not stop_event.is_set():
  try:
   guild_trade_deposits.poll_personal(api,owner)
   items=api.messages.getConversations(count=50,filter='all').get('items') or []
   for item in items[:8]:
    peer=int(((item.get('conversation') or {}).get('peer') or {}).get('id') or 0)
    if not 0<peer<2000000000 or peer==owner:continue
    last=item.get('last_message') or {}
    # Read a short history in chronological order. A player may send the
    # command and WD token consecutively before the next polling cycle.
    if int(last.get('date') or 0)<_CODER_DM_STARTED-5:
     continue
    messages=api.messages.getHistory(user_id=peer,count=8).get('items') or []
    time.sleep(0.45)
    for msg in reversed(messages):
     if int(msg.get('from_id') or 0)!=peer:continue
     msgid=int(msg.get('id') or 0)
     if not _coder_dm_claim(peer,msgid,msg.get('date')):continue
     try:_coder_dm_process(api,peer,msg.get('text') or '')
     except Exception as exc:
      LOG.error('CODER PERSONAL DM POLL process failed type=%s',type(exc).__name__)
   stop_event.wait(12)
  except Exception as exc:
   LOG.warning('CODER PERSONAL DM POLL FAILED type=%s; retrying',type(exc).__name__)
   stop_event.wait(30)


_WD_HISTORY_READER = None
_WD_HISTORY_VERIFIED_UNTIL = 0

def _wd_personal_history_reader(peer):
 global _WD_HISTORY_READER, _WD_HISTORY_VERIFIED_UNTIL
 # Explicit mapping supplied by the coder for Happy Wolves only.
 if int(peer)!=2000000001:return None
 g=fetch('SELECT id,name FROM guilds WHERE chat_peer=?',(peer,))
 if not g or int(g['id'])!=1 or str(g['name']).strip().casefold()!='happy wolves':return None
 try:
  if _WD_HISTORY_READER is None or time.monotonic()>=_WD_HISTORY_VERIFIED_UNTIL:
   secret,kind,source=_gb_personal_token()
   if not secret:return None
   api=vk_api.VkApi(token=secret).get_api()
   info=api.users.get()
   if not info or int(info[0]['id'])!=621499736 or 621499736 not in CODER:return None
   members=api.messages.getConversationMembers(peer_id=2000000530).get('items',[])
   if not any(int(m.get('member_id',0))==-232814401 for m in members):return None
   _WD_HISTORY_READER=api
   _WD_HISTORY_VERIFIED_UNTIL=time.monotonic()+300
  return _WD_HISTORY_READER,2000000530
 except Exception as exc:
  _WD_HISTORY_READER=None
  LOG.warning('WD personal history fallback unavailable (%s)',type(exc).__name__)
  return None


def coder_private_longpoll_loop():
 """Use exactly GB bot's encrypted personal authorization and user LongPoll."""
 from vk_api.longpoll import VkLongPoll,VkEventType
 while True:
  secret,kind,source=_gb_personal_token()
  if not secret:
   LOG.error('CODER PERSONAL DM DISABLED: %s. Configure GB_BOT_SOURCE_PATH to the GB bot folder or GB bot.zip.',kind)
   time.sleep(60)
   continue
  try:
   session=vk_api.VkApi(token=secret)
   api=session.get_api()
   info=api.users.get()
   owner=int(info[0]['id']) if info else 0
   if owner not in CODER:
    LOG.error('CODER PERSONAL DM INVALID: token owner %d is not in CODER_VK_IDS',owner)
    time.sleep(60)
    continue
   # Confirm real read permission before reporting a healthy personal inbox.
   try:
    api.messages.getConversations(count=1,filter='all')
   except Exception as auth_exc:
    LOG.error('CODER PERSONAL DM ACCESS DENIED: cannot read personal conversations (%s). Confirm VK messages permission and personal token.',type(auth_exc).__name__)
    time.sleep(30)
    continue
   listener=VkLongPoll(session)
   LOG.info('CODER PERSONAL DM READY: authenticated coder VK ID=%d via %s; inbox read verified',owner,kind)
   # The GB bot uses a fallback for VK user LongPoll inconsistencies.
   stop_history=threading.Event()
   threading.Thread(target=_coder_dm_history_worker,args=(api,owner,stop_history),daemon=True,name='CoderDMHistory').start()
   for event in listener.listen():
    if event.type != VkEventType.MESSAGE_NEW or not getattr(event,'from_user',False) or not getattr(event,'to_me',False):
     continue
    sender=int(getattr(event,'user_id',0) or 0)
    if sender<=0 or sender==owner:continue
    mid=int(getattr(event,'message_id',0) or 0)
    if not _coder_dm_claim(sender,mid):continue
    try:_coder_dm_process(api,sender,getattr(event,'message',None) or getattr(event,'text',''))
    except Exception as exc:
     LOG.error('CODER PERSONAL DM handler failed type=%s; text hidden',type(exc).__name__)
  except Exception as exc:
   LOG.error('CODER PERSONAL DM CONNECTION FAILED (%s); check VK personal messages permissions',type(exc).__name__)
   time.sleep(30)
  finally:
   if 'stop_history' in locals():
    stop_history.set()
    del stop_history


# Long-poll must never wait for WellDungeon (HTTP, 10 s cooldown) or VK sends.
# FIFO per chat/sender lane prevents command-order inversions. Authenticated
# WellDungeon game messages run on a dedicated serial lane for ledger order.
MESSAGE_LANES=[ThreadPoolExecutor(max_workers=1,thread_name_prefix=f'GuildMsg{i}')
               for i in range(6)]
GAME_LEDGER_LANE=ThreadPoolExecutor(max_workers=1,thread_name_prefix='WDLedger')
TRADER_HINT_LANE=ThreadPoolExecutor(max_workers=3,thread_name_prefix='TraderHint')

def _fast_trader_hint(m):
 try:
  import guild_trader_hint
  peer=int(m['peer_id'])
  g=fetch('SELECT * FROM guilds WHERE chat_peer=?',(peer,))
  if not g:return
  vk=vk_api.VkApi(token=TOKEN).get_api()
  answer=guild_trader_hint.forward_quote(m,lambda name:guild_market_price(name,g,fast=True,viewer_uid=m.get("from_id")),jcfg(g))
  if answer:send(vk,peer,answer)
 except Exception:LOG.exception('Fast trader hint failed')


def _process_incoming(vk,m,game_message=False):
    peer=int(m['peer_id'])
    try:
        # Personal world-boss timers are independent of guild banking, tax and game actions.
        caption=str(m.get('text') or '').strip().casefold()
        if int(m.get('from_id') or 0)>0 and m.get('fwd_messages') and not (caption.startswith('/') or caption=='налог' or caption.startswith('налог ')):
            if peer<2000000000 or fetch('SELECT id FROM guilds WHERE chat_peer=?',(peer,)):
                try:
                    if guild_world_boss.handle_forward(DB,LOCK,m,lambda text:send(vk,peer,text,enable_mentions=True)):
                        return
                except Exception:
                    LOG.exception('World boss forward processing failed peer=%s',peer)
        if int(m.get('from_id') or 0)>0 and str(m.get('text') or '').strip().casefold()=='/мой налог':
            uid=int(m['from_id'])
            g=fetch('SELECT * FROM guilds WHERE chat_peer=?',(peer,)) if peer>=2000000000 else current_guild(uid)
            if not g:return send(vk,peer,'❌ Гильдия не найдена.')
            try:return send(vk,peer,guild_taxes.account_text(DB,LOCK,int(g['id']),uid))
            except Exception:
                LOG.exception('Tax profile failed')
                return send(vk,peer,'❌ Ошибка чтения налогового профиля. Проверь logs/bot.log.')
        if peer>=2000000000:chat(vk,m)
        else:dm(vk,m)
    except Exception:
        LOG.exception('Message processing failed peer=%s',peer)

def _warehouse_return_retry_loop():
    vk=vk_api.VkApi(token=TOKEN).get_api()
    # Worker starts on bot launch. Only read-only verification failures can
    # be retried; unknown results from mutating API calls are never replayed.
    retry_delay=1
    while True:
        try:
            results=guild_limit_autoreturn.resume_api_waiting_returns(DB,LOCK)
            retry_delay=1
            for gid,source,status,detail in results:
                LOG.info('Deferred warehouse return guild=%s source=%s result=%s',gid,source,status)
                with LOCK:
                    row=DB.execute('SELECT chat_peer FROM guilds WHERE id=?',(gid,)).fetchone()
                    job=DB.execute('SELECT owner_vk_id,item_title,quantity FROM guild_limit_returns WHERE guild_id=? AND deposit_source=?',(gid,source)).fetchone()
                if row and row[0] and job:
                    uid,title,qty=job
                    label=(f'✅ [id{uid}|Игрок], возврат сверх лимита: {title} — {qty} шт. Без списания баланса.' if status=='returned' else f'⚠️ [id{uid}|Игрок], возврат {title} — {qty} шт. требует проверки Кодера. Повторно не сдавайте.')
                    send(vk,int(row[0]),label)
        except Exception:
            LOG.exception('Warehouse return recovery loop failed')
            retry_delay=min(60,max(5,retry_delay*2))
        time.sleep(retry_delay)

def main():
 market_items.ensure_core_items()
 if not TOKEN or TOKEN.startswith('PUT_'):raise SystemExit('VK_GROUP_TOKEN missing. Restore your .env from the ORIGINAL guild bot backup (not the old statistics bot). Run Восстановить_настройки.bat if needed.')
 if not CODER:LOG.warning('CODER_VK_IDS unset: no one can connect guilds')
 LOG.info('Starting VK group=%d, coder_count=%d, guilds=%d',GROUP,len(CODER),len(allrows('SELECT id FROM guilds')))
 threading.Thread(target=coder_private_longpoll_loop,daemon=True,name='CoderPrivateVKInbox').start()
 guild_limit_autoreturn.recover_interrupted_returns(DB,LOCK)
 threading.Thread(target=_warehouse_return_retry_loop,daemon=True,name='WarehouseReturnRetry').start()
 reconnect_failures=0
 wd_thread_started=False
 auction_thread_started=False
 preorder_thread_started=False
 trade_thread_started=False
 wd_chat_monitor_started=False
 world_boss_thread_started=False
 while True:
  try:
   # The Long Poll server and key must be retrieved again after an outage.
   session=vk_api.VkApi(token=TOKEN)
   vk=session.get_api()
   lp=VkBotLongPoll(session,GROUP,wait=25)
   if not globals().get('_tax_notice_started',False):
    threading.Thread(target=guild_taxes.weekly_notice_loop,args=(vk,DB,LOCK),daemon=True,name='GuildTaxNotice').start()
    globals()['_tax_notice_started']=True
   if not world_boss_thread_started:
    threading.Thread(target=guild_world_boss.monitor_loop,args=(vk,DB,LOCK),daemon=True,name='WorldBossTimers').start()
    world_boss_thread_started=True
   if not wd_thread_started and WD_NOTIFICATIONS:
    if not WD_TOKEN:LOG.warning('WD_TOKEN missing: WD API may reject request')
    threading.Thread(target=wd_notice_loop,args=(vk,),daemon=True,name='WellDungeonSystemMessages').start()
    wd_thread_started=True
   if not auction_thread_started:
    threading.Thread(target=auction_price_report_loop,args=(vk,),daemon=True,name='GuildAuctionReport').start()
    auction_thread_started=True
   if not trade_thread_started:
    threading.Thread(target=guild_trade_shop.run,args=(DB,LOCK,CODER,jcfg,vk),daemon=True,name="TradeShopVK").start()
    trade_thread_started=True
   if not preorder_thread_started:
    threading.Thread(target=guild_book_preorders.reminder_loop,
       args=(vk,DB,LOCK,CODER),daemon=True,name='GuildBookPreorderReminder').start()
    preorder_thread_started=True
   if not wd_chat_monitor_started:
    threading.Thread(target=guild_wd_chat_monitor.monitor_loop,
      args=(vk,DB,LOCK,lambda:allrows('SELECT chat_peer FROM guilds'),chat),
      kwargs={'personal_reader':_wd_personal_history_reader},daemon=True,name='WDWarehouseChatMonitor').start()
    wd_chat_monitor_started=True
   LOG.info('Guild bot active file=%s', __file__)
   if not globals().get('_buff_monitor_started',False):
    threading.Thread(target=guild_buffs.monitor_loop,args=(DB,LOCK,lambda:allrows('SELECT id,chat_peer FROM guilds'),lambda peer,text:send(vk,peer,text),vk),daemon=True,name='GuildBuffDispatcher').start()
    globals()['_buff_monitor_started']=True
   LOG.info('VK connected, listening for messages')
   # Resume only queued (never processing/uncertain) orders after restart.
   for _guild in allrows('SELECT id,chat_peer FROM guilds'):
    try:
     _peer=int(_guild['chat_peer'])
     guild_buffs._launch(DB,LOCK,int(_guild['id']),lambda text,p=_peer:send(vk,p,text))
    except Exception:LOG.exception('BUFF QUEUE RESUME guild=%s',_guild['id'])
   reconnect_failures=0
   for ev in lp.listen():
    if ev.type==VkBotEventType.MESSAGE_EVENT:
     event=ev.object
     try:
      peer=int(event['peer_id']);uid=int(event['user_id'])
      event_id=event['event_id'];cmid=int(event.get('conversation_message_id') or 0)
      if peer>=2000000000:
       # Confirm the click BEFORE any database lookup or network request.
       # VK otherwise shows an indefinite loading spinner on callback buttons.
       try:
        vk.messages.sendMessageEventAnswer(event_id=event_id,user_id=uid,peer_id=peer)
       except Exception:
        LOG.exception('CHAT BUTTON ACK FAILED peer=%s uid=%s',peer,uid)
       code=guild_chat_callback_payload(event.get('payload'))
       LOG.info('CHAT BUTTON RECEIVED peer=%s uid=%s code=%s',peer,uid,code)
       if code in ('warehouse','rate','books'):
        threading.Thread(target=process_guild_chat_button,
                         args=(vk,peer,uid,code),daemon=True,
                         name='GuildChat-'+code+'-'+str(peer)).start()
       elif code=='links':
        try:show_guild_links(vk,peer)
        except Exception:LOG.exception('CHAT LINKS FAILED peer=%s',peer)
       continue
      vk.messages.sendMessageEventAnswer(event_id=event_id,user_id=uid,peer_id=peer)
      LOG.info('BUTTON CLICK uid=%s peer=%s cmid=%s payload=%s',uid,peer,cmid,str(event.get('payload'))[:150])
      dm(vk,{'peer_id':peer,'from_id':uid,'text':'','payload':event['payload']},edit_cmid=cmid)
     except Exception:LOG.exception('Callback failed')
     continue
    if ev.type!=VkBotEventType.MESSAGE_NEW:continue
    m=ev.object.message
    if m.get('out'):continue
    peer=int(m['peer_id'])
    sender=int(m.get('from_id') or 0)
    # Allow a single authenticated negative group ID in *guild chats*.
    # Other community messages are never processed for financial operations.
    if sender<=0 and not (peer>=2000000000 and sender==official_wd_sender(vk)):
     continue
    cmid=int(m.get('conversation_message_id') or m.get('id') or 0)
    if cmid and not execute('INSERT OR IGNORE INTO incoming VALUES(?,?)',(peer,cmid)).rowcount:continue
    if peer>=2000000000 and sender>0 and not str(m.get('text') or '').strip() and m.get('fwd_messages'):
     import guild_trader_hint
     if guild_trader_hint.forwarded_offer(m):
      TRADER_HINT_LANE.submit(_fast_trader_hint,dict(m))
      continue
    if peer>=2000000000 and sender==official_wd_sender(vk):
     GAME_LEDGER_LANE.submit(_process_incoming,vk,m,True)
    else:
     lane=MESSAGE_LANES[(peer if peer<2000000000 else sender)%len(MESSAGE_LANES)]
     lane.submit(_process_incoming,vk,m,False)
  except KeyboardInterrupt:raise
  except Exception as exc:
   reconnect_failures+=1
   delay=min(120, 5*2**min(reconnect_failures-1,5))
   LOG.warning('VK connection unavailable: %s. Reconnect in %d seconds.',
               type(exc).__name__,delay,exc_info=True)
   time.sleep(delay)

if __name__=='__main__':main()
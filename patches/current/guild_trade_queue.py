"""Shared, prepaid shop queue. All balance writes use the guild SQLite transaction."""
import json, time
from decimal import Decimal, ROUND_HALF_UP

ACTIVE=('open','requested','processing','uncertain')
FIELDS={0:'balance_shards',1:'balance1',2:'balance2',3:'balance3'}
BOOKS={'активки','пассивки'}
OTHER_CATEGORIES={'карты','снаряжение'}
CATEGORIES=BOOKS|{'ингредиенты','кольца','питомцы'}|OTHER_CATEGORIES
# Shop-only placement: keep the GI pricing/limit category unchanged.
OTHER_ITEM_IDS=frozenset({14270,15301})
# Display these five ADM materials under Ingredients in the shop only.
# Retain the GI category for prices, currency, limits and warehouse accounting.
ADM_INGREDIENT_IDS=frozenset({14454,14521,14522,14527,14549})
PRICING_CATEGORIES=CATEGORIES|{'адмы'}

def is_trade_item(item):
    return bool(item and (item['category'] in CATEGORIES or int(item['item_id']) in ADM_INGREDIENT_IDS|OTHER_ITEM_IDS))

def in_section(item,categories):
    if int(item['item_id']) in OTHER_ITEM_IDS:
        return bool(OTHER_CATEGORIES.intersection(categories))
    if int(item['item_id']) in ADM_INGREDIENT_IDS:
        return 'ингредиенты' in categories
    return item['category'] in categories


def schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS guild_trade_orders (
      id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
      vk_id INTEGER NOT NULL, source_key TEXT NOT NULL, item_id INTEGER NOT NULL,
      title TEXT NOT NULL, category TEXT NOT NULL, quantity INTEGER NOT NULL,
      delivered INTEGER NOT NULL DEFAULT 0, slot INTEGER NOT NULL, paid NUMERIC NOT NULL,
      status TEXT NOT NULL DEFAULT 'open', requested_qty INTEGER NOT NULL DEFAULT 0,
      created_unix INTEGER NOT NULL, updated_unix INTEGER NOT NULL,
      attempt INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '',
      UNIQUE(guild_id,source_key))''')
    if 'prize' not in {r[1] for r in db.execute('PRAGMA table_info(guild_trade_orders)')}:
        db.execute('ALTER TABLE guild_trade_orders ADD COLUMN prize INTEGER NOT NULL DEFAULT 0')
    columns={r[1] for r in db.execute('PRAGMA table_info(guild_trade_orders)')}
    for name in ('auto_issue','retry_after','ready_notified'):
        if name not in columns:
            db.execute(f'ALTER TABLE guild_trade_orders ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0')
    db.execute('''CREATE TABLE IF NOT EXISTS guild_trade_incoming(guild_id INTEGER NOT NULL, vk_id INTEGER NOT NULL, cmid INTEGER NOT NULL, PRIMARY KEY(guild_id,vk_id,cmid))''')
    db.execute('''CREATE TABLE IF NOT EXISTS guild_trade_prefs(guild_id INTEGER NOT NULL, vk_id INTEGER NOT NULL, mode TEXT NOT NULL, PRIMARY KEY(guild_id,vk_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS guild_trade_voice(
      guild_id INTEGER NOT NULL, group_id INTEGER NOT NULL, source_peer_id INTEGER NOT NULL,
      source_cmid INTEGER, source_mid INTEGER, saved_by INTEGER NOT NULL,
      saved_at INTEGER NOT NULL, PRIMARY KEY(guild_id,group_id))''')
    db.execute('CREATE INDEX IF NOT EXISTS ix_trade_fifo ON guild_trade_orders(guild_id,item_id,status,id)')
    # Outbox is independent of payment and issuance. Existing orders are not replayed.
    db.execute("""CREATE TABLE IF NOT EXISTS guild_trade_order_notices(
        guild_id INTEGER NOT NULL, order_id INTEGER NOT NULL, coder_uid INTEGER NOT NULL,
        customer_uid INTEGER NOT NULL, title TEXT NOT NULL, quantity INTEGER NOT NULL,
        shortage INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
        retry_after INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(guild_id,order_id,coder_uid))""")


def migrate_manual_claim(db,gid):
    # Old automatic requests must not be sent after upgrade without a new claim.
    # Never touch in-flight or uncertain transfers, delivered items or payments.
    db.execute("""UPDATE guild_trade_orders SET status='open',requested_qty=0,
        retry_after=0,ready_notified=0 WHERE guild_id=? AND status='requested' AND auto_issue=1""",(gid,))
    db.execute("UPDATE guild_trade_orders SET auto_issue=0 WHERE guild_id=? AND auto_issue=1",(gid,))

def money(x): return Decimal(str(x)).quantize(Decimal('.01'),rounding=ROUND_HALF_UP)

def fmt(x): return format(money(x),'f').rstrip('0').rstrip('.')

def audit(db,gid,uid,action,**details):
    db.execute('INSERT INTO audit(guild_id,actor,action,details) VALUES(?,?,?,?)',
               (gid,uid,'trade_'+action,json.dumps(details,ensure_ascii=False)))

def trade_claim(db,gid,iid,*,before=None):
    sql="SELECT COALESCE(SUM(quantity-delivered),0) FROM guild_trade_orders WHERE guild_id=? AND item_id=? AND status IN ('open','requested','processing','uncertain')"
    args=[gid,iid]
    if before is not None: sql+=' AND created_unix<?';args.append(before)
    return int(db.execute(sql,args).fetchone()[0])

def legacy_claim(db,gid,iid,*,before=None):
    sql="""SELECT COALESCE(SUM(MAX(0,quantity-reserved_quantity)),0) FROM guild_book_preorders
       WHERE guild_id=? AND item_id=? AND status IN ('pending','ready','reserving','sending','uncertain','returning')"""
    args=[gid,iid]
    if before is not None: sql+=' AND created_unix<=?';args.append(before)
    return int(db.execute(sql,args).fetchone()[0])

def direct_claim(db,gid,iid):
    return int(db.execute("""SELECT COALESCE(SUM(quantity),0) FROM guild_warehouse_orders
        WHERE guild_id=? AND item_id=? AND source_key NOT LIKE 'trade:%'
        AND status IN ('reserved','uncertain','external_withdrawn','external_transfer_uncertain','external_return_uncertain')""",(gid,iid)).fetchone()[0])

def ahead(db,row):
    gid,iid=int(row['guild_id']),int(row['item_id'])
    n=db.execute("""SELECT COALESCE(SUM(quantity-delivered),0) FROM guild_trade_orders
      WHERE guild_id=? AND item_id=? AND id<? AND status IN ('open','requested','processing','uncertain')""",(gid,iid,row['id'])).fetchone()[0]
    return int(n)+legacy_claim(db,gid,iid,before=int(row['created_unix']))

def progress(db,row,counts):
    if counts is None:return None,None
    before=ahead(db,row)
    stock=max(0,int(counts.get(int(row['item_id']),0))-direct_claim(db,row['guild_id'],row['item_id']))
    rem=int(row['quantity'])-int(row['delivered'])
    return min(rem,max(0,stock-before)),max(0,before-stock)

def total_shortage(db,gid,iid,stock):
    """Missing units across the shared FIFO, including GI and direct claims."""
    return max(0,trade_claim(db,gid,iid)+legacy_claim(db,gid,iid)
               +direct_claim(db,gid,iid)-max(0,int(stock)))

def enqueue_shortage(db,row,counts,coders):
    """Called under the order transaction; at most one notice per order/coder."""
    collected,_=progress(db,row,counts)
    remaining=int(row['quantity'])-int(row['delivered'])
    if collected is None or collected>=remaining:return
    missing=total_shortage(db,row['guild_id'],row['item_id'],counts.get(row['item_id'],0))
    db.executemany("""INSERT OR IGNORE INTO guild_trade_order_notices
        (guild_id,order_id,coder_uid,customer_uid,title,quantity,shortage)
        VALUES(?,?,?,?,?,?,?)""",
        [(row['guild_id'],row['id'],int(coder),row['vk_id'],row['title'],remaining,missing)
         for coder in sorted(set(coders)) if int(coder)>0])

def create(db,lock,gid,uid,source,item,qty,slot,amount,settings,coders,*,prize=False,actor=None,auto_issue=False,notice_counts=None):
    field=FIELDS[slot]; now=int(time.time())
    if prize and actor not in coders:raise PermissionError('coder only')
    with lock:
        try:
            db.execute('BEGIN IMMEDIATE')
            prev=db.execute('SELECT id FROM guild_trade_orders WHERE guild_id=? AND source_key=?',(gid,source)).fetchone()
            if prev:db.rollback();return 'duplicate',int(prev[0])
            m=db.execute(f'SELECT role,{field} FROM members WHERE guild_id=? AND vk_id=?',(gid,uid)).fetchone()
            if not m:db.rollback();return 'member',None
            staff=uid in coders or str(m['role']).casefold() in ('кодер','гм','модератор','офицер')
            paid=money(0 if prize or (staff and not settings.get('gm_balance_deduct',True)) else amount)
            if paid<0:raise ValueError('negative price')
            if not staff and money(m[field])<paid:db.rollback();return 'funds',m[field]
            db.execute(f'UPDATE members SET {field}=ROUND({field}-?,2) WHERE guild_id=? AND vk_id=?',(float(paid),gid,uid))
            oid=db.execute('''INSERT INTO guild_trade_orders(guild_id,vk_id,source_key,item_id,title,category,quantity,slot,paid,created_unix,updated_unix,prize,auto_issue)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',(gid,uid,source,int(item['item_id']),item['title'],item['category'],qty,slot,float(paid),now,now,int(prize),int(auto_issue))).lastrowid
            audit(db,gid,actor if prize else uid,'created',order_id=oid,quantity=qty,paid=str(paid),slot=slot,prize=prize,recipient=uid)
            if notice_counts is not None and not prize:
                order=db.execute('SELECT * FROM guild_trade_orders WHERE id=? AND guild_id=?',(oid,gid)).fetchone()
                enqueue_shortage(db,order,notice_counts,coders)
            db.commit();return 'ok',(oid,paid)
        except Exception:db.rollback();raise

def cancel(db,lock,gid,uid,oid,counts,coders,now=None):
    now=int(time.time()) if now is None else now
    with lock:
        try:
            db.execute('BEGIN IMMEDIATE')
            r=db.execute('SELECT * FROM guild_trade_orders WHERE guild_id=? AND id=?',(gid,oid)).fetchone()
            if not r or (r['vk_id']!=uid and uid not in coders):db.rollback();return 'not_found',None
            if r['status'] not in ('open','requested') or (r['prize'] and r['delivered']>0):db.rollback();return 'blocked',None
            age=now-int(r['created_unix']);rem=r['quantity']-r['delivered']
            collected,_=progress(db,r,counts)
            late=r['category'] not in BOOKS and r['status']=='open' and age>=30*86400 and collected is not None and collected<rem
            if uid not in coders and age>24*3600 and not late and not r['prize']:db.rollback();return 'expired',None
            # Refund the unused part of original prepaid total, not today's price.
            used=money(money(r['paid'])*Decimal(r['delivered'])/Decimal(r['quantity']))
            refund=money(r['paid'])-used;field=FIELDS[r['slot']]
            if db.execute(f'UPDATE members SET {field}=ROUND({field}+?,2) WHERE guild_id=? AND vk_id=?',(float(refund),gid,r['vk_id'])).rowcount!=1:
                raise RuntimeError('missing refund wallet')
            db.execute("UPDATE guild_trade_orders SET status='cancelled',requested_qty=0,updated_unix=? WHERE id=?",(now,oid))
            audit(db,gid,uid,'cancelled',order_id=oid,refund=str(refund))
            db.commit();return 'ok',(refund,r['slot'])
        except Exception:db.rollback();raise

"""Virtual book reservations; existing physical reservations remain accounted for."""
import guild_book_preorders as p
import guild_trade_queue as q
import guild_warehouse_orders as w

_original_schema=p.ensure_schema
_original_deliver=p._deliver_order
_original_cancel=p._cancel_unlocked

def schema(db):
    _original_schema(db)
    if 'physical_reserved' not in {r[1] for r in db.execute('PRAGMA table_info(guild_book_preorders)')}:
        db.execute('ALTER TABLE guild_book_preorders ADD COLUMN physical_reserved INTEGER NOT NULL DEFAULT 0')
        db.execute('UPDATE guild_book_preorders SET physical_reserved=reserved_quantity')

def claim(db,gid,iid,*,before=None):
    schema(db)
    sql="""SELECT COALESCE(SUM(MAX(0,quantity-physical_reserved)),0) FROM guild_book_preorders
        WHERE guild_id=? AND item_id=? AND status IN ('pending','ready','reserving','sending','uncertain','returning')"""
    args=[gid,iid]
    if before is not None:sql+=' AND created_unix<=?';args.append(before)
    return int(db.execute(sql,args).fetchone()[0])

def allocate(vk,db,lock,gid,item_id,coders):
    token=w.resolve_token(gid,int(db.execute('SELECT COUNT(*) FROM guilds').fetchone()[0]))
    if not token:return
    try:live=w._warehouse_live_count(token,item_id)
    except Exception:return
    ready=[]
    with lock:
        schema(db);q.schema(db)
        live=max(0,live-q.direct_claim(db,gid,item_id)-q.trade_claim(db,gid,item_id))
        rows=db.execute("""SELECT * FROM guild_book_preorders WHERE guild_id=? AND item_id=?
            AND status IN ('pending','ready','reserving','sending','uncertain','returning') ORDER BY created_unix,id""",(gid,item_id)).fetchall()
        for r in rows:
            physical=int(r['physical_reserved'])
            if r['status'] not in ('pending','ready'):
                live=max(0,live-max(0,int(r['quantity'])-physical))
                continue
            take=min(live,max(0,int(r['quantity'])-physical))
            live-=take
            total=physical+take
            status='ready' if total==int(r['quantity']) else 'pending'
            db.execute('UPDATE guild_book_preorders SET reserved_quantity=?,status=? WHERE id=?',(total,status,r['id']))
            if status=='ready':ready.append(int(r['id']))
        db.commit()
    for oid in ready:deliver(vk,db,lock,gid,oid,coders)

def deliver(vk,db,lock,gid,order_id,coders,**kwargs):
    with lock:
        schema(db)
        r=db.execute("SELECT * FROM guild_book_preorders WHERE guild_id=? AND id=? AND status='ready'",(gid,order_id)).fetchone()
        if not r or int(r['reserved_quantity'])!=int(r['quantity']):return 'not_ready',0
        need=int(r['quantity'])-int(r['physical_reserved'])
        if need>0:
            token=w.resolve_token(gid,int(db.execute('SELECT COUNT(*) FROM guilds').fetchone()[0]))
            if not token:return 'ready',0
            db.execute("UPDATE guild_book_preorders SET status='reserving' WHERE id=?",(order_id,));db.commit()
    if need>0:
        ok,refused,detail=p._wd_call('GuildWarehouseWithdraw',token,int(r['item_id']),need)
        with lock:
            if ok:db.execute("UPDATE guild_book_preorders SET physical_reserved=quantity,status='ready' WHERE id=?",(order_id,))
            else:db.execute("UPDATE guild_book_preorders SET status=?,result_details=? WHERE id=?",('ready' if refused else 'uncertain',detail,order_id))
            db.commit()
        if not ok:return ('ready' if refused else 'uncertain'),0
    return _original_deliver(vk,db,lock,gid,order_id,coders,**kwargs)

def cancel(vk,m,g,order_id,db,lock,coders):
    uid=int(m['from_id']);gid=int(g['id'])
    with lock:
        schema(db)
        r=db.execute('SELECT * FROM guild_book_preorders WHERE guild_id=? AND id=?',(gid,order_id)).fetchone()
        if not r or (uid!=int(r['vk_id']) and uid not in coders) or r['status'] not in ('pending','ready') or (uid not in coders and int(p.time.time())-int(r['created_unix'])>p.CANCEL_SECONDS):
            r=None
        if r:
            db.execute('UPDATE guild_book_preorders SET reserved_quantity=physical_reserved WHERE id=?',(order_id,));db.commit()
    try:return _original_cancel(vk,m,g,order_id,db,lock,coders)
    finally:
        if r:
            with lock:
                db.execute("UPDATE guild_book_preorders SET reserved_quantity=?,status=? WHERE id=? AND status IN ('pending','ready')",(r['reserved_quantity'],r['status'],order_id));db.commit()

def install():
    p.ensure_schema=schema
    p._allocate_fifo_unlocked=allocate
    p._deliver_order=deliver
    p._cancel_unlocked=cancel
    q.legacy_claim=claim

import guild_patron as patron
"""Second VK community, same guild bot process, database and market prices."""
import json, logging, os, random, re, time, threading, hashlib
from pathlib import Path
import guild_trade_queue as q
import guild_trade_admin as admin
import guild_trade_deposits as deposits
import guild_courier_transfers as courier
import guild_trade_log_guard as guard
import guild_market_controls as catalog
import guild_balance_deposits as prices
import guild_capital
from decimal import Decimal
import guild_price_view as pv
import guild_warehouse as warehouse
import guild_warehouse_orders as delivery
import guild_player_profiles as profiles
import guild_book_preorders as legacy
import market_items
import requests

LOG=logging.getLogger('guild.trade.shop')
ISSUE_INTERVAL=20
WAITING_STOCK_INTERVAL=60
ROOT=Path(__file__).resolve().parent
_ORDER_NOTICE_LOCK=threading.Lock()
SECTIONS={'книги':q.BOOKS,'ингры':{'ингредиенты'},'кольца':{'кольца'},'прочее':q.OTHER_CATEGORIES,'питомцы':{'питомцы'}}
HELP='📖 Помощь Торгового Логова\n➖➖➖➖➖➖➖➖➖\nВыберите нужный раздел.'
HELP_TOPICS={'🛒 покупки и заказы': '🛒 Покупки и заказы\n➖➖➖➖➖➖➖➖➖\n▫️ Купить — каталог товаров.\n▫️ Цена Рыбак — стоимость и наличие.\n▫️ Заказать Рыбак - 10 — оформить заказ.\n▫️ Мои заказы — проверить статус.\n▫️ Забрать — отправить готовый заказ в очередь выдачи.\n▫️ Получить Рыбак - 5 — частичное получение.\n▫️ Отменить 50 — отменить заказ №50.\n\n📦 При нехватке товара заказ ставится в очередь сборки.\n💎 Оплата списывается при оформлении.\n📌 Возврат за неполученные товары — в первые 24 часа; для собирающихся не книжных заказов — также позже.', '⭐ статусы и балансы лавки': '⭐ Статусы и балансы Лавки\n➖➖➖➖➖➖➖➖➖\n💎 Баланс — средства для покупок.\n💰 Пополненный баланс — общая сумма пополнений осколками.\n\n⚜️ Почётный покровитель — вечная скидка 5% на книги.\n📌 Получение: суммарное пополнение на 15 000💎 или выдача администрацией представителю ГИ.\nРасходование баланса не уменьшает сумму пополнений.\n\n👤 Профиль — баланс, статус и активные заказы.', '💎 пополнить осколками и предметами': '💎 Пополнить осколками и предметами\n➖➖➖➖➖➖➖➖➖\n1️⃣ Напишите «Пополнить».\n2️⃣ Передайте осколки, золото или принимаемые предметы указанному получателю.\n3️⃣ Перешлите оригинальный игровой лог в ЛС Лавки.\n4️⃣ Дождитесь подтверждения начисления.\n\n📊 Цена НАЗВАНИЕ — стоимость и свободный лимит сдачи.\n⏳ Лог действует 1 час с передачи.\n🔒 Повторное начисление по одному логу не допускается.\n📌 Профиль — проверить баланс.'}

def short(title):return re.sub(r'^книга\s*[-–—]\s*','',str(title),flags=re.I)
def keyboard(rows):
    return json.dumps({'one_time':False,'buttons':[[{'action':{'type':'text','label':label},'color':color} for label,color in row] for row in rows]},ensure_ascii=False)
HOME=keyboard([[('Купить','positive'),('Продать','negative')],[('Профиль','secondary')],[('Помощь','secondary'),('Голос','secondary'),('Курс','secondary')]])
HELP_MENU=keyboard([[('🛒 Покупки и заказы','secondary')],[('⭐ Статусы и балансы Лавки','secondary')],[('💎 Пополнить осколками и предметами','positive')],[('Назад','secondary')]])
HELP_BACK=keyboard([[('Главное меню','secondary')],[('Назад','secondary')]])
CAT_BACK=keyboard([[('Назад','secondary'),('Главное меню','secondary')]])
CATS=keyboard([[('Книги','secondary'),('Ингры','secondary'),('Кольца','secondary')],[('Прочее','secondary'),('Питомцы','secondary')],[('Назад','secondary')]])

def claim_keyboard(oid):
    return json.dumps({'inline':True,'buttons':[[{'action':{'type':'text','label':'Забрать','payload':json.dumps({'trade_claim':int(oid)})},'color':'secondary'}]]},ensure_ascii=False)

def notify_limit_return(gid,uid,oid,title,qty):
    """Notify through the shop VK community, not the guild VK account."""
    import guild_trade_deposits
    shop=guild_trade_deposits._ACTIVE_SHOP
    if shop is None or shop.gid!=int(gid) or shop.vk is None:
        return False
    try:
        shop.send(int(uid),f'📦 Возврат сверх лимита — заказ №{oid} готов.\n{title} — {qty} шт.\nНажмите «Забрать» или напишите: Забрать {oid}',claim_keyboard(oid))
        shop.mark_ready_notified(oid)
        return True
    except Exception:
        LOG.exception('Could not send return order notification order=%s',oid)
        return False


def split(text,limit=3800):
    part=''
    for line in text.splitlines():
        if part and len(part)+len(line)+1>limit:yield part;part=''
        part+=(('\n' if part else '')+line)
    if part:yield part

def parse_quantity(raw):
    raw=raw.strip();m=re.fullmatch(r'(.{1,130}?)\s+[-–—]\s*(\d{1,3})',raw)
    if m:return m[1].strip().strip('[]'),int(m[2])
    if re.search(r'\s[-–—]\s*\d',raw):return '',0
    return raw.strip('[]'),1

class Shop:
    def __init__(self,db,lock,gid,coders,settings_for,guild_vk=None):
        self.db=db;self.lock=lock;self.gid=gid;self.coders=set(coders);self.settings_for=settings_for;self.guild_vk=guild_vk
        self.vk=None;self.snapshot=None;self.snapshot_at=0;self.worker_lock=threading.Lock();self._stock_refresh_lock=threading.Lock()
        self._nav={};self.home=HOME;self.group_id=None;self.next_issue=0;self.next_stock_check=0
        supplied=str(os.getenv('WD_VK_GROUP_ID') or '').lstrip('-')
        self.wd_sender=-int(supplied) if supplied.isdigit() and int(supplied)>0 else deposits.WD_SENDER
    def purchase_discount(self,uid,item,amount):
        return self.member_price(uid,item,amount,True)
    def member_price(self,uid,item,amount,purchase):
        return patron.member_discount(self.db,self.gid,uid,item,amount,self.guild_vk,purchase=purchase,coders=self.coders)
    def guild(self):
        with self.lock:return self.db.execute('SELECT * FROM guilds WHERE id=?',(self.gid,)).fetchone()
    def cfg(self):return self.settings_for(self.guild())
    def rate_text(self):
        rate = guild_capital.conversion_gold_per_100(self.cfg())
        if rate is None or rate <= 0:
            return '⚠️ Курс временно недоступен.'
        per_shard = Decimal(str(rate)) / Decimal(100)
        value = format(per_shard, 'f')
        if '.' in value:
            value = value.rstrip('0').rstrip('.')
        value = value.replace('.', ',')
        return f'Цена 1 осколка - {value} золота'
    def token(self):
        with self.lock:n=self.db.execute('SELECT COUNT(*) FROM guilds').fetchone()[0]
        return delivery.resolve_token(self.gid,n)
    def send(self,uid,text,kb=None):
        if kb in (HOME,HELP_MENU,HELP_BACK,CATS,CAT_BACK):
            self._nav[uid]=kb
        pages=list(split(text))
        for i,p in enumerate(pages):
            args={'peer_id':uid,'random_id':random.randint(1,2147483647),'message':p,'disable_mentions':1}
            if kb and i==len(pages)-1:args['keyboard']=kb
            self.vk.messages.send(**args)
    def notify(self,text,uid=None):
        if uid is not None:
            try:self.send(uid,text)
            except Exception:LOG.warning('Shop notification failed uid=%s',uid)
            return
        # Administrative notifications belong exclusively to the guild community.
        # Never fall back to the trade community, even if guild VK is unavailable.
        for dest in sorted(self.coders):
            try:
                if self.guild_vk is None:raise RuntimeError('guild VK unavailable')
                self.guild_vk.messages.send(peer_id=dest,random_id=random.randint(1,2147483647),message=text[:3800],disable_mentions=1)
            except Exception:LOG.warning('Guild trade notification failed uid=%s',dest)
    def _order_customer_link(self,uid):
        # VK name lookup must never block the notice entirely.
        try:
            user=self.guild_vk.users.get(user_ids=int(uid))[0]
            name=re.sub(r'[\[\]|\r\n]',' ',str(user.get('first_name',''))+' '+str(user.get('last_name',''))).strip()
        except Exception:
            name=''
        return f'[id{int(uid)}|{name[:120] or "Заказчик"}]'

    def flush_order_notices(self):
        """One administrative DM via guild VK, retrying failures with the same random_id."""
        if self.guild_vk is None or not _ORDER_NOTICE_LOCK.acquire(False):return
        try:
            with self.lock:
                rows=self.db.execute("""SELECT * FROM guild_trade_order_notices
                    WHERE guild_id=? AND sent=0 AND retry_after<=?
                    ORDER BY order_id,coder_uid LIMIT 20""",(self.gid,int(time.time()))).fetchall()
            for row in rows:
                oid=int(row['order_id']);dest=int(row['coder_uid'])
                if dest not in self.coders:
                    # Do not send queued notices to former administrators.
                    with self.lock:
                        self.db.execute('UPDATE guild_trade_order_notices SET sent=-1 WHERE guild_id=? AND order_id=? AND coder_uid=?',(self.gid,oid,dest));self.db.commit()
                    continue
                text=(f'🛒 Заказ Торгового логова №{oid} в сборке: {short(row["title"])} — {row["quantity"]} шт.\n'
                      f'Не хватает: {row["shortage"]} шт. (общая очередь)\n'
                      f'Заказчик {self._order_customer_link(row["customer_uid"])}.')
                rid=int.from_bytes(hashlib.sha256(f'order-shortage:{self.gid}:{oid}:{dest}'.encode()).digest()[:4],'big')%2147483646+1
                try:
                    self.guild_vk.messages.send(peer_id=dest,random_id=rid,message=text[:3800],disable_mentions=1)
                except Exception as exc:
                    LOG.warning('Guild trade order notification failed order=%s uid=%s type=%s',oid,dest,type(exc).__name__)
                    with self.lock:
                        self.db.execute('UPDATE guild_trade_order_notices SET retry_after=? WHERE guild_id=? AND order_id=? AND coder_uid=?',(int(time.time())+60,self.gid,oid,dest));self.db.commit()
                    continue
                with self.lock:
                    self.db.execute('UPDATE guild_trade_order_notices SET sent=1 WHERE guild_id=? AND order_id=? AND coder_uid=?',(self.gid,oid,dest));self.db.commit()
        finally:
            _ORDER_NOTICE_LOCK.release()
    def is_keeper(self,uid):
        with self.lock:return courier._looks_like_keeper(self.db,self.gid,uid,self.coders,self.cfg())
    def save_voice(self,m):
        uid=int(m['from_id']);peer=int(m['peer_id'])
        with self.lock:
            role=self.db.execute('SELECT role FROM members WHERE guild_id=? AND vk_id=?',(self.gid,uid)).fetchone()
        if uid not in self.coders and (not role or role['role'] not in ('ГМ','Кодер')):
            return self.send(uid,'⛔ Сохранять голос может только ГМ или Кодер.',HOME)
        if not self.group_id:return self.send(uid,'⚠️ Группа ещё не определена.',HOME)
        reply=m.get('reply_message') or {}
        # Fetch the complete command if Long Poll did not supply the reply IDs.
        def source(obj):
            if not isinstance(obj,dict):return None
            try:
                src=int(obj.get('peer_id') or peer);cmid=int(obj.get('conversation_message_id') or 0);mid=int(obj.get('id') or 0)
            except (TypeError,ValueError):return None
            if src==peer and (cmid>0 or mid>0):return src,cmid or None,mid or None
        resolved=source(reply)
        if not resolved:
            try:
                if m.get('conversation_message_id'):
                    response=self.vk.messages.getByConversationMessageId(peer_id=peer,conversation_message_ids=[int(m['conversation_message_id'])])
                elif m.get('id'):
                    response=self.vk.messages.getById(message_ids=[int(m['id'])])
                else:response={}
                items=response.get('items') or []
                if items:resolved=source(items[0].get('reply_message'))
            except Exception:LOG.warning('Unable to resolve trade voice reply')
        if not resolved:return self.send(uid,'❌ Перешлите нужное сообщение сюда и ответьте на него командой /голос.',HOME)
        with self.lock:
            self.db.execute('''INSERT INTO guild_trade_voice(guild_id,group_id,source_peer_id,source_cmid,source_mid,saved_by,saved_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(guild_id,group_id) DO UPDATE SET
                source_peer_id=excluded.source_peer_id,source_cmid=excluded.source_cmid,source_mid=excluded.source_mid,
                saved_by=excluded.saved_by,saved_at=excluded.saved_at''',(self.gid,self.group_id,*resolved,uid,int(time.time())))
            self.db.commit()
        return self.send(uid,'✅ Голос сохранён. Кнопка «Голос» пересылает исходное сообщение.',HOME)
    def voice(self,uid):
        with self.lock:
            saved=self.db.execute('SELECT * FROM guild_trade_voice WHERE guild_id=? AND group_id=?',(self.gid,self.group_id)).fetchone()
        if not saved:return self.send(uid,'📦 Голос не настроен. Обратитесь к Кодеру. Для настройки: ответить /голос на исходное сообщение в торговой группе.',HOME)
        forward={'peer_id':int(saved['source_peer_id']),'is_reply':False}
        if saved['source_cmid']:forward['conversation_message_ids']=[int(saved['source_cmid'])]
        else:forward['message_ids']=[int(saved['source_mid'])]
        try:
            return self.vk.messages.send(peer_id=uid,random_id=random.randint(1,2147483647),forward=json.dumps(forward,ensure_ascii=False),keyboard=HOME)
        except Exception:
            LOG.warning('Trade voice forward failed guild=%s group=%s',self.gid,self.group_id)
            return self.send(uid,'❌ Не удалось переслать сохранённое сообщение. Кодеру нужно проверить оригинал или сохранить его снова.',HOME)
    def stock(self,fresh=False):
        if not fresh and self.snapshot is not None and time.monotonic()-self.snapshot_at<15:return self.snapshot
        token=self.token()
        if not token:return None,{}
        try:
            data=warehouse._fetch_verified_warehouse(token,'trade',attempts=5)
            rows,_,_,_=warehouse._listing(data)
            counts={};caps={}
            for iid,num,_,cap in rows:
                counts[iid]=counts.get(iid,0)+num
                if cap is not None and cap>=0:caps[iid]=cap
            self.snapshot=(counts,caps);self.snapshot_at=time.monotonic()
            try:warehouse.store_verified_snapshot(self.gid,data)
            except Exception:LOG.warning('Trade snapshot persistence failed')
            return self.snapshot
        except Exception as exc:
            LOG.warning('Trade stock unavailable: %s',type(exc).__name__);return None,{}
    def refresh_display_stock(self):
        # Single background reader; never wait for retries in a menu handler.
        if not self._stock_refresh_lock.acquire(False):return
        try:self.stock(fresh=True)
        finally:self._stock_refresh_lock.release()
    def display_refresh_loop(self):
        while True:
            try:self.refresh_display_stock()
            except Exception:LOG.exception('Display stock refresh failed')
            time.sleep(15)
    def display_stock(self):
        snap=self.snapshot
        if snap is not None:
            age=max(0,time.monotonic()-self.snapshot_at)
            return (*snap,None if age<30 else int(time.time()-age))
        saved=warehouse.last_verified_snapshot(self.gid)
        if saved:
            data,stamp=saved;counts={};caps={}
            for iid,num,_,cap in warehouse._listing(data)[0]:
                counts[iid]=counts.get(iid,0)+num
                if cap is not None and cap>=0:caps[iid]=cap
            return counts,caps,stamp
        return None,{},None
    def item(self,raw):
        # The market list is not the full LibItems catalog. For orders, also
        # accept uniquely matched, actually priced official items.
        item,error=catalog.quote_order_item(raw.strip().strip('[]'),self.gid)
        return item if q.is_trade_item(item) else None
    def quote(self,cfg,item,qty=1,kind='withdraw'):
        return prices._price_for_deposit(cfg,item,qty,self.gid,kind=kind)
    def cost(self,cfg,slot,amount):return q.fmt(amount)+' '+prices._currency_icon(cfg,slot)
    def label(self,item):return market_items.display_icon(item)+short(item['title'])
    def stock_limits(self,cfg,item,caps):
        cap,configured=pv._limits(cfg,item)
        if not configured:cap=caps.get(int(item['item_id']))
        return cap,configured
    def stock_numbers(self,cfg,item,counts,caps,allowances,legacy_holds):
        iid=int(item['item_id']);physical=int(counts.get(iid,0))
        # GI reservations that are still physically in the warehouse, plus
        # all active shop claims and standalone outstanding withdrawals.
        demand=legacy_holds.get(iid,0)+q.trade_claim(self.db,self.gid,iid)+q.direct_claim(self.db,self.gid,iid)
        free=max(0,physical-demand);waiting=max(0,demand-physical)
        cap,configured=self.stock_limits(cfg,item,caps)
        # An API-only cap is a hard game cap, not a configurable guild cap.
        extra=allowances.get(iid,0) if configured and cap is not None else 0
        deposit_free=max(0,cap+extra-physical) if cap is not None else None
        return free,waiting,deposit_free,configured
    def price_view(self,uid,item):
        cfg=self.cfg();counts,caps,stale=self.display_stock()
        lines=[f'💰 Предмет "{self.label(item)}" оценивается:']
        for title,kind in [('Купить','withdraw'),('Продать','deposit')]:
            slot,amount,err=self.quote(cfg,item,kind=kind)
            if True:
                with self.lock: amount=self.member_price(uid,item,amount,kind=='withdraw');self.db.commit()
            lines.append(title+': '+(q.fmt(amount)+prices._currency_icon(cfg,slot) if amount is not None else 'нет цены'))
        if counts is None:
            lines.extend(('🔎 В наличии: неизвестно','Можно закинуть: остаток неизвестен'))
        else:
            with self.lock:
                allowances=warehouse.preorder_deposit_allowances(self.gid,db=self.db)
                legacy_holds=warehouse.legacy_deposit_allowances(self.gid,db=self.db)
                free,waiting,deposit_free,configured=self.stock_numbers(cfg,item,counts,caps,allowances,legacy_holds)
            lines.append(f'🔎 В наличии {free} шт.')
            if waiting:lines.append(f'Очередь: {waiting} шт.')
            lines.append('Можно закинуть: '+(f'{deposit_free} шт.' if deposit_free is not None else ('без лимита' if configured else 'лимит не установлен')))
        if stale is not None:lines.append('⚠️ Последний подтверждённый остаток; склад временно недоступен. '+time.strftime('%d.%m %H:%M',time.localtime(stale)))
        return self.send(uid,'\n'.join(lines))
    def catalog(self,uid,section,mode):
        cfg=self.cfg();counts,caps,stale=self.display_stock()
        if counts is None:return self.send(uid,'⚠️ Склад временно недоступен. Попробуйте позже.',CAT_BACK)
        items=[x for x in market_items.list_items() if q.in_section(x,SECTIONS[section])]
        _,_,names=catalog._rows(self.gid)
        market_prices=guild_capital.guild_gold_prices(self.gid,[int(x['item_id']) for x in items])
        available=[];waiting=[];no_price=0;no_cap=0
        book_factor=None
        if any(patron.is_book(item) for item in items):
            # Resolve once per menu, outside the long catalog DB lock.
            book=next(item for item in items if patron.is_book(item))
            with self.lock:
                book_factor=self.member_price(uid,book,Decimal('100'),mode=='buy')/Decimal('100')
                self.db.commit()
        with self.lock:
            allowances=warehouse.preorder_deposit_allowances(self.gid,db=self.db)
            legacy_holds=warehouse.legacy_deposit_allowances(self.gid,db=self.db)
            for item in items:
                item=dict(item);iid=int(item['item_id']);item['title']=names.get(iid,item['title'])
                slot,amount,err=prices._price_for_deposit(cfg,item,1,self.gid,kind='withdraw' if mode=='buy' else 'deposit',market_prices=market_prices)
                if amount is None:no_price+=1;continue
                if amount is not None and book_factor is not None and patron.is_book(item):
                    amount=(Decimal(str(amount))*book_factor).quantize(Decimal('.01'),rounding=__import__('decimal').ROUND_HALF_UP)
                base=self.label(item)+': '+self.cost(cfg,slot,amount)
                free,missing,deposit_free,_=self.stock_numbers(cfg,item,counts,caps,allowances,legacy_holds)
                if mode=='buy':
                    (available if free else waiting).append(base+f' [{free if free else missing}]')
                elif deposit_free is None:
                    no_cap+=1;available.append(base)
                elif deposit_free:
                    available.append(base+f' [{deposit_free}]')
        if mode=='buy':
            text='Доступно для покупки цена за 1 шт [количество]:\n'+('\n'.join(available) or 'Нет товаров')
            if waiting:text+='\n\nНету в наличии цена за 1 шт [очередь]:\n'+'\n'.join(waiting)
            text+='\n\nЗаказать Таран - 5 (название и количество)'
        else:
            text='Доступно для продажи цена за 1 шт [лимит]:\n'+('\n'.join(available) or 'Нет товаров с подтверждённым свободным лимитом')

        if stale is not None:text='⚠️ Остатки на '+time.strftime('%d.%m %H:%M',time.localtime(stale))+' (склад временно недоступен).\n\n'+text
        if no_price:text+=f'\nБез актуальной цены: {no_price} поз.'
        self.send(uid,text,CAT_BACK)
    def rows(self,uid=None):
        sql="SELECT * FROM guild_trade_orders WHERE guild_id=? AND status IN ('open','requested','processing','uncertain')";args=[self.gid]
        if uid is not None:sql+=' AND vk_id=?';args.append(uid)
        with self.lock:return self.db.execute(sql+' ORDER BY id',args).fetchall()
    def orders(self,uid,admin=False):
        rows=self.rows(None if admin else uid);counts,_,_=self.display_stock() if rows else (None,{},None)
        ready=[];wait=[];other=[]
        with self.lock:
            for r in rows:
                rem=r['quantity']-r['delivered'];collected,ahead=q.progress(self.db,r,counts)
                line=f'📦 {short(r["title"])} — {r["quantity"]} шт.'
                if r['delivered']:line+=f'\n📤 Получено: {r["delivered"]} шт.'
                if admin:line+=f'\n👤 [id{r["vk_id"]}|Заказчик]'
                head=f'Заказ №{r["id"]}'+(' · 📦 Возврат сверх лимита' if r['limit_return'] else (' · 🎁 Призовой' if r['prize'] else ''))
                if r['status']=='requested':other.append(f'📬 {head} · В очереди выдачи: {r["requested_qty"]} шт.\n{line}\n'+('⏳ Выдача отложена, проверяем доступность.' if r['retry_after']>time.time() else f'⏳ Позиция: №{self.queue_position(r["id"])}'))
                elif r['status'] in ('processing','uncertain'):other.append(f'⚠️ {head} · '+('Выдаётся' if r['status']=='processing' else 'Ожидает подтверждения передачи')+'\n'+line)
                elif collected==rem:ready.append(f'📬 {head} · Готов к выдаче:\n{line}\n📂 К выдаче: {rem} шт.')
                else:wait.append(f'📪 {head} · До сборки '+(f'{ahead} шт. в очереди:' if ahead is not None else 'остатки не подтверждены:')+f'\n{line}\n📂 Собрано: {collected if collected is not None else "?"} из {rem} шт.')
        sections=[('📬 Готовые заказы:',ready),('📪 Заказы в сборке:',wait),('📋 Заказы в обработке:',other)]
        txt=f'{"Все" if admin else "Ваши"} активные заказы ({len(rows)}):'
        for h,items in sections:
            if items:txt+='\n\n'+h+'\n\n'+'\n\n'.join(items)
        if not rows:txt+='\nНет активных заказов.'
        if not admin:
            with self.lock:old=legacy.info_summary(self.db,self.gid,uid)
            if old:txt+='\n\nЗаказы из ГИ-бота:'+old
        return txt
    def profile(self,uid):
        cfg=self.cfg()
        with self.lock:m=self.db.execute('SELECT * FROM members WHERE guild_id=? AND vk_id=?',(self.gid,uid)).fetchone()
        slots=[0] if cfg.get('shards_enabled') or not cfg.get('multi_currency') else sorted({1,*[x[0] for cat in q.PRICING_CATEGORIES if (x:=pv._selected_currency(cfg,cat))]})
        try:
            name=self.vk.users.get(user_ids=uid)[0];name=(name['first_name']+' '+name['last_name']).replace(']','').replace('|','')
        except Exception:name='Игрок'
        bal='\n'.join('Баланс: '+self.cost(cfg,s,m[q.FIELDS[s]]) for s in slots)
        with self.lock:
            status=patron.active(self.db,self.gid,uid,self.coders); total=patron.total(self.db,self.gid,uid);self.db.commit()
        self.send(uid,(patron.TITLE+'\n\n' if status else '')+f'Профиль: [id{uid}|{name}]\n{bal}\nПополненный баланс: {total:.2f}💎\n\n'+self.orders(uid),HOME)
    def create(self,m,raw):
        uid=int(m['from_id']);cfg=self.cfg();name,qty=parse_quantity(raw);item=self.item(name)
        if not item or not 1<=qty<=999:
            _,why=catalog.quote_order_item(name,self.gid)
            if why=='ambiguous':
                choices=catalog.human_price_options(name,self.gid)
                return self.send(uid,'ℹ️ Есть несколько предметов с этим названием. Выбери нужный вариант:\n'+'\n'.join(f'• Заказать {title} - {qty}' for title,_ in choices),HOME)
            if why=='unpriced':
                return self.send(uid,'⚠️ Для этого предмета нет подтверждённой рыночной или установленной цены. Покупка пока недоступна.',HOME)
            return self.send(uid,'❌ Предмет не найден или недоступен для заказа. Пример: Заказать Таран - 5')
        if not cfg.get('access_withdraw',True) or (item['category'] in q.BOOKS and not cfg.get('access_books',True)):return self.send(uid,'⛔ Покупка отключена настройками гильдии.')
        cmid=int(m.get('conversation_message_id') or m.get('id') or 0)
        if not cmid:return self.send(uid,'❌ Не удалось определить ID сообщения.')
        slot,amount,err=self.quote(cfg,item,qty)
        if amount is None:return self.send(uid,'❌ Цена недоступна: '+str(err))
        if not self.token():return self.send(uid,'❌ Склад не подключён. Средства не списаны.')
        counts,_=self.stock()
        if counts is None:return self.send(uid,'⚠️ Нет соединения со складом WellDungeon. Средства не списаны. Повторите заказ позже.')
        with self.lock:
            amount=self.purchase_discount(uid,item,amount);self.db.commit()
            state,data=q.create(self.db,self.lock,self.gid,uid,f'trade-request:{uid}:{cmid}',item,qty,slot,amount,cfg,self.coders,auto_issue=False,notice_counts=counts)
            if state=='duplicate':return self.send(uid,f'ℹ️ Заказ №{data} уже создан.')
            if state=='funds':return self.send(uid,'❌ Недостаточно средств. Нужно '+self.cost(cfg,slot,amount)+', баланс '+self.cost(cfg,slot,data))
            if state!='ok':return self.send(uid,'❌ Счёт не найден.')
            oid,paid=data
            r=self.db.execute('SELECT * FROM guild_trade_orders WHERE id=?',(oid,)).fetchone();collected,_=q.progress(self.db,r,counts)
            balance=self.db.execute(f'SELECT {q.FIELDS[slot]} FROM members WHERE guild_id=? AND vk_id=?',(self.gid,uid)).fetchone()[0]
        if collected==qty:
            self.send(uid,f'✅ Заказ №{oid} создан, готов к выдаче. Потрачено {self.cost(cfg,slot,paid)}\n(баланс {self.cost(cfg,slot,balance)})\n{self.label(item)} — {qty} шт.',claim_keyboard(oid))
            self.mark_ready_notified(oid)
        else:
            self.send(uid,f'Заказ №{oid} создан, в сборке. Потрачено {self.cost(cfg,slot,paid)}\n(баланс {self.cost(cfg,slot,balance)})\n{self.label(item)} — {qty} шт.\n📂 Собрано: {collected}/{qty} шт.',HOME)
            self.flush_order_notices()
    def prize(self,m,recipient,raw):
        actor=int(m['from_id'])
        if actor not in self.coders:return self.send(actor,'⛔ Только Кодер.')
        name,qty=parse_quantity(raw);item=self.item(name);cfg=self.cfg()
        if not item or not 1<=qty<=999:return self.send(actor,'❌ Формат: Призовой заказ VK_ID Таран - 5')
        slot=0 if cfg.get('shards_enabled') or not cfg.get('multi_currency') else (pv._selected_currency(cfg,item['category']) or (1,))[0]
        cmid=int(m.get('conversation_message_id') or m.get('id') or 0)
        if not cmid:return self.send(actor,'❌ Нет ID сообщения.')
        state,data=q.create(self.db,self.lock,self.gid,recipient,f'trade-prize:{actor}:{cmid}',item,qty,slot,0,cfg,self.coders,prize=True,actor=actor)
        if state=='duplicate':return self.send(actor,f'ℹ️ Призовой заказ №{data} уже создан.')
        if state!='ok':return self.send(actor,'❌ У получателя нет счёта в ГИ-боте.')
        oid,_=data
        self.send(actor,f'🎁 Призовой заказ №{oid}: {self.label(item)} — {qty} шт. Без списания.')
        self.notify(f'🎁 Вам создан призовой заказ №{oid}: {self.label(item)} — {qty} шт. Проверьте «Мои заказы».',recipient)
    def request(self,uid,raw):
        name,qty=parse_quantity(raw);item=self.item(name)
        if not item or not 1<=qty<=999:
            _,why=catalog.quote_order_item(name,self.gid)
            if why=='ambiguous':
                choices=catalog.human_price_options(name,self.gid)
                return self.send(uid,'ℹ️ Выбери нужный вариант:\n'+'\n'.join(f'• Получить {title} - {qty}' for title,_ in choices),HOME)
            return self.send(uid,'❌ Предмет не найден или недоступен. Пример: Получить Таран - 5')
        return self.queue_claim(uid,item_id=int(item['item_id']),qty=qty)
    def queue_claim(self,uid,oid=None,item_id=None,qty=None):
        counts,_=self.stock(fresh=True)
        if counts is None:return self.send(uid,'⚠️ Не удалось проверить склад.')
        with self.lock:
            try:
                self.db.execute('BEGIN IMMEDIATE')
                sql="SELECT * FROM guild_trade_orders WHERE guild_id=? AND vk_id=?";args=[self.gid,uid]
                if oid is not None:sql+=' AND id=?';args.append(oid)
                if item_id is not None:sql+=' AND item_id=?';args.append(item_id)
                rows=self.db.execute(sql+' ORDER BY limit_return DESC,id',args).fetchall()
                if oid is not None and rows and rows[0]['status'] in ('requested','processing','uncertain','completed','cancelled'):
                    status=rows[0]['status'];self.db.rollback()
                    return self.send(uid,{'requested':'Ваш заказ уже в очереди выдачи, ожидайте.','processing':'Ваш заказ уже выдаётся.','uncertain':'Заказ ожидает подтверждения передачи. Повторно оплачивать не нужно.','completed':'Этот заказ уже получен.','cancelled':'Этот заказ отменён.'}[status])
                ready=[r for r in rows if r['status']=='open' and (qty is None or r['quantity']-r['delivered']>=qty) and q.progress(self.db,r,counts)[0]==r['quantity']-r['delivered']]
                if not ready:
                    queued=[r for r in rows if r['status'] in ('requested','processing')]
                    self.db.rollback()
                    if queued:return self.send(uid,'ℹ️ Ваш заказ уже в очереди или выдаётся. Повторять команду не нужно.')
                    return self.send(uid,'❌ Нет готового заказа с таким количеством. Проверьте «Мои заказы».')
                if oid is None and item_id is None and len(ready)>1:
                    self.db.rollback()
                    return self.send(uid,'Выберите заказ: Забрать [номер заказа]\n'+'\n'.join(f'№{r["id"]} — {short(r["title"])} × {r["quantity"]-r["delivered"]}' for r in ready))
                r=ready[0];qty=qty if qty is not None else r['quantity']-r['delivered']
                self.db.execute("UPDATE guild_trade_orders SET status='requested',auto_issue=0,requested_qty=?,retry_after=0,updated_unix=? WHERE id=? AND status='open'",(qty,int(time.time()),r['id']))
                q.audit(self.db,self.gid,uid,'claim_requested',order_id=r['id'],qty=qty)
                self.db.commit()
            except Exception:self.db.rollback();raise
        with self.lock:position=self.queue_position(r['id'])
        self.send(uid,f'Ваш заказ отправился в очередь выдачи, ожидайте.\n📬 Позиция: №{position}\n⏳ Примерно {position*ISSUE_INTERVAL} сек.')
    def resume_legacy(self,iid):
        if self.guild_vk is None:return
        with self.lock:
            pending=self.db.execute("SELECT 1 FROM guild_book_preorders WHERE guild_id=? AND item_id=? AND status='pending' LIMIT 1",(self.gid,iid)).fetchone()
        if pending:
            def resume():
                try:legacy._allocate_fifo(self.guild_vk,self.db,self.lock,self.gid,iid,self.coders)
                except Exception as exc:LOG.warning('Legacy FIFO resume failed: %s',type(exc).__name__)
            threading.Thread(target=resume,daemon=True,name='TradeLegacyResume').start()
    def cancel(self,uid,oid):
        counts,_=self.stock();state,data=q.cancel(self.db,self.lock,self.gid,uid,oid,counts,self.coders)
        if state=='ok':
            with self.lock:r=self.db.execute('SELECT item_id FROM guild_trade_orders WHERE id=? AND guild_id=?',(oid,self.gid)).fetchone()
            self.resume_legacy(int(r[0]))
            return self.send(uid,f'✅ Заказ №{oid} отменён. Возвращено {self.cost(self.cfg(),data[1],data[0])}.')
        self.send(uid,{'not_found':'❌ Заказ не найден.','blocked':'⛔ Заказ выдан, отменён или требует сверки.','expired':'⌛ Срок обычной отмены истёк. Для не книжного заказа в сборке повторная отмена доступна после 30 суток.'}[state])
    def queue_position(self,oid):
        # Called under the shared DB lock; include the currently processing job.
        return 1+int(self.db.execute("SELECT COUNT(*) FROM guild_trade_orders WHERE guild_id=? AND (status='processing' OR (status='requested' AND id<?))",(self.gid,oid)).fetchone()[0])
    def mark_ready_notified(self,oid):
        with self.lock:
            self.db.execute("UPDATE guild_trade_orders SET ready_notified=1 WHERE guild_id=? AND id=? AND status='open'",(self.gid,oid));self.db.commit()
    def promote_waiting(self):
        # Stock readiness is a notification, never an authorization to transfer.
        with self.lock:
            waiting=self.db.execute("SELECT * FROM guild_trade_orders WHERE guild_id=? AND status='open' ORDER BY id",(self.gid,)).fetchall()
        if not waiting:return
        counts,_=self.stock(fresh=True)
        if counts is None:return
        notices=[]
        with self.lock:
            for old in waiting:
                r=self.db.execute("SELECT * FROM guild_trade_orders WHERE guild_id=? AND id=? AND status='open'",(self.gid,old['id'])).fetchone()
                if not r:continue
                rem=r['quantity']-r['delivered']
                if q.progress(self.db,r,counts)[0]!=rem:
                    if r['ready_notified']:self.db.execute('UPDATE guild_trade_orders SET ready_notified=0 WHERE id=?',(r['id'],))
                    continue
                if not r['ready_notified']:notices.append((r['vk_id'],r['id'],short(r['title']),rem))
            self.db.commit()
        for uid,oid,title,rem in notices:
            try:
                self.send(uid,f'✅ Заказ №{oid} собран и готов к выдаче.\n{title} — {rem} шт.',claim_keyboard(oid))
                self.mark_ready_notified(oid)
            except Exception:LOG.warning('Ready notification failed order=%s',oid)
    def issue_tick(self):
        self.flush_order_notices()
        if not self.vk:return
        admin.flush(self)
        self.recover_confirmed()
        if time.monotonic()<self.next_issue:return
        if time.monotonic()>=self.next_stock_check:
            self.next_stock_check=time.monotonic()+WAITING_STOCK_INTERVAL
            self.promote_waiting()
        with self.lock:
            r=self.db.execute("SELECT id,vk_id FROM guild_trade_orders WHERE guild_id=? AND status='requested' AND retry_after<=? ORDER BY id LIMIT 1",(self.gid,int(time.time()))).fetchone()
        if not r:return
        if not self.worker_lock.acquire(blocking=False):return
        started=time.monotonic()
        try:
            with delivery._EXTERNAL_DELIVERY_LOCK:self._approve(r['vk_id'],r['id'])
        finally:
            # Even a fast rejection/operation cannot immediately trigger the next job.
            self.next_issue=max(started+ISSUE_INTERVAL,time.monotonic()+10)
            self.worker_lock.release()
            self.flush_order_notices()
            with self.lock:
                # Preflight failures leave the order paid, but do not starve other jobs.
                self.db.execute("UPDATE guild_trade_orders SET retry_after=? WHERE id=? AND status='requested'",(int(time.time())+60,r['id']));self.db.commit()
    def issue_loop(self):
        while True:
            try:self.issue_tick()
            except Exception as exc:LOG.warning('Trade queue tick failed: %s',type(exc).__name__)
            time.sleep(2)
    def recover_confirmed(self):
        notices=[]
        with self.lock:
            rows=self.db.execute("SELECT * FROM guild_trade_orders WHERE guild_id=? AND status='uncertain'",(self.gid,)).fetchall()
            for r in rows:
                src=f"trade:{r['id']}:{r['attempt']}";qty=int(r['requested_qty'])
                if qty<=0 or qty>r['quantity']-r['delivered']:continue
                wh=self.db.execute('SELECT status FROM guild_warehouse_orders WHERE guild_id=? AND source_key=?',(self.gid,src)).fetchone()
                if not wh:continue
                stages={x['stage']:x for x in self.db.execute('SELECT * FROM guild_trade_expected_logs WHERE guild_id=? AND attempt_key=?',(self.gid,src))}
                def ok(name):
                    x=stages.get(name);return bool(x and (x['state']=='ok' or (x['state'] in ('pending','uncertain') and x['log_source'] and x['log_date'])))
                w=stages.get('withdraw');t=stages.get('transfer');ret=stages.get('return')
                completed=(wh['status']=='completed' or ok('transfer') or (ok('withdraw') and w['actor']==r['vk_id'] and not t and not ret))
                returned=ok('return') or (w and w['state']=='rejected' and not w['log_source'] and not t and not ret) or (wh['status']=='rejected' and not ok('transfer'))
                if completed and returned:continue
                if not completed and not returned:continue
                total=r['delivered']+(qty if completed else 0)
                status='completed' if total==r['quantity'] else 'open'
                self.db.execute("UPDATE guild_trade_orders SET delivered=?,status=?,requested_qty=0,ready_notified=0,auto_issue=0,detail=?,updated_unix=? WHERE guild_id=? AND id=? AND status='uncertain'",(total,status,'Автосверка по подтверждённому результату',int(time.time()),self.gid,r['id']))
                self.db.execute('UPDATE guild_warehouse_orders SET status=?,api_details=? WHERE guild_id=? AND source_key=?',('completed' if completed else 'rejected','Автосверка по подтверждённому результату',self.gid,src))
                q.audit(self.db,self.gid,r['vk_id'],'auto_reconciled',order_id=r['id'],delivered=qty if completed else 0)
                notices.append((r,completed,qty))
            self.db.commit()
        for r,completed,qty in notices:
            if completed:self.notify(f"В рамках заказа №{r['id']} вам выдано {qty}*{short(r['title'])}",r['vk_id'])
            else:self.send(r['vk_id'],f"Заказ №{r['id']}: выдача не состоялась, оплата сохранена. Можно забрать повторно или отменить по правилам.",claim_keyboard(r['id']))
        if notices:self.snapshot=None
    def approve(self,uid,oid):
        if uid not in self.coders:return self.send(uid,'⛔ Только Кодер.')
        with self.lock:
            r=self.db.execute("SELECT vk_id,status FROM guild_trade_orders WHERE guild_id=? AND id=?",(self.gid,oid)).fetchone()
        if not r:return self.send(uid,'❌ Заказ не найден.')
        if r['status']=='requested':return self.send(uid,'ℹ️ Заказ уже в автоматической очереди.')
        if r['status']!='open':return self.send(uid,'⛔ Заказ нельзя повторно выдать.')
        return self.queue_claim(r['vk_id'],oid=oid)
    def _approve(self,uid,oid):
        cfg=self.cfg();counts,_=self.stock(fresh=True);token=self.token()
        if counts is None or not token:return self.send(uid,'⚠️ Склад недоступен.')
        with self.lock:
            r=self.db.execute("SELECT * FROM guild_trade_orders WHERE guild_id=? AND id=? AND status='requested'",(self.gid,oid)).fetchone()
        if not r:return self.send(uid,'❌ Нет активного запроса выдачи с этим номером.')
        qty=int(r['requested_qty']);recipient=int(r['vk_id']);iid=int(r['item_id'])
        if not cfg.get('access_withdraw',True) or (r['category'] in q.BOOKS and not cfg.get('access_books',True)):return self.send(uid,'⛔ Выдача отключена.')
        try:
            info=requests.post('https://welldungeon.online/api/v1/TokenInfo',data={'token':token},timeout=(5,12)).json()
            owner=int(info.get('user_vk_id') or 0);rights=set(info.get('rights') or [])
            if info.get('result') not in (1,True,'1') or owner not in self.coders or not {'guild_warehouse_withdraw','transfer_player_to_player','guild_warehouse_deposit'}.issubset(rights):raise ValueError('scope')
        except Exception:
            if not r['retry_after']:
                self.notify(f'⚠️ Заказ №{oid}: не подтверждены права WD-токена. Заказ оплачен, выдача отложена.',uid)
                self.notify(f'⚠️ Заказ №{oid}: проверьте владельца и права WD-токена.')
            return
        with self.lock:
            try:
                self.db.execute('BEGIN IMMEDIATE')
                r=self.db.execute("SELECT * FROM guild_trade_orders WHERE guild_id=? AND id=? AND status='requested'",(self.gid,oid)).fetchone()
                if not r or qty!=r['requested_qty']:
                    self.db.rollback();return self.send(uid,'⚠️ Заказ уже изменился.')
                collected,_=q.progress(self.db,r,counts)
                if collected!=r['quantity']-r['delivered']:
                    self.db.execute("UPDATE guild_trade_orders SET status='open',ready_notified=0,auto_issue=0,requested_qty=0,updated_unix=? WHERE id=?",(int(time.time()),oid))
                    q.enqueue_shortage(self.db,r,counts,self.coders)
                    self.db.commit()
                    # Network calls must not hold the database lock. The worker
                    # sends the durable notice on its next tick.
                    self.notify(f'⚠️ Заказ №{oid}: остаток изменился, снова в сборке.'+' После сборки появится кнопка «Забрать».',recipient)
                    return
                attempt=int(r['attempt'])+1;src=f'trade:{oid}:{attempt}'
                self.db.execute("UPDATE guild_trade_orders SET status='processing',attempt=?,updated_unix=? WHERE id=?",(attempt,int(time.time()),oid))
                # Zero charge: the entire order is prepaid. The normal WD ledger uses this row to suppress a second charge.
                self.db.execute('''INSERT INTO guild_warehouse_orders(guild_id,source_key,vk_id,item_id,item_name,quantity,currency_slot,amount,status)
                    VALUES(?,?,?,?,?,?,?,0,'reserved')''',(self.gid,src,recipient,iid,r['title'],qty,r['slot']))
                q.audit(self.db,self.gid,uid,'issue_started',order_id=oid,source=src,qty=qty)
                self.db.commit()
            except Exception:self.db.rollback();raise
        try:
            def stage(name,actor,target,method):
                guard.expect(self.db,self.lock,self.gid,src,name,actor,target,iid,qty)
                state,detail=delivery._external_api(token,method,iid,qty,player_id=target if name=='transfer' else None)
                guard.result(self.db,self.lock,self.gid,src,name,'rejected' if state in ('rejected','cooldown_exhausted') else state)
                LOG.info('Trade order=%s stage=%s result=%s detail=%s',oid,name,state,str(detail).replace(token,'[hidden]')[:160])
                return state,detail
            state,detail=stage('withdraw',owner,0,'GuildWarehouseWithdraw')
            if state in ('rejected','cooldown_exhausted'):
                final=delivery._finish(self.db,self.lock,self.gid,src,False,True,detail)
            elif state!='ok':
                final='uncertain';delivery._external_stage(self.db,self.lock,self.gid,src,'uncertain',detail)
            else:
                delivery._external_stage(self.db,self.lock,self.gid,src,'external_withdrawn',detail,'external_withdraw_source')
                if owner==recipient:
                    final='completed';delivery._external_stage(self.db,self.lock,self.gid,src,'completed','Предмет получен владельцем WD-токена при заборе со склада')
                else:
                    time.sleep(delivery._EXTERNAL_COOLDOWN_SECONDS)
                    state,detail=stage('transfer',owner,recipient,'TransferItemToPlayer')
                    if state=='ok':
                        final='completed';delivery._external_stage(self.db,self.lock,self.gid,src,'completed',detail,'external_transfer_source')
                    elif state=='uncertain':
                        final='uncertain';delivery._external_stage(self.db,self.lock,self.gid,src,'external_transfer_uncertain',detail)
                    else:
                        # Explicit rejection: return physical stock before permitting another attempt.
                        time.sleep(delivery._EXTERNAL_COOLDOWN_SECONDS)
                        returned,return_detail=stage('return',owner,0,'GuildWarehouseDeposit')
                        if returned=='ok':
                            delivery._external_stage(self.db,self.lock,self.gid,src,'reserved',return_detail,'external_return_source')
                            final=delivery._finish(self.db,self.lock,self.gid,src,False,True,'Возвращено на склад')
                        else:
                            final='uncertain';delivery._external_stage(self.db,self.lock,self.gid,src,'external_return_uncertain',return_detail)
            with self.lock:
                self.db.execute('BEGIN IMMEDIATE')
                if final=='completed':
                    total=r['delivered']+qty;status='completed' if total==r['quantity'] else 'open'
                    self.db.execute("UPDATE guild_trade_orders SET status=?,delivered=?,requested_qty=0,ready_notified=0,detail=?,updated_unix=? WHERE id=? AND status='processing'",(status,total,'API подтвердил выдачу',int(time.time()),oid))
                elif final=='rejected':
                    self.db.execute("UPDATE guild_trade_orders SET status='open',auto_issue=0,ready_notified=0,requested_qty=0,detail=?,updated_unix=? WHERE id=? AND status='processing'",('API отклонил выдачу',int(time.time()),oid))
                else:self.db.execute("UPDATE guild_trade_orders SET status='uncertain',detail=?,updated_unix=? WHERE id=? AND status='processing'",('Нужна сверка API',int(time.time()),oid))
                q.audit(self.db,self.gid,uid,'issue_result',order_id=oid,result=final)
                self.db.commit()
        except Exception as exc:
            with self.lock:
                self.db.rollback();self.db.execute("UPDATE guild_trade_orders SET status='uncertain',detail='Нужна сверка',updated_unix=? WHERE id=? AND status='processing'",(int(time.time()),oid));self.db.commit()
            LOG.warning('Trade issue failed order=%s type=%s',oid,type(exc).__name__);final='uncertain'
        self.snapshot=None
        msg=((f'В рамках заказа №{oid} вам выдано {qty}*{short(r["title"])}'+(f'\nОсталось: {r["quantity"]-r["delivered"]-qty} шт.' if r['quantity']-r['delivered']-qty else '')) if final=='completed' else f'⚠️ Заказ №{oid}: '+('API отклонил выдачу; предмет не передан. Оплата сохранена. Можно повторить командой Забрать или отменить заказ по правилам.' if final=='rejected' else 'ожидаем подтверждение передачи. Бот проверит игровой лог автоматически; повторной оплаты не будет.'))
        if recipient!=uid:
            self.notify(f'✅ Заказ №{oid}: выдано {qty} шт.' if final=='completed' else msg,uid)
        self.notify(msg,recipient)
        if final=='completed':self.resume_legacy(iid)
    def reconcile(self,uid,oid,decision):
        if uid not in self.coders:return self.send(uid,'⛔ Только Кодер.')
        with self.lock:
            try:
                self.db.execute('BEGIN IMMEDIATE')
                r=self.db.execute("SELECT * FROM guild_trade_orders WHERE guild_id=? AND id=? AND status='uncertain'",(self.gid,oid)).fetchone()
                if not r:self.db.rollback();return self.send(uid,'❌ Нет заказа на сверке.')
                src=f'trade:{oid}:{r["attempt"]}';qty=int(r['requested_qty'])
                if decision=='выдано':
                    total=r['delivered']+qty;status='completed' if total==r['quantity'] else 'open';req=0;ws='completed'
                else:
                    total=r['delivered'];status='requested';req=qty;ws='rejected'
                self.db.execute('UPDATE guild_trade_orders SET delivered=?,status=?,requested_qty=?,ready_notified=0,detail=?,updated_unix=? WHERE id=?',(total,status,req,'Ручная сверка Кодера: '+decision,int(time.time()),oid))
                self.db.execute('UPDATE guild_warehouse_orders SET status=?,api_details=? WHERE guild_id=? AND source_key=?',(ws,'Ручная сверка Кодера',self.gid,src))
                q.audit(self.db,self.gid,uid,'reconciled',order_id=oid,decision=decision,qty=qty)
                self.db.commit()
            except Exception:self.db.rollback();raise
        self.snapshot=None
        self.notify(f'✅ Сверка заказа №{oid}: {decision}.',uid)
        if r['vk_id']!=uid:self.notify(f'ℹ️ Кодер сверил заказ №{oid}: {decision}.',r['vk_id'])
        if decision=='выдано':self.resume_legacy(int(r['item_id']))
    def approve_worker(self,uid,oid):
        try:self.approve(uid,oid)
        except Exception as exc:
            LOG.warning('Trade approval failed order=%s type=%s',oid,type(exc).__name__)
            self.notify(f'⚠️ Ошибка выдачи №{oid}. Проверьте состояние заказа, не повторяйте без сверки.',uid)
    def handle(self,m,*,trusted_event=False):
        uid=int(m.get('from_id') or 0);peer=int(m.get('peer_id') or 0)
        if uid<=0 or uid!=peer or m.get('out'):return
        text=str(m.get('text') or '').strip();low=text.casefold().lstrip('/').strip()
        with self.lock:
            member=self.db.execute('SELECT role FROM members WHERE guild_id=? AND vk_id=?',(self.gid,uid)).fetchone()
            if not member:
                if uid not in self.coders and not self.cfg().get('access_other_guilds',True):
                    return self.send(uid,'⛔ Торговля для других гильдий отключена.',HOME)
                self.db.execute('INSERT OR IGNORE INTO members(guild_id,vk_id,role) VALUES(?,?,?)',(self.gid,uid,'Кодер' if uid in self.coders else 'Гость'));self.db.commit()
            elif member['role']=='Гость' and not self.cfg().get('access_other_guilds',True) and uid not in self.coders:
                if low not in ('профиль','мои заказы','мои логи') and not re.fullmatch(r'(?:забрать(?:\s+[#№]?\d+)?|получить\s+.+|отменить\s+[#№]?\d+)',low):
                    return self.send(uid,'⛔ Новая торговля для других гильдий отключена. Профиль и старые заказы доступны.',HOME)
        cmid=int(m.get('conversation_message_id') or m.get('id') or 0)
        if cmid:
            with self.lock:
                changed=self.db.execute('INSERT OR IGNORE INTO guild_trade_incoming VALUES(?,?,?)',(self.gid,uid,cmid)).rowcount;self.db.commit()
            if not changed:return
        if text.casefold() in ('/голос','/призыв'):return self.save_voice(m)
        if m.get('fwd_messages'):return deposits.submit(self,m,trusted_event=trusted_event)
        if low in ('пополнить','пополнение'):
            self.send(uid,'💳 Пополнение баланса\nЗолото или осколки: передайте валюту получателю и перешлите оригинальный игровой лог.\nКниги и товары: передайте получателю и перешлите лог. Лог действует 1 час с передачи. Курс и начисления — как в ГИ-боте.',HOME)
            return self.voice(uid)
        if low in ('голос','получатель','призыв','📦призыв'):return self.voice(uid)
        if low=='мои логи':return self.send(uid,deposits.summary(self,uid),HOME)
        if low=='логи на проверке':return self.send(uid,deposits.summary(self,uid,admin=True) if uid in self.coders else '⛔ Только Кодер.',HOME)
        manual_log=re.fullmatch(r'лог\s+(учт[её]н|отдельно)\s+[#№]?(\d{1,12})',low)
        if manual_log:return deposits.resolve_manual(self,uid,int(manual_log[2]),manual_log[1]!='отдельно')
        approve_log=re.fullmatch(r'подтвердить лог\s+[#№]?(\d{1,12})',low)
        if approve_log:return deposits.approve_identity(self,uid,int(approve_log[1]))
        if low=='назад':
            current=self._nav.get(uid)
            if current==HELP_BACK:return self.send(uid,HELP,HELP_MENU)
            if current==CAT_BACK:return self.send(uid,'Выберите категорию',CATS)
        if low in ('начать','старт','start','меню','главное меню','назад','торговля',''):
            with self.lock:
                self.db.execute('DELETE FROM guild_trade_prefs WHERE guild_id=? AND vk_id=?',(self.gid,uid));self.db.commit()
            return self.send(uid,'Выберите раздел',HOME)
        if low in ('купить','продать'):
            with self.lock:
                self.db.execute('INSERT INTO guild_trade_prefs VALUES(?,?,?) ON CONFLICT(guild_id,vk_id) DO UPDATE SET mode=excluded.mode',(self.gid,uid,'buy' if low=='купить' else 'sell'));self.db.commit()
            return self.send(uid,'Выберите что хотите '+low+'!',CATS)
        if low=='ингредиенты':low='ингры'
        if low=='карты':low='прочее'  # Old keyboards remain usable.
        if low in SECTIONS:
            with self.lock:r=self.db.execute('SELECT mode FROM guild_trade_prefs WHERE guild_id=? AND vk_id=?',(self.gid,uid)).fetchone()
            return self.catalog(uid,low,r[0] if r else 'buy')
        if low=='забрать':
            payload=m.get('payload')
            if payload:
                try:
                    data=json.loads(payload) if isinstance(payload,str) else payload
                    oid=data.get('trade_claim')
                    if type(oid) is not int or oid<=0:raise ValueError('invalid order id')
                except (ValueError,TypeError,AttributeError):return self.send(uid,'❌ Некорректная кнопка заказа.')
                return self.queue_claim(uid,oid=oid)
            return self.queue_claim(uid)
        match=re.fullmatch(r'забрать\s+[#№]?(\d{1,12})',low)
        if match:return self.queue_claim(uid,oid=int(match[1]))
        match=re.fullmatch(r'забрать\s+(.+?)\s*(?:[-–—]\s*|\s+)(\d{1,3})(?:\s*шт\.?)?',text.lstrip('/').strip(),re.I)
        if match:
            name=match[1].strip();qty=int(match[2])
            if not 1<=qty<=999:return self.send(uid,'❌ Неверное количество.')
            # Excess-cap returns can contain items outside ordinary shop categories.
            # Resolve only the recipient's own unclaimed return rows, by exact title.
            with self.lock:
                rows=self.db.execute('''SELECT id,title,quantity,delivered FROM guild_trade_orders
                    WHERE guild_id=? AND vk_id=? AND limit_return=1 AND status='open'
                    ORDER BY id''',(self.gid,uid)).fetchall()
            normal=lambda v:' '.join(str(v).casefold().replace('ё','е').split())
            for r in rows:
                if normal(r['title'])==normal(name) and r['quantity']-r['delivered']>=qty:
                    return self.queue_claim(uid,oid=int(r['id']),qty=qty)
            item=self.item(name)
            if not item:return self.send(uid,'❌ Предмет не найден или количество неверное.')
            return self.queue_claim(uid,item_id=int(item['item_id']),qty=qty)
        if low=='курс':return self.send(uid,self.rate_text(),HOME)
        if low=='профиль':return self.profile(uid)
        if low=='мои заказы':return self.send(uid,self.orders(uid),HOME)
        if low in ('помощь','команды'):return self.send(uid,HELP,HELP_MENU)
        if low in HELP_TOPICS:return self.send(uid,HELP_TOPICS[low],HELP_BACK)
        if low=='заказы':return self.send(uid,self.orders(uid,admin=True) if uid in self.coders else '⛔ Только Кодер.')
        if low in ('цена','💰 цена'):
            return self.send(uid,'💰 Напиши: Цена название предмета\nНапример: Цена Эссенция Адмов\nЕсли у предметов одинаковые названия, укажи ID из LibItems.',HOME)
        if low.startswith(('цена ','💰 цена ')):
            name=re.sub(r'^💰\s*цена\s+|^цена\s+','',text.lstrip('/').strip(),count=1,flags=re.I)
            item,error=catalog.quote_any_item(name,self.gid)
            if item is None:
                if error=='ambiguous':
                    choices=catalog.human_price_options(name,self.gid)
                    cfg=self.cfg()
                    parts=[]
                    for title,_ in choices:
                        variant,_=catalog.quote_any_item(title,self.gid)
                        if variant is None:continue
                        summary=[]
                        for label,kind in [('Покупка','withdraw'),('Продажа','deposit')]:
                            slot,amount,err=self.quote(cfg,variant,kind=kind)
                            summary.append(label+': '+(q.fmt(amount)+prices._currency_icon(cfg,slot) if amount is not None else 'цена не установлена'))
                        parts.append('🔹 '+title+'\n'+'\n'.join(summary))
                    message='\n\n'.join(parts) or '❌ Цена не установлена.'
                else:message='❌ Предмет не найден в каталоге WellDungeon.'
                return self.send(uid,message,HOME)
            return self.price_view(uid,item)
        command=text.lstrip('/').strip()
        prize=re.fullmatch(r'призовой\s+заказ\s+(?:id)?(\d{1,15})\s+(.+)',command,re.I)
        if prize:return self.prize(m,int(prize[1]),prize[2])
        for prefix,handler in [('заказать',lambda raw:self.create(m,raw)),('получить',lambda raw:self.request(uid,raw))]:
            found=re.fullmatch(prefix+r'\s+(.+)',command,re.I)
            if found:return handler(found[1])
        found=re.fullmatch(r'(отменить|выдать)\s+[#№]?(\d{1,12})',command,re.I)
        if found:
            oid=int(found[2])
            if found[1].casefold()=='отменить':return self.cancel(uid,oid)
            if uid not in self.coders:return self.send(uid,'⛔ Только Кодер.')
            threading.Thread(target=self.approve_worker,args=(uid,oid),daemon=True,name='TradeIssue').start();return
        found=re.fullmatch(r'сверка\s+[#№]?(\d{1,12})\s+(выдано|возвращено)',command,re.I)
        if found:return self.reconcile(uid,int(found[1]),found[2].casefold())
        self.send(uid,'Команда не найдена. Выберите раздел или «Помощь».',HOME)

def run(db,lock,coders,settings_for,guild_vk):
    from dotenv import dotenv_values
    env=dotenv_values(ROOT/'.trade.env');token=str(os.getenv('TRADE_VK_TOKEN') or env.get('TRADE_VK_TOKEN') or '').strip()
    if not token or token.startswith('PUT_'):LOG.info('Trade disabled: configure .trade.env');return
    import vk_api
    from vk_api.bot_longpoll import VkBotLongPoll,VkBotEventType
    try:gid=int(os.getenv('TRADE_GUILD_ID') or env.get('TRADE_GUILD_ID') or 1)
    except ValueError:LOG.error('Invalid TRADE_GUILD_ID');return
    shop=Shop(db,lock,gid,coders,settings_for,guild_vk)
    if not shop.guild():LOG.error('Trade guild not found');return
    with lock:
        q.schema(db);q.migrate_manual_claim(db,gid);guard.schema(db);deposits.schema(db);courier.ensure_schema(db)
        # A crash while mutating WD cannot be retried automatically.
        db.execute("UPDATE guild_trade_orders SET status='uncertain',detail='Перезапуск во время выдачи' WHERE guild_id=? AND status='processing'",(gid,));db.commit()
    deposits.register_shop(shop)
    threading.Thread(target=shop.display_refresh_loop,daemon=True,name="TradeDisplayStock").start()
    threading.Thread(target=deposits.loop,args=(shop,),daemon=True,name="TradeDepositReceipts").start()
    threading.Thread(target=shop.issue_loop,daemon=True,name='TradeAutoIssue').start()
    while True:
        try:
            session=vk_api.VkApi(token=token);api=session.get_api()
            group_id=int(os.getenv('TRADE_VK_GROUP_ID') or env.get('TRADE_VK_GROUP_ID') or 0)
            if not group_id:
                info=api.groups.getById();info=info.get('groups',[info] if 'id' in info else []) if isinstance(info,dict) else info;group_id=int(info[0]['id'])
            if group_id==int(os.getenv('VK_GROUP_ID') or dotenv_values(ROOT/'.env').get('VK_GROUP_ID') or 232814401):LOG.error('Trade group must differ from guild group');return
            shop.group_id=group_id
            lp=VkBotLongPoll(session,group_id,wait=25);shop.vk=api;LOG.info('Trade VK connected group=%s guild=%s; manual claim enabled, interval=%ss',group_id,gid,ISSUE_INTERVAL)
            for ev in lp.listen():
                if ev.type!=VkBotEventType.MESSAGE_NEW:continue
                m=ev.object.message
                if str(m.get('text') or '').strip().casefold().lstrip('/').startswith('заказать '):
                    LOG.info('Trade order command received group=%s uid=%s peer=%s cmid=%s',group_id,m.get('from_id'),m.get('peer_id'),m.get('conversation_message_id'))
                try:shop.handle(m,trusted_event=True)
                except Exception as exc:
                    LOG.error('Shop message handler failed type=%s uid=%s cmid=%s; stack=%s',type(exc).__name__,m.get('from_id'),m.get('conversation_message_id'),[(f.name,f.lineno) for f in __import__('traceback').extract_tb(exc.__traceback__)])
                    try:shop.send(int(m['from_id']),'⚠️ Ошибка обработки. Проверьте статус заказа перед повтором.')
                    except Exception:pass
        except Exception as exc:
            shop.vk=None;LOG.warning('Trade VK reconnect: %s',type(exc).__name__);time.sleep(10)

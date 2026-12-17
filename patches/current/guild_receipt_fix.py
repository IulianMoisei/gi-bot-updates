# -*- coding: utf-8 -*-
"""WellDungeon receipt compatibility: duplicate catalog titles and unique player names.

Called once at guild bot startup. This only changes resolution; the existing
authenticated WD receipt checks, journal and balance transactions remain intact.
"""
from __future__ import annotations

import logging
from contextlib import closing

LOG = logging.getLogger("guild.receipt.compat")


def install():
    import guild_market_controls as catalog
    import guild_courier_transfers as courier
    import guild_wd_warehouse_ledger as ledger
    import market_items

    if getattr(catalog, "_WD_RECEIPT_COMPAT_V1", False):
        return

    original_quote = catalog.quote
    original_resolve = courier._resolve

    def quote_for_verified_receipts(query, guild_id):
        """Use the same unique fresh-trade item as price/order screens.

        If several official IDs have the same title, return an item ONLY when
        exactly one has a qualifying current market history. Never guess.
        """
        found = original_quote(query, guild_id)
        if found is not None:
            return found
        q = catalog.norm(query)
        if not q or not market_items.DB_PATH.is_file():
            return None
        try:
            with market_items.LOCK, closing(market_items.connect()) as db:
                rows = db.execute(
                    "SELECT item_id,title FROM libitems WHERE lower(trim(title))=lower(trim(?))",
                    (str(query or "").strip(),),
                ).fetchall()
            if len(rows) < 2:
                return None
            eligible = [market_items.quote(str(r["item_id"])) for r in rows]
            eligible = [item for item in eligible if item is not None]
            chosen = catalog._unique_recently_priced(eligible)
            if chosen is None:
                LOG.info("Ambiguous WD item title: %r; awaiting specific confirmed ID", q)
                return None
            return catalog._apply_title(chosen, catalog._rows(guild_id)[2])
        except (ValueError, KeyError, TypeError, OSError):
            LOG.exception("WD receipt item lookup failed")
            return None

    def resolve_verified_player(vk, db, lock, gid, person, coder_ids, allow_guest=False):
        result, reason = original_resolve(vk, db, lock, gid, person, coder_ids, allow_guest)
        if result is not None:
            return result, reason
        if courier._vk_user_ids(person):
            # A present but invalid/multiple VK ID must NOT fall back to a name.
            return result, reason
        # The existing warehouse resolver accepts only an authenticated profile,
        # explicit authorized alias, or a UNIQUE exact VK name from this guild.
        # This wrapper is reached only from the bot's verified WD ledger pipeline.
        try:
            uid, resolved_reason = ledger._member_lookup(
                vk, db, lock, gid, courier._clean_label(person), coder_ids
            )
        except Exception:
            LOG.exception("Verified WD receipt actor resolution failed")
            return None, reason
        if uid is None:
            return None, resolved_reason or reason
        uid = int(uid)
        if not allow_guest and uid not in coder_ids:
            with lock:
                row = db.execute(
                    "SELECT 1 FROM members WHERE guild_id=? AND vk_id=?", (gid, uid)
                ).fetchone()
            if row is None:
                return None, "Получатель не зарегистрирован в гильдии"
        return uid, ""

    catalog.quote = quote_for_verified_receipts
    courier._resolve = resolve_verified_player
    catalog._WD_RECEIPT_COMPAT_V1 = True

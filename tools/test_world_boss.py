import os
import sqlite3
import tempfile
import threading
import unittest
import sys
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "patches" / "current"))
import guild_world_boss as wb

NOW = 1800000000
UID = 621499736
PEER = 2000000123
BODY = "🗡Юлиан, применив Рассечение (306% эфф.), Вы нанесли 7186 повреждений! (за бой: 7186)\n💔Текущее здоровье: 26593338/31200000"
MARKUP = BODY.replace("Юлиан", "[id621499736|Юлиан]")
MISS = "❌Юлиан, Вы ударили мимо!\nПопробуйте еще раз чуть позже\n(через 10 минут)."
MISS_MARKUP = MISS.replace("Юлиан", "[id621499736|Юлиан]")
VARIANT = "🗡️ [id9|Игрок], применив Нечистая ярость (99,5% эфф.), Вы нанесли 12 345 повреждений! (за бой: 15 000)\n💔 Текущее здоровье: 1 200/5 000"

def msg(body=MARKUP, stamp=NOW, uid=UID, peer=PEER, source=wb.GAME_VK_ID):
    return {"from_id": uid, "peer_id": peer, "fwd_messages": [{"from_id": source, "date": stamp, "text": body}]}

class WorldBossTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "guilds.sqlite3")
        self.db = sqlite3.connect(self.path)
        self.lock = threading.RLock()
        wb.ensure_schema(self.db, self.lock)
        self.replies = []
        self.vk = Mock()
        self.vk.messages.send.return_value = 456

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def accept(self, message, now=NOW):
        return wb.handle_forward(self.db, self.lock, message, self.replies.append, now=now)

    def state(self, uid=UID):
        return self.db.execute("SELECT peer_id, hit_at, due_at, sent FROM guild_world_boss_timers WHERE vk_id=?", (uid,)).fetchone()

    def dispatch(self, now):
        wb.send_due(self.vk, self.db, self.lock, now=now)

    def test_exact_screenshot(self):
        self.assertEqual(wb.parse_hit(BODY), (None, "Юлиан"))
        self.assertTrue(self.accept(msg(BODY)))
        self.assertIn("60 мин.", self.replies[0])
        self.assertEqual(self.state(), (PEER, NOW, NOW + 3600, 0))

    def test_arbitrary_skill_and_damage(self):
        self.assertTrue(self.accept(msg(VARIANT, uid=9)))
        self.assertIn("[id9|Игрок]", self.replies[0])
        self.assertEqual(self.state(9)[2], NOW+3600)

    def test_late_forward(self):
        self.assertTrue(self.accept(msg(stamp=NOW-300)))
        self.assertIn("55 мин.", self.replies[0])
        self.assertEqual(self.state()[2], NOW+3300)

    def test_duplicate_cross_channel_and_older(self):
        self.accept(msg())
        self.accept(msg(peer=UID), NOW+20)
        self.accept(msg(stamp=NOW-200), NOW+20)
        self.assertEqual(len(self.replies), 1)
        self.assertEqual(self.state(), (PEER, NOW, NOW+3600, 0))
        self.dispatch(NOW+3600)
        self.accept(msg(peer=UID), NOW+3601)
        self.dispatch(NOW+3602)
        self.assertEqual(self.vk.messages.send.call_count, 1)

    def test_two_independent_players_same_chat(self):
        self.accept(msg())
        self.accept(msg(VARIANT, stamp=NOW+10, uid=9), NOW+10)
        self.dispatch(NOW+3600)
        self.assertEqual(self.vk.messages.send.call_count, 1)
        self.assertEqual(self.state(9)[3], 0)
        self.dispatch(NOW+3610)
        self.assertEqual(self.vk.messages.send.call_count, 2)

    def test_dm_and_new_hit_replaces_target(self):
        self.accept(msg())
        self.accept(msg(stamp=NOW+3600, peer=UID), NOW+3600)
        self.assertEqual(self.state(), (UID, NOW+3600, NOW+7200, 0))
        self.dispatch(NOW+3600)
        self.vk.messages.send.assert_not_called()
        self.dispatch(NOW+7200)
        self.assertEqual(self.vk.messages.send.call_args.kwargs["peer_id"], UID)

    def test_reject_text_reply_and_wrong_author(self):
        self.assertFalse(self.accept({"from_id": UID, "peer_id": PEER, "text": BODY}))
        self.assertFalse(self.accept({"from_id": UID, "peer_id": PEER, "reply_message": msg()["fwd_messages"][0]}))
        self.assertFalse(self.accept(msg(source=-1234)))
        self.assertFalse(self.accept({"from_id": UID, "peer_id": PEER, "fwd_messages": [msg()]}))
        self.assertIsNone(self.state())

    def test_reject_other_players_tagged_log(self):
        self.assertTrue(self.accept(msg(VARIANT)))
        self.assertIn("свой лог", self.replies[0])
        self.assertIsNone(self.state())

    def test_reject_missed_and_unrelated(self):
        self.assertFalse(self.accept(msg(BODY.replace("7186 повреждений", "0 повреждений"))))
        self.assertFalse(self.accept(msg("Успешно атаковав босса, Вам удалось умкнуть немного его конфет!")))
        self.assertFalse(self.accept(msg("Юлиан, Вы положили на склад: 1*Мешок элитных трофеев!")))
        self.assertFalse(self.accept(msg(BODY.split("\n")[0])))
        self.assertIsNone(self.state())

    def test_missing_time(self):
        self.assertTrue(self.accept(msg(stamp=0)))
        self.assertIsNone(self.state())
        self.assertIn("время удара", self.replies[0])

    def test_restart_due_once(self):
        self.accept(msg())
        self.db.close()
        self.db = sqlite3.connect(self.path)
        wb.ensure_schema(self.db, self.lock)
        self.dispatch(NOW+3599)
        self.vk.messages.send.assert_not_called()
        self.dispatch(NOW+3600)
        self.dispatch(NOW+3700)
        self.vk.messages.send.assert_called_once()
        self.assertIn("Пора бить мирового босса", self.vk.messages.send.call_args.kwargs["message"])
        self.assertEqual(self.vk.messages.send.call_args.kwargs["disable_mentions"], 0)

    def test_retry_uses_same_random_id(self):
        self.accept(msg())
        self.vk.messages.send.side_effect = [OSError("test"), 12345]
        self.dispatch(NOW+3600)
        self.dispatch(NOW+3601)
        self.assertEqual(self.vk.messages.send.call_count, 1)
        self.dispatch(NOW+3630)
        first, second = self.vk.messages.send.call_args_list
        self.assertEqual(first.kwargs["random_id"], second.kwargs["random_id"])
        self.assertEqual(self.state()[3], 1)

    def test_expired_forward_ready_immediately(self):
        self.accept(msg(stamp=NOW-3601))
        self.assertFalse(self.replies)
        self.dispatch(NOW)
        self.vk.messages.send.assert_called_once()

    def test_exact_miss_log_10_minutes(self):
        self.assertEqual(wb.parse_attempt(MISS), (None, "Юлиан", 600))
        self.assertTrue(self.accept(msg(MISS)))
        self.assertIn("Промах!", self.replies[0])
        self.assertIn("10 мин.", self.replies[0])
        self.assertEqual(self.state(), (PEER, NOW, NOW + 600, 0))
        self.dispatch(NOW+599)
        self.vk.messages.send.assert_not_called()
        self.dispatch(NOW+600)
        self.dispatch(NOW+601)
        self.vk.messages.send.assert_called_once()
        self.assertIn("Пора бить мирового босса", self.vk.messages.send.call_args.kwargs["message"])

    def test_miss_markup_yo_and_whitespace(self):
        text = MISS_MARKUP.replace("еще", "ещё").replace("❌", "❌️ ").replace("\n", " ")
        self.assertEqual(wb.parse_attempt(text), (UID, "Юлиан", 600))
        self.assertTrue(self.accept(msg(text, peer=UID)))
        self.assertEqual(self.state(), (UID, NOW, NOW+600, 0))

    def test_miss_countdown_from_original_time(self):
        self.accept(msg(MISS_MARKUP, stamp=NOW-180))
        self.assertIn("7 мин.", self.replies[0])
        self.assertEqual(self.state()[2], NOW+420)

    def test_miss_duplicate_cross_channel(self):
        self.accept(msg(MISS_MARKUP))
        self.accept(msg(MISS_MARKUP, peer=UID), NOW+100)
        self.assertEqual(len(self.replies), 1)
        self.assertEqual(self.state(), (PEER, NOW, NOW+600, 0))
        self.dispatch(NOW+600)
        self.accept(msg(MISS_MARKUP), NOW+601)
        self.dispatch(NOW+602)
        self.vk.messages.send.assert_called_once()

    def test_miss_then_success(self):
        self.accept(msg(MISS_MARKUP))
        self.dispatch(NOW+600)
        self.accept(msg(MARKUP, stamp=NOW+610), NOW+610)
        self.assertEqual(self.state()[2], NOW+4210)
        self.assertIn("60 мин.", self.replies[-1])
        self.assertNotIn("Промах", self.replies[-1])
        self.dispatch(NOW+1210)
        self.vk.messages.send.assert_called_once()
        self.dispatch(NOW+4210)
        self.assertEqual(self.vk.messages.send.call_count, 2)

    def test_success_then_miss(self):
        self.accept(msg())
        self.accept(msg(MISS_MARKUP, stamp=NOW+3601), NOW+3601)
        self.assertEqual(self.state()[2], NOW+4201)
        self.assertIn("10 мин.", self.replies[-1])

    def test_stale_miss_does_not_shorten_hit(self):
        self.accept(msg())
        self.accept(msg(MISS_MARKUP, stamp=NOW-100), NOW+1)
        self.accept(msg(MISS_MARKUP), NOW+2)
        self.assertEqual(self.state()[2], NOW+3600)
        self.assertEqual(len(self.replies), 1)

    def test_same_second_hit_takes_priority(self):
        self.accept(msg(MISS_MARKUP))
        self.accept(msg())
        self.assertEqual(self.state()[2], NOW+3600)
        self.dispatch(NOW+600)
        self.vk.messages.send.assert_not_called()

    def test_miss_requires_genuine_source_and_matching_owner(self):
        self.assertFalse(self.accept(msg(MISS_MARKUP, source=-1)))
        self.assertFalse(self.accept({"from_id": UID, "peer_id": PEER, "text": MISS}))
        self.assertFalse(self.accept(msg(MISS.replace("10 минут", "5 минут"))))
        self.assertFalse(self.accept(msg(MISS.split("\n")[0])))
        self.assertTrue(self.accept(msg(MISS_MARKUP, uid=9)))
        self.assertIsNone(self.state(9))
        self.assertIsNone(self.state())

    def test_miss_survives_restart(self):
        self.accept(msg(MISS_MARKUP, peer=UID))
        self.db.close()
        self.db = sqlite3.connect(self.path)
        wb.ensure_schema(self.db, self.lock)
        self.dispatch(NOW+600)
        self.dispatch(NOW+601)
        self.vk.messages.send.assert_called_once()
        self.assertEqual(self.vk.messages.send.call_args.kwargs["peer_id"], UID)

    def test_miss_and_hit_independent_players(self):
        self.accept(msg(MISS_MARKUP))
        self.accept(msg(VARIANT, uid=9))
        self.assertEqual(self.state()[2], NOW+600)
        self.assertEqual(self.state(9)[2], NOW+3600)
        self.dispatch(NOW+600)
        self.vk.messages.send.assert_called_once()
        self.dispatch(NOW+3600)
        self.assertEqual(self.vk.messages.send.call_count, 2)

if __name__ == "__main__":
    unittest.main()

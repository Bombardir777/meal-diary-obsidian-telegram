import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from mealbot.__main__ import private_text
from mealbot.service import Diary, Message
from mealbot.vault import Vault, atomic_write


USER = 10001


def action(kind, day=None, time=None, meal_type=None, items=()):
    return {
        "action": kind, "date": day, "time": time, "meal_type": meal_type,
        "items": [{"name": name, "quantity": quantity} for name, quantity in items],
    }


class DiaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        with Vault(self.path) as vault:
            vault.init(USER)

    def send(self, number, text, result=None, sent="2026-11-05T20:55:00+00:00", user=USER):
        def model(*_):
            self.assertIsNotNone(result, "Модель вызвана для команды или чужого сообщения.")
            return result

        with Vault(self.path) as vault:
            diary = Diary(vault, USER, model)
            return diary.handle(Message(user, USER, number, datetime.fromisoformat(sent), text))

    def test_clarification_after_midnight_is_one_event_with_two_sources(self):
        self.assertIn("что именно", self.send(1, "Я сегодня покушал", action("meal", "today")))
        self.assertIn("записей нет", self.send(2, "/today"))
        reply = self.send(3, "Овсянку", action("clarify", "today", items=[("овсянка", None)]),
                          sent="2026-11-05T21:05:00+00:00")
        self.assertIn("2026-11-05", reply)
        self.assertIn("время неизвестно", reply)
        self.assertEqual(self.send(3, "Овсянку"), reply)
        with Vault(self.path) as vault:
            event, = vault.events("2026-11-05", USER)
            self.assertEqual(event["source_refs"], ["sources/10001-1.md", "sources/10001-3.md"])
            self.assertTrue(all((self.path / ref).is_file() for ref in event["source_refs"]))
            self.assertFalse(vault.events("2026-11-06", USER))
        self.assertIn("овсянка", self.send(4, "/yesterday", sent="2026-11-05T21:05:00+00:00"))

    def test_explicit_correction_to_date_is_applied(self):
        self.send(1, "Сегодня поел", action("meal", "today"))
        reply = self.send(2, "Суп, это было 4 ноября",
                          action("clarify", "today", items=[("суп", None)]))
        self.assertIn("2026-11-04", reply)

    def test_explicit_date_has_priority_over_relative_date(self):
        reply = self.send(1, "Вчера, точнее 3 ноября 2026 года, ел сыр",
                          action("meal", "today", items=[("сыр", None)]))
        self.assertIn("2026-11-03", reply)

    def test_fragment_marked_as_meal_can_complete_a_draft(self):
        self.send(1, "Сегодня поел", action("meal", "today"))
        full_meal = action("meal", "today", meal_type="ужин", items=[("рис", None)])
        self.assertIn("/discard", self.send(2, "Сегодня на ужин ел рис", full_meal))
        fragment = action("meal", "today", items=[("гречка", None)])
        self.assertIn("Записал", self.send(3, "Ел гречку", fragment))
        with Vault(self.path) as vault:
            event, = vault.events("2026-11-05", USER)
            self.assertEqual(event["source_refs"], ["sources/10001-1.md", "sources/10001-3.md"])

    def test_plan_proposal_can_be_cancelled_replaced_and_confirmed_once(self):
        self.send(10, "Перенеси ужин на 19:30", action("change", time="19:30", meal_type="ужин"))
        self.assertIn("19:00", self.send(11, "/plan"))
        self.assertIn("отменено", self.send(12, "/cancel 10"))
        self.send(13, "Перенеси ужин на 19:30", action("change", time="19:30", meal_type="ужин"))
        self.assertIn("№13 закрыто", self.send(
            14, "Перенеси ужин на 20:00", action("change", time="20:00", meal_type="ужин")))
        self.assertIn("нет", self.send(15, "/confirm 13"))
        self.assertIn("20:00", self.send(16, "/confirm 14"))
        self.assertIn("нет", self.send(17, "/confirm 14"))
        self.assertIn("20:00", self.send(18, "/plan"))
        self.assertIn("записей нет", self.send(19, "/today"))

    def test_duplicate_delivery_and_distinct_messages_with_same_text(self):
        result = action("meal", "today", items=[("суп", None)])
        self.assertIn("Записал", self.send(1, "Сегодня ел суп", result))
        self.assertIn("Записал", self.send(1, "Сегодня ел суп"))
        self.send(2, "Сегодня ел суп", result)
        with Vault(self.path) as vault:
            self.assertEqual(len(vault.events("2026-11-05", USER)), 2)

    def test_model_cannot_infer_meal_type_from_food(self):
        suggested = action("meal", "today", meal_type="завтрак", items=[("овсянка", None)])
        self.assertIn("тип неизвестен", self.send(1, "Сегодня ел овсянку", suggested.copy()))
        self.assertIn("завтрак", self.send(2, "Сегодня завтракал овсянкой", suggested))

    def test_ambiguous_date_future_and_access_check(self):
        self.assertIsNone(self.send(1, "Сегодня ел суп", user=99))
        self.assertIn("намерение", self.send(2, "Завтра поем суп", action("future")))
        self.assertIn("в какой день", self.send(
            3, "На днях ел суп", action("meal", "today", items=[("суп", None)])))
        self.assertIn("записей нет", self.send(4, "/today"))
        self.assertIn("2026-11-04", self.send(5, "Вчера"))
        self.assertFalse((self.path / "sources/10001-1.md").exists())

    def test_interrupted_commit_recovers_and_deduplicates_before_next_message(self):
        self.send(1, "Сегодня ел рис", action("meal", "today", items=[("рис", None)]))

        def fail_on_event(path, content):
            if path.name == "meal-10001-2.md":
                raise OSError("Имитируем сбой после записи источника.")
            atomic_write(path, content)

        with patch("mealbot.vault.atomic_write", side_effect=fail_on_event):
            with self.assertRaises(OSError):
                self.send(2, "Сегодня ел суп", action("meal", "today", items=[("суп", None)]))
        self.assertTrue((self.path / "sources/10001-2.md").exists())
        self.assertTrue((self.path / ".bot/transaction.json").exists())
        self.assertIn("Записал", self.send(2, "Сегодня ел суп"))
        self.assertFalse((self.path / ".bot/transaction.json").exists())
        self.assertIn("рис", self.send(3, "/today"))
        with Vault(self.path) as vault:
            self.assertEqual(len(vault.events("2026-11-05", USER)), 2)

    def test_transport_uses_private_chat_and_sender_fields(self):
        message = {"chat": {"type": "private", "id": 222}, "from": {"id": USER}, "text": "Привет"}
        self.assertEqual(private_text({"message": message})["from"]["id"], USER)
        message["chat"]["type"] = "group"
        self.assertIsNone(private_text({"message": message}))


if __name__ == "__main__":
    unittest.main()

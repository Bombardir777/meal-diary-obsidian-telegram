import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .model import validate
from .vault import encode, note


HELP = (
    "Напишите, что и когда вы ели, например «Сегодня на завтрак в 08:30 ел овсянку».\n"
    "/today — дневник за сегодня, /yesterday — за вчера, /plan — график.\n"
    "Чтобы предложить изменение, напишите «Перенеси ужин на 19:30». "
    "Для решения бот пришлёт команды с номером предложения.\n"
    "/discard — закрыть незавершённую запись о еде."
)
MONTHS = {
    name: number for number, name in enumerate(
        "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split(), 1
    )
}
EXPLICIT_DATE = re.compile(
    r"\b(?:(?P<iso>[0-9]{4}-[0-9]{2}-[0-9]{2})|"
    r"(?P<day>[0-9]{1,2})(?:\s+(?P<month_name>" + "|".join(MONTHS) +
    r")|[./-](?P<month_number>[0-9]{1,2}))"
    r"(?:[\s./-]+(?P<year>[0-9]{4})(?:\s+года?)?)?)\b",
    re.IGNORECASE,
)
RELATIVE_DAYS = {"позавчера": -2, "вчера": -1, "сегодня": 0, "завтра": 1, "послезавтра": 2}
RELATIVE_DATE = re.compile(r"\b(?:" + "|".join(RELATIVE_DAYS) + r")\b", re.IGNORECASE)
CONTEXT_DATE = re.compile(
    r"\b(?:понедельник[ауе]?|вторник[ауе]?|сред[ауые]|четверг[ауе]?|"
    r"пятниц[ауые]|суббот[ауые]|воскресень[ея]|[0-9]{1,2}(?:-(?:е|го)|\s+числа))\b",
    re.IGNORECASE,
)
MEAL_TYPE_REFERENCES = {
    meal: re.compile(rf"\b{stem}[а-яё]*\b", re.IGNORECASE)
    for meal, stem in (
        ("завтрак", "завтрак"), ("обед", "обед"),
        ("ужин", "ужин"), ("перекус", "перекус"),
    )
}


@dataclass(frozen=True)
class Message:
    user_id: int
    chat_id: int
    message_id: int
    sent_at: datetime
    text: str

    @property
    def key(self):
        return f"{self.chat_id}-{self.message_id}"


def resolve_day(value, anchor):
    if value == "today":
        return anchor.isoformat()
    if value == "yesterday":
        return (anchor - timedelta(days=1)).isoformat()
    if value is not None and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return date.fromisoformat(value).isoformat()
    if value is not None:
        raise ValueError("Неверная дата.")
    return None


def stated_day(text, anchor, model_date=None):
    explicit = EXPLICIT_DATE.search(text)
    if explicit:
        if explicit["iso"]:
            return resolve_day(explicit["iso"], anchor)
        month = (MONTHS[explicit["month_name"].casefold()] if explicit["month_name"]
                 else int(explicit["month_number"]))
        return date(int(explicit["year"] or anchor.year), month, int(explicit["day"])).isoformat()
    relative = RELATIVE_DATE.search(text)
    if relative:
        return (anchor + timedelta(days=RELATIVE_DAYS[relative[0].casefold()])).isoformat()
    if CONTEXT_DATE.search(text):
        return resolve_day(model_date, anchor)
    return None


def meal_details(event):
    time = event["meal_time"] or "время неизвестно"
    kind = event["meal_type"] or "тип неизвестен"
    items = ", ".join(
        f"{item['name']} ({item['quantity'] or 'количество неизвестно'})"
        for item in event["items"]
    )
    return f"{time} · {kind} · {items}"


class Diary:
    def __init__(self, vault, user_id, model):
        self.vault = vault
        self.user_id = user_id
        self.model = model

    def handle(self, message):
        if message.user_id != self.user_id:
            return None
        zone = ZoneInfo(self.vault.profile()["timezone"])
        local = message.sent_at.astimezone(zone)
        day = local.date()
        receipt = f".bot/receipts/{message.key}.json"
        previous = self.vault.read_json(receipt)
        if previous is not None:
            return previous
        state = self.vault.read_json(".bot/dialog.json", {})
        writes = {}
        text = message.text.strip()
        command, _, args = text.partition(" ")
        if command in {"/start", "/help"}:
            reply = HELP
        elif command in {"/today", "/yesterday"}:
            selected = resolve_day(command[1:], day)
            reply = self.read_day(selected)
        elif command == "/plan":
            reply = self.read_plan()
        elif command in {"/confirm", "/cancel"}:
            reply = self.decide(command, args.strip(), state, writes)
        elif command == "/discard":
            reply = ("Черновик закрыт." if state.pop("meal", None) else
                     "Незавершённой записи нет.")
        elif not text or command.startswith("/"):
            reply = HELP
        else:
            draft = state.get("meal")
            model_draft = ({key: draft[key] for key in ("meal_date", "meal_time", "meal_type", "items")}
                           if draft else None)
            try:
                date_reply = text.rstrip(".!?")
                if draft and (EXPLICIT_DATE.fullmatch(date_reply) or RELATIVE_DATE.fullmatch(date_reply)):
                    action = {"action": "clarify", "date": None, "time": None,
                              "meal_type": None, "items": []}
                else:
                    action = validate(self.model(text, day, model_draft))
                if action["action"] in {"meal", "clarify", "diary"}:
                    action["date"] = stated_day(text, day, action["date"])
                meal_type = action["meal_type"]
                if meal_type and not MEAL_TYPE_REFERENCES[meal_type].search(text):
                    action["meal_type"] = None
                if action["time"] is not None and not re.fullmatch(
                    r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", action["time"]
                ):
                    raise ValueError("Неверное время.")
            except (OSError, ValueError, KeyError, TypeError):
                return ("Не удалось разобрать сообщение. "
                        "Попробуйте ещё раз. Для просмотра доступны /today и /plan.")
            reply = self.act(action, message, local, state, writes)
        writes[".bot/dialog.json"] = encode(state)
        writes[receipt] = encode(reply)
        self.vault.commit(writes)
        return reply

    def act(self, action, message, local, state, writes):
        kind = action["action"]
        if kind in {"meal", "clarify"}:
            return self.record(action, message, local, state, writes)
        if kind == "diary":
            return self.read_day(action["date"]) if action["date"] else (
                "За какой день показать дневник? Укажите дату или используйте /today и /yesterday."
            )
        if kind == "plan":
            return self.read_plan()
        if kind == "change":
            return self.propose(action, message, state)
        if kind == "future":
            return "Понял, это намерение. Напишите о приёме пищи, когда он состоится."
        if kind == "ask":
            return "Опишите один состоявшийся приём пищи и укажите день."
        return HELP

    def record(self, action, message, local, state, writes):
        draft = state.get("meal")
        if action["action"] == "meal" and draft:
            answers_dish = not draft["items"] and bool(action["items"]) and action["date"] is None
            answers_day = draft["meal_date"] is None and action["date"] is not None and not action["items"]
            if not ((answers_dish or answers_day) and not action["time"] and not action["meal_type"]):
                return ("Уже есть незавершённая запись. Ответьте на её вопрос или отправьте "
                        "/discard, затем повторите новое сообщение.")
        if action["action"] == "clarify" and not draft:
            return "Опишите приём пищи целиком, указав день и блюда."

        updated = dict(draft or {
            "event_id": f"meal-{message.key}", "user_id": message.user_id,
            "meal_date": None, "meal_time": None, "meal_type": None,
            "items": [], "source_refs": [],
        })
        for output, field in (("date", "meal_date"), ("time", "meal_time"),
                              ("meal_type", "meal_type"), ("items", "items")):
            if action[output]:
                updated[field] = action[output]
        day = local.date().isoformat()
        if updated["meal_date"] and updated["meal_date"] > day:
            return "Эта дата ещё не наступила. Уточните день состоявшегося приёма пищи."

        source = f"sources/{message.key}.md"
        text = "\n".join(f"    {line}" for line in message.text.splitlines())
        writes[source] = note({
            "message_id": message.message_id, "chat_id": message.chat_id,
            "user_id": message.user_id, "sent_at": local.isoformat(),
            "original_text": message.text,
        }, f"# Исходное сообщение\n\n{text}")
        updated["source_refs"] = [*updated["source_refs"], source]
        missing = []
        if updated["meal_date"] is None:
            missing.append("в какой день")
        if not updated["items"]:
            missing.append("что именно вы ели")
        if missing:
            state["meal"] = updated
            return "Уточните, " + " и ".join(missing) + "."

        updated["recorded_at"] = datetime.now(local.tzinfo).isoformat(timespec="seconds")
        details = meal_details(updated)
        writes.update(self.vault.event_writes(updated, details))
        state.pop("meal", None)
        return f"Записал за {updated['meal_date']}. {details}."

    def read_day(self, day):
        events = self.vault.events(day, self.user_id)
        if not events:
            return f"В дневнике за {day} записей нет."
        return f"Дневник за {day}\n" + "\n".join(f"• {meal_details(e)}" for e in events)

    def read_plan(self):
        return "График питания\n" + "\n".join(
            f"• {meal.capitalize()} — {time}" for meal, time in self.vault.plan().items()
        )

    def propose(self, action, message, state):
        meal, time = action["meal_type"], action["time"]
        plan = self.vault.plan()
        if meal not in plan or time is None:
            return "Укажите завтрак, обед или ужин и новое время в одном сообщении."
        if plan[meal] == time:
            return f"В графике уже указано {time} для этого приёма пищи."
        proposal_id = str(message.message_id)
        previous = state.get("proposal")
        state["proposal"] = {"id": proposal_id, "meal": meal, "old": plan[meal], "new": time}
        prefix = f"Предложение №{previous['id']} закрыто.\n" if previous else ""
        return (f"{prefix}Предложение №{proposal_id}. {meal.capitalize()} "
                f"с {plan[meal]} на {time}.\n"
                f"/confirm {proposal_id} — применить, /cancel {proposal_id} — отменить.")

    def decide(self, command, proposal_id, state, writes):
        proposal = state.get("proposal")
        if not proposal or proposal["id"] != proposal_id:
            return "Активного предложения с таким номером нет."
        del state["proposal"]
        if command == "/cancel":
            return f"Предложение №{proposal_id} отменено."
        meal = proposal["meal"]
        plan = self.vault.plan()
        if plan[meal] != proposal["old"]:
            return "График уже изменился. Пришлите новое предложение."
        plan[meal] = proposal["new"]
        writes["plans/meal-plan.md"] = self.vault.plan_note(plan)
        return f"График обновлён. {meal.capitalize()} — {plan[meal]}."

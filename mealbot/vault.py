import json
import os
from pathlib import Path


INITIAL_PLAN = {"завтрак": "08:30", "обед": "13:00", "ужин": "19:00"}


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def note(fields, body):
    lines = [f"{key}: {encode(value)}" for key, value in fields.items()]
    return "\n".join(["---", *lines, "---", "", body.strip(), ""])


def fields(path):
    parts = path.read_text(encoding="utf-8").split("---\n", 2)
    if len(parts) != 3 or parts[0]:
        raise ValueError(f"В заметке {path.name} отсутствуют свойства.")
    return dict((key, json.loads(value)) for key, value in
                (line.split(": ", 1) for line in parts[1].splitlines()))


def link(path, label):
    return f"[[{path.removesuffix('.md')}|{label}]]"


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as file:
        file.write(content)
        file.flush()
        os.fsync(file.fileno())
    temp.replace(path)


class Vault:
    def __init__(self, path):
        self.path = Path(path)
        self.journal = self.path / ".bot/transaction.json"

    def __enter__(self):
        # The OS releases this lock if the process quits unexpectedly.
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        self.lock = (self.journal.parent / "lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self.lock.seek(0)
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.recover()
        except BaseException:
            self.lock.close()
            raise
        return self

    def __exit__(self, *_):
        self.lock.close()

    def recover(self):
        if self.journal.exists():
            for name, content in self.read_json(".bot/transaction.json").items():
                atomic_write(self.path / name, content)
            self.journal.unlink()

    def commit(self, writes):
        atomic_write(self.journal, encode(writes))
        self.recover()

    def read_json(self, name, default=None):
        path = self.path / name
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        return default

    def init(self, user_id=None):
        writes = {}
        if not (self.path / "profile/student.md").exists():
            writes["profile/student.md"] = note(
                {"name": "student", "timezone": "Europe/Moscow", "user_id": user_id},
                "# Профиль student\n\n"
                "Часовой пояс — Europe/Moscow. График в [[plans/meal-plan]].",
            )
        if not (self.path / "plans/meal-plan.md").exists():
            writes["plans/meal-plan.md"] = self.plan_note(INITIAL_PLAN)
        if not (self.path / "events/index.md").exists():
            writes["events/index.md"] = self.event_index([])
        if not (self.path / "index.md").exists():
            writes["index.md"] = (
                "# Дневник питания\n\n"
                "- [[profile/student|Профиль]]\n"
                "- [[plans/meal-plan|График питания]]\n"
                "- [[events/index|Каталог событий]]\n"
                "- [[rules|Правила ведения базы]]\n"
            )
        if not (self.path / "rules.md").exists():
            writes["rules.md"] = (
                "# Правила ведения базы\n\n"
                "- График задаёт плановое время. Дневник содержит сообщённые события.\n"
                "- Дата события относится к часовому поясу профиля.\n"
                "- Неуказанное время, тип и количество остаются неизвестными.\n"
                "- У каждого события есть ссылки на профиль и исходные сообщения.\n"
                "- Каталог обновляет бот при записи события.\n"
            )
        if writes:
            self.commit(writes)

    def profile(self):
        return fields(self.path / "profile/student.md")

    def bind(self, user_id):
        path = "profile/student.md"
        profile = self.profile()
        if profile["user_id"] is None:
            body = (self.path / path).read_text(encoding="utf-8").split("---\n", 2)[2]
            self.commit({path: note({**profile, "user_id": user_id}, body)})
        elif profile["user_id"] != user_id:
            raise ValueError("Хранилище уже привязано к другому пользователю.")

    def plan(self):
        return fields(self.path / "plans/meal-plan.md")["schedule"]

    @staticmethod
    def plan_note(schedule):
        rows = [f"- {meal.capitalize()} — {schedule[meal]}" for meal in INITIAL_PLAN]
        return note({"schedule": schedule}, "# График питания\n\n"
                    + "\n".join(rows) + "\n\n[[profile/student|Профиль]]")

    def events(self, day, user_id):
        directory = self.path / "events" / day
        events = [fields(path) for path in directory.glob("*.md")]
        return sorted(
            (event for event in events if event["user_id"] == user_id),
            key=lambda event: (event["meal_time"] or "24:00", event["event_id"]),
        )

    @staticmethod
    def event_index(paths):
        rows = []
        current_day = None
        for path in sorted(paths, reverse=True):
            _, day, event = path.removesuffix(".md").split("/")
            if day != current_day:
                rows.extend(["", f"## {day}", ""])
                current_day = day
            rows.append(f"- {link(path, event)}")
        return "# Каталог событий\n" + "\n".join(rows or ["", "Записей пока нет."]) + "\n"

    def event_writes(self, event, details):
        path = f"events/{event['meal_date']}/{event['event_id']}.md"
        body = (
            f"# Приём пищи — {event['meal_date']}\n\n{details}\n\n"
            "[[profile/student|Профиль]]\n\nИсточники\n\n"
            + "\n".join(f"- {link(ref, 'Сообщение ' + Path(ref).stem)}"
                        for ref in event["source_refs"])
        )
        paths = {p.relative_to(self.path).as_posix()
                 for p in (self.path / "events").glob("*/*.md")}
        return {path: note(event, body), "events/index.md": self.event_index(paths | {path})}

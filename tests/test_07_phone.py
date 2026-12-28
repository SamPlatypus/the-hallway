"""Stage 7: what the phone can do, and asking its owner with notifications."""

from __future__ import annotations

import calendar
import datetime
import json
import os
import shutil
import sys
import textwrap
import threading
import time
import unittest
from unittest import mock

from hallway import ConfigError, Context, ToolError
from hallway.chat.approval import Approval, ChatSettings
from hallway.chat.form import Call
from hallway.connectors import phone
from hallway.device import apps, owner, question, termux
from hallway.errors import RequestCancelled
from hallway.kit.when import day_of, length_of, moment_of, time_of_day
from hallway.server.cancel import CancelToken

from .support import SHELL, pretend_programs, wait_until
from .test_07_connectors import ConnectorCase
from .test_07_servers import ServersCase

#: Does what the app Termux:API 0.54.1 does with a notification, see
#: NotificationAPI.java: ``$REPLY`` becomes what was typed, with quotation marks around
#: it, and the action is run by a shell in the background.
NOTIFICATION = f"""#!{sys.executable}
import json, os, subprocess, sys
folder = os.environ["TMPDIR"]
given = sys.argv[1:]
options = dict(zip(given[::2], given[1::2]))
shown = {{name[2:]: value for name, value in options.items() if "action" not in name}}
shown.pop("on-delete", None)
with open(os.path.join(folder, "shown"), "a") as file:
    print(json.dumps(shown), file=file)
path = os.path.join(folder, "answers")
try:
    with open(path) as file:
        answers = json.load(file)
except FileNotFoundError:
    answers = []
answer = answers.pop(0) if answers else None
with open(path, "w") as file:
    json.dump(answers, file)
if answer is None:
    sys.exit()
if answer == "(wiped away)":
    action = options["--on-delete"]
else:
    button, typed = answer
    [number] = [n for n in "123" if options.get("--button" + n) == button]
    action = options["--button" + number + "-action"]
    if "$REPLY" in action:
        action = action.replace("$REPLY", '"' + typed.replace('"', '\\\\"') + '"')
subprocess.Popen([{shutil.which("sh")!r}, "-c", action], env={{}}, stdin=subprocess.DEVNULL)
"""


class OwnerCase(ConnectorCase):
    """A phone whose owner answers what it shows."""

    def setUp(self):
        super().setUp()
        self.phone = pretend_programs(self, termux_notification_remove="exit 0")
        path = os.path.join(self.phone, "termux-notification")
        with open(path, "w") as file:
            file.write(NOTIFICATION)
        os.chmod(path, 0o755)
        patience = mock.patch.object(question, "_INTERVAL", 0.01)
        patience.start()
        self.addCleanup(patience.stop)

    def answers(self, *given):
        """What the owner does, one after the other: the name of a button, that and a
        text, "wipe", or None for nothing at all.
        """
        actions = []
        for each in given:
            if each == "wipe":
                actions.append("(wiped away)")
            else:
                actions.append([each, ""] if isinstance(each, str) else each)
        with open(os.path.join(self.phone, "answers"), "w") as file:
            json.dump(actions, file)

    def shown(self):
        """All notifications so far."""
        try:
            with open(os.path.join(self.phone, "shown")) as file:
                return [json.loads(line) for line in file]
        except FileNotFoundError:
            return []

    def left_over(self):
        return [name for name in os.listdir(self.phone) if name.startswith("hallway-answer")]


class Questions(OwnerCase):
    def test_buttons(self):
        self.answers("Yes", "Later", "wipe")
        self.assertEqual(question.ask("Tea?", "It is ready.", ("Yes", "No")), "Yes")
        self.assertEqual(question.ask("Tea?", "", ("Yes", "No", "Later")), "Later")
        self.assertIsNone(question.ask("Tea?", "It is ready.", ("Yes", "No")))
        first = self.shown()[0]
        self.assertEqual((first["title"], first["content"]), ("Tea?", "It is ready."))
        self.assertEqual((first["button1"], first["button2"]), ("Yes", "No"))
        self.assertEqual(self.left_over(), [])
        with self.assertRaises(ValueError):
            question.ask("Tea?", "", ("a", "b", "c", "d"))

    def test_typing(self):
        """Whatever somebody types arrives as it is, and runs nothing."""
        for typed in (
            "Dentist",
            "0",
            'He said "hi" $HOME `id` $(echo x) \'q\' ! \\ and \\"',
            "first line\n  second line \\\n$REPLY\n.\nEND",
            "\\",
            "Grüße 🎉",
            "-n",
        ):
            with self.subTest(typed):
                self.answers(["Answer", f" {typed} "])
                self.assertEqual(question.ask_text("What?", "Tell me"), typed)
        self.answers("Skip", "wipe")
        self.assertEqual(question.ask_text("What?", "Tell me", skip="Skip"), "")
        self.assertIsNone(question.ask_text("What?", "Tell me", skip="Skip"))
        self.assertEqual(self.left_over(), [])

    def test_no_answer(self):
        started = time.monotonic()
        self.assertIsNone(question.ask("Tea?", "", ("Yes",), seconds=0.1))
        self.assertLess(time.monotonic() - started, 3)
        token = CancelToken()
        threading.Timer(0.1, token.cancel, ("no more",)).start()
        with self.assertRaises(RequestCancelled):
            question.ask("Tea?", "", ("Yes",), cancel=token)

    def test_it_cannot_be_shown(self):
        pretend_programs(self, termux_notification='echo \'{"error": "no way"}\'')
        with self.assertRaisesRegex(ToolError, "termux-notification: no way"):
            question.ask("Tea?", "", ("Yes",))
        with mock.patch.object(termux, "program", return_value=None):
            self.assertFalse(owner.is_present())
            with self.assertRaisesRegex(ToolError, "pkg install termux-api"):
                question.ask("Tea?", "", ("Yes",))

    def test_a_backslash_at_the_end(self):
        """The app would take the rest of its command line for a part of the title."""
        self.answers("Yes")
        question.ask("C:\\", "", ("Yes",))
        self.assertEqual(self.shown()[0]["title"], "C:")


class Forms(OwnerCase):
    """The owner fills in what a tool wants to know."""

    EVENT = {
        "message": "Which event?",
        "requestedSchema": {
            "type": "object",
            "required": ["title", "day", "loud"],
            "properties": {
                "title": {"type": "string", "title": "Title", "minLength": 2},
                "day": {
                    "type": "string",
                    "enum": ["mon", "tue", "wed", "thu"],
                    "enumNames": ["Monday", "Tuesday", "Wednesday", "Thursday"],
                },
                "loud": {"type": "boolean", "description": "Whether it rings"},
                "guests": {"type": "integer", "minimum": 1, "default": 2},
                "tags": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["work", "home"]},
                },
            },
        },
    }

    def test_all_kinds_of_fields(self):
        self.answers(
            ["Answer", "Dentist"],
            ["Answer", "3"],
            "Yes",
            ["Answer", "many"],
            ["Answer", "4"],
            ["Answer", "home, 1"],
        )
        self.assertEqual(
            owner.answer(self.EVENT, "add_event"),
            {
                "action": "accept",
                "content": {
                    "title": "Dentist",
                    "day": "wed",
                    "loud": True,
                    "guests": 4,
                    "tags": ["home", "work"],
                },
            },
        )
        shown = self.shown()
        self.assertEqual({each["title"] for each in shown}, {"add_event asks"})
        self.assertEqual(shown[0]["content"], "Which event?\nTitle")
        self.assertIn("3. Wednesday", shown[1]["content"])
        self.assertEqual(shown[2]["content"], "loud: Whether it rings")
        self.assertTrue(shown[4]["content"].startswith("That does not fit: "))
        self.assertIn("Several are possible", shown[5]["content"])

    def test_leaving_out_what_is_not_needed(self):
        self.answers(["Answer", "Dentist"], ["Answer", "tuesday"], "No", "Skip", "Skip")
        self.assertEqual(
            owner.answer(self.EVENT, "add_event")["content"],
            {"title": "Dentist", "day": "tue", "loud": False},
        )

    def test_giving_up(self):
        self.answers(["Answer", "Dentist"], "wipe")
        self.assertEqual(owner.answer(self.EVENT, ""), {"action": "cancel"})
        self.assertEqual(self.shown()[0]["title"], "A question")
        self.answers(["Answer", "x"], ["Answer", "y"], ["Answer", "z"])
        self.assertEqual(owner.answer(self.EVENT, ""), {"action": "cancel"})

    def test_a_few_choices_are_buttons(self):
        field = {"oneOf": [{"const": "s", "title": "Small"}, {"const": "l", "title": "Large"}]}
        schema = {"type": "object", "properties": {"size": field}}
        self.answers("Large", "Skip")
        wanted = {"message": "Which size?", "requestedSchema": schema}
        self.assertEqual(owner.answer(wanted, "")["content"], {"size": "l"})
        self.assertEqual(owner.answer(wanted, "")["content"], {})
        self.assertEqual(self.shown()[0]["button3"], "Skip")

    def test_yes_or_no(self):
        for answer, action in (("Yes", "accept"), ("No", "decline"), ("wipe", "cancel")):
            self.answers(answer)
            self.assertEqual(owner.answer({"message": "Delete it?"}, "")["action"], action)

    def test_a_page(self):
        pretend_programs(self, am='echo "$@" > "$TMPDIR/am"')
        self.phone = self.keep_phone()
        self.answers("Open the page", "No", "wipe")
        wanted = {"mode": "url", "message": "Log in", "url": "http://localhost:8080/?a=1&b=2"}
        self.assertEqual(owner.answer(wanted, ""), {"action": "accept"})
        with open(os.path.join(self.phone, "am")) as file:
            self.assertIn(f"-d {wanted['url']}", file.read())
        self.assertEqual(owner.answer(wanted, ""), {"action": "decline"})
        self.assertEqual(owner.answer(wanted, ""), {"action": "cancel"})
        wanted["url"] = "file:///etc/passwd"
        self.assertEqual(owner.answer(wanted, ""), {"action": "decline"})

    def keep_phone(self):
        """The pretended programs may have been put into another folder."""
        return os.environ["TMPDIR"]


class Asking(OwnerCase):
    """A tool asks, and the app in use cannot show it."""

    def server(self, **options):
        app = self.app(start=False, **options)

        @app.tool
        def order(ctx: Context) -> str:
            """Orders something to eat."""
            size = (ctx.ask("Which size?", size=int) or {"size": 0})["size"]
            return f"{size} cm" if ctx.confirm("Really?") else "nothing"

        app.start()
        return app

    def test_every_protocol(self):
        app = self.server()
        for protocol in ("auto", "legacy"):
            with self.subTest(protocol):
                self.answers(["Answer", "28"], "Yes")
                client = self.ask(app, protocol=protocol)
                self.assertEqual(self.text(client, "order"), "28 cm")
        self.assertEqual(self.shown()[0]["title"], "order asks")

    def test_not_wanted(self):
        app = self.server(ask_by_notification=False)
        with self.assertRaisesRegex(Exception, "the app in use cannot ask"):
            self.ask(app).call_tool("order")
        app.ask_by_notification()
        self.answers(["Answer", "28"], "No")
        self.assertEqual(self.text(self.ask(app), "order"), "nothing")

    def test_a_client_that_can_ask_does_it(self):
        def answer(params):
            fields = params.get("requestedSchema", {}).get("properties", {})
            return {"action": "accept", "content": {"size": 26} if "size" in fields else {}}

        client = self.ask(self.server(), on_elicit=answer)
        self.assertEqual(self.text(client, "order"), "26 cm")
        self.assertEqual(self.shown(), [])

    def test_time_does_not_pass_while_somebody_thinks(self):
        app = self.app()

        @app.tool(timeout=0.4)
        def slow(ctx: Context) -> str:
            """Asks for a while."""
            return str(ctx.confirm("Well?"))

        with mock.patch.object(owner, "SECONDS", 0.8):
            self.assertEqual(self.text(self.ask(app), "slow"), "False")

    def test_from_a_plugin(self):
        """Which runs in a process of its own."""
        folder = self.tempdir()
        with open(os.path.join(folder, "pizza.py"), "w") as file:
            file.write(
                textwrap.dedent('''
                    from hallway import Context, tool

                    @tool
                    def pizza(ctx: Context) -> str:
                        """Orders a pizza."""
                        found = ctx.ask("Which topping?", topping=str) or {}
                        return f"With {found.get('topping')}"
                ''')
            )
        app = self.app(plugins=[folder])
        self.answers(["Answer", "olives"])
        self.assertEqual(self.text(self.ask(app), "pizza"), "With olives")

    def test_from_a_tool_that_another_one_uses(self):
        app = self.server()

        @app.tool
        def dinner(ctx: Context) -> str:
            """Prepares dinner."""
            return f"Dinner: {ctx.call('order')}"

        self.answers(["Answer", "30"], "Yes")
        self.assertEqual(self.text(self.ask(app), "dinner"), "Dinner: 30 cm")
        self.assertEqual(len(self.shown()), 2)

    def test_from_an_event(self):
        """Nobody waits for an answer there, but the owner can still be asked."""
        app = self.app()
        found = []

        @app.on("door.rings")
        def open_door(event, ctx: Context) -> None:
            found.append((ctx.confirm("Open the door?"), ctx.ask("Who?", name=str)))

        self.answers("Yes", ["Answer", "Ada"])
        app.events.emit("door.rings")
        wait_until(lambda: found, what="the answers")
        self.assertEqual(found, [(True, {"name": "Ada"})])
        self.assertNothingLoggedAbove()

    def test_an_event_without_an_owner(self):
        app = self.app(ask_by_notification=False)
        app.on("door.rings")(lambda event, ctx: ctx.confirm("Open the door?"))
        app.events.emit("door.rings")
        self.assertLogged("cannot ask")


class AskingForOthers(OwnerCase, ServersCase):
    def test_questions_of_other_servers(self):
        for theirs in ("auto", "legacy"):
            for ours in ("auto", "legacy"):
                with self.subTest(theirs=theirs, ours=ours):
                    app, _ = self.plugged(protocol=theirs)
                    self.answers(["Answer", "Ada"], ["Answer", "green"])
                    client = self.ask(app, protocol=ours)
                    self.assertEqual(self.text(client, "other_ask_name"), "Ada likes green.")
        self.assertEqual(self.shown()[-1]["content"], "Which colour, Ada?")


PROGRAMS = {
    **dict.fromkeys(
        [
            "termux_toast",
            "termux_torch",
            "termux_vibrate",
            "termux_brightness",
            "termux_media_scan",
            "termux_telephony_call",
            "termux_open",
            "am",
        ],
        'echo "$(basename "$0") $*" >> "$TMPDIR/calls"',
    ),
    **dict.fromkeys(
        ["termux_tts_speak", "termux_clipboard_set", "termux_share", "termux_sms_send"],
        'echo "$(basename "$0") $*: $(cat)" >> "$TMPDIR/calls"',
    ),
    "termux_volume": """
        [ $# = 0 ] && echo '[{"stream": "music", "volume": 5, "max_volume": 15}]' && exit
        echo "termux-volume $*" >> "$TMPDIR/calls"
    """,
    "termux_camera_info": """echo '[{"id": "0", "facing": "back"}, {"id": "1", "facing": "front"}]'""",
    "termux_camera_photo": """
        echo "termux-camera-photo $1 $2" >> "$TMPDIR/calls"
        cat "$TMPDIR/camera" > "$3"
    """,
    "termux_battery_status": 'cat "$TMPDIR/battery"',
    "termux_wifi_connectioninfo": 'cat "$TMPDIR/wifi"',
    "termux_notification_list": 'cat "$TMPDIR/list"',
}


class PhoneCase(OwnerCase):
    def setUp(self):
        super().setUp()
        for name, script in PROGRAMS.items():
            path = os.path.join(self.phone, name.replace("_", "-"))
            with open(path, "w") as file:
                file.write(f"#!{SHELL}\n{script}\n")
            os.chmod(path, 0o755)

    def set(self, name, content):
        path = os.path.join(self.phone, name)
        with open(f"{path}.new", "w") as file:
            file.write(content if isinstance(content, str) else json.dumps(content))
        os.replace(f"{path}.new", path)

    def calls(self):
        """What the programs were told since the last time."""
        path = os.path.join(self.phone, "calls")
        try:
            with open(path) as file:
                return file.read().splitlines()
        except FileNotFoundError:
            return []
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def plugged(self, **settings):
        app = self.app(start=False)
        self.notes = self.tempdir()
        with open(os.path.join(self.notes, "todo.md"), "w") as file:
            file.write("milk")
        app.share.folder(self.notes, "notes")
        app.connectors.plug("phone", settings)
        app.start()
        return app


class Phone(PhoneCase):
    ALL = ("photo", "sms", "call", "volume", "brightness", "vibrate")

    def offered(self, app):
        return [name for name in self.names(self.ask(app)) if name.startswith("phone_")]

    def test_what_is_offered(self):
        usual = ["copy", "flashlight", "notify", "open", "remind", "share", "speak"]
        self.assertEqual(self.offered(self.plugged()), [f"phone_{name}" for name in usual])
        client = self.ask(self.plugged(also=list(self.ALL)))
        tools = {
            each["name"]: each for each in client.list_tools() if each["name"].startswith("phone_")
        }
        self.assertEqual(len(tools), 13)
        for name in ("photo", "sms", "call"):  # they ask themselves, every time
            self.assertTrue(tools[f"phone_{name}"]["_meta"]["hallway/asks"])
        approval = Approval(ChatSettings(), ask=lambda _: self.fail("asked twice"))
        self.assertTrue(approval(Call("phone_sms", {}), tools["phone_sms"]))
        self.assertTrue(approval(Call("phone_remind", {}), tools["phone_remind"]))
        # Another server may claim it as well, but nobody has to believe that.
        foreign = {"_meta": {"hallway/asks": True, "hallway/via": ["them"]}}
        self.assertFalse(Approval(ChatSettings(), ask=lambda _: "No")(Call("x", {}), foreign))
        self.assertFalse(
            Approval(ChatSettings(), ask=lambda _: "No")(
                Call("phone_open", {}), tools["phone_open"]
            )
        )

    def test_simple_things(self):
        client = self.ask(self.plugged(also=list(self.ALL), language="de-at"))
        for name, arguments, answer, call in (
            ("flashlight", {"on": True}, "The flashlight is on now.", "termux-torch on"),
            (
                "speak",
                {"text": "**Hello** `there`!"},
                "The phone has said it.",
                "termux-tts-speak -l de -n AT: Hello there!",
            ),
            ("copy", {"text": "a b"}, "It is in the clipboard.", "termux-clipboard-set : a b"),
            ("vibrate", {}, "It vibrates.", "termux-vibrate -f -d 1000"),
            (
                "volume",
                {"percent": 50},
                "The volume of music is at 50 % now.",
                "termux-volume music 8",
            ),
            (
                "brightness",
                {"percent": 20},
                "The brightness is at 20 % now.",
                "termux-brightness 51",
            ),
            (
                "brightness",
                {},
                "The phone sets the brightness itself now.",
                "termux-brightness auto",
            ),
            (
                "share",
                {"text": "Hi"},
                "The phone shows where it can go. The user decides.",
                "termux-share -a send: Hi",
            ),
        ):
            with self.subTest(name):
                self.assertEqual(self.text(client, f"phone_{name}", **arguments), answer)
                self.assertEqual(self.calls(), [call])
        for name, arguments, problem in (
            ("speak", {"text": "***"}, "There is nothing to say."),
            ("volume", {"percent": 5, "of": "ring"}, "This phone has no volume for ring."),
            ("brightness", {"percent": 101}, "percent has to be between 0 and 100."),
            ("share", {}, "Give either a text or a file."),
        ):
            with self.subTest(name):
                self.assertEqual(self.complaint(client, f"phone_{name}", **arguments), problem)

    def test_a_notification(self):
        client = self.ask(self.plugged())
        self.text(client, "phone_notify", text="It is ready", title="Tea\n\\")
        [shown] = self.shown()
        self.assertEqual((shown["title"], shown["content"]), ("Tea", "It is ready"))

    def test_reminders(self):
        client = self.ask(self.plugged())
        start = f"am start {apps._CHECK} --user 0 -a android.intent.action"
        extra = "android.intent.extra.alarm"
        self.assertEqual(
            self.text(client, "phone_remind", when="in 1 h 30 min", label="Pizza"),
            "The timer rings in 1 hour and 30 minutes: Pizza.",
        )
        self.assertEqual(
            self.calls(),
            [
                f"{start}.SET_TIMER --ei {extra}.LENGTH 5400 --ez {extra}.SKIP_UI true "
                f"--es {extra}.MESSAGE Pizza"
            ],
        )
        self.assertIn("a second", self.complaint(client, "phone_remind", when="in 0 seconds"))
        answer = self.text(client, "phone_remind", when="at 7:30 pm")
        self.assertRegex(answer, r"^The alarm rings (today|tomorrow) at 19:30\.$")
        self.assertIn(f"--ei {extra}.HOUR 19 --ei {extra}.MINUTES 30", self.calls()[0])
        for wrong in ("at 25:00", "90", "now()", "soon", "in 3 months", "later tonight", "today"):
            text = (
                "Write it like: in 20 minutes, or: at 07:30, or: tomorrow at 18:00, or: on January"
            )
            self.assertIn(text, self.complaint(client, "phone_remind", when=wrong))

    def test_reminders_for_another_day(self):
        """The alarm clock knows only the next 24 hours, so they go to the calendar."""
        client = self.ask(self.plugged())
        entry = f"am start {apps._CHECK} --user 0 -a android.intent.action.INSERT "
        entry += "-d content://com.android.calendar/events -t vnd.android.cursor.dir/event"
        then = datetime.datetime.now() + datetime.timedelta(3)
        day = f"{then:%A, %B} {then.day}, {then.year}"
        text = self.text(client, "phone_remind", when=f"on {then:%A} at 10:30", label="Dentist")
        self.assertEqual(
            text,
            f"The calendar shows a new entry for {day} at 10:30: Dentist. Tell the user to save it.",
        )
        begin = round(then.replace(hour=10, minute=30, second=0, microsecond=0).timestamp() * 1000)
        self.assertEqual(self.calls(), [f"{entry} --el beginTime {begin} --es title Dentist"])
        text = self.text(client, "phone_remind", when="in 3 days")
        self.assertIn(f"entry for {day}. Tell", text)
        midnight = calendar.timegm((then.year, then.month, then.day, 0, 0, 0)) * 1000
        self.assertEqual(self.calls(), [f"{entry} --el beginTime {midnight} --ez allDay true"])
        then = datetime.datetime.now() + datetime.timedelta(hours=25)
        self.assertIn(
            f"{then.day}, {then.year} at ", self.text(client, "phone_remind", when="25 h")
        )

    def test_the_day_of_a_reminder(self):
        def begin(text, now):
            now = datetime.datetime.strptime(f"2026-12-{now}", "%Y-%m-%d %H:%M")
            found, has_time = phone._begin_of(text, now)
            return f"{found:%m-%d %H:%M}" if has_time else f"{found:%m-%d}"

        for text, now, expected in (
            ("at 06:45", "25 08:00", "12-26 06:45"),
            ("06:45", "25 06:00", "12-25 06:45"),
            ("tomorrow at 06:45", "25 08:00", "12-26 06:45"),
            ("At 6:45 AM tomorrow", "25 08:00", "12-26 06:45"),
            ("tomorrow at 06:45", "25 02:00", "12-25 06:45"),  # before going to bed
            ("tomorrow at 01:00", "25 02:00", "12-26 01:00"),
            ("2026-12-26 at 06:45", "25 02:00", "12-26 06:45"),
            ("today, 17:00", "25 08:00", "12-25 17:00"),
            ("noon", "25 08:00", "12-25 12:00"),
            ("2026-12-25 17:00", "25 08:00", "12-25 17:00"),
            ("2027-01-01T07:00", "31 23:00", "01-01 07:00"),
            ("tomorrow at 10:00", "25 08:00", "12-26 10:00"),
            ("tomorrow", "25 08:00", "12-26"),
            ("in 36 hours", "25 08:00", "12-26 20:00"),
            ("in 2 days", "25 08:00", "12-27"),
            ("in 2 days at noon", "25 08:00", "12-27 12:00"),
            # What a model writes if it knows of no time
            ("on January 5 at 00:00", "25 08:00", "01-05"),
            ("on January 5 at midnight", "25 08:00", "01-05 00:00"),
            ("this evening", "25 18:05", "12-25 20:00"),
            ("in the evening", "25 18:05", "12-26 18:00"),
        ):
            with self.subTest(text, now=now):
                self.assertEqual(begin(text, now), expected)
        for text, now, problem in (
            ("today at 06:45", "25 08:00", "It is 08:00 already"),
            ("2026-12-25 07:00", "25 08:00", "It is 08:00 already"),
            ("2026-12-24 07:00", "25 08:00", "2026-12-24 is over. Today is 2026-12-25."),
            ("today", "25 08:00", "not clear"),
            ("this afternoon at 3", "25 18:05", "It is 18:05 already"),
        ):
            with self.subTest(text, now=now), self.assertRaisesRegex(ToolError, problem):
                begin(text, now)

    def test_opening(self):
        client = self.ask(self.plugged())
        for what, address in (
            ("https://example.com/?q=1", None),
            ("www.example.com", "https://www.example.com"),
            ("geo:0,0?q=Rome", None),
        ):
            self.assertEqual(
                self.text(client, "phone_open", what=what), f"The phone opens {address or what}"
            )
            self.assertIn(f"action.VIEW -d {address or what}", self.calls()[0])
        self.text(client, "phone_open", what="geo:0,0?q=Central Station")
        self.assertIn("-d geo:0,0?q=Central%20Station", self.calls()[0])
        for name in ("todo.md", "notes/todo.md"):
            self.assertIn("todo.md", self.text(client, "phone_open", what=name))
            self.assertEqual(self.calls(), [f"termux-open {os.path.realpath(self.notes)}/todo.md"])
        self.text(client, "phone_share", file="todo.md")
        self.assertIn("todo.md", self.calls()[0])
        for what in (
            "file:///etc/passwd",
            "content://media/1",
            "intent://x#Intent;end",
            "javascript:alert(1)",
            "https://a b",
            "geo:0,0?q=Ro\nme",
            "/etc/passwd",
        ):
            with self.subTest(what):
                self.complaint(client, "phone_open", what=what)
                self.assertEqual(self.calls(), [])

    def test_the_name_of_a_file_stands_for_its_text(self):
        """Small models write that, and otherwise the user would only hear a file name."""
        client = self.ask(self.plugged())
        path = os.path.join(self.notes, "to do.md")
        with open(path, "w", encoding="utf-8") as file:
            file.write("# To do\n- [ ] call **Ada**\n")
        for name in ("notes/to do.md", "to do.md", " notes/to do.md\n"):
            with self.subTest(name):
                self.assertIn("text of the file", self.text(client, "phone_copy", text=name))
                self.assertEqual(
                    "\n".join(self.calls()), "termux-clipboard-set : # To do\n- [ ] call **Ada**"
                )
                self.assertIn("read it aloud", self.text(client, "phone_speak", text=name))
                self.assertEqual("\n".join(self.calls()), "termux-tts-speak : To do\ncall Ada")
                self.text(client, "phone_share", text=name)
                self.assertIn(f"termux-share -a send {os.path.realpath(path)}", self.calls()[0])
        for text in ("Read notes/to do.md", "example.com", "Hello.", "notes/none.md", "notes"):
            with self.subTest(text):
                self.assertIn("It is in", self.text(client, "phone_copy", text=text))
                self.assertEqual(self.calls(), [f"termux-clipboard-set : {text}"])
        with open(path, "w", encoding="utf-8") as file:
            file.write("All work and no play\n" * 5000)
        for name in ("phone_copy", "phone_speak"):
            self.assertIn("is too long", self.complaint(client, name, text="to do.md"))
        with open(path, "wb") as file:
            file.write(b"\0\1\2" * 100)
        self.assertIn("is not a text", self.complaint(client, "phone_copy", text="to do.md"))
        self.assertEqual(self.calls(), [])

    def test_a_photo(self):
        folder = os.path.join(self.tempdir(), "new", "photos")
        client = self.ask(self.plugged(also=["photo"], photos=folder))
        self.set("camera", "JPEG")
        self.answers("Yes", "Yes")
        for _ in range(2):  # within the same second
            self.assertIn("The photo is saved as", self.text(client, "phone_photo", camera="front"))
        self.assertEqual(len(os.listdir(folder)), 2)
        self.assertEqual(self.calls()[0], "termux-camera-photo -c 1")
        self.set("camera", "")
        self.answers("Yes", "No")
        self.assertIn("Does another app use it?", self.complaint(client, "phone_photo"))
        self.assertIn("has not agreed", self.complaint(client, "phone_photo"))
        self.assertEqual(len(os.listdir(folder)), 2)

    def test_what_reaches_other_people(self):
        client = self.ask(self.plugged(also=["sms", "call"]))
        number = "+49 170 (123) 45-67"
        self.answers("No", "Yes", "wipe", "Yes")
        self.assertIn("not agreed", self.complaint(client, "phone_sms", number=number, text="Late"))
        self.assertEqual(self.calls(), [])
        self.text(client, "phone_sms", number=number, text="Late")
        self.assertEqual(self.calls(), ["termux-sms-send -n +491701234567: Late"])
        self.assertEqual(
            self.shown()[0]["content"], "Send this text message to +491701234567?\n\nLate"
        )
        self.assertIn("not agreed", self.complaint(client, "phone_call", number="112"))
        self.assertEqual(self.text(client, "phone_call", number="112"), "The phone calls 112.")
        self.assertEqual(self.calls(), ["termux-telephony-call 112"])
        for wrong in ("123,456", "-x", "mum", ""):
            self.assertIn(
                "not a telephone number", self.complaint(client, "phone_call", number=wrong)
            )

    def test_a_missing_permission(self):
        client = self.ask(self.plugged(also=["sms"]))
        names = "android.permission.SEND_SMS, android.permission.READ_PHONE_STATE"
        message = f"Please grant the following permissions to use this command: {names}"
        with open(os.path.join(self.phone, "termux-sms-send"), "w") as file:
            file.write(f"#!{SHELL}\ncat > /dev/null\necho '{json.dumps({'error': message})}'\n")
        self.answers("Yes")
        self.assertIn(
            "needs a permission first (SEND_SMS, READ_PHONE_STATE)",
            self.complaint(client, "phone_sms", number="112", text="x"),
        )

    def test_not_a_phone(self):
        for there, problem in (
            ({}, "this is not a phone with Termux"),
            ({"termux-setup-storage": "/x"}, "pkg install termux-api"),
        ):
            with (
                mock.patch.object(termux, "program", there.get),
                self.assertRaisesRegex(ToolError, problem),
            ):
                app = self.app()
                app.connectors.plug("phone", {})
                app.connectors.refresh("phone")

    def test_settings(self):
        for settings, problem in (
            ({"language": "German"}, "language has to be like en or de-AT"),
            ({"every": 1}, "every"),
            ({"events": ["earthquake"]}, "events"),
        ):
            with self.subTest(settings), self.assertRaisesRegex(ConfigError, problem):
                phone.Phone(**settings)


class Times(unittest.TestCase):
    """What people and models write when something shall happen."""

    def test_lengths(self):
        for text, expected in (
            ("in 20 minutes", 1200),
            ("9 min", 540),
            ("90 seconds", 90),
            ("90s", 90),
            ("1 h 15 min", 4500),
            ("in 1 hour and 30 minutes", 5400),
            ("2 hours, 5 minutes & 3 sec.", 7503),
            ("1h30m", 5400),
            ("1.5 h", 5400),
            ("1,5 Stunden", 5400),
            ("half an hour", 1800),
            ("in an hour", 3600),
            ("an hour and a half", 5400),
            ("in one and a half hours", 5400),
            ("in 2 and a half hours", 9000),
            ("a quarter of an hour", 900),
            ("in 12 Minuten", 720),
            ("3 minutos", 180),
            ("2 heures et 10 minutes", 7800),
            ("45 Sekunden", 45),
            ("1 day", 86400),
            ("in 2 weeks", 1209600),
            ("in two hours", 7200),
            ("twenty-five minutes", 1500),
            ("one hour and forty five minutes", 6300),
            ("00:09:30", 570),
            ("0 seconds", 0),
        ):
            with self.subTest(text):
                self.assertEqual(length_of(text), expected)
        for text in (
            *("", "in", "90", "07:30", "7 pm", "soon", "in 3 months", "5 minutes ago"),
            *("-5 minutes", "20 minutes or so", "5 minutes 3", "at 5 minutes", "now()", "minutes"),
        ):
            with self.subTest(text):
                self.assertIsNone(length_of(text))

    def test_times_of_day(self):
        for text, expected in (
            ("07:30", (7, 30)),
            ("07:30:00", (7, 30)),
            ("7.30", (7, 30)),
            ("7", (7, 0)),
            ("19 h", (19, 0)),
            ("12 am", (0, 0)),
            ("12:15 p.m.", (12, 15)),
            ("11PM", (23, 0)),
            ("19 Uhr", (19, 0)),
            ("6 o'clock", (6, 0)),
            ("Noon", (12, 0)),
        ):
            with self.subTest(text):
                self.assertEqual(time_of_day(text), expected)
        for text in ("24:00", "13 pm", "0 am", "7:60", "soon", "", "now()", "7 30", "7h30"):
            with self.subTest(text):
                self.assertIsNone(time_of_day(text))

    def test_days(self):
        friday = datetime.date(2026, 12, 25)
        for text, expected in (
            ("today", "2026-12-25"),
            ("Tomorrow", "2026-12-26"),
            ("the day after tomorrow", "2026-12-27"),
            ("in 3 days", "2026-12-28"),
            ("in a week", "2027-01-01"),
            ("on Tuesday", "2026-12-29"),
            ("next Fri.", "2026-12-25"),
            ("2027-01-12", "2027-01-12"),
            ("January 12", "2027-01-12"),
            ("Tuesday, January 12th", "2027-01-12"),
            ("on the 12th of January 2028", "2028-01-12"),
            ("Dec 24", "2027-12-24"),
            ("sept. 3", "2027-09-03"),
            ("February 29", "2028-02-29"),
        ):
            with self.subTest(text):
                self.assertEqual(str(day_of(text, friday)), expected)
        for text in (
            *("", "soon", "january", "ja 12", "12.01.", "1/12", "2027-13-01", "february 30"),
            *("in 5 minutes", "in 36 hours", "yesterday", "january 12 or 13", "12 12 2027"),
        ):
            with self.subTest(text):
                self.assertIsNone(day_of(text, friday))

    def test_days_and_times(self):
        now = datetime.datetime(2026, 12, 25, 8, 0)  # a Friday
        for text, day, at in (
            ("on Tuesday, January 12 at 10:30", "2027-01-12", (10, 30)),
            ("January 12th, 10:30 AM", "2027-01-12", (10, 30)),
            ("10:30 a.m. on the 12th of January", "2027-01-12", (10, 30)),
            ("Jan. 12 at 8", "2027-01-12", (8, 0)),
            ("2027-01-12T10:30", "2027-01-12", (10, 30)),
            ("Friday at 7 pm", "2026-12-25", (19, 0)),
            ("Friday at 7 am", "2027-01-01", (7, 0)),
            ("on Friday", "2027-01-01", None),
            ("tomorrow", "2026-12-26", None),
            ("at 19:30", "None", (19, 30)),
            ("at 8", "None", (8, 0)),
            ("Sunday at midnight", "2026-12-27", (0, 0)),
            ("next week", "2026-12-28", None),
            ("next month at 9", "2027-01-01", (9, 0)),
            ("on the weekend", "2026-12-26", None),
            ("in two weeks", "2027-01-08", None),
            # Parts of the day
            ("tonight at 8", "2026-12-25", (20, 0)),
            ("at 8 tonight", "2026-12-25", (20, 0)),
            ("tomorrow evening at 7", "2026-12-26", (19, 0)),
            ("tomorrow at 6:30 in the morning", "2026-12-26", (6, 30)),
            ("this afternoon at 3 pm", "2026-12-25", (15, 0)),
            ("8 in the evening", "None", (20, 0)),
            ("Saturday night at 9", "2026-12-26", (21, 0)),
            ("Saturday night at 1", "2026-12-27", (1, 0)),
            ("tonight at 12", "2026-12-26", (0, 0)),
            ("at 2 at night", "None", (2, 0)),
            ("this evening", "2026-12-25", (18, 0)),
            ("tomorrow morning", "2026-12-26", (8, 0)),
            ("in the morning", "None", (8, 0)),
            ("this morning", "2026-12-25", (10, 0)),
        ):
            with self.subTest(text):
                found = moment_of(text, now)
                self.assertEqual((str(found[0]), found[1]), (day, at))
        for hour, text, day, at in (
            (0, "tonight at 2", "2026-12-25", (2, 0)),
            (3, "tonight at 2", "2026-12-26", (2, 0)),
            (18, "this evening", "2026-12-25", (20, 0)),
            (23, "this evening", "2026-12-25", (18, 0)),  # over, and whoever asks has to say so
        ):
            with self.subTest(text, hour=hour):
                found = moment_of(text, now.replace(hour=hour, minute=30))
                self.assertEqual((str(found[0]), found[1]), (day, at))
        for text in (
            *("", "at", "soon", "90", "25:00", "Tuesday at 25:00", "Tuesday 10", "10:30 11:30"),
            *("12.01. 10:30", "12.01.2027 10:30", "1/12 at 8", "this week", "later tonight"),
            *("morning at 25:00", "every morning", "week"),
        ):
            with self.subTest(text):
                self.assertEqual(moment_of(text, now), (None, None))


class PhoneEvents(PhoneCase):
    def setUp(self):
        super().setUp()
        self.set("battery", {"percentage": 50, "status": "DISCHARGING", "plugged": "UNPLUGGED"})
        self.set("wifi", {"ssid": "Home", "ip": "192.168.1.5"})
        self.set("list", [])
        kinds = ["battery", "charging", "wifi", "notifications"]
        app = self.app(start=False)
        connector = phone.Phone(events=kinds)
        connector.every = 0.05  # nobody may choose so little
        self.seen = []
        app.events.listen(lambda event: self.seen.append((event.name, event.data)), "phone.*")
        app.connectors.plug("phone", connector)
        ready = mock.patch.object(phone._Notifications, "first", autospec=True)
        first = ready.start()
        self.addCleanup(ready.stop)
        first.side_effect = lambda look: setattr(look, "known", look.read())
        app.start()
        wait_until(lambda: first.called and app.connectors.status()["phone"]["state"] == "open")
        time.sleep(0.05)

    def next(self):
        wait_until(lambda: self.seen, what="an event")
        time.sleep(0.15)
        found, self.seen[:] = list(self.seen), []
        return found

    def test_battery(self):
        self.set("battery", {"percentage": 52, "status": "CHARGING", "plugged": "PLUGGED_AC"})
        self.assertEqual(self.next(), [("phone.charging", {"on": True, "percent": 52})])
        self.set("battery", {"percentage": 60, "status": "CHARGING", "plugged": "PLUGGED_AC"})
        self.assertEqual(self.next(), [("phone.battery", {"percent": 60, "charging": True})])

    def test_wifi(self):
        self.set("wifi", {"API_ERROR": "No current connection"})
        self.assertEqual(self.next(), [("phone.wifi", {"connected": False, "name": ""})])
        self.set("wifi", {"ssid": "<unknown ssid>", "ip": "192.168.1.5"})
        self.assertEqual(self.next(), [("phone.wifi", {"connected": True, "name": ""})])

    def test_notifications(self):
        ours = {"key": "2", "packageName": "com.termux.api", "title": "x", "content": "y"}
        chat = {"key": "1", "packageName": "org.chat", "title": "Anna", "content": "Hi"}
        self.set("list", [chat, ours])
        self.assertEqual(
            self.next(),
            [("phone.notification", {"app": "org.chat", "title": "Anna", "text": "Hi"})],
        )


class Apps(OwnerCase):
    def am(self, script):
        pretend_programs(self, am=script)

    def test_what_android_refuses(self):
        for script, problem in (
            (
                'echo "The Termux app requires the \\"Display over other apps\\" permission to '
                'start activities and services from background on Android >= 10." >&2; exit 1',
                "Allow it in the settings of the phone: Apps, Termux, Display over other apps",
            ),
            (
                'echo "Starting: Intent"; echo "Error: Activity not started, unable to resolve x"',
                "There is no app on this phone that can do this",
            ),
            (
                'echo "Error: Requires permission com.android.alarm.permission.SET_ALARM"',
                "Android does not allow this: Requires permission",
            ),
            ('echo "Error: something else"; exit 1', "^something else$"),
        ):
            with self.subTest(problem):
                self.am(script)
                with self.assertRaisesRegex(ToolError, problem):
                    apps.set_timer(60)

    def test_an_older_program(self):
        """It does not know the check. Then it has to work without."""
        self.am(
            'case "$*" in *--check*) echo "Error: Unknown option: $2" >&2; exit 1;; esac; '
            'echo "$@" > "$TMPDIR/am"'
        )
        apps.start("x.y.Z", extras={"a": "b c", "n": 5, "on": False})
        with open(os.path.join(os.environ["TMPDIR"], "am")) as file:
            self.assertEqual(
                file.read(), "start --user 0 -a x.y.Z --es a b c --ei n 5 --ez on false\n"
            )
        with (
            mock.patch.object(termux, "program", return_value=None),
            self.assertRaisesRegex(ToolError, "only possible on a phone with Termux"),
        ):
            apps.start("x")


class Programs(OwnerCase):
    def test_errors_that_look_like_success(self):
        for output, problem in (
            ("ERROR: no torch", "termux-torch: no torch"),
            ("Error while something", "termux-torch: while something"),
            ('{"error": "bad"}', "termux-torch: bad"),
        ):
            with self.subTest(output):
                pretend_programs(self, termux_torch=f"echo '{output}'")
                with self.assertRaisesRegex(ToolError, problem):
                    termux.do("termux-torch", "on")
        for output in ("", "{", "{}", "fine"):
            pretend_programs(self, termux_torch=f"echo '{output}'")
            termux.do("termux-torch", "on")
        pretend_programs(self, termux_torch='echo \'{"API_ERROR": "none"}\'')
        with self.assertRaisesRegex(ToolError, "termux-torch: none"):
            termux.ask("termux-torch")


if __name__ == "__main__":
    unittest.main()

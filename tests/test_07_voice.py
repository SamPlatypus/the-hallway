"""Stage 7: listening and speaking, with pretend programs of Termux:API."""

import os
import threading
import time
import unittest
from unittest import mock

from hallway.device import termux, voice
from hallway.errors import ToolError
from tests.support import ServerCase, in_thread, pretend_programs, wait_until


class Voices(ServerCase):
    def setUp(self):
        super().setUp()
        self.folder = pretend_programs(
            self,
            termux_dialog='echo \'{"code": 0, "text": " what time is it "}\'',
            termux_tts_speak='cat >> "$TMPDIR/spoken"; echo "|" >> "$TMPDIR/spoken"',
        )

    def spoken(self):
        try:
            with open(os.path.join(self.folder, "spoken"), encoding="utf-8") as file:
                return [sentence.strip() for sentence in file.read().split("|")[:-1]]
        except FileNotFoundError:
            return []

    def test_listening(self):
        self.assertTrue(voice.is_possible())
        self.assertEqual(voice.listen(), "what time is it")
        with mock.patch.object(termux, "program", return_value=None):
            self.assertFalse(voice.is_possible())
            with self.assertRaisesRegex(ToolError, "pkg install termux-api"):
                voice.listen()

    def test_speaking_sentence_by_sentence(self):
        """The first one is heard while the model still writes the others."""
        speaker = voice.Speaker()
        for piece in ("You have **3", "** apples. And", " 2.5 pears: "):
            speaker.say(piece)
        wait_until(lambda: len(self.spoken()) == 2)
        self.assertEqual(self.spoken(), ["You have 3 apples.", "And 2.5 pears:"])
        speaker.say("\n---\n* `red` ones\n* the end")
        speaker.finish()
        self.assertEqual(self.spoken()[2:], ["red ones", "the end"])

    def test_signs_that_nobody_wants_to_hear(self):
        for text, spoken in (
            ("## To *do*\n- [ ] call\n- [x] `water`", "To do\ncall\nx water"),
            ("[The page](https://example.com/a?b=1) says -5 or a - b", "The page says -5 or a - b"),
            ("---", ""),
        ):
            with self.subTest(text):
                self.assertEqual(voice.speakable(text), spoken)

    def test_silence(self):
        pretend_programs(self, termux_tts_speak="sleep 30")
        speaker = voice.Speaker()
        speaker.say("One. Two. Three. ")
        time.sleep(0.1)
        started = time.monotonic()
        speaker.stop()
        self.assertLess(time.monotonic() - started, 5)
        self.assertFalse(any(thread.name == "speaker" for thread in threading.enumerate()))

    def test_a_phone_that_cannot_speak(self):
        """That is said once, and not for every sentence."""
        folder = pretend_programs(
            self, termux_tts_speak='echo x >> "$TMPDIR/tried"; echo "no engine" >&2; exit 1'
        )
        speaker = voice.Speaker()
        speaker.say("One. Two. Three. ")
        with self.assertRaisesRegex(ToolError, "termux-tts-speak failed: no engine"):
            in_thread(speaker.finish)()
        self.assertEqual(os.path.getsize(os.path.join(folder, "tried")), 2)


if __name__ == "__main__":
    unittest.main()

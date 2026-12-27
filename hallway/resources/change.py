"""Change one line of a text, and nothing else.

Small models name a line the way people do: by some of its words, in small
letters, without the mark of the list. What they want to have there instead is
sometimes the whole new line, and sometimes only the part that is different.
Which one it is can be seen: whoever writes a whole line repeats what stays. So
nothing gets lost that the new text does not mention.
"""

from __future__ import annotations

import re

from ..errors import NotFound, ToolError
from ..kit.text import fold

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Sequence

#: The beginning of a line in a list: some room, a dot or a number, and a box. Some
#: models tick a box with a sign of their own.
_MARK = re.compile(
    r"([ \t]*)((?:[-*+•–]|\d+[.)])[ \t]+)?(\[[ \-]*[xX✓]?[ ]*\][ \t]*|[✓✔✅]\ufe0f?[ \t]*)?"
)
_TICK = re.compile(r"[xX✓✔✅]")
_BETWEEN_ITEMS = re.compile(r"([ \t]*[,;][ \t]*)")
_BETWEEN_SENTENCES = re.compile(r"((?<=[.!?])[ \t]+)")
_WORD = re.compile(r"\w+")
#: Words, and values such as 2.4 or 10:30.
_VALUE = re.compile(r"\w+(?:[.,:/-]\w+)*")
#: From here on in Unicode there are writing systems without spaces between words.
_NO_SPACES = "\u0e00"
#: How many of the words have to be the same to mean the same line.
_ENOUGH = 0.75
#: From how many words on a line can be recognized by them in a longer text.
_ENOUGH_WORDS = 3
#: What a word may have at its end and still be the same.
_MAX_ENDING = 3
_MIN_STEM = 4
#: How much of the rest a new text repeats if it is meant to replace the rest as well.
_MOST = 0.6
#: How much two texts have in common if one is a correction of the other.
_ALMOST = 0.6
_SHOWN = 160
_MAX_HINTS = 8


def change(text: str, line: str, new: str, label: str) -> tuple[str, str]:
    """Replace a line. Returns the whole new text, and what has happened.

    If there are several lines, there have to be as many new ones, or none. If no
    line is named, the new one is added at the end.
    """
    wanted = [each for each in line.splitlines() if each.strip()]
    if not wanted:
        return add(text, new, label)
    ending = _ending(text)
    lines = text.split(ending)
    places = [_find(lines, each, label) for each in wanted]
    texts = [each for each in new.splitlines() if each.strip()]
    stories = []
    if len(wanted) > 1 and texts and len(texts) != len(wanted):
        first, last = places[0], places[-1] + 1
        if places != list(range(first, last)):
            raise ToolError("These lines are not next to each other. Change one after the other.")
        stories.append(f'"{_short(" ".join(lines[first:last]))}" is now "{_short(new)}"')
        lines[first:last] = texts
    else:
        if len(wanted) == 1 or not texts:
            texts = [new] * len(wanted)
        gone = []
        for place, some, instead in zip(places, wanted, texts, strict=True):
            old = lines[place]
            changed = _changed(old, some, instead)
            if changed is None:
                gone.append(place)
                stories.append(f'"{_short(old)}" is deleted')
            elif changed != old:
                lines[place] = changed.replace("\r", "").replace("\n", ending)
                stories.append(f'"{_short(old)}" is now "{_short(changed)}"')
        lines = [each for place, each in enumerate(lines) if place not in gone]
    if not stories:
        raise ToolError(
            "That would change nothing. Write how the whole line shall be afterwards, "
            'or "" to delete it.'
        )
    return ending.join(lines), f"In {label}, " + ", and ".join(stories) + "."


def add(text: str, new: str, label: str) -> tuple[str, str]:
    """Put new lines below the others. Returns the whole new text, and what has happened.

    What is on a list already is not added again. A model that tries it often
    wants to delete it.
    """
    if not new.strip():
        raise ToolError("Say what to add.")
    ending = _ending(text)
    old = text.rstrip().split(ending) if text.strip() else []
    more = new.replace("\r", "").strip("\n").split("\n")
    last = old[-1] if old else ""
    # Some models write again what is there, and then more. Then this takes its place.
    if len(more) == 1 and _goes_on(_items(last), _items(more[0])):
        old[-1:] = [_with_mark(last, more[0])]
    elif _goes_on(old, more):
        old = more
    elif len(more) > 1 and any(_end_of_mark(each) or each.startswith("#") for each in more):
        old += more
    else:
        there = _entries(old)
        fresh = [each for each in more if not {_bare(item) for item in _items(each)} <= there]
        if not fresh:
            raise ToolError(
                f'"{_short(new)}" is in {label} already. change_line can change or delete it.'
            )
        for each in fresh:
            last = _with_mark(_new_mark(last), each)
            old.append(last)
        new = "\n".join(fresh)
    end = (text[len(text.rstrip()) :] if text.strip() else "") or ending
    return ending.join(old) + end, f'Added "{_short(new)}" to {label}.'


def _entries(lines: Sequence[str]) -> set[str]:
    """What stands on a list and is not done yet. In a diary, things may happen twice."""
    found: set[str] = set()
    for line in lines:
        items = _items(line)
        if (len(items) > 1 or _end_of_mark(line)) and not _TICK.search(line[: _end_of_mark(line)]):
            found.update(_bare(item) for item in items)
    return found


def _goes_on(old: Sequence[str], new: Sequence[str]) -> bool:
    """Whether new lines begin with all the old ones."""
    before = [_bare(line) for line in old if line.strip()]
    after = [_bare(line) for line in new if line.strip()]
    return 1 < len(before) < len(after) and after[: len(before)] == before


def _items(line: str) -> list[str]:
    return _BETWEEN_ITEMS.split(line[_end_of_mark(line) :])[::2]


def _ending(text: str) -> str:
    """In a file from Windows, every line ends with two characters."""
    return "\r\n" if 0 < text.count("\n") == text.count("\r\n") else "\n"


# -- which line is meant --------------------------------------------------


def _find(lines: Sequence[str], wanted: str, label: str) -> int:
    """The number of the line that is meant."""
    bare = [_bare(line) for line in lines]
    mine = _bare(wanted)
    if wanted in lines:
        return lines.index(wanted)
    if mine in bare and mine:
        return bare.index(mine)
    found = [i for i, line in enumerate(bare) if _place_of(mine, line)]
    if not found:
        shares = [_likeness(mine, line) for line in bare]
        best = max(shares)
        found = [i for i, share in enumerate(shares) if share == best >= _ENOUGH]
    if len(found) == 1:
        return found[0]
    if found:
        raise ToolError(
            f'Several lines of {label} are like "{_short(wanted)}". Write the whole line that is '
            f"meant:\n{_listed(lines, found)}"
        )
    raise NotFound(
        f'There is no line "{_short(wanted)}" in {label}. Use one of these lines:\n'
        + _listed(lines, _closest(bare, mine))
    )


def _likeness(wanted: str, line: str) -> float:
    """How much two lines have in common. "I have returned the books" means "return the books"."""
    words = _words(line)
    share = _share(_words(wanted), line)
    return max(share, _share(words, wanted)) if len(words) >= _ENOUGH_WORDS else share


def _closest(bare: Sequence[str], wanted: str) -> list[int]:
    """The lines that have rare words in common with what is wanted. Otherwise the first ones."""
    counts: dict[str, int] = {}
    for line in bare:
        for word in _words(line):
            counts[word] = counts.get(word, 0) + 1
    words = _words(wanted) & set(counts)
    scores = [sum(1 / counts[word] for word in words & _words(line)) for line in bare]
    filled = [i for i, line in enumerate(bare) if line]
    best = sorted(filled, key=lambda i: (-scores[i], i))[:_MAX_HINTS]
    return sorted(best if len(filled) <= _MAX_HINTS else [i for i in best if scores[i]] or best)


def _listed(lines: Sequence[str], places: Sequence[int]) -> str:
    return "\n".join(_short(lines[place]) for place in places[:_MAX_HINTS])


# -- which part of it is meant --------------------------------------------


def _changed(line: str, wanted: str, new: str) -> str | None:
    """The line afterwards, or None if nothing of it is left."""
    mark = _MARK.match(line)
    start = mark.end() if mark else 0
    body = line[start:]
    new = new.strip("\r\n")
    texts = [each for each in new.splitlines() if each.strip()]
    if len(texts) > 1 and _bare(wanted) in map(_bare, texts):
        return _with_more(line, wanted, texts)
    if new.strip() and not new[_end_of_mark(new) :].strip():
        return _with_mark(line, f"{new.rstrip()} {body}")  # only the box
    if _bare(wanted) == _bare(line):
        return _with_mark(line, new) if new.strip() else None
    items = _BETWEEN_ITEMS.split(body)
    same = [i for i in range(0, len(items), 2) if _bare(items[i]) == _bare(wanted)]
    if len(items) > 1 and same:
        rest = " ".join(items[: same[0]] + items[same[0] + 1 :])
        if not _repeats(new, rest):
            return _put(line[:start], items, same[0], same[0], new)
    parts = _BETWEEN_SENTENCES.split(body)
    first, last = _part_with(parts, wanted)
    if _repeats(new, " ".join(parts[:first] + parts[last + 1 :])):
        first, last = 0, len(parts) - 1
    unit = "".join(parts[first : last + 1])
    if new.strip():
        new = _in_place(unit, wanted, new)
    if not new.strip() and (first, last) == (0, len(parts) - 1):
        return None
    return _put(line[:start], parts, first, last, new)


def _with_more(line: str, wanted: str, texts: Sequence[str]) -> str:
    """A line that stays, and new ones around it."""
    place = [_bare(text) for text in texts].index(_bare(wanted))
    like = _MARK.match(texts[place])
    bullet = like.group(2) if like else None
    last = line
    lines = []
    for index, text in enumerate(texts):
        # They look like the line that stays, whatever the model believes that is.
        new = _with_mark(_new_mark(last), _without(bullet, text))
        last = line if index == place else new
        lines.append(last)
    return "\n".join(lines)


def _without(bullet: str | None, text: str) -> str:
    mark = _MARK.match(text)
    if mark is None or not bullet or mark.group(2) != bullet:
        return text
    return f"{mark.group(1)}{mark.group(3) or ''}{text[mark.end() :]}"


def _part_with(parts: Sequence[str], wanted: str) -> tuple[int, int]:
    """The fewest sentences that say what is wanted. Every other part is a space."""
    for size in range(1, len(parts) + 1, 2):
        for first in range(0, len(parts) - size + 1, 2):
            said = _bare("".join(parts[first : first + size]))
            if _place_of(_bare(wanted), said) or _share(_words(wanted), said) >= _ENOUGH:
                return first, first + size - 1
    return 0, len(parts) - 1


def _in_place(unit: str, wanted: str, new: str) -> str:
    """What a part of a line says afterwards, if ``new`` is perhaps only a few words of it."""
    bare = " ".join(wanted[_end_of_mark(wanted) :].split())
    words = r"\s+".join(re.escape(word) for word in bare.split())
    found = _spans(words, unit)
    if not found and _bare(new) == _bare(bare):
        # Not quite what stands there, but it stays the same. So this is about the box.
        return new[: _end_of_mark(new)] + unit
    if not found:
        return _with_difference(unit, bare, new)
    if len(found) != 1 or "\n" in new:
        return new
    start, end = found[0]
    before, after = unit[:start], unit[end:]
    if _repeats(new, f"{before} {after}"):
        return new
    mark, body = new[: _end_of_mark(new)], new[_end_of_mark(new) :].strip()
    again = _spans(words, body)
    if len(again) == 1:
        # The words are still there, so this says what shall stand around them.
        start, end = again[0]
        before = _side(before, body[:start], first=False)
        return mark + before + body[start:end] + _side(after, body[end:], first=True)
    if again or _place_of(_bare(bare), _bare(new)):
        return new
    if after[:1] in tuple(".,;:!?"):
        body = body.rstrip(".,;:!?")
    return mark + before + body + after


def _with_difference(unit: str, quoted: str, new: str) -> str:
    """Change what is different between a line as the model remembers it and the new one.

    "The front tyres need 2.4 bar" stands for "The tyres need 2.4 bar in front and
    2.6 behind". If it shall be 2.5 bar, only that number changes.
    """
    from difflib import SequenceMatcher  # it takes a while to load

    mark, body = new[: _end_of_mark(new)], new[_end_of_mark(new) :]
    before, after = list(_VALUE.finditer(quoted)), list(_VALUE.finditer(body))
    matcher = SequenceMatcher(
        None, [fold(word[0]) for word in before], [fold(word[0]) for word in after], autojunk=False
    )
    different = [part for part in matcher.get_opcodes() if part[0] != "equal"]
    if len(different) != 1 or different[0][0] != "replace" or matcher.ratio() < _ALMOST:
        return new
    _, first, last, start, end = different[0]
    words = r"\s+".join(re.escape(word[0]) for word in before[first:last])
    found = _spans(words, unit)
    if len(found) != 1:
        return new
    instead = body[after[start].start() : after[end - 1].end()]
    return mark + unit[: found[0][0]] + instead + unit[found[0][1] :]


def _spans(words: str, text: str) -> list[tuple[int, int]]:
    """Where a text contains these words, and not only as a part of others."""
    found = [match.span() for match in re.finditer(words, text, re.IGNORECASE)] if words else []
    return [span for span in found if not _is_in_a_word(text, *span)]


def _side(old: str, new: str, *, first: bool) -> str:
    """What stands on one side of some words that stay.

    ``first`` says whether that side begins at the words. What the new text leaves
    out stays as it was, such as the end of "call the dentist about Thursday", if
    "call the dentist" is ticked off.
    """
    before, after = _WORD.findall(fold(old)), _WORD.findall(fold(new))
    if not after and not new.strip(" .,;:!?"):
        return old
    if len(after) < len(before):
        nearest = before[: len(after)] if first else before[len(before) - len(after) :]
        if after and nearest == after:
            return old
    signs = [bool(text.strip()) and not text.strip()[0].isalnum() for text in (old, new)]
    common = set(before) & set(after) or all(re.search(r"\d", text) for text in (old, new))
    if not first or common or signs[0] == signs[1]:
        return new
    # "Miller" and ": 0171 555 0199", or "about Thursday" and "(done)"
    return new + old if signs[0] else old + new


def _put(mark: str, parts: list[str], first: int, last: int, new: str) -> str:
    """Put a new text in the place of some parts, or take them out."""
    if new.strip():
        parts = [*parts[:first], new if first == 0 else new.strip(), *parts[last + 1 :]]
    elif first:
        parts = parts[: first - 1] + parts[last + 1 :]  # with what stands before them
    else:
        parts = parts[last + 2 :]
    changed = "".join(parts)
    return _with_mark(mark, changed) if first == 0 else mark + changed


def _repeats(new: str, rest: str) -> bool:
    """Whether a new text says again what stands around the part that is meant."""
    words = _words(rest)
    return bool(words) and _share(words, new) >= _MOST


# -- small things ---------------------------------------------------------


def _bare(line: str) -> str:
    """A line without anything that a model likes to leave out."""
    return " ".join(fold(line[_end_of_mark(line) :]).split()).rstrip(" .,;:!")


def _end_of_mark(line: str) -> int:
    mark = _MARK.match(line)
    return mark.end() if mark else 0


def _words(text: str) -> set[str]:
    return set(_WORD.findall(fold(text)))


def _share(words: set[str], text: str) -> float:
    """How many of the words are in a text, perhaps with another ending."""
    there = _words(text)
    found = sum(word in there or any(_same_word(word, other) for other in there) for word in words)
    return found / len(words) if words else 0.0


def _same_word(one: str, other: str) -> bool:
    short, long = sorted((one, other), key=len)
    is_ending = len(short) >= _MIN_STEM and len(long) - len(short) <= _MAX_ENDING
    return is_ending and long.startswith(short) and not long[len(short) :].isdigit()


def _place_of(words: str, text: str) -> bool:
    """Whether a text contains these words, and not only as a part of others."""
    start = text.find(words) if words else -1
    while start >= 0:
        if not _is_in_a_word(text, start, start + len(words)):
            return True
        start = text.find(words, start + 1)
    return False


def _is_in_a_word(text: str, start: int, end: int) -> bool:
    """Whether it is only a part of another word, like the milk in buttermilk."""
    return any(
        0 < place < len(text)
        and all(side.isalnum() and side < _NO_SPACES for side in text[place - 1 : place + 1])
        for place in (start, end)
    )


def _new_mark(line: str) -> str:
    """The mark for one more line in the same list. It is still to do."""
    mark = re.sub(r"\[.*\]", "[ ]", line[: _end_of_mark(line)])
    return re.sub(r"\d+", lambda number: str(int(number.group()) + 1), mark)


def _with_mark(old: str, new: str) -> str:
    """A new line, with those parts of the mark of the old one that it leaves out."""
    before, after = _MARK.match(old), _MARK.match(new)
    if before is None or after is None:  # which cannot be, since every part is optional
        return new
    space, bullet, box = (
        mine or its or "" for mine, its in zip(after.groups(), before.groups(), strict=True)
    )
    if after.group(3) and (before.group(3) or "[" in box):
        box = "[x] " if _TICK.search(box) else "[ ] "
    return f"{space}{bullet}{box}{new[after.end() :]}"


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _SHOWN else text[: _SHOWN - 1] + "…"

"""The action items for the human: one JSON list in needs.json. The dashboard opens with the open items."""
import json
import re
from pathlib import Path

import state as S


class NeedsError(Exception):
    """needs.json cannot be read. The file stays as it is."""


def load(path):
    """Every item, open and done. A missing file is an empty list. A bad file is an error, never an empty list."""
    path = Path(path)
    if not path.exists():
        return []
    try:
        items = json.loads(path.read_text())
    except OSError as err:
        raise NeedsError(f"{path} cannot be read ({err}). Repair the file. No item was changed.") from None
    except ValueError as err:
        raise NeedsError(f"{path} is not valid JSON ({err}). Repair the file. No item was changed.") from None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise NeedsError(f"{path} must hold a JSON list of items. Repair the file. No item was changed.")
    return items


def read(path):
    """For the page: (items, error text). A bad file gives the error text, so the page can show it."""
    try:
        return load(path), None
    except NeedsError as err:
        return [], str(err)


def save(items, path):
    S.write_atomic(path, json.dumps(items, indent=1) + "\n")


def group_key(group):
    """An issue or PR number as an integer ("4101" and "#4101" are the number 4101). Other text stays text."""
    text = str(group).strip()
    number = re.fullmatch(r"#?([1-9][0-9]*)", text)
    return int(number.group(1)) if number else text


# the ISO forms that Python and the browser read in the same way: a date, hours and minutes, then an optional zone
CLOCK_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})?")


def clock_time(clock):
    """The deadline in seconds since 1970, if the clock is an ISO time. None for other text, and for a date with no time.
    A time with no zone is local time."""
    if not isinstance(clock, str) or not CLOCK_TIME.fullmatch(clock):
        return None
    try:
        return S.parse_iso(clock).timestamp()
    except (ValueError, OverflowError, OSError):    # not a real date, or a year that the system cannot count
        return None


def _next_id(items):
    nums = [int(i["id"][1:]) for i in items if str(i.get("id", ""))[:1] == "n" and str(i["id"])[1:].isdigit()]
    return f"n{max(nums, default=0) + 1}"


# The kinds of an item, in the order of the page. An item with no kind, or with another kind, is in the last section.
KINDS = (("design", "Design questions"), ("hands", "Only you can do"), (None, "Other items"))
KIND_NAMES = tuple(name for name, _ in KINDS if name)


def kind_of(item):
    kind = item.get("kind")
    return kind if kind in KIND_NAMES else None


def add(items, group, ask, now, title=None, rec=None, why=None, word=None, clock=None, links=(),
        kind=None, tldr=None, detail=None):
    """`tldr` is the one line of the closed row. `detail` is the long text of the open row, for example a text to send."""
    item = {"id": _next_id(items), "group": group_key(group), "group_title": title, "ask": ask,
            "recommendation": rec, "why": why, "word": word, "clock": clock, "links": list(links),
            "kind": kind, "tldr": tldr, "detail": detail,
            "status": "open", "opened": now, "closed": None, "note": None}
    items.append(item)
    return item


def change(items, item_id, fields):
    """Set fields of an open item. None if no open item has this id."""
    item = find(items, item_id)
    if not item or item.get("status") != "open":
        return None
    item.update(fields)
    return item


def find(items, item_id):
    return next((i for i in items if i.get("id") == item_id), None)


def done(items, item_id, now, note=None):
    """Close an open item. None if no open item has this id."""
    item = find(items, item_id)
    if not item or item.get("status") != "open":
        return None
    item.update(status="done", closed=now, note=note)
    return item


def drop(items, item_id):
    """Remove an item that was a mistake. False if no item has this id."""
    item = find(items, item_id)
    if not item:
        return False
    items.remove(item)
    return True


def _urgency(item):
    """Sort key: an item with a clock is first, and the earliest deadline is first. A text clock has no known time."""
    t = clock_time(item.get("clock"))
    return (not item.get("clock"), float("inf") if t is None else t)


def groups(items):
    """The open items as [(key, title, items)]. Groups with a clock are first: the earliest deadline, then the oldest
    item. The groups with no clock follow, the oldest item first. The items in a group have the same order."""
    found = {}
    for i in sorted((i for i in items if i.get("status") == "open"), key=lambda i: (_urgency(i), i.get("opened") or "")):
        found.setdefault(group_key(i.get("group", "")), []).append(i)
    ordered = sorted(found.items(), key=lambda kv: (_urgency(kv[1][0]), min(i.get("opened") or "" for i in kv[1])))
    return [(key, next((i["group_title"] for i in rows if i.get("group_title")), None), rows) for key, rows in ordered]


def sections(items):
    """The open items by kind, as [(kind, title, groups)] in the order of KINDS. A kind with no open item is left out."""
    titles = {key: title for key, title, _rows in groups(items)}      # a group has one title, also across two kinds
    out = []
    for kind, name in KINDS:
        found = [(key, titles[key], rows) for key, _title, rows in groups([i for i in items if kind_of(i) == kind])]
        if found:
            out.append((kind, name, found))
    return out

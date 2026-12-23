"""Every setting `.env.example` offers is one something reads, so none is a switch that does nothing."""

import re
from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_every_setting_in_the_template_is_read() -> None:
    template = (ROOT / ".env.example").read_text()
    offered = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", template, re.M))
    readers = [ROOT / "compose.yml", *(ROOT / "app").rglob("*.py")]
    source = "\n".join(p.read_text() for p in readers)

    # A Docker secret's `<NAME>_FILE` is read through its `<NAME>`.
    unread = {
        name
        for name in offered
        if not re.search(rf"\b({name}|{name.removesuffix('_FILE')})\b", source)
    }

    assert offered
    assert not unread

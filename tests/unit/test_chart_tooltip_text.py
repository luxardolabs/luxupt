"""The capture charts' tooltip is markup, so text from the Protect console is encoded before it joins it.

A camera's id is whatever the console sent. An administrator session can point LuxUPT at a console of
its own, so an id that is markup would run as script in the next administrator's browser.
"""

from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[2] / "app" / "static" / "js" / "capture-stats.js"
)


def test_the_tooltip_encodes_each_camera_name() -> None:
    script = SCRIPT.read_text()

    assert "var camName = echarts.format.encodeHTML(cam[0]" in script
    # the one place a camera's name is read
    assert script.count("cam[0]") == 1

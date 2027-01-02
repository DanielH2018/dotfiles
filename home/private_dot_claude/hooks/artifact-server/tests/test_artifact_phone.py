"""The artifact browser and a served report laid out at phone sizes in a real Chrome.

Each size is a frame of that size, because a frame's media queries read its own width and height.
Skipped where no Chrome is installed; a GitHub runner has one.
"""

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import artifact_server as srv
from _page_scripts import OUTLINE_JS

INSTALLED = [
    shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser")
]
BUNDLED = Path.home().glob(
    ".cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell"
)
CHROME = next((path for path in [*INSTALLED, *map(str, sorted(BUNDLED))] if path), None)

PHONES = ["360x740", "390x844", "430x932", "844x390", "932x430"]
DESKTOP = "1280x900"

ENTRY = {
    "title": "A-made-up-report-whose-name-has-no-space-to-break-the-line-at-anywhere",
    "summary": "",
    "name": "made-up-report-with-a-long-file-name-of-its-own_2026-01-01.html",
    "host": "daniel-box",
    "path": "made-up.html",
    "kind": "html",
    "url": "/a/daniel-box/made-up.html",
    "mtime": "2026-01-01T00:00:00+00:00",
    "size": 2048,
    "origin": "session",
    "starred": False,
}
INDEX = {
    "artifacts": [ENTRY],
    "kinds": ["html"],
    "hosts": ["daniel-box"],
    "generated": "",
    "star_writable": True,
    "trash_host": "daniel-box",
    "retention_days": 30,
}
WIDE_ROW = "".join(f"<td>column{n}-has-no-space-to-break-at</td>" for n in range(6))
REPORT = (
    "<!doctype html><html><head><title>Made up</title></head><body>"
    + "".join(
        f"<h2>Part {n}</h2><table><tr>{WIDE_ROW}</tr></table>"
        f"<p><code>{'a/long/path' * 12}</code></p>"
        for n in range(12)
    )
    + "</body></html>"
)

LIST_MEASURE = """
const shown = s => document.querySelector(s).getClientRects().length > 0;
const box = s => document.querySelector(s).getBoundingClientRect();
const before = shown("#facets #host");
document.getElementById("host").value = "daniel-box";
render();
if (shown("#filters")) document.getElementById("filters").click();
return {button: shown("#filters"), before, after: shown("#facets #host"),
  label: document.getElementById("filters").textContent,
  header: getComputedStyle(document.querySelector("header")).position,
  trashbox: shown("#trashbox"),
  star: box(".star").height, trash: box(".trash").height,
  apart: box(".trash").top - box(".star").bottom};
"""


def typed(name: str, kind: str, **extra) -> dict:
    """A made-up index entry of one file type."""
    return {**ENTRY, "title": name, "name": name, "path": name, "kind": kind, **extra}


TYPES_INDEX = {
    **INDEX,
    "kinds": ["html", "md", "txt"],
    "artifacts": [
        typed("plan.html", "html", text="apple banana"),
        typed("plan.md", "md", text="apple banana cherry", companion_html=True),
        typed("notes.md", "md", text="banana", starred=True),
        typed("log.txt", "txt", text="damson"),
        typed("old.md", "md", text="elder", trashed=True),
    ],
}
TYPES_MEASURE = """
const el = id => document.getElementById(id);
const see = () => ({files: [...document.querySelectorAll(".card h2")].map(h => h.textContent).sort(),
  hint: el("hint").getClientRects().length ? el("hinttext").textContent : ""});
const search = words => { el("q").value = words; render(); return see(); };
const only = id => { el(id).checked = true; render(); const seen = see(); el(id).checked = false; return seen; };
const got = {first: see(), choices: [...el("kind").options].map(o => o.textContent),
  label: el("filters").textContent,
  copy: search("apple"), both: search("banana"), copyOnly: search("cherry"), textOnly: search("damson")};
search("");
got.starred = only("starred");
got.trash = only("trashed");
search("damson");
el("alltypes").click();
got.clicked = see();
got.every = search("");
return got;
"""
REPORT_MEASURE = """
const contents = roots[0].querySelector("#toggle");
const moveTo = y => { scrollTo(0, y); dispatchEvent(new Event("scroll")); };
moveTo(400);
const down = contents.className;
moveTo(300);
const table = getComputedStyle(document.querySelector("table")).display;
document.querySelector("h2").click();
return {down, up: contents.className, table, pin: roots[1].host.style.display};
"""


def gui(index: dict) -> str:
    """The list page as the server sends it for `index`."""
    return srv.render_gui(index).decode()


def lay_out(
    page: str, measure: str, where: Path, index: dict = INDEX
) -> dict[str, dict]:
    """What `measure` returns in `page` at each size, and how far each size scrolls sideways."""
    prelude = f"""<script>const roots = [], attach = Element.prototype.attachShadow;
      Element.prototype.attachShadow = function (how) {{
        const root = attach.call(this, how); roots.push(root); return root; }};
      window.fetch = async () => ({{ok: true, json: async () => ({json.dumps(index)})}});</script>"""
    frames = []
    for size in [*PHONES, DESKTOP]:
        width, height = size.split("x")
        after = f"""<script>setTimeout(() => {{
          const root = document.documentElement;
          const sideways = root.scrollWidth - root.clientWidth;
          parent.done("{size}", {{sideways, ...(() => {{{measure}}})()}});
        }}, 200);</script></body>"""
        framed = page.replace("<head>", f"<head>{prelude}").replace("</body>", after)
        frames.append(
            f'<iframe width={width} height={height} srcdoc="{html.escape(framed)}"></iframe>'
        )
    host = where / "sizes.html"
    host.write_text(
        "<!doctype html><pre></pre><script>const all = {};"
        "window.done = (size, m) => { all[size] = m;"
        " document.querySelector('pre').textContent = JSON.stringify(all); };</script>"
        + "".join(frames)
    )
    assert CHROME
    out = subprocess.run(
        [CHROME, "--headless", "--no-sandbox", "--disable-gpu", "--dump-dom"]
        + [f"--user-data-dir={where / 'profile'}", "--virtual-time-budget=2000"]
        + [host.as_uri()],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    found = re.search(r"<pre>(\{.*?\})</pre>", out.stdout, re.S)
    assert found, out.stderr[-2000:]
    return json.loads(html.unescape(found.group(1)))


@pytest.mark.skipif(CHROME is None, reason="no Chrome is installed")
def test_a_phone_folds_the_filters_and_parts_the_star_from_the_trash(tmp_path):
    measured = lay_out(gui(INDEX), LIST_MEASURE, tmp_path)
    for size in PHONES:
        page = measured[size]
        assert page["sideways"] == 0 and page["header"] == "static"
        assert (page["button"], page["before"], page["after"]) == (True, False, True)
        assert page["label"] == "Filters (1)"
        assert min(page["star"], page["trash"]) >= 40 and page["apart"] > 0
    desktop = measured[DESKTOP]
    assert desktop["header"] == "sticky"
    assert (desktop["button"], desktop["before"]) == (False, True)
    assert desktop["trashbox"]


@pytest.mark.skipif(CHROME is None, reason="no Chrome is installed")
def test_a_desktop_shows_no_trash_checkbox_where_trash_is_off(tmp_path):
    measure = 'return {boxes: document.getElementById("trashbox").getClientRects().length};'
    off = {**INDEX, "trash_host": ""}
    assert lay_out(gui(off), measure, tmp_path, off)[DESKTOP]["boxes"] == 0


@pytest.mark.skipif(CHROME is None, reason="no Chrome is installed")
def test_the_list_opens_on_html_and_says_what_the_type_filter_hides(tmp_path):
    one = "1 more file of another type matches."
    measured = lay_out(gui(TYPES_INDEX), TYPES_MEASURE, tmp_path, TYPES_INDEX)
    for size in [*PHONES, DESKTOP]:
        page = measured[size]
        assert page["choices"] == ["All file types", "HTML", "Markdown", "Text"]
        assert page["label"] == "Filters"
        assert page["first"] == {"files": ["plan.html"], "hint": ""}
        # A Markdown copy of a page already in the list is not worth a hint.
        assert page["copy"] == {"files": ["plan.html"], "hint": ""}
        assert page["both"] == {"files": ["plan.html"], "hint": one}
        for hidden in ("copyOnly", "textOnly", "starred", "trash"):
            assert page[hidden] == {"files": [], "hint": one}, hidden
        assert page["clicked"] == {"files": ["log.txt"], "hint": ""}
        assert page["every"] == {
            "files": ["log.txt", "notes.md", "plan.html", "plan.md"],
            "hint": "",
        }


@pytest.mark.skipif(CHROME is None, reason="no Chrome is installed")
@pytest.mark.parametrize(
    ("pointer", "loaded"), [("mouse", [ENTRY["url"]]), ("touch", [])]
)
def test_a_report_loads_ahead_under_a_resting_mouse_but_not_under_a_finger(
    tmp_path, pointer, loaded
):
    over = f"""<script>document.querySelector(".card h2").dispatchEvent(
      new PointerEvent("pointerover", {{bubbles: true, pointerType: "{pointer}"}}));</script>"""
    page = gui(INDEX).replace("</body>", over + "</body>")
    measure = """return {ahead: [...document.querySelectorAll("link[rel=prefetch]")]
      .map(l => l.getAttribute("href").replace(/^file:\\/\\//, ""))};"""
    assert lay_out(page, measure, tmp_path)[DESKTOP]["ahead"] == loaded


@pytest.mark.skipif(CHROME is None, reason="no Chrome is installed")
def test_a_report_fits_a_phone_and_its_contents_button_leaves_the_text(tmp_path):
    served = srv.add_phone_head(REPORT.encode()).decode()
    page = served.replace("</body>", f"<script>{OUTLINE_JS}</script></body>")
    measured = lay_out(page, REPORT_MEASURE, tmp_path)
    for size in PHONES:
        page = measured[size]
        assert page["sideways"] == 0 and page["table"] == "block"
        assert (page["down"], page["up"]) == ("away", "")
        assert page["pin"] == "block"
    assert measured[DESKTOP]["table"] == "table"


@pytest.mark.skipif(CHROME is None, reason="no Chrome is installed")
def test_a_report_with_no_subsections_has_no_button_in_its_contents(tmp_path):
    measure = """
    const panel = roots[0].querySelector("nav");
    if (panel.hidden) roots[0].querySelector("#toggle").click();
    return {panel: panel.getClientRects().length,
      button: roots[0].querySelector(".all").getClientRects().length};
    """
    page = REPORT.replace("</body>", f"<script>{OUTLINE_JS}</script></body>")
    measured = lay_out(page, measure, tmp_path)
    for size in [*PHONES, DESKTOP]:
        assert (measured[size]["panel"], measured[size]["button"]) == (1, 0), size


class TestPhoneHead:
    """What a served report gains in its head: a viewport where it has none, and a style."""

    VIEWPORT = b'name="viewport"'

    def test_a_page_with_no_viewport_gains_one_before_its_own_styles(self):
        body = srv.add_phone_head(b'<html><HEAD lang="en"><style>x{}</style></HEAD>')
        assert body.index(self.VIEWPORT) < body.index(b"<style>x{}")

    @pytest.mark.parametrize("name", [b'name="viewport"', b"name=viewport"])
    def test_a_page_keeps_the_viewport_it_sets(self, name):
        page = b"<head><meta " + name + b' content="width=800"></head>'
        body = srv.add_phone_head(page)
        assert body.count(b"viewport") == 1 and body.endswith(page[len(b"<head>") :])

    def test_a_page_with_no_head_is_unchanged(self):
        page = b"<html><header>x</header><body>x</body></html>"
        assert srv.add_phone_head(page) == page

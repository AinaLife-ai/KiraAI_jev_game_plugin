"""WebUI <-> backend static contract checks.

Beyond schema-field consistency this verifies:
- every /api/plugin/... route the page calls exists in main.py (method+path)
- every DOM id the page's JS reads exists in the HTML
- every static API handler's route is reachable from the page
- JS syntax parses under node when node is installed
- basic HTML tag balance (no stray closing <div> like the v1.2 bug)
- config page includes deck import / bridge controls / all schema sections

Run: python3 tests/webui_contract_test.py
"""
from __future__ import annotations
import _bootstrap  # noqa: E402,F401

import re
import shutil
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "pages" / "web" / "index.html").read_text(encoding="utf-8")
MAIN = (ROOT / "main.py").read_text(encoding="utf-8")

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {detail}")


class TagChecker(HTMLParser):
    VOID = {"meta", "link", "input", "br", "hr", "img", "source", "area", "base", "col", "embed", "param", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.stack = []
        self.errors = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.VOID and tag not in ("script", "style"):
            self.stack.append(tag)
        elif tag in ("script", "style"):
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if not self.stack:
            self.errors.append(f"extra </{tag}>")
            return
        if self.stack[-1] == tag:
            self.stack.pop()
        else:
            self.errors.append(f"mismatched </{tag}> (open={self.stack[-3:]})")
            if tag in self.stack:
                while self.stack and self.stack[-1] != tag:
                    self.stack.pop()
                if self.stack:
                    self.stack.pop()


def main():
    # ---- backend routes --------------------------------------------------
    routes = set(re.findall(r'@register\.api\(method="(GET|POST)",\s*path="([^"]+)"', MAIN))
    expected_routes = {
        ("GET", "/status"), ("GET", "/config"), ("POST", "/config"), ("GET", "/providers"),
        ("POST", "/reconnect"), ("GET", "/ygo/decks"), ("POST", "/ygo/decks/import"),
        ("GET", "/ygo_bridge/status"), ("POST", "/ygo_bridge/install"),
        ("POST", "/ygo_bridge/start"), ("POST", "/ygo_bridge/stop"),
        ("GET", "/live/info"), ("GET", "/live/gba"), ("POST", "/live/gba/key"),
        ("POST", "/live/gba/shot"), ("GET", "/live/ygo"), ("POST", "/live/ygo/act"),
        ("POST", "/live/ygo/shot"),
    }
    check("all WebUI routes registered", expected_routes <= routes,
          str(sorted(expected_routes - routes)))

    # ---- frontend API calls ---------------------------------------------
    calls = set(re.findall(r'j\("(GET|POST)",\s*"([^"]+)"\s*[,)]', HTML))
    # dynamic: j("POST", "/ygo_bridge/" + op, {})
    calls |= {("POST", f"/ygo_bridge/{op}") for op in ("install", "start", "stop")
              if '"/ygo_bridge/" + op' in HTML or "'/ygo_bridge/' + op" in HTML}
    check("frontend calls all exist in backend", calls <= routes,
          str(sorted(calls - routes)))
    check("frontend uses every backend route", expected_routes <= calls,
          str(sorted(expected_routes - calls)))

    # ---- DOM ids ---------------------------------------------------------
    ids = set(re.findall(r'\bid="([^"]+)"', HTML))
    js_refs = set(re.findall(r'el\("([^"]+)"\)', HTML)) | set(re.findall(r'getElementById\("([^"]+)"\)', HTML))
    missing = js_refs - ids
    check("every JS-referenced DOM id exists", not missing, str(sorted(missing)))
    check("no duplicate DOM ids", len(re.findall(r'\bid="([^"]+)"', HTML)) == len(ids))

    # ---- HTML structure --------------------------------------------------
    tc = TagChecker()
    tc.feed(HTML)
    check("HTML tags balanced", not tc.errors and not tc.stack, "errors=%s unclosed=%s" % (tc.errors[:5], tc.stack))
    check("no leftover v1.2 stray closing div pattern", '<div class="grid">' in HTML and HTML.count("<div") == HTML.count("</div>"),
          f"{HTML.count('<div')} vs {HTML.count('</div>')}")

    # ---- JS syntax -------------------------------------------------------
    node = shutil.which("node")
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", HTML, re.S)
    check("one inline script block", len(scripts) == 1, str(len(scripts)))
    if node and scripts:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(scripts[0])
            tmp = f.name
        r = subprocess.run([node, "--check", tmp], capture_output=True, text=True)
        check("frontend JS syntax valid", r.returncode == 0, r.stderr[:300])
    else:
        print("  - skip JS syntax (node unavailable)")

    # ---- feature controls present ---------------------------------------
    for needle, label in [
        ('id="enabled_games"', "enabled games"),
        ('id="ygo_bridge_status"', "bridge status"),
        ('id="deck_ydk"', "deck textarea"),
        ('id="deck_path"', "deck file path"),
        ('id="deck_url"', "deck URL"),
        ('ydk_url: el("deck_url").value.trim()', "import sends ydk_url"),
        ('onclick="importDeck()"', "import button"),
        ('onclick="listDecks()"', "deck list button"),
        ('onclick="saveJev()"', "save jev button"),
        ('onclick="saveBridge()"', "save bridge button"),
        ('onclick="saveYgo()"', "save ygo button"),
        ('onclick="savePlaybook()"', "save playbook button"),
        ('onclick="rebind()"', "reconnect button"),
        ('id="auto_decisions"', "auto decisions toggle"),
        ('id="rom"', "pokemon ROM field"),
        ('id="ygo_server"', "ygo server field"),
    ]:
        check(f"control present: {label}", needle in HTML, needle)

    # ---- security: escape helper used -----------------------------------
    check("HTML escape helper defined", "function esc(v)" in HTML)
    check("engine status escaped", "esc(e.goal" in HTML and "esc(e.last_action" in HTML and "esc(e.error" in HTML)
    check("provider option escaped", "esc(p.name)" in HTML and "esc(p.id)" in HTML)

    print(f"\n== {PASS} passed, {FAIL} failed ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

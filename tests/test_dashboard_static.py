"""Static checks on the dashboard's own files: things a browser test would catch, cheaply.

The dashboard ships as plain HTML and JavaScript, so a renamed element id breaks a button
silently. These tests pin the ids the scripts depend on and the rules around sharing secrets.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "src" / "gorgona" / "api" / "static"
INDEX = (STATIC / "index.html").read_text(encoding="utf-8")
MANAGE = (STATIC / "manage.js").read_text(encoding="utf-8")
APP = (STATIC / "app.js").read_text(encoding="utf-8")

def test_every_element_manage_js_uses_exists() -> None:
    """A renamed or removed id would make its button silently dead."""
    used = set(re.findall(r'\$\("([\w-]+)"\)', MANAGE))
    missing = sorted(i for i in used if f'id="{i}"' not in INDEX)
    assert used and not missing, missing


def test_every_element_app_js_uses_exists() -> None:
    """The event list, the search box and the false-alarm button are all found by id."""
    used = set(re.findall(r'getElementById\("([\w-]+)"\)', APP))
    missing = sorted(i for i in used if f'id="{i}"' not in INDEX)
    assert {"f-q", "ev-search-hint", "m-actions", "supp-panel", "supp-list"} <= used
    assert not missing, missing


def test_a_typed_search_goes_to_the_search_endpoint() -> None:
    assert '(q?"/api/events/search?":"/api/events?")' in APP


def test_only_the_owner_is_offered_the_false_alarm_button() -> None:
    """A paired phone or the remote view gets a 403 here, and the button stays hidden."""
    assert 'await api("/api/suppressions"); OWNER=true;' in APP
    assert "if(!OWNER||!OBJECT_EVENTS.has(e.type))return;" in APP


def test_a_new_zone_is_no_longer_always_an_exclusion() -> None:
    """The dialog now offers watched zones; the old hard-coded kind:"ignore" must be gone."""
    assert '{kind:"ignore"}' not in MANAGE
    for control in ("zone-kind", "zone-person", "zone-vehicle", "zone-animal", "zone-sensitivity"):
        assert f'id="{control}"' in INDEX
    assert '<option value="include">' in INDEX


def test_the_alerts_tab_is_for_the_owner_and_keeps_credentials_out() -> None:
    assert 'data-tab="alerts"' in INDEX and 'id="tab-alerts"' in INDEX
    owner_only = '[data-tab="alerts"],#tab-phone .access-link-panel,#tab-phone .phone-more'
    assert f"if(!OWNER)document.querySelectorAll('{owner_only}')" in APP
    assert "token" not in INDEX[INDEX.index('id="tab-alerts"'):INDEX.index('id="tab-storage"')]
    assert 'dashboardRequest("/api/alerts","PATCH",patch)' in MANAGE


def test_problems_are_shown_on_every_tab() -> None:
    """The banner sits outside the tabs and is fed by the status poll every session runs."""
    assert INDEX.index('id="attn-banner"') < INDEX.index("<main>")
    assert "renderAttention(s.health);" in APP


def test_the_event_card_shows_each_object() -> None:
    assert "objectPhrase(o)" in APP and "e.metadata.objects" in APP


def test_a_visit_is_one_row_and_its_card_shows_the_route() -> None:
    """Somebody crossing three cameras: one row in the list and the feed, not three."""
    assert "list.append(...eventRows(s.events.slice(0,200)));" in APP
    assert "const rows=eventRows(result.events);" in APP
    assert "g.length>1?visitRow([...g].reverse())" in APP
    assert '<div class="k">Visit</div><div id="m-visit"></div>' in APP
    assert "renderVisit(e,kv);" in APP


def test_the_phone_tab_uses_named_access_links_without_qr_images() -> None:
    phone = INDEX[INDEX.index('<section id="tab-phone"'):]
    phone = phone[:phone.index("</section>")]
    before_more = phone[:phone.index("<details")]
    assert 'id="access-link-form"' in before_more
    assert 'id="access-link-name"' in before_more and 'id="access-link-copy"' in before_more
    assert 'id="access-link-url"' in before_more and 'readonly' in before_more
    links = before_more[before_more.index('class="panel cam-settings access-link-panel"'):]
    assert "<img" not in links and "QR code" not in links
    assert 'id="pair-qr"' in before_more and 'id="pair-confirm"' in before_more
    pair = (STATIC / "phone-pair.js").read_text(encoding="utf-8")
    assert "/api/phone-pair/" in pair and "/api/network/links" not in pair
    assert all(f'id="pair-{key}"' in INDEX for key in re.findall(r'el\("([a-z-]+)"\)', pair))


def test_access_links_never_share_the_master_token() -> None:
    """Only the one-time issued link is copied; no master credential is shared."""
    assert "phoneSettings.token" not in MANAGE
    assert 'dashboardRequest("/api/network/links","POST"' in MANAGE
    assert 'copyAccessLink(lastLink.url)' in MANAGE
    assert 'navigator.clipboard.writeText(lastLink.url)' in MANAGE
    assert '/api/network/qr' not in MANAGE and '/api/network/remote-qr' not in MANAGE


def test_administrator_link_is_an_explicit_unchecked_choice() -> None:
    assert 'id="access-link-owner"' in INDEX
    assert not re.search(r'id="access-link-owner"[^>]*\bchecked\b', INDEX)
    assert '$("access-link-owner").disabled=!phoneSettings.local||!phoneSettings.owner;' in MANAGE


def test_push_can_be_switched_on_through_the_internet() -> None:
    """The Phone tab holds the push switch; hidden from internet visitors, push was unreachable."""
    start = APP.index("if(access.view_only){")
    view_only = APP[start:APP.index("}else{", start)]
    assert '[data-tab="phone"]' not in view_only
    assert "#tab-phone .access-link-panel" in view_only and "#tab-phone .phone-more" in view_only
    assert 'id="push-panel"' in INDEX and 'id="push-nudge"' in INDEX
    assert "authReady.then(()=>pushNudge())" in MANAGE


def test_a_phone_already_subscribed_tells_the_monitor_again() -> None:
    assert MANAGE.count('dashboardRequest("/api/push/subscribe","POST",sub.toJSON())') == 3


def test_only_personal_link_codes_are_remembered_on_the_phone() -> None:
    """A typed-in owner token must not be left behind in the phone's storage."""
    assert "storeCode(paired)" in MANAGE
    # A typed code is kept only when the server confirms it was a paired-device code.
    assert "if(session.guest)storeCode(typed)" in MANAGE
    assert 'storeCode($("login-token")' not in MANAGE
    # The definition, a personal link, a typed pairing code, and forgetting a revoked one.
    assert MANAGE.count("storeCode(") == 4


def test_the_page_asks_for_a_manifest_that_can_carry_the_code() -> None:
    """A Home Screen app has its own storage: the code has to travel in its start URL."""
    assert '<link rel="manifest" id="app-manifest" href="/manifest.webmanifest"/>' in INDEX
    assert '"/manifest.webmanifest?code="+encodeURIComponent(paired)' in MANAGE
    # The address bar keeps the code until the app is installed, or there is nothing to save.
    assert "if(installedApp())history.replaceState" in MANAGE


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("script", ["app.js", "manage.js"])
def test_scripts_parse(script: str) -> None:
    result = subprocess.run(["node", "--check", str(STATIC / script)],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr




@pytest.mark.parametrize("element", ["hd-dialog", "hd-video", "hd-boxes", "hd-status", "hd-close",
                                     "hd-title", "hd-info"])
def test_hd_view_elements_exist(element: str) -> None:
    assert f'id="{element}"' in INDEX
    assert f'"{element}"' in APP, "the script uses every element of the HD view"


def test_a_tile_opens_the_hd_view_and_the_grid_pauses_meanwhile() -> None:
    assert "makeAction(wrap,()=>openHD(" in APP
    assert 'e.key==="Enter"||e.key===" "' in APP
    assert "?quality=hd" in APP
    assert "&&!hdOpen()" in APP, "grid video and pictures stop while HD covers them"


# ---------------------------------------------------------------------------------------
# welcome screen
# ---------------------------------------------------------------------------------------
WELCOME_LINES = [
    "Welcome to GORGONA One AI",
    "Intelligent 24/7 video surveillance",
    "Created by <strong>GORGONA One AI</strong>",
    "<strong>Alexey AAA Logistics LLC</strong> &middot; Florida, USA",
    "CEO <strong>Alexey A. Alexandrov</strong>",
]


@pytest.mark.parametrize("line", WELCOME_LINES)
def test_the_welcome_screen_carries_every_line(line: str) -> None:
    welcome = INDEX[INDEX.index('<div id="welcome"'):]
    assert line in welcome[:welcome.index("</div>\n")]


def test_the_welcome_screen_is_in_english_and_goes_away() -> None:
    welcome = INDEX[INDEX.index('<div id="welcome"'):]
    welcome = welcome[:welcome.index('<div class="topbar">')]
    cyrillic = "[" + chr(0x410) + "-" + chr(0x44F) + chr(0x401) + chr(0x451) + "]"
    assert not re.search(cyrillic, welcome), "the greeting is English throughout"
    assert 'id="welcome-enter"' in welcome
    assert "welcome-enter" in APP and "setTimeout(close,6000)" in APP


# ---------------------------------------------------------------------------------------
# notifications on an iPhone
# ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("tag", [
    '<link rel="apple-touch-icon"',
    '<meta name="apple-mobile-web-app-capable" content="yes"',
    '<meta name="apple-mobile-web-app-title"',
])
def test_the_page_can_be_installed_on_an_iphone(tag: str) -> None:
    """Safari only offers notifications to a web app on the Home Screen."""
    assert tag in INDEX


def test_an_iphone_in_safari_is_told_how_to_install_instead_of_unsupported() -> None:
    branch = MANAGE[MANAGE.index("if(appleMobile&&!installed){"):]
    branch = branch[:branch.index("}else{")]
    assert "statusEl.replaceChildren()" in branch
    assert branch.count("Safari") == 1, "the instructions name where to tap"
    assert len(re.findall(r'^\s+"\d\.', branch, re.M)) == 4, "four numbered steps"
    assert "navigator.standalone" in MANAGE, "a Home Screen app is recognised"


def test_the_worker_is_registered_for_the_whole_dashboard() -> None:
    assert 'register("/sw.js",{scope:"/"})' in MANAGE
    assert "old.scope.includes" in MANAGE, "workers from older builds are replaced"


def test_the_page_carries_no_inline_code_the_policy_would_block() -> None:
    """The CSP allows scripts and styles only from files, so none may sit in the markup."""
    assert "<style" not in INDEX
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", INDEX), "inline <script>"
    assert not re.search(r"\son[a-z]+\s*=", INDEX), "inline event handler"
    assert not re.search(r"\sstyle\s*=", INDEX), "style attribute"
    for name, source in (("app.js", APP), ("manage.js", MANAGE)):
        code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("//"))
        assert not re.search(r'\sstyle="', code), f"{name} writes a style attribute into markup"
        assert not re.search(r'\son[a-z]+="', code), f"{name} writes an inline handler into markup"
        assert "javascript:" not in code


def test_untrusted_event_fields_are_escaped_before_reaching_markup() -> None:
    """Names, zones and classes come from cameras and the network; they go through escapeHTML."""
    for field in ("e.object_class", "e.zone", "e.severity"):
        for line in APP.splitlines():
            if field in line and "innerHTML" in line:
                assert any(f"{fn}({field}" in line for fn in ("escapeHTML", "esc", "tok")), line
    assert "withToken" not in APP

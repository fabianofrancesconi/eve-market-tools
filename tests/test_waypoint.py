"""Set the in-game autopilot destination from the browser (Mining → Locations)."""
import importlib.util
import sys
import threading
from pathlib import Path

import pytest
import requests

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
import sso_core  # noqa: E402

_spec = importlib.util.spec_from_file_location("lp_web_waypoint", _ROOT / "lp-web.py")
lp_web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lp_web)

WP = sso_core.WAYPOINT_SCOPE
ONLINE = "esi-location.read_online.v1"


class _Resp:
    def __init__(self, status=204):
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"{self.status_code}")
            err.response = self
            raise err


class _Session:
    def __init__(self, status=204):
        self.calls, self.status = [], status

    def post(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params, headers))
        return _Resp(self.status)


def test_scope_is_requested():
    assert WP == "esi-ui.write_waypoint.v1"
    assert WP in sso_core.SCOPES


def test_set_waypoint_request():
    s = _Session()
    sso_core.set_waypoint("tok", 7, 30000142, s)
    url, params, headers = s.calls[0]
    assert url.endswith("/ui/autopilot/waypoint/")
    assert params == {"destination_id": 30000142, "clear_other_waypoints": "true",
                      "add_to_beginning": "false"}
    assert headers["Authorization"] == "Bearer tok"
    sso_core.set_waypoint("tok", 7, 30000142, s, clear_others=False)
    assert s.calls[1][1]["clear_other_waypoints"] == "false"


def test_set_waypoint_raises_on_error():
    with pytest.raises(requests.HTTPError):
        sso_core.set_waypoint("tok", 7, 1, _Session(403))


def _acct(chars):
    return type("A", (), {"lock": threading.Lock(), "active_char_id": chars[0]["character_id"],
                          "characters": {c["character_id"]: c for c in chars}})()


@pytest.fixture
def world(monkeypatch):
    """Three characters: Main (in game), Alt (offline), Old (logged in before
    the waypoint scope existed). Records every waypoint sent."""
    acct = _acct([
        {"character_id": 1, "name": "Main", "scopes": [WP, ONLINE]},
        {"character_id": 2, "name": "Alt", "scopes": [WP, ONLINE]},
        {"character_id": 3, "name": "Old", "scopes": [ONLINE]},
    ])
    online = {1: True, 2: False, 3: True}
    sent = []
    monkeypatch.setattr(lp_web, "require_account", lambda: acct)
    monkeypatch.setattr(lp_web, "_access_token", lambda a, cid: f"tok{cid}")
    monkeypatch.setattr(lp_web, "_PILOT_ONLINE", {})
    monkeypatch.setattr(lp_web.sso_core, "fetch_online",
                        lambda tok, cid, s: {"online": online[cid]})

    def setwp(tok, cid, dest, s, clear_others=True, add_to_beginning=False):
        sent.append((cid, dest, clear_others))
    monkeypatch.setattr(lp_web.sso_core, "set_waypoint", setwp)
    return type("W", (), {"acct": acct, "online": online, "sent": sent})


def test_pilots_list(world):
    ps = lp_web.do_ui_pilots({})["pilots"]
    assert [(p["name"], p["scope_ok"], p["online"]) for p in ps] == [
        ("Main", True, True), ("Alt", True, False), ("Old", False, None)]


def test_default_goes_to_everyone_in_game(world):
    world.online[2] = True
    out = lp_web.do_ui_waypoint({"destination_id": ["30000142"]})
    assert out["sent"] == ["Alt", "Main"] and out["warning"] is None
    assert sorted(world.sent) == [(1, 30000142, True), (2, 30000142, True)]


def test_default_skips_offline_and_unscoped(world):
    out = lp_web.do_ui_waypoint({"destination_id": ["30000142"]})
    assert out["sent"] == ["Main"]
    assert world.sent == [(1, 30000142, True)]


def test_pick_one_character(world):
    out = lp_web.do_ui_waypoint({"destination_id": ["5"], "pilot": ["1"], "add": ["1"]})
    assert out["sent"] == ["Main"] and out["added"] is True
    assert world.sent == [(1, 5, False)]                 # add = keep the other waypoints


def test_pick_offline_character_still_sends_with_warning(world):
    out = lp_web.do_ui_waypoint({"destination_id": ["5"], "pilot": ["2"]})
    assert out["sent"] == ["Alt"] and "doesn't look logged into EVE" in out["warning"]


def test_pick_character_without_scope(world):
    with pytest.raises(lp_web.LPError, match="Old can't take destinations"):
        lp_web.do_ui_waypoint({"destination_id": ["5"], "pilot": ["3"]})
    assert world.sent == []


def test_pick_unknown_character(world):
    with pytest.raises(lp_web.LPError, match="isn't on this account"):
        lp_web.do_ui_waypoint({"destination_id": ["5"], "pilot": ["99"]})


def test_nobody_in_game_with_several_characters(world):
    world.online[1] = False
    with pytest.raises(lp_web.LPError, match="Route for"):
        lp_web.do_ui_waypoint({"destination_id": ["5"]})


def test_single_character_offline_sends_with_warning(monkeypatch):
    acct = _acct([{"character_id": 1, "name": "Solo", "scopes": [WP, ONLINE]}])
    sent = []
    monkeypatch.setattr(lp_web, "require_account", lambda: acct)
    monkeypatch.setattr(lp_web, "_access_token", lambda a, cid: "tok")
    monkeypatch.setattr(lp_web, "_PILOT_ONLINE", {})
    monkeypatch.setattr(lp_web.sso_core, "fetch_online", lambda *a: {"online": False})
    monkeypatch.setattr(lp_web.sso_core, "set_waypoint", lambda *a, **k: sent.append(a[1]))
    out = lp_web.do_ui_waypoint({"destination_id": ["5"]})
    assert out["sent"] == ["Solo"] and out["warning"] and sent == [1]


def test_no_character_has_scope(monkeypatch):
    acct = _acct([{"character_id": 1, "name": "Old", "scopes": [ONLINE]}])
    monkeypatch.setattr(lp_web, "require_account", lambda: acct)
    with pytest.raises(lp_web.LPError, match="log in with EVE again"):
        lp_web.do_ui_waypoint({"destination_id": ["5"]})


def test_unknown_online_status_counts_as_not_in_game(world, monkeypatch):
    def boom(*a):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(lp_web.sso_core, "fetch_online", boom)
    ps = {p["name"]: p for p in lp_web.do_ui_pilots({})["pilots"]}
    assert ps["Main"]["online"] is None
    # A picked character is still sent to, with no false "offline" warning.
    out = lp_web.do_ui_waypoint({"destination_id": ["5"], "pilot": ["1"]})
    assert out["sent"] == ["Main"] and out["warning"] is None


def test_bad_destination(world):
    for q in ({}, {"destination_id": ["x"]}, {"destination_id": ["0"]}):
        with pytest.raises(lp_web.LPError, match="No destination"):
            lp_web.do_ui_waypoint(q)


def test_esi_failure_reports(world, monkeypatch):
    world.online[2] = True

    def setwp(tok, cid, dest, s, clear_others=True, add_to_beginning=False):
        if cid == 2:
            r = _Resp(502)
            r.raise_for_status()
    monkeypatch.setattr(lp_web.sso_core, "set_waypoint", setwp)
    out = lp_web.do_ui_waypoint({"destination_id": ["5"]})
    assert out["sent"] == ["Main"] and out["failed"] == [{"name": "Alt", "error": "502"}]
    monkeypatch.setattr(lp_web.sso_core, "set_waypoint",
                        lambda *a, **k: _Resp(502).raise_for_status())
    with pytest.raises(lp_web.LPError, match="didn't take the destination"):
        lp_web.do_ui_waypoint({"destination_id": ["5"]})


def test_online_check_is_cached(world, monkeypatch):
    calls = []
    monkeypatch.setattr(lp_web.sso_core, "fetch_online",
                        lambda tok, cid, s: calls.append(cid) or {"online": True})
    lp_web.do_ui_pilots({})
    lp_web.do_ui_pilots({})
    assert sorted(calls) == [1, 2]                       # once each; Old has no scope


def test_routes_registered():
    assert lp_web._GET_ROUTES["/api/ui/pilots"] is lp_web.do_ui_pilots
    assert lp_web._POST_ROUTES["/api/ui/waypoint"] is lp_web.do_ui_waypoint


def test_frontend_wiring():
    js = (_ROOT / "static" / "js" / "mining_sites.js").read_text(encoding="utf-8")
    for needle in ("function msiteSetDest", "function _msiteDestBtn", "function _msitePilotHtml",
                   '"/api/ui/waypoint"', 'id="msite-pilot"',
                   "Everyone in game", "msiteSetDest(dest, e.shiftKey)", '"pilot"]'):
        assert needle in js, needle
    # The button is handled before the clickable options row opens its resource.
    assert js.index('at(".msite-dest")') < js.index('const pick=at(".msite-pick")')
    # Every place gets one: hero card, options row, places row.
    assert js.count("_msiteDestBtn(r") >= 3



_NODE_HARNESS = """
const assert = require("node:assert/strict");
const handlers = {};
const body = {innerHTML:"", addEventListener:(n, fn)=>{ (handlers[n] ||= []).push(fn); }};
const $ = () => body;
const document = {querySelectorAll:()=>[], getElementById:()=>null};
const AUTH = {loggedIn:true};
const ACTIVE_TAB = "mine";
const authEsc = s => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll('"', "&quot;");
const fmtNum = String, fmtISK = String;
const posts = [], toasts = [];
let reply = {ok:true, sent:["Main"], failed:[], warning:null};
const fetch = (url, opts) => { posts.push({url, opts});
  return Promise.resolve({ok:true, json:()=>Promise.resolve(reply)}); };
const showToast = (m) => toasts.push(m);
const setTimeout = () => 0, clearTimeout = () => {};
"""

_NODE_CHECKS = """
const lvl = {level:"afk", score:5, label:"afk", reasons:["r"]};
const P = {system_id:30000144, name:"Perimeter", region:"The Forge", sec:1.0, space:"high", jumps:1,
  hs_jumps:1, danger:lvl, resources:[{name:"Veldspar", kind:"ore", need:"ore", source:"belt", isk_m3:10}]};
const pilots = [{character_id:1, name:"Main", scope_ok:true, online:true},
                {character_id:2, name:"Alt", scope_ok:true, online:false},
                {character_id:3, name:"Old", scope_ok:false, online:null}];
MINE.view = "sites"; MSITE.resource = ""; MSITE.danger = [];
MSITE.data = {rows:[P], resources:[], pace:{}, zkill:{pending:0}, levels:[], where:{}, how:{}, grades:{},
  fleet:[], fleet_known:false, jumps:5, origin:{name:"Jita"}, pilots};
renderMineSites();
let h = body.innerHTML;
// The picker: everyone in game by default, then each character with its state.
assert.match(h, /<select id="msite-pilot"><option value="">Everyone in game<\\/option>/);
assert.match(h, /value="1" >Main · in game</);
assert.match(h, /value="2" >Alt · offline</);
assert.match(h, /value="3" >Old \\(needs login\\)</);
assert.doesNotMatch(h, /msite-relogin/);           // someone can take destinations
// A button on the top pick and on its options row.
assert.match(h, /class="msite-act msite-dest" data-sys="30000144" data-name="Perimeter"[^>]*>Set destination</);
assert.match(h, /msite-act-sm msite-dest" data-sys="30000144"/);
// ...and on each place in the resource view.
MSITE.resource = "Veldspar"; MSITE.data = {...MSITE.data, resource:"Veldspar"};
renderMineSites();
assert.equal((body.innerHTML.match(/msite-dest" data-sys="30000144"/g)||[]).length, 2);

// Picking a character that needs a new login offers the login.
MSITE.pilot = "3"; renderMineSites();
assert.match(body.innerHTML, /id="msite-relogin"/);
assert.match(body.innerHTML, /value="3" selected>/);
// A saved pick of a character no longer on the account falls back to everyone.
MSITE.pilot = "99";
assert.equal(_msitePilot(), "");
MSITE.pilot = "2";
msiteApplyStored({pilot:"1"}); assert.equal(MSITE.pilot, "1");
msiteApplyStored({pilot:"x"}); assert.equal(MSITE.pilot, "1");

// Shift-click the button: it adds a waypoint for the picked character and
// doesn't open the row's resource.
let opened = false;
const btn = {dataset:{sys:"30000144", name:"Perimeter"}, disabled:false};
const target = {closest: sel => sel===".msite-dest" ? btn : (sel===".msite-pick" ? (opened=true, {}) : null)};
let stopped = false;
handlers.click.forEach(fn=>fn({target, shiftKey:true, preventDefault(){}, stopPropagation(){ stopped=true; }}));
assert.equal(opened, false); assert.equal(stopped, true);
await new Promise(r=>setImmediate(r));
assert.equal(posts.length, 1);
assert.equal(posts[0].url, "/api/ui/waypoint");
assert.deepEqual(JSON.parse(posts[0].opts.body), {destination_id:"30000144", pilot:"1", add:"1"});
assert.equal(toasts[0], "Waypoint added: Perimeter for Main");
assert.equal(btn.disabled, false);

// An error from the server is shown as is.
reply = {error:"Old can't take destinations yet"};
await msiteSetDest(btn, false);
assert.equal(toasts[1], "Old can't take destinations yet");

// Nobody has the new permission yet: a login prompt, no picker needed.
MSITE.data = {...MSITE.data, pilots:[{character_id:3, name:"Old", scope_ok:false, online:null}]};
MSITE.pilot = ""; renderMineSites();
assert.match(body.innerHTML, /Log in again to set destinations<\\/span>/);
assert.doesNotMatch(body.innerHTML, /id="msite-pilot"/);
"""


def test_locations_ui_in_node():
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    sources = "\n".join((_ROOT / "static" / "js" / n).read_text(encoding="utf-8")
                        for n in ("mining.js", "mining_sites.js"))
    script = _NODE_HARNESS + sources + "\n(async ()=>{\n" + _NODE_CHECKS + "\n})().catch(e=>{console.error(e); process.exit(1);});"
    r = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert r.returncode == 0, r.stderr

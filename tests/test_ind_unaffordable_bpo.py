"""
Planner filter "Hide unaffordable BPOs" (default ON): hide an item whose T1 BPO
you'd have to buy for more ISK than the Industry character's wallet holds. Owned
blueprints (you or an alt), T2 (invented, no BPO price) and favourites stay; with
no wallet loaded nothing is hidden.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_IND_JS = (_ROOT / "static" / "js" / "ind.js").read_text(encoding="utf-8")
_HTML = (_ROOT / "static" / "index.html").read_text(encoding="utf-8")
_INIT = (_ROOT / "static" / "js" / "init.js").read_text(encoding="utf-8")
_CHAR = (_ROOT / "static" / "js" / "char.js").read_text(encoding="utf-8")


def _extract_fn(src, name):
    start = src.index("function " + name + "(")
    depth, i = 0, src.index("{", start)
    while True:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1


def _node(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = (_extract_fn(_IND_JS, "indWallet") + "\n"
              + _extract_fn(_IND_JS, "indBpoUnaffordable") + "\n" + body)
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=20, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize("row,wallet,hidden", [
    ({"bp_price": 416.6e6}, 350e6, True),                      # can't afford → hide
    ({"bp_price": 50e6}, 350e6, False),                        # affordable
    ({"bp_price": 350e6}, 350e6, False),                       # exactly affordable
    ({"bp_price": 2e9, "owned_bp_me_te": True}, 350e6, False), # you own it
    ({"bp_price": 2e9, "other_owners": [{"name": "Alt"}]}, 350e6, False),  # alt owns it
    ({"bp_price": None, "requires_invention": True}, 1, False),  # T2: invented
    ({"bp_price": 2e9}, None, False),                          # wallet unknown
])
def test_predicate(row, wallet, hidden):
    assert _node(f"process.stdout.write(JSON.stringify(indBpoUnaffordable("
                 f"{json.dumps(row)}, {json.dumps(wallet)})));") is hidden


def test_wallet_is_the_industry_characters():
    got = _node("""
      const AUTH={loggedIn:true, activeCharId:1, data:{wallet:999,
        characters:[{character_id:1, wallet:10}, {character_id:2, wallet:350e6}]}};
      const assignedCharId=p=>2;
      const a=indWallet();
      AUTH.loggedIn=false; const b=indWallet();
      process.stdout.write(JSON.stringify([a,b]));""")
    assert got == [350e6, None]


def test_defaults_on_and_persists():
    assert 'id="ind-hideunaffordable" checked' in _HTML
    assert 'if(ind.hide_unaffordable==="0") $("#ind-hideunaffordable").checked=false;' in _INIT
    assert "setPref('ind.hide_unaffordable'" in _CHAR
    assert '$("#ind-hideunaffordable").addEventListener("change"' in _CHAR


def test_filter_spares_favourites_via_keep():
    i = _IND_JS.index('if($("#ind-hideunaffordable").checked)')
    assert "keep(r=>!indBpoUnaffordable(r, wallet))" in _IND_JS[i:i + 200]

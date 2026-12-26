"""Regression test for the planner panel's second cleaning window (issue #170).

Typing only a start (or end) time into an empty second window used to save the config
without that half-filled slot, and the websocket reply re-rendered the panel, wiping the
input and jumping the page to the top. The panel must now hold the half-filled slot
locally and only save once both times are set.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

PANEL = Path(__file__).parent.parent / "custom_components/tapo_rv30/frontend/tapo-planner-panel.js"

HARNESS = r"""
const fs = require("fs");
globalThis.HTMLElement = class {};
globalThis.customElements = { define() {} };
const src = fs.readFileSync(process.argv[2], "utf8").replace(/^\s*import .*$/gm, "");
const Panel = new Function(src + "; return TapoPlannerPanel;")();
const p = Object.create(Panel.prototype);
p._winDraft = {}; p._planDirty = false;
const sets = [];
p._set = (c) => { sets.push(c); return Promise.resolve({}); };
p._update = () => {};
const cfg = { windows: { weekdays: ["09:00", "17:00"], weekends: ["10:00", "16:00"] }, rooms: {}, occupancy_sources: {}, notify: {} };
const inputs = [];
const pane = { querySelectorAll: (sel) => (sel === "[data-win]" ? inputs : []), querySelector: () => null };
const mk = (w, i) => { const e = { dataset: { win: "weekdays", w: String(w), i: String(i) }, value: "" }; inputs.push(e); return e; };
const [s1, e1, s2, e2] = [mk(0, 0), mk(0, 1), mk(1, 0), mk(1, 1)];
p._wirePlanner(pane, { config: cfg, people: [] });
const out = {};
s2.value = "19:00"; s2.onchange(); out.afterStart = sets.length;
out.rendered = p._rows ? null : p._windowRows("weekdays", "L", "h", cfg.windows.weekdays).includes('value="19:00"');
e2.value = "21:00"; e2.onchange(); out.afterEnd = JSON.stringify(sets);
setTimeout(() => console.log(JSON.stringify(out)), 0);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_second_window_waits_for_both_times(tmp_path):
    h = tmp_path / "harness.js"
    h.write_text(HARNESS)
    res = subprocess.run(["node", str(h), str(PANEL)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert out["afterStart"] == 0, "half-filled second window must not be saved"
    assert out["rendered"] is True, "typed start time must survive a re-render"
    assert json.loads(out["afterEnd"]) == [
        {"windows": {"weekdays": [["09:00", "17:00"], ["19:00", "21:00"]]}}
    ]

"""Exercise the shipped JS in a small browser-independent DOM adapter."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from gorgona.core.types import EventType

STATIC = Path(__file__).resolve().parents[1] / "src/gorgona/api/static"


def test_all_event_types_and_recording_indicator():
    script = (STATIC / "app.js").read_text("utf-8")
    kinds = json.loads(script.split("const EVENT_TYPES = ")[1].split(";")[0])
    assert set(kinds) == {t.value for t in EventType}
    node = shutil.which("node")
    if not node:
        pytest.skip("node required to exercise the DOM adapter")
    status = script[script.index("async function pollStatus"):script.index("function fmtDur")]
    subprocess.run([node, "-e", """
const assert=require("node:assert/strict");
let state={}, dots={}, label={};
const document={getElementById:id=>id==="rec-label"?label:{}};
const api=async()=>{ if(!state)throw Error();return state; };
const setDot=(k,v)=>dots[k]=v, fmtDur=()=>"",renderCams=()=>{},renderAttention=()=>{};
""" + status + """
(async()=>{
 state={cameras:[]};await pollStatus();assert.notEqual(dots["d-rec"],"ok");
 state={cameras:[{state:"streaming",last_frame_age:0.2,recording:false}]};
 await pollStatus();assert.notEqual(dots["d-rec"],"ok");
 state.cameras[0].recording=true;await pollStatus();assert.equal(dots["d-rec"],"ok");
 state.health={components:[{name:"storage:events",status:"down"}]};
 await pollStatus();assert.notEqual(dots["d-rec"],"ok");
 delete state.health;
 state.cameras[0].last_frame_age=32;await pollStatus();assert.notEqual(dots["d-rec"],"ok");
 state=null;await pollStatus();assert.equal(dots["d-rec"],"crit");
})().catch(e=>{console.error(e);process.exitCode=1});
"""], check=True, timeout=10)


def test_feed_refreshes_updated_event_and_empty_history_controls():
    node = shutil.which("node")
    if not node:
        pytest.skip("node required to exercise the DOM adapter")
    script = (STATIC / "app.js").read_text("utf-8")
    live = script[script.index("function startSSE"):script.index("// ---- init")]
    start = script.index("async function loadEvents")
    history = script[start:script.index("\n}", start)+2]
    subprocess.run([node, "-e", """
const assert=require("node:assert/strict");
let events=[{event_id:"one",status:"active"}],next,eventsOffset=0,eventsRequest=0,
  suppressions=0,corrections=0,replacements=0,rows=[];
const feed={replaceChildren(...values){replacements++;rows=values;}};
const controls={value:"",classList:{contains:()=>true},append:()=>{}};
const document={getElementById:id=>id==="live-feed"?feed:controls};
const api=async()=>({events}),eventRows=ev=>ev.map(it=>it.status);
const refreshSuppressions=()=>suppressions++,refreshCorrectionQueue=()=>corrections++;
const setTimeout=cb=>next=cb,el=()=>({}),searchHint=()=>{};
""" + live + history + """
(async()=>{
 startSSE();await new Promise(setImmediate);assert.deepEqual(rows,["active"]);
 events[0].status="closed";await next();assert.deepEqual(rows,["closed"]);
 await next();assert.equal(replacements,2);
 events=[];await next();assert.equal(rows[0].textContent,"No recent events.");
 await loadEvents();assert.equal(suppressions,1);assert.equal(corrections,1);
 assert.match(controls.innerHTML,/No events/);
})().catch(e=>{console.error(e);process.exitCode=1});
"""], check=True, timeout=10)

// Execute the actual page callbacks with controlled network ordering and no live credentials.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";

const script = readFileSync(new URL("../feed/feed.js",import.meta.url),"utf8")
  .replace('import { createClient } from "@supabase/supabase-js";', "");
const flush = () => new Promise((resolve) => setImmediate(resolve));
test("feed and archive disclose optional routes without promising on-device-only storage", () => {
  const feed = readFileSync(new URL("../public/index.html", import.meta.url), "utf8");
  const privacy = readFileSync(new URL("../../../site/google-drive/privacy.html", import.meta.url), "utf8");
  const archive = readFileSync(new URL("../../drive-archive-site/worker.js", import.meta.url), "utf8");
  assert.match(feed, /Optional Google Drive/);
  assert.match(feed, /consent,[\s\S]*review crops/);
  assert.doesNotMatch(feed, /recordings stay at home/);
  assert.match(archive,/Consented corrections/);
  assert.match(privacy,/С согласия владельца/);
});
const row = (id, rev, site = "A", extra = {}) => ({
  site_id: site, node_id: "12345678-1234-4321-8000-123456789abc", event_id:id,
  revision:rev, camera_id:"gate", started_wall_ms: 1700000000000+rev, type:"person_detected",
  deleted:false, ...extra,
});

async function page() {
  const controls = new Map();
  const element = () => ({ hidden:false, value:"", checked:false, textContent:"",
    replaceChildren(...nodes) {this.children=nodes;}, append(...nodes) {this.children=nodes;} });
  const get = (name) => {
    if (!controls.has(name)) controls.set(name,element());
    return controls.get(name);
  };
  const channels = [], queries = [], timers = [];
  const p = {get, channels, queries, timers, data: [], sites:["A"], nodes:[], gate:null};
  const sb = {
    auth: {onAuthStateChange(fn){p.notify=fn;}, signInWithOtp(){return p.otp;}},
    from(table){
      const query={table,filters:[],orders:[],eq(...args){this.filters.push(args);return this;},
        in(...args){this.filters.push(args);return this;},select(){return this;},
        order(k){this.orders.push(k);return this;},or(value){this.cursor=value;return this;},
        limit(n){this.n=n;return this;},
        then(resolve,reject){
          queries.push(this);
          if (p.delay?.table === table) {
            const pending = p.delay.promise;
            p.delay = null;
            return pending.then(resolve, reject);
          }
          if(table==="gorgona_sites") return resolve({data:p.sites.map(site_id=>({site_id,name:site_id}))});
          if(table==="gorgona_cameras") return resolve({data:[{camera_id:"gate"}]});
          if(table==="gorgona_nodes") return resolve({data:p.nodes});
          if(p.gate){const wait=p.gate; p.gate=null;return wait.then(resolve,reject);}
          const filtered=p.data.filter(r=>this.filters.every(([key,val])=>
            Array.isArray(val)?val.includes(r[key]):val===r[key]));
          return resolve({data:filtered.slice(0,this.n)});
        }};
      return query;
    },
    channel(){
      const ch={on(t,f,cb){this.event=cb;return this;},subscribe(cb){this.status=cb;return this;},
        unsubscribe(){this.closed=true;}};
      channels.push(ch);return ch;
    },
    removeChannel(ch){ch.unsubscribe();},
  };
  const ctx={fetch:async()=>({ok:true,json:async()=>({})}),createClient:()=>sb,
    location: {origin:"https://example.org",pathname:"/"},
    document:{getElementById:get,addEventListener(){},createElement:element},
    setInterval(fn){timers.push(fn);return timers.length;},clearInterval(){},
    setTimeout,clearTimeout,Option:class{constructor(label,value){this.value=value;this.label=label;}}};
  runInNewContext(script+"\nglobalThis.current = state;",ctx);
  p.state=ctx.current;
  await flush();
  p.login=async(id)=>{p.notify("SIGNED_IN",{user:{id,email:id+"@example.org"}});await flush();};
  return p;
}

for(const signout of [false,true])test("session change clears old data and callbacks, signout="+signout,async()=>{
  const p=await page();
  let finish;
  p.gate=new Promise(r=>{finish=r;});
  await p.login("A");
  const old=p.channels[0];
  p.get("threats").checked=true;
  if(signout)p.notify("SIGNED_OUT",null);
  p.sites=["B"]; p.data=[row("eventnew",2,"B")];
  await p.login("B");
  old.event({new:row("obsolete",9,"B")});
  old.status("CLOSED");
  finish({data:[row("eventold",1)]});
  await flush();
  assert.equal(p.state.site,"B");
  assert.equal(p.get("threats").checked,false);
  assert.equal(p.channels.filter(c=>!c.closed).length,1);
  assert.deepEqual([...p.state.events.values()].map(r=>r.event_id),["eventnew"]);
  assert.equal(p.get("who-email").textContent,"B@example.org");
});

test("a delayed sign-in notification cannot reopen the previous code form", async () => {
  const p = await page();
  let finish;
  p.otp = new Promise(resolve => { finish = resolve; });
  p.get("email").value = "a@example.org";
  const signIn = p.get("signin-form").onsubmit({preventDefault() {}});
  await p.login("B");
  finish({ error: null });
  await signIn;
  assert.equal(p.get("code-form").hidden, true);
  assert.equal(p.get("signin-note").textContent, "");
});

for (const [table, data] of [
  ["gorgona_sites", [{site_id:"A", name:"stale"}]],
  ["gorgona_nodes", [{name:"stale"}]],
  ["gorgona_cameras", [{camera_id:"stale"}]],
]) {
  test("replacing a session discards delayed " + table, async () => {
    const p = await page();
    let finish;
    p.delay = { table, promise:new Promise(resolve => { finish = resolve; }) };
    await p.login("A");
    p.sites = ["B"];
    p.nodes = [{name:"current"}];
    await p.login("B");
    finish({ data });
    await flush();
    assert.equal(p.state.site, "B");
    assert.equal(p.channels.filter(c => !c.closed).length, 1);
    assert.match(p.get("node").textContent, /current/);
    assert.ok(!p.get("camera").children.some(option => option.value === "stale"));
  });
}

test("switching sites fences delayed reads and clears camera filters", async () => {
  const p = await page();
  p.sites = ["A", "B"];
  p.data = [row("new-site", 1, "B")];
  let finish;
  p.gate = new Promise(resolve => { finish = resolve; });
  await p.login("A");
  p.get("site").value = "B";
  p.get("site").onchange();
  await flush();
  finish({ data:[row("old-site", 4)] });
  await flush();
  assert.deepEqual([...p.state.events.values()].map(r => r.event_id), ["new-site"]);
  assert.equal(p.get("camera").value, "");
});

test("delivery overlapping a snapshot and a late revision cannot reverse deletion", async()=>{
  const p=await page();
  let finish;
  p.gate=new Promise(r=>{finish=r;});
  await p.login("A");
  const send=(r)=>p.channels[0].event({new:r});
  send(row("eventlive",5));
  send(row("eventold",4,"A",{deleted:true}));
  finish({data:[row("eventold",3)]});
  await flush();
  send(row("eventold",3));
  assert.deepEqual([...p.state.events.values()].map(r=>r.event_id),["eventlive"]);
  const before=p.queries.length;
  p.data=[row("eventlive",5)];
  p.channels[0].status("SUBSCRIBED"); await flush();
  assert.ok(p.queries.length>before);
});

test("filter precedes pagination, history has a stable cursor and nodes update independently", async()=>{
  const p=await page();
  p.data=Array.from({length:100},(_,i)=>row("ordinary"+i,300-i));
  p.data.push(row("critical",1,"A",{threat_level:"critical"}));
  p.nodes=[{name:"N1",last_seen_at:null},{name:"N2",last_seen_at:null}];
  await p.login("A");
  assert.equal(p.state.events.size,100);
  assert.match(p.get("node").textContent,/N1.*N2/s);
  assert.equal(p.get("older").hidden,false);
  p.get("older").onclick();await flush();
  const q=p.queries.filter(q=>q.table==="gorgona_events").at(-1);
  assert.ok(q.cursor.includes("ordinary99"));
  assert.deepEqual(q.orders,["started_wall_ms","node_id","event_id"]);
  p.get("threats").checked=true;p.get("threats").onchange();await flush();
  assert.deepEqual([...p.state.events.values()].map(r=>r.event_id),["critical"]);
  p.nodes=[{name:"fresh",last_seen_at:new Date().toISOString()}];
  p.timers.at(-1)();await flush();
  assert.match(p.get("node").textContent,/fresh/);
  for(let i=0;i<1000;i++)p.channels[0].event({new:row("updated"+i,i+1,"A",{threat_level:"critical"})});
  assert.ok(p.state.events.size<=100);
  assert.ok(p.state.revisions.size <= 400);
});

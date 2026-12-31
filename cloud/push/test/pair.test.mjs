import test from "node:test";
import assert from "node:assert/strict";
import handler, { Packet } from "../worker.js";
const origin = "https://pair.example";
const path = origin+"/v1/"+"a".repeat(64);
const post = (size,from=origin) => new Request(path,{method:"POST",body:new Uint8Array(size),
  headers:{origin:from,"content-type":"application/octet-stream","content-length":String(size)}});
test("bound the anonymous mailbox, reject cross-origin and oversized writes",async()=>{
  for (const [req,status] of [[post(128,"https://else.example"),403],[post(8193),413],
    [post(12),413],[new Request(origin+"/v1/bad"),404],[new Request(path+"?x=1"),404],
    [new Request(path,{method:"DELETE"}),405]]) {
    assert.equal((await handler.fetch(req,{})).status,status);
  }
  assert.equal((await handler.fetch(post(200),{LIMIT:{limit:async()=>({success:false})}})).status,429);
});
test("one sealed packet, no overwrite, strict expiry and alarm deletion",async()=>{
  const storage=new Map();
  storage.setAlarm=t=>storage.alarm=t;
  storage.put=storage.set;
  storage.deleteAll=()=>storage.clear();
  const box=new Packet({storage,blockConcurrencyWhile:fn=>fn()});
  const env={LIMIT:{limit:async()=>({success:true})},PACKETS:{idFromName:x=>x,get:()=>box}};
  const send=req=>handler.fetch(req,env);
  assert.equal((await send(new Request(path))).status,204);
  assert.equal((await send(post(350))).status,201);
  assert.ok(storage.alarm>Date.now());
  assert.equal((await send(post(352))).status,409);
  const response=await send(new Request(path));
  assert.equal(response.headers.get("cache-control"),"no-store");
  assert.equal((await response.arrayBuffer()).byteLength,350);
  storage.get("packet").expires=Date.now()-1;
  assert.equal((await send(new Request(path))).status,204);
  await box.alarm();
  assert.equal(storage.size,0);
});

import test from "node:test";
import assert from "node:assert/strict";
import worker, {Packet} from "../worker.js";

test("live accepts only bound, origin-checked WebSocket routes",async()=>{
  const origin="https://example.test";
  const path=origin+"/live/phone/"+"c".repeat(64);
  const ws={upgrade:"websocket",origin};
  const env={LIMIT:{limit:()=>({success:false})}};
  for (const [url,headers,expected] of [[path,{},426],[path,{...ws,origin:"https://else.test"},403],
    [path+"?x=1",ws,404],[path.replace("/phone/","/pc/"),ws,403],[path,ws,429]]) {
    assert.equal((await worker.fetch(new Request(url,{headers}),env)).status,expected);
  }
});

test("unregistered channels, invalid role tokens and expired grants fail closed",async()=>{
  const storage=new Map();
  const box=new Packet({storage});
  const token="b".repeat(64);
  assert.equal((await box.join("pc",token)).status,403);
  const digest=await crypto.subtle.digest("SHA-256",new TextEncoder().encode(token));
  const hash=Buffer.from(digest).toString("hex");
  storage.set("access",{pc:hash,phone:"a".repeat(64),expires:Date.now()+5000});
  assert.equal((await box.join("phone",token)).status,403);
  storage.get("access").expires=Date.now()-1;
  assert.equal((await box.join("pc",token)).status,403);
});

test("live sends a single bounded reply per request and drops unsolicited frames",()=>{
  function endpoint(role){
    let state={role,since:Date.now(),count:0,pending:false};
    return {readyState:1,received:[],send(data){this.received.push(data);},
      close(){this.readyState=3;},deserializeAttachment:()=>({...state}),serializeAttachment:s=>{state=s;}};
  }
  const pc=endpoint("pc"),phone=endpoint("phone");
  const channel=new Packet({getWebSockets:tag=>tag==="pc"?[pc]:[phone]});
  const frame=new ArrayBuffer(16000);
  channel.webSocketMessage(pc,frame);
  assert.equal(phone.received.length,0);
  channel.webSocketMessage(phone,new ArrayBuffer(64));
  assert.equal(pc.received.length,1);
  channel.webSocketMessage(pc,frame);
  channel.webSocketMessage(pc,frame);
  assert.deepEqual(phone.received,[frame]);
  channel.webSocketMessage(phone,new ArrayBuffer(541));
  assert.equal(phone.readyState,3);
  assert.equal(pc.received.length,1);
});

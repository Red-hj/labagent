"use strict";
const assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm");
const nodes = new Map();
class Node {
  constructor(id) { this.id=id; this.open=false; this.handlers={}; this.dataset={}; this.attributes={}; this.textContent=""; }
  addEventListener(name, handler) { this.handlers[name]=handler; }
  setAttribute(name,value) { this.attributes[name]=value; }
  showModal() { this.open=true; }
  close() { this.open=false; this.handlers.close?.(); }
  matches(selector) { return selector === ":popover-open" && Boolean(this.popped); }
  togglePopover(open) { this.popped=open; this.handlers.toggle?.({newState:open ? "open" : "closed"}); }
  hidePopover() { if (this.popped) this.togglePopover(false); }
  replaceChildren(...children) { this.children=children; }
  focus() { this.focused=true; }
  click() { this.handlers.click?.(); }
}
const node=id => {if (!nodes.has(id)) nodes.set(id,new Node(id)); return nodes.get(id);};
let mounted=null, listener=null, loads=0, resets=0, contexts=0, refreshes=0, backgroundLoads=0;
let state={bridge:null};
const controller={getSnapshot:() => state, subscribe:fn => {listener=fn;},
  loadTools:async background => {if(background) backgroundLoads++; else loads++;}, refreshBusy:() => {refreshes++;},
  resetContext:() => {contexts++;}, reset:() => {resets++;state={bridge:null};listener();}};
let signedIn=false;
const timers=new Map(), events={};
const document={getElementById:node,createElement:tag => new Node(tag),visibilityState:"visible",
  addEventListener:(name,handler) => {events[name]=handler;}};
const context={document,setTimeout:(run, delay) => {const id=Symbol();timers.set(id,{run,delay});return id;},
  clearTimeout:id => timers.delete(id),window:{
  LabPersonal:{signedIn:() => signedIn},LabConversation:{mountLabConnection:(element,options) => {mounted=options;return controller;}}}};
vm.runInNewContext(fs.readFileSync("web/devices.js","utf8"),context);
const devices=context.window.LabDevices, asked=[];
let active=false, watchRequests=[];
devices.init({api:async (path, data) => {
  watchRequests.push(path);
  if (path === "/api/classroom/watch") active=data.enabled;
  return {active,connection:"online"};
},busy:() => false,addMaterials(){},ask:(...args) => asked.push(args)});
assert.equal(node("devices-entry-label").textContent,"连接电脑");
node("devices-entry").click();
assert.equal(node("lab-connection").open,true);
assert.equal(loads,1,"Opening the independent module refreshes the connection");
node("devices-entry").click(); assert.equal(loads,1);
state={bridge:{id:"bridge",state:"waiting"}};listener();
assert.equal(node("devices-entry-label").textContent,"连接中");
state={bridge:{id:"bridge",state:"online",devices:["R1","R3"]},tools:[
  {bridge_id:"bridge",function:{parameters:{properties:{device:{enum:["R1","R2"]}}}}},
  {function:{parameters:{properties:{device:{enum:["server-only"]}}}}}
]};listener();
assert.equal(node("devices-entry-label").textContent,"已连电脑");
assert.equal(node("lab-connection").open,false);
assert.equal(resets,0,"Closing the window must preserve the connection");
assert.equal(node("devices-entry").attributes["aria-expanded"],"false");
assert.equal(node("devices-entry").focused,true);
devices.resetContext();assert.equal(contexts,1);assert.equal(state.bridge.state,"online");
node("devices-entry").click();
assert.equal(node("device-status-popover").popped,true);
assert.equal(backgroundLoads,0,"Signed-out visitors never poll connection status");
assert.deepEqual(Array.from(node("device-status-list").children,child => child.textContent),["R1","R3","R2"]);
assert.equal(watchRequests[0],"/api/classroom/student?code=practice");
node("device-watch-switch").checked=true;node("device-watch-switch").handlers.change();
assert.equal(active,true);
node("open-device-checks").click();
assert.equal(node("lab-connection").open,true);
mounted.ask("核对新输出","verify");
assert.equal(node("lab-connection").open,false,"Collect and verify returns to the diagnosis");
assert.deepEqual(asked,[["核对新输出","verify"]]);
let accountOpened=false;node("personal-entry").handlers.click=() => {accountOpened=true;};
state={bridge:null};listener();
node("devices-entry").click();mounted.signIn();
assert.equal(accountOpened,true);assert.equal(node("lab-connection").open,false);
signedIn=true;devices.afterSignIn();assert.equal(node("lab-connection").open,true);
devices.refreshBusy();assert.equal(refreshes,1);
devices.reset();assert.equal(resets,1);assert.equal(node("devices-entry-label").textContent,"连接电脑");
state={bridge:{id:"bridge",state:"offline"}};listener();
assert.equal(node("devices-entry-label").textContent,"电脑离线");
assert.equal([...timers.values()][0].delay,8000);
document.visibilityState="hidden";events.visibilitychange();
assert.equal(timers.size,0);
document.visibilityState="visible";events.visibilitychange();
assert.equal(backgroundLoads,1,"Returning to the page checks connection status automatically");
state.bridge.state="online";listener();
assert.equal(node("devices-entry-label").textContent,"已连电脑");
signedIn=false;devices.reset();
assert.equal(timers.size,0);
assert.equal(node("devices-entry-label").textContent,"连接电脑");
console.log("Devices module passed: header entry, background status, focus, account link and owner lifecycle");

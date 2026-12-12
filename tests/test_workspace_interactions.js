"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const student = fs.readFileSync(path.join(__dirname,"../web/student.js"),"utf8");
const history = fs.readFileSync(path.join(__dirname,"../web/session-history.js"),"utf8");
const topology = fs.readFileSync(path.join(__dirname, "../web/network-room.js"), "utf8");
const part = (from,to) => student.slice(student.indexOf(from),student.indexOf(to));
const deferred = () => { let resolve,reject; const promise = new Promise((a,b)=>{resolve=a;reject=b;}); return {promise,resolve,reject}; };

async function demoChecks() {
  const response = deferred(), nodes = new Map(), notes = [];
  const $ = id => { if (!nodes.has(id)) nodes.set(id,{value:id==="demo-case"?"operation_history":"",textContent:""}); return nodes.get(id); };
  let calls=0, focused=0;
  const context=vm.createContext({$, Map, busy:false, materialLoading:false, sessionId:null, materials:new Map(), recordings:new Map(),
    demoImport:null, commandOutputs:[], measuredDemos:new Map(), api:()=>{calls++;return response.promise;}, setBusy(value){context.busy=value||context.materialLoading;},
    message:text=>notes.push(text), renderMaterials(){},renderRecordingChoices(){},previewOperations:async()=>{},
    materialChanged:text=>notes.push(text), window:{LabWorkspace:{resultsAvailable:()=>focused++}}});
  vm.runInContext(part("function demoPresent(","function syncDemoControls("),context);
  vm.runInContext(part("async function loadDemo(","function renderTools("),context);
  const first=vm.runInContext("loadDemo()",context);
  assert.equal(context.busy,true);
  await vm.runInContext("loadDemo()",context);
  assert.equal(calls,1,"double click must not issue a second load");
  const logExample="[00:03] <R1> ping 192.0.2.2";
  response.resolve({materials:{"终端操作.log":logExample}});
  await first;
  assert.equal(context.busy,false);
  assert.equal(context.materials.size,1);
  assert.equal(focused,1,"replay must open when its example finishes loading");
  context.materials.delete("终端操作.log"); context.sessionId="saved-demo";
  context.materials.set("notes.log","keep my notes");
  $("problem").value="keep my draft";
  await vm.runInContext("loadDemo()",context);
  assert.equal(calls,1,"reimport uses the already selected sample");
  assert.equal(context.materials.get("终端操作.log"),logExample);
  assert.equal(context.materials.get("notes.log"),"keep my notes");
  assert.equal($("problem").value,"keep my draft");
  context.sessionId=null;
  context.materials.clear(); context.api=async()=>({stages:[]}); $("demo-case").value="ospf_goals";
  await vm.runInContext("loadDemo()",context);
  assert.equal(context.materials.size,0,"incomplete response must not partially change materials");
  assert.equal(context.busy,false);
  assert.match(notes.at(-1),/失败/);
}

async function topologyReviewChecks() {
  let reviews = 0, diagnoses = 0;
  const context = vm.createContext({
    busy:false, sessionId:null, demoPresent:() => false, activeRequest:null,
    materials:new Map([["R1.cfg", "sysname R1"]]),
    window:{LabWorkspace:{reviewDiagnosis(){reviews++;}}},
    requestPayload:() => ({question:"Where is the fault?"}),
    beginRequest() { return context.activeRequest = {type:"analyze"}; },
    async diagnose() { diagnoses++; return {llm:{status:"ok"}}; },
    showResult(){}, finishRequest(){}, clearInterval(){}, setBusy(){}, requestTimer:null,
  });
  vm.runInContext(part("async function submitAnalysis(", '$("analyze").addEventListener("click", () => sessionId'), context);
  await vm.runInContext("submitAnalysis()", context);
  assert.equal(reviews, 1);
  assert.equal(diagnoses, 0, "uploaded materials wait for topology review before the diagnosis request");

  await vm.runInContext("submitAnalysis(true)", context);
  assert.equal(diagnoses, 1, "confirming the topology submits the draft");
  context.materials.clear();
  await vm.runInContext("submitAnalysis()", context);
  assert.equal(diagnoses, 2, "a text-only question can be sent directly");
  context.materials.set("R1.log", "<R1>display ospf peer");
  context.sessionId = "existing-session";
  await vm.runInContext("submitAnalysis()", context);
  assert.equal(diagnoses, 3, "existing sessions can continue with updated evidence");
}

async function previewChecks() {
  const slow=deferred(), histories=[], repairs=[], messages=[];
  const context=vm.createContext({previewNumber:0, materials:new Map([["log","<R1> bad command"]]),
    api:route=>route.includes("operations")?slow.promise:Promise.reject(new Error("temporary failure")),
    renderOperationHistory:value=>histories.push(value), renderRepairComparisons:value=>repairs.push(value),message:text=>messages.push(text)});
  vm.runInContext(part("async function previewOperations(","function renderRepairComparisons("),context);
  const first=vm.runInContext("previewOperations()",context);
  slow.resolve({event_count:2}); await first;
  assert.equal(histories.at(-1).event_count,2,"unavailable comparison must not discard an available timeline");
  assert.match(messages.at(-1),/修复对照/);
  const stale=deferred(); context.api=()=>stale.promise;
  const pending=vm.runInContext("previewOperations()",context);
  context.materials.clear(); await vm.runInContext("previewOperations()",context);
  stale.resolve({event_count:99,comparisons:["stale"]}); await pending;
  assert.equal(histories.at(-1).event_count,undefined,"old preview must not reappear after materials are cleared");
  assert.equal(repairs.at(-1).length,0);
}

async function topologyPathChecks() {
  class Element {
    constructor(tag, text = "", cls = "") {
      this.tag = tag;
      this.textContent = text;
      this.children = [];
      this.attributes = {};
      this.dataset = {};
      this.style = {};
      this.events = {};
      this.classes = new Set(cls.split(" ").filter(Boolean));
      this.classList = {toggle: (name, on) => on ? this.classes.add(name) : this.classes.delete(name)};
    }
    setAttribute(name, value) {
      this.attributes[name] = value;
      if (name === "class") this.classes = new Set(value.split(" "));
      if (name.startsWith("data-")) this.dataset[name.slice(5)] = value;
    }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    addEventListener(name, action) { this.events[name] = action; }
    querySelectorAll(selector) {
      return this.children.flatMap(child => [
        ...(child.classes.has(selector.slice(1)) ? [child] : []), ...child.querySelectorAll(selector),
      ]);
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0]; }
  }
  const nodes = new Map(["map-graph", "map-detail", "map-steps", "map-source", "map-target"].map(id => [id, new Element("div")]));
  const $ = id => nodes.get(id);
  const node = (id, address) => ({id, evidence:[], interfaces:address ? [{name:"GE0", address, prefix:24}] : []});
  const graph = $("map-graph"), network = {
    nodes:[node("R1", "192.0.2.1"), node("PC1", "192.0.2.2"), node("SW1")],
    links:[{source:"PC1", target:"SW1", kind:"declared"}, {source:"SW1", target:"R1", kind:"declared"}],
  };
  const expected = {source:"PC1", target:"192.0.2.1", path:["PC1", "SW1", "R1"], steps:[], status:"passed"};
  const c = {materials:new Map(), async api(path, input) {
    assert.equal(path, "/api/network/inspect");
    assert.equal(input.source, expected.source);
    assert.equal(input.target, expected.target);
    return {nodes:[], explanation:expected};
  }};
  const context = vm.createContext({$, network, c, selectedSource:"R1", target:"", selectedNode:"", previewId:0,
    room:null, document:{createElementNS:(_, tag) => new Element(tag)},
    el:(...args) => new Element(...args), button:(text, action, cls) => {
      const element = new Element("button", text, cls);
      element.addEventListener("click", action);
      return element;
    },
  });
  const run = script => vm.runInContext(script, context);
  run(topology.slice(topology.indexOf("  function svg("), topology.indexOf("  function renderMap(")));
  run("draw()");
  const canvas = graph.children[0];
  const cards = () => graph.querySelectorAll(".map-node");
  const position = () => cards().map(card => card.querySelector(".map-node-card").attributes.x);
  const positions = position();
  cards().find(card => card.dataset.device === "PC1").events.keydown({key:"Enter", preventDefault() {}});
  $("map-detail").children.find(child => child.textContent === "设为起点").events.click();
  cards().find(card => card.dataset.device === "R1").events.click();
  $("map-detail").querySelector(".map-interfaces").children[0].children.at(-1).events.click();
  assert.equal($("map-source").value, "PC1");
  assert.equal($("map-target").value, "192.0.2.1");
  await run("trace()");
  assert.equal(graph.children[0], canvas, "checking another source must preserve the existing SVG");
  assert.deepEqual(position(), positions);
  assert.ok(graph.querySelectorAll(".map-link").every(edge => edge.classes.has("active")));
  const pending = deferred();
  c.api = () => pending.promise;
  const old = run("trace()");
  run('updateEndpoints("SW1", "192.0.2.2")');
  pending.resolve({explanation:expected});
  await old;
  assert.equal(network.explanation, null, "results for edited endpoints must be discarded");
  assert.ok(graph.querySelectorAll(".map-link").every(edge => !edge.classes.has("active")));
}

function repairTimelineChecks() {
  const nodes = new Map(), visited = [];
  const element = (tag,text,className) => ({
    tag,text,className,children:[],append(...items){this.children.push(...items);},
    replaceChildren(){this.children=[];},setAttribute(name,value){this[name]=value;},
    addEventListener(name,handler){this[name]=handler;},focus(){visited.push(this.children[0].text);},scrollIntoView(){},
  });
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id,element("div"));
    return nodes.get(id);
  };
  const stage = (id,title,passed,goal_changes) => ({
    id,title,status:passed?"passed":"incomplete",passed_count:passed?1:0,total:1,goal_changes,changes:[],commands:{},
    checks:[{id:"route",title:"远端 OSPF 路由",passed,detail:"主表检查",evidence:"路由原文"}],
  });
  const phases = [stage("baseline","故障基线",false),stage("restored","修复",true,{gained:["route"],lost:[]}),
    stage("regressed","再次复测",false,{gained:[],lost:["route"]})];
  const run = {title:"连续复测",environment:{},phases,recommended:null,phase_mode:"sequence"};
  const context = vm.createContext({$,element,sessionId:null,syncWorkspaceLayout(){},
    window:{LabWorkspace:{resultsAvailable(){}}},run});
  vm.runInContext(part("function renderRepairComparisons(","function listedSourceLabels("),context);
  vm.runInContext("renderRepairComparisons([run])",context);
  const items = $("repair-comparisons").children;
  const progress = items.find(node=>node.className==="repair-progress");
  assert.equal(progress["aria-label"],"连续复测进度");
  assert.deepEqual(progress.children.map(item=>item.children[0].children[0].text),["0/1","1/1","0/1"]);
  progress.children[2].children[0].click();
  assert.deepEqual(visited,["再次复测"]);
  const cards = items.find(node=>node.className==="repair-grid").children;
  assert.equal(cards[1].children[2].children[0].children[0].text,"本步通过");
  assert.equal(cards[2].children[2].children[0].children[0].text,"本步回退");
  assert.equal(items.at(-1).text,"最新复测还有 1 项未达标");
  vm.runInContext('renderRepairComparisons([{...run,phase_mode:undefined,recommended:"restored",phases:run.phases.slice(0,2)}])',context);
  assert.equal($("repair-comparisons").children.some(node=>node.className==="repair-progress"),false);
  assert.equal($("repair-comparisons").children.at(-1).text,"满足全部实验目标：修复");
}

async function replayChecks() {
  let played=0,located=0;
  const nodes=new Map(), video={readyState:1,duration:15,play:()=>{played++;return Promise.resolve();},scrollIntoView(){}};
  const $=id=>id==="replay-video"?video:(nodes.has(id)?nodes.get(id):(nodes.set(id,{}),nodes.get(id)));
  const context=vm.createContext({$,replaySeek:0, recordings:new Map([["demo",{id:"demo",video_url:"/demo"}]]),
    renderRecordingChoices(){},message(){},locateCitation:()=>located++});
  vm.runInContext(part("function recordingForOperation(","function renderOperationHistory("),context);
  assert.equal(vm.runInContext("operationTime(2.5)",context),"00:02.5");
  assert.equal(vm.runInContext("operationTime(62.501)",context),"01:02.501");
  assert.equal(vm.runInContext("operationTime(62)",context),"01:02");
  vm.runInContext('locateOperation({material:"终端操作.log",seconds:3,time_label:"00:03"})',context);
  assert.equal(video.currentTime,3); assert.equal(played,1,"clicking an operation should start playback");
  vm.runInContext('locateOperation({material:"another-device.log",seconds:8,evidence:[{}]})',context);
  assert.equal(video.currentTime,3,"a different log must not seek the selected unrelated video");
  assert.equal(located,1);
  video.readyState=0;
  const waits=[]; video.addEventListener=(event,fn)=>waits.push(fn);
  vm.runInContext('locateOperation({material:"终端操作.log",seconds:4,time_label:"00:04"})',context);
  vm.runInContext('locateOperation({material:"终端操作.log",seconds:6,time_label:"00:06"})',context);
  waits[0](); assert.equal(video.currentTime,3,"stale pending seek must not move a newly selected position");
  waits[1](); assert.equal(video.currentTime,6);
}

function replayLinkChecks() {
  const nodes = new Map(), visited = [];
  const element = (tag,text,className) => ({
    tag,text,className,value:"",dataset:{},children:[],append(...items){this.children.push(...items);},
    replaceChildren(...items){this.children=items;},setAttribute(key,value){this[key]=value;},
    addEventListener(name,handler){this[name]=handler;},
  });
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id,element("div"));
    return nodes.get(id);
  };
  const context = vm.createContext({$,element,recordings:new Map(),operationHistory:null,
    recordingLabels:()=>new Map(),syncWorkspaceLayout(){},locateOperation:event=>visited.push(event.id)});
  vm.runInContext(part("function recordingForOperation(","function locateOperation("),context);
  vm.runInContext(part("function listedSourceLabels(","function recordingLabels("),context);
  vm.runInContext(part("function filterOperationTimeline(","async function waitForRecording("),context);
  const base={material:"terminal.log",device:"R2",view_label:"配置视图",command:"router ospf",seconds:null};
  context.history={event_count:6,error_count:3,first_issue_id:"op1",events:[
    {...base,id:"op1",line:1,status:"error",retry_event_id:"op3",recovered:true},
    {...base,id:"op2",line:3,status:"error",retry_event_id:"op3",recovered:true},
    {...base,id:"op3",line:5,status:"returned"},
    {...base,id:"op4",material:"other.log",line:7,status:"error",retry_event_id:"unavailable",recovered:true},
    {...base,id:"op5",material:"other.log",line:8,status:"returned"},
  ]};
  vm.runInContext("renderOperationHistory(history)",context);
  const [first, second, retry, missing] = $("operation-timeline").children;
  const findLink = node => node.children.find(child=>child.className==="text-button operation-linked");
  assert.equal(findLink($("operation-focus")).text,"重试 第5行 ↗");
  findLink(first).click();
  findLink(second).click();
  assert.equal(findLink(missing),undefined);
  const details = retry.children.find(child=>child.tag==="details");
  assert.equal(details.children[0].text,"此前报错（2）");
  assert.equal(details.children[1]["aria-label"],"定位报错原文 第1行 · terminal.log");
  details.children[1].click();
  details.children[2].click();
  assert.deepEqual(visited,["op3","op3","op1","op2"]);

  const source = $("operation-source-filter"), issues = $("operation-issues-filter");
  const visible = () => $("operation-timeline").children.filter(row=>!row.hidden);
  assert.deepEqual(source.children.map(option=>option.text),["全部材料","terminal.log","other.log"]);
  assert.equal($("operation-filter-count").textContent,"显示 5 / 6 步");
  source.value = missing.dataset.source;
  issues.checked = true;
  vm.runInContext("filterOperationTimeline()",context);
  assert.deepEqual(visible(),[missing]);
  source.value = first.dataset.source;
  vm.runInContext("filterOperationTimeline()",context);
  assert.deepEqual(visible(),[first,second,retry]);
  context.history = {event_count:3,events:context.history.events.slice(0,3)};
  vm.runInContext("renderOperationHistory(history)",context);
  assert.equal(source.value,"","a single material clears the source filter");
  vm.runInContext("renderOperationHistory({})",context);
  assert.equal(issues.checked,false);
}

async function sameNameReplayChecks() {
  const statuses = new Map(), nodes = new Map();
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id,{value:""});
    return nodes.get(id);
  };
  const select = $("replay-recording");
  select.options = [];
  select.replaceChildren = function() { this.options = []; this.value = ""; };
  select.append = function(option) { this.options.push(option); this.value ||= option.value; };
  const video = $("replay-video");
  video.pause = video.load = () => {};
  video.getAttribute = () => video.src;
  video.removeAttribute = () => { video.src = undefined; };
  const context = vm.createContext({$, URL, window:{location:{href:"http://localhost/"}, history:{replaceState(){}}, LabWorkspace:{replaceTopologyImage(){}}},
    recordings:new Map(), screenshots:new Map(), materials:new Map(), videoReady:true, replaySeek:0, operationHistory:null,
    mediaUrl:value=>value, syncWorkspaceLayout(){},requestState(){},renderMaterials(){},previewOperations:async()=>{},
    element:(tag,text)=>({tag,text}), api:async route=>statuses.get(route.split("/").at(-1))});
  vm.runInContext(part("function listedSourceLabels(","function renderOperationHistory("),context);
  vm.runInContext(part("async function waitForRecording(","function requestState("),context);
  const add = async (id,kind,name) => {
    statuses.set(id,{id, kind, name, status:"ready", material_name:id+".log", transcript:id, video_url:"/video/"+id});
    await vm.runInContext("waitForRecording("+JSON.stringify(id)+")",context);
  };
  await add("first","video","terminal.webm");
  await add("second","video","terminal.webm");
  assert.deepEqual([...context.materials.keys()],["first.log","second.log"]);
  assert.deepEqual(select.options.map(option=>[option.value,option.text]),[
    ["first","terminal.webm"],["second","terminal.webm（2）"],
  ]);
  const locate = event => {
    context.event = event;
    return JSON.parse(JSON.stringify(vm.runInContext("operationLocation(event, recordingLabels())",context)));
  };
  assert.deepEqual(locate({material:"second.log",line:3,seconds:2.5}),
    {label:"00:02.5",source:"terminal.webm（2） · 第3行",playable:true});
  assert.deepEqual(locate({material:"timed.log",line:4,seconds:2.5}),
    {label:"00:02.5",source:"timed.log · 第4行",playable:false});
  assert.deepEqual(locate({material:"untimed.log",line:5,seconds:null}),
    {label:"第5行",source:"untimed.log",playable:false});
  await vm.runInContext('waitForRecording("first")',context);
  assert.equal(context.recordings.size,2,"reopening an existing recording remains idempotent");

  await add("screen1","image","terminal.png");
  while (context.materials.size < 20) context.materials.set("extra-"+context.materials.size,"text");
  await add("screen2","image","terminal.png");
  assert.equal(context.materials.size,20);
  assert.equal(context.materials.has("screen1.log"),false);
  assert.deepEqual([...context.screenshots.keys()],["screen2"]);
  await assert.rejects(vm.runInContext('uploadRecording({name:"terminal.webm",size:1})',context),/最多添加20份/);
  context.materials.clear();
  for (const id of ["third","fourth","fifth"]) await add(id,"video","terminal.webm");
  await assert.rejects(vm.runInContext('uploadRecording({name:"terminal.webm",size:1})',context),/最多添加10份截图、5份录屏/);
}

async function commandOutputChecks() {
  const nodes = new Map(), notes = [], locations = [];
  let submitted;
  const views = new Map();
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id,{id,value:"",dataset:{},classList:{toggle(){}},focus(){},scrollIntoView(){},querySelector(){return {};},
      showModal(){this.open=true;},close(){this.open=false;},setSelectionRange(start,end){this.selection=[start,end];}});
    return nodes.get(id);
  };
  const context = vm.createContext({$, materials:new Map(), commandOutputs:[], experimentInputs:{}, screenshots:new Map(), recordings:new Map(),
    submittedMaterials:{}, materialChanges:{}, roomNeedsReview:false, demoImport:null, measuredDemos:new Map(),
    materialScope:0, sessionId:"saved-session", legacySession:false, busy:false, evidenceKind:"user_submitted", knowledgeScope:"default",
    defaultQuestion:"default",activeRequest:{},syncWorkspaceLayout(){},syncComposerSend(){},renderRecordingChoices(){},previewOperations(){},materialChanged(){},
    message:(text,error)=>notes.push({text,error}), window:{
      LabWorkspace:{preview(){},removeTopologyImage(){},prepareDiagnosis:async()=>{}}, LabTasks:{run:async input=>{submitted=input;return {llm:{status:"ok"}};}},
      LabConversation:{renderMaterials:(element,props)=>views.set(element.id,props),locateMaterial:(element,name,line,quote)=>{
        if (!views.get(element.id).materials.some(item=>item.name===name)) return false;
        locations.push({name,line,quote,view:element.id}); return true;
      }}
    }});
  vm.runInContext(part("function restoreSubmittedMaterials(","function showScreenshot("),context);
  vm.runInContext(part("function syncContinuation(","function setBusy("),context);
  vm.runInContext(part("function requestPayload(","async function previewOperations("),context);
  vm.runInContext(part("async function diagnose(","function syncWorkspaceLayout("),context);

  const saved = {
    configs:{"R1-输出1.log":"user material"}, topology:{links:[]}, requirements:{lab:"A"},
    command_outputs:[
      {device:"R1",command:"ip route show table main",text:"first line\nactual OSPF route",complete:true,config_fingerprint:"bound"},
      {device:"R1",command:"show ip ospf neighbor",text:"Neighbor ID\n2.2.2.2 Full",complete:true,config_fingerprint:"bound"},
    ],
  };
  context.saved = saved;
  $("problem").value = "  核对 R1\n邻居必须达到 Full。  ";
  vm.runInContext("restoreSubmittedMaterials(saved); submittedMaterials = saved; renderMaterials();",context);
  const input = JSON.parse(JSON.stringify(vm.runInContext("requestPayload()",context)));
  assert.deepEqual(input.configs,saved.configs);
  assert.deepEqual(input.command_outputs,saved.command_outputs);
  assert.deepEqual(input.topology,saved.topology);
  assert.deepEqual(input.requirements,saved.requirements);
  assert.deepEqual([...views.get("material-list").materials],[]);
  assert.deepEqual([...views.get("submitted-material-list").materials].map(entry=>entry.name),
    ["R1-输出1.log","R1-输出1-2.log","R1-输出2.log"]);
  assert.equal($("shortcut-hint").hidden,true);

  vm.runInContext('locateCitation({source_id:"output:1",device:"R1",line:2,quote:"actual OSPF route"});',context);
  assert.deepEqual(locations.at(-1),{name:"R1-输出1-2.log",line:3,quote:"actual OSPF route",view:"submitted-material-list"});
  assert.equal($("submitted-material-dialog").open,true);
  vm.runInContext('locateCitation({source_id:"output:2",device:"R1",line:2,quote:"wrong line"});',context);
  assert.equal(notes.at(-1).error,true);
  vm.runInContext('locateCitation({source_id:"question:initial",device:"实验问题与要求",line:2,quote:"邻居必须达到 Full。"});',context);
  assert.equal($("problem").value.slice(...$("problem").selection),"邻居必须达到 Full。");

  views.get("submitted-material-list").onRemove("R1-输出1-2.log");
  assert.equal(context.materials.get("R1-输出1.log"),"user material");
  assert.equal($("shortcut-hint").textContent,"移除 1 份");
  assert.deepEqual([...views.get("material-list").materials],[]);
  vm.runInContext('materials.set("R1-输出1.log", "edited"); materials.set("fresh.log", "new output"); renderMaterials();',context);
  assert.equal($("shortcut-hint").textContent,"新增 1 份 · 更新 1 份 · 移除 1 份");
  assert.deepEqual([...views.get("material-list").materials].map(entry=>entry.name),["R1-输出1.log","fresh.log"]);
  vm.runInContext('materials.set("R1-输出1.log", "user material"); materials.delete("fresh.log"); renderMaterials();',context);
  assert.equal($("shortcut-hint").textContent,"移除 1 份","reverting drafts clears the new-material state");
  vm.runInContext('locateCitation({source_id:"output:2",device:"R1",line:2,quote:"2.2.2.2 Full"});',context);
  assert.equal(locations.at(-1).name,"R1-输出2.log","previous result must retain its original output numbering");
  await vm.runInContext("diagnose(requestPayload())",context);
  assert.deepEqual(JSON.parse(JSON.stringify(submitted.command_outputs)),[saved.command_outputs[1]]);
  vm.runInContext('locateCitation({source_id:"output:1",device:"R1",line:2,quote:"2.2.2.2 Full"});',context);
  assert.equal(locations.at(-1).name,"R1-输出1-2.log","new result must follow new submission numbering");
  vm.runInContext("restoreSubmittedMaterials({configs:{fresh:'new session'}});",context);
  const fresh=JSON.parse(JSON.stringify(vm.runInContext("requestPayload()",context)));
  assert.equal(fresh.command_outputs,undefined);
  assert.equal(fresh.topology,undefined);
  assert.equal(fresh.requirements,undefined);
}

async function historyChecks() {
  const nodes=new Map(), events={}, saved=new Map(), media={matches:false,addEventListener:(type,fn)=>{media.changed=fn;}};
  class Node {
    constructor(){this.hidden=false;this.attributes={};this.events={};this.classes=new Set();this.classList={toggle:(key,on)=>on?this.classes.add(key):this.classes.delete(key),contains:key=>this.classes.has(key)};}
    setAttribute(key,value){this.attributes[key]=value;} removeAttribute(key){delete this.attributes[key];}
    addEventListener(key,fn){this.events[key]=fn;} focus(){this.focused=true;}
    matches(){return this.autofilled;} replaceChildren(){this.cleared=true;}
  }
  const $=id=>{if(!nodes.has(id))nodes.set(id,new Node());return nodes.get(id);};
  const surfaces=new Map([['.app-layout',new Node()],['main',new Node()],['header',new Node()]]);
  const context=vm.createContext({window:{},document:{getElementById:$,querySelector:selector=>surfaces.get(selector)||null,
    addEventListener:(type,fn)=>events[type]=fn},matchMedia:()=>media,
    setTimeout,clearTimeout,URLSearchParams,AbortController,
    localStorage:{getItem:key=>saved.get(key),setItem:(key,value)=>saved.set(key,value)}});
  const pending=deferred(), queries=[];
  vm.runInContext(history,context);
  const search=$("history-search");
  search.value="saved-user"; search.readOnly=true;
  context.window.LabHistory.init({api:url=>{queries.push(url);return pending.promise;}});
  assert.equal(search.value,"");
  search.value="saved-user"; search.events.input();
  assert.equal(search.value,"");
  search.events.focus(); search.autofilled=true; search.value="saved-user"; search.events.input();
  assert.equal(search.value,"");
  search.autofilled=false; search.value="saved-user"; search.events.input(); search.events.blur();
  assert.equal(search.readOnly,true);
  const submit={preventDefault(){this.prevented=true;}};
  $("history-search-form").events.submit(submit);
  assert.equal(submit.prevented,true);
  assert.deepEqual(queries,["/api/sessions?limit=30&q=saved-user"]);
  context.window.LabHistory.reset();
  pending.resolve([]); await pending.promise; await Promise.resolve();
  assert.equal(search.value,"");
  assert.equal($("history-status").textContent,"");
  assert.equal($("session-list").cleared,true);
  assert.equal($("more-session-history").hidden,true);
  assert.equal($("session-sidebar").hidden,true);
  const key=extra=>({key:"b",ctrlKey:true,preventDefault(){this.prevented=true;},...extra});
  const event=key(); events.keydown(event);
  assert.equal(event.prevented,true); assert.equal($("session-sidebar").hidden,false);
  events.keydown(key());
  assert.equal($("session-sidebar").hidden,true);
  assert.equal(surfaces.get('.app-layout').classes.has('history-collapsed'),true);
  assert.equal(saved.get('labagent-history-hidden'),'true');
  events.keydown(key({shiftKey:true})); assert.equal($("session-sidebar").hidden,true);
  $("toggle-session-history").events.click(); assert.equal($("session-sidebar").hidden,false);
  media.matches=true; media.changed(); assert.equal($("session-sidebar").hidden,true);
  events.keydown(key()); assert.equal(surfaces.get('main').inert,true);
  assert.equal($("history-backdrop").hidden,false);
  $("close-session-history").events.click(); assert.equal(surfaces.get('main').inert,false);
  media.matches=false; media.changed(); assert.equal($("session-sidebar").hidden,false,"mobile close must not overwrite desktop preference");
}

(async()=>{await demoChecks(); await topologyReviewChecks();await previewChecks();await topologyPathChecks();repairTimelineChecks();await replayChecks();replayLinkChecks();await sameNameReplayChecks();await commandOutputChecks();await historyChecks();
  console.log("Workspace interactions passed: stable topology, path evidence, load races, stale results, video seek/play and responsive Ctrl+B sidebar");
})().catch(error=>{console.error(error);process.exitCode=1;});

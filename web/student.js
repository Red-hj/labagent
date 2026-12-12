"use strict";
const $ = id => document.getElementById(id);
const materials = new Map();
let commandOutputs = [];
let experimentInputs = {};
const recordings = new Map();
const screenshots = new Map();
let operationHistory = null;
let previewNumber = 0;
let videoReady = false;
let sessionId = null;
let submittedMaterials = {};
let materialChanges = {added:0, updated:0, removed:0};
let roomNeedsReview = false;
let materialScope = 0;
let legacySession = false;
let modelReady = false;
let diagnosisBackend = "local";
let online = false;
let busy = false;
let materialLoading = false;
let replaySeek = 0;
let workspaceTransfer = false;
let evidenceKind = "user_submitted";
let knowledgeScope = "default";
let pasteNumber = 0;
let activeRequest = null;
let requestTimer = null;
let toastTimer = null;
let demoImport = null;
let serviceState = "connecting";
let sessionProblem = false;
let requestFailed = false;
const defaultQuestion = "请根据上传的实验材料分析问题，给出有原文依据的排查方向，并说明下一步需要补充哪些材料。";
const measuredDemos = new Map([
  ["repair_comparison", {name: "FRR修复实验.json", question: "比较这次实际实验中两种修复方案的效果：为什么Ping通了仍可能没有完成实验？推荐满足全部目标的方案，并解释配置改动。"}],
  ["ospf_area_measured", {name: "FRR区域复测.json", question: "根据两阶段 FRRouting 记录，解释 R2 的区域改动怎样影响邻接、远端路由和双向 Ping。为什么直连 Ping 在故障阶段仍然成功？"}],
  ["ospf_shutdown_measured", {name: "FRR接口复测.json", question: "根据 FRRouting 实测记录，说明 R2 的接口管理状态如何影响直连 Ping、OSPF 邻接和两端的远端路由。用哪些证据确认接口重新启用后已经恢复？"}],
  ["ospf_backup_measured", {name: "FRR备用路由复测.json", question: "为什么 OSPF 区域不一致时，两端 Ping 仍然成功？请根据各阶段实际选中的路由来源和邻居输出，比较备用静态路由与 OSPF 恢复后的实验目标完成情况。"}],
]);
const demoFiles = new Map([
  ["network_access", ["终端跨网段访问.txt"]],
  ["ospf_goals", ["实验说明.txt", "R1.cfg", "R3.cfg", "R1-运行.log"]],
  ["operation_history", ["终端操作.log", "实验要求.txt"]],
]);

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}
function dismissToast() {
  clearTimeout(toastTimer); toastTimer = null;
  $("feedback-toast").hidden = true;
}
function message(text, error = false) {
  $("message").textContent = text;
  $("message").className = "message" + (error ? " error" : "");
  const toast = $("feedback-toast");
  clearTimeout(toastTimer);
  $("feedback-toast-text").textContent = text; toast.hidden = !text;
  toast.className = "feedback-toast" + (error ? " error" : "");
  if (text) toastTimer = setTimeout(dismissToast, error ? 8000 : 4500);
}
$("close-feedback").addEventListener("click", dismissToast);
document.addEventListener("keydown", event => { if (event.key === "Escape") dismissToast(); });
async function api(path, body, options = {}) {
  const headers = {...(body === undefined ? {} : {"Content-Type":"application/json"}), ...options.headers, ...roomHeaders()};
  const response = await fetch(path, {credentials:"same-origin", signal:AbortSignal.timeout(60000), ...(body === undefined ? {} : {method:"POST", body:JSON.stringify(body)}), ...options, headers});
  const data = (response.headers.get("Content-Type") || "").includes("application/json") ? await response.json() : {};
  if (!response.ok) {
    const error = new Error(response.status === 413 ? "材料较多，请先保留与本次问题相关的内容。" : data.error || "服务暂时无法响应，请稍后重试。");
    error.status = response.status; error.code = data.code; throw error;
  }
  if (!Array.isArray(data) && !Object.keys(data).length) throw new Error("服务尚未返回完整结果，请稍后重试。");
  return data;
}
function roomHeaders() {
  const room = new URLSearchParams(location.search).get("room");
  return /^[a-f0-9]{32}$/.test(room || "") ? {"X-LabAgent-Room":room} : {};
}
function mediaUrl(path) {
  const room = roomHeaders()["X-LabAgent-Room"];
  if (!room || !path?.startsWith("/api/recordings/")) return path;
  const url = new URL(path, location.origin); url.searchParams.set("room", room);
  return url.pathname + url.search;
}
function serviceStatus() {
  $("service-status").textContent = busy ? "正在处理请求" : sessionProblem ? "会话已失效 · 可新建排查" : requestFailed ? "本次诊断失败 · 可重试" :
    serviceState === "starting" ? "服务启动中…" : serviceState === "connecting" ? "正在连接服务…" : serviceState === "unavailable" ? "服务暂时不可用" : modelReady ? (diagnosisBackend === "agentarts" ? "华为云诊断" : "服务已就绪") : diagnosisBackend === "agentarts" ? "等待云端连接配置" : "等待模型配置";
}
function receiveProgress(event, request = activeRequest) {
  if (!request || request !== activeRequest) return false;
  if (event.type === "heartbeat") { request.lastActivity = Date.now(); return true; }
  const previous = request.execution || window.LabExecution.initial(request.sessionId);
  const state = window.LabExecution.reduce(previous, event);
  if (state === previous) return false;
  request.execution = state;
  request.lastActivity = Date.now();
  if (event.type !== "progress") return true;
  request.received = true;
  window.LabConversation.renderProgress($("processing-events"), state.entries);
  $("request-status-text").textContent = event.message;
  window.LabConversation.updatePending($("conversation"), {
    message:event.stage === "cloud_connecting" ? "正在请求云端诊断，等待回复…" : event.message, delivered:true
  });
  return true;
}
async function diagnose(input) {
  const request = activeRequest;
  await window.LabWorkspace.prepareDiagnosis(input);
  const result = await window.LabTasks.run(input, request);
  if (activeRequest === request && commandOutputs.includes(null)) {
    commandOutputs = input.command_outputs || [];
    renderMaterials();
  }
  return result;
}
function syncWorkspaceLayout() {
  const hasOutput = sessionId || sessionProblem || !$("analysis-result").hidden || !$("request-status").hidden || !$("process-section").hidden || !$("repair-section").hidden;
  const workspace = $("diagnosis-workspace");
  workspace.classList.toggle("is-start", !hasOutput);
  workspace.classList.toggle("has-session", Boolean(sessionId || (activeRequest && !$("analysis-result").hidden)));
}
function syncComposerSend(draft) {
  const text = draft ?? (sessionId ? window.LabConversation.getDraft($("conversation-composer")) : $("problem").value);
  const hasMaterials = materials.size > 0 || commandOutputs.some(Boolean);
  $("analyze").disabled = busy || !modelReady || sessionProblem || legacySession
    || !(text.trim() || (hasMaterials && (!sessionId || materialChanges.added || materialChanges.updated || roomNeedsReview)));
  $("drop-zone").dataset.multiline = String(text.includes("\n"));
}
function syncContinuation() {
  const continuing = Boolean(sessionId) && !legacySession;
  const {added, updated, removed} = materialChanges;
  const changes = [added && `新增 ${added} 份`, updated && `更新 ${updated} 份`, removed && `移除 ${removed} 份`].filter(Boolean);
  const status = changes.join(" · ") || (roomNeedsReview ? "协作材料已变更" : "");
  $("continuation-status").hidden = !continuing;
  const guided = window.LabLearning?.enabled();
  $("chat-shortcuts").hidden = !continuing || (guided && !status);
  $("learning-check").hidden = Boolean(status);
  $("learning-panel").hidden = !guided || !continuing || Boolean(activeRequest);
  $("chat-shortcuts").dataset.state = status ? "pending" : "ready";
  $("verify-latest").classList.toggle("is-primary-stage", Boolean(added || updated || roomNeedsReview));
  $("shortcut-hint").hidden = !status;
  $("shortcut-hint").textContent = status;
  $("continuation-status").textContent = status ? status + "。可核对新结果。" : "";
}
function demoPresent() {
  return Boolean(demoImport && [...demoImport.files.keys()].some(name => materials.has(name)));
}
function missingDemoFiles() {
  return demoImport?.choice === $("demo-case").value
    ? [...demoImport.files].filter(([name]) => !materials.has(name)) : [];
}
function syncDemoControls() {
  const choice = $("demo-case").value;
  const measured = measuredDemos.has(choice);
  const missing = missingDemoFiles().length;
  $("demo-case").disabled = busy || Boolean(sessionId) || demoPresent();
  $("load-demo").disabled = busy || (!missing && Boolean(sessionId || materials.size || commandOutputs.some(Boolean)));
  $("load-demo").textContent = missing ? "重新带入缺失材料" : measured ? "带入实际运行对照" : "① 带入故障材料";
  $("load-demo-repair").disabled = busy || demoImport?.choice !== choice || !sessionId;
  $("load-demo-repair").hidden = measured || choice === "operation_history";
  $("demo-panel").querySelector(".tag").textContent = measured ? "FRRouting 实测记录 · 工具重新核对" : "合成演示材料 · 模型与工具实时分析";
  $("load-demo-final").disabled = $("load-demo-repair").disabled;
  $("load-demo-final").hidden = choice !== "ospf_goals";
  $("load-demo-repair").textContent = choice === "ospf_goals" ? "② 带入静态路由复测" : "② 带入修改与复测材料";
}
function setBusy(value) {
  busy = value || materialLoading;
  if (typeof document !== "undefined") document.body?.classList?.toggle("is-busy", busy);
  window.LabDevices?.refreshBusy();
  for (const id of ["choose-files", "material-files", "problem", "new-diagnosis", "save-report"]) $(id).disabled = busy;
  for (const id of ["download-workspace", "restore-workspace", "workspace-file"]) $(id).disabled = busy || workspaceTransfer;
  $("new-conversation").disabled = busy;
  window.LabConversation.configureComposer($("conversation-composer"), {
    embedded:true, disabled:materialLoading || workspaceTransfer || legacySession,
    canSend:!busy && modelReady && !sessionProblem && !legacySession,
    sending:Boolean(busy && activeRequest), placeholder:""
  });
  syncDemoControls();
  syncComposerSend();
  serviceStatus();
  $("analysis-result").setAttribute("aria-busy", String(busy));
  window.LabConversation.configureMaterials($("material-list"), {busy});
  window.LabConversation.configureMaterials($("submitted-material-list"), {busy});
  for (const control of document.querySelectorAll(".interaction-actions button,.learning-actions button,.chat-shortcuts button,.request button,.request textarea,.chat-retry,.operation-analyze")) control.disabled = busy || legacySession;
  syncContinuation();
  syncWorkspaceLayout();
  window.LabKnowledge?.sync();
}
function materialChanged(detail) {
  window.LabWorkspace.changed();
  message(detail || (sessionId ? "材料已更新，点击“核对新结果”继续当前排查。" : "材料已添加，可以开始诊断。"));
  syncContinuation();
  syncComposerSend();
}
function restoreSubmittedMaterials(input) {
  materials.clear();
  for (const [name, text] of Object.entries(input.configs || {})) materials.set(name, text);
  commandOutputs = (input.command_outputs || []).slice();
  experimentInputs = Object.fromEntries(["topology", "requirements"]
    .filter(key => Object.hasOwn(input, key)).map(key => [key, input[key]]));
}
function commandOutputMaterials() {
  const names = new Set(materials.keys());
  const entries = [];
  for (const [index, output] of commandOutputs.entries()) {
    if (!output) continue;
    const base = output.device.slice(0, 96) + "-输出" + (index + 1);
    let name = base + ".log";
    for (let suffix = 2; names.has(name); suffix++) name = base + "-" + suffix + ".log";
    names.add(name);
    entries.push({index, name, text:output.command.replace(/[\r\n]+/g, " ") + "\n" + output.text});
  }
  return entries;
}
function groupMaterials(outputs) {
  const configs = submittedMaterials.configs || {};
  const outputKey = output => JSON.stringify([output.device, output.command, output.text]);
  const previousOutputs = (submittedMaterials.command_outputs || []).filter(Boolean).map(outputKey);
  const pending = [], submitted = [];
  const changes = {added:0, updated:0, removed:0};
  for (const [name, text] of materials) {
    const screenshot = [...screenshots.values()].find(item => item.material_name === name);
    const item = {name, text, screenshot:screenshot ? {name:screenshot.name, imageUrl:mediaUrl(screenshot.image_url)} : undefined};
    if (Object.hasOwn(configs, name)) {
      if (configs[name] === text) submitted.push(item);
      else { pending.push(item); changes.updated++; }
    } else { pending.push(item); changes.added++; }
  }
  for (const item of outputs) {
    const saved = previousOutputs.indexOf(outputKey(commandOutputs[item.index]));
    if (saved === -1) { pending.push(item); changes.added++; }
    else { previousOutputs.splice(saved, 1); submitted.push(item); }
  }
  changes.removed = Object.keys(configs).filter(name => !materials.has(name)).length + previousOutputs.length;
  return {pending, submitted, changes};
}
function renderMaterials(refreshTopology = true) {
  const outputs = commandOutputMaterials();
  const {pending, submitted, changes} = groupMaterials(outputs);
  materialChanges = changes;
  syncWorkspaceLayout();
  syncComposerSend();
  syncContinuation();
  if (demoImport) evidenceKind = demoPresent() && !measuredDemos.has(demoImport.choice) ? "demo" : "user_submitted";
  syncDemoControls();
  $("material-source").hidden = evidenceKind !== "demo";
  $("material-count").textContent = pending.length ? "待提交 " + pending.length + " 份" : "";
  $("manage-submitted-materials").hidden = !submitted.length;
  const options = {busy, scope:materialScope,
    onRemove:name => {
      if (busy) return;
      const output = outputs.find(item => item.name === name);
      if (output) commandOutputs[output.index] = null;
      else materials.delete(name);
      window.LabWorkspace.removeTopologyImage(name);
      for (const collection of [recordings, screenshots]) for (const [id, media] of collection) if (media.material_name === name) collection.delete(id);
      renderRecordingChoices(); renderMaterials();
      if (missingDemoFiles().length) $("demo-status").textContent = "已移除示例材料，可以重新带入缺失的文件。";
      if ($("manage-submitted-materials").hidden && $("submitted-material-dialog").open) $("submitted-material-dialog").close();
      materialChanged("已移除材料。"); previewOperations();
    },
    onSave:(name, text) => {
      if (busy) return;
      materials.set(name, text); renderMaterials();
      if ($("submitted-material-dialog").open) $("submitted-material-dialog").close();
      materialChanged("识别文字已更新，下一轮诊断会使用修正后的内容。"); previewOperations();
    },
    onScreenshot:name => showScreenshot([...screenshots.values()].find(item => item.material_name === name))
  };
  window.LabConversation.renderMaterials($("material-list"), {...options, materials:pending});
  window.LabConversation.renderMaterials($("submitted-material-list"), {...options, materials:submitted});
  if (refreshTopology) window.LabWorkspace.preview();
}
function locateCitation(citation) {
  if (citation.source_id.startsWith("message:")) {
    const turn = [...$("conversation").querySelectorAll(".chat-user")].find(node => node.textContent.includes(citation.quote));
    if (turn) { turn.tabIndex = -1; turn.focus({preventScroll:true}); turn.scrollIntoView({block:"center"}); }
    return message(citation.device + "：" + citation.quote);
  }
  const changed = "当前材料已更新，请核对新结果以更新原文定位。";
  if (citation.source_id === "question:initial") {
    const field = $("problem"), question = field.value.trim() || defaultQuestion;
    const lines = question.split(/\r?\n/);
    if (lines[citation.line - 1] !== citation.quote) return message(changed, true);
    if (field.value.trim()) {
      const previous = lines.slice(0, citation.line - 1);
      const start = field.value.indexOf(question) + previous.reduce((offset, line) => offset + line.length + 1, 0);
      field.focus({preventScroll:true}); field.setSelectionRange(start, start + citation.quote.length);
      field.scrollIntoView({block:"center"});
    }
    return message("已定位实验要求第" + citation.line + "行。");
  }
  let name = citation.device, line = citation.line, text = materials.get(name);
  const outputRef = /^output:(\d+)$/.exec(citation.source_id);
  if (outputRef) {
    const index = Number(outputRef[1]) - 1;
    const output = commandOutputMaterials().find(item => item.index === index);
    if (!output || commandOutputs[index].device !== citation.device) return message(changed, true);
    name = output.name; text = output.text; line++;
  }
  if (text === undefined || text.split(/\r?\n/)[line - 1] !== citation.quote) return message(changed, true);
  const screenshot = [...screenshots.values()].find(item => item.material_name === name);
  if (screenshot) { showScreenshot(screenshot, citation); return; }
  if (!window.LabConversation.locateMaterial($("material-list"), name, line, citation.quote)) {
    const dialog = $("submitted-material-dialog");
    if (!dialog.open) dialog.showModal();
    window.LabConversation.locateMaterial($("submitted-material-list"), name, line, citation.quote);
  }
  message("已定位 " + name + " 第" + line + "行。");
}

function showScreenshot(screenshot, citation) {
  const dialog = $("screenshot-dialog"), svg = $("screenshot-svg"), highlight = $("screenshot-highlight");
  $("screenshot-title").textContent = screenshot.name;
  svg.setAttribute("viewBox", "0 0 " + screenshot.width + " " + screenshot.height);
  for (const [key, value] of Object.entries({href:mediaUrl(screenshot.image_url), width:screenshot.width, height:screenshot.height})) $("screenshot-image").setAttribute(key, value);
  $("open-screenshot").href = mediaUrl(screenshot.image_url);
  const region = citation && (screenshot.regions || []).find(item => item.line === citation.line && item.text === citation.quote);
  highlight.toggleAttribute("hidden", !region);
  if (region) {
    const [x1,y1,x2,y2] = region.box;
    for (const [key, value] of Object.entries({x:Math.max(0,x1-3), y:Math.max(0,y1-3), width:x2-x1+6, height:y2-y1+6})) highlight.setAttribute(key, value);
  }
  $("screenshot-location").textContent = citation ? "第" + citation.line + "行：" + citation.quote + (region ? "" : " · 文字已修正，可对照原图查看") : "点击诊断中的材料引用，可高亮图中对应文字。";
  if (!dialog.open) dialog.showModal();
}
async function loadDemo(repaired = false, final = false) {
  if (busy) return;
  const missing = repaired ? [] : missingDemoFiles();
  if (!repaired && !missing.length && (sessionId || materials.size || commandOutputs.some(Boolean))) {
    return message("点击“新的排查”后，可带入完整示例材料。");
  }
  const choice = $("demo-case").value;
  if (repaired && (demoImport?.choice !== choice || !sessionId)) return;
  if (materials.size + missing.length > 20) return message("请腾出材料位置后再带入示例。一次诊断最多添加20份材料。", true);
  materialLoading = true; setBusy(true);
  $("demo-status").textContent = "正在载入示例，请稍候…";
  try {
    if (missing.length) {
      for (const [name, text] of missing) materials.set(name, text);
      if (choice === "operation_history") syncDemoRecording();
      renderMaterials(); await previewOperations();
      $("demo-status").textContent = `已重新带入 ${missing.length} 份示例材料。`;
      materialChanged($("demo-status").textContent);
      return true;
    }
    const goalsDemo = choice === "ospf_goals";
    const demo = await api("/api/demos/" + choice);
    const measuredDemo = measuredDemos.get(choice);
    const stage = measuredDemo || choice === "operation_history" ? demo : demo.stages?.[final ? 2 : repaired ? 1 : 0];
    if (!stage?.materials || !Object.keys(stage.materials).length || Object.values(stage.materials).some(text => typeof text !== "string" || !text.trim())) throw new Error("示例材料未完整返回，请重新载入。");
    const files = new Map(Object.entries(stage.materials));
    if (materials.size + [...files.keys()].filter(name => !materials.has(name)).length > 20) throw new Error("一次诊断最多添加20份材料。");
    demoImport = {choice, files};
    for (const [name, text] of files) materials.set(name, text);
    if (measuredDemo) {
      $("problem").value = measuredDemo.question;
      renderMaterials(); await previewOperations();
      $("demo-status").textContent = "已载入 FRRouting 实测记录。可在「操作与回放」查看对照结果。";
      materialChanged($("demo-status").textContent);
      return true;
    }
    if (choice === "operation_history") {
      $("problem").value = "R1 ping不通10.2.2.2，请回溯操作记录，找到关键错误步骤并说明怎样继续。";
      syncDemoRecording(); renderMaterials(); await previewOperations();
      window.LabWorkspace.resultsAvailable(true);
      $("demo-status").textContent = "已带入操作记录和配套录屏。可点击时间点回放，再开始诊断。";
      materialChanged("操作记录与配套录屏已带入，点击时间点即可回放。");
      return true;
    }
    renderMaterials();
    if (!repaired) $("problem").value = goalsDemo ? "按实验说明排查R1到10.3.3.3的访问，并核对OSPF要求。" : "PC1取得DHCP地址后，为什么访问不了10.30.0.10？";
    $("demo-status").textContent = repaired ? "复测材料已更新。点击“核对新结果”，沿用当前会话继续。" : "故障材料已就绪。点击“开始诊断”，随后可追问原因、获取修改步骤。";
    materialChanged(repaired ? "修改与复测材料已带入，点击“核对新结果”继续。" : "示例材料已带入，点击“开始诊断”。");
    return true;
  } catch (error) {
    $("demo-status").textContent = "示例载入未完成，可点击按钮重试。";
    message("示例载入失败：" + error.message, true);
  } finally { materialLoading = false; setBusy(false); }
}
function syncDemoRecording() {
  const material_name = "终端操作.log";
  if (materials.has(material_name)) recordings.set("demo", {id:"demo", name:"合成终端演示录屏", material_name, video_url:"/api/demos/operation_history/video"});
  renderRecordingChoices();
}
function restoreDemo(attempts) {
  demoImport = null;
  for (const {input} of attempts) {
    const configs = input.configs || {};
    const measured = [...measuredDemos].find(([, {name}]) => Object.hasOwn(configs, name));
    const sample = input.evidence_kind === "demo" && [...demoFiles].find(([, names]) => Object.hasOwn(configs, names[0]));
    const choice = measured?.[0] || sample?.[0] || demoImport?.choice;
    if (!choice) continue;
    const names = demoFiles.get(choice) || [measuredDemos.get(choice).name];
    if (demoImport?.choice !== choice) demoImport = {choice, files:new Map()};
    for (const name of names) if (Object.hasOwn(configs, name)) demoImport.files.set(name, configs[name]);
  }
  if (!demoImport) return;
  $("demo-case").value = demoImport.choice;
  if (demoImport.choice === "operation_history") syncDemoRecording();
}

function renderTools(result) {
  const tools = result.llm?.tool_trace || [];
  $("tools-section").hidden = !tools.length;
  $("tools-heading").textContent = "本轮工具记录 · " + tools.length + " 次调用";
  $("tool-records").replaceChildren();
  const names = {read_source:"读取材料", retrieve_reference:"检索参考资料", compare_materials:"比较材料改动", check_submitted_pings:"核对Ping结果", check_experiment_goals:"核对实验目标", plan_diagnostic_checks:"选择下一项检查", explain_network_path:"解释通信路径", inspect_operation_timeline:"回溯操作与报错", submit_hypotheses:"整理分析与下一步"};
  for (const tool of tools) {
    names.compare_repair_candidates = "比较实际修复结果";
    const row = element("li");
    const isMcp = String(tool.tool || "").startsWith("lab_");
    const label = names[tool.tool] || (isMcp ? "MCP 设备采集 · " + tool.tool : tool.tool);
    if (isMcp) row.append(element("span", "MCP", "tag"));
    row.append(element("strong", label), element("span", tool.status === "ok" ? "已完成" : "需要调整", "tag"));
    const details = element("details"); details.append(element("summary", "查看调用参数与结果"), element("pre", JSON.stringify({parameters:tool.arguments, result:tool.result}, null, 2)));
    row.append(details); $("tool-records").append(row);
  }
}
function renderProgress(result) {
  const completed = ["verified_from_observations", "resolved_by_user_report"].includes(result.status);
  const outcome = result.investigation?.outcome;
  const intent = result.conversation?.at(-1)?.intent;
  const current = completed ? 4 : outcome === "ready_for_retest" || intent === "verify" ? 3 : intent === "repair" ? 2 : 1;
  for (const [index, step] of [...$("diagnosis-progress").children].entries()) {
    step.className = index < current ? "done" : index === current ? "current" : "";
    if (index === current) step.setAttribute("aria-current", "step"); else step.removeAttribute("aria-current");
  }
}
async function addFiles(files) {
  if (busy || !files.length) return;
  materialLoading = true;
  setBusy(true);
  const errors = [];
  try {
    message("正在读取 " + files.length + " 份材料…");
    for (const file of files) {
      try {
      if (/\.(png|jpe?g|webp|mp4|webm|mov|mkv)$/i.test(file.name)) { await uploadRecording(file); continue; }
      if (!/\.(topo|txt|cfg|conf|log|md|json)$/i.test(file.name)) throw new Error("请选择 eNSP 拓扑、截图、文本文件或录屏。");
      if (file.size > 200000) throw new Error(file.name + " 较大，请保留与本次问题有关的部分后上传（单份200 KB以内）。");
      const bytes = await file.arrayBuffer();
      let text;
      if (/\.topo$/i.test(file.name)) text = window.LabWorkspace.readEnspTopology(bytes);
      else {
        try { text = new TextDecoder("utf-8", {fatal:true}).decode(bytes); }
        catch { text = new TextDecoder("gb18030").decode(bytes); }
      }
      if (!text.trim()) throw new Error(file.name + " 是空文件，请添加有内容的材料。");
      const name = file.name.slice(0,120);
      if (materials.size >= 20 && !materials.has(name)) throw new Error("一次诊断最多添加20份材料。");
      materials.set(name, text); renderMaterials();
      } catch (error) { errors.push(file.name + "：" + error.message); }
    }
    evidenceKind = "user_submitted"; renderMaterials();
    if (errors.length) { requestState("error", errors.join("；")); message("已保留成功读取的材料。" + errors.join("；"), true); }
    else materialChanged("材料已就绪，共 " + materials.size + " 份。");
    await previewOperations();
  } catch (error) { message(error.message, true); }
  finally { materialLoading = false; setBusy(false); }
}
function requestPayload() {
  if (!sessionId && !materials.size && !commandOutputs.some(Boolean) && !$("problem").value.trim()) {
    throw new Error("先描述实验问题，或添加实验材料。");
  }
  const input = {diagnostic_mode:"open_network", use_llm:true, question:$("problem").value.trim() || defaultQuestion,
    configs:Object.fromEntries(materials), knowledge_scope:knowledgeScope, evidence_kind:evidenceKind,
    recordings:[...recordings.keys(), ...screenshots.keys()].filter(id => id !== "demo"),
    ...experimentInputs, ...(commandOutputs.length ? {command_outputs:commandOutputs.filter(Boolean)} : {}),
    ...(sessionId ? {session_id:sessionId} : {})};
  const prepared = window.LabLearning?.apply(input) || input;
  // Question-only turns use the existing guided workflow, which can request missing evidence.
  if (!materials.size && !prepared.learning) prepared.learning = {level:1};
  return prepared;
}

async function previewOperations() {
  const number = ++previewNumber;
  if (!materials.size) { renderRepairComparisons([]); return renderOperationHistory({}); }
  try {
    const input = {materials:Object.fromEntries(materials)};
    const results = await Promise.allSettled([api("/api/operations/inspect",input),api("/api/repair-labs/inspect",input)]);
    if (number !== previewNumber) return;
    renderOperationHistory(results[0].status === "fulfilled" ? results[0].value : {});
    renderRepairComparisons(results[1].status === "fulfilled" ? results[1].value.comparisons : []);
    const failed = results.map((result,index) => result.status === "rejected" ? ["操作时间线", "修复对照"][index] + "：" + result.reason.message : "").filter(Boolean);
    if (failed.length) message("材料已保留，部分预览未完成。" + failed.join("；"), true);
  } catch (error) { if (number === previewNumber) message(error.message, true); }
}

function renderRepairComparisons(comparisons) {
  $("repair-section").hidden = !comparisons?.length;
  syncWorkspaceLayout();
  $("empty-result").hidden = Boolean(sessionId);
  window.LabWorkspace.resultsAvailable(Boolean(comparisons?.length) && !sessionId);
  const container = $("repair-comparisons"); container.replaceChildren();
  for (const comparison of comparisons || []) {
    if (comparison.error) { container.append(element("p",comparison.material + "：" + comparison.error,"message error")); continue; }
    const source = comparison.environment.image || [comparison.environment.engine, comparison.environment.platform].filter(Boolean).join(" · ");
    container.append(element("h4",comparison.title),element("p",source || "FRRouting 实际运行记录","section-note"));
    const sequential = comparison.phase_mode === "sequence";
    const progress = sequential && comparison.phases.length > 1 ? element("ol",undefined,"repair-progress") : null;
    if (progress) {
      progress.setAttribute("aria-label","连续复测进度");
      container.append(progress);
    }
    const grid = element("div",undefined,"repair-grid");
    for (const phase of comparison.phases) {
      const card = element("article",undefined,"repair-card " + (phase.status === "passed" ? "passed" : "incomplete"));
      card.append(element("h4",phase.title),element("strong",phase.passed_count + " / " + phase.total + " 项目标满足","repair-score"));
      if (progress) {
        const step = element("li"), button = element("button",undefined,"repair-progress-button");
        button.type = "button";
        button.append(element("strong",phase.passed_count + "/" + phase.total),element("span",phase.title));
        card.tabIndex = -1;
        button.addEventListener("click",() => {
          card.focus({preventScroll:true});
          card.scrollIntoView({block:"nearest"});
        });
        step.append(button);
        progress.append(step);
      }
      for (const check of phase.checks) {
        const row = element("div",undefined,"repair-check " + (check.passed ? "passed" : "failed"));
        const title = element("strong",(check.passed ? "✓ " : "○ ") + check.title);
        if (phase.goal_changes?.gained.includes(check.id)) title.append(element("span","本步通过","repair-change gained"));
        if (phase.goal_changes?.lost.includes(check.id)) title.append(element("span","本步回退","repair-change lost"));
        row.append(title,element("p",check.detail)); card.append(row);
      }
      if (Object.keys(phase.commands).length) {
        const commands = element("details"); commands.append(element("summary","查看执行的修改命令"),element("pre",Object.entries(phase.commands).map(([device,lines])=>device + "\n" + lines.join("\n")).join("\n\n"))); card.append(commands);
      }
      const raw = element("details"); raw.append(element("summary","查看实际检查依据"));
      for (const check of phase.checks) raw.append(element("p",check.title),element("pre",check.evidence)); card.append(raw);
      if (phase.changes.length) {
        const diffs = element("details"); diffs.append(element("summary","查看配置改动"));
        for (const change of phase.changes) diffs.append(element("pre",change.diff)); card.append(diffs);
      }
      grid.append(card);
    }
    container.append(grid);
    const recommended = comparison.phases.find(phase=>phase.id === comparison.recommended);
    if (sequential) {
      const latest = comparison.phases.at(-1);
      const pending = latest.total - latest.passed_count;
      if (comparison.phases.length === 1) container.append(element("p","提交修复后的复测可继续对照","section-note"));
      else container.append(element("p",pending ? "最新复测还有 " + pending + " 项未达标" : "最新复测全部通过",
        pending ? "section-note" : "repair-recommendation"));
    } else if (recommended) container.append(element("p","满足全部实验目标：" + recommended.title,"repair-recommendation"));
    const action = comparison.environment.action_url;
    if (/^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/actions\/runs\/\d+$/.test(action || "")) {
      const link = element("a","查看这次实际运行 ↗","text-button"); link.href = action; link.target = "_blank"; link.rel = "noopener"; container.append(link);
    }
  }
}
function listedSourceLabels(sources) {
  const counts = new Map(), labels = new Map();
  for (const [id, name] of sources) {
    const count = (counts.get(name) || 0) + 1;
    counts.set(name, count);
    labels.set(id, count === 1 ? name : name + "（" + count + "）");
  }
  return labels;
}
function recordingLabels() {
  return listedSourceLabels([...recordings].map(([id, recording]) => [id, recording.name]));
}
function renderRecordingChoices() {
  const select = $("replay-recording"), selected = select.value;
  select.replaceChildren();
  for (const [id, label] of recordingLabels()) {
    const option = element("option", label);
    option.value = id;
    select.append(option);
  }
  if (recordings.has(selected)) select.value = selected;
  $("recording-label").hidden = select.hidden = !recordings.size;
  $("replay-video").hidden = $("recording-note").hidden = !recordings.size;
  const recording = recordings.get(select.value);
  const video = $("replay-video");
  if (recording && video.getAttribute("src") !== mediaUrl(recording.video_url)) {
    ++replaySeek; video.pause(); video.src = mediaUrl(recording.video_url); video.load();
    $("replay-status").textContent = "正在准备回放，加载完成后点击播放。";
  }
  if (!recording) { ++replaySeek; video.pause(); video.removeAttribute("src"); video.load(); }
  $("replay-controls").hidden = !recording;
  $("process-section").hidden = !recordings.size && !operationHistory?.event_count;
  syncWorkspaceLayout();
}
function recordingForOperation(event) {
  return [...recordings.values()].find(item => item.material_name === event.material || item.id === "demo" && event.material === "终端操作.log");
}
function operationTime(seconds) {
  const totalMs = Math.round(seconds * 1000);
  const minute = String(Math.floor(totalMs / 60000)).padStart(2,"0");
  const second = String(Math.floor(totalMs / 1000) % 60).padStart(2,"0");
  const fraction = String(totalMs % 1000).padStart(3,"0").replace(/0+$/,"");
  return minute + ":" + second + (fraction ? "." + fraction : "");
}
function operationSourceName(event, labels, recording = recordingForOperation(event)) {
  return labels.get(recording?.id) || event.material;
}
function operationLocation(event, labels) {
  const recording = recordingForOperation(event);
  const timed = Number.isFinite(event.seconds);
  const material = operationSourceName(event, labels, recording);
  const line = "第" + event.line + "行";
  return {label:timed ? operationTime(event.seconds) : line,
    source:timed ? material + " · " + line : material, playable:timed && Boolean(recording)};
}
function locateOperation(event) {
  const recording = recordingForOperation(event);
  if (recording) { $("replay-recording").value = recording.id; renderRecordingChoices(); }
  const video = $("replay-video");
  if (Number.isFinite(event.seconds) && recording) {
    const seekNumber = ++replaySeek;
    const seek = () => {
      if (seekNumber !== replaySeek) return;
      if (Number.isFinite(video.duration) && event.seconds > video.duration) return message("这个时间点超出当前录屏长度，请选择对应录屏。", true);
      video.currentTime = event.seconds;
      video.play().catch(() => { $("replay-status").textContent = "已定位到对应画面，点击“播放回放”继续。"; });
      video.scrollIntoView({block:"center"});
      message("已跳到 " + operationTime(event.seconds) + " 的画面。");
    };
    if (video.readyState >= 1) seek(); else video.addEventListener("loadedmetadata", seek, {once:true});
  } else locateCitation(event.evidence[0]);
}
function filterOperationTimeline() {
  const source = $("operation-source-filter").value;
  const issuesOnly = $("operation-issues-filter").checked;
  const list = $("operation-timeline");
  let shown = 0;
  for (const row of list.children) {
    const matchesSource = !source || row.dataset.source === source;
    const matchesIssue = !issuesOnly || row.dataset.issue === "true";
    row.hidden = !(matchesSource && matchesIssue);
    if (!row.hidden) shown++;
  }
  const total = operationHistory?.event_count || list.children.length;
  const count = $("operation-filter-count");
  count.hidden = !total || (!source && !issuesOnly && shown === total);
  count.textContent = shown ? "显示 " + shown + " / " + total + " 步" : "没有符合筛选条件的操作。";
}
function renderOperationSources(sources) {
  const select = $("operation-source-filter"), selected = select.value;
  const all = element("option", "全部材料"); all.value = "";
  select.replaceChildren(all);
  for (const [key, label] of listedSourceLabels(sources)) {
    const option = element("option", label); option.value = key; select.append(option);
  }
  const multiple = sources.size > 1;
  select.value = multiple && sources.has(selected) ? selected : "";
  $("operation-source-control").hidden = !multiple;
  if (!sources.size) $("operation-issues-filter").checked = false;
}
function linkedOperationButton(event, label, labels) {
  const location = operationLocation(event, labels);
  const button = element("button", label + " " + location.label + " ↗", "text-button operation-linked");
  button.type = "button";
  button.setAttribute("aria-label", (location.playable ? "播放" + label : "定位" + label + "原文")
    + " " + location.label + " · " + location.source);
  button.addEventListener("click", () => locateOperation(event));
  return button;
}
function renderOperationHistory(history) {
  operationHistory = history;
  $("process-section").hidden = !history.event_count && !recordings.size;
  syncWorkspaceLayout();
  $("operation-count").textContent = history.event_count ? history.event_count + " 步 · " + history.error_count + " 处报错" : "正在准备操作时间线";
  const events = history.events || [];
  const byId = new Map(events.map(event => [event.id, event]));
  const retries = new Map(), earlierErrors = new Map();
  for (const error of events) {
    const retry = byId.get(error.retry_event_id);
    if (error.status !== "error" || retry?.status !== "returned") continue;
    retries.set(error.id, retry);
    if (!earlierErrors.has(retry.id)) earlierErrors.set(retry.id, []);
    earlierErrors.get(retry.id).push(error);
  }
  const focus = byId.get(history.focus_id || history.first_issue_id);
  const container = $("operation-focus"); container.replaceChildren(); container.hidden = !focus;
  const labels = recordingLabels();
  if (focus) {
    const location = operationLocation(focus, labels);
    container.append(element("span", focus.recovered ? "报错后已重新输入" : "关键操作", "eyebrow"),
      element("h4", location.label + " · " + focus.device + " · " + focus.view_label),
      element("p", location.source, "operation-source"),
      element("pre", focus.command), element("p", focus.explanation || "结合当前配置与实验目标核对这一步的影响。"));
    if (focus.error) container.append(element("p", focus.error, "operation-error-text"));
    const jump = element("button", location.playable ? "查看这个时间点 ↗" : "定位操作原文 ↗", "secondary-button"); jump.type = "button";
    jump.addEventListener("click", () => locateOperation(focus));
    const ask = element("button", "分析这一步", "text-button operation-analyze"); ask.type = "button";
    ask.addEventListener("click", () => {
      const text = "请分析" + focus.material + "中" + location.label + "、" + focus.device + "执行“" + focus.command + "”这一步的影响，结合后续操作和当前配置给出继续步骤。";
      if (sessionId) performInteraction("ask", text);
    else { $("problem").value = text; syncComposerSend(); $("analyze").click(); }
    });
    container.append(jump);
    const retry = retries.get(focus.id);
    if (retry) container.append(linkedOperationButton(retry, "重试", labels));
    container.append(ask);
  }
  $("operation-timeline").replaceChildren();
  const sources = new Map();
  for (const event of events) {
    const row = element("li", undefined, "operation-event " + event.status + (event.recovered ? " recovered" : ""));
    const source = JSON.stringify([event.source_id || "", event.material]);
    if (!sources.has(source)) sources.set(source, operationSourceName(event, labels));
    row.dataset.source = source;
    row.dataset.issue = String(event.status === "error" || earlierErrors.has(event.id));
    const location = operationLocation(event, labels);
    const jump = element("button", location.label, "text-button operation-time"); jump.type = "button";
    jump.setAttribute("aria-label", (location.playable ? "播放 " : "定位原文 ") + location.label + " · " + location.source);
    jump.addEventListener("click", () => locateOperation(event));
    row.append(jump, element("strong", event.device + " · " + event.view_label),
      element("span", event.recovered ? "后续已重试" : {error:"命令报错",returned:"终端已返回",issued:"命令已输入"}[event.status], "tag"),
      element("p", location.source, "operation-source"), element("pre", event.command));
    if (event.error) row.append(element("p", event.error, "operation-error-text"));
    const retry = retries.get(event.id);
    if (retry) row.append(linkedOperationButton(retry, "重试", labels));
    const errors = earlierErrors.get(event.id) || [];
    if (errors.length === 1) row.append(linkedOperationButton(errors[0], "报错", labels));
    if (errors.length > 1) {
      const details = element("details", undefined, "operation-linked-errors");
      details.append(element("summary", "此前报错（" + errors.length + "）"));
      for (const error of errors) details.append(linkedOperationButton(error, "报错", labels));
      row.append(details);
    }
    $("operation-timeline").append(row);
  }
  renderOperationSources(sources);
  filterOperationTimeline();
  $("operation-details").hidden = !history.event_count;
}
async function waitForRecording(id) {
  const url = new URL(window.location.href); url.searchParams.set("recording", id); window.history.replaceState(null, "", url);
  while (true) {
    const status = await api("/api/recordings/" + id);
    requestState("pending", status.message + (status.progress ? " · " + status.progress + "%" : ""));
    if (status.status === "error") throw new Error(status.message);
    if (status.status === "ready") {
      const isScreenshot = status.kind === "image";
      const collection = isScreenshot ? screenshots : recordings;
      const replaced = isScreenshot ? [...screenshots].filter(([oldId, old]) => oldId !== id && old.name === status.name) : [];
      if (materials.size >= 20 && !materials.has(status.material_name) && !replaced.length) throw new Error("材料已达20份，请移除部分材料后重新添加。");
      for (const [oldId, old] of replaced) {
        materials.delete(old.material_name);
        window.LabWorkspace.replaceTopologyImage(old.material_name, status.material_name);
        screenshots.delete(oldId);
      }
      collection.set(id, status); materials.set(status.material_name, status.transcript);
      renderMaterials(); renderRecordingChoices(); await previewOperations();
      requestState("success", status.kind === "image" ? status.message : "录屏文字已提取，操作时间线已更新。");
      const clean = new URL(window.location.href); clean.searchParams.delete("recording"); window.history.replaceState(null, "", clean);
      return;
    }
    await new Promise(resolve => setTimeout(resolve, 1500));
  }
}
async function uploadRecording(file) {
  const image = /\.(png|jpe?g|webp)$/i.test(file.name), label = image ? "截图" : "录屏";
  if (!videoReady) throw new Error("请先安装requirements-replay.txt中的文字识别组件。");
  if (file.size > (image ? 20 : 80) * 1024 * 1024) throw new Error("单份" + label + "请保持在" + (image ? "20" : "80") + "MB以内。");
  const collection = image ? screenshots : recordings;
  const replacesScreenshot = image && [...screenshots.values()].some(item => item.name === file.name);
  if (collection.size >= (image ? 10 : 5) && !replacesScreenshot) throw new Error("一次排查最多添加10份截图、5份录屏。");
  if (materials.size >= 20 && !replacesScreenshot) throw new Error("一次诊断最多添加20份材料。");
  requestState("pending", "正在上传" + label + "…");
  try {
    const status = await new Promise((resolve, reject) => {
      const request = new XMLHttpRequest(); request.open("POST", "/api/recordings"); request.timeout = 180000;
      request.setRequestHeader("Content-Type", file.type || "application/octet-stream"); request.setRequestHeader("X-Recording-Name", encodeURIComponent(file.name));
      request.upload.addEventListener("progress", event => { if (event.lengthComputable) requestState("pending", "正在上传" + label + " · " + Math.round(event.loaded / event.total * 100) + "%"); });
      request.addEventListener("load", () => { try { const data = JSON.parse(request.responseText); request.status < 300 ? resolve(data) : reject(new Error(data.error || label + "上传失败")); } catch { reject(new Error(label + "上传未完成，请重试。")); } });
      request.addEventListener("error", () => reject(new Error(label + "连接中断，请重新上传。")));
      request.addEventListener("timeout", () => reject(new Error(label + "上传超时，请裁剪相关区域后上传。")));
      request.send(file);
    });
    await waitForRecording(status.id);
  } catch (error) { requestState("error", error.message); throw error; }
}

function requestState(state, text) {
  const status = $("request-status"); status.hidden = false; status.className = "request-status " + state;
  $("request-status-text").textContent = text;
  if (state !== "pending") { clearInterval(requestTimer); requestTimer = null; $("request-elapsed").textContent = ""; }
}
function nearConversationEnd() {
  const bottom = $("conversation").getBoundingClientRect().bottom;
  const dockTop = $("input-card").getBoundingClientRect().top;
  return bottom - Math.min(dockTop, window.innerHeight) < 80;
}
function showLatestReply() {
  $("chat-new-reply").hidden = true;
  $("conversation").querySelector(".chat-history > .chat-turn:last-child .chat-assistant")
    ?.scrollIntoView({block:"start"});
}
function pendingTurn(text) {
  const conversation = $("conversation");
  window.LabConversation.beginPending(conversation, {text, type:activeRequest?.type || "ask", materialCount:materials.size, started:activeRequest?.started || Date.now()});
  $("chat-new-reply").hidden = true;
  const dockTop = $("input-card").getBoundingClientRect().top;
  const belowDock = conversation.getBoundingClientRect().bottom - Math.min(dockTop, window.innerHeight);
  if (belowDock > 0) window.scrollBy(0, belowDock + 8);
}
function updatePendingTime() {
  if (!activeRequest) return;
  const seconds = Math.floor((Date.now() - activeRequest.started) / 1000);
  window.LabConversation.updatePending($("conversation"), {elapsed:seconds, hint:seconds < 20 ? null :
    Date.now() - activeRequest.lastActivity < 15000 ? "仍在处理，你可以先写下一条消息。" : "暂未收到新进展，正在等待服务响应；草稿会保留。"});
}
function beginRequest(type, text) {
  window.LabWorkspace.showDiagnosis();
  requestFailed = false;
  activeRequest = {type, text, sessionId, execution:window.LabExecution.initial(sessionId), started:Date.now(), lastActivity:Date.now(), received:false}; setBusy(true);
  dismissToast(); $("message").textContent = ""; $("request-status").hidden = true;
  $("task-status-bar").append($("processing-progress"));
  window.LabConversation.renderProgress($("processing-events"), []);
  $("processing-progress").hidden = false;
  $("processing-progress").open = false;
  $("empty-result").hidden = true; $("analysis-result").hidden = false;
  syncWorkspaceLayout();
  $("analysis-overview").hidden = !sessionId;
  pendingTurn(text);
  clearInterval(requestTimer); requestTimer = setInterval(updatePendingTime,1000);
  return activeRequest;
}
function finishRequest(state, text) {
  requestFailed = state === "error";
  clearInterval(requestTimer); requestTimer = null;
  $("request-status").hidden = true; setBusy(false);
  const progress = $("processing-progress");
  progress.open = false;
  progress.hidden = !$("processing-events").children.length;
  if (state === "success") $("analysis-details-body").append(progress);
  if (state === "cancelled") {
    window.LabConversation.stopPending($("conversation"), text);
    message(text);
  }
  if (state === "error" && activeRequest) {
    window.LabConversation.removeLastFailure($("conversation"), activeRequest.text);
    if (!$("conversation").querySelector(".chat-transient")) pendingTurn(activeRequest.text);
    const failed = {...activeRequest};
    window.LabConversation.updatePending($("conversation"), {delivered:activeRequest.received});
    window.LabConversation.failPending($("conversation"), text,
      () => failed.type === "analyze" ? submitAnalysis() : performInteraction(failed.type, failed.text));
    if (failed.type === "ask" && !window.LabConversation.getDraft($("conversation-composer")).trim()) {
      window.LabConversation.setDraft($("conversation-composer"), failed.text);
    }
  }
}
function diagnosisFailure(error) {
  return ["TimeoutError", "AbortError"].includes(error.name) ? "等待回复超时。请先查看历史记录是否已有结果，再决定是否重新发送。" : error.message;
}
async function performInteraction(type, text) {
  if (busy) return;
  let request;
  try {
    const input = requestPayload(); input.interaction = {type, message:text};
    request = beginRequest(type, text);
    if (type === "ask" && window.LabConversation.getDraft($("conversation-composer")).trim() === text) window.LabConversation.setDraft($("conversation-composer"), "");
    const result = await diagnose(input);
    if (activeRequest !== request) return;
    showResult(result, input);
    if (result.llm?.status === "cancelled") finishRequest("cancelled", result.llm.message);
    else if (result.llm?.status === "ok") {
      finishRequest("success", {ask:"回复已生成，已显示在对话末尾。", repair:"修改步骤已生成。", update:"补充材料已处理，诊断已更新。", verify:"本轮复测核对完成，结果已更新。"}[type]);
    } else finishRequest("error", (result.llm?.message || "本次请求未完成。") + " 输入已保留，可以再次提交。");
  } catch (error) {
    if (request && activeRequest !== request) return;
    if (activeRequest) finishRequest(error.code === "task_stopped" ? "cancelled" : "error", diagnosisFailure(error) + " 输入已保留。");
    else message(error.message, true);
  } finally {
    if (request && activeRequest === request) { clearInterval(requestTimer); requestTimer = null; activeRequest = null; setBusy(false); }
  }
}

function renderConversation(turns) {
  const followReply = activeRequest && (!activeRequest.sessionId || nearConversationEnd());
  window.LabHistory.renderTurns(turns);
  $("chat-new-reply").hidden = !activeRequest || Boolean(followReply);
  if (followReply) showLatestReply();
}

function renderChecks(checks) {
  const container = $("verification-checks"); container.replaceChildren();
  const routes = checks.check_route_selection || [];
  container.hidden = !checks.compare_materials && !checks.check_submitted_pings?.pings?.length && !routes.length;
  if (checks.compare_materials) {
    const comparison = checks.compare_materials;
    container.append(element("strong", comparison.has_previous ? (comparison.changed ? "已对比本轮材料更新" : "当前材料与上一轮相同") : "已读取当前材料"));
    for (const change of comparison.changes) container.append(element("p", change.material + " · " + ({added:"新增",updated:"已更新",removed:"已移除"}[change.change] || change.change)));
  }
  if (checks.check_submitted_pings?.pings?.length) {
    const pings = checks.check_submitted_pings.pings;
    container.append(element("p", pings.length ? "已核对上传材料中的 " + pings.length + " 条 Ping 记录：" : "请补充包含收发统计的 Ping 输出。"));
    for (const ping of pings) {
      const material = ping.device;
      const origin = ping.test_device && ping.test_device !== material ? ping.test_device + " · " + material : material;
      const source = origin + (ping.source_address ? "（源 " + ping.source_address + "）" : "");
      container.append(element("p", source + " → " + ping.target + "：" + ping.sent + " 发 " + ping.received + " 收 · " +
        (ping.passed ? "该条观测通过" : "该条观测未通过"), ping.passed ? "check-pass" : "check-fail"));
    }
  }
  for (const lookup of routes) {
    container.append(element("p", lookup.detail));
    for (const citation of lookup.evidence) {
      const locate = element("button", citation.device + " 第" + citation.line + "行 ↗", "text-button"); locate.type = "button";
      locate.addEventListener("click", () => locateCitation(citation));
      container.append(locate);
    }
  }
}
function renderGoalsAndPlan(analysis, status) {
  const checks = analysis.goal_assessment?.checks || [];
  $("goals-section").hidden = !checks.length;
  $("goal-checks").replaceChildren();
  $("goals-summary").textContent = "已满足 " + checks.filter(check => check.status === "passed").length + " / " + checks.length + " 项 · 按实验说明逐项检查";
  for (const check of checks) {
    const row = element("div", undefined, "goal-check " + check.status);
    row.append(element("strong", check.title), element("span", {passed:"已满足", failed:"未满足", needs_evidence:"待补充输出"}[check.status], "tag"), element("p", check.detail));
    const details = element("details"); details.append(element("summary", "查看实验要求与检查依据"));
    for (const [label, citation] of [["实验要求", check.instruction], ...check.evidence.map(item => ["检查依据", item])]) {
      const locate = element("button", label + " · " + citation.device + " 第" + citation.line + "行 ↗", "text-button"); locate.type = "button";
      locate.addEventListener("click", () => locateCitation(citation));
      details.append(locate, element("pre", citation.quote));
    }
    row.append(details); $("goal-checks").append(row);
  }
  const plan = analysis.diagnostic_plan;
  const selected = plan?.selected;
  $("plan-section").hidden = !plan || analysis.outcome === "ready_for_retest" ||
    ["resolved_by_user_report", "verified_from_observations", "cancelled"].includes(status);
  $("diagnostic-plan").replaceChildren();
  if ($("plan-section").hidden) return;
  const container = $("diagnostic-plan");
  if (selected) container.append(element("strong", selected.device), element("pre", selected.command), element("p", selected.purpose));
  else container.append(element("strong", "检查规划结果"));
  container.append(element("p", plan.reason, "section-note"));
  for (const hypothesis of plan.hypotheses) {
    container.append(element("p", {active:"待检查", supported:"已有依据", ruled_out:"已排除"}[hypothesis.state] + " · " + hypothesis.title, "plan-hypothesis " + hypothesis.state));
  }
  const details = element("details"); details.append(element("summary", "比较候选检查与预期结果"));
  for (const test of plan.tests) {
    const row = element("div", undefined, "plan-alternative");
    row.append(element("strong", test.device + " · " + test.command), element("p", "可区分 " + test.pair_count + " 组原因 · 采集成本 " + test.cost));
    if (test.already_observed) row.append(element("span", "已提供输出", "tag"));
    for (const prediction of test.predictions) {
      const hypothesis = plan.hypotheses.find(item => item.id === prediction.hypothesis_id);
      row.append(element("p", (hypothesis?.title || prediction.hypothesis_id) + " → 预期 " + prediction.result));
    }
    details.append(row);
  }
  container.append(details);
}
function showResult(result, input, restoring = false) {
  const collected = result.collected_materials || {};
  if (!restoring) for (const [name, text] of Object.entries(collected)) materials.set(name, text);
  if (restoring || result.llm?.status === "ok") {
    submittedMaterials = {configs:{...input.configs, ...collected}, command_outputs:input.command_outputs};
    if (!restoring) roomNeedsReview = false;
  }
  window.LabLearning?.show(result);
  $("analysis-overview").hidden = false;
  if (restoring) $("processing-progress").hidden = true;
  window.LabPersonal.setResult(result);
  $("memory-used").hidden = !result.memory_used?.length;
  $("memory-used").textContent = "本轮参考记忆：" + (result.memory_used || []).map(item => item.title).join("、");
  sessionId = result.session_id;
  renderMaterials(!restoring && Object.keys(collected).length > 0);
  window.LabHistory.activate(sessionId);
  window.LabHistory.refresh();
  window.history.replaceState(null, "", window.LabWorkspace.sessionUrl(sessionId));
  $("empty-result").hidden = true; $("analysis-result").hidden = false; $("save-report").hidden = false;
  const analysis = result.investigation || {};
  renderOperationHistory(result.operation_history || {});
  renderRepairComparisons(result.repair_comparisons || []);
  const resolution = $("resolution-status"); resolution.replaceChildren();
  resolution.hidden = !["resolved_by_user_report", "verified_from_observations"].includes(result.status);
  if (!resolution.hidden) {
    resolution.append(element("strong", result.status === "resolved_by_user_report" ? "用户反馈已恢复" : "测试输出核验通过"));
    resolution.append(element("p", analysis.experiment_goal || "本次实验目标"));
    for (const evidence of analysis.verification?.evidence || []) resolution.append(element("p", "恢复反馈：" + evidence.quote));
  }
  renderProgress(result); renderTools(result); renderGoalsAndPlan(analysis, result.status);
  const ok = result.llm?.status === "ok";
  const intent = result.conversation?.at(-1)?.intent;
  $("result-state").textContent = ok ? (result.status === "verified_from_observations" && intent !== "ask" ? "本轮测试通过 · 排查完成" : {ask:"本次回复", repair:"修改步骤", verify:"本轮材料核对", update:"补充材料后的进展"}[intent] || "本次排查发现") : "本次分析尚未完成";
  if (result.llm?.status === "cancelled") $("result-state").textContent = "本轮已停止 · 材料与记录已保留";
  if (ok && result.status === "comparison_complete") $("result-state").textContent = "候选修复对照完成";
  if (result.status === "comparison_complete") $("diagnosis-progress").hidden = true;
  else $("diagnosis-progress").hidden = false;
  $("analysis-summary").textContent = ok ? analysis.summary || result.hint : result.llm?.message || result.hint;
  $("steps-section").hidden = !analysis.steps?.length;
  $("guidance-steps").replaceChildren();
  for (const step of analysis.steps || []) $("guidance-steps").append(element("li", step));
  renderChecks(result.interaction_checks || {});
  renderConversation(result.dialogue || result.conversation || [{intent:"analyze", user:defaultQuestion, assistant:analysis.reply || analysis.summary || result.hint}]);
  if (legacySession) {
    $("result-state").textContent = "早期规则诊断记录";
    $("conversation-count").textContent = `${result.dialogue?.length || 1} 轮对话 · 历史记录`;
  }
  $("hypotheses").replaceChildren();
  for (const hypothesis of analysis.hypotheses || []) {
    const item = element("section", undefined, "finding");
    item.append(element("span", "排查方向", "tag"), element("h3", hypothesis.title), element("p", hypothesis.reasoning));
    const detail = element("details"); detail.append(element("summary", "查看材料依据（" + hypothesis.evidence.length + "处）"));
    for (const citation of hypothesis.evidence) {
      const row = element("div", undefined, "citation");
      const locate = element("button", "定位原文 ↗", "text-button"); locate.type = "button";
      locate.addEventListener("click", () => locateCitation(citation));
      row.append(element("p", citation.device + " · 第" + citation.line + "行"), element("pre", citation.quote), locate); detail.append(row);
    }
    item.append(detail); $("hypotheses").append(item);
  }
  $("evidence-requests").replaceChildren();
  const requests = analysis.pending_requests || analysis.evidence_requests || [];
  $("requests-section").hidden = !requests.length;
  for (const [index, request] of requests.entries()) {
    const row = element("div", undefined, "request");
    row.append(element("strong", request.device), element("p", request.information), element("p", request.why, "request-reason"));
    const add = element("button", "补充这份材料", "text-button"); add.type = "button";
    const panel = element("div"); panel.hidden = true;
    const label = element("label", "补充材料 " + (index + 1)); label.htmlFor = "request-material-" + index;
    const input = element("textarea"); input.id = label.htmlFor; input.rows = 4; input.placeholder = "粘贴采集到的输出，也可以说明当前还无法提供的情况…";
    const submit = element("button", "提交并继续排查", "send-button evidence-submit"); submit.type = "button";
    add.addEventListener("click", () => { panel.hidden = !panel.hidden; if (!panel.hidden) input.focus(); });
    submit.addEventListener("click", async () => {
      if (!input.value.trim()) { input.focus(); return message("请先粘贴这项材料。", true); }
      if (materials.size >= 20 || input.value.length > 200000) return message("请精简这次补充的内容。", true);
      let name; do { name = request.device.slice(0, 60) + "-补充" + (++pasteNumber) + ".log"; } while (materials.has(name));
      materials.set(name, input.value); evidenceKind = "user_submitted"; renderMaterials();
      await performInteraction("update", "我已补充 " + request.device + " 的材料，请继续验证：" + request.information);
    });
    panel.append(label, input, submit); row.append(add, panel); $("evidence-requests").append(row);
  }
  $("references-section").hidden = !result.knowledge?.length;
  $("references").replaceChildren();
  for (const document of result.knowledge || []) {
    const reference = element("div"); reference.append(element("p", document.title), element("p", document.content));
    const original = element("button", "查看资料原文", "text-button"); original.type = "button";
    original.addEventListener("click", () => window.LabKnowledge.showPassage(document)); reference.append(original);
    reference.append(element("p", [document.version, "第" + document.line_start + "～" + document.line_end + "行", document.source_name].filter(Boolean).join(" · "), "source-location"));
    if (/^https?:\/\//i.test(document.reference_url || "")) {
      const link = element("a", "查看来源"); link.href = document.reference_url; link.target = "_blank"; link.rel = "noopener noreferrer"; reference.append(link);
    }
    $("references").append(reference);
  }
  updateSessionOverview(result, analysis);
}

function updateSessionOverview(result, analysis) {
  const bar = $("session-overview");
  const checks = analysis.goal_assessment?.checks || [];
  const passed = checks.filter(check => check.status === "passed").length;
  const status = result.llm?.status;
  const complete = ["verified_from_observations", "resolved_by_user_report", "comparison_complete"].includes(result.status);
  const label = status === "cancelled" ? "已停止" : status !== "ok" ? "未完成" :
    result.status === "comparison_complete" ? "对照完成" : complete ? "已达标" :
    analysis.outcome === "ready_for_retest" ? "待复测" : "排查中";
  const kind = status === "cancelled" ? "cancelled" : status !== "ok" ? "error" : complete ? "passed" : "active";
  const summary = checks.length ? label + ` · 目标 ${passed}/${checks.length}` : label;
  bar.replaceChildren(element("span", summary, "overview-chip is-" + kind));
  bar.hidden = label === "排查中" && !checks.length;
}

function resolvePastedMaterialName(text) {
  const match = text.match(/^\s*(?:<([A-Za-z0-9_-]{1,24})>|\[([A-Za-z0-9_-]{1,24})(?:-[^\]]+)?\]|([A-Za-z0-9_-]{1,24})[>#])/m);
  const device = match && (match[1] || match[2] || match[3]);
  let candidate;
  do {
    candidate = device ? `${device}-输出${++pasteNumber}.log` : `粘贴材料${++pasteNumber}.txt`;
  } while (materials.has(candidate));
  return candidate;
}

function submitFollowup(text) {
  syncComposerSend(text);
  if ($("analyze").disabled) return;
  if (text.trim()) performInteraction("ask", text.trim());
  else performInteraction("verify", "请对照刚补充的材料和上一轮结果，核对这一步是否通过。");
}
window.LabConversation.mountComposer($("conversation-composer"), submitFollowup);
$("problem").addEventListener("input", event => syncComposerSend(event.target.value));
$("problem").addEventListener("keydown", event => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  if (!event.repeat) $("analyze").click();
});
$("conversation-composer").addEventListener("input", event => {
  if (event.target.id === "followup-message") syncComposerSend(event.target.value);
});

$("open-replay-library").addEventListener("click", () => {
  window.LabHistory.closeDrawer();
  $("show-current-replay").hidden = $("process-section").hidden && $("repair-section").hidden;
  $("replay-library").showModal();
});
function showCurrentReplay() {
  $("replay-library").close();
  window.LabWorkspace.showDiagnosis();
  $("evidence-tab").click();
}
$("close-replay-library").addEventListener("click", () => $("replay-library").close());
$("show-current-replay").addEventListener("click", showCurrentReplay);
$("load-demo").addEventListener("click", async () => {
  if (!await loadDemo()) return;
  if ($("demo-case").value === "operation_history" && !$("process-section").hidden) showCurrentReplay();
  else $("replay-library").close();
});
$("load-demo-repair").addEventListener("click", () => loadDemo(true));
$("load-demo-final").addEventListener("click", () => loadDemo(true, true));
$("replay-recording").addEventListener("change", renderRecordingChoices);
$("operation-source-filter").addEventListener("change", filterOperationTimeline);
$("operation-issues-filter").addEventListener("change", filterOperationTimeline);
$("play-replay").addEventListener("click", () => {
  const video = $("replay-video");
  if (video.error) video.load();
  video.play().catch(() => { $("replay-status").textContent = "暂时无法播放。请点击“重新加载回放”，仍失败时刷新页面后重试。"; });
});
$("retry-replay").addEventListener("click", () => {
  ++replaySeek; const video = $("replay-video"); video.load();
  $("replay-status").textContent = "正在重新加载回放…";
  video.play().catch(() => { $("replay-status").textContent = "请等待加载后再点“播放回放”；仍失败时刷新页面重新载入示例。"; });
});
$("replay-video").addEventListener("loadedmetadata", () => { $("replay-status").textContent = "回放已就绪，可以播放或点击操作时间点。"; });
$("replay-video").addEventListener("playing", () => { $("replay-status").textContent = "正在播放回放。"; });
$("replay-video").addEventListener("error", () => {
  if ($("replay-video").getAttribute("src")) $("replay-status").textContent = "回放加载失败，点击“重新加载回放”重试。若网站访问已过期，请刷新页面重新登录。";
});
$("demo-case").addEventListener("change", () => setBusy(false));
$("choose-files").addEventListener("click", () => {
  $("attachment-menu").hidePopover();
  $("material-files").click();
});
$("manage-submitted-materials").addEventListener("click", () => {
  $("attachment-menu").hidePopover();
  $("submitted-material-dialog").showModal();
});
$("close-submitted-materials").addEventListener("click", () => $("submitted-material-dialog").close());
$("material-files").addEventListener("change", async event => { await addFiles(event.target.files); event.target.value = ""; });
$("drop-zone").addEventListener("paste", async event => {
  const images = [...(event.clipboardData?.items || [])].filter(item => item.kind === "file" && item.type.startsWith("image/"));
  if (!images.length) {
    const text = event.clipboardData?.getData("text/plain") || "";
    const deviceOutput = /^\s*(?:<[-\w]+>|\[[-\w]+(?:-[^\]]+)?\]|[-\w]+[>#])\s*\S/m.test(text);
    const multilineConfig = text.includes("\n") && /^\s*(?:(?:interface|router ospf|ospf|ip route|sysname|hostname|display|undo)\s+\S|#\s*$)/mi.test(text);
    if (!deviceOutput && !multilineConfig) return;
    event.preventDefault();
    if (busy) return message("当前请求结束后即可补充材料。");
    if (materials.size >= 20 || text.length > 200000) return message("每份材料最多 200 KB，本次最多 20 份。", true);
    materials.set(resolvePastedMaterialName(text), text);
    evidenceKind = "user_submitted";
    renderMaterials(); materialChanged(); previewOperations();
    return;
  }
  event.preventDefault();
  if (busy) return message("正在处理当前请求，完成后可继续粘贴截图。");
  const files = images.map((item, index) => {
    const file = item.getAsFile();
    if (!file) return null;
    const suffix = {"image/png":"png", "image/jpeg":"jpg", "image/webp":"webp"}[file.type];
    return new File([file], "粘贴截图-" + Date.now() + "-" + index + "." + (suffix || "unsupported"), {type:file.type});
  }).filter(Boolean);
  await addFiles(files);
});
$("close-screenshot").addEventListener("click", () => $("screenshot-dialog").close());
for (const type of ["dragenter", "dragover"]) $("drop-zone").addEventListener(type, event => { event.preventDefault(); if (!busy) $("drop-zone").classList.add("dragging"); });
$("drop-zone").addEventListener("dragleave", () => $("drop-zone").classList.remove("dragging"));
$("drop-zone").addEventListener("drop", async event => { event.preventDefault(); $("drop-zone").classList.remove("dragging"); await addFiles(event.dataTransfer.files); });
async function submitAnalysis(topologyReviewed = false) {
  if (busy) return;
  if (!topologyReviewed && !sessionId && !demoPresent() && materials.size) {
    window.LabWorkspace.reviewDiagnosis();
    return;
  }
  let request;
  try {
    const input = requestPayload(); request = beginRequest("analyze", input.question);
    const result = await diagnose(input);
    if (activeRequest !== request) return;
    showResult(result, input);
    finishRequest(result.llm?.status === "cancelled" ? "cancelled" : result.llm?.status === "ok" ? "success" : "error", result.llm?.status === "ok" ? "诊断完成，结果已显示并保存。" : (result.llm?.message || "本次诊断未完成。") + " 材料已保留，可以再次提交。");
  } catch (error) {
    if (request && activeRequest !== request) return;
    if (activeRequest) finishRequest(error.code === "task_stopped" ? "cancelled" : "error", diagnosisFailure(error) + " 材料已保留。");
    else message(error.message, true);
  } finally {
    if (request && activeRequest === request) { clearInterval(requestTimer); requestTimer = null; activeRequest = null; setBusy(false); }
  }
}
$("analyze").addEventListener("click", () => sessionId
  ? submitFollowup(window.LabConversation.getDraft($("conversation-composer")))
  : submitAnalysis());
for (const button of document.querySelectorAll("[data-intent]")) button.addEventListener("click", () => {
  const guided = window.LabLearning?.enabled();
  const text = {ask:"请解释当前疑点为什么会造成这个现象，用实验中的材料说明。",
    repair:guided ? "请接着当前实验步骤，引导我做下一个小动作，解释在哪里操作、应该观察什么。" : "请基于当前材料给出具体修改步骤，以及每一步之后应观察什么。",
    verify:guided ? "请比较新材料与上一轮观察，核对当前这一步的变化，说明依据并给一个下一步操作；缺少输出时，具体告诉我看哪里。" : "请沿用当前排查和实验目标，比较我补充的新材料与上一轮的改动，核对修改后的配置和实际测试输出；如果仍缺新输出，请明确指出需要补充什么。"}[button.dataset.intent];
  performInteraction(button.dataset.intent, text);
});
$("chat-new-reply").addEventListener("click", showLatestReply);
window.addEventListener("scroll", () => {
  const newReply = $("chat-new-reply");
  if (!newReply.hidden && !$("diagnosis-panel").hidden && nearConversationEnd()) newReply.hidden = true;
}, {passive:true});
$("new-diagnosis").addEventListener("click", () => {
  if (busy) return;
  window.LabLearning?.reset();
  window.LabDevices?.resetContext();
  ++previewNumber;
  window.LabPersonal.setResult(null);
  window.LabWorkspace.leave();
  sessionProblem = false; requestFailed = false; legacySession = false;
  window.LabHistory.activate(null); window.LabHistory.setSnapshot(null);
  $("analysis-details").open = false;
  restoreSubmittedMaterials({}); sessionId = null; evidenceKind = "user_submitted"; knowledgeScope = "default"; demoImport = null;
  submittedMaterials = {}; roomNeedsReview = false;
  $("submitted-material-dialog").close();
  recordings.clear(); screenshots.clear(); renderRecordingChoices(); renderOperationHistory({}); renderRepairComparisons([]);
  $("demo-case").value = "network_access";
  $("demo-status").textContent = "先带入故障材料，再点击“开始诊断”。";
  $("problem").value = "";
  if ($("session-overview")) { $("session-overview").hidden = true; $("session-overview").replaceChildren(); }
  window.LabConversation.setDraft($("conversation-composer"), ""); window.LabConversation.clear($("conversation"));
  $("analysis-result").hidden = true; $("empty-result").hidden = false; $("save-report").hidden = true;
  $("empty-result").querySelector("h3").textContent = "准备好材料，就可以开始。";
  $("empty-result").querySelector("p").textContent = "这里会显示问题原因、材料依据和下一步操作。";
  $("request-status").hidden = true;
  $("processing-progress").hidden = true; window.LabConversation.renderProgress($("processing-events"), []);
  window.history.replaceState(null, "", "/"); renderMaterials(); setBusy(false); message("");
  window.LabWorkspace.preview();
});
$("save-report").addEventListener("click", async () => {
  $("save-report").disabled = true;
  try {
    const report = await api("/api/export", {session_id:sessionId});
    if (online) {
      const url = URL.createObjectURL(new Blob([report.markdown], {type:"text/markdown;charset=utf-8"}));
      const link = element("a"); link.href = url; link.download = report.filename;
      document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      message("实验报告已下载。");
    } else message("实验报告已保存到项目文件夹。");
  }
  catch (error) { message(error.message, true); }
  finally { $("save-report").disabled = false; }
});
async function connectService() {
  const wakeup = setTimeout(() => { serviceState = "starting"; serviceStatus(); message("服务正在启动，连接成功后即可诊断。"); }, 4000);
  try {
    for (let attempt = 0; attempt < 3; attempt++) {
      try { return await api("/api/health", undefined, {signal:AbortSignal.timeout(30000)}); }
      catch (error) {
        if (attempt === 2 || (error.status && ![502,503,504].includes(error.status))) throw error;
        serviceState = "starting"; serviceStatus(); message("服务正在启动，正在重新连接…");
        await new Promise(resolve => setTimeout(resolve, 1500));
      }
    }
  } finally { clearTimeout(wakeup); }
}
async function restoreTask() {
  let task;
  try { task = await window.LabTasks.restore(); }
  catch (error) { message("任务状态暂未恢复：" + error.message, true); return false; }
  if (!task) return false;
  const requestedSession = new URLSearchParams(location.search).get("session");
  const taskSession = task.session_id || task.input?.session_id || null;
  if (requestedSession && requestedSession !== taskSession) return false;
  if (task.input.room_id && task.input.room_id !== roomHeaders()["X-LabAgent-Room"]) return false;
  restoreSubmittedMaterials(task.input);
  recordings.clear(); screenshots.clear();
  $("problem").value = task.input.question === defaultQuestion ? "" : task.input.question || "";
  knowledgeScope = task.input.knowledge_scope || "default"; evidenceKind = task.input.evidence_kind || "user_submitted";
  for (const id of task.input.recordings || []) {
    try { const media = await api("/api/recordings/" + id); (media.kind === "image" ? screenshots : recordings).set(id, media); } catch {}
  }
  renderRecordingChoices(); renderMaterials(); void previewOperations();
  const type = task.input.interaction?.type || "analyze", text = task.input.interaction?.message || task.input.question || "继续处理实验材料";
  const request = beginRequest(type, text); request.taskId = task.id;
  try {
    const result = await window.LabTasks.watch(task.id, request, task);
    if (activeRequest !== request) return true;
    showResult(result, task.input);
    finishRequest(result.llm?.status === "cancelled" ? "cancelled" : result.llm?.status === "ok" ? "success" : "error",
      result.llm?.message || "已恢复本轮结果，未重新发起检查。");
  } catch (error) {
    if (activeRequest === request) finishRequest(error.code === "task_stopped" ? "cancelled" : "error", error.message);
  } finally {
    if (activeRequest === request) { clearInterval(requestTimer); requestTimer = null; activeRequest = null; setBusy(false); }
  }
  return true;
}
async function start() {
  const assistantOptions = {api, busy:() => busy || materialLoading,
    setCollecting:value => { materialLoading = value; setBusy(value); },
    ask:(text, type = "ask") => {
      if (busy || materialLoading) return;
      if (sessionId) performInteraction(type, text);
      else {
        const current = $("problem").value.trim();
        if (!current && !materials.size) { message("先说说正在做什么、卡在哪里，或添加实验说明。"); $("problem").focus(); return; }
        $("problem").value = (current ? current + "\n\n" : "") + text;
        syncComposerSend();
        $("analyze").click();
      }
    },
    addMaterials:incoming => {
      const next = new Map(materials);
      for (const [name, text] of Object.entries(incoming)) next.set(name, text);
      if (next.size > 20) throw new Error("当前材料已满20份，请先精简材料。");
      for (const [name, text] of Object.entries(incoming)) materials.set(name, text);
      evidenceKind = "user_submitted"; renderMaterials(); materialChanged("设备输出已加入，可在当前会话核对这一步。");
    }};
  window.LabDevices?.init(assistantOptions);
  await window.LabLearning?.init(assistantOptions);

  const health = await connectService(); serviceState = "ready"; diagnosisBackend = health.diagnosis_backend || "local"; modelReady = health.diagnosis_configured ?? health.llm_configured; online = health.online; videoReady = health.replay_available; setBusy(false);
  if (online) {
    $("report-label").textContent = "下载实验报告";
  }
  window.LabHistory.refresh();
  if (await window.LabWorkspace.start()) { await restoreTask(); return; }
  const savedSession = new URLSearchParams(window.location.search).get("session");
  if (savedSession && /^[a-f0-9]{32}$/.test(savedSession)) {
    let saved;
    try { saved = await api("/api/sessions/" + savedSession); }
    catch (error) {
      if (error.status !== 404) throw error;
      sessionProblem = true; setBusy(false);
      $("empty-result").querySelector("h3").textContent = "这次会话已失效";
      $("empty-result").querySelector("p").textContent = "服务已连接。点击“新的排查”，重新提供材料后即可继续。";
      return message("这次会话已不存在。请点击“新的排查”并重新提供材料。", true);
    }
    const latest = saved.attempts[saved.attempts.length - 1];
    restoreSubmittedMaterials(latest.input);
    $("problem").value = latest.input.question === defaultQuestion ? "" : latest.input.question || "";
    knowledgeScope = latest.input.knowledge_scope || "default"; evidenceKind = latest.input.evidence_kind || "user_submitted";
    for (const id of latest.input.recordings || []) {
      try { const media = await api("/api/recordings/" + id); (media.kind === "image" ? screenshots : recordings).set(id, media); } catch (error) { message(error.message, true); }
    }
    renderRecordingChoices();
    restoreDemo(saved.attempts);
    renderMaterials();
    window.LabWorkspace.preview();
    legacySession = latest.input.diagnostic_mode !== "open_network";
    window.LabHistory.setSnapshot(saved);
    showResult({...latest.result, dialogue:saved.dialogue, session_id:savedSession}, latest.input, true); setBusy(false);
    message(legacySession ? "已打开早期规则诊断记录。可查看对话与报告，点击“新对话”开始新的排查。" : "已恢复完整对话，可以继续交流或补充材料。");
    if (matchMedia("(max-width:1100px)").matches) $("dialogue-section").scrollIntoView({block:"start"});
  }
  if (await restoreTask()) return;
  const pendingRecording = new URLSearchParams(window.location.search).get("recording");
  if (pendingRecording && /^[a-f0-9]{32}$/.test(pendingRecording)) {
    setBusy(true);
    try { await waitForRecording(pendingRecording); message("材料识别已恢复，可在当前会话继续排查。"); }
    catch (error) { requestState("error", error.message); message(error.message, true); }
    finally { setBusy(false); }
  }
  if (!modelReady) message(diagnosisBackend === "agentarts" ? "请由项目维护者配置华为云调用地址和认证凭证，完成后刷新页面即可。" : "请由项目维护者先配置模型服务，配置完成后刷新页面即可。", true);
}
window.LabWorkspace.init({api, element, message, materials, recordings, screenshots,
  busy:() => busy, question:() => $("problem").value, session:() => sessionId,
  apply:(room, replace = true) => {
    if (replace) {
      materialScope++;
      restoreSubmittedMaterials({configs:Object.fromEntries(Object.entries(room.materials).map(([name, entry]) => [name, entry.content]))});
      $("problem").value = room.question;
    }
    renderMaterials(); previewOperations();
  },
  restore:async (room, isCurrent = () => true) => {
    recordings.clear(); screenshots.clear();
    for (const id of room.recordings) {
      try {
        const media = await api("/api/recordings/" + id);
        if (!isCurrent()) return;
        if (!room.materials[media.material_name]) continue;
        const collection = media.kind === "image" ? screenshots : recordings;
        for (const [oldId, old] of collection) if (old.material_name === media.material_name) collection.delete(oldId);
        collection.set(id, media);
      } catch {}
    }
    if (!isCurrent()) return;
    renderMaterials(); renderRecordingChoices();
    if (!room.session) {
      sessionId = null; submittedMaterials = {}; roomNeedsReview = false;
      renderMaterials(); window.LabHistory.activate(null); window.LabHistory.setSnapshot(null);
      $("session-overview").hidden = true;
      window.LabConversation.clear($("conversation")); window.LabConversation.setDraft($("conversation-composer"), "");
      $("analysis-result").hidden = true; $("empty-result").hidden = false; $("save-report").hidden = true;
      setBusy(false); return;
    }
    const saved = await api("/api/sessions/" + room.session.session_id);
    if (!isCurrent()) return;
    const latest = saved.attempts.at(-1);
    knowledgeScope = latest.input.knowledge_scope || "default";
    legacySession = false; window.LabHistory.setSnapshot(saved);
    roomNeedsReview = room.session.revision !== room.revision;
    showResult({...latest.result, dialogue:saved.dialogue, session_id:room.session.session_id}, latest.input, true); setBusy(false);
  },
  locate:locateCitation,
  imageUrl:mediaUrl,
  openScreenshot:showScreenshot,
  pickMaterials:() => $("material-files").click(),
  materialsChanged:() => { renderMaterials(); materialChanged(); },
  analyze:() => submitAnalysis(true),
  ask:text => { if (sessionId) performInteraction("ask", text); else { $("problem").value = text; syncComposerSend(); $("problem").focus(); } },
  challenge:demo => {
    if (busy || sessionId || materials.size) return message("点击“新的排查”后，可载入找错练习。", true), false;
    for (const [name,text] of Object.entries(demo.materials)) materials.set(name,text);
    $("problem").value = demo.question; evidenceKind = "demo"; renderMaterials(); previewOperations(); return true;
  }});
async function refreshWorkspace() {
  const saved = await api("/api/workspace");
  $("workspace-status").textContent = `已保存 ${saved.sessions} 个会话、${saved.rooms} 个协作实验、${saved.recordings} 份图片或录屏、${saved.documents} 份课程资料。`;
  if (saved.persistence?.message) $("workspace-status").textContent += ` 云端：${saved.persistence.message}`;
  showCloudSave(saved.persistence);
  $("restore-workspace").disabled = busy || workspaceTransfer || !saved.can_restore;
}
function showCloudSave(saved) {
  const labels = {local:"保存在当前服务端 · 可下载工作区备份", pending:"已保存到服务端 · 等待云端同步", saving:"正在保存到云端…", saved:"已保存到云端", error:"云端保存失败 · 稍后自动重试", conflict:"云端版本冲突 · 请联系维护人员"};
  const status = $("cloud-save-status");
  status.textContent = labels[saved?.state] || labels.local;
  status.title = saved?.message || (saved?.last_saved ? `最近云端保存：${new Date(saved.last_saved).toLocaleString()}` : "");
  status.dataset.state = saved?.state || "local";
}
async function refreshCloudSave() {
  try { showCloudSave(await api("/api/persistence")); }
  catch { $("cloud-save-status").textContent = "暂时无法确认云端保存状态"; }
}
refreshCloudSave();
setInterval(() => { if (!document.hidden) refreshCloudSave(); }, 10000);
$("workspace-backup").addEventListener("toggle", () => {
  if ($("workspace-backup").open && !workspaceTransfer) refreshWorkspace().catch(error => { $("workspace-status").textContent = error.message; });
});
async function transferWorkspace(path, file) {
  if (busy || workspaceTransfer) return;
  workspaceTransfer = true;
  let transferError = "";
  for (const id of ["download-workspace", "restore-workspace", "workspace-file"]) $(id).disabled = true;
  $("workspace-status").textContent = file ? "正在上传并恢复工作区…" : "正在准备工作区备份…";
  try {
    const response = await fetch(path, {method:"POST", ...(file ? {body:file} : {}), headers:{...(file ? {"Content-Type":"application/zip"} : {}),
      "X-LabAgent-Maintenance":$("maintenance-password").value}});
    if (!response.ok) {
      const error = await response.json();
      throw new Error(error.error || "备份操作未完成，请稍后重试。");
    }
    if (file) {
      await response.json();
      window.LabHistory.refresh();
      const sessions = await api("/api/sessions");
      const list = $("restored-sessions"); list.replaceChildren(); list.hidden = false;
      for (const session of sessions) {
        const link = element("a", `打开恢复的实验 · ${session.session_id.slice(0, 8)}`);
        link.href = "?session=" + encodeURIComponent(session.session_id); list.append(link);
      }
      message("工作区已恢复，原协作邀请链接可以继续使用。");
    } else {
      if (!(response.headers.get("Content-Type") || "").includes("application/zip")) throw new Error("服务尚未返回备份文件，请稍后重试。");
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a"); link.href = url; link.download = "labagent-workspace.zip"; link.click();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
      message("工作区备份已下载，请保存好这个文件。");
    }
  } catch (error) { transferError = error.message; $("workspace-status").textContent = error.message; message(error.message, true); }
  finally {
    workspaceTransfer = false;
    $("maintenance-password").value = "";
    $("download-workspace").disabled = busy;
    $("workspace-file").disabled = busy; $("workspace-file").value = "";
    $("restore-workspace").disabled = busy;
    try { await refreshWorkspace(); } catch (error) { transferError = transferError || error.message; }
    if (transferError) $("workspace-status").textContent = transferError;
  }
}
$("download-workspace").addEventListener("click", () => transferWorkspace("/api/workspace/backup"));
$("restore-workspace").addEventListener("click", () => $("workspace-file").click());
$("workspace-file").addEventListener("change", event => {
  const file = event.target.files[0];
  if (file) transferWorkspace("/api/workspace/restore", file);
});
function initThemeToggle() {
  const button = $("theme-toggle");
  if (!button) return;
  let theme = "light";
  try {
    const saved = localStorage.getItem("labagent-theme");
    if (saved === "dark" || saved === "light") theme = saved;
  } catch {}
  const applyTheme = next => {
    theme = next;
    document.documentElement.dataset.theme = theme;
    button.setAttribute("aria-pressed", String(theme === "dark"));
    button.title = theme === "dark" ? "切换为浅色主题" : "切换为深色主题";
    try { localStorage.setItem("labagent-theme", theme); } catch {}
  };
  applyTheme(theme);
  button.addEventListener("click", () => applyTheme(theme === "dark" ? "light" : "dark"));
}
initThemeToggle();
window.LabHistory.init({api,element,message,busy:() => busy,showScreenshot,mediaUrl,
  newConversation:() => $("new-diagnosis").click(), showDiagnosis:() => window.LabWorkspace.showDiagnosis()});
window.LabKnowledge.init({api,element,message,busy:() => busy,scope:() => knowledgeScope,setScope:scope => {
  knowledgeScope = scope;
  if (sessionId) $("result-state").textContent = "参考资料已更新 · 下方为上一次分析";
}});
window.LabPersonal.init({api,element,message,identityChanged:() => window.LabDevices?.reset(),afterSignIn:() => window.LabDevices?.afterSignIn(),busy:() => busy || workspaceTransfer,
  newConversation:() => { window.LabHistory.reset(); $("new-diagnosis").click(); }, refreshHistory:() => window.LabHistory.refresh(),
  question:() => $("problem").value, shared:() => Boolean(roomHeaders()["X-LabAgent-Room"])});
window.LabTasks.init({api, headers:roomHeaders, progress:receiveProgress,
  waiting:text => window.LabConversation.updatePending($("conversation"), {message:text, delivered:true})});
start().catch(error => { serviceState = "unavailable"; modelReady = false; setBusy(false); message("暂时无法连接服务：" + error.message, true); });

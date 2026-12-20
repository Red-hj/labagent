"use strict";

const el = (id) => document.getElementById(id);
const isTeacherPage = location.pathname === "/teacher";
const statusText = { passed: "已达成", failed: "需处理", needs_evidence: "待取证" };
const connectionText = { online: "电脑已连接", waiting: "等待配对", offline: "电脑未连接" };
const goalKinds = {
  ospf_interface_area: "OSPF 接口区域", ospf_neighbor: "OSPF 邻居",
  route_protocol: "路由来源", reachability: "连通性",
  config_absent: "配置禁止项", config_contains: "配置必需项",
};
let code = new URLSearchParams(location.search).get("code") || "practice";
const authorizationParams = new URLSearchParams((location.hash || "").slice(1));
const authorizationRequest = authorizationParams.get("authorize");
const authorizationMode = authorizationParams.get("mode");
const authorizationProject = authorizationParams.get("project")?.slice(0, 120);
let authorization = /^[a-f0-9]{64}$/.test(authorizationRequest || "") ? authorizationRequest : null;
let studentRecord, detail, currentGoal, hintLevel = 1, selection = "", hintRequest = 0;
let studentScope = 0, studentRequest = 0, monitorRequest = 0, detailRequest = 0;
let checkPending = false, watchPending = false;
let pairingTicket;
const historyDrafts = new Map();

function initializeTheme() {
  const root = document.documentElement;
  if (!root) return;
  const toggle = el("classroom-theme-toggle");
  let theme = "light";
  try {
    if (localStorage.getItem("labagent-theme") === "dark") theme = "dark";
  } catch {}
  function apply(next) {
    theme = root.dataset.theme = next;
    toggle.ariaPressed = String(theme === "dark");
    toggle.title = theme === "dark" ? "切换为浅色主题" : "切换为深色主题";
  }
  apply(theme);
  toggle.addEventListener("click", () => {
    apply(theme === "dark" ? "light" : "dark");
    try { localStorage.setItem("labagent-theme", theme); } catch {}
  });
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const value = await response.json();
  if (!response.ok) throw Object.assign(new Error(value.error || "请求失败"), { status: response.status });
  return value;
}

function notice(message = "", error = false) {
  el("notice").textContent = message;
  el("notice").dataset.error = error;
  el("notice").hidden = !message;
}

function showRequestError(error) {
  if (error.status === 401) {
    clearPairing();
    setHidden("student-view", true);
    setHidden("teacher-view", true);
    setHidden("teacher-link", true);
    setTaskBadge("");
    setHidden("signin-callout", false);
    notice();
  } else {
    notice(error.message, true);
  }
}

function run(action) {
  return async (event) => {
    event.preventDefault();
    notice();
    try { await action(event); } catch (error) { showRequestError(error); }
  };
}

function setHidden(id, hidden) { el(id).hidden = hidden; }
const localTime = (value) => value ? new Date(value).toLocaleTimeString() : "";
const maxHint = (record) => Math.max(1, ...Object.values(record.levels));

function currentSample(record) {
  return record.active && record.connection === "online" && record.sample_current === true;
}

function historical(record) {
  return record?.grade?.score != null && !currentSample(record);
}

function sampleLabel(record) {
  if (record.connection === "offline") return record.active ? "监测暂时中断" : "电脑未连接";
  if (record.connection === "waiting") return "等待配对";
  if (!record.active) return "未开启监测";
  if (!currentSample(record)) return "等待本轮采集";
  return record.last_read_at && record.last_read_at === record.last_sample_at ? "已采集" : "本轮无设备回显";
}

function sampleSummary(record) {
  return sampleLabel(record) + (historical(record) ? " · 仅供历史核对" : "");
}

function setTaskBadge(label) {
  el("active-task-badge").textContent = label;
  setHidden("active-task-badge", !label);
}

function graphElement(tag, attributes, text) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (text) node.textContent = text;
  return node;
}

function renderTopology(container, record, checks, focusGoal) {
  const snapshot = record.snapshot;
  const historyOnly = historical(record);
  const topology = snapshot?.topology || record.assignment.topology_preview || {};
  const links = topology.edges || [];
  const devices = new Map(record.assignment.goals.map(({ device }) => [device.toLowerCase(), { id: device, interfaces: [] }]));
  for (const device of topology.nodes || []) devices.set(device.id.toLowerCase(), device);
  const nodes = [...devices.values()];
  if (!nodes.length) {
    container.replaceChildren(element("p", "等待实验设备。", "empty-state"));
    return;
  }

  const neighbors = new Map(nodes.map(({ id }) => [id, []]));
  for (const { source, target } of links) {
    neighbors.get(source)?.push(target);
    neighbors.get(target)?.push(source);
  }
  const columns = new Map();
  const level = new Map();
  const root = [...nodes].sort((a, b) => neighbors.get(b.id).length - neighbors.get(a.id).length)[0];
  let column = 0;
  for (const { id } of [root, ...nodes]) {
    if (level.has(id)) continue;
    level.set(id, column);
    const queue = [id];
    for (const node of queue) {
      const index = level.get(node);
      if (!columns.has(index)) columns.set(index, []);
      columns.get(index).push(node);
      for (const next of neighbors.get(node) || []) {
        if (level.has(next) || !neighbors.has(next)) continue;
        level.set(next, index + 1);
        queue.push(next);
      }
      column = Math.max(column, index + 1);
    }
  }
  const width = Math.max(340, columns.size * 190);
  const height = Math.max(118, Math.max(...[...columns.values()].map(group => group.length)) * 86 + 16);
  const positions = new Map();
  for (const [index, group] of columns) {
    group.forEach((id, row) => positions.set(id, {
      x: (index + 0.5) * width / columns.size,
      y: (row + 0.5) * height / group.length,
    }));
  }
  const svg = graphElement("svg", { viewBox: `0 0 ${width} ${height}`, role: "group", "aria-label": "设备与连线，选择设备查看状态" });
  svg.style.minWidth = width + "px";
  for (const { source, target, kind, label } of links) {
    const a = positions.get(source), b = positions.get(target);
    if (!a || !b) continue;
    const line = graphElement("line", { x1: a.x, y1: a.y, x2: b.x, y2: b.y, "data-kind": kind });
    line.append(graphElement("title", {}, [source + " ↔ " + target, kind === "subnet" ? "同网段推断 " + label : "任务拓扑连线"].join(" · ")));
    svg.append(line);
  }

  const details = element("div", null, "classroom-map-detail");
  let selection;
  const markers = new Map();
  function showDevice(device) {
    selection?.setAttribute("aria-pressed", "false");
    selection = markers.get(device.id);
    selection?.setAttribute("aria-pressed", "true");
    const ids = neighbors.get(device.id);
    const ports = [...new Map(device.interfaces.map(port => [port.address + "/" + port.prefix, port])).values()];
    const goals = checks.filter(check => check.device.toLowerCase() === device.id.toLowerCase());
    details.replaceChildren(element("strong", device.id), element("p", ids.length ? "连接 " + ids.join("、") : "拓扑中暂无已知连线"));
    if (ports.length) {
      const list = element("ul", null, "map-ports");
      for (const port of ports) {
        list.append(element("li", [port.name, port.address + "/" + port.prefix,
          port.physical ? port.physical + "/" + port.protocol : ""].filter(Boolean).join(" · ")));
      }
      details.append(list);
    }
    for (const goal of goals) {
      const row = element("div", null, "map-goal");
      const title = (historyOnly ? "上次" : "") + statusText[goal.status] + " · " + goal.title;
      if (focusGoal && goal.status !== "passed") {
        const button = element("button", title, "map-goal-action");
        button.type = "button";
        button.addEventListener("click", () => focusGoal(goal));
        row.append(button);
      } else {
        row.append(element("strong", title));
      }
      if (goal.detail) row.append(element("p", goal.detail));
      details.append(row);
    }
  }

  for (const device of nodes) {
    const { id, interfaces } = device;
    const { x, y } = positions.get(id);
    const observed = Object.entries(snapshot?.devices || {}).find(([name]) => name.toLowerCase() === id.toLowerCase())?.[1];
    const results = checks.filter(check => check.device.toLowerCase() === id.toLowerCase());
    const failed = results.some(check => check.status === "failed");
    const passed = results.length && results.every(check => check.status === "passed");
    const hub = /^(?:CLOUD|HUB|SW|LSW)\d+$/i.test(id) && observed == null;
    const port = interfaces.find(item => item.physical && !/^loopback/i.test(item.name)) || interfaces[0];
    const state = historyOnly && !hub ? "上次采集 · 待复测" : observed === false ? "无设备回显" : failed ? "有验收异常" :
      passed ? `${results.length} 项通过` : observed ? "已读 · 待验收" : hub ? "拓扑转接节点" : "未采集";
    const label = id.length > 13 ? id.slice(0, 12) + "…" : id;
    const group = graphElement("g", { role: "button", tabindex: 0, "aria-label": id + " · " + state,
      "aria-pressed": "false", "data-state": historyOnly ? "waiting" : observed === false ? "missing" : failed ? "failed" : passed ? "passed" : "waiting" });
    group.append(graphElement("rect", { x: x - 72, y: y - 34, width: 144, height: 68, rx: 10 }),
      graphElement("text", { x, y: y - 11, "text-anchor": "middle", class: "graph-label" }, label),
      graphElement("text", { x, y: y + 7, "text-anchor": "middle" }, state));
    if (port) group.append(graphElement("text", { x, y: y + 23, "text-anchor": "middle", class: "graph-address" }, port.address + "/" + port.prefix));
    group.addEventListener("click", () => {
      container.dataset.device = id;
      showDevice(device);
    });
    group.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        container.dataset.device = id;
        showDevice(device);
      }
    });
    svg.append(group);
    markers.set(id, group);
  }

  const selected = container.dataset.device || checks.find(check => check.status === "failed")?.device;
  showDevice(devices.get(selected?.toLowerCase()) || nodes[0]);
  const graph = element("div", null, "classroom-graph");
  graph.append(svg);
  const legend = links.some(link => link.kind === "subnet") ? "虚线为同网段推断。点设备查看接口和验收。" :
    links.length ? "点设备查看接口、连线和验收。" : "等待连线材料。点设备查看接口和验收。";
  container.replaceChildren(graph, element("p", legend, "graph-legend"), details);
}

function renderEvidence(container, snapshot, goal, previous = container) {
  const expanded = new Set([...(previous?.querySelectorAll("details[open]") || [])].map((node) => node.dataset.key));
  const captures = snapshot?.captures || [];
  const refs = (snapshot?.checks || []).filter((check) => !goal || check.id === goal.id)
    .flatMap((check) => check.evidence);
  const excerpts = refs.map((ref) => evidenceLine(snapshot, ref)).join("\n");
  const children = excerpts ? [element("pre", excerpts, "evidence-excerpts")] : [];
  for (const capture of captures) {
    const item = element("details", null, "evidence-capture");
    item.dataset.key = capture.device + " " + capture.command;
    item.open = expanded.has(item.dataset.key);
    item.append(element("summary", item.dataset.key),
      element("pre", capture.lines.map((line, index) => `${index + 1}  ${line}`).join("\n")));
    children.push(item);
  }
  container.replaceChildren(...children);
  if (!children.length) container.append(element("p", "等待设备输出。", "empty-state"));
}

function evidenceLine(snapshot, ref) {
  const command = snapshot?.captures?.find((capture) => capture.source_id === ref.source_id)?.command;
  return [ref.device, command, `第 ${ref.line} 行  ${ref.quote}`].filter(Boolean).join(" · ");
}

function timelineLine(event) {
  const status = event.status === "error" ? (event.recovered ? "报错后重试通过" : event.error) :
    event.status === "returned" ? "收到回显" : "已输入";
  return [event.time_label, event.device, event.view_label, event.command, status].join(" · ");
}

function monitoringLine(event, assignment) {
  const goal = assignment.goals.find(item => item.id === event.goal);
  const goals = (event.goals || []).join("、");
  const devices = (event.devices || []).join("、");
  const labels = {
    watch_started: "开启实时监测",
    watch_stopped: "暂停实时监测",
    sample: `首次采样 · ${event.passed}/${event.total} 项通过`,
    retest: `自动复测 · ${event.passed}/${event.total} 项通过 · ${goals}`,
    configuration: `配置快照发生变化 · ${devices}`,
    devices: `设备回显可用性发生变化 · ${devices}`,
    hint: `查看 Lv${event.level} 提示 · ${event.title || goal?.title || ""}`,
    manual_check: `通过 MCP 手动核对 · ${goal?.title || ""}`,
    history: `补充终端记录 · ${event.count} 条命令`,
  };
  return [localTime(event.at), labels[event.kind]].filter(Boolean).join(" · ");
}

async function fetchHint(level) {
  const goal = currentGoal;
  if (!goal) return;
  const request = ++hintRequest;
  let result;
  try { result = await api("/api/classroom/hint", { code, goal: goal.id, level }); }
  catch (error) {
    if (request === hintRequest) throw error;
    return;
  }
  if (request !== hintRequest || currentGoal?.id !== goal.id) return;
  hintLevel = result.level;
  el("step-finding").textContent = result.finding;
  el("step-text").textContent = result.text;
  el("step-command").textContent = `${result.device} · ${result.command}`;
  setHidden("step-command-box", level === 1);
  setHidden("step-check", false);
  for (const button of el("levels").querySelectorAll("button")) button.setAttribute("aria-pressed", String(Number(button.dataset.level) === hintLevel));
}

function reportLines(record, name) {
  const lines = [`# ${record.assignment.title}`, "", name, "", record.assignment.description, "",
    code === "practice" ? "自主练习" : `任务码 ${code}`,
    `采集状态 ${sampleSummary(record)}`,
    `最近回传 ${record.last_sample_at || "暂无"}`,
    `最近设备回显 ${record.last_read_at || "暂无"}`, "",
    `${historical(record) ? "上次" : ""}目标完成度 ${record.grade.passed}/${record.grade.total}`,
    `结果分 ${record.grade.result}/60 · 过程分 ${record.grade.process}/40`,
    `最终分数 ${record.teacher_score ?? record.grade.score ?? "待采集"}`, record.feedback, "",
    historical(record) ? "## 上次设备验收" : "## 设备验收"];
  for (const check of record.snapshot?.checks || []) {
    lines.push("", `### ${check.title} · ${statusText[check.status]}`, check.detail);
    for (const ref of check.evidence) lines.push("- " + evidenceLine(record.snapshot, ref));
  }
  if (record.timeline?.length) lines.push("", "## 实验监测过程",
    ...record.timeline.map(event => "- " + monitoringLine(event, record.assignment)));
  if (record.history) lines.push("", "## 终端操作记录", `命令 ${record.history.event_count} 项，未恢复报错 ${record.history.unresolved_error_count} 项。`,
    ...record.history.events.map((event) => "- " + timelineLine(event)));
  return lines.join("\n");
}

function download(name, content, type) {
  const url = URL.createObjectURL(new Blob([content], { type }));
  const link = element("a");
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function renderCaptureStatus(record) {
  const timestamp = record.last_read_at || (record.snapshot?.captures?.length ? record.snapshot.updated_at : null);
  const waiting = record.connection === "online" && record.active && !currentSample(record);
  const devices = Object.values(record.snapshot?.devices || {});
  el("connection-dot").dataset.state = record.connection;
  const last = timestamp ? `${currentSample(record) ? "最近读到设备" : "上次设备回显"} ${localTime(timestamp)}` : "等待设备采集";
  const empty = currentSample(record) && !record.snapshot?.captures?.length;
  el("capture-time").textContent = waiting ? "等待读取本轮设备" : empty ? "本轮无设备回显" : last;
  el("mcp-devices-summary").textContent = devices.length
    ? `${historical(record) ? "上次采集" : "最近采集"} ${devices.filter(Boolean).length}/${devices.length} 台设备可读`
    : "等待读取设备控制台";
  el("mcp-captures-summary").textContent = `${record.snapshot?.captures?.length || 0} 条设备回显`;
}

function setPairingOpen(open) {
  setHidden("classroom-pairing", !open);
  el("open-pairing").setAttribute("aria-expanded", String(open));
}

function clearPairing(message = "") {
  pairingTicket = undefined;
  el("classroom-pairing-code").textContent = "";
  el("generate-pairing").textContent = "生成连接码";
  el("pairing-status").textContent = message;
  setHidden("pairing-code-row", true);
}

function renderPairing(record, prior) {
  const online = record.connection === "online";
  setHidden("open-pairing", online);
  if (online) {
    const focused = document.activeElement && (document.activeElement === el("open-pairing") ||
      el("classroom-pairing").contains(document.activeElement));
    clearPairing();
    setPairingOpen(false);
    if (focused) el("watch-button").focus();
    return;
  }
  if (pairingTicket && (Date.now() >= pairingTicket.expiresAt ||
      (prior?.connection === "waiting" && record.connection === "offline"))) {
    clearPairing("连接码已失效，请重新生成。");
  }
  const goals = record.assignment.goals;
  const devices = [...new Set(goals.map(goal => goal.device).filter(Boolean))];
  const pings = [...new Set(goals.filter(goal => goal.kind === "reachability")
    .map(goal => `${goal.device} → ${goal.target}`))];
  const text = [devices.length && `验收设备 ${devices.join("、")}`,
    pings.length && `Ping 目标 ${pings.join("、")}`].filter(Boolean).join("。 ");
  if (el("pairing-targets").textContent !== text) el("pairing-targets").textContent = text;
  setHidden("pairing-targets", !text);
}

function renderGoalFocus(goal) {
  const changed = currentGoal?.id !== goal?.id || currentGoal?.status !== goal?.status;
  currentGoal = goal;
  for (const button of el("goals").querySelectorAll(".goal-button")) {
    button.ariaPressed = String(button.dataset.goal === goal?.id);
  }
  renderEvidence(el("evidence"), studentRecord.snapshot, goal);
  if (goal && !changed) return;
  hintRequest++;
  const pending = !goal && historical(studentRecord);
  el("step-title").textContent = goal ? goal.title : pending ? "等待重新验收" : "实验目标全部达成";
  el("step-finding").textContent = "";
  el("step-text").textContent = goal ? "" : pending ? "上次已通过全部目标，收到新回显后再确认本轮结果。" : "可以下载本轮实验报告。";
  for (const id of ["step-check", "check-output"]) setHidden(id, true);
  setHidden("levels", !goal);
  if (!goal) return;
  for (const button of el("levels").querySelectorAll("button")) {
    button.hidden = Number(button.dataset.level) > studentRecord.assignment.hint_limit;
    button.ariaPressed = "false";
  }
  fetchHint(1).catch(showRequestError);
}

function renderStudent(record) {
  const prior = studentRecord;
  studentRecord = record;
  setHidden("signin-callout", true);
  setHidden("student-view", false);
  el("lab-title").textContent = record.assignment.title;
  el("lab-description").textContent = record.assignment.description;
  setHidden("watch-authorization", !authorization);
  const taskCode = code === "practice" ? "" : code;
  const validLaunch = code === "practice" || /^[A-Za-z0-9]{10}$/.test(code);
  setHidden("start-helper", !validLaunch || Boolean(authorization) || (record.active && record.connection === "online"));
  if (validLaunch) el("start-helper").href = "labagent-study://start?task=" + encodeURIComponent(code);
  el("student-task-chip").textContent = taskCode ? `任务 ${taskCode}` : "自主练习";
  setTaskBadge(taskCode ? `课堂任务 ${taskCode}` : "");
  const interrupted = record.active && record.connection === "offline";
  el("connection").textContent = interrupted ? "监测暂时中断 · 请保持连接器运行" :
    connectionText[record.connection] + (record.active && record.connection === "online" ? " · 正在监测" : "");
  renderCaptureStatus(record);
  el("watch-button").textContent = record.active ? "暂停实时监测" : "开启实时监测";
  el("watch-button").disabled = watchPending || record.watch_available === false || (record.connection !== "online" && !record.active);
  el("run-check").disabled = checkPending || record.watch_available === false || record.connection !== "online";
  renderPairing(record, prior);
  setHidden("teacher-link", !record.teacher);
  setHidden("practice-link", code === "practice");
  el("student-report").disabled = !record.snapshot;
  const grade = record.grade;
  const historyOnly = historical(record);
  el("student-grade").textContent = grade.score == null ? "等待实验验收" :
    `${historyOnly ? "上次" : ""}自动评分 ${grade.score} · 结果 ${grade.result}/60 · 过程 ${grade.process}/40` +
    (record.teacher_score == null ? "" : ` · 教师评分 ${record.teacher_score}`) +
    (record.feedback ? ` · ${record.feedback}` : "");
  el("progress").max = grade.total || 1;
  el("progress").value = historyOnly ? 0 : grade.passed;
  const count = `${grade.passed}/${grade.total}`;
  const pending = currentSample(record) && !record.snapshot?.captures?.length;
  el("progress-count").textContent = historyOnly ? `上次 ${count} · 待复测` : count + (pending ? " · 待取证" : " 已达成");
  if (prior?.snapshot?.updated_at === record.snapshot?.updated_at && prior?.assignment.title === record.assignment.title &&
      historical(prior) === historyOnly) return;
  const checks = record.snapshot?.checks || record.assignment.goals.map((goal) => ({ ...goal, status: "needs_evidence" }));
  renderTopology(el("topology"), record, checks, renderGoalFocus);
  el("goals").replaceChildren(...checks.map((item) => {
    const row = element("li");
    const state = element("span", (historyOnly ? "上次" : "") + statusText[item.status], "state");
    state.dataset.state = historyOnly ? "waiting" : item.status;
    const title = element("span", item.title);
    if (item.status === "passed") {
      row.append(title, state);
    } else {
      const button = element("button", null, "goal-button");
      button.type = "button";
      button.dataset.goal = item.id;
      button.append(title, state);
      button.addEventListener("click", () => {
        notice();
        renderGoalFocus(item);
      });
      row.append(button);
    }
    return row;
  }));
  const focus = checks.find((item) => item.id === currentGoal?.id && item.status !== "passed")
    || checks.find((item) => item.status === "failed")
    || checks.find((item) => item.status === "needs_evidence");
  renderGoalFocus(focus);
}

async function refreshStudent() {
  const request = ++studentRequest, scope = studentScope;
  let value;
  try {
    value = await api("/api/classroom/student?code=" + encodeURIComponent(code));
  } catch (error) {
    if (request !== studentRequest || scope !== studentScope) return;
    if (studentRecord) {
      renderStudent({ ...studentRecord, sample_current: false });
      el("connection").textContent = "刷新失败 · 等待重新连接";
      el("connection-dot").dataset.state = "offline";
    }
    throw error;
  }
  if (request !== studentRequest || scope !== studentScope) return;
  renderStudent(value);
  return value;
}

function switchStudentTask(nextCode) {
  const historyField = el("history-text");
  if (historyField.value) historyDrafts.set(code, historyField.value);
  else historyDrafts.delete(code);
  code = nextCode;
  historyField.value = historyDrafts.get(code) || "";
  studentScope++;
  hintRequest++;
  studentRecord = currentGoal = undefined;
  setTaskBadge("");
  el("student-task-chip").textContent = nextCode === "practice" ? "自主练习" : `任务 ${nextCode}`;
  el("lab-title").textContent = "正在加载实验";
  el("step-title").textContent = "等待实验目标";
  for (const id of ["lab-description", "step-finding", "step-text", "student-grade"]) {
    el(id).textContent = "";
  }
  el("connection").textContent = "正在检查实验电脑连接…";
  el("pairing-targets").textContent = "";
  setHidden("pairing-targets", true);
  el("progress-count").textContent = "0/0 已达成";
  renderCaptureStatus({ connection: "offline" });
  el("progress").value = 0;
  for (const id of ["topology", "goals", "evidence"]) el(id).replaceChildren();
  delete el("topology").dataset.device;
  for (const id of ["levels", "step-check", "check-output"]) setHidden(id, true);
  for (const id of ["watch-button", "run-check", "student-report"]) el(id).disabled = true;
}

function goalEditor(values = {}) {
  const fieldset = element("fieldset");
  fieldset.append(element("legend", "验收目标"));
  const grid = element("div", null, "goal-fields");
  for (const [name, label] of Object.entries({ title: "目标名称", kind: "验收类型", device: "设备", target: "目标参数", expected: "期望值" })) {
    const field = element("label", label);
    const input = element(name === "kind" ? "select" : "input");
    input.name = name;
    input.required = name !== "expected";
    if (name === "kind") {
      for (const [value, text] of Object.entries(goalKinds)) {
        const option = element("option", text);
        option.value = value;
        input.append(option);
      }
    } else {
      input.maxLength = 300;
    }
    if (values[name]) input.value = values[name];
    field.append(input);
    grid.append(field);
  }
  const remove = element("button", "删除目标");
  remove.type = "button";
  remove.addEventListener("click", () => {
    if (el("goal-editor").childElementCount > 1) fieldset.remove();
  });
  fieldset.append(grid, remove);
  return fieldset;
}

function switchTeacherTask(nextCode) {
  code = nextCode;
  selection = "";
  detail = undefined;
  monitorRequest++;
  detailRequest++;
  el("roster").replaceChildren();
  el("class-progress").textContent = code ? "正在加载课堂进度" : "发布任务后即可查看学生进度。";
  el("class-kpis").replaceChildren();
  setHidden("class-kpis", true);
  el("teacher-code-display").textContent = code ? `任务码 ${code}` : "";
  setHidden("teacher-code-display", !code);
  setTaskBadge(code ? `课堂任务 ${code}` : "");
  setHidden("student-detail", true);
  el("copy-code").disabled = !code;
  el("export-csv").disabled = true;
}

async function selectAssignments(preferredCode = code) {
  const { assignments } = await api("/api/classroom/assignments");
  setHidden("signin-callout", true);
  setHidden("teacher-link", false);
  setHidden("teacher-view", false);
  const choices = assignments.map((assignment) => {
    const option = element("option", `${assignment.title} · ${assignment.code}`);
    option.value = assignment.code;
    return option;
  });
  if (!choices.length) {
    const placeholder = element("option", "暂无课堂任务");
    placeholder.value = "";
    choices.push(placeholder);
  }
  const select = el("assignment-select");
  select.replaceChildren(...choices);
  select.disabled = !assignments.length;
  if (assignments.some((assignment) => assignment.code === preferredCode)) select.value = preferredCode;
  switchTeacherTask(select.value);
}

function renderClassMetrics(students, active, completed) {
  const scores = students.map((student) => student.teacher_score ?? student.grade.score).filter(Number.isFinite);
  const average = scores.length ? (scores.reduce((sum, score) => sum + score, 0) / scores.length).toFixed(1) : "—";
  const cards = [
    ["已加入", students.length], ["实时监测", active], ["本轮达标", completed], ["平均得分", average],
  ].map(([label, value]) => {
    const card = element("div", null, "kpi-card");
    card.append(element("span", label), element("strong", value));
    return card;
  });
  el("class-kpis").replaceChildren(...cards);
  setHidden("class-kpis", false);
}

function markSelectedStudent() {
  for (const button of el("roster").querySelectorAll(".student-link")) {
    button.ariaPressed = String(button.dataset.student === selection);
  }
}

async function refreshMonitor() {
  if (!code) return;
  const request = ++monitorRequest;
  let data;
  try {
    data = await api("/api/classroom/monitor?code=" + encodeURIComponent(code));
  } catch (error) {
    if (request !== monitorRequest) return;
    detailRequest++;
    setHidden("student-detail", true);
    setHidden("class-kpis", true);
    el("roster").replaceChildren();
    el("class-progress").textContent = "刷新失败，正在等待最新课堂记录。";
    throw error;
  }
  if (request !== monitorRequest) return;
  el("export-csv").disabled = false;
  const students = data.students;
  const active = students.filter((student) => student.active && student.connection === "online").length;
  const current = students.filter(currentSample);
  const completed = current.filter((student) => student.grade.total > 0 && student.grade.passed === student.grade.total).length;
  const blockers = new Map();
  for (const { blocker } of current) if (blocker) blockers.set(blocker.title, (blockers.get(blocker.title) || 0) + 1);
  const common = [...blockers].sort((left, right) => right[1] - left[1])[0];
  el("class-progress").textContent = common ? `常见卡点 ${common[0]}（${common[1]} 人）` : "";
  renderClassMetrics(students, active, completed);
  const focusedStudent = document.activeElement?.dataset.student;
  let nextFocus;
  const rows = students.map((student) => {
    const row = element("tr");
    const name = element("td");
    const open = element("button", student.name, "student-link");
    open.type = "button";
    open.dataset.student = student.id;
    open.ariaPressed = String(selection === student.id);
    if (focusedStudent === student.id) nextFocus = open;
    open.addEventListener("click", run(async () => {
      if (selection !== student.id) {
        setHidden("student-detail", true);
        detail = undefined;
      }
      selection = student.id;
      markSelectedStudent();
      const activeCode = code;
      await refreshDetail();
      if (code === activeCode && detail?.id === student.id) {
        el("student-detail").scrollIntoView?.({ block: "nearest" });
      }
    }));
    name.append(open);
    const available = Object.values(student.devices || {});
    const deviceStatus = available.length && currentSample(student)
      ? `${available.filter(Boolean).length}/${available.length} 台设备可读` : "";
    const status = element("span", sampleLabel(student), "connection-chip");
    status.dataset.state = student.connection;
    const connection = element("td");
    connection.append(status);
    const lastRead = student.last_read_at ? `最近采集 ${localTime(student.last_read_at)}` : "";
    const meta = [lastRead, deviceStatus].filter(Boolean).join(" · ");
    if (meta) connection.append(element("small", meta, "roster-meta"));
    const progress = element("td");
    progress.append(element("span", `${historical(student) ? "上次 " : ""}${student.grade.passed}/${student.grade.total}`, "progress-pill"));
    row.append(name, connection, progress, element("td", historical(student) ? "待复测" : student.blocker?.title || "—"),
      element("td", "Lv" + maxHint(student)), element("td", `${student.grade.result}/60 · ${student.grade.process}/40`),
      element("td", student.teacher_score ?? student.grade.score ?? "—", "score-cell"));
    return row;
  });
  if (!rows.length) {
    const row = element("tr");
    const empty = element("td", "还没有学生加入。将上方任务码发给学生后，进度会显示在这里。", "empty-state");
    empty.colSpan = 7;
    row.append(empty);
    rows.push(row);
  }
  el("roster").replaceChildren(...rows);
  nextFocus?.focus({ preventScroll: true });
  if (selection) await refreshDetail();
  if (request === monitorRequest) return data;
}

async function refreshDetail() {
  const request = ++detailRequest;
  let data;
  try {
    data = await api("/api/classroom/monitor?" + new URLSearchParams({ code, student: selection }));
  } catch (error) {
    if (request !== detailRequest) return;
    setHidden("student-detail", true);
    throw error;
  }
  if (request !== detailRequest) return;
  if (!data.students.length) {
    detail = undefined;
    selection = "";
    markSelectedStudent();
    setHidden("student-detail", true);
    return;
  }
  const record = { ...data.students[0], assignment: data.assignment };
  const changedStudent = detail?.id !== record.id;
  const changed = changedStudent || historical(detail) !== historical(record) || detail?.snapshot?.updated_at !== record.snapshot?.updated_at ||
    JSON.stringify(detail?.history) !== JSON.stringify(record.history) ||
    JSON.stringify(detail?.timeline) !== JSON.stringify(record.timeline);
  detail = record;
  el("detail-heading").textContent = `${record.name} · ${sampleSummary(record)}`;
  if (changed) {
    const topology = element("div", null, "topology");
    const previousTopology = changedStudent ? null : el("detail-evidence").querySelector(".topology");
    if (previousTopology?.dataset.device) topology.dataset.device = previousTopology.dataset.device;
    renderTopology(topology, record, record.snapshot?.checks || []);
    const evidence = element("div", null, "evidence-stack");
    const previousEvidence = changedStudent ? null : el("detail-evidence").querySelector(".evidence-stack");
    renderEvidence(evidence, record.snapshot, undefined, previousEvidence);
    const timeline = element("details", null, "evidence-capture history-timeline");
    timeline.open = !changedStudent && Boolean(el("detail-evidence").querySelector(".history-timeline[open]"));
    timeline.append(element("summary", "终端命令时间线"));
    timeline.append(record.history
      ? element("pre", record.history.events.map(timelineLine).join("\n"))
      : element("p", "等待学生提交终端操作记录。"));
    const process = element("section", null, "classroom-process");
    process.append(element("h3", "实验过程"));
    const events = element("ol");
    for (const event of record.timeline || []) events.append(element("li", monitoringLine(event, record.assignment)));
    process.append(record.timeline?.length ? events : element("p", "等待学生开启实验监测。"));
    el("detail-evidence").replaceChildren(topology, process, evidence, timeline);
  }
  const grade = record.grade;
  el("detail-score-hint").textContent = grade.score == null ? "等待设备验收后计算自动分。" :
    `自动评分 ${grade.score} · 结果 ${grade.result}/60 · 过程 ${grade.process}/40。留空采用自动评分。`;
  if (changedStudent) {
    el("review-form").elements.score.value = record.teacher_score ?? "";
    el("review-form").elements.feedback.value = record.feedback;
  }
  el("detail-report").disabled = !record.snapshot;
  setHidden("student-detail", false);
  return record;
}

// An export can land between two polls, including just after a disconnect.
// Discard superseded requests rather than exporting the previous screen.
function exportLatest(refresh, save) {
  return run(async () => {
    const data = await refresh();
    if (data) save(data);
    else notice("课堂记录已切换或刷新，请重新导出。");
  });
}

function csvCell(value) {
  let text = String(value ?? "");
  if (/^\s*[=+@-]|^[\t\r\n]/.test(text)) text = "'" + text;
  return '"' + text.replaceAll('"', '""') + '"';
}

if (isTeacherPage) {
  el("teacher-link").ariaCurrent = "page";
  el("goal-editor").append(goalEditor());
  el("add-goal").addEventListener("click", () => {
    if (el("goal-editor").childElementCount < 8) el("goal-editor").append(goalEditor());
  });
  const loadTemplate = (query = "") => run(async () => {
    const template = await api("/api/classroom/template" + query);
    const form = el("assignment-form");
    for (const key of ["title", "description", "topology", "hint_limit"]) form.elements[key].value = template[key];
    el("goal-editor").replaceChildren(...template.goals.map(goalEditor));
  });
  el("load-example").addEventListener("click", loadTemplate());
  el("load-ensp-example").addEventListener("click", loadTemplate("?preset=ensp-single-area"));
  el("assignment-form").addEventListener("submit", run(async (event) => {
    const input = Object.fromEntries(new FormData(event.currentTarget));
    const goals = [...el("goal-editor").children].map((group) =>
      Object.fromEntries([...group.querySelectorAll("[name]")].map((field) => [field.name, field.value])));
    const { code: nextCode } = await api("/api/classroom/create", { assignment: {
      title: input.title, description: input.description, topology: input.topology, hint_limit: Number(input.hint_limit), goals,
    } });
    el("assignment-panel").open = false;
    await selectAssignments(nextCode);
    await refreshMonitor();
    notice("任务已发布，课堂任务码 " + nextCode);
  }));
  el("assignment-select").addEventListener("change", run(async ({ target }) => {
    switchTeacherTask(target.value);
    await refreshMonitor();
  }));
  el("copy-code").addEventListener("click", run(async () => {
    await navigator.clipboard.writeText(code);
    notice("已复制任务码 " + code);
  }));
  el("export-csv").addEventListener("click", exportLatest(refreshMonitor, (data) => {
    const rows = [["学生", "已达成", "目标数", "最高提示级别", "结果分", "过程分", "自动分", "教师分", "最终分", "评语",
      "采集状态", "最近回传时间", "最近设备回显时间"],
      ...data.students.map((s) => [s.name, s.grade.passed, s.grade.total, maxHint(s), s.grade.result, s.grade.process,
        s.grade.score, s.teacher_score, s.teacher_score ?? s.grade.score, s.feedback,
        sampleSummary(s), s.last_sample_at, s.last_read_at])];
    download("classroom-" + code + ".csv", "\ufeff" + rows.map((row) => row.map(csvCell).join(",")).join("\r\n"), "text/csv;charset=utf-8");
  }));
  el("review-form").addEventListener("submit", run(async (event) => {
    if (!detail) return;
    const activeCode = code, student = selection;
    const fields = new FormData(event.currentTarget);
    const score = fields.get("score");
    await api("/api/classroom/review", { code: activeCode, student, score: score === "" ? null : Number(score), feedback: fields.get("feedback") });
    if (code !== activeCode || selection !== student) return;
    await refreshMonitor();
    notice("教师评价已保存");
  }));
  el("detail-report").addEventListener("click", exportLatest(refreshDetail, (record) => {
    if (record.snapshot) download("lab-report.md", reportLines(record, record.name), "text/markdown;charset=utf-8");
  }));
} else {
  el("live-lab-link").ariaCurrent = "page";
  setHidden("student-view", false);
  if (authorization && authorizationProject) {
    el("watch-authorization-project").textContent = "本机实验项目 · " + authorizationProject;
    setHidden("watch-authorization-project", false);
  }
  if (authorization && ["files", "files_and_watch"].includes(authorizationMode)) {
    const monitor = authorizationMode === "files_and_watch";
    el("watch-authorization-title").textContent = monitor ? "授权目录读取和实验监测" : "授权读取实验目录";
    el("watch-authorization-description").textContent = "允许排障工作台按需读取选定目录的配置、日志和拓扑。" +
      (monitor ? "同时开始监测当前任务。" : "授权后，可直接提问或在连接电脑面板选择文件。");
    el("approve-watch").textContent = monitor ? "允许读取并监测" : "允许读取";
  }
  el("approve-watch").addEventListener("click", run(async ({ currentTarget }) => {
    if (currentTarget.disabled || !studentRecord || !authorization) return;
    const scope = studentScope;
    currentTarget.disabled = true;
    try {
      await api("/api/classroom/authorize-watch", { code, request: authorization,
        ...(authorizationMode === "files" ? { monitor: false } : {}) });
      authorization = null;
      setHidden("watch-authorization", true);
      history.replaceState(null, "", "/live-lab?code=" + encodeURIComponent(code));
      if (scope === studentScope) {
        notice(authorizationMode === "files" ? "已授权。在排障工作台的连接电脑面板选择文件。" : "已授权。监测状态会在本页自动更新。");
        await refreshStudent();
      }
    } finally { currentTarget.disabled = false; }
  }));
  el("open-pairing").addEventListener("click", () => setPairingOpen(el("classroom-pairing").hidden));
  el("generate-pairing").addEventListener("click", run(async ({ currentTarget }) => {
    if (currentTarget.disabled || !studentRecord || studentRecord.connection === "online") return;
    currentTarget.disabled = true;
    try {
      const result = await api("/api/lab/bridge", { name: "课堂实验电脑" });
      pairingTicket = { code: result.code, expiresAt: Date.now() + result.expires_in * 1000 };
      el("classroom-pairing-code").textContent = pairingTicket.code;
      el("pairing-status").textContent = "连接码有效期 5 分钟。";
      currentTarget.textContent = "重新生成连接码";
      setHidden("pairing-code-row", false);
      await refreshStudent();
    } finally { currentTarget.disabled = false; }
  }));
  el("copy-pairing").addEventListener("click", async () => {
    const ticket = pairingTicket;
    if (!ticket) return;
    if (Date.now() >= ticket.expiresAt) {
      clearPairing("连接码已失效，请重新生成。");
      return;
    }
    let message = "可选中连接码手动复制。";
    try {
      await navigator.clipboard.writeText(ticket.code);
      message = "连接码已复制。";
    } catch {}
    if (pairingTicket === ticket) el("pairing-status").textContent = message;
  });
  el("join-form").addEventListener("submit", run(async ({ currentTarget }) => {
    const button = currentTarget.querySelector("button");
    if (button.disabled) return;
    button.disabled = true;
    try {
      const result = await api("/api/classroom/join", { code: el("join-code").value });
      if (result.code !== code) switchStudentTask(result.code);
      history.replaceState(null, "", "/live-lab?code=" + encodeURIComponent(code) +
        (authorization ? "#" + authorizationParams.toString() : ""));
      await refreshStudent();
    } finally { button.disabled = false; }
  }));
  el("watch-button").addEventListener("click", run(async ({ currentTarget }) => {
    if (!studentRecord) return;
    const scope = studentScope;
    currentTarget.disabled = watchPending = true;
    try { await api("/api/classroom/watch", { code, enabled: !studentRecord.active }); }
    catch (error) { if (scope === studentScope) throw error; }
    finally {
      watchPending = false;
      if (studentRecord) {
        currentTarget.disabled = studentRecord.connection !== "online" && !studentRecord.active;
        if (scope === studentScope) await refreshStudent();
      }
    }
  }));
  el("levels").addEventListener("click", run(async ({ target }) => {
    if (!target.matches("[data-level]")) return;
    await fetchHint(Number(target.dataset.level));
  }));
  el("run-check").addEventListener("click", run(async ({ currentTarget }) => {
    if (!currentGoal) return;
    const goal = currentGoal.id, scope = studentScope;
    currentTarget.disabled = checkPending = true;
    try {
      const capture = await api("/api/classroom/check", { code, goal });
      if (currentGoal?.id === goal && scope === studentScope) {
        el("check-output").textContent = capture.text;
        setHidden("check-output", false);
      }
    } catch (error) {
      if (scope === studentScope) throw error;
    } finally {
      checkPending = false;
      currentTarget.disabled = studentRecord?.connection !== "online";
    }
  }));
  el("history-form").addEventListener("submit", run(async () => {
    const field = el("history-text"), text = field.value, scope = studentScope;
    if (!studentRecord) return;
    await api("/api/classroom/history", { code, text });
    if (scope !== studentScope) return;
    if (field.value === text) field.value = "";
    await refreshStudent();
    if (scope === studentScope) notice("终端操作记录已保存");
  }));
  el("student-report").addEventListener("click", exportLatest(refreshStudent, (record) => {
    if (record.snapshot) download("lab-report.md", reportLines(record, "个人实验记录"), "text/markdown;charset=utf-8");
  }));
}

async function initialize() {
  try {
    if (isTeacherPage) await selectAssignments();
    const refresh = isTeacherPage ? refreshMonitor : refreshStudent;
    const poll = async () => {
      try { await refresh(); } catch (error) {
        showRequestError(error);
        if (error.status === 401) return;
      }
      setTimeout(poll, 3500);
    };
    await poll();
  } catch (error) { showRequestError(error); }
}
initializeTheme();
void initialize();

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
let studentRecord, monitor, detail, currentGoal, hintLevel = 1, selection = "", hintRequest = 0;
let studentScope = 0, studentRequest = 0, monitorRequest = 0, detailRequest = 0;
let checkPending = false, watchPending = false;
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

function setTaskBadge(label) {
  el("active-task-badge").textContent = label;
  setHidden("active-task-badge", !label);
}

function renderTopology(container, record, checks) {
  const nodes = element("div", null, "node-row");
  const edges = element("div", null, "edge-row");
  const topology = record.snapshot?.topology;
  const fallback = [...new Set(record.assignment.goals.map((goal) => goal.device))]
    .map((id) => ({ id, interfaces: [] }));
  const devices = new Map(fallback.map((device) => [device.id.toLowerCase(), device]));
  for (const device of topology?.nodes || []) devices.set(device.id.toLowerCase(), device);
  for (const device of devices.values()) {
    const card = element("div", null, "node");
    card.append(element("strong", device.id));
    const items = checks.filter((check) => check.device.toLowerCase() === device.id.toLowerCase());
    const readable = record.snapshot?.devices?.[device.id];
    if (readable === false) card.append(element("small", "设备读取失败"));
    if (readable === false || items.some((item) => item.status === "failed")) card.dataset.state = "failed";
    else if (items.length && items.every((item) => item.status === "passed")) card.dataset.state = "passed";
    for (const port of device.interfaces.slice(0, 4)) card.append(element("small", `${port.name} · ${port.address}/${port.prefix}`));
    nodes.append(card);
  }
  for (const edge of topology?.edges || []) edges.append(element("span", `${edge.source} ↔ ${edge.target}`, "edge"));
  if (!edges.childElementCount && record.assignment.topology) edges.append(element("span", record.assignment.topology, "edge"));
  container.replaceChildren(nodes);
  if (edges.childElementCount) container.append(edges);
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
  el("step-text").textContent = result.text;
  el("step-command").textContent = `${result.device} · ${result.command}`;
  setHidden("step-check", false);
  setHidden("unlock-form", true);
  for (const button of el("levels").querySelectorAll("button")) button.setAttribute("aria-pressed", String(Number(button.dataset.level) === hintLevel));
}

function reportLines(record, name) {
  const lines = [`# ${record.assignment.title}`, "", name, "", record.assignment.description, "",
    `目标完成度 ${record.grade.passed}/${record.grade.total}`,
    `结果分 ${record.grade.result}/60 · 过程分 ${record.grade.process}/40`,
    `最终分数 ${record.teacher_score ?? record.grade.score ?? "待采集"}`, record.feedback, "", "## 设备验收"];
  for (const check of record.snapshot?.checks || []) {
    lines.push("", `### ${check.title} · ${statusText[check.status]}`, check.detail);
    for (const ref of check.evidence) lines.push("- " + evidenceLine(record.snapshot, ref));
  }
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
  const timestamp = record.snapshot?.updated_at;
  const devices = Object.values(record.snapshot?.devices || {});
  el("connection-dot").dataset.state = record.connection;
  el("capture-time").textContent = timestamp ? `近期采集 ${localTime(timestamp)}` : "等待设备采集";
  el("mcp-devices-summary").textContent = devices.length
    ? `最近采集 ${devices.filter(Boolean).length}/${devices.length} 台设备可读`
    : "等待读取设备控制台";
  el("mcp-captures-summary").textContent = `${record.snapshot?.captures?.length || 0} 条设备回显`;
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
  el("step-title").textContent = goal ? goal.title : "实验目标全部达成";
  el("step-text").textContent = goal ? "" : "可以下载本轮实验报告。";
  for (const id of ["step-check", "check-output", "unlock-form"]) setHidden(id, true);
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
  const taskCode = code === "practice" ? "" : code;
  el("student-task-chip").textContent = taskCode ? `任务 ${taskCode}` : "自主练习";
  setTaskBadge(taskCode ? `课堂任务 ${taskCode}` : "");
  el("connection").textContent = connectionText[record.connection] + (record.active && record.connection === "online" ? " · 正在监测" : "");
  renderCaptureStatus(record);
  el("watch-button").textContent = record.active ? "暂停实时监测" : "开启实时监测";
  el("watch-button").disabled = watchPending || (record.connection !== "online" && !record.active);
  el("run-check").disabled = checkPending || record.connection !== "online";
  setHidden("pair-link", record.connection === "online");
  setHidden("teacher-link", !record.teacher);
  setHidden("practice-link", code === "practice");
  el("student-report").disabled = !record.snapshot;
  const grade = record.grade;
  el("student-grade").textContent = grade.score == null ? "等待实验验收" :
    `自动评分 ${grade.score} · 结果 ${grade.result}/60 · 过程 ${grade.process}/40` +
    (record.teacher_score == null ? "" : ` · 教师评分 ${record.teacher_score}`) +
    (record.feedback ? ` · ${record.feedback}` : "");
  el("progress").max = grade.total || 1;
  el("progress").value = grade.passed;
  el("progress-count").textContent = `${grade.passed}/${grade.total} 已达成`;
  if (prior?.snapshot?.updated_at === record.snapshot?.updated_at && prior?.assignment.title === record.assignment.title) return;
  const checks = record.snapshot?.checks || record.assignment.goals.map((goal) => ({ ...goal, status: "needs_evidence" }));
  renderTopology(el("topology"), record, checks);
  el("goals").replaceChildren(...checks.map((item) => {
    const row = element("li");
    const state = element("span", statusText[item.status], "state");
    state.dataset.state = item.status;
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
  const value = await api("/api/classroom/student?code=" + encodeURIComponent(code));
  if (request === studentRequest && scope === studentScope) renderStudent(value);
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
  for (const id of ["lab-description", "step-text", "student-grade"]) {
    el(id).textContent = "";
  }
  el("connection").textContent = "正在检查实验电脑连接…";
  el("progress-count").textContent = "0/0 已达成";
  renderCaptureStatus({ connection: "offline" });
  el("progress").value = 0;
  for (const id of ["topology", "goals", "evidence"]) el(id).replaceChildren();
  for (const id of ["levels", "step-check", "check-output", "unlock-form"]) setHidden(id, true);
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
  const solution = element("label", "Lv3 参考解答（可选）", "solution");
  const input = element("textarea");
  input.name = "solution";
  input.rows = 2;
  input.maxLength = 1500;
  input.value = values.solution || "";
  solution.append(input);
  const remove = element("button", "删除目标");
  remove.type = "button";
  remove.addEventListener("click", () => {
    if (el("goal-editor").childElementCount > 1) fieldset.remove();
  });
  fieldset.append(grid, solution, remove);
  return fieldset;
}

function switchTeacherTask(nextCode) {
  code = nextCode;
  selection = "";
  monitor = detail = undefined;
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
    ["已加入", students.length], ["实时监测", active], ["全部达标", completed], ["平均得分", average],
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
  const data = await api("/api/classroom/monitor?code=" + encodeURIComponent(code));
  if (request !== monitorRequest) return;
  monitor = data;
  el("export-csv").disabled = false;
  const students = data.students;
  const active = students.filter((student) => student.active && student.connection === "online").length;
  const completed = students.filter((student) => student.grade.total > 0 && student.grade.passed === student.grade.total).length;
  const blockers = new Map();
  for (const { blocker } of students) if (blocker) blockers.set(blocker.title, (blockers.get(blocker.title) || 0) + 1);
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
    const lastSeen = student.last_seen_seconds;
    const available = Object.values(student.devices || {});
    const deviceStatus = available.length && student.active && student.connection === "online"
      ? `${available.filter(Boolean).length}/${available.length} 台设备可读` : "";
    const status = element("span", connectionText[student.connection], "connection-chip");
    status.dataset.state = student.connection;
    const connection = element("td");
    connection.append(status);
    const meta = [lastSeen == null ? "" : `${lastSeen} 秒前`, deviceStatus].filter(Boolean).join(" · ");
    if (meta) connection.append(element("small", meta, "roster-meta"));
    const progress = element("td");
    progress.append(element("span", `${student.grade.passed}/${student.grade.total}`, "progress-pill"));
    row.append(name, connection, progress, element("td", student.blocker?.title || "—"),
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
}

async function refreshDetail() {
  const request = ++detailRequest;
  const data = await api("/api/classroom/monitor?" + new URLSearchParams({ code, student: selection }));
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
  const changed = changedStudent || detail?.snapshot?.updated_at !== record.snapshot?.updated_at ||
    JSON.stringify(detail?.history) !== JSON.stringify(record.history);
  detail = record;
  el("detail-heading").textContent = `${record.name} · 实验详情`;
  if (changed) {
    const topology = element("div", null, "topology");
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
    el("detail-evidence").replaceChildren(topology, evidence, timeline);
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
  el("load-example").addEventListener("click", run(async () => {
    const template = await api("/api/classroom/template");
    const form = el("assignment-form");
    for (const key of ["title", "description", "topology", "hint_limit"]) form.elements[key].value = template[key];
    el("goal-editor").replaceChildren(...template.goals.map(goalEditor));
  }));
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
  el("export-csv").addEventListener("click", () => {
    if (!monitor) return;
    const rows = [["学生", "已达成", "目标数", "最高提示级别", "结果分", "过程分", "自动分", "教师分", "最终分", "评语"],
      ...monitor.students.map((s) => [s.name, s.grade.passed, s.grade.total, maxHint(s), s.grade.result, s.grade.process,
        s.grade.score, s.teacher_score, s.teacher_score ?? s.grade.score, s.feedback])];
    download("classroom-" + code + ".csv", "\ufeff" + rows.map((row) => row.map(csvCell).join(",")).join("\r\n"), "text/csv;charset=utf-8");
  });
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
  el("detail-report").addEventListener("click", () => {
    if (detail) download("lab-report.md", reportLines(detail, detail.name), "text/markdown;charset=utf-8");
  });
} else {
  el("live-lab-link").ariaCurrent = "page";
  setHidden("student-view", false);
  el("join-form").addEventListener("submit", run(async ({ currentTarget }) => {
    const button = currentTarget.querySelector("button");
    if (button.disabled) return;
    button.disabled = true;
    try {
      const result = await api("/api/classroom/join", { code: el("join-code").value });
      if (result.code !== code) switchStudentTask(result.code);
      history.replaceState(null, "", "/live-lab?code=" + encodeURIComponent(code));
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
    const level = Number(target.dataset.level);
    try { await fetchHint(level); }
    catch (error) {
      if (level === 3 && error.status === 403) setHidden("unlock-form", false);
      else throw error;
    }
  }));
  el("unlock-form").addEventListener("submit", run(async () => {
    const request = hintRequest;
    await api("/api/learning/unlock", { code: el("unlock-code").value });
    el("unlock-code").value = "";
    if (request === hintRequest) await fetchHint(3);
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
  el("student-report").addEventListener("click", () => {
    if (studentRecord) download("lab-report.md", reportLines(studentRecord, "个人实验记录"), "text/markdown;charset=utf-8");
  });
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

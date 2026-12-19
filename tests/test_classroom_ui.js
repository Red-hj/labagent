"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../web/classroom.js"), "utf8");
const flush = () => new Promise(setImmediate);

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.style = {};
    this.events = {};
    this.elements = { score: { value: "" }, feedback: { value: "" } };
    this.textContent = this.value = "";
    this.hidden = this.disabled = false;
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) {
    this.children = children;
    if (this.tag === "assignment-select") this.value = children[0]?.value || "";
  }
  querySelectorAll() { return []; }
  querySelector(tag) { return this.children.find((child) => child.tag === tag); }
  addEventListener(type, listener) { this.events[type] = listener; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
}

function page(pathname, request, { search = "", hash = "", clipboard } = {}) {
  const elements = new Map();
  const node = (name) => {
    if (!elements.has(name)) elements.set(name, new Element(name));
    return elements.get(name);
  };
  node("join-form").append(new Element("button"));
  const context = vm.createContext({
    document: {
      getElementById: node, createElement: (tag) => new Element(tag),
      createElementNS: (_namespace, tag) => new Element(tag),
    },
    location: { pathname, search, hash }, navigator: { clipboard },
    history: { replaceState() {} },
    URL, URLSearchParams, setTimeout() {},
    fetch: async (url, options) => {
      const value = await request(new URL(url, "http://localhost"), options.body && JSON.parse(options.body));
      return { ok: true, json: async () => value };
    },
  });
  vm.runInContext(script, context);
  const files = new Map();
  context.download = (name, data) => files.set(name, data);
  const trigger = (element, name, target = node(element)) =>
    node(element).events[name]({ target, currentTarget: node(element), preventDefault() {} });
  const refresh = pathname === "/teacher" ? "refreshMonitor()" : "refreshStudent()";
  return { node, trigger, files, refresh: () => vm.runInContext(refresh, context) };
}

function assignment(device) {
  return {
    title: "OSPF 验收", description: "", topology: "", hint_limit: 3,
    goals: [{ id: "1", device, title: device + " 邻居检查" }],
  };
}

const grade = { passed: 0, total: 1, score: null };
const record = (device) => ({
  assignment: assignment(device), grade, connection: "online", active: false, teacher_score: null,
});

async function classroomPairing() {
  const copied = [];
  let connection = "offline", active = false, generated = 0;
  const task = assignment("R1");
  task.goals.push({ id: "2", device: "R2", title: "连通性", kind: "reachability", target: "192.0.2.2" });
  const ui = page("/live-lab", (url, body) => {
    switch (url.pathname) {
      case "/api/classroom/student":
        assert.equal(url.searchParams.get("code"), "CLASS12345");
        return { ...record("R1"), assignment: task, connection, active,
          last_read_at: "2026-12-10T02:30:00Z", timeline: [{ kind: "watch_started", at: "2026-12-10T03:00:00Z" }] };
      case "/api/classroom/hint": return { level: 1, text: "检查设备" };
      case "/api/lab/bridge":
        assert.equal(body.name, "课堂实验电脑");
        connection = "waiting";
        return { id: "bridge", code: `PAIR${++generated}`, expires_in: 300 };
      default: throw new Error("Unexpected request " + url.pathname);
    }
  }, { search: "?code=CLASS12345", clipboard: { writeText: (value) => copied.push(value) } });
  ui.node("classroom-pairing").hidden = true;
  await flush();
  assert.equal(ui.node("watch-button").disabled, true);
  assert.equal(ui.node("start-helper").href, "labagent-study://start?task=CLASS12345");
  await ui.trigger("open-pairing", "click");
  assert.equal(ui.node("classroom-pairing").hidden, false);
  assert.equal(ui.node("open-pairing").attributes["aria-expanded"], "true");
  assert.match(ui.node("pairing-targets").textContent, /R1、R2.*R2 → 192\.0\.2\.2/);

  await Promise.all([ui.trigger("generate-pairing", "click"), ui.trigger("generate-pairing", "click")]);
  assert.equal(generated, 1);
  assert.equal(ui.node("classroom-pairing-code").textContent, "PAIR1");
  await ui.trigger("copy-pairing", "click");
  assert.deepEqual(copied, ["PAIR1"]);

  connection = "offline";
  await ui.refresh();
  assert.equal(ui.node("pairing-code-row").hidden, true);
  assert.match(ui.node("pairing-status").textContent, /已失效/);
  await ui.trigger("generate-pairing", "click");
  assert.equal(ui.node("classroom-pairing-code").textContent, "PAIR2");
  connection = "online";
  await ui.refresh();
  assert.equal(ui.node("classroom-pairing").hidden, true);
  assert.equal(ui.node("classroom-pairing-code").textContent, "");
  assert.equal(ui.node("watch-button").disabled, false);

  active = true;
  connection = "offline";
  await ui.refresh();
  assert.match(ui.node("connection").textContent, /监测暂时中断/);
  assert.equal(ui.node("start-helper").hidden, false);
  assert.match(ui.node("capture-time").textContent, /^上次设备回显/);
  assert.equal(ui.node("run-check").disabled, true);
  assert.equal(ui.node("watch-button").disabled, false);

  connection = "online";
  await ui.refresh();
  assert.match(ui.node("connection").textContent, /正在监测/);
  assert.equal(ui.node("capture-time").textContent, "等待读取本轮设备");
  assert.equal(ui.node("run-check").disabled, false);
  assert.equal(generated, 2);
}

async function studentSwitch() {
  const nextRecord = deferred(), previousCheck = deferred();
  const hints = [];
  const ui = page("/live-lab", (url, body) => {
    switch (url.pathname) {
      case "/api/classroom/student":
        return url.searchParams.get("code") === "NEW" ? nextRecord.promise : record("R1");
      case "/api/classroom/join": return { code: body.code };
      case "/api/classroom/check": return previousCheck.promise;
      case "/api/classroom/hint":
        hints.push(body.code);
        return { level: 1, text: body.code + " 提示", device: "R1", command: "display ospf peer" };
      default: throw new Error("Unexpected request " + url.pathname);
    }
  });
  await flush();
  assert.equal(ui.node("step-title").textContent, "R1 邻居检查");
  const check = ui.trigger("run-check", "click");
  ui.node("history-text").value = "练习草稿";
  ui.node("join-code").value = "NEW";
  const joining = ui.trigger("join-form", "submit");
  await flush();
  assert.equal(ui.node("check-output").hidden, true);
  assert.equal(ui.node("watch-button").disabled, true);
  assert.equal(ui.node("goals").children.length, 0);
  assert.equal(ui.node("history-text").value, "");

  nextRecord.resolve(record("R2"));
  await joining;
  previousCheck.resolve({ text: "旧任务回显" });
  await check;
  assert.equal(ui.node("check-output").hidden, true);
  assert.equal(ui.node("step-title").textContent, "R2 邻居检查");
  assert.deepEqual(hints, ["practice", "NEW"]);

  ui.node("history-text").value = "新任务草稿";
  ui.node("join-code").value = "practice";
  await ui.trigger("join-form", "submit");
  assert.equal(ui.node("history-text").value, "练习草稿");
}

async function approveMonitoring() {
  const request = "a".repeat(64);
  let approvals = 0;
  const ui = page("/live-lab", (url, body) => {
    if (url.pathname === "/api/classroom/student") {
      return { ...record("R1"), connection: approvals ? "online" : "offline", active: approvals > 0 };
    }
    if (url.pathname === "/api/classroom/hint") return { level: 1, text: "检查设备" };
    assert.equal(url.pathname, "/api/classroom/authorize-watch");
    assert.equal(body.code, "CLASS12345");
    assert.equal(body.request, request);
    approvals++;
    return { approved: true };
  }, { search: "?code=CLASS12345", hash: "#authorize=" + request + "&project=" + encodeURIComponent("实验.topo") });
  await flush();
  assert.equal(approvals, 0);
  assert.equal(ui.node("watch-authorization").hidden, false);
  assert.equal(ui.node("start-helper").hidden, true);
  assert.match(ui.node("watch-authorization-project").textContent, /实验\.topo/);
  await Promise.all([ui.trigger("approve-watch", "click"), ui.trigger("approve-watch", "click")]);
  assert.equal(approvals, 1);
  assert.equal(ui.node("watch-authorization").hidden, true);
  assert.match(ui.node("connection").textContent, /正在监测/);
}

async function teacherSwitch() {
  const nextRoster = deferred(), staleRoster = deferred(), staleDetail = deferred();
  let firstRoster = true, freshDetail = false;
  const student = (name) => ({ id: "same-id", name, grade, levels: {}, connection: "offline", active: true,
    teacher_score: 80, feedback: name });
  const result = (name) => ({ assignment: assignment("R1"), students: [student(name)] });
  const ui = page("/teacher", (url) => {
    if (url.pathname.endsWith("/assignments")) return { assignments: [
      { code: "FIRST", title: "第一组" }, { code: "SECOND", title: "第二组" },
    ] };
    const current = url.searchParams.get("code");
    if (url.searchParams.has("student")) {
      if (current === "FIRST") return staleDetail.promise;
      return result(freshDetail ? "后台刷新" : "第二组学生");
    }
    if (current === "SECOND") return nextRoster.promise;
    if (firstRoster) {
      firstRoster = false;
      return result("第一组学生");
    }
    return staleRoster.promise;
  });
  await flush();
  assert.equal(ui.node("export-csv").disabled, false);
  const openStudent = () => ui.node("roster").children[0].children[0].children[0];
  const click = (button) => button.events.click({ preventDefault() {} });
  const detailRequest = click(openStudent());
  const refresh = ui.trigger("export-csv", "click");
  const change = ui.trigger("assignment-select", "change", { value: "SECOND" });
  assert.equal(ui.node("export-csv").disabled, true);
  assert.equal(ui.node("student-detail").hidden, true);
  assert.equal(ui.node("roster").children.length, 0);

  nextRoster.resolve(result("第二组学生"));
  await change;
  await click(openStudent());
  ui.node("review-form").elements.feedback.value = "正在编辑的评语";
  freshDetail = true;
  await ui.refresh();
  assert.equal(ui.node("review-form").elements.feedback.value, "正在编辑的评语");
  staleRoster.resolve(result("已过期名单"));
  staleDetail.resolve(result("已过期详情"));
  await Promise.all([detailRequest, refresh]);
  assert.equal(ui.files.size, 0);
  assert.equal(openStudent().textContent, "第二组学生");
  assert.equal(ui.node("roster").children[0].children[1].children[0].textContent, "监测暂时中断");
  assert.match(ui.node("detail-heading").textContent, /^后台刷新/);
  assert.equal(ui.node("export-csv").disabled, false);
}

async function reconnectExports() {
  const at = "2026-12-19T10:00:00+00:00";
  const task = assignment("R1");
  const sample = {
    id: "owner", name: "学生", levels: {}, active: true, connection: "online", sample_current: true,
    grade: { passed: 1, total: 1, result: 60, process: 30, score: 90 }, teacher_score: 0, feedback: '复核,"保留"',
    last_sample_at: at, last_read_at: at, snapshot: { updated_at: at, devices: { R1: true },
      captures: [{ device: "R1", command: "display ospf peer", lines: ["Full"] }],
      checks: [{ ...task.goals[0], status: "passed", evidence: [], detail: "Full" }] },
  };
  let unavailable = false;
  const request = (url) => {
    if (unavailable) throw new Error("无法刷新");
    if (url.pathname.endsWith("/assignments")) return { assignments: [{ code: "CLASS12345", title: task.title }] };
    if (url.pathname.endsWith("/student")) return { ...sample, assignment: task };
    return { assignment: task, students: [{ ...sample }] };
  };
  const teacher = page("/teacher", request);
  const student = page("/live-lab", request, { search: "?code=CLASS12345" });
  await flush();
  await teacher.node("roster").children[0].children[0].children[0].events.click({ preventDefault() {} });
  const completed = () => teacher.node("class-kpis").children[2].children[1].textContent;
  const csv = () => teacher.files.get("classroom-CLASS12345.csv");
  assert.equal(completed(), 1);
  assert.equal(student.node("step-title").textContent, "实验目标全部达成");

  // The connector drops between browser polls. A click must refresh before saving.
  sample.connection = "offline";
  sample.sample_current = false;
  await teacher.trigger("export-csv", "click");
  await teacher.trigger("detail-report", "click");
  await student.trigger("student-report", "click");
  assert.equal(completed(), 0);
  assert.match(csv(), /"90","0","0","复核,""保留""","监测暂时中断 · 仅供历史核对"/);
  assert.ok(csv().endsWith(`"${at}","${at}"`));
  for (const ui of [teacher, student]) {
    const report = ui.files.get("lab-report.md");
    assert.match(report, /任务码 CLASS12345/);
    assert.match(report, /监测暂时中断.*历史/);
    assert.match(report, /上次目标完成度 1\/1/);
    assert.match(report, /最终分数 0/);
  }
  assert.match(student.node("progress-count").textContent, /上次 1\/1/);
  assert.equal(student.node("step-title").textContent, "等待重新验收");
  sample.connection = "online";
  await teacher.trigger("export-csv", "click");
  await student.refresh();
  assert.match(csv(), /等待本轮采集/);
  assert.equal(completed(), 0);
  assert.equal(student.node("capture-time").textContent, "等待读取本轮设备");

  // Unchanged observations intentionally keep the original snapshot timestamp.
  sample.sample_current = true;
  sample.last_read_at = sample.last_sample_at = "2026-12-19T10:01:00+00:00";
  sample.teacher_score = null;
  await teacher.trigger("export-csv", "click");
  await student.refresh();
  assert.match(csv(), /"90","","90"/);
  assert.match(csv(), /"已采集"/);
  assert.equal(completed(), 1);
  assert.equal(student.node("step-title").textContent, "实验目标全部达成");
  teacher.files.clear();
  student.files.clear();
  unavailable = true;
  await teacher.trigger("export-csv", "click");
  await teacher.trigger("detail-report", "click");
  await student.trigger("student-report", "click");
  assert.equal(student.files.size, 0);
  assert.match(student.node("progress-count").textContent, /待复测/);
  assert.equal(teacher.node("class-kpis").hidden, true);
  assert.equal(teacher.node("student-detail").hidden, true);
  assert.equal(teacher.files.size, 0);
  assert.equal(teacher.node("notice").textContent, "无法刷新");
  unavailable = false;
  await teacher.refresh();
  await student.refresh();
  assert.equal(teacher.node("class-kpis").hidden, false);
  assert.equal(teacher.node("student-detail").hidden, false);
  assert.equal(student.node("step-title").textContent, "实验目标全部达成");
}

(async () => {
  await classroomPairing();
  await approveMonitoring();
  await studentSwitch();
  await teacherSwitch();
  await reconnectExports();
  console.log("Classroom UI passed: pairing, assignment changes, drafts, late responses, reconnect and exports");
})().catch((error) => { console.error(error); process.exitCode = 1; });

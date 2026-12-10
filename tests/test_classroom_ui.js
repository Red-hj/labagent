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

function page(pathname, request) {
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
    location: { pathname, search: "" },
    history: { replaceState() {} },
    URL, URLSearchParams, setTimeout() {},
    fetch: async (url, options) => {
      const value = await request(new URL(url, "http://localhost"), options.body && JSON.parse(options.body));
      return { ok: true, json: async () => value };
    },
  });
  vm.runInContext(script, context);
  const trigger = (element, name, target = node(element)) =>
    node(element).events[name]({ target, currentTarget: node(element), preventDefault() {} });
  return { node, trigger, refresh: () => vm.runInContext("refreshMonitor()", context) };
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

async function teacherSwitch() {
  const nextRoster = deferred(), staleRoster = deferred(), staleDetail = deferred();
  let firstRoster = true, freshDetail = false;
  const student = (name) => ({ id: "same-id", name, grade, levels: {}, connection: "offline", teacher_score: 80, feedback: name });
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
  const refresh = ui.refresh();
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
  assert.equal(openStudent().textContent, "第二组学生");
  assert.match(ui.node("detail-heading").textContent, /^后台刷新/);
  assert.equal(ui.node("export-csv").disabled, false);
}

(async () => {
  await studentSwitch();
  await teacherSwitch();
  console.log("Classroom UI passed: assignment changes, draft isolation, late responses and current roster exports");
})().catch((error) => { console.error(error); process.exitCode = 1; });

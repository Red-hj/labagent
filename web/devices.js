"use strict";
// Computer connections belong to the account; collected evidence belongs to a conversation.
window.LabDevices = (() => {
  const get = id => document.getElementById(id);
  let controller = null, returnAfterSignIn = false;
  function open(refresh = true) {
    const dialog = get("lab-connection");
    if (dialog.open) return;
    get("device-status-popover").hidePopover();
    dialog.showModal(); get("devices-entry").setAttribute("aria-expanded", "true");
    if (refresh) void controller.loadTools();
  }
  function afterSignIn() {
    if (!returnAfterSignIn || !window.LabPersonal.signedIn()) return;
    returnAfterSignIn = false;
    get("personal-dialog").close(); open();
  }
  function init(options) {
    const dialog = get("lab-connection"), entry = get("devices-entry");
    const popover = get("device-status-popover"), watch = get("device-watch-switch"), note = get("device-watch-status");
    controller = window.LabConversation.mountLabConnection(get("lab-connection-view"), {
      ...options,
      signedIn:() => window.LabPersonal.signedIn(),
      signIn:() => { returnAfterSignIn = true; dialog.close(); get("personal-entry").click(); },
      ask:(text, type) => { dialog.close(); options.ask(text, type); }
    });
    let previous = "", devicesLabel = "", watchRequest = 0;
    let statusTimer, checkingStatus = false, previousSignIn = null;
    function scheduleStatus() {
      clearTimeout(statusTimer);
      if (!window.LabPersonal.signedIn() || document.visibilityState === "hidden") return;
      const bridge = controller.getSnapshot().bridge;
      statusTimer = setTimeout(() => void syncStatus(), bridge?.state === "waiting" ? 3500 : bridge ? 8000 : 12000);
    }
    async function syncStatus() {
      if (checkingStatus || !window.LabPersonal.signedIn() || document.visibilityState === "hidden") return;
      checkingStatus = true;
      try { await controller.loadTools(true); }
      finally { checkingStatus = false; scheduleStatus(); }
    }
    async function syncWatch(enabled) {
      const {bridge, tools} = controller.getSnapshot();
      if (bridge?.state !== "online") return;
      const request = ++watchRequest;
      watch.disabled = true; note.textContent = "";
      if (tools.some(tool => tool.bridge_id === bridge.id && tool.function.name === "lab_workspace_read_file") &&
          !tools.some(tool => tool.bridge_id === bridge.id && tool.function.parameters.properties.command)) {
        watch.checked = false;
        note.textContent = "当前连接提供实验目录材料。";
        return;
      }
      try {
        const result = enabled === undefined
          ? await options.api("/api/classroom/student?code=practice")
          : await options.api("/api/classroom/watch", {code:"practice", enabled});
        if (request !== watchRequest || controller.getSnapshot().bridge?.id !== bridge.id) return;
        watch.checked = Boolean(result.active);
        watch.disabled = result.connection !== "online";
      } catch (error) {
        if (request !== watchRequest || controller.getSnapshot().bridge?.id !== bridge.id) return;
        if (enabled !== undefined) watch.checked = !enabled;
        watch.disabled = enabled === undefined;
        note.textContent = error.message;
      }
    }
    const showStatus = () => {
      const state = controller.getSnapshot();
      const online = state.bridge?.state === "online";
      const pending = state.phase === "pairing" || state.bridge?.state === "waiting";
      const next = online ? "online" : pending ? "waiting" : state.bridge?.state === "offline" ? "offline" : "none";
      const signedIn = window.LabPersonal.signedIn();
      const entryLabel = {online:"已连电脑", waiting:"连接中", offline:"电脑离线", none:"连接电脑"}[next];
      entry.dataset.state = next;
      entry.disabled = state.phase === "pairing";
      entry.setAttribute("aria-controls", online ? popover.id : dialog.id);
      get("devices-entry-label").textContent = entryLabel;
      entry.title = entryLabel;
      dialog.dataset.mode = online ? "checks" : "pair";
      get("devices-title").textContent = online ? "设备检查" : "连接本地实验电脑";
      get("devices-subtitle").hidden = online;
      if (next !== "online") {
        popover.hidePopover();
        if (previous === "online") { ++watchRequest; watch.checked = false; watch.disabled = true; }
      }
      const connected = online ? (state.tools || []).filter(tool => tool.bridge_id === state.bridge.id) : [];
      const names = online ? [...new Set([...(state.bridge.devices || []),
        ...connected.flatMap(tool => tool.function.parameters.properties.device?.enum || [])])] : [];
      const files = connected.find(tool => tool.function.name === "lab_workspace_read_file")?.function.parameters.properties.file?.enum || [];
      if (files.length) names.push(`本机实验文件 ${files.length} 份`);
      const label = names.join("、");
      if (label !== devicesLabel || next !== previous) {
        get("device-context").textContent = online && label ? `${entryLabel} · ${label}` : entryLabel;
        devicesLabel = label;
        const list = get("device-status-list");
        list.replaceChildren(...(names.length ? names : ["等待连接器上报设备"]).map(name => {
          const item = document.createElement("li");
          item.textContent = name;
          return item;
        }));
      }
      if (online && previous === "waiting" && dialog.open) dialog.close();
      get("disconnect-device-popover").disabled = !online || state.busy || state.phase !== "idle";
      if (previous !== next || previousSignIn !== signedIn) scheduleStatus();
      previous = next;
      previousSignIn = signedIn;
    };
    controller.subscribe(showStatus);
    showStatus();
    entry.addEventListener("click", () => {
      if (controller.getSnapshot().bridge?.state === "online") {
        const opening = !popover.matches(":popover-open");
        popover.togglePopover(opening);
        if (opening) { void syncWatch(); void syncStatus(); }
      } else open();
    });
    popover.addEventListener("toggle", event => {
      entry.setAttribute("aria-expanded", String(event.newState === "open" || dialog.open));
    });
    watch.addEventListener("change", () => void syncWatch(watch.checked));
    get("open-device-checks").addEventListener("click", () => open(false));
    get("disconnect-device-popover").addEventListener("click", async () => {
      await controller.disconnect();
      const state = controller.getSnapshot();
      if (state.error) note.textContent = state.message;
    });
    get("personal-dialog").addEventListener("close", () => { if (!window.LabPersonal.signedIn()) returnAfterSignIn = false; });
    get("devices-close").addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", () => {
      entry.setAttribute("aria-expanded", "false"); entry.focus();
    });
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") clearTimeout(statusTimer);
      else void syncStatus();
    });
    if (window.LabPersonal.signedIn()) void controller.loadTools();
  }
  return {init, afterSignIn, refreshBusy:() => controller?.refreshBusy(),
    resetContext:() => controller?.resetContext(), reset:() => {
      controller?.reset();
      if (window.LabPersonal.signedIn()) void controller?.loadTools();
    }};
})();

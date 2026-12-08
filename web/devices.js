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
    async function syncWatch(enabled) {
      const bridge = controller.getSnapshot().bridge;
      if (bridge?.state !== "online") return;
      const request = ++watchRequest;
      watch.disabled = true; note.textContent = "";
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
      const next = online ? "online" : pending ? "waiting" : "none";
      entry.dataset.state = next;
      entry.disabled = state.phase === "pairing";
      entry.setAttribute("aria-controls", online ? popover.id : dialog.id);
      get("devices-entry-label").textContent = online ? "已连电脑" : pending ? "连接中" : "连接电脑";
      dialog.dataset.mode = online ? "checks" : "pair";
      get("devices-title").textContent = online ? "设备检查" : "连接本地实验电脑";
      get("devices-subtitle").hidden = online;
      if (next !== "online") {
        popover.hidePopover();
        if (previous === "online") { ++watchRequest; watch.checked = false; watch.disabled = true; }
      }
      const names = online ? [...new Set((state.tools || [])
        .filter(tool => tool.bridge_id === state.bridge.id)
        .flatMap(tool => tool.function.parameters.properties.device?.enum || []))] : [];
      const label = names.join("、");
      const context = get("device-context");
      context.hidden = !online;
      context.textContent = online ? (label ? `已连接本地终端（${label}），可直接提问` : "实验电脑已连接，可查看设备检查") : "";
      if (label !== devicesLabel || next !== previous) {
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
      previous = next;
    };
    controller.subscribe(showStatus);
    showStatus();
    entry.addEventListener("click", () => {
      if (controller.getSnapshot().bridge?.state === "online") {
        const opening = !popover.matches(":popover-open");
        popover.togglePopover(opening);
        if (opening) void syncWatch();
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
    if (window.LabPersonal.signedIn()) void controller.loadTools();
  }
  return {init, afterSignIn, refreshBusy:() => controller?.refreshBusy(),
    resetContext:() => controller?.resetContext(), reset:() => {
      controller?.reset();
      if (window.LabPersonal.signedIn()) void controller?.loadTools();
    }};
})();

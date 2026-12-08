import {useEffect, useState, useSyncExternalStore} from "react";
import {createRoot} from "react-dom/client";
import {flushSync} from "react-dom";
import {createLabConnection, type LabController, type LabOptions, type LabState, type LabTool} from "./lab-connection-state";
export {createLabConnection} from "./lab-connection-state";

const paths = {
  monitor:"M4 4h16v12H4zM8 21h8M12 16v5", download:"M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
  arrow:"M5 12h14m-6-6 6 6-6 6", terminal:"m5 7 5 5-5 5m8 0h6", copy:"M9 8h11v13H9zM15 8V3H4v13h5",
  check:"m5 12 4 4L19 6", refresh:"M20 7v5h-5M4 17v-5h5M6 7a7 7 0 0 1 12-1l2 6M4 12l2 6a7 7 0 0 0 12-1",
  shield:"m12 3 8 3v6c0 5-8 9-8 9s-8-4-8-9V6z", plug:"M8 3v5m8-5v5M6 8h12v3a6 6 0 0 1-12 0zm6 9v4"
};
function Icon({name}: {name:keyof typeof paths}) {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]}/></svg>;
}

function ToolForm({tool, disabled, onCollect}: {tool:LabTool; disabled:boolean; onCollect:(args:Record<string,string>, verify:boolean) => void}) {
  const [values, setValues] = useState<Record<string,string>>(() => Object.fromEntries(
    Object.entries(tool.function.parameters.properties).map(([key, definition]) => [key, definition.enum[0]])));
  return <form className="device-tool-card" onSubmit={event => { event.preventDefault(); if (!disabled) onCollect(values, true); }}>
    <div className="device-tool-title">
      <span className="device-tool-icon"><Icon name="terminal"/></span>
      <div className="device-tool-heading">
        <span className="device-mcp-id">MCP · {tool.function.name}</span>
        <h4>{tool.function.description}</h4>
      </div>
    </div>
    <div className="device-tool-fields">
    {Object.entries(tool.function.parameters.properties).map(([key, definition]) => <label key={key}>
      {key === "command" ? "检查内容" : key === "device" ? "实验设备" : key}
      <select value={values[key]} disabled={disabled} onChange={event => setValues({...values, [key]:event.target.value})}>
        {definition.enum.map(value => <option key={value} value={value}>{value}</option>)}
      </select>
    </label>)}
    </div>
    <div className="device-tool-actions"><button type="submit" className="device-primary" disabled={disabled}>采集并核对<Icon name="arrow"/></button>
    <button type="button" className="device-link" disabled={disabled} onClick={() => onCollect(values, false)}>仅采集材料</button></div>
  </form>;
}

function PairingSteps({state, controller, disabled}: {state:LabState; controller:LabController; disabled:boolean}) {
  const [name, setName] = useState("我的实验电脑");
  const [copyMessage, setCopyMessage] = useState("");
  useEffect(() => setCopyMessage(""), [state.code]);
  async function copyCode() {
    if (!state.code) return;
    try { await navigator.clipboard.writeText(state.code); setCopyMessage("已复制连接码"); }
    catch { setCopyMessage("可选中上方连接码进行复制。"); }
  }
  return <div className="connection-pairing">
    <div className="pairing-step">
      <span className="pairing-step-number" aria-hidden="true">1</span>
      <div><h3>运行端侧助手</h3><p>在实验电脑解压连接包，双击 <code>connect.cmd</code>。</p>
      <a href="/api/lab/connector" download>下载端侧助手<Icon name="download"/></a></div>
    </div>
    <div className="pairing-step">
      <span className="pairing-step-number" aria-hidden="true">2</span>
      <div><h3>配对实验电脑</h3>
      {state.signedIn === false ? <button type="button" className="device-primary" onClick={controller.signIn}>登录并继续</button> :
        state.code ? <div className="pairing-code">
          <p>把连接码粘贴到端侧助手，有效期 5 分钟。</p>
          <div className="pairing-code-row">
            <code id="lab-pair-code" aria-label={"连接码：" + state.code}>{state.code.match(/.{1,4}/g)?.join(" ")}</code>
            <button type="button" className="pairing-copy" aria-label="复制连接码" title="复制连接码" onClick={() => void copyCode()}><Icon name="copy"/></button>
          </div>
          {copyMessage && <p role="status">{copyMessage}</p>}
          <button id="lab-pair" type="button" className="device-link" disabled={disabled} onClick={() => void controller.pair(name)}>重新生成</button>
        </div> :
        <button id="lab-pair" type="button" className="device-primary" disabled={disabled} onClick={() => void controller.pair(name)}>
          {state.phase === "pairing" ? "正在生成…" : "生成连接码"}
        </button>}
      </div>
    </div>
    <div className="pairing-footer">
      <button id="lab-load-tools" type="button" className="device-link" disabled={disabled} onClick={() => void controller.loadTools()}>刷新连接状态</button>
      <details className="pairing-advanced">
        <summary>其他连接选项</summary>
        <label htmlFor="lab-computer-name">实验电脑名称</label>
        <input id="lab-computer-name" maxLength={60} value={name} disabled={disabled} onChange={event => setName(event.target.value)}/>
        <p>连接包需要 Python 3.10 或更新版本。填写模拟器实际显示的控制台地址和端口。</p>
        <a href="https://github.com/Red-hj/labagent/blob/main/docs/接口说明.md#内置-huawei-vrp-控制台接入v0211" target="_blank" rel="noreferrer">配置已有 MCP</a>
      </details>
    </div>
  </div>;
}

export function LabConnectionView({state, controller}: {state:LabState; controller:LabController}) {
  const disabled = state.busy || state.phase !== "idle";
  const online = state.bridge?.state === "online";
  const waiting = state.bridge?.state === "waiting";
  useEffect(() => {
    if (!waiting || state.busy) return;
    const timer = window.setInterval(() => { void controller.loadTools(); }, 3500);
    return () => window.clearInterval(timer);
  }, [waiting, state.bridge?.id, state.busy, controller]);
  return <div className="device-module">
    {online ? <div className="connected-details">
      <div className="connected-details-title"><strong>{state.bridge?.name}已连接</strong>
        <button id="lab-load-tools" type="button" className="device-link" disabled={disabled} onClick={() => void controller.loadTools()}>刷新</button>
      </div>
      <a href="/live-lab">打开实时实验</a>
    </div> : <PairingSteps state={state} controller={controller} disabled={disabled}/>}
    <div className={"device-notice" + (state.error ? " is-error" : "")} hidden={state.phase === "idle" && !state.error && !state.checkReady && !waiting}
      role={state.error ? "alert" : "status"}><p id="lab-note">{waiting && state.phase === "idle" && !state.error ? "等待端侧助手配对，连接成功后会自动关闭窗口。" : state.message}</p></div>
    {state.warnings.length > 0 && <p className="device-warning" role="status">{state.warnings.join("；")}</p>}
    {(online || state.tools.length > 0) && <section className="device-checks" aria-label="设备检查">
      <button id="lab-check-step" type="button" className="device-primary device-check-ready" hidden={!state.checkReady} disabled={disabled} onClick={controller.check}>用刚采集的输出核对这一步<Icon name="arrow"/></button>
      <div id="lab-tools" className="device-tools-grid" aria-busy={state.phase === "collecting"}>
        {state.tools.map(tool => <ToolForm key={JSON.stringify([tool.bridge_id,tool.function.name,tool.function.parameters.properties])} tool={tool} disabled={disabled} onCollect={(args, verify) => { void controller.collect(tool,args,verify); }}/>)}
      </div>
      {!state.tools.length && <p className="section-note">配对完成后程序还未上报可用的设备检查。</p>}
    </section>}
    {state.bridge && <button id="lab-disconnect" type="button" className="device-disconnect" disabled={disabled} onClick={() => void controller.disconnect()}>断开连接</button>}
  </div>;
}

function LabConnection({controller}: {controller:LabController}) {
  const state = useSyncExternalStore(controller.subscribe, controller.getSnapshot, controller.getSnapshot);
  return <LabConnectionView state={state} controller={controller}/>;
}

export function mountLabConnection(container: HTMLElement, options: LabOptions) {
  const controller = createLabConnection(options), root = createRoot(container);
  let owner = 0;
  const render = () => root.render(<LabConnection key={owner} controller={controller}/>);
  flushSync(render);
  return {...controller, reset:() => { controller.reset(); owner++; flushSync(render); }};
}

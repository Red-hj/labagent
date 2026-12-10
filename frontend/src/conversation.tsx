import {createRoot, type Root} from "react-dom/client";
import {flushSync} from "react-dom";
import {memo} from "react";
import {CopyButton, extractCliCommand, FormattedContent, renderInline} from "./formatted-text";
import {PendingTurn, ProgressList, type PendingRequest, type ProgressEntry} from "./request-view";
export {mountComposer, configureComposer, getDraft, setDraft, Composer} from "./composer";
export {PendingTurn, ProgressList} from "./request-view";
export {mountLabConnection, LabConnectionView, createLabConnection} from "./lab-connection";
export {renderMaterials, configureMaterials, locateMaterial, MaterialsView} from "./materials";

export interface Citation {
  device?: string;
  line: number;
  quote: string;
}

export interface MaterialChanges {
  has_previous: boolean;
  changed: boolean;
  items: Array<{material:string; kind:"added" | "removed" | "updated"; added:number; removed:number;
    redacted_only:boolean; truncated:boolean; preview:Array<{kind:"added" | "removed"; line:number; text:string}>}>;
}

export interface Turn {
  attempt?: number;
  intent?: string;
  status?: string;
  user: string;
  assistant: string;
  actor?: string;
  created_at?: string;
  model_status?: string | null;
  summary?: string;
  steps?: string[];
  material_names?: string[];
  material_changes?: MaterialChanges | null;
  evidence?: Citation[];
}

function normalizeCompare(text: string): string {
  return text.replace(/^\s*(?:\d+[.)]|[-*•])\s+/, "").replace(/\s+/g, " ").trim();
}

interface GuidedBreakdown {
  explanation: string;
  action: string;
  observation: string;
  question: string;
}

function parseGuidedTurn(turn: Turn): GuidedBreakdown | null {
  if (!turn.assistant || turn.steps?.length !== 1) return null;
  const parts = turn.assistant.replace(/\r\n/g, "\n").split(/\n{2,}/).map(part => part.trim()).filter(Boolean);
  if (parts.length !== 4) return null;
  if (normalizeCompare(parts[1]) !== normalizeCompare(turn.steps[0])) return null;
  return {
    explanation: parts[0],
    action: parts[1],
    observation: parts[2],
    question: parts[3],
  };
}

function filterDuplicateSteps(assistantText: string, steps?: string[]): string[] {
  if (!steps?.length) return [];
  const paragraphs = new Set(
    (assistantText || "")
      .replace(/\r\n/g, "\n")
      .split(/\n+/)
      .map(normalizeCompare)
      .filter(Boolean)
  );
  return steps.filter(step => {
    const norm = normalizeCompare(step);
    return Boolean(norm) && !paragraphs.has(norm);
  });
}

function intentBadgeLabel(turn: Turn): {text: string; kind: string} | null {
  if (turn.status === "verified_from_observations") return {text: "观测已通过", kind: "passed"};
  if (turn.status === "resolved_by_user_report") return {text: "已确认恢复", kind: "passed"};
  if (turn.intent === "verify") return {text: "复测核对", kind: "verify"};
  if (turn.intent === "repair") return {text: "修改步骤", kind: "repair"};
  if (turn.intent === "update") return {text: "补充取证", kind: "update"};
  return null;
}

type OpenMaterials = (turn: Turn, citation?: Citation) => void;
interface ConversationProps {
  turns: Turn[];
  onMaterials: OpenMaterials;
}

function Evidence({turn, onMaterials, defaultOpen}: {turn: Turn; onMaterials: OpenMaterials; defaultOpen?: boolean}) {
  if (!turn.attempt) return null;
  const citationCount = turn.evidence?.length || 0;
  return <details className="chat-evidence" open={defaultOpen || undefined}>
    <summary>
      <span className="chat-evidence-title">本轮材料与依据{citationCount > 0 ? ` · ${citationCount}处原文引用` : ""}{turn.material_changes?.changed && ` · ${turn.material_changes.items.length}份材料有变化`}</span>
    </summary>
    <div className="chat-evidence-body">
      <div className="evidence-actions">
        {turn.summary && turn.summary !== turn.assistant && <p className="evidence-summary">{turn.summary}</p>}
        <button type="button" className="evidence-open-btn" onClick={() => onMaterials(turn)}>查看当时提交的材料</button>
      </div>
      {turn.material_changes?.changed && (
        <section className="diff-section" aria-label="本轮材料变化">
          <p className="diff-note">与上一轮提交的材料对照，继续结合实际输出核对实验目标。</p>
          {turn.material_changes!.items.map(change => <div key={change.material} className="diff-card">
            <p className="diff-header">
              <strong>{change.material}</strong>
              <span className={"diff-badge is-" + change.kind}>{change.kind === "added" ? "新增材料" : change.kind === "removed" ? "移除材料" : "材料已更新"}</span>
              <span className="diff-stats">新增 {change.added} 行，移除 {change.removed} 行</span>
            </p>
            {change.redacted_only && <p className="diff-redacted">敏感行有更新，内容已省略。</p>}
            {change.preview.length > 0 && <pre className="diff-pre">{change.preview.map((row, rowIndex) =>
              <span key={rowIndex} className={"diff-line is-" + row.kind}>
                {`${row.kind === "added" ? "+" : "-"} ${row.kind === "added" ? "新" : "旧"}第${row.line}行：${row.text}`}
              </span>)}</pre>}
            {change.truncated && <p className="diff-truncated">仅展示部分变化，可查看本轮材料或上一轮材料的完整内容。</p>}
          </div>)}
        </section>
      )}
      {(turn.evidence || []).length > 0 && <div className="citation-list">
        {(turn.evidence || []).map((citation, index) => <button key={index} type="button" className="citation-chip" onClick={() => onMaterials(turn, citation)}>
          <span className="citation-loc">{citation.device || "原文"} · 第 {citation.line} 行</span>
          <span className="citation-sep">：</span>
          <code className="citation-quote">{citation.quote}</code>
        </button>)}
      </div>}
    </div>
  </details>;
}

function TurnView({turn, onMaterials, isLatest}: {turn: Turn; onMaterials: OpenMaterials; isLatest?: boolean}) {
  const cancelled = turn.model_status === "cancelled";
  const failed = Boolean(turn.model_status && !["ok", "cancelled"].includes(turn.model_status));
  const names = turn.material_names || [];
  const openEvidence = Boolean(isLatest && !failed && !cancelled && turn.material_changes?.changed);
  const guided = !failed && !cancelled ? parseGuidedTurn(turn) : null;
  const visibleSteps = guided ? [] : filterDuplicateSteps(turn.assistant, turn.steps);
  const badge = !failed && !cancelled ? intentBadgeLabel(turn) : null;

  return <div className={"chat-turn" + (failed ? " chat-saved-error" : "") + (cancelled ? " chat-saved-cancelled" : "")} data-request-text={failed ? turn.user : undefined}>
    <div className="chat-message chat-user">
      <p className="chat-label">
        <span className="chat-actor-badge">{turn.actor || "你"}</span>
        {turn.created_at && <time className="chat-time" dateTime={turn.created_at}>
          {new Date(turn.created_at).toLocaleString("zh-CN", {month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit"})}
        </time>}
      </p>
      <div className="chat-body">{turn.user}</div>
      {names.length > 0 && <div className="chat-materials">材料：{names.slice(0, 2).join("、")}{names.length > 2 ? ` 等 ${names.length} 份` : ""}</div>}
    </div>
    <div className="chat-message chat-assistant">
      <div className="chat-assistant-head">
        <p className="chat-label">
          <span className="chat-brand-dot" aria-hidden="true">L</span>
          <span className="chat-brand-name">LabAgent</span>
          {Boolean(turn.attempt) && <span className="chat-round-badge">第 {turn.attempt} 轮</span>}
          {badge && <span className={"chat-status-badge is-" + badge.kind}>{badge.text}</span>}
          {cancelled && <span className="chat-status-badge is-cancelled">已停止</span>}
          {failed && <span className="chat-status-badge is-failed">未完成</span>}
        </p>
        {guided && turn.summary && <p className="diag-focus-title">{renderInline(turn.summary, "focus")}</p>}
      </div>
      {failed ? <div className="chat-body pending-text">{turn.assistant}</div> : guided ? (
        <div className="diag-structured">
          <section className="diag-block is-analysis">
            <div className="diag-block-label">原因与现象分析</div>
            <FormattedContent text={guided.explanation}/>
          </section>
          <section className="diag-block is-action">
            <div className="diag-block-label">本步检查与操作</div>
            <FormattedContent text={guided.action} copyInlineCommand/>
          </section>
          <section className="diag-block is-observation">
            <div className="diag-block-label">对照观察要点</div>
            <FormattedContent text={guided.observation}/>
          </section>
          <section className="diag-block is-question">
            <div className="diag-block-label">待确认问题</div>
            <p className="diag-question-text">{renderInline(guided.question, "guided-q")}</p>
          </section>
        </div>
      ) : <FormattedContent text={turn.assistant}/>}
      {visibleSteps.length > 0 && <section className="diag-steps-card" aria-label="建议操作步骤">
        <div className="diag-block-label">建议检查与操作</div>
        <ol className="chat-steps">
          {visibleSteps.map((step, index) => {
            const cmd = extractCliCommand(step);
            return <li key={index} className="chat-step-item">
              <span className="chat-step-text">{renderInline(step, `step-${index}`)}</span>
              {cmd && <CopyButton text={cmd} label="复制" copiedLabel="已复制" className="copy-btn step-copy-btn"/>}
            </li>;
          })}
        </ol>
      </section>}
      <Evidence turn={turn} onMaterials={onMaterials} defaultOpen={openEvidence}/>
    </div>
  </div>;
}

export const SavedConversation = memo(function SavedConversation({turns, onMaterials}: ConversationProps) {
  return <>{turns.map((turn, index) => <TurnView key={turn.attempt ?? index} turn={turn} onMaterials={onMaterials} isLatest={index === turns.length - 1}/>)}</>;
});

interface MountedConversation extends ConversationProps {
  host: HTMLDivElement;
  root: Root;
  pending: PendingRequest | null;
}
const mounted = new WeakMap<HTMLElement, MountedConversation>();
const progressRoots = new WeakMap<HTMLElement, Root>();

function paint(state: MountedConversation) {
  // The existing request UI reads the DOM immediately after rendering a result.
  flushSync(() => state.root.render(<><SavedConversation turns={state.turns} onMaterials={state.onMaterials}/><PendingTurn request={state.pending}/></>));
}

function ensureMounted(container: HTMLElement) {
  let state = mounted.get(container);
  if (!state) {
    const host = document.createElement("div");
    host.className = "chat-history";
    container.prepend(host);
    state = {host, root:createRoot(host), turns:[], pending:null, onMaterials:() => {}};
    mounted.set(container, state);
  }
  return state;
}

export function renderTurns(container: HTMLElement, turns: Turn[], onMaterials: OpenMaterials) {
  const state = ensureMounted(container);
  state.pending = null;
  state.turns = turns;
  state.onMaterials = onMaterials;
  paint(state);
}

export function beginPending(container: HTMLElement, input: Pick<PendingRequest, "text" | "type" | "materialCount" | "started">) {
  const state = ensureMounted(container);
  state.pending = {...input, message:"正在发送请求…", delivered:false, elapsed:0, hint:null};
  paint(state);
}

export function updatePending(container: HTMLElement, changes: Partial<PendingRequest>) {
  const state = mounted.get(container);
  if (!state?.pending) return;
  state.pending = {...state.pending, ...changes};
  paint(state);
}

export function failPending(container: HTMLElement, error: string, onRetry: () => void) {
  updatePending(container, {error, onRetry});
}

export function stopPending(container: HTMLElement, message: string) {
  const state = mounted.get(container);
  if (!state?.pending) return;
  state.turns = [...state.turns, {user:state.pending.text, assistant:message, model_status:"cancelled"}];
  state.pending = null;
  paint(state);
}

export function renderProgress(container: HTMLElement, entries: ProgressEntry[]) {
  let root = progressRoots.get(container);
  if (!root) { root = createRoot(container); progressRoots.set(container, root); }
  flushSync(() => root.render(<ProgressList entries={entries}/>));
}

export function removeLastFailure(container: HTMLElement, requestText: string) {
  const state = mounted.get(container);
  const last = state?.turns[state.turns.length - 1];
  if (!state || !last || !last.model_status || last.model_status === "ok" || last.user !== requestText) return;
  state.turns = state.turns.slice(0, -1);
  paint(state);
}

export function clear(container: HTMLElement) {
  const state = mounted.get(container);
  if (state) {
    state.root.unmount();
    mounted.delete(container);
  }
  container.replaceChildren();
}

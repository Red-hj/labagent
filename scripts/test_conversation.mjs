import assert from "node:assert/strict";
import {mkdir} from "node:fs/promises";
import {createRequire} from "node:module";
import {fileURLToPath} from "node:url";
import {build} from "esbuild-wasm";
import {createElement} from "react";
import {renderToStaticMarkup} from "react-dom/server";

process.chdir(fileURLToPath(new URL("../", import.meta.url)));
await mkdir("runtime/tests", {recursive:true});
await build({entryPoints:["frontend/src/conversation.tsx"], outfile:"runtime/tests/react-conversation.cjs",
  bundle:true, platform:"node", format:"cjs", packages:"external"});
const require = createRequire(import.meta.url);
const {SavedConversation, PendingTurn, ProgressList, Composer, MaterialsView} = require("../runtime/tests/react-conversation.cjs");
const render = turns => renderToStaticMarkup(createElement(SavedConversation, {turns, onMaterials(){}}));
const html = render([{attempt:1, user:"<script>user text</script>", assistant:"查看R1接口。", actor:"队友",
  steps:["读取接口状态", "核对两列输出"], material_names:["R1.cfg", "R2.cfg", "topology.txt"],
  evidence:[{device:"R1.cfg", line:2, quote:"<strong>up up</strong>"}]}]);
assert.ok(html.includes("&lt;script&gt;user text&lt;/script&gt;"));
assert.ok(!html.includes("<script>"));
assert.ok(html.includes("&lt;strong&gt;up up&lt;/strong&gt;"));
assert.ok(html.includes("队友"));
assert.ok(!html.includes("topology.txt"),"submitted filenames should stay out of message bubbles");
assert.ok(html.includes("查看提交记录"));
assert.ok(html.includes("核对两列输出"));
assert.equal((html.match(/<summary>查看依据<\/summary>/g) || []).length,1);
const failed = render([{attempt:2, user:"再看一次", assistant:"本次请求未完成", model_status:"unavailable"}]);
assert.ok(failed.includes("chat-saved-error"));
assert.ok(failed.includes('data-request-text="再看一次"'));
const introductory = render([{user:"你好", assistant:"请提供实验材料"}]);
assert.ok(!introductory.includes("查看依据"));
const pendingRequest = {text:"检查新材料", type:"analyze", materialCount:2, started:Date.now(),
  message:"正在读取接口", delivered:true, elapsed:12, hint:"可以先写下一条"};
const pending = renderToStaticMarkup(createElement(PendingTurn, {request:pendingRequest}));
assert.ok(pending.includes("已发送"));
assert.ok(pending.includes("2 份实验材料"));
assert.ok(pending.includes("12秒"));
assert.ok(pending.includes("可以先写下一条"));
const retry = renderToStaticMarkup(createElement(PendingTurn, {request:{...pendingRequest,error:"采集失败"}}));
assert.ok(retry.includes("重新发送"));
assert.ok(retry.includes("回复未完成"));
assert.ok(!retry.includes("typing-dots"));
const progress = renderToStaticMarkup(createElement(ProgressList, {entries:[{key:"item:r1", message:"接口检查失败", status:"failed"}]}));
assert.ok(progress.includes('data-status="failed"'));
const composer = renderToStaticMarkup(createElement(Composer, {disabled:false, canSend:false, sending:true, placeholder:"等待时继续写草稿", onSubmit(){}}));
assert.ok(composer.includes("等待回复"));
assert.ok(composer.includes("等待时继续写草稿"));
assert.ok(composer.includes('id="followup-message"'));
assert.ok(!composer.match(/<textarea[^>]*disabled/));
assert.ok(composer.match(/<button[^>]*disabled/));
const materialProps = {materials:[{name:"R1.cfg", text:"<R1>\r\nup up"},
  {name:"screen.txt", text:"识别文字", screenshot:{name:"接口截图", imageUrl:"/recording/image"}}],
  busy:true, onRemove(){}, onSave(){}, onScreenshot(){}};
const materialHtml = renderToStaticMarkup(createElement(MaterialsView, materialProps));
assert.ok(materialHtml.includes("&lt;R1&gt;"));
assert.ok(materialHtml.includes("2 行内容"));
assert.ok(materialHtml.includes('aria-label="移除 R1.cfg"'));
assert.ok(materialHtml.includes('aria-label="修正 接口截图 的识别文字"'));
assert.ok(materialHtml.match(/<textarea[^>]*disabled/));
const locatedHtml = renderToStaticMarkup(createElement(MaterialsView, {...materialProps,
  location:{name:"R1.cfg", line:2, quote:"up up", text:"<R1>\r\nup up"}}));
assert.ok(locatedHtml.includes('第2行：up up'));
const changedHtml = renderToStaticMarkup(createElement(MaterialsView, {...materialProps,
  location:{name:"R1.cfg", line:2, quote:"up up", text:"old snapshot"}}));
assert.ok(!changedHtml.includes("<mark"), "a citation from an older snapshot must not highlight changed text");
console.log("React conversation passed: messages, citations, pending replies, retry state, tool progress and editable waiting drafts");

const changed = render([{attempt:2, user:"核对新输出", assistant:"接口已恢复，继续核对邻居", material_changes:{
  has_previous:true, changed:true, items:[{material:"R1.log",kind:"updated",added:1,removed:1,
    redacted_only:false,truncated:false,preview:[
      {kind:"removed",line:2,text:"GE0/0/0 down"},
      {kind:"added",line:2,text:"GE0/0/0 up <script>"}]}]}}]);
assert.ok(changed.includes('<details class="chat-evidence">'),"material changes should remain collapsed");
assert.ok(changed.includes("旧第2行：GE0/0/0 down"));
assert.ok(changed.includes("新第2行：GE0/0/0 up &lt;script&gt;"));
assert.ok(!changed.includes("<script>"));

const rich = render([{attempt:3, user:"怎么看邻居？", assistant:"请检查接口和邻居状态：\n```bash\ndisplay ospf peer\n<script>alert(1)</script>\n```\n然后执行：\n<R1> display ip interface brief\n- 确认 `GigabitEthernet0/0/0` 为 **up**", steps:["在 R1 执行 `display ospf peer brief`"]}]);
assert.ok(rich.includes("code-card"));
assert.ok(rich.includes("cli-snippet"));
assert.ok(rich.includes("copy-btn"));
assert.ok(rich.includes("复制命令"));
assert.ok(rich.includes("inline-code"));
assert.ok(rich.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
assert.ok(!rich.includes("<script>alert(1)</script>"));
assert.ok(!rich.includes("style=\""));

const longAnswer = ("先核对两端的接口地址和掩码，确认它们属于同一网段。再对照两个终端的输出，确认链路两端都已启用。").repeat(6)
  + "随后检查 `show route 10.0.0.1`。";
const longReply = render([{user:"继续", assistant:longAnswer}]);
assert.ok((longReply.match(/class="formatted-paragraph"/g) || []).length > 1);
assert.ok(longReply.includes('<code class="inline-code">show route 10.0.0.1</code>'));
assert.ok(render([{user:"继续", assistant:"``` bash extra\n- \n### \n文字仍可显示"}]).includes("文字仍可显示"));

const explanation = "PC1 发往 `192.0.2.10` 的数据需要经过默认网关，抓到的 DHCP 回显可以用于核对实际获得的地址。接着要核对这个地址是否出现在路由器的互联接口上，才能判断数据包能否交给下一跳。现有的 ARP 回显显示其中一条记录没有链路层地址，可以把这一条记录和同网段的探测结果一起看。";
const guidedReply = render([{user:"继续排查", summary:"核对网关与终端现象", steps:["检查 PC1 的终端状态"],
  assistant:[explanation, "检查 PC1 的终端状态", "对照两次测试结果。", "你看到了什么？"].join("\n\n")}]);
assert.ok(guidedReply.includes('<h3 class="diag-focus-title">核对网关与终端现象</h3>'));
assert.ok(guidedReply.includes('<h4 class="diag-block-label">原因与现象</h4>'));
assert.ok((guidedReply.match(/class="formatted-paragraph"/g) || []).length >= 4);
assert.ok(guidedReply.includes('<code class="inline-code">192.0.2.10</code>'));

for (const action of ["display ospf peer brief", "在 R1 执行 display ospf peer brief，保留输出。"]) {
  const assistant = ["GE0/0/1 已启用。", action, "检查 10.3.3.3/32。", "收到了邻居通告吗？"].join("\n\n");
  const guided = render([{attempt:1, user:"请检查 OSPF", assistant, steps:[action]}]);
  assert.equal((guided.match(/class="diag-block is-/g) || []).length, 4);
  assert.equal((guided.match(/aria-label="复制命令"/g) || []).length, 1);
  assert.equal((guided.match(/display ospf peer brief/g) || []).length, 1);
  assert.ok(guided.includes('class="tech-token">10.3.3.3/32'));
  assert.ok(guided.includes('class="tech-token">GE0/0/1'));
}

# LabAgent 前端改版交接

核对日期 2026-12-05（北京时间）

这份说明给接手改版的前端同学。LabAgent 的学生主流程是 **上传实验材料 → 诊断并查看依据 → 补交修改后的设备输出 → 在原对话复测 → 保存报告**。课堂版还有一条流程 **老师发布任务 → 学生输入任务码 → 实验电脑采集 → 教师查看证据与评分**。改版时优先让这两条流程在桌面和手机上都能顺畅完成。

## 1. 从哪里开工

| 改动范围 | 建议基线 |
| --- | --- |
| 首页排障、对话、资料库、拓扑和协作 | 从团队最新的 `main` 切个人分支。本次核对的主线提交为 `8e606f0`。 |
| 实时实验、教师看板，或首页到课堂的完整动线 | 从 [PR #120](https://github.com/Red-hj/labagent/pull/120) 的 `feat/live-classroom` 建前端个人分支。维护者工作站的课堂工作树位于 `runtime/prelim-candidate`。 |

外地或远程协作者可以从 Git 仓库获取已推送的基线。现有工作站上打开项目外层目录时，先用 `git status -sb` 看自己在哪个工作树。课堂版入口与线上部署取决于发布版本。公共页面或 API 若要一起改，开工前在团队沟通里写明入口、交互和影响范围。协作改动走个人分支和 PR。见 [项目仓库](https://github.com/Red-hj/labagent)、[课堂草稿 PR #120](https://github.com/Red-hj/labagent/pull/120) 和仓库中的 `AGENTS.md`。

## 2. 本地怎么跑

建议和 CI 对齐，使用 **Python 3.12、Node.js 24**。在**要改版的 checkout 根目录**打开 PowerShell。Windows 完整环境可运行 `setup.cmd` 安装 Python 依赖和 OCR 模型，再执行下面的命令。

```powershell
npm.cmd ci --ignore-scripts
npm.cmd run check:web
npm.cmd run build:web
.\start.cmd
```

默认浏览器地址是 `http://127.0.0.1:8765/`。端口冲突时可用 `.\.venv\Scripts\python.exe -B app.py serve --host 127.0.0.1 --port 8766` 单独启动，然后访问 8766。首页、课堂和工作台由 **Python 服务**同时提供页面和 API。

- **只改 HTML、CSS 或原生 JS**。修改后刷新页面。遇到缓存时用 `Ctrl+F5`。
- **改了 React 或 TypeScript**。重新执行 `npm.cmd run check:web` 和 `npm.cmd run build:web`，刷新浏览器。入口是 `frontend/src/conversation.tsx`，构建输出是 `web/react-conversation.js` 及其许可证文件。改源文件后把有实际内容变化的构建产物一并提交。
- **快速准备演示数据**。首页有「OSPF 核对」「录屏回放」「FRR 实测」。可以先载入示例验证页面、材料和记录样式；真实模型诊断使用项目 `.env` 中的环境配置，从 `.env.example` 了解变量。团队密钥和测试账号口令通过现有私有渠道提供。

## 3. 要改哪个页面，去哪个文件

项目是 **原生 HTML、CSS、JavaScript 页面 + React 19 / TypeScript 组件**。React 组件通过 `window.LabConversation` 嵌进页面，前端资源随 Python 服务加载。

| 页面或功能 | 主要文件 | 动手位置 |
| --- | --- | --- |
| 首页 `/` 的导航、排障布局、主题与动效 | `web/student.html`、`web/student.css`、`web/student.js`、`web/ambient-network.js` | 改页面结构、间距和视觉变量。首页深浅色样式在 `student.css` 的 `html[data-theme]`，背景动效另有暂停开关。 |
| 对话气泡、输入框、材料、进度和引用 | `frontend/src/conversation.tsx`、`composer.tsx`、`materials.tsx`、`request-view.tsx`、`formatted-text.tsx` | 这些 TSX 位于同一目录。页面层的会话、材料和引用逻辑在 `web/student.js`，流式进度和恢复在 `web/task-control.js`、`web/execution-state.js`。 |
| 拓扑地图、路径解释与团队协作 | `web/network-room.js`、`web/network-room.css` | 地图、路径检查、共享房间、邀请和同步视图多由 JS 创建，改布局时也检查动态渲染代码。 |
| 历史侧栏、课程资料、个人账号与记忆 | `web/session-history.js`、`web/course-knowledge.js`、`web/personal-memory.js` 及各自同名 CSS | 入口、侧栏和弹窗外壳在 `web/student.html`。 |
| 连接实验电脑窗口 | `web/devices.js`、`web/devices.css`、`frontend/src/lab-connection.tsx`、`frontend/src/lab-connection-state.ts` | 外壳在首页 HTML，React 负责显示配对码、在线状态和采集操作，状态文件负责请求和忙碌状态。 |
| 实时实验 `/live-lab`、教师看板 `/teacher` | `web/classroom.html`、`web/classroom.css`、`web/classroom.js` | 两个角色共用 HTML 和 JS，由页面路径区分。老师的新建任务、成绩表、学生详情与学生端的实时进度、提示、日志和报告可分别定位。 |
| 专业工作台 `/workbench` | `web/index.html`、`web/app.js`、`web/style.css`、`web/knowledge.css` | 独立的结构化实验输入和结果页面。只改首页时从 `student.html` 进入。 |
| 页面路由、静态资源与 API | `labagent/server.py`、`docs/接口说明.md` | 新增独立静态文件或页面入口前，检查 Python 静态路由是否会提供该文件；现有页面的脚本加载顺序在对应 HTML 下方。 |

## 4. 改版重点与交互细节

**首页优先**把「开始诊断」「补充材料」「核对新结果」放在对应阶段一眼能找到的位置。手机上先让用户看到当前结论、下一步和原文入口，再展开技术细节。**课堂优先**让学生看到「设备是否在线、哪些目标待补证、下一步怎么做」，让教师一眼分清当前任务、学生完成度和导出入口。

- **HTML 与脚本一起调整。** 很多节点通过 DOM ID、`data-*`、`aria-controls` 或按钮事件关联。改名、挪动弹窗或拆组件时把相关引用一起改。React 源码与原生 JS 通过挂载节点交换状态。
- **保留任务状态和证据关系。** 页面要有等待、请求失败、无材料、离线、通过和待补证的状态提示。补材料和复测继续使用原对话，引用仍能定位到正确文件、行号或录屏时间。换任务后，过期回复、设备回显、草稿和评分详情应留在各自任务范围内。
- **留出窄屏和键盘体验。** 用约 390 px 的窄屏和约 1440 px 的桌面检查。长命令、原文、成绩表须可阅读；历史侧栏、弹窗、Tab 焦点和暂停动效入口仍可用。

## 5. 改完怎么验收

| 场景 | 操作与预期 |
| --- | --- |
| 首页排障 | 用「OSPF 核对」或课程测试材料，走一遍添加材料、开始诊断、引用跳转、同会话补证、核对新结果和保存报告。再检查一次发送失败可重试，以及切到历史后正确恢复会话。 |
| 地图和协作 | 用带设备名的示例检查路径，点依据跳回原文。用两个浏览器会话测试同一邀请房间、同步材料和版本提示。 |
| 电脑连接 | 检查未登录入口、配对等待、在线、忙碌、采集失败后的重试。确认「仅采集材料」与「采集并核对」仍执行各自对应的操作。 |
| 课堂学生和老师 | 两个不同的任务各带不同材料，切换任务时检查旧名单和回显；教师编辑评语时触发后台刷新，确认未保存文字保留；成绩导出应对应当前选中的任务。真设备和模型验收由团队另安排，界面先用测试案例走查。 |

提交前在仓库根目录执行：

```powershell
npm.cmd run check:web
npm.cmd run build:web
node scripts/test_conversation.mjs
node scripts/test_lab_connection.mjs
node tests/test_workspace_interactions.js
node tests/test_chat_requests.js
node tests/test_task_control.js
```

若交接分支已包含 `tests/test_classroom_ui.js`，课堂相关改动再运行 `node tests/test_classroom_ui.js`。PR 说明写清改了哪些入口、用哪个案例验证，并附桌面和窄屏截图。涉及接口字段变化时同时指出兼容影响。

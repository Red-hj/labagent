# eNSP 安装排障与卸载恢复

适用范围为 Windows 11 上的华为经典版 eNSP 1.3.00.100。实测于 2026-12-09，配置复核于 2026-12-12。未验证 eNSP Pro。

| 你要做什么 | 从这里开始 |
| --- | --- |
| 给队友装一台实验机 | [一、安装与验收](#一安装与验收) |
| R1 启动失败，提示错误代码 40 | [设备启动失败速查](#设备启动失败速查) |
| 查这次动过哪些设置 | [三、变更记录](#三变更记录) |
| 卸载并恢复日常 Windows 环境 | [四、卸载与恢复](#四卸载与恢复) |

## 设备启动失败速查

**先做一次单机测试。** 保存工程，停止已启动的设备。新建空白拓扑，只放一台 AR1220，右键启动，记下报错时间。双击设备打开控制台，等启动信息结束，按回车，输入 `display version`。能看到 VRP 版本就说明这台路由器已经启动。测试结束后将它停止。

| 单机测试结果 | 下一步 |
| --- | --- |
| 能看到 VRP 版本，原工程却启动失败 | 复制整个原工程目录（包括设备配置），用副本先只启动 R1，再逐台启动其他设备。若加到某台才出错，记录设备名、可用内存和当时的日志。可再用课程原始样例对照，保留原工程。 |
| 空白拓扑也弹出“启动设备失败，错误代码 40” | 继续下面的第 1 步。这个代码本身无法区分模板、驱动和虚拟化问题。 |
| 没有报错，控制台一直显示 `#####` | 先确认对应虚拟机是否仍在运行，再按[控制台与网络排查](#二按现象排查)检查端口和 Host-Only 网卡。 |
| 能进 VRP，只是 Ping 不通或 LabAgent 读不到 | 跳到[实验验收](#一安装与验收)。先在 eNSP 控制台核对接口和路由，再核对连接器使用的工程和端口。 |

### 1. 确认 VirtualBox 和 AR 模板

1. 打开 Oracle VM VirtualBox 管理器。若管理器本身打不开，先记录弹窗中的具体错误，核对课程配套版本与驱动，再通过可信安装包修复。保留已有虚拟机，暂缓重装 eNSP。
2. 在列表中查找 `AR_Base`。**只有缺少模板时**，在 eNSP 里打开“菜单 → 工具 → 注册”，勾选 AR 并注册。若注册失败，查看 eNSP 安装目录下的 `vboxserver\log\install.log`。若标为“不可访问”，先看详情中缺失的文件和路径，保留虚拟磁盘及快照。
3. 回到 eNSP 再启动空白拓扑中的单台 AR。不要在 VirtualBox 中手动启动或删除基础模板。若仍失败，查本次启动的日志。

### 2. 找到报错时刻的第一条具体错误

在 VirtualBox 管理器中选中本次失败的设备实例，打开“显示日志”，查看 `VBox.log`。如果没有对应实例或日志时间对不上，在资源管理器地址栏输入 `%USERPROFILE%\.VirtualBox`，查看 `VBoxSVC.log`。只参考本次失败附近的记录。找不到对应日志时保留注册结果与弹窗截图。

| 日志或现场线索 | 怎么处理 |
| --- | --- |
| 提示文件不存在、镜像找不到或模板不可访问 | 对照报错路径检查文件是否存在。缺少课程镜像时向老师获取原版，按课程说明修复注册，再测单台 AR。 |
| 明确提示驱动加载失败、签名问题或驱动被阻止 | 在 Windows 安全中心查看不兼容驱动名称，核对是否属于 VirtualBox。优先使用课程认可且兼容的版本，或换实验机。不要删除系统驱动文件。 |
| 出现 `VT-x is not available`、`AMD-V is not available` 或类似硬件虚拟化错误 | 看第 3 步，区分固件未启用虚拟化与 Windows 正在使用虚拟化。 |
| 报内存不足或资源分配失败 | 保存工作，关闭暂时不用的虚拟机和应用，再测单台。单台正常后逐台启动，确认是哪一步耗尽资源。 |
| 只有 `E_FAIL` 或错误 40 | 再看该行前后的具体错误。暂时不要改引导项、关闭防护或卸载抓包工具。 |

### 3. 只读核对虚拟化状态

打开“任务管理器 → 性能 → CPU”，记录“虚拟化”是否启用。再把以下代码粘贴到 Windows PowerShell。它只读取状态，无需下载脚本。查询失败时可用 `Win + R` 打开 `msinfo32`，查看系统摘要中的虚拟机监控程序和基于虚拟化的安全性。

```powershell
try {
    $computer = Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop
    $computer | Select-Object HypervisorPresent | Format-List
} catch {
    Write-Output 'HypervisorPresent 未核实'
}
try {
    $guard = Get-CimInstance -Namespace 'root\Microsoft\Windows\DeviceGuard' -ClassName Win32_DeviceGuard -ErrorAction Stop
    $guard | Select-Object VirtualizationBasedSecurityStatus, SecurityServicesRunning | Format-List
} catch {
    Write-Output 'VBS 与内存完整性状态未核实'
}
```

- **CPU 虚拟化显示禁用。** 在实体电脑上按厂商说明检查 UEFI 中的 Intel VT-x 或 AMD SVM 设置。学校管理的电脑请联系管理员。保持安全启动开启。
- **CPU 虚拟化已启用，`HypervisorPresent=True`。** 如果日志同时指向硬件虚拟化不可用，旧版 VirtualBox 可能与当前 Windows 虚拟化环境冲突。`VirtualizationBasedSecurityStatus=2` 表示 VBS 正在运行，`SecurityServicesRunning` 包含 `2` 表示内存完整性正在运行。这些值单独出现都不能证明故障原因。
- **确认存在兼容冲突。** 日常使用 WSL 2 或 Docker 的同学，优先换课程实验机运行 eNSP。若必须使用专用 Windows 实验机，请管理员先核对[安装前留底](#1-安装前留底)，再参照[微软兼容性说明](https://learn.microsoft.com/en-us/troubleshoot/windows-client/application-management/virtualization-apps-not-work-with-hyper-v)评估调整。每次只调整一项，重启后重新读取状态并做单机测试。无效就恢复该项。不要照搬他人的启动项编号或注册表值。
- **`HypervisorPresent=False` 或查询失败。** 回到本次日志核对具体错误。前者没有检测到运行中的监控程序，后者是状态未知。两种情况都不应继续盲改系统设置。

### 4. 复测和反馈

修复后先确认单台设备能返回 VRP 版本，再启动 `2-1Single-Area OSPF` 的 R1、R2、R3。等邻接建立后，在 R1 运行 `display ospf peer` 和 `ping -c 5 10.0.2.2`。本项目样例中 R2 邻居应为 Full，Ping 应为 5 发 5 收。其他拓扑按其自身实验目标验收。

**仍然失败时，把下面几项发到队内。** 日志只截取首条具体错误附近几行，遮住用户名、路径中的个人信息和设备标识。不要上传整份系统报告、引导备份或恢复密钥。

```text
Windows 版本（winver） / eNSP 版本 / VirtualBox 版本：
设备型号、报错时间、错误码：
空白单台 AR 能否进入 VRP / 原工程在哪台失败：
VirtualBox 能否打开 / AR_Base 是否可用：
CPU 虚拟化 / HypervisorPresent / VBS 状态 / SecurityServicesRunning：
首条具体报错（脱敏）：
做过哪一步，复测结果如何：
```

只需继续做 LabAgent 材料分析时，可先下载 [R1 回显](demo/competition/evidence/ensp-single-area-live/R1.txt) 和 [R2 回显](demo/competition/evidence/ensp-single-area-live/R2.txt) 上传回放。现场改配置、实时监测和采集新回显仍需可运行的实验机。

## 一、安装与验收

### 1. 安装前留底

- 优先用课程实验机或专用备用机。旧版 VirtualBox 可能与 Windows 虚拟化功能冲突。依赖 WSL 2、Docker Desktop 或其他虚拟机的主力机，先确认能否改用已有实验机。
- 保存原有虚拟机清单、抓包软件版本和网络适配器截图。用下方命令记录启动项与安全配置，**包括“找不到指定的注册表值”这种结果**。如果将来涉及引导修改，先确认能从另一台设备取到 BitLocker 恢复密钥。不要把密钥、启动配置备份或系统原始输出发到仓库。
- 通过课程授权渠道获取配套安装包，核对来源、版本、发布者及校方提供的校验值。此次留存的 eNSP 安装包未检测到数字签名，不能据此确认来源。无法核验时向课程负责方索取可信副本。仓库不分发安装包和镜像。

以下在管理员 PowerShell 中运行，命令只读取当前状态。安装前、遇到错误 40 时、卸载重启后各保留一份结果。

```powershell
bcdedit.exe /enum '{current}'
bcdedit.exe /enum '{bootmgr}' /v
bcdedit.exe /enum osloader /v
Get-CimInstance Win32_ComputerSystem | Select-Object HypervisorPresent
Get-CimInstance -Namespace root\Microsoft\Windows\DeviceGuard -ClassName Win32_DeviceGuard |
    Select-Object VirtualizationBasedSecurityStatus, SecurityServicesConfigured, SecurityServicesRunning
reg.exe query 'HKLM\SYSTEM\CurrentControlSet\Control\DeviceGuard' /v EnableVirtualizationBasedSecurity
reg.exe query 'HKLM\SYSTEM\CurrentControlSet\Control\DeviceGuard\Scenarios\HypervisorEnforcedCodeIntegrity' /v Enabled
Get-CimInstance Win32_SystemDriver |
    Where-Object { $_.Name -match '^(VBox.*|npf|npcap|npcap_wifi)$' } |
    Select-Object Name, State, StartMode
wsl.exe --list --verbose
```

没有安装 WSL 时可跳过最后一行。遇到拒绝访问或 CIM 不可用时记为“未核实”，不能解读为“已关闭”。也可以用 `msinfo32` 查看“基于虚拟化的安全性”和正在运行的服务。

### 2. 复现实验环境

下表按当时安装包编号排列，版本用于复现实验。WinPcap 已多年不更新，优先遵循课程提供的兼容清单。不要为复现版本直接覆盖已有虚拟机软件或抓包驱动。

| 顺序 | 本次使用的版本 | 完成后检查 |
| --- | --- | --- |
| 01 | Oracle VM VirtualBox 5.2.44，构建 139111 | 打开管理器，在仅主机网络管理器检查 Host-Only 适配器。确认已有虚拟机仍在。 |
| 02 | Wireshark 3.0.2 x64 | 留意安装向导附带的抓包驱动。已有 Npcap 时先核对兼容模式及其他软件依赖。 |
| 03 | WinPcap 4.1.3 | 仅在课程旧版套件确实需要时使用。无需为模仿本机而同时安装两套驱动。 |
| 04 | 华为 eNSP V1.3.00.100 | 沿用默认目录，安装结束后检查设备模板注册，再开一台 AR。 |

1. 每完成一项就检查能否打开。安装程序要求重启时，完成重启再继续。保留系统防护的默认设置，先试能否正常工作。
2. 关闭正在运行的模拟设备。在 VirtualBox 中确认有 `AR_Base`。缺失时打开 eNSP 的“菜单 → 工具 → 注册”，选中所需 AR 设备并注册。只做本例无需启动 WLAN。模板已存在时不要反复导入或删除快照。
3. 先新建空白拓扑，拖入一台 AR1220 并启动。控制台能看到提示符、`display version` 能返回 VRP 信息后，停掉该机，再开完整样例。仅能打开 eNSP 首页还不能证明设备能启动。
4. 打开 `C:\Program Files\Huawei\eNSP\examples\2-1Single-Area OSPF\2-1Single-Area OSPF.topo`，建议先将整个样例目录复制到自己的实验目录，打开复制件。启动 R1、R2、R3，等邻接建立后按下表验收。

| 验收项 | 在设备控制台执行 | 本次正常结果 |
| --- | --- | --- |
| 接口 | R1、R2 各执行 `display ip interface brief` | GE0/0/0 均为 up/up，R1 为 10.0.123.1/24，R2 为 10.0.123.2/24 |
| 邻接 | 两端执行 `display ospf peer` | Area 0.0.0.0 中两端互为 Full |
| 路由 | 两端执行 `display ip routing-table` | R1 有到 10.0.2.0/24 的 OSPF 路由，R2 有到 10.0.1.1/32 的 OSPF 路由 |
| 双向验证 | R1 执行 `ping -c 5 10.0.2.2`，R2 执行 `ping -c 5 10.0.1.1` | 两端均 5 发 5 收 |

样例中三台 AR1220 经 CLOUD1 接入 10.0.123.0/24，控制台显示 VRP 5.130。接 LabAgent 时先核对拓扑内的控制台端口。本机 R1、R2、R3 分别为 2000、2001、2002，其他电脑以各自拓扑为准。只在本机连接，无需向公网开放端口。详见[实验环境与复测](https://github.com/Red-hj/labagent/blob/main/docs/实验环境与复测.md)。

## 二、按现象排查

| 现象 | 先查什么 | 下一步 |
| --- | --- | --- |
| eNSP 能打开，R1 报“启动设备失败，错误代码 40” | 单台 AR 是否也失败、`AR_Base` 是否注册、VirtualBox 是否能打开、失败时段的日志 | 模板缺失先注册。若日志提示硬件虚拟化不可用，再对照下方运行状态。代码 40 单独不能确定根因。 |
| 设备已启动，控制台长期只有 `#####` | 等待启动完成，核对设备端口、VirtualBox Host-Only 网卡和地址 | 本机仅主机网卡为 192.168.56.1/24，和实验互联段不同。先查网段冲突和实际拦截记录，按需只允许可信程序和必要网络范围，勿关闭整机防火墙。 |
| Npcap 安装异常或 Wireshark 找不到接口 | 对照“已安装的应用”、驱动状态和 Npcap 安装日志 | 确认其他工具是否依赖抓包驱动，再用原厂卸载或修复程序处理。不要手工覆盖 DLL 或删除 `.sys` 文件。 |
| 已能进 VRP，Ping 仍失败 | 查接口、OSPF 邻居和路由表 | 进入实验排障，先对照上表找第一处差异，暂缓重装。 |
| eNSP 控制台正常，LabAgent 读不到数据 | 确认当前打开的拓扑、设备是否已启动及本机端口是否匹配 | 重新授权连接器并检查采集记录。手动运行连接器时可在仓库根目录用 `python scripts/connect_lab.py --probe` 复核已配置的设备。 |
| 重启后 WSL 2 / Docker 异常 | 查本次进入的是普通启动项还是测试项 | 在普通 Windows 11 下重试。任务管理器里 `VmmemWSL` 的内存数值本身不能判定故障。 |

**区分启动配置与实际状态。** `{current}` 是这次实际选中的启动项，`{default}` 是默认项。`bootsequence` 只指定下一次启动顺序。`HypervisorPresent=True` 表示这次启动检测到虚拟机监控程序。`VirtualizationBasedSecurityStatus` 为 0、1、2 分别表示未启用、已启用但未运行、正在运行。`SecurityServicesRunning` 包含 2 时表示内存完整性正在运行。注册表数值不能替代这些运行状态。

日志入口包括 eNSP 安装目录下的 `vboxserver\log\install.log`（模板注册记录）、VirtualBox 管理器的“显示日志”（对应虚拟机的运行日志）和 `%USERPROFILE%\.VirtualBox\VBoxSVC.log`（管理服务）。先记下报错时间，再找同一时间段的首条具体错误。安装日志显示注册成功，只证明模板已就绪。

**这次的排查顺序。** 最初普通 Windows 11 下 R1 多次报 40。创建测试启动项并设置 `hypervisorlaunchtype Off` 后仍有失败，后来又为该项设置 `vsmlaunchtype Off`。即使已进入测试项且两项都显示 Off，当时仍曾检测到虚拟机监控程序和 VBS。之后将全局 VBS 值设为 0，指定下一次进入测试项并重启，最终完成真机回显采集。过程涉及多次修改和重启，无法单独归因于其中一步。队友遇到同一报错，先查本机日志；若必须降低系统防护才能复现，优先换课程实验机。

## 三、变更记录

“已执行”来自当时的命令记录和启动输出。“复核”来自 12 月 12 日文件与注册表检查。**12 月 12 日留档时未能以管理员权限读取当时的 BCD 或 CIM 运行状态。操作前请先在自己的电脑复查。**

| 对象 | 已执行或复核到的状态 | 恢复时注意 |
| --- | --- | --- |
| Windows 引导 | 从当时的普通 Windows 11 启动项复制出 `Windows - eNSP Test`。原 Windows 11 当时保留 `hypervisorlaunchtype Auto`。测试项的 `hypervisorlaunchtype`、`vsmlaunchtype` 均设为 `Off`，用过 `bcdedit /bootsequence` | 测试项与日常项指向同一套 Windows。切回日常项后再清理测试项，不要照抄其他机器的编号。 |
| 全局 VBS | 已执行 `reg.exe add`，将 `HKLM\SYSTEM\CurrentControlSet\Control\DeviceGuard` 下的 `EnableVirtualizationBasedSecurity` 写为 DWORD 0。复核仍为 0 | 该值跨启动项生效。删除测试启动项不会撤销它。修改前是 1、0 还是不存在，未保留可靠记录。 |
| 内存完整性 HVCI | 复核 `DeviceGuard\Scenarios\HypervisorEnforcedCodeIntegrity` 下 `Enabled=0`，当时遇到过无法重新开启的情况 | 未确认原值及具体改动者。先处理系统点名的不兼容驱动，再通过 Windows 安全中心恢复。 |
| 虚拟机与网络 | 安装日志显示 `AR_Base` 和 `WLAN_AC_Base`、`WLAN_AD_Base`、`WLAN_SAP_Base`、`WLAN_AP_Base` 已注册并创建快照。Host-Only 实测 192.168.56.1/24 | 按路径判断哪些属于 eNSP。没有证据证明该地址曾被手动改写。 |
| 防火墙 | 复核有 `eNSP_Client.exe`、`eNSP_VBoxServer.exe` 在公用网络上的 TCP、UDP 入站允许规则 | 这是现有记录，未经确认是安装器还是人工建立。新安装无需照搬公用网络放行。 |
| 抓包组件 | 已安装项显示 Npcap 0.995。尝试安装 1.90 的日志以 `Aborting` 结束。`npcap.sys` 为 0.995，`System32\Npcap\wpcap.dll` 的产品版本字段显示 `1.9.1-PRE-GIT` | 不能据 DLL 字段判定升级成功。`npcap`、`npcap_wifi` 的 `Start=4`（禁用），WinPcap 的 `NPF` 为 `Start=2`（自动）。这些是启动配置，不代表驱动正在运行。 |

没有记录表明这次卸载过 Hyper-V、WSL 或虚拟机平台，也没有证据表明改过 BIOS 虚拟化或启用过 Windows 7 兼容模式。无需按猜测反向改动。内存完整性属于“设备安全性 → 内核隔离”，与防火墙是两组设置。

## 四、卸载与恢复

按顺序逐项勾选。**遇到无法辨认的启动项、非本实验的虚拟机、单位管理策略或不确定的驱动依赖，就停在该项，保留现状。**

### A. 先保存实验

- [ ] 将实验保存到工程，停止 LabAgent 实时监测并断开连接，停止设备，退出 eNSP、VirtualBox 和 Wireshark。
- [ ] 复制整个 `2-1Single-Area OSPF` 文件夹到安装目录以外。本机目录里有一份 `.topo` 和三个设备子目录，每个子目录都有 `vrpcfg.zip`。只复制拓扑会漏掉设备配置。把自己另存的工程、截图、录屏和需要的日志一起留好。
- [ ] 核对副本中的拓扑和三个配置压缩包能正常打开。GitHub 的 R1、R2 文本只保留回显，不能代替工程。断开连接后，LabAgent 源码和已有回放可以保留。

### B. 先能正常进入日常系统，再卸载软件

- [ ] 重启，选择普通 **Windows 11**。运行第一节的只读检查，确认 `{current}` 的描述为普通 Windows 11。若仍是 `Windows - eNSP Test`，请先切回普通项，再继续处理引导。
- [ ] 在“设置 → 应用 → 已安装的应用”或 `appwiz.cpl` 中先卸载 **eNSP V1.3.00.100**。按向导提示重启。不要直接删安装目录。
- [ ] 若保留 VirtualBox，在管理器核对残留的五个模板。只有当它们的配置路径属于 `Huawei\eNSP\VBoxServer` 且无其他依赖时才移除注册。优先选择仅移除，避免删除虚拟磁盘。原有虚拟机、虚拟磁盘与快照保留。
- [ ] 若 VirtualBox 5.2.44 只为 eNSP 安装，且没有其他虚拟机依赖，再通过程序和功能卸载。若找不到卸载项，用可信的同版 Oracle 安装程序检查维护或卸载选项。不要手删 `VBoxDrv` 等驱动。
- [ ] 若不再抓包，卸载为本次实验安装的 Wireshark、WinPcap 和 Npcap，各自在应用列表核对。若仍使用 Wireshark 或其他抓包工具，保留依赖，优先采用受支持版本及配套驱动。遇到旧 Npcap 卸载失败，先保存 `C:\Program Files\Npcap\install.log`，按厂商指引修复。不要把所有驱动统一改为自动启动。
- [ ] 重启。用 `ncpa.cpl` 复核仅主机网卡，用 `wf.msc` 查看入站规则。仅清理已确认由此次安装留下、程序路径已失效的 eNSP 规则。保留其他虚拟机需要的网卡，以及 WSL、Hyper-V、VPN 和物理网卡。

### C. 清理启动项，恢复安全配置

1. **备份引导。** 确认 BitLocker 恢复密钥可用。在管理员 PowerShell 运行下方命令。导出失败时先停止修改；将备份留在本机，不上传。

```powershell
$backup = Join-Path $env:USERPROFILE ("BCD-before-ensp-cleanup-" + (Get-Date -Format yyyyMMdd-HHmmss))
bcdedit.exe /export $backup
bcdedit.exe /enum '{current}'
bcdedit.exe /enum '{bootmgr}' /v
bcdedit.exe /enum osloader /v
```

2. **只处理测试项。** 运行 `msconfig`，在“引导”页确认普通 Windows 11 为当前操作系统、默认操作系统。若默认仍是测试项，先将普通 Windows 11 设为默认并重启验证。确认没有待执行的测试项 `bootsequence` 后，只选 **Windows - eNSP Test** → 删除 → 应用。测试项已不存在就跳过。不要删除 `{current}`、`{default}`、`{bootmgr}`、恢复环境或任何分区。重启后再查一次。
3. **恢复全局 VBS。** 有安装前记录时按原值恢复。原来明确为 DWORD 1 才恢复为 1；原来明确不存在才移除这次新增的单个值；原来为 0 则无需改动。**本机没有确认原值。** 如果目标是恢复安全防护，可在清理旧驱动后按下一步启用内存完整性，并核实 VBS 运行状态。若被策略管理或仍未启动，按微软文档检查有效策略，联系管理员处理。不要删除整个 DeviceGuard 项或导入其他机器的注册表。
4. **恢复内存完整性。** 打开“Windows 安全中心 → 设备安全性 → 内核隔离详细信息 → 内存完整性”。如需恢复为开启，打开后重启；若受阻，记录“查看不兼容的驱动程序”中列出的文件名、厂商和版本。只更新或卸载对应软件后重试。勿凭文件名猜测、强删驱动或关闭安全启动。

### D. 复测通过才算完成

- [ ] 重启能直接进入普通 Windows 11。测试项已清理或明确决定保留。普通项的 `hypervisorlaunchtype` 与原记录一致。
- [ ] 已按目标复核 Windows 安全中心和第一节命令。若目标为开启内存完整性，重启后确认开关保持开启、VBS 状态为 2，且 `SecurityServicesRunning` 包含 2。
- [ ] 日常使用 WSL 2 时运行 `wsl.exe --status`、`wsl.exe --list --verbose`，再实际打开原发行版运行 `uname -a`。确认网络、VPN、其他虚拟机和仍需使用的抓包工具正常。**不要用 `wsl --unregister` 修复启动问题，该操作会删除发行版数据。**
- [ ] 确认备份工程可读，LabAgent 能继续使用已保存的日志。记录完成日期与尚未恢复的设置。

## 参考与核对入口

- Oracle 文档 · [VirtualBox 虚拟机日志与排查](https://docs.oracle.com/en/virtualization/virtualbox/7.1/user/Troubleshooting.html)（仅参考日志说明，课程旧版本的菜单可能不同）
- 微软文档 · [虚拟化软件与 Hyper-V 的兼容问题](https://learn.microsoft.com/en-us/troubleshoot/windows-client/application-management/virtualization-apps-not-work-with-hyper-v) · [内存完整性与 Win32_DeviceGuard 状态](https://learn.microsoft.com/en-us/windows/security/hardware-security/enable-virtualization-based-protection-of-code-integrity)
- 微软文档 · [BCDEdit 与备份](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/bcdedit) · [一次性启动顺序](https://learn.microsoft.com/en-us/windows-hardware/drivers/devtest/bcdedit--bootsequence) · [查找 BitLocker 恢复密钥](https://support.microsoft.com/en-us/windows/security/encryption/find-your-bitlocker-recovery-key) · [WSL 排障](https://learn.microsoft.com/en-us/windows/wsl/troubleshooting)
- 抓包驱动 · [Npcap 安装与卸载说明](https://npcap.com/guide/npcap-users-guide.html) · [WinPcap 维护状态](https://www.winpcap.org/)

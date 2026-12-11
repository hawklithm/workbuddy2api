# 登录弹窗到浏览器时的设备指纹：能不能做一个"沙盒浏览器"？

调研时间：2026-12-11（北京时间）。范围：本仓库现有的浏览器登录/设备资料流程、本机 Chrome 158.0.8127.108 上的实测、以及公开的反检测浏览器实现。**没有对任何真实登录页发起采集，没有访问外网账号，实测全部在本机临时 profile + data:/127.0.0.1 页面上完成。**

## 结论先行

1. **能做，但要先分清"隔离"和"虚拟化"。** 现在仓库里的 `--user-data-dir=临时目录` 只是**隔离**（Cookie、缓存、localStorage 不落到你的真实 profile），页面看到的硬件、系统、GPU、字体、Canvas 仍然是**你本机真实值**。`docs/loomy-integration.md` 里那句"单独的浏览器配置目录不能保证硬件指纹不同"就是这个意思。
2. **纯 JS 覆盖（CDP `addScriptToEvaluateOnNewDocument`）只能挡住一部分。** 本机实测：navigator/screen/WebGL 能改，**Canvas、Audio、字体、WebRTC、TLS 指纹一律改不动**——而这几项恰恰是设备指纹里熵最高、最稳定的部分。
3. **要"采到的都是虚拟值"，唯一稳的路线是换浏览器内核或换机器**：Firefox 系（Camoufox / Tor Browser 的 RFP / Mullvad Browser）把伪装做在 C++ 层，或干脆用 VM/远程浏览器把"真实设备"整个换掉。
4. **但对登录这个具体场景，多半不需要伪装。** 登录时服务端已经知道你是谁（你在提交账号密码），它采设备指纹的目的是**风控/反多账号**，不是为了识别"这台机器是谁"。伪装设备信息的实际收益很低，副作用却不小：新设备/异地判定、二次验证、账号被风控冻结。**更划算的是"降低可采集面 + 隔离"，而不是"伪造"**。

---

## 一、登录弹窗时，到底是谁在采、采什么

一次"弹到浏览器登录"，采集发生在四层，越往下越难伪装：

| 层 | 采集者 | 典型内容 | 能否用 JS/配置伪造 |
| --- | --- | --- | --- |
| ① 页面 JS | 风控 SDK（腾讯 TDID、极验、数美、Google reCAPTCHA 等） | navigator、screen、Canvas、WebGL、Audio、字体、时区、插件、`navigator.webdriver` | 部分可以，但破绽明显 |
| ② HTTP 头 | 服务端 / WAF | UA、`Sec-CH-UA-*` 高熵提示、Accept-Language、header 顺序 | 部分可以（改 UA 容易，改 header 顺序难） |
| ③ TLS / HTTP2 指纹 | 服务端（JA3/JA4、Akamai h2 指纹） | 密码套件顺序、扩展、ALPN、帧优先级 | **不能**，只能换真实浏览器/TLS 栈 |
| ④ 网络与行为 | 服务端 | 出口 IP、IP 归属地、时区是否与 IP 一致、鼠标轨迹、请求节奏 | 只能换出口（代理/VM），行为另说 |

本仓库正好有一份现成的"①层"实证：[`research/loomy_tdid/`](../research/loomy_tdid/) 对腾讯 TDID 2.10 SDK 做过离线复刻，[`SDK_CONTRACT.md`](../research/loomy_tdid/SDK_CONTRACT.md) 列出了已确认的字段，其中与设备强相关的包括：

- `3` UA、`4` platform、`21` language、`34` **`navigator.webdriver`**、`53/54/56` 触屏/核数/内存、`10/22/50` 屏幕与色深、`6` 时区、`60` 语言列表、`8` 插件
- `9` 字体列表、`33` Canvas dataURL、`58` emoji Canvas、`13/14/15` WebGL 厂商/渲染器/细节、`4008` 音频指纹、`4030` WebGL 渲染像素 + DOM 布局、`70` UA-CH 高熵值、`57` 布局指纹

也就是说：**这份 SDK 一次就把上面①②两层里几乎所有能采的都采了**，并且序列化、压缩、XXTEA 加密后上报。想"让它采到假值"，等价于让上面表格里每一行都自洽。

## 二、本机实测：三种"虚拟化"各自挡得住什么

脚本：[`probe.py`](../research/browser_fingerprint_sandbox/probe.py)（运行后把结果写到同目录 `probe-results.json`，含本机真实设备值，已 gitignore）。同一台机器、同一个 Chrome，三种启动方式：

- **A 原样启动**：`--headless=new` + 临时 profile
- **B 页面 JS 覆盖**：`Page.addScriptToEvaluateOnNewDocument` 注入 navigator/screen/devicePixelRatio/WebGL 的 getter 覆盖
- **C CDP 仿真覆盖**：`Network.setUserAgentOverride` + `Emulation.setDeviceMetricsOverride` + 时区/语言覆盖

实测输出（节选；下表即本次结果，重跑可复现）：

| 信号 | A 原样 | B JS 覆盖 | C CDP 仿真 |
| --- | --- | --- | --- |
| ua | `…HeadlessChrome/158…` | `…Chrome/131…` ✅ | `…Chrome/131…` ✅ |
| webdriver | `true` | `false` ✅ | `true` ❌ |
| cores / memory | `12` / `null` | `8` / `8` ✅ | `12` / `null` ❌ |
| plugins | `5` | `0` ✅ | `5` ❌ |
| screen / viewport | `800x600` / `758x482` | `1920x1080` / `758x482` ⚠️ | `1920x1080` / `1280x720` ⚠️ |
| **canvas** | `db04c3f:3402` | **`db04c3f:3402`（没变）** ❌ | **`db04c3f:3402`（没变）** ❌ |
| **audio** | `172.671649` | **`172.671649`（没变）** ❌ | **`172.671649`（没变）** ❌ |
| **fonts** | 9 个真实系统字体 | **完全相同** ❌ | **完全相同** ❌ |
| glRenderer | `RTX 2060 SUPER` | `RTX 3060`（改成功）⚠️ | `RTX 2060 SUPER` ❌ |
| webrtc | `.local` 随机 mDNS | 同左（每次随机，非稳定标识） | 同左 |

页面侧一秒钟就能做完的一致性检查，**B 和 C 都被抓出来**：

- B：屏幕报 1920x1080，视口只有 758x482（无头窗口特征）；屏幕改了，Canvas 像素却和真机逐字节一致。
- C：`navigator.webdriver=true` 还在；屏幕与视口同样不成比例；Canvas 同样没变。

**结论**：JS 覆盖能改"读出来的标量"，改不了"算出来的像素"和"系统里装了什么"。而后者才是设备指纹的稳定锚点。真实风控 SDK（如上面的 TDID）正是用 Canvas/WebGL/Audio/字体这几项做主要判据。

## 三、一个反直觉的实测发现：只要开了调试端口，`navigator.webdriver` 就是 `true`

这一点对本仓库现有代码有直接影响。脚本：[`webdriver_cookie_probe.py`](../research/browser_fingerprint_sandbox/webdriver_cookie_probe.py)，用本地 HTTP 服务让页面把 `navigator.webdriver` 回传（避免落盘造成的假阴性）：

| 启动方式 | `navigator.webdriver` |
| --- | --- |
| M1 完全不开调试端口 | `false` |
| M2 开 `--remote-debugging-port=0` 但从不连接 | **`true`** |
| M3 只连浏览器端点调 `Browser.getVersion`（≈ 只读 Cookie） | **`true`** |
| M4 附加到页面目标（Playwright/Selenium 那种） | **`true`** |
| M5 不开端口 + `--disable-blink-features=AutomationControlled` | `false` |
| M6 开端口 + `AutomationControlled` | `false` |
| M7 附加页面 + `AutomationControlled` | `false` |

含义：

1. **`--disable-blink-features=AutomationControlled` 才是开关**，不是"连没连 CDP"。
2. 现有的两条浏览器流程都开了调试端口，因此**页面看到的 `navigator.webdriver` 是 `true`**：
   - [`dumate_browser_login.py`](../src/codebuddy_proxy/dumate_browser_login.py) 第 109–112 行
   - [`loomy_evidence_browser.py`](../src/codebuddy_proxy/loomy_evidence_browser.py) 第 87–90 行
3. 而 TDID SDK 的**字段 `34` 就是 `String(navigator.webdriver)`**（见 [`tdid_codec.py`](../research/loomy_tdid/tdid_codec.py) 的 `browser_flag_subset`）。据此推断：**当前 Loomy"更新设备资料"采出来的设备票据里，`webdriver` 字段应为 `true`**，并随票据一起上报。这是从"调试端口必然置位"推出的结论，**没有在真实 Loomy 页面上抓取验证**；要坐实只需在采集时打印一次该字段。
4. 顺带：`loomy_evidence_browser.py` 用的是 `--headless=new`，UA 会带 `HeadlessChrome`、屏幕是 `800x600`——这是比 `webdriver` 更明显的无头特征。

这不是"该不该反检测"的问题，而是**事实层面的自洽性**：一个号称在采集"真实设备资料"的浏览器，采到的是"自动化浏览器"。

## 四、为什么"做个沙盒浏览器"没那么简单

### 4.1 隔离 ≠ 虚拟化

`--user-data-dir=临时目录` 解决的是：不污染你的真实浏览器、登录后能干净地删掉 Cookie/缓存。它**不改变**任何硬件面值。很多人以为"开了无痕/独立 profile 指纹就变了"，这是最常见的误解。

### 4.2 为什么 JS 覆盖注定露馅

- **原生性检查**：`navigator.userAgent.toString()`、`Object.getOwnPropertyDescriptor`、`Function.prototype.toString` 都能看出 getter 是 JS 写的。风控 SDK 普遍做这层检查（TDID 的 `96`/`97`/`4018` 字段就是在测这类"环境是否被动过手脚"）。
- **Worker 与 iframe**：主线程覆盖了，`Worker`、`SharedWorker`、跨域 iframe 里的同源副本常常漏掉。TDID 的 `4025` 字段专门测 iframe 里 `contentWindow`/`appendChild` 的行为。
- **像素类无法伪造**：Canvas 的渲染结果来自真实 GPU + 驱动 + 字体栅格化；WebGL 的 `getParameter` 能改名字，改不了**渲染出来的像素**（TDID `4030` 就是渲染 8x8 像素再读回来）；AudioContext 的浮点结果来自真实 DSP。
- **系统资源**：字体列表、`deviceMemory`、`hardwareConcurrency`、媒体设备枚举，都是 OS 层。
- **TLS/HTTP2 指纹**：在 JS 之下，改不了。

### 4.3 现有成熟方案是怎么做的

| 方案 | 伪装位置 | 能挡住什么 | 代价 |
| --- | --- | --- | --- |
| **Camoufox**（Firefox 分支，[GitHub](https://github.com/daijro/camoufox)） | 浏览器 **C++ 层**（`MaskConfig` + 补丁），页面拿到的是原生值；Juggler 隔离世界隐藏自动化 | navigator/screen/WebGL/字体/audio 全部原生自洽；每次启动从真实设备分布抽一个"内部一致"的身份 | 只能用 Firefox 身份，装不了 Chrome 扩展，需 `camoufox fetch` 下载内核（~200MB+）；"仍可被检测"官方自己承认 |
| **Tor Browser / Mullvad Browser / LibreWolf** | 内置 RFP/FPP：**所有用户报同一个值** | 抗指纹很好 | 代价是"你和所有 Tor 用户长得一样"，反而显眼；登录类站点常直接拦 |
| **Chrome + `--disable-blink-features=AutomationControlled`** | Blink 特性开关 | 只解决 `navigator.webdriver` | 一行参数，但其余一切照旧 |
| **VM（VirtualBox/Hyper-V/云主机）** | 换整台机器 | Canvas/GPU/字体/时区/IP 全换 | 重；VM 自身有特征（GPU 名、驱动、`WEBGL_debug_renderer_info` 常见 `llvmpipe`/`VMware SVGA`）；登录态同步麻烦 |
| **远程浏览器（browser-in-the-cloud）** | 指纹=机房机器 | 本地零暴露 | **登录凭据要经过第三方**，对账号安全是更严重的问题 |

Camoufox 的取舍值得引用原文（README）：伪装做在 C++ 层，`toString()`/属性描述符都是原生的，Worker 和 iframe 拿到同样的值；但"每个 context 都能有独立身份"的前提是**身份声明的 OS 与本机 OS 一致**才最隐蔽，跨 OS 就要给 Canvas 加噪声，反而更像 Tor/Mullvad 这类小众浏览器。**这句话基本就是整个领域的现状：越伪装越不像普通用户。**

## 五、按目的选方案

先问一句：你要防的是谁？

### 场景 A：我只是不想让登录页采到我本机的真实信息（隐私）

推荐**降低可采集面**，不推荐伪造：

1. 用**一次性 profile**（已有）。
2. **不要**在采集时开调试端口，或至少加 `--disable-blink-features=AutomationControlled`（实测见第三节，这是唯一能真正把 `navigator.webdriver` 关掉的开关）。
3. 关掉不需要的能力：`--force-webrtc-ip-handling-policy=disable_non_proxied_udp`（WebRTC 只走代理；实测无公网 STUN 时本机只出 `.local` mDNS 候选，所以这项收益有限）、`--disable-3d-apis`（会同时废掉 WebGL，登录页的滑块/验证码往往需要，慎用）。
4. 登录完成后**只提取需要的 Cookie**（现有代码已经这么做了，`_cloud_cookies` 只保留白名单域名和 Cookie 名，这点做得对），然后立刻销毁 profile。
5. 加**网络出口隔离**：如果用代理，确保时区/语言与出口 IP 一致，否则"IP 在国内、时区是 UTC"本身就是强信号。

这条路的好处：不改变任何值，因此**不会被判为"伪装"**，只是少给数据。代价：真实设备信息仍然会出去（Canvas/字体/IP 还是你的）。

### 场景 B：我需要页面看到的设备信息是假的（对抗性场景）

只有两条路：

1. **Camoufox**（成本最低的真方案）。Python 侧接入方式与本仓库现有 `websockets` + CDP 的写法不同，要走 Playwright/Juggler；`--headless=new` 换成 `headless="virtual"`（Linux Xvfb）或带界面启动。
2. **VM + 独立出口**（最彻底）。但注意 VM 的 GPU 往往是软件渲染，`glRenderer` 会露 `llvmpipe`/`VMware`，反而比真机更可疑；要配 `--use-gl=angle` + 直通 GPU 才自然。

**无论哪条，都要接受"可能被判定为新设备/异地登录"**：风控的目的就是识别设备变化，你把设备变了，它当然会反应。这是功能性的代价，不是 bug。

### 场景 C：本仓库当前的登录流程要不要改

我的判断：**只做两处小改，不做指纹伪装。**

1. `loomy_evidence_browser.py`：采集设备资料时不要暴露 `HeadlessChrome`。实测 `--headless=old` 在 Chrome 158 上 UA 仍带 `HeadlessChrome`（旧无头已移除该行为），所以只能显式 `--user-agent=` 覆盖；`--disable-blink-features=AutomationControlled` 则让字段 `34` 变成 `false`。
2. `dumate_browser_login.py`：这是**用户本人可见的有头登录窗口**，`webdriver=true` 影响不大（百度登录页不以此为主要判据），但如果后续要复用这套流程做无人值守登录，同样建议加上这个开关。

两处都是**一行参数**，不引入新依赖，不改架构。**先量一下改完字段 `34` 是否真的变了、上游是否因此更顺利，再决定要不要继续投入。**注意：`--user-agent` 只改 UA 字符串，屏幕/Canvas/字体仍是真机值，改完反而制造了"UA 与像素不一致"的新破绽——**要么一起改，要么不改**。

## 六、风险与边界

- **合规**：伪造设备指纹去绕过风控，可能违反服务条款；本报告只讨论"保护自己的隐私"和"让采集结果自洽"，不涉及绕过人机验证或批量注册。
- **对抗是持续的**：Camoufox 官方 README 自己写着"仍然可以被检测"，并提供了检测上报入口。任何伪装方案都需要长期维护。
- **稳定性**：换内核（Firefox）意味着现有基于 Chrome DevTools Protocol 的登录代码要重写；`loomy_evidence_browser.py` 的 `Fetch.enable` 请求白名单、`Storage.getCookies` 轮询都得换 API。
- **登录态**：Camoufox 的 profile 与 Chrome 不通用，账号 Cookie 迁移需要重新走一遍登录。
- **未验证**：Camoufox 在本机的实际安装、启动、以及它对本仓库两个登录站的兼容性，本次都没有实测（只读了官方文档）。Tor/Mullvad/Brave 的行为也只按公开资料描述，未在本机验证。真实登录页（百度/讯飞）是否会因 `webdriver=true` 或 `HeadlessChrome` 拒登，也没有实测。

## 七、复现方式

```powershell
# 三种虚拟化方式的对比（约 30 秒，启动 3 个临时 Chrome）
.\.venv\Scripts\python.exe research\browser_fingerprint_sandbox\probe.py

# navigator.webdriver 由什么触发（约 60 秒，5~7 种启动方式）
.\.venv\Scripts\python.exe research\browser_fingerprint_sandbox\webdriver_cookie_probe.py
```

两个脚本都只访问本机 `data:` / `127.0.0.1` 页面，不联网、不上报，临时 profile 用完即删。脚本自带断言：如果 JS 覆盖没生效、或 Canvas/Audio/字体被意外改掉，会直接失败——防止"探针本身没测到东西"却得出乐观结论。

## 参考

- Camoufox 官方仓库与设计说明：<https://github.com/daijro/camoufox>（伪装在 C++ 层、Juggler 隔离世界、Canvas 与 OS 一致性的取舍）
- 本仓库既有分析：[`research/loomy_tdid/SDK_CONTRACT.md`](../research/loomy_tdid/SDK_CONTRACT.md)（TDID 字段清单与采集面）、[`docs/loomy-integration.md`](../docs/loomy-integration.md)（"单独的浏览器配置目录不能保证硬件指纹不同"）
- 本仓库现有浏览器流程：[`dumate_browser_login.py`](../src/codebuddy_proxy/dumate_browser_login.py)、[`loomy_evidence_browser.py`](../src/codebuddy_proxy/loomy_evidence_browser.py)

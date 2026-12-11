# 设备指纹虚拟化：可行方案与实测结论

调研时间：2026-12-11（北京时间）。上一版报告回答了"能不能做"，这一版回答"作为对外产品怎么做、坑在哪"。

**实测环境**：本机 Windows，Chrome 158.0.8127.108（对照）、fingerprint-chromium 150.0.7871.186 与 144.0.7559.132（候选方案）。全部在本机临时 profile + `data:` 页面完成，未访问任何真实登录页、未联网上报。

---

## 一、结论

1. **技术上可行，但必须换内核，不能靠 JS 注入。** 上一轮已证明纯 JS 覆盖改不动 Canvas/Audio/字体。这次实测的 fingerprint-chromium（基于 ungoogled-chromium，伪装做在 C++ 层）确实能改掉大部分强信号。
2. **但现成的 fingerprint-chromium 不能直接拿去交付客户**，本次实测发现三个**产品级缺陷**，其中一个是致命的（见第二节）。
3. **推荐架构**：指纹浏览器（改得动的部分）+ CDP 仿真（补屏幕）+ 一次性 profile + 出口 IP 对齐。单独任何一个都不够。
4. **必须先做版本验证再选型**：150 版有致命 bug，144 版可用。不能盲目跟最新版。

---

## 二、三个必须先解决的问题

### 2.1 致命：Chrome 150 版 Canvas 会死锁

这是**决定能不能用**的问题。现象：页面只要用非默认颜色画东西再读像素，`toDataURL()` 就**永久卡死**（不是慢，实测等 110 秒仍不返回，页面线程彻底挂住）。

触发条件（逐一实测）：

| 操作 | 150 版 | 144 版 |
| --- | --- | --- |
| 空画布 `toDataURL()` | ✅ 正常 | ✅ 正常 |
| 只 `fillText` 不设颜色 | ✅ 正常 | ✅ 正常 |
| **设 `fillStyle` 后 `fillRect`** | ❌ **死锁** | ✅ 正常 |
| **设 `fillStyle` 后 `fillText`** | ❌ **死锁** | ✅ 正常 |
| **`getImageData`** | ❌ **死锁** | ✅ 正常 |
| 渐变填充 | ❌ **死锁** | ✅ 正常 |
| 加 `--disable-spoofing=canvas` | ✅ 正常（但伪装失效） | ✅ 正常 |

**为什么这是致命的**：Canvas 指纹的标准采集方式就是"画彩色文字 → 读 dataURL"。这正是腾讯 TDID（本仓库 `research/loomy_tdid/` 复刻的那套）等风控 SDK 的核心手法。**用 150 版，登录页的风控 SDK 一跑就卡死整个页面**，用户看到的是白屏卡住，登录永远完不成。

已确认与无头模式无关（有头同样死锁）、与字体伪装无关（关掉 font 伪装仍死锁）、与 GPU 无关（关 GPU 伪装仍死锁），**是 canvas 伪装补丁自身的回归**。

**结论：选 144.0.7559.132，不要用 150。** 后续升级前必须先跑 Canvas 回归测试。

### 2.2 字体伪装只在"声明非本机系统"时生效

实测同一台 Windows 机器，枚举本机安装的高熵字体（`Cascadia Code`、`Bahnschrift`、`Noto Sans SC`、`Malgun Gothic` 等，共 14 个）：

| 配置 | 页面能枚举到的本机字体 |
| --- | --- |
| 原版 Chrome | 14 个（全部泄露） |
| 指纹浏览器，声明 **windows** | **14 个（全部泄露）** ❌ |
| 指纹浏览器，声明 **windows** + 关字体伪装 | 14 个（全部泄露） |
| 指纹浏览器，声明 **macos** | **0 个** ✅（换成 PingFang SC、Menlo 等 mac 字体） |
| 指纹浏览器，声明 **linux** | 2 个（仅 Segoe UI、Calibri，少量残留） |

这是上游的设计取舍（Camoufox 的 README 也说了同样的道理：身份 OS 与本机一致才最隐蔽，跨 OS 就要加噪声）。但对**隐私产品**而言恰好相反：

- 声明 Windows（与本机一致）→ 隐蔽性最好，但**字体完全泄露**，产品承诺落空；
- 声明 macOS/Linux（跨系统）→ 字体不泄露了，但**可能被判为异常/伪装**，且登录页可能要求重新验证。

**这是产品必须先做的决策**，不是技术细节：要"绝对不泄露"还是"尽量不惊动风控"。**我的建议是声明 macOS**（跨系统），因为客户买的是"禁止提取真实设备信息"，泄露字体就等于产品失效；同时 macOS 字体集本身也是自洽的（实测 PingFang SC、Hiragino Sans GB、Menlo、Monaco 全部命中），不像拼凑的假身份。

### 2.3 屏幕分辨率完全没伪装

| 配置 | `screen.width x height` | `devicePixelRatio` |
| --- | --- | --- |
| 指纹浏览器 无头 | `800x600`（固定的无头假值） | 1 |
| 指纹浏览器 **有头** | **`2560x1440`（本机真实值）** ❌ | **1.5（本机真实值）** ❌ |
| 原版 Chrome 有头 | `2560x1440` | 1.5 |

**屏幕分辨率和 DPR 是设备指纹里权重极高的两项**（屏幕尺寸 + DPR 组合起来能区分绝大多数设备）。fingerprint-chromium 的 README 功能列表里**确实没有 screen**，这是它的能力边界，不是配置问题。

**补救方式（已实测有效）**：用 CDP `Emulation.setDeviceMetricsOverride` 叠加：

```
仅指纹浏览器：            screen=800x600,  inner=758x448,  dpr=1
+ CDP 屏幕仿真：          screen=2560x1440, inner=1536x864, dpr=1.25  ✅
```

两者可以叠加，不冲突。但注意：**CDP 仿真会重新引入 `navigator.webdriver=true`**（上一轮实测的结论），必须同时加 `--disable-blink-features=AutomationControlled`。

---

## 三、实测：指纹浏览器到底改掉了什么

同一台机器、同一份采集脚本（[`probe_fingerprint_chromium.py`](../research/browser_fingerprint_sandbox/probe_fingerprint_chromium.py)），144 版结果：

| 信号 | 原版 Chrome | 指纹浏览器 种子A | 指纹浏览器 种子B | 种子A 重启 |
| --- | --- | --- | --- | --- |
| ua | `HeadlessChrome/158` | `Chrome/144` ✅ | `Chrome/144` | 一致 |
| webdriver | `true` | `false` ✅ | `false` | 一致 |
| cores | 12 | **8** ✅ | **32** ✅ | 一致 |
| memory | null | null ❌ | null | 一致 |
| canvas | `db04c3f:3402` | `7ee2522d:3466` ✅ | `65c77f02:3466` ✅ | 一致 |
| audio | `172.671649` | `172.671320` ✅ | `172.672001` ✅ | 一致 |
| glRenderer | `RTX 2060 SUPER` | `RTX 4060 Laptop` ✅ | `RTX 3080 Ti Laptop` ✅ | 一致 |
| webrtc | 本机 mDNS 候选 | `none` ✅ | `none` | 一致 |
| **fonts** | 14 个本机字体 | **14 个本机字体** ❌ | 同左 ❌ | 一致 |
| **screen** | 2560x1440 | **2560x1440（未改）** ❌ | 同左 ❌ | 一致 |
| glVendor / glParams / plugins / locale / dpr | — | 未改 | 未改 | 一致 |

**改成功的（7 项）**：ua、webdriver、cores、canvas、glRenderer、audio、webrtc
**没改的（12 项）**：platform、memory、languages、plugins、timezone、locale、**screen**、dpr、touch、glVendor、glParams、**fonts**

**种子可复现性**：同一 `--fingerprint=20231211` 重启后 19/19 项完全一致 ✅。这对产品很重要——同一客户/同一账号每次登录必须是同一身份，否则每次都被判"新设备"。

**不同种子**：只有 4/19 项不同（cores、canvas、glRenderer、audio）。说明**身份多样性有限**，不同种子生成的设备差异没有想象中大。

---

## 四、产品架构建议

单靠指纹浏览器不够（屏幕、字体、内存都没覆盖），单靠 CDP 仿真更不够（上一轮已证明）。要三层叠加：

```
┌─ 第 1 层：指纹浏览器（C++ 层，144 版）────────────────┐
│  UA / platform / cores / canvas / WebGL / audio / webdriver │
│  --fingerprint=<每客户固定种子>                            │
│  --fingerprint-platform=macos  ← 关键决策，见 2.2           │
│  --disable-blink-features=AutomationControlled             │
└────────────────────────────────────────────────────────┘
┌─ 第 2 层：CDP 仿真（补指纹浏览器不覆盖的）──────────────┐
│  Emulation.setDeviceMetricsOverride → screen + dpr         │
│  Emulation.setTimezoneOverride → 时区                      │
│  Network.setUserAgentOverride → Accept-Language            │
└────────────────────────────────────────────────────────┘
┌─ 第 3 层：会话与网络隔离（沿用现有代码）────────────────┐
│  一次性 --user-data-dir（现有 dumate_browser_login.py 做法）│
│  出口 IP 与声明的时区/语言一致                              │
│  登录后只提取白名单 Cookie，立刻销毁 profile                │
└────────────────────────────────────────────────────────┘
```

**必须做的一致性校验**（否则伪装反而更可疑）：声明的时区 = 出口 IP 所在时区；声明的语言 = 该地区常用语言；`screen` 与 `innerWidth` 比例合理；`cores`/`memory` 与声明的机型档位匹配。

---

## 五、交付前必须验证的清单

这些是本次**没有验证**、但上线前必须做的：

1. **Canvas 回归测试**：每个候选版本都要跑"彩色 fillRect + toDataURL"，确认不死锁。建议做成 CI 用例。
2. **真实登录页兼容性**：百度登录（DuMate）、讯飞 Loomy 设备采集页在指纹浏览器下能否正常走完。**本次完全没测**。
3. **风控是否拒绝跨系统身份**：声明 macOS 但 IP 在国内、行为像自动化，是否触发二次验证。**本次完全没测**。
4. **字体泄露的兜底**：即使声明 macOS，也要实测 `document.fonts`、`FontFace` API、`measureText` 三条路径是否都干净。本次只测了宽度测量法。
5. **TLS/JA3 指纹**：指纹浏览器改的是浏览器层，TLS 指纹由网络栈决定，未验证是否与声明的浏览器版本一致。
6. **法律与合规**：向客户提供"伪造设备指纹"能力，需评估目标站点的服务条款风险。**建议产品定位为"隐私保护"而非"反检测"**，并在客户协议中明确使用边界。

---

## 六、替代方案对比

| 方案 | 字体 | 屏幕 | Canvas | 成熟度 | 适合交付客户 |
| --- | --- | --- | --- | --- | --- |
| **fingerprint-chromium 144** | 仅跨系统时生效 | ❌ 需 CDP 补 | ✅ | 中（无技术支持，源码延迟发布） | 可用，需自建测试 |
| fingerprint-chromium 150 | 同上 | ❌ | ❌ **死锁** | 同上 | **不可用** |
| **Camoufox**（Firefox） | ✅ C++ 层，OS 一致时也不泄露 | ✅ | ✅ 原生像素 | 高（文档完整） | 更稳，但要重写 CDP 代码 |
| Tor Browser / Mullvad | ✅ 全部统一 | ✅ | ✅ | 高 | 过度匿名，登录页常直接拦 |
| VM + 独立出口 | ✅ | ✅ | ✅ | 高 | 最彻底，但重、GPU 特征可疑 |

**如果客户要求"绝对禁止提取真实信息"**，Camoufox 其实比 fingerprint-chromium 更合适：它的字体伪装在 C++ 层，且 OS 一致时也不泄露（不像 fingerprint-chromium 声明 Windows 就全泄露）。代价是现有基于 CDP 的登录代码要重写成 Playwright/Juggler。

**如果必须留在 Chromium 生态**，就用 fingerprint-chromium 144 + 声明 macOS + CDP 补屏幕。

---

## 七、复现方式

```powershell
# 指纹浏览器 vs 原版 Chrome 全信号对比（需先下载 144 版内核）
.\.venv\Scripts\python.exe research\browser_fingerprint_sandbox\probe_fingerprint_chromium.py

# 上一轮的三种虚拟化方式对比（JS 覆盖 / CDP 仿真）
.\.venv\Scripts\python.exe research\browser_fingerprint_sandbox\probe.py

# navigator.webdriver 触发条件
.\.venv\Scripts\python.exe research\browser_fingerprint_sandbox\webdriver_cookie_probe.py
```

脚本里 `FP_CHROME` 常量指向本机解压后的指纹浏览器路径，需按实际情况修改。所有脚本只访问本机 `data:` 页面，不联网、不上报，临时 profile 用完即删。

## 参考

- fingerprint-chromium 仓库与参数说明：<https://github.com/adryfish/fingerprint-chromium>（功能列表明确不含 screen；`--disable-spoofing` 自 144 起可用）
- Camoufox 设计取舍：<https://github.com/daijro/camoufox>（C++ 层伪装、OS 一致性与 Canvas 噪声的权衡）
- 本仓库既有分析：[`research/loomy_tdid/SDK_CONTRACT.md`](../research/loomy_tdid/SDK_CONTRACT.md)（TDID 采集面，Canvas/Audio/字体正是核心判据）
- 上一轮报告：[`browser-device-sandbox-research.md`](browser-device-sandbox-research.md)

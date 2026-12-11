# Loomy 2.0 / TDID SDK 分析（2026-12-08）

## 样本和证据范围

- 样本：`TDID-saas-cn-2.10.0-201000-700609B5173DE3D4-true-nolog-16-1_20261125143138.js`，720360 字节；SHA-256：`928b203eb8cfeeedf1753f828041ce1fd517fe9f7e201544bd330a51d3461b18`，与 Loomy 页面声明的完整性校验值一致。
- REA 静态分析：`ev_c6d14a5173bd6bf6c652535a5d85ebec58a837e8b761f4ddf1fd793583e23b2b`。SDK 字节码虚拟机及动态属性使调用关系不完整；静态分析没有执行 SDK，不能把字符串清单当作实际采集清单。
- 本机 `probe.py`：在新建的临时 Chrome 用户目录内执行原始 SDK，拦截 fetch、XHR、sendBeacon 和图像请求；浏览器 DNS 限制为本机。结果只记录访问的属性名、方法、请求结构和长度，不记录设备特征值、票据或请求体。`probe-result.json` 是一次运行结果；环境为 Windows、Chrome headless、禁用 GPU 加速、空白 profile、loopback 页面、渠道 109171，不能代表实际 GPU、其他浏览器、历史存储和服务端响应分支。存在 hook 干扰，属性访问不等于一定上传。

## 已观察到的设备和环境读取

`getDeviceTokenV2` 阶段访问了 Navigator 的 userAgent、platform、language、languages、hardwareConcurrency、deviceMemory、webdriver、cookieEnabled、plugins、mimeTypes、maxTouchPoints、pdfViewerEnabled、doNotTrack；访问了 Screen 的 width、height、availWidth、availHeight、colorDepth、pixelDepth；调用了 Canvas getContext、toDataURL、WebGL 的 getParameter、getSupportedExtensions、getExtension、readPixels，以及国际化的 DateTimeFormat.resolvedOptions。也读写了浏览器 Storage，具体 key、值和保存用途未确认。

上述为 hook 覆盖的 API 的实际访问，可能遗漏其他 API，例如未插桩的 Web API 或环境差异导致的条件分支；不能认定所有字段被提交或直接映射到某个字段。看到针对两个 `chrome-extension://` 资源发起读取尝试，不能据此认定对应扩展存在或者具体用途。

## 上报请求

本次观测到 `POST https://browsertdidticket.m.qq.com/jprx/1941`，没有 URL 查询参数。JSON 顶层为 `req`，其下有 `channel`、`content`、`timestamp`、`token`、`type`、`version`。本次 `channel` 为 `"109171"`，来自 Loomy 页面传入 SDK 的初始化参数；`type` 为 `"0"`，`version` 为 `"1"`，`timestamp` 是长度为 13 的字符串；`content` 和 `token` 均为字符串。字段长度及值均不保证在不同运行中相同。一次序列化观察到包含数字键 1 至 12 的对象，但这些键与上报内容及设备字段的关系尚未建立。后续关于转换和密钥的观察见下文。

源码还包含 `https://gatherer.m.qq.com/event/report` 和 `https://gatherer.m.qq.com/gw_urls/get`。当本地模拟票据接口返回不符合 SDK 预期的响应时，观察到 SDK 尝试向前者 POST 事件：顶层字段为 channel、platform、buildno、uuid、seq、device_ticket、events；该请求也被拦截。没有观察到后者的请求，不能判定其触发条件或输入输出。请求被阻断，没有观察到腾讯服务端的真实返回，也没有取得可用 deviceToken。

## 输出如何用于 Loomy

Loomy 官方页面会检查渠道、SDK 版本、同源路径和脚本完整性。用户同意后，页面调用 SDK `init({channel})`，再调用 `getDeviceTokenV2(callback, false)`，检查回调 `ret === 0` 和 `deviceToken`，向 Loomy 的 `device-evidence/finish` 提交 `requestId`、`outcome: ready`、`consentVersion`、`deviceToken` 和 `freshness: realtime-v2`。跳过和失败有不同 outcome。

代理侧的 `LoomyDeviceEvidence` 先创建带 code challenge 的设备资料任务；浏览器提交后通过 `device-evidence/result` 领取，检查账号绑定、版本、同意版本和剩余时间，最后调用 `device-evidence/complete`。有效资料在签到等积分领取请求中作为 `X-Loomy-Device-Token` 和 `X-Loomy-Risk-Authorized` 请求头使用。详见 `src/codebuddy_proxy/loomy_device_evidence.py` 与 `loomy_protocol.py`。

## 后续字节码跟踪（2026-12-08）

针对临时内存副本的虚拟机插桩观察到，请求体的 `content` 明文对象包含 `timestamp`、`sdkInfo`、`deviceObj`、`productInfo`、`clientInfo`、`statisticsInfo`、`extraIds`、`flags` 和 `requireType`。其中 `deviceObj` 为大量数字编号字段；目前不能仅凭编号断言它们与某个设备属性一一对应。`sdkInfo` 下观察到 buildno、sdkver、lc、channel、platform，其他子字段列表见 `vm-observation.json`。

两次离线差分实验分别使用不同的合成浏览器属性值，均观察到 `deviceObj` 中 53、54、56 分别与 `maxTouchPoints`、`hardwareConcurrency`、`deviceMemory` 对应。两组额外的屏幕合成值观察到颜色深度对应 50、宽高在 10 的字符串中、可用宽高在 22 的字符串中。这些是受控环境下的值匹配，尚未证明其他条件分支及完整格式；短数字的字符串子串匹配可能有偶然碰撞。

进一步直接比对了屏幕字段完整值：10 为 `width + "x" + height`，22 为 `availWidth + "x" + availHeight`，50、53、54、56 在这几组样本中为十进制字符串。当前采集器实现了 30 个字段；这些样例不能作为完整设备特征采集器。

四组受控输入中，字段 6 对应 `Date.getTimezoneOffset()` 的十进制字符串；字段 43 对应 `navigator.connection.effectiveType`，连接对象为 null 或没有该属性时为 `""`。具体样例见 `fixtures/timezone-network-synthetic.json`，未验证其他属性类型或所有异常分支。

另一组受控输入中，字段 52 对应 `navigator.doNotTrack`，字段 60 对应用逗号连接的 `navigator.languages`；当 doNotTrack 为 null 或 undefined、languages 为空数组或 null 时，这两项均为空字符串。样例见 `fixtures/privacy-language-synthetic.json`；其他异常输入尚未覆盖。

六组插件数组样例显示，字段 8 依次拼接 `navigator.plugins` 中各项的 `name`，分隔符为逗号加空格，保留重复项和空名称；缺失名称及 null 名称分别成为字符串 `undefined`、`null`，数组为 null 或空时结果为空。样例见 `fixtures/plugins-synthetic.json`，其他对象形状及异常分支尚未覆盖。

两组控制 Canvas 输出和 WebGL 参数的实验中，字段 13、14 分别与 WebGL 的 `UNMASKED_VENDOR_WEBGL`、`UNMASKED_RENDERER_WEBGL` 输出一致。字段 7 的计算路径对非空 Canvas 数据 URL 追加 `|`，按 JS UTF-16 码元低字节用种子 256 执行 MurmurHash3 x86 32 位，输出无符号十进制字符串；空输入输出空字符串。该结果对照了 165 组合成输入，包含中文、非 BMP 字符与空字符。

隔离 Chrome 中追踪到字段 7 对应的 Canvas 是 300×150，先设置基线、填充颜色与字体，再执行 15 次固定文本绘制；仅保存从 SDK 字符串池识别出的绘制参数。Python 生成的重放脚本在同一浏览器中产生的 data URL 与原始 SDK 一致（`fixtures/canvas-drawing-synthetic.json`），`tdid_canvas.py` 可在临时 headless 浏览器配置中执行该绘制并返回结果。浏览器、字体、设备和图形环境会影响结果；该实验不证明 headless 环境等同官方客户端，Canvas 采集失败分支仍未覆盖。

`tdid_device.py` 已将上述 30 个已观察字段组合为可调用的浏览器采集器。隔离实验中 29 项在一次同浏览器进程对照中一致，音频字段在另一次同浏览器进程中单独对照一致；结果仅保存布尔值（`fixtures/device-same-environment.json` 和 `fixtures/audio256-synthetic.json`）。该采集器使用临时 headless profile，设备值在进程内返回，不主动写入项目文件；未经确认的必需属性不可用时失败，不补造设备值。它仍只覆盖全部设备资料的一部分，尚不能单独完成上报注册。

字段 9 使用 231 个 SDK 固定候选字体，以三种基础字体和固定文本的 DOM 宽高差检测，再按候选顺序输出。原版将字体名未经引号直接赋给 CSS；部分名称会成为无效 CSS 并回退到继承字体，仍可能被原版计为已检测。复刻保留该行为，同浏览器实测及两种合成尺寸分支与原版一致；结果依赖字体、浏览器和页面环境，其他异常分支尚未验证。固定候选清单不代表本机安装清单。

字段 57 使用三组固定文本和 CSS 变换，分别创建 DOM 元素并测量 `getClientRects`。每组以 SDK 序列化矩形集合的 SHA-1 开头，附首个矩形的八项坐标；Python 复刻的测量和拼接结果在同一浏览器中与原版一致，合成坐标样例也与原版序列化和哈希一致。布局受页面及字体环境影响，其他浏览器和测量失败分支尚未验证。

原版还执行两组离线音频渲染：一组为 256 帧的 440 Hz 振荡器，另一组为 44100 帧的 10000 Hz 三角波及动态压缩器。`tdid_audio.py` 可在临时浏览器中重放这两组图，隔离实验中两组采样逐项与同浏览器原版一致，独立浏览器采集也已测试；样本属于设备资料，不存入差分样例。对后一组，原版依次将每个 Float32 采样转换为 JavaScript 数字字符串并直接拼接；复刻对照了本地浏览器的真实缓冲区关系和 12000 个合成 Float32 位模式。该长字符串后续如何变换并对应到具体设备字段尚未确认，因此尚未加入 `deviceObj`。

字段 4008 对 256 帧振荡器采样和对应的 440 Hz 理论波形分别乘以 32767 并按 JavaScript `Math.round` 取整，输出 `256,不同采样数,绝对误差总和`。两组全合成采样、真实浏览器采样和同环境重放均与原版一致；另外对照 128 组 V8 合成采样。其他音频异常分支和不同 JS 引擎的数值边界仍未完整验证。

字段 11、12 分别对 21 项音频和 8 项视频 MIME 类型调用 `canPlayType`，保留返回非空结果的原始 MIME 字符串，并按原顺序以逗号连接。模拟全部支持、仅 WebM 支持和全部不支持的三组结果与原版一致；格式列表保存在 `fixtures/media-synthetic.json`，未覆盖媒体接口抛异常的分支。

字段 70 来自 `navigator.userAgentData.getHighEntropyValues` 的结果序列化，原版请求品牌、架构、型号、位数、平台及版本等九个提示，浏览器返回的低熵字段也包含在结果中。同一浏览器中逐字段和完整字符串均匹配；模拟接口缺失或 Promise 拒绝时，原版和复刻均省略字段 70。验证仅保存属性名称和布尔结果，不保存 UA 具体值。

字段 68 是 24 项 JavaScript 数学函数和多项表达式结果的序列化字符串。隔离实验中修改时区、平台和 CPU 数后追踪到的函数输入保持一致；采集器在原浏览器 JS 引擎执行这些表达式，24 项与原版一致。`sinhPf` 使用原版观察到的 `exp(1) - 1 / exp(1) / 2` 运算顺序；不将其改写为常见双曲正弦公式。其他 JS 引擎及数学函数缺失分支尚未验证。

在本次环境与两组合成 Canvas 输入中，字段 77 等于字段 7；字段 58 来自第二幅表情字符绘制的 Canvas，经同一哈希函数转换。Python 重放第二幅画布的 data URL 在同一浏览器中与原版完全相同（`fixtures/canvas-emoji-drawing.json`）。其他 SDK 版本和画布异常分支尚未验证。

字段 15 是 WebGL 扩展、图形能力和顶点/片元着色器精度组成的对象经 SDK 序列化得到的字符串。受控浏览器中，扩展列表本身先经过 JSON 序列化；抗锯齿使用 `yes`/`no`，三个数值范围采用 `[最小值, 最大值]` 格式；其余图形能力和 36 项精度值与对应 WebGL API 一致。新采集器在同进程对照中复现了该字段的完整字符串；模拟 WebGL 不可用时字段 13、14、15 为空，仅缺少调试扩展时 13、14 为空，仅缺少各向异性扩展时字段 15 内的对应值为 null。四个模拟分支均与原版同进程逐字段一致；其他浏览器及错误分支尚未验证。

注册上报明文的九个顶层字段及顺序已由原版运行时观察；本地实验中内层时间与外层请求时间一致。`build_observed_payload` 和 `build_observed_registration_request` 将调用方提供的各完整分区依次组装、序列化并加密，两组不同渠道和时间的合成请求与原版逐字节一致（`fixtures/request-full-synthetic.json`）。这里的 deviceObj 和其他分区均为合成或调用方提供，不能视作完整自动采集或有效的服务端注册。

对预置有效、非 UUID 和空存储值的三组隔离实验，设备字段 1 始终与用于内容密钥派生的 UUID 种子相同；非空值复用，空值生成新值。`prepare_observed_registration` 连接已有存储/随机逻辑与明文和加密请求组装，拒绝外部提供的冲突字段 1；它要求调用方提供其余分区，不自动发送，也不表示设备采集已完整。

在阻断远端发送的运行中，注册请求使用 POST、显式 `Content-Type: application/json`，XHR 的 `withCredentials` 为 false。`tdid_transport.submit_registration` 只在调用方显式调用时发送已组装请求，并保留 HTTP 状态及原始响应；测试使用注入的本地替身。浏览器自动生成的请求头、跨域语义和真实服务端响应尚未完整对照，此传输函数尚未证明能取得有效票据，也没有接入代理。

成对布尔实验中，34、5、4014 分别对应 webdriver、cookieEnabled、pdfViewerEnabled；前两项输出字符串 `true`/`false`，最后一项输出 `1`/`0`。

另外两组使用不同标识字符串的实验中，观察到 `deviceObj` 中 3、4、21 分别原样对应浏览器 User-Agent、platform 和 language；在这两个样本中 platform 还出现在 20，language 还出现在 4007。这些观察不等于其他版本或浏览器条件下的字段承诺。

针对 vendor、product、appName、appVersion、appCodeName 的两组合成字符串，没有在本次 `deviceObj` 的顶层字符串中找到对应明文。这不是它们未被读取、处理或上传的证据：它们仍可能位于嵌套结构中，或经过转换，也可能因为测试环境触发了不同分支。

当前这次执行的跟踪显示：大对象经 `safeStringify` 得到字符串；一个长度 48 的字符串用作 content 加密输入的 key，同时作为生成 `req.token` 的明文。它本身是另一个转换的输出，输入和 key 均为 32 位十六进制字符串。本次新配置运行中的输入符合 UUID v4 格式，且与同源 localStorage 中先写入、随后读出的值相同。对运行时随机序列进行内存内对照，并使用两组固定随机值验证，观察到这个 UUID 由 31 次 `Math.random()` 决定的十六进制位组成，版本和变体位按 UUID v4 设置。对同一临时浏览器配置和同源页面进行两次独立进程启动，第二次从 localStorage 读出同一 UUID；测试未涉及现有浏览器配置。另一个输入 `uuidEncryptKey` 与当前 SDK 唯一的 32 位十六进制静态字符串相同。生成 `req.token` 的另一参数对应请求时间所属 UTC+8 业务日的起始时间戳，经字节码计算路径及运行时相等性验证。这里的相等性检查仅在浏览器内存里进行，报告不包含设备值。

同一个临时配置的第二次启动在调用 SDK 前清空 localStorage 时，本次实验观察到 UUID 发生变化并重新写入 localStorage。Cookie 仍保留，但这不能证明 SDK 所有版本和故障场景都不会恢复旧 UUID；也不能认为更换 UUID 会改变其他硬件或浏览器指纹。

对转换函数使用自造输入 `abc`、`hello world`、空字符串、Unicode、长 key 和 NUL 字符的对照表明：该版本的转换与 XXTEA 后 Base64 一致。`tdid_codec.py` 实现了这一变换、SDK 精确版本的静态 key 读取、UTC+8 业务日计算以及由调用方提供设备种子和明文 payload 的请求组装。原版 SDK 和 Python 对同一组合成输入生成的完整外层请求一致。它不采集设备信息、不发送请求、不能取得票据。`tdid_vm.py` 实现字节码 Base64/变长整数解码，并与原始虚拟机现场指令窗口比较；两者是针对本样本的局部复刻。`test_tdid_codec.py` 覆盖原版生成的六组自造输入、完整合成请求、字节码窗口、业务日边界和错误输入。

## Python 复刻状态

`probe.py` 是 Python 驱动的离线观察工具，不会生成票据。局部变换和观察到的 UUID 生成路径现已有对照实现，但大部分特征编号映射、各种存储恢复分支、真实响应解析和票据生命周期尚未完整恢复；上述代码不是完整 Python SDK。本地模拟服务确认 HTTP 200 到达浏览器：一个模拟 JSON 被原 SDK 以 `ret=-1002` 拒绝；另一个包含 `data.resp.ret=0` 的模拟 JSON 返回 `ret=0`，但 `deviceToken` 是空字符串。二者都不是真实服务响应或有效票据；使用者需要同时检查状态和非空票据。要完成复刻，仍需用受控输入追踪这些字段，验证所有分支，再获得经用户同意的真实服务端响应并做端到端验证。

对另一个构造的本地模拟响应，观察到原版代码依次读取 `data.resp`、`ret`、`token`、`dfp.ret`、`dfp.ticketID`、`extraIds` 等属性。即使填入合成 `ticketID`，回调的设备票据仍为空；这些读取只证明模拟条件下的代码路径，不证明真实服务端的格式、有效期或签名验证规则。


### 音频字段隔离实验（已纠正页面 URL 干扰）

此前两次合成样本实验使用了不同查询参数，误将字段 `73` 的变化归因于音频。后续同浏览器进程内确认 `73` 等于 `location.href`；使用同一 URL、仅在页面内部变更 44100 帧样本时，`73` 保持不变，已观察设备字段中只有每次清空存储后本就变化的 `1`、`4019` 变化。此结果不能证明长音频分支完全无用途，仍需追踪其异步输出和非 `deviceObj` 目的地。256 帧分支及字段 `4008` 的独立样本差分验证不受 URL 干扰。实验阻断外网，不保存设备值。

复刻中的 `page_url` 必须由调用方显式提供 SDK 实际运行页面的完整地址；缺失时不填 `73`，避免错误上报本地临时采集页面的地址。URL 可能包含敏感查询参数，调用方应避免记录。

### 宿主页面字符集

在相同 URL 的隔离页面中，分别将 `document.characterSet` 设为两个合成字符串：原版字段 `74` 在两次实验中均等于对应输入，排除存储重建造成的基线波动后只有该字段变化。见 `fixtures/charset-synthetic.json`。Python 使用显式的 `page_charset` 输入；未提供时省略字段，不将临时采集页自身的字符集误当成目标页面数据。此证据不覆盖缺失 API 或非字符串分支。


### 长音频异步链路的观察边界

将 44100 帧样本拼接为字符串后，同一页面的虚拟机调用跟踪观察到参数进入函数 124455、154431、119574、69914、315886；其中涉及 Generator 的 `next` / `_invoke` 和 Promise 的 `then`，函数 315886 返回 Promise。在当前合成样本、外网阻断及 30 秒页面观察窗口中，附加观察回调未记录到该 Promise 完成或拒绝。此结果不能证明该 Promise 永远不完成、不会上报，或长音频数据没有用途；也不能把这些调用中观察到的其他哈希属性直接归因于该音频分支。


### 采集器异步等待

临时浏览器采集器改为在 loopback Chrome DevTools 连接上按真实时间等待页面结果；音频渲染不再依赖 headless `--virtual-time-budget` 提前结束。网络仍通过主机解析规则限制，结果经本机连接返回，不写入项目文件。延迟 250 毫秒的大结果和未完成任务的超时均有测试；设备、音频采集定向测试连续三次通过。此前偶发失败可能与等待方式有关，但样本不足以证明所有环境中不再发生。该改动仅作用于 `tdid_canvas.run_browser_expression`，原版 SDK 插桩探针 `probe.py` 仍使用虚拟时间。


### 长音频摘要

在同一 URL、同一临时浏览器配置中，分别将 44100 帧采样固定为 0.125 和 0.25。两次原版异步链完成时，返回结果均等于将各 Float32 样本按 JavaScript 数字字符串拼接后计算的 SHA-1 十六进制摘要。`tdid_audio.observed_long_audio_sha1` 复刻这一已观察转换，差分只保存合成输入和匹配布尔值。第一次采集时摘要未直接等于当前 `deviceObj` 的任何字段；这不排除进一步转换、延迟赋值或其他目的地，不能据此把摘要填入任意字段。


### 长音频聚合与初始请求时序

在两组合成样本中，SHA-1 摘要均被写入独立对象的数字键 `29`；该对象随后与键 `57`、`4021` 的结果一起进入聚合对象。聚合对象的 `57`、`4021` 内层值与当次捕获的初始 `deviceObj` 对应值一致；初始 `deviceObj` 没有摘要或键 `29`。观察到一次注册请求和事件上报尝试，但均被拦截；摘要未以明文出现在已钩住的存储值里。由于采集是异步的，不能由此推出 `29` 永远不会进入后续请求，也不能排除编码后的持久化。尝试缩短音频渲染时间时探针未能产出完整结果，该实验不能用于判断协议行为。


### 音频完成后的取票重试

在两组合成音频、外网被拦截的场景中，等首次取票回调和音频摘要均完成后，延迟 1 秒再次调用 V2：无论 `force` 为 true 还是 false，均返回 `ret=100202`、`retry later`，未观察到第二个注册请求。延迟 61 秒、`force=false` 的实验返回 `-1012` 超时，仍只观察到一个注册请求；这不证明真实联网或其他时间间隔下的行为。上述结果见 `fixtures/audio-followup-synthetic.json`，仍不足以确认字段 `29` 进入后续注册请求。


### 页面与窗口尺寸

在相同 URL 的浏览器页面上，用两组各不相同的合成数字覆盖页面 body 和内外窗口尺寸，原版字段 `40` 均为 `body.clientWidth + "x" + body.clientHeight`，字段 `48` 均为 `outerWidth,outerHeight,innerWidth,innerHeight`；后者对全部 24 种顺序比较仅匹配这一种。证据见 `fixtures/page-dimensions-synthetic.json`。复刻通过 `page_dimensions` 显式接收宿主页面尺寸，不采用临时采集页数据；非整数、负数和缺失项被保守拒绝，原版异常分支仍需验证。


### MIME 描述字段

两组合成 MIME 列表、空列表以及包含重复和空描述的列表显示，原版字段 `23` 按顺序以逗号加空格拼接 `navigator.mimeTypes` 各项的 `description`，保留重复及空项。证据见 `fixtures/mime-descriptions-synthetic.json`。复刻采集浏览器返回的描述列表；缺少 MIME 接口时省略该字段，非字符串及异常分支尚未复刻。


### 国际化数字格式（字段 4020 的一部分）

字段 `4020` 是包含数字键的序列化对象。在两次同浏览器对照中，键 `7` 至 `14` 分别匹配固定输入的 `Intl.NumberFormat` 结果，涉及 en-US、de-DE、ar-EG 和 zh-CN；第 `7` 项对美元货币格式使用负零，不能简化为正零。第 `15`、`16` 项在两组合成输入中分别等于 `Intl.DateTimeFormat().resolvedOptions()` 的 `numberingSystem`、`hourCycle`。`tdid_intl.number_format_expression` 仅重放键 `7` 至 `14`，逐项匹配证据在 `fixtures/intl-number-synthetic.json`；键 `0` 至 `6` 和缺失属性等分支尚未还原，所以未将残缺对象写入注册字段。


### 国际化支持列表与完整字段 4020

原版对 `Intl.supportedValuesOf` 的 `timeZone`、`calendar`、`collation`、`currency`、`numberingSystem`、`unit` 六个列表按顺序采集：键 `0` 为时区列表长度，键 `1` 至 `6` 为各列表先按 JavaScript UTF-16 顺序排序，再以 `|` 连接并使用种子 256 计算的 MurmurHash3 十进制字符串；空列表对应空字符串。键 `7` 至 `14` 为上节数字格式，键 `15`、`16` 为编号系统和小时制，缺失时使用空字符串。支持接口和接口缺失的同浏览器实验（编号系统和小时制使用合成值）的完整字段均匹配；七组合成列表直接调用原版内部函数验证了排序与哈希，含空列表和非 BMP 字符。见 `fixtures/intl-supported-synthetic.json`。修复探针在音频结果未就绪时的结果组装异常后，默认浏览器设置的两次同浏览器对照中 Python 完整字段也与原版一致；浏览器抛异常、某项缺失或其他类型仍未完整覆盖。


### 原版探针真实时间模式

`probe.py` 可通过 `TDID_REALTIME=1` 使用本机 Chrome 调试接口等待结果。该模式仍使用独立配置、拦截远端请求；对比期间原始设备资料只在内存中参与比较，输出仅包含布尔值和字段名。此前默认配置对照未完成的直接原因之一是探针在音频摘要尚未返回时访问了未创建的聚合记录，现已修复并增加异步结果异常捕获。


### 浏览器名称和版本

四组合成 User-Agent 显示，字段 `17` 和 `18` 分别为 Chrome、Firefox、Edge、Safari 的名称和版本。Edge 使用 `Edg/` 版本而非其中的 Chrome 版本；Safari 使用 `Version/`。Python 仅识别这四种已观察的完整 UA 结构，未知或附加浏览器标记的 UA 不猜测这两个字段。样例见 `fixtures/browser-identity-synthetic.json`；其他版本格式、平台及派生浏览器仍需验证。


同样四组 UA 差分中，字段 `19` 为渲染引擎名称和版本，格式 `名称:版本`；Edge 的引擎版本取 Chrome 片段而非 Edg 版本，Safari 取 WebKit 版本。字段 `20` 为原版解析的系统名称和版本或架构，样本分别为 `Windows:10`、`Linux:x86_64`、`Mac OS:13.6`。复刻仅在上述已识别 UA 结构内提供这两项；不能推广到其他平台。


### CPU 架构和核心数

字段 `16` 在四组合成 UA 和两组合成逻辑核心数中均为 `UA 解析的 CPU 架构 + ":" + hardwareConcurrency`。所测 Windows Chrome、Windows Edge 和 Linux Firefox UA 的架构为 `amd64`；所测 Intel Mac Safari UA 的原版架构为空字符串，因而字段以冒号开头。复刻只对已验证的四种 UA 结构填充该字段，其他架构和 API 缺失分支尚未验证；合成证据见 `fixtures/browser-identity-synthetic.json`。


补充两组合成 UA：Windows Headless Chrome 的名称为 `Chrome Headless`，Linux Chrome 的名称为 `Chrome`；两者分别使用 Chrome 版本作为 Blink 版本，CPU 架构为 `amd64`。相应结构已加入受限 UA 解析。浏览器真实环境、其他平台和派生版本仍需单独对照。


默认本机 Headless Chrome 中，原版和 Python 在两个隔离运行里对字段 `16`、`17`、`18`、`19`、`20`、`23`、`4020` 的直接比较均一致；实际 UA 和设备值仅在内存中参与比较，记录只保存布尔值。此验证不证明官方客户端、其他浏览器或其他设备环境一致。


### UA 原始平台片段

字段 `4001` 在四组标准合成 UA 中等于第一个非空圆括号片段的内容。无圆括号时为空；空括号被跳过，后续非空括号可匹配。原版使用的正则为 `\(([^)]+)\)`，复刻保留相同匹配方式；更多异常输入尚未验证。


### 语音合成声音列表

字段 `4007` 按逗号拼接十项：声音总数、语言去重数、本地声音数、默认声音数、浏览器语言、Intl 默认 locale、恰有一个默认声音时的语言、名称以 `Google` 开头的声音数、其后第一个字符为普通空格的数量、其后第一个字符为不换行空格的数量。六组合成列表覆盖空列表、重复语言、多个默认声音、大小写、普通空格和不换行空格；详见 `fixtures/speech-voices-synthetic.json`。同一浏览器的两次对照中，对原版实际获取时的声音快照重新计算均一致；之前未固定快照的两次对照不一致，表明异步声音列表时序需要关注，不能以此断言所有运行稳定。另外三组受控实验中，语音对象缺失、getVoices 方法缺失和调用抛错时，原版均保留字段并返回空字符串；其他异常分支仍未覆盖。


补充支持值异常差分：当单个类别（合成实验中为 currency）抛错时，原版只将该类别的摘要置空；六个类别全部抛错时，时区数量为 0、六项摘要为空，数字格式及 locale 字段保留。Python 已按类别分别捕获异常，两个同浏览器实验的完整字段均与原版一致；其他 Intl API 的异常仍未覆盖。


补充数字格式化异常差分：单个 `Intl.NumberFormat` 构造抛错时，原版只将该项置空；八项全部抛错时八项均为空，支持列表和语言字段保留。Python 在每项格式化时分别捕获异常，两组受控场景的完整字段均与原版一致。


补充日期格式化异常差分：`Intl.DateTimeFormat` 构造或 `resolvedOptions` 抛错时，原版仍保留支持列表和数字格式，将 `4020` 中编号系统和小时制置空。Python 两组受控场景的完整字段均与原版一致。


Windows 本机回归曾因 Chrome 临时 profile 文件占用而无法在 10 秒内清理，定向重跑通过。现将退出后的清理重试窗口延长至最多 30 秒，仍在未能清理时明确报错；随后完整回归通过，但不能保证所有文件锁在该期限内释放。


### Shadow DOM 能力字段

字段 `91` 创建 `div` 并调用 `attachShadow({mode:"closed"})`，将宿主元素的 `shadowRoot` 和返回根的 `mode` 按 JavaScript 字符串转换后以 `|` 拼接；正常浏览器结果为 `null|closed`。两组合成根对象、接口缺失和方法抛错均与原版对照一致，异常时字段为空。证据在 `fixtures/shadow-dom-synthetic.json`；其他异常类型尚未穷尽。


### Canvas 导出函数表示

字段 `32` 使用 Canvas 元素的 `toDataURL.toString()` 原样输出；两组合成自定义 `toString` 与同浏览器 Python 对照均匹配。`toString` 抛错时原版字段为空。完全移除 `toDataURL` 的实验受到其他 Canvas 路径异常干扰，尚不能证明完整请求行为。


### 浏览器 build ID

字段 `55` 对应 `navigator.buildID`；两组合成字符串及属性为 undefined、null 的实验与原版一致，后两者产生空字符串。Python 采集与原版在这四组同浏览器对照中均一致，证据见 `fixtures/build-id-synthetic.json`；补充实验覆盖数字、零、布尔 false、普通对象和 getter 抛错；非空值按 JavaScript `String` 转换，读取失败为空字符串，Python 同浏览器对照均一致。其他特殊对象行为仍需验证。


### JavaScript 堆内存字段

字段 `4019` 是 JSON 字符串：`1` 为状态，`2`、`3`、`4` 分别为 `performance.memory` 的 `totalJSHeapSize`、`usedJSHeapSize`、`jsHeapSizeLimit`，数值以字节表示并向下取整。两组固定值、小数、零、对象缺少属性、接口缺失、字符串、NaN、Infinity 和读取异常均在同浏览器内与原版对照；正常状态为 1，缺少属性为 0，接口不可用或读取异常及已测无效数值为 -1，后两种状态的三个数值为零。采集时间不同会影响内存值；特殊对象及其他数值边界尚未穷尽，Python 当前对超出安全整数范围的值保守拒绝，不宣称该边界与原版一致。


### WebGL 扩展相关字段的进一步追踪

首次注册的 `deviceObj[4021]` 是包含数字键 `0` 至 `5` 的 JSON 字符串，各值为数字。两次隔离运行都观察到函数 142136 写入这六项；跟踪显示该路径创建 Canvas，访问 WebGL 与 WebGL2 的 `getSupportedExtensions`、释放上下文，随后出现排序、数组拼接和 Murmur 哈希调用。上述访问与字段生成相关，但尚未证明六项各自的计算顺序或具体输入，因此复刻暂未填充该字段；需要使用合成扩展列表和原版同进程差分确认。探针只输出结构和函数位置，不输出真实扩展或指纹值。


字段 `4021` 的进一步受控对照：键 `0`、`3` 分别是 WebGL、WebGL2 扩展列表长度；键 `1`、`4` 是各自列表按 JavaScript 顺序排序后以逗号拼接的 MurmurHash2（种子 256），键 `2`、`5` 则使用原顺序拼接，哈希按有符号 32 位数写入。空列表、接口返回 null 和无上下文时对应三项为零；`getSupportedExtensions` 抛错时观测到原版省略该字段。两组合成扩展列表（含乱序与重复项）及两次同浏览器原生列表对照一致，证据见 `fixtures/webgl-extensions-synthetic.json`；没有输出原生扩展值。当前 Python 仅接受 ASCII 扩展名，其他字符串、单个上下文失败及更多异常尚未覆盖。浏览器采集会分别创建上下文并请求释放；不同页面环境与原客户端环境仍可能不同。


### 浏览器能力标志

字段 `83` 为五个以逗号连接的 0/1 标志，依次反映 `window.chrome`、`navigator.webkitPersistentStorage`、`window` 上是否存在 `mozInnerScreenX`、`navigator.mozGetUserMedia`、`window.safari`。对五项分别设置合成值的原版实验验证了位置；第三项设置为数值 0 时仍为 1，说明检查属性存在性。Python 在同浏览器的属性缺失和第三项存在场景均与原版一致；更多虚假值类型和 getter 异常尚待验证。合成证据见 `fixtures/browser-vendor-flags-synthetic.json`。

首次注册设备字段覆盖检查只比较同一次探针捕获的快照：已由采集器提供的共同字段逐项相同；仍有约 50 项需要采集或由调用方提供。页面地址、字符集与页面尺寸需要使用真实宿主页数据；字段 `1` 由持久身份生成链路处理。探针中 Python 出现而快照中未出现的字段 `9` 可能受异步采集时序影响，目前不能据此判断生产请求中的存在性。该检查并非完整注册请求逐字节对照。


### 设备对象中的环境检查

`4025` 是含键 `1` 至 `12` 的序列化对象；跟踪显示原版重读 UA、平台、Canvas 导出函数，并从窗口自身属性名中筛选 `moz`、`webkit`、`apple`。键 `5` 至 `7` 分别使用不区分大小写的子串匹配，保留输入顺序，两组合成名称对照见 `fixtures/environment-checks-synthetic.json`。`tdid_environment_checks.observed_vendor_property_groups` 只实现已验证的筛选部分，不产生完整 `4025`。采集目标是原版实际传入的 Window 对象，不能假定它总是当前宿主窗口。键 `2` 关联 `uaRestoredMatch`，键 `8` 至 `11` 关联 `ncCw`、`ncCwNull`、`ncAppendNew`、`ncAppendExt`；这些名称来自运行时属性读取，具体计算和键 `12` 尚未确认。调用内部构造函数时，原版会重新执行部分采集，直接修改中间对象不能作为这些字段的合成验证。


两次同浏览器跟踪中，筛选使用的 Window 对象均不是当前宿主 Window；后续需要追踪其创建和生命周期，不能直接用宿主窗口补齐。UA 恢复路径调用的属性描述符检查涉及 Navigator 对象与 `userAgent` 键，但当前证据尚不足以确定恢复值或比较逻辑。


本次进一步跟踪确定该 Window 属于挂载到宿主 `body` 的无 `src` iframe；两次观察中创建后紧接着挂载，属性名检查发生在子窗口。新的 `iframe_vendor_property_names_expression` 采集同源 iframe 的自身属性名并在结束后移除，两次同浏览器原版对照中，经过 Python 筛选的三个数组均与 `4025` 对应项一致，原始属性名仅在内存中比较。原版 iframe 的完整释放时机和异常分支尚未确认，复刻的立即移除是资源清理选择，不表示已证明生命周期完全相同。

探针对 `createElement`、`appendChild`、`removeChild` 的生命周期插桩会改变原版 `4025` 的键 `10`、`11`：两次无该插桩时为 1、两次启用时为 0。因此生命周期观测不能作为这些状态位的正常值证据；现将这些钩子改为显式启用。键 `8`、`9` 在上述两种实验中均为 1，尚不能据此将其实现为常量。


`iframe_environment_expression` 进一步采集 iframe 的 UA、平台、Canvas `toDataURL.toString()`、`userAgent` 自有属性描述符是否存在和窗口自身属性名。两次默认环境中，这些输入及三组筛选与原版 `4025` 的键 `1` 至 `7` 逐项一致；分别给 iframe 的 Navigator 增加自有数据属性和 getter 后，对应键 `1` 至 `4` 也一致。进一步的合成实验里，无自有描述符时键 `2` 为 0，有自有数据属性或 getter 时为 1，即使值为 undefined、null 或与宿主 UA 相同也如此；这只是已测分支，属性读取抛错及更多环境尚未覆盖。对照只保存布尔值，见 `fixtures/iframe-environment-comparison.json`；键 `8` 至 `12` 未完成，尚未把残缺的 `4025` 写入注册。


### `4025` 的状态位及完整字段

进一步直接调用原版内部检查函数并替换浏览器对象：键 `8` 在访问 `HTMLIFrameElement.prototype.contentWindow` 抛出构造器名称为 `TypeError` 的异常时为 1；键 `9` 检查未挂载 iframe 的 `contentWindow` 是否严格等于 null。键 `10` 比较宿主新建元素的 `appendChild` 和 iframe 参考方法的函数原始字符串，键 `11` 检查该方法能否作为 `Reflect.construct` 的 newTarget（抛 TypeError 时为 1）；键 `12` 根据 `Function.prototype.toString.call(console.debug)` 是否符合原版 native 函数正则返回 0 或 1，检查失败返回 1。原版与 Python 生成的 JS 对照覆盖八种 getter 情况、五种方法及十三种 console 情况，均一致；两次默认浏览器完整 `4025` 也逐字匹配。合成结果见 `fixtures/iframe-checks-synthetic.json`。

`tdid_environment_checks.iframe_environment_expression` 和 `observed_environment_checks_field` 已接入设备采集器；它使用新 iframe 采集并清理，仍未验证原版所有 iframe 生命周期、跨域、CSP、特殊异常与多浏览器分支。该字段对照不代表其他设备字段或完整上报注册已完成。


### JavaScript 异常行为字段

字段 `4018` 在当前 SDK 样本中运行八项固定 JavaScript 操作，记录每项抛出的 `message` 和按 UTF-16 码元计算的字符串长度；操作未抛错时使用长度 -1 和空字符串。对象键 `1` 在观察到的构造路径中由字节码直接赋值为 1，键 `2`、`3` 分别是长度和消息数组。八项操作覆盖数字格式、无效 Unicode 规范化、空对象属性、Symbol 字符串拼接、日期、属性描述符和空数组 reduce。复刻在本地浏览器执行这些操作，不硬编码当前 Chrome 的异常文本。

两次默认环境、一次合成操作成功及一次合成异常消息的完整字段均与原版同浏览器匹配；证据见 `fixtures/js-errors-synthetic.json`。`tdid_error_fingerprint.py` 已接入采集器并校验 UTF-16 长度；各浏览器本身错误文本可能不同，特殊异常对象和引擎异常分支尚未穷尽。


### `4030` 中的 WebGL 渲染

`4030` 组合了 WebGL 和 DOM 两部分。WebGL 部分执行四组固定着色器绘制，在 8×8 画布读取 RGBA 像素；键 `3` 是每组超过各自容差的像素数量，键 `4` 是四通道全为零的像素数量。四组容差为 2、3、3、1；像素差等于容差不计入异常，超过才计入。四组参考像素的计算在两次运行中对每组全部 64 个坐标与原版一致；零值、全 255、不同 alpha、边界及越界合成像素的计数均对照原版。键 `5` 反映片元 highp 精度是否大于零（测试了 null、0、1、23）；键 `2` 在正常场景中为 0，其完整来源仍在追踪，不能当作精度值。

`tdid_webgl_probe.py` 已实现像素比较及四组渲染重放；两次同浏览器运行的键 `3`、`4` 和 highp 支持标志与原版一致。像素只在内存中比较，`fixtures/webgl-render-synthetic.json` 仅保存合成结果和对照布尔值。编译或链接失败、WebGL 缺失及 DOM 部分尚未对齐，因此未将不完整的 `4030` 写入注册字段。


### `4030` 中的 DOM 布局

原版在同源 iframe 内创建固定 DOM，包含换行文本、浮动与块格式上下文、固定布局表格、弹性布局和滚动容器；节点与固定样式已保存在 `fixtures/dom-4030-synthetic.json`。`tdid_dom4030` 在新 iframe 中重建并读取相同类型的布局值，计算五项检查的失败位掩码和八项原始结果。两次同浏览器对照中，掩码及原始结果都与原版对应键 `7`、`8` 一致。

两组受控几何输入和换行、浮动位置、表格、弹性宽度、滚动高度边界均与原版函数对照；其中位置与表格检查比较未取整的比例，原始结果才四舍五入到两位小数。结果和布尔对照见 `fixtures/dom-4030-measure-synthetic.json`。当前仅覆盖已观察的布局成功路径，异常、零尺寸、非像素计算样式和其他浏览器未穷尽。


### `4030` 的组装与派生键（2026-12-10）

同一函数 38473 依次写入键 `6` 至 `10`：`7`、`8` 来自上述布局测量，`6`、`9`、`10` 在全部隔离运行（含几何合成分支）中分别为 `1`、`[-2,-2]`、`1`。`tdid_dom4030.observed_4030_state_from_dom` 据此派生这三项，不接受调用方覆盖。

`observed_4030_field` 组装完整的十一键对象，键 `0`、`1`、`2` 默认取 `1`、`1`、`0`（`OBSERVED_4030_WEBGL_STATE`）。该默认值来自五次隔离运行：默认环境、合成着色器像素、合成精度（正值与 null）、合成 DOM 几何；这些运行中三项始终相同。另两类失败分支有决定性结果：把 `getContext` 对所有 WebGL 上下文返回 `null`，以及强制四个着色器编译失败时，原版**完全不产生** `4030`，设备字段变化只有 `1` 和 `4019`。因此 `0`、`1`、`2` 从未被观察到变化，但这是默认值而非已还原的公式；调用方仍可显式覆盖。

`tdid_webgl_probe.webgl_render_environment_expression` 相应改为在上下文、编译或链接失败时返回 `null`，与"原版省略该字段"一致，而不是让整个采集抛出异常。

两次隔离运行中完整字段分别为 117 字节（真实几何）与 120 字节（合成几何，`7` 为 19），键序均为 `0` 至 `10` 且为紧凑序列化；Python 逐字节一致。探针的 `4030 derived key matches` 对两次运行的**全部十一键**为真，`4030` 已从探针的缺失列表移除。这只证明已观察环境，不证明其他浏览器或未测分支。

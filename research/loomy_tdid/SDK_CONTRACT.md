# TDID SDK 2.10：接口、数据流和复刻边界

本报告针对 SHA-256 为 `928b203eb8cfeeedf1753f828041ce1fd517fe9f7e201544bd330a51d3461b18` 的 SDK 文件。静态 REA 证据为 `ev_c6d14a5173bd6bf6c652535a5d85ebec58a837e8b761f4ddf1fd793583e23b2b`；运行结果见 `contract-observation.json`、`contract-focused.json`、`vm-observation.json`。动态实验运行在新建的临时 Chrome 配置中，设备值未传到外网；样本、输入、回调和触发时序受实验环境限制。

## 对外接口

运行时对象 `_TDID` 导出 `init`、`getTicket`、`getDeviceToken`、`getDeviceTokenV2`、`getDeviceTokenV3` 和 `getSDKVer`。其中 Loomy 当前设备资料页面使用 `init({channel}, callback)` 和 `getDeviceTokenV2(callback, false)`。其余几个接口的完整行为仍未还原，不能将某一路径的结果推广给它们。

`getSDKVer()` 同步返回 `{version: "2.10.0", name: "h5", platform: "h5"}`。`init` 与 `getDeviceTokenV2` 调用时返回 `undefined`，结果通过回调交付。当前测试中，`init` 的 channel 接受数字（包括 0、负数、小数、NaN 和 Infinity）及非空字符串（包括空白字符串和 65 字符字符串），空字符串、缺失、布尔值或对象产生 `ret=-1018`。这只是 SDK 本地行为，并不意味着上游接受这些渠道值。有效初始化后、或初始化正在进行时，再次传入其他或缺失的渠道，在测试中均回调成功，发送请求仍使用首次渠道；这些结果不覆盖所有竞态和参数形状。无回调的调用未观察到同步抛错。初始化完成的回调包含 `ret`、`err`、`seq`，设备票据回调还包含 `deviceToken`。进一步的函数跟踪和五组固定输入显示：`seq` 由 `Date.now().toString(36)` 与 `Math.random().toString(36).slice(2,6)` 拼接；随机值为 0 或 0.5 等情况时可能短于 12 字符。Python 随机数转换已对照 512 个原 SDK 合成值；对额外 3077 个刻意靠近基数边界的 V8 样本，保守拒绝了 3050 个、接受的 27 个均一致。它不是所有输入都可用的完整 JS 基数转换；需完整覆盖时仍应传入 JS 已渲染的随机字符串。

未初始化时，`getTicket`、`getDeviceToken` 和 `getDeviceTokenV3` 在本地实验中均回调 `-1017`；前者输出空 `ticketID`/`ticketTAID`，V1 输出空 `deviceToken`，V3 还输出 `isDowngrade=false`。初始化后、外部网络被阻断时，在延长观察窗口的实验中票据接口和 V1 返回 `-1012`；V3 返回 `ret=0`、非空设备令牌并标记 `isDowngrade=true`。V3 结果只证明存在本地降级输出，不证明远端认可。目前 Python 仅覆盖这些入口已观察的失败回调，V3 本地降级生成仍未复刻。

字节码调用观察到 V3 降级链经过 `_doGetDeviceTokenV3`、`_buildSoftFallbackV3`、`_buildSoftFallbackV3PathB`、`_buildTokenV3Info`、`_buildV3Features`。在两个全新浏览器配置、两个不同渠道的受控样例中，`_buildV3Features` 返回的四个键均为字符串，键 `3` 与渠道一致，键 `1`、`2`、`4` 为空；此结论只覆盖这一空配置和断网分支。V3 降级令牌的完整输入、序列化及生成过程尚未恢复。

受控断网实验中，实际 V3 降级输出等于 `v3:` 加内部字节序列的标准 Base64；空序列及含 `00`、`80`、`ff` 的合成字节也与原 SDK 一致，见 `fixtures/v3-wrapper.json`。Python 的 `wrap_observed_v3_bytes` 只覆盖此外层编码，不生成或解释内部字节，不能单独产生完整令牌。

同一次跟踪中，外层构造函数接收的对象具有 `features`、`timestamp`、`flags`、`deviceToken`、`raw`、`ret`、`msg`、`signKey` 等字段；其内部一个转换步骤输出 `encryptData` 和 `encryptMsArr`。这些是执行时对象的字段形状，尚未确认每项含义、加密步骤及其与最终字节序列的完整关系。

该转换在四组合成输入中，先将数值参数转换为 8 字节，再将第三个参数的字节序列与这 8 字节连接后传给内部加密函数；返回的 `encryptMsArr` 就是转换得到的 8 字节。`fixtures/v3-integer.json` 中 13 个整数样例与 64 位大端二进制补码一致，覆盖负数、32 位边界和 JS 最大安全整数；另观察到小数 `1.5` 被截断为 `1`。Python 仅实现已验证范围内的安全整数，不推断其他数值或完整加密算法。

原版内部选择的算法标识为 `xxtea`。在 96 组不同合成字节输入、8 字节 key 和安全整数样例中，使用拼接后的 16 字节 key 执行已有的 XXTEA 实现，得到的密文和 `encryptMsArr` 均与原版相同；样本包括空输入、非 ASCII 字节和 4 字节分组边界。`observed_v3_encrypt` 复现这一受限转换，外层输入的完整构造方式仍未确认。

对原版内部构造函数的合成调用进一步观察到：对象序列化字节前插入第二参数的低 8 位，使用 zlib 压缩，再以对象的 `timestamp` 和第三参数作为上述加密输入；最终字节是 `02 || timestamp 的 8 字节表示 || 密文`，以 `v3:` 加 Base64 输出。九组针对性样例和 32 组不同长度、内容分布及密钥的合成样例，包含第二参数与对象时间不同、中文和非 BMP 字符，Python 序列化、压缩及完整输出均与原版一致。`observed_v3_from_object` 只支持已有序列化器的类型范围；真实设备对象构建、序列化所有边界以及其他输入下压缩逐字节一致性仍未确认。

两个全新隔离 profile 的断网降级调用中，标记均为 `4`，8 字节 key 来自 `sdkInfoStatic.xxteaKeyPre`，两次实验该 key 相同。`tdid_vm.read_v3_static_key` 仅接受上述精确 SDK 样本，从其 VM 指令中提取这 8 字节，并以原版运行时计算的摘要进行差分验证。该结论不涵盖其他 SDK 版本或所有运行分支；降级对象的 `raw` 仍含未完整复刻的设备资料。

对 `_buildTokenV3Info` 的六组合成调用中，传入非空 `deviceToken` 时输出空 `raw` 并使用传入的 `signKey`；传入空 `deviceToken` 时获取设备资料作为 `raw` 并生成新的 `signKey`，即便提供了非空 `signKey`。这几组测试中布尔参数的真假不改变这一分支，`flags` 均为 1。`observed_v3_info_subset` 复现已观察的组装规则，设备采集结果和生成的 key 必须由调用方提供；其他状态分支仍未确认。差分样例只记录采集结果的字段名和生成 key 的占位符。

在受控时钟与随机数的合成实验中，生成的 `signKey` 依次取 32 次 `Math.random()` 的值乘 16 后取整，逐位转换为小写十六进制；未调用 `crypto.getRandomValues`，改变时钟也未影响固定随机输入的输出。`generate_observed_v3_sign_key` 使用可注入的随机源实现这一已观察路径，固定值和变化序列与原版一致；这些实验不证明所有平台或版本使用同一路径。

在未调用 `init` 时调用 V2，回调 `ret=-1017`、空票据、`err="SDK not ready"`。有效初始化后，在本地阻断网络的测试中，初始化回调为 0，票据回调为 `-1012`、空票据、`err="request timeout"`。初始化尚在执行时调用 V2，实验中先得到初始化回调，再得到票据超时回调。单次调用 `init` 且不调用 V2 时，仍观察到在初始化回调后异步触发设备采集及票据请求；调用 V2 的场景下也观察到一个票据请求。这些都是受控运行的时序，不能推广为所有并发、缓存和重试分支的保证。

## 已观察的输入和外部 I/O

1. SDK 配置输入：`channel` 和可选回调；V2 在 Loomy 页面传入回调及 `false`。其他参数、刷新参数、并发时的完整行为未确认。
2. 浏览器环境：Navigator、Screen、时区/国际化、Canvas、WebGL 等；具体已观察 API 和差分字段见 `ANALYSIS.md`。大多数 `deviceObj` 编号及条件分支仍未知，Python 不应虚构默认值。
3. 同源 localStorage：新浏览器环境中生成并写入一个 UUID v4 格式的 32 位字符串，同一临时配置重启后读取相同值。键使用基于 JavaScript UTF-16 码元的 MurmurHash2 变体加本版本后缀构造；已对照五个 ASCII 渠道、中文与表情渠道，以及 141 组合成哈希输入。SDK 在合成试验中复用已有的任意非空字符串，即使它不符合 UUID 格式；空字符串会触发新建。清空 localStorage 的一个实验也导致新建值。单次模拟读失败、写失败及读写均失败时，SDK 均继续生成种子：读失败但写成功时写入 localStorage，写失败时观察不到该值持久化；同页多次调用、跨进程和其他恢复分支仍待验证。
4. 时间和随机性：实验中 UUID 使用 `Math.random()` 的随机序列；外层 token 派生还使用毫秒时间及 UTC+8 日期边界。随机源和时钟都应作为可注入 I/O，不能在对照测试中默默固定。
5. 网络：本次初始化后观察到尝试读取两个 `chrome-extension://` 资源，以及向 `https://browsertdidticket.m.qq.com/jprx/1941` 发起 POST；不能单凭尝试认定扩展已安装。模拟错误条件下还观察到 `https://gatherer.m.qq.com/event/report` POST。所有上报在实验中被拦截，没有发送设备值。

## 构造和输出链路

`deviceObj` 等构成待序列化的资料对象 → SDK `safeStringify` → 由 UUID 和 SDK 本版本常量经过 XXTEA/Base64 生成内容 key → 用该 key 加密序列化内容并 Base64 得到 `req.content` → 用 UTC+8 业务日起始毫秒值作为另一 key 对内容 key 做同一变换，得到 `req.token` → 附带 channel、type、version、timestamp，构成设备票据请求。

原版处理本地合成响应时读取了 `data.resp`、`ret`、`token`、`dfp.ret`、`dfp.ticketID`、`extraIds` 等属性。HTTP 200 及 `ret=0` 并不保证非空 `deviceToken`：一个本地模拟响应回调了 0 但票据为空。真实响应、解密/签名检查、缓存和有效期、回调 `err` 的其他状态仍未知；不能把模拟结构当作服务端契约。

本地合成响应差分中，HTTP 429 和 500 分别回调 `-100429`、`-100500`，错误文本为 `network failed`；HTTP 200 的响应体无效或缺少 `data.resp` 时回调 `-1002`。`data.resp.ret` 为非零整数或数字字符串时，样本符合 `-100000 - abs(ret)`，错误文本为 `server error`；`ret=null` 得到 `-100000`，缺失 `ret` 在序列化记录中表现为 null（原值为 JS NaN）。外层 `ret` 和合成 `dfp.ret` 的变化在所测结构中未改变结果。`SyntheticHttpResponse` 与 `observed_v2_http_error` 只实现已观察的错误子集；成功票据和未测试状态仍明确拒绝推断。

Loomy 页面会对 SDK 返回值检查 `ret` 和非空 `deviceToken`，再提交设备资料；代理通过设备资料任务结果取得票据并按账号缓存，签到使用相关请求头。实际账户票据、隐私授权及业务服务判定不在本离线实验内。

## Python 当前覆盖与未完成

- `tdid_codec.py`：已确认的 20 个基础字段、由 `tdid_device.py` 采集的 WebGL 详细字段、Canvas 指纹哈希、UUID 随机位及已观察的渠道存储读取/新建路径、序列号拼接和受限随机数基数转换、XXTEA/Base64、指定样本的静态 key、业务日起始及外层请求组装；`safe_stringify_subset` 覆盖循环引用、共享对象、undefined、BigInt、非有限数、浮点数及代理字符等样例。本版 SDK 对非 BMP 字符将代理对按 `\uXXXX` 形式转义；该路径已用合成样例验证。浮点格式化额外对照了 120003 个合成 V8 样本，结果一致，但这不是穷尽证明；序列化器仍拒绝超出精确范围的整数和未知类型，不能视作原版完整实现。
- `tdid_vm.py`：该样本的字节码解码器；与原版执行中的指令窗口比对。
- `tdid_contract.py`：仅为离线差分实现已观察的初始化校验、部分重复初始化、多个入口的未初始化错误、初始化等待、部分**注入的模拟传输超时**、已观察的 HTTP/业务错误回调，以及失败后重复调用 V2 的冷却分支；序列值由测试注入，成功网络响应和 V3 降级令牌明确抛出未实现。它不是真实网络实现，`init` 背景 I/O 由测试替身代表，也不支持未测试的参数形状和刷新分支。
- `tdid_dom4030.py`：`4030` 的 DOM 布局部分（键 `7`、`8`）及同一函数写入的键 `6`、`9`、`10` 的派生；`observed_4030_field` 组装完整十一键对象，键 `0`、`1`、`2` 默认取已观察到的唯一取值 `1`、`1`、`0`，可由调用方覆盖。
- `tdid_webgl_probe.py`：`4030` 的 WebGL 渲染部分（键 `3`、`4`、`5`），只在内存中比较像素；上下文、编译或链接失败时返回 `null`，与原版省略该字段的行为一致。
- `tdid_device.py` 的字段 `97`：原版输出等于浏览器自身的 `Object.keys(console).join(',')`，25 项、原顺序、无过滤；已在真实快照中逐字符比对一致。
- `tdid_hooks.py`：字段 `96`，三键对象 `{src, stk, prop}`。`src` 为 `getImageData.toString()`，`prop` 为以非函数参数调用 `Object.prototype.__defineGetter__` 得到的 `String(error)`，`stk` 为 `String(error.stack)` 把换行替换成逗号。`src`、`prop` 恒定，`stk` 含页面来源与脚本位置，由采集端实测。
- `tdid_device.py` 的字段 `33`、`46`、`49`、`61`：`46` 为 `'webkit-'+(window.chrome?'chrome':'')+'-'`，`61` 为 `String('chrome' in window)`（判据与 `46` 不同：`window.chrome=0` 时 `46` 变空而 `61` 仍为 `true`），`49` 为 `String(window.devicePixelRatio)`，`33` 为 `JSON.stringify(canvas.toDataURL())`。四者均经破坏性差分确证；`33` 的包装关系用真实快照验证为逐字节相同。`4013` 已确认为 Intl/时区结构，但其键 `9`（`13时`）来自尚未定位的固定参考时刻，因此整体仍未实现。
- `contract_probe.py`：在临时 profile 运行原始 SDK 并记录接口状态及无敏感值的 I/O 元数据，不具备生成有效票据的能力。

- `tdid_constants.py`：33 个在所有已测扰动下取值恒定的字段，按**已观察常量**实现，模块文档明确说明这不是还原出的公式，并提供 `constant_overrides` 供宿主纠正。其中 `85`、`89`、`86` 只在 `Object.defineProperty` 与 `Object.prototype.__defineGetter__` 都存在时产生，删掉任一个三者一起消失，因此按条件输出。已确认这些值**不是 SDK 源码中的字面量**（`257181095`、`1603587825`、`256,24,24` 及各 JSON 文本在源码中出现 0 次），是运行时产物；但它们在三个全新隔离 profile 中完全相同，且不随 channel、语言、插件、硬件字段置空或时钟前移而变化，因此不是设备特征，而是该版本下的固定输出。其生产函数已定位（如 `4006`/`4009`/`4017`/`4027` 均来自通用拼接函数 `18878`，其输入是字段编号表），但公式本身仍需继续解析字节码。
- `tdid_intl.observed_timezone_field`：字段 `4013` 的完整结构。键 `9` 的 `13时` 是**固定 UTC 05:00 瞬时**的本地小时，实测对任意日期都成立，与运行时钟无关；其余键来自 `getTimezoneOffset()`、`zh-CN` 长时区名、`resolvedOptions()` 的 `timeZone`/`locale`/`calendar` 与 numberingSystem 下的 `0`。

尚无完整设备采集器、覆盖所有类型的 `safeStringify` 替代、所有字段及采集异常分支、JS 随机值 36 进制渲染的完整 Python 复刻、所有入口和并发/超时/存储恢复逻辑、真实响应解析和票据生命周期。探针的字段覆盖比对已无缺口：`missing` 与 `extra` 均为空，`1` 由调用方通过 `uuid_seed` 提供（生成与存储路径复用已有实现），`40`、`48`、`73`、`74` 需要调用方提供宿主页面数据。另修正一处缺陷：字段 `9`（字体检测）曾被无条件输出，但该版 SDK 实际从不产出它，现改为仅在调用方显式要求时输出。字段覆盖虽已齐备，但**33 个字段是按观察到的常量实现，并非还原出的派生公式**：它们不随任何已测环境变化，若真实设备上出现不同取值，这些常量即为错误，必须改为实际推导。上述文件没有接入代理；目前不能称为完整的原样复刻。


对于最小的本地模拟 HTTP 200 响应 `{"data":{"resp":{"ret":0}}}`，原版 V2 回调 `ret=0`、空设备票据和空错误信息；`observed_empty_v2_success` 仅复刻这一精确形状，其他成功响应继续标记为未还原。该模拟未生成服务端签发的票据，也不代表设备注册成功。

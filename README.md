# AALTS TTS Studio

给在线听力工具 **[AALTS](https://creativelearn.netlify.app/app/aalts/)** 配的本地高音质 TTS 工坊：
一个只用 Python 标准库写成的本地 HTTP 服务，把「能调速 / 调音 / 控停顿 / 分角色 / 可导出」的神经语音，
接进任何用浏览器 `speechSynthesis` 朗读的网页——**AALTS 一行源码都不用改**。


```
浏览器（AALTS / 控制台）  ──HTTP──►  server.py  ──►  edge 引擎：edge-tts（微软 Edge 在线神经语音）
      ▲                                   │
      └──── bridge.js（speechSynthesis 垫片）└──►  sapi 引擎：Windows SAPI5
                                                   （可调 NaturalVoiceSAPIAdapter 的自然语音）
```

---

## 1. 为什么选这两个项目

调研了 20+ 个开源 TTS（Kokoro / CosyVoice / IndexTTS / GPT-SoVITS / F5-TTS / OmniVoice / Piper…），结论很明确：

| 方案 | 中英音质 | 语速 | 音调 | 停顿 | 部署成本 | 许可 |
|---|---|---|---|---|---|---|
| **edge-tts**（本方案主引擎） | 微软神经语音，最好 | ✅ `rate` | ✅ `pitch`（Hz/半音） | 分段拼装 | 一行 pip，0 GPU | GPL-3.0 代码 / 无本地权重 |
| **SAPI5 + NaturalVoiceSAPIAdapter**（本方案副引擎） | 同款 Azure/Edge 自然语音 | ✅ prosody rate | ❌ 自然语音忽略 pitch | 分段拼装 | 免装（你机器上已有） | Windows 组件 |
| Kokoro-82M | 英文好/中文一般 | ✅ | ❌ | ❌ | 960MB（含 torch） | Apache-2.0 |
| CosyVoice 2/3 | 中文第一梯队 | 指令控制 | 指令控制 | ❌ 开源权重无 SSML | 6–8GB 显存 | Apache-2.0 |
| GPT-SoVITS | 中文韵律好 | ✅ | ❌ | 自定义标记 | 4–8GB 显存 + 微调 | MIT |
| IndexTTS-2.5 | 中文强 | ✅ | ❌ | ❌ | 6GB 显存 | bilibili 自定义 |
| OmniVoice | 646 语种 | ✅ | 指令 | ❌ | vLLM | 权重 CC-BY-NC（商用风险） |

**判断依据**：AALTS 是**浏览器里的听力训练工具**，要求是「点一下就出声、能调速、能控停顿、能导出成品音频」，
而不是做声音克隆或情感演绎。本地大模型（CosyVoice/IndexTTS）要 GPU、要 5–10 秒预热、要维护 Python 环境，
对「给学生练听力」这个场景是负收益。**edge-tts 的音质就是 Edge 朗读的音质**（Yunyang/Xiaoxiao/Christopher/Ava），
单句 1.5–2.5 秒出音频，参数直接在合成阶段生效，且天然中英双语。

`NaturalVoiceSAPIAdapter` 的本质是**把 Edge/Azure 自然语音桥接成 SAPI5 引擎**（用的还是同一批云端语音，
本地 Narrator 语音也可用）。所以它和 edge-tts 是同一音源的两条通道：前者服务桌面软件（朗读女、各类 SAPI 程序），
后者服务浏览器。本方案两个都接，谁可用用谁，语音列表合并展示。

> ⚠️ 商用提醒：edge-tts 走的是微软未公开的朗读端点，个人自用没问题，**商用属于灰色地带**，随时可能失效。
> 真商用请换 Azure 正式订阅（NaturalVoiceSAPIAdapter 支持填 Azure key）或本地 Apache-2.0 模型（CosyVoice / Kokoro / Qwen3-TTS）。

---

## 2. 启动

```bat
:: 双击 start.bat 即可（会自动检查并安装 edge-tts / pywin32）
python server.py                 :: 默认 http://127.0.0.1:8765
python server.py --port 9000     :: 换端口
python server.py --no-browser    :: 不自动开浏览器
```

启动日志会列出两个引擎的状态。打开 <http://127.0.0.1:8765/> 就是**控制台**：

- 左：听力稿（中英混排自动分句，可逐句试听）+ 快捷编辑工具条（插入角色 / 停顿）
- 右：角色朗读开关与 8 角色语音定制、引擎/音色（Edge 315 个 + SAPI 27 个）、语速 0.5–2×、音调 ±6 半音、音量、句间停顿 0–10000ms
- 播放：整篇顺序播放，句间按设定插入精确停顿，角色段落自动换声
- 导出：**WAV**（浏览器内离线混音，含停顿）、**ZIP**（逐句音频 + `plan.json` 时间轴 + `subtitles.srt` + 原稿）、**SRT**

---

## 3. 接进 AALTS（三选一，都不改原站代码）

### 方式 A：书签脚本（最快，推荐日常用）
1. 启动 `server.py`；
2. 浏览器新建书签，名称随便，**网址**填：
   ```
   javascript:(function(){var s=document.createElement('script');s.src='http://127.0.0.1:8765/bridge.js?'+Date.now();document.body.appendChild(s);})();
   ```
   （控制台里点「复制书签代码」可直接拿到）
3. 打开 <https://creativelearn.netlify.app/app/aalts/>，点一下这个书签 → 右下角出现「AALTS TTS 桥」面板即成功。

### 方式 B：改一行源码（最稳，推荐自己部署时用）
在 AALTS 的 HTML `<head>` 里加：
```html
<script src="http://127.0.0.1:8765/bridge.js"></script>
```
`https` 页面加载 `http://127.0.0.1` 脚本**不会被混合内容拦掉**（浏览器把 loopback 视为安全上下文），
但要注意：**用户本机必须跑着 server.py**，否则脚本加载失败时不影响原页面（原生朗读照常）。

### 方式 C：永久生效
自己部署 AALTS（`carfox163/creativelearner` 仓库）时，把同一行 `<script>` 写进 `app/aalts/index.html` 的 `<head>`，
以后打开就自带 TTS 通道，不用点书签。给同学用则不建议——他们本机没有 `server.py`，脚本会静默失败（原生朗读照常可用）。

### 注入后 AALTS 的行为
- 音色下拉里会出现 `Yunyang / Xiaoxiao / Christopher / Ava…`（名字带 `Online (Natural)`），AALTS 原有的「按角色自动匹配」正则直接命中，男声/女声分配不变；
- AALTS 的「语速」滑杆 → 传给合成引擎（真正的变速，不是播放拉伸）；
- AALTS 给男声/女声设的 0.92 / 1.1 音高比 → 换算成 ±1.5 半音传给引擎；
- 「暂停/继续/停止/单句重听/精听两遍/听写 10 秒间隔」全部保持原来的逻辑，只是换了发声器；
- 第一次播放会自动**后台预热全篇**，之后句间基本零等待；桥不可用则静默回退浏览器原生语音。

---

## 4. 录音稿标记（AALTS 导出的 txt 可直接粘）

AALTS「导出录音稿」得到的 txt 里带标记，控制台会全部解析，**不会念出来**：

| 标记 | 处理 |
|---|---|
| `[停顿3秒]` `[停顿500毫秒]` `[停顿1.5秒]` `[停顿2分钟]` | 该句读完后的静音时长，**优先于**面板的「句间停顿」 |
| `[男]` `[女]` | 角色切换（也认 `[男声]` `[male]` `[female]`） |
| `[男1]` `[女1]` `[男2]` `[女2]` `[男3]` `[女3]` | 8 角色扩展，每个角色可单独指定语音（见下） |
| 开头 `CreativeLearner · AALTS`、`难度：`、`说明：`、`生成时间：` | 元信息整行丢弃（「说明」那行本身带着 `[男]`/`[停顿N秒]` 字样，不剔除会被误当正文） |

角色作用域：遇到**空行**或 `Section / Questions / Passage / News Report / Long Conversation / Directions` 标题就复位，避免长对话之后的 Passage 一直用女声。

### 4.1 角色朗读（8 个角色，勾选即用）

右栏「③ 音色与参数」顶部有 **☑ 角色朗读** 开关：

- **勾选**（默认）：8 个角色各自按定制音色配音，句子按自身语种自动选中/英文音色
- **取消**：所有标记只做剥离，统一用面板选中的那个音色

点「**定制角色语音…**」打开弹窗，每行一个角色，可分别指定 **中文音色** 和 **英文音色**，还能点「中 / 英」直接试听。默认值：

| 角色 | 中文 | 英文 |
|---|---|---|
| 男 | Yunyang (zh-CN) | Christopher (en-US) |
| 女 | Xiaoxiao (zh-CN) | Emma (en-US) |
| 男1 | Yunjian (zh-CN) | Eric (en-US) |
| 女1 | Xiaoyi (zh-CN) | Ava (en-US) |
| 男2 | Yunxi (zh-CN) | Guy (en-US) |
| 女2 | HsiaoChen (zh-TW) | Jenny (en-US) |
| 男3 | Yunxia (zh-CN) | BrianMultilingual (en-US) |
| 女3 | HsiaoYu (zh-TW) | AvaMultilingual (en-US) |

8 个角色的中/英文音色**互不重复**（已单测校验），定制结果存 localStorage，换机器要重新配。点「恢复推荐默认」可一键还原。

### 4.2 快捷编辑区

听力稿下方有一条工具条，点一下就在**光标处**插入标记（有选区则替换选区），插完立即刷新分句预览：

- 插入角色：`[男] [女] [男1] [女1] [男2] [女2] [男3] [女3]`
- 插入停顿：`1s 2s 3s 5s 10s 15s` + 自定义秒数（支持 1.5 这类小数）

AALTS 页面内的注入面板只做「不读标记」——标记被剥离后再合成，停顿仍由 AALTS 自己的流程控制。

语音下拉只保留 **中文 / 英文 / multilingual** 三类（342 → 91），其余语种（西语、阿语、法语…）不列出。

## 5. HTTP 接口（可给别的工具用）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 引擎与缓存状态 |
| GET | `/voices` | 全部语音（`edge:*` / `sapi:*`），含 `lang / gender / online / pitch(是否支持变调)` |
| GET/POST | `/tts` | `{text, voice, rate, pitch, volume}` → `audio/mpeg` 或 `audio/wav`；`?download=1&filename=x` 直接下载 |
| POST | `/export/zip` | `{name, voice, rate, pitch, gapMs, segments:[{text,pauseAfter}]}` → zip（逐句音频 + 时间轴 + SRT） |
| GET | `/bridge.js` | speechSynthesis 垫片 |
| GET | `/` | 控制台 |

`rate` 传倍率（1.0 = 原速），`pitch` 传**半音**（+2 = 高两个半音），`volume` 传 0–1。
`/tts` 也可以直接 GET，方便朗读女之类的老工具或 `<audio src>` 直接引用：
```
http://127.0.0.1:8765/tts?text=你好&voice=edge:zh-CN-YunyangNeural&rate=0.9&pitch=-1
```

缓存：按 `文本+音色+语速+音调` 做 sha1，内存 + 磁盘二级缓存（`cache/` 目录），重播/导出基本 0 延迟。

---

## 6. 已知限制（实测结论，别再踩）

1. **SAPI 的变调无效**：`NaturalVoiceSAPIAdapter` 的自然语音会忽略 SSML `<prosody pitch>`（实测 +20% 与 0 输出字节完全一致）。要变调请用 Edge 引擎。
2. **SAPI 的 `<break>` 也无效**（实测 2000ms 停顿没进音频）。所以停顿统一在**拼装层**做：播放时用 Web Audio 定时插入，导出时用 `OfflineAudioContext`（浏览器）/ `wave` 拼接（服务端 SAPI）。
3. **SAPI 首次调用慢**：适配器首个请求要约 7 秒（建云端会话），之后正常；本地语音（Huihui）0.17 秒。
4. **Edge 单句 1.5–2.5 秒**（国内网络往返）。所以有预热；不预热直接连播，句间会有明显空档。
5. **导出绝不能「先建文件、后渲染」**（踩过）：一度改用 File System Access API 在点击瞬间弹保存框、渲染完再写盘，想绕过手势过期；但 Edge 在用户确认的那一刻就会建出一个 **0 字节文件**，而渲染要 10–40 秒，用户此时打开必然是「文件损坏/无法播放」，中途出错还会留下永久坏文件。实测 `a.click()` 在合成几十秒后**依然有效**（同源 blob 下载不强制新鲜手势，之前误判是因为 Edge 默认下载目录是桌面、而我去 Downloads 里找）。现已改回「渲染完 → 一次性下载」，磁盘上不会再出现中间态文件。
6. **导出采样率取 24 kHz**：Edge 音源本身就是 24 kHz，用 48 kHz 解码再写盘只会白胖一倍体积（5 分钟音频可差 14 MB）。`exportCtx()` 专用于导出解码。
7. PowerShell 的 `Add-Type` 在本机被安全策略拦（SAPI 走 PowerShell 的方案因此放弃，改用 pywin32 COM）。
8. edge-tts 7.x 已移除任意 SSML 支持（服务端只接受它自己生成的 voice+prosody 结构），`<break>` 得自己拼。
9. **浏览器工具点击不生效时**：标签页没在前台时第一次 `dom_cua_click` 常常不触发，先 `tab_focus`，必要时改按坐标点。

### 自检工具

`GET /static/selftest.html`：在浏览器里跑完整的「合成 → 解码 → 离线混音 → encodeWav」链路，回读头部字段、校验 RIFF/data 大小、测峰值电平，并把结果 POST 到 `/debug/save` 落盘到 `debug/`（可直接用 Python `wave` / ffprobe 复验）。导出「播放不了」时先跑它，能立刻区分是编码问题还是下载写入问题。

---

## 7. 目录结构

```
AALTS-TTS-Studio/
├─ server.py                  本地服务（引擎 / 缓存 / HTTP / 导出打包）
├─ start.bat                  一键启动（自动补依赖）
├─ static/
│  ├─ index.html              控制台（角色 / 调速 / 调音 / 停顿 / 播放 / 导出）
│  ├─ aalts-bridge.js         speechSynthesis 垫片 + 悬浮面板 + WAV/ZIP 导出
│  ├─ bookmarklet.js          书签脚本源码
│  ├─ selftest.html           导出链路自检页（判断「播放不了」用）
│  └─ creativelearner-logo.jpeg  左上角品牌 logo（与 AALTS 一致，可点开研学空间）
└─ cache/                     合成缓存（可随时清空）
```

---

## 8. 常见问题

**面板显示「桥未启动」**：`server.py` 没跑，或端口不是 8765（改端口后要在页面里设 `window.AALTS_TTS_BASE="http://127.0.0.1:9000"` 再注入）。

**声音是浏览器原生音色**：说明走了回退路径。看面板状态提示，多数是 edge-tts 没装：`python -m pip install edge-tts`。

**导出的 WAV 没有声音/时长不对**：检查浏览器是否允许 Web Audio 自动播放；Edge 首次需在页面上有一次点击（AALTS 的播放按钮本身就是点击）。

**想给别的软件（朗读女等）用**：它们走 SAPI 通道，直接用 `NaturalVoiceSAPIAdapter` 即可，本服务不参与；本服务的价值在浏览器端和批量导出。

---

## 9. 云端部署（Render 免费档，给 Netlify 门面调用）

本地版依赖 Windows SAPI；云端（Linux）只有 **Edge 引擎**可用，SAPI 会自动降级为不可用。后端已适配云端：自动读平台注入的 `PORT`、绑定 `0.0.0.0`、固定端口不跳号、缓存/调试目录回退系统临时目录。

### 部署步骤（Render 网页）
1. 登录 <https://dashboard.render.com/> → **New Web Service**；
2. 连接 GitHub 账号，选仓库 `carfox163/aalts-tts-studio`（公开仓库）；
3. Render 自动识别 Python：`Build Command` = `pip install -r requirements.txt`，`Start Command` = `python server.py --no-browser`（仓库内 `render.yaml` 已声明，可自动填入）；
4. 计算方案选 **Free**（0.1 CPU / 512MB，750 实例小时/月，无需信用卡）；
5. 部署完成得到公网地址 `https://<service>.onrender.com`。

### 免费档限制（实测口径）
- **15 分钟无流量休眠**，下次请求冷启动约 1 分钟；
- **临时文件系统**：重启/重部署后本地缓存丢失（不影响合成，只是首次重新合成）；
- 单实例、无持久磁盘、无 SSH；出站带宽 100GB/月、构建 500 分钟/月；
- 服务主动发起外部 API 调用流量过高可能被暂停；
- 云端无 SAPI，音色下拉只列 Edge 语音（约 315 个）。

### 环境变量（一般无需手填）
| 变量 | 作用 | 默认 |
|---|---|---|
| `PORT` | 平台注入，服务绑定该端口 | Render 自动 |
| `AALTS_TTS_CACHE` | 缓存目录，不可写时回退临时目录 | `cache/` |
| `AALTS_TTS_DEBUG` | 调试落盘目录 | `debug/` |

### 对接 Netlify 门面
前端脚本（`tts-studio.js`）通过 `window.AALTS_TTS_BASE` 覆盖后端地址；把门面里的本地 `127.0.0.1:8765` 指向云端 `.onrender.com` 即可，本地服务保留兜底。

---

## 9. 云端部署（在线可用，不用开电脑）

已部署：**https://aalts-tts-studio.app.workbuddy.host/?sharecode=XMLV46MOHT**

云端版就是把同一个 `server.py` 塞进 Linux 容器跑，**代码零分支**，靠环境变量切换行为：

| 环境变量 | 作用 |
|---|---|
| `PORT` | 平台注入。一旦存在 → 自动 `bind 0.0.0.0`、端口**严格不跳号**（跳号会被反向代理打 502） |
| `AALTS_TTS_HOST` | 手动指定监听地址（覆盖上面的自动判断） |
| `AALTS_TTS_CACHE` | 缓存目录。不可写时自动退到 `/tmp/aalts-tts/cache` |
| `AALTS_TTS_DEBUG` | 诊断落盘目录，同上 |

本地照旧：不设任何变量 → `127.0.0.1:8765`，端口被占自动 +1，还会帮你开浏览器。

**云端与本地唯一实质差别**：Linux 没有 WINE/COM，`sapi` 引擎自动 `ok=false` 并被前端隐藏，只剩 Edge 315 个音色。
NaturalVoiceSAPIAdapter 的 27 个 SAPI 音色只在 Windows 本机可用。

**分享链接的 sharecode 必须逐请求携带**：平台网关要求每个请求带验证券，跨域时浏览器不会自动带 cookie。
`bridge.js` 会从自己的 `src` 里读 `?sharecode=`，再拼到 `/tts`、`/voices`、`/export/zip` 后面，所以注入时这样写：

```html
<script src="https://aalts-tts-studio.app.workbuddy.host/bridge.js?sharecode=XMLV46MOHT"></script>
```

漏了 sharecode，接口会返回一个「链接不完整」的 HTML 页面（不是音频），这是最容易踩的坑。

**Docker 自建**：仓库内有 `Dockerfile` 与 `requirements.txt`（只依赖 `edge-tts`，无 GPU、无系统包），
`docker build -t aalts-tts . && docker run -p 7860:7860 aalts-tts` 即可，Hugging Face Spaces / Render / Fly.io 通用。

**并发导出**：`/export/zip` 改成 4 线程并发预合成（Edge 无锁、SAPI 仍串行），
6 段从 14.3s 降到 3.2s，避免撞反向代理超时。

**云端自检**：`GET /debug/net` → 返回连微软语音服务的 TCP 耗时 + 一次真实合成结果。

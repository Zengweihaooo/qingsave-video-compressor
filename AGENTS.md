# 轻存 · Agent 交接说明

给接手这个仓库的 Agent（Claude Code、Codex 等）看的。先读完这一页，再动代码。

## 这是什么

轻存（QingSave）是用户自己用的本地视频工具，处理 DJI Action / Osmo 360 运动相机素材。三大功能：

1. **压缩**：H.265 批量压缩，按拍摄日期归档到 `MM.DD` 文件夹，命名 `YYYYMMDD_HHMMSS_CMP_001.mp4`，校验通过后才处理原片。
2. **SD 卡导入（macOS 与 Windows）**：插卡自动检测（macOS 用 `diskutil`，Windows 按盘符类型：可移动=卡，固定且非系统盘=目标），严格逐个文件「复制 → 读回校验 → 删卡上原片」，复制到固态硬盘（优先 `/Volumes/Data`，满了换其他固定盘），命名 `YYYYMMDD_HHMMSS_ORG_001.mp4`，SHA-256 读回校验后才删卡上原片。
3. **素材日历与整理**（`/library` 页面）：扫描整块硬盘，识别原片 / 压缩版、时间冲突、重复文件、原片+压缩版并存，给原片加 `_ORG` 后缀（可撤销），日历视图，以及在硬盘根目录生成离线网页 `轻存素材日历.html`。

用户说中文，用语音输入，经常把「轻存」打成「清存 / 清纯」。回复用中文。

## 运行

- 依赖：Python 3.10+（带 tkinter）、FFmpeg 与 ffprobe 在 PATH 里（或放在 `bin/`）、`pip install -r requirements.txt`。
- macOS：`bash 启动-macOS.command`；新电脑可 `bash tools/install-mac-app.sh` 生成 `~/Applications/轻存.app`。
- Windows：双击 `启动-Windows.cmd`（需自己装 Python），或用免安装包：在 Mac 上 `python tools/build-windows.py <下载目录> <输出.zip>` 打包便携 Python 3.13 + FFmpeg + Send2Trash，解压后双击 `启动轻存.cmd`，不需要管理员权限。便携 Python 没有 tkinter，所以 Windows 上的文件选择用 PowerShell 系统对话框，`compressor.py` 里 tkinter 是可选导入。
- 手动：`python web_app.py --port 3912`，浏览器开 `http://127.0.0.1:3912/`，素材日历在 `/library`。
- 用户这台 Mac 的 Dock 里的 `~/Applications/轻存.app` 是原生包装（Mach-O，读取 Info.plist 的 `QingSaveRoot` 指向本仓库），它启动 `web_app.py --no-browser --port 0`。改完 Python 后要退出并重新打开 app 才生效；**重启前先确认没有任务在跑**：`/health` 的 `busy` 为 false，且 `/sd/state` 的 `running` 为 false（POST 需要页面里的 token）。

## 常驻、日志与断点继续

- `launch.py`：后台启动服务（Windows 用 pythonw，无窗口；端口优先 39390），已在运行就只重新打开页面；`--quit` 安全退出。服务把端口和 token 写在 `<数据目录>/instance.json`。关浏览器不影响服务。Windows 包里的「启动轻存 / 重新打开轻存页面 / 退出轻存.cmd」都是调用它。
- 数据目录（`applog.DATA_DIR`）：Windows `%APPDATA%\QingSave`，macOS `~/Library/Application Support/QingSave`。里面有 `logs/YYYY-MM-DD.log`（所有消息）、`logs/events-YYYY-MM.jsonl`（每个压缩 / 导入任务的结果、编码器、大小、耗时）、`queue.json`（压缩队列）、`sd-imports.jsonl`（导入记录）。
- 压缩队列每 1.5 秒存盘。退出（`/quit`）时不取消排队任务，正在压的那个标为 `interrupted`；下次启动全部未完成任务显示为「待继续」，用户点「继续处理」（`/queue/continue`）才开始，已完成的按 `.dji.json` 跳过，被打断的从头压。编码本身不支持从中间续。
- SD 导入断点续拷：复制写到目标盘 `<盘根>/.qingsave/partials/<key>.part`，每 64 MB 记录一次分块 SHA-256（`.json`）。中断后再次导入时先校验已有分块，从第一个不对的分块接着复制；读回时逐块比对。校验不一致才删掉 part，取消 / 拔卡 / 退出都保留。
- 编码器：`/hardware` 启动时试编码检测可用编码器和显卡型号（Windows 用 nvidia-smi），页面显示「自动选择」会用哪个。压缩进度里有 `engine_name/engine_kind/engine_skipped`，显卡没用上会写原因。NVIDIA 路线同时用 `-hwaccel cuda` 解码；完整播放检查仍用 CPU 解码（为了校验严格）。
- `tools/selftest.py` 会把 applog 指到临时目录，不会污染真实日志。

## 验证

```
python tools/selftest.py
```

会在临时目录里造一块假素材盘（各种混乱命名、重复、冲突、坏文件）和一张假 SD 卡，检查所有规则，最后输出「全部通过」。改了 `library.py` 或 `sd_import.py` 必须跑一遍。真实素材只做只读扫描验证。

## 文件

| 文件 | 作用 |
|---|---|
| `web_app.py` | 本机 HTTP 服务（只监听 127.0.0.1，校验 Host 头和 `X-App-Token`），压缩队列，路由 `/sd/*`、`/library/*` |
| `compressor.py` | FFmpeg 调用、码率规则（`encoding_args`、`QUALITY`）、校验、删除原片 |
| `sd_import.py` | SD 卡检测（`diskutil`）、分盘计划、复制+读回校验、损坏视频处理 |
| `library.py` | 素材库扫描：日期识别、原片判断、冲突检测、`_ORG` 改名与撤销、导出网页 |
| `界面.html` | 压缩主界面：顶部硬盘空间条，左侧「① 选择视频 / ② 处理队列 / 运行记录」标签页，右侧设置（用途预设 → 画质 → 保存与原片 → 预计效果，其余收进「更多设置」），桌面上整页一屏、各栏自己滚动；SD 卡导入是弹窗 |
| `space.py` | 硬盘空间：开始前（现在 − 已完成的变化）/ 现在 / 队列完成后 / 再加入所选后；按编码器同样的目标码率估算成品大小，再用 events 日志里 `output_size / raw_estimate` 的中位数校正。回收站模式要清空回收站才腾出空间，单独显示 |
| `素材日历.html` | 素材日历页面；在轻存里是实时模式，导出到硬盘根目录时是内嵌数据的静态模式（`/*__MODE__*/` 占位符） |
| `osv_pipeline.py`、`dji_studio_export.py`、`spherical.py` | OSV 全景拼接（实验） |
| `tools/selftest.py` | 端到端自测 |

## 规则（不要破坏）

- **删除前必须校验**：压缩删原片要求完整解码 + SHA-256；SD 卡删原片要求复制时算的 SHA-256 与绕过缓存读回的一致，并且 FFprobe 能读出视频。
- **坏视频不自动删**：读不出的视频把同名 LRF 存到固态硬盘（`<名字>_LRF.mp4`），等用户在页面确认后才清卡。用户倾向保留一份损坏原片以后修复（untrunc）。
- **导入去重**：`~/Library/Application Support/QingSave/sd-imports.jsonl` 按「卡内相对路径 + 大小 + 修改时间」识别，不要再加卷 UUID（有的卡每次插入 UUID 都变，曾导致重复复制）。
- **改名可撤销**：`library.mark_originals` 每次改名写 `<根目录>/.qingsave/rename-log.jsonl`，同时更新 `*.dji.json` 压缩记录里的 `source`，`undo_last_mark` 反向恢复。
- **路径一律用相对根目录**：同一块盘在 Windows（`H:\`）和 macOS（`/Volumes/...`）上结果一致；`.dji.json` 里的绝对路径是压缩时那台机器的，只按文件名匹配。
- **平台**：所有模块在 Windows 便携 Python（无 tkinter）下必须能 import。不要在模块顶层用平台专属库；Linux 上 SD 面板隐藏（`SUPPORTED=False`）。
- **编号一路沿用**：相机 `CAM_…_0002_D` → 导入 `…_ORG_002` → 压缩 `…_CMP_002`。`compressor.clip_number` 先认 `_ORG_/_CMP_` 编号和相机计数器，`output_sequence` 再退回「文件名末尾数字」，都没有才用页面起始序号。导入同名时改用下一个空号。
- **压缩同名先比哈希**（`web_app.resolve_clash`）：目标已存在 → 原片 SHA-256 与那份压缩记录一致就当作已压缩，走 `recycle` 完整核对后按删除设置处理原片（保留模式只标记）；不一致就改名 `-2` 正常压缩。同一批 / 队列里两份原片同名 → 等前一份处理完，哈希一致就删这份重复的（彻底删除模式才永久删，否则进回收站），不一致改名 `-2`。核对失败一律不删任何文件。
- **一个接一个**：SD 导入严格逐个文件（复制一个、校验一个、删一个），不要改回多张卡并行复制。压缩后来按用户新要求改为可设置的流水线（见下文「GPU 检查与压缩流水线」），每个文件仍是压缩 → 校验 → 删除原片。
- **码率**：Apple VideoToolbox 保持按目标码率（实测它的 `-q:v` 没有优势）；CPU 用 x265 CRF 28/25/22，NVIDIA 用 CQ 30/27/24 + lookahead + AQ，两者都以档位码率 1.5 倍为峰值上限；NVIDIA 参数被驱动拒绝时退回普通 VBR。

## 素材库识别规则（library.py）

- 拍摄时间优先级：文件名里的日期时间（`CAM_20261015160907_…`、`20261015_160907_…`、`2026-01-13_23-24-57`）> 文件名里的日期 > 文件夹日期 > 视频元数据 `creation_time` > 文件修改时间（会标注「推断」）。
- 文件夹：`2025` / `2025年` / `25年`（年），`2025.10` / `2025年10月` / `2026.08Done`（月），`2025年10月21日 xx` / `2025-10-21 xx` / `20251021`（日），`12.5 第一次见 rebelo` / `10月21日` / `03.14-学校`（月.日，年份从上级文件夹继承，没有就按文件时间推断），`21日`（在月文件夹里）。日期后面的文字是当天描述。
- 原片 / 压缩版：文件名带 `CMP` / `compressed` → 压缩版；带 `ORG` / `original` → 已标记原片；`_LRF` → 代理；出现在 `.dji.json` 的 output → 压缩版；否则按每像素每帧码率（HEVC ≥0.20 / H.264 ≥0.23 为原片，≤0.18 / ≤0.20 为压缩过），OSV 一律原片。
- 冲突：(a) 同一秒开始，或时间段重叠超过 2 秒（相机分段首尾相接不算）；(b) 大小相同且开头/中间/结尾各 1 MB 的哈希相同（页面可点「完整校验」读全文件）；(c) 压缩记录配对，或同一拍摄时间 + 时长一致的原片/压缩版。
- 缓存：`<根目录>/.qingsave/library-cache.json`，按「相对路径|大小|mtime_ns」缓存 FFprobe 结果。

## 当前状态与待办

- 用户 24–26 年的素材盘接在另一台电脑（很可能是 Windows + RTX 3080）上，还没在真实大盘上扫过。接手后：在那台电脑拉代码 → 跑 `tools/selftest.py` → 打开轻存 `/library` 扫那块盘 → 把扫描摘要和可疑项告诉用户，**改名前让用户在页面上确认**。
- NVIDIA 新参数（cq / AQ / lookahead）还没在 3080 上实测；压一段后看日志是否显示「画质值 27」。
- 可选后续：坏视频修复（untrunc，需同相机好文件做参照）。

## 临时桌面存储
- temp_storage.py：空间不足时暂存桌面 QingSave-Temporary，后台每 30 秒尝试 SHA-256 校验移回；temporary-storage.json 持久化待移回记录。移回前保留原片。两个位置均不足时等待空间。
- 队列保存 return_path/temporary_storage；UI 可关闭新任务的临时存储。压缩与移回通过 IO_LOCK 串行；暂存成品在移回前不加入快速删除列表。

## 前端约定
- 两个页面共用一套设计变量（`:root` 里的 `--bg/--panel/--ink/--accent…`），跟随系统深色模式；图标是内联 SVG 线条（`ICON` 表 + `data-i` 属性），不要再用 ◈ ▤ 这类字符。
- 列表按 id 增量更新（`taskRows` / `selRows` / `driveCards`），不要整列表 `replaceChildren`——那会让悬停、下拉框和动画每次轮询都重置。
- 成功提示用 `toast()`，`#error` 只放错误。轮询在页面隐藏时放慢。全局 `[hidden]{display:none!important}`，因为 `button` 设了 `display:inline-flex`。
- 快捷键：⌘/Ctrl+O 选择视频，⌘/Ctrl+Enter 开始，Esc 关闭 SD 弹窗。

## 空间显示
- `/space`（POST `{selection:[{source,video,audio}], delete_mode}`）：每次最多花 2.5 秒跑 ffprobe，没估完的显示「估算中」，结果按「路径+大小+mtime」缓存。任务的 `estimated_size` / `raw_estimate` 存进 queue.json，完成时写进 events，供以后校正。
- SD 弹窗用 `/sd/plan` 已有的 free/total/size/planned 画「卡上可用 → 导入后」和「目标盘 → 导入后」。

## 时间显示
- processing_time.py：当前阶段按实时进度估算；视频和队列总剩余时间按已完成同档位/编码器的视频大小和实际用时估算，冷启动显示正在估算。
- started_at 是本次运行开始时间，elapsed_seconds 累计尝试用时，attempt_seconds 本次完整处理用时；后两项随 queue.json 持久化。旧任务从 events 日志恢复用时。等待移回空间不计入压缩预计时间。

## 用户最新要求：GPU 检查与压缩流水线
- 用户明确选择 CPU 或 GPU，不强制 GPU 后再 CPU 复核；GPU 检查失败保留原片并报错。GPU 检查在 macOS 用 VideoToolbox 解码、其他平台用 CUDA；若硬件解码器根本无法启动（如 Mac 上没有 CUDA），改用 CPU 严格检查而不是判失败（曾因此在 Mac 上白压了 17 个文件）。删除前按匹配记录 verification_mode 复核，不悄悄切换 CPU。
- 新要求覆盖此前压缩必须逐个的偏好：压缩调度支持 1–4 个文件流水线，最多 3 路编码、2 路检查。默认三路文件、一编码、一检查、GPU 检查；SD 导入仍逐个。pipeline_runtime.py 管理编码/检查并发和单路哈希，pipeline-settings.json 保存设置。
- active_owners 按任务 ID 管理取消/停止，重复原片不同时处理；temp_storage 按盘预留空间，防止并行超额占用。
- Windows 三个 CMD 入口和 launch.py 子进程均使用 -X utf8；web_app.py 也对重定向输出设置 UTF-8。

## 原编号保留
- 用户要求：原文件末尾是 002，压缩后仍是 002。output_sequence 先用 clip_number（`_ORG_002`、相机 `CAM_…_0002_D`），再保留末尾独立数字及前导零；都没有才按起始序号/位数生成。日期时间本身不当作序号。预览和压缩命名统一调用 output_name，批次同名不再拒绝，改为按哈希核对（见上）。

## SSD 便携模式与无人值守任务
- 用户要求离开后完成任务，视频和运行记录不留在电脑。D: Data 与 F: Weihao 是同一块 Realtek RTL9210 外接 USB SSD 的两个分区；C: 是内置 SanDisk。
- app/.portable-data 启用便携模式，applog.DATA_DIR 位于 F:/轻存-Windows/QingSave-data，拖入暂存与备用视频区也位于 SSD；禁止退回 C 盘。Windows 默认库位置按盘符检测。
- maintenance/setup-and-finish.py 在 SSD 后台继续队列并检查最终状态，mission-status.json 记录结果；系统保持唤醒但显示器可关闭。所有未完成任务改为原片目录输出，检查方式和删除选择保持用户设置。
- 本次电脑工作文件迁到 maintenance/computer-files-backup；只在复制和哈希校验通过后清理原本机目录。不要把历史记录中的 C 路径误认为仍有文件。


## 失败原因与 LRF 命名
- 队列失败不再只写「请查看日志」：`compressor.explain` 把 moov atom not found / Invalid data / 没有视频流翻译成「原片已损坏…原片已保留」；`load_queue` 启动时为旧的笼统失败项探测原片补上原因。
- 相机代理 `…_ORG_006_LRF.mp4` 压缩后命名 `…_CMP_006_LRF.mp4`（`output_name` 保留 `_LRF`），不再和主片撞名变成 `CMP_006-2`。之前已生成的 `-2` 文件不改名。

## 原片默认删除
- 用户要求默认删除原片：「压缩并校验通过后，原片」默认「彻底删除」，选择通过 `/preferences` 存进数据目录 `preferences.json`，下次打开沿用（Dock app 每次端口不同，localStorage 记不住，所以存服务端）。删除仍要先通过完整校验，开始前仍弹确认。

## 实时速率
- 界面.html 的 `rate()` / `speedText()` 在前端按两次轮询之间的差值算平滑速率，不需要服务端存速度：压缩和完整检查显示「N× 实时」（视频秒/真实秒），读原片哈希、校验、移回、SD 导入显示 MB/s。位置：「当前」进度行、并行时每路阶段行、桌面暂存移回行、SD 弹窗每张卡。
- `temp_storage._return_one` 移回时临时写 `phase/bytes_done/bytes_total`（不存盘，结束后清掉）供速率显示。

## 拉取更新
- 仓库已改为公开（用户认为代码不涉及隐私；提交前别把 token、个人路径写进去）。右上角「拉取更新」→ `POST /update` → `updater.run()`：有 `.git` 且装了 git 时 `git fetch` + `merge --ff-only`（本地有没推送的改动会拒绝，不会覆盖）；便携 Windows 包没有 `.git`，就下载 GitHub zip，只覆盖根目录程序文件和 `vendor/`、`tools/`，旧文件备份在 `.update-backup/`，版本号写在 `.version`。`bin/`、`runtime/`、数据目录不动。
- 更新后先对所有 `*.py` 做语法检查，失败就回滚（git 用 `reset --keep`，zip 用备份）。有压缩 / 导入 / 素材库任务在跑时拒绝更新。成功后服务 `shutdown()`（队列存盘），主线程退出循环后 `updater.relaunch` 用同样参数和**同一端口**重启（POSIX 用 `os.execv` 保持 pid，Dock app 不会掉线；Windows 起新的无窗口进程）。页面轮询 `/health` 后自动刷新。新增模块文件要放在仓库根目录，zip 方式才会带上。

## ORG / CMP 文件夹分离
- 同一天使用相邻的日期文件夹：`11.13_ORG` 存原片、原始 `.LRF` 和原片恢复用的 `_LRF.mp4`；`11.13_CMP` 存压缩版（包括已压缩的 `_CMP_…_LRF.mp4`）。保留日期后的描述。
- `folder_tags.py` 自动把混放的已识别文件分开，随视频移动 `.dji.json` 和 AppleDouble，同步压缩记录路径；未知文件保留原位，重名跳过，绝不覆盖或删除视频。日志仍在 `.qingsave/folder-tags-log.jsonl`，支持撤销和旧版改名日志。
- `find_storage_dir(..., tag='CMP')` / SD 导入固定目标类型，不能再把 ORG 和 CMP 当成可互换输出。压缩选原目录时写到同日期 `_CMP`；非日期目录写入 `CMP` 子目录。
- 自动整理仍遵守 `folder_tags` 设置，每 60 秒空闲时执行；忙碌、未完成队列或待移回文件涉及的文件夹跳过。移动后队列历史路径同步更新，SD 导入历史由 `_current_path` 兼容旧路径。

## 时间校准（工具菜单）
- 右上角「工具 → 时间校准…」（不常用，所以放二级菜单）。`retime.py` + `POST /retime`（plan / apply / undo / last）。选一个文件夹，两种方式：对照一个时刻（某段视频播放到 mm:ss 时的真实时间）或按时区 / 固定时长平移。文件夹里所有文件名带时间的视频平移同样的量，间隔不变。
- 一起改：文件名里的时间（可选加 `_APPROX` 表示推算）、MP4 头里 mvhd/tkhd/mdhd 的时间（原位改写固定长度字段，按电脑本地时区换算成 UTC，画面声音不动）、mtime、`<视频>.dji.json` 记录；全部落在同一天时日期文件夹（`02.06_ORG` → `10.30_ORG`）跟着改名。
- 每个旧值先写进 `<根>/.qingsave/retime-log.jsonl`（按 batch）再改，撤销逐字节恢复；用过的根目录记在数据目录 `retime-roots.json`，供「撤销上一次」查找。处理中 / 队列还要用的文件夹拒绝。
- 压缩带 `APPROX` 的原片，成品保留标记：`…_APPROX_CMP_001.mp4`（`compressor.output_name`）。
- 2026-11 已手动校准 Data 盘 `02.06_ORG` → `10.30_ORG`（Osmo Action 3 记成 2022-02-06；003 播放 15:01 = 2026-10-30 11:53:39），记录在 batch `manual-20261106`。

## SD 导入：带 LRF / 只复制
- 用户可能要用大疆官方软件导出实况照片，LRF 可能用得上（官方软件是否接受改名后的 LRF 未验证）。SD 弹窗两个勾选：「LRF 也一起存到固态硬盘」（`preferences.json` 的 `sd_keep_lrf` 记住）→ 存成视频旁同名 `<…_ORG_001>.LRF`，读回校验，发生在删卡之前；「只复制」（不记住）→ 卡上文件全部保留，默认仍是校验后删卡上原片和代理。
- `/sd/plan` 收 `keep_lrf`（空间按视频 + LRF 算），`/sd/start` 收 `keep_lrf`、`keep_card`。只复制过的卡下次按普通方式导入，状态是「上次已复制」：核对一致后才清卡，不重复拷；`_current_path` 兼容日期文件夹后来加 / 去 `_ORG`、`_CMP`。损坏视频仍走原流程（`<名字>_LRF.mp4`，等用户确认）。

## 视频修复（工具菜单）
- `video_repair.py`：工具 → 视频修复，支持 MP4 / MOV 的只读诊断。若完整尾部 moov 仍在、mdat 长度偏短，在独立副本中纠正长度；不重新编码，不写原片。真正缺失 moov 的文件会明确提示不支持，可另用同相机参考片尝试 untrunc。
- 副本独占创建、复制时 SHA-256 + 读回校验，FFmpeg 完整检查主视频和所有音轨，并核对索引帧数。只有零错误且帧数一致才记为 `verified_playable`；报错的副本带 `_PARTIAL`，所有状态均保留原片。能播放不证明拍摄本身完整，不接入自动删原片规则。素材日历单独标记修复副本，不作为原片/压缩版完整配对的依据。空 mdat 明确为不可恢复媒体，不把缩略图当成原片。
- 结果、`.repair.json`、解码日志、批次报告放在用户选择的独立文件夹；取消清理未完成的副本，不碰原片。修复期间拒绝并发压缩、导入、整理、更新和删除操作。关闭弹窗不停止任务，再次打开可继续看状态；重启后从 `repair-last.json` 恢复上次状态，并可查结果文件夹内的批次报告；中断不自动继续。
- 回归：`python tools/test_video_repair.py`；真实媒体仅在明确授权的修复任务中另存副本。


## 上传管理（2026-12）
- `upload_manager.py`：SQLite文件身份、位置历史、源片↔CMP关联、原相机名、验证记录、逐批云端证据和上传事件。数据库在applog.DATA_DIR，不放源码目录；一致副本用SQLite backup API写SSD `.qingsave/upload-management/`。
- `/uploads` + `上传管理.html`：搜索/筛选、只读扫描和SHA256核对、生成不可变待传清单、导出CSV/JSON、人工登记客户端状态与云端详细信息。仅记录观察，不控制百度账号，不删除视频。
- 不把prepare或queued当作上传成功；client_completed仍待云端核对；cloud_verified必须精确数量和字节同时匹配，并保留成员清单、证据来源与时间。人工登记标明user_ui_entry，不宣称自动联网核验或云端哈希。
- 已排队/上传中/暂停/客户端完成的条目不再次生成重复清单；后续失败观察可重试。校验未通过、文件变化、未知CMP或.partial绝不加入待传。
- mounted=false是离线，不是已删除；路径不见保留历史。相同SHA256/用途和路径证据合并身份，用file_redirects保留旧ID；不按相似文件名猜同一原片。
- 历史快照只给文件夹合计、无成员清单时，仅保留证据不硬推逐文件云端状态。批次含元数据时总数/总字节包括验证JSON。原片、CMP与暂存副本是不同物理位置，不把物理副本数当独立录制条数。
- 回归：`python tools/test_upload_manager.py`；真实媒体仅只读扫描与散列。修改入口后必须在原生轻存窗口验证新页面、导出与状态显示，不能只测Python。

- 上传管理录制时间线：video_timeline.py + timeline 表。开始按文件名相机钟面，主视频流时长优先，结束按真实经过时长推算；保留原始时区与依据，时区边界由私有配置提供，DST 重复小时保留待确认。读取后文件不在也不能抹掉时长。/uploads/timeline 只读补全，回归 tools/test_video_timeline.py。local_removals 仅登记已执行且对应云端已核对的清理；后续扫描保留 deleted 与 missing/offline 区别。cloud_inventory 只是已观察目录索引，不能当全部视频已整理。

## 强制保存全部源标签与相机数据

- source_metadata.py 对标准非分片 MP4/MOV/OSV 建立逐字节源元数据包 `<CMP>.source-metadata.zip`：除所选主画面样本及按设置处理的声音样本外，原容器所有字节都保留，包括未知标签、UUID、完整moov、专有数据轨、时间码、缩略轨和扩展标签/AppleDouble/NTFS ADS。OSV 两路鱼眼画面均属于待压缩内容。音频按用户原设置处理。
- 不能把 `-map_metadata 0` 当完整保留。保存前严格定位样本范围，读回逐段SHA和源字节比对；不支持的容器、分片样本、异常边界、标签读取失败一律失败并保留原片，不能降级为漏标签的“成功”。归档保存不是把专有标签都强行重封装到CMP。
- compressor 压缩成功及recycle（包括fast/历史记录）必须有有效元数据包；上传清单与文件夹数量/字节必须计入它。OSV、暂存移回、日期整理和时间校准须携带包，不能把它当临时文件删掉。节省空间计算包括元数据包。历史缺包标明未验证，不能伪称事后补回。
- 规则为强制行为，无关闭开关；用户指定画面/声音的压缩档位保持不变。回归：tools/test_source_metadata.py，包含实际压缩、删除拦截、未知标签、专有轨、暂存移回和校准撤销。
- timeline-rules.json 属于本机数据目录的私有时区配置，不把用户行程硬编码进仓库。型号优先源文件标签，再按用户命名规则。全部本地媒体扫描包含任意素材目录和.partial；备份/应用依赖排除。默认页面只列本地，历史记录另选。缺失结束时间必须显示原因；内嵌创建时间只是观测，不自动提升为已校准拍摄时间。

- 元数据包v2还解析H.264/H.265长度前缀码流，保留SEI、SPS/PPS等非画面NAL；只排除编码图像NAL与指定声音样本。未知图像码流同样失败并保留原片。v1包不满足该证明，不能被当成v2完整保存。

## 独立SQL媒体目录

- media_catalog.py 将逐文件、逐轨道和标签观测物化为类型化表，并提供10个catalog视图。docs/media-catalog.md与tools/query_catalog.py可在没有轻存服务/原片/本聊天的情况下只读检索。SQLite私有数据不入Git。
- 文件名/codec不能证明已经压缩：源、衍生输出、队列报告、已验证记录、仅命名推断分别保存；画面copy与重编码分开，hash检查状态与时间另列。源片的压缩衍生物云端副本不等同源片完整云端副本。
- 码率单位bps：视频流报告、每路声音流报告、容器报告、按容器时长算总文件平均分别记录；缺失不替代、不填0，主视频时长fallback明确是估算。保存实际编码参数与源/输出probe，便于删原片后查规格。
- 观测时间与真实probe捕获时间分离；保留旧probe不能标成新测量。历史path+size+mtime缓存只补无当前副本和未知codec，不作为合并、压缩或删除依据；模糊cache码率仅作raw tag。
- catalog_cloud_artifacts覆盖JSON/ZIP，metadata包可关联云端计数/字节证据；不宣称云端hash。开始时间来源、未校准内嵌观测和推断置信度可直接查。
- CSV导出附带独立的逐文件完整规格表；回归tools/test_media_catalog.py。部署SSD只更新应用代码与管理库快照，保留portable标记、二进制、旧队列和偏好。

## Windows 只读清单
- windows_inventory.py 独立扫描，tools/import_windows_inventory.py 默认只预览，--apply 先调用 Ledger.backup 再在同一事务写入。命令见 docs/media-catalog.md。清单、缓存和备份含私有数据，不进仓库。
- windows-desktop:// 是远端观测，禁止在本机探测、清理或用于上传。只有更新的完整卷扫描可判缺失。catalog_places 的 sd_card 只来自显式卡扫描，历史导入记录不能证明卡上仍有文件。回归用 tools/test_windows_inventory.py。

## 记录同步
- 见 [交换协议与健康检查](docs/catalog-sync.md)。仅同步元数据，绝不发送视频。远端路径仅作观察，不能参与本机文件操作。离线回归用 `python tools/test_catalog_sync.py`。

# 轻存 · QingSave Video Compressor

本地视频批量压缩工具，提供中文网页界面、按拍摄日期扫描与归档、每个任务独立的画质设置，以及 OSV 全景拼接实验功能。素材在本机处理。

## 功能

- 拖拽或选择视频，按天选择素材，双击日期批量加入。
- 视频与音频独立档位，入队时保存参数；支持硬件编码与 CPU 编码。
- 码率控制：NVIDIA 用 VBR + CQ 画质值（含预读与自适应量化），CPU 用 x265 CRF，均以档位码率的 1.5 倍为峰值上限；Apple VideoToolbox 与 Intel QSV 按目标码率。
- 当前视频和整体队列进度，运行中添加任务、取消、重试和清除历史。
- 按 `MM.DD` 归档，时间戳命名，默认 `CMP` 标记。
- 成品校验及完成记录；支持验证后将原片送入回收站或永久删除。建议先用保留原片模式验证自己的素材。
- 已拼接 360° MP4 的全景信息保留；OSV 可经 OpenOSV 拼接后压缩。
- SD 卡导入（macOS）：自动检测可移除卡上的 MP4 / OSV，确认后复制到固态硬盘的 `MM.DD` 文件夹，优先 Data、空间不足自动换盘，命名 `时间_ORG_序号`。每个文件边复制边算 SHA-256，再绕过缓存从 SSD 读回比对、FFprobe 可读后才删除卡上原片；同名 LRF / THM / SCR 代理文件随之删除，无对应视频的保留。记录写入 `~/Library/Application Support/QingSave/sd-imports.jsonl`，中断后重新检测会识别已复制的文件。

- 素材日历与整理（主界面右上角「素材日历与整理」，或 `/library`）：按相对路径扫描整块硬盘，识别年 / 月 / 日文件夹（含「12.5 第一次见 rebelo」这类带描述的），以日历显示每天几点有视频；找出未标记原片并可一键加 `_ORG` 后缀（可撤销），列出同一时间点 / 时间重叠、完全一样的文件、原片与压缩版并存；可在硬盘根目录生成离线网页 `轻存素材日历.html`，以后直接打开即可查看。

## 快速开始

需要 Python 3.10+（含 tkinter）及 FFmpeg / ffprobe。将 FFmpeg 加入 PATH，或在项目 `bin` 目录放置对应平台的可执行文件。

Windows 双击 `启动-Windows.cmd`；macOS 在终端执行 `bash 启动-macOS.command`。也可手动运行：

```sh
python -m venv .venv
# 激活虚拟环境后：
python -m pip install -r requirements.txt
python web_app.py --port 3912
```

按终端显示的本地地址访问。仅用于可信本机环境，请勿通过代理暴露到公网。NVIDIA、Intel、Apple 编码能否启用取决于系统、驱动及 FFmpeg 构建；跨平台硬件组合尚未全部实测。

## OSV 可选依赖

普通 MP4 压缩不需要以下依赖。仓库不包含大型运行时或 DJI 软件。

### OpenOSV（已完成 Windows 实片流程验证）

从 [OpenOSV Releases](https://github.com/Kemerd/OpenOSV/releases) 获取适合平台的运行时。本项目验证版本为 v0.4.2。保留其配套文件，将 `osvtool.exe` 放在 `vendor/openosv/`，或设置环境变量 `QINGSAVE_OSVTOOL` 指向可执行文件。

支持 4K / 6K / 8K 等距柱状全景输出。Windows 临时路径需为英文路径，建议留足拼接中间片空间。OSV 拼接会重新编码，“保留原片质量”并不代表与 OSV 原始数据逐位无损。拼接接缝效果仍需按场景判断。

### DJI Studio（实验适配，尚未通过真实界面端到端验证）

基于 [exodustw/dji-osv2mp4](https://github.com/exodustw/dji-osv2mp4) 的 SikuliX 图像自动化，并非 DJI 官方 CLI 或 MCP。当前仅面向 Windows 英文界面和 25/30 fps；显示缩放或软件界面变更可能导致失败。

需要自行安装 DJI Studio，并准备：

- Java 17 JRE：解压到 `vendor/java/`，下层包含 `bin/java.exe`。
- SikuliX 2.0.5 Windows：`vendor/sikulixide-2.0.5.jar`。
- Jython standalone 2.7.3：`vendor/jython-standalone-2.7.3.jar`。

该路线需要独占 DJI Studio 新窗口。建议优先使用已验证的 OpenOSV 路线，DJI 适配仍需实机验证。

## 验证与限制

OpenOSV 已用 25 fps 的 OSV 实片验证拼接、压缩、全景元数据、完整解码校验及取消清理。DJI Studio 路线仅完成代码适配与依赖检查，不能视为可用性承诺。取消后的文件重试会从头编码，不支持视频内部断点续编码。

仓库不包含私人视频、素材扫描清单、历史任务、运行日志或校验记录。运行生成的 JSON 是防重与删除验证依据，不应随意清理。

## 第三方来源

`vendor/exporter.sikuli` 的脚本及界面模板源自 MIT 许可的 dji-osv2mp4，并做了超时、帧率与退出处理修改，许可见 `vendor/DJI-automation-LICENSE`。
OpenOSV 使用 Apache-2.0 许可，许可见 `vendor/OpenOSV-LICENSE`，其运行时需单独下载。其他依赖遵循各自许可。本项目未给原创代码指定开源许可证。

## 在新电脑上拉取与更新

仓库是私有的：`git@github.com:Zengweihaooo/qingsave-video-compressor.git`。

第一次（新电脑）：

1. 安装 Git、Python 3.10+、FFmpeg。
   - Windows：`winget install Git.Git Python.Python.3.12 Gyan.FFmpeg`（Python 安装时勾选 Add to PATH）。
   - macOS：`xcode-select --install`，然后 `brew install python ffmpeg gh`。
2. 配置身份：`git config --global user.name "你的名字"`，`git config --global user.email "你的 GitHub 邮箱"`。
3. 登录 GitHub：`gh auth login`（选 GitHub.com → SSH → 生成新密钥 → 浏览器登录），或手动 `ssh-keygen -t ed25519` 后把公钥加到 GitHub → Settings → SSH keys。
4. 拉代码：`git clone git@github.com:Zengweihaooo/qingsave-video-compressor.git`。
5. 自测：进入目录后运行 `python tools/selftest.py`（Windows 先运行一次 `启动-Windows.cmd` 建好 `.venv`，再用 `.venv\Scripts\python.exe tools\selftest.py`），看到「全部通过」即可。
6. 启动：Windows 双击 `启动-Windows.cmd`；macOS 运行 `bash tools/install-mac-app.sh` 生成 `~/Applications/轻存.app`。

以后更新：在仓库目录运行 `git pull`，然后重新打开轻存。

不想装 Python 的 Windows 电脑：用免安装包（`tools/build-windows.py` 生成），解压后双击 `启动轻存.cmd`，不需要管理员权限。

给接手的 Agent：先读 `AGENTS.md`。

### ORG / CMP 分开保存

同一天的原片和 LRF 保存在 `11.13_ORG`，压缩版保存在 `11.13_CMP`。压缩选择原片旁保存时也使用独立 CMP 文件夹；已有混放素材会在空闲时自动整理，支持手动整理和撤销。未知文件和重名文件保留原位，不覆盖。

### 视频修复

在右上角选择「工具 → 视频修复」，添加异常 MP4 / MOV，再选择独立的结果文件夹，点击「尝试修复并校验」。关闭弹窗不会停止任务，重新打开可查看进度；需要中止时点「停止修复」。

当前支持索引仍完整、但媒体区长度写错的文件：只在副本中纠正文件头，不重新编码。副本经过 SHA-256 读回及画面、声音完整解码检查。零错误且帧数一致时标为通过；存在解码错误时文件名带 `PARTIAL`，只能算部分恢复。没有媒体数据的文件无法恢复，真正丢失索引的文件需要另用同相机参考片尝试 untrunc。

原片始终保留，修复结果不参与自动删除原片。能完整解码也不证明拍摄本身没有遗漏。结果、检查日志、修复记录和批次报告保存在所选文件夹，上次运行状态会在重启后保留。


## 上传管理（SQLite + 表格）

在顶部进入「上传管理」（`/uploads`）。管理库位于数据目录的 `upload-management.sqlite3`，记录原相机文件名、现存/历史路径、内容SHA256、原片与压缩版关系、压缩验证和云端证据。扫描仅覆盖素材日期目录及已登记的历史路径，不改变视频。断盘标记为离线；在线扫描未找到的历史路径保留，不冒充已删除。

- 「扫描并校验压缩版」重新核对文件与压缩记录，内容SHA256通过后才允许生成上传清单。未验证、损坏、部分文件及仅有CMP名称的文件不会入选。
- 「生成待上传清单」保存按年月/日期分组的不可变JSON，包含压缩视频和对应验证JSON，明确区分prepared与已排队/上传中/客户端完成/云端已核对。准备清单不会自动上传或删除。
- CSV/JSON可以导出；SQLite通过backup API保存一致副本到已挂载SSD的`.qingsave/upload-management/`。它不依赖文稿目录或iCloud才能启动。
- 云端已核对必须有清单成员、精确数量和字节数匹配的收据；客户端完成不自动升级。旧目录只有合计数、无逐文件清单的证据只保留备注，不猜测文件身份。核对仅证明批次数量和字节数，不声称云端SHA256。
- `upload_manager.Ledger.import_legacy`可导入既有快照；`record_batch_event`记录客户端观察；`register_cloud`只接受明确匹配的验证收据。扫描、改名后更新记录，不清除以前名字及证据。

验证：`python tools/test_upload_manager.py`；真实媒体仅只读扫描和散列。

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

### 记录同步与完整性
在上传管理页查看各设备状态、检查缺少副本记录的原片或配置 SFTP。素材盘也可自动交换记录。只同步元数据，绝不发送视频。见[配置和命令行用法](docs/catalog-sync.md)。

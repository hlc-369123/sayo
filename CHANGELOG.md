# 更新日志

## [未发版] - 焦点三态处理：微信能出字、桌面不粘成文件

- **同时修复「微信里听写不出字」和「桌面多出文本文件」两个 bug。** 根因是把「判不准（`None`）」和「明确不在输入框（`False`）」混为一谈。现 `choose_output` 三态分开处理：`True`→粘贴；`False`→**永远**只写剪贴板（堵「桌面/Finder 粘成文件」）；`None`（微信/Electron 常拒绝 AX 查询、判不准）→按 `smart_output_when_unknown` 定，**默认 `paste` 优先出字**。这样微信里判不准也能正常出字，而桌面「明确不在输入框」时仍只剪贴板、不粘成文件。

## [v1.0.3] - 2026-12-01

在 v1.0.2 的 4 项修复之上，补齐一批「只有真实使用才会撞上」的问题。版本号跳过 1.0.2 是为了不和尚未发版的 1.0.2 分支产物混淆。

### 修复

- **Windows 默认听写键从单按 `Alt` 改为 `Ctrl+Alt+空格`。** 单键热键在 Windows 上是「按下即触发」，用户按 `Alt+Tab` 切窗口、`Alt+F4` 关窗口时会顺带开关一次听写。老配置里仍是 `alt` 的会被一次性迁移，自定义过的组合键不动。
- **重复启动不再只弹提示框。** 单实例锁拒绝第二份进程后，先请求已有实例把设置窗口亮出来（文件握手，300ms 轮询，1.5s 超时），成功就静默退出；对端是旧版本或另一个数据目录时才退回提示框。此前用户再点一次图标只会看到「已在运行」，还得自己去托盘里翻窗口。
- **打开设置窗口可能「看不见」。** 窗口被最小化过一次后，`show()` 不会解除最小化（`isMinimized` 仍为 True、`isVisible` 却是 True），界面上什么都没有。统一改为 `showNormal()` + `raise_()` + `activateWindow()`，并抽成可测的 `present_window()`。
- **Windows 托盘图标改为彩色图标。** 原先两个平台共用 `icon-menubar.png`（99.7% 纯白，为 macOS 深色菜单栏设计），在 Windows 浅色任务栏上几乎不可见，看起来像「程序没启动」。Windows 改用 `icon-windows.ico`。
- **没有系统托盘时主动打开设置窗口。** 此前只往 stderr 打一行警告，应用会变成既打不开也退不出的后台进程；现在直接亮出设置窗口，关闭即退出。
- **静音/噪声不再吐出 `The.` / `Yeah.` / `I.`。** 底噪加一次呼吸就足以让 SenseVoice 判成语音并输出英文虚词。新增 `is_noise_result()`：只在「整句恰好等于幻觉词」且「有效帧占比低或时长过短」时丢弃，正常句子（如「我想听 the 这首歌」）不受影响。实测真实语音 `p90≥0.17 / 有效帧≥0.58`，呼吸与键盘声 `p90≤0.06 / 有效帧≤0.36`。
- **幻觉词过滤阈值从 0.45 下调到 0.30，修复「胶囊左侧闪 Yes. 右侧空着」的误杀。** v1.0.3 初版阈值 0.45 太严：开头清嗓子 / 停顿 / 轻声会让 `active_ratio` 掉到 0.30~0.50，整句被当噪声丢弃。现改回 0.30（实测呼吸/键盘 ≤0.36、真实语音 ≥0.58，带换气时 ≥0.30），保留正常语音、仍拦纯噪声。
- **自动选中的麦克风写回设置。** 记 `auto_input_device_name`（按名字，索引会随设备插拔漂移），下次启动优先试这台，不再每次把 4 个输入设备重新探一遍（~573ms），用户也能在日志里看到最终用的是哪台麦。

### 其他

- 依赖 `PySide6-Essentials` 实际降到 6.11.3（`requirements.txt` 早已钉 `<6.12`，但本机 venv 与已发布安装包里仍是 6.12.0）。6.12.0 的 `QPainterPath` 引用计数缺陷在 Python 3.10/3.11 上会直接终止解释器。
- 新增测试：`test_instance_wake.py`（唤醒握手 6 项）、`test_asr_noise.py`（幻觉过滤）、`test_present_window.py`（窗口唤出）。全量 227 passed / 11 skipped。

### 复检补充（同一版本内）

- **设置窗口的默认键提示改为按配置动态生成。** 原先写死「默认听写键是单按 Alt」，与已改为 `Ctrl+Alt+空格` 的默认值自相矛盾，新装用户会照着错提示去按键。
- **Windows 托盘图标与 exe/快捷方式图标统一为同一张圆角图**（`icon-windows.ico`，缺失时回退 `icon.ico`）。此前托盘用的是方角版本，浅色任务栏上会看到一个黑方块，和桌面图标对不上。
- **构建脚本不再把「安装包刻意不带模型」误报成失败。** `verify_offline.py --check-models` 原本在构建机上必然打出「未通过 · 请勿发布该安装包」；新增 `--expect-unbundled`，缺失按「首启自动下载并校验」处理，校验和不匹配仍然报错。三个平台的构建脚本都改用该开关。
- **CI 的 Windows 任务一直失败的问题修掉了。** `choco install innosetup` 装出来的编译器没有 `Languages` 目录，`windows.iss` 里 `compiler:Languages\ChineseSimplified.isl` 直接报 `Couldn't open include file`，导致 `Release` 工作流的 Windows 任务必挂、`挂到 Release` 被跳过。语言包改为随仓库分发（`packaging/ChineseSimplified.isl`），并用 `SourcePath` 拼绝对路径，不再依赖编译器安装目录。

## [v1.0.1] - 2026-11-27

macOS + Windows 双平台正式版，两个平台同一版本号。合入 Mac 侧代码评审修复的 13 项问题与 Windows 平台适配，CI 全绿、174 项测试通过（安装后自检与 `--file` 识别均验证通过）。

> 补充：同一 tag `v1.0.1` 下最初只上传了 macOS 资产，Windows 资产随后补上；macOS 安装包也在 2026-11-27 重新构建，纳入「启动后自动下载语音模型」逻辑（此前版本仍需用户手动运行 `install_models.command`）。已下载旧包的用户可重新下载覆盖安装，模型目录不会丢。

- 修复音频流停止死锁导致的界面卡死、系统静音无法恢复（CallbackAbort + finished_callback 根治）。
- 修复双实例互抢麦克风、默认输入设备断流导致的识别不出字；增加 GUI 单实例锁。
- 修复快捷键录入失效、单键 Option 触发、改坏一个热键导致全部失效等问题。
- 修复静音会话时序（generation token 防迟到定时器）、开始提示音被吞、utterance 标点。
- 设置窗口大模型状态检查改为文件级判断，不再每次加载 1.9 GB GGUF（内存占用显著降低）。
- ASR 耗时独立统计；设置保存后实时引擎配置同步；粘贴流程移出 GUI 线程。
- 版本号改为单一来源（`app/config.py` 的 `APP_VERSION`），spec 与构建脚本统一读取。

本次同时发布 macOS 与 Windows 安装包，两个平台的版本号、校验文件与安装方式各自独立。

### Windows 平台支持（新增）

- 同一份源码支持 Windows 10 1809+ / 11 x64：Inno Setup 安装包（`sayo-*-windows-setup.exe`）与免安装 ZIP 两种形态，安装/卸载都不需要管理员权限。
- **默认听写键改为单按 `Alt`**；快捷键录入改用低层键盘钩子，支持单独录 `Alt` / `Ctrl` / `Shift` / `Win` 或任意组合键（旧配置自动迁移一次）。
- 安装包**不捆语音模型**：首次启动由应用在后台下载并逐个校验 SHA-256，失败重试 2 次、下次启动再试，成功后不再请求；设置 → 识别 里可手动下载并查看进度，下载完成后热切换引擎、无需重启。
- 提示音改为单线程队列 + 阻塞播放：开始/结束音各自完整播完，不再被下一段打断，也不再和录音输入流抢音频设备。
- 平台文案与图标彻底分开：新增 `app/platform/platform_text.py` 作为唯一文案出口，Windows 界面不再出现 `⌘`、`/Applications`、`辅助功能` 等 macOS 字样；Windows 使用独立图标 `assets/icon-windows.ico`，不覆盖 macOS 的 `icon.png` / `icon.icns`。
- 卸载程序安装后改名为 `卸载sayo.exe`（含同名 `.dat`），注册表卸载入口同步改写；安装目录不再出现 `unins000.*`。
- 覆盖安装会先静默结束正在运行的实例，装完自动刷新图标缓存，桌面只留 1 个启动图标。
- 新增 `.github/workflows/release.yml`：推 `v*` 标签时 macOS 与 Windows 各构建各的，产物合并挂到同一个 Release；`ci.yml` 增加 Windows 测试作业。
- 新增 `scripts/install_sayo.ps1` / `scripts/install_sayo.sh`：按平台只下载自己那一个资产，并校验同名 `.sha256`。
- 版本号统一取 `app/config.py` 的 `APP_VERSION`，构建脚本与安装器不再各自写死。
- `build_windows.ps1` 对 PyInstaller / Inno Setup 的退出码做 fail-fast 检查：打包失败立即中止，不再静默沿用上一次的旧产物（表现为安装包哈希不变却看不出报错）；受限环境里改为先把旧 `dist\sayo` 重命名挪走，避开「批量删除被拦」。

## [v1.0.2] - 2026-11-30

### 修复

- 依赖：`PySide6-Essentials` 钉到 `<6.12`。6.12.0 的 `QPainterPath.moveTo / lineTo(x, y)` 每次调用都会多减一次 `None` 的引用计数，Python 3.10 / 3.11 下开始录音几秒后解释器直接中止（Python 3.12+ 不受影响）。已在 Linux 上复现，macOS / Windows 用的是同一份绑定代码、尚未实测。新增回归测试 `tests/test_overlay_refcount.py`。2026-10-08 之后在全新环境里用 Python 3.10 / 3.11 构建的安装包（CI 发布流程产出的即是）很可能带同样的问题，建议重新构建并在真机上确认；用 3.12+ 构建的包不受影响。
- 听写状态机：识别或文字输出链路抛异常后，状态不再卡在「识别中」，快捷键无需重启应用即可继续使用。
- 错误浮层停留 5 秒后自动收起，不再常驻屏幕顶部；非录音状态下胶囊保持点击穿透。
- 设置里修改「按住快捷键说话」保存后立即生效，不再需要重启应用。
- Windows 单实例锁：此前只用了 `fcntl.flock`，Windows 上直接放行，多开几份就会同时抢热键、同时录音（按一次键每份各出一条结果）。Windows 改用内核命名互斥量，单实例测试在两个平台上都跑。
- 麦克风没声音时的自动重试：重开音频流会把重试计数清零，设备一直没声时每 2 秒丢弃重录一次，永远到不了「麦克风始终没有声音」。现在一次听写内只自动重试一次。
- 输入设备回退：自动选出的备用设备打不开（例如被另一个实例占用）时，先试其余候选设备并留下说明，全部失败才回退系统默认；「Microsoft Sound Mapper - Input」这类系统默认的别名不再当作备用设备；设备列表变化导致缓存失效时，按名字沿用上次可用的设备，不再直接掉回默认。
- Windows 上 `set_muted` 直接返回：此前每次结束听写都去加载 macOS 的 CoreAudio，并往 `mute.log` 写一条异常。

### 其他

- 历史问题 Issue 已按「问题发生时间从早到晚」重建编号（#18–#34）：最新的死锁问题现在是 #34，默认排序下排在最上方；原 #1–#17 保留为归档记录。
- 新增 GitHub Traffic 本地归档脚本（`scripts/github_traffic_local.py`）。
- 补齐 Issue / PR 模板、贡献指南、安全策略与 CI；CI 使用 `macos-15-intel`，跳过需本地模型的真实 ASR 用例与对时序敏感的实时窗口用例（这两条仍在本地全量测试中覆盖）。
- 为 Release 安装包补充 `.sha256` 校验文件，统一 README 与 Release 文案。
- 将第三方组件许可从 `LICENSE` 拆分到 `THIRD_PARTY_NOTICES.md`。

## [v1.0.0] - 2026-11-24

首个正式版。历史问题按发生时间从早到晚编号：

- [#18](https://github.com/hlc-369123/sayo/issues/18) 句首「这个/那个」被当填充词误删导致吞字
- [#19](https://github.com/hlc-369123/sayo/issues/19) 胶囊悬停提示不弹出 / 不灵敏
- [#20](https://github.com/hlc-369123/sayo/issues/20) 胶囊右缘拉伸时切回桌面
- [#21](https://github.com/hlc-369123/sayo/issues/21) 切换浮层样式误弹窗、经典模式不显示文字
- [#22](https://github.com/hlc-369123/sayo/issues/22) 交互提示音不响（资源路径计算错误）
- [#23](https://github.com/hlc-369123/sayo/issues/23) 推送脚本误判 GitHub 认证失败与断点续推
- [#24](https://github.com/hlc-369123/sayo/issues/24) 双实例互抢麦克风导致完全识别不出字
- [#25](https://github.com/hlc-369123/sayo/issues/25) 默认输入设备断流导致完全识别不出字
- [#26](https://github.com/hlc-369123/sayo/issues/26) 开始提示音被静音吞掉 + 长句整段无标点
- [#27](https://github.com/hlc-369123/sayo/issues/27) 通篇句号 + Spotlight 搜索出现两个应用
- [#28](https://github.com/hlc-369123/sayo/issues/28) SenseVoice 散点句号与标点规则兜底增强
- [#29](https://github.com/hlc-369123/sayo/issues/29) 快捷键录入框录不进系统级组合键
- [#30](https://github.com/hlc-369123/sayo/issues/30) 快捷键录入失效与按键后迟迟不开始录音
- [#31](https://github.com/hlc-369123/sayo/issues/31) 改坏一个快捷键导致全部热键失效
- [#32](https://github.com/hlc-369123/sayo/issues/32) 单键 Option 热键无法录入或触发（macOS flagsChanged 限制）
- [#33](https://github.com/hlc-369123/sayo/issues/33) 修复输入监控授权误报（IOHIDCheckAccess 常量错误）
- [#34](https://github.com/hlc-369123/sayo/issues/34) 音频流停止死锁导致界面卡死、系统静音无法恢复（最新）

### 源码与安装包对应关系

- 标签 `v1.0.0` 指向提交 `0756f47`（音频流停止死锁根治）；2026-11-24 构建的安装包还包含随后提交的 `0f1b0a8`（单键 Option 热键修复）。
- 标签 `v1.0.1` 指向提交 `eba68f3`，包含 Mac 侧评审修复的 13 项问题与版本号单一来源改动。
- **v1.0.1 起两个平台同版本发布**：Windows 安装包（`sayo-1.0.1-windows-setup.exe`）与 macOS 的 dmg / pkg
  挂在同一个 Release 页；Windows 适配已并入 `main`，不再有独立分支包。
- v1.0.0 页保留历史资产（macOS dmg / pkg + 后补的 Windows 包），仅供回退使用。

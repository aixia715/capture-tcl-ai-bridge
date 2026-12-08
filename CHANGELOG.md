# Changelog

本项目遵循 [Semantic Versioning](https://semver.org/)。

## [Unreleased]

### Fixed

- `capture_read_part_doc` and the other AiBridge part lookups apply an explicit
  `part_map` or `_map.yaml` match before Model, Value, and alias, matching
  `PartLibrary.lookup` and `auto_through`.
- `capture_offline_netlist` writes the netlist JSON and returns the compact
  summary. `include_netlist: true` is required for the full document.

### Added

- GUI trace and subckt load the part library and annotate patterns the same way
  as `capture-dsn trace`. `auto_through` follows verified part docs; draft docs
  need `allow_draft`.
- `capture_extract_netlist` returns a compact summary unless `include_netlist`
  is true, can save the netlist with `output_path`, and keeps the last live
  extraction in the MCP process. Later calls reuse it until `refresh` is true.
  The cache includes unsaved in-memory edits. The design is never saved.
- Trace and subckt accept `parts_dir`, `part_map`, `patterns_dir`, and
  `cables_path`. Offline subckt forwards `auto_through`, `allow_draft`,
  `direction`, and `stop_refs`.
- Read-only tools: `capture_read_part_doc`, `capture_parts_check`,
  `capture_parts_audit`, `capture_patterns_check`, and the offline twins that
  apply. `format: summary` on trace, scan, and diff; diff summary is Markdown.
- Codex skill `skills/capture-circuit-analysis/SKILL.md`. `install.ps1` deploys
  it with the netlist, part-doc, and pattern docs.

## [0.1.0-beta.8] - 2026-12-07

### Added

- 以 git submodule `vendor/capture-dsn-cli`（`71c1a8b`）复用 `capture_tcl`、
  `capture_circuit` 和 `capture_nogui_cli.py`，不再在本仓库重写这些脚本。
- Active Design MCP/CLI：`capture_read_bom`、`capture_set_bom`、
  `capture_extract_netlist`、`capture_trace_circuit`、`capture_build_subckt`、
  `capture_scan_patterns`、`capture_diff_netlists`。实时脚本使用
  `ActiveDesign()`（`GetActiveDesign`），不保存、不开关 session。
- 实时批量写入先读快照，逐项回读；失败或回读不一致时，用同一套
  `build_bom_set_script` / `build_set_script` 把已改值写回原值。
- Offline Design 改为调用 vendored CLI，覆盖 `read`、`bom-read`、`set`、
  `bom-set`、`netlist`、`netlist diff`、`trace`、`subckt`、`patterns`。
  默认 Cadence 根目录是 `C:\Cadence\SPB_17.4`，可用 `--cadence-root` 或
  `CAPTURE_CADENCE_ROOT` 覆盖。
- `install.ps1` 和发布 ZIP 部署上述文件，并写入安装清单。Git 检出里子模块
  缺失或提交不一致时，安装在改任何文件之前失败，并提示
  `git submodule update --init`。

### Removed

- 移除 SPB 16.6 `tclsh.exe + orDb_Dll_TCL` 离线实现。离线工具只走
  capture-dsn-cli 的 SPB 17.4 路径，不再保留 16.6 开关。桥本身仍可在
  Capture 16.6 的 Tcl 8.4 里运行。

### Notes

- `capture_tcl` 的实时 `build_bom_set_script` 会在 Tcl 里逐项回读，但失败时
  不会自己撤销已经写上的值。撤销由本仓库在实时会话里补上。`Value` 和
  `PCB Footprint` 不能删除，这是 capture-dsn-cli 的限制；若批量写入新建了
  原先不存在的这两项，失败后的回滚无法把它们删掉，会报告回滚不完整。

## [0.1.0-beta.7] - 2026-11-14

### Added

- 新增三个只读 MCP 接口：元器件全部引脚、指定引脚网络、网络全部引脚查询。
- 支持 occurrence 层级路径、未连接引脚、字母数字脚号和结果截断标志。

### Fixed

- 从 occurrence 的有效 `Number` 属性读取封装脚号，修复多单元器件使用符号默认脚号的问题。
- 网络映射键包含实际封装脚号，避免 OP484 等器件不同单元的同名引脚发生冲突。
- 相同共用电源脚记录在计数和截断前去重，保留真实网络冲突的错误检查。

### Validated

- 当前 SPB 17.4 原理图只读联机验收：92 项边界用例通过，抽查 18 个器件，
  包括 U47 的全部 14 脚、U1 的 900 个 BGA 引脚、GND 的 1549 个端点、
  未连接脚、层级网络、参数校验和截断阈值。
- 此次真机验证仅覆盖上述查询场景，不代表全部 17.4 功能已验收。

## [0.1.0-beta.6] - 2026-11-03

### Changed

- 默认监听端口从 8767 改为 18767，避开本机已确认的 Windows 排除端口范围。
- 从 Git 工作区安装前必须通过 clean 检查；暂存、未暂存、未跟踪改动或
  Git 检查失败都会阻止安装，`-ForceOverwriteModified` 不能绕过。
- 不含 Git 元数据的发布 ZIP 仍可离线安装；补充端口排除排查说明与安装检查测试。

## [0.1.0-beta.5] - 2026-08-16

### Changed

- Capture Tcl 生命周期 Interface 从 `CaptureAiBridgeStart`、
  `CaptureAiBridgeStatus`、`CaptureAiBridgeStop` 合并为 `AiBridge start`、
  `AiBridge status`、`AiBridge stop`；旧的三个命令已移除。

## [0.1.0-beta.4] - 2026-08-15

### Added

- 新增 `capture_nogui_read_dsn_component_properties` 与
  `capture_nogui_set_dsn_component_property`，通过 SPB 16.6 standalone DBO Session
  在不启动 Capture GUI 的情况下读取或持久化修改 DSN。
- 离线写入使用私有 staging、`.DSNlck` 防护、输出副本或显式原地发布、临时备份、
  独立写入/验证进程和可配置超时。

### Changed

- `capture_set_component_property` 现在可以创建完全缺失的 occurrence property；
  新旧 setter 的 `before`/`after` 都改用 `present/value` 记录。
- Embedded Python runtime 现在把安装目标父目录加入模块搜索路径，并在 Release
  smoke test 中实际启动 MCP server，避免同级模块导入失败。
- Offline Design 子进程在 Hermes 未继承许可证变量时，会从 Windows 用户或机器
  持久环境补齐 `CDS_LIC_FILE`/`LM_LICENSE_FILE`，避免误报 `ORDBDLL-1017`。

### Validated

- SPB 16.6 真机验证了 `FNC_PD.DSN` 的无 GUI 完整 Component Information 读取、
  缺失属性输出副本写入、第二进程重开验证、源文件哈希不变和原地发布备份清理。

## [0.1.0-beta.3] - 2026-08-12

### Added

- Release ZIP 现在内置 Python 3.12 embeddable runtime、FastAPI、Uvicorn 及其依赖；
  用户无需安装系统 Python、pip 或第三方包即可运行 `install.ps1`。
- 安装清单升级到 schema 3，记录桥接专用 `runtime\python.exe`；Capture 启动桥接时
  固定使用该解释器。安装器会检测每个已存在的 Capture `capAutoLoad` 目录。

- 新增本地 stdio Capture MCP Server，向 Codex、Claude Code、Hermes 等 Agent
  暴露元器件属性读取与单项属性修改工具；写入后立即回读，但不自动保存设计。
- 同时支持初始化式 MCP `2024-11-05` 至 `2025-11-25` 和无状态
  `2026-07-28` 协议，并提供严格参数校验、Tcl 注入隔离及结构化结果。
- 安装器和卸载器现在把 `capture_mcp_server.py` 纳入带 SHA-256 的所有权清单。

- 新增只读 MCP 工具 `capture_inspect_selection`，在调用时读取当前原理图选择，
  支持器件、层次块、标量/总线、全局符号、跨页连接器、文字、端口和标题栏；
  混合选择保序返回，未知类型不会被误当成可定位对象。
- 组件查询现在同时返回 occurrence（design/refdes/path）与 page instance
  （design/page/object_id）双定位信息。

### Changed

- `capture_read_component_properties` 与 `capture_inspect_selection` 共用 Component
  Information 和属性读取逻辑。默认属性改为 `Value`、`PCB Footprint`；显式属性名
  替换默认值并按首次出现去重。
- 属性结果现在用 `present` 区分缺失、存在空字符串和值。这是 beta 输出契约的
  不兼容变更；旧的 `{refdes,path,properties:{name:value}}` 结构不再返回。
- MCP 指令明确要求“当前/新选择”在写入前刷新 selection，明确的先前对象才复用
  locator，歧义写入目标不得猜测。

### Validated

- 自动 MCP 测试覆盖两代协议发现、空/异构/未知选择、双定位、属性缺失与空值、
  对象级错误隔离、截断、Unicode 和 Tcl 注入隔离。
- OrCAD Capture 16.6 真机只读验证了选中 U3 的 page instance → occurrence 映射、
  design-wide occurrence → page instance 反查、两个入口相同输出及缺失属性语义。

## [0.1.0-beta.2] - 2026-08-09

### Added

- Capture Tcl、运行描述文件、`/v1/health` 和 CLI `status` 公开同一软件版本，
  并拒绝连接版本不一致的部署文件。

## [0.1.0-beta.1] - 2026-08-09

首个公开 beta 候选版本。

### Added

- 通过经认证的 localhost HTTP/CLI 通道，在正在运行的 OrCAD Capture Tcl
  解释器中执行脚本并返回 stdout、stderr、结果和 Tcl 错误详情。
- 显式启动/停止、随机 Bearer token、Capture PID 校验、单命令串行化、30 秒
  等待超时与完成结果查询。
- Windows 安装、可选自启和保守卸载脚本。
- 原理图只读检查、器件属性修改、headless DSN BOM 及 flat-net 拓扑示例。
- 中文协议、安全、故障排查、Cookbook 和真实 Capture 验收文档。
- MIT License。

### Validated

- 自动测试：357 passed, 1 skipped。
- OrCAD Capture 16.6 / Tcl 8.4.15：桥生命周期、CLI/HTTP、错误恢复、并发、
  超时、token 轮换、只读和写入示例均已真机验证。
- flat-net 拓扑真机覆盖普通网络、复用模块同名网络、全局电源网络、未命名网络、
  72 位总线、跨页连接器和多单元器件。

### Known limitations

- OrCAD Capture 17.4 / Tcl 8.6 有自动兼容测试和随附 API 文档支撑，但尚未真机验收。
- `selected_refs.tcl` 对已标注的层次设计可能只能读取页面占位位号；需要真实位号时
  使用 `selected_occurrence_refs.tcl` 或 `inspect_selected_components.tcl`。
- 重复位号写入拒绝已由 fixture 覆盖，但当前真机设计没有重复位号，尚无真机案例。
- 本仓库是执行中间层，不是自然语言 Agent 或 MCP Server；AI 客户端通过 CLI 或
  HTTP 协议调用它。

[0.1.0-beta.8]: https://github.com/aixia715/capture-tcl-ai-bridge/compare/v0.1.0-beta.7...v0.1.0-beta.8
[0.1.0-beta.1]: https://github.com/aixia715/capture-tcl-ai-bridge/releases/tag/v0.1.0-beta.1
[0.1.0-beta.2]: https://github.com/aixia715/capture-tcl-ai-bridge/compare/v0.1.0-beta.1...v0.1.0-beta.2
[0.1.0-beta.3]: https://github.com/aixia715/capture-tcl-ai-bridge/compare/v0.1.0-beta.2...v0.1.0-beta.3
[0.1.0-beta.4]: https://github.com/aixia715/capture-tcl-ai-bridge/compare/v0.1.0-beta.3...v0.1.0-beta.4
[0.1.0-beta.5]: https://github.com/aixia715/capture-tcl-ai-bridge/compare/v0.1.0-beta.4...v0.1.0-beta.5
[0.1.0-beta.6]: https://github.com/aixia715/capture-tcl-ai-bridge/compare/v0.1.0-beta.5...v0.1.0-beta.6
[0.1.0-beta.7]: https://github.com/aixia715/capture-tcl-ai-bridge/compare/v0.1.0-beta.6...v0.1.0-beta.7

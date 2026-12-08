---
name: capture-circuit-analysis
description: Analyze an OrCAD Capture signal path. Use when extracting a netlist, tracing a pin, reading a part doc, scanning circuit patterns, diffing netlists, or building a SPICE subcircuit from the design open in Capture or a saved netlist. 分析已打开的 Capture 设计或已保存网表的信号链、零件文档和电路模式。不保存设计，不做性能仿真。
---

# 电路功能分析

目标是说清信号怎么走、每一段是什么功能。增益、噪声、带宽、相位裕度留给 SPICE。
字段含义见安装目录里的 `docs/netlist.md`、`docs/part-docs.md`、`docs/patterns.md`
（git 检出在 `vendor/capture-dsn-cli/docs/`）。零件库在同级的 `parts/`，模式库在 `patterns/`。

用下面的 MCP 工具，不要另写 Tcl 去抽网表。Active Design 工具只看 Capture 里已经打开的设计。
Offline 工具要明确的 `dsn_path` 或 `netlist_path`。两条路径都不保存设计，也不把 JSON 写到 `.dsn` 路径上。

实时网表的 `source.dsn` 是 `active`，`source.sha256` 为空。它包含尚未保存的内存修改。
`capture_extract_netlist` 把最近一次实时抽取留在本 MCP 进程里。省略 `netlist` 和
`netlist_path` 的调用会复用它，除非 `refresh` 为 true。进程退出后缓存消失。

## 步骤

1. **抽一次网表，存下来。** 调用 `capture_extract_netlist`，带 `output_path`。
   默认结果是计数、层次摘要、`saved_path`、`bytes`、`sha256`。整份 JSON 只在
   `include_netlist: true` 时返回，并且必须放进 1 MiB 的 MCP 消息。
   结束条件：`nets` 不是空的，文件已写好，后续调用都用 `netlist_path`。

2. **划出功能块。** 看层次摘要、引脚名、`Value` / `Model`，再用 `capture_read_part_doc`。
   查找顺序和 `auto_through` 相同：位号或层次路径上的 `part_map` / `_map.yaml` 优先，然后 Model，然后 Value，然后别名。
   比较前去掉大小写、空格和 `*`。层次路径是身份。`RF_CHAIN/C1` 和 `RF_CHAIN2/C1`
   是两颗电容。重复引用的层次块要逐个实例看。
   结束条件：每个要跟踪的有源件都有文档状态，或明确是 `no doc`。

3. **从目标引脚跟踪。** `capture_trace_circuit`：

   ```json
   {"netlist_path": "C:\\designs\\netlist.json", "start": "RF_CHAIN/U1", "pin": "RF"}
   ```

   `start` 可以是位号、层次路径或 `REF:PIN`。`pin` 是号码或名字；`start` 已是
   `REF:PIN` 时省略。`depth` 默认 16。`through` 是 `REF:PIN_IN-PIN_OUT`。
   `until` 和 `stop_refs` 停在位号或路径。`direction` 默认 `any`，`downstream`
   把上游和反馈分开。
   摘要里的 `series` / `shunt` / `open` / `short` 是结构，不是结论。
   DNP 是开路。`0R`、`0`、`0nH`、`0H` 是短路。对地或对电源的是 shunt。
   走到有源器件、连接器、测试点就停，停点写成“器件 + 引脚”。
   结束条件：每个停点都有路径和引脚，能作为下一次的 `start`。

4. **认出拓扑。** 用这次跟踪里的值和连接，不要凭网络名字猜。串联电容是隔直。
   串联 L 再对地 C 像低通。两只串联电阻、中间对地电阻是 T 型衰减。
   串联电阻、两侧对地电阻是 π 型衰减。几欧到几十欧串在芯片电源上时先跑模式扫描。
   结束条件：每一段都写了结构和为什么这样看。

5. **对模式库。** `capture_scan_patterns`，或直接读跟踪结果里的 `patterns`。
   `capture_trace_circuit` 会把碰到路径的模式写进 `summary`。draft 模式最高是 medium，
   句子以“疑似”开头。依据必须来自这次网表的位号、网络和数值。对不上就不要贴这个标签。
   模式是提示，不是结论。`format: "summary"` 只返回摘要文本。
   结束条件：命中的模式都标了状态和置信度；没有命中就写没有命中。

6. **穿过有源器件。** 零件文档的 `paths` 写了从哪只脚到哪只脚。
   `verified` 用 `auto_through: true`。`draft` 还要 `allow_draft: true`，并在结果里保留 draft。
   没有文档时结果是 `missing part doc` 或 `capture_read_part_doc` 的 `status: "no doc"`。
   引脚和路径没对过数据单之前不要当成 verified。长链拆开：停在器件引脚上，读文档，再从出口脚继续。
   `parts_dir`、`part_map`（`GLOB=PART`）、`patterns_dir`、`cables_path` 选库和板外电缆。
   结束条件：每个 hop 都写了 `source`（`part-doc` 或显式 `through`）和文档状态。

7. **写出信号链。** 每一段都要有位号、网络名、数值、这段的功能、置信度。
   置信度只来自已经看到的证据：引脚名、零件文档状态、模式是否 draft、拓扑是否完整。
   `capture_build_subckt` 只导出无源骨架，不是性能模型。`output_path` 存的是网表 JSON。
   两份网表用 `capture_diff_netlists` 或 `capture_offline_netlist_diff`。
   `format: "summary"` 返回 Markdown 差异报告。
   结束条件：信号链每一段都能指回这次工具结果里的路径、引脚、网络和文档状态。

离线设计走对应的 `capture_offline_*` 工具。`capture_offline_subckt` 会把
`auto_through`、`allow_draft`、`direction`、`stop_refs` 传给 CLI。
`dsn_path` 和 `netlist_path` 二选一。`capture_offline_netlist` 把网表写到
`output_path`（省略则写到临时缓存），默认只返回计数、层次、警告和路径；
整份 JSON 要 `include_netlist: true`。DSN 不会被保存。

## 硬规则

- 层次路径优先于网络名后缀。每个层次实例单独跟踪。
- 引用证据：路径、引脚、网络、Value/Model、文档状态。不写没有出处的增益或带宽。
- 零件文档或模式缺失时标明 `no doc` 或 draft，不假装已经核实。
- 特殊用法以 `sections.in_design_usage` 为准。例如 HSP206 的中频可以直流耦合，
  这时它可能是相位检波器而不是普通下变频；要看到 IF 没有串联电容、下一级是误差放大，
  才能这样说，并且注明文档仍是 draft。
- 不修改、不保存 DSN。子电路只是被动骨架。
- 不沿链路自动乘增益或传递函数。

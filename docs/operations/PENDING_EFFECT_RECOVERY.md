# 动作结果不明时，怎样接回原任务

适用于已经发出一次动作、正在等待结果或换过会话的主 Agent。先确认原目标、当前授权和用户是否接管。**如果两种答案都会让你做同一件事，就省掉这次观察。** 已有主机证据能决定下一步时到此为止。

**使用前查看当前连接的 `tools/list`。** 只有 `mobile_health.inputSchema.properties` 明确包含 `install_check` 才能使用下面的窄查询。缺少时停止，不要发送试探调用。旧服务可能忽略陌生参数并按常规路径读取窗口、日志和界面。同名工具或主版本号相同都不足以证明支持。切换服务后重新核对。

## 从一次安装等待说起

原工作要验证应用里的一个功能。安装命令返回超时，用户没有看到弹窗。三件事可以同时成立。包已经登记，命令的最终结果未知，应用功能仍未验证。

1. 看原命令和安装会话已经留下的状态。确认同一台设备、Android 用户、包名、预期版本和原操作编号。目标、权限或责任人已变就停下。缺少目标时先补齐原记录，不自动枚举设备。
2. 若包版本会改变决定，并且允许查设备，调用一次 `mobile_health`，传下面的 `install_check` 参数。核查不会自动切到窗口、日志、截图、UI 树、重装或发消息。
3. 读 `status` 和 `recovery.next_check`。即使查到了目标版本，也需按原任务标准验证后续结果。之前已存在的同版本、签名或构建内容不同，都可能在版本核查上得到相同答案。

| 返回状态 | 独立读回能支持的结论 | 主 Agent 可以做什么 |
|---|---|---|
| `matched` | 此次查询列出了该用户的精确包名和预期版本 | 停止安装排查，回原工作验证功能。若要确认某个特定构建，另核签名或构建标识 |
| `unmet` | 此次未列出该包，或列出的版本不同 | 回看原安装结果。当前信息不能推出弹窗存在、被拒原因或重装许可 |
| `unknown` | 指令失败、超时、输出不完整、版本不可读、记录库不可用等 | 保留未决，先解决证据缺口。没有新依据就停止轮询 |
| `withdrawn` | 记录已变、更换操作、撤销、接管、过期或时钟异常 | 丢弃旧建议和在途结果，停止，重新核对当前工作 |

这项核查只做确定性的等值判断。返回 `verification.verified` 只对应 `package_version_listed_for_user`。它始终保留 `causal_attribution=unknown` 和 `task_completion_verified=false`。不需要启动模型来比较包名或版本号。主 Agent 负责选择是否查、判断冲突、是否要请人参与和最终验收。

### 单次只读调用

工具名是 `mobile_health`。`install_check` 是参数。以下都是虚构示例。

```json
{
  "serial": "AB-FIXTURE-1",
  "package": "org.example.pending",
  "timeout_ms": 5000,
  "install_check": {
    "operation_id": "pending.1",
    "user_id": 10,
    "version_code": 42
  }
}
```

设备必须显式指定。版本号为整数型 Android versionCode，范围为 0 到 2⁵³−1。超时默认 5 秒，可选 1 到 120 秒。请省略 `include_ui` 与 `log_lines`。参数有误会拒绝，不做宽泛诊断。未传 `install_check` 且其余参数符合常规接口时，`mobile_health` 仍沿用原健康诊断语义。

底层通过一次 `adb -s SERIAL shell cmd package list packages --user USER --show-versioncode PACKAGE` 查询。Android 的包过滤会返回名称包含过滤词的其他包，解析时再按完整名称核对。响应只返回目标字段。见 [Android 的 pm 查询说明](https://developer.android.com/tools/adb#pm) 和 [Android 包管理器的输出实现](https://android.googlesource.com/platform/frameworks/base/+/refs/heads/main/services/core/java/com/android/server/pm/PackageManagerShellCommand.java#1014)。厂商差异或不支持版本输出会让结果保留未知。既有 `AB_ALLOW_SHELL_EXEC` 开关仍有效。

### 已确认是 Android 4.4 的设备

先看当前连接的 `mobile_health` 定义。只有 `install_check.properties.reader.enum` 含 `checkin_v1` 才能在 `install_check` 内显式指定 `"reader": "checkin_v1"`。现代接口保持默认 `list`。一条请求只用一种读法，没有自动探测或失败切换。读法也是守护记录的一部分，修改时使用新的操作编号。

兼容读法运行一次 `adb -s SERIAL shell dumpsys package --checkin PACKAGE`。根据 [Android 4.4 包管理器参数](https://github.com/aosp-mirror/platform_frameworks_base/blob/android-4.4.4_r2/services/java/com/android/server/pm/PackageManagerService.java#L9948-L9998)和[包及用户记录格式](https://github.com/aosp-mirror/platform_frameworks_base/blob/android-4.4.4_r2/services/java/com/android/server/pm/Settings.java#L2725-L2760)，核对版本头、完整包名、32 位非负版本号和指定用户的安装标志。该读法会在本机收到该包的用户行、安装时间和安装器等元数据，结果不返回这些原文。使用前确认允许读取这些字段。仅有版本头、缺用户行、附带隐藏包或冲突行时保留未知。必要时用独立的同用户包名查询核查是否列出，单有包名不能证明版本。Android API 级别和应用的 versionCode 要分别取得。

### 可撤销、可接续的用法

同一主机共享同一 AB 存储的会话可用 `work_memory` 保留核查目标。原任务和用户授权沿用原先的项目记录。工作槽只存核查参数，`operation_id` 用于关联原任务，使用不含秘密的短标识。在可能中断之前准备好记录，已有记录时先读再决定是否更新。

下面只生成参数。示例不访问设备、不写数据库。调用方要把 `cwd` 换成实际项目绝对路径，按原任务有效期设置截止时间。

```python
import json
import time

location = {"cwd": "/example/project", "slot": "pending-install"}
request = {
    "serial": "AB-FIXTURE-1",
    "package": "org.example.pending",
    "timeout_ms": 5000,
    "install_check": {
        "operation_id": "pending.1",
        "user_id": 10,
        "version_code": 42,
        "guard": {
            **location,
            "expires_at_unix_ms": time.time_ns() // 1_000_000 + 120_000,
            "user_state": "unspecified",
        },
    },
}
save = {"op": "save", **location, "content": json.dumps(request), "ttl_days": 1}
get = {"op": "get", **location}
clear = {"op": "clear", **location}
```

- 通过 `work_memory` 保存 `save`，确认 `saved=true` 且 `truncated=false`。使用项目共享槽，省略 `session_id` 和自定义 `key`。默认存储期限和这次核查的有效期独立。设备标识在工作槽原文中，仅在允许留存时选用，结束后清理。
- 新会话调用 `session_bootstrap` 时，近期工作槽会显示接续提示。摘要有条数限制，也可以直接用 `work_memory` 加 `get` 读取。先核对原承诺、撤销、当前目标和权限。明确需要本次核查且当前连接支持后，再把核对过的完整参数交给 `mobile_health`。启动摘要本身不查设备。
- 守护条件按项目、共享槽、工作记忆类型、有效期、完整 JSON 值核对。键顺序和空格可以不同。读取前、等待中约每 100 毫秒及返回前复核。查询中止时丢弃晚到值并终止本地查询子进程。清除或覆盖原槽会让旧请求失效。更换任务或目标必须换操作编号。勿清除后原样复用旧编号，轮询无法捕获两次检查间完全相同的删除再创建。
- 用户接管可直接用 `clear` 清除，或把 `guard.user_state` 改成 `taken_over` 再保存。保存交接变化时重新序列化整个 `request`，保留原截止时间。明确已向用户提问时记为 `awaiting_reply`，用户回答后记为 `replied`。这些标记只帮助衔接，答复仍需核对效果。工具不会自动通知，也没有提供跨进程消息发送锁。
- 无守护条件的单次核查只受当前调用和超时约束。守护条件不授予授权，也无法撤销已经发出的安装。读回只是该时刻的事实，任何后续动作都要重新核对当前目标。

### 换会话后按需取回工作材料

当主 Agent 已知项目和工作槽，想先判断还需读什么，可以使用 `work_memory` 的 `focus` 操作。检查 `tools/list` 中 `work_memory.inputSchema.properties.op.enum` 包含 `focus`。缺少时沿用已支持的入口。已确定必须看完整短记录时，直接 `get` 通常更省。未知工作槽先看 `session_bootstrap`。本功能只控制 AB 这次返回的材料，无法修改宿主已接纳的对话。

```json
{"op":"focus","cwd":"/example/project","slot":"pending-install","max_bytes":1024}
```

1. 首次省略 `part` 即为 `cue`。结构化工作槽显示状态、摘要、下一步，以及能否展开证据和文件。安装工作槽返回不含设备号和包名的提示、核查期限和禁止重复标记。操作编号、工作槽名、标签和路径本身须避免包含这些信息。提示没有授权效力。
2. 需要更多材料时，在同一请求里加入返回的 `revision` 原值和 `part`。选择 `evidence`、`files` 或 `content`。前两项各只取一个完整段落。最后一项返回存储原文，安装工作槽须将 `data` 解析为 JSON 并核对原承诺、目标和权限后才能另行调用 `mobile_health`。无需展开就停。随后用同一 `revision` 再读 `cue` 可以恢复精简视图。各次读取不覆盖原文，不触发设备操作。
3. `changed` 表示展开前版本已变，丢弃原计划，按原项目重新读取提示。`unavailable` 表示没有符合范围和时效的记录。`withdrawn` 表示接管、过期或无法绑定有效的安装目标，应停止。`no_part` 表示缺少所选段落。`unstructured` 只显示索引，必要时显式展开原文。`possibly_truncated` 表示碰到旧存储字数上限，先回到原始资料核对。
4. `max_bytes` 限制返回的 MCP 文本块，默认 1024，范围 512 至 131072。容不下完整内容时 `over_budget` 不返回半截文字。`meter.required_utf8` 是本次测得的所需长度。可选别的段落或给新请求预留少量余量。`source_utf8` 是工作槽正文大小，`response_utf8` 是本次完整文本块大小，包含计量字段本身。`lookup_us` 截止于生成和序列化最终响应之前。传输封装、模型 token、费用和宿主上下文另计。未取得的数据为 null。

使用显式的绝对 `cwd` 与规范化 `slot`，会话私有槽还需完全相同的 `session_id`。只读本地相同范围，不能通过 `key`、祖先项目或其他节点展开。结构化工作槽用现有 `save` 的 `summary`、`next_step`、`evidence` 和 `files` 保存。把影响决定的限制、撤回和需要另核对的来源写入摘要或下一步。主 Agent 可自行在其他临时槽整理草稿，避免覆盖约定和安装核查槽。版本摘要用于发现已存内容的变化，不能充当锁、时间证明或可信授权。相同秒内删掉再按原样重建可能得到相同摘要。

在声明了本版功能的服务上，`list` 加 `compact: true` 也将安装核查参数换成短提示，跨节点摘要只提示回原工作区复核。原文仍保存在工作槽内。显式的 `get`、非精简的列表、普通自由文本和旧服务没有这项摘要保护。不要把设备标识放进普通描述。

### 先决定这次核查是否值得做

这一步可选。先查看当前连接的 `tools/list`，确认 `work_memory.inputSchema.properties.op.enum` 包含 `focus`，且 `mobile_health.inputSchema.properties.install_check.properties.guard.properties.decision` 声明了下面四个必填字段。要用旧版 Android 读法还需确认支持对应的 `reader`。缺一项就停止这条路径，不发送试探调用。不要为了绕过限制而删掉 `decision` 再发。

1. 查看同一次 `mobile_install_apk` 留下的 `installer.report`。退出码在 `adb.exit_code`，单看退出码 0 无法认定安装器成功。本版只有明确成功且命令没有矛盾时外层 `status` 为 `ok`。没有可靠标记且退出码为 0 时为 `unknown`，其余非成功情况为 `error`。即使安装器报告成功，`effect_verification.status` 仍为 `unknown`。取消码不能判定是谁取消，`installer.actor` 保持 `unknown`。
2. 主 Agent 核对原请求后，把同一次回执的 `installer.report` 填到 `host`。另有当前有效的主机证据时也可填 `pending`、`needs_user` 或 `already_checked`。冲突先复核。AB 不会自动把任意两次工具调用关联起来。不确定原目标时停止。
3. 在上面的 Python 示例构造 `save` **之前**，给 `request["install_check"]["guard"]` 添加 `decision`。例如一次超时之后，版本匹配就回原工作，不匹配就复查原安装结果，且已另行确认允许读这个包。此处只展示该字段的值。

```json
{
  "host": "unknown",
  "read_allowed": true,
  "if_match": "return_to_task",
  "if_unmet": "review_install"
}
```

`read_allowed` 只能增加限制，不能授予权限。两种结果都要等待时，两个分支都填 `hold`。单个分支也可填 `hold`。无论哪一分支，结果未知都不能按未满足处理。原有 `guard.user_state` 继续记录是否已经问过、得到答复或由用户接管。

先保存完整参数，再用上面的 `focus` 读取 `cue`。只在状态为 `ready` 时查看 `data.decision.reason` 和 `data.decision.next_check`。没有结构化决定时不要据此查询。预览不占用核查次数，也不会自动执行读包、重装、提问或调用模型。

| 当下证据或约束 | 下一步 | 主 Agent 的处理 |
|---|---|---|
| `cancelled`、`failed`、缺少读取许可、工具不可用或无法记录核查 | `stop` | 停止这条路径，保留已有信息 |
| `conflict`、`needs_user` 或已经回答但仍显示需要人 | `main_review` | 核对冲突或实际需要，避免再次提问 |
| `pending`、正在等待答复 | `wait` | 等待新的依据 |
| 两个分支都是 `hold` | `hold` | 不查设备 |
| `already_checked`、核查已发出、结果已留下或曾中断 | `review_previous` | 复核原回执，历史提示不能当作当前验收 |
| `unknown` 或 `reported_success`，两种答案会改变下一步，且其他条件都满足 | `read_package_once` | 按返回的 `revision` 展开原文，再核对目标和当前授权。确有必要才显式调用一次 `mobile_health` |

过期、接管、变更或清除都停止。执行时会复核工作槽和核查记录。返回 `status=skipped` 表示本次没有发出设备查询，按 `reason` 和 `recovery.next_check` 处理。若未满足时选择了 `review_install`，返回的下一步为 `check_original_install_result`。一次读取只能证明当时的包状态。即使版本匹配也不能直接宣告原任务完成。

同一份本地 SQLite、完全相同的项目路径与操作编号、原截止时间内，带 `decision` 的调用会竞争一次核查机会。先记录开始，再尝试读包。中断可能只留下在途标记，甚至没有发出命令，此时仍保留未决。清除工作槽不会重置次数。已发出后，改变请求值或换槽不会释放机会，JSON 对象的键顺序不影响判断。不要换编号重试旧动作。另一个数据库、路径别名、旧参数调用或直接使用 ADB 都不受这项约束。

第一次受保护的包读取才会创建本机 `install_probes` 表。该表仅存项目与操作编号的组合摘要、完整请求摘要、截止毫秒和四态结果。摘要使用 SHA-256，不提供加密保护。表内不存包名、设备号或版本原文。原有工作槽仍保存完整目标。预览不清理记录，后续成功申请才清理过期行。最多同时保留 4096 条有效记录，满时停止新增。工具没有发送提醒的功能，也不会阻止其他应用发消息。

### 何时才打扰人

只有原安装器或已获准的最小观察明确显示需要本机用户决定，且同一事项尚未问过，才由主 Agent 考虑提示一次。若需要查 UI，另核授权后选择已有的定向工具。包未列出、只看到旧画面、用户没看到弹窗，都不足以推出需要点按。

> 安装器正在等这台设备的使用者确认。请核对它显示的应用和来源，由你决定是否继续。操作后我会再查结果，不用回传截图。

等待回答期间不要再次催问。用户拒绝或接管就停止。记录原会话给出的答复和原工作是否已继续。没有独立结果时保留未决。

## 桌面与通用回执

- `desktop_verify` 延续 v0 枚举。可能已经发出的动作未达预期时，`recover=replan`。若未变化或变化未知，`recovery.next_check=desktop_verify`。若已偏离，先看 `desktop_snapshot`。组合工具的调用超时也先核查，旧脚本给出的事后 `retry` 会被归一化。动作前的目标未找到仍能提示重试定位。见[桌面决策表](../design/LINUX_COMPUTER_USE.md#recover-decision-table)。
- AT-SPI 读取失败、控件顺序不确定、窗口服务出错都不能证明目标消失。缺少可靠的阴性证据时旧脚本需要一同更新。读到当前状态无法归因于某一次点击。
- `ab-world-core` 的计划可选 `expected_after`。`target` 和 `required` 分别指定对象和预期状态，两组字段都要非空且不可重合。目标必须来自 `arguments`。只支持扁平字段的精确匹配。时效上限沿用 60 秒，具体值由任务确定。例如要确认 A 已保存，可以预先约定 `{"source":"local_store_read","target":{"item":"A"},"required":{"saved":true},"max_age_ms":1000}`。
- 构造回执时，`execution.plan_id` 必须指向该计划，`execution.dispatched_at_unix_ms` 和 `outcome.checked_at_unix_ms` 与观察使用可比较的时间基准。有效采集时刻必须晚于派发，读回时间不得晚于核查。设备、来源、格式、版本单调性、有效期、目标和预期字段都要通过。同版本的新观察可以成立。
- 旧 JSON 计划仍可预览，缺判据的回执不能通过复验。Rust 结构体字面量需补 `expected_after`，只预览可传 `None`。恢复时用 `receipt.is_verified_for(&current_plan)` 对照当前计划，不单看历史布尔位。该方法检查已有证据与当前计划的一致性，仍须另核当前权限和实时状态。纯函数无法认证来源或跨设备校准时钟。默认关闭的 P4 不会因这些修改自动启用。

## 本地复验

在仓库根目录使用实盘 Cargo 目录。命令使用隔离的模拟 ADB 和临时工作记忆。测试脚本只需要 Python 标准库。无需接手机或运行模型。

```bash
cargo test --locked -p ab-world-core
cargo test --locked -p ab-store --no-default-features --lib -- install_probe memory_peek_is_exact_and_mutates_no_access_or_retrieval_telemetry
cargo test --locked -p ab-bridge --no-default-features --features embodiment-runtime-p4 --lib -- work_focus work_memory desktop_verify desktop_semantic_task desktop_recovery mobile::install_check mobile::install_report embodiment_runtime embodiment_p4 mobile_health mobile_install_apk
python3 -B -m unittest discover -s tests -p 'test_desktop*.py'
cargo build --locked -p ab-bridge --no-default-features --bin agent-bridge
python3 -B scripts/eval/mobile_install_recovery.py --binary "${CARGO_TARGET_DIR:-target}/debug/agent-bridge"
python3 -B scripts/eval/work_memory_focus.py --binary "${CARGO_TARGET_DIR:-target}/debug/agent-bridge"
python3 -B scripts/eval/install_decision.py --binary "${CARGO_TARGET_DIR:-target}/debug/agent-bridge"
```

模拟记录 `adb_reads`、`elapsed_ms`、摘要和返回值长度。字节数不代表模型 token，模拟耗时不能用于推断真人节省的时间。自然任务另记原本要做的事、不同答案会改变什么、首次有效动作、人工中转、重复副作用、独立结果和未决事项。没有合格任务时比例未定义。

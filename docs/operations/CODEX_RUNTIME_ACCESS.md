# 在隔离环境检查 Codex 到 Agent-Bridge 的接入

本地编译完成后，先确认 Codex 通过原启动器实际执行了哪个文件。工具总数相同，输入参数也可能不同。已有的 MCP 连接可能继续使用旧进程和旧声明。

## Linux 本地复验

在仓库根目录准备以下路径，使用已核对来源的本地程序。需要 Python 3.11 以上、bubblewrap 和可用的非特权用户命名空间。

- `PREVIOUS` 指向原来的 agent-bridge.real。
- `ROUTE` 指向最小化的测试 TOML。仅保留 `[mcp_servers.agent-bridge]` 和其 env，command 为原启动器绝对路径，args 为 ["mcp"]。启动器应支持默认读取临时 HOME 下的 .local/bin/agent-bridge.real 和通过 AGENT_BRIDGE_REAL_BIN 指定程序。
- env 内保留实际的 AGENT_BRIDGE_CLIENT、AGENT_BRIDGE_TOOLSET、AGENT_BRIDGE_TOOL_PROFILE。用 AGENT_BRIDGE_REAL_BIN 和 AGENT_BRIDGE_RUNTIME_ASSET_DIR 指定候选程序和同版脚本目录的绝对路径。正向模拟查询要求测试环境允许执行模拟器。不要复制凭证。
- 以下路径应在 /tmp 和 /run 以外。脚本会检查网络和 USB 隔离，临时 HOME 和数据库由脚本创建。宿主文件系统只读挂载，只使用可信的启动器和构建。

```bash
set -euo pipefail
umask 077
scratch=$(mktemp -d "$HOME/.ab-check.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
timeout 75s bwrap --unshare-all --die-with-parent --ro-bind / / \
  --dev /dev --proc /proc --tmpfs /tmp --tmpfs /run \
  --bind "$scratch" "$scratch" --chdir "$scratch" \
  --clearenv --setenv PATH /usr/bin:/bin \
  /usr/bin/python3 -B "$PWD/scripts/eval/codex_runtime_access.py" \
  --previous "${PREVIOUS:?}" --config "${ROUTE:?}" --scratch "$scratch"
```

## 如何读结果

以进程退出成功和标准输出的最终 JSON 为准。标准错误的工具列表仅用于定位中途失败。脚本通过 /proc 核对实际程序，比较声明并检查旧工具是否保留。查看 changed 并人工评估已有调用是否受影响。

在同一临时数据库内，旧程序写入合成任务，新程序验证禁止执行和预览路径，用模拟 ADB 查询一次。回到旧程序读取原任务，再连新版时应复用结果。负例单独使用临时库。added_db_objects 列出新增对象，回退启动路径不删除这些对象。

这组检查只覆盖启动器和本地 MCP。还需用实际客户端的新连接验收工具声明和无设备调用。已有连接未重新协商之前，继续遵守原声明。真实跨设备任务收益另行记录。

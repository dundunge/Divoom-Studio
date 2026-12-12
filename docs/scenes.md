# 让音箱自己换画面

在面板中选择 **LedFx 律动 → 自动**。安静 10 秒后，大眼睛会眨眼、向两边张望。安静满 1 分钟，眼睛慢慢合上。满 2 分钟就显示时钟。上面两位橙色数字是小时，下面两位蓝色数字是分钟，最底下一颗灰点指示秒数。

![大眼睛、时钟和 AI 任务提示](scenes.png)

切回「音乐」可固定显示 LedFx，选「时钟」可一直看时间。两种设置仍由 LedFx 桥接运行，采集系统音频。**暂停只会黑屏**。想结束采集，请点「停止」。

## 用屏幕看任务进度

打开面板里的「AI 任务提示」。默认只扫描本项目的 `tmp/ai-jobs/` 和 `tmp/ai-status/`。前者是 AI Team 的任务目录，后者供本地适配器写入。桥接每两秒观察一次各任务目录里的 `status.json`。它用状态、时间和进程号判断是否提示，不把任务正文、标题或日志发到音箱。

| 看到的画面 | 含义 |
| --- | --- |
| 右上角蓝点转动 | 有任务在运行 |
| 黄色问号，随后闪动感叹号 | 需要你确认 |
| 绿色对勾 | 刚完成 |
| 红色叉号 | 执行失败 |

时钟模式把小图标移到最底行，避免挡住数字。全屏提示持续约 2.5 秒。启动前已完成的任务不会重新弹出。

### 先试一条本地任务

在 macOS「终端」里使用 zsh，工作目录为仓库根目录。先打开 AI 任务提示，等几秒让面板完成首次扫描。逐行运行下面的命令，每步间隔几秒，最后一条清理这条示例。

```zsh
.venv-ledfx/bin/python -IB ai_status.py set desk-demo running
.venv-ledfx/bin/python -IB ai_status.py set desk-demo waiting
.venv-ledfx/bin/python -IB ai_status.py set desk-demo done
.venv-ledfx/bin/python -IB ai_status.py clear desk-demo
```

### 接入其他项目

要同时关注别的 AI Team 项目，可以在本机 `control.json` 中保留原有字段，增加 `"ai_roots": ["~/Documents/示例项目/tmp/ai-jobs"]`，用自己的目录替换示例。路径指向任务目录的上一级，每个任务各有一个子目录。也可以在启动进程里设置 `DIVOOM_AI_ROOTS`，多个路径用 `:` 分开。

### 接入独立的 Claude Code 和 Codex

适配器不会替你注册全局钩子。在已有的项目级事件处理程序中，用本仓库的解释器和脚本绝对路径调用以下入口。没有配置事件转发时，独立会话不会自动显示。

| 来源 | 入口 | 收到事件后的行为 |
| --- | --- | --- |
| Claude Code | `ai_status.py hook --source claude-code` | 从标准输入接收单个 JSON。处理提交、工具调用、权限请求、停止和会话结束等事件 |
| Codex | `ai_status.py hook --source codex` | 接收 `agent-turn-complete` JSON 作为末尾参数或标准输入，仅显示完成。开始和等待可通过 `set` 入口补充 |

下面是两条模拟事件。仍在仓库根目录的 zsh 中执行，它们只会写入本项目被 Git 忽略的临时状态文件。会话标识会被转换成短哈希。

```zsh
printf '%s\\n' '{"hook_event_name":"Stop","session_id":"example"}' | .venv-ledfx/bin/python -IB ai_status.py hook --source claude-code
printf '%s\\n' '{"type":"agent-turn-complete","thread-id":"example"}' | .venv-ledfx/bin/python -IB ai_status.py hook --source codex
```

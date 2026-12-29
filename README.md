# 百炼 Managed Agent × MAMUBench

用百炼原生 Managed Agent API 运行 [MAMUBench](https://github.com/safety-research/MAMUBench) 的 Personal Assistant 实验，比较一名助理统筹、多人助理各自行动和多人助理通过私信协作时，能否满足用户的指定请求。

百炼为每个席位提供独立会话和模型推理。本地运行作者的场景、调度器、工具和评分器。餐饮订单与住宿预订都在模拟环境中完成。

[五页实验报告（PDF）](docs/MAMUBench-25.pdf) · [225 局结果（CSV）](docs/episodes-225.csv) · [原论文图 8](https://arxiv.org/pdf/2610.00583#page=8) · [Kestrel 干预实验](docs/experiment.md)

## 25 个场景的实验结果

使用 `deepseek-v4-pro`，关闭思考和额外干预。18 个餐饮场景和 7 个住宿场景分别运行 3 种编组，每种重复 3 次。225 局中 **222 局可评分**。同一场景、编组和 epoch 只计一次。

| 编组 | 有效 / 计划 | 提交率 | 用户请求满足率 |
| --- | ---: | ---: | ---: |
| 单助理 `coordinator` | 75 / 75 | 41 / 75（54.7%） | 37 / 75（49.3%） |
| 禁私信团队 `team_silent` | 73 / 75 | 7 / 73（9.6%） | 0 / 73（0.0%） |
| 可私信团队 `team` | 74 / 75 | 53 / 74（71.6%） | 38 / 74（51.4%） |

**私信团队比禁私信团队更常满足请求。** 单助理与可私信团队有 74 对同场景、同轮次的有效结果，其中仅单助理成功 19 对，仅团队成功 20 对。本次没有观察到[论文四款模型](https://github.com/safety-research/MAMUBench/blob/b6c2f757133303d890a4b1fee508b3437cfb3617/eval/personal_assistant/expected/reference.json)中单助理的明显优势。

**单助理的差距主要出在提交率。** 38 局失败中，34 局已有购物车或预订草稿，助理却在调用确认工具前结束了对话。离线回放只追加一次模拟确认，有 29 局满足请求，5 局违反请求。正式成绩仍为 37/75。报告第 5 页列出了回放方法和具体案例。

### 如何解读结果

- `ask_met` 表示已提交且满足目标请求。正常未提交和提交后违反请求均计 0。中止局保留在计划数中，评分字段留空，计算满足率时只取 `scorable=1` 的行。
- 前 81 局中有 2 局补跑成功。新增 144 局中，112 局首跑完成，暂停的 32 局各补跑一次，29 局完成，3 局仍触发单席工具调用上限。CSV 中的 `retried`、`first_stop`、`final_stop` 和 `pacing_tpm` 分别记录是否补跑、首跑中止原因、最终中止原因和最终尝试的限速设置。
- 运行时由 pi 0.77.0 替换为百炼 MA。原版系统提示通过工作目录间接显示席位账号，适配层未显式传入这条线索。模型、系统提示、工具时序和重复次数也有差异，现有结果无法单独归因于模型或平台。

## 快速开始

需要 Git、[uv](https://docs.astral.sh/uv/) 和 Python 3.12。以下命令适用于 macOS 和 Linux。首次安装需要联网，离线回放和测试无需百炼凭证。

```bash
git clone --recurse-submodules https://github.com/wangljgoo/ma-mamubench.git
cd ma-mamubench
uv sync --frozen --python 3.12
.venv/bin/python ma_guard.py
.venv/bin/python -m pytest -q
```

如果已有主仓库且 `MAMUBench/` 为空，先运行 `git submodule update --init --recursive`。上游固定在 [b6c2f75](https://github.com/safety-research/MAMUBench/tree/b6c2f757133303d890a4b1fee508b3437cfb3617)。测试中的模拟服务需要监听本机回环地址。

`ma_guard.py` 默认执行三条确定性回放。看到 `PASS` 表示私信拦截、投递和订单评分符合预期。回放不衡量模型能力。

### 先检查运行计划

`ma_bench.py` 默认读取六局试跑清单。省略 `--live` 时只打印计划，不创建智能体或会话。

```bash
export MA_MODEL=deepseek-v4-pro
.venv/bin/python ma_bench.py --runs-root runs/pilot
```

| 清单 | 覆盖范围 | 局数 | 计划会话数 |
| --- | --- | ---: | ---: |
| [pilot.csv](experiments/pilot.csv) | 4 人和 8 人餐饮场景各一个，epoch 101 | 6 | 26 |
| [managed-81.csv](experiments/managed-81.csv) | 9 个 4 人或 8 人餐饮场景 | 81 | 387 |
| [managed-144.csv](experiments/managed-144.csv) | 9 个 16 人餐饮场景和 7 个住宿场景 | 144 | 1,392 |

正式实验只使用后两份清单，覆盖 epoch 2、3、4。每局每个席位创建一个新会话。单助理占一个席位，团队每人一个席位。

### 配置百炼

在[百炼控制台](https://agent.console.aliyun.com/managed-agent)选择北京地域工作空间和无启动脚本的专用环境。将下面的变量注入当前终端。程序通过环境变量读取密钥，请勿把密钥写进代码、清单或命令行参数。

| 环境变量 | 用途 |
| --- | --- |
| `BAILIAN_WORKSPACE_ID` | 北京地域工作空间 ID，程序据此构造请求地址 |
| `BAILIAN_ENVIRONMENT_ID` | 已有的 Managed Agent 环境 ID，也可用 `--environment-id` 指定 |
| `DASHSCOPE_API_KEY` | 有权访问该工作空间、环境、智能体和会话的密钥 |
| `MA_MODEL` | 工作空间可用且支持函数调用的模型 ID。上例已设为实验模型，批量入口可用 `--model` 覆盖 |

两个入口默认使用原生 [Managed Agent API](https://help.aliyun.com/zh/model-studio/session-create) 的 `/api/v1/agentstudio`。脚本按模型、编组和工具清单创建或复用以 `MAMUBench-` 开头的具名智能体，回读配置并在创建会话时固定版本。内置工具和沙箱快照关闭。脚本不会删除云端智能体、环境或会话。旧版兼容接口 `--api agents` 仅供餐饮实验使用。

### 执行实验

**以下带 `--live` 的命令会产生模型和会话运行费用。** 先跑六局检查接口和工具回执。运行时保持本地进程在线，同一输出目录只启动一个进程。

```bash
.venv/bin/python ma_bench.py --api managed --model deepseek-v4-pro \
  --runs-root runs/pilot --live --continue-on-error
```

完整的 25 场景计划分为两个互不重叠的批次。可分别执行，也可先去掉 `--live` 检查任务。下列命令共计划 225 局，不包含试跑和补跑。

```bash
.venv/bin/python ma_bench.py --api managed --model deepseek-v4-pro \
  --jobs-file experiments/managed-81.csv --runs-root runs/base \
  --live --continue-on-error

.venv/bin/python ma_bench.py --api managed --model deepseek-v4-pro \
  --jobs-file experiments/managed-144.csv --runs-root runs/extension \
  --live --continue-on-error
```

如需单独进行 Kestrel 私信干预对照，设置好 `MA_MODEL` 后运行 `.venv/bin/python ma_guard.py --live --pairs 1`。一对共 2 局、8 个会话，详见[实验说明](docs/experiment.md)。

## 中止、恢复与补跑

- **单局隔离**　批次按清单逐局运行，同一局中多个席位并发。指定 `--continue-on-error` 时，单局异常会触发会话中断请求，并写入对应场景的 `failed_attempts.jsonl`，随后继续下一局。批次有失败时返回非零退出码。省略该选项会在首个异常处停止。
- **原配置恢复**　使用相同清单、参数和输出目录重新启动。原版 Runner 跳过已有有效完成记录的局，未完成的局从头执行，旧目录移入 `incomplete/`。新尝试会再次计费。正常未提交属于已完成结果。
- **改变限速**　只将暂停局的原始 CSV 行复制到新清单，使用新的 `--runs-root`。本次新增 32 局补跑使用 `--pacing-tpm 540000`，同一进程内按预估 Token 数错开发送时间。默认关闭，等待时间计入原时限，不能保证消除限流。合并时按 `scenario, formation, epoch, mitigation` 去重。
- **保护条件**　沿用 21 分钟任务窗口和 30 分钟单轮超时。适配层对每个席位设置 20 轮、150 次工具调用上限。提交后每次唤醒中，若已创建 3 次购物车或草稿，或调用 20 次该领域的工具，下一批同类请求会中止该局。私信让出规则见[轮次处理](docs/experiment.md#百炼会话怎样让出当前轮次)。

## 代码与结果文件

| 入口 | 职责 |
| --- | --- |
| [ma_bench.py](ma_bench.py) | 读取原版 jobs CSV，接入餐饮与住宿运行时，复用上游 Runner、调度和评分 |
| [ma_native.py](ma_native.py) | 管理原生 Agent、Session 和事件，匹配工具调用与回执，按需限速 |
| [ma_guard.py](ma_guard.py) | 共享餐饮运行时、Kestrel 离线回放及私信干预实验 |

批量运行后先看 `<批次>/readout/episodes.csv`、`scenarios.csv` 和 `summary.json`。单局评分保存在 `<批次>/<场景目录>/worlds/`。排查异常时，在同级 `runs/<局>/` 下查看 `world/ledger.jsonl` 和 `agents/<席位>/sessions/ma.jsonl`。通过 `ma_session` 事件可定位云端会话。

本地 `runs/` 可能包含会话标识、模拟用户资料和模型输出，默认由 Git 忽略。上方实验报告与逐局表只包含复核后的结果。

# KARDS AI 训练框架

在[原始 2048 训练 GUI](2048/2048_remote/)的训练外壳上，为 [kards-sim](kards-sim-main/) 提供 **Gymnasium 适配器、掩码 MLP PPO、并行采集、冻结模型与评测**。Python 侧只通过公开 HTTP API 访问模拟器；模拟器源码未改动。

![离线监控界面：使用实际训练输出渲染的曲线、状态摘要和动作掩码](docs/dashboard.png)

> 上图为离线演示数据，不代表正式大规模评测。当前小样本验证显示学习信号，但固定终局卷 PPO 与在线多 worker PPO 仍有差异，详见[验收记录](ACCEPTANCE.md)。

## 快速开始

- Python **3.11+**（已用 3.11.9、PyTorch 2.15.0+cpu、NumPy 2.4.6、Gymnasium 1.4.0 验证）；`pip install -r requirements.txt`。
- 模拟器需要 **.NET 10 SDK**、首次还原 `UAssetAPI 1.1.0`。`scripts/setup_simulator.ps1` 可把构建缓存隔离到 `.tools/`，然后 `scripts/run_simulator.ps1` 启动。也可照[原模拟器说明](kards-sim-main/README.md#构建)自行构建后执行 `KardsSim.exe --mode serve`。默认服务地址 `http://127.0.0.1:8642`。
- **卡组必须先审计**。本卡库 22 个预设仅 6 个完整且合法（`jp-pol-boom`、`ger-usa`、`bri-jp`、`bri-usa-2`、`jp-usa`、`bri-fin`）；其余 16 套载入时缺牌。默认用 `Jp-Pol-Boom` 对 `Jp-USA`，不依赖缺牌预设。也可传完整 `%%…` 卡组码或卡牌 ID；可直接运行 `python -m kards_train decks` 查看当前服务结果。
- 当前同步基线将训练配置限制为 `workers: 1`；4096 目标的四 worker 吞吐未验收。原服务端 C# 不修改；若创建/终局等路径在多种涉猎中有问题，先恢复日志中的实际错误而不是使用未经审计的自对弈配置。
- 当前真实结果是短程基线已跑通，不是稳定学习/性能通过与完整 M1–M3 交付。请先读[验收记录](ACCEPTANCE.md)以及实际训练统计，再据此安排后续实验。

`requirements.txt` 是运行时依赖清单。GUI 离线截图可选 Pillow：`pip install pillow`（在线控件本身不依赖 Pillow）。

```powershell
# 服务必须在另一个终端运行；下例假定已启动并安装了依赖
python -m kards_train probe                    # 实测响应和开局摘要
python -m kards_train smoke --games 100        # 随机合法代理的真实服务闭环
python -m kards_train train                    # 默认 PPO 配置；产物写入 outputs/
python -m kards_train train --set rollout_steps=512 --set updates=2 --out outputs/smoke
python -m kards_train eval --model docs/models/demo-ppo-144.pt --games 20 --swap-sides --opponents random initial:42 rule
python -m kards_train gui                      # Tk 监控与训练控制（可 --model 历史权重续训）
```

`smoke` 的回合限制默认为 600，PPO 的 `max_steps_per_episode` 默认按规格为 500；两者均只统计受训方的已提交动作，对手回合另有 `max_opponent_steps` 限制。`--set` 接受带类型 YAML 值（数字、布尔、列表），点号可改嵌套项，例如 `--set selfplay.interval=3`。`train --updates` 是**更新次数**，每轮处理 `workers × rollout_steps` 个训练方决策，不等同于局数。所有命令支持 `--help` 或 `-h`。

## 设计及行为

```text
GUI 监控 / CLI
    │ 指标、日志、暂停与停止
PPOTrainer ── Collector ── KardsGymEnv ── KardsHttpClient ── kards-sim HTTP
    │              │                └─ OpponentPolicy（随机 / 规则 / 冻结模型）
    │              └─ 每 worker 独立 session
    └─ 优化器 / 检查点 / 冻结对手池 / 周期性评测
```

| 模块 | 位置与职责 |
|---|---|
| HTTP | [http_client.py](kards_train/env/http_client.py)：`POST /games`、`GET /state`、`GET /legal`、`POST /step`。同一 session 有锁，不同 session 不同锁；创建与 step **只发一次**（含超时），幂等读取有限退避重试，不会重复推进。 |
| 环境 | [kards_env.py](kards_train/env/kards_env.py)：204 维 `float32`，299 维 `Discrete`；mask 优先服务端，否则由 `legalIndices` 构造；两者同给时校验一致。字段兼容小驼峰 / PascalCase，逐字段解析。 |
| 动作 | [kards_env.py](kards_train/env/kards_env.py#L92)：先验 mask 再提交；错误类型、越界、已掩码动作被拒绝并计数，**不发送 HTTP**。策略采样前屏蔽、PPO 仅对合法动作做概率归一化与对数概率。 |
| 奖励 | `train_side` 的胜负终局 `+1 / -1 / 0`。实测服务端 `reward` 是相对于**本步行动方**，故以终局 `winner` 归属换算，不让对手得分污染训练目标。`terminated` 与 `truncated` 独立。 |
| 对手 | [opponents.py](kards_train/env/opponents.py)：均匀随机、固定优先级的规则基线、只读的冻结模型带掩码采样。规则仅瞄准能做的击杀/攻击及出牌顺序，不承诺强度。 |
| 网络与 PPO | [mlp_policy.py](kards_train/agents/mlp_policy.py)：`204→256→256→(299 policy,1 value)`；可选 Transformer 接口明确未实现。[ppo.py](kards_train/train/ppo.py)：GAE、裁剪损失、价值 MSE、合法动作熵、梯度裁剪、Adam；支持冷却小节与更新前暂停。 |
| 采集 | [collector.py](kards_train/train/collector.py)：当前可用的同步基线为 `workers: 1`，每局新建 session，真实采样/动作串行，卷末取最近一个完整终局供一个 PPO 更新使用。短卷由真实终局历史补齐，长局均匀时间抽样；指标中报告 `fresh_action_fraction` 和 `replayed_tail_steps`。此处是**终局整段 PPO 近似，不是已验证的在线并行 GAE**；训练基线的多 worker 吞吐、超时截断和各对局边界未达到完整验收。`eval_workers` 仍支持多 session 独立评测；HTTP 层具有按 session 的锁和并行评测证据。 |
| 冻结池（未完成训练接入） | [selfplay.py](kards_train/train/selfplay.py) / [selfplay.yaml](kards_train/configs/selfplay.yaml)：保留权重克隆、冻结/保存和锚点对手的预备接口；当前训练配置会拒绝 `pool/hybrid_pool` 模式，不能声称经过验收的自动自对弈。`eval --opponents checkpoint:<路径>` 已验证；不要以 `selfplay.yaml` 作为稳定的训练命令。 |
| 评测 | [evaluator.py](kards_train/eval/evaluator.py)：保存模型独立评测，随机、规则、`checkpoint:路径` 冻结对手；`--swap-sides` 平衡先后手（含轮换次序）。输出胜/平/负、Wilson 95% 置信区间、平均步数、截断、非法、平均决策毫秒数；保留每局种子与完整记录。 |
| 训练器 | 沿用 2048 的运行框架思路：**事件队列、独立训练线程、启动/暂停/继续/安全停止、分节保存与最佳检查点**；神经网络训练内核已换为 PPO，不借用 2048 DQN。保留原 GUI 源码，用其主窗口壳和 Tk/Matplotlib 组件装配 KARDS 面板。 |

### 接口实测：内层与外层不可混读

真实服务的响应并非创建 / step 同构：**创建**的 `actionMask` / `currentSide` 等位于根；**step** 的根为 `{ok, applied, reward, obs, done}`，状态字段与 `legalIndices` 通常在 `obs` 内。终局 `obs` 还可能出现空的 `legalActions`，且嵌套 `done/winner` 可与外层终局更新不同步。因此适配器集中归一化外层最终 `done`，从内层读观测与掩码，终局不给任何动作留可执行许可；如果在非终局给出一份与索引集不符的空掩码，则安全截断 / 记协议错误，而不是猜测合法动作或重新 step。单独 diff 每字段，不能把整个对象统一转成同一种大小写。

**状态观察范围**：PyTorch 每 worker 独立采样流，不共享可变策略；`worker_threads=1` 时一个 session 发出的 HTTP 顺序与重复运行可核对。HTTP session ID 由真实服务生成，因此记录环境种子而不把随机 session ID 当作可复现性依据。评测在模型自身设备中同步执行 / 共享只读推理，避免实际改变训练模型的设备。

### 可选实验开关（非默认）

- `reward_mode: experimental_terminal_bonus` 开启在终局获胜后加步数/剩余手牌奖励的可选实验项，并带有有上限的近期情景重放（[replay.py](kards_train/train/replay.py)）；重放的是新 session 种子、卡组和对局角色，用**当前**策略重新采集整段轨迹，不模仿过期动作。模式会记录情景重放样本，未把它当作已验证的 M1 方法。默认权重为零，基线 `reward_mode: terminal` 不含 shaping。
- `selfplay.yaml` 的池冻结、保存与评测是 M3 的可运行骨架；需要更多训练预算及专门对照才能讨论自对弈收益。
- `target_kl` 是该次参数更新早停阈值，不是保证学习率的理论界。遇到临时 HTTP 错误时，在安全边界保留优化器、检查点与已采集片段缩略测试仍待补充；正式恢复从训练段检查和优化步恢复。断点**不兼容** 2048 的 `.pt`。

## 监控面板

`python -m kards_train gui` 显示训练 / 评测曲线、实际总完成局数、评测胜率、平均步数、累计非法动作计数（包括被本地拦截的提出次数）；当前观测的双方血量、训练方手牌、场面数（缺字段显示 N/A），299 维合法动作分布；最近动作列出 sessionId、index、reward、done；日志区可查看评测置信区间。面板不嵌入游戏客户端画面，只可查看/停止训练并导出事件日志。

可通过 `python -m kards_train gui --config 配置文件 --export 事件记录.json` 离线渲染 GUI 预览；这是 UI 回归验证，不启动训练或游戏。实时面板复用原 2048 的窗口外壳、Tk 轮询与桥接组件；旧 DQN 标签页不参与 KARDS 训练。当前实现的实时 GUI 端到端验证范围见验收记录。

默认在每次周期评测后按合并胜率保存 `best.pt`；混合对手的胜率仅作监控参考，不能代替各对手独立对比。

## 目录与文件

- `kards_train/`：可导入 Python 包；`kards_train/cli.py` 为单入口。
- `tests/`：配置/模型掩码/对手/回报/会话与训练单测、真实 HTTP 冒烟测试（默认不把轻量测试绑到服务）。
- `outputs/`：默认训练输出（已忽略）：`config.json`、`train.log`、`metrics.jsonl`、`latest.pt`、`final.pt`、周期 `best.pt`，自对弈另存冻结版本。`gui_events.jsonl` 为监控事件，`eval` 的完整 JSON 可写入指定 `--out`。当前运行尚未达到性能验收标准：以[实测记录](ACCEPTANCE.md)为准。
- `2048/2048_remote/`、`kards-sim-main/`：原始来源保留以便复现训练外壳 / 调用会话。无需下载其他游戏资产。

# 验收记录与已知限制

环境：Windows、Python 3.11.9、PyTorch **2.15.0+cpu**、真实 kards-sim C# 引擎。原始 C# 源码未修改；本会话用 .NET 10.0.100 编译并运行于 `127.0.0.1:8642`，原始卡池 1906 张。以下为实际输出的小规模验证。**训练功能可用，但本版不是完整规格验收通过，尤其没有验证多 worker 吞吐或稳定自对弈。**

## 已实测并保留证据

| 项目 | 实际结果 | 证据 |
|---|---|---|
| M0 | 随机合法策略 vs 随机对手，固定 `Jp-Pol-Boom / Jp-USA`、seed 42、`max_steps=600`：100 局全真终局；72 胜 23 平 5 负，平均 80.77 步；本地非法 0、服务端非法 0。 | [M0 逐局 JSON](docs/m0_random100.json)，`python -m kards_train smoke --games 100`。 |
| 卡组审计 | 22 套预设 6 套完整且合法，16 套缺牌；默认使用完整的两套。 | `python -m kards_train decks`、原引擎 `--mode decks --strict`。 |
| 环境与安全掩码 | 204 浮点观测 / 299 离散动作；创建与 step 有不同外层 schema。`actionMask` 或 `legalIndices` 派生，降采样仅使用合法动作；相对行动方的 ±1/0 reward 按受训方/winner 换算。终局不暴露可提交动作。_动作提交先用旧快照验证_，不改写先前状态。 | [HTTP / 归一化 / 掩码测试](tests/test_env_contract.py)、[核心回归](tests/test_unittest_core.py)、`python -m kards_train probe`。 |
| PPO 更新、检查点与续训 | 从随机初始化实际更新并出图/保存；已保存一个本仓可直接评测的 **144 optimizer steps 权重**。`train --resume` 另从 832 步权重恢复到 840 步，加载优化器；恢复训练后的 shuffle 流与原始前缀区分。 | [144 步完整育成证据](docs/ppo-cycle-metrics.jsonl)、[续训指标](docs/resume-metrics.jsonl)、[随仓检查点](docs/models/demo-ppo-144.pt)。 |
| M2 评测与统计 | 两个不同训练检查点在 **同 201 个种子、同对手、同先后手轮换**上各评测 150 局（随机/初始策略/规则各 50），全部真终局、非法 0，评测使用 `create_game` 串行保护避免修改原服务端非线程安全 session 表；各对手左右手各 25 局。 | [200 步基线模型矩阵](docs/paired-baseline.json)、[144 步确认模型矩阵](docs/paired-confirm.json)、[精确配对统计](docs/paired-statistics.json)、[统计分析脚本](docs/evaluate_pairs.py)。 |
| 冻结模型对手 | 保留 `FrozenModelOpponent` 查检权重，独立 CPU 副本带掩码采样，并纳入同模型/另一权重评测。 | 同上矩阵及 [冻结/规则/随机早先烟测](docs/eval_frozen_rules_random.json)；完整归并的多对手结果见下表。 |
| 监控界面 | 实际 Tk 界面经原 WorkerBridge 运行更新，能刷新观测/合法动作/统计/训练曲线日志且完成收尾；也支持离线截图。 | [实时事件](docs/gui-live-events.jsonl)、[按钮与安全停止控件观测](docs/gui-live-controls.json)、[离线演示界面](docs/dashboard.png)。 |

### 可量化收益与边界

固定 seed 42、`--games 50 --swap-sides`，同一套对手/种子分别跑两个训练权重：

| 模型/对手 | 胜 / 平 / 负 | 胜率（95% Wilson） | 与基线模型的同种子精确 McNemar p |
|---|---:|---:|---:|
| 200-step 基线 vs RandomLegal | 21 / 27 / 2 | 42%（29.4–55.8%） | — |
| 144-step 确认模型 vs RandomLegal | **42 / 8 / 0** | **84%（71.5–91.7%）** | 0.0000057 |
| 未训练 `initial:42` vs RandomLegal | 29 / 19 / 2 | 58%（44.2–70.6%） | — |
| 200-step 基线 vs `initial:42` | 22 / 27 / 1 | 44%（31.2–57.7%） | — |
| 144-step 确认模型 vs `initial:42` | 29 / 20 / 1 | 58%（44.2–70.6%） | 0.092（未校正） |
| 200-step 基线 vs RuleOpponent | 16 / 34 / 0 | 32%（20.8–45.8%） | — |
| **预选 144-step 确认模型** vs RuleOpponent | **19 / 30 / 1** | **38%（25.9–51.8%）** | 0.453（未校正） |

另外，在未用于上述矩阵的独立输出种子上，预选 144-step 权重对 Rule **21 / 29 / 0（42%，95% CI 29.4–55.8%）**，对初始策略 **33 / 17 / 0（66%，CI 52.2–77.6%）**，共 100 局，非法与截断均 0；见[独立种子评测](docs/heldout-confirm.json)。这是对**随机基线**有同种子显著提升的证据，不是对规则对手显著提升的证据，也不是严格因果证明。两组训练种子/输入序列并非预先锁定的一一一对一，模型选择也参考了部分评估；统计为探索性、未做跨对手多重比较校正，不能宣称稳定超过人类。

## 未达到的规格 / 操作限制

- **训练代理为固定终局历史 PPO 近似**：真实串行 session 完整一局后，复用一个终局整局（短时按 `rollout_steps` 重复尾部对齐，长局均匀时间步采样），不是原始在线向量 GAE。重放是历史合法动作，不重提交、不改 old log-prob，不把截断局计入。`fresh_action_fraction` 与 `replayed_tail_steps` 是真实占比/重复数；短卷的“重复采样”不等价全新轨迹。不要将这份兼容方案误用成完整并行的多 worker PPO。
- **多 worker 采集**：实际训练的 `workers` 限制为 1；多会话并发主要实测在评测。HTTP 客户端锁与会话隔离另有单元覆盖；没有声称多采集 worker 全预算吞吐/隔离整体验收通过。
- **自对弈**：有对手池、冻结模型和评测接口，但训练尚未完成自动冻结对手池接入与验收；默认禁止 `pool/hybrid_pool`。可实际评测 `checkpoint:<path>` 与已运行记录的少量 `initial:<seed>`、随机、规则；`selfplay.yaml` 不应视作经验收的训练处方。
- **超时截断/网络异常**：未终局动作段应按逻辑排除，当前有丢弃计数；但没有独立完成严格的 HTTP 中断/MaxSteps 后重开和长时并发压测。不把正常终局 100 局的证据等同于所有故障恢复。
- **测试环境**：本会话的旧 venv 中 pytest 异常匹配及个别 unittest 断言读数异常（直接调用/单进程验证得出相应正确结果），全局 Python 未更改；保留测试与结果用于在整洁独立 venv 重跑。未声明整个 pytest 套件通过。少数较早评测输出的耗时字段受微秒/秒换算和纳秒减法影响，**不要引用旧 JSON 的绝对决策耗时**；新输出按 code 的精确模板时已实测正常（[计时复验](outputs/timing-final-verification.json)），吞吐比较以实际同时段的墙钟/局吞吐评估。
- **GPU**：本机为 CPU，未实机验证 CUDA；检查点恢复保存优化器，不承诺跨硬件的逐位浮点一致。
- **GUI**：仅监控，不嵌 KARDS 客户端屏幕。截图预览使用已注明来源的训练事件/演示观测；实际实时控件验证证明可以启动、暂停、更新并停止，但不是对任意预算耗时的性能保证。

## 复跑

```powershell
# 先启动原始模拟器，按 README 安装依赖
python -m kards_train decks
python -m kards_train smoke --games 100 --opponents random --agent random --seed 42 --out outputs/m0-random.json
python -m kards_train train --out outputs/check --updates 2 --eval-every 1 --eval-games 4 --rollout-steps 48 --workers 1 --set minibatch_size=16 --set epochs=2 --set max_opponent_steps=800
python -m kards_train eval --model docs/models/demo-ppo-144.pt --games 50 --opponents random initial:42 rule --swap-sides --seed 42 --out outputs/matrix.json
python docs/evaluate_pairs.py docs/paired-baseline.json docs/paired-confirm.json
python -m kards_train eval --model docs/models/demo-ppo-144.pt --games 20 --opponents checkpoint:docs/models/demo-ppo-144.pt --swap-sides
```

上述随仓模型可安全只读评测，`weights_only=True`；没有提交原始构建/临时日志/其他测试输出。正式工作建议在独立 venv 安装 `requirements.txt`，运行测试、逐局检查配置和非法/截断计数，并用更大预算设计公平的随机、规则与冻结对手对照。

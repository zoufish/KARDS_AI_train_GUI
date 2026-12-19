# 项目检查点 — 2048 + DQN 一体化 GUI 应用 【v1.4 完成】

工作目录: G:\2048

## 目标
构建 2048+ DQN 一体化 GUI（训练 + 对局两页签），核心层、编排层、界面层、入口层，
双启动入口、双格式检查点、配置持久化、异常兜底，跑通 A1-A10。
- v1.1：纯 CNN + 3 层搜索 + GPU 默认
- v1.2：Dueling DQN + 目标网络软更新 + GUI 显式切换模型
- v1.3：知识蒸馏（KD）+ 抽屉形态
- v1.4：训练时 Expectimax 介入 + 动作分歧强化 + 蒸馏/介入均抽屉形态

## 状态：✅ 全部完成并回归通过
- A1-A10 全部 PASS
- v1.1/v1.2/v1.3/v1.4 全部完成
- GPU 已打通：.venv 同时 tkinter + CUDA

## 目录结构
- core/  constants game encoding network replay policy checkpoint trainer playback device distill
- app/   config logger worker boardview train_tab play_tab mainwindow
- main.py / main_gui.py / start_gui.bat / start_console.bat
- 使用说明.md / 验收报告.md
- tests/ regress_m1 smoke_gui_m2 integrate_m3 accept_* _verify_v2
- outputs/ 训练产出（运行时生成）
- 模型: G:\2048\dqn2048_tcnn.pt（对局默认）

## v1.4 关键实现（Expectimax 介入）
- core/trainer.py:
  - 数据收集时 expimax_enabled 时以概率 expimax_prob 用 select_action(expimax_strategy) 选动作
  - 深度 expimax_strategy 与对局一致(adaptive/3ply/2ply/1ply/greedy)
  - 分歧强化: 若 a_exp != a_model, first_high_prio=True; push 时 PER buffer 用 priority=buf.max_priority*expimax_boost
  - 导入 from .policy import select_action
- core/replay.py: ReplayBuffer.push / PERBuffer.push 增加 priority 参数(PER 用它)
- app/train_tab.py:
  - CollapsibleBox 抽屉类(标题点击展开/收起, 收起不挡棋盘/日志)
  - 蒸馏改成抽屉「▸ 知识蒸馏（KD）」; 新增抽屉「▸ 训练时 Expectimax 介入」
  - Expectimax 参数: enabled/prob(默认0.1)/strategy(自适应)/divergence_boost(默认False)/boost(默认5)
  - 策略深度标签 EXPIMAX_LABELS(自适应/三层/两层/单层/贪心)
  - _load_config/_start/persist 加 expimax
- app/config.py: train 默认 expimax_* 参数

## 验证记录（全部 PASS）
- Expectimax 介入训练日志: "Expectimax interleave ON: prob=0.10, depth=adaptive, divergence_boost=True"
- 抽屉展开/收起 is_expanded 正确
- _start 传参: 0.2 3ply True 3.0 正确
- A1-A10 / GUI smoke / headless 全 PASS
- 蒸馏功能不受影响

## 奖励逻辑（用户魔改版，已统一）
- core/game.py step: 对数合并(log2(gained+1)/10) + 空格0.1 + 大块突破(≥7给3.0,否则1.5) + 角落0.2 + 死局-1.0
- 已同步 2048.py step 一致 → A1 PASS

## 模型与环境
- 系统 python 3.14.3: tkinter + torch CPU（回退）
- D:\desktop\2048\.venv (py3.12): torch 2.2.0+cu118 + tcl/tk → tkinter+CUDA
- GUI 默认 GPU: NVIDIA GeForce GTX 1050 Ti
- 教师模型(纯CNN): D:\desktop\2048\best_qt\dqn2048_best_1.pt

## 验证命令
```
python main.py --headless
python tests\regress_m1.py      # A1/A2/A3/A6
python tests\accept_a4a5.py     # A4/A5
python tests\accept_a7.py tests\accept_a8a10.py tests\accept_a9.py
python tests\smoke_gui_m2.py
python tests\integrate_m3.py
```

## 已知注意
- 项目根残留 acl-backup-*/acl-report-*.jsonl（权限修复产物，无害）
- app_config.json 记住上次参数/设备/架构/蒸馏/expimax
- outputs/ 已清空；dqn2048_tcnn.pt 为唯一根目录模型
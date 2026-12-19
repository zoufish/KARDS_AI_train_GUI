"""对局页签：模型路径、策略选择、设备、危险/深层阈值、每步间隔、随机种子、棋盘显示、实时统计。

对局在独立工作线程（WorkerBridge）中运行；本页签只做界面更新。
"""

import os
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from core.device import (
    DEVICE_AUTO,
    DEVICE_CPU,
    DEVICE_CUDA,
    DEVICE_LABELS,
    cuda_available,
)
from core.policy import STRATEGY_NAMES_CN

from . import config
from .worker import WorkerBridge
from .boardview import BoardView

# 策略显示顺序与中文标签
STRATEGY_ORDER = ['adaptive', '3ply', '2ply', '1ply', 'greedy']
STRATEGY_LABELS = {
    'adaptive': '自适应（分层 3/2/1）',
    '3ply': '三层搜索',
    '2ply': '两层搜索',
    '1ply': '单层搜索',
    'greedy': '贪心',
}
LABEL_TO_STRATEGY = {v: k for k, v in STRATEGY_LABELS.items()}

# 设备显示
DEVICE_ORDER = [DEVICE_AUTO, DEVICE_CUDA, DEVICE_CPU]
LABEL_TO_DEVICE = {DEVICE_LABELS[k]: k for k in DEVICE_ORDER}


class PlayTab(ttk.Frame):
    def __init__(self, master, hub, on_busy_change):
        super().__init__(master, padding=6)
        self.hub = hub
        self.on_busy_change = on_busy_change
        self.bridge = None

        self.model_var = tk.StringVar()
        self.strategy_var = tk.StringVar(value=STRATEGY_LABELS['adaptive'])
        self.device_var = tk.StringVar(value=DEVICE_LABELS[DEVICE_AUTO])
        self.gamma_var = tk.StringVar(value='0.995')
        self.danger_var = tk.StringVar(value='2')
        self.deep_var = tk.StringVar(value='4')
        self.interval_var = tk.StringVar(value='0.15')
        self.seed_var = tk.StringVar(value='')
        self.color_var = tk.BooleanVar(value=True)

        self._build_ui()
        self._load_config()

    # ============ UI ============
    def _build_ui(self):
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)

        ctrl = ttk.LabelFrame(self, text='对局设置', padding=8)
        ctrl.grid(row=0, column=0, columnspan=2, sticky='ew', pady=2)

        # 模型路径
        r = ttk.Frame(ctrl)
        r.pack(fill='x', pady=2)
        ttk.Label(r, text='模型路径').pack(side='left')
        ttk.Entry(r, textvariable=self.model_var, width=46).pack(
            side='left', fill='x', expand=True, padx=4)
        ttk.Button(r, text='浏览', command=self._browse_model).pack(side='left')

        # 策略 + 设备
        r2 = ttk.Frame(ctrl)
        r2.pack(fill='x', pady=2)
        ttk.Label(r2, text='策略').pack(side='left')
        ttk.Combobox(r2, textvariable=self.strategy_var, width=20,
                     state='readonly',
                     values=[STRATEGY_LABELS[k] for k in STRATEGY_ORDER]).pack(
            side='left', padx=6)
        ttk.Label(r2, text='设备').pack(side='left', padx=(10, 2))
        dev_cb = ttk.Combobox(r2, textvariable=self.device_var, width=14,
                              state='readonly',
                              values=[DEVICE_LABELS[k] for k in DEVICE_ORDER])
        dev_cb.pack(side='left')
        if not cuda_available():
            dev_cb.config(state='readonly')

        # 搜索参数
        r3 = ttk.Frame(ctrl)
        r3.pack(fill='x', pady=2)
        ttk.Label(r3, text='搜索折扣').pack(side='left')
        ttk.Entry(r3, textvariable=self.gamma_var, width=7).pack(side='left', padx=(2, 8))
        ttk.Label(r3, text='危险阈值(空格≤→3层)').pack(side='left')
        ttk.Entry(r3, textvariable=self.danger_var, width=4).pack(side='left', padx=(2, 8))
        ttk.Label(r3, text='深层阈值(空格≤→2层)').pack(side='left')
        ttk.Entry(r3, textvariable=self.deep_var, width=4).pack(side='left', padx=(2, 8))
        ttk.Label(r3, text='每步间隔(s)').pack(side='left')
        ttk.Entry(r3, textvariable=self.interval_var, width=6).pack(side='left', padx=(2, 8))
        ttk.Label(r3, text='种子').pack(side='left')
        ttk.Entry(r3, textvariable=self.seed_var, width=8).pack(side='left', padx=(2, 8))
        ttk.Checkbutton(r3, text='着色', variable=self.color_var).pack(side='left')

        # 控制按钮
        ctrl2 = ttk.Frame(self, padding=(0, 4))
        ctrl2.grid(row=2, column=0, columnspan=2, sticky='ew')
        self.btn_start = ttk.Button(ctrl2, text='开始对局', command=self._start)
        self.btn_start.pack(side='left', padx=2)
        self.btn_abort = ttk.Button(ctrl2, text='中止', command=self._abort,
                                    state='disabled')
        self.btn_abort.pack(side='left', padx=2)
        self.status = ttk.Label(ctrl2, text='就绪')
        self.status.pack(side='right', padx=6)

        # 棋盘显示区
        body = ttk.Frame(self)
        body.grid(row=1, column=0, columnspan=2, sticky='nsew', pady=2)
        self.board = BoardView(body, size=400)
        self.board.pack(side='left')

        # 实时统计
        info = ttk.LabelFrame(body, text='实时统计', padding=8)
        info.pack(side='left', fill='y', padx=(8, 0))
        self.stat_score = ttk.Label(info, text='得分: 0', font=('Consolas', 14))
        self.stat_score.pack(anchor='w', pady=4)
        self.stat_max = ttk.Label(info, text='最大块: 0', font=('Consolas', 14))
        self.stat_max.pack(anchor='w', pady=4)
        self.stat_steps = ttk.Label(info, text='步数: 0', font=('Consolas', 14))
        self.stat_steps.pack(anchor='w', pady=4)
        self.stat_action = ttk.Label(info, text='上一步: -', font=('Consolas', 11))
        self.stat_action.pack(anchor='w', pady=4)
        self.stat_info = ttk.Label(info, text='策略: -   设备: -',
                                   font=('Consolas', 11))
        self.stat_info.pack(anchor='w', pady=4)

    # ============ 配置 ============
    def _strategy_id(self):
        return LABEL_TO_STRATEGY.get(self.strategy_var.get(), 'adaptive')

    def _device_id(self):
        return LABEL_TO_DEVICE.get(self.device_var.get(), DEVICE_AUTO)

    def _load_config(self):
        data = config.get_all('play')
        self.model_var.set(data.get('model', 'dqn2048_tcnn.pt'))
        strat = data.get('strategy', 'adaptive')
        self.strategy_var.set(STRATEGY_LABELS.get(strat, STRATEGY_LABELS['adaptive']))
        dev = data.get('device', DEVICE_AUTO)
        self.device_var.set(DEVICE_LABELS.get(dev, DEVICE_LABELS[DEVICE_AUTO]))
        self.danger_var.set(str(data.get('danger_empty', 2)))
        self.deep_var.set(str(data.get('deep_empty', 4)))
        self.interval_var.set(str(data.get('step_interval', 0.15)))
        self.seed_var.set(str(data.get('seed', '')))
        self.color_var.set(bool(data.get('color', True)))
        self.gamma_var.set(str(data.get('gamma', 0.995)))

    def _browse_model(self):
        path = filedialog.askopenfilename(
            title='选择模型', filetypes=[('PyTorch', '*.pt'), ('所有文件', '*.*')])
        if path:
            self.model_var.set(path)

    # ============ 控制 ============
    def _start(self):
        if self.hub.busy():
            messagebox.showwarning('提示', '当前已有训练或对局在进行，请先停止。')
            return
        model = self.model_var.get().strip()
        if not os.path.exists(model):
            messagebox.showerror('模型不存在',
                                 f'找不到模型文件：{model}\n\n请检查模型路径。')
            return
        try:
            gamma = float(self.gamma_var.get())
            danger = int(self.danger_var.get())
            deep = int(self.deep_var.get())
            interval = float(self.interval_var.get())
        except ValueError as e:
            messagebox.showerror('参数错误', f'请检查参数是否为合法数字。\n{e}')
            return
        if deep < danger:
            deep = danger
            self.deep_var.set(str(deep))
        seed = self.seed_var.get().strip()
        seed = int(seed) if seed else None

        self._set_running(True)
        self.status.config(text='对局进行中...')
        self._reset_stats()
        self.stat_info.config(
            text=f'策略: {self.strategy_var.get()}   设备: {self.device_var.get()}')

        self.bridge = WorkerBridge(target=self._play_target,
                                   on_event=self._handle_event, name='play')
        self.bridge.opts = dict(
            model=model, strategy=self._strategy_id(), gamma=gamma,
            danger_empty=danger, deep_empty=deep,
            step_interval=interval, seed=seed, device_pref=self._device_id())
        self.hub.play_bridge = self.bridge
        self.bridge.start()

    def _play_target(self, emit, should_stop):
        from core import PlayExecutor
        opts = self.bridge.opts
        pe = PlayExecutor(emit=emit, should_stop=should_stop)
        return pe.run(opts['model'], strategy=opts['strategy'], gamma=opts['gamma'],
                      danger_empty=opts['danger_empty'],
                      deep_empty=opts['deep_empty'],
                      seed=opts['seed'],
                      step_interval=opts['step_interval'],
                      device_pref=opts['device_pref'])

    def _abort(self):
        if self.bridge is not None:
            self.bridge.stop()
            self.status.config(text='正在中止...')

    # ============ 事件 ============
    def _handle_event(self, event, payload):
        if event == 'log':
            self.status.config(text=str(payload.get('message', ''))[:80])
        elif event == 'frame':
            board = payload['board']
            self.board.render(board, score=payload.get('score'),
                              steps=payload.get('steps'),
                              caption=f"seed {self.seed_var.get().strip() or '随机'}")
            self.stat_score.config(text=f"得分: {payload.get('score', 0)}")
            self.stat_max.config(text=f"最大块: {2 ** int(board.max())}")
            self.stat_steps.config(text=f"步数: {payload.get('steps', 0)}")
            self.stat_action.config(text=f"上一步: {payload.get('action_name', '-')}")
        elif event == 'done':
            res = payload.get('result', {})
            import numpy as np
            board = res.get('board')
            if board is None:
                board = np.zeros((4, 4), dtype=np.int32)
            self.board.render(board, score=res.get('score', 0),
                              steps=res.get('steps', 0), caption='终局')
            self.stat_score.config(text=f"得分: {res.get('score', 0)}")
            self.stat_max.config(text=f"最大块: {res.get('max_tile', 0)}")
            self.stat_steps.config(text=f"步数: {res.get('steps', 0)}")
            self.status.config(text='对局结束')
            self._set_running(False)
        elif event == 'error':
            self.status.config(text='发生错误')
            from .logger import log_error
            log_error('play error', payload.get('trace', ''))
            messagebox.showerror('对局错误',
                                 f"{payload.get('message')}\n\n堆栈已写入日志文件。")
            self._set_running(False)

    def on_thread_done(self):
        self._set_running(False)

    # ============ 工具 ============
    def _reset_stats(self):
        self.stat_score.config(text='得分: 0')
        self.stat_max.config(text='最大块: 0')
        self.stat_steps.config(text='步数: 0')
        self.stat_action.config(text='上一步: -')

    def _set_running(self, running):
        if running:
            self.btn_start.config(state='disabled')
            self.btn_abort.config(state='normal')
        else:
            self.btn_start.config(state='normal')
            self.btn_abort.config(state='disabled')
        self.on_busy_change()

    def persist(self):
        config.save('play', 'model', self.model_var.get())
        config.save('play', 'strategy', self._strategy_id())
        config.save('play', 'device', self._device_id())
        config.save('play', 'gamma', self.gamma_var.get())
        config.save('play', 'danger_empty', self.danger_var.get())
        config.save('play', 'deep_empty', self.deep_var.get())
        config.save('play', 'step_interval', self.interval_var.get())
        config.save('play', 'seed', self.seed_var.get())
        config.save('play', 'color', self.color_var.get())

    def cleanup(self):
        if self.bridge is not None:
            self.bridge.stop()
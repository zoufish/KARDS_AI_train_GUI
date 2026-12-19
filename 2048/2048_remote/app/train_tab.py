"""训练页签：参数控件、开始/暂停/继续/停止、日志滚动区、棋盘缩略、进度指示。

训练在独立工作线程（WorkerBridge）中运行；本页签只做界面更新。
"""

import os
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from core import Trainer
from core.device import (
    DEVICE_AUTO,
    DEVICE_CPU,
    DEVICE_CUDA,
    DEVICE_LABELS,
    cuda_available,
)
from core.network import ARCH_CNN, ARCH_DUELING, ARCH_TCNN, ARCH_RESNET, ARCH_NAMES_CN

from . import config
from .worker import WorkerBridge
from .boardview import BoardView
from .logger import log_info

DEVICE_ORDER = [DEVICE_AUTO, DEVICE_CUDA, DEVICE_CPU]
LABEL_TO_DEVICE = {DEVICE_LABELS[k]: k for k in DEVICE_ORDER}

# 网络架构顺序与中文标签
ARCH_ORDER = [ARCH_CNN, ARCH_DUELING, ARCH_RESNET, ARCH_TCNN]
LABEL_TO_ARCH = {ARCH_NAMES_CN[k]: k for k in ARCH_ORDER}

# Expectimax 介入：搜索深度（与对局策略一致）
EXPIMAX_ORDER = ['adaptive', '3ply', '2ply', '1ply', 'greedy']
EXPIMAX_LABELS = {
    'adaptive': '自适应（3/2/1）',
    '3ply': '三层搜索',
    '2ply': '两层搜索',
    '1ply': '单层搜索',
    'greedy': '贪心',
}
LABEL_TO_EXPIMAX = {v: k for k, v in EXPIMAX_LABELS.items()}


class CollapsibleBox(ttk.Frame):
    """可折叠抽屉：标题行可点击展开/收起，收起时只占标题行高度，避免遮挡下方内容。"""

    def __init__(self, master, title='', **kw):
        super().__init__(master, **kw)
        self._expanded = False
        # 标题行（可点击，显示展开箭头）
        self.title_btn = ttk.Button(self, text='\u25b8 ' + title, style='Toolbutton',
                                    command=self.toggle)
        self.title_btn.pack(fill='x', pady=1)
        # 内容容器（默认隐藏）
        self.body = ttk.Frame(self)
        self._expanded = False

    def toggle(self, *_):
        if self._expanded:
            self.collapse()
        else:
            self.expand()

    def expand(self):
        self._expanded = True
        self.body.pack(fill='x', pady=2)
        txt = self.title_btn.cget('text')
        if txt.startswith('\u25b8'):
            self.title_btn.config(text='\u25be' + txt[1:])

    def collapse(self):
        self._expanded = False
        self.body.pack_forget()
        txt = self.title_btn.cget('text')
        if txt.startswith('\u25be'):
            self.title_btn.config(text='\u25b8' + txt[1:])

    def is_expanded(self):
        return self._expanded


class TrainTab(ttk.Frame):
    def __init__(self, master, hub, on_busy_change):
        super().__init__(master, padding=6)
        self.hub = hub
        self.on_busy_change = on_busy_change
        self.bridge = None

        self.vars = {}
        self.per_var = tk.BooleanVar(value=False)
        self.load_var = tk.StringVar()
        self.arch_var = tk.StringVar(value=ARCH_NAMES_CN[ARCH_CNN])
        self.tau_var = tk.StringVar(value='0.005')

        # 蒸馏相关变量
        self.distill_enabled = tk.BooleanVar(value=False)
        self.distill_teacher_var = tk.StringVar()
        self.distill_loss_var = tk.StringVar(value='mse')
        self.distill_normalize_var = tk.BooleanVar(value=True)
        self.distill_temp_var = tk.StringVar(value='1.0')
        self.distill_lambda_init_var = tk.StringVar(value='0.6')
        self.distill_lambda_end_var = tk.StringVar(value='0.05')
        self.distill_lambda_steps_var = tk.StringVar(value='200000')
        self.distill_lambda_mode_var = tk.StringVar(value='linear')

        # Expectimax 介入变量
        self.expimax_enabled = tk.BooleanVar(value=False)
        self.expimax_prob_var = tk.StringVar(value='0.1')
        self.expimax_strategy_var = tk.StringVar(value='adaptive')
        self.expimax_divergence_var = tk.BooleanVar(value=False)
        self.expimax_boost_var = tk.StringVar(value='5.0')

        self._build_ui()
        self._load_config()

    # ============ UI 构建 ============
    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        self.columnconfigure(1, weight=1)

        # 参数区（4 列：3 行字段列 + 说明列简化为 3 字段/行）
        params = ttk.LabelFrame(self, text='训练参数', padding=8)
        params.grid(row=0, column=0, columnspan=2, sticky='ew', pady=2)

        fields = [
            ('episodes', '总局数'),
            ('gamma', '折扣因子'),
            ('lr', '学习率'),
            ('batch', '批大小'),
            ('buffer', '回放容量'),
            ('target_sync', '目标同步间隔'),
            ('eps_end', '探索率终值'),
            ('eps_decay', '探索退火步数'),
            ('train_every', '训练频率'),
            ('eval_every', '评估间隔'),
            ('eval_games', '评估局数'),
            ('seed', '随机种子'),
            ('n_step', 'n步回报'),
            ('per_alpha', 'PER alpha'),
            ('per_beta', 'PER beta'),
        ]
        for i, (key, label) in enumerate(fields):
            row, col = divmod(i, 3)
            ttk.Label(params, text=label).grid(row=row, column=col * 2,
                                               sticky='e', pady=2, padx=(4, 2))
            v = tk.StringVar()
            ttk.Entry(params, textvariable=v, width=10).grid(
                row=row, column=col * 2 + 1, sticky='w', pady=2, padx=(0, 6))
            self.vars[key] = v

        self.per_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(params, text='启用优先回放(PER)', variable=self.per_var).grid(
            row=5, column=0, columnspan=3, sticky='w', pady=2)

        # 恢复检查点 + 运行设备
        load_row = ttk.Frame(self)
        load_row.grid(row=1, column=0, columnspan=2, sticky='ew', pady=2)
        ttk.Label(load_row, text='恢复检查点').pack(side='left')
        ttk.Entry(load_row, textvariable=self.load_var, width=50).pack(
            side='left', fill='x', expand=True, padx=4)
        ttk.Button(load_row, text='浏览', command=self._browse_load).pack(side='left')
        ttk.Label(load_row, text='   运行设备').pack(side='left')
        self.device_var = tk.StringVar(value=DEVICE_LABELS[DEVICE_AUTO])
        ttk.Combobox(load_row, textvariable=self.device_var, width=14,
                     state='readonly',
                     values=[DEVICE_LABELS[k] for k in DEVICE_ORDER]).pack(
            side='left', padx=4)

        # 网络架构 + tau（Dueling 软更新）
        arch_row = ttk.Frame(self)
        arch_row.grid(row=2, column=0, columnspan=2, sticky='ew', pady=2)
        ttk.Label(arch_row, text='网络架构').pack(side='left')
        ttk.Combobox(arch_row, textvariable=self.arch_var, width=16,
                     state='readonly',
                     values=[ARCH_NAMES_CN[k] for k in ARCH_ORDER]).pack(
            side='left', padx=6)
        ttk.Label(arch_row, text='软更新 τ（Dueling）').pack(side='left', padx=(10, 2))
        ttk.Entry(arch_row, textvariable=self.tau_var, width=8).pack(side='left')

        # 蒸馏抽屉（可折叠）
        self.distill_box = CollapsibleBox(self)
        self.distill_box.grid(row=3, column=0, columnspan=2, sticky='ew', pady=2)
        self.distill_box.title_btn.config(text='\u25b8 知识蒸馏（KD）')
        # 启用开关
        self.distill_toggle = ttk.Checkbutton(
            self.distill_box.body, text='启用蒸馏（从教师模型指导学生）',
            variable=self.distill_enabled)
        self.distill_toggle.pack(fill='x', pady=2)
        # 蒸馏选项
        d1 = ttk.Frame(self.distill_box.body)
        d1.pack(fill='x', pady=2)
        ttk.Label(d1, text='教师模型路径').pack(side='left')
        ttk.Entry(d1, textvariable=self.distill_teacher_var, width=40).pack(
            side='left', fill='x', expand=True, padx=4)
        ttk.Button(d1, text='浏览', command=self._browse_distill).pack(side='left')
        d2 = ttk.Frame(self.distill_box.body)
        d2.pack(fill='x', pady=2)
        ttk.Label(d2, text='KD 损失').pack(side='left')
        ttk.Combobox(d2, textvariable=self.distill_loss_var, width=6,
                     state='readonly', values=['mse', 'huber']).pack(
            side='left', padx=(2, 10))
        ttk.Label(d2, text='温度 T').pack(side='left')
        ttk.Entry(d2, textvariable=self.distill_temp_var, width=5).pack(side='left', padx=(2, 10))
        ttk.Checkbutton(d2, text='Q 值归一化', variable=self.distill_normalize_var).pack(
            side='left', padx=(6, 0))
        d3 = ttk.Frame(self.distill_box.body)
        d3.pack(fill='x', pady=2)
        ttk.Label(d3, text='λ 初始').pack(side='left')
        ttk.Entry(d3, textvariable=self.distill_lambda_init_var, width=6).pack(side='left', padx=(2, 8))
        ttk.Label(d3, text='λ 终值').pack(side='left')
        ttk.Entry(d3, textvariable=self.distill_lambda_end_var, width=6).pack(side='left', padx=(2, 8))
        ttk.Label(d3, text='衰减步数').pack(side='left')
        ttk.Entry(d3, textvariable=self.distill_lambda_steps_var, width=8).pack(side='left', padx=(2, 8))
        ttk.Label(d3, text='衰减方式').pack(side='left')
        ttk.Combobox(d3, textvariable=self.distill_lambda_mode_var, width=8,
                     state='readonly', values=['linear', 'exponential']).pack(side='left')

        # 训练时 Expectimax 介入抽屉（可折叠）
        self.expimax_box = CollapsibleBox(self)
        self.expimax_box.grid(row=4, column=0, columnspan=2, sticky='ew', pady=2)
        self.expimax_box.title_btn.config(text='\u25b8 训练时 Expectimax 介入')
        self.expimax_enable_chk = ttk.Checkbutton(
            self.expimax_box.body, text='启用训练时 Expectimax 介入',
            variable=self.expimax_enabled)
        self.expimax_enable_chk.pack(fill='x', pady=2)
        e1 = ttk.Frame(self.expimax_box.body)
        e1.pack(fill='x', pady=2)
        ttk.Label(e1, text='Expectimax 概率').pack(side='left')
        ttk.Entry(e1, textvariable=self.expimax_prob_var, width=6).pack(side='left', padx=(2, 10))
        ttk.Label(e1, text='搜索深度').pack(side='left')
        ttk.Combobox(e1, textvariable=self.expimax_strategy_var, width=14,
                     state='readonly',
                     values=[EXPIMAX_LABELS[k] for k in EXPIMAX_ORDER]).pack(side='left')
        e2 = ttk.Frame(self.expimax_box.body)
        e2.pack(fill='x', pady=2)
        ttk.Checkbutton(e2, text='动作分歧大幅提高样本优先级',
                        variable=self.expimax_divergence_var).pack(side='left', padx=(0, 10))
        ttk.Label(e2, text='强化倍率').pack(side='left')
        ttk.Entry(e2, textvariable=self.expimax_boost_var, width=6).pack(side='left', padx=(2, 6))

        # 控制按钮
        ctrl = ttk.Frame(self, padding=(0, 4))
        ctrl.grid(row=5, column=0, columnspan=2, sticky='ew')
        self.btn_start = ttk.Button(ctrl, text='开始训练', command=self._start)
        self.btn_start.pack(side='left', padx=2)
        self.btn_pause = ttk.Button(ctrl, text='暂停', command=self._toggle_pause,
                                    state='disabled')
        self.btn_pause.pack(side='left', padx=2)
        self.btn_stop = ttk.Button(ctrl, text='停止', command=self._stop,
                                   state='disabled')
        self.btn_stop.pack(side='left', padx=2)
        self.status = ttk.Label(ctrl, text='就绪')
        self.status.pack(side='right', padx=6)

        # 进度
        self.progress = ttk.Progressbar(self, mode='determinate')
        self.progress.grid(row=6, column=0, columnspan=2, sticky='ew', pady=2)
        self.progress_lbl = ttk.Label(self, text='')
        self.progress_lbl.grid(row=7, column=0, columnspan=2, sticky='w')

        # 棋盘缩略 + 日志区
        mid = ttk.Frame(self)
        mid.grid(row=8, column=0, columnspan=2, sticky='nsew', pady=2)
        board_frame = ttk.LabelFrame(mid, text='当前训练棋盘', padding=6)
        board_frame.pack(side='left', fill='y', padx=(0, 6))
        self.board = BoardView(board_frame, size=240)
        self.board.pack()

        log_frame = ttk.LabelFrame(mid, text='训练日志', padding=6)
        log_frame.pack(side='left', fill='both', expand=True)
        self.log = tk.Text(log_frame, height=12, state='disabled', wrap='word',
                           font=('Consolas', 9))
        self.log.pack(fill='both', expand=True)

        self.columnconfigure(1, weight=1)
        self.rowconfigure(8, weight=1)

    # ============ 配置 ============
    def _load_config(self):
        data = config.get_all('train')
        for key, v in self.vars.items():
            try:
                self.vars[key].set(str(data[key]))
            except (KeyError, TypeError):
                pass
        self.per_var.set(bool(data.get('per', False)))
        self.load_var.set(data.get('load', ''))
        dev = data.get('device', DEVICE_AUTO)
        self.device_var.set(DEVICE_LABELS.get(dev, DEVICE_LABELS[DEVICE_AUTO]))
        arch = data.get('arch', ARCH_CNN)
        self.arch_var.set(ARCH_NAMES_CN.get(arch, ARCH_NAMES_CN[ARCH_CNN]))
        self.tau_var.set(str(data.get('tau', 0.005)))
        # 蒸馏配置
        self.distill_enabled.set(bool(data.get('distill_enabled', False)))
        self.distill_teacher_var.set(data.get('distill_teacher', ''))
        self.distill_loss_var.set(data.get('distill_loss', 'mse'))
        self.distill_normalize_var.set(bool(data.get('distill_normalize', True)))
        self.distill_temp_var.set(str(data.get('distill_temp', 1.0)))
        self.distill_lambda_init_var.set(str(data.get('distill_lambda_init', 0.6)))
        self.distill_lambda_end_var.set(str(data.get('distill_lambda_end', 0.05)))
        self.distill_lambda_steps_var.set(str(data.get('distill_lambda_steps', 200000)))
        self.distill_lambda_mode_var.set(data.get('distill_lambda_mode', 'linear'))
        # Expectimax 介入配置
        self.expimax_enabled.set(bool(data.get('expimax_enabled', False)))
        self.expimax_prob_var.set(str(data.get('expimax_prob', 0.1)))
        strat = data.get('expimax_strategy', 'adaptive')
        self.expimax_strategy_var.set(EXPIMAX_LABELS.get(strat, EXPIMAX_LABELS['adaptive']))
        self.expimax_divergence_var.set(bool(data.get('expimax_divergence_boost', False)))
        self.expimax_boost_var.set(str(data.get('expimax_boost', 5.0)))

    def _browse_distill(self):
        path = filedialog.askopenfilename(
            title='选择教师模型', filetypes=[('PyTorch', '*.pt'), ('所有文件', '*.*')])
        if path:
            self.distill_teacher_var.set(path)

    def _browse_load(self):
        path = filedialog.askopenfilename(
            title='选择检查点', filetypes=[('PyTorch', '*.pt'), ('所有文件', '*.*')])
        if path:
            self.load_var.set(path)

    # ============ 控制 ============
    def _start(self):
        if self.hub.busy():
            messagebox.showwarning('提示', '当前已有训练或对局在进行，请先停止。')
            return
        params = {'per': self.per_var.get()}
        try:
            for key, v in self.vars.items():
                if key in ('per_alpha', 'per_beta', 'gamma', 'lr', 'eps_end'):
                    params[key] = float(v.get())
                else:
                    params[key] = int(v.get())
        except ValueError as e:
            messagebox.showerror('参数错误', f'请检查参数是否为合法数字。\n{e}')
            return
        params['load'] = self.load_var.get().strip()
        # 恢复检查点必须存在，否则给出中文提示并中止，避免工作线程崩溃
        if params['load'] and not os.path.exists(params['load']):
            messagebox.showerror(
                '检查点不存在',
                f'找不到恢复检查点：{params["load"]}\n\n'
                f'请检查路径是否正确，或清空「恢复检查点」从零开始训练。')
            return
        params['device'] = LABEL_TO_DEVICE.get(self.device_var.get(), DEVICE_AUTO)
        params['arch'] = LABEL_TO_ARCH.get(self.arch_var.get(), ARCH_CNN)
        try:
            params['tau'] = float(self.tau_var.get())
        except ValueError:
            params['tau'] = 0.005

        # 蒸馏参数
        params['distill_enabled'] = self.distill_enabled.get()
        params['distill_teacher'] = self.distill_teacher_var.get().strip()
        params['distill_loss'] = self.distill_loss_var.get()
        params['distill_normalize'] = self.distill_normalize_var.get()
        try:
            params['distill_temp'] = float(self.distill_temp_var.get())
            params['distill_lambda_init'] = float(self.distill_lambda_init_var.get())
            params['distill_lambda_end'] = float(self.distill_lambda_end_var.get())
            params['distill_lambda_steps'] = int(self.distill_lambda_steps_var.get())
        except ValueError:
            params['distill_temp'] = 1.0
            params['distill_lambda_init'] = 0.6
            params['distill_lambda_end'] = 0.05
            params['distill_lambda_steps'] = 200000
        params['distill_lambda_mode'] = self.distill_lambda_mode_var.get()

        # Expectimax 介入参数
        params['expimax_enabled'] = self.expimax_enabled.get()
        try:
            params['expimax_prob'] = float(self.expimax_prob_var.get())
            params['expimax_boost'] = float(self.expimax_boost_var.get())
        except ValueError:
            params['expimax_prob'] = 0.1
            params['expimax_boost'] = 5.0
        params['expimax_strategy'] = LABEL_TO_EXPIMAX.get(
            self.expimax_strategy_var.get(), 'adaptive')
        params['expimax_divergence_boost'] = self.expimax_divergence_var.get()

        outdir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              'outputs')
        os.makedirs(outdir, exist_ok=True)

        self._set_running(True)
        self._clear_log()
        self._append_log('训练已启动。')
        self.progress['maximum'] = max(1, params['episodes'])
        self.progress['value'] = 0

        self.bridge = WorkerBridge(target=self._train_target,
                                   on_event=self._handle_event, name='train')
        self.bridge.params = params
        self.bridge.outdir = outdir
        self.hub.train_bridge = self.bridge
        self.bridge.start()

    def _train_target(self, emit, should_stop):
        bridge = self.bridge
        params = bridge.params
        outdir = bridge.outdir
        trainer = Trainer(emit=emit, should_stop=should_stop,
                          should_pause=bridge.should_pause)
        bridge.trainer = trainer
        return trainer.run(params, outdir, checkpoint=params.get('load') or None)

    def _toggle_pause(self):
        if self.bridge is None:
            return
        paused = not self.bridge.pause_event.is_set()
        self.bridge.set_pause(not paused)
        self.btn_pause.config(text='继续' if not paused else '暂停')
        self.status.config(text='已暂停' if not paused else '训练中')

    def _stop(self):
        if self.bridge is not None:
            self.bridge.stop()
            self.status.config(text='正在停止...')
            self.btn_start.config(state='disabled')
            self.btn_stop.config(state='disabled')

    # ============ 事件处理 ============
    def _handle_event(self, event, payload):
        if event == 'log':
            self._append_log(payload.get('message', ''))
        elif event == 'board':
            self.board.render(payload['board'], score=payload.get('score'),
                              steps=payload.get('steps'),
                              caption=f"ep {payload.get('ep', '')}")
            self.update_progress(payload.get('ep', 0))
        elif event == 'eval':
            mark = ' [刷新最佳]' if payload.get('improved') else ''
            self._append_log(
                f"评估 ep {payload.get('ep','')}: 平均分 {payload.get('avg_score'):.1f}, "
                f"最大块 {payload.get('max_tile')}{mark}")
            self.status.config(text=f"评估: 平均 {payload.get('avg_score'):.1f} "
                                    f"最大 {payload.get('max_tile')}")
        elif event == 'done':
            reason = payload.get('reason')
            self.status.config(text='训练完成' if reason == 'finished' else '训练已停止')
            self._append_log(f"训练结束（{reason}）。检查点: {payload.get('ckpt_path')}")
            self._set_running(False)
        elif event == 'error':
            self._append_log(f"[错误] {payload.get('message')}")
            self.status.config(text='发生错误')
            from .logger import log_error
            log_error('train error', payload.get('trace', ''))
            messagebox.showerror('训练错误',
                                 f"{payload.get('message')}\n\n堆栈已写入日志文件。")
            self._set_running(False)

    def on_thread_done(self):
        self._set_running(False)

    # ============ 工具 ============
    def _append_log(self, msg):
        self.log.config(state='normal')
        self.log.insert('end', msg + '\n')
        self.log.see('end')
        self.log.config(state='disabled')

    def _clear_log(self):
        self.log.config(state='normal')
        self.log.delete('1.0', 'end')
        self.log.config(state='disabled')

    def _set_running(self, running):
        if running:
            self.btn_start.config(state='disabled')
            self.btn_pause.config(state='normal', text='暂停')
            self.btn_stop.config(state='normal')
        else:
            self.btn_start.config(state='normal')
            self.btn_pause.config(state='disabled', text='暂停')
            self.btn_stop.config(state='disabled')
        self.on_busy_change()

    def update_progress(self, ep):
        self.progress['value'] = ep
        self.progress_lbl.config(text=f'ep {ep}')

    def persist(self):
        for key, v in self.vars.items():
            config.save('train', key, v.get())
        config.save('train', 'per', self.per_var.get())
        config.save('train', 'load', self.load_var.get())
        config.save('train', 'device', LABEL_TO_DEVICE.get(self.device_var.get(), DEVICE_AUTO))
        config.save('train', 'arch', LABEL_TO_ARCH.get(self.arch_var.get(), ARCH_CNN))
        config.save('train', 'tau', self.tau_var.get())
        # 蒸馏配置
        config.save('train', 'distill_enabled', self.distill_enabled.get())
        config.save('train', 'distill_teacher', self.distill_teacher_var.get())
        config.save('train', 'distill_loss', self.distill_loss_var.get())
        config.save('train', 'distill_normalize', self.distill_normalize_var.get())
        config.save('train', 'distill_temp', self.distill_temp_var.get())
        config.save('train', 'distill_lambda_init', self.distill_lambda_init_var.get())
        config.save('train', 'distill_lambda_end', self.distill_lambda_end_var.get())
        config.save('train', 'distill_lambda_steps', self.distill_lambda_steps_var.get())
        config.save('train', 'distill_lambda_mode', self.distill_lambda_mode_var.get())
        # Expectimax 介入配置
        config.save('train', 'expimax_enabled', self.expimax_enabled.get())
        config.save('train', 'expimax_prob', self.expimax_prob_var.get())
        config.save('train', 'expimax_strategy',
                    LABEL_TO_EXPIMAX.get(self.expimax_strategy_var.get(), 'adaptive'))
        config.save('train', 'expimax_divergence_boost', self.expimax_divergence_var.get())
        config.save('train', 'expimax_boost', self.expimax_boost_var.get())

    def cleanup(self):
        if self.bridge is not None:
            self.bridge.stop()
"""模型管理页签：列出程序目录下所有模型文件，查看详细信息，跳转续训/蒸馏/对局。

左侧列表区显示所有 .pt 模型文件（标注架构与训练 ep）；右侧详情区显示选中模型的
可解析信息（架构、ep/gstep/best_score/eps、参数量、整理过的网络结构、修改时间、路径）。
下方提供跳转按钮：续训 / 蒸馏 / 对局。
"""

import os
import tkinter as tk
import traceback
from tkinter import ttk

import torch
import torch.nn as nn

from core.network import ARCH_NAMES_CN, detect_arch

from . import config
from .worker import WorkerBridge
from .logger import log_info


def summarize_network(net):
    """整理网络结构为简洁摘要：层名: 类型(输入→输出[, 核/维])。

    遍历已加载网络的子模块，对有参数的层输出类型与权重维度，
    替代打印原始模块树（信息零散）。
    """
    lines = []
    for name, mod in net.named_modules():
        if name == '':
            continue
        params = dict(mod.named_parameters(recurse=False))
        w = params.get('weight')
        if w is None:
            continue
        wsh = tuple(w.shape)
        typ = mod.__class__.__name__
        if isinstance(mod, nn.Conv2d):
            desc = 'Conv2d(%d\u2192%d, %dx%d)' % (wsh[1], wsh[0], wsh[2], wsh[3])
        elif isinstance(mod, nn.Linear):
            desc = 'Linear(%d\u2192%d)' % (wsh[1], wsh[0])
        elif isinstance(mod, nn.BatchNorm2d):
            desc = 'BatchNorm2d(%d)' % wsh[0]
        else:
            desc = '%s%s' % (typ, wsh)
        lines.append('  %-28s %s' % (name, desc))
    if not lines:
        return str(net)
    return '\n'.join(lines)


class ModelTab(ttk.Frame):
    def __init__(self, master, on_jump=None):
        super().__init__(master, padding=6)
        # on_jump(kind, path): kind in ('train', 'distill', 'play')
        self.on_jump = on_jump
        self.models = []          # 缓存扫描到的模型信息
        self.bridge = None
        self._build_ui()
        self.refresh()
        self.after(50, self._poll_tick)

    def _poll_tick(self):
        # 轮询本页签详情解析工作线程的事件（模型页独立于训练/对局 hub）
        if self.bridge is not None:
            self.bridge.poll()
        try:
            self.after(50, self._poll_tick)
        except Exception:
            pass

    def _scan_dir(self):
        """扫描程序目录下所有 .pt 文件，返回 [{path, size, mtime}]。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = []
        for dirpath, _, files in os.walk(root):
            if 'outputs' in dirpath.split(os.sep):
                continue
            for f in files:
                if f.lower().endswith('.pt'):
                    p = os.path.join(dirpath, f)
                    try:
                        st = os.stat(p)
                        out.append({'path': p, 'size': st.st_size,
                                    'mtime': st.st_mtime})
                    except OSError:
                        pass
        return out

    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        self.columnconfigure(1, weight=2)
        self.rowconfigure(0, weight=1)

        # 左侧：模型列表
        left = ttk.LabelFrame(self, text='模型列表', padding=4)
        left.grid(row=0, column=0, sticky='nsew', padx=(0, 6))
        self.tree = ttk.Treeview(left, columns=('arch', 'ep'),
                                 show='tree headings')
        self.tree.heading('#0', text='文件名')
        self.tree.heading('arch', text='架构')
        self.tree.heading('ep', text='ep')
        self.tree.column('#0', width=220)
        self.tree.column('arch', width=110, anchor='center')
        self.tree.column('ep', width=60, anchor='center')
        self.tree.pack(fill='both', expand=True)
        self.tree.bind('<<TreeviewSelect>>', self._on_select)

        # 右侧：详情
        right = ttk.LabelFrame(self, text='模型详情', padding=4)
        right.grid(row=0, column=1, sticky='nsew')
        self.detail = tk.Text(right, height=20, state='disabled', wrap='word',
                              font=('Consolas', 9))
        self.detail.pack(fill='both', expand=True)

        # 底部：跳转按钮
        bottom = ttk.Frame(self, padding=(0, 6))
        bottom.grid(row=1, column=0, columnspan=2, sticky='ew')
        self.btn_train = ttk.Button(bottom, text='续训（设为恢复检查点）',
                                    command=lambda: self._jump('train'))
        self.btn_train.pack(side='left', padx=4)
        self.btn_distill = ttk.Button(bottom, text='蒸馏（设为教师模型）',
                                      command=lambda: self._jump('distill'))
        self.btn_distill.pack(side='left', padx=4)
        self.btn_play = ttk.Button(bottom, text='对局（设为模型）',
                                   command=lambda: self._jump('play'))
        self.btn_play.pack(side='left', padx=4)
        self.btn_refresh = ttk.Button(bottom, text='刷新',
                                      command=self.refresh)
        self.btn_refresh.pack(side='right', padx=4)
        self.status = ttk.Label(bottom, text='')
        self.status.pack(side='right', padx=6)

    def refresh(self):
        self.models = self._scan_dir()
        self.tree.delete(*self.tree.get_children())
        for m in self.models:
            arch, ep = self._quick(m['path'])
            m['arch'] = arch
            m['ep'] = ep
            name = os.path.basename(m['path'])
            self.tree.insert('', 'end', iid=m['path'], text=name,
                             values=(arch, ep))
        self.status.config(text='共 %d 个模型' % len(self.models))

    def _quick(self, path):
        """快速读取架构与 ep（不加载权重）。"""
        try:
            ck = torch.load(path, map_location='cpu', weights_only=False)
            sd = ck['q'] if isinstance(ck, dict) and 'q' in ck else ck
            arch = ARCH_NAMES_CN.get(detect_arch(sd), detect_arch(sd))
            ep = ck.get('ep', '?') if isinstance(ck, dict) and 'q' in ck else '?'
            return arch, ep
        except Exception:
            return '?', '?'

    def _on_select(self, _evt):
        sel = self.tree.selection()
        if not sel:
            return
        self._show_detail(sel[0])

    def _show_detail(self, path):
        """在工作线程解析并显示模型详情，避免卡界面。"""
        self.detail.config(state='normal')
        self.detail.delete('1.0', 'end')
        self.detail.insert('end', '正在解析 %s ...\n' % os.path.basename(path))
        self.detail.config(state='disabled')
        self.status.config(text='解析中...')
        self.bridge = WorkerBridge(target=self._parse_target,
                                   on_event=self._handle_event, name='model')
        self.bridge.path = path
        self.bridge.start()

    def _parse_target(self, emit, should_stop):
        import time
        path = self.bridge.path
        info = ['路径: %s' % path]
        st = os.stat(path)
        info.append('文件大小: %.2f MB' % (st.st_size / 1e6))
        info.append('修改时间: %s' % time.strftime('%Y-%m-%d %H:%M:%S',
                                                   time.localtime(st.st_mtime)))
        ck = torch.load(path, map_location='cpu', weights_only=False)
        is_full = isinstance(ck, dict) and 'q' in ck
        sd = ck['q'] if is_full else ck
        arch_id = detect_arch(sd)
        info.append('模型架构: %s' % ARCH_NAMES_CN.get(arch_id, arch_id))
        if is_full:
            for k, label in [('ep', '已完成局数 ep'),
                             ('gstep', '全局步数 gstep'),
                             ('best_score', '历史最佳分 best_score'),
                             ('eps', '当前探索率 eps'),
                             ('arch', '保存架构标识')]:
                info.append('%s: %s' % (label, ck.get(k, '?')))
        else:
            info.append('类型: 裸权重字典（无元信息，仅权重）')
        nparams = sum(int(v.numel()) for v in sd.values()
                      if hasattr(v, 'numel'))
        info.append('参数量: %d' % nparams)
        info.append('--- 网络结构 ---')
        from core.network import build_net
        net = build_net(arch_id)
        try:
            net.load_state_dict(sd)
            info.append(summarize_network(net))
        except Exception:
            for name, v in list(sd.items())[:40]:
                info.append('  %s: %s' % (name, tuple(v.shape)))
        emit('detail', lines='\n'.join(info))

    def _handle_event(self, ev, payload):
        if ev == 'detail':
            self.detail.config(state='normal')
            self.detail.delete('1.0', 'end')
            self.detail.insert('end', payload['lines'])
            self.detail.config(state='disabled')
            self.status.config(text='就绪')

    def _jump(self, kind):
        sel = self.tree.selection()
        if not sel:
            self.status.config(text='请先选择一个模型')
            return
        if self.on_jump:
            self.on_jump(kind, sel[0])
        else:
            self.status.config(text='未配置跳转回调')
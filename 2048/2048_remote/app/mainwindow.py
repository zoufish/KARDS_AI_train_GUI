"""主窗口：双页签（训练/对局）、事件分发、工作线程轮询、关闭清理。

只做界面更新与事件分发，不做任何推理/训练计算。
"""

import sys
import tkinter as tk
from tkinter import ttk

from core.device import cuda_available, device_label, resolve_device
from core.network import ARCH_CNN, ARCH_NAMES_CN

from .worker import UIHub
from .train_tab import TrainTab
from .play_tab import PlayTab
from .model_tab import ModelTab
from .logger import log_info


class MainWindow(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('2048 + DQN')
        self.minsize(780, 600)
        self.protocol('WM_DELETE_WINDOW', self._on_close)

        self.hub = UIHub()

        # 底部状态栏：显示当前解释器、运行设备与默认网络架构
        self.statusbar = ttk.Frame(self, padding=(8, 3))
        self.statusbar.pack(side='bottom', fill='x')
        self.env_label = ttk.Label(self.statusbar, text=self._env_text(),
                                   font=('Microsoft YaHei', 9))
        self.env_label.pack(side='left')
        if not cuda_available():
            warn = ttk.Label(
                self.statusbar,
                text='  当前 Python 无 CUDA，训练/对局将使用 CPU',
                font=('Microsoft YaHei', 9), foreground='#b35c00')
            warn.pack(side='left')

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill='both', expand=True)

        self.train_tab = TrainTab(self.notebook, self.hub, self._on_busy_change)
        self.play_tab = PlayTab(self.notebook, self.hub, self._on_busy_change)
        self.model_tab = ModelTab(self.notebook, on_jump=self._on_model_jump)
        self.notebook.add(self.train_tab, text='  训练  ')
        self.notebook.add(self.play_tab, text='  对局  ')
        self.notebook.add(self.model_tab, text='  模型  ')

        # 界面主线程周期轮询工作线程事件队列（约 30ms）
        self.after(30, self._poll_tick)

        # 记录 Tk 回调内的未捕获异常（否则 pythonw 下会静默）
        self.report_callback_exception = self._on_tk_error

        log_info(f'app started | python={sys.executable} | '
                 f'device={device_label(resolve_device("auto"))} | '
                 f'cuda={cuda_available()}')

    def _on_tk_error(self, exc_type, exc, tb):
        import traceback
        text = ''.join(traceback.format_exception(exc_type, exc, tb))
        from .logger import log_error
        log_error('tk callback error', text)
        print(text)

    @staticmethod
    def _env_text():
        dev = device_label(resolve_device('auto'))
        return (f'运行设备：{dev}   |   默认网络：{ARCH_NAMES_CN[ARCH_CNN]}   |   '
                f'Python: {sys.version.split()[0]}')

    def _poll_tick(self):
        self.hub.poll_all()
        self.after(30, self._poll_tick)

    def _on_busy_change(self):
        """工作线程占位变化时，更新页签切换可用性。"""
        pass

    def _on_model_jump(self, kind, path):
        """模型页签跳转：把选中模型设为续训/蒸馏/对局的目标。"""
        try:
            if kind == 'train':
                self.train_tab.load_var.set(path)
                self.notebook.select(self.train_tab)
            elif kind == 'distill':
                self.train_tab.distill_teacher_var.set(path)
                self.train_tab.distill_enabled.set(True)
                self.train_tab.distill_box.expand()
                self.notebook.select(self.train_tab)
            elif kind == 'play':
                self.play_tab.model_var.set(path)
                self.notebook.select(self.play_tab)
        except Exception:
            import traceback
            from .logger import log_error
            log_error('model jump error', traceback.format_exc())

    def _on_close(self):
        """窗口关闭：通知工作线程退出并等待其结束，避免残留线程。"""
        log_info('app closing, draining worker threads...')
        self.hub.shutdown(timeout=2.0)
        try:
            self.train_tab.persist()
            self.play_tab.persist()
        except Exception:
            pass
        self.destroy()
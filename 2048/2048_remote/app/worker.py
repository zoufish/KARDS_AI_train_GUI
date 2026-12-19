"""工作线程桥：界面主线程与工作线程之间通过消息队列通信。

规则（§8.5）：
- 界面主线程只负责控件更新与事件分发。
- 训练与对局的一切计算运行在独立工作线程。
- 工作线程不得直接操作界面控件，只向队列投递事件。
- 界面线程以固定周期轮询队列并批量更新控件。
- 窗口关闭时必须通知工作线程退出并等待其结束。
- 同一时刻只允许一个工作线程（训练/对局互斥）。
"""

import queue
import threading
import time

import tkinter as tk


class WorkerBridge:
    """封装一个后台工作线程的事件投递与 GUI 侧轮询。

    target(emit, should_stop) 在工作线程中执行。
    emit(event, **payload) 由桥封装为队列项。
    should_stop() 返回 stop_event 状态。
    """

    def __init__(self, target, on_event, name='worker'):
        self.target = target
        self.on_event = on_event
        self.name = name
        self.q = queue.Queue(maxsize=2000)
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.pause_event.set()          # 不暂停
        self.thread = None

    # ---- 供工作线程调用 ----
    def emit(self, event, **payload):
        # 事件洪泛防护：队列满时丢弃中间画面帧，仅保留最新
        if self.q.full():
            try:
                self.q.get_nowait()
            except queue.Empty:
                pass
        try:
            self.q.put_nowait((event, payload))
        except queue.Full:
            pass

    def should_stop(self):
        return self.stop_event.is_set()

    def should_pause(self):
        return not self.pause_event.is_set()

    # ---- 供 GUI 线程调用 ----
    def start(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.thread = threading.Thread(target=self._run, name=self.name,
                                       daemon=True)
        self.thread.start()

    def _run(self):
        try:
            self.target(self.emit, self.should_stop,
                        *self.args, **self.kwargs)
        except Exception:
            import traceback
            self.emit('error', message='工作线程异常',
                      trace=traceback.format_exc())
        finally:
            self.emit('__thread_done__')

    def stop(self):
        self.stop_event.set()

    def set_pause(self, paused):
        if paused:
            self.pause_event.clear()
        else:
            self.pause_event.set()

    def is_alive(self):
        return self.thread is not None and self.thread.is_alive()

    def poll(self):
        """轮询队列并处理事件，返回本批处理的事件数。"""
        n = 0
        while True:
            try:
                event, payload = self.q.get_nowait()
            except queue.Empty:
                break
            if event == '__thread_done__':
                self.on_thread_done()
                continue
            self.on_event(event, payload)
            n += 1
        return n

    def on_thread_done(self):
        """默认空实现，由子类覆盖。"""
        pass

    def drain(self, timeout=2.0):
        """等待线程结束（限时），用于窗口关闭清理。"""
        if self.thread is not None:
            self.stop_event.set()
            self.thread.join(timeout)


class UIHub:
    """管理训练/对局两个工作线程，保证同一时刻只有一个在工作。"""

    def __init__(self):
        self.train_bridge = None
        self.play_bridge = None

    def busy(self):
        return (self.train_bridge is not None and self.train_bridge.is_alive()) or \
               (self.play_bridge is not None and self.play_bridge.is_alive())

    def busy_kind(self):
        if self.train_bridge is not None and self.train_bridge.is_alive():
            return 'train'
        if self.play_bridge is not None and self.play_bridge.is_alive():
            return 'play'
        return None

    def poll_all(self):
        n = 0
        if self.train_bridge is not None:
            n += self.train_bridge.poll()
        if self.play_bridge is not None:
            n += self.play_bridge.poll()
        return n

    def shutdown(self, timeout=2.0):
        for b in (self.train_bridge, self.play_bridge):
            if b is not None:
                b.drain(timeout)


def run_after_poll(root, hub, interval_ms=30, on_poll=None):
    """在界面主线程注册一个周期性轮询任务。"""
    def _tick():
        hub.poll_all()
        if on_poll:
            on_poll()
        root.after(interval_ms, _tick)
    root.after(interval_ms, _tick)
"""带控制台的启动入口（开发调试用）。

用法：python main.py [--console] [--headless]
"""

import argparse
import sys
import traceback


def install_excepthook():
    """全局异常兜底：捕获未处理异常，写入日志，并以对话框提示。"""
    import tkinter.messagebox as mb
    from app.logger import log_error

    def _hook(exc_type, exc, tb):
        tb_text = ''.join(traceback.format_exception(exc_type, exc, tb))
        log_error('unhandled exception', tb_text)
        try:
            mb.showerror('程序异常',
                         f'发生未处理异常：\n{exc}\n\n堆栈已写入日志文件。')
        except Exception:
            pass
    sys.excepthook = _hook


def main():
    parser = argparse.ArgumentParser(description='2048 + DQN GUI 启动入口（带控制台）')
    parser.add_argument('--headless', action='store_true',
                        help='仅做核心自检后退出，不启动界面')
    args = parser.parse_args()

    install_excepthook()
    from app.logger import log_info

    if args.headless:
        # 命令行回归：小规模训练跑通即验证核心未被破坏
        import os
        import tempfile
        from core import Trainer
        log_info('headless self-check start')
        evts = []
        def emit(ev, **kw):
            evts.append(ev)
        params = dict(episodes=3, gamma=0.99, lr=1e-3, batch=16, buffer=2000,
                      target_sync=100, eps_end=0.05, eps_decay=1000,
                      train_every=2, eval_every=1, eval_games=2, n_step=2,
                      per=False, seed=0)
        outdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'outputs')
        os.makedirs(outdir, exist_ok=True)
        ckpt = Trainer(emit).run(params, outdir)
        log_info(f'headless self-check done, ckpt={ckpt}')
        print('headless self-check done, ckpt =', ckpt)
        return

    from app.mainwindow import MainWindow
    log_info('starting GUI')
    app = MainWindow()
    app.mainloop()


if __name__ == '__main__':
    main()
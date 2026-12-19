"""无控制台的图形化入口（日常使用）。

用 pythonw 运行本文件将不显示控制台窗口：
    pythonw main_gui.py
等价于 main.py（无 --headless），直接启动图形界面。
"""

import sys


def install_excepthook():
    """全局异常兜底：写入日志并以对话框提示。"""
    import tkinter.messagebox as mb
    import traceback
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
    install_excepthook()
    from app.logger import log_info
    from app.mainwindow import MainWindow
    log_info('starting GUI (no-console)')
    app = MainWindow()
    app.mainloop()


if __name__ == '__main__':
    main()
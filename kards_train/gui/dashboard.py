"""KARDS monitor composed with the original 2048 MainWindow, UIHub and WorkerBridge.

All HTTP and PPO work runs in the worker bridge. Only the Tk thread changes widgets.
The source app supplies window/UI infrastructure; 2048-specific environment and DQN are not run.
"""

from __future__ import annotations

import json
import queue
import sys
import time
import traceback
import threading
from collections import deque
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk

import numpy as np

from kards_train.paths import CONFIG_ROOT, ROOT, UI_ROOT


def install_upstream_shell():
    for location in (ROOT, UI_ROOT):
        if str(location) not in sys.path:
            sys.path.insert(0, str(location))
    from app.mainwindow import MainWindow
    from app.worker import UIHub, WorkerBridge
    from app.logger import log_error, log_info
    return MainWindow, UIHub, WorkerBridge, log_info, log_error


def make_plot(plot, payload: dict) -> str:
    step = payload.get("optimizer_step", payload.get("step", 0))
    win = payload.get("eval_winrate", payload.get("win_rate"))
    if win is not None:
        plot.update("胜率" if "eval_winrate" in payload else "训练胜率", step, win * 100)
    if "approx_kl" in payload:
        plot.update("KL", step, payload["approx_kl"])
    if "entropy" in payload:
        plot.update("熵", step, payload["entropy"])
    if "eval_avg_steps" in payload:
        plot.update("评测步数", step, payload["eval_avg_steps"])
    elif "avg_steps" in payload:
        plot.update("训练步数", step, payload["avg_steps"])
    if "train_reward_mean" in payload:
        plot.update("训练收益", step, payload["train_reward_mean"])
    plot.update("非法动作", step, payload.get("illegal_action_count"))
    return f"PPO  /  step {step:,}" if step else "PPO  /  训练监控"


def _event_emit(bridge, event, **payload):
    """Publish monitoring events synchronously on the Tk thread, never mutate widgets in workers."""
    destination = getattr(bridge, "controller", None)
    if destination is not None:
        destination._post_event(event, payload)


def _draw_plot(self, caption=""):
    self.figure.clear()
    ax = self.figure.add_subplot(111)
    colors = {"胜率": "#1b6ca8", "训练胜率": "#6394b7", "评测步数": "#c2731d", "训练步数": "#d5a36d",
              "KL": "#296254", "熵": "#774699", "训练收益": "#b04e73", "非法动作": "#bb2a2a"}
    drawable = [(name, xs, ys) for name, (xs, ys) in self.series.items() if xs]
    if not drawable:
        ax.text(.5, .5, "等待训练数据", ha="center", va="center", color="#526271", transform=ax.transAxes)
        ax.set_xticks([]); ax.set_yticks([])
        ax.set_title("PPO / 训练监控", loc="left", color="#24384b", fontweight="bold")
    else:
        for name, xs, ys in drawable:
            ax.plot(xs, ys, lw=1.7, marker="o", ms=3, label=name, color=colors.get(name))
        ax.legend(frameon=False, loc="best", ncol=min(3, len(drawable)))
        ax.set_xlabel("optimizer_step")
        ax.set_title(caption or "PPO / 训练监控", loc="left", color="#24384b", fontweight="bold")
        ax.spines[["top", "right"]].set_visible(False)
        ax.grid(alpha=.17)
    self.figure.tight_layout(pad=1.7)
    self.figure.canvas.draw_idle()


class KardsDashboard:
    def __init__(self, base_window, hub_cls, worker_cls, config_path=None, model=None, server_url=None, plot_cls=None, export=False):
        # Original class/module from 2048 provides application lifecycle, settings and log rotation.
        self.window = base_window()
        self.window.title("KARDS AI 训练监控")
        self.window.geometry("1280x860")
        self.window.minsize(1000, 690)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.hub = hub_cls()
        # Remove the legacy window's tab frame (old DQN excluded); the controller itself is shared.
        self.window.notebook.pack_forget()
        for w in self.window.winfo_children():
            if w is not self.window.notebook and w is not self.window.statusbar:
                w.pack_forget()
        self._inbox = queue.Queue()
        # Start with a no-op WorkerBridge-compatible bridge; the real UIHub bridge is made on start.
        self.bridge = worker_cls(target=lambda *args, **kwargs: None, on_event=lambda event, payload: None, name="kards_idle")
        self.bridge.controller = self
        self.bridge.pause_event.clear()  # Idle; the training bridge's set event means paused until set_pause(False).
        self.hub.train_bridge = self.bridge
        self.config_path, self.model, self.server_url, self.log_path = config_path, model, server_url, None
        self._log_lines = deque(maxlen=1800)
        self._last_ops = deque(maxlen=14)
        self._states_copy = {}
        self._dirty = set()
        self._after_id = None
        self._closing = False
        self._last_refresh = self._last_plot = 0.0
        self.worker_focus = (0, None)
        self._plot_caption = "PPO / 训练监控"
        self._build(plot_cls, export=export)
        self.window.report_callback_exception = self._on_error
        self._after_id = self.window.after(50, self._tick)
        self.plot.render()
        self._draw_empty_mask()

    def _build(self, plot_cls, export=False):
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from kards_train.train.ppo import load_config
        from kards_train.gui.bridge import LinePlot
        base = load_config(CONFIG_ROOT / "base.yaml")
        selected = CONFIG_ROOT / "base.yaml" if self.config_path is None else Path(self.config_path)
        dataset = selected if export else self.config_path
        if export and selected.is_file():
            # CLI passes --config to the GUI; --export names the separate event recording.
            override = load_config(selected)
            if isinstance(override, dict) and 'server_url' in override:
                dataset = selected
                selected = CONFIG_ROOT / "base.yaml"
                selected_override = override
            else:
                selected_override = load_config(CONFIG_ROOT / "base.yaml")
        else:
            selected_override = base
        self.cfg = dict(base) if isinstance(selected_override, (TypeError, list)) else {**base, **(selected_override if isinstance(selected_override, dict) else {})}
        if self.server_url:
            self.cfg["server_url"] = self.server_url
        self._plot_class = plot_cls or LinePlot
        self.server = tk.StringVar(value=self.cfg["server_url"])
        self.left = tk.StringVar(value=self.cfg["left_deck"])
        self.right = tk.StringVar(value=self.cfg["right_deck"])
        self.opp = tk.StringVar(value=self.cfg.get("opponent", "random"))
        self.worker_var = tk.StringVar(value=str(self.cfg["workers"]))
        self.rollout_var = tk.StringVar(value=str(self.cfg["rollout_steps"]))
        self.updates_var = tk.StringVar(value=str(self.cfg.get("updates", 20)))
        self.eval_every_var = tk.StringVar(value=str(self.cfg.get("eval_every", 5)))
        self.games_var = tk.StringVar(value=str(self.cfg.get("eval_games", 20)))
        self.seed_var = tk.StringVar(value=str(self.cfg.get("seed", 42)))
        self.swap_var = tk.BooleanVar(value=bool(self.cfg.get("swap_sides", False)))
        self.resume_var = tk.StringVar(value=self.model or "")
        self.device_var = tk.StringVar(value="cpu")
        self.outdir_var = tk.StringVar(value=str(ROOT / "outputs" / time.strftime("ppo-%Y%m%d-%H%M%S")))
        self.app = ttk.Frame(self.window, padding=(14, 10))
        self.app.pack(fill="both", expand=True)
        self.app.columnconfigure(0, weight=12)
        self.app.columnconfigure(1, weight=13)
        self.app.rowconfigure(2, weight=1)
        ttk.Label(self.app, text="KARDS / 离线策略实验室", font=("Microsoft YaHei UI", 19, "bold"), foreground="#132d46").grid(row=0, column=0, sticky="w")
        ttk.Label(self.app, text="PPO · Masked MLP · Local Simulator", foreground="#526679").grid(row=0, column=1, sticky="e")
        bar = ttk.Frame(self.app, padding=(0, 8))
        bar.grid(row=1, column=0, columnspan=2, sticky="ew")
        self.btn_start = ttk.Button(bar, text="开始训练", command=self.start)
        self.btn_start.pack(side="left")
        self.btn_pause = ttk.Button(bar, text="暂停", command=self.toggle_pause, state="disabled")
        self.btn_pause.pack(side="left", padx=6)
        self.btn_stop = ttk.Button(bar, text="停止", command=self.stop, state="disabled")
        self.btn_stop.pack(side="left")
        ttk.Button(bar, text="检查服务", command=self.health).pack(side="left", padx=(14, 5))
        self.health_label = ttk.Label(bar, text="尚未连接", foreground="#596776")
        self.health_label.pack(side="left")
        self.run_label = ttk.Label(bar, text="就绪", font=("Microsoft YaHei UI", 10, "bold"), foreground="#1b6ca8")
        self.run_label.pack(side="right")
        settings = ttk.LabelFrame(self.app, text="训练配置", padding=8)
        settings.grid(row=2, column=0, sticky="new", padx=(0, 8))
        settings.columnconfigure(1, weight=1); settings.columnconfigure(3, weight=1)
        self._fields = {}
        rows = [("server_url", "服务 URL", None), ("left_deck", "训练方卡组", None), ("right_deck", "对手卡组", None),
                ("workers", "并行 worker", None), ("rollout_steps", "采集步数/worker", None), ("updates", "PPO 更新次数", None),
                ("eval_every", "评测间隔（更新）", None), ("eval_games", "每对手评测局数", None),
                ("seed", "随机种子", None), ("opponent", "对手", ["random", "rule", "pool", "hybrid_pool"]),
                ("device", "运行设备", ["cpu", "auto", "cuda"])]
        variables = {"server_url": self.server, "left_deck": self.left, "right_deck": self.right, "workers": self.worker_var,
                     "rollout_steps": self.rollout_var, "updates": self.updates_var, "eval_every": self.eval_every_var,
                     "eval_games": self.games_var, "seed": self.seed_var, "opponent": self.opp, "device": self.device_var}
        for row, (key, label, values) in enumerate(rows):
            r, col = divmod(row, 2)
            ttk.Label(settings, text=label).grid(row=r, column=col * 2, sticky="w", padx=(0, 5), pady=3)
            var = variables[key]
            if values:
                w = ttk.Combobox(settings, textvariable=var, values=values, state="readonly", width=19)
            else:
                w = ttk.Entry(settings, textvariable=var, width=21)
            w.grid(row=r, column=col * 2 + 1, sticky="ew", padx=(0, 10), pady=3)
            self._fields[key] = w
        r = (len(rows) + 1) // 2
        ttk.Checkbutton(settings, text="A / B 先后手交换（评测）", variable=self.swap_var).grid(row=r, column=0, columnspan=2, sticky="w", pady=3)
        ttk.Label(settings, text="恢复检查点").grid(row=r + 1, column=0, sticky="w", pady=3)
        ttk.Entry(settings, textvariable=self.resume_var, width=38).grid(row=r + 1, column=1, columnspan=3, sticky="ew", pady=3)
        ttk.Button(settings, text="选择", command=lambda: self._browse("选择 KARDS MLP 检查点", self.resume_var, [("PyTorch", "*.pt"), ("所有文件", "*.*")])).grid(row=r + 1, column=4)
        ttk.Label(settings, text="输出目录").grid(row=r + 2, column=0, sticky="w", pady=3)
        ttk.Entry(settings, textvariable=self.outdir_var, width=38).grid(row=r + 2, column=1, columnspan=4, sticky="ew", pady=3)
        cards = ttk.Frame(settings)
        cards.grid(row=r + 3, column=0, columnspan=5, sticky="ew", pady=(5, 1))
        self.stats = {}
        for i, (key, text) in enumerate((("games", "已完成局数"), ("winrate", "最近评测胜率"), ("length", "平均步数"), ("illegal", "非法动作（本地拦截）"))):
            cards.columnconfigure(i, weight=1)
            box = ttk.Frame(cards, padding=(6, 8), relief="groove", borderwidth=1)
            box.grid(row=0, column=i, padx=(0 if i == 0 else 5, 0), sticky="ew")
            ttk.Label(box, text=text, foreground="#546678").pack(anchor="w")
            val = ttk.Label(box, text="—", font=("Microsoft YaHei UI", 16, "bold"), foreground="#133d57")
            val.pack(anchor="w", pady=(1, 0))
            self.stats[key] = val
        self.stats["illegal"].config(text="0")
        view = ttk.Frame(self.app)
        view.grid(row=2, column=1, sticky="nsew")
        view.rowconfigure(1, weight=1)
        self.figure = Figure(figsize=(6, 2.5), dpi=100, facecolor="#fcfdfe")
        self.plot = self._plot_class(self.figure, line_width=1.7, point_size=3, background="#fcfdfe",
                                     font_path=self._font_path())
        self.figure_canvas = FigureCanvasTkAgg(self.figure, master=view)
        self.figure_canvas.get_tk_widget().pack(fill="both", expand=True)
        details = ttk.Frame(view)
        details.pack(fill="both", expand=True, pady=(7, 0))
        details.columnconfigure(0, weight=1); details.columnconfigure(1, weight=2)
        status = ttk.LabelFrame(details, text="当前观测摘要", padding=6)
        status.grid(row=0, column=0, sticky="nsew")
        self.session_text = tk.StringVar(value="session — · 回合 — · 行动方 —")
        self.summary_text = tk.StringVar(value="血量 — · 手牌 — · 场面 —")
        self.summary_further = tk.StringVar(value="敌方血量 — · 敌方单位 —")
        ttk.Label(status, textvariable=self.session_text, foreground="#4b6277").pack(anchor="w")
        ttk.Label(status, textvariable=self.summary_text, font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", pady=5)
        ttk.Label(status, textvariable=self.summary_further, foreground="#596f84").pack(anchor="w")
        mask = ttk.LabelFrame(details, text="动作掩码 / 299", padding=6)
        mask.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        self.mask_info = tk.StringVar(value="等待状态")
        ttk.Label(mask, textvariable=self.mask_info, foreground="#133d57").pack(anchor="w")
        self.mask_figure = Figure(figsize=(3.8, 1.12), dpi=100, facecolor="#fcfdfe")
        self.mask_axes = self.mask_figure.add_subplot(111)
        self.mask_axes.axis("off")
        self.mask_canvas = FigureCanvasTkAgg(self.mask_figure, master=mask)
        self.mask_canvas.get_tk_widget().pack(fill="both", expand=True)
        lower = ttk.Frame(self.app)
        lower.grid(row=3, column=0, columnspan=2, sticky="nsew", pady=(10, 0))
        lower.columnconfigure(0, weight=11); lower.columnconfigure(1, weight=12)
        actions = ttk.LabelFrame(lower, text="最近动作 / sessionId · index · reward · done", padding=5)
        actions.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.action_view = tk.Text(actions, height=10, state="disabled", wrap="none", font=("Consolas", 9), background="#f7fafc")
        self.action_view.pack(fill="both", expand=True)
        log = ttk.LabelFrame(lower, text="实时训练日志", padding=5)
        log.grid(row=0, column=1, sticky="nsew")
        self.log = tk.Text(log, height=10, state="disabled", wrap="word", font=("Consolas", 9), background="#f7fafc")
        scroll = ttk.Scrollbar(log, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y"); self.log.pack(fill="both", expand=True)
        self.window.env_label.config(text=f"KARDS 离线训练 | Python {sys.version.split()[0]} | 复用原窗口外壳与事件桥 / Matplotlib 曲线")

    @staticmethod
    def _font_path():
        for p in ("C:/Windows/Fonts/msyh.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
            if Path(p).is_file():
                return Path(p)
        return None

    def _draw_empty_mask(self):
        self.mask_axes.clear(); self.mask_axes.axis("off")
        self.mask_canvas.draw_idle()

    def _show_log(self):
        self.log.config(state="normal"); self.log.delete("1.0", "end")
        self.log.insert("end", "\n".join(self._log_lines)); self.log.see("end"); self.log.config(state="disabled")

    def _show_actions(self):
        self.action_view.config(state="normal"); self.action_view.delete("1.0", "end")
        self.action_view.insert("end", "\n".join(self._last_ops)); self.action_view.see("end"); self.action_view.config(state="disabled")

    def _browse(self, title, variable, types):
        path = filedialog.askopenfilename(title=title, filetypes=types)
        if path:
            variable.set(path)

    def _build_config(self):
        if self.bridge.is_alive():
            return None
        from kards_train.train.ppo import load_config, validate_config
        config_path = self.config_path or CONFIG_ROOT / "base.yaml"
        if not Path(config_path).is_file():
            raise ValueError("配置文件不存在")
        cfg = load_config(config_path)
        for key in ("server_url", "left_deck", "right_deck", "opponent", "device"):
            value = str(self._fields[key].get()).strip()
            if not value:
                raise ValueError(f"{key} 不能为空")
            cfg[key] = value
        for key in ("workers", "rollout_steps", "updates", "eval_every", "eval_games", "seed"):
            raw = str(self._fields[key].get()).strip()
            if not raw:
                raise ValueError(f"{key} 不能为空")
            try:
                cfg[key] = int(raw)
            except ValueError as exc:
                raise ValueError(f"{key} 必须为整数") from exc
        cfg["swap_sides"] = bool(self.swap_var.get())
        if cfg["swap_sides"] and not any(x in {"random", "rule"} for x in cfg.get("eval_opponents", [])):
            cfg["eval_opponents"] = list(cfg.get("eval_opponents", [])) + ["random", "rule"]
        resume = self.resume_var.get().strip()
        if resume and not Path(resume).is_file():
            raise FileNotFoundError(resume)
        output = Path(self.outdir_var.get().strip())
        # The outdir label is editable; existing contents are never silently overwritten.
        if output.exists() and (not output.is_dir() or any(output.iterdir())):
            raise ValueError("输出目录已有内容，请选择新的输出目录")
        return validate_config(cfg), resume or None, output

    def start(self):
        try:
            validated = self._build_config()
            if validated is None:
                return
            cfg, resume, output = validated
        except (ValueError, OSError, TypeError) as exc:
            messagebox.showerror("配置错误", str(exc), parent=self.window)
            return
        self._log_lines.clear(); self._last_ops.clear(); self._states_copy.clear()
        self.plot.reset(); self.plot.render(); self._show_log(); self._show_actions(); self._draw_empty_mask()
        output.mkdir(parents=True, exist_ok=True)
        self._event_file = (output / "gui_events.jsonl").open("w", encoding="utf-8", buffering=1)
        # _make_bridge calls this target via the original WorkerBridge and reads bridge.config.
        bridge = self._make_bridge()
        self.bridge = bridge
        bridge.config, bridge.resume, bridge.outdir = cfg, resume, output
        bridge.record_file = self._event_file
        bridge.controller = self
        self.hub.train_bridge = bridge
        self.btn_start.config(state="disabled"); self.btn_pause.config(state="normal", text="继续")
        self.btn_stop.config(state="normal")
        self.run_label.config(text="已暂停 · 等待开始", foreground="#8c641f")
        for key in ("games", "winrate", "length"):
            self.stats[key].config(text="—")
        self.stats["illegal"].config(text=str(self.bridge.trainer.illegal_action_count if hasattr(self, "bridge") and hasattr(self.bridge, "trainer") else 0))
        self.bridge.pause_event.clear()
        self.bridge.start()

    def _post_event(self, event, payload):
        if threading.current_thread() is threading.main_thread():
            self._handle_event(event, payload)
        else:
            # UIHub's drain on overflow could discard a terminal/metrics update. Our FIFO is unbounded
            # for the small per-step events and is consumed only on the UI thread.
            self._inbox.put((event, payload))

    def _make_bridge(self):
        cls = getattr(self.window, "worker_bridge_factory", type(self.bridge))
        return cls(target=self._run_bridge_job, on_event=lambda event, payload: None, name="kards_train")

    def _run_bridge_job(self, emit, should_stop, *unused):
        """WorkerBridge-compatible runner; its pause flag uses the original set=run convention."""
        bridge = self.bridge
        return self._target(emit, should_stop, lambda: not bridge.pause_event.is_set())

    def _target(self, emit, should_stop, should_pause):
        from kards_train.train.ppo import PPOTrainer
        bridge = self.bridge
        bridge.controller = self
        # The original WorkerBridge owns pause/stop and runs this target itself; workers
        # communicate with Tk only via the controller inbox.
        def event(name, **payload):
            # Bridge queue is limited. The controller inbox has no loss for these small
            # events and its handler publishes metrics/actions/state to widgets/polts.
            bridge.controller._inbox.put((name, payload))
            if name in {"metrics", "state", "episode", "eval", "log", "action", "done"}:
                bridge.record_file.write(json.dumps({"t": time.time(), "event": name, **payload}, ensure_ascii=False, default=self._json_safe) + "\n")
        trainer = None
        try:
            trainer = PPOTrainer(bridge.config, bridge.outdir, emit=event, should_stop=should_stop,
                                 should_pause=should_pause, checkpoint=bridge.resume, device=bridge.config.get("device", "cpu"))
            bridge.trainer = trainer
            result = trainer.train()
            event("done", reason="stopped" if should_stop() else "finished", ckpt_path=result)
        finally:
            if trainer is not None:
                trainer.close()
            bridge.record_file.close()

    @staticmethod
    def _json_safe(value):
        if isinstance(value, np.ndarray):
            return value.tolist()
        if isinstance(value, np.generic):
            return value.item()
        if isinstance(value, Path):
            return str(value)
        raise TypeError(type(value).__name__)

    def toggle_pause(self):
        if not self.bridge.is_alive():
            return
        if self.bridge.pause_event.is_set():
            self.bridge.pause_event.clear()
            self.run_label.config(text="已暂停", foreground="#8c641f")
            self.btn_pause.config(text="继续")
        else:
            self.bridge.set_pause(False)
            self.run_label.config(text="训练中", foreground="#1b6ca8")
            self.btn_pause.config(text="暂停")

    def stop(self):
        if self.bridge.is_alive():
            self.bridge.stop()
            self.btn_stop.config(state="disabled"); self.btn_pause.config(state="disabled")
            self.run_label.config(text="正在停止…", foreground="#8c641f")

    def health(self):
        from kards_train.env.http_client import KardsHttpClient
        from concurrent.futures import ThreadPoolExecutor
        self.health_label.config(text="正在检测…", foreground="#596776")
        url = self.server.get().strip()

        def probe():
            try:
                info = KardsHttpClient(url, timeout=3, read_retries=0).health()
                return True, f"{info.get('stateSize', '?')} 维观测 / {info.get('actionSize', '?')} 维动作"
            except Exception as exc:
                return False, str(exc)
        try:
            result = {}
            def run_probe():
                result["value"] = probe()
            worker = threading.Thread(target=run_probe, daemon=True)
            worker.start(); worker.join(timeout=6)
            if "value" not in result:
                txt = "连接超时"
                self.health_label.config(text=txt, foreground="#b24036")
                return
            ok, text = result["value"]
            self.health_label.config(text=text, foreground="#1a7565" if ok else "#b24036")
        except Exception as exc:
            self.health_label.config(text=f"连接失败：{exc}", foreground="#b24036")

    def _tick(self):
        if self._closing:
            return
        try:
            # WorkerBridge is the outbound queue, including its original terminal sentinel.
            # Keep KARDS lifecycle/metrics in the controller inbox (same thread ordering).
            self._pump_inbox(maximum=600)
            self.bridge.poll()
            if self._dirty and time.monotonic() - self._last_refresh >= .12:
                self._render_dirty()
            self._after_id = self.window.after(50, self._tick)
        except tk.TclError:
            return

    def _pump_inbox(self, maximum=320):
        for _ in range(maximum):
            try:
                event, payload = self._inbox.get_nowait()
            except queue.Empty:
                break
            self._handle_event(event, payload)
            if self._closing:
                break

    def _render_dirty(self):
        self._last_refresh = time.monotonic()
        if "log" in self._dirty:
            self._show_log()
        if "action" in self._dirty:
            self._show_actions()
        if "state" in self._dirty:
            self._update_state()
        if "plot" in self._dirty and time.monotonic() - self._last_plot >= .25:
            self.plot.render(self._plot_caption); self._last_plot = time.monotonic(); self._dirty.discard("plot")
        self._dirty.clear()

    def _update_state(self):
        from kards_train.env.kards_env import state_summary
        from matplotlib.colors import ListedColormap
        item = self._states_copy.get(self.worker_focus)
        if item is None:
            item = next(reversed(self._states_copy.values()), None)
        if item is None:
            return
        self.current_mask = np.asarray(item["mask"], dtype=np.bool_)
        info = state_summary(item["raw"], side=item["side"])
        self.session_text.set(f"session {item['sid']} · 回合 {info['turn']} · 行动方 {item['side'] or 'N/A'}")
        self.summary_text.set(f"血量 {info['health']} · 手牌 {info['hand']} · 场面 {info['units']}")
        self.summary_further.set(f"敌方血量 {info['opponent_health']} · 敌方单位 {info['enemy_units']}")
        mask = self.current_mask
        self.mask_info.set(f"合法 {int(mask.sum())} / 299 · 出牌 {int(mask[:160].sum())} · 单位 {int(mask[160:290].sum())} · 结束 {int(mask[290])} · 抉择 {int(mask[291:].sum())}")
        ax = self.mask_axes
        ax.clear()
        ax.imshow(mask.reshape(13, 23), aspect="auto", interpolation="nearest", cmap=ListedColormap(["#e5ecf2", "#038b81"]), vmin=0, vmax=1)
        ax.set_xticks([]); ax.set_yticks([])
        self.mask_figure.tight_layout(pad=.25)
        self.mask_canvas.draw_idle()

    def _handle_event(self, event, payload):
        if event == "__thread_done__":
            self.finish_buttons()
            return
        if event == "thread_done":
            return  # The original WorkerBridge emits its own completion sentinel after target().
        if event == "error":
            text = payload.get("trace", payload.get("message", "未知错误"))
            self._log_lines.append("[ERROR] " + text)
            self.run_label.config(text="发生错误", foreground="#b2473e")
            self.log_error("KARDS train error", text)
            messagebox.showerror("KARDS 训练错误", payload.get("message", "后台异常"), parent=self.window)
        elif event == "log":
            self._log_lines.append(payload.get("message", ""))
        elif event == "state":
            worker, sid = payload.get("worker", 0), payload["session_id"]
            self.worker_focus = (worker, sid)
            self._states_copy[self.worker_focus] = {"sid": sid, "mask": payload["info"]["action_mask"].copy(),
                                                    "raw": payload["info"]["raw_state"], "side": payload["info"].get("acting_side")}
        elif event == "action":
            key = (payload.get("worker", 0), payload.get("sessionId"))
            self._last_ops.append(f"w{key[0]}  {key[1]}  idx={int(payload.get('index', -1)):>3}  r={payload.get('reward', 0):+.1f}  done={bool(payload.get('done'))}{'  [截断]' if payload.get('truncated') else ''}")
            if key in self._states_copy:
                self.worker_focus = key
        elif event == "episode":
            self.stats["games"].config(text=str(payload.get("total_episodes", "—")))
            if payload.get("avg_steps") is not None:
                self.stats["length"].config(text=f"{payload['avg_steps']:.1f}")
        elif event == "eval":
            # Save compact JSON metadata. Full games and model path already exist in training artifacts.
            ci = payload["winrate_ci95"]
            self._log_lines.append(f"评测 step {payload['step']}: 胜率 {payload['winrate']:.1%}，CI95 [{ci[0]:.1%}, {ci[1]:.1%}]，步数 {payload['avg_steps']:.1f}，非法 {payload['illegal_action_count']}")
            for label, row in payload.get("per_opponent", {}).items():
                self._log_lines.append(f"  {label}: 胜率 {row['winrate']:.1%}，CI95 [{row['winrate_ci95'][0]:.1%}, {row['winrate_ci95'][1]:.1%}]，平均步数 {row['avg_steps']:.1f}，非法 {row['illegal_action_count']}，截断 {row['truncated']}")
            self.stats["winrate"].config(text=f"{payload['winrate']:.1%}")
            self.stats["length"].config(text=f"{payload['avg_steps']:.1f}")
        elif event == "metrics":
            self.stats["games"].config(text=str(payload.get("total_episodes", "—")))
            if payload.get("avg_steps") is not None:
                self.stats["length"].config(text=f"{payload['avg_steps']:.1f}")
            self.stats["illegal"].config(text=str(payload.get("illegal_action_count", 0)))
            self._plot_caption = make_plot(self.plot, payload)
            self._dirty.add("plot")
            self._log_lines.append(f"更新 {payload['optimizer_step']:,} | KL {payload['approx_kl']:.4f} | 熵 {payload['entropy']:.4f} | 非法 {payload.get('illegal_action_count', 0)}")
        elif event == "done":
            self.finish_buttons()
            self.run_label.config(text="训练完成" if payload.get("reason") == "finished" else "已安全停止", foreground="#1b6ca8")
            self._log_lines.append(f"训练结束（{payload.get('reason')}）。检查点: {payload.get('ckpt_path')}")
            if "plot" in self._dirty:
                self.plot.render(self._plot_caption); self._last_plot = time.monotonic(); self._dirty.discard("plot")
        else:
            return
        self._dirty.add("log")
        self._dirty.add("state"); self._dirty.add("action")
        if time.monotonic() - self._last_refresh >= .12:
            self._show_log()
            if "state" in self._dirty:
                self._update_state()
            if "action" in self._dirty and event in {"action", "episode", "done"}:
                self._show_actions()
            self._last_refresh = time.monotonic()
            self._dirty.clear()

    def finish_buttons(self):
        self.btn_start.config(state="normal"); self.btn_pause.config(state="disabled", text="暂停"); self.btn_stop.config(state="disabled")

    def _on_error(self, exc_type, exc, tb):
        self.log_error("KARDS GUI callback error", "".join(traceback.format_exception(exc_type, exc, tb)))

    def close(self):
        if self._closing:
            return
        self._closing = True
        if self.bridge.is_alive():
            self.stop()
            self.bridge.drain(timeout=3.0)
        self.window.hub.shutdown(timeout=.1)
        try:
            self.window.destroy()
        except tk.TclError:
            pass


def main(*, config=None, url=None, checkpoint=None, export=None):
    BaseWindow, hub_cls, worker_cls, log_info, _ = install_upstream_shell()
    # Avoid replacing the legacy bridge: our controller puts events on its existing FIFO untouched.
    BaseWindow.worker_bridge_factory = staticmethod(worker_cls)
    if export:
        return _export_dashboard(BaseWindow, hub_cls, worker_cls, export, config_path=config, model=checkpoint, server_url=url)
    window = KardsDashboard(BaseWindow, hub_cls, worker_cls, config, checkpoint, url)
    log_info("KARDS dashboard started")
    window.window.mainloop()
    return 0


def _export_dashboard(base_window, hub_cls, worker_cls, path, *, config_path=None, **kwargs):
    """Offline rendering of a recorded fixture; no game/training calls are issued."""
    from PIL import ImageGrab
    from kards_train.gui.bridge import LinePlot
    from kards_train.train.ppo import load_config
    def draw(figure, line_width=1.7, point_size=3, background="#fcfdfe", font_path=None):
        return LinePlot(figure, line_width=line_width, point_size=point_size,
                        background=background, font_path=font_path)
    records = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(records, list):
        records = {"config": config_path, "events": records}
    if not isinstance(records, dict) or not isinstance(records.get("events"), list):
        raise ValueError("monitor recording must have an events list, optionally with config")
    exported = {"config": records.get("config"), **kwargs}
    if exported.get("config") is not None:
        cfg_path = Path(exported.pop("config"))
        if cfg_path.is_file() and isinstance(load_config(cfg_path), dict):
            window = KardsDashboard(base_window, hub_cls, worker_cls, config_path=cfg_path, plot_cls=draw)
        else:
            window = KardsDashboard(base_window, hub_cls, worker_cls, plot_cls=draw)
    else:
        window = KardsDashboard(base_window, hub_cls, worker_cls, plot_cls=draw)
    for record in records["events"]:
        event = record.pop("event", "metrics")
        window._handle_event(event, record)
    window._render_dirty()
    window.window.update_idletasks()
    window.figure.canvas.draw()
    window.mask_canvas.draw()
    window.window.attributes("-topmost", True)
    window.window.update()
    time.sleep(.2)
    x, y = window.window.winfo_rootx(), window.window.winfo_rooty()
    dest = Path(str(path).replace(".json", ".png")).resolve()
    ImageGrab.grab(bbox=(x, y, x + window.window.winfo_width(), y + window.window.winfo_height())).save(dest)
    window.close()
    return 0

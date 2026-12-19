"""训练器（编排层核心）。

职责：初始化环境/在线网络/目标网络/优化器/回放池；按探索率做 ε-greedy；
n 步回报；按训练频率更新；目标网络同步；按评估间隔评估并保存最佳检查点；
每局结束检查外部中止/暂停信号。

必须通过回调上报进度事件，不得直接输出到控制台。
本模块不引入任何图形框架。
"""

import random
import time
from collections import deque

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from .constants import N_ACTIONS
from .device import device_label, resolve_device
from .encoding import encode
from .game import Game2048
from .network import ARCH_CNN, ARCH_DUELING, ARCH_RESNET, build_net
from .policy import select_action
from .replay import ReplayBuffer, PERBuffer
from .checkpoint import save_checkpoint, save_best


def _make_buffer(args):
    if args.get('per'):
        return PERBuffer(
            args['buffer'],
            alpha=args.get('per_alpha', 0.6),
            beta_start=args.get('per_beta', 0.4),
        )
    return ReplayBuffer(args['buffer'])


def _optimize(q, qt, opt, buf, args, device, distiller=None, lambda_val=0.0):
    """采样并执行一次参数更新，返回 (q_mean, loss)。

    若启用蒸馏（distiller 非空），复合损失 = TD loss + lambda_val * KD loss。
    """
    batch, indices, weights = buf.sample(args['batch'])
    if len(batch[0]) == 7:
        s, a, r, s2, d, m, gn = zip(*batch)
        gn = torch.tensor(gn, dtype=torch.float32, device=device)
    else:
        s, a, r, s2, d, m = zip(*batch)
        gn = None

    s = torch.from_numpy(np.stack(s)).to(device)
    s2 = torch.from_numpy(np.stack(s2)).to(device)
    a = torch.tensor(a, dtype=torch.int64, device=device)
    r = torch.tensor(r, dtype=torch.float32, device=device)
    d = torch.tensor(d, dtype=torch.float32, device=device)
    m = torch.from_numpy(np.stack(m)).to(device)
    if weights is None:
        weights = np.ones(args['batch'], dtype=np.float32)
    w = torch.from_numpy(weights).to(device)

    student_q = q(s)                       # 全 Q，用于 TD 的 gather 与 KD
    q_sa = student_q.gather(1, a.unsqueeze(1)).squeeze(1)

    with torch.no_grad():
        q_next_online = q(s2).masked_fill(m == 0, -1e9)
        a2 = q_next_online.argmax(1, keepdim=True)
        q_next = qt(s2).gather(1, a2).squeeze(1)
        gamma_eff = gn if gn is not None else args['gamma']
        target = r + gamma_eff * q_next * (1.0 - d)

    td_error = (q_sa - target).detach().cpu().numpy()

    td_loss = (w * F.smooth_l1_loss(q_sa, target, reduction='none')).mean()

    loss = td_loss
    kd_loss = None
    if distiller is not None:
        kd_loss = distiller.kd_loss(student_q, s)
        loss = td_loss + lambda_val * kd_loss

    opt.zero_grad()
    loss.backward()
    nn.utils.clip_grad_norm_(q.parameters(), 10.0)
    opt.step()

    if indices is not None:
        buf.update_priorities(indices, td_error)

    if kd_loss is not None:
        return (q_sa.mean().item(), loss.item(), kd_loss.item(), lambda_val)
    return q_sa.mean().item(), loss.item()


@torch.no_grad()
def _evaluate(q, n_games, device, eval_seed_base=10000):
    """评估：固定种子集合、贪心选择，返回 (平均分, 最大块)。"""
    q.eval()
    scores, tiles = [], []
    for g in range(n_games):
        env = Game2048(seed=eval_seed_base + g)
        while True:
            la = env.legal_actions()
            if not la:
                break
            s = encode(env.board)
            qv = q(torch.from_numpy(s).unsqueeze(0).to(device))[0].cpu().numpy()
            a = max(la, key=lambda k: qv[k])
            env.step(a)
        scores.append(env.score)
        tiles.append(2 ** int(env.board.max()))
    q.train()
    return float(np.mean(scores)), max(tiles)


class Trainer:
    """训练器。参数以 dict 传入，事件经 emit 回调上报。

    emit(event: str, **payload) 支持的事件：
        log(message)         关键节点日志文本
        board(board, score, steps, ep)  训练中棋盘帧（节流后）
        eval(avg_score, max_tile, improved, ep)  每次评估完成
        done(reason, ckpt_path)  正常结束或被中止
        error(message)       捕获的异常
    """

    def __init__(self, emit, should_stop=None, should_pause=None):
        self.emit = emit
        self.should_stop = should_stop if should_stop else (lambda: False)
        self.should_pause = should_pause if should_pause else (lambda: False)

    def run(self, params, output_dir, checkpoint=None):
        """params: 见 GUI/CLI 传参。返回最终检查点路径或 None。"""
        import os
        os.makedirs(output_dir, exist_ok=True)
        random.seed(params['seed'])
        np.random.seed(params['seed'])
        torch.manual_seed(params['seed'])

        device = resolve_device(params.get('device', 'auto'))
        self.emit('log', message=f'device = {device_label(device)}')

        episodes = params['episodes']
        gamma = params['gamma']
        lr = params['lr']
        batch = params['batch']
        buffer = params['buffer']
        target_sync = params['target_sync']
        eps_end = params['eps_end']
        eps_decay = params['eps_decay']
        train_every = params['train_every']
        eval_every = params['eval_every']
        eval_games = params['eval_games']
        n_step = params['n_step']
        seed = params['seed']

        env = Game2048(seed=seed)

        # 架构：优先取显式指定的 params['arch']；全新训练默认纯 CNN；
        # 续训时若未显式指定则沿用检查点架构。
        arch = params.get('arch', ARCH_CNN) or ARCH_CNN
        if checkpoint:
            from .checkpoint import peek_arch
            try:
                ckpt_arch = peek_arch(checkpoint, device)
            except Exception:
                ckpt_arch = arch
            if not params.get('arch'):
                arch = ckpt_arch
        if not checkpoint:
            q = build_net(arch).to(device)
            qt = build_net(arch).to(device)
            qt.load_state_dict(q.state_dict())
            opt = torch.optim.Adam(q.parameters(), lr=lr)
        buf = _make_buffer(params)

        eps, gstep, t0 = 1.0, 0, time.time()
        best_score = -1.0
        start_ep = 1

        if checkpoint:
            from .checkpoint import load_checkpoint
            q, qt, meta = load_checkpoint(checkpoint, device, need_optimizer=False)
            opt = torch.optim.Adam(q.parameters(), lr=lr)
            opt_state = meta.get('opt_state')
            if opt_state:
                try:
                    opt.load_state_dict(opt_state)
                except (ValueError, KeyError):
                    self.emit('log', message='optimizer state incompatible, skipped')
            gstep = meta['gstep']
            best_score = meta['best_score']
            eps = meta['eps']
            start_ep = meta['ep'] + 1
            arch = meta.get('arch', arch)
            if meta.get('warn'):
                self.emit('log', message=meta['warn'])
            self.emit('log', message=f'resumed: ep={start_ep}, step={gstep}, eps={eps:.3f}')

        # 目标网络同步：Dueling DQN 启用软更新，其余架构保持硬同步
        use_soft_update = (arch in (ARCH_DUELING, ARCH_RESNET))
        tau = float(params.get('tau', 0.005))
        if use_soft_update:
            self.emit('log', message=f'target network: soft update (tau={tau})')
        self.emit('log', message=f'network arch = {arch}')

        # 蒸馏：可选从教师模型蒸馏到学生（学生架构不限）
        distiller = None
        if params.get('distill_enabled'):
            from .distill import Distiller
            teacher_path = params.get('distill_teacher', '')
            if teacher_path and os.path.exists(teacher_path):
                try:
                    distiller = Distiller(
                        teacher_path, device,
                        loss_type=params.get('distill_loss', 'mse'),
                        normalize=bool(params.get('distill_normalize', True)),
                        temperature=float(params.get('distill_temp', 1.0)),
                        lambda_init=float(params.get('distill_lambda_init', 0.6)),
                        lambda_end=float(params.get('distill_lambda_end', 0.05)),
                        lambda_steps=int(params.get('distill_lambda_steps', 200000)),
                        lambda_mode=params.get('distill_lambda_mode', 'linear'),
                    )
                    self.emit('log', message=f'KD distillation ON: {distiller}')
                except Exception as e:
                    self.emit('log', message=f'distill load failed, continue w/o KD: {e}')
                    distiller = None
            else:
                self.emit('log', message='distill enabled but teacher path missing/not found, continue w/o KD')

        # 训练时 Expectimax 介入（非蒸馏数据收集时用 Expectimax 选动作）
        expimax_enabled = bool(params.get('expimax_enabled', False))
        expimax_prob = float(params.get('expimax_prob', 0.1))
        expimax_strategy = params.get('expimax_strategy', 'adaptive')
        expimax_divergence_boost = bool(params.get('expimax_divergence_boost', False))
        expimax_boost = float(params.get('expimax_boost', 5.0))
        if expimax_enabled:
            self.emit('log', message=(
                f'Expectimax interleave ON: prob={expimax_prob:.2f}, '
                f'depth={expimax_strategy}, divergence_boost={expimax_divergence_boost}'))

        n_step_buf = deque(maxlen=n_step)
        last_frame_emit = 0.0
        ep = start_ep
        ckpt_path = None
        try:
            for ep in range(start_ep, episodes + 1):
                while self.should_pause():
                    time.sleep(0.05)
                    if self.should_stop():
                        break
                if self.should_stop():
                    self.emit('done', reason='stopped', ckpt_path=ckpt_path)
                    return ckpt_path

                s = encode(env.reset())
                ep_steps = 0
                first_high_prio = False
                while True:
                    la = env.legal_actions()
                    if not la:
                        break

                    if random.random() < eps:
                        a = random.choice(la)
                    else:
                        with torch.no_grad():
                            qv = q(torch.from_numpy(s).unsqueeze(0).to(device))[0].cpu().numpy()
                        a_model = max(la, key=lambda k: qv[k])
                        a = a_model
                        # Expectimax 介入：以概率 expimax_prob 用 Expectimax 选动作
                        if expimax_enabled and random.random() < expimax_prob:
                            a_exp = select_action(
                                expimax_strategy, q, env.board, la, device, gamma)
                            if expimax_divergence_boost and a_exp != a_model:
                                # 分歧样本：若这是当前 n 步窗口首条，标记高优先级
                                if len(n_step_buf) == 0:
                                    first_high_prio = True
                            a = a_exp

                    nb, r, done = env.step(a)
                    s2 = encode(nb)

                    mask = np.zeros(N_ACTIONS, dtype=np.float32)
                    if not done:
                        mask[env.legal_actions()] = 1.0
                    n_step_buf.append((s, a, r, s2, float(done), mask))

                    if len(n_step_buf) == n_step or done:
                        if len(n_step_buf) > 0:
                            R, gamma_pow, hit_done = 0.0, 1.0, False
                            for (_, _, ri, _, di, _) in n_step_buf:
                                R += gamma_pow * ri
                                gamma_pow *= gamma
                                if di:
                                    hit_done = True
                                    break
                            s0, a0, _, _, _, _ = n_step_buf[0]
                            sN, _, _, _, _, maskN = n_step_buf[-1]
                            gamma_n = 0.0 if hit_done else gamma_pow
                            if first_high_prio and expimax_divergence_boost and hasattr(buf, 'max_priority'):
                                buf.push((s0, a0, R, sN, float(hit_done), maskN, gamma_n),
                                         priority=buf.max_priority * expimax_boost)
                            else:
                                buf.push((s0, a0, R, sN, float(hit_done), maskN, gamma_n))
                        n_step_buf.clear()
                        first_high_prio = False
                    s = s2
                    gstep += 1
                    ep_steps += 1

                    eps = max(eps_end, 1.0 - (1.0 - eps_end) * gstep / eps_decay)

                    if len(buf) >= 1000 and gstep % train_every == 0:
                        try:
                            if distiller is not None:
                                lv = distiller.lambda_at(gstep)
                                _optimize(q, qt, opt, buf, params, device,
                                          distiller, lv)
                            else:
                                _optimize(q, qt, opt, buf, params, device)
                        except Exception as e:
                            import traceback as _tb
                            self.emit('log', message=f'optimize error: {e}')
                            self.emit('log', message=_tb.format_exc())

                    if use_soft_update:
                        # Dueling DQN：目标网络软更新，每步按 tau 向在线网络靠拢
                        with torch.no_grad():
                            for tp, op in zip(qt.parameters(), q.parameters()):
                                tp.mul_(1.0 - tau).add_(op, alpha=tau)
                    elif gstep % target_sync == 0:
                        # 普通 DQN：硬同步（整份复制）
                        qt.load_state_dict(q.state_dict())

                    # 节流上报棋盘帧（每 0.2 秒最多一帧）
                    now = time.time()
                    if now - last_frame_emit >= 0.2:
                        last_frame_emit = now
                        self.emit('board', board=env.board.copy(),
                                  score=env.score, steps=ep_steps, ep=ep)

                    if self.should_stop():
                        break

                    if done:
                        break

                if self.should_stop():
                    self.emit('done', reason='stopped', ckpt_path=ckpt_path)
                    return ckpt_path

                if ep % 50 == 0:
                    self.emit('log', message=f'ep {ep:5d} | step {gstep:7d} | eps {eps:.3f} | '
                              f'score(last) {env.score:6d} | buf {len(buf):6d} | '
                              f'{time.time() - t0:.0f}s')

                if ep % eval_every == 0:
                    sc, tile = _evaluate(q, eval_games, device)
                    improved = sc > best_score
                    self.emit('eval', avg_score=sc, max_tile=tile,
                              improved=improved, ep=ep)
                    if improved:
                        best_score = sc
                        ckpt_path = save_checkpoint(
                            f'{output_dir}/ckpt_ep{ep}.pt', q, qt, opt, ep, gstep, best_score, eps)
                        save_best(f'{output_dir}/best.pt', q, qt, opt, ep, gstep, best_score, eps)
                        self.emit('log', message=f'--- eval ep {ep}: avg_score {sc:.1f}, '
                                  f'max_tile {tile} [NEW BEST] saved -> {ckpt_path} ---')
                    else:
                        self.emit('log', message=f'--- eval ep {ep}: avg_score {sc:.1f}, '
                                  f'max_tile {tile} ---')
            # 正常完成：保存最终检查点
            ckpt_path = save_checkpoint(
                f'{output_dir}/ckpt_ep{ep}.pt', q, qt, opt, ep, gstep, best_score, eps)
            self.emit('done', reason='finished', ckpt_path=ckpt_path)
            self.emit('log', message=f'done. model saved to {ckpt_path}')
            return ckpt_path
        except Exception as e:
            import traceback
            self.emit('error', message=str(e), trace=traceback.format_exc())
            return None
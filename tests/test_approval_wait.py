# -*- coding: utf-8 -*-
"""CLI 审批等待语义的离线验证（不连模型、不碰真实终端）。

审批面板是串行渲染的，一次只显示一个。这里锁定三件事：

1. 计时起点    —— 审批预算从「轮到渲染」开始算，排队时间不消耗预算。
                  否则多个审批排队时后面的会被前面的耗时吃掉，用户在面板上
                  按了回车却被静默丢弃，还连带把整轮任务判成「用户中断」。
2. 中断隔离    —— 只有用户主动选「中断」才置位全局标记；系统清理
                  （/clear、/exit）和单次拒绝都不该置位。
3. 不会挂死    —— 没有渲染者（无人值守 / 渲染器未注册）时，工具线程仍能
                  自行退出，不永久阻塞。

运行：python -m unittest tests.test_approval_wait -v
"""

import threading
import time
import unittest

import tools.approval as A


class ApprovalWaitTest(unittest.TestCase):
    def setUp(self):
        self._saved_cap = A._QUEUE_WAIT_CAP
        A._web_bridge = None
        A._no_approve = False
        A.set_auto_approve(False)
        A.clear_break()
        A.set_cli_renderer(None)
        self._drain()

    def tearDown(self):
        A.set_cli_renderer(None)
        A.set_auto_approve(False)
        A.clear_break()
        A._QUEUE_WAIT_CAP = self._saved_cap
        self._drain()

    @staticmethod
    def _drain():
        with A._cli_lock:
            A._cli_queue.clear()
            A._cli_pending.clear()

    def _ask(self, tag, timeout=5.0, out=None):
        """必须在独立线程里跑：登记后阻塞等渲染侧回填。"""
        t0 = time.monotonic()
        try:
            ok = A.request_approval(tag, {"path": tag}, timeout=timeout)
            r = ("approve" if ok else "reject", time.monotonic() - t0)
        except A.ApprovalBreak:
            r = ("break", time.monotonic() - t0)
        if out is not None:
            out[tag] = r
        return r

    def _spawn(self, tag, **kw):
        t = threading.Thread(target=self._ask, args=(tag,), kwargs=kw, daemon=True)
        t.start()
        return t

    @staticmethod
    def _serve(n, deadline_s):
        served = 0
        t0 = time.monotonic()
        while time.monotonic() - t0 < deadline_s and served < n:
            if A.service_pending_approval() != "none":
                served += 1
            time.sleep(0.01)
        return served

    # ---- 1. 计时起点 ----

    def test_排队时间不计入审批预算(self):
        """前一个占掉大部分时间，后一个仍须拿到完整预算。

        这是本次要修的核心：预算若从登记时刻起算，后一个会在用户还没看到
        面板时就被撤回，用户按键被静默丢弃。
        """
        A.set_cli_renderer(
            lambda req: (time.sleep(1.2 if req["tool_name"] == "A" else 0.4),
                         "approve")[1])
        out = {}
        tA = self._spawn("A", timeout=1.5, out=out)
        time.sleep(0.05)
        tB = self._spawn("B", timeout=1.5, out=out)
        self._serve(2, 10)
        tA.join(10)
        tB.join(10)

        self.assertEqual(out["A"][0], "approve")
        self.assertEqual(out["B"][0], "approve",
                         f"排队吃了预算: {out.get('B')}")
        # B 的实际耗时必然超过自身预算（1.2+0.4 > 1.5），证明排队未计入
        self.assertGreater(out["B"][1], 1.5)
        self.assertFalse(A.break_requested.is_set())

    def test_单个审批超时后判中断(self):
        """用户走开：渲染侧按预算超时，视为中断。"""
        A.set_cli_renderer(lambda req: (time.sleep(1.2), "approve")[1])
        out = {}
        t = self._spawn("patch_file", timeout=0.5, out=out)
        self._serve(1, 6)
        t.join(6)
        self.assertEqual(out["patch_file"][0], "break")

    # ---- 2. 中断隔离 ----

    def test_拒绝不置位全局中断(self):
        A.set_cli_renderer(lambda req: "reject")
        out = {}
        t = self._spawn("write_file", timeout=3.0, out=out)
        self._serve(1, 5)
        t.join(5)
        self.assertEqual(out["write_file"][0], "reject")
        self.assertFalse(A.break_requested.is_set())

    def test_用户选中断才置位全局标记(self):
        A.set_cli_renderer(lambda req: "break")
        out = {}
        t = self._spawn("patch_file", timeout=3.0, out=out)
        self._serve(1, 5)
        t.join(5)
        self.assertEqual(out["patch_file"][0], "break")
        self.assertTrue(A.break_requested.is_set())

    def test_系统清理不置位全局中断(self):
        """/clear、/exit 清理在途请求是系统行为，不是用户选择中断。"""
        A.set_cli_renderer(lambda req: "approve")
        out = {}
        t = self._spawn("patch_file", timeout=10.0, out=out)
        time.sleep(0.3)
        n = A.cancel_pending_approvals()
        t.join(5)
        self.assertEqual(n, 1)
        self.assertEqual(out["patch_file"][0], "break")
        self.assertFalse(A.break_requested.is_set())

    # ---- 3. 不会挂死 ----

    def test_无渲染者时能自行退出(self):
        """无人值守（渲染器未注册）：靠排队上限兜底，不永久阻塞。"""
        A._QUEUE_WAIT_CAP = 0.5
        out = {}
        t = self._spawn("patch_file", timeout=5.0, out=out)
        t.join(5)
        self.assertFalse(t.is_alive(), "工具线程永久挂死")
        self.assertEqual(out["patch_file"][0], "break")

    def test_渲染器抛异常时工具线程不挂死(self):
        def boom(_req):
            raise KeyboardInterrupt()

        A.set_cli_renderer(boom)
        out = {}
        t = self._spawn("patch_file", timeout=10.0, out=out)
        time.sleep(0.3)

        def svc():
            try:
                A.service_pending_approval()
            except KeyboardInterrupt:
                pass

        ts = threading.Thread(target=svc, daemon=True)
        ts.start()
        ts.join(5)
        t.join(5)
        self.assertFalse(t.is_alive(), "工具线程永久挂死")
        self.assertEqual(out["patch_file"][0], "break")

    # ---- 4. 无残留 ----

    def test_流程结束后队列与登记表清空(self):
        A.set_cli_renderer(lambda req: "approve")
        out = {}
        t = self._spawn("patch_file", timeout=3.0, out=out)
        self._serve(1, 5)
        t.join(5)
        time.sleep(0.2)
        self.assertEqual(A.pending_approval_count(), 0)
        self.assertFalse(A.has_pending_approval())
        with A._cli_lock:
            self.assertEqual(len(A._cli_pending), 0)

    def test_轮次免审批不占队列(self):
        """shift 全放行时必须直接返回，不能进队列等渲染。"""
        calls = {"n": 0}

        def r(req):
            calls["n"] += 1
            return "approve"

        A.set_cli_renderer(r)
        A.set_auto_approve(True)
        self.assertTrue(A.request_approval("patch_file", {}, timeout=1.0))
        self.assertEqual(calls["n"], 0)
        self.assertEqual(A.pending_approval_count(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

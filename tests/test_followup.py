"""多轮追问改写（followup）回归测试：无 LLM 启发式 + LLM 成功/失败降级。

这是会话记忆与省略式追问的主链：改写结果会透传给识别/归因链路，
失败时不能阻塞主流程，也不能把完整问题强加上下文字符串。
"""
from __future__ import annotations

from sqlpa.business.followup import is_likely_followup, rewrite


class _FakeLLM:
    def __init__(self, reply="", exc=None):
        self.reply = reply
        self.exc = exc
        self.prompts = []

    def complete(self, prompt):
        self.prompts.append(prompt)
        if self.exc:
            raise self.exc
        return self.reply


def test_is_likely_followup_rules():
    assert is_likely_followup("那 SP 呢？", []) is False          # 无历史不算追问
    assert is_likely_followup("", [{"question": "GMV"}]) is False
    assert is_likely_followup("   ", [{"question": "GMV"}]) is False
    assert is_likely_followup("那呢", [{"question": "GMV"}]) is True   # 很短
    assert is_likely_followup("再按品类拆一下", [{"question": "GMV"}]) is True
    assert is_likely_followup("2026 年各州 GMV 分别是多少", [{"question": "GMV"}]) is False


def test_rewrite_no_history_returns_original():
    q = "2018年6月 GMV 为什么跌？"
    out, used = rewrite(q, [])
    assert out == q and used is False


def test_rewrite_without_llm_short_followup_appends_context():
    history = [{"question": "2018年6月各州 GMV", "metric": "gmv"}]
    out, used = rewrite("那 SP 呢", history)
    assert used is True
    assert out.startswith("那 SP 呢")
    assert "2018年6月各州 GMV" in out and "追问" in out


def test_rewrite_without_llm_complete_question_unchanged():
    history = [{"question": "2018年6月各州 GMV", "metric": "gmv"}]
    q = "2018年5月各品类订单量是多少"
    out, used = rewrite(q, history)
    assert out == q and used is False


def test_rewrite_with_llm_uses_last_three_history_turns_and_metric():
    history = [
        {"question": "q1", "metric": "m1"},
        {"question": "q2", "metric": "m2"},
        {"question": "q3", "metric": "m3"},
        {"question": "q4", "metric": "gmv"},
    ]
    llm = _FakeLLM(reply='  "2018年6月 SP 的 GMV 是多少"  \n')
    out, used = rewrite("那 SP 呢", history, llm=llm)
    assert out == "2018年6月 SP 的 GMV 是多少" and used is True
    prompt = llm.prompts[0]
    assert "q4" in prompt and "gmv" in prompt
    assert "q1" not in prompt, "只带最近 3 轮，控 token"
    assert "那 SP 呢" in prompt and "改写后的问题" in prompt


def test_rewrite_llm_empty_reply_falls_back_to_heuristic():
    history = [{"question": "2018年6月各州 GMV"}]
    out, used = rewrite("那 SP 呢", history, llm=_FakeLLM(reply="   "))
    assert used is True and "2018年6月各州 GMV" in out
    assert "追问" in out


def test_rewrite_llm_exception_falls_back_without_blocking():
    history = [{"question": "2018年6月各州 GMV"}]
    out, used = rewrite("那 SP 呢", history, llm=_FakeLLM(exc=RuntimeError("gateway 502")))
    assert used is True and out.startswith("那 SP 呢") and "2018年6月各州 GMV" in out

    # 完整问题在 LLM 失败后仍原样返回，不因一次抖动被强加上下文
    q = "2018年5月各品类订单量是多少"
    out2, used2 = rewrite(q, history, llm=_FakeLLM(exc=RuntimeError("timeout")))
    assert out2 == q and used2 is False

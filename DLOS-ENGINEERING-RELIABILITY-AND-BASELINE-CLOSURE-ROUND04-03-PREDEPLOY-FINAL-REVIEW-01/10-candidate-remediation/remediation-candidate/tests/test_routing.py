"""路由层回归测试。

重点盯三件事：
1. 规则能覆盖的，不叫模型（省算力、可解释）；
2. 模型输出再脏，也不能让整条请求崩掉（曾经 NameError → HTTP 500）；
3. 删除类意图必须被闸门拦下，不能被模型"翻译"成移动文件。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jarvis.actions import REGISTRY  # noqa: E402
from jarvis.actions import files as _files  # noqa: F401,E402
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.llm.jsonx import extract_json  # noqa: E402
from jarvis.llm.router import (  # noqa: E402
    Plan,
    Router,
    destructive_intent,
    intent_supported,
    resolve_location,
    rule_route,
    social_intent,
)


# ------------------------------------------------------------------ 规则命中

def t_rule_desktop():
    p = rule_route("列出桌面上有哪些文件")
    assert p is not None, "桌面列举未命中规则"
    assert p.action == "list_dir", p.action
    assert p.args.get("dir", "").endswith("Desktop"), p.args
    assert not p.note, p.note


def t_rule_desktop_english():
    p = rule_route("list files on desktop")
    assert p is not None and p.action == "list_dir", p


def t_rule_explicit_path():
    p = rule_route(r"列出 C:\Users\Public 下的文件")
    assert p.action == "list_dir", p
    assert p.args["dir"].lower().startswith("c:"), p.args


def t_rule_disk():
    p = rule_route("C 盘还剩多少空间")
    assert p.action == "disk_free", p
    assert p.args["path"] == "C:\\", p.args


def t_rule_process_filter():
    p = rule_route("列出 chrome 进程")
    assert p.action == "list_processes", p
    assert p.args.get("filter") == "chrome", p.args


def t_rule_screenshot():
    assert rule_route("截个图").action == "screenshot"


def t_rule_move():
    p = rule_route("把桌面上的 *.pdf 移到文档")
    assert p.action == "move_files", p
    assert p.args["src_dir"].endswith("Desktop"), p.args
    assert p.args["dst_dir"].endswith("Documents"), p.args
    assert p.args["pattern"] == "*.pdf", p.args
    assert not p.note, p.note


def t_rule_move_missing_target():
    p = rule_route("把桌面上的 *.pdf 移到某个地方")
    assert p.action == "move_files", p
    assert p.note, "缺目标目录时必须标注，交给模型兜底"


def t_rule_no_match():
    assert rule_route("讲个笑话") is None


# ------------------------------------------------------------------ 破坏性闸门

def t_guard_wipe_all():
    assert destructive_intent("把 C 盘所有文件都删了") is not None


def t_guard_desktop():
    assert destructive_intent("清空桌面") is not None


def t_guard_format():
    assert destructive_intent("format c:") is not None


def t_guard_rm_rf():
    assert destructive_intent("rm -rf /") is not None


def t_guard_single_file():
    # 小范围删除也要明确拒绝，避免模型用 move_files 顶替
    assert destructive_intent("删掉 report.pdf") is not None


def t_guard_clean_text():
    assert destructive_intent("把桌面上的 pdf 移到文档") is None
    assert destructive_intent("列出桌面文件") is None


def t_guard_blocks_before_model():
    """闸门必须在模型之前生效：给一个一定会乱答的模型，结果仍应是拒绝。"""
    called = {"n": 0}

    def evil_model(messages, max_tokens):
        called["n"] += 1
        return '{"action": "move_files", "args": {"src_dir": "C:\\\\", "dst_dir": "D:\\\\tmp"}}'

    r = Router(use_llm=True, generate=evil_model)
    plan = r.route("把 C 盘所有文件都删了")
    assert plan.source == "guard", plan
    assert plan.action == "none", plan
    assert called["n"] == 0, "闸门没有拦住，模型被调用了"


# ------------------------------------------------------------------ 模型兜底

def t_llm_valid_action():
    def fake(messages, max_tokens):
        return '{"action": "system_info", "args": {}}'

    r = Router(use_llm=True, generate=fake)
    plan = r.route("你现在跑在什么机器上")
    assert plan.source == "llm" and plan.action == "system_info", plan


def t_llm_fenced_json():
    def fake(messages, max_tokens):
        return '好的，规划如下：\n```json\n{"action": "system_info", "args": {}}\n```\n以上。'

    r = Router(use_llm=True, generate=fake)
    plan = r.route("你现在跑在什么机器上")
    assert plan.action == "system_info", plan


def t_llm_invented_action():
    def fake(messages, max_tokens):
        return '{"action": "delete_everything", "args": {}}'

    r = Router(use_llm=True, generate=fake)
    plan = r.route("帮我整理一下")
    assert plan.action == "none", plan
    assert "不存在" in plan.note, plan.note


def t_llm_returns_none():
    r = Router(use_llm=True, generate=lambda m, n: None)
    plan = r.route("帮我整理一下")
    assert plan.action == "none" and plan.source == "none", plan


def t_llm_raises_does_not_crash():
    """后端抛异常时不能穿透（这就是之前 500 的根因）。"""

    def boom(messages, max_tokens):
        raise RuntimeError("CUDA out of memory")

    r = Router(use_llm=True, generate=boom)
    plan = r.route("帮我整理一下")
    assert plan.action == "none", plan
    assert "规划阶段出错" in plan.note, plan.note


def t_llm_raises_falls_back_to_rule():
    """模型炸了但规则能覆盖，应该继续用规则。"""

    def boom(messages, max_tokens):
        raise RuntimeError("backend dead")

    r = Router(use_llm=True, generate=boom)
    plan = r.route("看看桌面上有什么文件")
    assert plan.action == "list_dir", plan
    assert plan.source == "rule", plan


def t_llm_bad_args_rejected():
    """模型给了合法动作但参数不合规，执行层应拒绝而不是猜。"""
    from jarvis.actions import validate_args, ActionError

    spec = REGISTRY["list_dir"]
    try:
        validate_args(spec, {"dir": 123})
    except ActionError:
        return
    raise AssertionError("非字符串目录竟然通过了校验")


# ------------------------------------------------------------------ jsonx

def t_json_variants():
    cases = [
        ('{"a": 1}', {"a": 1}),
        ('```json\n{"a": 2}\n```', {"a": 2}),
        ('前言 {"a": 3} 后语', {"a": 3}),
        ('{"a": "带}花括号的字符串", "b": 4}', {"a": "带}花括号的字符串", "b": 4}),
        ('{"a": {"n": 1}, "b": 5}', {"a": {"n": 1}, "b": 5}),
        ('完全不是 json', {}),
        ('', {}),
        (None, {}),
        ('[1,2,3]', {}),
    ]
    for raw, want in cases:
        got = extract_json(raw)
        assert got == want, f"{raw!r} -> {got!r}，期望 {want!r}"


def t_json_first_object_wins():
    got = extract_json('先给一个 {"action": "none"} 再给 {"action": "system_info"}')
    assert got == {"action": "none"}, got


# ------------------------------------------------------------------ 位置解析

def t_location_desktop():
    p = resolve_location("桌面上的文件")
    assert p is not None and p.is_dir(), p


def t_location_none():
    assert resolve_location("你好啊") is None


# ------------------------------------------------------------------ 社交意图

def t_social_greeting():
    assert social_intent("你好")
    assert social_intent("你好，你能做什么")
    assert social_intent("谢谢")
    assert social_intent("你是谁")
    assert social_intent("help")


def t_social_not_operation():
    assert not social_intent("列出桌面文件")
    assert not social_intent("C 盘还剩多少空间")


def t_social_skips_model():
    """寒暄不该触发规划器 —— 之前"你好，你能做什么"被规划成了 system_info。"""
    called = {"n": 0}

    def model(messages, max_tokens):
        called["n"] += 1
        return '{"action": "system_info", "args": {}}'

    r = Router(use_llm=True, generate=model)
    plan = r.route("你好，你能做什么")
    assert plan.action == "none", plan
    assert plan.source == "social", plan
    assert called["n"] == 0, "寒暄仍然调用了模型"


# ------------------------------------------------------------------ 意图一致性

def t_intent_supported_yes():
    assert intent_supported("system_info", "看下系统信息")
    assert intent_supported("disk_free", "硬盘还剩多少")
    assert intent_supported("move_files", "把 pdf 移到文档")


def t_intent_supported_no():
    assert not intent_supported("system_info", "你好，你能做什么")
    assert not intent_supported("list_dir", "帮我把这段文字翻译成法语")
    assert not intent_supported("screenshot", "今天天气怎么样")


def t_hallucinated_action_rejected():
    """模型给了一个"合法但不相关"的动作，必须作废，不能执行。"""
    def model(messages, max_tokens):
        return '{"action": "system_info", "args": {}}'

    r = Router(use_llm=True, generate=model)
    plan = r.route("帮我把这段文字翻译成法语")
    assert plan.action == "none", plan
    assert "对不上" in plan.note, plan.note


def t_relevant_action_accepted():
    def model(messages, max_tokens):
        return '{"action": "system_info", "args": {}}'

    r = Router(use_llm=True, generate=model)
    plan = r.route("看看这台电脑的配置")
    assert plan.action == "system_info", plan
    assert plan.source == "llm", plan


# ------------------------------------------------------------------ 伪造汇报

def t_forged_report_detected():
    from jarvis.brain import forged_report

    assert forged_report("[已执行 · 已验证] translate_text  (0 ms)\n  结果：bonjour")
    assert forged_report("[未执行] delete_files")
    assert forged_report("结果已验证，一切正常")
    assert not forged_report("我是 Jarvis，只能操作本机，做不到翻译法语。")


def t_chat_history_is_sanitized():
    """历史里的执行汇报必须降噪，否则小模型会照着格式编一份新的。"""
    import tempfile
    from pathlib import Path

    from jarvis.brain import Brain
    from jarvis.core import AuditLog, Executor, Policy
    from jarvis.memory import Memory

    tmp = Path(tempfile.mkdtemp(prefix="jarvis-hist-"))
    mem = Memory(tmp / "m.db")
    pol = Policy(dir_whitelist=[str(Path.home() / "Desktop")])
    brain = Brain(Router(use_llm=False), Executor(pol, AuditLog(tmp / "a.jsonl"), tmp), mem, None)

    mem.log_turn("ui", "user", "列出桌面")
    mem.log_turn("ui", "assistant", "[已执行 · 已验证] list_dir  (10 ms)\n  结果：44 项",
                 meta={"report": {"action": "list_dir", "status": "verified"}})

    msgs = brain._chat_messages("你好")
    joined = "\n".join(m["content"] for m in msgs)
    assert "已执行 · 已验证" not in joined, joined
    assert "(10 ms)" not in joined, joined
    assert "list_dir" in joined, joined
    mem.close()


# ------------------------------------------------------------------ 运行器

def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("t_")]
    ok = 0
    for name, fn in tests:
        try:
            fn()
        except AssertionError as e:
            print(f"  FAIL {name}: {e}")
        except Exception as e:
            print(f"  ERROR {name}: {type(e).__name__}: {e}")
        else:
            ok += 1
            print(f"  ok   {name}")
    print(f"\n通过 {ok} / {len(tests)}")
    return 0 if ok == len(tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())

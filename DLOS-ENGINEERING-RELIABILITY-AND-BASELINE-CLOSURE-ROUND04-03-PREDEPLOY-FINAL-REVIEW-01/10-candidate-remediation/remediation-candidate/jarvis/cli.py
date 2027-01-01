"""命令行入口。

启动：python -m jarvis.cli    或在项目根目录运行 run.bat
"""

from __future__ import annotations

import os
import sys
import tomllib
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.actions import REGISTRY  # noqa: E402
from jarvis.actions import files as _files  # noqa: F401,E402  触发注册
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.checkpoint import CheckpointStore  # noqa: E402
from jarvis.core.flags import Flags  # noqa: E402
from jarvis.core.idempotency import IdempotencyStore  # noqa: E402
from jarvis.core.policy import resolve_data_dir  # noqa: E402
from jarvis.llm.client import LLMClient, LLMUnavailable  # noqa: E402
from jarvis.llm.router import Router  # noqa: E402
from jarvis.memory import Memory  # noqa: E402

BANNER = """
╭──────────────────────────────────────────────╮
│  Jarvis 0.1  ·  全本地 · 可审计 · 可撤销      │
│  输入 /help 查看命令，/quit 退出              │
╰──────────────────────────────────────────────╯
"""

HELP = """可用命令：
  /tools              查看已注册动作及其风险等级
  /audit [n]          查看最近 n 条审计记录（默认 8）
  /facts              查看全部已知事实
  /remember k=v       写入一条事实
  /recall k           查询一条事实
  /find 关键词        按相关度找记忆（关键词 + 语义 + 权重 + 时间衰减）
  /forget k           删除一条事实
  /note 文本          记一条随手笔记
  /notes              看最近笔记
  /undo               撤销上一次可撤销的操作
  /checkpoints        看最近动过文件的任务（可按任务回滚）
  /rollback [任务号]  按任务回滚文件写（不填任务号 = 刚才那一次）
  /export             导出记忆为 JSON
  /quit               退出

直接输入中文即可，例如：
  截图
  查一下磁盘空间
  看看 D:\\Projects 里有什么
  打开记事本
"""


def load_config() -> dict:
    cfg_path = ROOT / "config.toml"
    if not cfg_path.exists():
        return {}
    with open(cfg_path, "rb") as f:
        return tomllib.load(f)


def build(cfg: dict, data_dir: Path | None = None):
    paths = cfg.get("paths", {})
    if data_dir is None:
        data_dir = resolve_data_dir(str(ROOT / paths.get("data_dir", "data")))

    pol_cfg = cfg.get("policy", {})
    policy = Policy(
        app_whitelist=pol_cfg.get("app_whitelist", []),
        dir_whitelist=[str(Path(d).expanduser()) for d in pol_cfg.get("dir_whitelist", [])],
        auto_confirm_medium=bool(pol_cfg.get("auto_confirm_medium", False)),
    )

    audit = AuditLog(data_dir / "audit.jsonl")
    memory = Memory(data_dir / "memory.db")
    # 幂等记录和 HTTP 入口共用同一个库文件。两条入口的差别只在"谁来调用"，
    # 不该在"同一次调用会不会被做两遍"上有差别。
    try:
        idem = IdempotencyStore(data_dir / "idempotency.db")
    except Exception as e:
        print(f"[警告] 幂等记录不可用：{type(e).__name__}: {e}（退化为每次都执行）")
        idem = None
    # 检查点：和 HTTP 入口共用同一个库文件。两条入口的差别只在"谁来调用"，
    # 不该在"这条命令能不能撤"上有差别。
    ck = None
    if Flags.from_config(cfg.get("features")).on("checkpoint_enabled"):
        try:
            ck = CheckpointStore(data_dir / "checkpoints.db", data_dir / "checkpoints")
        except Exception as e:
            print(f"[警告] 检查点不可用：{type(e).__name__}: {e}（只剩一次性 undo）")
    executor = Executor(policy, audit, data_dir, idempotency=idem, checkpoint=ck)

    client = None
    llm_cfg = cfg.get("llm", {})
    try:
        client = LLMClient(
            base_url=llm_cfg.get("base_url", "http://127.0.0.1:1234/v1"),
            model=llm_cfg.get("model", "qwen3-8b"),
            timeout=int(llm_cfg.get("timeout_s", 60)),
            allow_remote=bool(llm_cfg.get("allow_remote", False)),
        )
    except ValueError as e:
        print(f"[配置] {e}\n[配置] 已切换为纯规则模式。")

    router = Router(client, use_llm=bool(cfg.get("router", {}).get("use_llm", True)))
    return policy, audit, memory, executor, client, router, ck


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    cfg = load_config()
    # 测试模式：在任何数据库/审计写入前完成纯预检并建立隔离目录
    data_dir = None
    tr = os.environ.get("JARVIS_TEST_ROOT", "")
    if not tr.strip():
        tr = ""
    if tr:
        from .config import plan_config
        from .isolation import IsolationError, initialize_test_paths
        _raw, _paths, report, _cfg_p = plan_config(ROOT, test_root=tr)
        if report["boundary_check"] != "PASS":
            print("  [错误] 隔离预检失败，拒绝启动（未写入任何数据/审计）：\n  - "
                  + "\n  - ".join(report["violations"]))
            return 4
        initialize_test_paths(_paths)
        data_dir = _paths.data
    policy, audit, memory, executor, client, router, ck = build(cfg, data_dir=data_dir)

    print(BANNER)
    if client and client.available():
        print(f"[模型] 已连接本地推理服务：{client.base_url} / {client.model}")
    else:
        print("[模型] 未检测到本地推理服务，当前为纯规则模式（基础指令仍可用）")
    print(f"[审计] {audit.path}")
    print(f"[记忆] {memory.path}")
    print()
    # CLI 没有编排器，所以每一条指令自己造一个任务号 —— 检查点按任务号归档，
    # 没有它就只能记成"无任务"，而"无任务"的记录没法按任务回滚。
    # 一行一条指令的粒度刚好够用：`/rollback` 不带参数就是撤刚才那一下。
    last_task = ""

    while True:
        try:
            line = input("你 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue

        if line.startswith("/"):
            cmd, _, rest = line.partition(" ")
            rest = rest.strip()

            if cmd in ("/quit", "/exit", "/q"):
                break
            elif cmd == "/help":
                print(HELP)
            elif cmd == "/tools":
                for spec in REGISTRY.values():
                    print(f"  {spec.signature():<46} {spec.risk.value:<12} {spec.desc}")
            elif cmd == "/audit":
                n = int(rest) if rest.isdigit() else 8
                rows = audit.tail(n)
                if not rows:
                    print("  （暂无记录）")
                for r in rows:
                    flag = {"verified": "OK ", "unverified": "!! ", "failed": "XX "}.get(r["status"], "-- ")
                    print(f"  {flag}{r['ts']}  {r['action']:<16} {r['detail'][:60]}")
            elif cmd == "/facts":
                rows = memory.all_facts()
                if not rows:
                    print("  （还没有任何事实记忆）")
                for r in rows:
                    print(f"  {r['key']} = {r['value']}  ({r['source']}, {r['updated_at']})")
            elif cmd == "/remember":
                if "=" not in rest:
                    print("  用法：/remember 键=值")
                else:
                    k, _, v = rest.partition("=")
                    memory.remember(k.strip(), v.strip())
                    print(f"  已记住：{k.strip()} = {v.strip()}")
            elif cmd == "/recall":
                v = memory.recall(rest)
                print(f"  {rest} = {v}" if v is not None else f"  没有关于 {rest} 的记忆")
            elif cmd == "/find":
                hits = memory.search_hybrid(rest, limit=8)
                if not hits:
                    print("  （没有相关记忆）")
                for h in hits:
                    # why 是给"它凭什么记得这个"用的，不是装饰
                    print(f"  {h['score']:.3f}  {h['text'][:52]}  · {h['why']}")
            elif cmd == "/forget":
                print("  已删除" if memory.forget(rest) else "  没有这条记忆")
            elif cmd == "/note":
                memory.add_note(rest)
                print("  已记下")
            elif cmd == "/notes":
                rows = memory.recent_notes()
                if not rows:
                    print("  （暂无笔记）")
                for r in rows:
                    print(f"  #{r['id']} {r['ts']}  {r['text'][:70]}")
            elif cmd == "/undo":
                print("  " + executor.undo_last())
            elif cmd == "/checkpoints":
                if ck is None:
                    print("  （检查点未启用：config.toml 里 [features] checkpoint_enabled）")
                else:
                    rows = ck.recent_tasks(10)
                    if not rows:
                        print("  （还没有任何文件写记录）")
                    for r in rows:
                        print(f"  {r['task_id']:<24} {r['files']:>3} 个文件"
                              f" · 可撤 {r['open_files']:>3} · {r['last_at']}")
            elif cmd == "/rollback":
                tid = rest or last_task
                if not tid:
                    print("  还没有可回滚的任务")
                elif ck is None:
                    print("  （检查点未启用：config.toml 里 [features] checkpoint_enabled）")
                else:
                    out = executor.rollback(tid)
                    print(f"  {out['detail']}")
                    # 撤不了的那几步要**逐条说出来**。静默跳过会让人
                    # 以为全撤干净了，而那正是回滚最不能出的错。
                    for p in out.get("problems") or []:
                        print(f"    · {p}")
            elif cmd == "/export":
                p = memory.export_json(Path(memory.path).parent / "memory_export.json")
                print(f"  已导出：{p}")
            else:
                print(f"  未知命令 {cmd}，输入 /help 查看")
            print()
            continue

        # 自然语言：先处理"记住"这类不需要动作的
        if line.startswith("记住") and "=" in line:
            k, _, v = line[2:].partition("=")
            memory.remember(k.strip(), v.strip())
            print(f"  已记住：{k.strip()} = {v.strip()}\n")
            memory.log_turn("cli", "user", line)
            continue

        context = "\n".join(f"{r['key']}={r['value']}"
                            for r in memory.ranked_facts(limit=20))
        hits = memory.search_hybrid(line, limit=12)
        if hits:
            # 和 Brain._context 走同一条检索路径 —— 两边不一致的话，
            # 同一个问题在 CLI 和界面里会得到不同的回答，而这种差异
            # 事后极难归因。
            context = "\n".join(h["text"] for h in hits)
        plan = router.route(line, context)
        memory.log_turn("cli", "user", line)

        if not plan.ok:
            print(f"  [未执行] {plan.note or '没有可执行的动作'}\n")
            continue

        print(f"  [计划] {plan.action}  {plan.args}   来源：{plan.source}")
        # 每条指令一个任务号：和 HTTP 那边 TaskManager 生成的形状一致，
        # 只是 CLI 没有依赖和状态机，用不上整张任务表。
        last_task = "cli_" + uuid.uuid4().hex[:10]
        report = executor.execute(line, plan.action, plan.args,
                                  call_id="call_" + uuid.uuid4().hex[:10],
                                  task_id=last_task)
        print(report.render())
        print()

    memory.close()
    print("再见。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

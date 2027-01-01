"""一键跑全部测试。

    python tests/run_all.py           跑 FAST（28 个文件，不加载真实模型，约 1 分钟）
    python tests/run_all.py --all     连端到端一起跑（29 个文件，含 test_e2e.py，会加载真实模型）

端到端会真的起服务、真的加载模型、真的发 HTTP 请求，
所以它默认不在快速回归里 —— 但它才是唯一能发现"模型伪造汇报"这类问题的测试。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

FAST = [
    "test_actions.py",     # 技能 / 风险复核 / 审计链
    "test_auth.py",
    "test_contracts.py",
    "test_static.py",      # /ui/ 子目录解析与越界拦截（vendor 化之后加的）
    "test_memory.py",      # 权重 / 档位 / 清理 / 审计隔离
    "test_pipeline.py",
    "test_software.py",
    "test_routing.py",
    "test_registry.py",    # 模型注册表 / 多实例派单 / LRU（A3）
    "test_ws.py",          # WS 通道：握手 / 分帧 / 补发 / 真实服务
    "test_split.py",       # 进程拆分：网关降级 / 真推理服务 / supervisor 重启
    "test_desktop.py",     # 桌面球：关窗口 / 最小化 / 刷新 的判定与公开接口
    "test_levels.py",      # B1：L0–L3 / 配置覆盖 / 只升不降 / 时间段
    "test_degrade.py",     # B2：降级态 / 恢复多因子
    "test_sandbox.py",     # B3：Job Object / 超时杀树 / 孙进程也得死
    "test_callid.py",      # B4：八类状态 / call_id + task_id 贯穿
    "test_tasks.py",       # CA-02/04/12/13：任务表 / 状态机白名单 / WAL / 幂等
    "test_idempotency.py", # item 2：幂等表拦重复 / 命中返回缓存 / 失败不进表
    "test_orchestrator.py", # CA-01/06/09：串行 DAG / 依赖门禁 / 不可逆抬升
    "test_planner.py",     # C 规划侧：拆句 / 计划校验 / 先看后执行
    "test_checkpoint.py",  # CA-08：写前备份 / 按任务回滚 / 超预算明说撤不了
    "test_parallel.py",    # CA-11：并发准入 / 冲突不并行 / 同任务不跑两遍
    "test_flags.py",       # CA-14：功能开关 / 默认全关 / 写错的键要看得见
    "test_retrieval.py",   # C1：分词 / 别名 / 衰减 / 权重 / 两条路都通
    "test_prewire.py",     # v0.24：角色枚举 / events 表 / 二进制帧 / 延迟字段
    "test_kws.py",         # v0.28：离线唤醒 / 降级 / 唤醒窗口只能用一次
    "test_shapes.py",      # v0.35 S1：形态插件化 / 六形态 / ring_ribbon 分支 / 六步序列（R1/R2/R5/R7）
    "test_reserve.py",     # v0.35.5 S1.6 预留：L4 令牌/缓冲段、ComfyUI 接口、自我学习草稿与预算、红线配置
]
SLOW = ["test_e2e.py"]

# 每个文件的超时（秒）：默认 600；E2E 要真实加载模型 + 19 条 HTTP 用例，放宽到 900。
TIMEOUT_S = 600
TIMEOUT_OVERRIDE = {"test_e2e.py": 900}


def run(names: list[str]) -> int:
    failed = 0
    for name in names:
        path = HERE / name
        limit = TIMEOUT_OVERRIDE.get(name, TIMEOUT_S)
        print(f"\n{'=' * 56}\n  {name}\n{'=' * 56}")
        try:
            r = subprocess.run([sys.executable, str(path)], cwd=str(HERE.parent), timeout=limit)
            if r.returncode != 0:
                failed += 1
        except subprocess.TimeoutExpired:
            print(f"  [TIMEOUT] {name} 超过 {limit}s 被终止")
            failed += 1
    return failed


def main() -> int:
    names = FAST + (SLOW if "--all" in sys.argv else [])
    failed = run(names)
    print(f"\n{'=' * 56}")
    if failed:
        print(f"  {failed} 个测试文件失败")
        return 1
    print(f"  {len(names)} 个测试文件全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

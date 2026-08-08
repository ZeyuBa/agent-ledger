"""fixtures —— 产出台账（Ledger）样机模拟数据夹具包。

包含：
- ``scenarios``  ：场景定义（3 任务 × 5 文件夹 × 17 个 AI 产出 + 1 个非产出，10 条查询，6 个 baseline 目标）
- ``generate``   ：CLI 入口，调用本机 CodeBuddy CLI 生成真实产出，或 ``--seed`` 降级为确定性预置文件
- ``README.md``  ：夹具使用说明（生成 / 验收 / 真机复跑）

本包仅依赖 Python 标准库（subprocess / pathlib / csv / json / zipfile）+ 本机 codebuddy CLI。
"""

__version__ = "0.1.0"

"""配置中心：演示配置 + LLM 配置真实持久化（E01 启用）。

E01 演进（P1 第一步，把"仅留接口"的 LLM 配置做成真实可用、前端可配置的基础设施）：
- `LLMConfig` 启用真实字段（provider/base_url/api_key/model/enabled/timeout/temperature），
  定义见 `ledger/llm_client.py`（多模块复用：摘要、前端测试连接、CLI config）。
- `Config.save()/load()` 真实实现：配置文件 `~/.ledger/config.json`（`LEDGER_HOME` 可覆盖），
  含 `llm` 段；`load()` 合并默认值 + 环境变量 + 配置文件；写入时 `chmod 600`。
- api_key 安全：绝不打印到日志、不写项目仓库内文件（若 LEDGER_HOME 落在项目内，
  由 .gitignore 覆盖，如 `fixtures/ledger_home/`）；API 回显走 `LLMConfig.masked()` 打码。

配置优先级（共享知识 §9）：CLI 参数 > 环境变量（LEDGER_HOME / LEDGER_DB / LEDGER_LLM_API_KEY）
> 配置文件 ~/.ledger/config.json > 默认值。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .llm_client import LLMConfig, as_bool, as_float, as_int

# 默认跳过目录（与 scanner.SKIP_DIRS 保持一致，扫描器 S02 起统一引用此处）
DEFAULT_SKIP_DIRS = frozenset({
    ".git", ".svn", ".hg", ".idea", ".vscode", ".venv", "venv", "env",
    "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "dist", "build", ".next", ".nuxt", ".tox", ".cache", "target",
    ".codebuddy", ".cls", "site-packages",
})

DEFAULT_DB_DIR = Path.home() / ".ledger"
DEFAULT_DB_PATH = DEFAULT_DB_DIR / "ledger.db"
DEFAULT_VAULT_DIR = DEFAULT_DB_DIR / "vault"


@dataclass
class ScanConfig:
    """扫描配置（S02 使用）。"""

    max_depth: int = -1                            # -1 = 不限深度；映射盘建议 3~5
    skip_hidden: bool = True                       # 跳过隐藏目录/文件
    skip_dirs: frozenset[str] = field(default_factory=lambda: DEFAULT_SKIP_DIRS)
    max_content_size: int = 100 * 1024 * 1024      # 100MB：超过不读内容（仅登记元数据）
    max_index_size: int = 2 * 1024 * 1024 * 1024   # 2GB：超过不登记


@dataclass
class ClusterConfig:
    """聚类配置（保守策略阈值，S03 使用；S06 成效校准后默认值）。

    校准说明（真实夹具 2026-08-08）：
    - 同目录+时间窗内强信号（same_dir_strong）直接同簇——覆盖"同一 workdir 多轮产出"真实场景；
    - 跨目录合并阈值提高到 0.55（原 0.35 过松，会把共享字段词的异构任务桥接在一起）；
    - name_prefix_weight 0.3→0.5（跨类型文件 output_v1.csv↔output_v3.xlsx 靠命名前缀聚合）；
    - window_minutes 60→120（真实生成 8 轮跨 18 分钟，避免断链）。
    """

    window_minutes: int = 120                      # 时间窗：跨目录/跨会话聚合的时间接近度
    min_similarity: float = 0.55                   # 跨目录合并阈值（同目录强信号不受此限制）
    name_prefix_weight: float = 0.5                # 命名前缀相似权重（S06 校准：0.3→0.5）
    keyword_weight: float = 0.5                    # 标签/摘要关键词 Jaccard 权重
    embed_weight: float = 0.0                      # embedding 信号权重（未配置时为 0）
    same_dir_strong: bool = True                   # 同目录+时间窗内强信号直接同簇（成效定义真实场景）
    # session 模型重构（2026-08-09）：跨 session 合并默认关闭（保守）。
    # session 边界是主信号；跨 session 合并只按"时间相邻 + 意图词 Jaccard"打分，
    # 且默认交给人工 taskops.merge_tasks（唯一高权限路径）。
    session_merge_enabled: bool = False            # 跨 session 自动合并开关（默认关）
    session_merge_similarity: float = 0.35         # 跨 session 意图词 Jaccard 阈值


# LLMConfig 由 ledger/llm_client.py 提供（E01 启用），此处不再重复定义。


@dataclass
class EmbeddingConfig:
    """Embedding 配置（占位：默认空 = 语义能力不可用）。"""

    backend: str = ""                              # "" | openai | local
    model: str = ""
    dim: int = 0


@dataclass
class Config:
    """配置中心：演示配置字段 + LLM/Embedding 子配置 + config.json 持久化（E01）。"""

    db_path: Path = field(default_factory=lambda: DEFAULT_DB_PATH)
    vault_dir: Path = field(default_factory=lambda: DEFAULT_VAULT_DIR)
    scan_max_depth: int = -1
    skip_hidden: bool = True
    cluster_window_minutes: int = 120
    cluster_min_similarity: float = 0.55
    scan: ScanConfig = field(default_factory=ScanConfig)
    cluster: ClusterConfig = field(default_factory=ClusterConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    config_path: Path = field(default_factory=lambda: DEFAULT_DB_DIR / "config.json")

    # ------------------------------------------------------------------
    # 路径
    # ------------------------------------------------------------------

    @staticmethod
    def config_dir() -> Path:
        """配置目录：LEDGER_HOME 环境变量覆盖，默认 ~/.ledger。"""
        home = os.environ.get("LEDGER_HOME", "").strip()
        if home:
            return Path(home).expanduser().resolve()
        return DEFAULT_DB_DIR

    @staticmethod
    def config_file() -> Path:
        """配置文件路径：<config_dir>/config.json。"""
        return Config.config_dir() / "config.json"

    # ------------------------------------------------------------------
    # 序列化
    # ------------------------------------------------------------------

    def _sync_sub(self) -> None:
        """平面字段 → 子配置（保证 S02/S03 直接读 scan/cluster 拿到一致值）。"""
        self.scan.max_depth = self.scan_max_depth
        self.scan.skip_hidden = self.skip_hidden
        self.cluster.window_minutes = self.cluster_window_minutes
        self.cluster.min_similarity = self.cluster_min_similarity

    def _sync_flat(self) -> None:
        """子配置 → 平面字段。"""
        self.scan_max_depth = self.scan.max_depth
        self.skip_hidden = self.scan.skip_hidden
        self.cluster_window_minutes = self.cluster.window_minutes
        self.cluster_min_similarity = self.cluster.min_similarity

    def _to_dict(self) -> dict[str, Any]:
        """序列化为可写 config.json 的 dict（含 llm 段）。"""
        self._sync_flat()
        return {
            "scan": {
                "max_depth": self.scan.max_depth,
                "skip_hidden": self.scan.skip_hidden,
            },
            "cluster": {
                "window_minutes": self.cluster.window_minutes,
                "min_similarity": self.cluster.min_similarity,
                "session_merge_enabled": self.cluster.session_merge_enabled,
                "session_merge_similarity": self.cluster.session_merge_similarity,
            },
            "llm": self.llm.to_dict(),
        }

    def _apply_dict(self, data: dict[str, Any]) -> None:
        """从 dict 应用配置（宽容解析，非法值忽略保留当前值）。"""
        scan = data.get("scan") or {}
        if isinstance(scan, dict):
            if "max_depth" in scan:
                self.scan.max_depth = as_int(scan.get("max_depth"), self.scan.max_depth)
            if "skip_hidden" in scan:
                self.scan.skip_hidden = as_bool(scan.get("skip_hidden"), self.scan.skip_hidden)
        cluster = data.get("cluster") or {}
        if isinstance(cluster, dict):
            if "window_minutes" in cluster:
                self.cluster.window_minutes = as_int(
                    cluster.get("window_minutes"), self.cluster.window_minutes
                )
            if "min_similarity" in cluster:
                self.cluster.min_similarity = as_float(
                    cluster.get("min_similarity"), self.cluster.min_similarity
                )
            if "session_merge_enabled" in cluster:
                self.cluster.session_merge_enabled = as_bool(
                    cluster.get("session_merge_enabled"), self.cluster.session_merge_enabled
                )
            if "session_merge_similarity" in cluster:
                self.cluster.session_merge_similarity = as_float(
                    cluster.get("session_merge_similarity"), self.cluster.session_merge_similarity
                )
        llm = data.get("llm")
        if isinstance(llm, dict):
            self.llm = LLMConfig.from_dict(llm)
        self._sync_flat()
        self._sync_sub()

    # ------------------------------------------------------------------
    # load / save（E01 真实实现）
    # ------------------------------------------------------------------

    @staticmethod
    def load() -> "Config":
        """读默认值 + 配置文件 + 环境变量构造配置（优先级：环境变量 > 配置文件 > 默认值）。"""
        cfg = Config()
        cfg.config_path = Config.config_file()

        # 1) 数据目录：LEDGER_HOME 覆盖 ~/.ledger
        cfg.db_path = cfg.config_dir() / "ledger.db"
        cfg.vault_dir = cfg.config_dir() / "vault"

        # 2) 配置文件（不存在/损坏则忽略，走默认 + 环境变量）
        file_data: dict[str, Any] = {}
        try:
            if cfg.config_path.exists():
                raw = json.loads(cfg.config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    file_data = raw
        except (OSError, ValueError):
            file_data = {}

        # 3) 应用配置文件
        cfg._apply_dict(file_data)

        # 4) 环境变量覆盖
        db = os.environ.get("LEDGER_DB", "").strip()
        if db:
            cfg.db_path = Path(db).resolve()

        depth = os.environ.get("LEDGER_SCAN_MAX_DEPTH", "").strip()
        if depth.lstrip("-").isdigit():
            cfg.scan_max_depth = int(depth)

        window = os.environ.get("LEDGER_CLUSTER_WINDOW_MINUTES", "").strip()
        if window.isdigit():
            cfg.cluster_window_minutes = int(window)

        sim = os.environ.get("LEDGER_CLUSTER_MIN_SIMILARITY", "").strip()
        if sim:
            try:
                cfg.cluster_min_similarity = float(sim)
            except ValueError:
                pass  # 非法值忽略，保留默认

        key = os.environ.get("LEDGER_LLM_API_KEY", "").strip()
        if key:
            cfg.llm.api_key = key

        cfg._sync_sub()
        return cfg

    def save(self) -> None:
        """写配置文件（自动创建目录，chmod 600）。失败抛 OSError。"""
        cfg_dir = self.config_dir()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        data = self._to_dict()
        path = cfg_dir / "config.json"
        tmp = cfg_dir / "config.json.tmp"
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass  # Windows 等平台 chmod 可能不可用，不阻塞
        tmp.replace(path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

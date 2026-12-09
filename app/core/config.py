"""全局配置：所有可变参数集中在此，密钥只从环境变量读取。"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# 项目根目录（app/core/config.py -> 上两级）
BASE_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """从 .env 读取配置；字段名自动映射为大写环境变量。"""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------- 大模型 ----------
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-v4.1-flash"
    llm_temperature: float = 0.2
    llm_max_tokens: int = 2048
    # 本机 3B 的独立长度上限。llm_max_tokens 是按云端设的（4096），而本地只有约
    # 49 tok/s：4096 个 token 要 80 秒以上，兜底场景等不起，也更容易跑偏。
    # 512 大约 10 秒，正好是"离线还能拿到一段可核查答案"的量。
    ollama_max_tokens: int = 512
    llm_timeout: int = 90
    # 默认关闭：没有 key 时 gateway.route() 本身就会退回 mock，不需要这个开关兜底。
    # 而它默认开着会让"后台恢复默认"顺手把真实调用切成模拟回复，是个隐蔽的坑。
    llm_mock: int = 0

    # ---------- 翻译模型（中英对照阅读专用）----------
    # 单独配一个**非推理**模型：主模型若带思维链，逐段翻译会被推理过程吃掉
    # 输出预算，大面积返回空串（实测 deepseek-v4.1-flash 必现）。
    # 选 flash 而不是 plus：同样质量下吞吐 120 tok/s vs 43 tok/s，
    # 一页正文的译完时间从 20 秒降到 5 秒，这个差别直接决定"能不能边滚边读"。
    trans_model: str = "qwen-flash"
    trans_batch: int = 4          # 一次请求译几段
    trans_workers: int = 3        # 一页内的批量任务并发数
    trans_max_pages: int = 60     # 超过这个页数不做"整篇翻译"，只按需翻
    # 整篇翻译（后台任务、用户愿意等）换更强的模型，滚动阅读仍用 trans_model。
    # 依据 `tests/trans_bench.py` 的 17 段实测：qwen-flash 每段 1.1s、裁判挑出 1.81 处问题；
    # qwen3.8-max 每段 2.5s、1.12 处。差距不大但方向一致——快的留在交互路径，好的留给整篇。
    # 留空表示与 trans_model 相同。
    trans_model_hq: str = "qwen3.8-max"

    # ---------- 写作 Copilot ----------
    # 与翻译同因：写作用主模型（带思维链）会偶发返回空 JSON——推理过程把
    # max_tokens 吃光，正文一个字都没吐出来（实测复现过：四段全空、title 退回 idea）。
    # 写作不需要长链推理，用非推理模型既稳定又快（120 tok/s）。
    write_model: str = "qwen-flash"
    write_max_tokens: int = 6000  # 四段合计约 1600–2400 token，留足余量

    # ---------- 视觉模型（扫描件 OCR）----------
    vlm_base_url: str = ""
    vlm_api_key: str = ""
    vlm_model: str = ""

    # ---------- 本地模型 ----------
    ollama_enabled: int = 0
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:3b"
    llm_route: str = "auto"
    # 是否在顶栏暴露「云端 / 离线」切换开关。
    # 云端演示实例（公网）设 0：那里没有 Ollama、也没有 embedding_local，
    # 开关永远是灰的，摆在评委面前只会变成"这个功能没做完"的印象。
    # 本机实例保持 1，用来演示断网后的纯本地推理。
    # 两种形态跑的是同一份代码，差别只有这一个环境变量。
    expose_offline_switch: int = 1
    # 是否让云端推理模型"先想再答"。开着答案更稳，但思维链本身要几百 token、
    # 几秒钟；关掉后同一道题 2.3s → 1.4s，答案更短但结论不变（实测见
    # docs/主模型切换测试.md）。默认 1 保持原行为，只有显式设 0 才发这个参数。
    llm_thinking: int = 1

    # ---------- 向量化 ----------
    emb_provider: str = "hash"
    emb_base_url: str = ""
    emb_api_key: str = ""
    emb_model: str = "BAAI/bge-m3"
    emb_dim: int = 1024
    emb_local_model: str = "BAAI/bge-small-zh-v1.5"

    # ---------- 重排（Rerank）----------
    # auto=有 key 就调重排服务、失败自动退回本地规则重排；api=强制调；none=只用本地规则
    rerank_provider: str = "auto"
    rerank_url: str = ""
    rerank_api_key: str = ""
    rerank_model: str = "qwen3.7-text-rerank"

    # ---------- 向量库 ----------
    vector_backend: str = "auto"
    chroma_dir: str = "./data/chroma"

    # ---------- 检索 ----------
    top_k: int = 8
    rerank_top_n: int = 4
    chunk_max_chars: int = 600
    chunk_overlap: int = 80
    hybrid_alpha: float = 0.6
    # 三路异构召回（词法 / 语义 / 结构）。**默认关闭**，原因见下。
    #
    # 这个开关经历了一轮"看着有效、验证后否定"的过程，值得留档：
    # 早期在 7 道题上测出候选池 4/7 → 6/7、真实链路 5/7 → 6/7，于是默认打开。
    # 后来用 20 道题、分三个题型重测，三路与单路**完全一致**（R@5 65%、
    # R@10 80%、R@40 95%、MRR 0.402）。追查发现两个问题：
    #   1. 当时的向量库（Chroma）是空的，稠密通道返回 0 条，单路融合已经悄悄
    #      退化成纯 BM25（R@10 只有 40%）。那 4/7 → 6/7 的"提升"并不是三路的
    #      功劳，而是补回了本该存在的向量通道——真正该修的是索引，不是召回策略。
    #   2. 索引修好后单路已达 95%，三路没有可争取的空间。
    # 另外两次融合策略尝试都被数据否掉：纯 RRF 等权把主路第 1 稀释到第 3；
    # 主路保一半名额则在 top_k=5 时 R@5 从 65% 掉到 55%。现在实现改为
    # "主路全保留、补充路只追加尾部"，能保证零回归，但也就等于不产生收益。
    #
    # 保留而不删除的理由：语料换成单语/中文、或向量模型退化成 hash 时，结构路
    # 仍有价值（它把"局限性"直接映射到 limitation 章节，不依赖跨语言相似度）。
    # 打开方式：这里改 True，或设 RETRIEVAL_MULTI=true。
    # 复现对比：scripts/eval_retrieval.py
    retrieval_multi: bool = False
    # 证据条数按问题类型自适应：数值抽取不需要 10 条段落，跨文献对比则需要。
    # 给多了不只是慢——无关段落会把"关键句"淹没，实测同一道复杂度题 8 条证据
    # 反而比 5 条答得糊（模型开始罗列不相关的表格行）。
    evidence_topk_fact: int = 5      # 数值/事实/定位类
    evidence_topk_concept: int = 7   # 概念辨析/机制类
    evidence_topk_compare: int = 10  # 跨文献对比
    # 问答结果缓存秒数。同一问题在同一份语料上几分钟内答案不变，
    # 演示时连点两次不必重跑 3–16 秒的链路；0 = 关闭（测试用）。
    answer_cache_ttl: int = 600

    # ---------- 保活 ----------
    # 每 5 分钟一次心跳：刷新 DB 连接 + 让本地模型常驻显存（Ollama 默认 5 分钟卸载）
    keepalive_enabled: int = 1
    keepalive_interval: int = 300      # 秒
    keepalive_warm_model: int = 1      # 本地路由下预热 Ollama
    keepalive_warm_cloud: int = 0      # 云端预热会产生 token 费用，默认关

    # ---------- 论文追踪（官方 1.4.2 定期刷新）----------
    # 默认关：开启后会周期调 arXiv 与逐篇生成推荐理由，没配 key 的机器只会刷错误日志。
    # 演示时在后台打开，或 .env 里 DISCOVER_WATCH_ENABLED=1。
    discover_watch_enabled: int = 0
    discover_watch_interval: int = 21600   # 6 小时扫一次
    discover_watch_days: int = 7           # 只看最近 N 天提交的新论文

    # ---------- 服务 ----------
    port: int = 8000
    data_dir: str = "./data"
    max_upload_mb: int = 120
    log_level: str = "INFO"
    demo_access_token: str = ""
    # ---------- 访问防护 ----------
    # 默认值刻意宽松：一个人正常点，一分钟最多十几次；只有脚本才会碰到天花板。
    # 一旦被刷，代价是"额度耗尽、后来的人打不开"，所以宁可先有、再调紧。
    rate_limit_per_min: int = 120        # 每 IP 每 60 秒的总请求数（0=不限）
    rate_limit_ask_per_min: int = 30     # 其中问答/写作/上传这类"要花模型钱"的
    # 豁免本机回环：开发和回归测试都从 127.0.0.1 来，不豁免会把测试自己打成 429。
    # 公网访客走 X-Forwarded-For，不受影响；反代不透传 XFF 时才需要关掉它。
    rate_limit_local: int = 1
    upload_concurrency: int = 1          # 同时在解析的 PDF 数（解析是 CPU 密集）
    # off=不校验令牌；warn=缺令牌只在响应头标记（可用来观察）；enforce=401
    guard_mode: str = "off"
    # 后台控制台口令：只从环境变量读，不进数据库、不回显。留空 = 不鉴权（仅本机开发）
    admin_password: str = ""

    # ---------- 派生路径 ----------
    @property
    def data_path(self) -> Path:
        p = Path(self.data_dir)
        return p if p.is_absolute() else (BASE_DIR / p).resolve()

    @property
    def pdf_dir(self) -> Path:
        return self.data_path / "pdf"

    @property
    def upload_dir(self) -> Path:
        return self.data_path / "uploads"

    @property
    def page_dir(self) -> Path:
        return self.data_path / "pages"

    @property
    def export_dir(self) -> Path:
        return self.data_path / "exports"

    @property
    def log_dir(self) -> Path:
        return self.data_path / "logs"

    @property
    def db_path(self) -> Path:
        return self.data_path / "sciagent.db"

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path.as_posix()}"

    @property
    def chroma_path(self) -> Path:
        p = Path(self.chroma_dir)
        return p if p.is_absolute() else (BASE_DIR / p).resolve()

    def ensure_dirs(self) -> None:
        """启动时创建所有必需目录，避免运行期报错。"""
        for d in (
            self.data_path,
            self.pdf_dir,
            self.upload_dir,
            self.page_dir,
            self.export_dir,
            self.log_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s


settings = get_settings()


def resolve_doc_file(doc) -> Path | None:
    """把库里记录的 file_path 落成"真实存在"的路径，找不到返回 None。

    为什么需要这一层：file_path 是入库那一刻写下的字符串，它可能来自另一台机器、
    另一个操作系统，也可能是搬走了的目录。库里就有 10 条写着
    `D://projects//sciagent//data//pdf//...`——搬到云端后这条路径不存在，
    阅读器整页图就起不来（页图接口 404/500，前端只剩一个破图标）。
    所以不能只信这一个字符串：凡是能按文件名在 data/pdf、data/uploads 里对上，
    就以文件名为准。文件名比整条路径稳定得多，重名由上传时的去重逻辑兜着。
    """
    raw = (doc.file_path or "").strip() if doc is not None else ""
    settings_ = settings
    cands: list[Path] = []

    def add(p: Path | None) -> None:
        if p and p not in cands:
            cands.append(p)

    if raw:
        add(Path(raw))
        if not Path(raw).is_absolute():
            add(BASE_DIR / raw)
            add(settings_.data_path / raw)
    # Windows 绝对路径在 Linux 上不是分隔符，Path("D://a//b.pdf").name 会返回整串，
    # 所以先统一成 "/" 再取 basename。
    for name in (Path(raw.replace("\\", "/")).name if raw else "",
                 getattr(doc, "filename", "") or ""):
        if name:
            add(settings_.pdf_dir / name)
            add(settings_.upload_dir / name)

    for c in cands:
        try:
            if c.is_file():
                return c
        except OSError:      # 路径过长 / 权限不足：换下一个候选，别把整条链打断
            continue
    return None

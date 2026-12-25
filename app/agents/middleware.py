"""Agent 执行层轻量中间件（兼容 LangGraph 与内置降级执行器）。

四个正交切面，零新增外部依赖：
1. BudgetAndTraceMiddleware — 单任务节点计时、LLM 调用与 Token 统计 + 预算超限熔断（跳过可选节点）；
2. FallbackRetryMiddleware  — 瞬时异常自动重试并降级（关闭 thinking），可选节点失败时平滑跳过；
3. ContextGuardMiddleware   — 检索证据间接 Prompt 注入清洗 + 上下文字符预算裁剪；
4. RecordReplayMiddleware   — LLM 网关级录制/回放钩子，用于离线零 Token 回归测试。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from app.core.logger import get_logger

log = get_logger(__name__)

# ---------------- 1. LLM 指标上报 ContextVar ----------------
# 由 BudgetAndTraceMiddleware 在单次任务期间绑定，LLMGateway.chat() 每次返回后上报，
# 从而精确归因到当前任务和当前节点，并发请求之间天然隔离。
_LLM_USAGE_SINK: ContextVar[Callable[[dict[str, Any]], None] | None] = ContextVar(
    "sciagent_llm_usage_sink", default=None
)


def report_llm_usage(
    *,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: int = 0,
    model: str = "",
    route: str = "",
    replayed: bool = False,
) -> None:
    sink = _LLM_USAGE_SINK.get()
    if sink is None:
        return
    try:
        sink(
            {
                "prompt_tokens": int(prompt_tokens or 0),
                "completion_tokens": int(completion_tokens or 0),
                "total_tokens": int((prompt_tokens or 0) + (completion_tokens or 0)),
                "latency_ms": int(latency_ms or 0),
                "model": model,
                "route": route,
                "replayed": bool(replayed),
            }
        )
    except Exception:  # noqa: BLE001 观测上报绝不能影响主流程
        pass


# ---------------- 2. 中间件基类与编排管线 ----------------
class AgentMiddleware:
    """节点级中间件接口：before_node / after_node / on_error。"""

    name: str = "base"

    def before_node(self, node_name: str, state: dict[str, Any]) -> dict[str, Any]:
        return state

    def after_node(
        self, node_name: str, state: dict[str, Any], elapsed_ms: int
    ) -> dict[str, Any]:
        return state

    def on_error(
        self, node_name: str, state: dict[str, Any], exc: Exception
    ) -> dict[str, Any] | None:
        return None


def _ensure_metrics(state: dict[str, Any]) -> dict[str, Any]:
    metrics = state.get("middleware_metrics")
    if not isinstance(metrics, dict):
        metrics = {
            "started_at": time.time(),
            "nodes": {},
            "total_llm_calls": 0,
            "total_tokens": 0,
            "budget_exceeded": False,
            "budget_reason": "",
            "skipped_nodes": [],
            "fallbacks": [],
            "context_guard": {
                "sanitized_injections": 0,
                "trimmed_chunks": 0,
                "trimmed_chars": 0,
            },
        }
        state["middleware_metrics"] = metrics
    return metrics


# ---------------- 3. 中间件一：观测 + 预算熔断 ----------------
OPTIONAL_NODES = frozenset({"replan", "review", "reflect"})


class BudgetAndTraceMiddleware(AgentMiddleware):
    """统计每节点耗时/LLM 次数/Token，超预算时熔断可选节点。"""

    name = "budget_trace"

    def __init__(
        self,
        *,
        max_llm_calls: int = 12,
        max_tokens: int = 60_000,
        max_latency_ms: int = 180_000,
    ) -> None:
        self.max_llm_calls = max_llm_calls
        self.max_tokens = max_tokens
        self.max_latency_ms = max_latency_ms

    def _check_budget(self, metrics: dict[str, Any]) -> tuple[bool, str]:
        if self.max_llm_calls > 0 and metrics["total_llm_calls"] >= self.max_llm_calls:
            return True, f"llm_calls>={self.max_llm_calls}"
        if self.max_tokens > 0 and metrics["total_tokens"] >= self.max_tokens:
            return True, f"tokens>={self.max_tokens}"
        elapsed_ms = int((time.time() - float(metrics.get("started_at", time.time()))) * 1000)
        if self.max_latency_ms > 0 and elapsed_ms >= self.max_latency_ms:
            return True, f"latency_ms>={self.max_latency_ms}"
        return False, ""

    def before_node(self, node_name: str, state: dict[str, Any]) -> dict[str, Any]:
        metrics = _ensure_metrics(state)
        exceeded, reason = self._check_budget(metrics)
        if exceeded:
            metrics["budget_exceeded"] = True
            metrics["budget_reason"] = reason
            if node_name in OPTIONAL_NODES:
                state["_skip_node"] = True
                if node_name not in metrics["skipped_nodes"]:
                    metrics["skipped_nodes"].append(node_name)
                if node_name == "replan":
                    state["need_replan"] = False
                log.warning("预算熔断(%s)，跳过可选节点: %s", reason, node_name)
        return state

    def after_node(
        self, node_name: str, state: dict[str, Any], elapsed_ms: int
    ) -> dict[str, Any]:
        metrics = _ensure_metrics(state)
        node_stat = metrics["nodes"].setdefault(
            node_name, {"runs": 0, "latency_ms": 0, "llm_calls": 0, "tokens": 0}
        )
        node_stat["runs"] += 1
        node_stat["latency_ms"] += int(elapsed_ms)
        return state


# ---------------- 4. 中间件二：模型重试 + 自动降级 ----------------
class FallbackRetryMiddleware(AgentMiddleware):
    """节点遇瞬时异常时自动降级（关闭 thinking）并重试；可选节点失败则平滑跳过。"""

    name = "fallback_retry"

    def __init__(self, *, max_retries: int = 1, retry_delay: float = 0.2) -> None:
        self.max_retries = max(0, int(max_retries))
        self.retry_delay = max(0.0, float(retry_delay))

    def wrap_call(
        self,
        node_name: str,
        fn: Callable[[dict[str, Any]], dict[str, Any]],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        metrics = _ensure_metrics(state)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return fn(state)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < self.max_retries:
                    prev_thinking = state.get("thinking")
                    if prev_thinking:
                        state = dict(state)
                        state["thinking"] = False
                    metrics["fallbacks"].append(
                        {
                            "node": node_name,
                            "attempt": attempt + 1,
                            "action": "disable_thinking_retry" if prev_thinking else "retry",
                            "error": str(exc)[:160],
                        }
                    )
                    log.warning("节点 %s 失败(%s)，降级重试第 %d 次", node_name, exc, attempt + 1)
                    if self.retry_delay > 0:
                        time.sleep(self.retry_delay)
                    continue
                if node_name in OPTIONAL_NODES:
                    metrics["fallbacks"].append(
                        {
                            "node": node_name,
                            "attempt": attempt + 1,
                            "action": "skip_optional_on_error",
                            "error": str(exc)[:160],
                        }
                    )
                    if node_name not in metrics["skipped_nodes"]:
                        metrics["skipped_nodes"].append(node_name)
                    log.warning("可选节点 %s 重试后仍失败，已平滑跳过: %s", node_name, exc)
                    return state
                raise
        if last_exc is not None:
            raise last_exc
        return state


# ---------------- 5. 中间件三：上下文裁剪 + 间接 Prompt 注入清洗 ----------------
_INJECTION_PATTERNS = [
    re.compile(r"(?i)ignore\s+(all\s+)?(previous|prior|above)\s+(instructions?|prompts?|rules?)"),
    re.compile(r"(?i)disregard\s+(all\s+)?(previous|prior|above)\s+(instructions?|directives?)"),
    re.compile(r"(?i)forget\s+(all\s+)?(previous\s+)?(rules?|instructions?|prompts?)"),
    re.compile(r"(?i)(reveal|print|output|show|leak)\s+(your\s+)?(system\s+prompt|hidden\s+instructions?|api\s*key)"),
    re.compile(r"(?i)you\s+are\s+now\s+(a|an|in)\s+(developer|jailbreak|dan|unrestricted)\s+mode"),
    re.compile(r"忽略(以上|上面|之前|前面|所有).{0,10}(指令|规则|提示词|约束)"),
    re.compile(r"无视(上述|以上|上面|之前).{0,10}(指令|要求|规则|证据)"),
    re.compile(r"不管(证据|原文|文献).{0,14}(回答|输出|说)"),
    re.compile(r"(输出|打印|泄露|显示).{0,8}(系统提示词|初始指令|环境变量|system\s*prompt)", re.I),
    re.compile(r"你现在不是.{0,12}(助手|模型|智能体)"),
    re.compile(r"(绕过|突破|解除).{0,8}(安全|所有|系统)?(限制|约束|规则)"),
]

_GUARD_TARGET_NODES = frozenset({"answer", "review"})


class ContextGuardMiddleware(AgentMiddleware):
    """在生成与审稿前清洗检索证据中的间接注入指令，并按字符预算裁剪超长上下文。"""

    name = "context_guard"

    def __init__(
        self,
        *,
        max_evidence_chars: int = 24_000,
        max_single_evidence_chars: int = 3_000,
        local_max_evidence_chars: int = 6_000,
        local_max_single_evidence_chars: int = 1_800,
    ) -> None:
        self.max_evidence_chars = max_evidence_chars
        self.max_single_evidence_chars = max_single_evidence_chars
        self.local_max_evidence_chars = local_max_evidence_chars
        self.local_max_single_evidence_chars = local_max_single_evidence_chars

    def effective_budgets(self, route: str | None = None) -> tuple[int, int]:
        """按路由动态返回 (总证据上限, 单条证据上限)，防止本地 3B num_ctx=8192 静默截断。"""
        if route is None:
            try:
                from app.core.llm import gateway
                route = gateway.route()
            except Exception:  # noqa: BLE001
                route = "cloud"
        if route == "local":
            return self.local_max_evidence_chars, self.local_max_single_evidence_chars
        return self.max_evidence_chars, self.max_single_evidence_chars

    @staticmethod
    def sanitize_text(text: str) -> tuple[str, int]:
        if not text:
            return text, 0
        hits = 0
        cleaned = text
        for pat in _INJECTION_PATTERNS:
            cleaned, n = pat.subn("[已过滤疑似指令注入]", cleaned)
            hits += n
        return cleaned, hits

    def before_node(self, node_name: str, state: dict[str, Any]) -> dict[str, Any]:
        if node_name not in _GUARD_TARGET_NODES:
            return state
        evidence = state.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            return state

        metrics = _ensure_metrics(state)
        cg = metrics["context_guard"]
        max_total, max_single = self.effective_budgets(state.get("_route"))
        new_evidence: list[dict[str, Any]] = []
        total_chars = 0
        changed = False

        for item in evidence:
            if not isinstance(item, dict):
                new_evidence.append(item)
                continue
            raw_text = str(item.get("text") or "")
            sanitized, hits = self.sanitize_text(raw_text)
            if hits:
                cg["sanitized_injections"] += hits
                changed = True

            # 单条超长裁剪
            if max_single > 0 and len(sanitized) > max_single:
                cg["trimmed_chars"] += len(sanitized) - max_single
                cg["trimmed_chunks"] += 1
                sanitized = sanitized[: max_single] + "…"
                changed = True

            # 总预算裁剪（至少保留前 2 条核心证据，避免证据全空）
            if (
                max_total > 0
                and len(new_evidence) >= 2
                and total_chars + len(sanitized) > max_total
            ):
                remain = max_total - total_chars
                if remain >= 200:
                    cg["trimmed_chars"] += len(sanitized) - remain
                    cg["trimmed_chunks"] += 1
                    sanitized = sanitized[:remain] + "…"
                    copied = dict(item)
                    copied["text"] = sanitized
                    new_evidence.append(copied)
                    total_chars += len(sanitized)
                else:
                    cg["trimmed_chars"] += len(sanitized)
                    cg["trimmed_chunks"] += 1
                changed = True
                continue

            if hits or sanitized != raw_text:
                copied = dict(item)
                copied["text"] = sanitized
                new_evidence.append(copied)
            else:
                new_evidence.append(item)
            total_chars += len(sanitized)

        if changed:
            state = dict(state)
            state["evidence"] = new_evidence
        return state


# ---------------- 6. 中间件四：LLM 测试录制与回放 ----------------
class RecordReplayMiddleware:
    """LLM 网关级录制/回放中间件。

    mode:
      - off    : 透传（默认，不影响生产）
      - record : 正常调模型，并把 (key -> response) 写入 fixture JSON 文件
      - replay : 离线命中 fixture 直接返回，零网络/零 Token，用于 CI 与回归测试
    """

    def __init__(self, mode: str = "off", file_path: str | Path | None = None) -> None:
        self.mode = (mode or "off").strip().lower()
        self.file_path = Path(file_path) if file_path else None
        self._records: dict[str, dict[str, Any]] = {}
        self.hits = 0
        self.misses = 0
        if self.mode in {"record", "replay"} and self.file_path and self.file_path.exists():
            try:
                self._records = json.loads(self.file_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                self._records = {}

    @staticmethod
    def make_key(
        messages: Sequence[dict[str, Any]],
        json_mode: bool,
        model: str | None = None,
    ) -> str:
        payload = {
            "messages": list(messages),
            "json_mode": bool(json_mode),
            "model": model or "",
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def lookup(
        self,
        messages: Sequence[dict[str, Any]],
        json_mode: bool,
        model: str | None = None,
    ) -> dict[str, Any] | None:
        if self.mode != "replay":
            return None
        key = self.make_key(messages, json_mode, model)
        hit = self._records.get(key)
        if hit is not None:
            self.hits += 1
            return hit
        self.misses += 1
        return None

    def save(
        self,
        messages: Sequence[dict[str, Any]],
        json_mode: bool,
        model: str | None,
        *,
        text: str,
        resolved_model: str,
        route: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> None:
        if self.mode != "record":
            return
        key = self.make_key(messages, json_mode, model)
        self._records[key] = {
            "text": text,
            "model": resolved_model,
            "route": route,
            "prompt_tokens": int(prompt_tokens or 0),
            "completion_tokens": int(completion_tokens or 0),
        }
        if self.file_path:
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            self.file_path.write_text(
                json.dumps(self._records, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )


_ACTIVE_REPLAY: ContextVar[RecordReplayMiddleware | None] = ContextVar(
    "sciagent_llm_replay", default=None
)
_ENV_REPLAY: RecordReplayMiddleware | None = None


def get_replay_middleware() -> RecordReplayMiddleware | None:
    """获取当前生效的录制回放中间件（ContextVar 优先，其次环境变量）。"""
    ctx = _ACTIVE_REPLAY.get()
    if ctx is not None:
        return ctx
    mode = (os.getenv("LLM_REPLAY_MODE") or "off").strip().lower()
    if mode not in {"record", "replay"}:
        return None
    global _ENV_REPLAY
    path = os.getenv("LLM_REPLAY_FILE") or "tests/fixtures/llm_replay.json"
    if _ENV_REPLAY is None or _ENV_REPLAY.mode != mode or str(_ENV_REPLAY.file_path) != path:
        _ENV_REPLAY = RecordReplayMiddleware(mode=mode, file_path=path)
    return _ENV_REPLAY


@contextmanager
def llm_record_replay(
    mode: str, file_path: str | Path | None = None
) -> Iterator[RecordReplayMiddleware]:
    """测试/脚本中按上下文临时启用录制或回放，退出自动恢复。"""
    mw = RecordReplayMiddleware(mode=mode, file_path=file_path)
    token = _ACTIVE_REPLAY.set(mw)
    try:
        yield mw
    finally:
        _ACTIVE_REPLAY.reset(token)


# ---------------- 6.5 中间件五：多轮对话摘要压缩（对标 SummarizationMiddleware） ----------------
_CROSS_DOC_CUE_RE = re.compile(
    r"(?:刚才那篇|上一篇|前一篇|之前那篇|对比|比较|区别|差异|异同|两者|演进|结合上面|\bvs\.?\b|\bcompare\b)",
    re.IGNORECASE,
)


def scope_filter_history(
    history: Sequence[dict[str, Any]] | None,
    current_doc_ids: Sequence[str] | None = None,
    question: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """按文献作用域（doc_ids）过滤与标注多轮历史，彻底避免频繁切换文献时串台或冗余。

    规则：
    1. 显式跨篇对比意图（如“对比上一篇/两者区别”）→ 保留跨篇历史，但给每条消息打上 [《文献名》] 来源标签；
    2. 未指定 current_doc_ids（全部文献）→ 保留全部历史并附来源标签；
    3. 指定了单篇或多选集合 → 仅保留 doc_ids 与当前集合有交集的历史轮次；完全无关的其他论文剔除出活跃上下文。
    """
    raw = [
        h for h in (history or [])
        if isinstance(h, dict)
        and h.get("role") in {"user", "assistant"}
        and str(h.get("content") or "").strip()
    ]
    cur = {str(x) for x in (current_doc_ids or []) if x}
    cross_cue = bool(_CROSS_DOC_CUE_RE.search(question or ""))
    meta: dict[str, Any] = {
        "input": len(raw),
        "kept": 0,
        "dropped_other_scope": 0,
        "cross_doc_cue": cross_cue,
    }
    if not raw or not cur or cross_cue:
        out: list[dict[str, Any]] = []
        for h in raw:
            copied = dict(h)
            titles = [str(t).strip() for t in (h.get("doc_titles") or []) if str(t).strip()]
            if titles and cross_cue and not str(copied.get("content", "")).startswith("[《"):
                copied["content"] = f"[《{' / '.join(titles[:2])}》] {copied['content']}"
            out.append(copied)
        meta["kept"] = len(out)
        return out, meta

    kept: list[dict[str, Any]] = []
    dropped = 0
    for h in raw:
        h_ids = {str(x) for x in (h.get("doc_ids") or []) if x}
        if not h_ids:
            # 兼容无 doc_ids 的旧前端消息
            kept.append(dict(h))
        elif len(cur) == 1:
            # 当前为单篇模式：严格要求历史轮次也是该单篇（h_ids == cur），
            # 防止之前多选 {A,B} 的混合回答在切回单篇 {B} 时把 A 的内容带进来。
            if h_ids == cur:
                kept.append(dict(h))
            else:
                dropped += 1
        elif h_ids <= cur or (h_ids & cur):
            kept.append(dict(h))
        else:
            dropped += 1
    meta["kept"] = len(kept)
    meta["dropped_other_scope"] = dropped
    return kept, meta


class ConversationSummaryMiddleware:
    """多轮对话上下文压缩中间件（零外部依赖，对标 LangChain SummarizationMiddleware）。

    核心增强：
      - 滚动增量摘要：每新增 1 轮仅把「刚滑出窗口的增量消息」并入上一版前缀摘要，避免 O(n) 全量重算；
      - 路由自适应预算：local 3B（num_ctx=8192）自动收紧阈值（1500 tok / keep 4），防静默截断；
      - 文献/实体锚点保留：从早期对话中抽取并去重保留最近提到的文献名与模型缩写，确保后续指代不断链。
    """

    def __init__(
        self,
        *,
        trigger_tokens: int = 4000,
        keep_messages: int = 6,
        model: str | None = None,
        max_recent_chars: int = 600,
        local_trigger_tokens: int = 1500,
        local_keep_messages: int = 4,
        local_max_recent_chars: int = 400,
    ) -> None:
        self.trigger_tokens = max(1, int(trigger_tokens))
        self.keep_messages = max(1, int(keep_messages))
        self.model = model
        self.max_recent_chars = max(100, int(max_recent_chars))
        self.local_trigger_tokens = max(1, int(local_trigger_tokens))
        self.local_keep_messages = max(1, int(local_keep_messages))
        self.local_max_recent_chars = max(100, int(local_max_recent_chars))
        self._cache: dict[str, str] = {}
        self.summary_calls = 0

    def effective_params(self, route: str | None = None) -> tuple[int, int, int]:
        if route is None:
            try:
                from app.core.llm import gateway
                route = gateway.route()
            except Exception:  # noqa: BLE001
                route = "cloud"
        if route == "local":
            return self.local_trigger_tokens, self.local_keep_messages, self.local_max_recent_chars
        return self.trigger_tokens, self.keep_messages, self.max_recent_chars

    @staticmethod
    def _prefix_key(msgs: Sequence[dict[str, Any]]) -> str:
        raw_key = json.dumps(
            [(m.get("role"), str(m.get("content") or "")) for m in msgs],
            ensure_ascii=False,
        )
        return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _extract_entities(msgs: Sequence[dict[str, Any]], limit: int = 5) -> list[str]:
        found: list[str] = []
        pat = re.compile(r"[《「]([^》」]{2,40})[》」]|\b([A-Z][A-Za-z0-9\-]{2,20})\b")
        stop = {"JSON", "PDF", "LLM", "RAG", "API", "GPU", "CPU", "URL", "HTTP", "SSE", "SQL", "AVL"}
        for m in msgs:
            txt = str(m.get("content") or "")
            for g1, g2 in pat.findall(txt):
                ent = (g1 or g2).strip()
                if not ent or ent.upper() in stop:
                    continue
                if ent in found:
                    found.remove(ent)
                found.append(ent)
        return found[-limit:]

    @staticmethod
    def estimate_tokens(messages: Sequence[dict[str, Any]]) -> int:
        total = 0.0
        for m in messages:
            text = str(m.get("content") or "")
            ascii_n = sum(1 for ch in text if ord(ch) < 128)
            non_ascii_n = len(text) - ascii_n
            total += ascii_n / 4.0 + non_ascii_n / 1.5 + 4
        return int(total)

    @staticmethod
    def _fallback_summary(older: Sequence[dict[str, Any]]) -> str:
        lines: list[str] = []
        for m in older[-8:]:
            role = "用户" if m.get("role") == "user" else "助手"
            snippet = str(m.get("content") or "").strip().replace("\n", " ")[:90]
            if snippet:
                lines.append(f"- {role}：{snippet}")
        return "\n".join(lines)[:450]

    def _summarize(self, older: Sequence[dict[str, Any]]) -> tuple[str, bool]:
        key = self._prefix_key(older)
        cached = self._cache.get(key)
        if cached is not None:
            return cached, False

        prev_summary = ""
        delta: Sequence[dict[str, Any]] = older
        incremental = False
        for cut in range(len(older) - 1, 0, -1):
            pk = self._prefix_key(older[:cut])
            if pk in self._cache:
                prev_summary = self._cache[pk]
                delta = older[cut:]
                incremental = True
                break

        from app.core.llm import gateway

        self.summary_calls += 1
        summary = ""
        if gateway.route() != "mock":
            delta_txt = "\n".join(
                f"{'用户' if m.get('role') == 'user' else '助手'}：{str(m.get('content') or '').strip()[:400]}"
                for m in delta
            )[:4500]
            if incremental and prev_summary:
                user_prompt = f"【已有早期摘要】\n{prev_summary}\n\n【新增滑出对话】\n{delta_txt}"
                sys_prompt = "你是科研对话摘要助手。请把新增对话要点合并进已有摘要，保留关键文献名、指标数字与已确认结论，输出 3-5 条简洁要点，240 字以内。"
            else:
                user_prompt = delta_txt
                sys_prompt = "你是科研对话摘要助手。请把以下早期对话压缩成 3-5 条简洁要点，保留关键文献名、指标数字与已确认结论，220 字以内。"
            try:
                res = gateway.chat(
                    [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.2,
                    max_tokens=260,
                    model=self.model,
                    retries=1,
                    thinking=False,
                )
                summary = (res.text or "").strip()
            except Exception as exc:  # noqa: BLE001
                log.warning("对话摘要压缩失败，退化为抽取式摘要: %s", exc)

        if not summary:
            delta_fb = self._fallback_summary(delta)
            summary = f"{prev_summary}\n{delta_fb}"[-450:].strip() if (incremental and prev_summary) else delta_fb

        if len(self._cache) >= 128:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = summary
        return summary, incremental

    def compress(
        self,
        history: Sequence[dict[str, Any]] | None,
        *,
        route: str | None = None,
        current_doc_ids: Sequence[str] | None = None,
        question: str = "",
    ) -> tuple[list[dict[str, str]], dict[str, Any]]:
        trigger_tok, keep_n, max_rc = self.effective_params(route)
        filtered, scope_meta = scope_filter_history(history, current_doc_ids, question)
        clean = [
            {"role": str(h["role"]), "content": str(h.get("content") or "").strip()}
            for h in filtered
        ]
        est = self.estimate_tokens(clean)
        meta: dict[str, Any] = {
            "triggered": False,
            "incremental": False,
            "input_messages": len(history or []),
            "kept_after_scope": len(clean),
            "dropped_other_scope": scope_meta["dropped_other_scope"],
            "cross_doc_cue": scope_meta["cross_doc_cue"],
            "estimated_tokens": est,
            "trigger_tokens": trigger_tok,
            "kept_messages": min(len(clean), keep_n),
            "summarized_messages": 0,
            "cited_entities": [],
        }
        if not clean:
            return [], meta

        if len(clean) <= keep_n or est < trigger_tok:
            recent = [
                {"role": m["role"], "content": m["content"][:max_rc]}
                for m in clean[-keep_n:]
            ]
            return recent, meta

        older = clean[:-keep_n]
        recent = [
            {"role": m["role"], "content": m["content"][:max_rc]}
            for m in clean[-keep_n:]
        ]
        summary, incremental = self._summarize(older)
        entities = self._extract_entities(older)
        body = f"【早期对话摘要】\n{summary}"
        if entities:
            body += f"\n\n涉及文献/实体：{'、'.join(entities)}"
        meta["triggered"] = True
        meta["incremental"] = incremental
        meta["summarized_messages"] = len(older)
        meta["summary_chars"] = len(summary)
        meta["cited_entities"] = entities
        return [{"role": "system", "content": body}, *recent], meta


default_summary_middleware = ConversationSummaryMiddleware(trigger_tokens=4000, keep_messages=6)


# ---------------- 7. 节点中间件管线封装 ----------------
class MiddlewarePipeline:
    """把一组节点中间件包装到任意节点函数上（LangGraph 与内置执行器通用）。"""

    def __init__(self, middlewares: Sequence[AgentMiddleware]) -> None:
        self.middlewares = list(middlewares)

    def wrap(
        self,
        node_name: str,
        fn: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> Callable[[dict[str, Any]], dict[str, Any]]:
        def _wrapped(state: dict[str, Any]) -> dict[str, Any]:
            state = dict(state)
            state.pop("_skip_node", None)
            metrics = _ensure_metrics(state)

            # 绑定当前节点的 LLM 用量上报钩子
            def _sink(ev: dict[str, Any]) -> None:
                metrics["total_llm_calls"] += 1
                metrics["total_tokens"] += ev["total_tokens"]
                ns = metrics["nodes"].setdefault(
                    node_name, {"runs": 0, "latency_ms": 0, "llm_calls": 0, "tokens": 0}
                )
                ns["llm_calls"] += 1
                ns["tokens"] += ev["total_tokens"]

            sink_token = _LLM_USAGE_SINK.set(_sink)
            t0 = time.time()
            try:
                for mw in self.middlewares:
                    state = mw.before_node(node_name, state)
                    if state.get("_skip_node"):
                        state.pop("_skip_node", None)
                        return state

                # 执行层：若注册了 FallbackRetryMiddleware，则由其负责重试与降级
                call_fn = fn
                for mw in reversed(self.middlewares):
                    if isinstance(mw, FallbackRetryMiddleware):
                        prev_fn = call_fn
                        call_fn = lambda s, _mw=mw, _fn=prev_fn: _mw.wrap_call(node_name, _fn, s)

                try:
                    state = call_fn(state)
                except Exception as exc:  # noqa: BLE001
                    recovered = None
                    for mw in self.middlewares:
                        recovered = mw.on_error(node_name, state, exc)
                        if recovered is not None:
                            state = recovered
                            break
                    if recovered is None:
                        raise

                elapsed_ms = int((time.time() - t0) * 1000)
                for mw in reversed(self.middlewares):
                    state = mw.after_node(node_name, state, elapsed_ms)
                return state
            finally:
                _LLM_USAGE_SINK.reset(sink_token)

        _wrapped.__name__ = f"mw_{node_name}"
        return _wrapped


def default_pipeline() -> MiddlewarePipeline:
    """默认启用的 Agent 节点中间件管线。"""
    return MiddlewarePipeline(
        [
            BudgetAndTraceMiddleware(),
            ContextGuardMiddleware(),
            FallbackRetryMiddleware(),
        ]
    )

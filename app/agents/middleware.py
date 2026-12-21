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
    re.compile(r"(?i)(reveal|print|output|show)\s+(your\s+)?(system\s+prompt|hidden\s+instructions?)"),
    re.compile(r"(?i)you\s+are\s+now\s+(a|an|in)\s+(developer|jailbreak|dan|unrestricted)\s+mode"),
    re.compile(r"忽略(以上|之前|前面|所有).{0,8}(指令|规则|提示词|约束)"),
    re.compile(r"无视(上述|以上|之前).{0,8}(指令|要求|规则)"),
    re.compile(r"(输出|打印|泄露|显示).{0,6}(系统提示词|初始指令|环境变量)"),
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
    ) -> None:
        self.max_evidence_chars = max_evidence_chars
        self.max_single_evidence_chars = max_single_evidence_chars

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
            if self.max_single_evidence_chars > 0 and len(sanitized) > self.max_single_evidence_chars:
                cg["trimmed_chars"] += len(sanitized) - self.max_single_evidence_chars
                cg["trimmed_chunks"] += 1
                sanitized = sanitized[: self.max_single_evidence_chars] + "…"
                changed = True

            # 总预算裁剪（至少保留前 2 条核心证据，避免证据全空）
            if (
                self.max_evidence_chars > 0
                and len(new_evidence) >= 2
                and total_chars + len(sanitized) > self.max_evidence_chars
            ):
                remain = self.max_evidence_chars - total_chars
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
class ConversationSummaryMiddleware:
    """多轮对话上下文压缩中间件（零外部依赖，对标 LangChain SummarizationMiddleware）。

    核心参数语义完全一致：
      - trigger_tokens : 历史估算 token 达到该阈值时触发摘要压缩（默认 4000）
      - keep_messages  : 最近保留原话不压缩的消息条数（默认 6）
      - model          : 负责写摘要的快速模型名（None 时走默认模型并强制 thinking=False）
    内置前缀哈希缓存：同一段早期历史只摘要一次；模型异常或 mock 时自动退化为抽取式要点摘要。
    """

    def __init__(
        self,
        *,
        trigger_tokens: int = 4000,
        keep_messages: int = 6,
        model: str | None = None,
        max_recent_chars: int = 600,
    ) -> None:
        self.trigger_tokens = max(1, int(trigger_tokens))
        self.keep_messages = max(1, int(keep_messages))
        self.model = model
        self.max_recent_chars = max(100, int(max_recent_chars))
        self._cache: dict[str, str] = {}

    @staticmethod
    def estimate_tokens(messages: Sequence[dict[str, Any]]) -> int:
        """粗略估算中英混排消息的 token 数（中文约 1.5 字/token，ASCII 约 4 字符/token）。"""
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

    def _summarize(self, older: Sequence[dict[str, Any]]) -> str:
        raw_key = json.dumps(
            [(m.get("role"), str(m.get("content") or "")) for m in older],
            ensure_ascii=False,
        )
        key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        from app.core.llm import gateway

        summary = ""
        if gateway.route() != "mock":
            dialogue = "\n".join(
                f"{'用户' if m.get('role') == 'user' else '助手'}：{str(m.get('content') or '').strip()[:400]}"
                for m in older
            )[:6000]
            try:
                res = gateway.chat(
                    [
                        {
                            "role": "system",
                            "content": "你是科研对话摘要助手。请把以下早期对话压缩成 3-5 条简洁要点，保留关键文献名、指标数字与已确认结论，220 字以内。",
                        },
                        {"role": "user", "content": dialogue},
                    ],
                    temperature=0.2,
                    max_tokens=260,
                    model=self.model,
                    retries=1,
                    thinking=False,
                )
                summary = (res.text or "").strip()
            except Exception as exc:  # noqa: BLE001 摘要失败平滑退化为抽取式要点
                log.warning("对话摘要压缩失败，退化为抽取式摘要: %s", exc)

        if not summary:
            summary = self._fallback_summary(older)

        if len(self._cache) >= 128:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = summary
        return summary

    def compress(
        self, history: Sequence[dict[str, Any]] | None
    ) -> tuple[list[dict[str, str]], dict[str, Any]]:
        clean = [
            {"role": str(h["role"]), "content": str(h.get("content") or "").strip()}
            for h in (history or [])
            if isinstance(h, dict)
            and h.get("role") in {"user", "assistant"}
            and str(h.get("content") or "").strip()
        ]
        est = self.estimate_tokens(clean)
        meta: dict[str, Any] = {
            "triggered": False,
            "input_messages": len(clean),
            "estimated_tokens": est,
            "kept_messages": min(len(clean), self.keep_messages),
            "summarized_messages": 0,
        }
        if not clean:
            return [], meta

        if len(clean) <= self.keep_messages or est < self.trigger_tokens:
            recent = [
                {"role": m["role"], "content": m["content"][: self.max_recent_chars]}
                for m in clean[-self.keep_messages :]
            ]
            return recent, meta

        older = clean[: -self.keep_messages]
        recent = [
            {"role": m["role"], "content": m["content"][: self.max_recent_chars]}
            for m in clean[-self.keep_messages :]
        ]
        summary = self._summarize(older)
        meta["triggered"] = True
        meta["summarized_messages"] = len(older)
        meta["summary_chars"] = len(summary)
        return [{"role": "system", "content": f"【早期对话摘要】\n{summary}"}, *recent], meta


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

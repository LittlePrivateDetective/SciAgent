"""Base 模型 vs LoRA 微调模型逐条推理对比评测脚本（导出 CSV · 支持断点续跑 · 4-bit 6GB 显存友好）。

核心设计（专为 RTX 2060 6GB 优化）：
1. 只加载一份 4-bit NF4 量化底座模型（~2.1GB 显存），通过 `PeftModel.disable_adapter()`
   在同一模型实例上无额外显存切换 Base 与 Finetuned 推理；
2. 逐条执行 `base_output` → `finetuned_output` → 立即 `flush()` 写入 CSV（`utf-8-sig` 防 Excel 乱码）；
3. 启动时自动读取已有 CSV 的 `index` 列实现断点续跑，任意时刻 Ctrl+C 中断后重跑不丢进度；
4. 与 `ml/train_lora.py` 完全一致地调用 `tokenizer.apply_chat_template(..., add_generation_prompt=True)`，
   同时兼容 `messages` / `prompt` / `instruction` 三种常见 JSONL 字段格式。

用法示例（在 ml/.venv 下运行）：
    ml/.venv/Scripts/python.exe ml/eval_compare_csv.py \\
      --base ml/models/Qwen2.5-3B-Instruct \\
      --lora data/sft/out/lora-3b-v3 \\
      --data data/sft/dev.jsonl \\
      --out data/sft/eval_compare_v3.csv

    # 限制前 5 条做冒烟测试：
    ml/.venv/Scripts/python.exe ml/eval_compare_csv.py --limit 5 --out data/sft/eval_compare_smoke.csv

    # 启用采样（temperature=0.7）：
    ml/.venv/Scripts/python.exe ml/eval_compare_csv.py --do-sample --temperature 0.7
"""
from __future__ import annotations

import argparse
import csv
import gc
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASE = str(ROOT / "ml" / "models" / "Qwen2.5-3B-Instruct")
DEFAULT_LORA = str(ROOT / "data" / "sft" / "out" / "lora-3b-v3")
DEFAULT_DATA = str(ROOT / "data" / "sft" / "dev.jsonl")
DEFAULT_OUT = str(ROOT / "data" / "sft" / "eval_compare_v3.csv")

CSV_FIELDS = [
    "index",
    "prompt",
    "reference",
    "base_output",
    "finetuned_output",
    "base_time_s",
    "ft_time_s",
    "base_chars",
    "ft_chars",
]


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"测试集文件不存在: {path}")
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line_no, raw in enumerate(f, 1):
            line = raw.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                print(f"[warn] 跳过第 {line_no} 行无效 JSON: {exc}", flush=True)
    return rows


def extract_messages_and_ref(sample: dict[str, Any]) -> tuple[list[dict[str, str]], str]:
    """兼容 messages / prompt / instruction 三种 JSONL 格式，返回 (prompt_messages, reference)。"""
    if isinstance(sample.get("messages"), list) and sample["messages"]:
        msgs = sample["messages"]
        if msgs[-1].get("role") == "assistant":
            return msgs[:-1], str(msgs[-1].get("content") or "")
        return msgs, ""

    if "prompt" in sample:
        msgs = []
        if sample.get("system"):
            msgs.append({"role": "system", "content": str(sample["system"])})
        msgs.append({"role": "user", "content": str(sample["prompt"])})
        ref = str(sample.get("reference") or sample.get("response") or sample.get("answer") or "")
        return msgs, ref

    if "instruction" in sample:
        inst = str(sample.get("instruction") or "")
        inp = str(sample.get("input") or "")
        user_txt = f"{inst}\n{inp}".strip() if inp else inst
        msgs = [{"role": "user", "content": user_txt}]
        ref = str(sample.get("output") or sample.get("response") or "")
        return msgs, ref

    raise ValueError(f"无法识别的样本字段: {list(sample.keys())}")


def load_done_indices(csv_path: Path) -> set[int]:
    """读取已有 CSV 中的已完成行号，支持断点续跑。"""
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return set()
    done: set[int] = set()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            idx_raw = (row.get("index") or "").strip()
            if idx_raw.isdigit():
                done.add(int(idx_raw))
    return done


def truncate_middle(p_ids: list[int], max_prompt_len: int) -> list[int]:
    """与 train_lora.py 一致：超长时从提示中部截断，保留 system/证据头 与 末尾问题。"""
    if len(p_ids) <= max_prompt_len:
        return p_ids
    over = len(p_ids) - max_prompt_len
    mid = len(p_ids) // 2
    cut = min(over, max(0, mid))
    return (p_ids[: mid - cut] + p_ids[mid:])[:max_prompt_len]


def generate_one(
    model: Any,
    tok: Any,
    prompt_text: str,
    *,
    max_input_len: int,
    max_new_tokens: int,
    do_sample: bool,
    temperature: float,
    rep_penalty: float = 1.08,
) -> tuple[str, float]:
    import torch

    p_ids = tok(prompt_text, add_special_tokens=False)["input_ids"]
    p_ids = truncate_middle(p_ids, max_input_len)
    input_ids = torch.tensor([p_ids], dtype=torch.long, device=model.device)
    attention_mask = torch.ones_like(input_ids)

    gen_kwargs: dict[str, Any] = {
        "input_ids": input_ids,
        "attention_mask": attention_mask,
        "max_new_tokens": max_new_tokens,
        "do_sample": do_sample,
        "repetition_penalty": rep_penalty,
        "pad_token_id": tok.pad_token_id if tok.pad_token_id is not None else tok.eos_token_id,
        "eos_token_id": tok.eos_token_id,
        "use_cache": True,
    }
    if do_sample:
        gen_kwargs["temperature"] = temperature
        gen_kwargs["top_p"] = 0.9

    t0 = time.perf_counter()
    with torch.inference_mode():
        out = model.generate(**gen_kwargs)
    elapsed = time.perf_counter() - t0

    new_tokens = out[0][input_ids.shape[1]:]
    text = tok.decode(new_tokens, skip_special_tokens=True).strip()
    del input_ids, attention_mask, out, new_tokens
    return text, round(elapsed, 2)


def main() -> None:
    ap = argparse.ArgumentParser(description="Base vs LoRA 逐条推理对比并导出 CSV（支持断点续跑）")
    ap.add_argument("--base", default=DEFAULT_BASE, help="底座模型路径或 HuggingFace ID")
    ap.add_argument("--lora", default=DEFAULT_LORA, help="PEFT LoRA adapter 目录")
    ap.add_argument("--data", default=DEFAULT_DATA, help="测试集 JSONL 路径")
    ap.add_argument("--out", default=DEFAULT_OUT, help="输出 CSV 路径")
    ap.add_argument("--load-in-4bit", dest="load_in_4bit", action="store_true", default=True, help="启用 4-bit NF4 量化（默认开启）")
    ap.add_argument("--no-4bit", dest="load_in_4bit", action="store_false", help="禁用 4-bit，使用 fp16 加载")
    ap.add_argument("--max-input-len", type=int, default=896, help="最大输入 token 数（对齐 6GB 显存）")
    ap.add_argument("--max-new-tokens", type=int, default=320, help="最大生成 token 数")
    ap.add_argument("--temperature", type=float, default=0.7, help="采样温度（默认 0.7）")
    ap.add_argument("--rep-penalty", type=float, default=1.08, help="复读惩罚（默认 1.08）")
    ap.add_argument("--do-sample", action="store_true", default=False, help="开启采样；不传则为贪心 do_sample=False")
    ap.add_argument("--limit", type=int, default=0, help="只评测前 N 条（0 表示全部）")
    ap.add_argument("--no-resume", action="store_true", help="忽略已有 CSV，从头重跑并覆盖")
    ap.add_argument("--clear-cache-every", type=int, default=5, help="每 N 条调用一次 torch.cuda.empty_cache()")
    args = ap.parse_args()

    data_path = Path(args.data)
    out_path = Path(args.out)
    lora_path = Path(args.lora)
    if not lora_path.exists():
        raise SystemExit(f"LoRA 目录不存在: {lora_path}")

    samples = load_jsonl(data_path)
    if args.limit > 0:
        samples = samples[: args.limit]
    total = len(samples)
    if total == 0:
        raise SystemExit(f"测试集为空: {data_path}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.no_resume and out_path.exists():
        out_path.unlink()

    done_indices = set() if args.no_resume else load_done_indices(out_path)
    pending = [(i, s) for i, s in enumerate(samples, 1) if i not in done_indices]
    print(
        f"测试集: {data_path}（共 {total} 条，已完成 {len(done_indices)} 条，待跑 {len(pending)} 条）",
        flush=True,
    )
    if not pending:
        print(f"全部样本已完成，结果位于: {out_path}", flush=True)
        return

    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    if not torch.cuda.is_available():
        raise SystemExit("CUDA 不可用：请在 ml/.venv 中运行并确认已安装 CUDA 版 PyTorch")

    free_gb, total_gb = (x / (2**30) for x in torch.cuda.mem_get_info())
    print(f"GPU: {torch.cuda.get_device_name(0)} | 空闲 {free_gb:.2f}GB / 总计 {total_gb:.2f}GB", flush=True)

    # 1. Tokenizer
    tok = AutoTokenizer.from_pretrained(args.base, trust_remote_code=True)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    # 2. 只加载一份底座模型（4-bit NF4，Turing/RTX 2060 使用 fp16 计算避免 bf16 NaN）
    load_kwargs: dict[str, Any] = {
        "device_map": {"": 0},
        "torch_dtype": torch.float16,
        "trust_remote_code": True,
    }
    if args.load_in_4bit:
        load_kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.float16,
        )
        print(f"正在以 4-bit NF4 加载底座模型: {args.base}", flush=True)
    else:
        print(f"正在以 fp16 加载底座模型: {args.base}", flush=True)

    base_model = AutoModelForCausalLM.from_pretrained(args.base, **load_kwargs)
    base_model.eval()

    # 3. 挂载 LoRA adapter（后续用 disable_adapter() 原地切换 base，零双份显存开销）
    print(f"正在挂载 LoRA adapter: {lora_path}", flush=True)
    model = PeftModel.from_pretrained(base_model, str(lora_path))
    model.eval()

    # 贪心模式下清空 generation_config 上的采样参数，消除 HuggingFace 无效 flag 警告
    if not args.do_sample and getattr(model, "generation_config", None) is not None:
        model.generation_config.temperature = None
        model.generation_config.top_p = None
        model.generation_config.top_k = None

    used_gb = torch.cuda.memory_allocated() / (2**30)
    print(
        f"模型就绪，当前显存占用: {used_gb:.2f}GB | 解码: do_sample={args.do_sample}, "
        f"temperature={args.temperature} | batch_size=1",
        flush=True,
    )

    write_header = not out_path.exists() or out_path.stat().st_size == 0
    t_start = time.perf_counter()

    try:
        with out_path.open("a", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if write_header:
                writer.writeheader()
                f.flush()

            for step, (idx, sample) in enumerate(pending, 1):
                prompt_msgs, reference = extract_messages_and_ref(sample)
                prompt_text = tok.apply_chat_template(
                    prompt_msgs,
                    tokenize=False,
                    add_generation_prompt=True,
                )

                # Base 推理：临时禁用 LoRA adapter
                with model.disable_adapter():
                    base_out, base_s = generate_one(
                        model,
                        tok,
                        prompt_text,
                        max_input_len=args.max_input_len,
                        max_new_tokens=args.max_new_tokens,
                        do_sample=args.do_sample,
                        temperature=args.temperature,
                        rep_penalty=args.rep_penalty,
                    )

                # Finetuned 推理：启用 LoRA adapter
                ft_out, ft_s = generate_one(
                    model,
                    tok,
                    prompt_text,
                    max_input_len=args.max_input_len,
                    max_new_tokens=args.max_new_tokens,
                    do_sample=args.do_sample,
                    temperature=args.temperature,
                    rep_penalty=args.rep_penalty,
                )

                writer.writerow(
                    {
                        "index": idx,
                        "prompt": prompt_text,
                        "reference": reference,
                        "base_output": base_out,
                        "finetuned_output": ft_out,
                        "base_time_s": base_s,
                        "ft_time_s": ft_s,
                        "base_chars": len(base_out),
                        "ft_chars": len(ft_out),
                    }
                )
                f.flush()

                elapsed_total = time.perf_counter() - t_start
                avg_per_item = elapsed_total / step
                eta_s = avg_per_item * (len(pending) - step)
                print(
                    f"[{len(done_indices) + step}/{total}] #{idx} "
                    f"base={len(base_out)}字/{base_s:.1f}s | ft={len(ft_out)}字/{ft_s:.1f}s | "
                    f"已耗时 {elapsed_total:.0f}s · 预计剩余 {eta_s:.0f}s",
                    flush=True,
                )

                if args.clear_cache_every > 0 and step % args.clear_cache_every == 0:
                    torch.cuda.empty_cache()
                    gc.collect()
    except KeyboardInterrupt:
        print(f"\n[中断] 已安全保存已完成记录到 {out_path}，直接重跑同一命令即可断点续跑。", file=sys.stderr)
        return

    print(f"\n评测完成！结果已写入 CSV: {out_path}", flush=True)


if __name__ == "__main__":
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    main()

"""6GB 显存安全版 SimPO（Reference-Free DPO）偏好对齐训练脚本。

为什么用 SimPO（NeurIPS 2024）而非原生双模型 DPO：
- 无需 Reference Model（显存减半，RTX 2060 6GB 可零换页运行）；
- 内置序列长度归一化平均对数概率，天然防止小模型偏好对齐后长度塌缩；
- 附加温和 SFT NLL 锚定项（+ sft_weight * NLL(y_w)），防止破坏已有引用与拒答格式。

用法：
    ml/.venv/Scripts/python.exe ml/train_simpo.py \
      --base ml/models/Qwen2.5-3B-Instruct \
      --init-lora data/sft/out/lora-3b-v5 \
      --data data/sft/dpo_pairs_v5.jsonl \
      --out data/sft/out/lora-3b-v5-dpo
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import torch
import torch.nn.functional as F
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

ROOT = Path(__file__).resolve().parents[1]


def _seq_avg_logp(model, input_ids: torch.Tensor, prompt_len: int) -> tuple[torch.Tensor, torch.Tensor]:
    """计算 assistant 段的长度归一化平均 log-prob 与标准 NLL loss。"""
    out = model(input_ids=input_ids)
    logits = out.logits[:, :-1, :].float()
    targets = input_ids[:, 1:]
    log_probs = F.log_softmax(logits, dim=-1)
    tok_lp = log_probs.gather(-1, targets.unsqueeze(-1)).squeeze(-1)
    mask = torch.zeros_like(tok_lp)
    start = max(0, prompt_len - 1)
    mask[:, start:] = 1.0
    denom = mask.sum().clamp_min(1.0)
    avg_lp = (tok_lp * mask).sum() / denom
    nll = -avg_lp
    return avg_lp, nll


def _encode_pair(tok, prompt_msgs: list[dict], answer: str, max_len: int) -> tuple[torch.Tensor, int]:
    prompt = tok.apply_chat_template(prompt_msgs, tokenize=False, add_generation_prompt=True)
    p_ids = tok(prompt, add_special_tokens=False)["input_ids"]
    a_ids = tok(answer + tok.eos_token, add_special_tokens=False)["input_ids"]
    ids = p_ids + a_ids
    if len(ids) > max_len:
        over = len(ids) - max_len
        cut = min(over, max(0, len(p_ids) // 2))
        p_ids = p_ids[: len(p_ids) // 2 - cut] + p_ids[len(p_ids) // 2 :]
        ids = (p_ids + a_ids)[:max_len]
    return torch.tensor([ids], dtype=torch.long), min(len(p_ids), len(ids) - 1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=str(ROOT / "ml" / "models" / "Qwen2.5-3B-Instruct"))
    ap.add_argument("--init-lora", default=str(ROOT / "data" / "sft" / "out" / "lora-3b-v5"))
    ap.add_argument("--data", default=str(ROOT / "data" / "sft" / "dpo_pairs_v5.jsonl"))
    ap.add_argument("--out", default=str(ROOT / "data" / "sft" / "out" / "lora-3b-v5-dpo"))
    ap.add_argument("--epochs", type=int, default=1)
    ap.add_argument("--lr", type=float, default=3e-5)
    ap.add_argument("--beta", type=float, default=2.0)
    ap.add_argument("--gamma", type=float, default=0.5)
    ap.add_argument("--sft-weight", type=float, default=0.25)
    ap.add_argument("--accum", type=int, default=4)
    ap.add_argument("--max-len", type=int, default=512)
    args = ap.parse_args()

    pairs = [json.loads(ln) for ln in Path(args.data).read_text(encoding="utf-8").splitlines() if ln.strip()]
    print(f"SimPO 偏好对齐：{len(pairs)} 对，init={args.init_lora}", flush=True)

    tok = AutoTokenizer.from_pretrained(args.base, trust_remote_code=True)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    bnb = BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.float16,
    )
    base = AutoModelForCausalLM.from_pretrained(
        args.base, quantization_config=bnb, device_map={"": 0}, torch_dtype=torch.float16,
    )
    base.config.use_cache = False
    base.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    model = PeftModel.from_pretrained(base, args.init_lora, is_trainable=True)
    model.train()

    import bitsandbytes as bnb_lib

    params = [p for p in model.parameters() if p.requires_grad]
    opt = bnb_lib.optim.AdamW8bit(params, lr=args.lr, weight_decay=0.01)

    t0 = time.time()
    logs: list[dict] = []
    opt.zero_grad()
    step = 0
    acc_loss = 0.0
    acc_margin = 0.0

    for ep in range(args.epochs):
        for i, item in enumerate(pairs, 1):
            w_ids, w_plen = _encode_pair(tok, item["prompt_messages"], item["chosen"], args.max_len)
            l_ids, l_plen = _encode_pair(tok, item["prompt_messages"], item["rejected"], args.max_len)
            w_ids, l_ids = w_ids.to("cuda"), l_ids.to("cuda")

            w_lp, w_nll = _seq_avg_logp(model, w_ids, w_plen)
            l_lp, _ = _seq_avg_logp(model, l_ids, l_plen)

            margin = args.beta * (w_lp - l_lp) - args.gamma
            simpo_loss = -F.logsigmoid(margin)
            loss = (simpo_loss + args.sft_weight * w_nll) / args.accum
            loss.backward()

            acc_loss += float(loss.item() * args.accum)
            acc_margin += float((w_lp - l_lp).item())
            del w_ids, l_ids, w_lp, l_lp, w_nll, margin, simpo_loss, loss

            if i % args.accum == 0 or i == len(pairs):
                torch.nn.utils.clip_grad_norm_(params, 1.0)
                opt.step()
                opt.zero_grad()
                torch.cuda.empty_cache()
                step += 1
                avg_l = round(acc_loss / args.accum, 4)
                avg_m = round(acc_margin / args.accum, 4)
                logs.append({"step": step, "loss": avg_l, "reward_margin": avg_m, "elapsed_s": round(time.time() - t0, 1)})
                print(f"  step {step:02d} ({i}/{len(pairs)}) loss={avg_l:.4f} margin={avg_m:+.4f} ({time.time()-t0:.1f}s)", flush=True)
                acc_loss = 0.0
                acc_margin = 0.0

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(out_dir)
    tok.save_pretrained(out_dir)
    (out_dir / "simpo_log.json").write_text(json.dumps(logs, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"SimPO 对齐完成（{time.time()-t0:.1f}s）→ {out_dir}", flush=True)


if __name__ == "__main__":
    main()

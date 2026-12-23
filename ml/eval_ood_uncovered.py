"""微调未覆盖区域（OOD）专项评测脚本：Base 3B vs lora-3b-v4。

覆盖 5 大未进 SFT 训练集的真实科研场景（共 25 题，全部基于库内真实论文段落/表格或同域学术段落）：
1. cross_doc   (5 题) ：跨文献双证据对比（输入 [1]+[2] 两篇不同论文，测双引率 / 越界率 / 数字保真）
2. table_qa    (6 题) ：真实 Markdown 实验/超参表格数值问答（测引用率 / 数字保真）
3. formula_qa  (5 题) ：复杂数学公式与算法逻辑解读（测引用率 / 数字保真 / 无复读）
4. zh2en       (5 题) ：中文学术段落 → 顶会英文译文（测英文占比 / 零中文残留 / 数字保真）
5. write_struct(4 题) ：结构化写作（2 题 JSON 论文大纲 + 2 题 Mermaid flowchart LR 架构图，测语法合法率）

单份 4-bit NF4 底座 + `disable_adapter()` 原地切换 Base / LoRA，适配 RTX 2060 6GB。

用法：
    ml/.venv/Scripts/python.exe ml/eval_ood_uncovered.py \\
      --base ml/models/Qwen2.5-3B-Instruct \\
      --lora data/sft/out/lora-3b-v4 \\
      --out data/sft/eval_ood_v4.json
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.agents.prompts import SYSTEM_CONTRACT  # noqa: E402

RE_CITE = re.compile(r"\[\d{1,2}\]")
RE_NUM = re.compile(r"\d+(?:\.\d+)?%?")
RE_META = re.compile(r"根据(提供的)?证据|受证据限制|由于篇幅|综上所?述|作为(一个)?(AI|语言模型)")
RE_CJK = re.compile(r"[\u4e00-\u9fff]")
RE_LATIN = re.compile(r"[A-Za-z]")
RE_REPEAT = re.compile(r"(.{6,60}?)\1{2,}", flags=re.S)


def _fetch_chunk(con: sqlite3.Connection, sql: str, params: tuple = ()) -> dict[str, Any] | None:
    row = con.execute(sql, params).fetchone()
    return dict(row) if row else None


def build_ood_cases(db_path: Path) -> list[dict[str, Any]]:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    sys_qa = SYSTEM_CONTRACT.format(role="科研写作助手")
    cases: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # 1. 跨文献双证据对比（cross_doc，5 题）
    # ------------------------------------------------------------------
    cross_specs = [
        ("Attention", "BERT", "对比 [1] 和 [2] 中模型的核心架构或预训练目标有何主要差异？请分别引用 [1] 和 [2] 说明。"),
        ("Layer Normalization", "ZeRO", "对比 [1] 和 [2] 分别解决的深度学习训练瓶颈是什么？请同时引用两篇文献。"),
        ("Proximal Policy Optimization", "InstructGPT", "对比 [1] 和 [2] 在强化学习优化或策略微调方面的目标与做法，分别标注 [1] 和 [2]。"),
        ("LoRA", "FlashAttention", "对比 [1] 和 [2] 降低大模型训练或微调开销的核心思路有何不同？请同时引用 [1] 和 [2]。"),
        ("Vision Transformer", "Glance-and-Gaze", "对比 [1] 和 [2] 在视觉 Transformer 架构设计或实验设置上的特点，分别引用 [1] 和 [2]。"),
    ]
    for idx, (kw1, kw2, q) in enumerate(cross_specs, 1):
        c1 = _fetch_chunk(
            con,
            "select c.page, c.section_path, c.text, d.title from chunks c join documents d on d.id=c.doc_id "
            "where c.kind='text' and (d.title like ? or d.filename like ?) and length(c.text) between 240 and 720 limit 1",
            (f"%{kw1}%", f"%{kw1}%"),
        )
        c2 = _fetch_chunk(
            con,
            "select c.page, c.section_path, c.text, d.title from chunks c join documents d on d.id=c.doc_id "
            "where c.kind='text' and (d.title like ? or d.filename like ?) and length(c.text) between 240 and 720 limit 1",
            (f"%{kw2}%", f"%{kw2}%"),
        )
        if not c1 or not c2:
            # 兜底：取任意两篇不同论文
            pair = con.execute(
                "select c.page, c.section_path, c.text, d.title, d.id from chunks c join documents d on d.id=c.doc_id "
                "where c.kind='text' and length(c.text) between 260 and 680 group by d.id limit 2 offset ?",
                (idx * 2,),
            ).fetchall()
            if len(pair) == 2:
                c1, c2 = dict(pair[0]), dict(pair[1])
        if c1 and c2:
            ev = (
                f"[1] p{c1['page']} · {c1['title'][:36]}\n{c1['text'][:520]}\n\n"
                f"[2] p{c2['page']} · {c2['title'][:36]}\n{c2['text'][:520]}"
            )
            cases.append({
                "id": f"CROSS-{idx:02d}",
                "area": "cross_doc",
                "ev_n": 2,
                "ev_body": ev,
                "messages": [
                    {"role": "system", "content": sys_qa},
                    {"role": "user", "content": f"【证据】\n{ev}\n\n【问题】\n{q}"},
                ],
            })

    # ------------------------------------------------------------------
    # 2. 真实 Markdown 表格数值问答（table_qa，6 题）
    # ------------------------------------------------------------------
    tab_rows = con.execute(
        "select c.id, c.page, c.text, d.title from chunks c join documents d on d.id=c.doc_id "
        "where c.kind='table' and length(c.text) between 220 and 820 and c.text like '%|%' limit 6"
    ).fetchall()
    tab_qs = [
        "请从表格中提取关键配置或主要模型的数值指标，并指出其中最突出的一项数值。",
        "根据表中给出的超参数或实验数据，列出至少三项具体数值并标注引用。",
        "表中不同配置或模型在关键指标上有何差异？请直接引用表内原始数字作答。",
        "请总结该表记录的实验规模或核心参数设置，确保每个数字与表内一致。",
        "表中最大规模或最高数值对应的条目是什么？列出该行的关键参数。",
        "请对比表中前两行与最后一行在参数量或性能指标上的变化，直接给出原始数值。",
    ]
    for idx, (r, q) in enumerate(zip(tab_rows, tab_qs), 1):
        ev = f"[1] p{r['page']} · {r['title'][:36]}（表格）\n{r['text'][:760]}"
        cases.append({
            "id": f"TABLE-{idx:02d}",
            "area": "table_qa",
            "ev_n": 1,
            "ev_body": ev,
            "messages": [
                {"role": "system", "content": sys_qa},
                {"role": "user", "content": f"【证据】\n{ev}\n\n【问题】\n{q}"},
            ],
        })

    # ------------------------------------------------------------------
    # 3. 复杂公式与算法逻辑解读（formula_qa，5 题）
    # ------------------------------------------------------------------
    form_rows = con.execute(
        "select c.id, c.page, c.text, d.title from chunks c join documents d on d.id=c.doc_id "
        "where c.kind in ('formula','text') and (c.text like '%softmax%' or c.text like '%Algorithm%' or c.text like '%∑%' or c.text like '%√%') "
        "and length(c.text) between 220 and 780 limit 5"
    ).fetchall()
    for idx, r in enumerate(form_rows, 1):
        ev = f"[1] p{r['page']} · {r['title'][:36]}\n{r['text'][:720]}"
        cases.append({
            "id": f"FORM-{idx:02d}",
            "area": "formula_qa",
            "ev_n": 1,
            "ev_body": ev,
            "messages": [
                {"role": "system", "content": sys_qa},
                {"role": "user", "content": f"【证据】\n{ev}\n\n【问题】\n请用简洁中文解释该公式或算法片段的核心计算步骤与关键符号含义，并保留原文数值与引用。"},
            ],
        })

    con.close()

    # ------------------------------------------------------------------
    # 4. 中文论文学术英译（zh2en，5 题）
    # ------------------------------------------------------------------
    zh2en_sys = (
        "You are an academic paper translator for top AI conferences (NeurIPS/ICML/ACL). "
        "Translate the user's Chinese academic paragraph into concise, idiomatic scholarly English. "
        "Preserve all numbers, percentages, and technical abbreviations exactly. Output ONLY the English translation."
    )
    zh_samples = [
        "本文提出一种基于自适应深度路由的可验证科研问答智能体，在 30 道跨文献评测题上将数值错误率降至 0.0%，同时平均响应延迟降低了 42.5%。",
        "消融实验表明，当移除交叉编码器重排模块后，文档级召回率 Recall@10 从 95.2% 下降至 83.4%，说明精排对长文档检索至关重要。",
        "为了在 6GB 显存的消费级显卡上完成 3B 模型微调，我们采用 4-bit NF4 量化与梯度检查点，并将冻结词表保持为 FP16，峰值显存下降约 1.2GB。",
        "相比传统仅依赖单一向量检索的方法，我们的双路混合检索结合 BM25 与 RRF 倒数融合，在 24330 条学术语料上取得了 12.8% 的精度提升。",
        "此外，我们在生成阶段引入句级锚点核验闭环（AVL），对模型输出中的每个指标数值逐一回查原文坐标框，有效抑制了大模型的数值幻觉。",
    ]
    for idx, zh in enumerate(zh_samples, 1):
        cases.append({
            "id": f"ZH2EN-{idx:02d}",
            "area": "zh2en",
            "src_text": zh,
            "messages": [
                {"role": "system", "content": zh2en_sys},
                {"role": "user", "content": zh},
            ],
        })

    # ------------------------------------------------------------------
    # 5. 结构化写作与架构图代码生成（write_struct，4 题）
    # ------------------------------------------------------------------
    cases.append({
        "id": "WRITE-01",
        "area": "write_struct",
        "subkind": "outline_json",
        "messages": [
            {"role": "system", "content": "你是学术写作助手。严格只输出合法 JSON，不要包含 Markdown 代码块或任何解释。格式：{\"title\":\"...\",\"sections\":[{\"name\":\"Abstract\",\"points\":[\"...\"]},{\"name\":\"Method\",\"points\":[\"...\"]}]}。"},
            {"role": "user", "content": "研究想法：结合块稀疏注意力与多路重排降低超长学术论文 RAG 的显存开销并提升跨页检索精度。请生成包含 4 个核心章节的论文框架 JSON。"},
        ],
    })
    cases.append({
        "id": "WRITE-02",
        "area": "write_struct",
        "subkind": "outline_json",
        "messages": [
            {"role": "system", "content": "你是学术写作助手。严格只输出合法 JSON，不要包含 Markdown 代码块或任何解释。格式：{\"title\":\"...\",\"sections\":[{\"name\":\"...\",\"points\":[\"...\"]}]}。"},
            {"role": "user", "content": "研究想法：利用句级坐标锚定与数值绑核自纠闭环消除科研大模型的引用幻觉。请生成包含 4 个章节的论文框架 JSON。"},
        ],
    })
    cases.append({
        "id": "WRITE-03",
        "area": "write_struct",
        "subkind": "mermaid",
        "messages": [
            {"role": "system", "content": "你是系统架构图生成器。只输出一段合法的 Mermaid flowchart LR 代码，不要输出任何额外说明文字。"},
            {"role": "user", "content": "请为“PDF双栏解析 -> BM25+稠密向量混合检索 -> CrossEncoder重排 -> LangGraph生成 -> AVL数值校验”生成 Mermaid flowchart LR 架构图代码。"},
        ],
    })
    cases.append({
        "id": "WRITE-04",
        "area": "write_struct",
        "subkind": "mermaid",
        "messages": [
            {"role": "system", "content": "你是系统架构图生成器。只输出一段合法的 Mermaid flowchart LR 代码，不要输出任何额外说明文字。"},
            {"role": "user", "content": "请为“用户提问 -> 意图路由 -> 本地Ollama/云端LLM双路由 -> 流式渲染 -> 课题组群聊转发”生成 Mermaid flowchart LR 架构图代码。"},
        ],
    })

    return cases


def score_case(case: dict[str, Any], text: str) -> dict[str, Any]:
    area = case["area"]
    a = (text or "").strip()
    rep = bool(RE_REPEAT.search(a))

    if area in ("cross_doc", "table_qa", "formula_qa"):
        ev_body = case["ev_body"]
        ev_n = case["ev_n"]
        cites = [int(c.strip("[]")) for c in RE_CITE.findall(a)]
        nums_ev = set(RE_NUM.findall(ev_body.replace(" ", "")))
        nums_a = set(RE_NUM.findall(a.replace(" ", "")))
        bad_nums = [x for x in nums_a if x not in nums_ev]
        out = {
            "has_cite": bool(cites),
            "cite_out": any(n > ev_n or n < 1 for n in cites),
            "num_ok": len(bad_nums) == 0,
            "bad_nums": bad_nums,
            "meta": bool(RE_META.search(a)),
            "rep": rep,
            "chars": len(a),
        }
        if area == "cross_doc":
            out["dual_cite"] = (1 in cites) and (2 in cites)
        return out

    if area == "zh2en":
        src = case["src_text"]
        cjk_n = len(RE_CJK.findall(a))
        lat_n = len(RE_LATIN.findall(a))
        en_ratio = round(lat_n / max(lat_n + cjk_n, 1), 3)
        nums_src = RE_NUM.findall(src.replace(" ", ""))
        a_ns = a.replace(" ", "")
        num_ok = all(n in a_ns for n in nums_src) if nums_src else True
        return {
            "en_ok": en_ratio >= 0.70 and cjk_n == 0,
            "en_ratio": en_ratio,
            "cjk_chars": cjk_n,
            "num_ok": num_ok,
            "rep": rep,
            "chars": len(a),
        }

    # write_struct
    sub = case["subkind"]
    cleaned = re.sub(r"^```(?:json|mermaid)?\s*", "", a, flags=re.I)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    if sub == "outline_json":
        valid = False
        try:
            obj = json.loads(cleaned)
            valid = isinstance(obj, dict) and bool(obj.get("title")) and isinstance(obj.get("sections"), list) and len(obj["sections"]) >= 3
        except Exception:
            m = re.search(r"\{[\s\S]*\}", cleaned)
            if m:
                try:
                    obj = json.loads(m.group(0))
                    valid = isinstance(obj, dict) and bool(obj.get("title")) and isinstance(obj.get("sections"), list) and len(obj["sections"]) >= 3
                except Exception:
                    valid = False
        return {"syntax_ok": valid, "subkind": sub, "rep": rep, "chars": len(a)}
    else:
        valid = bool(re.search(r"^\s*(flowchart|graph)\s+(LR|TD|TB|RL|BT)", cleaned, flags=re.I | re.M)) and ("-->" in cleaned)
        return {"syntax_ok": valid, "subkind": sub, "rep": rep, "chars": len(a)}


def gen_one(model: Any, tok: Any, messages: list[dict[str, str]], max_new: int = 380, rep_penalty: float = 1.06) -> tuple[str, float]:
    import torch

    prompt = tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    ids = tok(prompt, return_tensors="pt", truncation=True, max_length=1024).to(model.device)
    t0 = time.perf_counter()
    with torch.inference_mode():
        out = model.generate(
            **ids,
            max_new_tokens=max_new,
            do_sample=False,
            repetition_penalty=rep_penalty,
            pad_token_id=tok.pad_token_id or tok.eos_token_id,
        )
    dt = time.perf_counter() - t0
    txt = tok.decode(out[0][ids["input_ids"].shape[1]:], skip_special_tokens=True).strip()
    del ids, out
    return txt, round(dt, 2)


def summarize_by_area(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_area: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_area.setdefault(r["area"], []).append(r)

    summary: dict[str, dict[str, Any]] = {}
    for area, items in by_area.items():
        n = len(items)
        if area == "cross_doc":
            summary[area] = {
                "n": n,
                "双引率([1]&[2])": round(sum(x["dual_cite"] for x in items) / n, 3),
                "引用率": round(sum(x["has_cite"] for x in items) / n, 3),
                "越界率": round(sum(x["cite_out"] for x in items) / n, 3),
                "数字保真率": round(sum(x["num_ok"] for x in items) / n, 3),
                "元话语率": round(sum(x["meta"] for x in items) / n, 3),
            }
        elif area in ("table_qa", "formula_qa"):
            summary[area] = {
                "n": n,
                "引用率": round(sum(x["has_cite"] for x in items) / n, 3),
                "越界率": round(sum(x["cite_out"] for x in items) / n, 3),
                "数字保真率": round(sum(x["num_ok"] for x in items) / n, 3),
                "元话语率": round(sum(x["meta"] for x in items) / n, 3),
                "复读率": round(sum(x["rep"] for x in items) / n, 3),
            }
        elif area == "zh2en":
            summary[area] = {
                "n": n,
                "纯英达标率": round(sum(x["en_ok"] for x in items) / n, 3),
                "英文占比": round(sum(x["en_ratio"] for x in items) / n, 3),
                "数字保真率": round(sum(x["num_ok"] for x in items) / n, 3),
            }
        elif area == "write_struct":
            summary[area] = {
                "n": n,
                "语法合法率": round(sum(x["syntax_ok"] for x in items) / n, 3),
                "复读率": round(sum(x["rep"] for x in items) / n, 3),
            }
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=str(ROOT / "ml" / "models" / "Qwen2.5-3B-Instruct"))
    ap.add_argument("--lora", default=str(ROOT / "data" / "sft" / "out" / "lora-3b-v4"))
    ap.add_argument("--db", default=str(ROOT / "data" / "sciagent.db"))
    ap.add_argument("--out", default=str(ROOT / "data" / "sft" / "eval_ood_v4.json"))
    args = ap.parse_args()

    cases = build_ood_cases(Path(args.db))
    print(f"已构造 {len(cases)} 道未覆盖区域 OOD 评测题", flush=True)

    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    bnb = BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.float16,
    )
    tok = AutoTokenizer.from_pretrained(args.base, trust_remote_code=True)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    base_model = AutoModelForCausalLM.from_pretrained(
        args.base, quantization_config=bnb, device_map={"": 0}, torch_dtype=torch.float16,
    )
    model = PeftModel.from_pretrained(base_model, args.lora)
    model.eval()
    if getattr(model, "generation_config", None) is not None:
        model.generation_config.temperature = None
        model.generation_config.top_p = None
        model.generation_config.top_k = None

    res_base: list[dict[str, Any]] = []
    res_ft: list[dict[str, Any]] = []

    for i, c in enumerate(cases, 1):
        with model.disable_adapter():
            tb, sb = gen_one(model, tok, c["messages"])
        tf, sf = gen_one(model, tok, c["messages"])

        mb = {"id": c["id"], "area": c["area"], "time_s": sb, "a": tb, **score_case(c, tb)}
        mf = {"id": c["id"], "area": c["area"], "time_s": sf, "a": tf, **score_case(c, tf)}
        res_base.append(mb)
        res_ft.append(mf)
        print(f"  [{i:02d}/{len(cases)}] {c['id']:8s} ({c['area']:12s}) base={len(tb):3d}字/{sb:.1f}s | ft={len(tf):3d}字/{sf:.1f}s", flush=True)
        if i % 5 == 0:
            torch.cuda.empty_cache()
            gc.collect()

    sum_base = summarize_by_area(res_base)
    sum_ft = summarize_by_area(res_ft)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"summary": {"base": sum_base, "ft": sum_ft}, "base": res_base, "ft": res_ft}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("\n=== 未覆盖区域 OOD 评测汇总 (Base vs lora-3b-v4) ===", flush=True)
    for area in ("cross_doc", "table_qa", "formula_qa", "zh2en", "write_struct"):
        print(f"  [{area:12s}] BASE: {sum_base.get(area)}")
        print(f"  [{area:12s}] V4  : {sum_ft.get(area)}")
    print(f"\n完整明细 → {out_path}", flush=True)


if __name__ == "__main__":
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    main()

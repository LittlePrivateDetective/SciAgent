# 库外 20 篇超长 PDF（60+ / 100+ / 150+ / 200+ 页）解析与双模边界评测报告

- **测试样本**：20 篇完全库外 arXiv 真实长文献（4 个长度桶 × 每桶 5 篇，总计 **3536 页**）
- **数据隔离**：使用独立临时 SQLite + Chroma，零污染线上主库

## 一、4 个长度分桶：快速 vs 深思对比总表

| 页数分桶 | 篇数 | 页数范围 | 快速通过率 | 深思通过率 | 快速覆盖率 | 深思覆盖率 | 快速均耗 | 深思均耗 | 快速零幻觉 | 深思零幻觉 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **60+ 页** | 5 | 63–96p | 100% | 80% | 100.0% | 90.0% | 4.6s | 8.7s | 100% | 100% |
| **100+ 页** | 5 | 101–143p | 40% | 60% | 40.0% | 60.0% | 3.8s | 7.8s | 100% | 100% |
| **150+ 页** | 5 | 152–191p | 40% | 60% | 70.0% | 80.0% | 4.4s | 7.2s | 100% | 100% |
| **200+ 页** | 5 | 214–585p | 60% | 60% | 80.0% | 80.0% | 5.2s | 8.1s | 100% | 100% |
| **全部合计** | 20 | 63–585p | 60.0% | 65.0% | 72.5% | 77.5% | 4.5s | 7.9s | 100.0% | 100.0% |

## 二、20 篇超长 PDF 真实入库解析明细

| 分桶 | arXiv ID | 页数 | 切块数 | 标题 |
|---|---|---:|---:|---|
| 60+ | `2106.15561` | 63 | 714 | A Survey on Neural Speech Synthesis |
| 60+ | `2508.09834` | 82 | 764 | 2508.09834 |
| 60+ | `2504.09037` | 75 | 746 | A Survey of Frontiers in LLM Reasoning: Inference Scaling, Learni |
| 60+ | `2606.30219` | 74 | 480 | EvalSafetyGap: A Hybrid Survey and Conceptual Framework for LLM E |
| 60+ | `2609.02984` | 96 | 1006 | From Euclidean to Graph-Structured Data: A Survey of Collaborativ |
| 100+ | `1708.09342` | 101 | 935 | Optimal and Learning Control for Autonomous Robots |
| 100+ | `2611.37960` | 115 | 748 | Uncertainty in Machine Learning |
| 100+ | `2608.21234` | 103 | 1032 | Advanced Linear Algebra with Applications |
| 100+ | `math_0412421` | 132 | 1389 | COURSE OF DIFFERENTIAL GEOMETRY The Textbook |
| 100+ | `math_0405323` | 143 | 1474 | COURSE OF LINEAR ALGEBRA AND MULTIDIMENSIONAL GEOMETRY |
| 150+ | `1608.04481` | 188 | 1430 | Lecture Notes on Randomized Linear Algebra |
| 150+ | `1612.09375` | 191 | 1118 | Basic Category Theory |
| 150+ | `2312.11562` | 161 | 1237 | A Survey of Reasoning with Foundation Models |
| 150+ | `2004.02256` | 165 | 729 | NATURAL LANGUAGE PROCESSING FOR  WORD SENSE DISAMBIGUATION AND IN |
| 150+ | `2407.19874` | 152 | 947 | Statistical Laws in Complex Systems |
| 200+ | `2108.07258` | 214 | 916 | On the Opportunities and Risks of Foundation Models |
| 200+ | `2609.17638` | 264 | 2755 | Lecture notes on Physics Informed Neural Networks, |
| 200+ | `1608.04845` | 257 | 4298 | Lecture Notes on Spectral Graph Methods |
| 200+ | `2310.08215` | 375 | 2670 | Trustworthy Machine |
| 200+ | `1512.06808` | 585 | 3782 | GAME THEORY |

# 已废弃的中间版本报告

本目录下的报告产生于**最终验收之前**，其数字与结论**已被最终版本取代**，
仅作为过程记录保留，**不得与最终结果混用**。

| 文件 | 被谁取代 | 关键差异 |
|---|---|---|
| `v1.1_ablation_conclusions.md` | `../03_final_ablation_report.md` | 旧版基线 A 87~88.5%，因全量 Schema 被截断到 6,000 字符、且评测集存在日期区间歧义 |
| `v1.1_data_and_retrieval_measurements.md` | `../06_tests_and_data_integrity.md` | 旧版一致性校验 80 项（含空转通过的缺陷）；最终为 91 项 |
| `v1.5_performance_measured.md` | `../05_performance_report.md` | 旧版 E1 误把 50 万行标为 100 万行，已修正为真实导入行数 |
| `ablation_table.md/.csv` | `../final_ablation_table.md/.json` | 旧版为自动生成表，未含四项指标分离与 column recall |
| `badcase.md` | `../03_final_ablation_report.md` §4 | 旧版 badcase 分类基于旧评分器 |

**最终权威数据请只看 `docs/final/README.md` 与 `docs/final/reports/03_*.md`。**

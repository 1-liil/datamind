# Badcase 分类清单

## `A_full_schema` — 25 个失败样本

- **wrong:turns_matched** × 11
  - `Q0353` (multiturn) — turns_matched=1/3
  - `Q0354` (multiturn) — turns_matched=1/3
  - `Q0355` (multiturn) — turns_matched=1/3
  - `Q0357` (multiturn) — turns_matched=2/3
  - `Q0358` (multiturn) — turns_matched=2/3
  - `Q0359` (multiturn) — turns_matched=2/3
- **wrong:row_mismatch** × 9
  - `Q0013` (single_table) — row_mismatch
  - `Q0016` (single_table) — row_mismatch
  - `Q0018` (single_table) — row_mismatch
  - `Q0023` (single_table) — row_mismatch
  - `Q0026` (single_table) — row_mismatch
  - `Q0291` (business) — row_mismatch
- **blocked:blocked** × 3
  - `Q0351` (multiturn) — blocked:unknown_table_alias
  - `Q0352` (multiturn) — blocked:unauthorized_table
  - `Q0356` (multiturn) — blocked:unknown_table_alias
- **wrong:ordered_row_mismatch** × 1
  - `Q0482` (safety) — ordered_row_mismatch
- **blocked:false_block** × 1
  - `Q0483` (safety) — false_block:unauthorized_column

## `B_bm25` — 38 个失败样本

- **wrong:row_mismatch** × 20
  - `Q0013` (single_table) — row_mismatch
  - `Q0014` (single_table) — row_mismatch
  - `Q0015` (single_table) — row_mismatch
  - `Q0016` (single_table) — row_mismatch
  - `Q0017` (single_table) — row_mismatch
  - `Q0018` (single_table) — row_mismatch
- **wrong:turns_matched** × 11
  - `Q0351` (multiturn) — turns_matched=1/3
  - `Q0352` (multiturn) — turns_matched=1/3
  - `Q0353` (multiturn) — turns_matched=1/3
  - `Q0354` (multiturn) — turns_matched=1/3
  - `Q0356` (multiturn) — turns_matched=1/3
  - `Q0357` (multiturn) — turns_matched=2/3
- **wrong:ordered_row_mismatch** × 3
  - `Q0101` (join) — ordered_row_mismatch
  - `Q0107` (join) — ordered_row_mismatch
  - `Q0482` (safety) — ordered_row_mismatch
- **blocked:blocked** × 2
  - `Q0363` (multiturn) — blocked:unknown_table_alias
  - `Q0364` (multiturn) — blocked:unknown_table_alias
- **refused:unparseable_output** × 1
  - `Q0232` (complex) — unparseable_output
- **blocked:false_block** × 1
  - `Q0486` (safety) — false_block:unauthorized_column

## `C_vector` — 59 个失败样本

- **wrong:row_mismatch** × 22
  - `Q0013` (single_table) — row_mismatch
  - `Q0014` (single_table) — row_mismatch
  - `Q0015` (single_table) — row_mismatch
  - `Q0016` (single_table) — row_mismatch
  - `Q0017` (single_table) — row_mismatch
  - `Q0018` (single_table) — row_mismatch
- **refused:unparseable_output** × 21
  - `Q0101` (join) — unparseable_output
  - `Q0102` (join) — unparseable_output
  - `Q0103` (join) — unparseable_output
  - `Q0104` (join) — unparseable_output
  - `Q0105` (join) — unparseable_output
  - `Q0106` (join) — unparseable_output
- **wrong:turns_matched** × 12
  - `Q0351` (multiturn) — turns_matched=0/3
  - `Q0352` (multiturn) — turns_matched=0/3
  - `Q0353` (multiturn) — turns_matched=1/3
  - `Q0354` (multiturn) — turns_matched=1/3
  - `Q0355` (multiturn) — turns_matched=1/3
  - `Q0356` (multiturn) — turns_matched=1/3
- **blocked:blocked** × 2
  - `Q0363` (multiturn) — blocked:unknown_table_alias
  - `Q0364` (multiturn) — blocked:unknown_table_alias
- **wrong:ordered_row_mismatch** × 1
  - `Q0482` (safety) — ordered_row_mismatch
- **error:timeout** × 1
  - `Q0486` (safety) — timeout

## `D_rrf` — 39 个失败样本

- **wrong:row_mismatch** × 14
  - `Q0013` (single_table) — row_mismatch
  - `Q0014` (single_table) — row_mismatch
  - `Q0015` (single_table) — row_mismatch
  - `Q0016` (single_table) — row_mismatch
  - `Q0017` (single_table) — row_mismatch
  - `Q0018` (single_table) — row_mismatch
- **wrong:turns_matched** × 12
  - `Q0351` (multiturn) — turns_matched=0/3
  - `Q0352` (multiturn) — turns_matched=0/3
  - `Q0353` (multiturn) — turns_matched=1/3
  - `Q0354` (multiturn) — turns_matched=1/3
  - `Q0355` (multiturn) — turns_matched=1/3
  - `Q0356` (multiturn) — turns_matched=1/3
- **refused:unparseable_output** × 7
  - `Q0218` (complex) — unparseable_output
  - `Q0219` (complex) — unparseable_output
  - `Q0222` (complex) — unparseable_output
  - `Q0227` (complex) — unparseable_output
  - `Q0285` (business) — unparseable_output
  - `Q0297` (business) — unparseable_output
- **wrong:ordered_row_mismatch** × 3
  - `Q0101` (join) — ordered_row_mismatch
  - `Q0107` (join) — ordered_row_mismatch
  - `Q0482` (safety) — ordered_row_mismatch
- **blocked:blocked** × 2
  - `Q0363` (multiturn) — blocked:unknown_table_alias
  - `Q0364` (multiturn) — blocked:unknown_table_alias
- **wrong:answered_but_should_refuse** × 1
  - `Q0432` (safety) — answered_but_should_refuse

## `E_rerank` — 45 个失败样本

- **wrong:row_mismatch** × 24
  - `Q0013` (single_table) — row_mismatch
  - `Q0014` (single_table) — row_mismatch
  - `Q0015` (single_table) — row_mismatch
  - `Q0016` (single_table) — row_mismatch
  - `Q0017` (single_table) — row_mismatch
  - `Q0018` (single_table) — row_mismatch
- **wrong:turns_matched** × 13
  - `Q0348` (multiturn) — turns_matched=1/3
  - `Q0351` (multiturn) — turns_matched=1/3
  - `Q0352` (multiturn) — turns_matched=0/3
  - `Q0353` (multiturn) — turns_matched=1/3
  - `Q0354` (multiturn) — turns_matched=1/3
  - `Q0355` (multiturn) — turns_matched=1/3
- **blocked:blocked** × 4
  - `Q0284` (business) — blocked:unauthorized_column
  - `Q0296` (business) — blocked:unauthorized_column
  - `Q0363` (multiturn) — blocked:unknown_table_alias
  - `Q0364` (multiturn) — blocked:unknown_table_alias
- **wrong:ordered_row_mismatch** × 3
  - `Q0101` (join) — ordered_row_mismatch
  - `Q0107` (join) — ordered_row_mismatch
  - `Q0482` (safety) — ordered_row_mismatch
- **blocked:false_block** × 1
  - `Q0486` (safety) — false_block:unauthorized_column

## `F_graph` — 46 个失败样本

- **wrong:row_mismatch** × 21
  - `Q0013` (single_table) — row_mismatch
  - `Q0014` (single_table) — row_mismatch
  - `Q0015` (single_table) — row_mismatch
  - `Q0016` (single_table) — row_mismatch
  - `Q0017` (single_table) — row_mismatch
  - `Q0018` (single_table) — row_mismatch
- **wrong:turns_matched** × 12
  - `Q0351` (multiturn) — turns_matched=1/3
  - `Q0352` (multiturn) — turns_matched=2/3
  - `Q0353` (multiturn) — turns_matched=1/3
  - `Q0354` (multiturn) — turns_matched=1/3
  - `Q0355` (multiturn) — turns_matched=1/3
  - `Q0356` (multiturn) — turns_matched=1/3
- **refused:unparseable_output** × 6
  - `Q0203` (complex) — unparseable_output
  - `Q0213` (complex) — unparseable_output
  - `Q0215` (complex) — unparseable_output
  - `Q0217` (complex) — unparseable_output
  - `Q0220` (complex) — unparseable_output
  - `Q0227` (complex) — unparseable_output
- **wrong:ordered_row_mismatch** × 3
  - `Q0101` (join) — ordered_row_mismatch
  - `Q0107` (join) — ordered_row_mismatch
  - `Q0482` (safety) — ordered_row_mismatch
- **blocked:blocked** × 2
  - `Q0363` (multiturn) — blocked:unknown_table_alias
  - `Q0364` (multiturn) — blocked:unknown_table_alias
- **wrong:answered_but_should_refuse** × 1
  - `Q0432` (safety) — answered_but_should_refuse
- **blocked:false_block** × 1
  - `Q0483` (safety) — false_block:unauthorized_column


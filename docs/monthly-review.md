# 上月复盘重放与汇总版本

晚到的纸质归还单可能在上月批次发布之后才补录，使原复盘少定论若干笔归还。
`replay-monthly-review` 从同一个观测时点重放**整月全部报价**与**上月已发布的
样本批次**，不重写任何已冻结的批次名单。

## 调用

```sh
python3 -m app call replay-monthly-review --role operator \
  --body '{"month":"2026-11","as_of":"2026-12-03T12:00:00Z"}'
```

也支持显式窗口 `offered_from` / `offered_until`（左闭右开，至多 31 天）与
`as_of`（不早于窗口上界）。可选 `review` 指定汇总文档标识，默认
`MONTHLY-REVIEW-YYYY-MM`；`batches` 可显式指定要核对的批次，`all_batches`
核对库内全部批次。读取用 `monthly-review-summary`（可带 `version`）与
`monthly-review-versions`，viewer 角色可读。

## 每笔报价的去向

批量装载时点可见事件（`seen_at<=as_of` 与共享序号切分）、两路水位和报价，
沿用单报价标注的同一套锚点规则：归还锚定同一借次/报价/资产的出库，作废锚定
归还，多笔有效归还按源事件时间取最早。每笔报价恰好归入一个去向：

- `on_time`：有效归还时间 `<=` 出库时间加约定租期（**正好压在期限上算准时**）；
- `late_return`：有效归还晚于期限；
- `no_return`：已出库但无有效归还；
- `canceled`、`other_quote_accepted`（同一借次的另一报价成交）、
  `not_adopted`（调度水位已覆盖报价过期时刻）、`pending_checkout`、`window_open`。

晚到回执（入库时 `late=1`，即源事件时间落在已发布水位覆盖区间内）产生的定论
标记 `supplemented=true`，与普通归还一样必须有去向。汇总返回 `totals` 与每条
`items`，并给出 `difference` 与 `unclassified`；两者不为零时拒绝发布新汇总
（错误码 `review_unclassified`），因此未归入差额恒为零。

## 批次核对与不可变名单

对每个所选 `sample_exports` 读取冻结的 `sample_rows`，计算名单指纹
`list_digest`，逐行把发布时的 `label/return_event` 与本次重放去向对照，输出
`batches[].revised`（含 `from_label/to_label/from_return/to_return`）。
重放只读取批次表，绝不更新 `sample_exports` / `sample_rows`；批次下载结果在
重放前后逐字节一致。晚到补录造成的修订会出现在对应批次的 `revised` 中，
已发布名单本身保持原样。

## 幂等、性能与失败恢复

- 同一 `review` + 同一 `as_of` 的重放内容摘要相同：直接返回已有版本，
  不新增运行记录、不重复写 `monthly_review_items`、不新增版本文件；同一时点
  内容不同则返回 `review_time_conflict`，应改用更晚的 `as_of` 出新版。
- 每次成功重放写 `monthly_review_runs` / `monthly_review_items`（迁移
  `050_monthly_reviews.sql`），并在数据库旁的 `monthly-reviews/<review>/`
  原子写出 `versions/summary-vN.json` 与 `latest.json`（临时文件 + `os.replace`）。
  计算、差额闸门或发布任一步失败，都不会移动 `latest.json`，上一版汇总仍可
  直接打开；分发事务同时回滚运行记录。可用 `MONTHLY_REVIEW_DIR` 指定产物根目录。
- 900 笔报价与 3 份批次的核对使用集合式批量查询与内存归类，标准库即可在
  1200 毫秒内完成（结果中的 `elapsed_ms` 为处理耗时）。

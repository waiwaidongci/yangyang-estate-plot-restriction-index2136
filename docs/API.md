# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

放行暴露评估使用两个业务动作：

- `assess-release-exposure`：对全部 `field_route_clear` 已签发放行逐例按当前图则
  与事件水位重放，返回总体暴露率、95% 单侧上界、分地块结果和待回场批次。
  可选输入 `expected_version`、`expected_incident_sequence` 用于固定分析头；
  `assessment_id` 用于校验重跑是否仍针对同一图则与同一案例集；`batch_size`
  控制回场批次大小（1–500）。返回中的 `assessment_id` 绑定图则版本、事件水位
  与案例集，图则切版或晚到撤回记录到达后，再以旧标识重跑返回 409
  `assessment_stale`。
- `release-exposure-report`：按 `assessment_id`（或默认最近一次）回读已记录的
  评估；`stale` 表示记录时的图则或事件水位已不再是当前头。

暴露口径：只有捕获时结果为 `field_route_clear` 的案例计入分母；结果签名与当
前重放不一致（结果翻转）的案例计入分子。同一 `case` 只计一次。评估为穷举重放
而非抽样，故报告值即总体值；`upper_bound_95` 为 Clopper-Pearson 单侧上界，
`small_sample` 标出放行案例不超过 5 例的地块，单例地块同样保留其上界。
`field_returns.batches` 按地块、按 `batch_size` 编排翻转案例，供现场逐批回场。
`outcome_flipped_cases` 另给出结果层面直接翻转的案例数，二者之差为仅证据内容
变化、结果未翻转的案例。

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。`assess-release-exposure`
在 `assessment_id` 失效时返回 409 `assessment_stale`，`release-exposure-report`
在未知标识时返回 404 `assessment_unknown`。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

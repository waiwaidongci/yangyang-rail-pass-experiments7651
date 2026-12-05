# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

转化归因动作（`record_purchase_view`、`record_conversion_order`、
`request_attribution_adjustment`、`confirm_attribution_adjustment`）都是可重放写入：
展示事件号和订单号按源系统编号幂等回读，确认动作重放同一份回执。
`read_conversion_order`、`conversion_summary`、`verify_conversion_chain` 为只读动作，
不走 Idempotency-Key，始终反映最新台账。

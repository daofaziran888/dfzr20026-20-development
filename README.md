# 电梯安全监察调度服务

接收电梯档案、维保计划与故障处置请求，分配可过期的安全监察租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 年检证书按批办理

机构按整批送交证书材料时，用批号收件；每张证书以自己的证号识别，同梯同日的另一检验号是另一张证书，不会合并。

```sh
curl -X POST http://127.0.0.1:8000/api/annual/batches -H 'Content-Type: application/json' -d '{
  "批号": "YC-2026-1207-A", "检验机构": "市特种设备检验院", "签出人": "机构送件员周敏",
  "证书": [
    {"证号": "ZJ-2026-0001", "电梯编号": "TJ-20260001", "检验日期": "2026-12-07", "检验结论": "合格", "原件": true},
    {"证号": "ZJ-2026-0002", "电梯编号": "TJ-20260002", "检验日期": "2026-12-07", "检验结论": "不合格", "不合格项": "限速器动作速度偏差"},
    {"证号": "ZJ-2026-0003", "电梯编号": "TJ-20260003", "检验日期": "2026-12-07", "检验结论": "合格"}
  ]
}'
curl http://127.0.0.1:8000/api/annual/batches/YC-2026-1207-A
```

- `POST /api/annual/batches`：按批号收件。材料齐全的证书直接受理；缺整改截止日等待补正条件的证书登记为待补正，仍留在批内可查。
- `GET /api/annual/batches/{批号}`：机构沿原批号查询整批，返回每证证号、材料履历和实际责任人。
- `POST /api/annual/certificates/{id}/corrections`：逐证补正，更正材料只落到本证。
- `POST /api/annual/certificates/{id}/check`：交监察核查，任务入监察投递队列。
- `POST /api/annual/certificates/{id}/reconcile`：重启后重开核对，以监察队列的持久状态恢复领取情况。
- `POST /api/annual/check-returns`：监察回传回执，按任务编号幂等落账。

补正获验时区分两种核查状态：核查只在队列里、没人领走时，撤回队列任务并直接办结；核查已被核查员实际领走时，更正材料送原核查员复核，必须交回结论后才办结，已领工作不会凭补正消失。重复重发整批按证号识别，已受理/已办结的证书不重复受理。

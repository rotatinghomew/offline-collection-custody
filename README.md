# 离线交班后的取样身份和入藏

站点登记离线平板的轮班和授时，离线登记与收样到站各有台账。样本号是纸面临时标签的稳定编号。 本地只读资料采用合成记录。

## 运行资料端

使用 Python 3.11 和标准库。校验 Ed25519 演练证据时可使用 OpenSSL 3。在项目根目录可以运行以下命令。

```sh
python3 -m exchange list
python3 -m exchange read shifts
python3 -m unittest discover -s tests -v
```

若要通过 HTTP 读取，运行 `python3 -m exchange serve`，在 `127.0.0.1:8765` 上访问 `GET /sources` 获取资料名称，`GET /sources/shifts` 读取相应资料。命令和 HTTP 返回同一份 JSON。业务记录位于 `fixtures/`，测试检查资料格式和本机来源端的读取协议。

## 来源数据

每份资料都是 JSON 记录数组，日期时间采用 UTC。历史事实与到达时间分别记录时，字段含义见下文。演练中的人、机构、地块、凭据与回执均为合成。

- `shifts` 约定操作员、设备、样区的组合，权限含起点不含终点。 `clock_anchors` 中 UTC 授时与设备启动标识和秒计数绑定。 `uncertainty_seconds` 为该授时周期在标称采样时间两侧的最大误差，重启标识改变时旧锚点无法用于新的计数。
- `collection` 给出设备登记字段和站点获知时间。演练中授时行和离线登记有 Ed25519 分离签名，公钥是 `evidence/` 下的 PEM 文件。线上的可签字节为 UTF-8 JSON，按键排序，分隔符为逗号和冒号，无空白及行末换行。取样登记的 `uploaded` 是站端收件附记，未进入设备签名。 `evidence/signatures.json` 按行的 `anchor` 或 `record` 取签名，十六进制。模拟身份方可提供更多已核验的记录。 
- `custody` 分别记录站点获知和生效时间。 `independent_evidence` 是值班台认可的外部证据时段，端点均包含。 `intake` 中 `arrived` 为实物到站，`received` 同时非空才表示已经入藏。

# 中文化学品 SDS 初审与预检分诊

> **语言 / Language**: **简体中文** | [English](README.en.md)

**v2.4.0-beta** 面向带文字层的中文化学品安全技术说明书（SDS）。上传一份 PDF 后，系统输出初审报告、审核状态和独立的通知结果。初审通过只表示已通过当前预检，采购或入库决策仍需 EHS 专业人员终审。

项目用两个模型节点处理结构化抽取和限定语义复核。Python 回到原文核查证据、执行确定性规则、统一裁决并生成报告。模型提出的冲突进入人工复核，不能单独触发供应商退回。

> 完整审核只接受与本版本回归基线一致的目录快照。仓库不分发第三方 SDS、目录数据、模型凭据或机器人地址。Dify 文件是脱敏的节点参考配置，无法直接作为完整 DSL 导入。

## A 版工作流

![由脱敏 Dify 节点配置绘制的 A 版流程图](docs/workflow.svg)

正常路径有 11 个步骤，其中两次调用 DeepSeek。4a 只传第 2、5、6、9、10、14 节，完整规则结果另送第 6 步。五项复核包括分类与标签、物态与泄漏处置、消防与禁配物、GHS 与运输、限定章节翻译。翻译仅看第 2、5、10、14 节。读取失败时通过提示和结束两个节点提前退出。引擎与工作流须配套升级，旧三项结果不能通过新校验。

| 结果分类 | 详细状态 | 如何理解 |
|---|---|---|
| `PASSED` | `PRECHECK_PASSED` | 通过当前预检，报告仍可能包含提示性警告 |
| `NONCOMPLIANT` | `REJECT_NONCOMPLIANT` | 规则层确认存在硬错误，需核对证据并交由 EHS 处理 |
| `MANUAL_REVIEW` | `MANUAL_REVIEW_REQUIRED`、`INSUFFICIENT_DATA`、`EXTRACTION_FAILED` | 存在待核实线索、资料不足或抽取异常 |
| `SYSTEM_ERROR` | `SYSTEM_ERROR` | 服务或上游处理失败，不能据此归责供应商 |

## 快速启动 Python 服务

### 1. 准备外部目录

服务核对结构版本、实际条数和已固定的内容指纹。指纹使用去除本地路径后按键排序、紧凑编码的 UTF-8 JSON 计算 SHA-256。只有经核验的 2833 条基线快照可用。示例或其他版本的目录会使 `/health` 返回 503，`/audit` 返回 `CATALOG_UNAVAILABLE`。更新目录时须先核对数据来源并完成回归，再更新 [catalog_matcher.py](catalog_matcher.py) 的基线指纹。

使用 UTF-8 编码的 `cn_hazard_catalog_index.json`。下例是虚构的结构示意，仅说明字段关系，不能用作审核目录或复现回归测试。

```json
{
  "meta": {"schema_version": "2.0.0", "counts": {"total_entries": 1}, "verified_date": "YYYY-MM-DD"},
  "entries": {
    "DEMO-001": {
      "entry_id": "DEMO-001", "display_seq": "示例序号",
      "name_raw": "示例物质", "base_name": "示例物质",
      "aliases": [], "cas_list": ["CAS_PLACEHOLDER"],
      "is_highly_toxic": false, "condition_parsed": {"kind": "none"},
      "sub_items": []
    }
  },
  "by_cas": {"CAS_PLACEHOLDER": ["DEMO-001"]},
  "by_name_exact": {"示例物质": ["DEMO-001"]},
  "by_name_base": {"示例物质": ["DEMO-001"]},
  "footnotes": []
}
```

`meta`、非空的 `entries` 和三个反向索引均为对象。每个索引值须为条目 ID 数组，所有 ID 都必须存在于 `entries`。名称键按 `normalize_name_key` 规范化。真实条目还需按实际情况填写浓度、物态条件与子规格，详见 [catalog_matcher.py](catalog_matcher.py)。服务的结构校验不能证明数据完整性或法规时效。

### 2. 用 Docker 启动

在仓库根目录运行以下 PowerShell 命令。示例假设索引放在仓库同级的 `sds_kb` 目录，实际位置不同时修改第一行。镜像只安装 Python 3.12 环境与 PyMuPDF 2.3，运行时只读挂载源码和索引。建议将真实配置保存在仓库外。

```powershell
$catalog = (Resolve-Path '../sds_kb/cn_hazard_catalog_index.json').Path
$source = (Get-Location).Path
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker build -t sds-engine:2.4.0-beta .
docker run -d --name sds-engine --env-file .env `
  -p 127.0.0.1:18000:18000 `
  --mount "type=bind,source=$source,target=/app,readonly" `
  --mount "type=bind,source=$catalog,target=/data/cn_hazard_catalog_index.json,readonly" `
  sds-engine:2.4.0-beta
Invoke-RestMethod http://127.0.0.1:18000/health
```

[.env.example](.env.example) 配置容器内的 `HOST`、`PORT`、`MAX_REQUEST_BYTES`（默认 25 MiB）和 `HAZARD_CATALOG_PATH`。由 Docker 的 `--env-file` 注入。未设置索引变量时，程序在 `catalog_matcher.py` 同目录查找索引。保持容器端口 18000 以匹配镜像健康检查。修改宿主源码后重启对应容器。

- 正常时 `/health` 返回 200，确认 `catalog_ready` 和 `pdf_text_ready` 均为真。目录缺失或索引无效时返回 503，`/audit` 报 `CATALOG_UNAVAILABLE`。
- 扫描件 OCR 和视觉模型暂停。独立 `POST /ocr` 返回 503，健康响应固定为 `ocr_ready=false`、`ocr_status="paused"`。PDF 组件状态由 `pdf_text_ready` 单独报告。
- `POST /extract-text` 接受原始 PDF 或 multipart 的 `file` 字段。最多 100 页、500000 字符。加密、文字不足或超限会被拒绝，混合文档中检测到的文字层不完整页面会提示人工处理。

### 3. 离线运行测试

```powershell
docker exec -w /app sds-engine python -m unittest discover -q
```

完整测试依赖与基线一致的目录，包含 2833 条记录和指定子项的断言。缺少 PyMuPDF 会跳过 7 项 PDF 测试。单元测试使用本地合成数据、回环 HTTP 和模拟响应，无需模型或飞书凭据。

## 在 Dify 中搭建工作流

[dify_workflow_reference.json](dify_workflow_reference.json) 包含 `nodes`、`edges`、`viewport`。请新建工作流并按上图顺序搭建，在画布中重新选择对应节点变量。若已有完整且可信的 Dify DSL，可先导入该 DSL，再对照下表检查映射。

让 Dify 发起 HTTP 请求的服务与引擎接入同一个 Docker 网络，并确保它能解析 `sds-engine`。可用 `docker network connect <Dify网络名> sds-engine` 加入现有网络。参考地址为 `http://sds-engine:18000`，容器内的 localhost 指向自身。

| 节点 | 配置和变量来源 |
|---|---|
| 1 → 2 | 必填文件 `sds_file` → POST `/extract-text` 的 multipart 字段 `file` |
| 3 | [抽取提示](extraction_prompt.txt) 作为系统提示，输入节点 2 的 `body` |
| 4 | POST `/audit`，`sds_json` 取 3.text，`raw_text` 取 2.body |
| 4a | 取出六节原文。按参考图复制代码，audit_body 取 4.body，输出字符串 result，仅含 semantic_source。 |
| 5 | [语义提示](semantic_prompt.txt) 作为系统提示，用户输入引用 4a.result。证据不足时按 UNVERIFIED 处理。 |
| 6 | POST `/finalize`，`audit_body` 取 4.body，`llm_semantic_output` 取 5.text |
| 7 | 使用 [dify_adapter.py](dify_adapter.py)，把 6.body 和 6.status_code 分别传给 `finalize_body` 与 `finalize_http_status` |
| 8 | 以 7.feishu_payload 为 JSON 请求体，自动重试关闭。离线演示使用模拟节点 |
| 9 | POST `/verify-delivery`，`http_status` 取 8.status_code，`response_body` 取 8.body，`final_status` 取 7.final_status |
| 10 | 输出节点 7 的报告、分类、中英文状态信息，以及 9.body 对应的 `notification_result` |

节点 4、6、9 使用表单编码 `application/x-www-form-urlencoded`。两个模型节点的参考配置为 OpenAI API 兼容插件、`deepseek-v4.1-flash-1214`、温度 0、输出上限 8192 token，关闭思考和视觉。供应商及凭据在 Dify 内配置。实际模型调用会把文档内容传给配置的提供方，请先确认数据授权。

飞书参考地址末尾为 `REPLACE_WITH_YOUR_WEBHOOK`。不要向占位地址发送请求。离线测试时替换为返回固定状态码与响应体的模拟节点。真实接入只在受控环境中配置专用测试群地址，注意红色卡片可能提醒全员。HTTP 200 还要检查业务码，接口成功回执不能证明群成员已看到卡片。HTTP 或业务码失败时引擎返回 `DELIVERY_FAILED`。校验服务不可用时 Dify 兜底输出 `DELIVERY_UNKNOWN`。两者均保留审核结论。

## 验证记录和已知边界

### v2.4.0-beta 六节五项复核

**容器内 61 项测试全部通过。** 新增 4 项测试，覆盖章节选择、疑点转人工、原文证据要求和旧版三项输出拦截。

五组对照及复测共调用模型 810 次。新版保留两个 DeepSeek 节点，发现了原先通过的 3 份分类与标签疑点和 1 份物态与泄漏处置疑点。另有两份扫描件在调用模型前停止审核。

| 同一批 72 份文字件 | 原方案 | 新方案 |
|---|---:|---:|
| 参考报告列为高危的 35 份中，初审通过数 | 5 | 1 |
| 需人工处理，含抽取异常和资料不足 | 60 | 64 |
| 模型抽取至生成结果的平均耗时 | 4.89 秒 | 5.61 秒 |

80% 指本批高危样本放行数量的降幅。部分案例用于优化提示词，整体准确率仍需独立样本验证。隔离实验未计入上传、PDF 提字和通知。实验中 12 份未定位到目标章节的文字件跳过语义调用，正式流程在成功提字后仍调用复核模型。[查看发布说明](https://github.com/jiongran418-sys/sds-precheck-engine/releases/tag/v2.4.0-beta)

### 截至 v2.3.2-beta 的历史结果

| 范围 | 初审通过 | 不合规 | 人工复核 | 系统异常 |
|---|---:|---:|---:|---:|
| 2.3.0 历史 Dify 运行，37 份文字型样本，通知模拟 | 0 | 14 | 23 | 0 |
| v2.3.1-beta 与 v2.3.2-beta 使用基线目录离线回放 | 7 | 14 | 16 | 0 |

表中两组均使用基线目录。另用单条示例目录对比时，旧版多放行了 A03、C01、E02，新版对 37 份输入均返回系统异常。离线对比复用历史文字层与模型结果，清洗前后 37 份审核、裁决与适配输出全部一致，另一个合成正例也一致。原 14 份不合规样本全部保留。**这些数字是输出分布，无法据此推算准确率。** 尚缺独立专家标注的测试集。本轮回归使用模拟通知。

- **E04，模型幻觉。** 模型填入原文不存在的 UN 2038，原文核验识别该异常。抽取错误本身不能作为供应商违规依据。
- **A07，闪点方法。** 原文写有 230 °C 和 ASTM D92 (COC)，即克利夫兰开口杯法。模型的 `physical_properties.flash_point_method` 误填“闭杯”，Python 的 `flash_point_parsed.method` 为 `UNKNOWN`。历史最终状态为 `MANUAL_REVIEW_REQUIRED`。
- **E06，字段漏提。** 原文存在沸点区间，模型未填对应数值。复杂跨页、双语引文和表格仍可能导致人工复核。
- **覆盖范围。** 化学品目录和法规登记表只覆盖有限子集，未全面审定时效与适用范围。目录未命中不能证明安全，电话格式正确也不能证明实际值守。

## 代码阅读顺序

从 [server.py](server.py) 进入 [rules.py](rules.py)，结合 [raw_text_verifier.py](raw_text_verifier.py)、[目录匹配](catalog_matcher.py) 和 [法规登记表](regulation_registry.py) 理解证据来源。再读 [decision.py](decision.py) 的裁决顺序和 [report_guard.py](report_guard.py) 的固定报告。旧版 `/guard-report` 保留兼容，未进入当前 A 版主流程。

历史材料见[工作流演进](docs/development-history.md)与[样本回归记录](docs/regression-notes.md)。

## 版本及许可

`/health` 返回引擎版本。响应中的 `schema_version` 表示接口契约版本，普通审核及最终裁决为 2.3.0，旧版审核异常响应保留 2.1.0。

本仓库的原创代码和文档采用 [MIT 许可证](LICENSE)。外部化学品目录和第三方 SDS 文件不在授权范围内。

Docker 镜像安装的 [PyMuPDF](https://pymupdf.readthedocs.io/en/latest/about.html) 另行授权。分发含该依赖的应用或用它提供在线服务时，请遵守 [AGPLv3 的适用要求或取得 Artifex 商业许可](https://artifex.com/licensing/)。

## 先跑离线演示

在仓库根目录用 Python 3.12 运行下列命令。无需模型、密钥、目录、PDF 或第三方 Python 包。演示只用合成文本核对抽取证据，不作正式放行。

```bash
python demo.py
```

合成样本第 14 节写的是 UN1170。将模型抽取值换成 UN2038，核验器会指出原文中不存在该编号。[查看使用基线目录另行生成的完整初审报告](docs/example-report.md)。

![历史样本 E04 单字段核验结果，已脱敏重绘](docs/e04.svg)

要进一步验证 PDF、OCR 暂停和目录保护，可在虚拟环境中运行下列 12 项测试，无需私有目录。

```bash
python -m pip install pymupdf==2.3
python -m unittest -q test_pdf_text test_catalog_integrity
```

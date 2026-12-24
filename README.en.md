# Chinese Chemical SDS Precheck & Compliance Triage

> **Language / 语言**: [简体中文](README.md) | **English**

**v2.4.0-beta** is built for Chinese-language chemical Safety Data Sheets (SDS) that contain an embedded text layer. Given an uploaded PDF, the system outputs a precheck report, an audit status, and an independent notification delivery result. A passing precheck only indicates the document cleared the current automated checks; procurement or warehouse intake decisions still require final review by qualified EHS personnel.

The workflow uses two LLM nodes for structured extraction and scoped semantic cross-checking. Python verifies extracted evidence against the source text, enforces deterministic rules, makes the single final decision, and renders the fixed report. Conflicts flagged solely by the model are routed to manual review and cannot independently trigger supplier rejection.

> Running the full service requires the exact reference catalog snapshot, which is not distributed here. This repository does not distribute third-party SDS files, catalog data, model credentials, or bot webhook URLs. The Dify JSON file is a sanitized node-graph reference and cannot be imported directly as a complete Dify DSL.

## Workflow A

![Main path in execution order, drawn from the sanitized Dify graph](docs/workflow.svg)

The main path uses two DeepSeek calls. Step 4a passes only sections 2, 5, 6, 9, 10 and 14 to the second call. The five checks cover classification and labels, physical state and spill handling, firefighting and incompatibility, GHS and transport, and translation in sections 2, 5, 10 and 14. Failed text extraction ends the workflow before either model runs. Upgrade the engine and workflow together.

| Result Category | Detailed Status | Meaning |
|---|---|---|
| `PASSED` | `PRECHECK_PASSED` | Passed current automated precheck; report may still contain advisory warnings |
| `NONCOMPLIANT` | `REJECT_NONCOMPLIANT` | Deterministic rule layer confirmed hard errors; verify evidence and hand off to EHS |
| `MANUAL_REVIEW` | `MANUAL_REVIEW_REQUIRED`, `INSUFFICIENT_DATA`, `EXTRACTION_FAILED` | Pending leads to verify, insufficient source data, or extraction anomalies |
| `SYSTEM_ERROR` | `SYSTEM_ERROR` | Service or upstream failure; must not be attributed to the supplier |

## Quick Start (Python Service)

### 1. Prepare External Catalog Index

The engine verifies schema version, entry count and a pinned SHA-256 digest of normalized JSON (sorted keys, compact UTF-8, excluding the local path). Only the approved 2,833-entry snapshot matches. An example or a different catalog yields HTTP 503 on `/health` and `CATALOG_UNAVAILABLE` on `/audit`. Review the data source and repeat regression testing before updating the reference digest in [catalog_matcher.py](catalog_matcher.py).

Provide a UTF-8 encoded `cn_hazard_catalog_index.json`. The example below is a fictitious schema illustration showing field relationships only; it cannot be used as a real audit catalog or to reproduce regression tests.

```json
{
  "meta": {"schema_version": "2.0.0", "counts": {"total_entries": 1}, "verified_date": "YYYY-MM-DD"},
  "entries": {
    "DEMO-001": {
      "entry_id": "DEMO-001", "display_seq": "Example Seq",
      "name_raw": "Example Substance", "base_name": "Example Substance",
      "aliases": [], "cas_list": ["CAS_PLACEHOLDER"],
      "is_highly_toxic": false, "condition_parsed": {"kind": "none"},
      "sub_items": []
    }
  },
  "by_cas": {"CAS_PLACEHOLDER": ["DEMO-001"]},
  "by_name_exact": {"example substance": ["DEMO-001"]},
  "by_name_base": {"example substance": ["DEMO-001"]},
  "footnotes": []
}
```

`meta`, non-empty `entries`, and the three reverse indexes must all be JSON objects. Each index value must be an array of entry IDs, and every referenced ID must exist in `entries`. Name keys are normalized via `normalize_name_key`. Production entries also need actual concentration thresholds, physical-state conditions, and sub-items; see [catalog_matcher.py](catalog_matcher.py) for details. Structural validation by the service does not prove data completeness or regulatory currency.

### 2. Start with Docker

Run the following PowerShell commands from the repository root. The example assumes the catalog index is stored in a sibling `sds_kb` directory; adjust the first line if stored elsewhere. The Docker image installs only Python 3.12 and PyMuPDF 2.3, and mounts source code and catalog read-only at runtime. Keep real configuration files outside the repository.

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

[.env.example](.env.example) configures `HOST`, `PORT`, `MAX_REQUEST_BYTES` (default 25 MiB), and `HAZARD_CATALOG_PATH` inside the container via Docker `--env-file`. If `HAZARD_CATALOG_PATH` is unset, the service looks for `cn_hazard_catalog_index.json` alongside `catalog_matcher.py`. Keep container port 18000 to match the image `HEALTHCHECK`. Restart the container after modifying host source files.

- HTTP 200 on `/health` indicates catalog readiness. Check `pdf_text_ready` separately before uploading a PDF. If the catalog is missing or invalid, `/health` returns 503 and `/audit` reports `CATALOG_UNAVAILABLE`.
- Scanned-PDF OCR and vision models are paused. The standalone `POST /ocr` route always returns 503, and `/health` reports `ocr_ready=false` and `ocr_status="paused"`. PDF text-layer readiness is reported separately via `pdf_text_ready`.
- `POST /extract-text` accepts raw PDF bytes or a multipart `file` field, up to 100 pages and 500,000 characters. Encrypted PDFs, documents with insufficient readable text, or oversized files are rejected; image-only pages in hybrid PDFs are flagged for manual review.

### 3. Run Offline Unit Tests

```powershell
docker exec -w /app sds-engine python -m unittest discover -q
```

The full test suite depends on the baseline-compatible catalog (including assertions against 2,833 entries and specific sub-items). Without PyMuPDF installed on the host, 7 PDF tests are skipped. Unit tests use local synthetic fixtures, loopback HTTP, and mocked responses, requiring no LLM or Feishu credentials.

## Building the Workflow in Dify

[dify_workflow_reference.json](dify_workflow_reference.json) contains `nodes`, `edges`, and `viewport`. Create a new Dify workflow following the diagram above and bind each node's input variables on the canvas. If you already have a complete, trusted Dify DSL, import it first and verify mappings against the table below.

Connect the Dify service that issues HTTP requests and the `sds-engine` container to the same Docker network so `sds-engine` resolves by container name (for example, `docker network connect <dify-network> sds-engine`). The reference base URL is `http://sds-engine:18000`; `localhost` inside a container points to itself.

| Node | Configuration & Variable Mapping |
|---|---|
| 1 → 2 | Required file `sds_file` → POST `/extract-text` multipart field `file` |
| 3 | System prompt from [extraction_prompt.txt](extraction_prompt.txt), user input from Node 2 `body` |
| 4 | POST `/audit`: `sds_json` = `3.text`, `raw_text` = `2.body` |
| 4a | Code node from the reference graph. Read 4.body as audit_body and return only semantic_source in result. |
| 5 | Use [semantic_prompt.txt](semantic_prompt.txt) with 4a.result. Missing evidence requires UNVERIFIED. |
| 6 | POST `/finalize`: `audit_body` = `4.body`, `llm_semantic_output` = `5.text` |
| 7 | Code from [dify_adapter.py](dify_adapter.py), passing `6.body` and `6.status_code` as `finalize_body` and `finalize_http_status` |
| 8 | JSON body from `7.feishu_payload`, auto-retry disabled. Replace with a mock node for offline demos |
| 9 | POST `/verify-delivery`: `http_status` = `8.status_code`, `response_body` = `8.body`, `final_status` = `7.final_status` |
| 10 | Output Node 7's report, category, Chinese/English status fields, and `9.body` as `notification_result` |

Nodes 4, 6, and 9 use `application/x-www-form-urlencoded`. Both LLM nodes reference the OpenAI-API-compatible plugin with `deepseek-v4.1-flash-1214`, `temperature: 0`, `max_tokens: 8192`, and both thinking mode and vision disabled. Providers and credentials are configured inside Dify. Live model calls send document contents to the configured provider—verify data authorization before enabling.

The Feishu reference URL ends with `REPLACE_WITH_YOUR_WEBHOOK`. Do not send requests to this placeholder. Replace it with a mock node returning a fixed HTTP status and body for offline testing. Only configure a dedicated test-group webhook in controlled environments, and note that red cards may mention `@all`. Even on HTTP 200, business response codes must be verified, and an API receipt still does not prove human recipients saw the card. The engine reports `DELIVERY_FAILED` for HTTP or business-code failures. Dify falls back to `DELIVERY_UNKNOWN` if the verification service is unavailable. Neither status changes the audit verdict.

## Verification Records & Known Boundaries

### v2.4.0-beta Six sections and five checks

**61 container tests passed.** Four new tests cover section selection, review routing, evidence requirements and rejection of the legacy three-check output.

The five-way comparison and repeat runs used 810 model calls. With two DeepSeek nodes, the new checks flagged three classification and label issues and one mismatch between physical state and spill instructions. Both scanned PDFs stopped before any model call.

| Same 72 text-layer PDFs | Original | Updated |
|---|---:|---:|
| Reference high-risk documents that passed precheck, out of 35 | 5 | 1 |
| Documents routed to staff, including extraction issues | 60 | 64 |
| Mean time from model extraction to decision | 4.89 s | 5.61 s |

The 80% decrease applies to high-risk passes in this sample. Some cases informed the prompts. Overall accuracy on unseen documents remains unknown. The isolated benchmark excluded upload, PDF extraction and delivery. It skipped semantic calls for 12 documents with no target sections. The deployed workflow still calls the reviewer after successful text extraction. [Release notes](https://github.com/jiongran418-sys/sds-precheck-engine/releases/tag/v2.4.0-beta)

### Earlier results through v2.3.2-beta

| Scope | Passed | Noncompliant | Manual Review | System Error |
|---|---:|---:|---:|---:|
| 2.3.0 historical Dify run (37 text-layer samples, mocked delivery) | 0 | 14 | 23 | 0 |
| Offline replay with the reference catalog, v2.3.1-beta vs. v2.3.2-beta | 7 | 14 | 16 | 0 |

The one-entry example caused three additional passes in v2.3.1-beta. With that example, v2.3.2-beta stops all 37 audits as system errors. The table uses the reference catalog in both rows. The offline comparison replayed historical text layers and model outputs: all 37 sample decisions, reports, and adapter outputs matched before and after cleanup, as did 1 additional synthetic positive fixture. All 14 originally noncompliant samples remained blocked. **These figures are output distributions only and cannot be interpreted as accuracy.** An independently labeled benchmark is still needed. Regression tests used simulated delivery.

- **E04 (model hallucination):** The model filled in `UN 2038`, which does not appear in the source text. Raw-text verification caught the anomaly; extraction errors alone are not treated as supplier defects.
- **A07 (flash point test method):** The source text stated `230 °C` and `ASTM D92 (COC)` (Cleveland Open Cup). The model mistakenly extracted `"闭杯"` (closed cup) into `physical_properties.flash_point_method`, while Python's verified `flash_point_parsed.method` was `UNKNOWN`. The historical final status was `MANUAL_REVIEW_REQUIRED`.
- **E06 (omitted field):** The source text contained a boiling point range that the model omitted. Complex page breaks, bilingual quotes, and tables can still trigger manual review.
- **Coverage scope:** The chemical catalog and regulation registry cover only a bounded subset and have not undergone a comprehensive legal-currency or applicability audit. A catalog miss does not prove safety, and a valid phone format does not prove 24/7 live staffing.

## Code Reading Order

Start with [server.py](server.py) and follow into [rules.py](rules.py), together with [raw_text_verifier.py](raw_text_verifier.py), [catalog_matcher.py](catalog_matcher.py), and [regulation_registry.py](regulation_registry.py) to trace evidence handling. Then read [decision.py](decision.py) for adjudication precedence and [report_guard.py](report_guard.py) for fixed report rendering. The legacy `/guard-report` endpoint is retained for compatibility and is not part of the current 11-step main workflow.

For historical context, see [Workflow Evolution](docs/development-history.en.md) and [Sample Regression Notes](docs/regression-notes.en.md).

## Versions and license

The release version is in `/health`. Response `schema_version` identifies the existing payload contract (2.3.0 for normal audits and finalization, 2.1.0 for the legacy audit error envelope).

The original code and documentation in this repository are licensed under the [MIT License](LICENSE). The license excludes the external chemical catalog and third-party SDS files.

The Docker image installs [PyMuPDF](https://pymupdf.readthedocs.io/en/latest/about.html) under a separate license. When distributing an application with PyMuPDF or using it to provide an online service, follow the [applicable AGPLv3 requirements or obtain a commercial license from Artifex](https://artifex.com/licensing/).

## Try the offline demo

Use Python 3.12 from the repository root. The demo requires no credentials, catalog, PDF, or third-party Python packages. It checks a synthetic document against two simulated extractions. It never issues an approval.

```bash
python demo.py
```

The source contains UN1170. Changing the extracted value to UN2038 triggers a source mismatch. [Read the full synthetic audit report](docs/example-report.md) generated separately with the reference catalog.

![E04 historical field evidence, redrawn without supplier data](docs/e04.svg)

For a public test subset, install PyMuPDF in a virtual environment. All 12 tests run without the private catalog.

```bash
python -m pip install pymupdf==2.3
python -m unittest -q test_pdf_text test_catalog_integrity
```

# Chinese Chemical SDS Precheck & Compliance Triage

> **Language / 语言**: [简体中文](README.md) | **English**

**v2.3.1-beta** is built for Chinese-language chemical Safety Data Sheets (SDS) that contain an embedded text layer. Given an uploaded PDF, the system outputs a precheck report, an audit status, and an independent notification delivery result. A passing precheck only indicates the document cleared the current automated checks; procurement or warehouse intake decisions still require final review by qualified EHS personnel.

The workflow uses two LLM nodes for structured extraction and scoped semantic cross-checking. Python verifies extracted evidence against the source text, enforces deterministic rules, makes the single final decision, and renders the fixed report. Conflicts flagged solely by the model are routed to manual review and cannot independently trigger supplier rejection.

> Running the full service requires providing your own V2 chemical hazard catalog index. This repository does not distribute third-party SDS files, catalog data, model credentials, or bot webhook URLs. The Dify JSON file is a sanitized node-graph reference and cannot be imported directly as a complete Dify DSL.

## 10-Node Workflow

```mermaid
flowchart TD
    A["01 Upload SDS PDF"] --> B["02 Python /extract-text Read Text Layer"]
    B --> C["03 LLM Structured Extraction"]
    C --> D["04 Python /audit Raw-Text Verification & Hard Rules"]
    D --> E["05 LLM Review Sections 2, 5, 10, 14"]
    E --> F["06 Python /finalize Unified Decision, Report & Card"]
    F --> G["07 Dify Code Node Validate & Parse Result"]
    G --> H["08 Feishu Notification"]
    H --> I["09 Python /verify-delivery Check Receipt"]
    I --> J["10 Output Report, Audit Status & Delivery Result"]
```

Arrows indicate execution order. Node 4 reads both the extracted source text from Node 2 and the structured extraction from Node 3; Node 6 reads the outputs of both Node 4 and Node 5. Semantic cross-checking is strictly limited to firefighting vs. incompatibility, GHS vs. transport classification, and translation consistency within the scoped sections. Verbatim quote verification confirms that the cited text exists in the source, but cannot independently prove that the model's semantic judgment is correct.

| Result Category | Detailed Status | Meaning |
|---|---|---|
| `PASSED` | `PRECHECK_PASSED` | Passed current automated precheck; report may still contain advisory warnings |
| `NONCOMPLIANT` | `REJECT_NONCOMPLIANT` | Deterministic rule layer confirmed hard errors; verify evidence and hand off to EHS |
| `MANUAL_REVIEW` | `MANUAL_REVIEW_REQUIRED`, `INSUFFICIENT_DATA`, `EXTRACTION_FAILED` | Pending leads to verify, insufficient source data, or extraction anomalies |
| `SYSTEM_ERROR` | `SYSTEM_ERROR` | Service or upstream failure; must not be attributed to the supplier |

## Quick Start (Python Service)

### 1. Prepare External Catalog Index

Provide a UTF-8 encoded `cn_hazard_catalog_index.json`. The example below is a fictitious schema illustration showing field relationships only; it cannot be used as a real audit catalog or to reproduce regression tests.

```json
{
  "meta": {"counts": {"total_entries": 1}, "verified_date": "YYYY-MM-DD"},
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
  "by_name_exact": {"Example Substance": ["DEMO-001"]},
  "by_name_base": {"Example Substance": ["DEMO-001"]},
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
docker build -t sds-engine:2.3.1-beta .
docker run -d --name sds-engine --env-file .env `
  -p 127.0.0.1:18000:18000 `
  --mount "type=bind,source=$source,target=/app,readonly" `
  --mount "type=bind,source=$catalog,target=/data/cn_hazard_catalog_index.json,readonly" `
  sds-engine:2.3.1-beta
Invoke-RestMethod http://127.0.0.1:18000/health
```

[.env.example](.env.example) configures `HOST`, `PORT`, `MAX_REQUEST_BYTES` (default 25 MiB), and `HAZARD_CATALOG_PATH` inside the container via Docker `--env-file`. If `HAZARD_CATALOG_PATH` is unset, the service looks for `cn_hazard_catalog_index.json` alongside `catalog_matcher.py`. Keep container port 18000 to match the image `HEALTHCHECK`. Restart the container after modifying host source files.

- When healthy, `/health` returns HTTP 200 with both `catalog_ready` and `pdf_text_ready` set to `true`. If the catalog is missing or invalid, `/health` returns 503 and `/audit` reports `CATALOG_UNAVAILABLE`.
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
| 5 | System prompt from [semantic_prompt.txt](semantic_prompt.txt), user input from Node 4 `body` (reviews `semantic_source` only) |
| 6 | POST `/finalize`: `audit_body` = `4.body`, `llm_semantic_output` = `5.text` |
| 7 | Code from [dify_adapter.py](dify_adapter.py), passing `6.body` and `6.status_code` as `finalize_body` and `finalize_http_status` |
| 8 | JSON body from `7.feishu_payload`, auto-retry disabled. Replace with a mock node for offline demos |
| 9 | POST `/verify-delivery`: `http_status` = `8.status_code`, `response_body` = `8.body`, `final_status` = `7.final_status` |
| 10 | Output Node 7's report, category, Chinese/English status fields, and `9.body` as `notification_result` |

Nodes 4, 6, and 9 use `application/x-www-form-urlencoded`. Both LLM nodes reference the OpenAI-API-compatible plugin with `deepseek-v4.1-flash-1214`, `temperature: 0`, `max_tokens: 8192`, and both thinking mode and vision disabled. Providers and credentials are configured inside Dify. Live model calls send document contents to the configured provider—verify data authorization before enabling.

The Feishu reference URL ends with `REPLACE_WITH_YOUR_WEBHOOK`. Do not send requests to this placeholder. Replace it with a mock node returning a fixed HTTP status and body for offline testing. Only configure a dedicated test-group webhook in controlled environments, and note that red cards may mention `@all`. Even on HTTP 200, business response codes must be verified, and an API receipt still does not prove human recipients saw the card. If delivery verification fails, the audit verdict is preserved and `DELIVERY_UNKNOWN` is returned.

## Verification Records & Known Boundaries

**53 unit tests passed inside the Beta container with 0 skipped** (retaining the previous 52 tests plus 1 new test for the paused `/ocr` route). No external LLM, live Feishu webhook, or vision API was called during this release freeze.

| Scope | Passed | Noncompliant | Manual Review | System Error |
|---|---:|---:|---:|---:|
| 2.3.0 historical Dify run (37 text-layer samples, mocked delivery) | 0 | 14 | 23 | 0 |
| Offline replay of the same frozen inputs on `23af63d` vs. Beta | 7 | 14 | 16 | 0 |

These two rows come from different stages. The offline comparison replayed historical text layers and model outputs: all 37 sample decisions, reports, and adapter outputs matched before and after cleanup, as did 1 additional synthetic positive fixture. All 14 originally noncompliant samples remained blocked. **These figures are output distributions only and cannot be interpreted as accuracy.** No independent human-labeled ground-truth benchmark exists yet, and visual acceptance in a real Feishu test group has not been completed.

- **E04 (model hallucination):** The model filled in `UN 2038`, which does not appear in the source text. Raw-text verification caught the anomaly; extraction errors alone are not treated as supplier defects.
- **A07 (flash point test method):** The source text stated `230 °C` and `ASTM D92 (COC)` (Cleveland Open Cup). The model mistakenly extracted `"闭杯"` (closed cup) into `physical_properties.flash_point_method`, while Python's verified `flash_point_parsed.method` was `UNKNOWN`. The historical final status was `MANUAL_REVIEW_REQUIRED`.
- **E06 (omitted field):** The source text contained a boiling point range that the model omitted. Complex page breaks, bilingual quotes, and tables can still trigger manual review.
- **Coverage scope:** The chemical catalog and regulation registry cover only a bounded subset and have not undergone a comprehensive legal-currency or applicability audit. A catalog miss does not prove safety, and a valid phone format does not prove 24/7 live staffing.

## Code Reading Order

Start with [server.py](server.py) and follow into [rules.py](rules.py), together with [raw_text_verifier.py](raw_text_verifier.py), [catalog_matcher.py](catalog_matcher.py), and [regulation_registry.py](regulation_registry.py) to trace evidence handling. Then read [decision.py](decision.py) for adjudication precedence and [report_guard.py](report_guard.py) for fixed report rendering. The legacy `/guard-report` endpoint is retained for compatibility and is not part of the current 10-node main workflow.

For historical context, see [Workflow Evolution](docs/development-history.en.md) and [Sample Regression Notes](docs/regression-notes.en.md).

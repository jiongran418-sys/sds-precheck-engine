# Text-Layer SDS Sample Regression Notes

> **Language / 语言**: [简体中文](regression-notes.md) | **English**

This document records the historical Engine `2.3.0` batch from December 23, 2026. The 49 tests and 37 sample runs below belong to that version. See the end of this document for the Beta offline comparison, and [README](../README.en.md) for current setup instructions.

## Summary

This iteration updated the workflow and PDF text-layer extraction, configuring both Dify LLM nodes to use `deepseek-v4.1-flash-1214`.

The pipeline remained a 10-node sequential chain. Local `/extract-text` read the full PDF text layer before handing it to the extraction LLM. Python performed raw-text verification, deterministic rule checks, final adjudication, fixed report generation, and delivery receipt verification. OCR remained paused, the catalog was not expanded, and no real Feishu notifications were sent during testing.

## Major Fixes Implemented

- Section heading detection handles leading asterisks, joined page numbers, glued digits, and cross-page continuations. Continuation bodies are merged, and consecutive identical headings are not miscounted as duplicate sections.
- When section layout is unreliable or multiple empty shell sections appear, hard decisions depending on those sections degrade to manual review.
- Phone parsing strips `24h` annotations, splits adjacent landlines, prioritizes complete North American formats, and compares normalized full numbers.
- CAS parsing normalizes Unicode hyphens and avoids false positives from trailing digits of EU Index numbers.
- Concentration binding covers multiline tables, ranges, inequalities, specific concentration limits, and footnote boundaries.
- Flash point and boiling point extraction binds to adjacent labels while preserving inequalities, ranges, units, test methods, and test pressures; unparsed values are distinguished from explicit "no data" entries.
- A catalog miss accompanied by a name candidate produces an identity-review hint only and cannot independently prove an erroneous CAS number.
- The semantic LLM is restricted to three defined checks with verbatim quotes; out-of-scope sections, unverified quotes, and invalid types are quarantined, and free-form model reports are never used as official output.
- Downstream LLM failures preserve hard errors already confirmed by the rule layer. HTTP 200 delivery responses still verify Feishu business status codes.
- Added regression tests covering full-page PDF reading, encrypted PDFs, insufficient text, page-limit rejection, multipart uploads, and verifying OCR is never invoked.

## Model Configuration

Both LLM nodes were verified with the following settings:

| Node | Model | Provider | Parameters |
|---|---|---|---|
| LLM Structured Extraction | `deepseek-v4.1-flash-1214` | OpenAI-API-compatible plugin (Bailian) | `temperature: 0`, thinking disabled, `max_tokens: 8192` |
| Cross-Section Semantic Review | `deepseek-v4.1-flash-1214` | OpenAI-API-compatible plugin (Bailian) | `temperature: 0`, thinking disabled, `max_tokens: 8192` |

## Test Evidence

### Python & Service

Inside the engine container with PyMuPDF installed, `python -m unittest discover -q` passed **49 tests**. Running on a host without PyMuPDF skips 7 PDF tests, so host results do not substitute for container verification. `/health` returned `ok` with version `2.3.0`.

### Deterministic Dify Execution Scenarios

All 11 scenarios passed: clean pass, deterministic noncompliance, extraction mismatch, semantic failure, semantic failure preserving hard errors, finalization failure, document failure, extraction failure, notification failure, and delivery-verification failure (using mocked delivery responses without calling any real Feishu webhook).

One positive control executed live extraction and semantic review using `deepseek-v4.1-flash-1214` and completed normally. This verifies connectivity along the pipeline only and does not prove model judgment quality.

### 37 Text-Layer Dirty SDS Samples

This batch excluded 8 scanned PDFs and did not invoke OCR. The test graph ran live `/extract-text`, the Dify workflow engine, and `deepseek-v4.1-flash-1214`, with the Feishu node replaced in memory by a mock node.

| System Output | Count |
|---|---:|
| `NONCOMPLIANT` | 14 |
| `MANUAL_REVIEW` | 23 |
| `PASSED` | 0 |
| Workflow-level errors | 0 |

These counts reflect output distribution only—not accuracy, false-positive rate, or false-negative rate. Most samples were conservatively routed to manual review, indicating the workflow is not ready for unattended automated approval or supplier rejection.

Among the semantic outputs, 35 passed contract verification and 2 were quarantined due to quote-consistency errors. Representative residual cases:

- **A04:** Section 10 quote failed verbatim verification due to punctuation/layout differences and was routed to manual review (an evidence-contract mismatch rather than confirmed hallucination).
- **E01:** One bilingual translation quote could not be verified verbatim and was quarantined.
- **E04:** Extraction hallucinated `UN 2038`, which was absent from the source text; raw-text verification intercepted it and prevented automatic passage.
- **E06:** The source text contained a boiling range, but the model omitted `boiling_point_c` and triggered an extraction anomaly. Its deuterated/isotopic chloroform CAS generated an identity-review hint rather than escalating to a confirmed CAS error.
- **F05:** A `1413°C` flash point combined with solid physical state remained in manual review as a source-data quality question rather than an automated supplier violation.

## Catalog & OCR Boundaries

The chemical catalog was unmodified during this batch; `/health` exposes catalog metadata and counts. Test fixtures, catalog indexes, and run logs are excluded from the public repository.

At that stage the main pipeline read text layers only, routing low-text or image pages to manual review. The Beta release additionally pauses the standalone `POST /ocr` endpoint.

## Limitations of This Verification

1. Verbatim quote verification confirms text presence only and cannot independently prove semantic correctness.
2. 23 of 37 dirty samples still required manual review, so unattended production execution is not appropriate.
3. Phone format validation does not verify 24-hour live staffing, agency authorization, or corporate liability.
4. Comprehensive legal currency, completeness, and statutory applicability of the regulation registry and catalog were not re-audited in this batch.
5. Live Feishu delivery was not tested; coverage was limited to mocked business failures and local failing endpoints.
6. Scanned PDFs, OCR, catalog expansion, and large-scale model benchmarking remain unfinished.

## Beta Offline Comparison

Using the same catalog, fixed date `2026-12-23`, and the 37 historical text layers, model extractions, and semantic outputs above, `run_audit`, `finalize_decision`, and the Dify adapter were replayed on both the internal development baseline `23af63d` (outside the public Git history) and v2.3.1-beta, plus 1 synthetic ethanol positive fixture. Comparing key-sorted full JSON outputs showed all 38 cases matched identically before and after cleanup. This replay did not re-extract PDFs, call LLMs, or send notifications.

The 37 offline samples produced 14 `NONCOMPLIANT`, 16 `MANUAL_REVIEW`, and 7 `PASSED`. All 14 originally noncompliant samples remained blocked. The 7 passing samples (`A01`, `A05`, `A08`, `B06`, `C07`, `C09`, `F02`) came from the same historical batch and have not yet been independently labeled by human reviewers. The synthetic positive fixture is counted separately.

In `A07`'s historical Section 9 text layer, the source stated `230 °C` and `ASTM D92 (COC)` (Cleveland Open Cup). The model mistakenly extracted `"闭杯"` (closed cup) into `physical_properties.flash_point_method`, whereas after raw-text verification `flash_point_parsed.method` was `UNKNOWN`, resulting in `MANUAL_REVIEW_REQUIRED`. These two fields belong to different processing stages, so `UNKNOWN` must not be described as the raw model output.

## v2.3.2-beta catalog regression

With the reference catalog, the 37 frozen inputs and one synthetic positive control produced identical audit, finalization and adapter JSON in both public versions. With only the README example, v2.3.1-beta moved A03, C01 and E02 from manual review to pass. Version 2.3.2-beta rejects this index before deciding any of the 37 cases. The result is a system error, never a supplier finding.

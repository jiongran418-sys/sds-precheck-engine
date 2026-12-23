# Workflow Evolution: From 9 Nodes to 10 Nodes

> **Language / 语言**: [简体中文](development-history.md) | **English**

Historical record from December 23, 2026 corresponding to Engine `2.2.1`. For subsequent regression testing see [Sample Regression Notes](regression-notes.en.md); for the current release see [README](../README.en.md).

## Verification Status at the Time

- Engine version was `2.2.1` with a healthy `/health` check.
- Dify ran the third workflow revision.
- 25 Python regression tests passed and all Python modules compiled cleanly.
- 11 live Dify execution scenarios passed, including one scenario invoking the configured LLM for extraction and semantic review.
- OCR remained paused; the existing knowledge base and chemical catalog were retained without database expansion.

Comparisons were made against the previously published workflow and archived local implementations. No Git baseline existed at this stage, so line-by-line code diffs cannot be reconstructed.

## Key Changes

| Area | Earlier Implementation | 2.2.1 Implementation |
|---|---|---|
| Workflow sequence | 9 nodes: Upload → Extract → LLM Extraction → Rule Audit → KB Retrieval → LLM Report Generation → Pack Card → Feishu → Output | 10 nodes: Raw-text verification & rule audit followed by scoped semantic review, unified Python adjudication/report/card generation, notification, and delivery receipt verification |
| Knowledge retrieval | Embedded in the main report-generation path | Removed from the main path; existing knowledge base retained |
| LLM responsibilities | Handled both report writing and triage phrasing | Limited to structured extraction and cross-section semantic review of Sections 2, 5, 10, and 14 |
| Final report | Relied on LLM-generated prose | Rendered by deterministic Python templates; free-form LLM reports excluded from official output |
| User-facing outcome | Lacked a unified top-level classification across final outputs | Unified into `PASSED`, `NONCOMPLIANT`, `MANUAL_REVIEW`, and `SYSTEM_ERROR`, keeping legacy detailed statuses for compatibility |
| Severe LLM findings | Needed safeguards against triggering rejections without independent proof | Routed as high-risk leads for manual verification; cannot independently trigger supplier rejection or `@all` alerts |
| Failure handling | Main path lacked unified finalization and complete downstream error handling | Document, extraction, semantic, or finalization failures produce explicit statuses; downstream semantic failures preserve confirmed rule errors |
| Citation guardrails | Earlier code risked untrusted source text polluting the citation allowlist | Allowlist derived strictly from the regulation registry; unregistered citations are masked while preserving finding leads |
| Delivery reliability | Output returned immediately after webhook POST | Checks both HTTP status and Feishu business code; audit verdict and delivery status are stored separately |

## 2.2.1 Main Pipeline

```text
User uploads SDS
  → Document extractor
  → LLM structured extraction
  → Raw-text verification & deterministic rules (/audit)
  → Cross-section semantic review
  → Unified decision & fixed report (/finalize)
  → Validate & parse final result
  → Feishu notification
  → Verify delivery receipt (/verify-delivery)
  → Output report, audit status, and notification status
```

Simplification focused on separation of responsibilities and maintainability. The canvas stays a single sequential chain where all four outcome categories share one notification path—no duplicated four-way branches and no extra services. Existing rules and verification logic were preserved and organized by responsibility across modules.

## Specific Issues Fixed in That Round

- When multiple components appeared on the same line, concentration values could be borrowed by adjacent components. Verification now anchors to each component's position and covers ranges, swapped order, and inequalities.
- When PDF page text concatenated across pages, a section heading could stick to the prior page's body and cause false missing-section errors. Parsing now tolerates joined headings while avoiding mistaking in-body references for section headings.
- Negative statements (such as "does not constitute a conflict" or "no direct conflict found") were previously misclassified as conflicts. Parsing now distinguishes same-clause negation while still testing adversative clauses with genuine conflicts.
- The semantic LLM previously re-evaluated revision dates and data completeness, causing extra false alarms. Semantic scope was tightened so dates, phone numbers, catalog matching, regulations, and section structure remain strictly in the rule layer.
- Free-form LLM reports could contradict the locked verdict. Both the official report and the notification card are now generated from the single finalization decision.
- Feishu responses returning HTTP 200 with a non-zero business code—or malformed bodies like arrays, nulls, or booleans—are no longer treated as delivered, and explicitly return failed or unknown status.

## Design Trade-offs for Simplicity & Reliability

1. Knowledge retrieval was moved out of the main pipeline while preserving the knowledge base for future use.
2. Severe conflicts raised solely by the LLM are routed to manual review first.
3. Automatic retries on the Feishu webhook node were disabled to reduce duplicate alerts on timeouts.
4. All four outcome categories share one output and notification chain instead of maintaining four parallel branches.
5. Legacy endpoints were kept for compatibility while the main workflow standardized on fixed reports.

## Verification Scope

The 11 execution scenarios covered: clean pass, deterministic rule noncompliance, extraction concentration mismatch, semantic failure, semantic failure preserving confirmed rule errors, finalization failure, document extraction failure, LLM extraction failure, delivery failure, delivery-verification failure, and live LLM invocation.

Tests ran using Dify's actual document extractor, workflow engine, HTTP nodes, and code sandbox against a 2-page synthetic Chinese text PDF. Most scenarios injected fixed model outputs or faults to validate control flow. The Feishu node was replaced with mocked receipts or a local failing endpoint—**no test notifications were sent to real Feishu groups**.

These checks do not prove that LLM hallucinations are eliminated, nor do they measure real-world accuracy. False-positive and false-negative rates on real dirty data were not evaluated in this round, neither the catalog nor the regulation registry was re-audited line by line, real Feishu delivery was not verified, and scanned-PDF OCR remained paused.

"""Tests for repo_mgmt.issue_normaliser."""

from __future__ import annotations


from repo_mgmt.issue_normaliser import normalise


class TestNormalise:
    def test_code_fix_finding_classified_correctly(
        self, settings, sample_audit
    ) -> None:
        issues = normalise(sample_audit, "on-brand", "2026-05-05", settings)
        assert len(issues) == 1
        issue = issues[0]
        assert issue["classification"] == "code_fix"
        assert issue["status"] == "pending"
        assert issue["pipeline"] == "on-brand"

    def test_task_id_format(self, settings, sample_audit) -> None:
        issues = normalise(sample_audit, "on-brand", "2026-05-05", settings)
        assert issues[0]["taskId"] == "rms-on-brand-2026-05-05-001"

    def test_empty_audit_returns_empty_list(self, settings) -> None:
        issues = normalise({}, "mobile-ux", "2026-05-05", settings)
        assert issues == []

    def test_mobile_ux_reports_protected_paths_as_skipped(self, settings) -> None:
        audit = {
            "findings": [
                {
                    "title": "Layout issue on blog post",
                    "description": "Font size too small on mobile",
                    "severity": "medium",
                    "confidence": 0.8,
                    "fixClass": "css_fix",
                    "affectedPaths": ["blog/posts/my-post.html"],
                    "evidence": [],
                    "requiredOutcome": "Increase font size",
                    "sourceAudit": "mobile-ux",
                }
            ]
        }
        issues = normalise(audit, "mobile-ux", "2026-05-05", settings)
        assert len(issues) == 1
        assert issues[0]["classification"] == "skipped"
        assert issues[0]["status"] == "skipped_not_actionable"
        assert "protected" in issues[0]["skipReason"]

    def test_mobile_ux_allows_non_protected_paths(self, settings) -> None:
        audit = {
            "findings": [
                {
                    "title": "Viewport meta missing",
                    "description": "No viewport meta tag on contact page",
                    "severity": "high",
                    "confidence": 0.95,
                    "fixClass": "meta_fix",
                    "affectedPaths": ["contact.html"],
                    "evidence": ["No <meta name='viewport'>"],
                    "requiredOutcome": "Add viewport meta tag",
                    "sourceAudit": "mobile-ux",
                }
            ]
        }
        issues = normalise(audit, "mobile-ux", "2026-05-05", settings)
        assert issues[0]["classification"] == "code_fix"

    def test_unknown_fix_class_goes_to_manual_review(self, settings) -> None:
        audit = {
            "findings": [
                {
                    "title": "Something weird",
                    "description": "Some unknown issue type",
                    "severity": "low",
                    "confidence": 0.5,
                    "fixClass": "magic_unicorn_fix",
                    "affectedPaths": ["index.html"],
                    "evidence": [],
                    "requiredOutcome": "Fix it somehow",
                    "sourceAudit": "on-brand",
                }
            ]
        }
        issues = normalise(audit, "on-brand", "2026-05-05", settings)
        assert issues[0]["classification"] == "manual_review"

    def test_future_guidance_fix_class(self, settings) -> None:
        audit = {
            "findings": [
                {
                    "title": "Consider adding FAQ schema",
                    "description": "FAQ schema could improve visibility",
                    "severity": "low",
                    "confidence": 0.6,
                    "fixClass": "future_guidance",
                    "affectedPaths": [],
                    "evidence": [],
                    "requiredOutcome": "Add FAQ schema in future sprint",
                    "sourceAudit": "seo-aeo-geo",
                }
            ]
        }
        issues = normalise(audit, "seo-aeo-geo", "2026-05-05", settings)
        assert issues[0]["classification"] == "future_guidance"

    def test_on_brand_editorial_blog_finding_is_future_guidance(self, settings) -> None:
        audit = {
            "findings": [
                {
                    "title": "Blog post tone improvement",
                    "description": "Rewrite the intro to be more punchy and compelling",
                    "severity": "low",
                    "confidence": 0.7,
                    "fixClass": "html_fix",
                    "affectedPaths": ["blog/posts/example.html"],
                    "evidence": [],
                    "requiredOutcome": "Improve tone and wording",
                    "sourceAudit": "on-brand",
                }
            ]
        }
        issues = normalise(audit, "on-brand", "2026-05-05", settings)
        assert issues[0]["classification"] == "future_guidance"

    def test_multiple_findings_get_sequential_task_ids(self, settings) -> None:
        audit = {
            "findings": [
                {
                    "title": f"Issue {i}",
                    "description": "Missing canonical tag",
                    "severity": "medium",
                    "confidence": 0.8,
                    "fixClass": "html_fix",
                    "affectedPaths": [f"page{i}.html"],
                    "evidence": [],
                    "requiredOutcome": "Add canonical",
                    "sourceAudit": "on-brand",
                }
                for i in range(3)
            ]
        }
        issues = normalise(audit, "on-brand", "2026-05-05", settings)
        task_ids = [i["taskId"] for i in issues]
        assert task_ids == [
            "rms-on-brand-2026-05-05-001",
            "rms-on-brand-2026-05-05-002",
            "rms-on-brand-2026-05-05-003",
        ]

    def test_mobile_ux_enriched_manifest_generates_tasks(self, settings) -> None:
        audit = {
            "latest": {"auditType": "mobile-ux", "issueCount": 1},
            "artefacts": {
                "repository-issue-appendix.json": {
                    "issues": [
                        {
                            "issueId": "MUX-001",
                            "exactUrlOrFilePath": "https://jonathan-harris.online/",
                            "route": "/",
                            "viewport": 320,
                            "check": "hamburgerNavigation",
                            "defectDescription": "hamburgerNavigation failed during rendered mobile execution.",
                            "severity": "P0",
                            "exactRemediation": "Verify `.jh-hamburger` opens and closes cleanly.",
                            "selectorComponentCodeAnchor": ".jh-hamburger",
                            "acceptanceCriteria": "hamburgerNavigation returns PASS for / at 320px.",
                        }
                    ]
                }
            },
        }
        issues = normalise(audit, "mobile-ux", "2026-05-15", settings)
        assert len(issues) == 1
        assert issues[0]["classification"] == "code_fix"
        assert issues[0]["affectedPaths"] == [
            "assets/partials/header.html",
            "assets/css/site.css",
            "assets/js/site-ui.min.js",
        ]
        assert any("governedSource" in e for e in issues[0]["evidence"])
        assert issues[0]["severity"] == "critical"
        assert issues[0]["sourceAudit"] == "mobile-ux:repository-issue-appendix.json"

    def test_on_brand_report_ledger_generates_future_guidance(self, settings) -> None:
        audit = {
            "latest": {"auditType": "on-brand"},
            "artefacts": {
                "report.json": {
                    "confirmedDefectsLedger": [
                        {
                            "issueId": "OB-001",
                            "severity": "high",
                            "confidence": "confirmed",
                            "sourceType": "rss_feed",
                            "issueType": "existing RSS validator finding",
                            "exactEvidence": "Summary contains banned filler.",
                            "whyItIsOffBrand": "The validator identified a rule breach.",
                            "violatedRule": "RSS publication rules.",
                            "rootCauseLevel": "validator",
                            "exactRemediation": "For future RSS output, tighten the prompt or rewrite retry path.",
                        }
                    ]
                }
            },
        }
        issues = normalise(audit, "on-brand", "2026-05-15", settings)
        assert len(issues) == 1
        assert issues[0]["classification"] == "future_guidance"
        assert issues[0]["sourceAudit"] == "on-brand:report.json"
        assert issues[0]["confidence"] == 0.95

    def test_seo_enriched_summary_requires_deterministic_code_fix_shape(self, settings) -> None:
        audit = {
            "latest": {"auditType": "seo-aeo-geo", "issueCount": 1},
            "artefacts": {
                "summary.json": {
                    "findings": [
                        {
                            "title": "Missing canonical tag",
                            "severity": "high",
                            "path": "/bio/",
                            "recommendation": "Add a canonical link to the bio page.",
                            "evidence": ["No canonical link found."],
                        }
                    ]
                }
            },
        }
        issues = normalise(audit, "seo-aeo-geo", "2026-05-15", settings)
        assert len(issues) == 1
        assert issues[0]["classification"] == "manual_review"
        assert issues[0]["fixClass"] == "canonical_fix"
        assert issues[0]["affectedPaths"] == ["bio/index.html"]
        assert any("classification='code_fix'" in e for e in issues[0]["evidence"])

    def test_seo_deterministic_ledger_generates_code_fix_task(self, settings) -> None:
        audit = {
            "latest": {"auditType": "seo-aeo-geo", "issueCount": 1},
            "artefacts": {
                "summary.json": {
                    "deterministicRemediationLedger": {
                        "findings": [
                            {
                                "id": "SEO-001",
                                "classification": "code_fix",
                                "severity": "high",
                                "confidence": 0.9,
                                "affectedPaths": ["bio/index.html"],
                                "allowedFixClass": "canonical_fix",
                                "evidence": ["bio/index.html lacks the canonical href expected by the audit."],
                                "requiredOutcome": "Add the canonical link for the bio page.",
                            }
                        ]
                    }
                }
            },
        }
        issues = normalise(audit, "seo-aeo-geo", "2026-05-15", settings)
        assert len(issues) == 1
        assert issues[0]["classification"] == "code_fix"
        assert issues[0]["allowedFixClass"] == "canonical_fix"
        assert issues[0]["affectedPaths"] == ["bio/index.html"]

    def test_seo_refuses_r2_hosted_podcast_episode_code_fix(self, settings) -> None:
        audit = {
            "latest": {"auditType": "seo-aeo-geo", "issueCount": 1},
            "findings": [
                {
                    "id": "SEO-002",
                    "classification": "code_fix",
                    "severity": "high",
                    "confidence": 0.9,
                    "affectedPaths": ["podcast/episodes/example/index.html"],
                    "allowedFixClass": "meta_fix",
                    "evidence": ["R2-hosted podcast page has a metadata mismatch."],
                    "requiredOutcome": "Update the episode metadata.",
                }
            ],
        }
        issues = normalise(audit, "seo-aeo-geo", "2026-05-15", settings)
        assert len(issues) == 1
        assert issues[0]["classification"] == "manual_review"
        assert any("R2-hosted podcast episode pages" in e for e in issues[0]["evidence"])

    def test_seo_aggregate_summary_without_finding_ledger_generates_manual_review(
        self, settings
    ) -> None:
        audit = {
            "latest": {"auditType": "seo-aeo-geo", "issueCount": 10},
            "artefacts": {
                "summary.json": {
                    "issueCount": 10,
                    "failedUrlCount": 10,
                    "coveragePercent": 94.8,
                    "familyCoverage": [
                        {
                            "pageType": "podcast episode",
                            "analysed": 33,
                            "failed": 10,
                            "lowestScore": 20,
                            "averageScore": 39.5,
                        }
                    ],
                },
                "coverage.json": {"coveragePercent": 94.8},
            },
        }
        issues = normalise(audit, "seo-aeo-geo", "2026-05-15", settings)
        assert len(issues) >= 1
        assert issues[0]["classification"] == "manual_review"
        assert issues[0]["sourceAudit"] == "seo-aeo-geo:summary.json"
        assert issues[0]["affectedPaths"] == []

    def test_on_brand_deduplicates_same_defect_from_report_and_evidence(self, settings) -> None:
        duplicate = {
            "issueId": "OB-001",
            "severity": "high",
            "confidence": "confirmed",
            "sourceType": "rss_feed",
            "issueType": "existing RSS validator finding",
            "exactEvidence": "Summary contains banned filler.",
            "whyItIsOffBrand": "The validator identified a rule breach.",
            "violatedRule": "RSS publication rules.",
            "rootCauseLevel": "validator",
            "exactRemediation": "For future RSS output, tighten the prompt or rewrite retry path.",
        }
        audit = {
            "latest": {"auditType": "on-brand"},
            "artefacts": {
                "report.json": {"confirmedDefectsLedger": [duplicate]},
                "evidence.json": {"confirmedDefectsLedger": [dict(duplicate)]},
            },
        }
        issues = normalise(audit, "on-brand", "2026-05-15", settings)
        assert len(issues) == 1
        assert issues[0]["sourceIssueId"] == "OB-001"



def test_unified_website_master_ledger_can_create_confirmed_code_fix(
    settings, tmp_path
) -> None:
    repo = tmp_path / "website"
    css = repo / "assets" / "css" / "site.css"
    css.parent.mkdir(parents=True)
    css.write_text("body{}", encoding="utf-8")
    settings.rms_website_repo_path = str(repo)
    audit = {
        "council": {
            "masterIssueLedger": [
                {
                    "findingId": "U-001",
                    "title": "Mobile navigation CSS defect",
                    "rootCause": "Shared mobile navigation styles overflow at the tested width.",
                    "severity": "High",
                    "confidence": "Confirmed",
                    "classification": "code_fix",
                    "fixClass": "css_fix",
                    "affectedPaths": ["assets/css/site.css"],
                    "evidence": ["Rendered Stage 3 evidence confirmed the shared CSS defect."],
                    "exactRemediation": "Adjust the shared mobile navigation rule without changing desktop layout.",
                    "sourceFindingIds": ["MUX-001"],
                    "acceptanceCriterion": "The rendered mobile check passes at every required viewport.",
                    "verificationMethod": "Run the mobile UX hard-gate regression.",
                }
            ],
            # Narrative duplicates must not create a second task when the governed ledger exists.
            "topActions": [
                {
                    "actionId": "A-01",
                    "exactChange": "Adjust the same mobile navigation rule.",
                    "confidence": "Confirmed",
                    "affected": ["assets/css/site.css"],
                    "sourceFindingIds": ["MUX-001"],
                }
            ],
        }
    }
    issues = normalise(audit, "website", "2026-07-26", settings)
    assert len(issues) == 1
    issue = issues[0]
    assert issue["classification"] == "code_fix"
    assert issue["allowedFixClass"] == "css_fix"
    assert issue["affectedPaths"] == ["assets/css/site.css"]
    assert issue["sourceIssueId"] == "U-001"


def test_unified_website_does_not_auto_promote_narrative_affected_path(
    settings, tmp_path
) -> None:
    repo = tmp_path / "website"
    css = repo / "assets" / "css" / "site.css"
    css.parent.mkdir(parents=True)
    css.write_text("body{}", encoding="utf-8")
    settings.rms_website_repo_path = str(repo)
    audit = {
        "council": {
            "masterIssueLedger": [
                {
                    "findingId": "U-002",
                    "title": "Possible CSS change",
                    "severity": "High",
                    "confidence": "Confirmed",
                    "classification": "code_fix",
                    "fixClass": "css_fix",
                    "affected": ["assets/css/site.css"],
                    "affectedPaths": [],
                    "evidence": ["The report names the component but not an exact governed file path."],
                    "exactRemediation": "Adjust the rule after source ownership is verified.",
                    "sourceFindingIds": ["MUX-002"],
                }
            ]
        }
    }
    issues = normalise(audit, "website", "2026-07-26", settings)
    assert len(issues) == 1
    assert issues[0]["classification"] == "manual_review"
    assert issues[0]["affectedPaths"] == []


def test_unified_website_requires_explicit_code_fix_classification(
    settings, tmp_path
) -> None:
    repo = tmp_path / "website"
    page = repo / "index.html"
    repo.mkdir(parents=True)
    page.write_text("<html></html>", encoding="utf-8")
    settings.rms_website_repo_path = str(repo)
    audit = {
        "council": {
            "masterIssueLedger": [
                {
                    "findingId": "U-003",
                    "title": "Canonical correction",
                    "severity": "High",
                    "confidence": "Confirmed",
                    "fixClass": "canonical_fix",
                    "affectedPaths": ["index.html"],
                    "evidence": ["Confirmed canonical mismatch in index.html."],
                    "exactRemediation": "Correct the canonical href in index.html.",
                    "sourceFindingIds": ["SEO-003"],
                }
            ]
        }
    }
    issues = normalise(audit, "website", "2026-07-26", settings)
    assert len(issues) == 1
    assert issues[0]["classification"] == "manual_review"


def test_every_governed_website_ledger_row_survives_execution_limits(
    settings, tmp_path
):
    repo = tmp_path / "website"
    page = repo / "index.html"
    repo.mkdir()
    page.write_text("<html></html>", encoding="utf-8")
    settings.rms_website_repo_path = str(repo)
    rows = [
        {
            "findingId": f"ALL-{index}",
            "title": f"Distinct finding {index}",
            "classification": "code_fix" if index < 3 else "manual_review",
            "fixClass": "canonical_fix",
            "affectedPaths": ["index.html"] if index < 3 else [],
            "sourceFindingIds": [f"SEO-{index}"] if index < 3 else [],
            "evidence": ["Confirmed source evidence."],
            "exactRemediation": (
                "Correct the canonical href."
                if index < 3
                else "Review the retained source evidence"
            ),
            "confidence": "Confirmed" if index < 3 else "Needs Verification",
        }
        for index in range(200)
    ]
    settings.rms_website_max_issues_per_run = 1
    result = normalise(
        {"council": {"masterIssueLedger": rows}}, "website", "2026-11-15", settings
    )
    assert len(result) == 200
    assert len({row["taskId"] for row in result}) == 200
    assert [row["classification"] for row in result[:3]] == ["code_fix"] * 3
    assert [row["sourceFindingIds"] for row in result[:3]] == [
        ["SEO-0"],
        ["SEO-1"],
        ["SEO-2"],
    ]

def test_content_future_guidance_is_retained_without_becoming_a_blocked_code_task(settings):
    audit = {"council": {"masterIssueLedger": [{
        "findingId": "C-001", "title": "Test next month packaging",
        "classification": "future_guidance", "fixClass": "content_prompt_fix",
        "confidence": "Confirmed", "affectedPaths": ["services/rss-feed-creator/utils/rss-prompts.js"],
        "sourceFindingIds": ["OB-001"], "exactRemediation": "Compare next month evidence",
        "acceptanceCriterion": "Measured improvement", "verificationMethod": "Compare monthly reports",
    }]}}
    issues = normalise(audit, "content", "2026-11-15", settings)
    assert len(issues) == 1
    assert issues[0]["classification"] == "future_guidance"
    assert issues[0]["status"] == "future_guidance"
    assert issues[0]["allowedFixClass"] == ""
    assert issues[0]["sourceFindingIds"] == ["OB-001"]


def test_mapped_website_header_targets_source_and_checks_regenerated_output(settings, tmp_path):
    repo = tmp_path / "website"
    for name in ("index.html", "assets/js/site-ui.min.js", "assets/partials/header.html"):
        source = repo / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("// test fixture", encoding="utf-8")
    settings.rms_website_repo_path = str(repo)
    common = {
        "confidence": "Confirmed", "classification": "code_fix", "fixClass": "html_fix",
        "affectedPaths": ["index.html"],
        "acceptanceCriterion": "Hamburger navigation returns PASS for '/' at 320px.",
        "verificationMethod": "Confirm execution.json and mandatory-mobile-scorecard.json show PASS.",
    }
    rows = [
        {**common, "findingId": "U-001", "title": "Hamburger navigation failed",
         "rootCause": "Hamburger navigation failed during rendered mobile execution on homepage.",
         "sourceFindingIds": ["MUX-001"], "exactRemediation": "Repair the hamburger on index.html."},
        {**common, "findingId": "U-002", "title": "Missing accessible name on shared header",
         "rootCause": "The shared site header is missing aria-label on the hamburger.",
         "sourceFindingIds": ["MUX-002"], "exactRemediation": "Add the accessible name to the hamburger."},
        {**common, "findingId": "U-003", "title": "Shared mobile navigation mismatch",
         "sourceFindingIds": ["MUX-003"], "exactRemediation": "Investigate and repair mobile navigation."},
        {**common, "findingId": "U-004", "title": "Canonical correction",
         "rootCause": "The canonical metadata targets the wrong URL.",
         "sourceFindingIds": ["SEO-004"], "exactRemediation": "Correct the canonical tag.",
         "acceptanceCriterion": "Homepage canonical targets the expected URL."},
        {**common, "findingId": "U-005", "title": "Overflow in rendered mobile navigation",
         "rootCause": "Rendered mobile execution confirms CSS overflow in the shared header.",
         "sourceFindingIds": ["MUX-005"], "exactRemediation": "Adjust the relevant styles."},
        {**common, "findingId": "U-006", "title": "Hamburger click failure",
         "affectedPaths": ["index.html", "assets/partials/header.html"],
         "sourceFindingIds": ["MUX-006"], "exactRemediation": "Repair the hamburger."},
    ]
    runtime, markup, ambiguous, metadata, styles, mixed = normalise(
        {"council": {"masterIssueLedger": rows}}, "website", "2026-12-08", settings
    )
    assert runtime["affectedPaths"] == ["assets/js/site-ui.min.js"]
    assert runtime["classification"] == "code_fix"
    assert runtime["sourceFindingIds"] == ["MUX-001"]
    assert "after the normal production build" in runtime["verificationMethod"]
    assert "mandatory-mobile-scorecard.json" in runtime["verificationMethod"]
    assert any("index.html" in line for line in runtime["evidence"])
    assert markup["affectedPaths"] == ["assets/partials/header.html"]
    assert markup["classification"] == "code_fix"
    assert all(row["classification"] == "manual_review" for row in (ambiguous, styles, mixed))
    assert metadata["affectedPaths"] == ["index.html"]
    assert metadata["classification"] == "code_fix"


def test_unified_shared_header_preserves_original_protected_content_ownership(settings, tmp_path):
    repo = tmp_path / "website"
    protected = repo / "blog" / "posts" / "example.html"
    protected.parent.mkdir(parents=True)
    protected.write_text("<html></html>", encoding="utf-8")
    shared = repo / "assets" / "js" / "site-ui.min.js"
    shared.parent.mkdir(parents=True)
    shared.write_text("// Shared browser code", encoding="utf-8")
    settings.rms_website_repo_path = str(repo)
    finding = {
        "findingId": "U-007",
        "title": "Hamburger navigation fails",
        "rootCause": "Hamburger interaction failed during rendered mobile execution.",
        "severity": "P0",
        "confidence": "Confirmed",
        "classification": "code_fix",
        "fixClass": "template_fix",
        "affectedPaths": ["blog/posts/example.html"],
        "exactRemediation": "Repair the observed navigation toggle.",
        "sourceFindingIds": ["MUX-007"],
        "acceptanceCriterion": "Menu interaction passes at 320px.",
        "verificationMethod": "Repeat the rendered Mobile UX check.",
    }
    [issue] = normalise({"council": {"masterIssueLedger": [finding]}}, "website", "2026-12-08", settings)
    assert issue["classification"] == "manual_review"
    assert issue["affectedPaths"] == ["blog/posts/example.html"]
    assert not issue["allowedFixClass"]
    assert any("AIMS/R2-owned" in evidence for evidence in issue["evidence"])

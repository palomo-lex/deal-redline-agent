"""Invariant, boundary, and --strict hard-gate tests for deal-redline."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import docx
from lxml import etree

from deal_redline.cli import main as cli_main
from deal_redline.core.anchor import W_NS, find_matches_in_paragraph, iter_all_paragraphs
from deal_redline.core.models import RedlineFinding, ReviewPlan
from deal_redline.core.playbook import default_playbooks_dir, load_playbook
from deal_redline.docx_engine.reader import extract_document_structure
from deal_redline.docx_engine.redliner import apply_review_plan
from deal_redline.review.engine import RegexPreScreener
from deal_redline.review.metrics import compute_surgical_metrics


def _make_finding(
    fid: str,
    rule_id: str,
    action: str,
    para_id: str | None,
    quote: str,
    replacement: str | None = None,
    stance: str = "company",
) -> RedlineFinding:
    return RedlineFinding(
        finding_id=fid,
        rule_id=rule_id,
        rule_title="Invariant Test Rule",
        risk_level="HIGH",
        stance=stance,
        action=action,  # type: ignore[arg-type]
        para_id=para_id,
        quote=quote,
        replacement=replacement,
        comment_summary="Invariant test comment",
        legal_basis="Test basis",
        fallback_clause="Test fallback",
    )


def _write_plan(path: Path, docx_path: Path, findings: list[RedlineFinding], stance: str = "company") -> Path:
    plan = ReviewPlan(
        contract_path=str(docx_path),
        playbook_id="pe_vc_ts_sha",
        stance=stance,
        generated_at="2026-12-25T00:00:00Z",
        findings=findings,
    )
    path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    return path


def test_duplicate_phrase_disambiguation_and_ambiguity_gate(tmp_path: Path, capsys) -> None:
    docx_path = tmp_path / "dup.docx"
    doc = docx.Document()
    doc.add_paragraph(
        "The Company shall indemnify the Company against all losses, and the Company "
        "agrees that liability of the Company shall be capped at one hundred percent."
    )
    doc.save(str(docx_path))

    # Ambiguous bare phrase must fail resolution and be blocked under --strict (rc=2)
    ambig_plan = _write_plan(
        tmp_path / "ambig.json",
        docx_path,
        [_make_finding("F001", "TS-03", "replace", "P001", "the Company", "the Investor")],
    )
    rc_ambig = cli_main(["validate-plan", str(docx_path), "--plan", str(ambig_plan), "--strict"])
    assert rc_ambig == 2
    out_ambig = json.loads(capsys.readouterr().out)
    assert out_ambig["anchor_unresolved"] == 1
    assert any(v["reason"] == "anchor_ambiguous" for v in out_ambig["strict_violations"])

    # Bracketed [[target]] disambiguates to exactly the third occurrence
    disambig_plan = _write_plan(
        tmp_path / "disambig.json",
        docx_path,
        [
            _make_finding(
                "F001",
                "TS-03",
                "replace",
                "P001",
                "and [[the Company]] agrees",
                "the Investor",
            )
        ],
    )
    rc_ok = cli_main(["validate-plan", str(docx_path), "--plan", str(disambig_plan), "--strict"])
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["anchor_resolved"] == 1
    assert out_ok["strict_violations"] == []

    # Verify the actual applied replacement only replaced the targeted occurrence
    out_docx = tmp_path / "dup_redlined.docx"
    res = apply_review_plan(
        docx_path,
        ReviewPlan.model_validate_json(disambig_plan.read_text(encoding="utf-8")),
        output_path=out_docx,
        dry_run=False,
    )
    assert res.verification is not None and res.verification.passed is True
    with zipfile.ZipFile(out_docx, "r") as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
    del_texts = [el.text for el in root.findall(f".//{{{W_NS}}}delText")]
    assert del_texts == ["the Company"]


def test_zero_width_insert_passes_surgical_metrics_and_strict_gate(tmp_path: Path, capsys) -> None:
    docx_path = tmp_path / "insert_only.docx"
    doc = docx.Document()
    doc.add_paragraph(
        "The Investors may exercise redemption rights upon the occurrence of a Material Breach "
        "which remains uncured for thirty (30) business days after written notice."
    )
    doc.save(str(docx_path))

    findings = [
        _make_finding(
            "F001",
            "TS-03",
            "insert",
            "P001",
            "redemption rights [[]]upon",
            "only to the extent legally permissible ",
        )
    ]
    struct = extract_document_structure(docx_path)
    plan = ReviewPlan(
        contract_path=str(docx_path),
        playbook_id="pe_vc_ts_sha",
        stance="company",
        generated_at="2026-12-25T00:00:00Z",
        findings=findings,
    )
    metrics = compute_surgical_metrics(struct, plan)
    assert metrics["surgical_edit_rate"] == 1.0
    assert metrics["per_finding"]["F001"]["coverage"] == 0.0
    assert metrics["per_finding"]["F001"]["mode"] == "surgical_insert"

    plan_path = _write_plan(tmp_path / "ins.json", docx_path, findings)
    rc = cli_main(["validate-plan", str(docx_path), "--plan", str(plan_path), "--strict"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["strict_violations"] == []


def test_table_cell_redline_preserves_para_count_and_anchors(tmp_path: Path) -> None:
    docx_path = tmp_path / "table_inv.docx"
    doc = docx.Document()
    doc.add_paragraph("Key Commercial Terms:")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.rows[0].cells[0].text = "Term"
    tbl.rows[0].cells[1].text = "Provision"
    tbl.rows[1].cells[0].text = "Redemption"
    tbl.rows[1].cells[1].text = (
        "Investor may require redemption at twelve percent (12%) per annum compounded annually "
        "if Qualified IPO does not occur within thirty-six (36) months."
    )
    doc.save(str(docx_path))

    before = extract_document_structure(docx_path)
    plan = ReviewPlan(
        contract_path=str(docx_path),
        playbook_id="pe_vc_ts_sha",
        stance="company",
        generated_at="2026-12-25T00:00:00Z",
        findings=[
            _make_finding(
                "F001",
                "TS-03",
                "replace",
                "T01-R02-C02-P01",
                "twelve percent (12%) per annum compounded annually",
                "eight percent (8%) simple interest per annum",
            )
        ],
    )
    out_docx = tmp_path / "table_inv_redlined.docx"
    res = apply_review_plan(docx_path, plan, output_path=out_docx, dry_run=False)
    assert res.verification is not None and res.verification.passed is True
    assert res.verification.original_paragraph_count == before.paragraph_count
    assert res.verification.output_paragraph_count == before.paragraph_count
    assert res.verification.verified_deletions == 1
    assert res.verification.verified_insertions == 1
    assert res.verification.verified_comments == 1

    # Re-reading the table cell still resolves the unchanged anchor ID
    after = extract_document_structure(out_docx)
    cell_after = next(p for p in after.paragraphs if p.para_id == "T01-R02-C02-P01")
    assert "eight percent (8%) simple interest per annum" in cell_after.text


def test_cjk_english_mixed_punctuation_boundary(tmp_path: Path) -> None:
    docx_path = tmp_path / "mixed_punct.docx"
    doc = docx.Document()
    doc.add_paragraph(
        "“甲方”应在违约后—30日内支付\u00a0‘违约金’（rate: 12% p.a.），并承担全部损失。"
    )
    doc.save(str(docx_path))

    with zipfile.ZipFile(docx_path, "r") as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
    _, p_elem, _ = iter_all_paragraphs(root)[0]

    # Straight ASCII quotes, hyphen, and regular space match smart quotes, em-dash, NBSP
    hits = find_matches_in_paragraph(p_elem, '"甲方"应在违约后-30日内支付 \'违约金\'（rate: 12% p.a.）')
    assert len(hits) == 1
    assert hits[0].matched_text.startswith("“甲方”")
    assert "（rate: 12% p.a.）" in hits[0].matched_text

    # Surgical replacement preserves adjacent Chinese punctuation
    plan = ReviewPlan(
        contract_path=str(docx_path),
        playbook_id="cn_ma_spa",
        stance="seller",
        generated_at="2026-12-25T00:00:00Z",
        findings=[
            _make_finding(
                "F001",
                "MA-02",
                "replace",
                "P001",
                "rate: 12% p.a.",
                "rate: 6% p.a.",
                stance="seller",
            )
        ],
    )
    out_docx = tmp_path / "mixed_punct_redlined.docx"
    res = apply_review_plan(docx_path, plan, output_path=out_docx, dry_run=False)
    assert res.verification is not None and res.verification.passed is True
    after = extract_document_structure(out_docx)
    assert "（rate: 6% p.a.），并承担全部损失。" in after.paragraphs[0].text


def test_safe_harbor_clauses_not_flagged_by_prescreener(tmp_path: Path) -> None:
    pb_dir = default_playbooks_dir()

    # 1. PE/VC TS: 1x non-participating liquidation preference
    ts_docx = tmp_path / "safe_ts.docx"
    doc_ts = docx.Document()
    doc_ts.add_paragraph(
        "The Series B Preferred Shares shall carry a 1x non-participating liquidation preference "
        "without double-dipping upon any Liquidation Event."
    )
    doc_ts.save(str(ts_docx))
    ts_struct = extract_document_structure(ts_docx)
    ts_pb = load_playbook("pe_vc_ts_sha", playbooks_dir=pb_dir)
    ts_plan = RegexPreScreener().review(ts_struct, ts_pb, "company")
    assert not any(f.rule_id == "TS-01" for f in ts_plan.findings)

    # 2. SaaS/DPA: explicit prohibition on AI model training
    dpa_docx = tmp_path / "safe_dpa.docx"
    doc_dpa = docx.Document()
    doc_dpa.add_paragraph(
        "Vendor shall not use Customer Data to train any AI model, machine learning algorithm, "
        "or general-purpose foundation model under any circumstances."
    )
    doc_dpa.save(str(dpa_docx))
    dpa_struct = extract_document_structure(dpa_docx)
    dpa_pb = load_playbook("commercial_saas_dpa", playbooks_dir=pb_dir)
    dpa_plan = RegexPreScreener().review(dpa_struct, dpa_pb, "customer")
    assert not any(f.rule_id == "COM-02" for f in dpa_plan.findings)


def test_validate_plan_strict_blocks_whole_para_high_coverage_and_unresolved(
    tmp_path: Path, capsys
) -> None:
    docx_path = tmp_path / "gate.docx"
    long_para = (
        "If the Company fails to complete a Qualified IPO within thirty-six (36) months from Closing, "
        "Investors may require the Company to redeem all Preferred Shares at twelve percent (12%) "
        "per annum compounded semi-annually plus declared unpaid dividends."
    )
    doc = docx.Document()
    doc.add_paragraph(long_para)
    doc.add_paragraph("Short cap clause is 1 month.")
    doc.save(str(docx_path))

    # Case 1: whole-paragraph override (>= 75% of substantial paragraph) -> rc=2 under --strict, rc=0 without --strict
    override_plan = _write_plan(
        tmp_path / "override.json",
        docx_path,
        [_make_finding("F001", "TS-03", "replace", "P001", long_para, "Generic replacement text.")],
    )
    rc_default = cli_main(["validate-plan", str(docx_path), "--plan", str(override_plan)])
    assert rc_default == 0
    default_out = json.loads(capsys.readouterr().out)
    assert "strict_violations" not in default_out
    assert default_out["whole_para_overrides"] == ["F001"]

    rc_strict = cli_main(["validate-plan", str(docx_path), "--plan", str(override_plan), "--strict"])
    assert rc_strict == 2
    strict_out = json.loads(capsys.readouterr().out)
    assert len(strict_out["strict_violations"]) == 1
    assert strict_out["strict_violations"][0]["finding_id"] == "F001"
    assert strict_out["strict_violations"][0]["rule_id"] == "TS-03"
    assert strict_out["strict_violations"][0]["reason"] == "whole_para_override"
    assert strict_out["strict_violations"][0]["coverage"] == 1.0

    # Case 2: short paragraph (< 60 chars) with coverage >= 0.75 -> still blocked under --strict
    short_high_cov_plan = _write_plan(
        tmp_path / "short_cov.json",
        docx_path,
        [_make_finding("F002", "TS-03", "replace", "P002", "Short cap clause is 1 month.", "Cap is 12 months.")],
    )
    rc_short = cli_main(["validate-plan", str(docx_path), "--plan", str(short_high_cov_plan), "--strict"])
    assert rc_short == 2
    short_out = json.loads(capsys.readouterr().out)
    assert short_out["strict_violations"][0]["reason"] == "quote_coverage_gte_0.75"
    assert short_out["strict_violations"][0]["coverage"] >= 0.75

    # Case 3: unresolved anchor -> rc=2 under --strict, rc=1 without --strict
    unres_plan = _write_plan(
        tmp_path / "unres.json",
        docx_path,
        [_make_finding("F003", "TS-03", "replace", "P001", "nonexistent clause text", "x")],
    )
    rc_unres_default = cli_main(["validate-plan", str(docx_path), "--plan", str(unres_plan)])
    assert rc_unres_default == 1
    capsys.readouterr()

    rc_unres_strict = cli_main(["validate-plan", str(docx_path), "--plan", str(unres_plan), "--strict"])
    assert rc_unres_strict == 2
    unres_out = json.loads(capsys.readouterr().out)
    assert unres_out["strict_violations"][0]["reason"] == "anchor_unresolved"

    # Case 4: surgical edit (< 75% coverage, resolved anchor) -> rc=0 under --strict
    clean_plan = _write_plan(
        tmp_path / "clean.json",
        docx_path,
        [
            _make_finding(
                "F004",
                "TS-03",
                "replace",
                "P001",
                "twelve percent (12%) per annum compounded semi-annually",
                "eight percent (8%) simple interest per annum",
            )
        ],
    )
    rc_clean = cli_main(["validate-plan", str(docx_path), "--plan", str(clean_plan), "--strict"])
    assert rc_clean == 0
    clean_out = json.loads(capsys.readouterr().out)
    assert clean_out["strict_violations"] == []

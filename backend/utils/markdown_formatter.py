def format_markdown_summary(results: list, scanned_count: int, diff_info: dict = None, project_name: str = None) -> str:
    """
    Format the aggregated results into a Markdown summary for GitHub PR comments.
    """
    if not results:
        base_md = f"## 🛡️ Sentinel-Chain Scan Results\n\n✅ Scanned {scanned_count} dependencies. No risks found!"
        if diff_info and (diff_info.get("against_scan_id") or diff_info.get("summary", {}).get("total_previous", 0) > 0):
            res_cnt = diff_info.get("summary", {}).get("resolved_count", 0)
            return base_md + f"\n\n### 📈 Scan History & Trends\n- **History Comparison:** **0 new findings vs. main branch scan** ({res_cnt} resolved)"
        return base_md
        
    critical_count = sum(1 for r in results if r.get("overall_risk") == "CRITICAL")
    high_count = sum(1 for r in results if r.get("overall_risk") == "HIGH")
    medium_count = sum(1 for r in results if r.get("overall_risk") == "MEDIUM")
    low_count = sum(1 for r in results if r.get("overall_risk") == "LOW")
    
    md = [
        "## 🛡️ Sentinel-Chain Scan Results",
        "",
        f"**Dependencies Scanned:** {scanned_count}",
        "",
        "### 📊 Risk Summary",
        f"- 🚨 **CRITICAL**: {critical_count}",
        f"- 🔴 **HIGH**: {high_count}",
        f"- 🟡 **MEDIUM**: {medium_count}",
        f"- 🟢 **LOW/SAFE**: {low_count}",
        ""
    ]

    if diff_info:
        summary = diff_info.get("summary", {})
        new_cnt = summary.get("new_count", len(diff_info.get("new", [])))
        res_cnt = summary.get("resolved_count", len(diff_info.get("resolved", [])))
        unchanged_cnt = summary.get("unchanged_count", len(diff_info.get("unchanged", [])))
        has_baseline = diff_info.get("against_scan_id") is not None or summary.get("total_previous", 0) > 0

        md.extend([
            "### 📈 Scan History & Trends",
            ""
        ])
        if has_baseline:
            md.append(f"- **History Comparison:** **{new_cnt} new findings vs. main branch scan** ({res_cnt} resolved, {unchanged_cnt} unchanged)")
            if new_cnt > 0:
                new_items = diff_info.get("new", [])
                md.append(f"  - ⚠️ **New Issues:** " + ", ".join(f"`{f.get('package_name')}`" for f in new_items[:5]))
            else:
                md.append("  - ✅ No new security or compliance risks introduced!")
        else:
            proj_str = f" for `{project_name}`" if project_name else ""
            md.append(f"- **Baseline scan recorded**{proj_str} ({new_cnt} initial findings).")
        md.append("")

    md.extend([
        "<details open>" if len(results) <= 10 else "<details>",
        "<summary><strong>Detailed Findings</strong></summary>",
        "",
        "| Package | Overall Risk | Issues Found | Reachability |",
        "|---|---|---|---|"
    ])
    
    for r in sorted(results, key=lambda x: {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "SAFE": 4}.get(x.get("overall_risk", "SAFE"), 5)):
        pkg_name = r.get("package_name", "Unknown")
        risk = r.get("overall_risk", "SAFE")
        
        # Determine risk emoji
        risk_emoji = "🟢"
        if risk == "CRITICAL": risk_emoji = "🚨"
        elif risk == "HIGH": risk_emoji = "🔴"
        elif risk == "MEDIUM": risk_emoji = "🟡"
        
        # Gather issues
        issues = []
        if r.get("typosquat"):
            ts = r["typosquat"]
            if ts.get("confidence") == "low" or (ts.get("distance_score") or 0) >= 2:
                issues.append("Typo-squatting (low confidence / review)")
            else:
                issues.append("Typo-squatting")
        if r.get("cves"):
            issues.append(f"{len(r['cves'])} CVE(s)")
        if r.get("sandbox") and r["sandbox"].get("score", 0) > 0:
            issues.append("Suspicious Behavior")
        if r.get("license") and r["license"].get("status") in ["warn", "fail"]:
            issues.append(f"License ({r['license'].get('status')})")
            
        issue_str = ", ".join(issues) if issues else "None"
        
        # Gather reachability
        reachable_cves = [cve for cve in r.get("cves", []) if cve.get("reachability") == "REACHABLE"]
        unknown_cves = [cve for cve in r.get("cves", []) if cve.get("reachability") == "UNKNOWN"]
        unreachable_cves = [cve for cve in r.get("cves", []) if cve.get("reachability") == "UNREACHABLE"]
        if reachable_cves:
            reachability_str = f"REACHABLE ({len(reachable_cves)})"
        elif unknown_cves:
            reasons = {str(c.get("reachability_reason") or "").strip() for c in unknown_cves if c.get("reachability_reason")}
            reason_hint = f" — {next(iter(reasons))}" if reasons else ""
            reachability_str = f"UNKNOWN ({len(unknown_cves)}{reason_hint})"
        elif unreachable_cves:
            reachability_str = f"UNREACHABLE ({len(unreachable_cves)})"
        elif r.get("reachability_status") in ("SKIPPED_NO_VERSION", "UNAVAILABLE", "OFFLINE"):
            reachability_str = f"UNKNOWN ({r.get('reachability_note') or r.get('reachability_status')})"
        else:
            reachability_str = "No CVEs found"
        
        md.append(f"| `{pkg_name}` | {risk_emoji} {risk} | {issue_str} | {reachability_str} |")
        
    md.extend([
        "",
        "</details>",
        ""
    ])
    
    # License Summary
    license_results = [r for r in results if "license" in r]
    if license_results:
        permissive = sum(1 for r in license_results if r["license"].get("category") == "Permissive")
        copyleft = sum(1 for r in license_results if r["license"].get("category") in ["Weak Copyleft", "Strong Copyleft"])
        unknown = sum(1 for r in license_results if r["license"].get("category") in ["Unknown", "Unknown/Proprietary"])
        
        md.extend([
            "### ⚖️ License Compliance Summary",
            f"- **Permissive:** {permissive}",
            f"- **Copyleft:** {copyleft}",
            f"- **Unknown/Proprietary:** {unknown}",
            ""
        ])
        
        violating = [r for r in license_results if r["license"].get("status") in ["fail", "warn"]]
        if violating:
            md.append("**Violations / Warnings:**")
            for v in violating:
                status = "🔴 FAIL" if v["license"].get("status") == "fail" else "🟡 WARN"
                md.append(f"- `{v['package_name']}` ({v['license'].get('spdx_id')}): {status} - {v['license'].get('reason')}")
            md.append("")
    
    # Add LLM narratives if present
    narratives = []
    for r in results:
        if r.get("typosquat") and r["typosquat"].get("narrative"):
            narratives.append(f"**Typosquat ({r['package_name']}):**\n{r['typosquat']['narrative']}\n")
        if r.get("cves"):
            for cve in r["cves"]:
                if cve.get("narrative"):
                    narratives.append(f"**Vulnerability ({r['package_name']} - {cve.get('cve_id')}):**\n{cve['narrative']}\n")
        if r.get("sandbox") and r["sandbox"].get("narrative"):
            narratives.append(f"**Behavior ({r['package_name']}):**\n{r['sandbox']['narrative']}\n")
            
    if narratives:
        md.append("### 🧠 AI Analysis Narratives")
        md.extend(narratives)
        
    return "\n".join(md)

import os
from typing import Any, Callable, Optional

from utils.aggregator import aggregate_risk_scores
from utils.epss import get_epss_score
from utils.license import categorize_license, evaluate_compliance, load_policy, normalize_license
from utils.license.fetcher import get_package_license
from utils.llm_narrative import generate_narrative
from utils.parser import parse_dependencies, resolve_project_dependencies
from utils.reachability import analyze_reachability
from utils.sandbox import run_sandbox_install
from utils.behavior_scoring import analyze_behavior
from utils.scoring import score_dependencies
from utils.vulnerability import lookup_dependencies_advisories


async def run_security_scan_pipeline(
    project_dir: str,
    manifest_path: str,
    top_packages: list[str],
    enable_sandbox: bool = False,
    generate_narratives: bool = True,
    log_fn: Optional[Callable[[str, str], None]] = None,
    on_parsed: Optional[Callable[[dict[str, str], str], None]] = None,
) -> tuple[list[dict[str, Any]], dict[str, str], str, dict[str, Any]]:
    """
    Shared security scan pipeline used by both the HTTP API (/api/full-scan) and CLI.
    Runs:
      1. Dependency & version resolution (lockfile > pinned == > exact > range base > unversioned)
      2. Typosquat scoring across all dependencies
      3. OSV advisory lookup across all dependencies with usable versions + AST reachability
      4. EPSS enrichment, Sandbox (optional), Risk Aggregation, optional AI narratives
      5. SPDX License Compliance evaluation across all dependencies
    Returns:
      (final_results, deps_with_versions, ecosystem, scan_metadata)
    """
    def log(message: str, stage: str) -> None:
        if log_fn:
            log_fn(message, stage)

    ecosystem = "npm" if "package.json" in os.path.basename(manifest_path).lower() else "pypi"
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest_content = f.read()

    dependencies = parse_dependencies(os.path.basename(manifest_path), manifest_content)
    resolved_deps = resolve_project_dependencies(project_dir, manifest_path)
    deps_with_versions: dict[str, str] = {
        pkg: (meta["version"] if meta.get("version") else "unknown")
        for pkg, meta in resolved_deps.items()
    }

    if on_parsed:
        on_parsed(deps_with_versions, ecosystem)

    approx_count = sum(1 for m in resolved_deps.values() if m.get("version_approximate"))
    skipped_count = sum(1 for m in resolved_deps.values() if m.get("version_source") == "none")
    log(
        f"Pipeline dispatched. Manifest parsed: {len(resolved_deps)} dependencies discovered "
        f"({ecosystem}, {approx_count} approximate range versions, {skipped_count} unversioned).",
        "PARSING",
    )

    # 1. Typosquat (Phase 1)
    log(
        f"Engine [TYPOSQUAT]: Computing edit-distance & registry heuristics across {len(dependencies)} packages...",
        "TYPOSQUAT",
    )
    phase1_findings = score_dependencies(dependencies, top_packages, ecosystem=ecosystem)
    log(
        f"Engine [TYPOSQUAT]: Phase complete. Flagged {len(phase1_findings)} candidate packages.",
        "TYPOSQUAT",
    )

    # 2. Live OSV Advisory Lookup & AST Reachability (Phase 2)
    log(
        f"Engine [REACHABILITY]: Querying OSV advisories across {len(resolved_deps) - skipped_count} versioned packages and building AST call graphs...",
        "REACHABILITY",
    )
    osv_findings, osv_meta = await lookup_dependencies_advisories(resolved_deps, ecosystem)

    if osv_meta.get("osv_error"):
        log(f"Engine [REACHABILITY]: {osv_meta['osv_error']}", "REACHABILITY")
    if osv_meta.get("detail_limit_hit"):
        log(
            "Engine [REACHABILITY]: Per-scan OSV detail fetch limit reached; remaining advisories marked UNKNOWN.",
            "REACHABILITY",
        )

    if osv_findings:
        osv_reachability = await analyze_reachability(project_dir, osv_findings)
    else:
        osv_reachability = []

    if phase1_findings:
        typo_reachability = await analyze_reachability(project_dir, phase1_findings)
    else:
        typo_reachability = []

    log(
        f"Engine [REACHABILITY]: Verification complete ({len(osv_reachability)} advisories analyzed, "
        f"{len(typo_reachability)} typosquat candidates traced).",
        "REACHABILITY",
    )

    # 3. Sandbox & Risk Aggregation
    if enable_sandbox:
        log("Engine [SANDBOX]: Executing containerized install telemetry...", "SANDBOX")
    else:
        log(
            "Engine [SANDBOX]: Behavioral sandbox disabled in public demo deployment (bypassed).",
            "SANDBOX",
        )

    typo_by_pkg: dict[str, dict[str, Any]] = {
        f["package_name"]: f for f in typo_reachability if f.get("package_name")
    }
    cves_by_pkg: dict[str, list[dict[str, Any]]] = {}
    for c in osv_reachability:
        pkg = c.get("package_name")
        if pkg:
            cves_by_pkg.setdefault(pkg, []).append(c)

    finding_map: dict[str, dict[str, Any]] = {}

    for pkg_name, pkg_meta in resolved_deps.items():
        typo_finding = typo_by_pkg.get(pkg_name)
        pkg_cves = cves_by_pkg.get(pkg_name, [])

        for cve in pkg_cves:
            cve_id = cve.get("cve_id") or cve.get("id") or ""
            cve["epss_score"] = await get_epss_score(cve_id)

        if typo_finding or pkg_cves:
            if enable_sandbox:
                try:
                    ver_arg = pkg_meta.get("version") or "latest"
                    sandbox_raw = await run_sandbox_install(ecosystem, pkg_name, ver_arg)
                    sandbox_finding = analyze_behavior(sandbox_raw)
                except Exception as se:
                    print(f"Sandbox scan failed for {pkg_name}: {se}")
                    sandbox_finding = {"score": 0, "risk_level": "low", "evidence": []}
            else:
                sandbox_finding = {
                    "score": 0,
                    "risk_level": "low",
                    "evidence": [],
                    "disabled": True,
                    "message": "Sandbox engine is disabled in this public demo deployment.",
                }

            unified = aggregate_risk_scores(pkg_name, typo_finding, pkg_cves, sandbox_finding)

            if generate_narratives:
                if unified.get("typosquat"):
                    unified["typosquat"]["narrative"] = await generate_narrative(
                        pkg_name, "typosquat", unified["typosquat"]
                    )
                if unified.get("cves"):
                    for c in unified["cves"]:
                        c["narrative"] = await generate_narrative(pkg_name, "reachability", c)
                if unified.get("sandbox") and not unified["sandbox"].get("disabled"):
                    unified["sandbox"]["narrative"] = await generate_narrative(
                        pkg_name, "sandbox", unified["sandbox"]
                    )
        else:
            unified = {
                "package_name": pkg_name,
                "risk_level": "low",
                "overall_risk": "LOW",
                "risk_score": 25,
                "typosquat": None,
                "cves": [],
                "sandbox": {
                    "score": 0,
                    "risk_level": "low",
                    "evidence": [],
                    "disabled": not enable_sandbox,
                    "message": (
                        "Sandbox engine is disabled in this public demo deployment."
                        if not enable_sandbox
                        else "No sandbox execution issues flagged."
                    ),
                },
            }

        # Attach version provenance & advisory lookup status
        unified["version"] = pkg_meta.get("version")
        unified["version_source"] = pkg_meta.get("version_source")
        unified["version_approximate"] = bool(pkg_meta.get("version_approximate"))
        unified["version_note"] = pkg_meta.get("note")

        if pkg_cves:
            unified["reachability_status"] = "ADVISORIES_FOUND"
            unified["reachability_note"] = None
        elif pkg_meta.get("version_source") == "none":
            unified["reachability_status"] = "SKIPPED_NO_VERSION"
            unified["reachability_note"] = pkg_meta.get("note") or "No usable version specified; advisory lookup skipped"
        elif osv_meta.get("osv_status") == "offline":
            unified["reachability_status"] = "OFFLINE"
            unified["reachability_note"] = "OSV advisory lookup skipped (SENTINEL_OFFLINE=1)"
        elif osv_meta.get("osv_error"):
            unified["reachability_status"] = "UNAVAILABLE"
            unified["reachability_note"] = osv_meta["osv_error"]
        else:
            unified["reachability_status"] = "CHECKED_NONE_FOUND"
            unified["reachability_note"] = (
                "version approximate" if pkg_meta.get("version_approximate") else None
            )

        finding_map[pkg_name] = unified

    # 4. License Compliance
    log(
        f"Engine [LICENSE]: Evaluating SPDX identifiers and copyleft policy for {len(deps_with_versions)} packages...",
        "LICENSE",
    )
    policy = load_policy(project_dir)

    for pkg_name, version in deps_with_versions.items():
        if pkg_name not in finding_map:
            finding_map[pkg_name] = {
                "package_name": pkg_name,
                "risk_level": "low",
                "overall_risk": "LOW",
                "risk_score": 25,
                "typosquat": None,
                "cves": [],
                "sandbox": None,
            }

        raw_lic = await get_package_license(ecosystem, pkg_name, version)
        spdx_id = normalize_license(raw_lic)
        cat = categorize_license(spdx_id)
        compliance = evaluate_compliance(spdx_id, cat, policy)

        finding_map[pkg_name]["license"] = {
            "raw": raw_lic,
            "spdx_id": spdx_id,
            "category": cat,
            "status": compliance["status"],
            "reason": compliance["reason"],
        }

        if compliance["status"] == "fail":
            finding_map[pkg_name]["overall_risk"] = "CRITICAL"
            finding_map[pkg_name]["risk_level"] = "critical"
            finding_map[pkg_name]["risk_score"] = max(finding_map[pkg_name].get("risk_score", 0), 95)
        elif compliance["status"] == "warn" and finding_map[pkg_name]["overall_risk"] == "LOW":
            finding_map[pkg_name]["overall_risk"] = "MEDIUM"
            finding_map[pkg_name]["risk_level"] = "medium"
            finding_map[pkg_name]["risk_score"] = max(finding_map[pkg_name].get("risk_score", 0), 50)

    final_results = list(finding_map.values())
    scan_meta = {
        "ecosystem": ecosystem,
        "dependencies_count": len(resolved_deps),
        "osv": osv_meta,
    }
    return final_results, deps_with_versions, ecosystem, scan_meta

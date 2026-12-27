import argparse
import asyncio
import json
import sys
import os

# Ensure stdout uses utf-8 encoding for emojis
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

from utils.pipeline import run_security_scan_pipeline
from utils.sbom.generator import generate_cyclonedx, generate_spdx, generate_cyclonedx_vex
from utils.markdown_formatter import format_markdown_summary
from utils.signing import sign_file, verify_file, generate_attestation
from utils.diff import diff_scans
from db.job_store import job_store
import uuid

async def run_cli():
    if len(sys.argv) >= 2 and sys.argv[1] == "verify":
        parser = argparse.ArgumentParser(description="Verify a Sentinel-Chain scan signature")
        parser.add_argument("artifact", help="Path to the artifact (e.g. report.json)")
        parser.add_argument("signature", help="Path to the signature bundle (e.g. report.json.sigstore.json)")
        args = parser.parse_args(sys.argv[2:])
        
        print(f"Verifying {args.artifact} against {args.signature}...")
        success, message = verify_file(args.artifact, args.signature)
        if success:
            print(f"✅ {message}")
            sys.exit(0)
        else:
            print(f"❌ Verification failed: {message}")
            sys.exit(1)

    parser = argparse.ArgumentParser(description="Sentinel-Chain CLI Scanner")
    parser.add_argument("--path", required=True, help="Path to the repository to scan")
    parser.add_argument("--output", help="Path to save JSON output")
    parser.add_argument("--fail-on-severity", default="critical", choices=["none", "low", "medium", "high", "critical"], help="Exit with non-zero code if findings meet or exceed this severity")
    parser.add_argument("--enable-sandbox", action="store_true", help="Enable Phase 3 sandbox scanning (requires Docker)")
    parser.add_argument("--generate-sbom", action="store_true", help="Generate SBOMs (CycloneDX and SPDX) and VEX along with the scan results")
    parser.add_argument("--sign", action="store_true", help="Sign the generated outputs (SBOM, report) using Sigstore and generate a SLSA attestation")
    parser.add_argument("--project-name", default=None, help="Project name for persistent scan history and trend tracking")
    
    args = parser.parse_args()
    
    repo_path = os.path.abspath(args.path)
    if not os.path.isdir(repo_path):
        print(f"Error: Path {repo_path} is not a valid directory.")
        sys.exit(1)
        
    manifest_path = None
    for root, _, files in os.walk(repo_path):
        if "package.json" in files:
            manifest_path = os.path.join(root, "package.json")
            break
        elif "requirements.txt" in files:
            manifest_path = os.path.join(root, "requirements.txt")
            break
            
    if not manifest_path:
        print(f"Error: No package.json or requirements.txt found in {repo_path}")
        sys.exit(1)
        
    # Load Top Packages
    top_packages = []
    top_packages_path = os.path.join(os.path.dirname(__file__), "data", "top_packages.json")
    if os.path.exists(top_packages_path):
        with open(top_packages_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            top_packages = data["packages"] if isinstance(data, dict) and "packages" in data else data

    anthropic_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    aggregated_results, deps_with_versions, ecosystem, _ = await run_security_scan_pipeline(
        project_dir=repo_path,
        manifest_path=manifest_path,
        top_packages=top_packages,
        enable_sandbox=args.enable_sandbox,
        generate_narratives=anthropic_key,
    )
    dependencies = list(deps_with_versions.keys())
        
    # Phase 10: Persistent History & Trend Diff
    diff_info = None
    scan_id = str(uuid.uuid4())
    if args.project_name:
        prev_scan = job_store.get_latest_project_scan(args.project_name)
        diff_info = diff_scans(current=aggregated_results, previous=prev_scan or [])
        # Record scan in job store
        job_store.create_full_scan_job(scan_id, project_name=args.project_name)
        job_store.update_full_scan_job_running(scan_id, deps_with_versions, ecosystem)
        job_store.complete_full_scan_job(scan_id, aggregated_results, deps_with_versions, ecosystem)

    # Generate Output
    md_summary = format_markdown_summary(aggregated_results, len(dependencies), diff_info=diff_info, project_name=args.project_name)
    
    print(md_summary)
    
    if args.project_name and diff_info:
        summary = diff_info.get("summary", {})
        if diff_info.get("against_scan_id") or summary.get("total_previous", 0) > 0:
            print(f"\n📈 History: {summary.get('new_count', 0)} new findings vs. main branch scan ({summary.get('resolved_count', 0)} resolved, {summary.get('unchanged_count', 0)} unchanged)")
        else:
            print(f"\n📈 History: Recorded baseline scan for project '{args.project_name}'.")

    if args.output:
        out_payload = {
            "scan_id": scan_id,
            "project_name": args.project_name,
            "scanned_count": len(dependencies),
            "findings": aggregated_results
        }
        if diff_info:
            out_payload["diff"] = diff_info
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(out_payload, f, indent=2)

    if args.generate_sbom:
        cdx = generate_cyclonedx(ecosystem, deps_with_versions, aggregated_results)
        spdx = generate_spdx(ecosystem, deps_with_versions, aggregated_results)
        vex = generate_cyclonedx_vex(ecosystem, deps_with_versions, aggregated_results)
        
        with open("sbom.cyclonedx.json", "w", encoding="utf-8") as f:
            json.dump(cdx, f, indent=2)
        with open("sbom.spdx.json", "w", encoding="utf-8") as f:
            json.dump(spdx, f, indent=2)
        with open("vex.cyclonedx.json", "w", encoding="utf-8") as f:
            json.dump(vex, f, indent=2)
            
        print("\n📄 Generated SBOM and VEX files in the current directory.")
        
    if args.sign:
        engines = ["typosquat", "reachability"]
        if args.enable_sandbox:
            engines.append("sandbox")
        
        # Generate attestation
        sbom_content = None
        if args.generate_sbom and os.path.exists("sbom.cyclonedx.json"):
            with open("sbom.cyclonedx.json", "r", encoding="utf-8") as f:
                sbom_content = f.read()
                
        report_content = None
        if args.output and os.path.exists(args.output):
            with open(args.output, "r", encoding="utf-8") as f:
                report_content = f.read()
                
        attestation = generate_attestation(repo_path, sbom_content, report_content, engines)
        with open("attestation.json", "w", encoding="utf-8") as f:
            json.dump(attestation, f, indent=2)
        print("\n📄 Generated SLSA provenance attestation (attestation.json).")
        
        # Sign files
        files_to_sign = ["attestation.json"]
        if args.output:
            files_to_sign.append(args.output)
        if args.generate_sbom:
            files_to_sign.extend(["sbom.cyclonedx.json", "sbom.spdx.json"])
            
        print("\n🔐 Signing files with Sigstore...")
        for file in files_to_sign:
            if os.path.exists(file):
                sig_path = sign_file(file)
                print(f"  Signed {file} -> {sig_path}")
            
    # Exit code logic
    risk_levels = {"none": -1, "safe": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
    threshold = risk_levels.get(args.fail_on_severity.lower(), 4)
    
    highest_risk_found = "safe"
    for r in aggregated_results:
        r_risk = r.get("overall_risk", "safe").lower()
        if risk_levels.get(r_risk, 0) > risk_levels.get(highest_risk_found, 0):
            highest_risk_found = r_risk
            
    if risk_levels.get(highest_risk_found, 0) >= threshold and threshold > -1:
        print(f"\n❌ Pipeline failed: found {highest_risk_found.upper()} risk which meets or exceeds threshold {args.fail_on_severity.upper()}.")
        sys.exit(1)
    else:
        print("\n✅ Pipeline passed risk threshold check.")
        sys.exit(0)

if __name__ == "__main__":
    asyncio.run(run_cli())

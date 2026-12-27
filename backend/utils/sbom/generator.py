import uuid
import datetime

def _get_purl(ecosystem: str, pkg_name: str, version: str) -> str:
    # Basic purl generation
    if ecosystem == "npm":
        return f"pkg:npm/{pkg_name}@{version}"
    elif ecosystem == "pypi":
        return f"pkg:pypi/{pkg_name}@{version}"
    return f"pkg:generic/{pkg_name}@{version}"

def generate_cyclonedx(ecosystem: str, deps: dict[str, str], findings: list[dict]) -> dict:
    """
    Generates a CycloneDX 1.5 JSON SBOM enriched with Sentinel-Chain findings.
    """
    # Create a lookup for findings
    findings_map = {f.get("package_name"): f for f in findings}

    components = []
    for pkg_name, version in deps.items():
        finding = findings_map.get(pkg_name)
        
        properties = []
        if finding:
            properties.append({"name": "sentinel-chain:overall_risk", "value": finding.get("overall_risk", "UNKNOWN")})
            
            # Reachability (priority: REACHABLE > UNKNOWN > UNREACHABLE)
            if finding.get("cves"):
                states = {str(c.get("reachability") or "UNKNOWN").upper() for c in finding.get("cves", [])}
                if "REACHABLE" in states:
                    reachability = "REACHABLE"
                elif "UNKNOWN" in states:
                    reachability = "UNKNOWN"
                else:
                    reachability = "UNREACHABLE"
                properties.append({"name": "sentinel-chain:reachability", "value": reachability})
            elif finding.get("reachability_status"):
                properties.append({"name": "sentinel-chain:reachability_status", "value": str(finding["reachability_status"])})
                
            # Typosquat
            if finding.get("typosquat"):
                properties.append({"name": "sentinel-chain:typosquat", "value": "true"})
                
            # Sandbox
            if finding.get("sandbox"):
                risk = finding["sandbox"].get("risk_level", "low")
                properties.append({"name": "sentinel-chain:sandbox_risk", "value": risk})
                
            # License
            if "license" in finding and isinstance(finding["license"], dict):
                lic_info = finding["license"]
                properties.append({"name": "sentinel-chain:license_status", "value": lic_info.get("status", "pass")})
                properties.append({"name": "sentinel-chain:license_category", "value": lic_info.get("category", "Unknown")})

        component = {
            "type": "library",
            "name": pkg_name,
            "version": version,
            "purl": _get_purl(ecosystem, pkg_name, version),
        }
        
        if finding and "license" in finding:
            lic_info = finding["license"]
            if lic_info["spdx_id"] != "UNKNOWN":
                component["licenses"] = [{"license": {"id": lic_info["spdx_id"]}}]
            else:
                component["licenses"] = [{"license": {"name": "UNKNOWN"}}]
        
        if properties:
            component["properties"] = properties
            
        components.append(component)

    sbom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "tools": {
                "components": [
                    {
                        "type": "application",
                        "author": "Sentinel-Chain",
                        "name": "Sentinel-Chain SBOM Generator",
                        "version": "1.0.0"
                    }
                ]
            }
        },
        "components": components
    }
    return sbom

def generate_spdx(ecosystem: str, deps: dict[str, str], findings: list[dict]) -> dict:
    """
    Generates an SPDX 2.3 JSON SBOM.
    """
    packages = []
    
    findings_map = {f.get("package_name"): f for f in findings}
    
    for pkg_name, version in deps.items():
        finding = findings_map.get(pkg_name)
        spdx_id = f"SPDXRef-Package-{pkg_name.replace('@', '').replace('/', '-')}-{version}"
        package = {
            "name": pkg_name,
            "SPDXID": spdx_id,
            "versionInfo": version,
            "downloadLocation": "NOASSERTION",
            "filesAnalyzed": False,
            "licenseConcluded": finding.get("license", {}).get("spdx_id", "NOASSERTION") if finding else "NOASSERTION",
            "licenseDeclared": finding.get("license", {}).get("spdx_id", "NOASSERTION") if finding else "NOASSERTION",
            "copyrightText": "NOASSERTION",
            "externalRefs": [
                {
                    "referenceCategory": "PACKAGE-MANAGER",
                    "referenceType": "purl",
                    "referenceLocator": _get_purl(ecosystem, pkg_name, version)
                }
            ]
        }
        packages.append(package)

    doc_id = f"SPDXRef-DOCUMENT"
    
    sbom = {
        "spdxVersion": "SPDX-2.3",
        "dataLicense": "CC0-1.0",
        "SPDXID": doc_id,
        "name": "Sentinel-Chain-SBOM",
        "documentNamespace": f"http://spdx.org/spdxdocs/sentinel-chain-{uuid.uuid4()}",
        "creationInfo": {
            "creators": [
                "Tool: Sentinel-Chain-1.0.0"
            ],
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        },
        "packages": packages,
        "relationships": [
            {
                "spdxElementId": doc_id,
                "relatedSpdxElement": pkg["SPDXID"],
                "relationshipType": "DESCRIBES"
            } for pkg in packages
        ]
    }
    return sbom

def generate_cyclonedx_vex(ecosystem: str, deps: dict[str, str], findings: list[dict]) -> dict:
    """
    Generates a standalone CycloneDX VEX document.
    """
    vulnerabilities = []
    
    for f in findings:
        pkg_name = f.get("package_name")
        version = deps.get(pkg_name, "unknown")
        bom_ref = _get_purl(ecosystem, pkg_name, version)
        
        for c in f.get("cves", []):
            cve_id = c.get("cve_id") or c.get("id")
            if not cve_id:
                continue

            reachability = str(c.get("reachability") or "UNKNOWN").upper()

            state = "in_triage"
            justification = None
            if reachability == "REACHABLE":
                state = "exploitable"
            elif reachability == "UNREACHABLE":
                state = "not_affected"
                justification = "code_not_reachable"

            analysis = {"state": state}
            if justification:
                analysis["justification"] = justification
            if c.get("reachability_reason"):
                analysis["detail"] = str(c["reachability_reason"])

            vuln = {
                "id": cve_id,
                "affects": [
                    {
                        "ref": bom_ref
                    }
                ],
                "analysis": analysis,
            }
            if c.get("severity"):
                sev_norm = str(c["severity"]).lower()
                if sev_norm == "moderate":
                    sev_norm = "medium"
                if sev_norm in ("critical", "high", "medium", "low", "info", "none"):
                    vuln["ratings"] = [{"severity": sev_norm}]

            vulnerabilities.append(vuln)
            
    vex = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()
        },
        "vulnerabilities": vulnerabilities
    }
    
    return vex

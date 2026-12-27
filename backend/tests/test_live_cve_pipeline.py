import json
import os
import tempfile
import zipfile
import io

import httpx
import pytest
from fastapi.testclient import TestClient

from main import app
from utils.diff import diff_scans, get_finding_fingerprint
from utils.parser import resolve_project_dependencies
from utils.pipeline import run_security_scan_pipeline
from utils.sbom.generator import generate_cyclonedx_vex
from utils.vulnerability import (
    OSV_MAX_VULN_DETAILS_PER_SCAN,
    clear_osv_cache,
    lookup_dependencies_advisories,
)


@pytest.fixture(autouse=True)
def reset_osv_cache():
    clear_osv_cache()
    yield
    clear_osv_cache()


# ==============================================================================
# 1. Dependency Version Resolution Order
# ==============================================================================

def test_npm_version_resolution_precedence():
    with tempfile.TemporaryDirectory() as td:
        pkg_json = os.path.join(td, "package.json")
        with open(pkg_json, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "name": "test-app",
                    "dependencies": {
                        "lodash": "^4.17.0",
                        "express": "4.18.2",
                        "axios": "^0.21.1",
                        "mystery": "*",
                    },
                },
                f,
            )
        # Lockfile overrides range version for lodash
        with open(os.path.join(td, "package-lock.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "lockfileVersion": 3,
                    "packages": {
                        "": {"name": "test-app"},
                        "node_modules/lodash": {"version": "4.17.15"},
                    },
                },
                f,
            )

        resolved = resolve_project_dependencies(td, pkg_json)

        assert resolved["lodash"]["version"] == "4.17.15"
        assert resolved["lodash"]["version_source"] == "lockfile"
        assert resolved["lodash"]["version_approximate"] is False

        assert resolved["express"]["version"] == "4.18.2"
        assert resolved["express"]["version_source"] == "exact"
        assert resolved["express"]["version_approximate"] is False

        assert resolved["axios"]["version"] == "0.21.1"
        assert resolved["axios"]["version_source"] == "range"
        assert resolved["axios"]["version_approximate"] is True
        assert resolved["axios"]["note"] == "version approximate"

        assert resolved["mystery"]["version"] is None
        assert resolved["mystery"]["version_source"] == "none"
        assert "skipped" in (resolved["mystery"]["note"] or "").lower()


def test_pypi_version_resolution_precedence():
    with tempfile.TemporaryDirectory() as td:
        req_txt = os.path.join(td, "requirements.txt")
        with open(req_txt, "w", encoding="utf-8") as f:
            f.write(
                "\n".join(
                    [
                        "requests>=2.20.0",
                        "flask==2.0.1",
                        "urllib3>=1.26.0,<2.0",
                        "unpinned-lib",
                    ]
                )
            )
        with open(os.path.join(td, "poetry.lock"), "w", encoding="utf-8") as f:
            f.write('[[package]]\nname = "requests"\nversion = "2.25.0"\n')

        resolved = resolve_project_dependencies(td, req_txt)

        assert resolved["requests"]["version"] == "2.25.0"
        assert resolved["requests"]["version_source"] == "lockfile"
        assert resolved["requests"]["version_approximate"] is False

        assert resolved["flask"]["version"] == "2.0.1"
        assert resolved["flask"]["version_source"] == "pinned"
        assert resolved["flask"]["version_approximate"] is False

        assert resolved["urllib3"]["version"] == "1.26.0"
        assert resolved["urllib3"]["version_source"] == "range"
        assert resolved["urllib3"]["version_approximate"] is True
        assert resolved["urllib3"]["note"] == "version approximate"

        assert resolved["unpinned-lib"]["version"] is None
        assert resolved["unpinned-lib"]["version_source"] == "none"
        assert "skipped" in (resolved["unpinned-lib"]["note"] or "").lower()


# ==============================================================================
# 2. Mocked OSV: querybatch -> vulns/{id} -> commit -> .patch -> Reachability
# ==============================================================================

def _build_js_project(td: str, pkg_name: str, pkg_ver: str, js_code: str, filename: str = "server.js") -> str:
    pkg_json = os.path.join(td, "package.json")
    with open(pkg_json, "w", encoding="utf-8") as f:
        json.dump({"name": "fixture", "dependencies": {pkg_name: pkg_ver}}, f)
    with open(os.path.join(td, filename), "w", encoding="utf-8") as f:
        f.write(js_code)
    return pkg_json


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixture_mode,expected_reachability",
    [
        ("reachable", "REACHABLE"),
        ("unreachable_dead_fn", "UNREACHABLE"),
    ],
)
async def test_mocked_osv_pipeline_reachable_and_unreachable(
    monkeypatch, fixture_mode, expected_reachability
):
    monkeypatch.delenv("SENTINEL_OFFLINE", raising=False)

    if fixture_mode == "reachable":
        js_code = """
        const safeMod = require('demo-real-pkg');
        const express = require('express');
        const app = express();
        app.get('/run', function(req, res) {
            safeMod.vulnRender(req.query.q);
        });
        """
    else:
        js_code = """
        const safeMod = require('demo-real-pkg');
        const express = require('express');
        const app = express();
        app.get('/health', function(req, res) {
            return 'ok';
        });
        function deadHelper() {
            safeMod.vulnRender('unused');
        }
        """

    class MockClient:
        def __init__(self, **kwargs):
            assert kwargs.get("follow_redirects") is False
            self.timeout = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None):
            assert url == "https://api.osv.dev/v1/querybatch"
            return httpx.Response(
                200,
                json={"results": [{"vulns": [{"id": "GHSA-demo-1111"}]}]},
                request=httpx.Request("POST", url),
            )

        async def get(self, url):
            if url == "https://api.osv.dev/v1/vulns/GHSA-demo-1111":
                return httpx.Response(
                    200,
                    json={
                        "id": "GHSA-demo-1111",
                        "aliases": ["CVE-2099-5555"],
                        "database_specific": {"severity": "HIGH"},
                        "affected": [
                            {
                                "package": {"name": "demo-real-pkg", "ecosystem": "npm"},
                                "ranges": [
                                    {
                                        "type": "SEMVER",
                                        "events": [{"introduced": "0"}, {"fixed": "2.0.0"}],
                                    }
                                ],
                            }
                        ],
                        "references": [
                            {"type": "FIX", "url": "https://github.com/org/demo-real-pkg/commit/deadbeef"},
                        ],
                    },
                    request=httpx.Request("GET", url),
                )
            if url == "https://github.com/org/demo-real-pkg/commit/deadbeef.patch":
                return httpx.Response(
                    200,
                    text="@@ -12,4 +12,6 @@ function vulnRender(input) {\n+  return sanitize(input);\n",
                    request=httpx.Request("GET", url),
                )
            raise AssertionError(f"Unexpected URL requested: {url}")

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    with tempfile.TemporaryDirectory() as td:
        manifest_path = _build_js_project(td, "demo-real-pkg", "1.0.0", js_code)
        results, deps, eco, meta = await run_security_scan_pipeline(
            project_dir=td,
            manifest_path=manifest_path,
            top_packages=["lodash", "express"],
            enable_sandbox=False,
            generate_narratives=False,
        )

        assert eco == "npm"
        assert deps["demo-real-pkg"] == "1.0.0"
        pkg_res = next(r for r in results if r["package_name"] == "demo-real-pkg")
        assert len(pkg_res["cves"]) == 1
        cve = pkg_res["cves"][0]
        assert cve["id"] == "GHSA-demo-1111"
        assert cve["cve_id"] == "CVE-2099-5555"
        assert cve["severity"] == "HIGH"
        assert cve["fixed_version"] == "2.0.0"
        assert cve["reachability"] == expected_reachability

        # Verify VEX reflects reachability
        vex = generate_cyclonedx_vex("npm", deps, results)
        assert len(vex["vulnerabilities"]) == 1
        expected_vex_state = "exploitable" if expected_reachability == "REACHABLE" else "not_affected"
        assert vex["vulnerabilities"][0]["analysis"]["state"] == expected_vex_state
        assert vex["vulnerabilities"][0]["ratings"][0]["severity"] == "high"


@pytest.mark.asyncio
async def test_mocked_osv_missing_references_marks_unknown_and_keeps_advisory(monkeypatch):
    monkeypatch.delenv("SENTINEL_OFFLINE", raising=False)

    class MockClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None):
            return httpx.Response(
                200,
                json={"results": [{"vulns": [{"id": "GHSA-noref-2222"}]}]},
                request=httpx.Request("POST", url),
            )

        async def get(self, url):
            assert url == "https://api.osv.dev/v1/vulns/GHSA-noref-2222"
            return httpx.Response(
                200,
                json={
                    "id": "GHSA-noref-2222",
                    "aliases": ["CVE-2099-6666"],
                    "database_specific": {"severity": "CRITICAL"},
                    "affected": [
                        {
                            "package": {"name": "demo-real-pkg", "ecosystem": "npm"},
                            "ranges": [{"type": "SEMVER", "events": [{"fixed": "3.1.0"}]}],
                        }
                    ],
                    "references": [{"type": "ADVISORY", "url": "https://nvd.nist.gov/vuln/detail/CVE-2099-6666"}],
                },
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    with tempfile.TemporaryDirectory() as td:
        manifest_path = _build_js_project(
            td,
            "demo-real-pkg",
            "1.0.0",
            "const m = require('demo-real-pkg'); m.foo();",
        )
        results, deps, _, _ = await run_security_scan_pipeline(
            project_dir=td,
            manifest_path=manifest_path,
            top_packages=["lodash"],
            generate_narratives=False,
        )

        pkg_res = next(r for r in results if r["package_name"] == "demo-real-pkg")
        assert len(pkg_res["cves"]) == 1
        cve = pkg_res["cves"][0]
        assert cve["reachability"] == "UNKNOWN"
        assert "no fix commit in advisory" in cve["reachability_reason"].lower()
        assert cve["severity"] == "CRITICAL"
        assert cve["fixed_version"] == "3.1.0"
        assert pkg_res["overall_risk"] == "CRITICAL"

        vex = generate_cyclonedx_vex("npm", deps, results)
        assert vex["vulnerabilities"][0]["analysis"]["state"] == "in_triage"


@pytest.mark.asyncio
async def test_mocked_osv_timeout_marks_unknown(monkeypatch):
    monkeypatch.delenv("SENTINEL_OFFLINE", raising=False)

    class MockClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None):
            return httpx.Response(
                200,
                json={"results": [{"vulns": [{"id": "GHSA-timeout-3333"}]}]},
                request=httpx.Request("POST", url),
            )

        async def get(self, url):
            raise httpx.TimeoutException("Timed out talking to api.osv.dev")

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    with tempfile.TemporaryDirectory() as td:
        manifest_path = _build_js_project(
            td,
            "demo-real-pkg",
            "1.0.0",
            "const m = require('demo-real-pkg'); m.foo();",
        )
        results, _, _, _ = await run_security_scan_pipeline(
            project_dir=td,
            manifest_path=manifest_path,
            top_packages=["lodash"],
            generate_narratives=False,
        )

        pkg_res = next(r for r in results if r["package_name"] == "demo-real-pkg")
        assert len(pkg_res["cves"]) == 1
        assert pkg_res["cves"][0]["reachability"] == "UNKNOWN"
        assert "patch data unavailable" in pkg_res["cves"][0]["reachability_reason"].lower()


@pytest.mark.asyncio
async def test_mocked_osv_range_version_marks_unknown_version_approximate(monkeypatch):
    monkeypatch.delenv("SENTINEL_OFFLINE", raising=False)

    class MockClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None):
            return httpx.Response(
                200,
                json={"results": [{"vulns": [{"id": "GHSA-range-4444"}]}]},
                request=httpx.Request("POST", url),
            )

        async def get(self, url):
            return httpx.Response(
                200,
                json={
                    "id": "GHSA-range-4444",
                    "aliases": ["CVE-2099-7777"],
                    "database_specific": {"severity": "MEDIUM"},
                    "references": [{"type": "FIX", "url": "https://github.com/org/pkg/commit/abc1234"}],
                },
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    with tempfile.TemporaryDirectory() as td:
        manifest_path = _build_js_project(td, "demo-real-pkg", "^1.0.0", "const m = require('demo-real-pkg');")
        results, _, _, _ = await run_security_scan_pipeline(
            project_dir=td,
            manifest_path=manifest_path,
            top_packages=["lodash"],
            generate_narratives=False,
        )

        pkg_res = next(r for r in results if r["package_name"] == "demo-real-pkg")
        assert pkg_res["version_approximate"] is True
        assert pkg_res["version_note"] == "version approximate"
        assert pkg_res["cves"][0]["reachability"] == "UNKNOWN"
        assert pkg_res["cves"][0]["reachability_reason"] == "version approximate"


@pytest.mark.asyncio
async def test_mocked_osv_ignores_hostile_urls_and_huge_payloads(monkeypatch):
    monkeypatch.delenv("SENTINEL_OFFLINE", raising=False)

    class MockClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "vulns": [
                                {"id": "../etc/passwd"},  # hostile traversal id must be ignored
                                {"id": "GHSA-hostile-urls"},
                                {"id": "GHSA-huge-payload"},
                            ]
                        }
                    ]
                },
                request=httpx.Request("POST", url),
            )

        async def get(self, url):
            if url.endswith("GHSA-hostile-urls"):
                return httpx.Response(
                    200,
                    json={
                        "id": "GHSA-hostile-urls",
                        "references": [
                            {"type": "FIX", "url": "https://evil.example.com/commit/12345"},
                            {"type": "FIX", "url": "http://github.com/org/repo/commit/12345"},
                            {"type": "FIX", "url": "https://169.254.169.254/latest/meta-data/commit/1"},
                        ],
                        "affected": [
                            {
                                "ranges": [
                                    {
                                        "type": "GIT",
                                        "repo": "https://attacker.tld/repo",
                                        "events": [{"fixed": "abcdef123456"}],
                                    }
                                ]
                            }
                        ],
                    },
                    request=httpx.Request("GET", url),
                )
            if url.endswith("GHSA-huge-payload"):
                huge_body = json.dumps({"id": "GHSA-huge-payload", "details": "A" * (3 * 1024 * 1024)}).encode()
                return httpx.Response(
                    200,
                    content=huge_body,
                    request=httpx.Request("GET", url),
                )
            raise AssertionError(f"Attempted unexpected URL fetch: {url}")

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    resolved = {"demo-pkg": {"package_name": "demo-pkg", "version": "1.0.0", "version_source": "exact", "version_approximate": False}}
    findings, _ = await lookup_dependencies_advisories(resolved, "npm")

    ids = [f["id"] for f in findings]
    assert "../etc/passwd" not in ids
    hostile_finding = next(f for f in findings if f["id"] == "GHSA-hostile-urls")
    assert hostile_finding["patch_commits"] == []

    huge_finding = next(f for f in findings if f["id"] == "GHSA-huge-payload")
    assert "size limit" in huge_finding["advisory_error"].lower()


@pytest.mark.asyncio
async def test_osv_detail_fetch_cap_and_24h_cache(monkeypatch):
    monkeypatch.delenv("SENTINEL_OFFLINE", raising=False)
    detail_calls = []

    class MockClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None):
            vulns = [{"id": f"GHSA-cap-{i:04d}"} for i in range(OSV_MAX_VULN_DETAILS_PER_SCAN + 3)]
            return httpx.Response(200, json={"results": [{"vulns": vulns}]}, request=httpx.Request("POST", url))

        async def get(self, url):
            detail_calls.append(url)
            vid = url.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"id": vid, "references": []}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    resolved = {"big-pkg": {"package_name": "big-pkg", "version": "1.0.0", "version_source": "exact", "version_approximate": False}}
    findings, meta = await lookup_dependencies_advisories(resolved, "npm")

    assert len(detail_calls) == OSV_MAX_VULN_DETAILS_PER_SCAN
    assert meta["detail_limit_hit"] is True
    assert len(findings) == OSV_MAX_VULN_DETAILS_PER_SCAN + 3
    overflow = [f for f in findings if f.get("advisory_error")]
    assert len(overflow) == 3

    # Calling again uses 24h cache for the first 30 and fetches only the remaining 3 uncached ones
    detail_calls.clear()
    findings2, meta2 = await lookup_dependencies_advisories(resolved, "npm")
    assert len(detail_calls) == 3
    assert len(findings2) == OSV_MAX_VULN_DETAILS_PER_SCAN + 3
    assert meta2["detail_limit_hit"] is False


def test_diff_fingerprints_detect_new_cve_on_same_package():
    prev_scan = [
        {"package_name": "lodash", "overall_risk": "HIGH", "cves": [{"cve_id": "CVE-2020-8203", "reachability": "REACHABLE"}]}
    ]
    curr_scan = [
        {
            "package_name": "lodash",
            "overall_risk": "CRITICAL",
            "cves": [
                {"cve_id": "CVE-2020-8203", "reachability": "REACHABLE"},
                {"cve_id": "CVE-2021-23337", "reachability": "REACHABLE"},
            ],
        }
    ]
    assert get_finding_fingerprint(prev_scan[0]) != get_finding_fingerprint(curr_scan[0])
    diff = diff_scans(current=curr_scan, previous=prev_scan)
    assert diff["summary"]["new_count"] == 1


def test_api_full_scan_no_version_skipped_with_note():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("package.json", json.dumps({"name": "noversion-demo", "dependencies": {"express": "*"}}))
        zf.writestr("index.js", "const e = require('express');")
    buf.seek(0)

    client = TestClient(app)
    res = client.post(
        "/api/full-scan",
        files={"file": ("repo.zip", buf, "application/zip")},
        headers={"X-Visitor-Id": "11111111-1111-4111-8111-111111111111"},
    )
    assert res.status_code == 200
    job_id = res.json()["job_id"]
    status = client.get(f"/api/full-scan/{job_id}").json()
    assert status["status"] == "completed"
    express_item = next(r for r in status["result"] if r["package_name"] == "express")
    assert express_item["reachability_status"] == "SKIPPED_NO_VERSION"
    assert "skipped" in express_item["reachability_note"].lower()


# ==============================================================================
# 3. Opt-in Live Network Test (skipped unless pytest -m network)
# ==============================================================================

@pytest.mark.network
@pytest.mark.asyncio
async def test_live_osv_lodash_4_17_15_real_pipeline(monkeypatch):
    monkeypatch.delenv("SENTINEL_OFFLINE", raising=False)
    js_code = """
    const _ = require('lodash');
    const express = require('express');
    const app = express();
    app.get('/render', function(req, res) {
        return _.template('hello <%= name %>')({ name: req.query.name });
    });
    """
    with tempfile.TemporaryDirectory() as td:
        manifest_path = _build_js_project(td, "lodash", "4.17.15", js_code)
        results, _, eco, meta = await run_security_scan_pipeline(
            project_dir=td,
            manifest_path=manifest_path,
            top_packages=["lodash", "express"],
            enable_sandbox=False,
            generate_narratives=False,
        )
        assert eco == "npm"
        assert meta["osv"]["osv_status"] == "ok"
        lodash_res = next(r for r in results if r["package_name"] == "lodash")
        assert len(lodash_res["cves"]) > 0
        # Real advisories have IDs, and at least one should have a reachability state computed
        states = {c.get("reachability") for c in lodash_res["cves"]}
        assert states.issubset({"REACHABLE", "UNREACHABLE", "UNKNOWN"})

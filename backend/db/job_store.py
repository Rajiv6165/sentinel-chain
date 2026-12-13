import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .session import is_db_enabled, db_context
from .models import Project, Scan, Finding, Artifact, utc_now
from utils.diff import calculate_scan_risk_score, get_finding_fingerprint
from utils.sbom.generator import generate_cyclonedx, generate_spdx, generate_cyclonedx_vex
from utils.validators import validate_project_name


def _parse_iso_dt(val: Optional[str]) -> Optional[datetime]:
    if not val or not isinstance(val, str):
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


class JobStore:
    def __init__(self):
        # In-memory stores used when DATABASE_URL is not configured
        self._in_memory_sandbox = {}
        self._in_memory_full = {}
        self._in_memory_artifacts = {}  # {job_id: {type: content}}
        self._in_memory_projects = {}   # {(visitor_id or "", name): project_dict}
        self._scan_logs = {}

    # ==========================
    # Project Operations
    # ==========================
    def get_or_create_project(
        self,
        project_name: str,
        description: Optional[str] = None,
        visitor_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        cleaned_name = validate_project_name(project_name)
        if not cleaned_name:
            return None

        if not is_db_enabled():
            key = (visitor_id or "", cleaned_name)
            if key not in self._in_memory_projects:
                now_iso = datetime.now(timezone.utc).isoformat()
                self._in_memory_projects[key] = {
                    "id": str(uuid.uuid4()),
                    "visitor_id": visitor_id,
                    "name": cleaned_name,
                    "description": description,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "scan_count": 0,
                    "latest_scan": None
                }
            return self._in_memory_projects[key]

        with db_context() as session:
            project = session.query(Project).filter(
                Project.name == cleaned_name,
                Project.visitor_id == visitor_id
            ).first()
            if not project:
                project = Project(
                    name=cleaned_name,
                    description=description,
                    visitor_id=visitor_id
                )
                session.add(project)
                session.commit()
                session.refresh(project)
            return project.to_dict()

    def get_project_by_id_or_name(
        self,
        id_or_name: str,
        visitor_id: Optional[str] = None,
        scoped: bool = False
    ) -> Optional[Dict[str, Any]]:
        if not id_or_name:
            return None
        if scoped and not visitor_id:
            return None

        if not is_db_enabled():
            for p in self._in_memory_projects.values():
                if scoped and p.get("visitor_id") != visitor_id:
                    continue
                if not scoped and visitor_id is not None and p.get("visitor_id") != visitor_id:
                    continue
                if p["id"] == id_or_name or p["name"] == id_or_name:
                    return p
            return None

        with db_context() as session:
            query = session.query(Project).filter(
                (Project.id == id_or_name) | (Project.name == id_or_name)
            )
            if scoped or visitor_id is not None:
                query = query.filter(Project.visitor_id == visitor_id)
            project = query.first()
            if not project:
                return None
            return project.to_dict()

    def list_projects(self, visitor_id: Optional[str] = None, scoped: bool = False) -> List[Dict[str, Any]]:
        if scoped and not visitor_id:
            return []

        if not is_db_enabled():
            items = list(self._in_memory_projects.values())
            if scoped or visitor_id is not None:
                items = [p for p in items if p.get("visitor_id") == visitor_id]
            return sorted(items, key=lambda x: x.get("updated_at") or "", reverse=True)

        with db_context() as session:
            query = session.query(Project)
            if scoped or visitor_id is not None:
                query = query.filter(Project.visitor_id == visitor_id)
            projects = query.order_by(Project.updated_at.desc()).all()
            return [p.to_dict() for p in projects]

    def list_project_scans(
        self,
        project_id_or_name: str,
        visitor_id: Optional[str] = None,
        scoped: bool = False
    ) -> List[Dict[str, Any]]:
        if scoped and not visitor_id:
            return []

        if not is_db_enabled():
            res = []
            for job in self._in_memory_full.values():
                if (scoped or visitor_id is not None) and job.get("visitor_id") != visitor_id:
                    continue
                if job.get("project_name") == project_id_or_name or job.get("project_id") == project_id_or_name:
                    res.append({
                        "id": job.get("id"),
                        "visitor_id": job.get("visitor_id"),
                        "project_id": job.get("project_id"),
                        "scan_type": "full",
                        "status": job.get("status"),
                        "ecosystem": job.get("ecosystem"),
                        "scanned_count": len(job.get("dependencies", {})),
                        "overall_risk": job.get("overall_risk", "SAFE"),
                        "risk_score": job.get("risk_score", 0.0),
                        "created_at": job.get("created_at"),
                        "completed_at": job.get("completed_at")
                    })
            return sorted(res, key=lambda x: x.get("created_at") or "", reverse=True)

        with db_context() as session:
            proj_query = session.query(Project).filter(
                (Project.id == project_id_or_name) | (Project.name == project_id_or_name)
            )
            if scoped or visitor_id is not None:
                proj_query = proj_query.filter(Project.visitor_id == visitor_id)
            project = proj_query.first()
            if not project:
                return []

            scan_query = session.query(Scan).filter(Scan.project_id == project.id)
            if scoped or visitor_id is not None:
                scan_query = scan_query.filter(Scan.visitor_id == visitor_id)
            scans = scan_query.order_by(Scan.created_at.desc()).all()
            return [s.to_summary_dict() for s in scans]

    def get_latest_project_scan(
        self,
        project_id_or_name: str,
        exclude_scan_id: Optional[str] = None,
        visitor_id: Optional[str] = None,
        scoped: bool = False
    ) -> Optional[Dict[str, Any]]:
        scans = self.list_project_scans(project_id_or_name, visitor_id=visitor_id, scoped=scoped)
        for s in scans:
            if s.get("status") == "completed":
                if not exclude_scan_id or s.get("id") != exclude_scan_id:
                    return self.get_full_scan_job(s["id"])
        return None

    # ==========================
    # Sandbox Scan Operations
    # ==========================
    def create_sandbox_job(
        self,
        job_id: str,
        ecosystem: str,
        package_name: str,
        version: Optional[str],
        visitor_id: Optional[str] = None
    ) -> dict:
        job_data = {
            "id": job_id,
            "visitor_id": visitor_id,
            "status": "pending",
            "package": package_name,
            "version": version,
            "ecosystem": ecosystem,
            "created_at": datetime.now(timezone.utc).isoformat()
        }

        if not is_db_enabled():
            self._in_memory_sandbox[job_id] = job_data
            return job_data

        with db_context() as session:
            scan = Scan(
                id=job_id,
                visitor_id=visitor_id,
                scan_type="sandbox",
                status="pending",
                ecosystem=ecosystem,
                target_name=package_name,
                version=version
            )
            session.add(scan)
        return job_data

    def update_sandbox_job_running(self, job_id: str):
        if not is_db_enabled():
            if job_id in self._in_memory_sandbox:
                self._in_memory_sandbox[job_id]["status"] = "running"
            return

        with db_context() as session:
            scan = session.query(Scan).filter(Scan.id == job_id).first()
            if scan:
                scan.status = "running"

    def complete_sandbox_job(self, job_id: str, result: dict, raw: dict):
        if not is_db_enabled():
            if job_id in self._in_memory_sandbox:
                self._in_memory_sandbox[job_id]["status"] = "completed"
                self._in_memory_sandbox[job_id]["result"] = result
                self._in_memory_sandbox[job_id]["raw"] = raw
                self._in_memory_sandbox[job_id]["completed_at"] = datetime.now(timezone.utc).isoformat()
            return

        with db_context() as session:
            scan = session.query(Scan).filter(Scan.id == job_id).first()
            if scan:
                scan.status = "completed"
                scan.result_summary = {"result": result, "raw": raw}
                scan.completed_at = utc_now()
                score = result.get("score", 0) if isinstance(result, dict) else 0
                scan.risk_score = float(score)
                scan.overall_risk = result.get("risk_level", "low").upper() if isinstance(result, dict) else "LOW"

    def fail_sandbox_job(self, job_id: str, error: str):
        if not is_db_enabled():
            if job_id in self._in_memory_sandbox:
                self._in_memory_sandbox[job_id]["status"] = "failed"
                self._in_memory_sandbox[job_id]["error"] = str(error)
            return

        with db_context() as session:
            scan = session.query(Scan).filter(Scan.id == job_id).first()
            if scan:
                scan.status = "failed"
                scan.error = str(error)
                scan.completed_at = utc_now()

    def get_sandbox_job(self, job_id: str) -> Optional[dict]:
        if not is_db_enabled():
            return self._in_memory_sandbox.get(job_id)

        with db_context() as session:
            scan = session.query(Scan).filter(Scan.id == job_id).first()
            if not scan:
                return None
            res_summary = scan.result_summary or {}
            return {
                "id": scan.id,
                "visitor_id": scan.visitor_id,
                "status": scan.status,
                "package": scan.target_name,
                "version": scan.version,
                "ecosystem": scan.ecosystem,
                "result": res_summary.get("result"),
                "raw": res_summary.get("raw"),
                "error": scan.error,
                "created_at": scan.created_at.isoformat() if scan.created_at else None,
                "completed_at": scan.completed_at.isoformat() if scan.completed_at else None
            }

    # ==========================
    # Full Scan Operations
    # ==========================
    def create_full_scan_job(
        self,
        job_id: str,
        project_name: Optional[str] = None,
        visitor_id: Optional[str] = None
    ) -> dict:
        cleaned_project = validate_project_name(project_name)
        now_iso = datetime.now(timezone.utc).isoformat()
        job_data = {
            "id": job_id,
            "visitor_id": visitor_id,
            "status": "pending",
            "project_name": cleaned_project,
            "project_id": None,
            "created_at": now_iso,
            "logs": [],
            "stage": "PENDING"
        }

        if not is_db_enabled():
            if cleaned_project:
                proj = self.get_or_create_project(cleaned_project, visitor_id=visitor_id)
                if proj:
                    job_data["project_id"] = proj["id"]
            self._in_memory_full[job_id] = job_data
            return job_data

        with db_context() as session:
            project_id = None
            if cleaned_project:
                p = session.query(Project).filter(
                    Project.name == cleaned_project,
                    Project.visitor_id == visitor_id
                ).first()
                if not p:
                    p = Project(name=cleaned_project, visitor_id=visitor_id)
                    session.add(p)
                    session.commit()
                    session.refresh(p)
                project_id = p.id
                job_data["project_id"] = project_id

            scan = Scan(
                id=job_id,
                visitor_id=visitor_id,
                project_id=project_id,
                scan_type="full",
                status="pending"
            )
            session.add(scan)
        return job_data

    def update_full_scan_job_running(self, job_id: str, dependencies: dict, ecosystem: str):
        if not is_db_enabled():
            if job_id in self._in_memory_full:
                self._in_memory_full[job_id]["status"] = "running"
                self._in_memory_full[job_id]["dependencies"] = dependencies
                self._in_memory_full[job_id]["ecosystem"] = ecosystem
            return

        with db_context() as session:
            scan = session.query(Scan).filter(Scan.id == job_id).first()
            if scan:
                scan.status = "running"
                scan.dependencies = dependencies
                scan.ecosystem = ecosystem
                scan.scanned_count = len(dependencies)

    def append_full_scan_log(self, job_id: str, line: str, stage: Optional[str] = None):
        now_ts = datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3]
        formatted = f"[{now_ts}] {line}"
        if not is_db_enabled():
            if job_id in self._in_memory_full:
                if "logs" not in self._in_memory_full[job_id]:
                    self._in_memory_full[job_id]["logs"] = []
                self._in_memory_full[job_id]["logs"].append(formatted)
                if stage:
                    self._in_memory_full[job_id]["stage"] = stage
            return

        with db_context() as session:
            if not hasattr(self, "_scan_logs"):
                self._scan_logs = {}
            if job_id not in self._scan_logs:
                self._scan_logs[job_id] = []
            self._scan_logs[job_id].append(formatted)

    def complete_full_scan_job(
        self,
        job_id: str,
        results: list,
        dependencies: dict,
        ecosystem: str
    ):
        risk_score, overall_risk = calculate_scan_risk_score(results)
        now_iso = datetime.now(timezone.utc).isoformat()

        if not is_db_enabled():
            if job_id in self._in_memory_full:
                job = self._in_memory_full[job_id]
                job["status"] = "completed"
                job["result"] = results
                job["dependencies"] = dependencies
                job["ecosystem"] = ecosystem
                job["overall_risk"] = overall_risk
                job["risk_score"] = risk_score
                job["completed_at"] = now_iso

                # Update in-memory project summary scoped to (visitor_id, project_name)
                proj_name = job.get("project_name")
                vis_id = job.get("visitor_id")
                proj_key = (vis_id or "", proj_name) if proj_name else None
                if proj_key and proj_key in self._in_memory_projects:
                    proj = self._in_memory_projects[proj_key]
                    proj["scan_count"] += 1
                    proj["updated_at"] = now_iso
                    proj["latest_scan"] = {
                        "id": job_id,
                        "overall_risk": overall_risk,
                        "risk_score": risk_score,
                        "scanned_count": len(dependencies),
                        "created_at": job.get("created_at"),
                        "completed_at": now_iso
                    }
            return

        with db_context() as session:
            scan = session.query(Scan).filter(Scan.id == job_id).first()
            if not scan:
                return

            scan.status = "completed"
            scan.result_summary = results
            scan.dependencies = dependencies
            scan.ecosystem = ecosystem
            scan.scanned_count = len(dependencies)
            scan.overall_risk = overall_risk
            scan.risk_score = risk_score
            scan.completed_at = utc_now()

            # Touch project updated_at
            if scan.project:
                scan.project.updated_at = utc_now()

            # Save individual Findings
            for r in results:
                f_obj = Finding(
                    scan_id=scan.id,
                    package_name=r.get("package_name", "unknown"),
                    version=dependencies.get(r.get("package_name")),
                    overall_risk=r.get("overall_risk", "SAFE"),
                    risk_level=r.get("risk_level", "safe"),
                    finding_type="package",
                    typosquat=r.get("typosquat"),
                    cves=r.get("cves"),
                    sandbox=r.get("sandbox"),
                    license=r.get("license"),
                    fingerprint=get_finding_fingerprint(r)
                )
                session.add(f_obj)

            # Generate and persist SBOM artifacts
            try:
                cdx = generate_cyclonedx(ecosystem, dependencies, results)
                spdx = generate_spdx(ecosystem, dependencies, results)
                vex = generate_cyclonedx_vex(ecosystem, dependencies, results)

                session.add(Artifact(scan_id=scan.id, artifact_type="cyclonedx", format="json", content=cdx))
                session.add(Artifact(scan_id=scan.id, artifact_type="spdx", format="json", content=spdx))
                session.add(Artifact(scan_id=scan.id, artifact_type="vex", format="json", content=vex))
            except Exception as ae:
                print(f"Warning: Failed to auto-generate artifacts in complete_full_scan_job: {ae}")

    def fail_full_scan_job(self, job_id: str, error: str):
        if not is_db_enabled():
            if job_id in self._in_memory_full:
                self._in_memory_full[job_id]["status"] = "failed"
                self._in_memory_full[job_id]["error"] = str(error)
            return

        with db_context() as session:
            scan = session.query(Scan).filter(Scan.id == job_id).first()
            if scan:
                scan.status = "failed"
                scan.error = str(error)
                scan.completed_at = utc_now()

    def get_full_scan_job(self, job_id: str) -> Optional[dict]:
        if not is_db_enabled():
            return self._in_memory_full.get(job_id)

        with db_context() as session:
            scan = session.query(Scan).filter(Scan.id == job_id).first()
            if not scan:
                return None
            data = scan.to_dict()
            if hasattr(self, "_scan_logs") and job_id in self._scan_logs:
                data["logs"] = self._scan_logs[job_id]
            return data

    # ==========================
    # Artifact Operations
    # ==========================
    def get_artifact(self, job_id: str, artifact_type: str) -> Optional[dict]:
        if not is_db_enabled():
            if job_id in self._in_memory_artifacts and artifact_type in self._in_memory_artifacts[job_id]:
                entry = self._in_memory_artifacts[job_id][artifact_type]
                return entry.get("content") if isinstance(entry, dict) and "content" in entry else entry
            return None

        with db_context() as session:
            art = session.query(Artifact).filter(
                Artifact.scan_id == job_id,
                Artifact.artifact_type == artifact_type
            ).first()
            if art:
                return art.content
            return None

    def save_artifact(self, job_id: str, artifact_type: str, content: dict, signature: Optional[dict] = None):
        if not is_db_enabled():
            if job_id not in self._in_memory_artifacts:
                self._in_memory_artifacts[job_id] = {}
            self._in_memory_artifacts[job_id][artifact_type] = {
                "content": content,
                "signature": signature,
                "created_at": datetime.now(timezone.utc).isoformat()
            }
            return

        with db_context() as session:
            art = session.query(Artifact).filter(
                Artifact.scan_id == job_id,
                Artifact.artifact_type == artifact_type
            ).first()
            if art:
                art.content = content
                if signature is not None:
                    art.signature = signature
            else:
                art = Artifact(
                    scan_id=job_id,
                    artifact_type=artifact_type,
                    format="json",
                    content=content,
                    signature=signature
                )
                session.add(art)

    def get_attestation_artifact(self, job_id: str) -> Optional[dict]:
        if not is_db_enabled():
            if job_id in self._in_memory_artifacts and "attestation" in self._in_memory_artifacts[job_id]:
                entry = self._in_memory_artifacts[job_id]["attestation"]
                resp = {"attestation": entry.get("content")}
                if entry.get("signature"):
                    resp["signature"] = entry["signature"]
                return resp
            return None

        with db_context() as session:
            art = session.query(Artifact).filter(
                Artifact.scan_id == job_id,
                Artifact.artifact_type == "attestation"
            ).first()
            if art:
                return {
                    "attestation": art.content,
                    "signature": art.signature
                }
            return None

    # ==========================
    # Retention Purge (Public Demo)
    # ==========================
    def purge_old_scans_and_artifacts(self, retention_days: int = 7) -> Dict[str, int]:
        """
        Deletes scans and artifacts older than `retention_days` days.
        Safe on both PostgreSQL and SQLite (cleans up dependent findings/artifacts explicitly).
        """
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        deleted_scans = 0
        deleted_artifacts = 0

        if not is_db_enabled():
            expired_full_ids = []
            for jid, job in list(self._in_memory_full.items()):
                dt = _parse_iso_dt(job.get("created_at"))
                if dt and dt < cutoff:
                    expired_full_ids.append(jid)

            for jid in expired_full_ids:
                self._in_memory_full.pop(jid, None)
                self._scan_logs.pop(jid, None)
                arts = self._in_memory_artifacts.pop(jid, None)
                if arts:
                    deleted_artifacts += len(arts)
                deleted_scans += 1

            expired_sb_ids = []
            for jid, job in list(self._in_memory_sandbox.items()):
                dt = _parse_iso_dt(job.get("created_at"))
                if dt and dt < cutoff:
                    expired_sb_ids.append(jid)

            for jid in expired_sb_ids:
                self._in_memory_sandbox.pop(jid, None)
                deleted_scans += 1

            # Also prune any standalone expired in-memory artifacts
            for jid, art_map in list(self._in_memory_artifacts.items()):
                for atype, entry in list(art_map.items()):
                    if isinstance(entry, dict):
                        adt = _parse_iso_dt(entry.get("created_at"))
                        if adt and adt < cutoff:
                            art_map.pop(atype, None)
                            deleted_artifacts += 1
                if not art_map:
                    self._in_memory_artifacts.pop(jid, None)

            return {"deleted_scans": deleted_scans, "deleted_artifacts": deleted_artifacts}

        with db_context() as session:
            # 1. Delete artifacts explicitly older than cutoff
            expired_art_count = session.query(Artifact).filter(Artifact.created_at < cutoff).delete(synchronize_session=False)
            deleted_artifacts += expired_art_count

            # 2. Find expired scans and remove dependent rows + scans
            old_scan_rows = session.query(Scan.id).filter(Scan.created_at < cutoff).all()
            old_scan_ids = [r[0] for r in old_scan_rows]
            if old_scan_ids:
                rem_art_count = session.query(Artifact).filter(Artifact.scan_id.in_(old_scan_ids)).delete(synchronize_session=False)
                deleted_artifacts += rem_art_count
                session.query(Finding).filter(Finding.scan_id.in_(old_scan_ids)).delete(synchronize_session=False)
                deleted_scans = session.query(Scan).filter(Scan.id.in_(old_scan_ids)).delete(synchronize_session=False)

        return {"deleted_scans": deleted_scans, "deleted_artifacts": deleted_artifacts}


# Global singleton instance
job_store = JobStore()

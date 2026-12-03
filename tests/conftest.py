import pytest

from mysql_ai.models import ConnectionProfile, Settings


@pytest.fixture
def attachment_query():
    sql = """SELECT
    p.crm_code, p.init_time, o.id AS outcome_id, f.id AS relation_id, a.id AS attachment_id,
    CASE WHEN a.oss_name IS NOT NULL AND LENGTH(TRIM(a.oss_name)) > 0
         AND LOWER(a.name) REGEXP :supported THEN 1 ELSE 0 END AS valid_attachment
FROM pm_project_info p
JOIN pm_project_outcome o ON o.project_id = p.id
LEFT JOIN pm_outcome_file f ON f.outcome_id = o.id
LEFT JOIN pub_info_file a ON a.id = f.file_id
WHERE p.init_time >= :start AND p.init_time < :end
  AND o.status = :approved AND o.examine_state = :pending
  AND (o.is_ignore = :zero OR o.is_ignore IS NULL)
  AND ((o.node = :progress AND o.material_id = :progressMat)
    OR (o.node = :accept AND o.material_id IN (:acceptMat, :settleMat)))
ORDER BY p.init_time DESC, p.crm_code, o.id, f.id"""
    params = {
        "start": "2025-12-31 16:00:00",
        "end": "2026-12-31 16:00:00",
        "approved": 2,
        "pending": 3,
        "zero": 0,
        "progress": 23,
        "progressMat": 99,
        "accept": 32,
        "acceptMat": 63,
        "settleMat": 64,
        "supported": "[.](pdf|doc|docx|xls|xlsx|png|jpg|jpeg|zip)$",
    }
    return sql, params


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("MYSQL_AI_HOME", str(tmp_path / "data"))
    return Settings(
        connections={
            "dev": ConnectionProfile(
                host="127.0.0.1",
                user="reader",
                databases=["shop"],
                credential_id="test",
                password_env="MYSQL_AI_TEST_PASSWORD",
                tls="disabled",
            )
        }
    )

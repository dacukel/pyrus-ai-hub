"""GATE D, раздел 4: детерминированная классификация access_policy."""

from app.services.documents.access_classification import (
    ACCESS_POLICY_BUSINESS,
    ACCESS_POLICY_SECRET_EXCLUDED,
    classify_document_access_policy,
)


def test_ordinary_business_document_is_business() -> None:
    assert classify_document_access_policy("Договор аренды.pdf", "application/pdf") == ACCESS_POLICY_BUSINESS


def test_env_file_is_excluded() -> None:
    assert classify_document_access_policy(".env", "text/plain") == ACCESS_POLICY_SECRET_EXCLUDED


def test_private_key_file_is_excluded() -> None:
    assert classify_document_access_policy("id_rsa", None) == ACCESS_POLICY_SECRET_EXCLUDED
    assert classify_document_access_policy("server.pem", "application/x-pem-file") == ACCESS_POLICY_SECRET_EXCLUDED


def test_credentials_filename_is_excluded() -> None:
    assert classify_document_access_policy("aws_credentials.txt", "text/plain") == ACCESS_POLICY_SECRET_EXCLUDED
    assert classify_document_access_policy("Пароли от почты.docx", "application/msword") == ACCESS_POLICY_SECRET_EXCLUDED


def test_executable_extension_is_excluded() -> None:
    assert classify_document_access_policy("installer.exe", None) == ACCESS_POLICY_SECRET_EXCLUDED
    assert classify_document_access_policy("script.ps1", None) == ACCESS_POLICY_SECRET_EXCLUDED


def test_executable_mime_is_excluded() -> None:
    assert (
        classify_document_access_policy("файл", "application/x-msdownload") == ACCESS_POLICY_SECRET_EXCLUDED
    )


def test_hr_personal_data_documents_are_business_not_excluded() -> None:
    """GATE D, раздел 4: персональные/кадровые документы доступны owner_full
    — секретность здесь про credentials/malware, не про PII в целом."""
    assert classify_document_access_policy("Паспорт сотрудника.jpg", "image/jpeg") == ACCESS_POLICY_BUSINESS
    assert classify_document_access_policy("СНИЛС.pdf", "application/pdf") == ACCESS_POLICY_BUSINESS


def test_none_filename_defaults_to_business() -> None:
    assert classify_document_access_policy(None, None) == ACCESS_POLICY_BUSINESS


def test_secretary_job_title_is_not_falsely_excluded_as_secret() -> None:
    """Живой найденный баг: plain substring "секрет"/"secret" ловил
    "Секретарь"/"Secretary" (реальная должность, домен "Секретариат" уже
    существует в этой системе) — 3 реальных документа были ошибочно
    исключены при первом запуске backfill-document-access-policy."""
    assert classify_document_access_policy("Секретарь_089615.pdf", "application/pdf") == ACCESS_POLICY_BUSINESS
    assert classify_document_access_policy("Job offer - Secretary.docx", "application/msword") == ACCESS_POLICY_BUSINESS
    assert classify_document_access_policy("Секретариат протокол.pdf", "application/pdf") == ACCESS_POLICY_BUSINESS

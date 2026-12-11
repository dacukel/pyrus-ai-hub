"""Этап G6.4, раздел 7: версия сборки — GIT_COMMIT/BUILD_TIMESTAMP/
APP_VERSION запекаются в образ на этапе `docker build` (build ARG -> ENV,
см. Dockerfile), НЕ вычисляются в рантайме — иначе три отдельных образа
(api/worker/beat, каждый со своим `docker compose build`, см.
scripts/deploy.sh) могли бы разойтись, даже будучи собраны из одного и
того же кода, если бы каждый сам вызывал `git rev-parse` в момент своего
собственного (потенциально другого) build-контекста. scripts/deploy.sh
вычисляет оба значения РОВНО ОДИН РАЗ и передаёт одинаковыми во все три
`docker compose build --build-arg`."""

import os
from typing import TypedDict

_UNKNOWN = "unknown"


class VersionInfo(TypedDict):
    git_commit: str
    build_timestamp: str
    app_version: str


def get_version_info() -> VersionInfo:
    return {
        "git_commit": os.environ.get("GIT_COMMIT", _UNKNOWN),
        "build_timestamp": os.environ.get("BUILD_TIMESTAMP", _UNKNOWN),
        "app_version": os.environ.get("APP_VERSION", _UNKNOWN),
    }

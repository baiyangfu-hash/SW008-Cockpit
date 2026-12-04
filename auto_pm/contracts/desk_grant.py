"""Identity, dependencies and serialization shared by manual planning and Mission authority."""

import re


def validate_desk_grant(providers: tuple[str, ...], prerequisites: tuple[str, ...]) -> None:
    if len(set(providers)) != len(providers) or any(
        not re.fullmatch(r"[a-z][a-z0-9]{1,19}", name) for name in providers
    ):
        raise ValueError("授权主办须为不重复的规范登记名")
    if prerequisites and not providers:
        raise ValueError("前置 Work 需要指定手动领单主办")
    if len(set(prerequisites)) != len(prerequisites) or any(
        not re.fullmatch(r"WORK-[A-Za-z0-9_-]{1,127}", item) for item in prerequisites
    ):
        raise ValueError("前置 Work 必须是不重复的 Work 编号")


def omit_empty_desk_fields(data: dict) -> dict:
    # A new optional authority must not change old card hashes or execution intent fingerprints.
    for key in ("allowed_providers", "prerequisite_work_ids"):
        if not data.get(key):
            data.pop(key, None)
    return data

"""Pydantic 请求/响应模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


# ---------------------------------------------------------------------------
# 录入
# ---------------------------------------------------------------------------
class StudentIn(BaseModel):
    """学生资料；id 取路径参数，body 里可省略。"""

    id: str | None = Field(default=None, min_length=1, max_length=64)
    name: str = ""
    major: str = ""


class LegacyCourseIn(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    credits: float | None = None
    grade: str | None = None


class LegacyBatchIn(BaseModel):
    """一次最多录入 16 门旧课。

    旧课是"已通过的课程"实体：同一 code 再次提交视为资料更正，
    不做重复行；已撤销的 code 不能再录。
    """

    courses: list[LegacyCourseIn] = Field(default_factory=list, max_length=16)


class TargetCourseIn(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    credits: float | None = None


class TargetBatchIn(BaseModel):
    """一次最多录入 8 门新专业必修课。"""

    courses: list[TargetCourseIn] = Field(default_factory=list, max_length=8)


class EquivCombinationIn(BaseModel):
    """一种等效的旧课组合：legacy_codes 中每一门旧课都必须已录入且有效。"""

    label: str | None = None
    legacy_codes: list[str] = Field(min_length=1, max_length=16)

    @field_validator("legacy_codes")
    @classmethod
    def _dedupe(cls, v: list[str]) -> list[str]:
        seen: list[str] = []
        for c in v:
            if c not in seen:
                seen.append(c)
        if not seen:
            raise ValueError("组合不能为空")
        return seen


class CombinationsIn(BaseModel):
    """为一门必修课设置至多 4 种等效组合（整体替换）。"""

    combinations: list[EquivCombinationIn] = Field(default_factory=list, max_length=4)


# ---------------------------------------------------------------------------
# 撤销
# ---------------------------------------------------------------------------
class RevokeLegacyIn(BaseModel):
    reason: str | None = None


# ---------------------------------------------------------------------------
# 签发
# ---------------------------------------------------------------------------
class IssueIn(BaseModel):
    target_id: str
    group_id: str | None = Field(
        default=None,
        description="留空则自动选择该必修课下可用且未被占用的组合",
    )

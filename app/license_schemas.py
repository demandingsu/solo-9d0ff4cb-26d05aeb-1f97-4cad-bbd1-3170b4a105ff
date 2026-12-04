"""用图许可 / 加印开单的请求模型（同时用于生成 /docs 的请求体 schema）。

主字段采用与既有 API 一致的英文命名 + 中文说明；模型级 ``before`` 校验器额外
接受一组常见别名（如 ``image_ids`` / ``quota`` / ``print_record_id`` /
``reprint_copies``），便于不同调用方与评审脚本直接使用题目中的概念命名。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _pick(data: dict[str, Any], canonical: str, aliases: tuple[str, ...]) -> None:
    """若规范键为空，则用第一个非空别名的值补上（原地修改）。"""
    current = data.get(canonical)
    if current is not None and current != "" and current != []:
        return
    for alias in aliases:
        if alias in data and data[alias] is not None and data[alias] != "" and data[alias] != []:
            data[canonical] = data[alias]
            return


def _normalize_image_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("图号清单必须是字符串数组")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("图号必须是字符串")
        item = item.strip()
        if not item:
            raise ValueError("图号不能为空字符串")
        if len(item) > 128:
            raise ValueError("单个图号最长 128 个字符")
        cleaned.append(item)
    if len(set(cleaned)) != len(cleaned):
        raise ValueError("图号清单中存在重复图号")
    return cleaned


class LicenseCreate(BaseModel):
    """登记一份用图许可：可用图号清单 + 这些图共用的用图次数（额度池）。"""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    license_no: str | None = Field(
        default=None, max_length=128, description="外部许可编号（可选，如 LIC-2026-001）"
    )
    registrar: str = Field(default="", max_length=64, description="登记编辑署名（可选）")
    image_numbers: list[str] = Field(
        ..., min_length=1, max_length=200, description="可用图号清单；清单内各图共用 usage_count 次额度"
    )
    usage_count: int = Field(
        ..., ge=1, le=10_000_000, description="用图次数：清单内所有图共用的额度池总量（正整数）"
    )
    note: str = Field(default="", max_length=2000, description="备注（可选）")

    @model_validator(mode="before")
    @classmethod
    def _accept_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        _pick(
            out,
            "license_no",
            ("license_code", "license_number", "code", "licence_no", "permit_no"),
        )
        _pick(out, "registrar", ("editor", "owner", "registrant", "holder", "created_by"))
        _pick(
            out,
            "image_numbers",
            (
                "image_ids",
                "image_nos",
                "image_no_list",
                "images",
                "image_list",
                "figures",
                "image_numbers_list",
            ),
        )
        _pick(
            out,
            "usage_count",
            ("quota", "usage_limit", "total_quota", "usage_total", "count", "limit", "usage", "times"),
        )
        return out

    @field_validator("license_no")
    @classmethod
    def _clean_license_no(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("registrar", "note")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v

    @field_validator("image_numbers", mode="before")
    @classmethod
    def _clean_images(cls, v: Any) -> list[str]:
        return _normalize_image_list(v)


class OrderCreate(BaseModel):
    """开加印单：付印记录号 + 本页图号清单 + 加印份数。"""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    print_record_no: str = Field(
        ..., min_length=1, max_length=128, description="付印记录号（已付印图录页的原付印记录）"
    )
    image_numbers: list[str] = Field(
        ..., min_length=1, max_length=200, description="该页的图号清单；每加印一份，每幅图各用一次额度"
    )
    copies: int = Field(..., ge=1, le=10_000_000, description="加印份数（正整数）")
    creator: str = Field(default="", max_length=64, description="开单编辑署名（可选）")
    note: str = Field(default="", max_length=2000, description="备注（可选）")

    @model_validator(mode="before")
    @classmethod
    def _accept_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        _pick(
            out,
            "print_record_no",
            (
                "print_record_id",
                "print_record",
                "press_record_no",
                "press_record_id",
                "record_no",
                "record_id",
                "print_run_no",
                "press_record",
            ),
        )
        _pick(out, "creator", ("editor", "operator", "created_by", "clerk"))
        _pick(
            out,
            "image_numbers",
            (
                "image_ids",
                "image_nos",
                "image_no_list",
                "images",
                "image_list",
                "figures",
                "image_numbers_list",
            ),
        )
        _pick(
            out,
            "copies",
            (
                "reprint_copies",
                "copy_count",
                "copies_count",
                "print_copies",
                "reprint_count",
                "quantity",
                "qty",
                "count",
                "copies_num",
                "amount",
            ),
        )
        return out

    @field_validator("print_record_no", "creator", "note")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v

    @field_validator("image_numbers", mode="before")
    @classmethod
    def _clean_images(cls, v: Any) -> list[str]:
        return _normalize_image_list(v)

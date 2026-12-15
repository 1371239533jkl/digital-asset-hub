"""Request models. Unknown fields are rejected, matching the published contract."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

REQUEST_ID_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9:._-]{7,63}$"
ASSET_ID_PATTERN = r"^ZSSJ[1-9][0-9]{12}$"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AdminLoginInput(StrictModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=4096)


class EmployeeLoginInput(StrictModel):
    phone: str
    password: str = Field(min_length=1, max_length=4096)

    @field_validator("phone")
    @classmethod
    def strip_phone(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("请输入手机号或审核账号")
        return value


class ChangePasswordInput(StrictModel):
    oldPassword: str = Field(min_length=1, max_length=4096)
    newPassword: str = Field(min_length=1, max_length=4096)


class AdminAccountInput(StrictModel):
    username: str = Field(min_length=1, max_length=100)
    displayName: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=4096)

    @field_validator("username")
    @classmethod
    def no_spaces(cls, value: str) -> str:
        value = value.strip()
        if not value or any(char.isspace() for char in value):
            raise ValueError("登录账号不能包含空格")
        return value


class StatusInput(StrictModel):
    status: Literal["ACTIVE", "DISABLED"]


class CreateAssetInput(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    uploadSessionId: str = Field(pattern=r"^[1-9][0-9]*$")


class UploadInput(StrictModel):
    requestId: str = Field(min_length=8, max_length=64, pattern=REQUEST_ID_PATTERN)
    purpose: Literal["MATERIAL", "TASK_PACKAGE"]
    categoryCode: Literal["IMAGE", "VIDEO", "COMPANY", "CAMPAIGN"]
    assetType: Literal["IMAGE", "VIDEO", "ARCHIVE"]
    filename: str = Field(min_length=1, max_length=200)
    mimeType: str = Field(min_length=1, max_length=200)
    fileSize: int = Field(ge=1)


class TaskInput(StrictModel):
    requestId: str = Field(min_length=8, max_length=64, pattern=REQUEST_ID_PATTERN)
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=60000)
    uploadSessionId: str = Field(pattern=r"^[1-9][0-9]*$")
    deadlineAt: str | None = None


class DeadlineInput(StrictModel):
    deadlineAt: str | None


class DownloadInput(StrictModel):
    requestId: str = Field(min_length=8, max_length=64, pattern=REQUEST_ID_PATTERN)


class BatchIdsInput(StrictModel):
    assetIds: list[str] = Field(min_length=1, max_length=100)

    @field_validator("assetIds")
    @classmethod
    def check_ids(cls, value: list[str]) -> list[str]:
        for item in value:
            if not item:
                raise ValueError("素材编号不能为空")
        return value

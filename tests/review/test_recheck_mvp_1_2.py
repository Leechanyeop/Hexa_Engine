"""재리뷰(L3, 2026-11-27): D24 수정의 변형. 깨진 모델 설정이 LLMConfigError가 아닌 예외로 나온다.

기준 조항
- docs/design.md 4장 공개 계약 "모델 설정": 형식이나 타입이 틀린 역할, ... 없는 파일은
  LLMConfigError다
- docs/decisions.md "LLM 오류 처리 추가" D24
- config/models.toml "가격이 없는 역할 모델은 시작 시 설정 오류로 처리한다"

D24 수정은 [roles] 안의 값과 [prices.<모델>] 안의 값만 검사한다. 표 자체의 타입이 틀리거나
파일이 UTF-8이 아니면 AttributeError, UnicodeDecodeError가 그대로 나온다.
"""

import pytest

from app.ai.client import LLMConfigError
from app.ai.registry import load_model_config


@pytest.mark.parametrize(
    "content",
    [
        'roles = "anthropic/m"\n',
        "prices = 1\n",
        'anthropic = "high"\n',
    ],
    ids=["roles_not_table", "prices_not_table", "anthropic_not_table"],
)
def test_wrongly_typed_section_raises_config_error(tmp_path, content):
    """[roles], [prices], [anthropic]이 표가 아니면 AttributeError가 된다."""
    path = tmp_path / "models.toml"
    path.write_text(content)

    with pytest.raises(LLMConfigError):
        load_model_config(path)


def test_non_utf8_config_file_raises_config_error(tmp_path):
    """UTF-8이 아닌 파일은 UnicodeDecodeError가 그대로 나온다."""
    path = tmp_path / "models.toml"
    path.write_bytes(b'\xff\xfe[roles]\ndesigner = "anthropic/m"\n')

    with pytest.raises(LLMConfigError):
        load_model_config(path)

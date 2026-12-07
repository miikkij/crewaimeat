"""A node tool with an e-mail field must not stop the liaison from starting.

crewai builds each MCP tool's argument model from the tool's JSON Schema and turns `"format": "email"`
into pydantic's EmailStr, which needs the email-validator package. Without it the MCP adapter raised
"email-validator is not installed" and the liaison never started: the CI live suite against
aimeat-protocol main on 2026-12-07, in every worker that opened the adapter.
"""

from __future__ import annotations

import pydantic
import pytest
from crewai.utilities.pydantic_schema_utils import create_model_from_schema

SCHEMA = {
    "type": "object",
    "title": "InviteArgs",
    "properties": {"email": {"type": "string", "format": "email"}},
    "required": ["email"],
}


def test_a_tool_with_an_email_field_gets_an_argument_model():
    model = create_model_from_schema(SCHEMA)
    assert model(email="someone@example.org").email == "someone@example.org"


def test_the_email_field_is_checked_as_an_address():
    model = create_model_from_schema(SCHEMA)
    with pytest.raises(pydantic.ValidationError):
        model(email="not an address")

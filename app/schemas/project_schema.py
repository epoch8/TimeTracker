"""
Schemas for project serialization and validation.
"""

from decimal import Decimal
from typing import Any, Dict

from marshmallow import Schema, fields, pre_load, validate

from app.constants import ProjectStatus
from app.schemas.client_schema import validate_currency_code


class ProjectSchema(Schema):
    """Schema for project serialization"""

    id = fields.Int(dump_only=True)
    name = fields.Str(required=True, validate=validate.Length(max=200))
    client_id = fields.Int(required=True)
    quote_id = fields.Int(allow_none=True)
    description = fields.Str(allow_none=True)
    billable = fields.Bool(load_default=True)
    hourly_rate = fields.Decimal(allow_none=True, places=2)
    currency_code = fields.Str(allow_none=True, validate=validate_currency_code)
    billing_ref = fields.Str(allow_none=True, validate=validate.Length(max=100))
    code = fields.Str(allow_none=True, validate=validate.Length(max=20))
    status = fields.Str(validate=validate.OneOf([s.value for s in ProjectStatus]))
    estimated_hours = fields.Float(allow_none=True)
    budget_amount = fields.Decimal(allow_none=True, places=2)
    budget_threshold_percent = fields.Int(load_default=80)
    created_at = fields.DateTime(dump_only=True)
    updated_at = fields.DateTime(dump_only=True)
    archived_at = fields.DateTime(dump_only=True, allow_none=True)
    archived_by = fields.Int(dump_only=True, allow_none=True)
    archived_reason = fields.Str(dump_only=True, allow_none=True)

    # Nested fields
    client = fields.Nested("ClientSchema", dump_only=True, allow_none=True)
    time_entries = fields.Nested("TimeEntrySchema", many=True, dump_only=True, allow_none=True)


class ProjectCreateSchema(Schema):
    """Schema for creating a project"""

    name = fields.Str(required=True, validate=validate.Length(min=1, max=200))
    client_id = fields.Int(required=True)
    description = fields.Str(allow_none=True)
    billable = fields.Bool(load_default=True)
    hourly_rate = fields.Decimal(allow_none=True, places=2)
    currency_code = fields.Str(allow_none=True, validate=validate_currency_code)
    billing_ref = fields.Str(allow_none=True, validate=validate.Length(max=100))
    code = fields.Str(allow_none=True, validate=validate.Length(max=20))
    status = fields.Str(allow_none=True, validate=validate.OneOf([s.value for s in ProjectStatus]))
    estimated_hours = fields.Float(allow_none=True)
    budget_amount = fields.Decimal(allow_none=True, places=2)
    budget_threshold_percent = fields.Int(load_default=80, validate=validate.Range(min=0, max=100))


class ProjectUpdateSchema(Schema):
    """Schema for updating a project"""

    name = fields.Str(allow_none=True, validate=validate.Length(min=1, max=200))
    client_id = fields.Int(allow_none=True)
    description = fields.Str(allow_none=True)
    billable = fields.Bool(allow_none=True)
    hourly_rate = fields.Decimal(allow_none=True, places=2)
    currency_code = fields.Str(allow_none=True, validate=validate_currency_code)
    billing_ref = fields.Str(allow_none=True, validate=validate.Length(max=100))
    code = fields.Str(allow_none=True, validate=validate.Length(max=20))
    status = fields.Str(allow_none=True, validate=validate.OneOf([s.value for s in ProjectStatus]))
    estimated_hours = fields.Float(allow_none=True)
    budget_amount = fields.Decimal(allow_none=True, places=2)
    budget_threshold_percent = fields.Int(allow_none=True, validate=validate.Range(min=0, max=100))


class ProjectRuleUpdateSchema(Schema):
    """The fields of a project that a workflow rule can set. Any other field is an error."""

    error_messages = {"unknown": "A workflow rule cannot set this field."}

    name = fields.Str(validate=validate.Length(min=1, max=200))
    description = fields.Str(allow_none=True)
    billable = fields.Bool()
    hourly_rate = fields.Decimal(allow_none=True, places=2, validate=validate.Range(min=0))
    billing_ref = fields.Str(allow_none=True, validate=validate.Length(max=100))
    code = fields.Str(allow_none=True, validate=validate.Length(max=20))
    color = fields.Str(allow_none=True, validate=validate.Regexp(r"^#[0-9A-Fa-f]{6}\Z"))
    status = fields.Str(validate=validate.OneOf([s.value for s in ProjectStatus]))
    estimated_hours = fields.Float(allow_none=True, validate=validate.Range(min=0))
    budget_amount = fields.Decimal(allow_none=True, places=2, validate=validate.Range(min=0))
    budget_threshold_percent = fields.Int(validate=validate.Range(min=0, max=100))

    @pre_load
    def clean_texts(self, data: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
        """Strip the texts, clear a field with an empty text and write the code in capitals, as the project form does"""
        data = {key: (value.strip() or None) if isinstance(value, str) else value for key, value in data.items()}
        if isinstance(data.get("code"), str):
            data["code"] = data["code"].upper()
        return data

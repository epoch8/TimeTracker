"""
Schemas for client serialization and validation.
"""

from decimal import Decimal

from marshmallow import Schema, ValidationError, fields, validate

from app.utils.invoice_currency import clean_currency_code


def validate_currency_code(value: str) -> None:
    """Accept a known currency code; an empty one clears the currency."""
    try:
        clean_currency_code(value)
    except ValueError as exc:
        raise ValidationError("Must be a known code of three letters, for example USD.") from exc


class ClientSchema(Schema):
    """Schema for client serialization"""

    id = fields.Int(dump_only=True)
    name = fields.Str(required=True, validate=validate.Length(max=200))
    email = fields.Email(allow_none=True)
    company = fields.Str(allow_none=True, validate=validate.Length(max=200))
    phone = fields.Str(allow_none=True, validate=validate.Length(max=50))
    address = fields.Str(allow_none=True)
    default_hourly_rate = fields.Decimal(allow_none=True, places=2)
    currency_code = fields.Str(allow_none=True, validate=validate_currency_code)
    status = fields.Str(validate=validate.OneOf(["active", "inactive", "archived"]))
    custom_fields = fields.Dict(allow_none=True)
    created_at = fields.DateTime(dump_only=True)
    updated_at = fields.DateTime(dump_only=True)

    # Nested fields
    projects = fields.Nested("ProjectSchema", many=True, dump_only=True, allow_none=True)


class ClientCreateSchema(Schema):
    """Schema for creating a client"""

    name = fields.Str(required=True, validate=validate.Length(min=1, max=200))
    email = fields.Email(allow_none=True)
    company = fields.Str(allow_none=True, validate=validate.Length(max=200))
    phone = fields.Str(allow_none=True, validate=validate.Length(max=50))
    address = fields.Str(allow_none=True)
    default_hourly_rate = fields.Decimal(allow_none=True, places=2, validate=validate.Range(min=Decimal("0")))
    currency_code = fields.Str(allow_none=True, validate=validate_currency_code)
    custom_fields = fields.Dict(allow_none=True)


class ClientUpdateSchema(Schema):
    """Schema for updating a client"""

    name = fields.Str(allow_none=True, validate=validate.Length(min=1, max=200))
    email = fields.Email(allow_none=True)
    company = fields.Str(allow_none=True, validate=validate.Length(max=200))
    phone = fields.Str(allow_none=True, validate=validate.Length(max=50))
    address = fields.Str(allow_none=True)
    default_hourly_rate = fields.Decimal(allow_none=True, places=2, validate=validate.Range(min=Decimal("0")))
    currency_code = fields.Str(allow_none=True, validate=validate_currency_code)
    status = fields.Str(allow_none=True, validate=validate.OneOf(["active", "inactive", "archived"]))
    custom_fields = fields.Dict(allow_none=True)

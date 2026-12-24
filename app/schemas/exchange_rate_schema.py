"""
Schemas for exchange rate validation.
"""

from marshmallow import EXCLUDE, Schema, fields, validate


class ExchangeRateUpdateSchema(Schema):
    """Schema for correcting an exchange rate. The service checks that the rate fits and the day has come."""

    class Meta:
        """Ignore fields that are not part of a rate."""

        unknown = EXCLUDE

    rate = fields.Decimal(allow_nan=False)
    date = fields.Date()
    source = fields.Str(allow_none=True, validate=validate.Length(max=50))


class ExchangeRateCreateSchema(ExchangeRateUpdateSchema):
    """Schema for creating an exchange rate"""

    base_code = fields.Str(required=True)
    quote_code = fields.Str(required=True)
    rate = fields.Decimal(required=True, allow_nan=False)
    date = fields.Date(required=True)

from datetime import datetime
from decimal import Context, Decimal
from typing import Any, NamedTuple, Optional

from babel.numbers import get_currency_name
from sqlalchemy.orm import Session

from app import db

# The column holds 18 digits, 8 of them after the point
RATE_LIMIT = Decimal(10) ** 10
RATE_STEP = Decimal("0.00000001")


def parse_rate(value: Any) -> Optional[Decimal]:
    """Return an exchange rate as it is stored, or None if the value is not a rate above zero that fits the column."""
    try:
        rate = Decimal(str(value).strip())
        if not rate.is_finite() or not 0 < rate < RATE_LIMIT:
            return None
        rate = rate.quantize(RATE_STEP)
    except (ArithmeticError, ValueError):
        return None
    return rate if 0 < rate < RATE_LIMIT else None


def short_rate(rate: Decimal) -> str:
    """Return a calculated rate with five digits, as the published ones have, to show it to a person."""
    return f"{Context(prec=5).plus(rate).normalize():f}"


class EnteredRate(NamedTuple):
    """An exchange rate the way people write it, ``1 USD = 2.5857 GEL``, whichever of the two is converted."""

    base: str
    number: Decimal
    quote: str

    @classmethod
    def usual(cls, base: str, rate: Decimal, quote: str) -> "EnteredRate":
        """Write a calculated rate the way round in which its number is not below one, as banks do."""
        return cls(base, rate, quote) if rate >= 1 else cls(quote, 1 / rate, base)

    @classmethod
    def from_text(cls, text: str) -> "EnteredRate":
        """Read a rate that was kept as ``text``."""
        _one, base, _is, number, quote = text.split()
        return cls(base, Decimal(number), quote)

    def convert(self, amount: Decimal, currency: str) -> Decimal:
        """Return what an amount in one of the two currencies is worth in the other one, not rounded."""
        return amount * self.number if currency == self.base else amount / self.number

    @property
    def text(self) -> str:
        """The rate to show and to keep with the money: ``1 USD = 2.5857 GEL``."""
        return f"1 {self.base} = {self.number.normalize():f} {self.quote}"


def ensure_currency(code: str, session: Optional[Session] = None) -> None:
    """Add the currency that an exchange rate refers to, unless it is there already."""
    session = session or db.session
    if session.get(Currency, code) is None:
        session.add(Currency(code=code, name=get_currency_name(code, locale="en")[:64]))
        session.flush()


class Currency(db.Model):
    """Supported currencies and display metadata."""

    __tablename__ = "currencies"

    code = db.Column(db.String(3), primary_key=True)  # e.g., EUR, USD
    name = db.Column(db.String(64), nullable=False)
    symbol = db.Column(db.String(8), nullable=True)  # e.g., €, $
    decimal_places = db.Column(db.Integer, default=2, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    def __repr__(self):
        return f"<Currency {self.code}>"


class ExchangeRate(db.Model):
    """Daily exchange rates between currency pairs."""

    __tablename__ = "exchange_rates"

    id = db.Column(db.Integer, primary_key=True)
    base_code = db.Column(db.String(3), db.ForeignKey("currencies.code"), nullable=False, index=True)
    quote_code = db.Column(db.String(3), db.ForeignKey("currencies.code"), nullable=False, index=True)
    rate = db.Column(db.Numeric(18, 8), nullable=False)
    date = db.Column(db.Date, nullable=False, index=True)
    source = db.Column(db.String(50), nullable=True)  # e.g., ECB, manual
    # The day a bank published the rate, which may be before `date`. Empty: a person or the API entered the rate
    published_on = db.Column(db.Date, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (db.UniqueConstraint("base_code", "quote_code", "date", name="uq_exchange_rate_day"),)

    def __repr__(self):
        return f"<ExchangeRate {self.base_code}/{self.quote_code} {self.date} {self.rate}>"

    @property
    def is_manual(self) -> bool:
        """True for a rate that a person or the API entered. It wins over the rate of a bank."""
        return self.published_on is None

    @property
    def plain_rate(self) -> str:
        """The number without the zeros that the column adds: ``2.5857``."""
        return f"{self.rate.normalize():f}"

    @property
    def text(self) -> str:
        """The rate as it was entered: ``1 USD = 2.5857 GEL``."""
        return f"1 {self.base_code} = {self.plain_rate} {self.quote_code}"

    @property
    def reverse_text(self) -> str:
        """The same rate the other way round, which shows a pair entered the wrong way: ``1 GEL = 0.38674 USD``."""
        if not self.rate or self.rate < 0:
            return ""
        return f"1 {self.quote_code} = {short_rate(1 / self.rate)} {self.base_code}"

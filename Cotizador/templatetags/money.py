from decimal import Decimal, InvalidOperation

from django import template


register = template.Library()


@register.filter
def money(value, currency="USD"):
	if value in (None, ""):
		return ""
	if currency == "CLP":
		return str(value)
	try:
		amount = Decimal(str(value))
	except (InvalidOperation, TypeError, ValueError):
		return str(value)
	return f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

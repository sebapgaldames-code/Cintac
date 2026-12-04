from django.conf import settings
from django.db import models
from decimal import Decimal, InvalidOperation, ROUND_DOWN


class TariffImportRequest(models.Model):
	class Status(models.TextChoices):
		PENDING = "pending", "Pendiente"
		APPLIED = "applied", "Aplicada"
		REJECTED = "rejected", "Rechazada"

	direction = models.CharField(max_length=20, choices=(
		("importacion", "Importación"),
		("exportacion", "Exportación"),
	))
	uploaded_file = models.FileField(upload_to="tariff-imports/")
	created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="tariff_import_requests")
	created_at = models.DateTimeField(auto_now_add=True)
	status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
	reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="reviewed_tariff_imports")
	reviewed_at = models.DateTimeField(null=True, blank=True)
	comparison = models.JSONField(default=dict)

	class Meta:
		ordering = ("-created_at",)

	def __str__(self):
		return f"{self.get_direction_display()} · {self.created_at:%Y-%m-%d %H:%M}"


class QuoteHistory(models.Model):
	created_by = models.ForeignKey(
		settings.AUTH_USER_MODEL,
		on_delete=models.PROTECT,
		related_name="quote_history",
	)
	direction = models.CharField(max_length=20, choices=(
		("importacion", "Importación"),
		("exportacion", "Exportación"),
	))
	created_at = models.DateTimeField(auto_now_add=True)
	data = models.JSONField(default=dict)

	class Meta:
		ordering = ("-created_at",)

	def __str__(self):
		return f"Cotización {self.pk} · {self.created_at:%Y-%m-%d %H:%M}"

	def weight_tonnes(self):
		try:
			weight = Decimal(str(self.data.get("weight", "0"))) / Decimal("1000")
		except (InvalidOperation, TypeError, ValueError):
			return "0"
		weight = weight.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
		return f"{weight:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

	def weight_kg_display(self):
		try:
			weight = int(Decimal(str(self.data.get("weight", "0"))))
		except (InvalidOperation, TypeError, ValueError):
			return "0"
		return f"{weight:,}".replace(",", ".")

	def cargo_value_total(self):
		value = self.data.get("cargo_value") or "0.00"
		currency = self.cargo_value_currency()
		try:
			amount = Decimal(str(value))
		except (InvalidOperation, TypeError, ValueError):
			return value
		if currency == "CLP":
			return f"{int(amount):,}".replace(",", ".")
		return f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

	def cargo_value_currency(self):
		return self.data.get("cargo_value_currency") or self.data.get("currency") or "USD"

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
	initial = True
	dependencies = [
		migrations.swappable_dependency(settings.AUTH_USER_MODEL),
	]
	operations = [
		migrations.CreateModel(
			name="TariffImportRequest",
			fields=[
				("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
				("direction", models.CharField(choices=[("importacion", "Importación"), ("exportacion", "Exportación")], max_length=20)),
				("uploaded_file", models.FileField(upload_to="tariff-imports/")),
				("created_at", models.DateTimeField(auto_now_add=True)),
				("status", models.CharField(choices=[("pending", "Pendiente"), ("applied", "Aplicada"), ("rejected", "Rechazada")], default="pending", max_length=20)),
				("reviewed_at", models.DateTimeField(blank=True, null=True)),
				("comparison", models.JSONField(default=dict)),
				("created_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="tariff_import_requests", to=settings.AUTH_USER_MODEL)),
				("reviewed_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="reviewed_tariff_imports", to=settings.AUTH_USER_MODEL)),
			],
			options={"ordering": ("-created_at",)},
		),
	]

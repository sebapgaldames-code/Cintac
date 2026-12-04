from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

	dependencies = [
		migrations.swappable_dependency(settings.AUTH_USER_MODEL),
		("Cotizador", "0001_tariffimportrequest"),
	]

	operations = [
		migrations.CreateModel(
			name="QuoteHistory",
			fields=[
				("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
				("direction", models.CharField(choices=[("importacion", "Importación"), ("exportacion", "Exportación")], max_length=20)),
				("created_at", models.DateTimeField(auto_now_add=True)),
				("data", models.JSONField(default=dict)),
				("created_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="quote_history", to=settings.AUTH_USER_MODEL)),
			],
			options={"ordering": ("-created_at",)},
		),
	]

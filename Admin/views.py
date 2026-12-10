from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from datetime import date
from decimal import Decimal, InvalidOperation
from .models import UserAccess
from .permissions import is_admin_user
from Cotizador.models import QuoteHistory


@login_required(login_url="inicio")
@require_http_methods(["GET", "POST"])
def panel(request):
	if not is_admin_user(request.user):
		raise PermissionDenied

	if request.method == "POST":
		user_model = get_user_model()
		try:
			target = user_model.objects.get(pk=request.POST.get("user_id"))
		except (user_model.DoesNotExist, ValueError, TypeError):
			messages.error(request, "No se encontró ese usuario.")
			return redirect("access:admin_dashboard")

		if target.is_superuser or target.pk == request.user.pk:
			messages.error(request, "No puedes modificar tu propia cuenta ni una cuenta raíz.")
			return redirect("access:admin_dashboard")

		access, _ = UserAccess.objects.get_or_create(user=target)
		access.is_admin = request.POST.get("is_admin") == "on"
		access.can_edit_tariffs = request.POST.get("can_edit_tariffs") == "on"
		access.save(update_fields=["is_admin", "can_edit_tariffs"])
		messages.success(request, f"Permisos actualizados para {target.get_username()}.")
		return redirect("access:admin_dashboard")

	user_model = get_user_model()
	users = user_model.objects.order_by("username")
	for user in users:
		user.access_settings, _ = UserAccess.objects.get_or_create(user=user)

	return render(request, "Admin/Admin.html", {"users": users})


@login_required(login_url="inicio")
def quote_history(request):
	if not is_admin_user(request.user):
		raise PermissionDenied

	filters = {
		"date": request.GET.get("date", "").strip(),
		"container": request.GET.get("container", ""),
		"currency": request.GET.get("currency", ""),
		"weight": request.GET.get("weight", ""),
	}
	selected_date = None
	try:
		selected_date = date.fromisoformat(filters["date"]) if filters["date"] else None
	except ValueError:
		filters["date"] = ""

	quotes = []
	weight_threshold_kg = Decimal("400000000")
	for quote in QuoteHistory.objects.select_related("created_by").all():
		data = quote.data or {}
		quote_date = timezone.localtime(quote.created_at).date()
		if selected_date and quote_date != selected_date:
			continue
		if filters["container"] and data.get("selected_container_size") != filters["container"]:
			continue
		quote_currency = data.get("currency") or data.get("cargo_value_currency") or "USD"
		if filters["currency"] and quote_currency != filters["currency"]:
			continue
		try:
			weight_kg = Decimal(str(data.get("weight", "0")))
		except (InvalidOperation, TypeError, ValueError):
			weight_kg = Decimal("0")
		if filters["weight"] == "less" and not weight_kg < weight_threshold_kg:
			continue
		if filters["weight"] == "more" and not weight_kg > weight_threshold_kg:
			continue
		quotes.append(quote)

	return render(request, "Admin/quote_history.html", {"quotes": quotes, "filters": filters})

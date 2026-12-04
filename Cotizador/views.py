import os
import tempfile
import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.cache import cache
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from openpyxl import load_workbook
from Admin.permissions import can_edit_tariffs, can_view_tariffs, is_admin_user
from .models import QuoteHistory, TariffImportRequest


TRANSPORTS = (
	{"id": "maritimo", "label": "Marítimo", "image": "images/CotizacionMaritima.jpg", "starting_price": "Por ruta y contenedor"},
	{"id": "aereo", "label": "Aéreo", "image": "images/CotizacionAerea.jpg", "starting_price": "Desde US$150"},
)
TARIFF_SHEETS = {"importacion": "Importacion", "exportacion": "Exportacion"}
MAX_TARIFF_UPLOAD_BYTES = 10 * 1024 * 1024
CARGO_TYPES = (("general", "General", "📦"),)
WEIGHT_UNITS = {"kg", "ton"}
CURRENCIES = {"USD", "CLP"}
CONTAINER_CAPACITIES_KG = {"20": 23_000, "40": 25_000}
CONTAINER_EXTRA_COST_PER_TONNE = {"20": Decimal("18.50"), "40": Decimal("15.00")}
MAX_QUOTE_WEIGHT_KG = 800_000_000
MAX_CARGO_VALUE = Decimal("999999999999.99")
USD_CLP_CACHE_KEY = "cotizador:usd-clp-rate"
USD_CLP_CACHE_SECONDS = 60 * 60


class DisplayAmount(Decimal):
	def __str__(self):
		return f"{Decimal(self):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _workbook_path():
	return Path(
		getattr(
			settings,
			"TARIFAS_FIJAS_PATH",
			settings.BASE_DIR / "Cotizador" / "TarifasFijas.xlsx",
		)
	)


def _available_routes(direction="importacion"):
	path = _workbook_path()
	if not path.exists():
		return []
	workbook = load_workbook(path, read_only=True, data_only=True)
	sheet_name = TARIFF_SHEETS.get(direction, TARIFF_SHEETS["importacion"])
	if sheet_name not in workbook.sheetnames:
		workbook.close()
		return []
	sheet = workbook[sheet_name]
	routes = []
	for row in sheet.iter_rows(min_row=2, values_only=True):
		if not row[0] or not row[2]:
			continue
		transit_min, transit_max = row[8], row[9]
		try:
			if Decimal(str(transit_min)) > Decimal(str(transit_max)):
				transit_min, transit_max = transit_max, transit_min
		except InvalidOperation:
			pass
		routes.append(
			{
				"origin": str(row[0]),
				"country": str(row[1] or ""),
				"destination": str(row[2]),
				"route_type": str(row[3] or ""),
				"20_min": row[4],
				"20_max": row[5],
				"40_min": row[6],
				"40_max": row[7],
				"transit_min": transit_min,
				"transit_max": transit_max,
			}
		)
	workbook.close()
	return routes


def _usd_clp_rate():
	cached_rate = cache.get(USD_CLP_CACHE_KEY)
	now = timezone.now()
	if cached_rate:
		fetched_at = datetime.fromisoformat(cached_rate["fetched_at"])
		if (now - fetched_at).total_seconds() < USD_CLP_CACHE_SECONDS:
			return {**cached_rate, "is_stale": False}

	url = getattr(settings, "USD_CLP_RATE_URL", "https://mindicador.cl/api/dolar")
	try:
		request = Request(url, headers={"User-Agent": "CintacCotizador/1.0"})
		with urlopen(request, timeout=5) as response:
			payload = json.load(response)
		latest = payload["serie"][0]
		rate = Decimal(str(latest["valor"]))
		rate_date = date.fromisoformat(latest["fecha"][:10]).strftime("%d/%m/%Y")
		if not rate.is_finite() or rate <= 0:
			raise ValueError("La fuente entregó una tasa de cambio no válida.")
		cached_rate = {
			"rate": str(rate),
			"date": rate_date,
			"fetched_at": now.isoformat(),
		}
		cache.set(USD_CLP_CACHE_KEY, cached_rate, timeout=None)
		return {**cached_rate, "is_stale": False}
	except (URLError, TimeoutError, OSError, ValueError, KeyError, TypeError, IndexError, InvalidOperation):
		if cached_rate:
			return {**cached_rate, "is_stale": True}
		return None


def _container_count(weight, container_size):
	capacity = CONTAINER_CAPACITIES_KG[container_size]
	return (int(weight) + capacity - 1) // capacity


def _estimate_container_quote(route, weight, container_size, container_count):
	weight_tonnes = Decimal(str(weight)) / Decimal("1000")
	minimum_tariff = Decimal(str(route[f"{container_size}_min"]))
	maximum_tariff = Decimal(str(route[f"{container_size}_max"]))
	weight_surcharge = (
		weight_tonnes * CONTAINER_EXTRA_COST_PER_TONNE[container_size]
	).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
	minimum = (
		container_count * minimum_tariff + weight_surcharge
	).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
	maximum = (
		container_count * maximum_tariff + weight_surcharge
	).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
	return minimum, maximum, weight_surcharge


def _estimate_quote(transport, route, weight, container_size):
	if transport == "maritimo":
		container_count = _container_count(weight, container_size)
		minimum, maximum, _ = _estimate_container_quote(
			route, weight, container_size, container_count,
		)
		return minimum, maximum
	weight = Decimal(str(weight))
	minimum = Decimal("148") + weight * Decimal("1.5")
	maximum = Decimal("150") + weight * Decimal("2.52")
	minimum = Decimal(str(minimum)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
	maximum = Decimal(str(maximum)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
	return int(minimum), int(maximum)


def _format_estimate(minimum, maximum, currency, exchange_rate):
	minimum = Decimal(minimum) if isinstance(minimum, Decimal) else Decimal(str(minimum))
	maximum = Decimal(maximum) if isinstance(maximum, Decimal) else Decimal(str(maximum))
	if currency == "CLP" and exchange_rate is not None:
		minimum = int((Decimal(minimum) * exchange_rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
		maximum = int((Decimal(maximum) * exchange_rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
		return {
			"minimum": f"{minimum:,}".replace(",", "."),
			"maximum": f"{maximum:,}".replace(",", "."),
		}
	return {
		"minimum": DisplayAmount(minimum.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
		"maximum": DisplayAmount(maximum.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
	}


def _format_total_estimate(minimum, maximum, cargo_value_usd, currency, exchange_rate):
	if currency == "CLP" and exchange_rate is not None:
		minimum = (
			Decimal(minimum) * exchange_rate
		).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
		maximum = (
			Decimal(maximum) * exchange_rate
		).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
		cargo_value = (
			cargo_value_usd * exchange_rate
		).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
		return {
			"minimum": f"{int(minimum + cargo_value):,}".replace(",", "."),
			"maximum": f"{int(maximum + cargo_value):,}".replace(",", "."),
		}
	return _format_estimate(
		Decimal(minimum) + cargo_value_usd,
		Decimal(maximum) + cargo_value_usd,
		currency,
		exchange_rate,
	)


def _cargo_value_usd(quote):
	value = Decimal(str(quote.get("cargo_value", "0")))
	if quote.get("cargo_value_currency") == "CLP":
		value /= Decimal(str(quote["cargo_value_exchange_rate"]))
	return value


def _parse_cell_value(value, column):
	if column in range(5, 11):
		try:
			number = Decimal(value)
		except (InvalidOperation, TypeError):
			raise ValueError("Ingresa un valor numérico válido para tarifas y días.")
		if not number.is_finite() or number < 0:
			raise ValueError("Las tarifas y los días deben ser números iguales o mayores que cero.")
		if column in (9, 10) and number != number.to_integral_value():
			raise ValueError("Los días de tránsito deben ser números enteros.")
		return int(number) if number == number.to_integral_value() else float(number)

	text = value.strip()
	if not text or len(text) > 200:
		raise ValueError("Completa los campos de texto con un máximo de 200 caracteres.")
	if text.startswith(("=", "+", "-", "@")):
		raise ValueError("Los campos de texto no pueden contener fórmulas.")
	return text


def _save_workbook(path, post_data, sheet_name):
	workbook = load_workbook(path)
	temporary_path = None
	try:
		if sheet_name not in workbook.sheetnames:
			raise ValueError("No se encontró la hoja de tarifas seleccionada.")
		sheet = workbook[sheet_name]
		for row_number in range(2, sheet.max_row + 1):
			values = []
			for column in range(1, sheet.max_column + 1):
				field_name = f"cell_{row_number}_{column}"
				value = _parse_cell_value(post_data.get(field_name, ""), column)
				sheet.cell(row=row_number, column=column).value = value
				values.append(value)

			for minimum_column, maximum_column in ((5, 6), (7, 8), (9, 10)):
				if values[minimum_column - 1] > values[maximum_column - 1]:
					raise ValueError(f"En la fila {row_number}, el valor mínimo no puede superar el máximo.")

		with tempfile.NamedTemporaryFile(
			dir=path.parent,
			suffix=path.suffix,
			delete=False,
		) as temporary_file:
			temporary_path = Path(temporary_file.name)
		workbook.save(temporary_path)
		os.replace(temporary_path, path)
	finally:
		if temporary_path is not None:
			temporary_path.unlink(missing_ok=True)
		workbook.close()


def _cell_key(values):
	return tuple(str(value or "").strip().casefold() for value in values[:4])


def _read_tariff_sheet(path, sheet_name):
	try:
		workbook = load_workbook(path, read_only=True, data_only=True)
	except (OSError, ValueError, TypeError) as exc:
		raise ValueError("El archivo no es un Excel .xlsx válido.") from exc
	try:
		if sheet_name not in workbook.sheetnames:
			raise ValueError(f"El Excel debe contener la hoja {sheet_name}.")
		sheet = workbook[sheet_name]
		headers = [cell.value or "" for cell in sheet[1]]
		rows = []
		keys = set()
		for row in sheet.iter_rows(min_row=2, max_col=len(headers), values_only=True):
			values = list(row)
			if not any(value not in (None, "") for value in values):
				continue
			key = _cell_key(values)
			if not all(key) or key in keys:
				raise ValueError("El Excel contiene rutas sin identificación única o repetidas.")
			keys.add(key)
			rows.append(values)
		return headers, rows
	finally:
		workbook.close()


def _compare_tariff_workbooks(current_path, uploaded_path, sheet_name):
	current_headers, current_rows = _read_tariff_sheet(current_path, sheet_name)
	uploaded_headers, uploaded_rows = _read_tariff_sheet(uploaded_path, sheet_name)
	if current_headers != uploaded_headers:
		raise ValueError("Las columnas del Excel nuevo no coinciden con las tarifas actuales.")
	current_by_key = {_cell_key(row): row for row in current_rows}
	changes = []
	for row in uploaded_rows:
		key = _cell_key(row)
		old = current_by_key.get(key)
		if old is None:
			changes.append({"type": "added", "route": list(row[:4]), "cells": []})
			continue
		cells = [
			{"column": current_headers[index], "old": old[index], "new": value}
			for index, value in enumerate(row)
			if index >= len(old) or old[index] != value
		]
		if cells:
			changes.append({"type": "updated", "route": list(row[:4]), "cells": cells})
	return {
		"headers": current_headers,
		"changes": changes,
		"added": sum(change["type"] == "added" for change in changes),
		"updated": sum(change["type"] == "updated" for change in changes),
		"unchanged": len(uploaded_rows) - len(changes),
	}


def _apply_tariff_merge(current_path, uploaded_path, sheet_name):
	comparison = _compare_tariff_workbooks(current_path, uploaded_path, sheet_name)
	workbook = load_workbook(current_path)
	uploaded_headers, uploaded_rows = _read_tariff_sheet(uploaded_path, sheet_name)
	try:
		sheet = workbook[sheet_name]
		row_by_key = {
			_cell_key([sheet.cell(row=row_number, column=column).value for column in range(1, sheet.max_column + 1)]): row_number
			for row_number in range(2, sheet.max_row + 1)
		}
		for values in uploaded_rows:
			row_number = row_by_key.get(_cell_key(values))
			if row_number is None:
				sheet.append(values)
				continue
			for column, value in enumerate(values, 1):
				sheet.cell(row=row_number, column=column).value = value
		with tempfile.NamedTemporaryFile(dir=current_path.parent, suffix=current_path.suffix, delete=False) as temporary_file:
			temporary_path = Path(temporary_file.name)
		workbook.save(temporary_path)
		os.replace(temporary_path, current_path)
	finally:
		if "temporary_path" in locals():
			temporary_path.unlink(missing_ok=True)
		workbook.close()
	return comparison


@login_required(login_url="inicio")
@require_http_methods(["GET", "POST"])
def cotizador(request):
	quote = request.session.get("quote_data", {})
	step = request.session.get("quote_step", 1)
	errors = []
	currency_error = request.session.pop("quote_currency_error", None)
	direction = request.session.get("quote_direction", "importacion")
	if direction not in {"importacion", "exportacion"}:
		direction = "importacion"
	routes = _available_routes(direction)
	transport_ids = {item["id"] for item in TRANSPORTS}
	if quote.get("transport") and quote["transport"] not in transport_ids:
		quote = {}
		step = 1
		request.session.pop("quote_data", None)
		request.session["quote_step"] = step

	if request.method == "POST":
		action = request.POST.get("action")
		if action == "restart":
			request.session.pop("quote_data", None)
			request.session["quote_step"] = 1
			return redirect("cotizador")
		if action == "currency":
			currency = request.POST.get("currency")
			if currency == "CLP":
				if _usd_clp_rate() is not None:
					request.session["quote_currency"] = currency
					request.session.pop("quote_currency_error", None)
				else:
					request.session["quote_currency_error"] = (
						"No se pudo consultar el dólar observado. Mantuvimos la cotización en USD; "
						"intenta cambiar a CLP nuevamente cuando haya conexión."
					)
			elif currency in CURRENCIES:
				request.session["quote_currency"] = currency
				request.session.pop("quote_currency_error", None)
			return redirect("cotizador")
		if action == "back":
			if step == 5:
				quote = dict(quote)
				quote.pop("transport", None)
				request.session["quote_data"] = quote
				request.session["quote_step"] = 1
			else:
				request.session["quote_step"] = max(1, step - 1)
			return redirect("cotizador")
		if step == 5:
			return redirect("cotizador")

		quote = dict(quote)
		if step == 1:
			transport = request.POST.get("transport")
			if transport not in {item["id"] for item in TRANSPORTS}:
				errors.append("Selecciona un tipo de transporte.")
			else:
				if transport == "aereo":
					quote = {"transport": transport, "weight": quote.get("weight", "100")}
				else:
					quote["transport"] = transport
					quote["weight"] = quote.get("weight", "100")
		elif step == 2:
			origin = request.POST.get("origin", "")
			destination = request.POST.get("destination", "")
			delay_days_raw = request.POST.get("delay_days", "0")
			quote.update({"origin": origin, "destination": destination})
			route = next(
				(item for item in routes if item["origin"] == origin and item["destination"] == destination),
				None,
			)
			if route is None:
				errors.append("Selecciona una ruta disponible.")
			else:
				try:
					delay_days = int(delay_days_raw)
					if delay_days < 0:
						raise ValueError
				except (TypeError, ValueError):
					errors.append("Ingresa días de retraso como un número entero igual o mayor que cero.")
				if not errors:
					quote.update({
						"origin": origin,
						"destination": destination,
						"country": route["country"],
						"delay_days": delay_days,
					})
		elif step == 3:
			cargo_type = request.POST.get("cargo_type", "general")
			weight = request.POST.get("weight", "")
			weight_unit = request.POST.get("weight_unit", "kg")
			# Manual container-count input is disabled; keep clearing values from older sessions.
			quote.pop("container_count", None)
			# Previous manual count input and validation are intentionally inactive:
			# container_count_raw = request.POST.get("container_count", "").strip()
			# if quote.get("transport") == "maritimo" and container_count_raw:
			#     container_count = int(container_count_raw)
			#     if container_count < 1:
			#         errors.append("La cantidad de contenedores debe ser mayor que cero.")
			cargo_value_raw = request.POST.get("cargo_value", "").strip()
			quote.pop("cargo_value", None)
			quote.pop("cargo_value_currency", None)
			quote.pop("cargo_value_exchange_rate", None)
			if cargo_value_raw:
				try:
					cargo_value = Decimal(cargo_value_raw)
					if (
						not cargo_value.is_finite()
						or cargo_value < 0
						or cargo_value > MAX_CARGO_VALUE
						or cargo_value != cargo_value.quantize(Decimal("0.01"))
					):
						raise ValueError
				except (InvalidOperation, TypeError, ValueError):
					errors.append(
						"El valor de la carga debe ser un monto entre 0 y 999.999.999.999,99, "
						"con hasta 2 decimales."
					)
				else:
					currency_for_cargo = request.session.get("quote_currency", "USD")
					if currency_for_cargo not in CURRENCIES:
						currency_for_cargo = "USD"
					if currency_for_cargo == "CLP":
						cargo_rate_data = _usd_clp_rate()
						if cargo_rate_data is None:
							errors.append(
								"No se pudo consultar el dólar observado para guardar el valor de carga en CLP."
							)
						else:
							quote.update({
								"cargo_value": str(cargo_value),
								"cargo_value_currency": currency_for_cargo,
								"cargo_value_exchange_rate": cargo_rate_data["rate"],
							})
					else:
						quote.update({
							"cargo_value": str(cargo_value),
							"cargo_value_currency": currency_for_cargo,
						})
			try:
				weight_value = Decimal(weight)
				if weight_unit == "ton":
					weight_value *= Decimal("1000")
				if not weight_value.is_finite() or weight_value != weight_value.to_integral_value():
					weight_value = Decimal("0")
				weight_value = int(weight_value)
			except (InvalidOperation, TypeError, ValueError):
				weight_value = 0
			description = request.POST.get("description", "").strip()
			quote.update({"cargo_type": cargo_type, "description": description})
			quote.pop("container_size", None)
			if cargo_type not in {item[0] for item in CARGO_TYPES}:
				errors.append("Selecciona el tipo de carga.")
			if weight_unit not in WEIGHT_UNITS:
				errors.append("Selecciona una unidad de peso válida.")
			if not 1 <= weight_value <= MAX_QUOTE_WEIGHT_KG:
				errors.append("El peso debe equivaler a un valor entre 1 kg y 800.000 toneladas.")
			# The old validation against a manually declared container count is disabled:
			# elif quote.get("container_count") and weight_value > quote["container_count"] * CONTAINER_CAPACITIES_KG["40"]:
			#     errors.append("La cantidad indicada no alcanza para el peso total.")
			if len(description) > 500:
				errors.append("La descripción no puede superar los 500 caracteres.")
			if weight_unit in WEIGHT_UNITS:
				quote["weight_unit"] = weight_unit
			if 1 <= weight_value <= MAX_QUOTE_WEIGHT_KG:
				quote["weight"] = weight_value
		elif step == 4:
			if quote.get("transport") == "maritimo":
				container_size = request.POST.get("container_size", "20")
				if container_size not in CONTAINER_CAPACITIES_KG:
					errors.append("Selecciona un tipo de contenedor válido.")
				else:
					quote["container_size"] = container_size
			if action != "complete":
				errors.append("Confirma el resumen para completar la cotización.")
			elif not all(quote.get(field) for field in ("transport", "origin", "destination", "cargo_type", "weight")):
				errors.append("Completa los pasos anteriores antes de confirmar la cotización.")
			else:
				quote["completed"] = True
		else:
			request.session["quote_step"] = 1
			return redirect("cotizador")

		if not errors:
			request.session["quote_data"] = quote
			if step == 4 and quote.get("completed"):
				request.session["quote_history_pending"] = True
			request.session["quote_step"] = (
				5 if step == 1 and quote.get("transport") == "aereo"
				else min(4, step + 1)
			)
			return redirect("cotizador")

	step = request.session.get("quote_step", 1)
	if not (request.method == "POST" and errors and step == 3):
		quote = request.session.get("quote_data", quote)
	currency = request.session.get("quote_currency", "USD")
	if currency not in CURRENCIES:
		currency = "USD"
	exchange_rate_data = _usd_clp_rate() if currency == "CLP" else None
	if currency == "CLP" and exchange_rate_data is None:
		currency = "USD"
		request.session["quote_currency"] = currency
		currency_error = (
			"No se pudo consultar el dólar observado. La cotización se muestra en USD "
			"para evitar usar una tasa desactualizada."
		)
	usd_to_clp_rate = Decimal(exchange_rate_data["rate"]) if exchange_rate_data else None
	cargo_value_usd = _cargo_value_usd(quote)
	cargo_value_current = (
		cargo_value_usd * usd_to_clp_rate
		if currency == "CLP" and usd_to_clp_rate is not None
		else cargo_value_usd
	)
	usd_to_clp_rate_display = (
		format(usd_to_clp_rate, ",.2f").replace(",", "X").replace(".", ",").replace("X", ".")
		if usd_to_clp_rate
		else ""
	)
	weight_unit = quote.get("weight_unit", "kg")
	if weight_unit not in WEIGHT_UNITS:
		weight_unit = "kg"
	weight_display = Decimal(str(quote.get("weight", 100)))
	if weight_unit == "ton":
		weight_display /= Decimal("1000")
	weight_display = format(weight_display.normalize(), "f")
	selected_route = next(
		(item for item in routes if item["origin"] == quote.get("origin") and item["destination"] == quote.get("destination")),
		None,
	)
	estimate = None
	total_estimate = None
	container_estimates = []
	recommendation_candidates = []
	recommended_container_size = None
	selected_container_size = quote.get("container_size")
	selected_container_estimate = None
	container_tariffs = None
	if selected_route and quote.get("transport"):
		if quote["transport"] == "maritimo":
			container_tariffs = {
				size: {
					"minimum": str(selected_route[f"{size}_min"]),
					"maximum": str(selected_route[f"{size}_max"]),
				}
				for size in ("20", "40")
			}
			weight = int(quote.get("weight", 100))
			for size in ("20", "40"):
				container_count = _container_count(weight, size)
				is_available = weight <= container_count * CONTAINER_CAPACITIES_KG[size]
				if is_available:
					minimum, maximum, weight_surcharge = _estimate_container_quote(
						selected_route, weight, size, container_count,
					)
					formatted = _format_estimate(minimum, maximum, currency, usd_to_clp_rate)
					formatted_surcharge = _format_estimate(
						weight_surcharge, weight_surcharge, currency, usd_to_clp_rate,
					)["minimum"]
					total_formatted = _format_total_estimate(
						minimum,
						maximum,
						cargo_value_usd,
						currency,
						usd_to_clp_rate,
					)
				else:
					formatted = {"minimum": None, "maximum": None}
					formatted_surcharge = None
					total_formatted = {"minimum": None, "maximum": None}
				container_estimates.append({
					"size": size,
					"container_count": container_count,
					"is_available": is_available,
					"capacity_tonnes": format(
						Decimal(CONTAINER_CAPACITIES_KG[size]) / Decimal("1000"), "f",
					).replace(".", ","),
					"minimum": formatted["minimum"],
					"maximum": formatted["maximum"],
					"weight_surcharge": formatted_surcharge,
					"total_minimum": total_formatted["minimum"],
					"total_maximum": total_formatted["maximum"],
				})
				if is_available:
					recommendation_candidates.append((
						maximum + cargo_value_usd,
						minimum + cargo_value_usd,
						container_count,
						size,
					))
			if recommendation_candidates:
				recommended_container_size = min(recommendation_candidates, key=lambda candidate: candidate[:3])[3]
			available_estimate = next(
				(item for item in container_estimates if item["is_available"]),
				None,
			)
			if available_estimate:
				estimate = {
					"minimum": available_estimate["minimum"],
					"maximum": available_estimate["maximum"],
				}
			if selected_container_size not in {"20", "40"}:
				selected_container_size = recommended_container_size or "20"
			selected_container_estimate = next(
				(item for item in container_estimates if item["size"] == selected_container_size),
				None,
			)
		else:
			minimum, maximum = _estimate_quote(
				quote["transport"], selected_route, quote.get("weight", 100), "20",
			)
			estimate = _format_estimate(minimum, maximum, currency, usd_to_clp_rate)
			total_estimate = _format_total_estimate(
				minimum,
				maximum,
				cargo_value_usd,
				currency,
				usd_to_clp_rate,
			)
	if request.session.get("quote_history_pending") and quote.get("completed"):
		history_data = {
			**quote,
			"currency": currency,
			"selected_container_size": selected_container_size,
		}
		if selected_container_estimate:
			history_data.update({
				"selected_container_total_minimum": str(selected_container_estimate["total_minimum"]),
				"selected_container_total_maximum": str(selected_container_estimate["total_maximum"]),
			})
		QuoteHistory.objects.create(
			created_by=request.user,
			direction=direction,
			data=history_data,
		)
		request.session.pop("quote_history_pending", None)
	summary_fields = []
	if quote:
		direction_label = "Importación" if direction == "importacion" else "Exportación"
		summary_fields.append({"label": "Operación", "value": direction_label})
		transport_label = next((item["label"] for item in TRANSPORTS if item["id"] == quote.get("transport")), "")
		cargo_label = next((item[1] for item in CARGO_TYPES if item[0] == quote.get("cargo_type")), "")
		if transport_label:
			summary_fields.append({"label": "Transporte", "value": transport_label})
		for label, field in (("Origen", "origin"), ("Destino", "destination")):
			if quote.get(field):
				summary_fields.append({"label": label, "value": quote[field]})
		if selected_route:
			try:
				transit_min = int(Decimal(str(selected_route["transit_min"])))
				transit_max = int(Decimal(str(selected_route["transit_max"])))
				delay_days = int(quote.get("delay_days", 0))
			except (InvalidOperation, TypeError, ValueError):
				transit_min = transit_max = delay_days = None
			if transit_min is not None and transit_max is not None:
				summary_fields.append({
					"label": "Tiempo total de espera estimado (sin retrasos)",
					"value": f"{transit_min}–{transit_max} días",
				})
				summary_fields.append({
					"label": "Tiempo total de espera + días estimados de retraso",
					"value": f"{transit_min + delay_days}–{transit_max + delay_days} días",
				})
		if cargo_label:
			summary_fields.append({"label": "Tipo de carga", "value": cargo_label})
		if quote.get("cargo_value") is not None:
			formatted_cargo_value = _format_estimate(
				cargo_value_usd,
				cargo_value_usd,
				currency,
				usd_to_clp_rate,
			)["minimum"]
			summary_fields.append({
				"label": "Valor de la carga",
				"value": f"{formatted_cargo_value} {currency}",
			})
		if quote.get("weight"):
			if weight_unit == "ton":
				weight_summary = f'{(Decimal(quote["weight"]) / Decimal("1000")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP):.1f}'.replace(".", ",")
				weight_summary = f"{weight_summary} toneladas"
			else:
				weight_summary = f'{quote["weight"]} kg'
			summary_fields.append({"label": "Peso", "value": weight_summary})
		if quote.get("description"):
			summary_fields.append({"label": "Descripción", "value": quote["description"]})

	delay_days_display = (
		request.POST.get("delay_days", quote.get("delay_days", 0))
		if request.method == "POST" and step == 2
		else quote.get("delay_days", 0)
	)
	cargo_value_display = format(
		cargo_value_current.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
		"f",
	)
	if request.method == "POST" and errors and step == 3:
		cargo_value_display = request.POST.get("cargo_value", "")
	context = {
		"step": step,
		"air_unavailable": step == 5 and quote.get("transport") == "aereo",
		"progress": round((step - 1) * 100 / 3),
		"quote": quote,
		"summary_fields": summary_fields,
		"delay_days": delay_days_display,
		"currency": currency,
		"usd_to_clp_rate": usd_to_clp_rate_display,
		"usd_to_clp_rate_value": str(usd_to_clp_rate) if usd_to_clp_rate else "",
		"usd_to_clp_rate_date": exchange_rate_data["date"] if exchange_rate_data else "",
		"usd_to_clp_rate_stale": exchange_rate_data["is_stale"] if exchange_rate_data else False,
		"currency_error": currency_error,
		"weight_unit": weight_unit,
		"weight_display": weight_display,
		"max_weight_kg": MAX_QUOTE_WEIGHT_KG,
		"max_weight_ton": format(Decimal(MAX_QUOTE_WEIGHT_KG) / Decimal("1000"), "f"),
		"container_capacity_20_kg": CONTAINER_CAPACITIES_KG["20"],
		"container_capacity_40_kg": CONTAINER_CAPACITIES_KG["40"],
		"container_tariff_20": container_tariffs["20"] if container_tariffs else None,
		"container_tariff_40": container_tariffs["40"] if container_tariffs else None,
		"container_extra_per_tonne_20": str(CONTAINER_EXTRA_COST_PER_TONNE["20"]),
		"container_extra_per_tonne_40": str(CONTAINER_EXTRA_COST_PER_TONNE["40"]),
		"estimate_is_range": quote.get("transport") != "maritimo",
		"estimate": estimate,
		"total_estimate": total_estimate,
		"cargo_value_display": cargo_value_display,
		"container_estimates": container_estimates,
		"recommended_container_size": recommended_container_size,
		"selected_container_size": selected_container_size,
		"container_tariffs": container_tariffs,
		"direction": direction,
		"direction_label": "Importación" if direction == "importacion" else "Exportación",
		"errors": errors,
		"routes": routes,
		"origins": list(dict.fromkeys(route["origin"] for route in routes)),
		"destinations": list(dict.fromkeys(route["destination"] for route in routes)),
		"transports": TRANSPORTS,
		"cargo_types": CARGO_TYPES,
		"is_admin": is_admin_user(request.user),
		"can_view_tariffs": can_view_tariffs(request.user),
	}
	return render(request, "cotizadorApp/cotizadorApp.html", context)


@login_required(login_url="inicio")
@require_http_methods(["GET", "POST"])
def tarifas(request):
	if not can_view_tariffs(request.user):
		raise PermissionDenied
	can_edit = can_edit_tariffs(request.user)
	if request.method == "POST" and request.POST.get("action") == "upload_tariff":
		if not is_admin_user(request.user):
			raise PermissionDenied
		direction = request.POST.get("direction", "importacion")
		if direction not in TARIFF_SHEETS:
			raise Http404
		upload = request.FILES.get("tariff_file")
		if upload is None or not upload.name.lower().endswith(".xlsx"):
			messages.error(request, "Selecciona un archivo Excel .xlsx.")
			return redirect(f"{reverse('tarifas')}?direction={direction}")
		if upload.size > MAX_TARIFF_UPLOAD_BYTES:
			messages.error(request, "El Excel no puede superar los 10 MB.")
			return redirect(f"{reverse('tarifas')}?direction={direction}")
		import_request = TariffImportRequest(direction=direction, created_by=request.user)
		try:
			import_request.uploaded_file.save(upload.name, upload, save=True)
			import_request.comparison = _compare_tariff_workbooks(_workbook_path(), Path(import_request.uploaded_file.path), TARIFF_SHEETS[direction])
			import_request.save(update_fields=["comparison"])
		except (OSError, ValueError, KeyError, TypeError) as exc:
			import_request.uploaded_file.delete(save=False)
			import_request.delete()
			messages.error(request, str(exc) or "No se pudo comparar el Excel.")
			return redirect(f"{reverse('tarifas')}?direction={direction}")
		return redirect("tariff_import_detail", request_id=import_request.pk)
	if request.method == "POST" and not can_edit:
		raise PermissionDenied

	direction = (
		request.POST.get("direction", "importacion")
		if request.method == "POST"
		else request.GET.get("direction", "importacion")
	)
	if direction not in TARIFF_SHEETS:
		raise Http404
	sheet_name = TARIFF_SHEETS[direction]
	path = _workbook_path()
	error = None
	if not path.exists():
		error = "No se encontró el archivo de tarifas."
		workbook = None
	else:
		try:
			workbook = load_workbook(path, read_only=request.method == "GET", data_only=True)
		except (OSError, ValueError):
			workbook = None
			error = "No se pudo abrir el archivo de tarifas."

	if workbook is not None and sheet_name not in workbook.sheetnames:
		workbook.close()
		workbook = None
		error = "No se encontró la hoja de tarifas seleccionada."

	if request.method == "POST" and workbook is not None:
		lock_path = path.with_name(f"~${path.name}")
		if lock_path.exists():
			error = "Cierra TarifasFijas.xlsx en Excel antes de guardar los cambios."
		else:
			try:
				workbook.close()
				_save_workbook(path, request.POST, sheet_name)
			except (OSError, PermissionError, ValueError) as exc:
				error = str(exc) or "No se pudieron guardar los cambios."
			else:
				if direction == "importacion":
					return redirect("tarifas")
				return redirect(f"{reverse('tarifas')}?direction={direction}")

	headers = []
	rows = []
	if workbook is not None:
		sheet = workbook[sheet_name]
		headers = [cell.value or "" for cell in sheet[1]]
		for row_number in range(2, sheet.max_row + 1):
			values = [sheet.cell(row=row_number, column=column).value for column in range(1, sheet.max_column + 1)]
			if request.method == "POST":
				values = [request.POST.get(f"cell_{row_number}_{column}", value) for column, value in enumerate(values, 1)]
			rows.append({"number": row_number, "values": values})
		workbook.close()

	return render(
		request,
		"cotizadorApp/tarifasFijas.html",
		{
			"headers": headers,
			"rows": rows,
			"error": error,
			"can_edit": can_edit,
			"can_upload": is_admin_user(request.user),
			"is_root": request.user.is_superuser,
			"pending_imports": TariffImportRequest.objects.filter(direction=direction),
			"direction": direction,
			"direction_label": "Importación" if direction == "importacion" else "Exportación",
		},
	)


@login_required(login_url="inicio")
def tariff_import_detail(request, request_id):
	if not can_view_tariffs(request.user):
		raise PermissionDenied
	import_request = TariffImportRequest.objects.select_related("created_by", "reviewed_by").get(pk=request_id)
	return render(request, "cotizadorApp/tariffImportDetail.html", {
		"import_request": import_request,
		"comparison": import_request.comparison,
		"is_root": request.user.is_superuser,
	})


@login_required(login_url="inicio")
@require_http_methods(["POST"])
def approve_tariff_import(request, request_id):
	if not request.user.is_superuser:
		raise PermissionDenied
	import_request = TariffImportRequest.objects.get(pk=request_id)
	if import_request.status != TariffImportRequest.Status.PENDING:
		return redirect("tariff_import_detail", request_id=import_request.pk)
	path = _workbook_path()
	lock_path = path.with_name(f"~${path.name}")
	try:
		if lock_path.exists():
			raise ValueError("Cierra TarifasFijas.xlsx en Excel antes de aprobar la fusiÃ³n.")
		comparison = _apply_tariff_merge(path, Path(import_request.uploaded_file.path), TARIFF_SHEETS[import_request.direction])
		import_request.comparison = comparison
		import_request.status = TariffImportRequest.Status.APPLIED
		import_request.reviewed_by = request.user
		import_request.reviewed_at = timezone.now()
		import_request.save(update_fields=["comparison", "status", "reviewed_by", "reviewed_at"])
	except (OSError, ValueError, KeyError, TypeError) as exc:
		messages.error(request, str(exc) or "No se pudo aprobar la fusiÃ³n.")
	else:
		messages.success(request, "La fusiÃ³n de tarifas fue aprobada y aplicada.")
	return redirect("tariff_import_detail", request_id=import_request.pk)

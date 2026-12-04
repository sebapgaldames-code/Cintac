from django.urls import path
from . import views

urlpatterns = [
    path('', views.cotizador, name='cotizador'),
    path('tarifas/', views.tarifas, name='tarifas'),
    path('tarifas/importacion/<int:request_id>/', views.tariff_import_detail, name='tariff_import_detail'),
    path('tarifas/importacion/<int:request_id>/aprobar/', views.approve_tariff_import, name='approve_tariff_import'),
]

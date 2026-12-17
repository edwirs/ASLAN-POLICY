"""De quién (y de qué carro) son los valores de una placa.

La placa es única: si llega otro cliente con una placa ya registrada (un usado que cambió de dueño, o la placa provisional de
un 0 km, TL1234, usada dos veces) se reutiliza el mismo `Vehiculo`. Lo cotizado antes se conserva como historial, pero NO
puede salir en el comparativo, el correo ni la póliza del cliente nuevo (pasó el 2026-12-17: un correo salió con 10 valores de
otro cliente). Todo lo que lea cotizaciones o valores manuales de un vehículo para mostrarlos o usarlos pasa por
`de_la_solicitud_actual`.
"""
import re

from django.db.models import F, Max, OuterRef, Q, Subquery

from core.policies.models import Cotizacion, HistorialVehiculo, Vehiculo

# Eventos del historial que cierran lo cotizado antes: otro cliente, u otro carro 0 km con la misma placa provisional.
EVENTOS_CORTE = ('propietario', 'vehiculo')
# Lo que capturaron los bots y describe al carro anterior: en un 0 km reutilizado se borra para que lo vuelvan a traer.
DATOS_DEL_CARRO = ('referencia', 'modelo', 'modelo_fuente', 'clase', 'marca', 'servicio', 'chasis', 'tipo_vehiculo', 'color',
                   'motor', 'serie', 'combustible', 'soat_valor', 'soat_vencimiento')


def de_la_solicitud_actual(qs):
    """Deja en `qs` (de Cotizacion o ValorExterno) solo lo registrado para el cliente y el carro actuales de cada vehículo."""
    corte = (HistorialVehiculo.objects.filter(vehiculo=OuterRef('vehiculo'), tipo__in=EVENTOS_CORTE)
             .order_by('-created_at').values('created_at')[:1])
    qs = qs.annotate(corte_solicitud=Subquery(corte)).filter(Q(corte_solicitud__isnull=True) | Q(created_at__gte=F('corte_solicitud')))
    return qs.filter(tomador=F('vehiculo__tomador')) if qs.model is Cotizacion else qs


def cortes(ids):
    """{vehiculo_id: desde cuándo valen los datos} de los vehículos que cambiaron de cliente o de carro."""
    return dict(HistorialVehiculo.objects.filter(vehiculo_id__in=ids, tipo__in=EVENTOS_CORTE).order_by()
                .values('vehiculo_id').annotate(corte=Max('created_at')).values_list('vehiculo_id', 'corte'))


def es_placa_provisional(placa):
    """True si no es una placa colombiana de verdad (ABC123, ABC12D): la inventada para un 0 km, como TL1234."""
    return not re.fullmatch(r'[A-Z]{3}\d{2}[A-Z0-9]?', (placa or '').strip().upper())


def placa_provisional_libre():
    """Una placa provisional que no tenga ningún vehículo (TL1235, TL1236…), para sugerirla."""
    usadas = set(Vehiculo.objects.filter(placa__istartswith='TL').values_list('placa', flat=True))
    return next(p for p in (f'TL{n}' for n in range(1235, 100000)) if p not in usadas)


def es_otro_codigo(anterior, nuevo):
    """True si los dos códigos Fasecolda existen y son de carros distintos (sin contar los ceros iniciales)."""
    anterior, nuevo = (re.sub(r'\D', '', str(c or '')).lstrip('0') for c in (anterior, nuevo))
    return bool(anterior and nuevo and anterior != nuevo)

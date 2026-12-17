"""Reenviar una cotización fallida a UNA aseguradora (crea una cotización nueva y lanza solo ese bot).

Lo usan el botón «Reenviar» de «Ver proceso» y las acciones que confirma el usuario en el chat de Aslani, para que las
reglas (qué se puede reenviar y cuándo) sean exactamente las mismas en los dos sitios.

También «Completar datos y reenviar»: cuando ninguna aseguradora trajo valor (casi siempre porque los portales no conocen la
placa) el asesor escribe el código Fasecolda y el modelo, y se reenvía de una vez a las que elija.
"""
import re

from django.db import connection, transaction
from django.utils import timezone

from core.policies.models import Cotizacion
from core.policies.services.bots import BOTS_DISPONIBLES
from core.policies.services.bots.base import FUENTE_ASESOR, normalizar_texto
from core.policies.services.bots.runner import lanzar_bot_en_segundo_plano
from core.policies.services.polizas import registrar_evento
from core.policies.services.proceso import (EN_CURSO, FINALES_CON_ERROR, aseguradora_actual, marcar_interrumpidas,
                                            ultimas_por_aseguradora)
from core.policies.services.solicitud_actual import de_la_solicitud_actual


def motivo_para_no_reenviar(original):
    """Texto que explica por qué NO se puede reenviar esta cotización, o None si sí se puede."""
    aseguradora = original.aseguradora
    if BOTS_DISPONIBLES.get(aseguradora.name) is None or not aseguradora.is_active:
        return f'{aseguradora.name} no está activa para cotizar.'
    if original.estado_bot not in FINALES_CON_ERROR:
        return f'La cotización con {aseguradora.name} no está en error; no hace falta reenviarla.'
    if not de_la_solicitud_actual(Cotizacion.objects.filter(pk=original.pk)).exists():
        return 'Esta cotización es de una solicitud anterior: la placa ya se registró con otro cliente u otro vehículo.'
    vigentes = list(Cotizacion.objects.filter(vehiculo=original.vehiculo, aseguradora=aseguradora, estado_bot__in=EN_CURSO))
    marcar_interrumpidas(vigentes)
    if any(c.estado_bot in EN_CURSO for c in vigentes):
        return f'Ya hay una cotización en proceso con {aseguradora.name} para esta placa. Espere a que termine.'
    if Cotizacion.objects.filter(vehiculo=original.vehiculo, aseguradora=aseguradora, pk__gt=original.pk).exists():
        return f'Esta solicitud ya fue reenviada a {aseguradora.name}; revise el intento más reciente.'
    return None


def reenviar(original, usuario):
    """Crea la cotización nueva y lanza su bot. Devuelve (cotizacion_nueva, None) o (None, motivo)."""
    motivo = motivo_para_no_reenviar(original)
    if motivo:
        return None, motivo
    nueva = Cotizacion.objects.create(
        vehiculo=original.vehiculo, tomador=original.tomador, asesor=usuario,
        aseguradora=original.aseguradora, tipo_poliza=original.tipo_poliza,
        zona_circulacion_id=original.zona_circulacion_id or original.vehiculo.zona_circulacion_id,
    )
    lanzar_bot_en_segundo_plano(nueva.id, BOTS_DISPONIBLES[original.aseguradora.name], connection.schema_name)
    return nueva, None


class DatosVehiculoError(ValueError):
    """El código Fasecolda o el modelo escritos no son válidos (el mensaje es para el asesor)."""


def _sugerencia(c, marcada):
    """(¿sale marcada en la ventana?, nota) para reenviar la cotización fallida `c`."""
    nombre = c.aseguradora.name
    if nombre == marcada:
        return False, 'Es la aseguradora actual del vehículo.'
    if c.error_tipo == 'clave_vencida':
        return False, 'Primero hay que cambiar la contraseña del portal.'
    if c.error_tipo == 'no_cotizable':
        return False, 'Respondió que no cotiza este caso: lo más probable es que repita la respuesta.'
    if 'no es asegurable' in normalizar_texto(c.mensaje_bot or ''):
        return False, 'Respondió que el vehículo no es asegurable: corregir los datos no suele cambiarlo.'
    if nombre == 'Mapfre':
        return False, 'Busca solo por placa y pide el captcha y el código del celular.'
    if nombre == 'Seguros Mundial':
        return True, 'Valida el modelo con la placa y solo da 3 intentos: revisa que el modelo esté bien.'
    return True, ''


def reenvio_total(vehiculo, ultimas=None):
    """Lo que necesita la ventana «Completar datos y reenviar», o None si no corresponde ofrecerla.

    Se ofrece cuando todas terminaron y ninguna trajo valor, salvo que el portal de alguna haya avisado que el vehículo ya
    está asegurado con ella. Si el asesor ya había escrito el código también se ofrece aunque alguna haya cotizado: es la
    forma de corregirlo cuando un portal trae otro."""
    ultimas = ultimas_por_aseguradora(vehiculo) if ultimas is None else ultimas
    fallidas = [c for c in ultimas if c.estado_bot in FINALES_CON_ERROR]
    if not fallidas or vehiculo.bloqueado_para_cotizar or any(c.estado_bot in EN_CURSO for c in ultimas):
        return None
    if len(fallidas) < len(ultimas) and not vehiculo.fasecolda_manual:
        return None
    avisada, marcada = aseguradora_actual(vehiculo)
    if avisada:
        return None
    opciones = []
    for c in fallidas:
        elegida, nota = _sugerencia(c, marcada)
        opciones.append({'id': c.pk, 'aseguradora': c.aseguradora.name, 'marcada': elegida, 'nota': nota})
    return {'vehiculo_id': vehiculo.pk, 'placa': vehiculo.placa, 'codigo_fasecolda': vehiculo.codigo_fasecolda or '',
            'modelo': vehiculo.modelo or '', 'es_cero_km': vehiculo.es_cero_km, 'sin_valor': len(fallidas) == len(ultimas),
            'opciones': opciones}


def leer_datos_vehiculo(vehiculo, codigo, modelo):
    """(código o None, modelo o None) ya validados. Lanza DatosVehiculoError."""
    codigo, modelo = re.sub(r'\s', '', codigo or ''), (modelo or '').strip()
    if codigo:
        if not re.fullmatch(r'\d{5,8}', codigo):
            raise DatosVehiculoError('El código Fasecolda son solo números (8 dígitos, por ejemplo 01601127).')
        codigo = codigo.zfill(8)
    if modelo:
        tope = timezone.localdate().year + 1
        if not re.fullmatch(r'\d{4}', modelo) or not 1950 <= int(modelo) <= tope:
            raise DatosVehiculoError(f'El modelo es el año del vehículo (entre 1950 y {tope}).')
        modelo = int(modelo)
    if codigo and not modelo and not vehiculo.es_cero_km:
        raise DatosVehiculoError('Escribe también el modelo (año): el mismo código Fasecolda sirve para varios años.')
    return codigo or None, modelo or None


def completar_datos(vehiculo, codigo, modelo, usuario):
    """Guarda el código Fasecolda y el modelo que escribió el asesor (los que cambiaron) y lo deja en el historial. Lo que
    escribe el asesor manda sobre los portales; si lo deja vacío, vuelven a llenarlo los bots."""
    antes = (vehiculo.codigo_fasecolda or None, vehiculo.modelo or None)
    if (codigo, modelo) == antes:
        return False
    campos = []
    if codigo != antes[0]:
        vehiculo.codigo_fasecolda, vehiculo.fasecolda_manual = codigo, bool(codigo)
        campos += ['codigo_fasecolda', 'fasecolda_manual']
    if modelo != antes[1]:
        vehiculo.modelo, vehiculo.modelo_fuente = modelo, FUENTE_ASESOR if modelo else None
        campos += ['modelo', 'modelo_fuente']
    if any(antes) and not vehiculo.es_cero_km and vehiculo.valor_comercial:
        vehiculo.valor_comercial = None  # era el del otro código o año; lo vuelve a traer el portal
        campos.append('valor_comercial')
    texto = lambda c, m: f'Fasecolda {c or "vacío"} · modelo {m or "vacío"}'
    with transaction.atomic():
        vehiculo.save(update_fields=campos)
        registrar_evento(vehiculo, 'datos', texto(*antes), texto(codigo, modelo), 'Escritos por el asesor para reenviar', usuario)
    return True


def reenviar_todas(vehiculo, ids, usuario):
    """Reenvía a cada aseguradora elegida (`ids` = su última cotización, fallida). Devuelve (lanzadas, omitidas)."""
    lanzadas, omitidas = [], []
    elegibles = {c.pk: c for c in ultimas_por_aseguradora(vehiculo) if c.estado_bot in FINALES_CON_ERROR}
    for pk in dict.fromkeys(ids):
        original = elegibles.get(pk)
        if original is None:
            continue
        original.vehiculo = vehiculo
        nueva, motivo = reenviar(original, usuario)
        if motivo:
            omitidas.append(motivo)
        else:
            lanzadas.append({'id': nueva.pk, 'anterior': pk, 'aseguradora': original.aseguradora.name})
    return lanzadas, omitidas

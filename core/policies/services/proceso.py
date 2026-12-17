"""Estado de las cotizaciones automáticas para mostrar al asesor: qué pasó en
cada aseguradora, en qué paso quedó, con qué datos y qué debe hacer."""
from datetime import timedelta

from django.db.models import Max
from django.urls import reverse
from django.utils import timezone

from core.policies.models import Aseguradora, Cotizacion, Poliza, ValorExterno
from core.policies.services.bots import BOTS_DISPONIBLES
from core.policies.services.bots.base import ACCION_POR_TIPO, es_aseguradora_actual
from core.policies.services.solicitud_actual import cortes, de_la_solicitud_actual

# «esperando_confirmacion»: el bot está pausado esperando algo que solo el asesor puede hacer (ej. el código SMS).
EN_CURSO = ('pendiente', 'en_proceso', 'esperando_confirmacion')
FINALES_CON_ERROR = ('error', 'cancelado')
# Una cotización "en proceso" por más tiempo que esto ya no tiene un bot vivo
# detrás (se reinició el servidor o el proceso murió): se declara interrumpida.
MINUTOS_INTERRUMPIDA = 25


def marcar_interrumpidas(cotizaciones):
    """Marca como error 'interrumpida' las que llevan demasiado 'en proceso'."""
    limite = timezone.now() - timedelta(minutes=MINUTOS_INTERRUMPIDA)
    for c in cotizaciones:
        if c.estado_bot in EN_CURSO and (c.ejecutado_en or c.created_at) < limite:
            c.estado_bot = 'error'
            c.error_tipo = 'interrumpida'
            c.mensaje_bot = (
                f'La cotización con {c.aseguradora} se interrumpió'
                + (f' en el paso «{c.paso_bot}»' if c.paso_bot else '')
                + ': el proceso dejó de responder (por ejemplo, el servidor se reinició).'
            )
            c.accion_sugerida = ACCION_POR_TIPO['interrumpida'].format(aseguradora=c.aseguradora)
            c.save(update_fields=['estado_bot', 'error_tipo', 'mensaje_bot', 'accion_sugerida'])


def _aseguradoras_activas():
    """Aseguradoras con bot y activas, en el orden de BOTS_DISPONIBLES."""
    activas = {a.name: a for a in Aseguradora.objects.filter(name__in=list(BOTS_DISPONIBLES), is_active=True)}
    return [activas[n] for n in BOTS_DISPONIBLES if n in activas]


def _ultima_poliza_vigente(ids):
    """{vehiculo_id: cuándo se registró su póliza vigente más reciente}."""
    return dict(Poliza.objects.filter(vehiculo_id__in=ids, estado='generada', fecha_renovacion__gte=timezone.localdate())
                .order_by().values('vehiculo_id').annotate(creada=Max('created_at')).values_list('vehiculo_id', 'creada'))


def avisos_asegurado(vehiculos):
    """{vehiculo_id: nombre} de los vehículos cuyo portal avisó (por el bot) que ya están asegurados con esa aseguradora.

    Un vehículo solo puede tener una aseguradora activa: este aviso manda sobre la que marque un asesor, y mientras exista
    no se puede marcar otra. Cuenta la última cotización de cada aseguradora (si ya volvió a cotizar, el aviso es viejo) y,
    si avisaron varias, la más reciente. Una póliza vigente registrada con nosotros después del aviso lo deja sin efecto."""
    ids = [getattr(v, 'pk', v) for v in vehiculos]
    ultimas = (de_la_solicitud_actual(Cotizacion.objects.filter(vehiculo_id__in=ids, aseguradora__is_active=True, aseguradora__name__in=list(BOTS_DISPONIBLES)))
               .order_by().values('vehiculo_id', 'aseguradora_id').annotate(ultima=Max('id')).values('ultima'))
    avisos = [(vid, nombre, creada) for vid, nombre, creada, mensaje in
              Cotizacion.objects.filter(pk__in=ultimas, estado_bot='error', error_tipo='no_cotizable').order_by('id')
              .values_list('vehiculo_id', 'aseguradora__name', 'created_at', 'mensaje_bot') if es_aseguradora_actual(mensaje)]
    if not avisos:
        return {}
    polizas = _ultima_poliza_vigente({a[0] for a in avisos})
    return {vid: nombre for vid, nombre, creada in avisos if not (vid in polizas and polizas[vid] > creada)}


def aviso_asegurado(vehiculo):
    """Aseguradora con la que el portal avisó que el vehículo ya está asegurado, o None."""
    return avisos_asegurado([vehiculo]).get(vehiculo.pk)


def marcas_actual(vehiculos, avisos):
    """{vehiculo_id: nombre} de la aseguradora actual que marcó un asesor, si sigue valiendo: no hay aviso de un portal
    (`avisos`, de avisos_asegurado) ni una póliza vigente registrada después. Mientras exista no se puede marcar otra."""
    marcados = [v for v in vehiculos if v.aseguradora_actual_id and v.aseguradora_actual_en and v.pk not in avisos]
    if marcados:  # la marca que se hizo para el cliente anterior de la placa no vale para el actual
        desde = cortes([v.pk for v in marcados])
        marcados = [v for v in marcados if v.pk not in desde or v.aseguradora_actual_en >= desde[v.pk]]
    if not marcados:
        return {}
    polizas = _ultima_poliza_vigente([v.pk for v in marcados])
    nombres = dict(Aseguradora.objects.filter(pk__in={v.aseguradora_actual_id for v in marcados}).values_list('pk', 'name'))
    return {v.pk: nombres[v.aseguradora_actual_id] for v in marcados
            if not (v.pk in polizas and polizas[v.pk] > v.aseguradora_actual_en)}


def aseguradora_actual(vehiculo):
    """(la que avisó su portal, la que marcó un asesor): a lo sumo una de las dos; la otra (o las dos) es None."""
    avisos = avisos_asegurado([vehiculo])
    return avisos.get(vehiculo.pk), marcas_actual([vehiculo], avisos).get(vehiculo.pk)


# Plan cuyo valor se muestra resaltado como la prima de la aseguradora (la de las demás es «Premium»).
PLAN_DESTACADO = {'La Equidad Seguros': 'Plan Full', 'Qualitas': 'Amplia', 'AXA Colpatria': 'Plus', 'Seguros Mundial': 'Pago de contado', 'Mapfre': 'Super Trebol'}


def datos_usados(c):
    """Con qué datos se cotizó, para que el asesor vea de un vistazo si alguno está mal."""
    v, t = c.vehiculo, c.tomador
    datos = [
        ('Placa', v.placa + (' (0 km)' if v.es_cero_km else '')),
        ('Tomador', f'{t.names} · {t.document_type.abbreviation} {t.dni}'),
        ('Nacimiento', t.birthdate.strftime('%d/%m/%Y')),
        ('Ciudad', str(v.zona_circulacion)),
    ]
    if v.codigo_fasecolda:
        datos.append(('Código Fasecolda', v.codigo_fasecolda))
    if v.valor_comercial:
        datos.append(('Valor comercial', f'${int(v.valor_comercial):,}'.replace(',', '.')))
    return [{'etiqueta': e, 'valor': val} for e, val in datos]


# Aseguradoras cuyos dos valores a mano son dos planes: en el comparativo, el resumen y el correo salen como dos filas
# («Seguros del Estado Elite» con `valor` y «Seguros del Estado Integral» con `valor_2`; igual AXA Plus y VIP).
PLANES_A_MANO = {'Seguros del Estado': ('Elite', 'Integral'), 'AXA Colpatria': ('Plus', 'VIP')}
# Nombres de los dos valores que se piden al cotizar a mano. Fuera de PLANES_A_MANO solo el primero entra al comparativo.
ETIQUETAS_A_MANO = {nombre: tuple(f'Valor {plan}' for plan in planes) for nombre, planes in PLANES_A_MANO.items()}
ETIQUETAS_A_MANO_DEFECTO = ('Valor 1', 'Valor 2')


def etiquetas_a_mano(nombre_aseguradora):
    return ETIQUETAS_A_MANO.get(nombre_aseguradora, ETIQUETAS_A_MANO_DEFECTO)


def a_mano(c):
    """Para cotizar a mano una aseguradora con bot que no trajo valor (p. ej. Seguros del Estado rechaza al navegador del
    bot): el enlace al portal, los datos para copiar y el valor manual que ya se haya registrado después del intento."""
    credencial = c.aseguradora.credenciales.filter(is_active=True).order_by('-id').first()
    v, t = c.vehiculo, c.tomador
    zona = v.zona_circulacion
    datos = [
        ('Placa', v.placa),
        ('Documento', t.dni),
        ('Nombre', t.names),
        ('Nacimiento', t.birthdate.strftime('%d/%m/%Y')),
        ('Ciudad', zona.nombre if zona else ''),
        ('Departamento', zona.departamento.nombre if zona else ''),
        ('Modelo', str(v.modelo or '')),
        ('Código Fasecolda', v.codigo_fasecolda or ''),
        ('Celular', t.mobile or ''),
        ('Otro celular', t.phone or ''),
        ('Correo', t.email or ''),
    ]
    manual = (de_la_solicitud_actual(ValorExterno.objects.filter(vehiculo=v, aseguradora=c.aseguradora, created_at__gt=c.created_at))
              .select_related('asesor').order_by('-id').first())
    avisada, marcada = aseguradora_actual(v)
    return {
        'aseguradora_id': c.aseguradora_id,
        'portal_url': credencial.portal_url if credencial else None,
        'datos': [{'etiqueta': e, 'valor': val} for e, val in datos if val],
        'etiquetas': list(etiquetas_a_mano(c.aseguradora.name)),
        'dos_planes': c.aseguradora.name in PLANES_A_MANO,  # basta con uno de los dos valores
        'actual': marcada == c.aseguradora.name,  # el asesor la marcó como la aseguradora actual
        # Solo puede haber una: con cuál avisó el portal que está asegurado, o qué otra marcó ya el asesor.
        'actual_portal': avisada,
        'actual_otra': marcada if marcada and marcada != c.aseguradora.name else None,
        'valor': {'valor': float(manual.valor) if manual.valor is not None else None,
                  'valor_2': float(manual.valor_2) if manual.valor_2 else None, 'sin_condiciones': manual.sin_condiciones,
                  'fecha': timezone.localtime(manual.created_at).strftime('%d/%m/%Y %H:%M'),
                  'por': manual.asesor.names or manual.asesor.username} if manual else None,
    }


def serializar_cotizacion(c):
    es_error = c.estado_bot in FINALES_CON_ERROR
    tipo = c.error_tipo
    mensaje = c.mensaje_bot
    accion = c.accion_sugerida
    if c.estado_bot == 'error' and not tipo:
        # Falla registrada antes de existir el diagnóstico detallado.
        tipo = 'inesperado'
        mensaje = 'Esta falla se registró antes del diagnóstico detallado: ' + (c.mensaje_bot or 'sin detalle').split('\n')[0][:200]
        accion = ACCION_POR_TIPO['inesperado'].format(aseguradora=c.aseguradora)
    clave_pendiente = False
    if tipo == 'clave_vencida':
        # Mientras la contraseña no se actualice en el sistema, reenviar solo repetiría el aviso.
        credencial = c.aseguradora.credenciales.filter(is_active=True).order_by('-id').first()
        clave_pendiente = bool(credencial and credencial.requiere_cambio_clave)
    reintentable = (
        es_error
        and not clave_pendiente
        and c.aseguradora.is_active
        and c.aseguradora.name in BOTS_DISPONIBLES
        and tipo != 'no_cotizable'  # la aseguradora no cotiza este caso: reenviar no cambia nada
        and not Cotizacion.objects.filter(vehiculo=c.vehiculo, aseguradora=c.aseguradora, pk__gt=c.pk).exists()
    )
    return {
        'id': c.id,
        'vehiculo_id': c.vehiculo_id,
        'placa': c.vehiculo.placa,
        'aseguradora': c.aseguradora.name,
        'estado_bot': c.estado_bot,
        'estado_bot_display': c.get_estado_bot_display(),
        'paso': c.paso_bot,
        'error_tipo': tipo if es_error else None,
        'error_tipo_display': dict(Cotizacion._meta.get_field('error_tipo').choices).get(tipo) if es_error else None,
        'mensaje': mensaje if es_error else None,
        'nota': c.mensaje_bot if c.estado_bot == 'completado' else None,
        'accion': accion if es_error else None,
        'detalle_tecnico': c.detalle_tecnico if es_error else None,
        'prima_total': float(c.prima_total),
        'porcentaje_descuento': float(c.porcentaje_descuento) if c.porcentaje_descuento is not None else None,
        'plan_destacado': PLAN_DESTACADO.get(c.aseguradora.name, 'Premium'),
        'planes': [{'nombre': p.nombre_plan, 'prima': float(p.prima_total)} for p in c.planes.all()],
        'verificacion': c.verificacion_bot if c.estado_bot == 'esperando_confirmacion' else None,
        'mensaje_espera': c.mensaje_bot if c.estado_bot == 'esperando_confirmacion' else None,
        'puede_reintentar': reintentable,
        'clave_pendiente': clave_pendiente,
        'url_credencial': reverse('aseguradora_update', args=[c.aseguradora_id]) if clave_pendiente else None,
        'intento': Cotizacion.objects.filter(vehiculo=c.vehiculo, tomador=c.tomador_id, aseguradora=c.aseguradora, pk__lte=c.pk).count(),
        'iniciada': (c.ejecutado_en or c.created_at).strftime('%d/%m/%Y %H:%M'),
        'datos': datos_usados(c),
        'a_mano': a_mano(c) if es_error and c.aseguradora.name in BOTS_DISPONIBLES else None,
    }


def ultimas_por_aseguradora(vehiculo):
    """Última cotización de la solicitud actual del vehículo en cada aseguradora activa (orden estable)."""
    cotizaciones = []
    for aseguradora in _aseguradoras_activas():
        ultima = (de_la_solicitud_actual(Cotizacion.objects.filter(vehiculo=vehiculo, aseguradora=aseguradora))
                  .select_related('aseguradora', 'vehiculo', 'tomador', 'tomador__document_type',
                                  'vehiculo__zona_circulacion', 'vehiculo__zona_circulacion__departamento')
                  .order_by('-id').first())
        if ultima:
            cotizaciones.append(ultima)
    marcar_interrumpidas(cotizaciones)
    return cotizaciones


def resumen_por_vehiculo(vehiculos):
    """{vehiculo_id: {estado, ok, error, curso, total, detalle}} con UNA consulta."""
    activas = _aseguradoras_activas()
    ids_activas = {a.id: a for a in activas}
    ultimas = {}
    qs = (de_la_solicitud_actual(Cotizacion.objects.filter(vehiculo__in=vehiculos, aseguradora__in=activas))
          .select_related('aseguradora').order_by('id'))
    cotizaciones = list(qs)
    marcar_interrumpidas(cotizaciones)
    for c in cotizaciones:  # orden ascendente: la última de cada par queda al final
        ultimas[(c.vehiculo_id, c.aseguradora_id)] = c

    resumen = {}
    for v in vehiculos:
        detalle = [{'aseguradora': a.name, 'estado_bot': ultimas[(v.pk, a.id)].estado_bot,
                    'error_tipo': ultimas[(v.pk, a.id)].error_tipo or None}
                   for a in activas if (v.pk, a.id) in ultimas]
        ok = sum(1 for d in detalle if d['estado_bot'] == 'completado')
        curso = sum(1 for d in detalle if d['estado_bot'] in EN_CURSO)
        # «La aseguradora no cotiza este caso», «portal saturado» y «cambiar contraseña» son advertencias, no fallas del proceso.
        aviso = sum(1 for d in detalle if d['estado_bot'] == 'error' and d['error_tipo'] in ('no_cotizable', 'saturado', 'clave_vencida'))
        error = len(detalle) - ok - curso - aviso
        if not detalle:
            estado = 'sin_cotizar'
        elif curso:
            estado = 'en_proceso'
        elif error == 0:
            estado = 'completado'
        elif ok:
            estado = 'parcial'
        else:
            estado = 'con_errores'
        resumen[v.pk] = {'estado': estado, 'ok': ok, 'error': error, 'aviso': aviso, 'curso': curso, 'total': len(detalle), 'detalle': detalle}
    return resumen

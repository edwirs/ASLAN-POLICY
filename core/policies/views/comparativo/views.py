import hashlib
import json
from datetime import date
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.conf import settings
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.urls import reverse, reverse_lazy
from django.views.generic import TemplateView, View

from core.policies.models import Aseguradora, CorreoEnviado, Cotizacion, PlantillaCorreo, ValorExterno, Vehiculo
from core.policies.services import correo, horario_habil
from core.policies.services.alcance import limitar
from core.policies.services.polizas import registrar_evento
from core.policies.services.proceso import PLANES_A_MANO, aseguradora_actual, aviso_asegurado
from core.policies.services.solicitud_actual import de_la_solicitud_actual
from core.pos.models import Company
from core.policies.services.bots import BOTS_DISPONIBLES
from core.policies.services.comparativo import (aseguradoras_valor_manual, construir, dinero, indicadores, inicio_vigencia,
                                                pendientes_de_valor, resumen_cliente, soat)
from core.security.mixins import StrictPermissionMixin

MODULE_NAME = 'Cotizador'
VALOR_MAXIMO = Decimal('99999999999')  # cabe en DecimalField(14, 0)


class ComparativoView(StrictPermissionMixin, TemplateView):
    """Datos del vehículo y su propietario, y la tabla de valores por aseguradora de menor a mayor."""
    template_name = 'comparativo/detalle.html'
    permission_required = 'policies.view_comparativo'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        vehiculo = get_object_or_404(
            limitar(Vehiculo.objects.select_related('tomador', 'tomador__document_type', 'tomador__municipality',
                                                    'zona_circulacion', 'zona_circulacion__departamento'), self.request.user),
            pk=self.kwargs['pk'])
        resultado = construir(vehiculo)
        filas = resultado['filas']
        context.update({
            'title': f'Comparativo de {vehiculo.placa}',
            'module_name': MODULE_NAME,
            'list_url': reverse_lazy('vehiculo_list'),
            'vehiculo': vehiculo,
            'tomador': vehiculo.tomador,
            'valor_comercial_fmt': dinero(vehiculo.valor_comercial) if vehiculo.valor_comercial else None,
            'filas': filas,
            'resumen': resumen_cliente(filas, resultado['sin_condiciones']),
            'indicadores': indicadores(filas),
            'sin_valor': resultado['sin_valor'],
            'sin_condiciones': resultado['sin_condiciones'],
            # Las sin condiciones van en la tabla; aquí quedan las demás (cotizando, aseguradora actual, sin cotizar…).
            'sin_valor_otros': [s for s in resultado['sin_valor'] if s not in resultado['sin_condiciones']],
            'aseguradora_actual': resultado['actual'],
            'aseguradora_actual_manual': resultado.get('actual_manual', False),
            'aseguradora_actual_portal': resultado['actual_portal'] or '',
            'mas_barata': filas[0] if filas else None,
            'puede_registrar_valores': self.request.user.has_perm('policies.add_valor_externo'),
            # (aseguradora, tiene bot, planes «Elite|Integral» si se registran dos valores: Seguros del Estado y AXA)
            'aseguradoras_manual': [(a, a.name in BOTS_DISPONIBLES, '|'.join(PLANES_A_MANO.get(a.name, ())))
                                    for a in aseguradoras_valor_manual(vehiculo, filas)],
            'guardar_url': reverse('vehiculo_comparativo_valores', args=[vehiculo.pk]),
            'comparativo_url': reverse('vehiculo_comparativo', args=[vehiculo.pk]),
            'imprimir_url': reverse('vehiculo_comparativo_imprimir', args=[vehiculo.pk]),
            'puede_enviar_correo': self.request.user.has_perm('policies.send_cotizacion_correo'),
            'correo_url': reverse('vehiculo_comparativo_correo', args=[vehiculo.pk]),
            'vehiculo_id': vehiculo.pk,
            'soat': soat(vehiculo),
            'inicio': inicio_vigencia(vehiculo),
            'pendientes_valor_json': json.dumps(pendientes_de_valor(vehiculo, resultado)).replace('<', '\\u003c'),
            'soat_url': reverse('vehiculo_comparativo_soat', args=[vehiculo.pk]),
            'poliza_vigente': vehiculo.polizas.filter(tomador=vehiculo.tomador_id, estado='generada', fecha_renovacion__gte=timezone.localdate())
                                            .select_related('aseguradora').order_by('-fecha_renovacion').first(),
        })
        return context


def _telefono(numero):
    """3227354638 -> +57 322 735 4638 (si no tiene 10 dígitos se deja como está)."""
    digitos = ''.join(c for c in (numero or '') if c.isdigit())
    if len(digitos) == 12 and digitos.startswith('57'):
        digitos = digitos[2:]
    if len(digitos) == 10:
        return f'+57 {digitos[:3]} {digitos[3:6]} {digitos[6:]}'
    return (numero or '').strip()


def datos_empresa():
    """Datos de la empresa para el encabezado y el pie del PDF (Configuración › Empresa)."""
    empresa = Company.objects.filter(is_active=True).first()
    if empresa is None:
        return None
    telefonos = []
    for numero in (empresa.mobile, empresa.phone):
        formateado = _telefono(numero)
        if formateado and formateado not in telefonos:
            telefonos.append(formateado)
    sitio = (empresa.website or '').strip()
    return {
        'nombre': empresa.name,
        'logo_url': empresa.image.url if empresa.image else None,
        'telefonos': telefonos,
        'email': (empresa.email or '').strip(),
        'sitio': sitio,
        'sitio_url': sitio if sitio.startswith('http') else (f'https://{sitio}' if sitio else ''),
        'sitio_texto': sitio.replace('https://', '').replace('http://', '').rstrip('/'),
        'direccion': (empresa.address or '').strip().title(),
    }


class ComparativoImprimirView(ComparativoView):
    """Resumen para el cliente en una página limpia (sin menú ni contenedor de la aplicación), pensada para
    imprimir o guardar como PDF: cada navegador maneja distinto la impresión del diseño de AdminLTE."""
    template_name = 'comparativo/imprimir.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        columnas = len(context['resumen']['columnas'])
        context['solo_diferencias'] = self.request.GET.get('solo_diferencias') == '1'
        context['empresa'] = datos_empresa()
        # Leyenda lateral del PDF: cuándo y por quién se generó, con una referencia propia del documento.
        ahora = timezone.localtime()
        vehiculo = context['vehiculo']
        huella = hashlib.sha256(
            f"{vehiculo.pk}|{[(f['aseguradora'], str(f['valor'])) for f in context['filas']]}|{settings.SECRET_KEY}".encode()
        ).hexdigest()[:6].upper()
        usuario = self.request.user
        context['generado_en'] = ahora
        context['generado_por'] = (usuario.get_full_name() if hasattr(usuario, 'get_full_name') else '') or usuario.get_username()
        context['documento_ref'] = f'CMP-{vehiculo.pk}-{ahora:%y%m%d%H%M}-{huella}'
        context['escala'] = 'xs' if columnas >= 9 else 'sm' if columnas >= 7 else 'md' if columnas >= 5 else 'lg'
        return context


def _leer_valor(texto):
    """'1.234.567' / '$1,234,567' -> Decimal, o None si no es un valor válido."""
    try:
        valor = Decimal(str(texto or '').replace('.', '').replace(',', '').replace('$', '').strip())
    except InvalidOperation:
        return None
    return valor if 0 < valor <= VALOR_MAXIMO else None


def _ya_avisada(nombre):
    return (f'El portal de {nombre} avisó que el vehículo ya está asegurado con ella, y solo puede tener una aseguradora '
            'activa: no se puede marcar otra como la actual.')


class ComparativoValoresView(StrictPermissionMixin, View):
    """Registra los valores finales de aseguradoras sin bot para el vehículo.

    Recibe `valores` = JSON [{"aseguradora": id, "valor": "1234567"}, ...]. Se valida todo antes de
    guardar nada: si una fila falla no se registra ninguna. Las de dos planes (Seguros del Estado Elite/Integral, AXA
    Plus/VIP) llevan `valor`, `valor_2` o los dos. En vez de valor una fila puede traer `sin_condiciones`, o `actual`: el
    vehículo ya está asegurado con ella, así que no lleva valor y queda como la aseguradora actual del vehículo (no se
    puede si el portal de una aseguradora ya avisó que está asegurado con ella o si ya hay otra marcada).
    `action=quitar_actual` quita esa marca."""
    permission_required = 'policies.add_valor_externo'

    def post(self, request, pk):
        vehiculo = get_object_or_404(limitar(Vehiculo.objects.select_related('aseguradora_actual'), request.user), pk=pk)
        if request.POST.get('action') == 'quitar_actual':
            if vehiculo.aseguradora_actual_id:
                registrar_evento(vehiculo, 'valor', f'{vehiculo.aseguradora_actual.name}: aseguradora actual', 'Marca quitada',
                                 'Aseguradora actual quitada en el comparativo', request.user)
                self._marcar_actual(vehiculo, None)
            return JsonResponse({'ok': True})
        try:
            filas = json.loads(request.POST.get('valores', '[]'))
        except ValueError:
            return JsonResponse({'error': 'Los valores enviados no son válidos'}, status=400)
        if not isinstance(filas, list) or not filas:
            return JsonResponse({'error': 'Agrega al menos una aseguradora con su valor'}, status=400)

        permitidas = {a.pk: a for a in aseguradoras_valor_manual(vehiculo)}
        nuevos, vistas, actual, desmarcar = [], set(), None, False
        for numero, fila in enumerate(filas, start=1):
            try:
                aseguradora_id = int(fila.get('aseguradora'))
            except (TypeError, ValueError, AttributeError):
                return JsonResponse({'error': f'Fila {numero}: elige la aseguradora'}, status=400)
            aseguradora = permitidas.get(aseguradora_id)
            if aseguradora is None:
                return JsonResponse({'error': f'Fila {numero}: la aseguradora no existe, está inactiva o su bot ya trajo el valor'}, status=400)
            if aseguradora_id in vistas:
                return JsonResponse({'error': f'{aseguradora.name} está repetida: registra un solo valor por aseguradora'}, status=400)
            vistas.add(aseguradora_id)
            if fila.get('actual') in (True, 'true', '1', 1):
                if actual is not None:
                    return JsonResponse({'error': f'Solo una puede ser la aseguradora actual: marcó {actual.name} y {aseguradora.name}'}, status=400)
                actual = aseguradora
                continue
            if 'actual' in fila and vehiculo.aseguradora_actual_id == aseguradora_id:
                desmarcar = True  # «Ver proceso»: se desmarcó la casilla y se registró otra cosa
            if fila.get('sin_condiciones') in (True, 'true', '1', 1):
                # Entró al portal y la aseguradora no cotizó (no tiene condiciones): se registra sin valor.
                nuevos.append(ValorExterno(vehiculo=vehiculo, aseguradora=aseguradora, valor=None, sin_condiciones=True,
                                           asesor=request.user))
                continue
            planes = PLANES_A_MANO.get(aseguradora.name)
            # Con dos planes basta uno: puede venir solo el segundo (Integral / VIP).
            solo_segundo = bool(planes) and not str(fila.get('valor') or '').strip() and bool(str(fila.get('valor_2') or '').strip())
            valor = None if solo_segundo else _leer_valor(fila.get('valor'))
            if valor is None and not solo_segundo:
                if planes and not str(fila.get('valor') or '').strip():
                    return JsonResponse({'error': f'{aseguradora.name}: escribe el valor {planes[0]}, el {planes[1]} o los dos'}, status=400)
                return JsonResponse({'error': f'{aseguradora.name}: el valor debe ser un número mayor que cero'}, status=400)
            valor_2 = None
            if str(fila.get('valor_2') or '').strip():  # opcional: segundo valor al cotizar a mano (Integral en SdE, VIP en AXA)
                valor_2 = _leer_valor(fila.get('valor_2'))
                if valor_2 is None:
                    return JsonResponse({'error': f'{aseguradora.name}: el segundo valor debe ser un número mayor que cero'}, status=400)
            nuevos.append(ValorExterno(vehiculo=vehiculo, aseguradora=aseguradora, valor=valor, valor_2=valor_2,
                                       asesor=request.user))

        if actual is not None:
            avisada, marcada = aseguradora_actual(vehiculo)
            if avisada:
                return JsonResponse({'error': _ya_avisada(avisada)}, status=400)
            if marcada and marcada != actual.name:
                return JsonResponse({'error': f'{marcada} ya está marcada como la aseguradora actual y solo puede haber una. '
                                              'Para cambiarla, quítala primero con la ✕ del comparativo.'}, status=400)
        with transaction.atomic():
            ValorExterno.objects.bulk_create(nuevos)
            if actual is not None:
                # Si tenía un valor a mano deja de competir: el vehículo ya está asegurado con ella.
                de_la_solicitud_actual(ValorExterno.objects.filter(vehiculo=vehiculo, aseguradora=actual)).delete()
                registrar_evento(vehiculo, 'valor', '', f'{actual.name}: aseguradora actual del vehículo',
                                 'Marcada por el asesor, sin valor en el comparativo', request.user)
                self._marcar_actual(vehiculo, actual)
            elif desmarcar:
                self._marcar_actual(vehiculo, None)
        return JsonResponse({'url': reverse('vehiculo_comparativo', args=[vehiculo.pk])})

    @staticmethod
    def _marcar_actual(vehiculo, aseguradora):
        vehiculo.aseguradora_actual = aseguradora
        vehiculo.aseguradora_actual_en = timezone.now() if aseguradora else None
        vehiculo.save(update_fields=['aseguradora_actual', 'aseguradora_actual_en'])


class ComparativoSoatView(StrictPermissionMixin, View):
    """Guarda el valor y el vencimiento del SOAT del vehículo (modal «Comparativo»). Los dos son opcionales: vacío borra.
    Si llega `inicio_vigencia` (solicitud nueva: el vehículo aún no tiene póliza con nosotros) también se guarda."""
    permission_required = 'policies.view_comparativo'

    def post(self, request, pk):
        vehiculo = get_object_or_404(limitar(Vehiculo.objects, request.user), pk=pk)
        texto_valor = str(request.POST.get('soat_valor') or '').strip()
        texto_fecha = str(request.POST.get('soat_vencimiento') or '').strip()
        valor = None
        if texto_valor:
            valor = _leer_valor(texto_valor)
            if valor is None:
                return JsonResponse({'error': 'El valor del SOAT debe ser un número mayor que cero'}, status=400)
        fecha = None
        if texto_fecha:
            try:
                fecha = date.fromisoformat(texto_fecha)
            except ValueError:
                return JsonResponse({'error': 'La fecha de vencimiento del SOAT no es válida'}, status=400)
            hoy = timezone.localdate()
            if not (hoy.replace(year=hoy.year - 2) <= fecha <= hoy.replace(year=hoy.year + 2)):
                return JsonResponse({'error': 'Revisa la fecha de vencimiento del SOAT: está muy lejos de hoy'}, status=400)
        campos = ['soat_valor', 'soat_vencimiento']
        vehiculo.soat_valor, vehiculo.soat_vencimiento = valor, fecha
        if 'inicio_vigencia' in request.POST:
            texto_inicio = str(request.POST.get('inicio_vigencia') or '').strip()
            inicio = None
            if texto_inicio:
                try:
                    inicio = date.fromisoformat(texto_inicio)
                except ValueError:
                    return JsonResponse({'error': 'La fecha de inicio de vigencia de la póliza no es válida'}, status=400)
                hoy = timezone.localdate()
                if abs((inicio - hoy).days) > 366:
                    return JsonResponse({'error': 'Revisa la fecha de inicio de vigencia de la póliza: está muy lejos de hoy'}, status=400)
            vehiculo.inicio_vigencia = inicio
            campos.append('inicio_vigencia')
        vehiculo.save(update_fields=campos)
        return JsonResponse({'ok': True, 'soat': soat(vehiculo)})


class ComparativoPdfView(StrictPermissionMixin, View):
    """El PDF del comparativo tal como va adjunto en el correo (mismo diseño de «Imprimir»)."""
    permission_required = 'policies.view_comparativo'

    def get(self, request, pk):
        vehiculo = get_object_or_404(limitar(Vehiculo.objects, request.user), pk=pk)
        pdf = correo.pdf_comparativo(request, vehiculo, solo_diferencias=request.GET.get('solo_diferencias') == '1')
        respuesta = HttpResponse(pdf, content_type='application/pdf')
        respuesta['Content-Disposition'] = f'inline; filename="Comparativo {vehiculo.placa}.pdf"'
        return respuesta


class ComparativoCorreoView(StrictPermissionMixin, View):
    """«Armar correo»: GET devuelve el correo armado con la plantilla para revisarlo; POST lo envía."""
    permission_required = 'policies.send_cotizacion_correo'

    @staticmethod
    def _cotizaciones(vehiculo):
        """Las más baratas del ranking, para la sección «Cotizaciones que se adjuntan» de la ventana."""
        resultado = construir(vehiculo)
        return [{k: v for k, v in c.items() if k != 'documento'}
                for c in correo.cotizaciones_a_adjuntar(resultado['filas'], vehiculo.placa, resultado['actual'])]

    @staticmethod
    def _actual(nombre, manual, portal=None):
        aseguradoras = list(Aseguradora.objects.filter(is_active=True).order_by('name').values('id', 'name'))
        return {'nombre': nombre or '', 'manual': bool(manual), 'portal': bool(portal),
                'id': next((a['id'] for a in aseguradoras if a['name'] == nombre), None),
                'aseguradoras': [{'id': a['id'], 'nombre': a['name']} for a in aseguradoras]}

    def _guardar_actual(self, request, vehiculo):
        """El asesor indica la aseguradora actual (o la quita: vuelve a valer lo que digan los portales y las pólizas)."""
        avisada = aviso_asegurado(vehiculo)
        if avisada:
            return JsonResponse({'error': _ya_avisada(avisada)}, status=400)
        valor = request.POST.get('aseguradora_id') or ''
        aseguradora = None
        if valor:
            aseguradora = Aseguradora.objects.filter(pk=valor, is_active=True).first() if valor.isdigit() else None
            if aseguradora is None:
                return JsonResponse({'error': 'Esa aseguradora no existe o no está activa.'}, status=400)
        vehiculo.aseguradora_actual = aseguradora
        vehiculo.aseguradora_actual_en = timezone.now() if aseguradora else None
        vehiculo.save(update_fields=['aseguradora_actual', 'aseguradora_actual_en'])
        resultado = construir(vehiculo)
        cotizaciones = correo.cotizaciones_a_adjuntar(resultado['filas'], vehiculo.placa, resultado['actual'])
        return JsonResponse({'ok': True, 'cotizaciones': [{k: v for k, v in c.items() if k != 'documento'} for c in cotizaciones],
                             'actual': self._actual(resultado['actual'], resultado.get('actual_manual'), resultado['actual_portal'])})

    def get(self, request, pk):
        if request.GET.get('cotizacion_pdf') or request.GET.get('portal_pdf'):
            # Ver el PDF (subido o del portal): se sirve por aquí (con permiso), nunca por un enlace público de /media.
            if request.GET.get('portal_pdf'):
                origen = get_object_or_404(limitar(Cotizacion.objects.select_related('aseguradora', 'vehiculo'), request.user), pk=request.GET['portal_pdf'], vehiculo_id=pk)
                archivo = origen.pdf
            else:
                origen = get_object_or_404(limitar(ValorExterno.objects.select_related('aseguradora', 'vehiculo'), request.user), pk=request.GET['cotizacion_pdf'], vehiculo_id=pk)
                archivo = origen.documento
            if not archivo:
                raise Http404
            return FileResponse(archivo.open('rb'), content_type='application/pdf', filename=correo.nombre_pdf_cotizacion(origen.vehiculo.placa, origen.aseguradora.name))
        vehiculo = get_object_or_404(limitar(Vehiculo.objects.select_related('tomador', 'zona_circulacion__departamento'), request.user), pk=pk)
        plantilla = correo.plantilla_para(vehiculo, request.GET.get('plantilla'))
        if plantilla is None:
            return JsonResponse({'error': 'No hay plantillas de correo activas. Créelas en Configuraciones › Plantillas de correo.'})
        armado = correo.armar(plantilla, vehiculo, request.user)
        solo = '?solo_diferencias=1' if request.GET.get('solo_diferencias') == '1' else ''
        enviados = [self._enviado(c) for c in CorreoEnviado.objects.filter(vehiculo=vehiculo).select_related('enviado_por')[:5]]
        en_horario = horario_habil.en_horario()
        envios = correo.envios_de(vehiculo.pk)
        return JsonResponse({
            'plantillas': [{'id': p.pk, 'nombre': p.nombre, 'predeterminada': p.predeterminada}
                           for p in PlantillaCorreo.objects.filter(is_active=True, tipo_seguro='autos').order_by('-predeterminada', 'nombre')],
            'plantilla_id': plantilla.pk,
            'de': armado['de'],
            'para': ', '.join(armado['para']),
            'cc': ', '.join(armado['cc']),
            'asunto': armado['asunto'],
            'html': armado['html'],
            'avisos': armado['avisos'] + ([f'Esta cotización ya tiene {envios} correos enviados o pendientes de envío: es el máximo '
                                            f'({correo.MAX_ENVIOS_POR_COTIZACION}), no se puede enviar otro.']
                                           if envios >= correo.MAX_ENVIOS_POR_COTIZACION else []),
            'envios': envios,
            'max_envios': correo.MAX_ENVIOS_POR_COTIZACION,
            'adjunto': armado['adjunto'],
            'cotizaciones': [{k: v for k, v in c.items() if k != 'documento'} for c in armado['cotizaciones']],
            # Selector «Aseguradora actual del vehículo»: habilita adjuntar el PDF de su renovación.
            'actual': self._actual(armado['actual'], armado['actual_manual'], armado['actual_portal']),
            'pdf_url': reverse('vehiculo_comparativo_pdf', args=[vehiculo.pk]) + solo,
            'puede_enviar': bool(plantilla.cuenta and plantilla.cuenta.is_active and plantilla.cuenta.clave),
            'enviados': enviados,
            'puede_cancelar': request.user.has_perm('policies.cancel_correoenviado'),
            # Fuera del horario hábil el correo no sale: queda programado para la siguiente hora hábil.
            'horario': {'en_horario': en_horario, 'texto': horario_habil.texto_horario(),
                        'siguiente': '' if en_horario else horario_habil.texto_fecha(horario_habil.siguiente_hora_habil())},
        })

    @staticmethod
    def _enviado(c):
        momento = c.enviado_en if c.estado == 'enviado' and c.enviado_en else (
            c.programado_para if c.estado == 'programado' and c.programado_para else c.created_at)
        return {
            'id': c.pk, 'fecha': momento.astimezone(horario_habil.TZ_COLOMBIA).strftime('%d/%m/%Y %H:%M'),
            'programado': horario_habil.texto_fecha(c.programado_para) if c.estado == 'programado' and c.programado_para else '',
            'para': c.para, 'estado': c.estado, 'estado_display': c.get_estado_display(),
            'por': (c.enviado_por.names or c.enviado_por.username) if c.enviado_por else '',
        }

    def post(self, request, pk):
        vehiculo = get_object_or_404(limitar(Vehiculo.objects.select_related('tomador'), request.user), pk=pk)
        accion = request.POST.get('action')
        if accion in ('subir_cotizacion', 'quitar_cotizacion'):
            return self._cotizacion_manual(request, vehiculo, accion)
        if accion == 'aseguradora_actual':
            return self._guardar_actual(request, vehiculo)
        if accion == 'cancelar_correo':
            if not request.user.has_perm('policies.cancel_correoenviado'):
                return JsonResponse({'error': 'Su perfil no cuenta con el permiso para cancelar envíos.'}, status=403)
            registro = CorreoEnviado.objects.filter(pk=request.POST.get('id'), vehiculo=vehiculo).first()
            if registro is None or not correo.cancelar(registro, request.user):
                return JsonResponse({'error': 'Ese correo ya no está programado (ya salió o se canceló).'}, status=400)
            return JsonResponse({'ok': True, 'enviados': [self._enviado(c) for c in CorreoEnviado.objects.filter(
                vehiculo=vehiculo).select_related('enviado_por')[:5]]})
        plantilla = correo.plantilla_para(vehiculo, request.POST.get('plantilla'))
        if plantilla is None:
            return JsonResponse({'error': 'No hay plantillas de correo activas.'}, status=400)
        if correo.envios_de(vehiculo.pk) >= correo.MAX_ENVIOS_POR_COTIZACION:  # antes de armar los PDF (se vuelve a revisar al guardar)
            return JsonResponse({'error': f'Esta cotización ya tiene {correo.MAX_ENVIOS_POR_COTIZACION} correos enviados o pendientes '
                                          'de envío, que es el máximo. Revise en Cotizador › Seguimiento de correos si alguno sobra y cancélelo.'}, status=400)
        try:
            pdf = None
            if plantilla.adjuntar_pdf:
                pdf = correo.pdf_comparativo(request, vehiculo, solo_diferencias=request.POST.get('solo_diferencias') == '1')
            # PDF de la renovación de la aseguradora actual: llega con el envío y no se guarda en el sistema.
            renovacion = request.FILES.get('renovacion_pdf')
            renovacion_pdf = correo.leer_pdf_subido(renovacion).read() if renovacion else None
            registro = correo.programar(plantilla, vehiculo, request.user, request.POST.get('para', ''),
                                        request.POST.get('cc', ''), request.POST.get('asunto', ''), pdf=pdf,
                                        renovacion_pdf=renovacion_pdf)
        except correo.CorreoError as e:
            return JsonResponse({'error': str(e)}, status=400)
        destino = registro.para + (f' (CC {registro.cc})' if registro.cc else '')
        if registro.estado == 'programado':
            return JsonResponse({'ok': True, 'programado': True, 'mensaje': (
                f'Fuera del horario hábil: el correo a {destino} quedó programado y sale el '
                f'{horario_habil.texto_fecha(registro.programado_para)}')})
        return JsonResponse({'ok': True, 'mensaje': f'Correo enviado a {destino}.'})

    def _cotizacion_manual(self, request, vehiculo, accion):
        """Sube o quita el PDF de la cotización de una de las más baratas: de un valor manual (tipo 'manual') o de una
        cotización de bot cuyo PDF no bajó del portal o se quiere cambiar (tipo 'bot')."""
        if request.POST.get('tipo') == 'bot':
            origen = Cotizacion.objects.select_related('aseguradora').filter(pk=request.POST.get('ref_id'), vehiculo=vehiculo).first()
            campo = 'pdf'
        else:
            origen = ValorExterno.objects.select_related('aseguradora').filter(
                pk=request.POST.get('ref_id') or request.POST.get('valor_id'), vehiculo=vehiculo).first()
            campo = 'documento'
        if origen is None:
            return JsonResponse({'error': 'Ese valor ya no existe: vuelva a abrir el correo.'}, status=404)
        nombre = origen.aseguradora.name
        actual = getattr(origen, campo)
        if accion == 'subir_cotizacion':
            try:
                archivo = correo.leer_pdf_subido(request.FILES.get('archivo'))
            except correo.CorreoError as e:
                return JsonResponse({'error': str(e)}, status=400)
            if actual:
                actual.delete(save=False)
            if campo == 'pdf':
                origen.pdf_descargado_en = timezone.now()
            getattr(origen, campo).save('cotizacion.pdf', archivo, save=True)
            registrar_evento(vehiculo, 'valor', '', f'{nombre}: PDF de la cotización adjuntado',
                             'Para el correo al cliente', request.user)
        else:
            if actual:
                actual.delete(save=True)
            registrar_evento(vehiculo, 'valor', f'{nombre}: PDF de la cotización', 'Quitado', 'Correo al cliente', request.user)
        return JsonResponse({'ok': True, 'cotizaciones': self._cotizaciones(vehiculo)})


class ComparativoValorBotView(StrictPermissionMixin, View):
    """Corrige el valor que trajo el bot (p. ej. un descuento que la aseguradora anunció después de cotizar). La fila
    sigue siendo del bot, con su plan y su PDF; el valor del bot no se borra (queda de referencia en `Cotizacion.ajustes`
    y en el historial). Escribir de nuevo el valor del bot quita la corrección."""
    permission_required = 'policies.add_valor_externo'

    def post(self, request, pk, cotizacion_id):
        vehiculo = get_object_or_404(limitar(Vehiculo.objects, request.user), pk=pk)
        cotizacion = Cotizacion.objects.filter(pk=cotizacion_id, vehiculo=vehiculo, estado_bot='completado').first()
        clave = request.POST.get('clave', '')
        fila = next((f for f in construir(vehiculo)['filas']
                     if f.get('cotizacion_id') == cotizacion_id and f['origen'] == 'bot' and f.get('clave', '') == clave), None)
        if cotizacion is None or fila is None:
            return JsonResponse({'error': 'Ese valor del bot ya no está en el comparativo: recargue la página.'}, status=404)
        valor = _leer_valor(request.POST.get('valor'))
        if valor is None:
            return JsonResponse({'error': 'El valor debe ser un número mayor que cero.'}, status=400)
        if valor == fila['valor']:
            return JsonResponse({'ok': True})
        del_bot = fila.get('valor_bot') or fila['valor']
        ajustes = dict(cotizacion.ajustes or {})
        if valor == del_bot:
            ajustes.pop(clave, None)  # vuelve al valor del bot
        else:
            ajustes[clave] = int(valor)
        cotizacion.ajustes = ajustes
        cotizacion.save(update_fields=['ajustes'])
        registrar_evento(vehiculo, 'valor', f'{fila["aseguradora"]}: {fila["valor_fmt"]}', f'{fila["aseguradora"]}: {dinero(valor)}',
                         ('Vuelve al valor que trajo el bot' if valor == del_bot else
                          f'Valor del bot corregido en el comparativo (el bot trajo {dinero(del_bot)})'), request.user)
        return JsonResponse({'ok': True})


class ComparativoValorManualView(StrictPermissionMixin, View):
    """Corrige o elimina el valor manual (aseguradora sin bot) que muestra el comparativo.

    Corregir registra un valor nuevo (el anterior queda como historial y el comparativo toma el más reciente);
    eliminar borra todos los valores manuales de esa aseguradora para el vehículo, para que no reaparezca uno viejo.
    Las dos acciones quedan en el historial del vehículo."""
    permission_required = 'policies.add_valor_externo'

    def post(self, request, pk, valor_id):
        vehiculo = get_object_or_404(limitar(Vehiculo.objects, request.user), pk=pk)
        actual = ValorExterno.objects.select_related('aseguradora').filter(pk=valor_id, vehiculo=vehiculo).first()
        if actual is None:
            return JsonResponse({'error': 'Ese valor ya no existe: recargue el comparativo.'}, status=404)
        aseguradora = actual.aseguradora
        accion = request.POST.get('action')
        # Seguros del Estado / AXA: la fila «Integral» / «VIP» es el segundo valor (`valor_2`) del mismo registro.
        planes = PLANES_A_MANO.get(aseguradora.name)
        segundo = request.POST.get('campo') == 'valor_2' and bool(planes) and actual.valor_2 is not None
        nombre = f'{aseguradora.name} {planes[1 if segundo else 0]}' if planes and not actual.sin_condiciones else aseguradora.name
        valor_fila = actual.valor_2 if segundo else actual.valor
        if valor_fila is None and not actual.sin_condiciones:
            return JsonResponse({'error': 'Ese valor ya no existe: recargue el comparativo.'}, status=404)
        anterior = 'Sin condiciones' if actual.sin_condiciones else dinero(valor_fila)
        if accion == 'editar':
            valor = _leer_valor(request.POST.get('valor'))
            if valor is None:
                return JsonResponse({'error': 'El valor debe ser un número mayor que cero.'}, status=400)
            if valor == valor_fila:
                return JsonResponse({'ok': True})
            ValorExterno.objects.create(vehiculo=vehiculo, aseguradora=aseguradora,
                                        valor=actual.valor if segundo else valor, valor_2=valor if segundo else actual.valor_2,
                                        asesor=request.user, documento=actual.documento.name or None)
            registrar_evento(vehiculo, 'valor', f'{nombre}: {anterior}', f'{nombre}: {dinero(valor)}',
                             'Valor manual corregido en el comparativo', request.user)
        elif accion == 'eliminar' and planes and (actual.valor if segundo else actual.valor_2):
            # Quitar solo un plan (Elite o Integral, Plus o VIP): queda el otro (registro nuevo, el anterior es historial).
            ValorExterno.objects.create(vehiculo=vehiculo, aseguradora=aseguradora, valor=actual.valor if segundo else None,
                                        valor_2=None if segundo else actual.valor_2,
                                        asesor=request.user, documento=actual.documento.name or None)
            registrar_evento(vehiculo, 'valor', f'{nombre}: {anterior}', 'Eliminado',
                             'Valor manual eliminado del comparativo', request.user)
        elif accion == 'eliminar':
            with transaction.atomic():
                de_la_solicitud_actual(ValorExterno.objects.filter(vehiculo=vehiculo, aseguradora=aseguradora)).delete()
                registrar_evento(vehiculo, 'valor', f'{nombre}: {anterior}', 'Eliminado',
                                 'Valor manual eliminado del comparativo', request.user)
        else:
            return JsonResponse({'error': 'No ha seleccionado ninguna opción'}, status=400)
        return JsonResponse({'ok': True})

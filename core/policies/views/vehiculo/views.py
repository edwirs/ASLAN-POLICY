import json
from datetime import date

from django.db.models import F, Max
from django.http import HttpResponse
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.views.generic import TemplateView
from django.views.decorators.gzip import gzip_page

from core.tenants.estado import modulo_activo
from core.policies.choices import MOTIVO_NO_COMPRO
from core.policies.models import Aseguradora, Cotizacion, Poliza, ValorExterno, Vehiculo
from core.policies.services.alcance import CAMBIAR_RESPONSABLE, limitar, ve_todas
from core.policies.services.bots import BOTS_DISPONIBLES
from core.policies.services.comparativo import aseguradoras_sin_bot, inicio_automatico
from core.policies.services.etapas import ETAPAS, etapa_de, etapas_por_vehiculo
from core.policies.services.polizas import registrar_evento
from core.policies.services.proceso import EN_CURSO, PLANES_A_MANO, avisos_asegurado, marcas_actual, resumen_por_vehiculo
from core.policies.services.solicitud_actual import de_la_solicitud_actual
from core.security.mixins import GroupPermissionMixin
from core.user.models import User

MODULE_NAME = 'Cotizador'



def _fila(vehiculo):
    """Lo que necesita la tabla de solicitudes (static/vehiculo/js/list.js), sin la ficha completa del cliente."""
    tomador = vehiculo.tomador
    return {
        'id': vehiculo.id,
        'placa': vehiculo.placa,
        'marca': vehiculo.marca,
        'clase': vehiculo.clase,
        'modelo': vehiculo.modelo,
        'es_cero_km': vehiculo.es_cero_km,
        'zona_circulacion': str(vehiculo.zona_circulacion),
        'created_at': vehiculo.created_at.strftime('%Y-%m-%d %H:%M'),
        'soat_valor': int(vehiculo.soat_valor) if vehiculo.soat_valor is not None else None,
        'soat_vencimiento': vehiculo.soat_vencimiento.strftime('%Y-%m-%d') if vehiculo.soat_vencimiento else None,
        'inicio_vigencia': vehiculo.inicio_vigencia.strftime('%Y-%m-%d') if vehiculo.inicio_vigencia else None,
        'tomador': {
            'names': tomador.names,
            'dni': tomador.dni,
            'document_type': {'abbreviation': tomador.document_type.abbreviation} if tomador.document_type else None,
            'mobile': tomador.mobile,
            'phone': tomador.phone,
            'email': tomador.email,
            'email_secundario': tomador.email_secundario,
        },
    }


# Los datos de la tabla (JSON) viajan comprimidos: con miles de filas pesan ~10 veces menos.
@method_decorator(gzip_page, name='post')
class VehiculoListView(GroupPermissionMixin, TemplateView):
    template_name = 'vehiculo/list.html'
    permission_required = 'policies.view_vehiculo'

    def post(self, request, *args, **kwargs):
        if not request.user.has_perm(self.permission_required):  # el mixin solo lo revisa al abrir la página
            return HttpResponse(json.dumps({'error': 'Tu perfil no puede ver las solicitudes.'}), content_type='application/json', status=403)
        data = {}
        action = request.POST.get('action')
        try:
            if action == 'search':
                data = []
                # Todo en pocas consultas (no una por fila) y solo los datos que pinta la tabla: con miles de
                # vehículos la respuesta completa de toJSON() pesaba varios MB.
                vehiculos = list(limitar(Vehiculo.objects.select_related('tomador__document_type', 'zona_circulacion__departamento', 'responsable'), request.user))
                resumenes = resumen_por_vehiculo(vehiculos)
                # Aseguradoras sin ningún valor (ni del bot ni a mano), por vehículo: la modal del comparativo las
                # ofrece para registrarlas (sin bot que nadie informó, y con bot que falló o no se cotizó).
                sin_bot = aseguradoras_sin_bot()
                activas = list(Aseguradora.objects.filter(is_active=True).order_by('name'))
                # Cualquier cotización completada cuenta como valor del bot (el comparativo usa la más reciente que lo trajo).
                con_valor_bot = set(de_la_solicitud_actual(Cotizacion.objects.filter(vehiculo__in=vehiculos, estado_bot='completado'))
                                    .values_list('vehiculo_id', 'aseguradora_id').distinct())
                con_bot = {a.name: a.pk for a in Aseguradora.objects.filter(is_active=True, name__in=list(BOTS_DISPONIBLES))}
                # «Sin condiciones» registrado a mano cuenta como respondida (no se vuelve a pedir), pero no como valor.
                registradas, con_valor_manual = {}, set()
                for vehiculo_id, aseguradora_id, sin_cond in (de_la_solicitud_actual(ValorExterno.objects.filter(vehiculo__in=vehiculos))
                                                              .values_list('vehiculo_id', 'aseguradora_id', 'sin_condiciones').distinct()):
                    registradas.setdefault(vehiculo_id, set()).add(aseguradora_id)
                    if not sin_cond:
                        con_valor_manual.add(vehiculo_id)
                avisadas = avisos_asegurado(vehiculos)  # el portal ya dijo con quién está asegurado: no se puede marcar otra
                marcadas = marcas_actual(vehiculos, avisadas)  # o ya la marcó un asesor: tampoco se puede marcar otra
                etapas = etapas_por_vehiculo(vehiculos)
                # Con póliza vigente el inicio de la nueva vigencia sale solo; sin ella la modal lo pide (solicitud nueva).
                fin_poliza = dict(Poliza.objects.filter(vehiculo__in=vehiculos, estado='generada', tomador=F('vehiculo__tomador')).values('vehiculo_id')
                                  .annotate(fin=Max('fecha_renovacion')).values_list('vehiculo_id', 'fin'))
                ver_responsable = ve_todas(request.user)
                for vehiculo in vehiculos:
                    item = _fila(vehiculo)
                    if ver_responsable:
                        item['responsable'] = (vehiculo.responsable.names or vehiculo.responsable.username) if vehiculo.responsable else ''
                        item['responsable_id'] = vehiculo.responsable_id
                    item['etapa'] = etapas[vehiculo.pk]
                    item['ultima_cotizacion'] = etapas[vehiculo.pk]['ultima_cotizacion']
                    item['tiene_valor_externo'] = vehiculo.pk in con_valor_manual
                    item['inicio_automatico'] = inicio_automatico(fin_poliza.get(vehiculo.pk)) is not None
                    item['proceso'] = resumenes[vehiculo.pk]
                    # A qué aseguradoras se les puede registrar valor a mano: sin bot, o con bot que no trajo valor.
                    completadas = {d['aseguradora'] for d in resumenes[vehiculo.pk]['detalle'] if d['estado_bot'] == 'completado'}
                    trabajando = {d['aseguradora'] for d in resumenes[vehiculo.pk]['detalle'] if d['estado_bot'] in EN_CURSO}
                    manuales = registradas.get(vehiculo.pk, set())
                    item['aseguradora_avisada'] = avisadas.get(vehiculo.pk)
                    item['aseguradora_marcada'] = marcadas.get(vehiculo.pk)
                    actual = item['aseguradora_avisada'] or item['aseguradora_marcada']
                    item['externas_faltantes'] = [
                        {'id': a.pk, 'nombre': a.name} for a in activas
                        if a.pk not in manuales and (vehiculo.pk, a.pk) not in con_valor_bot and a.name not in trabajando
                        and a.name != actual]  # la actual no se vuelve a pedir
                    item['valor_manual_ids'] = [a.pk for a in sin_bot] + [pk for nombre, pk in con_bot.items() if nombre not in completadas]
                    data.append(item)
            elif action in ('no_compro', 'deshacer_no_compro'):
                data = self._no_compro(request, action)
            elif action == 'responsable':
                data = self._cambiar_responsable(request)
            else:
                data['error'] = 'No ha seleccionado ninguna opción'
        except Exception as e:
            data['error'] = str(e)
        return HttpResponse(json.dumps(data), content_type='application/json')

    @staticmethod
    def _cambiar_responsable(request):
        """Pasa la solicitud a otro usuario: desde ese momento la ve él (y quien pueda ver las de todos)."""
        if not request.user.has_perm(CAMBIAR_RESPONSABLE):
            return {'error': 'Tu perfil no puede cambiar el responsable de una solicitud.'}
        vehiculo = limitar(Vehiculo.objects.select_related('responsable'), request.user).get(pk=request.POST.get('id'))
        nuevo = User.objects.filter(pk=request.POST.get('responsable') or 0, is_active=True).first()
        if nuevo is None:
            return {'error': 'Elige el usuario que queda como responsable.'}
        if nuevo.pk != vehiculo.responsable_id:
            anterior = vehiculo.responsable
            vehiculo.responsable = nuevo
            vehiculo.save(update_fields=['responsable'])
            registrar_evento(vehiculo, 'responsable', (anterior.names or anterior.username) if anterior else 'Sin responsable',
                             nuevo.names or nuevo.username, '', request.user)
        return {'ok': True}

    @staticmethod
    def _no_compro(request, action):
        """«El cliente no compró»: cierra la cotización sin póliza (no bloquea la placa; se puede volver a cotizar)."""
        if not request.user.has_perm('policies.add_poliza'):
            return {'error': 'Tu perfil no puede registrar la decisión del cliente.'}
        vehiculo = limitar(Vehiculo.objects, request.user).get(pk=request.POST.get('id'))
        if action == 'deshacer_no_compro':
            anterior = vehiculo.get_no_compro_motivo_display() or 'No compró'
            vehiculo.no_compro_fecha, vehiculo.no_compro_motivo, vehiculo.no_compro_nota = None, '', ''
            vehiculo.save(update_fields=['no_compro_fecha', 'no_compro_motivo', 'no_compro_nota'])
            registrar_evento(vehiculo, 'decision', anterior, 'Vuelve a esperar decisión', '', request.user)
            return {'etapa': etapa_de(vehiculo)}
        motivo = request.POST.get('motivo', '')
        if motivo not in dict(MOTIVO_NO_COMPRO):
            return {'error': 'Elige el motivo por el que el cliente no compró.'}
        vehiculo.no_compro_fecha = date.today()
        vehiculo.no_compro_motivo = motivo
        vehiculo.no_compro_nota = request.POST.get('nota', '').strip()[:300]
        vehiculo.save(update_fields=['no_compro_fecha', 'no_compro_motivo', 'no_compro_nota'])
        registrar_evento(vehiculo, 'decision', 'Esperando decisión', f'No compró: {vehiculo.get_no_compro_motivo_display()}',
                         vehiculo.no_compro_nota, request.user)
        return {'etapa': etapa_de(vehiculo)}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Solicitudes de Cotización'
        context['module_name'] = MODULE_NAME
        context['create_url'] = reverse_lazy('solicitud_cotizacion_create')
        context['list_url'] = reverse_lazy('vehiculo_list')
        user = self.request.user
        context['ve_todas'] = ve_todas(user)
        # Usuarios a los que se les puede pasar una solicitud (solo si este usuario puede hacerlo).
        context['responsables'] = ([{'id': u.pk, 'nombre': u.names or u.username} for u in User.objects.filter(is_active=True).order_by('names', 'username')]
                                   if user.has_perm(CAMBIAR_RESPONSABLE) else [])
        context['puede_comparar'] = user.has_perm('policies.view_comparativo')
        context['puede_registrar_valores'] = user.has_perm('policies.add_valor_externo')
        context['puede_registrar_poliza'] = user.has_perm('policies.add_poliza') and modulo_activo(self.request, 'cartera')
        context['aseguradoras_manual'] = [(a, a.name in BOTS_DISPONIBLES, '|'.join(PLANES_A_MANO.get(a.name, ())))
                                          for a in Aseguradora.objects.filter(is_active=True).order_by('name')]
        context['guardar_url_plantilla'] = reverse('vehiculo_comparativo_valores', args=[0])
        context['comparativo_url_plantilla'] = reverse('vehiculo_comparativo', args=[0])
        context['soat_url_plantilla'] = reverse('vehiculo_comparativo_soat', args=[0])
        context['etapas'] = [(e[0], e[1]) for e in ETAPAS]
        context['motivos_no_compro'] = MOTIVO_NO_COMPRO
        return context

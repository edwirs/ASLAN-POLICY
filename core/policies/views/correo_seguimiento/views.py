"""Seguimiento de correos: todos los correos de cotización (la cola y su historial) con su estado, para ver qué salió,
qué sigue pendiente de envío y qué falló."""
import json
import re
from datetime import datetime, timedelta

from django.http import HttpResponse
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.gzip import gzip_page
from django.views.generic import TemplateView

from django.db.models import Count, Exists, OuterRef

from core.policies.models import CorreoAdjunto, CorreoEnviado
from core.policies.services import correo, horario_habil
from core.policies.services.alcance import limitar
from core.security.mixins import StrictPermissionMixin

MODULE_NAME = 'Cotizador'

# Estado guardado -> (grupo del filtro, cómo se muestra, color). «Programado» y «Enviando» son «Pendiente de envío».
ESTADOS = {
    'programado': ('pendiente', 'Pendiente de envío', 'warning'),
    'enviando': ('pendiente', 'Enviando…', 'info'),
    'enviado': ('enviado', 'Enviado', 'success'),
    'error': ('error', 'Error', 'danger'),
    'cancelado': ('cancelado', 'Cancelado', 'secondary'),
}
# Acción -> (permiso, función que la hace). Cada una revisa también el estado del correo (services/correo.py).
ACCIONES = {
    'cancelar': 'policies.cancel_correoenviado',
    'enviar_ahora': 'policies.send_correoenviado_ahora',
    'destinatarios': 'policies.change_correoenviado',
    'reprogramar': 'policies.reprogram_correoenviado',
    'reintentar': 'policies.retry_correoenviado',
    'reenviar': 'policies.resend_correoenviado',
}
FILTROS = (('todos', 'Todos'), ('pendiente', 'Pendientes de envío'), ('enviado', 'Enviados'), ('error', 'Con error'),
           ('cancelado', 'Cancelados'))


def _fecha(momento):
    return momento.astimezone(horario_habil.TZ_COLOMBIA).strftime('%Y-%m-%d %H:%M') if momento else None


def _usuario(usuario):
    return (usuario.names or usuario.username) if usuario else ''


def _correos_cliente(tomador):
    correos = []
    for valor in ((tomador.email, tomador.email_secundario) if tomador else ()):
        for parte in re.split(r'[,;\s]+', valor or ''):
            if parte and parte.lower() not in [x.lower() for x in correos]:
                correos.append(parte)
    return correos


def _envios_por_vehiculo(ids):
    """{vehiculo_id: correos que cuentan para el límite}, en una sola consulta."""
    filas = (CorreoEnviado.objects.filter(vehiculo_id__in=set(ids), estado__in=correo.ESTADOS_QUE_CUENTAN)
             .order_by().values('vehiculo_id').annotate(n=Count('id')))  # sin order_by el orden del modelo parte el GROUP BY
    return {f['vehiculo_id']: f['n'] for f in filas}


def _fila(c, envios=None):
    grupo, nombre, color = ESTADOS.get(c.estado, ('todos', c.get_estado_display(), 'secondary'))
    tomador = c.vehiculo.tomador
    return {
        'id': c.pk,
        'creado': _fecha(c.created_at),
        'placa': c.vehiculo.placa,
        'vehiculo_id': c.vehiculo_id,
        'cliente': tomador.names if tomador else '',
        # Los correos que el cliente tiene registrados (Email y Otro correo): para elegir a cuáles reenviar.
        'correos_cliente': _correos_cliente(tomador),
        # Correos de la cotización que cuentan para el límite (enviados y pendientes) y el máximo.
        'envios': (envios if envios is not None else _envios_por_vehiculo([c.vehiculo_id])).get(c.vehiculo_id, 0),
        'max_envios': correo.MAX_ENVIOS_POR_COTIZACION,
        'para': c.para,
        'cc': c.cc,
        'asunto': c.asunto,
        'estado': c.estado,
        'grupo': grupo,
        'estado_nombre': nombre,
        'color': color,
        'programado': horario_habil.texto_fecha(c.programado_para) if c.estado == 'programado' and c.programado_para else '',
        'enviado_en': _fecha(c.enviado_en),
        'error_envio': c.error,  # no «error»: esa clave es la de una falla de la consulta
        'intentos': c.intentos,
        'por': _usuario(c.enviado_por),
        'programado_iso': (c.programado_para.astimezone(horario_habil.TZ_COLOMBIA).strftime('%Y-%m-%dT%H:%M')
                           if c.estado == 'programado' and c.programado_para else ''),
        'sin_adjuntos': bool(c.adjunto) and not getattr(c, 'tiene_adjuntos', True),
        # Reenviar: solo un enviado cuyos adjuntos aún se guardan (correo.DIAS_ADJUNTOS_ENVIADO días).
        'reenviable': (c.estado == 'enviado' and bool(c.enviado_en)
                       and c.enviado_en >= timezone.now() - timedelta(days=correo.DIAS_ADJUNTOS_ENVIADO)
                       and (not c.adjunto or getattr(c, 'tiene_adjuntos', True))),
        'reenviable_hasta': (_fecha(c.enviado_en + timedelta(days=correo.DIAS_ADJUNTOS_ENVIADO))[:10]
                             if c.estado == 'enviado' and c.enviado_en else ''),
        'cuenta': c.cuenta.correo if c.cuenta else c.remitente,
    }


def _frase(texto):
    """Cierra con punto sin duplicarlo («… a las 8:00 a. m.» ya termina en punto)."""
    return texto if texto.endswith('.') else texto + '.'


def _cuerpo_sin_imagenes(html):
    """El cuerpo guardado: las imágenes incrustadas (cid:) no se pueden mostrar fuera del correo, se quitan."""
    return re.sub(r'<img\b[^>]*src=["\']cid:[^"\']*["\'][^>]*>', '', html or '', flags=re.I)


@method_decorator(gzip_page, name='post')
class CorreoSeguimientoView(StrictPermissionMixin, TemplateView):
    template_name = 'correo_seguimiento/list.html'
    permission_required = 'policies.view_correoenviado'

    def post(self, request, *args, **kwargs):
        accion = request.POST.get('action')
        data = {}
        try:
            if accion == 'search':
                correos = (limitar(CorreoEnviado.objects, request.user).select_related('vehiculo__tomador', 'enviado_por', 'cuenta')
                           .annotate(tiene_adjuntos=Exists(CorreoAdjunto.objects.filter(correo=OuterRef('pk'))))
                           .order_by('-created_at', '-id'))
                correos = list(correos)
                envios = _envios_por_vehiculo([c.vehiculo_id for c in correos])
                data = [_fila(c, envios) for c in correos]
            elif accion == 'detalle':
                c = (limitar(CorreoEnviado.objects, request.user).select_related('vehiculo__tomador', 'enviado_por', 'cuenta')
                     .annotate(tiene_adjuntos=Exists(CorreoAdjunto.objects.filter(correo=OuterRef('pk')))).get(pk=request.POST.get('id')))
                data = {**_fila(c), 'html': _cuerpo_sin_imagenes(c.html),
                        'adjuntos': [a.strip() for a in (c.adjunto or '').split(',') if a.strip()]}
            elif accion in ACCIONES:
                if not request.user.has_perm(ACCIONES[accion]):
                    data['error'] = 'Su perfil no cuenta con el permiso para esta acción.'
                else:
                    c = limitar(CorreoEnviado.objects, request.user).select_related('vehiculo', 'cuenta', 'enviado_por').get(pk=request.POST.get('id'))
                    data = self._accion(request, accion, c)
            else:
                data['error'] = 'No ha seleccionado ninguna opción'
        except correo.CorreoError as e:
            data = {'error': str(e)}
        except CorreoEnviado.DoesNotExist:
            data = {'error': 'Ese correo ya no existe.'}
        except Exception as e:
            data = {'error': str(e)}
        return HttpResponse(json.dumps(data), content_type='application/json')

    @staticmethod
    def _accion(request, accion, c):
        """Hace la acción y devuelve {'ok', 'mensaje'} (o {'error'})."""
        if accion == 'cancelar':
            if not correo.cancelar(c, request.user):
                return {'error': correo.NO_PENDIENTE}
            return {'ok': True, 'mensaje': 'Envío cancelado.'}
        if accion == 'enviar_ahora':
            correo.enviar_ahora(c, request.user)
            return {'ok': True, 'mensaje': f'Correo enviado a {c.para}.'}
        if accion == 'destinatarios':
            correo.corregir_destinatarios(c, request.POST.get('para', ''), request.POST.get('cc', ''), request.user)
            return {'ok': True, 'mensaje': 'Destinatarios corregidos.'}
        if accion == 'reprogramar':
            try:
                momento = datetime.strptime(request.POST.get('momento', ''), '%Y-%m-%dT%H:%M').replace(tzinfo=horario_habil.TZ_COLOMBIA)
            except ValueError:
                return {'error': 'Elija la fecha y la hora.'}
            c = correo.reprogramar(c, momento, request.user)
            ajustado = c.programado_para.astimezone(horario_habil.TZ_COLOMBIA).replace(second=0, microsecond=0) != momento
            texto = horario_habil.texto_fecha(c.programado_para)
            return {'ok': True, 'mensaje': _frase(f'Esa hora queda fuera del horario hábil: sale el {texto}' if ajustado
                                                  else f'Reprogramado: sale el {texto}')}
        if accion == 'reenviar':
            nuevo = correo.reenviar(c, request.POST.get('para', ''), request.POST.get('cc', ''), request.user)
            if nuevo.estado == 'enviado':
                return {'ok': True, 'mensaje': f'Correo reenviado a {nuevo.para}.'}
            return {'ok': True, 'mensaje': _frase(f'Fuera del horario hábil: el reenvío sale el {horario_habil.texto_fecha(nuevo.programado_para)}')}
        if accion == 'reintentar':
            c = correo.reintentar(c, request.user)
            if c.estado == 'enviado':
                return {'ok': True, 'mensaje': f'Correo enviado a {c.para}.'}
            return {'ok': True, 'mensaje': _frase(f'Fuera del horario hábil: sale el {horario_habil.texto_fecha(c.programado_para)}')}
        return {'error': 'Acción desconocida.'}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context['title'] = 'Seguimiento de correos'
        context['module_name'] = MODULE_NAME
        context['list_url'] = reverse_lazy('correo_seguimiento')
        context['filtros'] = FILTROS
        context['permisos'] = {accion: user.has_perm(permiso) for accion, permiso in ACCIONES.items()}
        # Enlace al comparativo del vehículo (desde ahí se arma y se reenvía el correo).
        context['url_comparativo'] = (reverse('vehiculo_comparativo', args=[0]) if user.has_perm('policies.view_comparativo') else '')
        context['horario'] = horario_habil.texto_horario()
        context['max_envios'] = correo.MAX_ENVIOS_POR_COTIZACION
        return context

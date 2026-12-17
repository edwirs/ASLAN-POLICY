"""Bot de cotización para HDI Seguros (Oficina en línea + cotizador de autos).

Flujo (mapeado con una sesión real exploratoria, no a ciegas):
  1. Oficina en línea (oficinaenlinea.hdiseguros.com.co): tipo de documento +
     nº de identificación + contraseña.
  2. Productos > Autos individual > clave de agencia > Consultar. Eso abre el
     cotizador (auto.hdiseguros.com.co) en una ventana nueva.
  3. Cotizador, 4 pasos: validación de datos (identificación + placa) ->
     información del vehículo -> información personal -> cotización.
  4. Se captura el valor de cada paquete (Dinámico/Ligero/Integral/Premium);
     el Premium queda como `prima_total`.

Sesiones: al terminar (bien o mal) SIEMPRE se cierra sesión. Cerrar sesión
desde el cotizador cierra también la oficina en línea.
"""
import logging
import os
import re
import time
import unicodedata
from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.utils import timezone
from django_tenants.utils import schema_context
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# Mismo motivo que en qualitas.py: page.expect_popup() corre un loop de asyncio
# en el hilo y Django bloquearía el ORM sin esta vía oficial.
os.environ.setdefault('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')

from core.policies.services.bots.base import (  # noqa: E402
    PASO_LOGIN,
    BotAutenticacionError,
    BotCancelado,
    BotDatosError,
    BotNoCotizableError,
    BotPortalError,
    BotTimeout,
    RegistroErrorMixin,
    _accent_insensitive_pattern,
    dividir_nombre,
    es_bogota,
    escribir_verificado,
    exigir_clave_al_dia,
    nombre_para_portal,
    normalizar_texto,
    parse_money,
    sin_signos,
)

logger = logging.getLogger(__name__)

USO_VEHICULO = 'Particular personas'
TIPO_PLACA_NORMAL = 'Colombiana'
TIPO_PLACA_CERO_KM = 'Tránsito Libre (Vehículo 0 km)'
# Un 0 km no tiene placa: con el tipo «Tránsito Libre» HDI pide un número de tránsito libre («TL» + 4 números) y se
# usa la placa de 0 km común a todos los bots (`PLACA_CERO_KM` = TL1234), no el dato de la solicitud.
# Para reconocer la opción aunque HDI cambie tildes o espacios («Tránsito Libre(Vehiculo 0km)»).
PATRON_TIPO_PLACA = {
    TIPO_PLACA_CERO_KM: re.compile(r'tr[aá]nsito\s*libre', re.I),
    TIPO_PLACA_NORMAL: re.compile(r'^\s*colombiana\s*$', re.I | re.M),
}
# Lee la opción que muestra la lista «Tipo de placa»: sube desde la etiqueta hasta el primer contenedor con más texto.
JS_TIPO_PLACA_MOSTRADO = r"""() => {
    const esEtiqueta = e => /^\s*tipo de placa\s*\*?\s*$/i.test(e.textContent || '');
    const etiquetas = [...document.querySelectorAll('label, span, p, legend, div')].filter(esEtiqueta);
    for (const et of etiquetas) {
        let n = et.parentElement;
        for (let i = 0; i < 4 && n; i++, n = n.parentElement) {
            const t = (n.innerText || '').replace(/tipo de placa\s*\*?/i, '').trim();
            if (t) return t.split('\n')[0].trim();
        }
    }
    return '';
}"""
MESES = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio', 'Agosto',
         'Septiembre', 'Octubre', 'Noviembre', 'Diciembre']

# Tipos de documento que ofrece el cotizador de HDI (lista «Tipo de identificación», vista en el portal real el
# 2026-11-17): Cédula de Ciudadanía, Cédula de extranjería, Pasaporte, Tarjeta de Identidad y Registro Civil. No hay NIT:
# HDI no cotiza autos a nombre de una empresa por este cotizador.
DOCUMENTOS_HDI = ('CC', 'CE', 'PA', 'TI', 'RC')
# Avisos con que HDI rechaza el caso en la validación (vistos en el portal real el 2026-11-18): son reglas de HDI, no
# fallas. (patrón, qué hacer).
AVISOS_NO_COTIZABLE_HDI = (
    (re.compile(r'Este veh[ií]culo no puede ser cotizado[^\n]*', re.I),
     'El vehículo ya tiene en HDI una póliza vigente o en trámite (puede ser de otro intermediario). Las demás '
     'aseguradoras sí se cotizan.'),
    (re.compile(r'Riesgo fuera de pol[ií]ticas[^\n]*(?:\n\s*Los datos que ingresaste[^\n]*)?', re.I),
     'HDI no asegura este vehículo o esta persona según sus políticas de suscripción (no dice el motivo). Las demás '
     'aseguradoras sí se cotizan.'),
)
# Tomador NIT: HDI no cotiza empresas, así que se cotiza a nombre del PROPIETARIO de la empresa (cédula y nombre que la
# solicitud pide cuando el tomador es NIT), con tipo «Cédula de Ciudadanía».


class HdiBot(RegistroErrorMixin):
    """Cotiza todo riesgo en HDI. Uso: HdiBot(cotizacion, headless=True).run()"""

    def __init__(self, cotizacion, headless=True):
        self.cotizacion = cotizacion
        self.vehiculo = cotizacion.vehiculo
        self._foto_vehiculo()
        self.tomador = self.vehiculo.tomador
        self.headless = headless
        self.credencial = self._get_credencial()
        # Dentro de sync_playwright Django usa otra conexión (schema public):
        # toda escritura a BD desde un paso del bot re-entra a este schema.
        self.schema_name = connection.schema_name
        self._precargar_relaciones()

    def _get_credencial(self):
        credencial = self.cotizacion.aseguradora.credenciales.filter(is_active=True).order_by('-id').first()
        if credencial is None:
            raise BotAutenticacionError(
                f'No hay una credencial activa configurada para "{self.cotizacion.aseguradora}".',
                accion='Cree o active la credencial de HDI en Credenciales de Aseguradora y reenvíe la solicitud.',
            )
        exigir_clave_al_dia(credencial, self.cotizacion.aseguradora)
        return credencial

    # ------------------------------------------------------------------
    # Utilidades
    # ------------------------------------------------------------------

    def _set_estado(self, estado_bot, mensaje=None):
        with schema_context(self.schema_name):
            self.cotizacion.estado_bot = estado_bot
            if mensaje is not None:
                self.cotizacion.mensaje_bot = mensaje
            self.cotizacion.save(update_fields=['estado_bot', 'mensaje_bot'])

    def _capturar_diagnostico(self, page):
        """Screenshot + textos de botones/enlaces/labels visibles al fallar.
        Nunca vuelca valores de inputs (podrían ser la contraseña)."""
        try:
            debug_dir = os.path.join(settings.MEDIA_ROOT, 'bot_debug')
            os.makedirs(debug_dir, exist_ok=True)
            stamp = timezone.now().strftime('%Y%m%d_%H%M%S')
            base = os.path.join(debug_dir, f'hdi_{self.cotizacion.pk}_{stamp}')
            page.screenshot(path=f'{base}.png', full_page=True)
            textos = page.eval_on_selector_all(
                'button, a, [role="button"], label, h1, h2, h3, h4',
                'els => els.map(e => (e.innerText || "").trim()).filter(Boolean)'
            )
            with open(f'{base}.txt', 'w', encoding='utf-8') as f:
                f.write(f'URL: {page.url}\n\nTextos visibles:\n')
                for texto in textos:
                    f.write(f'- {texto}\n')
            logger.warning('Diagnóstico del bot HDI guardado en %s.png / %s.txt', base, base)
        except Exception:
            logger.exception('No se pudo capturar el diagnóstico de HDI tras la falla')

    def _descargar_cotizacion(self, page):
        """PDF de la cotización: enlace «Generar cotización en PDF» de la pantalla de paquetes. No se pulsa «Guardar y salir»."""
        self._paso('PDF de la cotización')
        try:
            enlace = page.get_by_text(re.compile(r'Generar cotizaci[oó]n en PDF', re.I)).first
            enlace.wait_for(state='visible', timeout=30000)
            enlace.scroll_into_view_if_needed()
        except Exception:
            logger.warning('HDI: no apareció «Generar cotización en PDF» (cotización #%s).', self.cotizacion.pk, exc_info=True)
            return
        self._descargar_pdf(page, lambda: enlace.click(timeout=15000))

    def _cerrar_sesion(self, cotizador, home):
        """Cierra sesión SIEMPRE, sin lanzar excepción. Cerrar desde el
        cotizador cierra también la oficina en línea; se intenta además en
        la oficina por si el cotizador nunca llegó a abrirse."""
        for pagina in (cotizador, home):
            if pagina is None:
                continue
            try:
                if pagina.is_closed():
                    continue
                pagina.get_by_text('Cerrar sesión').first.click(timeout=4000)
                pagina.wait_for_timeout(2000)
            except Exception:
                continue
        try:
            home.reload(wait_until='domcontentloaded')
            if home.locator('#password__input').count() == 0:
                logger.warning('HDI: no se pudo confirmar que la sesión quedó cerrada (revisar).')
        except Exception:
            logger.warning('HDI: no se pudo verificar el cierre de sesión (best-effort).')

    # ------------------------------------------------------------------
    # Orquestación
    # ------------------------------------------------------------------

    def run(self):
        self._set_estado('en_proceso', mensaje=None)
        with schema_context(self.schema_name):
            self.cotizacion.ejecutado_en = timezone.now()
            self.cotizacion.save(update_fields=['ejecutado_en'])

        try:
            self._validar_documento()  # antes de abrir el portal: no se gasta una sesión en un caso que HDI no cotiza
            with sync_playwright() as playwright:
                browser = self._lanzar_navegador(playwright, headless=self.headless)
                contexto = browser.new_context(viewport={'width': 1366, 'height': 900})
                home = contexto.new_page()
                cotizador = None
                try:
                    self._paso(PASO_LOGIN)
                    self._login(home)
                    self._paso('Menú Productos > Autos individual')
                    cotizador = self._abrir_cotizador(home)
                    self._paso('Validación de datos (identificación y placa)')
                    self._validacion_datos(cotizador)
                    self._paso('Información del vehículo')
                    self._info_vehiculo(cotizador)
                    self._paso('Información personal')
                    self._info_personal(cotizador)
                    self._paso('Cotización (paquetes)')
                    self._capturar_cotizacion(cotizador)
                    self._mapear_documentos(cotizador)
                    self._descargar_cotizacion(cotizador)
                except (BotCancelado, BotTimeout):
                    raise
                except Exception:
                    self._guardar_pantalla(cotizador or home)
                    self._capturar_diagnostico(cotizador or home)
                    raise
                finally:
                    self._cerrar_sesion(cotizador, home)
                    browser.close()

            self._set_estado('completado', mensaje=None)

        except BotCancelado:
            self._set_estado('cancelado', mensaje='El asesor canceló tras una alerta de confirmación.')
        except BotTimeout:
            self._set_estado('error', mensaje='Se agotó el tiempo esperando la confirmación del asesor.')
        except Exception as e:
            logger.exception('Error cotizando %s en HDI', self.vehiculo.placa)
            self._registrar_error(e)

    # ------------------------------------------------------------------
    # Pasos
    # ------------------------------------------------------------------

    def _login(self, page):
        page.goto(self.credencial.portal_url, wait_until='domcontentloaded')
        combo = page.locator('div[role=button][aria-haspopup=listbox]').first
        combo.wait_for(timeout=20000)
        combo.click()
        tipo = self.credencial.tipo_documento or 'Cédula de ciudadanía'
        page.get_by_role('option', name=_accent_insensitive_pattern(tipo)).first.click()
        escribir_verificado(page, page.locator('#document__number__input'), self.credencial.username)
        escribir_verificado(page, page.locator('#password__input'), self.credencial.password)
        page.get_by_role('button', name=re.compile(r'^Ingresar$', re.I)).first.click()
        try:
            page.get_by_text('Productos', exact=True).first.wait_for(timeout=25000)
        except PlaywrightTimeoutError:
            raise BotAutenticacionError('No se pudo iniciar sesión en HDI: después de ingresar no apareció el menú principal (revise la contraseña guardada y si la cuenta está bloqueada).')

    def _tipo_placa_mostrado(self, cot):
        """Texto que muestra la lista «Tipo de placa» (la opción elegida), o '' si no se pudo leer."""
        try:
            return cot.evaluate(JS_TIPO_PLACA_MOSTRADO) or ''
        except Exception:
            return ''

    def _elegir_tipo_placa(self, cot, tipo_placa):
        """Elige el tipo de placa y comprueba que la lista lo muestre. Para un 0 km es obligatorio que quede
        «Tránsito Libre (Vehículo 0 km)»: con «Colombiana» HDI rechaza la placa de 0 km o cotiza como usado."""
        patron = PATRON_TIPO_PLACA[tipo_placa]
        for intento in range(2):
            cot.get_by_text('Tipo de placa').first.click()
            opcion = cot.locator('ul li').filter(has_text=patron).first
            try:
                opcion.click(timeout=4000)
            except PlaywrightTimeoutError:
                cot.get_by_text(patron).first.click(timeout=4000)
            cot.wait_for_timeout(400)
            mostrado = self._tipo_placa_mostrado(cot)
            if patron.search(mostrado):
                return
            logger.warning('HDI: «Tipo de placa» muestra %r después de elegir %r (intento %s).', mostrado, tipo_placa, intento + 1)
        if not self.vehiculo.es_cero_km and not mostrado:
            return  # placa normal: HDI ya abre en «Colombiana» y no se pudo leer la lista; sigue como antes
        try:
            disponibles = ', '.join(t.strip() for t in cot.locator('ul li').all_inner_texts() if t.strip())
        except Exception:
            disponibles = ''
        raise BotPortalError(
            f'HDI no dejó elegir «{tipo_placa}» en «Tipo de placa»'
            + (f' (quedó «{mostrado}»)' if mostrado else '')
            + (f'; opciones del portal: {disponibles}.' if disponibles else '.'),
            accion=('Para un vehículo 0 km el tipo de placa debe ser «Tránsito Libre (Vehículo 0 km)». Reintente; si '
                    'sigue igual, avise a soporte (HDI pudo cambiar la lista) y cotice este vehículo directamente en '
                    'el portal de HDI.') if self.vehiculo.es_cero_km else 'Reintente; si sigue igual, avise a soporte.',
        )

    def _abrir_cotizador(self, home):
        """Productos > Autos individual > clave > Consultar -> ventana nueva."""
        home.get_by_text('Productos', exact=True).first.click()
        item = home.get_by_text('Autos individual', exact=True).first
        item.wait_for(timeout=8000)
        item.click()
        home.get_by_text('Selecciona la clave').first.click()
        clave = (self.credencial.clave_agencia or '').split(' - ')[0].strip()
        opcion = home.get_by_role('option', name=re.compile(re.escape(clave), re.I)) if clave else home.get_by_role('option')
        opcion.first.click()
        with home.expect_popup(timeout=30000) as popup_info:
            home.get_by_role('button', name=re.compile(r'^Consultar$', re.I)).first.click()
        cotizador = popup_info.value
        cotizador.wait_for_load_state('domcontentloaded')
        cotizador.get_by_text('Nueva cotización').first.wait_for(timeout=40000)
        return cotizador

    @property
    def es_empresa(self):
        return (self.tomador.document_type.abbreviation or '').upper() == 'NIT'

    @property
    def abreviatura_portal(self):
        """Tipo de documento con que se cotiza en HDI: el del tomador, o CC (la del propietario) si es NIT."""
        return 'CC' if self.es_empresa else (self.tomador.document_type.abbreviation or '').upper()

    @property
    def documento_portal(self):
        """NIT: la cédula del propietario de la empresa (solo números). Si no, el documento del tomador."""
        if self.es_empresa:
            return re.sub(r'\D', '', self.tomador.propietario_documento or '')
        return super().documento_portal

    @property
    def nombre_persona(self):
        """Nombre con que se cotiza: el del propietario de la empresa si el tomador es NIT."""
        if self.es_empresa:
            return ' '.join((self.tomador.propietario_nombre or '').split())
        return self.tomador.names

    def _validar_documento(self):
        abreviatura = (self.tomador.document_type.abbreviation or '').upper()
        if self.es_empresa:
            faltan = [n for n, v in (('la cédula', self.documento_portal), ('el nombre', self.nombre_persona)) if not v]
            if faltan:
                raise BotDatosError(
                    'HDI no cotiza a nombre de una empresa (NIT): se cotiza con la cédula y el nombre del propietario, '
                    f'y en la solicitud falta {" y ".join(faltan)} del propietario de la empresa.',
                    accion='En la solicitud (tomador con NIT) escriba «Cédula del propietario» y «Nombre del propietario '
                           'de la empresa» y reenvíe a HDI.',
                )
            return
        if abreviatura not in DOCUMENTOS_HDI:
            raise BotDatosError(
                f'HDI no ofrece el tipo de documento «{self.tomador.document_type.name}» en su cotizador (solo cédula de '
                'ciudadanía, cédula de extranjería, pasaporte, tarjeta de identidad y registro civil).',
                accion='Cotice este caso directamente en el portal de HDI.',
            )

    def _validacion_datos(self, cot):
        """Paso 1: identificación + tipo y número de placa."""
        cot.get_by_text('Nueva cotización').first.click()
        cot.locator('#id').wait_for(timeout=20000)

        if self.abreviatura_portal != 'CC':
            # HDI abre en "Cédula de Ciudadanía"; para otros tipos se elige por nombre.
            cot.locator('button[name="idType"]').click()
            nombre_tipo = self.tomador.document_type.name
            opcion = cot.locator('ul li').filter(has_text=_accent_insensitive_pattern(nombre_tipo)).first
            try:
                opcion.click(timeout=4000)
            except PlaywrightTimeoutError:
                try:
                    disponibles = ', '.join(t.strip() for t in cot.locator('ul li').all_inner_texts() if t.strip())
                except Exception:
                    disponibles = ''
                raise BotDatosError(
                    f'HDI no ofrece el tipo de documento "{nombre_tipo}" en el cotizador'
                    + (f' (opciones del portal: {disponibles}).' if disponibles else '.'),
                    accion='Cotice este caso directamente en el portal de HDI; el cotizador automático solo maneja los tipos de documento que ese portal ofrece.',
                )

        tipo_placa = TIPO_PLACA_CERO_KM if self.vehiculo.es_cero_km else TIPO_PLACA_NORMAL
        self._elegir_tipo_placa(cot, tipo_placa)

        escribir_verificado(cot, cot.locator('#id'), self.documento_portal, delay=60)
        escribir_verificado(cot, cot.locator('#placa'), self.placa_portal, delay=60)

        validar = cot.get_by_role('button', name=re.compile(r'Validar', re.I)).first
        cot.wait_for_timeout(700)
        if not validar.is_enabled():
            if self.vehiculo.es_cero_km:
                raise BotDatosError(
                    f'HDI no aceptó «{self.placa_portal}» como número de «Tránsito Libre (Vehículo 0 km)».',
                    accion='HDI rechazó el número de tránsito libre que usa el sistema para los 0 km. Confirme con HDI '
                           'cuál debe usarse y avise a soporte para actualizarlo; mientras tanto cotice este vehículo '
                           'directamente en el portal de HDI.',
                )
            raise BotDatosError(
                f'HDI no aceptó la placa «{self.vehiculo.placa}» (tipo «{tipo_placa}»): '
                '"La información ingresada no corresponde al Tipo de placa".',
                accion='Revise que la placa esté bien escrita en la solicitud y reenvíe a HDI.',
            )
        validar.click()
        cot.get_by_role('button', name=re.compile(r'Sí, confirmar', re.I)).first.click(timeout=20000)

        # El modal de éxito tarda varios segundos. Si no es viable, HDI lo dice
        # en otro modal: se devuelve ese texto en vez de un timeout opaco.
        for _ in range(50):
            cuerpo = cot.evaluate('document.body.innerText')
            if 'fueron validados con éxito' in cuerpo:
                break
            for patron, accion in AVISOS_NO_COTIZABLE_HDI:
                aviso = patron.search(cuerpo)
                if aviso:
                    raise BotNoCotizableError(
                        f'HDI no cotiza este caso: «{" ".join(aviso.group(0).split()).rstrip(".")}».', accion=accion)
            cot.wait_for_timeout(1000)
        else:
            raise BotPortalError(
                'HDI no confirmó la validación de datos (identificación y placa). '
                f'La pantalla decía: «{self._resumen_pantalla(cot)}».'
            )
        cot.get_by_role('button', name=re.compile(r'^Continuar$', re.I)).first.click()

    def _info_vehiculo(self, cot):
        """Paso 2: uso, vehículo (lo resuelve HDI por placa o se busca por
        Fasecolda), preguntas adicionales; se captura todo lo del vehículo."""
        cot.get_by_text('Selecciona el uso del vehículo').first.wait_for(timeout=40000)
        cot.get_by_text('Selecciona el uso del vehículo').first.click()
        cot.get_by_text(USO_VEHICULO, exact=True).first.click()
        casilla = cot.locator('input[type=checkbox]').first
        casilla.check(force=True)
        if not casilla.is_checked():
            raise BotPortalError('No se pudo marcar la declaración del intermediario sobre el uso del vehículo.')

        # Vehículos usados: HDI resuelve el vehículo por la placa y llena el
        # buscador solo. Se decide por si el campo trae valor (con unos
        # segundos de margen), NO por su atributo `disabled`, que se aplica
        # un instante después de cargar el valor (visto en la primera corrida).
        buscador = cot.locator('#fname-vehiculo')
        resuelto = False
        for _ in range(10):
            if buscador.input_value():
                resuelto = True
                break
            cot.wait_for_timeout(1000)
        if not resuelto:
            self._buscar_por_fasecolda(cot, buscador)

        # Valor comercial: si HDI lo deja editable (típico en 0 km) y lo tenemos, se escribe.
        valor = cot.locator('input[name="datosVehiculo.vehicleValue"]')
        if valor.is_enabled() and not valor.input_value() and self.vehiculo.valor_comercial:
            escribir_verificado(cot, valor, f'{int(self.vehiculo.valor_comercial)}')

        self._capturar_vehiculo(cot)
        self._preguntas_adicionales(cot)
        cot.get_by_role('button', name=re.compile(r'^Continuar$', re.I)).first.click(timeout=20000)

    def _fasecolda_disponible(self, cot, timeout=360):
        """Código Fasecolda del vehículo. Si todavía no está en la BD, espera a
        que otra aseguradora cotizando el mismo vehículo lo capture (Qualitas
        y Seguros del Estado lo guardan al leer el vehículo por placa); deja de
        esperar cuando ya no quede ninguna en proceso o se agote el tiempo."""
        from core.policies.models import Cotizacion, Vehiculo  # import local: evita ciclo al cargar el módulo

        limite = time.time() + timeout
        while True:
            with schema_context(self.schema_name):
                codigo = (Vehiculo.objects.filter(pk=self.vehiculo.pk)
                          .values_list('codigo_fasecolda', flat=True).first() or '').strip()
                if codigo:
                    return codigo
                siguen = Cotizacion.objects.filter(
                    vehiculo=self.vehiculo,
                    estado_bot__in=('pendiente', 'en_proceso'),
                    created_at__gte=timezone.now() - timedelta(minutes=20),
                ).exclude(pk=self.cotizacion.pk).exists()
            if not siguen or time.time() > limite:
                return ''
            cot.wait_for_timeout(4000)

    def _buscar_por_fasecolda(self, cot, buscador):
        codigo = self._fasecolda_disponible(cot)
        if not codigo:
            raise BotDatosError(
                f'HDI no reconoció el vehículo de placa «{self.vehiculo.placa}» y no hay código Fasecolda para buscarlo '
                '(ninguna otra aseguradora lo capturó a tiempo).',
                accion='Reenvíe a HDI cuando otra aseguradora (Qualitas) haya leído el vehículo, o registre la '
                       'solicitud con el código Fasecolda y reenvíe.',
            )
        # Una etiqueta superpuesta intercepta los clics sobre este campo: se enfoca directo.
        buscador.focus()
        buscador.press_sequentially(codigo, delay=80)
        cot.wait_for_timeout(2500)
        sin_ceros = codigo.lstrip('0')
        resultados = cot.locator('ul li').filter(has_text=re.compile(re.escape(sin_ceros)))
        # Un usado: el mismo código sirve para varios años y el buscador de HDI es por «marca, modelo y/o código».
        modelo = None if self.vehiculo.es_cero_km else self._modelo_vigente()
        try:
            resultados.first.wait_for(timeout=10000)
            del_modelo = resultados.filter(has_text=re.compile(rf'(?<!\d){modelo}(?!\d)')) if modelo else resultados
            (del_modelo if del_modelo.count() else resultados).first.click(timeout=10000)
        except PlaywrightTimeoutError:
            raise BotDatosError(
                f'HDI no encontró ningún vehículo con el código Fasecolda «{codigo}».',
                accion='Verifique el código Fasecolda del vehículo en la solicitud y reenvíe a HDI.',
            )
        cot.wait_for_timeout(1500)
        traido = re.sub(r'\D', '', self._leer(cot, 'vehicleModel') or '')
        if modelo and traido and traido != str(modelo):
            raise BotDatosError(
                f'HDI trajo el modelo {traido} para el código Fasecolda «{codigo}», y el vehículo es {modelo}: no se cotizó '
                'para no dar el precio de otro año.',
                accion='Revise el modelo y el código Fasecolda. Si están bien, cotice esta placa a mano en el portal de HDI.',
            )

    def _leer(self, cot, nombre):
        try:
            return cot.locator(f'input[name="datosVehiculo.{nombre}"]').input_value(timeout=5000).strip() or None
        except Exception:
            return None

    def _capturar_vehiculo(self, cot):
        """Guarda en Vehiculo todo lo que HDI resolvió. En HDI "Versión" es la
        línea (QASHQAI [2]) y "Tipo" la variante (1.6L 2WD MT...), al revés de
        Qualitas: se mapean a clase y referencia para que ambas aseguradoras
        dejen los datos con el mismo significado."""
        marca = self._leer(cot, 'vehicleMarca')
        modelo = self._leer(cot, 'vehicleModel')
        linea = self._leer(cot, 'vehicleVersion')
        variante = self._leer(cot, 'vehicleType')
        fasecolda = self._leer(cot, 'codeFasecolda')
        valor = self._leer(cot, 'vehicleValue')

        with schema_context(self.schema_name):
            if marca:
                self.vehiculo.marca = marca
            if modelo and modelo.isdigit():
                self._fijar_modelo(modelo)
            if linea:
                self.vehiculo.clase = linea
            if variante:
                self.vehiculo.referencia = variante
            if fasecolda:
                self.vehiculo.codigo_fasecolda = fasecolda
            valor_num = parse_money(valor) if valor else None
            if valor_num:
                self.vehiculo.valor_comercial = valor_num
            self._guardar_vehiculo_cambios()
        self._valor_vehiculo = valor_num

    def _preguntas_adicionales(self, cot):
        """Cuatro preguntas Sí/No (¿0 km?, accesorios, dispositivos de
        seguridad, blindaje). Radios en pares [Sí, No] por pregunta. Para un
        0 km solo la primera va en Sí; si no, todo en No."""
        radios = cot.locator('input[type=radio]')
        total = radios.count()
        for pregunta in range(total // 2):
            si, no = radios.nth(pregunta * 2), radios.nth(pregunta * 2 + 1)
            quiere_si = pregunta == 0 and self.vehiculo.es_cero_km
            objetivo = si if quiere_si else no
            if objetivo.is_checked():
                continue
            if objetivo.is_disabled():
                raise BotDatosError(
                    'HDI tiene bloqueada la respuesta de «¿Tu vehículo es 0 km?» en un valor distinto al de la solicitud '
                    f'(en la solicitud es 0 km: {"Sí" if self.vehiculo.es_cero_km else "No"}).',
                    accion='Corrija en la solicitud si el vehículo es 0 km o no, y reenvíe a HDI.',
                )
            if not self._marcar_radio(cot, objetivo):
                raise BotPortalError(f'HDI no dejó marcar la respuesta de la pregunta {pregunta + 1} de «Preguntas adicionales».')

    # Índice (en document.querySelectorAll('input[type=radio]')) del radio que corresponde a un texto («Masculino»):
    # el <label for> de HDI está roto, así que se busca por cercanía (hermano inmediato o contenedor con un solo radio).
    RADIO_DE_TEXTO_JS = """(texto) => {
        const norm = t => (t || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').replace(/\\s+/g, ' ').trim().toLowerCase();
        const objetivo = norm(texto);
        const todos = [...document.querySelectorAll('input[type=radio]')];
        const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
        const etiquetas = [...document.querySelectorAll('label, span, p, div')].filter(e => vis(e) && norm(e.textContent) === objetivo);
        for (const el of etiquetas) {
            for (const vecino of [el.previousElementSibling, el.nextElementSibling]) {
                if (vecino && vecino.matches('input[type=radio]')) return todos.indexOf(vecino);
            }
            let c = el;
            for (let i = 0; i < 5 && c; i++, c = c.parentElement) {
                const dentro = c.querySelectorAll('input[type=radio]');
                if (dentro.length === 1) return todos.indexOf(dentro[0]);
                if (dentro.length > 1) break;
            }
        }
        return -1;
    }"""

    def _marcar_radio(self, cot, radio, texto=None):
        """Marca un radio y COMPRUEBA que quedó marcado. HDI dibuja sus radios a mano (appearance-none) y a veces no
        toma el clic sobre el <input>: primero se pulsa su texto, como lo haría una persona, y si no queda marcado se
        prueban otras formas. True si quedó marcado."""
        intentos = []
        if texto:
            intentos.append(lambda: cot.get_by_text(texto, exact=True).first.click(timeout=5000))
        intentos += [
            lambda: radio.click(force=True, timeout=5000),
            lambda: radio.evaluate('e => e.click()'),
            lambda: radio.evaluate("e => { const c = e.closest('label') || e.parentElement; if (c) c.click(); }"),
            lambda: radio.evaluate("""e => { e.checked = true;
                e.dispatchEvent(new Event('input', {bubbles: true})); e.dispatchEvent(new Event('change', {bubbles: true})); }"""),
        ]
        for intento in intentos:
            try:
                if radio.is_checked():
                    return True
                intento()
            except Exception:
                logger.debug('HDI: un intento de marcar el radio falló.', exc_info=True)
            cot.wait_for_timeout(300)
        try:
            return radio.is_checked()
        except Exception:
            return False

    def _elegir_genero(self, cot):
        """Masculino/Femenino por su texto (no por posición: en la página pueden quedar radios de otros pasos)."""
        quiere = 'Masculino' if (self.tomador.gender or 'male') == 'male' else 'Femenino'
        otro = 'Femenino' if quiere == 'Masculino' else 'Masculino'
        radios = cot.locator('input[type=radio]')
        indice, indice_otro = cot.evaluate(self.RADIO_DE_TEXTO_JS, quiere), cot.evaluate(self.RADIO_DE_TEXTO_JS, otro)
        if indice < 0:  # no se encontró el texto: los dos radios visibles, en el orden de siempre
            visibles = cot.locator('input[type=radio]:visible')
            radio = visibles.nth(0 if quiere == 'Masculino' else 1)
            otro_radio = visibles.nth(1 if quiere == 'Masculino' else 0)
        else:
            radio = radios.nth(indice)
            otro_radio = radios.nth(indice_otro) if indice_otro >= 0 else None
        # Si HDI ya trae el género (cliente conocido) y está bloqueado, se respeta.
        if otro_radio is not None and otro_radio.is_checked() and otro_radio.is_disabled():
            return
        if not self._marcar_radio(cot, radio, quiere):
            raise BotPortalError(
                f'HDI no dejó marcar el género «{quiere}» en Información personal.',
                accion='Reenvíe la solicitud a HDI. Si se repite, avise a soporte: el portal pudo cambiar esa pantalla.')

    def _info_personal(self, cot):
        """Paso 3: nombre, género, nacimiento y ciudad. Dinámico: solo se
        llena lo que HDI no trae ya cargado/bloqueado."""
        nombre = cot.locator('input[name="primerNombrePersona"]')
        nombre.wait_for(timeout=40000)
        primer_nombre, primer_apellido = dividir_nombre(self.nombre_persona)
        apellido = cot.locator('input[name="primerApellidoPersona"]')
        for campo, valor in ((nombre, primer_nombre), (apellido, primer_apellido)):
            if campo.is_enabled() and not campo.input_value():
                escribir_verificado(cot, campo, valor.capitalize(), delay=60)

        self._elegir_genero(cot)

        nac = self.tomador.birthdate
        for nombre_btn, valor in (('Día', str(nac.day)), ('Mes', MESES[nac.month - 1]), ('Año', str(nac.year))):
            boton = cot.get_by_role('button', name=re.compile(rf'^{nombre_btn}')).first
            if boton.is_disabled():
                continue
            boton.click()
            cot.locator('ul li').filter(has_text=re.compile(rf'^{re.escape(valor)}$')).first.click()
            cot.wait_for_timeout(300)

        self._ciudad_movilizacion(cot)
        cot.wait_for_timeout(1500)

        # Etiqueta del descuento que muestra HDI ("0% OFF", "30% OFF"...).
        cuerpo = cot.evaluate('document.body.innerText')
        coincidencia = re.search(r'(\d+(?:[.,]\d+)?)\s*%\s*OFF', cuerpo, re.I)
        if coincidencia:
            with schema_context(self.schema_name):
                self.cotizacion.porcentaje_descuento = coincidencia.group(1).replace(',', '.')
                self.cotizacion.save(update_fields=['porcentaje_descuento'])

        continuar = cot.get_by_role('button', name=re.compile(r'^Continuar$', re.I)).first
        try:
            continuar.click(timeout=20000)
        except PlaywrightTimeoutError:
            raise BotDatosError(
                'HDI dejó deshabilitado «Continuar» en Información personal: falta o es inválido algún dato obligatorio '
                f'(nombre «{primer_nombre} {primer_apellido}», nacimiento {nac:%d/%m/%Y}, ciudad «{self.vehiculo.zona_circulacion}»).',
                accion='Revise el nombre, la fecha de nacimiento y la ciudad en la solicitud y reenvíe a HDI.',
            )

    def _ciudad_movilizacion(self, cot):
        campo = cot.locator('input[name="city"]')
        if not campo.is_enabled() or campo.input_value():
            return
        municipio = self.vehiculo.zona_circulacion
        # Se escribe sin «, D.c.» (el portal no encuentra «Bogotá, D.c.») y se compara sin tildes ni puntuación.
        termino = nombre_para_portal(municipio.nombre)
        campo.click()
        campo.press_sequentially(termino, delay=90)
        cot.wait_for_timeout(2500)
        mun_n = sin_signos(termino)
        deptos = [sin_signos(nombre_para_portal(municipio.departamento.nombre))] + (['cundinamarca'] if es_bogota(municipio) else [])
        sugerencias = cot.locator('button').filter(has_text=_accent_insensitive_pattern(termino[:5]))
        textos = [t.strip() for t in sugerencias.all_inner_texts()]
        palabras = [sin_signos(t).split() for t in textos]
        elegido = None
        # 1) el municipio y su departamento; 2) que empiece por el municipio; 3) que lo contenga como palabra.
        for i, normal in enumerate(sin_signos(t) for t in textos):
            if mun_n in normal and any(d in normal for d in deptos):
                elegido = i
                break
        if elegido is None:
            elegido = next((i for i, t in enumerate(textos) if sin_signos(t).startswith(mun_n)), None)
        if elegido is None:
            elegido = next((i for i, p in enumerate(palabras) if mun_n.split()[0] in p), None)
        if elegido is None:
            raise BotDatosError(
                f'HDI no ofreció la ciudad «{municipio}» en «Ciudad de movilización» (sugerencias: {", ".join(textos) or "ninguna"}).',
                accion='Revise la ciudad de circulación de la solicitud y reenvíe a HDI.',
            )
        sugerencias.nth(elegido).click()

    def _capturar_cotizacion(self, cot):
        """Paso 4: valores de los paquetes. El Premium es la prima_total."""
        # No se espera a ciegas: cada segundo se revisa si ya salieron los paquetes
        # o si HDI mostró un aviso, para explicar el motivo en vez de un timeout opaco.
        for _ in range(90):
            if cot.get_by_text('PREMIUM', exact=True).count():
                break
            alerta = cot.evaluate(
                """() => { const m = [...document.querySelectorAll('.modal.show,[role=dialog]')]
                    .find(e => e.getBoundingClientRect().width > 0 && (e.innerText || '').trim());
                    return m ? m.innerText : null; }""")
            if alerta:
                raise BotPortalError(f'HDI mostró un aviso en lugar de los paquetes: «{" ".join(alerta.split())[:300]}».')
            cot.wait_for_timeout(1000)
        else:
            raise BotPortalError(
                'HDI no mostró los paquetes cotizados después de 90 segundos. '
                f'La pantalla decía: «{self._resumen_pantalla(cot)}».'
            )
        cot.wait_for_timeout(1500)
        cuerpo = cot.evaluate('document.body.innerText')
        paquetes = re.findall(r'^\s*([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ ]{2,})\s*\n\s*\$\s*([\d\'.,]+)\s*\n\s*Financiaci', cuerpo, re.M)
        if not paquetes:
            raise BotPortalError(f'No se pudieron leer los paquetes cotizados de HDI. La pantalla decía: «{self._resumen_pantalla(cot)}».')

        from core.policies.models import CotizacionPlan  # import local: evita ciclo al cargar el módulo

        numero = re.search(r'Cotización\s*\n\s*(\d{6,})', cuerpo)
        premium = None
        with schema_context(self.schema_name):
            self.cotizacion.planes.all().delete()
            for nombre, valor in paquetes:
                prima = parse_money(valor)
                CotizacionPlan.objects.create(cotizacion=self.cotizacion, nombre_plan=nombre.strip().title(), prima_total=prima)
                if nombre.strip().upper() == 'PREMIUM':
                    premium = prima
            if premium is None:
                raise BotPortalError('HDI cotizó, pero ninguno de los paquetes es «Premium», así que no hay prima Premium que guardar.')
            self.cotizacion.prima_total = premium
            if getattr(self, '_valor_vehiculo', None):
                self.cotizacion.valor_asegurado = self._valor_vehiculo
            self.cotizacion.moneda = 'Pesos'
            self.cotizacion.mensaje_bot = f'Cotización HDI Nº {numero.group(1)}' if numero else None
            self.cotizacion.save()

    @staticmethod
    def _resumen_pantalla(cot):
        try:
            return re.sub(r'\s+', ' ', cot.evaluate('document.body.innerText'))[-400:]
        except Exception:
            return '(no disponible)'

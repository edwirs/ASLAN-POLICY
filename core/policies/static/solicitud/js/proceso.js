/* Dibuja el estado de la cotización con cada aseguradora (en curso, completada
   o con error explicado) y envía el reintento a UNA aseguradora. Lo usan el
   formulario de Nueva Cotización y el botón «Ver proceso» del listado. */
var ProcesoCotizacion = (function () {

    var FINALES = ['completado', 'error', 'cancelado'];

    var ICONO_TIPO = {
        autenticacion: 'fa-key',
        timeout: 'fa-hourglass-end',
        datos: 'fa-pen-to-square',
        portal: 'fa-triangle-exclamation',
        interrumpida: 'fa-plug-circle-xmark',
        no_cotizable: 'fa-ban',
        saturado: 'fa-hourglass-half',
        clave_vencida: 'fa-key',
        inesperado: 'fa-bug'
    };

    function esc(texto) {
        return $('<div>').text(texto == null ? '' : String(texto)).html();
    }

    function dinero(valor) {
        return '$' + Number(valor || 0).toLocaleString('es-CO', {maximumFractionDigits: 0});
    }

    function terminada(c) {
        return FINALES.indexOf(c.estado_bot) !== -1;
    }

    function todasTerminaron(cotizaciones) {
        return cotizaciones.length > 0 && cotizaciones.every(terminada);
    }

    function filaDatos(c) {
        if (!c.datos || !c.datos.length) {
            return '';
        }
        var filas = c.datos.map(function (d) {
            return '<div><span>' + esc(d.etiqueta) + '</span><b>' + esc(d.valor) + '</b></div>';
        }).join('');
        return '<details class="pc-detalle"><summary>Datos con los que se cotizó</summary>' +
            '<div class="pc-datos">' + filas + '</div></details>';
    }

    function cuerpoCompletado(c) {
        var destacado = c.plan_destacado || 'Premium';
        var html = '<div class="pc-prima">' + dinero(c.prima_total) + ' <small>' + esc(destacado) + '</small></div>';
        if (c.planes && c.planes.length) {
            html += '<ul class="pc-planes">' + c.planes.map(function (p) {
                var principal = String(p.nombre).toLowerCase() === String(destacado).toLowerCase() ? ' class="pc-plan-principal"' : '';
                return '<li' + principal + '><span>' + esc(p.nombre) + '</span><b>' + dinero(p.prima) + '</b></li>';
            }).join('') + '</ul>';
        }
        if (c.porcentaje_descuento !== null && c.porcentaje_descuento !== undefined) {
            html += '<div class="pc-chip"><i class="fa-solid fa-tag"></i> Descuento de la aseguradora: ' +
                esc(c.porcentaje_descuento) + '%</div>';
        }
        if (c.nota) {
            html += '<div class="pc-nota">' + esc(c.nota) + '</div>';
        }
        return html + filaDatos(c);
    }

    function cuerpoEnCurso(c) {
        var paso = c.paso ? 'Paso actual: <b>' + esc(c.paso) + '</b>' : 'Iniciando…';
        return '<div class="pc-paso"><i class="fa-solid fa-spinner fa-spin"></i> ' + paso + '</div>';
    }

    // El bot está pausado esperando algo que solo una persona puede hacer.
    function cuerpoEspera(c) {
        var html = '<div class="pc-tipo pc-tipo-espera"><i class="fa-solid fa-hand"></i> Falta un paso tuyo</div>' +
            '<div class="pc-mensaje">' + esc(c.mensaje_espera || 'La aseguradora necesita una verificación.') + '</div>';
        if (c.verificacion === 'codigo') {
            html += '<button type="button" class="btn btn-sm btn-warning pc-abrir-codigo" data-id="' + c.id + '">' +
                '<i class="fa-solid fa-key"></i> Escribir el código</button>';
        }
        return html + '<div class="pc-paso"><i class="fa-solid fa-spinner fa-spin"></i> Esperando…</div>';
    }

    // Modal del código de 6 dígitos que la aseguradora envía al celular (ej. Mapfre). Una sola para todas las tarjetas.
    var verificacion = {id: null, modal: null, descartadas: {}, ultimas: []};

    function urlVerificacion() {
        return (window.PROCESO_URLS || {}).verificacion;
    }

    function digitos() {
        return $('#modalCodigoVerificacion .pc-digito').map(function () { return $(this).val(); }).get().join('');
    }

    function construirModalCodigo() {
        if (document.getElementById('modalCodigoVerificacion')) { return; }
        var cajas = '';
        for (var i = 0; i < 6; i++) {
            cajas += '<input type="text" inputmode="numeric" maxlength="1" autocomplete="one-time-code" class="pc-digito" aria-label="Dígito ' + (i + 1) + '">';
        }
        $('body').append(
            '<div class="modal fade" id="modalCodigoVerificacion" tabindex="-1" aria-hidden="true"><div class="modal-dialog modal-dialog-centered"><div class="modal-content">' +
            '<div class="modal-header"><h5 class="modal-title"><i class="fa-solid fa-shield-halved"></i> Código de verificación <span class="pc-cod-aseguradora"></span></h5>' +
            '<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cerrar"></button></div>' +
            '<div class="modal-body text-center"><p class="pc-cod-mensaje mb-3"></p><div class="pc-digitos">' + cajas + '</div>' +
            '<div class="pc-cod-error text-danger mt-2" role="alert"></div></div>' +
            '<div class="modal-footer"><button type="button" class="btn btn-outline-danger btn-sm pc-cod-cancelar"><i class="fa-solid fa-xmark"></i> Cancelar cotización</button>' +
            '<button type="button" class="btn btn-primary pc-cod-validar" disabled><i class="fa-solid fa-check"></i> Validar código</button></div>' +
            '</div></div></div>');
        var $m = $('#modalCodigoVerificacion');
        verificacion.modal = new bootstrap.Modal($m[0]);
        $m.on('hidden.bs.modal', function () {
            if (verificacion.id) { verificacion.descartadas[verificacion.id] = true; }  // no se reabre sola en cada refresco
            verificacion.id = null;
        });
        $m.on('shown.bs.modal', function () { $m.find('.pc-digito').first().trigger('focus'); });
        $m.on('input', '.pc-digito', function () {
            var d = this.value.replace(/\D/g, '').slice(-1);
            this.value = d;
            if (d) { $(this).next('.pc-digito').trigger('focus'); }
            $m.find('.pc-cod-validar').prop('disabled', digitos().length !== 6);
            $m.find('.pc-cod-error').text('');
        });
        $m.on('keydown', '.pc-digito', function (e) {
            if (e.key === 'Backspace' && !this.value) { $(this).prev('.pc-digito').trigger('focus').val(''); }
            if (e.key === 'Enter' && digitos().length === 6) { $m.find('.pc-cod-validar').trigger('click'); }
        });
        $m.on('paste', '.pc-digito', function (e) {
            var texto = ((e.originalEvent.clipboardData || window.clipboardData).getData('text') || '').replace(/\D/g, '').slice(0, 6);
            if (!texto) { return; }
            e.preventDefault();
            $m.find('.pc-digito').each(function (i) { this.value = texto.charAt(i) || ''; });
            $m.find('.pc-cod-validar').prop('disabled', texto.length !== 6);
            $m.find('.pc-digito').eq(Math.min(texto.length, 5)).trigger('focus');
        });
        $m.on('click', '.pc-cod-validar', function () {
            var $b = $(this).prop('disabled', true);
            enviarVerificacion({codigo: digitos()}).done(function () {
                verificacion.descartadas[verificacion.id] = true;
                verificacion.modal.hide();
            }).fail(function (xhr) {
                $m.find('.pc-cod-error').text((xhr.responseJSON && xhr.responseJSON.error) || 'No se pudo enviar el código. Intenta de nuevo.');
                $b.prop('disabled', false);
            });
        });
        $m.on('click', '.pc-cod-cancelar', function () {
            enviarVerificacion({cancelar: 1}).always(function () { verificacion.modal.hide(); });
        });
    }

    function enviarVerificacion(datos) {
        return $.ajax({
            url: urlVerificacion(), type: 'POST', dataType: 'json', headers: {'X-CSRFToken': csrftoken},
            data: $.extend({cotizacion_id: verificacion.id}, datos)
        });
    }

    function abrirModalCodigo(c) {
        if (!urlVerificacion()) { return; }
        construirModalCodigo();
        var $m = $('#modalCodigoVerificacion');
        verificacion.id = c.id;
        $m.find('.pc-cod-aseguradora').text('· ' + c.aseguradora + ' (' + c.placa + ')');
        $m.find('.pc-cod-mensaje').text(c.mensaje_espera || 'Escribe el código de 6 dígitos que llegó al celular registrado.');
        $m.find('.pc-digito').val('');
        $m.find('.pc-cod-error').text('');
        $m.find('.pc-cod-validar').prop('disabled', true);
        verificacion.modal.show();
    }

    // Cada refresco: abre la modal cuando un bot pide el código y la cierra si ya no hace falta.
    function revisarVerificaciones(cotizaciones) {
        verificacion.ultimas = cotizaciones;
        var pide = cotizaciones.filter(function (c) { return c.estado_bot === 'esperando_confirmacion' && c.verificacion === 'codigo'; });
        if (verificacion.id && !pide.some(function (c) { return c.id === verificacion.id; })) {
            var abierta = verificacion.id;
            verificacion.id = null;
            verificacion.descartadas[abierta] = true;
            if (verificacion.modal) { verificacion.modal.hide(); }
        }
        var nueva = pide.filter(function (c) { return !verificacion.descartadas[c.id]; })[0];
        if (nueva && !verificacion.id) { abrirModalCodigo(nueva); }
    }

    // Botón de la tarjeta: vuelve a abrir la modal si el asesor la había cerrado.
    $(document).on('click', '.pc-abrir-codigo', function () {
        delete verificacion.descartadas[$(this).data('id')];
        revisarVerificaciones(verificacion.ultimas || []);
    });

    function cuerpoError(c) {
        var html = '<div class="pc-tipo pc-tipo-' + esc(c.error_tipo) + '">' +
            '<i class="fa-solid ' + (ICONO_TIPO[c.error_tipo] || 'fa-circle-exclamation') + '"></i> ' +
            esc(c.error_tipo_display || 'Error') + '</div>';
        html += '<div class="pc-mensaje">' + esc(c.mensaje || 'No se pudo completar la cotización.') + '</div>';
        if (c.paso) {
            html += '<div class="pc-paso-fallo"><i class="fa-solid fa-location-dot"></i> Se detuvo en: <b>' + esc(c.paso) + '</b></div>';
        }
        if (c.accion) {
            html += '<div class="pc-accion"><b>Qué hacer:</b> ' + esc(c.accion) + '</div>';
        }
        html += filaDatos(c);
        if (c.detalle_tecnico && !esAviso(c)) {
            html += '<details class="pc-detalle"><summary>Detalle técnico (para soporte)</summary>' +
                '<pre>' + esc(c.detalle_tecnico) + '</pre></details>';
        }
        if (c.clave_pendiente && c.url_credencial) {
            html += '<a class="btn btn-sm btn-warning pc-clave-link" href="' + esc(c.url_credencial) + '">' +
                '<i class="fa-solid fa-key"></i> Actualizar contraseña de ' + esc(c.aseguradora) + '</a>';
        }
        if (c.puede_reintentar) {
            html += '<button type="button" class="btn btn-sm pc-reintentar" data-id="' + c.id + '">' +
                '<i class="fa-solid fa-rotate-right"></i> Reenviar a ' + esc(c.aseguradora) + '</button>';
        }
        html += bloqueAMano(c);
        return html;
    }

    // ---- Cotizar a mano: el bot no trajo valor; el asesor cotiza en el portal (en su navegador) y registra la prima ----
    var aMano = {modal: null, c: null};

    function puedeAMano() {
        var urls = window.PROCESO_URLS || {};
        return !!(urls.valorManual && urls.puedeValorManual);
    }

    function bloqueAMano(c) {
        if (!c.a_mano || !puedeAMano()) { return ''; }
        aMano[c.id] = c;
        var html = '<div class="pc-a-mano">';
        if (c.a_mano.actual) {
            html += '<div class="pc-a-mano-valor"><i class="fa-solid fa-shield-halved"></i> <b>Aseguradora actual</b>: marcada a mano, el vehículo ya tiene póliza con ella</div>';
        }
        if (c.a_mano.valor && c.a_mano.valor.sin_condiciones) {
            html += '<div class="pc-a-mano-valor"><i class="fa-solid fa-ban"></i> <b>Sin condiciones</b>: la aseguradora no cotizó ' +
                '<small>' + esc(c.a_mano.valor.fecha) + ' · ' + esc(c.a_mano.valor.por) + '</small></div>';
        } else if (c.a_mano.valor) {
            var et = c.a_mano.etiquetas || ['Valor 1', 'Valor 2'], v = c.a_mano.valor;
            html += '<div class="pc-a-mano-valor"><i class="fa-solid fa-hand"></i> Cotizada a mano: ' +
                (v.valor_2 ? (v.valor ? esc(et[0]) + ' <b>' + dinero(v.valor) + '</b> · ' : '') + esc(et[1]) + ' <b>' + dinero(v.valor_2) + '</b>'
                           : (c.a_mano.dos_planes ? esc(et[0]) + ' ' : '') + '<b>' + dinero(v.valor) + '</b>') +
                ' <small>' + esc(v.fecha) + ' · ' + esc(v.por) + '</small></div>';
        }
        html += '<button type="button" class="btn btn-sm btn-outline-primary pc-abrir-a-mano" data-id="' + c.id + '">' +
            '<i class="fa-solid fa-hand-pointer"></i> ' + (c.a_mano.valor || c.a_mano.actual ? 'Corregir a mano' : 'Cotizar a mano en el portal') + '</button></div>';
        return html;
    }

    function construirModalAMano() {
        if (document.getElementById('modalAMano')) { return; }
        $('body').append(
            '<div class="modal fade" id="modalAMano" tabindex="-1" aria-hidden="true"><div class="modal-dialog modal-lg modal-dialog-centered modal-dialog-scrollable"><div class="modal-content">' +
            '<div class="modal-header"><h5 class="modal-title"><i class="fa-solid fa-hand-pointer"></i> Cotizar a mano <span class="pc-am-titulo"></span></h5>' +
            '<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cerrar"></button></div>' +
            '<div class="modal-body">' +
            '<div class="pc-am-paso"><span class="pc-am-num">1</span><div><b>Abre el portal de <span class="pc-am-aseg"></span></b> en tu navegador e inicia sesión.' +
            '<div class="mt-2"><a class="btn btn-sm btn-primary pc-am-portal" target="_blank" rel="noopener noreferrer"><i class="fa-solid fa-arrow-up-right-from-square"></i> Abrir el portal</a></div></div></div>' +
            '<div class="pc-am-paso"><span class="pc-am-num">2</span><div class="w-100"><b>Cotiza con estos datos</b> <small class="text-muted">(clic en un dato para copiarlo)</small>' +
            '<div class="pc-am-datos"></div></div></div>' +
            '<div class="pc-am-paso"><span class="pc-am-num">3</span><div class="w-100"><b>Escribe los valores que te dio el portal</b>' +
            '<div class="row g-2 mt-1">' +
            '<div class="col-sm-6"><label class="form-label small fw-semibold mb-1 pc-am-et1">Valor 1</label>' +
            '<div class="input-group pc-am-valor"><span class="input-group-text">$</span><input type="text" inputmode="numeric" autocomplete="off" class="form-control pc-am-v1" placeholder="Ej: 1.300.000"></div></div>' +
            '<div class="col-sm-6"><label class="form-label small fw-semibold mb-1 pc-am-et2">Valor 2</label>' +
            '<div class="input-group pc-am-valor"><span class="input-group-text">$</span><input type="text" inputmode="numeric" autocomplete="off" class="form-control pc-am-v2" placeholder="Ej: 1.450.000"></div></div>' +
            '</div>' +
            '<small class="text-muted pc-am-nota"></small>' +
            '<div class="form-check mt-2"><input class="form-check-input pc-am-sin" type="checkbox" id="pcAmSin">' +
            '<label class="form-check-label" for="pcAmSin"><b>Sin condiciones</b>: la aseguradora no dio cotización para este vehículo</label></div>' +
            '<div class="form-check mt-1"><input class="form-check-input pc-am-actual" type="checkbox" id="pcAmActual">' +
            '<label class="form-check-label" for="pcAmActual"><b>Aseguradora actual</b>: el vehículo ya tiene póliza con ella (no lleva valor)</label>' +
            '<small class="text-muted d-block pc-am-actual-nota"></small></div>' +
            '</div></div>' +
            '</div>' +
            '<div class="modal-footer"><button type="button" class="btn btn-outline-secondary" data-bs-dismiss="modal">Cancelar</button>' +
            '<button type="button" class="btn btn-success pc-am-guardar"><i class="fa-solid fa-check"></i> Registrar</button></div>' +
            '</div></div></div>');
        var $m = $('#modalAMano');
        aMano.modal = new bootstrap.Modal($m[0]);
        $m.on('input', '.pc-am-valor input', function () {
            var d = this.value.replace(/\D/g, '');
            this.value = d ? d.replace(/\B(?=(\d{3})+(?!\d))/g, '.') : '';
        });
        $m.on('click', '.pc-am-dato', function () {
            var $d = $(this), texto = $d.find('b').text();
            var hecho = function () { $d.addClass('copiado'); setTimeout(function () { $d.removeClass('copiado'); }, 1200); };
            if (navigator.clipboard) { navigator.clipboard.writeText(texto).then(hecho); } else { hecho(); }
        });
        $m.on('change', '.pc-am-sin, .pc-am-actual', function () {
            if (this.checked) { $m.find('.pc-am-sin, .pc-am-actual').not(this).prop('checked', false); }
            $m.find('.pc-am-valor input').prop('disabled', $m.find('.pc-am-sin, .pc-am-actual').is(':checked'));
        });
        $m.on('click', '.pc-am-guardar', guardarAMano);
        $m.on('keydown', '.pc-am-valor input', function (e) { if (e.key === 'Enter') { guardarAMano(); } });
    }

    function abrirAMano(c) {
        construirModalAMano();
        aMano.c = c;
        var $m = $('#modalAMano');
        $m.find('.pc-am-titulo').text('· ' + c.aseguradora + ' (' + c.placa + ')');
        $m.find('.pc-am-aseg').text(c.aseguradora);
        $m.find('.pc-am-portal').attr('href', c.a_mano.portal_url || '#').toggleClass('disabled', !c.a_mano.portal_url);
        $m.find('.pc-am-datos').html(c.a_mano.datos.map(function (d) {
            return '<button type="button" class="pc-am-dato" title="Copiar"><span>' + esc(d.etiqueta) + '</span><b>' + esc(d.valor) + '</b>' +
                '<i class="fa-regular fa-copy"></i></button>';
        }).join(''));
        var et = c.a_mano.etiquetas || ['Valor 1', 'Valor 2'];
        $m.find('.pc-am-et1').text(et[0]);
        $m.find('.pc-am-et2').text(et[1]);
        $m.find('.pc-am-nota').html(c.a_mano.dos_planes
            ? 'Escribe uno de los dos valores o los dos: cada uno entra al comparativo, al correo y al PDF como una fila «Cotizado a mano».'
            : 'El <b>' + esc(et[0]) + '</b> entra al comparativo, al correo y al PDF como valor «Cotizado a mano». El <b>' + esc(et[1]) + '</b> es opcional y queda registrado junto a él.');
        var miles = function (n) { return n ? String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, '.') : ''; };
        $m.find('.pc-am-v1').val(c.a_mano.valor ? miles(c.a_mano.valor.valor) : '');
        $m.find('.pc-am-v2').val(c.a_mano.valor ? miles(c.a_mano.valor.valor_2) : '');
        $m.find('.pc-am-sin').prop('checked', !!(c.a_mano.valor && c.a_mano.valor.sin_condiciones));
        // Un vehículo solo tiene una aseguradora activa: si un portal ya avisó cuál es, o el asesor ya marcó otra, no se puede marcar esta.
        $m.find('.pc-am-actual').prop('checked', !!(c.a_mano.actual && !c.a_mano.valor)).prop('disabled', !!(c.a_mano.actual_portal || c.a_mano.actual_otra));
        $m.find('.pc-am-actual-nota').text(c.a_mano.actual_portal
            ? 'Bloqueada: el portal de ' + c.a_mano.actual_portal + ' avisó que el vehículo ya está asegurado con ella.'
            : c.a_mano.actual_otra ? 'Bloqueada: ' + c.a_mano.actual_otra + ' ya está marcada como la aseguradora actual. Para cambiarla, quítala primero con la ✕ del comparativo.' : '');
        $m.find('.pc-am-valor input').prop('disabled', $m.find('.pc-am-sin, .pc-am-actual').is(':checked'));
        aMano.modal.show();
    }

    function guardarAMano() {
        var c = aMano.c, $m = $('#modalAMano');
        var et = c.a_mano.etiquetas || ['Valor 1', 'Valor 2'];
        var valor = $m.find('.pc-am-v1').val().replace(/\D/g, '');
        var valor2 = $m.find('.pc-am-v2').val().replace(/\D/g, '');
        var sinCondiciones = $m.find('.pc-am-sin').is(':checked');
        var esActual = $m.find('.pc-am-actual').is(':checked');
        var fila = esActual ? {aseguradora: c.a_mano.aseguradora_id, actual: true}
            : sinCondiciones ? {aseguradora: c.a_mano.aseguradora_id, sin_condiciones: true}
            : {aseguradora: c.a_mano.aseguradora_id, valor: valor, valor_2: valor2};
        // Estaba marcada sola (sin valor) y se desmarcó: ya no es la aseguradora actual.
        if (!esActual && c.a_mano.actual && !c.a_mano.valor) { fila.actual = false; }
        // Con dos planes (Elite / Integral, Plus / VIP) basta uno; en las demás cuenta el primero.
        var falta = c.a_mano.dos_planes ? !(parseInt(valor, 10) > 0 || parseInt(valor2, 10) > 0) : !(parseInt(valor, 10) > 0);
        if (!esActual && !sinCondiciones && falta) {
            toastr.error(c.a_mano.dos_planes ? 'Escribe el ' + et[0] + ', el ' + et[1] + ' o los dos.' : 'Escribe el ' + et[0] + ' que te dio el portal.');
            $m.find('.pc-am-v1').focus();
            return;
        }
        var $b = $m.find('.pc-am-guardar').prop('disabled', true);
        $.ajax({
            url: window.PROCESO_URLS.valorManual.replace('/0/', '/' + c.vehiculo_id + '/'), type: 'POST', dataType: 'json',
            headers: {'X-CSRFToken': csrftoken}, data: {valores: JSON.stringify([fila])}
        }).done(function (r) {
            if (r.error) { toastr.error(r.error); return; }
            aMano.modal.hide();
            toastr.success(esActual ? c.aseguradora + ' quedó como la aseguradora actual del vehículo.'
                : sinCondiciones ? c.aseguradora + ' quedó como «Sin condiciones» en el comparativo.'
                                          : 'Valor de ' + c.aseguradora + ' registrado: ya está en el comparativo.');
            $(document).trigger('valorManual:guardado', [c]);
        }).fail(function (xhr) {
            toastr.error((xhr.responseJSON && xhr.responseJSON.error) || 'No se pudo registrar el valor.');
        }).always(function () { $b.prop('disabled', false); });
    }

    $(document).on('click', '.pc-abrir-a-mano', function () {
        var c = aMano[$(this).data('id')];
        if (c) { abrirAMano(c); }
    });

    var ETIQUETA_AVISO = {no_cotizable: 'No cotiza', saturado: 'Portal saturado', clave_vencida: 'Cambiar contraseña'};
    var ETIQUETA = {completado: 'Completada', error: 'Con error', cancelado: 'Cancelada'};

    // «La aseguradora no cotiza este caso» (ya asegurado, modelo no admitido...) no es una
    // falla: se muestra como advertencia.
    function esAviso(c) {
        return c.estado_bot === 'error' && (c.error_tipo === 'no_cotizable' || c.error_tipo === 'saturado' || c.error_tipo === 'clave_vencida');
    }

    function tarjeta(c) {
        var clase, etiqueta, cuerpo;
        if (c.estado_bot === 'completado') {
            clase = 'pc-ok'; etiqueta = ETIQUETA.completado; cuerpo = cuerpoCompletado(c);
        } else if (esAviso(c)) {
            clase = 'pc-aviso'; etiqueta = ETIQUETA_AVISO[c.error_tipo] || 'Aviso'; cuerpo = cuerpoError(c);
        } else if (c.estado_bot === 'esperando_confirmacion') {
            clase = 'pc-espera'; etiqueta = 'Necesita tu ayuda'; cuerpo = cuerpoEspera(c);
        } else if (terminada(c)) {
            clase = 'pc-error'; etiqueta = ETIQUETA[c.estado_bot]; cuerpo = cuerpoError(c);
        } else {
            clase = 'pc-curso'; etiqueta = 'Cotizando…'; cuerpo = cuerpoEnCurso(c);
        }
        var intento = c.intento > 1 ? ' <span class="pc-intento">intento ' + c.intento + '</span>' : '';
        return '<div class="pc-card ' + clase + '" data-id="' + c.id + '">' +
            '<div class="pc-cabecera"><span class="pc-aseguradora">' + esc(c.aseguradora) + intento + '</span>' +
            '<span class="pc-estado">' + etiqueta + '</span></div>' + cuerpo + '</div>';
    }

    // ---- Completar datos y reenviar: ninguna aseguradora trajo valor (casi siempre porque no conocen la placa) ----
    var total = {modal: null, datos: null};

    function bloqueReenvio(r) {
        total.datos = r || null;
        if (!r || !(window.PROCESO_URLS || {}).completarReenviar) { return ''; }
        return '<div class="pc-total"><div><b>' + (r.sin_valor ? 'Ninguna aseguradora trajo valor' : 'El código Fasecolda lo escribió un asesor') + '</b>' +
            '<small>' + (r.sin_valor ? 'Si los portales no reconocen la placa, escribe el código Fasecolda y el modelo, y reenvíala de una vez.'
                : 'Si un portal trae otro, revísalo aquí y reenvía a las que fallaron.') + '</small></div>' +
            '<button type="button" class="btn btn-sm btn-primary pc-abrir-total"><i class="fa-solid fa-pen-to-square"></i> Completar datos y reenviar</button></div>';
    }

    function construirModalTotal() {
        if (document.getElementById('modalReenvioTotal')) { return; }
        $('body').append(
            '<div class="modal fade" id="modalReenvioTotal" tabindex="-1" aria-labelledby="modalReenvioTotalLabel" aria-hidden="true"><div class="modal-dialog modal-dialog-centered modal-dialog-scrollable"><div class="modal-content">' +
            '<div class="modal-header"><h5 class="modal-title" id="modalReenvioTotalLabel"><i class="fa-solid fa-pen-to-square"></i> Completar datos y reenviar <b class="pc-rt-placa"></b></h5>' +
            '<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cerrar"></button></div>' +
            '<div class="modal-body"><div class="row g-2">' +
            '<div class="col-7"><label class="form-label small fw-semibold mb-1" for="pcRtCodigo">Código Fasecolda</label>' +
            '<input type="text" inputmode="numeric" autocomplete="off" maxlength="8" class="form-control" id="pcRtCodigo" placeholder="Ej: 01601127"></div>' +
            '<div class="col-5"><label class="form-label small fw-semibold mb-1" for="pcRtModelo">Modelo (año)</label>' +
            '<input type="text" inputmode="numeric" autocomplete="off" maxlength="4" class="form-control" id="pcRtModelo" placeholder="Ej: 2019"></div></div>' +
            '<small class="text-muted d-block mt-1">Lo que escribas manda sobre los portales: si uno trae otro código, no cotiza y te avisa.</small>' +
            '<div class="fw-semibold mt-3 mb-1">Reenviar a</div><div class="pc-rt-lista"></div></div>' +
            '<div class="modal-footer"><button type="button" class="btn btn-outline-secondary" data-bs-dismiss="modal">Cancelar</button>' +
            '<button type="button" class="btn btn-primary pc-rt-enviar"><i class="fa-solid fa-paper-plane"></i> Guardar y reenviar</button></div>' +
            '</div></div></div>');
        var $m = $('#modalReenvioTotal');
        total.modal = new bootstrap.Modal($m[0]);
        $m.on('input', '#pcRtCodigo, #pcRtModelo', function () { this.value = this.value.replace(/\D/g, ''); });
        $m.on('click', '.pc-rt-enviar', enviarTotal);
        $m.on('keydown', '#pcRtCodigo, #pcRtModelo', function (e) { if (e.key === 'Enter') { enviarTotal(); } });
    }

    function abrirTotal() {
        var r = total.datos;
        if (!r) { return; }
        construirModalTotal();
        var $m = $('#modalReenvioTotal');
        total.vehiculo = r.vehiculo_id;
        total.ceroKm = r.es_cero_km;
        $m.find('.pc-rt-placa').text(r.placa);
        $('#pcRtCodigo').val(r.codigo_fasecolda);
        $('#pcRtModelo').val(r.modelo);
        $m.find('.pc-rt-lista').html(r.opciones.map(function (o) {
            return '<div class="form-check"><input class="form-check-input" type="checkbox" id="pcRt' + o.id + '" value="' + o.id + '"' + (o.marcada ? ' checked' : '') + '>' +
                '<label class="form-check-label" for="pcRt' + o.id + '">' + esc(o.aseguradora) + (o.nota ? '<small class="text-muted d-block">' + esc(o.nota) + '</small>' : '') + '</label></div>';
        }).join(''));
        total.modal.show();
    }

    function enviarTotal() {
        var $m = $('#modalReenvioTotal'), $b = $m.find('.pc-rt-enviar');
        if ($b.prop('disabled')) { return; }
        var codigo = $('#pcRtCodigo').val(), modelo = $('#pcRtModelo').val();
        var ids = $m.find('.pc-rt-lista input:checked').map(function () { return this.value; }).get();
        if (codigo && !modelo && !total.ceroKm) {
            toastr.error('Escribe también el modelo (año): el mismo código Fasecolda sirve para varios años.');
            $('#pcRtModelo').trigger('focus');
            return;
        }
        if (!ids.length) { toastr.error('Elige al menos una aseguradora.'); return; }
        $b.prop('disabled', true);
        $.ajax({
            url: window.PROCESO_URLS.completarReenviar.replace('/0/', '/' + total.vehiculo + '/'), type: 'POST', dataType: 'json', traditional: true,
            headers: {'X-CSRFToken': csrftoken}, data: {codigo_fasecolda: codigo, modelo: modelo, cotizaciones: ids}
        }).done(function (r) {
            total.modal.hide();
            toastr.success('Reenviada a ' + r.cotizaciones.map(function (c) { return c.aseguradora; }).join(', ') + '.');
            (r.omitidas || []).forEach(function (o) { toastr.warning(o); });
            $(document).trigger('reenvioTotal:enviado', [r.cotizaciones]);
        }).fail(function (xhr) {
            toastr.error((xhr.responseJSON && xhr.responseJSON.error) || 'No se pudo reenviar la solicitud. Intenta nuevamente.');
        }).always(function () { $b.prop('disabled', false); });
    }

    $(document).on('click', '.pc-abrir-total', abrirTotal);

    function render($contenedor, cotizaciones, reenvio) {
        // Los <details> abiertos por el asesor no deben cerrarse en cada refresco.
        var abiertos = {};
        $contenedor.find('.pc-card').each(function () {
            abiertos[$(this).data('id')] = $(this).find('details[open]').map(function () {
                return $(this).find('summary').text();
            }).get();
        });
        $contenedor.html(bloqueReenvio(reenvio) + cotizaciones.map(tarjeta).join(''));
        revisarVerificaciones(cotizaciones);
        $contenedor.find('.pc-card').each(function () {
            var previos = abiertos[$(this).data('id')] || [];
            $(this).find('details').each(function () {
                if (previos.indexOf($(this).find('summary').text()) !== -1) {
                    $(this).attr('open', true);
                }
            });
        });
    }

    // Devuelve la promesa del POST; el llamador decide qué refrescar.
    function reintentar(url, csrf, cotizacionId) {
        return $.ajax({
            url: url,
            type: 'POST',
            data: {cotizacion_id: cotizacionId},
            dataType: 'json',
            headers: {'X-CSRFToken': csrf}
        });
    }

    return {
        FINALES: FINALES,
        esc: esc,
        dinero: dinero,
        terminada: terminada,
        esAviso: esAviso,
        todasTerminaron: todasTerminaron,
        tarjeta: tarjeta,
        render: render,
        reintentar: reintentar
    };
})();

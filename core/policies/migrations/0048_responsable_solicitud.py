"""Cada solicitud tiene un responsable, y un rol puede limitarse a ver solo las suyas.

- `Vehiculo.responsable`: quien hizo la primera cotización del cliente actual (o digitó el primer valor, si nunca se envió a un
  bot). Sin nada de eso queda vacío: solo lo ve quien puede ver todas.
- Permiso «Ver las solicitudes de todos los usuarios»: lo reciben TODOS los roles que hoy ven solicitudes, vehículos, correos,
  pólizas o comparativos, para que nadie pierda acceso. Un rol nuevo (Cotizador) no lo trae.
- Permiso «Cambiar el responsable»: solo el Administrador."""
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

PERMISOS = (
    ('view_vehiculo', 'Ver Vehículo'),
    ('add_vehiculo', 'Agregar Vehículo'),
    ('change_vehiculo', 'Editar Vehículo'),
    ('delete_vehiculo', 'Eliminar Vehículo'),
    ('view_vehiculo_registrado', 'Ver vehículos registrados'),
    ('view_comparativo', 'Ver el comparativo de aseguradoras de un vehículo'),
    ('add_valor_externo', 'Registrar valores de aseguradoras sin bot'),
    ('use_asistente', 'Usar el asistente Aslani'),
    ('change_vehiculo_estado', 'Cambiar el estado de un vehículo (vendido, siniestrado…)'),
    ('view_todas_solicitudes', 'Ver las solicitudes de todos los usuarios (sin este permiso, solo las propias)'),
    ('change_responsable', 'Cambiar el responsable de una solicitud (pasarla a otro usuario)'),
)
YA_VEIAN = ('view_vehiculo', 'add_vehiculo', 'view_vehiculo_registrado', 'view_comparativo', 'use_asistente', 'view_poliza',
            'view_correoenviado')


def adelante(apps, schema_editor):
    ContentType = apps.get_model('contenttypes', 'ContentType')
    Permission = apps.get_model('auth', 'Permission')
    Group = apps.get_model('auth', 'Group')
    tipo, _ = ContentType.objects.get_or_create(app_label='policies', model='vehiculo')
    nombres = dict(PERMISOS)
    ver, cambiar = (Permission.objects.get_or_create(content_type=tipo, codename=c, defaults={'name': nombres[c]})[0]
                    for c in ('view_todas_solicitudes', 'change_responsable'))
    admin = Group.objects.filter(name='Administrador')
    con_acceso = Group.objects.filter(permissions__content_type__app_label='policies', permissions__codename__in=YA_VEIAN)
    for grupo in (admin | con_acceso).distinct():
        grupo.permissions.add(ver)
    for grupo in admin:
        grupo.permissions.add(cambiar)

    Vehiculo = apps.get_model('policies', 'Vehiculo')
    Cotizacion = apps.get_model('policies', 'Cotizacion')
    ValorExterno = apps.get_model('policies', 'ValorExterno')
    Historial = apps.get_model('policies', 'HistorialVehiculo')
    for vehiculo in Vehiculo.objects.filter(responsable__isnull=True).only('id', 'tomador_id'):
        corte = Historial.objects.filter(vehiculo_id=vehiculo.pk, tipo='propietario').order_by('-created_at').values_list('created_at', flat=True).first()
        primera = None
        for propias in (Cotizacion.objects.filter(vehiculo_id=vehiculo.pk, tomador_id=vehiculo.tomador_id),
                        ValorExterno.objects.filter(vehiculo_id=vehiculo.pk)):
            if corte:
                propias = propias.filter(created_at__gte=corte)
            primera = primera or propias.order_by('id').values_list('asesor_id', flat=True).first()
        if primera:
            Vehiculo.objects.filter(pk=vehiculo.pk).update(responsable_id=primera)


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('policies', '0047_fasecolda_manual'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='vehiculo',
            options={'default_permissions': (), 'ordering': ['-id'], 'permissions': PERMISOS,
                     'verbose_name': 'Vehículo', 'verbose_name_plural': 'Vehículos'},
        ),
        migrations.AddField(
            model_name='vehiculo',
            name='responsable',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+',
                                    to=settings.AUTH_USER_MODEL, verbose_name='Responsable de la solicitud'),
        ),
        migrations.AlterField(
            model_name='historialvehiculo',
            name='tipo',
            field=models.CharField(choices=[('estado', 'Cambio de estado'), ('propietario', 'Cambio de propietario'), ('vehiculo', 'Otro vehículo 0 km con la misma placa'), ('responsable', 'Cambio de responsable'), ('ciudad', 'Cambio de ciudad de circulación'), ('decision', 'Decisión del cliente'), ('correo', 'Cotización enviada por correo'), ('valor', 'Valor manual de aseguradora'), ('datos', 'Datos del vehículo corregidos')], max_length=12, verbose_name='Qué cambió'),
        ),
        migrations.RunPython(adelante, migrations.RunPython.noop),
    ]

from django.db import migrations

# Deux cases de la checklist ne masquent plus rien : aucun gabarit ne teste
# leur code contre `hidden_navitem_codes`. On la coche, rien ne se passe.
#
# - `rh.presence` : la présence a quitté la barre RH pour son propre module,
#   dont les menus ont leurs codes (`presence.registre`, `presence.pointage`…).
# - `stock.receptions` : la barre du stock n'a plus de menu « Réceptions ».
#
# Les restrictions de groupe et les réglages par utilisateur qui les visaient
# tombent avec elles (CASCADE) — ils n'avaient déjà aucun effet. Même
# démarche que pour `caisse.list` (0012).
RETIRES = [
    ('rh.presence', 'Présence', 'ressources_humaines'),
    ('stock.receptions', 'Réceptions achats', 'stock'),
]


def retirer(apps, schema_editor):
    NavItem = apps.get_model('modules_permissions', 'NavItem')
    NavItem.objects.filter(code__in=[code for code, _, _ in RETIRES]).delete()


def remettre(apps, schema_editor):
    NavItem = apps.get_model('modules_permissions', 'NavItem')
    Module = apps.get_model('modules_permissions', 'Module')
    for code, label, module_code in RETIRES:
        NavItem.objects.update_or_create(
            code=code, defaults={'label': label, 'module': Module.objects.filter(code=module_code).first()})


class Migration(migrations.Migration):

    dependencies = [
        ('modules_permissions', '0022_module_caisse'),
    ]

    operations = [
        migrations.RunPython(retirer, remettre),
    ]

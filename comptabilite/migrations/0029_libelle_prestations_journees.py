"""Journées de caisse déjà passées : les lignes de prestations (7052…) prennent
le nom de la prestation (« Examens de laboratoire ») au lieu du libellé de
l'écriture (« Ventes du … — CLIENT CAISSE … »). Seul le texte change."""
from django.db import migrations
from django.db.models import F


def renommer(apps, schema_editor):
    LigneEcriture = apps.get_model('comptabilite', 'LigneEcriture')
    lignes = (LigneEcriture.objects
              .filter(ecriture__origine__startswith='journee:', compte__numero__startswith='7052',
                      libelle=F('ecriture__libelle'))
              .select_related('compte'))
    for ligne in lignes:
        if ligne.compte.intitule:
            ligne.libelle = ligne.compte.intitule.strip().capitalize()[:255]
            ligne.save(update_fields=['libelle'])


class Migration(migrations.Migration):

    dependencies = [
        ('comptabilite', '0028_journees_dans_le_centre_de_la_caisse'),
    ]

    operations = [
        migrations.RunPython(renommer, migrations.RunPython.noop),
    ]

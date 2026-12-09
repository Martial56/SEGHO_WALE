from django.db import migrations


def realigner(apps, schema_editor):
    """Une journée ouverte depuis un autre centre que celui de sa caisse (un
    administrateur des deux centres) est rangée dans le centre de la caisse,
    avec ses sessions, leurs sorties et les écritures qui en découlent."""
    JourneeCaisse = apps.get_model('comptabilite', 'JourneeCaisse')
    SessionCaissiere = apps.get_model('comptabilite', 'SessionCaissiere')
    SortieCaisse = apps.get_model('comptabilite', 'SortieCaisse')
    Ecriture = apps.get_model('comptabilite', 'Ecriture')
    for journee in JourneeCaisse.objects.select_related('caisse').filter(caisse__centre__isnull=False):
        centre = journee.caisse.centre_id
        if journee.centre_id == centre:
            continue
        sessions = list(SessionCaissiere.objects.filter(journee=journee).values_list('pk', flat=True))
        sorties = list(SortieCaisse.objects.filter(session_id__in=sessions).values_list('pk', flat=True))
        origines = ([f'journee:{journee.pk}'] + [f'ecart:{pk}' for pk in sessions]
                    + [f'sortie:{pk}' for pk in sorties])
        Ecriture.objects.filter(origine__in=origines).update(centre_id=centre)
        SortieCaisse.objects.filter(pk__in=sorties).update(centre_id=centre)
        SessionCaissiere.objects.filter(pk__in=sessions).update(centre_id=centre)
        JourneeCaisse.objects.filter(pk=journee.pk).update(centre_id=centre)


class Migration(migrations.Migration):

    dependencies = [
        ('comptabilite', '0027_suppression_bon_sortie'),
        ('facturation', '0033_caisse_centre'),
    ]

    operations = [
        migrations.RunPython(realigner, migrations.RunPython.noop),
    ]

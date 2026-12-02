"""
Rapport « Consultant PEC » : feuille de désagrégation par âge et sexe.

Reproduit le tableau papier — une ligne HOMME, une ligne FEMME, chacune sous
sa propre ligne d'en-tête de tranches d'âge :

    0-11 mois | 1- 04 ans | 5-9 ans | 10-14 ans | 15-17 ans | 18-19ans |
    20-24ans | 25-29 ans | ... | 60-64 ans | 65ans et +

Source : les visites comptées dans la ligne « Nombre de consultant » du
rapport mensuel de médecine générale (`collecter_med_generale`, registre
curatif du département 'medg', type de visite « Consultant »), réparties
selon l'âge et le sexe du patient à la date de la visite.
"""
from .med_generale import collecter_med_generale
from .periode import nom_du_mois

#: Tranches de la feuille, libellés recopiés tels quels du papier.
TRANCHES_PEC = [
    ('m0_11', '0-11 mois'), ('a1_4', '1- 04 ans'), ('a5_9', '5-9 ans'),
    ('a10_14', '10-14 ans'), ('a15_17', '15-17 ans'), ('a18_19', '18-19ans'),
    ('a20_24', '20-24ans'), ('a25_29', '25-29 ans'), ('a30_34', '30-34 ans'),
    ('a35_39', '35-39 ans'), ('a40_44', '40-44 ans'), ('a45_49', '45-49 ans'),
    ('a50_54', '50-54 ans'), ('a55_59', '55-59 ans'), ('a60_64', '60-64 ans'),
    ('a65p', '65ans et +'),
]

# Bornes basses (en années) des tranches à partir de 1 an.
_BORNES = [(1, 'a1_4'), (5, 'a5_9'), (10, 'a10_14'), (15, 'a15_17'), (18, 'a18_19'),
           (20, 'a20_24'), (25, 'a25_29'), (30, 'a30_34'), (35, 'a35_39'),
           (40, 'a40_44'), (45, 'a45_49'), (50, 'a50_54'), (55, 'a55_59'),
           (60, 'a60_64'), (65, 'a65p')]


def tranche_pec(date_naissance, date_ref):
    """Âge révolu à la date de la visite → clé de tranche (None si inconnu)."""
    if not date_naissance or not date_ref:
        return None
    if hasattr(date_ref, 'date'):
        date_ref = date_ref.date()
    if date_ref < date_naissance:
        return None
    ans = date_ref.year - date_naissance.year - (
        (date_ref.month, date_ref.day) < (date_naissance.month, date_naissance.day))
    tranche = 'm0_11'
    for borne, cle in _BORNES:
        if ans >= borne:
            tranche = cle
    return tranche


def calculer_rapport_consultant_pec(annee, mois):
    donnees = collecter_med_generale(annee, mois)
    grille = {sexe: {cle: 0 for cle, _ in TRANCHES_PEC} for sexe in ('M', 'F')}
    for visite in donnees['visites_consultants']:
        patient = visite['patient']
        tranche = tranche_pec(patient.date_naissance, visite['date'])
        if tranche and patient.sexe in grille:
            grille[patient.sexe][tranche] += 1

    return {
        'annee': annee,
        'mois': mois,
        'mois_nom': nom_du_mois(annee, mois),
        'tranches': TRANCHES_PEC,
        'lignes': [
            {'label': 'HOMME', 'valeurs': [grille['M'][cle] for cle, _ in TRANCHES_PEC]},
            {'label': 'FEMME', 'valeurs': [grille['F'][cle] for cle, _ in TRANCHES_PEC]},
        ],
    }

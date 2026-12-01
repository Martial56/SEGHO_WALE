"""
Tableau « ÉTAT NUTRITIONNEL » (repris du Rapport mensuel d'activité : Service
de nutrition), ajouté en fin des fiches Maternité et Médecine générale.

Seule la première ligne (« Nombre de personnes ayant bénéficié d'une évaluation
nutritionnelle par la prise de poids et taille ») est calculée : elle reprend
les visites qui alimentent déjà la ligne « Nombre de consultations
prénatales » (maternité) ou « Nombre de consultations » (médecine générale).
Les autres lignes n'ont pas de champ dans le dossier et restent vides.
"""

#: Colonnes âge de la fiche, dans l'ordre du papier (M puis F dans chaque tranche).
TRANCHES_NUTRITION = [
    ('m0_5', '0-5 mois'), ('m6_11', '6-11 mois'), ('m12_23', '12 - 23 mois'),
    ('m24_59', '24-59 mois'), ('a5_9', '5-9 ans'), ('a10_14', '10 - 14 ans'),
    ('a15_19', '15-19 ans'), ('a20_24', '20-24 ans'), ('a25p', '25 ans et plus'),
]

LIGNES_NUTRITION = [
    "Nombre de personnes ayant bénéficiés d'une évaluation nutritionnelle par la prise de poids et taille",
    'Malnutris aigüe sévères sans complication',
    'Malnutris aigüe sévères avec complication',
    'Malnutris aigüe modérés',
    'Surpoids',
    'Obésité',
    'Retard de croissance',
]


def tranche_nutrition(date_naissance, date_ref):
    if not date_naissance or not date_ref:
        return None
    if hasattr(date_ref, 'date'):
        date_ref = date_ref.date()
    if date_ref < date_naissance:
        return None
    mois = (date_ref.year - date_naissance.year) * 12 + date_ref.month - date_naissance.month
    if date_ref.day < date_naissance.day:
        mois -= 1
    if mois < 6:
        return 'm0_5'
    if mois < 12:
        return 'm6_11'
    if mois < 24:
        return 'm12_23'
    if mois < 60:
        return 'm24_59'
    ans = mois // 12
    if ans < 10:
        return 'a5_9'
    if ans < 15:
        return 'a10_14'
    if ans < 20:
        return 'a15_19'
    if ans < 25:
        return 'a20_24'
    return 'a25p'


def tableau_nutrition(visites, avec_fe=True, avec_fa=True, avec_referes=True):
    """`visites` : itérable de dicts {patient, date, fe, fa, refere}.

    Renvoie {'tranches', 'lignes'} ; chaque ligne porte `cellules` (une
    valeur par case, None = case vide à remplir à la main), dans l'ordre :
    tranches (M, F), F.E, F.A, Total (M, F), Total référés (M, F).
    Les colonnes sans donnée dans le dossier (avec_* = False) restent vides.
    """
    grille = {cle: {'M': 0, 'F': 0} for cle, _ in TRANCHES_NUTRITION}
    fe = fa = 0
    referes = {'M': 0, 'F': 0}
    for v in visites:
        patient = v['patient']
        sexe = patient.sexe
        if sexe not in ('M', 'F'):
            continue
        tranche = tranche_nutrition(patient.date_naissance, v['date'])
        if not tranche:
            continue
        grille[tranche][sexe] += 1
        if v.get('fe'):
            fe += 1
        if v.get('fa'):
            fa += 1
        if v.get('refere'):
            referes[sexe] += 1

    cellules = []
    for cle, _ in TRANCHES_NUTRITION:
        cellules += [grille[cle]['M'], grille[cle]['F']]
    cellules += [fe if avec_fe else None, fa if avec_fa else None,
                 sum(g['M'] for g in grille.values()), sum(g['F'] for g in grille.values())]
    cellules += [referes['M'], referes['F']] if avec_referes else [None, None]

    nb_cases = len(TRANCHES_NUTRITION) * 2 + 6
    lignes = [{'label': LIGNES_NUTRITION[0], 'cellules': cellules}]
    lignes += [{'label': label, 'cellules': [None] * nb_cases} for label in LIGNES_NUTRITION[1:]]
    return {'tranches': TRANCHES_NUTRITION, 'lignes': lignes}

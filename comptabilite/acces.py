"""Qui lit quels centres.

La comptabilité est commune aux centres (Yamoussoukro, Toumbokro) : ses
écrans montrent les données de tous les centres, quel que soit le centre
sélectionné. Le module Caisse reste propre au centre de la caissière, sauf
les écrans de supervision (journées, sessions, sorties) pour le superviseur,
seul pour tous les centres.

Seule la lecture est concernée : un enregistrement créé depuis ces écrans
reçoit le centre actif, et le moteur range chaque écriture dans le centre de
sa pièce (facture, journée, remise…).
"""

# Écrans du module Caisse côté comptabilite (session, sorties, journées) ;
# toutes les routes de facturation en relèvent aussi, sauf la configuration
# des caisses, qui reste dans le module Comptabilité.
ECRANS_DE_CAISSE = {'ma_caisse', 'ouvrir', 'session', 'cloturer', 'valider', 'imprimer', 'sortie_creer',
                    'sortie_decider', 'sortie_annuler', 'journees', 'journee', 'journee_cloturer',
                    'journee_rouvrir'}


def module_de_la_route(match):
    """« caisse » ou « comptabilite » : le module d'une route résolue."""
    if match is None:
        return 'comptabilite'
    nom = match.url_name or ''
    if match.namespace == 'facturation':
        return 'comptabilite' if nom.startswith('caisse') else 'caisse'
    if match.namespace == 'comptabilite' and nom in ECRANS_DE_CAISSE:
        return 'caisse'
    return 'comptabilite'


def lit_tous_les_centres(request):
    """Réglage CENTRES_COMMUNS : vrai sur les écrans de la comptabilité, et
    pour le superviseur sur ceux qu'il supervise (journées, sessions, sorties
    de caisse). Les factures et l'encaissement restent au centre actif."""
    match = getattr(request, 'resolver_match', None)
    if match is None or match.namespace not in ('comptabilite', 'facturation'):
        return False
    if module_de_la_route(match) == 'comptabilite':
        return True
    if match.namespace != 'comptabilite':
        return False
    from .caisse import peut_superviser
    return peut_superviser(request.user)

"""
Trésorerie (lot 7) : où est l'argent, et les comptes disent-ils vrai ?

- **Position** : le solde de chaque compte de trésorerie (caisses, banque,
  Mobile Money, chèques à encaisser) selon la comptabilité.
- **Remise en banque** : les espèces d'une caisse déposées en banque passent
  par le compte de virements internes (585) — deux écritures, l'une qui sort
  l'argent de la caisse, l'autre qui le fait entrer en banque.
- **Rapprochement** : chaque ligne du relevé de la banque ou de l'opérateur
  est pointée avec la ligne d'écriture qui lui correspond. Ce qui reste
  non pointé explique l'écart entre le solde du relevé et celui des comptes :
  chèque pas encore encaissé, frais bancaires pas encore comptabilisés…

Les soldes comptables comptent les brouillons : un rapprochement se fait sur
tout ce qui a été saisi, validé ou non.
"""
import csv
import io
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from .models import Compte, Ecriture, LigneEcriture, LigneReleve

ZERO = Decimal('0')
FENETRE_RAPPROCHEMENT = 7     # jours d'écart tolérés entre l'écriture et le relevé


class ErreurTresorerie(Exception):
    """Refus d'une opération de trésorerie, avec un message clair."""


def _francs(m):
    return f"{m:,.0f}".replace(',', ' ')


def _lignes(compte, fin=None, debut=None, tous_centres=False):
    """Lignes du compte : celles du centre actif, ou de tous les centres
    (`tous_centres`) quand on parle de l'argent d'une caisse — il est le même
    quel que soit le centre sélectionné à l'écran."""
    ecritures = Ecriture.all_objects if tous_centres else Ecriture.objects
    qs = LigneEcriture.objects.filter(compte=compte,
                                      ecriture__in=ecritures.all().values('pk'))
    if fin:
        qs = qs.filter(ecriture__date__lte=fin)
    if debut:
        qs = qs.filter(ecriture__date__gte=debut)
    return qs


def solde_comptable(compte, fin=None, tous_centres=False):
    from django.utils import timezone
    from .ecritures import exclure_exercices_clos
    qs = exclure_exercices_clos(_lignes(compte, fin, tous_centres=tous_centres), fin or timezone.localdate())
    t = qs.aggregate(d=Sum('debit'), c=Sum('credit'))
    return (t['d'] or ZERO) - (t['c'] or ZERO)


def position(fin):
    """Solde de chaque compte de trésorerie (classe 5) mouvementé."""
    lignes = []
    for compte in Compte.objects.filter(numero__startswith='5').order_by('numero'):
        if not _lignes(compte, fin).exists():
            continue
        lignes.append({'compte': compte, 'solde': solde_comptable(compte, fin),
                       'tresorerie': getattr(compte, 'compte_tresorerie', None)})
    return lignes


# ─── Remise en banque ──────────────────────────────────────────────────────────

def especes_en_attente(caisse, jour):
    """Espèces encaissées en session dont la journée n'est pas encore
    comptabilisée (son écriture ne naît qu'à la comptabilisation de la
    journée), corrigées des écarts de clôture qui attendent la leur."""
    from facturation.models import Paiement
    from .models import SessionCaissiere
    origines = set(Ecriture.all_objects.filter(origine__regex=r'^(journee|paiement|ecart):')
                   .values_list('origine', flat=True))
    especes = sum((p.montant for p in Paiement.all_objects.filter(
        caisse=caisse, mode_paiement='especes', session__isnull=False, date_paiement__date__lte=jour,
        reglement_assurance__isnull=True).select_related('session')
        if f'journee:{p.session.journee_id}' not in origines and f'paiement:{p.pk}' not in origines), ZERO)
    ecarts = sum((s.ecart for s in SessionCaissiere.all_objects.filter(
        journee__caisse=caisse, journee__date_journee__lte=jour, ecart__isnull=False).exclude(ecart=0)
        if f'ecart:{s.pk}' not in origines), ZERO)
    return especes + ecarts


def disponible_sans_generer(caisse, jour):
    """Ce que contient la caisse : solde de son compte et espèces encore en
    attente de comptabilisation. Tous centres confondus : la comptabilité est
    commune, et l'assistant comptable remet toutes les caisses sans changer
    de centre."""
    from . import ecritures as moteur
    return (solde_comptable(moteur.compte_de_caisse(caisse), jour, tous_centres=True)
            + especes_en_attente(caisse, jour))


def disponible_en_caisse(caisse, jour):
    """Espèces de la caisse, écritures du jour générées d'abord."""
    from . import ecritures as moteur
    moteur.generer(jour.replace(month=1, day=1), jour)
    return disponible_sans_generer(caisse, jour)


def encaissements_a_remettre(caisse, debut, fin):
    """Encaissements en espèces de la caisse sur la période, pas encore
    remis — la liste « Règlements à remettre en banque » de Sage. Seules les
    espèces sont sur le compte de la caisse : chèques et Mobile Money ont
    leurs propres comptes."""
    from facturation.models import Paiement
    return (Paiement.all_objects.filter(caisse=caisse, mode_paiement='especes', reglement_assurance__isnull=True,
                                    date_paiement__date__range=[debut, fin], remises__isnull=True)
            .select_related('facture__patient', 'session__caissiere').order_by('date_paiement', 'pk'))


def reglements_a_remettre(caisses, debut, fin):
    """La liste « Règlements à remettre en banque » de Sage : les
    encaissements en espèces pas encore remis, une ligne par caisse et par
    jour. Chaque ligne : {'cle', 'caisse', 'date', 'mode', 'montant', 'paiements'}."""
    lignes = {}
    for caisse in caisses:
        for p in encaissements_a_remettre(caisse, debut, fin):
            jour = timezone.localdate(p.date_paiement)
            ligne = lignes.setdefault((caisse.nom, jour, caisse.pk), {
                'cle': f'{caisse.pk}:{jour.isoformat()}', 'caisse': caisse, 'date': jour,
                'mode': 'Espèces', 'montant': ZERO, 'paiements': []})
            ligne['montant'] += p.montant
            ligne['paiements'].append(p)
    return [lignes[k] for k in sorted(lignes)]


def _paiements_remis(caisse, paiements):
    """Contrôle des encaissements cochés : de cette caisse, en espèces, pas
    encore remis. Rend leur total."""
    total = ZERO
    for p in paiements:
        if p.caisse_id != caisse.pk or p.mode_paiement != 'especes' or p.reglement_assurance_id:
            raise ErreurTresorerie(f"L'encaissement {p.numero} n'est pas un encaissement en espèces de {caisse}.")
        if p.remises.exists():
            raise ErreurTresorerie(f"L'encaissement {p.numero} a déjà été remis ({p.remises.first().numero}).")
        total += p.montant
    return total


def creer_remise(caisse, compte_tresorerie, montant, jour, par, reference='', observation='', paiements=None):
    """Remise d'un montant libre, ou des encaissements cochés (`paiements`) :
    le montant est alors leur total."""
    from .models import RemiseBanque
    from . import ecritures as moteur
    paiements = list(paiements or [])
    if paiements:
        montant = _paiements_remis(caisse, paiements)
    if montant is None or montant <= 0:
        raise ErreurTresorerie("Le montant déposé doit être positif.")
    if compte_tresorerie.compte_id == moteur.compte_de_caisse(caisse).pk:
        raise ErreurTresorerie("Une caisse ne se remet pas ses espèces à elle-même.")
    disponible = disponible_en_caisse(caisse, jour)
    if montant > disponible:
        raise ErreurTresorerie(f"La caisse {caisse} ne contient que {_francs(disponible)} F selon les comptes.")
    with transaction.atomic():
        # Rangée, avec ses écritures, dans le centre de la caisse remise.
        remise = RemiseBanque.objects.create(caisse=caisse, compte_tresorerie=compte_tresorerie, montant=montant,
                                             date=jour, reference=reference, observation=observation, cree_par=par,
                                             centre=caisse.centre)
        if paiements:
            remise.paiements.set(paiements)
        # Le OK de la remise passe ses deux écritures dans les journaux : validées,
        # numérotées, sans second passage. Si la validation est refusée (mois
        # clôturé…), la remise entière est annulée.
        moteur.valider(ecritures_remise(remise), par)
    return remise


def ecritures_remise(remise):
    """Sortie de la caisse vers le compte de virements internes (58800000
    chez l'expert), puis entrée sur le compte de destination — banque ou
    autre caisse, chacun dans son journal."""
    from . import ecritures as moteur
    transit = moteur.compte('virement_interne')
    caisse = remise.caisse
    ct = remise.compte_tresorerie
    faites = []
    origine = f'remise_sortie:{remise.pk}'
    if not Ecriture.all_objects.filter(origine=origine).exists():
        faites.append(moteur.creer_ecriture(
            moteur.journal_de_caisse(caisse), remise.date, f'Remise en banque {remise.numero} — {caisse}',
            [(transit, None, remise.montant, ZERO, ct.libelle),
             (moteur.compte_de_caisse(caisse), None, ZERO, remise.montant, ct.libelle)],
            piece=remise.reference or remise.numero, origine=origine, centre=remise.centre))
    origine = f'remise_entree:{remise.pk}'
    if not Ecriture.all_objects.filter(origine=origine).exists():
        journal = moteur.journal_de_tresorerie(ct.compte)
        faites.append(moteur.creer_ecriture(
            journal, remise.date, f'Dépôt des espèces {remise.numero} — {caisse}',
            [(ct.compte, None, remise.montant, ZERO, str(caisse)),
             (transit, None, ZERO, remise.montant, str(caisse))],
            piece=remise.reference or remise.numero, origine=origine, centre=remise.centre))
    return faites


# ─── Relevé ────────────────────────────────────────────────────────────────────

def _lire_date(texte):
    texte = texte.strip()
    for fmt in ('%d/%m/%Y', '%Y-%m-%d', '%d-%m-%Y', '%d/%m/%y', '%d.%m.%Y'):
        try:
            return datetime.strptime(texte, fmt).date()
        except ValueError:
            continue
    return None


def _lire_montant(texte):
    texte = (texte or '').strip().replace(' ', '').replace(' ', '')
    if not texte:
        return None
    if ',' in texte and '.' in texte:
        texte = texte.replace('.', '').replace(',', '.')
    else:
        texte = texte.replace(',', '.')
    try:
        return Decimal(texte)
    except InvalidOperation:
        return None


def importer_releve(compte_tresorerie, contenu, par, format_='montant'):
    """Lignes de relevé depuis un fichier CSV exporté par la banque.

    Séparateur « ; » ou « , ». Deux formats, au choix de la personne qui
    importe (le deviner serait risqué : une référence numérique passerait pour
    une colonne de montant) :
    - 'montant' : date ; libellé ; montant (positif = entrée, négatif = sortie) ; [référence]
    - 'debit_credit' : date ; libellé ; débit ; crédit ; [référence]
      (débit = sortie, crédit = entrée, vu du relevé). Les lignes d'en-tête ou
    illisibles sont ignorées et signalées ; une ligne déjà importée (même date,
    libellé et montant) ne l'est pas deux fois.
    """
    texte = contenu.decode('utf-8-sig', errors='replace') if isinstance(contenu, bytes) else contenu
    separateur = ';' if texte.count(';') >= texte.count(',') else ','
    crees, ignorees = 0, []
    for numero, champs in enumerate(csv.reader(io.StringIO(texte), delimiter=separateur), start=1):
        champs = [c.strip() for c in champs]
        if not any(champs):
            continue
        jour = _lire_date(champs[0]) if champs else None
        if jour is None or len(champs) < 3:
            ignorees.append(numero)
            continue
        libelle = champs[1]
        if format_ == 'debit_credit':
            if len(champs) < 4:
                ignorees.append(numero)
                continue
            montant = (_lire_montant(champs[3]) or ZERO) - (_lire_montant(champs[2]) or ZERO)
            reference = champs[4] if len(champs) > 4 else ''
        else:
            montant = _lire_montant(champs[2])
            reference = champs[3] if len(champs) > 3 else ''
        if not montant:
            ignorees.append(numero)
            continue
        if LigneReleve.objects.filter(compte_tresorerie=compte_tresorerie, date=jour, libelle=libelle[:255],
                                      montant=montant).exists():
            continue
        LigneReleve.objects.create(compte_tresorerie=compte_tresorerie, date=jour, libelle=libelle[:255],
                                   montant=montant, reference=reference[:100], cree_par=par)
        crees += 1
    return crees, ignorees


# ─── Rapprochement ─────────────────────────────────────────────────────────────

def _montant_ligne(ligne):
    return ligne.debit - ligne.credit


def ecritures_non_rapprochees(compte_tresorerie, fin=None):
    # Les à-nouveaux reprennent un solde, pas une opération de la banque : les
    # lignes d'origine, même d'un exercice clos, restent celles à pointer.
    return (_lignes(compte_tresorerie.compte, fin).filter(ligne_releve__isnull=True)
            .exclude(ecriture__journal__type='an')
            .select_related('ecriture__journal').order_by('ecriture__date', 'pk'))


def releve_non_rapproche(compte_tresorerie, fin=None):
    qs = compte_tresorerie.releve.filter(ligne_ecriture__isnull=True)
    return qs.filter(date__lte=fin) if fin else qs


def rapprocher(ligne_releve, ligne_ecriture):
    if ligne_releve.ligne_ecriture_id:
        raise ErreurTresorerie("Cette ligne du relevé est déjà rapprochée.")
    if LigneReleve.objects.filter(ligne_ecriture=ligne_ecriture).exists():
        raise ErreurTresorerie("Cette ligne d'écriture est déjà rapprochée.")
    if ligne_ecriture.compte_id != ligne_releve.compte_tresorerie.compte_id:
        raise ErreurTresorerie("L'écriture ne porte pas sur le compte de ce relevé.")
    if _montant_ligne(ligne_ecriture) != ligne_releve.montant:
        raise ErreurTresorerie(f"Montants différents : relevé {_francs(ligne_releve.montant)} F, "
                               f"écriture {_francs(_montant_ligne(ligne_ecriture))} F.")
    ligne_releve.ligne_ecriture = ligne_ecriture
    ligne_releve.save(update_fields=['ligne_ecriture'])


def defaire(ligne_releve):
    ligne_releve.ligne_ecriture = None
    ligne_releve.save(update_fields=['ligne_ecriture'])


def rapprochement_automatique(compte_tresorerie):
    """Pointe chaque ligne du relevé avec l'écriture de même montant la plus
    proche en date (à ±7 jours), quand il n'y a pas d'ambiguïté."""
    candidates = list(ecritures_non_rapprochees(compte_tresorerie))
    pointees = 0
    for ligne in releve_non_rapproche(compte_tresorerie).order_by('date', 'pk'):
        possibles = [l for l in candidates if _montant_ligne(l) == ligne.montant
                     and abs((l.ecriture.date - ligne.date).days) <= FENETRE_RAPPROCHEMENT]
        if not possibles:
            continue
        possibles.sort(key=lambda l: abs((l.ecriture.date - ligne.date).days))
        if len(possibles) > 1 and abs((possibles[0].ecriture.date - ligne.date).days) == \
                abs((possibles[1].ecriture.date - ligne.date).days):
            continue          # deux candidates aussi proches : au comptable de choisir
        ligne.ligne_ecriture = possibles[0]
        ligne.save(update_fields=['ligne_ecriture'])
        candidates.remove(possibles[0])
        pointees += 1
    return pointees


def comptabiliser_ligne_releve(ligne, contrepartie, par):
    """Une opération vue seulement sur le relevé (frais, agios, intérêts) :
    on la passe en écriture, et elle se rapproche aussitôt."""
    from . import ecritures as moteur
    if ligne.ligne_ecriture_id:
        raise ErreurTresorerie("Cette ligne est déjà rapprochée.")
    ct = ligne.compte_tresorerie
    montant = abs(ligne.montant)
    if ligne.montant < 0:
        lignes = [(contrepartie, None, montant, ZERO, ct.libelle), (ct.compte, None, ZERO, montant, ct.libelle)]
    else:
        lignes = [(ct.compte, None, montant, ZERO, ct.libelle), (contrepartie, None, ZERO, montant, ct.libelle)]
    with transaction.atomic():
        ecriture = moteur.creer_ecriture(moteur.journal_de_tresorerie(ct.compte), ligne.date,
                                         ligne.libelle, lignes, piece=ligne.reference, origine=f'releve:{ligne.pk}',
                                         par=par)
        rapprocher(ligne, ecriture.lignes.get(compte=ct.compte))
    return ecriture


def etat_rapprochement(compte_tresorerie, fin):
    """Solde du relevé et solde des comptes à la date, et ce qui explique l'écart."""
    ct = compte_tresorerie
    releve = ct.releve.filter(date__lte=fin)
    if ct.date_solde_initial:
        releve = releve.filter(date__gt=ct.date_solde_initial)
    solde_releve = ct.solde_initial + (releve.aggregate(s=Sum('montant'))['s'] or ZERO)
    solde_compta = solde_comptable(ct.compte, fin)
    ecritures_seules = list(ecritures_non_rapprochees(ct, fin))
    releve_seul = list(releve_non_rapproche(ct, fin))
    total_ecritures = sum((_montant_ligne(l) for l in ecritures_seules), ZERO)
    total_releve = sum((l.montant for l in releve_seul), ZERO)
    explique = solde_compta - total_ecritures + total_releve
    return {
        'solde_releve': solde_releve, 'solde_compta': solde_compta,
        'ecritures_seules': ecritures_seules, 'releve_seul': releve_seul,
        'total_ecritures': total_ecritures, 'total_releve': total_releve,
        'solde_explique': explique, 'ecart_inexplique': solde_releve - explique,
    }

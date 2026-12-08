"""
Sessions de caisse — lot 1 du module Comptabilité.

Plusieurs caissières, sur plusieurs ordinateurs, peuvent encaisser **en même
temps sur la même caisse**. Deux niveaux le permettent :

- `JourneeCaisse` : une par caisse et par jour. Elle s'ouvre avec la première
  session du jour et se clôture quand toutes les sessions sont closes, par un
  superviseur ou par une caissière qui y a travaillé.
- `SessionCaissiere` : une par caissière dans la journée. Chaque `Paiement`
  porte la session de celle qui l'a encaissé : c'est ce qui dit, pour une même
  caisse, ce que chacune a encaissé.

Organisation retenue (« option A ») : la caisse est partagée, mais chaque
caissière garde ses espèces dans **sa pochette**. Elle reçoit son propre fonds
de caisse, compte sa pochette à la clôture de sa session, et l'écart est le
sien. Un écart sur un tiroir commun ne serait imputable à personne.

La session appartient à la caissière, pas à l'ordinateur : elle la retrouve en
se reconnectant, sur n'importe quel poste. Une caissière n'a jamais qu'une
session ouverte à la fois — sinon on ne saurait plus dans quelle pochette est
l'argent.
"""
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import models
from django.db.models import Q
from django.utils import timezone

from centres.models import ModeleCentre

# Coupures du franc CFA (BCEAO) proposées au comptage. Le 500 F existe en
# billet et en pièce : les deux se comptent séparément.
BILLETS = [10000, 5000, 2000, 1000, 500]
PIECES = [500, 250, 200, 100, 50, 25, 10, 5]


def coupures():
    """[(clé, valeur, libellé)] des billets puis des pièces, pour le comptage."""
    return ([(f'b{v}', v, f'Billet de {v:,} F'.replace(',', ' ')) for v in BILLETS]
            + [(f'p{v}', v, f'Pièce de {v:,} F'.replace(',', ' ')) for v in PIECES])


class JourneeCaisse(ModeleCentre):
    """Une caisse, un jour. Elle passe par trois mains : les caissières
    l'ouvrent et la clôturent, le contrôleur (superviseur) valide le point
    journalier, puis le comptable comptabilise ses ventes."""
    STATUT = [('ouverte', 'Ouverte'), ('cloturee', 'Clôturée'), ('validee', 'Validée')]

    caisse = models.ForeignKey('facturation.Caisse', on_delete=models.PROTECT,
                               related_name='journees', verbose_name="Caisse")
    date_journee = models.DateField(verbose_name="Date")
    statut = models.CharField(max_length=10, choices=STATUT, default='ouverte')
    date_ouverture = models.DateTimeField(auto_now_add=True)
    ouverte_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='journees_caisse_ouvertes')
    date_cloture = models.DateTimeField(null=True, blank=True)
    cloturee_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='journees_caisse_cloturees')
    observations = models.TextField(blank=True)

    # Point journalier validé par le contrôleur (superviseur des caisses).
    validee_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='journees_caisse_validees')
    date_validation = models.DateTimeField(null=True, blank=True)
    observation_validation = models.TextField(blank=True)

    # Ventes comptabilisées par le comptable (écritures validées).
    comptabilisee_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name='journees_caisse_comptabilisees')
    date_comptabilisation = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.caisse} — {self.date_journee:%d/%m/%Y}"

    @property
    def est_ouverte(self):
        return self.statut == 'ouverte'

    @property
    def est_comptabilisee(self):
        return self.date_comptabilisation is not None

    def sessions_ouvertes(self):
        return self.sessions.filter(statut='ouverte')

    class Meta(ModeleCentre.Meta):
        verbose_name = "Journée de caisse"
        verbose_name_plural = "Journées de caisse"
        ordering = ['-date_journee', 'caisse__nom']
        constraints = [
            models.UniqueConstraint(fields=['caisse', 'date_journee'],
                                    name='une_journee_par_caisse_et_par_jour'),
        ]


class SessionCaissiere(ModeleCentre):
    STATUT = [('ouverte', 'Ouverte'), ('cloturee', 'Clôturée'), ('validee', 'Validée')]

    numero = models.CharField(max_length=20, unique=True, editable=False)
    journee = models.ForeignKey(JourneeCaisse, on_delete=models.PROTECT,
                                related_name='sessions', verbose_name="Journée de caisse")
    caissiere = models.ForeignKey(User, on_delete=models.PROTECT,
                                  related_name='sessions_caisse', verbose_name="Caissière")
    statut = models.CharField(max_length=10, choices=STATUT, default='ouverte')

    date_ouverture = models.DateTimeField(auto_now_add=True)
    fonds_initial = models.DecimalField(max_digits=15, decimal_places=2, default=0,
                                        verbose_name="Fonds de caisse remis")

    # Clôture — figée au moment du comptage : les montants ne bougent plus,
    # même si une facture de la session est annulée ensuite.
    date_cloture = models.DateTimeField(null=True, blank=True)
    cloturee_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='sessions_caisse_cloturees')
    cloture_d_office = models.BooleanField(
        default=False, verbose_name="Clôturée d'office",
        help_text="Clôturée par un superviseur à la place de la caissière.")
    motif_cloture_d_office = models.TextField(blank=True)
    billetage = models.JSONField(default=dict, blank=True,
                                 help_text="Nombre de billets et de pièces comptés, par coupure.")
    montant_theorique = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True,
                                            verbose_name="Espèces attendues")
    montant_compte = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True,
                                         verbose_name="Espèces comptées")
    ecart = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)
    justification_ecart = models.TextField(blank=True, verbose_name="Justification de l'écart")

    validee_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='sessions_caisse_validees')
    date_validation = models.DateTimeField(null=True, blank=True)
    observation_validation = models.TextField(blank=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(SessionCaissiere.all_objects, 'numero',
                                        f'SES{timezone.now().year}', 5)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.numero} — {self.caissiere.get_full_name() or self.caissiere.username}"

    @property
    def caisse(self):
        return self.journee.caisse

    @property
    def est_ouverte(self):
        return self.statut == 'ouverte'

    @property
    def est_du_jour(self):
        return self.journee.date_journee == timezone.localdate()

    @property
    def nom_caissiere(self):
        return self.caissiere.get_full_name() or self.caissiere.username

    class Meta(ModeleCentre.Meta):
        verbose_name = "Session de caissière"
        verbose_name_plural = "Sessions de caissière"
        ordering = ['-date_ouverture']
        constraints = [
            # Une seule pochette en cours par caissière.
            models.UniqueConstraint(fields=['caissiere'], condition=Q(statut='ouverte'),
                                    name='une_session_ouverte_par_caissiere'),
        ]
        permissions = [
            ('superviser_caisse',
             "Peut superviser les caisses (voir toutes les sessions, clôturer "
             "d'office, valider, rouvrir une journée)"),
        ]


# ─── Lot 2 : sorties de caisse, avoirs, motifs de gratuité ─────────────────────

class MotifSortie(models.Model):
    """Pourquoi de l'argent sort d'une pochette : achat de fournitures,
    course, petit entretien… Le compte de charge viendra s'y attacher avec
    le plan comptable."""
    libelle = models.CharField(max_length=120, unique=True, verbose_name="Libellé")
    actif = models.BooleanField(default=True, verbose_name="Actif")
    compte = models.ForeignKey('Compte', on_delete=models.PROTECT, null=True, blank=True,
                               related_name='motifs_sortie', verbose_name="Compte de charge",
                               help_text="Vide : le compte « Sorties de caisse (défaut) » des correspondances.")

    def __str__(self):
        return self.libelle

    class Meta:
        verbose_name = "Motif de sortie de caisse"
        verbose_name_plural = "Motifs de sortie de caisse"
        ordering = ['libelle']


class MotifGratuite(models.Model):
    """Pourquoi un patient paie moins que le tarif : indigent, personnel,
    programme… La facture garde le prix plein ; la remise et son motif disent
    l'effort social consenti."""
    libelle = models.CharField(max_length=120, unique=True, verbose_name="Libellé")
    remise_max = models.DecimalField(
        max_digits=5, decimal_places=2, default=100, verbose_name="Remise maximale (%)",
        help_text="Au-delà, seule une personne autorisée peut accorder la remise.")
    description = models.TextField(blank=True)
    actif = models.BooleanField(default=True, verbose_name="Actif")

    def __str__(self):
        return self.libelle

    class Meta:
        verbose_name = "Motif de gratuité"
        verbose_name_plural = "Motifs de gratuité"
        ordering = ['libelle']
        permissions = [
            ('accorder_remise_hors_plafond',
             "Peut accorder une remise au-delà du plafond de son motif"),
        ]


class SortieCaisse(ModeleCentre):
    """Argent remis depuis la pochette d'une caissière contre un justificatif.

    Sous le seuil de la caisse, la sortie est payée sur-le-champ. Au-dessus,
    elle attend la décision du superviseur : tant qu'elle n'est pas acceptée,
    l'argent reste dans la pochette.
    """
    STATUT = [('en_attente', 'En attente de validation'), ('payee', 'Payée'),
              ('refusee', 'Refusée'), ('annulee', 'Annulée')]

    numero = models.CharField(max_length=20, unique=True, editable=False)
    session = models.ForeignKey(SessionCaissiere, on_delete=models.PROTECT,
                                related_name='sorties', verbose_name="Session de caisse")
    motif = models.ForeignKey(MotifSortie, on_delete=models.PROTECT, related_name='sorties')
    libelle = models.CharField(max_length=255, verbose_name="Détail")
    beneficiaire = models.CharField(max_length=150, blank=True, verbose_name="Bénéficiaire")
    montant = models.DecimalField(max_digits=15, decimal_places=2)
    justificatif = models.FileField(upload_to='caisse/justificatifs/%Y/%m/', blank=True,
                                    verbose_name="Justificatif")
    convention = models.ForeignKey('Convention', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='sorties_caisse',
                                   verbose_name="Financée par la convention")
    statut = models.CharField(max_length=12, choices=STATUT, default='en_attente')
    demandee_par = models.ForeignKey(User, on_delete=models.PROTECT, related_name='sorties_demandees')
    date_demande = models.DateTimeField(auto_now_add=True)
    decidee_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='sorties_decidees')
    date_decision = models.DateTimeField(null=True, blank=True)
    observation = models.TextField(blank=True)
    date_paiement = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(SortieCaisse.all_objects, 'numero',
                                        f'SOR{timezone.now().year}', 5)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.numero} — {self.montant:,.0f} F".replace(',', ' ')

    class Meta(ModeleCentre.Meta):
        verbose_name = "Sortie de caisse"
        verbose_name_plural = "Sorties de caisse"
        ordering = ['-date_demande']


class Avoir(ModeleCentre):
    """Annulation comptable d'une facture émise ou payée.

    On ne supprime pas une vente : on l'annule par un avoir du même montant.
    Si le patient avait payé, l'avoir porte aussi le remboursement — combien,
    comment, et de quelle pochette l'argent est sorti (la session de la
    personne qui a rendu l'argent, pas celle qui l'avait encaissé).
    """
    numero = models.CharField(max_length=20, unique=True, editable=False)
    facture = models.ForeignKey('facturation.Facture', on_delete=models.PROTECT,
                                related_name='avoirs')
    montant = models.DecimalField(max_digits=15, decimal_places=2,
                                  verbose_name="Montant de l'avoir")
    motif = models.TextField(verbose_name="Cause de l'annulation")
    montant_rembourse = models.DecimalField(max_digits=15, decimal_places=2, default=0,
                                            verbose_name="Montant remboursé")
    mode_remboursement = models.CharField(max_length=20, blank=True,
                                          verbose_name="Mode de remboursement")
    reference = models.CharField(max_length=100, blank=True)
    session = models.ForeignKey(SessionCaissiere, on_delete=models.PROTECT, null=True, blank=True,
                                related_name='avoirs', verbose_name="Session de caisse")
    cree_par = models.ForeignKey(User, on_delete=models.PROTECT, related_name='avoirs_crees')
    date_creation = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(Avoir.all_objects, 'numero',
                                        f'AV{timezone.now().year}', 5)
        super().save(*args, **kwargs)

    @property
    def mode_remboursement_libelle(self):
        from facturation.models import Paiement
        return dict(Paiement.MODE).get(self.mode_remboursement, self.mode_remboursement)

    def __str__(self):
        return f"Avoir {self.numero} — facture {self.facture.numero}"

    class Meta(ModeleCentre.Meta):
        verbose_name = "Avoir"
        verbose_name_plural = "Avoirs"
        ordering = ['-date_creation']



# ─── Lot 3 : plan comptable SYCEBNL, journaux, écritures ───────────────────────

class CompteQuerySet(models.QuerySet):
    def imputables(self):
        """Comptes qu'on peut choisir sur une écriture : actifs et de détail."""
        return self.filter(actif=True, totalisation=False)


class Compte(models.Model):
    """Compte du plan comptable (SYCEBNL, structure OHADA).

    Le plan est semé par migration, se complète à l'écran ou s'importe depuis
    le fichier Excel de l'expert-comptable (export « Liste des comptes » de
    Sage 100). `a_valider` signale les comptes dont l'intitulé ou le numéro
    propre au SYCEBNL doit être confirmé par l'expert-comptable avant la
    première clôture.
    """
    # Natures de compte de Sage 100, reprises telles quelles à l'import.
    NATURE = [('', 'Aucune'), ('capitaux', 'Capitaux'), ('immobilisation', 'Immobilisation'),
              ('amortissement', 'Amortis./Provision'), ('stock', 'Stock'), ('fournisseur', 'Fournisseur'),
              ('client', 'Client'), ('salarie', 'Salarié'), ('banque', 'Banque'), ('caisse', 'Caisse'),
              ('titre', 'Titre'), ('resultat_bilan', 'Résultat-Bilan'), ('charge', 'Charge'),
              ('produit', 'Produit')]

    numero = models.CharField(max_length=12, unique=True, verbose_name="Numéro")
    intitule = models.CharField(max_length=200, verbose_name="Intitulé")
    actif = models.BooleanField(default=True)
    a_valider = models.BooleanField(default=False, verbose_name="À confirmer par l'expert-comptable")
    # Compte « Total » de Sage : il regroupe ses sous-comptes dans les états
    # mais ne reçoit jamais d'écriture.
    totalisation = models.BooleanField(default=False, verbose_name="Compte de totalisation")
    nature = models.CharField(max_length=20, choices=NATURE, blank=True, default='')

    objects = CompteQuerySet.as_manager()

    @property
    def classe(self):
        return self.numero[:1]

    def __str__(self):
        return f"{self.numero} — {self.intitule}"

    class Meta:
        verbose_name = "Compte"
        verbose_name_plural = "Plan comptable"
        ordering = ['numero']
        permissions = [
            ('passer_ecritures', "Peut valider (passer) et contre-passer les écritures comptables"),
        ]


class Journal(models.Model):
    """Journal comptable, repris des codes journaux de l'expert-comptable
    (Sage 100). Un journal de trésorerie porte son compte (banque, caisse) :
    une écriture qui mouvemente ce compte va dans ce journal."""
    # Types de Sage ; « od » est le journal Général, « an » le journal de
    # Situation (reports à nouveau).
    TYPE = [('ventes', 'Ventes'), ('achats', 'Achats'), ('tresorerie', 'Trésorerie'),
            ('od', 'Général'), ('an', 'Situation')]

    code = models.CharField(max_length=12, unique=True)
    libelle = models.CharField(max_length=120, verbose_name="Libellé")
    type = models.CharField(max_length=12, choices=TYPE)
    compte_tresorerie = models.ForeignKey('Compte', on_delete=models.PROTECT, null=True, blank=True,
                                          related_name='journaux', verbose_name="N° compte trésorerie")
    # « Numérotation des pièces » de Sage : repartir à 1 chaque mois, ou
    # numéroter en continu sur l'exercice.
    NUMEROTATION = [('mensuelle', 'Mensuelle'), ('journal', 'Journal')]
    numerotation = models.CharField(max_length=10, choices=NUMEROTATION, default='mensuelle',
                                    verbose_name="Numérotation des pièces")
    actif = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.code} — {self.libelle}"

    class Meta:
        verbose_name = "Journal comptable"
        verbose_name_plural = "Journaux comptables"
        ordering = ['code']


def collectif_deduit(numero, comptes):
    """Compte collectif d'un tiers, faute de mieux : le compte de détail le
    plus précis dont le numéro, zéros de fin ôtés, commence le numéro du
    tiers (40110001 → 40110000, 48124078 → 48124000). `comptes` : itérable
    de (numéro, pk) des comptes imputables. None si rien ne convient."""
    meilleur = None
    for num, pk in comptes:
        racine = num.rstrip('0')
        if num != numero and racine and numero.startswith(racine) \
                and (meilleur is None or len(racine) > meilleur[0]):
            meilleur = (len(racine), pk)
    return meilleur[1] if meilleur else None


class Tiers(models.Model):
    """Compte tiers du plan tiers de l'expert-comptable (Sage 100) :
    fournisseur, client (caisse, assurance, convention), salarié ou autre
    (bailleur, projet). Il se rattache à un compte collectif du plan
    comptable (401, 411, 421…), qui porte ses écritures en comptabilité
    générale."""
    TYPE = [('client', 'Client'), ('fournisseur', 'Fournisseur'), ('salarie', 'Salarié'), ('autre', 'Autre')]

    numero = models.CharField(max_length=17, unique=True, verbose_name="N° compte tiers")
    intitule = models.CharField(max_length=200, verbose_name="Intitulé du tiers")
    type = models.CharField(max_length=12, choices=TYPE)
    compte_collectif = models.ForeignKey(Compte, on_delete=models.PROTECT, null=True, blank=True,
                                         related_name='tiers', verbose_name="Compte collectif")
    ville = models.CharField(max_length=100, blank=True, verbose_name="Code postal / ville")
    actif = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.numero} — {self.intitule}"

    class Meta:
        verbose_name = "Compte tiers"
        verbose_name_plural = "Plan tiers"
        ordering = ['numero']


class CorrespondanceTiers(models.Model):
    """Quel compte tiers pour quel client du centre : « caisse:<code> » (les
    patients d'une caisse sont le client « CLIENT CAISSE … » de l'expert),
    « assurance:<code> » (l'assureur). Pendant de `Correspondance` pour le
    plan tiers."""
    cle = models.CharField(max_length=60, unique=True)
    libelle = models.CharField(max_length=150)
    tiers = models.ForeignKey(Tiers, on_delete=models.PROTECT, related_name='correspondances')

    def __str__(self):
        return f"{self.libelle} → {self.tiers.numero}"

    class Meta:
        verbose_name = "Correspondance tiers"
        verbose_name_plural = "Correspondances tiers"
        ordering = ['cle']


class Correspondance(models.Model):
    """Quel compte pour quel événement : nature de prestation, mode de
    paiement, caisse, remise, écart… Les écritures automatiques ne
    connaissent aucun numéro de compte : elles lisent cette table."""
    cle = models.CharField(max_length=60, unique=True)
    libelle = models.CharField(max_length=150)
    compte = models.ForeignKey(Compte, on_delete=models.PROTECT, related_name='correspondances')

    def __str__(self):
        return f"{self.libelle} → {self.compte.numero}"

    class Meta:
        verbose_name = "Correspondance comptable"
        verbose_name_plural = "Correspondances comptables"
        ordering = ['cle']


class Exercice(models.Model):
    STATUT = [('ouvert', 'Ouvert'), ('cloture', 'Clôturé')]
    libelle = models.CharField(max_length=40, unique=True)
    date_debut = models.DateField()
    date_fin = models.DateField()
    statut = models.CharField(max_length=10, choices=STATUT, default='ouvert')
    # Lot 8 : la clôture fige l'exercice et reporte ses soldes en à-nouveaux.
    resultat = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True,
                                   help_text="Excédent (positif) ou déficit (négatif) constaté à la clôture.")
    date_cloture = models.DateTimeField(null=True, blank=True)
    cloture_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='exercices_clotures')

    def __str__(self):
        return self.libelle

    class Meta:
        verbose_name = "Exercice comptable"
        ordering = ['-date_debut']
        permissions = [
            ('cloturer_exercice', "Peut clôturer et rouvrir un exercice comptable"),
        ]


class PeriodeCloturee(models.Model):
    """Un mois d'un journal clôturé (« Clôture des journaux » de Sage) :
    plus aucune écriture n'y entre, n'y est validée ni supprimée. On ne
    clôture qu'un mois sans brouillon."""
    journal = models.ForeignKey(Journal, on_delete=models.PROTECT, related_name='periodes_cloturees')
    mois = models.DateField(help_text="Premier jour du mois clôturé.")
    cloturee_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='periodes_cloturees')
    cloturee_le = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.journal.code} — {self.mois:%m/%Y}"

    class Meta:
        verbose_name = "Période clôturée"
        verbose_name_plural = "Périodes clôturées"
        ordering = ['-mois', 'journal__code']
        constraints = [models.UniqueConstraint(fields=['journal', 'mois'], name='periode_cloturee_unique')]


class Ecriture(ModeleCentre):
    """Écriture comptable : un en-tête, des lignes équilibrées.

    Née en brouillon (générée depuis la facturation et la caisse, ou saisie en
    opération diverse), elle reçoit son numéro **à la validation** — sans trou,
    selon la numérotation de son journal : par mois (« Mensuelle ») ou sur
    tout l'exercice (« Journal ») — et ne se modifie plus. Une erreur se
    corrige par contre-passation.
    """
    STATUT = [('brouillon', 'Brouillon'), ('validee', 'Validée')]

    journal = models.ForeignKey(Journal, on_delete=models.PROTECT, related_name='ecritures')
    exercice = models.ForeignKey(Exercice, on_delete=models.PROTECT, related_name='ecritures')
    numero = models.PositiveIntegerField(null=True, blank=True,
                                         help_text="Attribué à la validation, sans trou.")
    # Figés à la validation : la suite dans laquelle le numéro a été pris
    # (« mensuelle » : celle du mois `periode` ; « journal » : celle de
    # l'exercice). Une écriture garde sa référence si le journal change de mode.
    numerotation = models.CharField(max_length=10, choices=Journal.NUMEROTATION, default='journal')
    periode = models.DateField(null=True, blank=True, help_text="Premier jour du mois, en numérotation mensuelle.")
    date = models.DateField()
    libelle = models.CharField(max_length=255)
    piece = models.CharField(max_length=60, blank=True, verbose_name="Pièce")
    # « N° facture » de Sage : le document commercial de l'écriture (document
    # des ventes de la journée, facture, avoir, facture du fournisseur).
    numero_facture = models.CharField(max_length=120, blank=True, verbose_name="N° facture")
    statut = models.CharField(max_length=10, choices=STATUT, default='brouillon')
    # Clé de l'événement d'origine (« paiement:12 », « facture:7 »…) : une
    # génération relancée ne crée jamais deux fois la même écriture.
    origine = models.CharField(max_length=60, null=True, blank=True, unique=True)
    contre_passation_de = models.OneToOneField('self', on_delete=models.PROTECT, null=True, blank=True,
                                               related_name='contre_passee_par')
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='ecritures_creees')
    date_creation = models.DateTimeField(auto_now_add=True)
    validee_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='ecritures_validees')
    date_validation = models.DateTimeField(null=True, blank=True)

    @property
    def reference(self):
        if self.numero is None:
            return 'Brouillon'
        if self.numerotation == 'mensuelle' and self.periode:
            return f"{self.journal.code}-{self.periode:%Y-%m}-{self.numero:04d}"
        return f"{self.journal.code}-{self.exercice.libelle}-{self.numero:05d}"

    def totaux(self):
        from django.db.models import Sum
        t = self.lignes.aggregate(d=Sum('debit'), c=Sum('credit'))
        return t['d'] or 0, t['c'] or 0

    def __str__(self):
        return f"{self.reference} — {self.libelle}"

    class Meta(ModeleCentre.Meta):
        verbose_name = "Écriture comptable"
        verbose_name_plural = "Écritures comptables"
        ordering = ['-date', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['journal', 'exercice', 'numero'],
                                    condition=models.Q(numerotation='journal'),
                                    name='numero_unique_par_journal_et_exercice'),
            models.UniqueConstraint(fields=['journal', 'periode', 'numero'],
                                    condition=models.Q(numerotation='mensuelle'),
                                    name='numero_unique_par_journal_et_mois'),
        ]


class LigneEcriture(models.Model):
    ecriture = models.ForeignKey(Ecriture, on_delete=models.CASCADE, related_name='lignes')
    compte = models.ForeignKey(Compte, on_delete=models.PROTECT, related_name='lignes')
    libelle = models.CharField(max_length=255, blank=True)
    tiers = models.CharField(max_length=150, blank=True, help_text="Patient, assureur, fournisseur…")
    # Compte du plan tiers (Sage) : seulement sur un compte de classe 4. Le
    # texte `tiers` garde le nom lisible (le patient, par exemple), le compte
    # tiers dit à qui la créance ou la dette est due (la caisse cliente).
    compte_tiers = models.ForeignKey('Tiers', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='lignes', verbose_name="Compte tiers")
    # Lettrage (Sage) : les lignes d'un même compte et d'un même tiers qui se
    # soldent — une facture et ses règlements — portent la même lettre.
    lettre = models.CharField(max_length=4, blank=True, default='', db_index=True)
    lettree_le = models.DateField(null=True, blank=True, verbose_name="Lettrée le")
    debit = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    credit = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    # Axe « financement » : la convention qui porte cette charge ou cette
    # ressource. Vide = fonds propres du centre.
    convention = models.ForeignKey('Convention', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='lignes_ecriture')

    class Meta:
        verbose_name = "Ligne d'écriture"
        ordering = ['pk']



# ─── Lot 5 : bailleurs, conventions, dons, budget ──────────────────────────────

class Bailleur(models.Model):
    """Partenaire financier : bailleur, État, ONG, fondation, entreprise,
    particulier donateur."""
    TYPE = [('bailleur', 'Bailleur de fonds'), ('etat', 'État / collectivité'), ('ong', 'ONG / association'),
            ('fondation', 'Fondation'), ('entreprise', 'Entreprise'), ('particulier', 'Particulier')]
    nom = models.CharField(max_length=200, unique=True)
    sigle = models.CharField(max_length=30, blank=True)
    type = models.CharField(max_length=12, choices=TYPE, default='bailleur')
    contact = models.CharField(max_length=150, blank=True, verbose_name="Personne de contact")
    telephone = models.CharField(max_length=30, blank=True, verbose_name="Téléphone")
    email = models.EmailField(blank=True)
    adresse = models.TextField(blank=True)
    actif = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.sigle} — {self.nom}" if self.sigle else self.nom

    class Meta:
        verbose_name = "Bailleur / partenaire"
        verbose_name_plural = "Bailleurs et partenaires"
        ordering = ['nom']


class Convention(ModeleCentre):
    """Financement accordé par un bailleur pour un projet, sur une période.

    Les versements reçus sont des ressources de la convention ; les dépenses
    lui sont imputées par l'axe « financement » des lignes d'écriture. Le reste
    non utilisé en fin d'exercice devient un fonds dédié.
    """
    STATUT = [('active', 'Active'), ('suspendue', 'Suspendue'), ('terminee', 'Terminée')]

    code = models.CharField(max_length=20, unique=True, editable=False)
    bailleur = models.ForeignKey(Bailleur, on_delete=models.PROTECT, related_name='conventions')
    intitule = models.CharField(max_length=255, verbose_name="Projet / objet")
    reference = models.CharField(max_length=80, blank=True, verbose_name="Référence du bailleur")
    date_debut = models.DateField(verbose_name="Début")
    date_fin = models.DateField(verbose_name="Fin")
    montant_accorde = models.DecimalField(max_digits=15, decimal_places=2, verbose_name="Montant accordé")
    compte_ressource = models.ForeignKey(
        'Compte', on_delete=models.PROTECT, related_name='conventions',
        verbose_name="Compte de ressource",
        help_text="Compte crédité à chaque versement (subvention d'exploitation, d'équipement…).")
    statut = models.CharField(max_length=10, choices=STATUT, default='active')
    description = models.TextField(blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.code:
            from core.numerotation import prochain_code
            self.code = prochain_code(Convention.all_objects, 'code', f'CONV{timezone.now().year}', 3)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.code} — {self.intitule}"

    class Meta(ModeleCentre.Meta):
        verbose_name = "Convention de financement"
        verbose_name_plural = "Conventions de financement"
        ordering = ['-date_debut']


class LigneBudgetaire(models.Model):
    """Ligne du budget d'une convention : ce que le bailleur autorise à dépenser."""
    convention = models.ForeignKey(Convention, on_delete=models.CASCADE, related_name='lignes_budget')
    libelle = models.CharField(max_length=200, verbose_name="Ligne budgétaire")
    compte = models.ForeignKey('Compte', on_delete=models.PROTECT, related_name='lignes_budgetaires',
                               help_text="Les dépenses imputées sur ce compte (et ses sous-comptes) s'y rattachent.")
    montant_prevu = models.DecimalField(max_digits=15, decimal_places=2, verbose_name="Montant prévu")

    class Meta:
        verbose_name = "Ligne budgétaire de convention"
        ordering = ['compte__numero']


class Versement(ModeleCentre):
    """Argent reçu d'un bailleur au titre d'une convention."""
    MODE = [('virement', 'Virement'), ('cheque', 'Chèque'), ('mobile_money', 'Mobile Money'),
            ('especes', 'Espèces')]
    numero = models.CharField(max_length=20, unique=True, editable=False)
    convention = models.ForeignKey(Convention, on_delete=models.PROTECT, related_name='versements')
    date = models.DateField()
    montant = models.DecimalField(max_digits=15, decimal_places=2)
    mode = models.CharField(max_length=15, choices=MODE, default='virement')
    reference = models.CharField(max_length=100, blank=True, verbose_name="Référence (n° de virement…)")
    observation = models.TextField(blank=True)
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(Versement.all_objects, 'numero', f'VER{timezone.now().year}', 4)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.numero} — {self.montant:,.0f} F".replace(',', ' ')

    class Meta(ModeleCentre.Meta):
        verbose_name = "Versement de bailleur"
        ordering = ['-date', '-pk']


class Don(ModeleCentre):
    """Don reçu, en argent ou en nature (médicaments, matériel…).

    Un don en nature est valorisé : il entre dans les comptes comme un
    actif (stock, matériel) en contrepartie d'une ressource. Un don peut être
    affecté à une convention.
    """
    NATURE = [('especes', 'Espèces'), ('cheque', 'Chèque'), ('virement', 'Virement'),
              ('mobile_money', 'Mobile Money'), ('nature', 'En nature')]
    numero = models.CharField(max_length=20, unique=True, editable=False)
    donateur = models.ForeignKey(Bailleur, on_delete=models.PROTECT, null=True, blank=True, related_name='dons',
                                 help_text="Vide : donateur anonyme ou ponctuel (nom ci-dessous).")
    donateur_nom = models.CharField(max_length=200, blank=True, verbose_name="Nom du donateur")
    date = models.DateField()
    nature = models.CharField(max_length=15, choices=NATURE, default='especes')
    montant = models.DecimalField(max_digits=15, decimal_places=2, verbose_name="Montant ou valeur estimée")
    description = models.TextField(blank=True, help_text="Pour un don en nature : ce qui a été reçu, quantités.")
    compte_actif = models.ForeignKey(
        'Compte', on_delete=models.PROTECT, null=True, blank=True, related_name='dons_en_nature',
        verbose_name="Compte de l'actif reçu", help_text="Don en nature : stock de médicaments, matériel…")
    convention = models.ForeignKey(Convention, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='dons', verbose_name="Affecté à la convention")
    reference = models.CharField(max_length=100, blank=True)
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(Don.all_objects, 'numero', f'DON{timezone.now().year}', 4)
        super().save(*args, **kwargs)

    @property
    def nom_donateur(self):
        return str(self.donateur) if self.donateur_id else (self.donateur_nom or 'Donateur anonyme')

    def __str__(self):
        return f"{self.numero} — {self.nom_donateur}"

    class Meta(ModeleCentre.Meta):
        verbose_name = "Don"
        ordering = ['-date', '-pk']


class LigneBudget(models.Model):
    """Budget annuel du centre, par compte (charges et ressources)."""
    exercice = models.ForeignKey('Exercice', on_delete=models.CASCADE, related_name='budget')
    compte = models.ForeignKey('Compte', on_delete=models.PROTECT, related_name='lignes_budget')
    montant = models.DecimalField(max_digits=15, decimal_places=2, verbose_name="Montant annuel prévu")

    class Meta:
        verbose_name = "Ligne du budget annuel"
        ordering = ['compte__numero']
        constraints = [models.UniqueConstraint(fields=['exercice', 'compte'], name='une_ligne_de_budget_par_compte')]



# ─── Lot 6 : tiers payants (assurances, mutuelles) ─────────────────────────────

class BordereauAssurance(ModeleCentre):
    """Envoi groupé à un assureur des factures d'une période, pour qu'il règle
    sa part. Une facture ne figure que sur un seul bordereau."""
    STATUT = [('prepare', 'Préparé'), ('envoye', 'Envoyé'), ('regle_partiel', 'Réglé en partie'),
              ('regle', 'Réglé')]
    numero = models.CharField(max_length=20, unique=True, editable=False)
    assurance = models.ForeignKey('patients.Assurance', on_delete=models.PROTECT, related_name='bordereaux')
    date_debut = models.DateField(verbose_name="Factures du")
    date_fin = models.DateField(verbose_name="au")
    statut = models.CharField(max_length=15, choices=STATUT, default='prepare')
    date_envoi = models.DateField(null=True, blank=True, verbose_name="Envoyé le")
    observation = models.TextField(blank=True)
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(BordereauAssurance.all_objects, 'numero', f'BOR{timezone.now().year}', 4)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.numero} — {self.assurance}"

    class Meta(ModeleCentre.Meta):
        verbose_name = "Bordereau d'assurance"
        verbose_name_plural = "Bordereaux d'assurance"
        ordering = ['-cree_le']


class ReglementAssurance(ModeleCentre):
    """Argent reçu d'un assureur. Il est réparti sur les factures (celles d'un
    bordereau, ou les plus anciennes) sous forme de paiements « Assurance »."""
    MODE = [('virement', 'Virement'), ('cheque', 'Chèque'), ('mobile_money', 'Mobile Money'),
            ('especes', 'Espèces')]
    numero = models.CharField(max_length=20, unique=True, editable=False)
    assurance = models.ForeignKey('patients.Assurance', on_delete=models.PROTECT, related_name='reglements')
    bordereau = models.ForeignKey(BordereauAssurance, on_delete=models.PROTECT, null=True, blank=True,
                                  related_name='reglements')
    date = models.DateField()
    montant = models.DecimalField(max_digits=15, decimal_places=2)
    mode = models.CharField(max_length=15, choices=MODE, default='virement')
    reference = models.CharField(max_length=100, blank=True, verbose_name="Référence (n° de virement, de chèque…)")
    observation = models.TextField(blank=True)
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(ReglementAssurance.all_objects, 'numero', f'REG{timezone.now().year}', 4)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.numero} — {self.assurance} — {self.montant:,.0f} F".replace(',', ' ')

    class Meta(ModeleCentre.Meta):
        verbose_name = "Règlement d'assurance"
        verbose_name_plural = "Règlements d'assurance"
        ordering = ['-date', '-pk']



# ─── Lot 7 : trésorerie, rapprochements, refus des assureurs ───────────────────

class CompteTresorerie(models.Model):
    """Compte bancaire, porte-monnaie Mobile Money ou caisse hors guichet
    (petite caisse, caisse principale) du centre, rattaché à son compte
    comptable (classe 5). C'est sur lui qu'on rapproche le relevé, et vers lui
    qu'une caisse remet ses espèces."""
    TYPE = [('banque', 'Banque'), ('mobile_money', 'Mobile Money'), ('caisse', 'Caisse')]
    libelle = models.CharField(max_length=120, unique=True, verbose_name="Libellé")
    type = models.CharField(max_length=15, choices=TYPE, default='banque')
    compte = models.OneToOneField('Compte', on_delete=models.PROTECT, related_name='compte_tresorerie',
                                  verbose_name="Compte comptable")
    etablissement = models.CharField(max_length=120, blank=True, verbose_name="Banque / opérateur")
    numero = models.CharField(max_length=60, blank=True, verbose_name="N° de compte (RIB) ou de téléphone")
    solde_initial = models.DecimalField(max_digits=15, decimal_places=2, default=0,
                                        verbose_name="Solde du relevé au départ")
    date_solde_initial = models.DateField(null=True, blank=True, verbose_name="à la date du")
    actif = models.BooleanField(default=True)

    def __str__(self):
        return self.libelle

    class Meta:
        verbose_name = "Compte de trésorerie"
        verbose_name_plural = "Comptes de trésorerie"
        ordering = ['libelle']


class RemiseBanque(ModeleCentre):
    """Espèces d'une caisse déposées en banque. Passe par le compte de
    virements internes (585) : sortie de la caisse, puis entrée en banque."""
    numero = models.CharField(max_length=20, unique=True, editable=False)
    date = models.DateField()
    caisse = models.ForeignKey('facturation.Caisse', on_delete=models.PROTECT, related_name='remises_banque')
    compte_tresorerie = models.ForeignKey(CompteTresorerie, on_delete=models.PROTECT, related_name='remises',
                                          verbose_name="Déposé sur")
    montant = models.DecimalField(max_digits=15, decimal_places=2)
    reference = models.CharField(max_length=100, blank=True, verbose_name="N° du bordereau de versement")
    observation = models.TextField(blank=True)
    # Encaissements remis, quand la remise est faite en les cochant (comme
    # « Règlements à remettre en banque » de Sage) ; vide pour une remise
    # d'un montant libre. Un encaissement n'est remis qu'une fois.
    paiements = models.ManyToManyField('facturation.Paiement', blank=True, related_name='remises',
                                       verbose_name="Encaissements remis")
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(RemiseBanque.all_objects, 'numero', f'REM{timezone.now().year}', 4)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.numero} — {self.montant:,.0f} F".replace(',', ' ')

    class Meta(ModeleCentre.Meta):
        verbose_name = "Remise d'espèces en banque"
        verbose_name_plural = "Remises d'espèces en banque"
        ordering = ['-date', '-pk']


class BonSortie(ModeleCentre):
    """Bon de sortie d'une caisse hors guichet (la petite caisse), saisi par
    l'assistant comptable — à ne pas confondre avec `SortieCaisse`, qui sort
    de la pochette d'une caissière pendant sa session.

    Saisi en brouillon, puis validé ; vient ensuite l'équilibrage : l'écriture
    est proposée d'après le bon (compte du motif, libellé, montant au débit ;
    la caisse au crédit) et se passe dans le journal de la caisse. Le lien
    avec l'écriture tient à son origine « bon_sortie:<pk> » : si le brouillon
    d'écriture est supprimé, le bon redevient « à équilibrer »."""
    STATUT = [('brouillon', 'Brouillon'), ('valide', 'Validé'), ('annule', 'Annulé')]

    numero = models.CharField(max_length=20, unique=True, editable=False)
    date = models.DateField()
    caisse = models.ForeignKey(CompteTresorerie, on_delete=models.PROTECT, related_name='bons_sortie',
                               limit_choices_to={'type': 'caisse'}, verbose_name="Caisse")
    motif = models.ForeignKey(MotifSortie, on_delete=models.PROTECT, related_name='bons_sortie')
    libelle = models.CharField(max_length=255, verbose_name="Objet de la dépense")
    beneficiaire = models.CharField(max_length=150, blank=True, verbose_name="Bénéficiaire")
    montant = models.DecimalField(max_digits=15, decimal_places=2)
    justificatif = models.FileField(upload_to='caisse/bons_sortie/%Y/%m/', blank=True,
                                    verbose_name="Justificatif")
    convention = models.ForeignKey('Convention', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='bons_sortie', verbose_name="Financée par la convention")
    statut = models.CharField(max_length=10, choices=STATUT, default='brouillon')
    cree_par = models.ForeignKey(User, on_delete=models.PROTECT, related_name='bons_sortie_crees')
    cree_le = models.DateTimeField(auto_now_add=True)
    valide_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='bons_sortie_valides')
    valide_le = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(BonSortie.all_objects, 'numero', f'BS{timezone.now().year}', 5)
        super().save(*args, **kwargs)

    @property
    def origine(self):
        return f'bon_sortie:{self.pk}'

    @property
    def ecriture(self):
        if not hasattr(self, '_ecriture'):
            self._ecriture = Ecriture.all_objects.filter(origine=self.origine).first() if self.pk else None
        return self._ecriture

    @property
    def etape(self):
        """Où en est le bon : brouillon, à équilibrer, équilibré, annulé."""
        if self.statut != 'valide':
            return self.statut
        return 'equilibre' if self.ecriture else 'a_equilibrer'

    ETAPES = {'brouillon': 'Brouillon', 'a_equilibrer': 'À équilibrer', 'equilibre': 'Équilibré',
              'annule': 'Annulé'}

    @property
    def etape_libelle(self):
        return self.ETAPES[self.etape]

    def __str__(self):
        return f"{self.numero} — {self.montant:,.0f} F".replace(',', ' ')

    class Meta(ModeleCentre.Meta):
        verbose_name = "Bon de sortie (petite caisse)"
        verbose_name_plural = "Bons de sortie (petite caisse)"
        ordering = ['-date', '-pk']


class LigneReleve(models.Model):
    """Une ligne du relevé de la banque ou de l'opérateur Mobile Money.

    Montant positif : argent entré sur le compte ; négatif : argent sorti.
    Rapprochée, elle pointe la ligne d'écriture qui lui correspond.
    """
    compte_tresorerie = models.ForeignKey(CompteTresorerie, on_delete=models.CASCADE, related_name='releve')
    date = models.DateField()
    libelle = models.CharField(max_length=255, verbose_name="Libellé")
    reference = models.CharField(max_length=100, blank=True)
    montant = models.DecimalField(max_digits=15, decimal_places=2)
    ligne_ecriture = models.OneToOneField('LigneEcriture', on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name='ligne_releve', verbose_name="Rapprochée avec")
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    @property
    def rapprochee(self):
        return self.ligne_ecriture_id is not None

    class Meta:
        verbose_name = "Ligne de relevé"
        verbose_name_plural = "Lignes de relevé"
        ordering = ['date', 'pk']


class RejetAssurance(ModeleCentre):
    """Refus par un assureur de tout ou partie de sa part sur une facture.

    Deux suites possibles : la somme passe à la charge du patient (sa part
    augmente), ou elle est abandonnée et passée en perte.
    """
    DECISION = [('patient', 'Reportée sur le patient'), ('perte', 'Passée en perte')]
    numero = models.CharField(max_length=20, unique=True, editable=False)
    facture = models.ForeignKey('facturation.Facture', on_delete=models.PROTECT, related_name='rejets_assurance')
    assurance = models.ForeignKey('patients.Assurance', on_delete=models.PROTECT, related_name='rejets')
    date = models.DateField()
    montant = models.DecimalField(max_digits=15, decimal_places=2)
    decision = models.CharField(max_length=10, choices=DECISION)
    motif = models.TextField(verbose_name="Motif du refus")
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(RejetAssurance.all_objects, 'numero', f'REJ{timezone.now().year}', 4)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.numero} — facture {self.facture.numero}"

    class Meta(ModeleCentre.Meta):
        verbose_name = "Refus d'assurance"
        verbose_name_plural = "Refus d'assurance"
        ordering = ['-date', '-pk']



# ─── Lot 8 : achats, dons en nature en stock ───────────────────────────────────

class FactureFournisseur(ModeleCentre):
    """Facture reçue d'un fournisseur : la dette (401) naît à sa réception,
    elle s'éteint par ses règlements. Chaque ligne dit le compte de charge ou
    d'immobilisation, et peut être imputée à une convention."""
    numero = models.CharField(max_length=20, unique=True, editable=False)
    fournisseur = models.CharField(max_length=150)
    # Le fournisseur dans le plan tiers, retrouvé par son intitulé : sa dette
    # va sur son compte collectif (401…, 481… pour une immobilisation).
    compte_tiers = models.ForeignKey('Tiers', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='factures_fournisseur', verbose_name="Compte tiers")
    reference = models.CharField(max_length=100, blank=True, verbose_name="N° de la facture du fournisseur")
    date = models.DateField(verbose_name="Date de la facture")
    date_echeance = models.DateField(null=True, blank=True, verbose_name="Échéance")
    objet = models.CharField(max_length=255, blank=True)
    convention = models.ForeignKey(Convention, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='factures_fournisseur', verbose_name="Financée par la convention")
    commande_stock = models.ForeignKey('stock.CommandeStock', on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='factures_fournisseur', verbose_name="Commande de stock")
    commande_achat = models.ForeignKey('achats.CommandeAchat', on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='factures_fournisseur', verbose_name="Commande d'achat")
    montant_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    justificatif = models.FileField(upload_to='comptabilite/factures_fournisseurs/%Y/', blank=True)
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(FactureFournisseur.all_objects, 'numero', f'FFO{timezone.now().year}', 4)
        super().save(*args, **kwargs)

    @property
    def montant_regle(self):
        return sum((r.montant for r in self.reglements.all()), Decimal('0'))

    @property
    def reste(self):
        return self.montant_total - self.montant_regle

    def __str__(self):
        return f"{self.numero} — {self.fournisseur}"

    class Meta(ModeleCentre.Meta):
        verbose_name = "Facture fournisseur"
        verbose_name_plural = "Factures fournisseurs"
        ordering = ['-date', '-pk']


class LigneFactureFournisseur(models.Model):
    facture = models.ForeignKey(FactureFournisseur, on_delete=models.CASCADE, related_name='lignes')
    compte = models.ForeignKey(Compte, on_delete=models.PROTECT, related_name='lignes_achat',
                               help_text="Charge (classe 6) ou immobilisation (classe 2).")
    libelle = models.CharField(max_length=255, verbose_name="Libellé")
    montant = models.DecimalField(max_digits=15, decimal_places=2)

    class Meta:
        verbose_name = "Ligne de facture fournisseur"
        ordering = ['pk']


class ReglementFournisseur(ModeleCentre):
    MODE = [('virement', 'Virement'), ('cheque', 'Chèque'), ('mobile_money', 'Mobile Money'), ('especes', 'Espèces')]
    numero = models.CharField(max_length=20, unique=True, editable=False)
    facture = models.ForeignKey(FactureFournisseur, on_delete=models.PROTECT, related_name='reglements')
    date = models.DateField()
    montant = models.DecimalField(max_digits=15, decimal_places=2)
    mode = models.CharField(max_length=15, choices=MODE, default='virement')
    compte_tresorerie = models.ForeignKey(CompteTresorerie, on_delete=models.PROTECT, null=True, blank=True,
                                          related_name='reglements_fournisseurs', verbose_name="Payé depuis",
                                          help_text="Vide : le compte par défaut du mode de paiement.")
    reference = models.CharField(max_length=100, blank=True, verbose_name="Référence (n° de chèque, de virement…)")
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from core.numerotation import prochain_code
            self.numero = prochain_code(ReglementFournisseur.all_objects, 'numero', f'RGF{timezone.now().year}', 4)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.numero} — {self.facture.fournisseur}"

    class Meta(ModeleCentre.Meta):
        verbose_name = "Règlement fournisseur"
        verbose_name_plural = "Règlements fournisseurs"
        ordering = ['-date', '-pk']


class LigneDon(models.Model):
    """Produit reçu dans un don en nature, entré dans le stock central."""
    don = models.ForeignKey(Don, on_delete=models.CASCADE, related_name='lignes')
    produit = models.ForeignKey('stock.Produit', on_delete=models.PROTECT, related_name='lignes_don')
    quantite = models.DecimalField(max_digits=12, decimal_places=2)
    valeur_unitaire = models.DecimalField(max_digits=12, decimal_places=2)
    numero_lot = models.CharField(max_length=50, blank=True)
    date_peremption = models.DateField(null=True, blank=True)
    mouvement = models.OneToOneField('stock.MouvementStock', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='ligne_don')

    @property
    def montant(self):
        return (self.quantite * self.valeur_unitaire).quantize(Decimal('0.01'))

    class Meta:
        verbose_name = "Produit reçu en don"
        verbose_name_plural = "Produits reçus en don"
        ordering = ['pk']

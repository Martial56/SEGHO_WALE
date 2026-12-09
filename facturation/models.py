from decimal import Decimal, ROUND_HALF_UP

from django.db import models
from django.contrib.auth.models import User

from centres.models import ModeleCentre


class Acte(models.Model):
    code = models.CharField(max_length=50, unique=True)
    libelle = models.CharField(max_length=300)
    categorie = models.CharField(max_length=100, blank=True)
    prix = models.DecimalField(max_digits=10, decimal_places=2)
    actif = models.BooleanField(default=True)

    def __str__(self): return f"{self.code} - {self.libelle}"
    class Meta: verbose_name = "Acte médical"


#: Catégorie d'article (services.CategorieArticle.code) → type de facture.
#: Cette table vivait en JavaScript dans templates/facturation/create_facture.html,
#: où elle servait à interdire les lignes d'une autre nature. Elle sert
#: maintenant à l'inverse : toutes les lignes sont permises, et c'est le type de
#: la facture qui se déduit de ce qu'on y a mis.
#:
#: `AE` (Autres examens) et `EG` (Électrocardiogramme) apparaissaient des deux
#: côtés dans l'ancienne table ; il a fallu trancher — au laboratoire pour le
#: premier, à l'imagerie pour le second.
#: Les montants s'arrêtent au franc CFA près. Une multiplication de deux
#: Decimal additionne leurs décimales : `quantite` (2) × `prix_unitaire` (2)
#: donne un résultat à 4 décimales, et la remise le pousse à 6. Affiché tel
#: quel dans un gabarit, ça donnait « 4 000,0000 » là où on attend « 4 000 ».
#: On arrondit donc à la source, une fois, plutôt que de rattraper l'affichage
#: à chaque endroit qui montre un montant.
CENTIMES = Decimal('0.01')


def arrondi_monetaire(valeur):
    """Montant ramené à deux décimales, arrondi comptable (0,5 → 1)."""
    return Decimal(valeur).quantize(CENTIMES, rounding=ROUND_HALF_UP)


CATEGORIE_VERS_TYPE = {
    'CS':   'consultation',
    'SN':   'soins',
    'VC':   'soins',
    'MO':   'hospitalisation',
    'MT':   'hospitalisation',
    'MD':   'pharmacie',
    'EX':   'laboratoire',
    'AE':   'laboratoire',
    'EG':   'imagerie',
    'EC':   'imagerie',
    'RD':   'imagerie',
}


class Facture(ModeleCentre):
    STATUT = [('brouillon','Brouillon'),('emise','Émise'),('payee','Payée'),('annulee','Annulée')]
    TYPE = [('consultation','Consultation'),('soins','Soins'),('hospitalisation','Hospitalisation'),('pharmacie','Pharmacie'),('laboratoire','Laboratoire'),('imagerie','Imagerie'),('mixte','Mixte'),('autre','Autre')]

    numero = models.CharField(max_length=20, unique=True, editable=False)
    patient = models.ForeignKey('patients.Patient', on_delete=models.CASCADE, related_name='factures')
    consultation = models.ForeignKey('consultations.Consultation', on_delete=models.SET_NULL, null=True, blank=True)
    hospitalisation = models.ForeignKey('hospitalisation.Hospitalisation', on_delete=models.SET_NULL, null=True, blank=True)
    rendez_vous = models.ForeignKey(
        'patients.RendezVous', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='factures', verbose_name='Rendez-vous',
    )
    ordonnance = models.ForeignKey(
        'consultations.Ordonnance', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='factures', verbose_name='Ordonnance',
    )
    type_facture = models.CharField(max_length=20, choices=TYPE, default='consultation')
    date_emission = models.DateTimeField(auto_now_add=True)
    date_echeance = models.DateField(null=True, blank=True)
    montant_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    montant_assurance = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    ticket_moderateur = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    montant_paye = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    statut = models.CharField(max_length=20, choices=STATUT, default='brouillon')
    notes = models.TextField(blank=True)
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    # Obligatoire dès qu'une ligne porte une remise (voir
    # comptabilite.gratuites) : la facture garde le prix plein, le motif dit
    # pourquoi le patient paie moins.
    motif_remise = models.ForeignKey(
        'comptabilite.MotifGratuite', on_delete=models.PROTECT, null=True, blank=True,
        related_name='factures', verbose_name="Motif de remise / gratuité")
    # Tiers payant : l'assureur qui doit `montant_assurance`. Repris de la fiche
    # du patient quand une part assurance est saisie (voir `save`).
    assurance = models.ForeignKey(
        'patients.Assurance', on_delete=models.PROTECT, null=True, blank=True,
        related_name='factures', verbose_name="Assurance / mutuelle")
    bordereau_assurance = models.ForeignKey(
        'comptabilite.BordereauAssurance', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='factures', verbose_name="Bordereau d'assurance")
    # Part assurance refusée et abandonnée (passée en perte) : elle ne sera
    # jamais encaissée, mais la facture est soldée (comptabilite.RejetAssurance).
    montant_perte = models.DecimalField(max_digits=15, decimal_places=2, default=0,
                                        verbose_name="Montant passé en perte")

    def save(self, *args, **kwargs):
        if not self.numero:
            from django.utils import timezone
            now = timezone.now()
            annee = now.year
            date_part = now.strftime('%y%m%d')
            # all_objects : le numéro reste unique tous centres confondus. Le
            # compter sur `objects`, cloisonné, redonnerait un numéro déjà pris
            # dans l'autre centre.
            count = Facture.all_objects.count() + 1
            numero = f"VTES/{annee}/{date_part}{count:04d}"
            while Facture.all_objects.filter(numero=numero).exists():
                count += 1
                numero = f"VTES/{annee}/{date_part}{count:04d}"
            self.numero = numero
        if self.montant_assurance and not self.assurance_id and self.patient_id:
            self.assurance_id = self.patient.assurance_id
        super().save(*args, **kwargs)

    # ── Part patient / part assurance (tiers payant) ─────────────────────────
    @property
    def part_assurance(self):
        """Ce que l'assureur doit : la part saisie, jamais plus que la facture."""
        if not self.assurance_id or not self.montant_assurance:
            return Decimal('0')
        return min(self.montant_assurance, self.montant_total)

    @property
    def part_patient(self):
        return self.montant_total - self.part_assurance

    def _paye_par(self, assurance):
        from django.db.models import Sum
        qs = self.paiements.filter(mode_paiement='assurance', reglement_assurance__isnull=False)
        total = qs.aggregate(s=Sum('montant'))['s'] or Decimal('0')
        return total if assurance else (self.montant_paye or Decimal('0')) - total

    @property
    def reste_assurance(self):
        return max(self.part_assurance - self._paye_par(True) - (self.montant_perte or 0), Decimal('0'))

    @property
    def reste_patient(self):
        return max(self.part_patient - self._paye_par(False), Decimal('0'))

    @property
    def reglee_par_le_patient(self):
        """Le patient ne doit plus rien : la facture est payée, ou il a réglé sa
        part et seul l'assureur reste dû. C'est ce qui lui donne droit aux
        produits et au démarrage du soin, sans attendre l'assureur."""
        if self.statut == 'payee':
            return True
        return (self.statut != 'annulee' and self.part_assurance > 0
                and self.part_patient - self._paye_par(False) <= 0)

    @property
    def solde_restant(self):
        return self.montant_total - self.montant_paye - (self.montant_perte or 0)

    def recalculer_total(self, save=True):
        """Recalcule montant_total en sommant montant_ligne de toutes les lignes.
        Idempotent : plusieurs appels successifs produisent le même résultat."""
        total = sum(ligne.montant_ligne for ligne in self.lignes.all())
        self.montant_total = round(total, 2)
        if save:
            self.save(update_fields=['montant_total'])
        return self.montant_total

    def types_des_lignes(self):
        """Natures distinctes présentes dans les lignes, dans l'ordre de `TYPE`.

        Une ligne sans article ni produit — saisie à la main, ou enregistrée
        avant que le lien soit posé — ne compte pour aucune nature : on ne sait
        pas ce qu'elle est, et la deviner d'après son libellé serait un pari.
        """
        vus = set()
        for ligne in self.lignes.select_related('article__categorie', 'produit'):
            # Un produit du stock — médicament ou consommable — relève de la
            # pharmacie, quelle que soit sa catégorie de rangement.
            if ligne.produit_id:
                vus.add('pharmacie')
                continue
            article = ligne.article
            code = article.categorie.code if article and article.categorie_id else None
            type_ = CATEGORIE_VERS_TYPE.get(code)
            if type_:
                vus.add(type_)
        ordre = [code for code, _ in self.TYPE]
        return [t for t in ordre if t in vus]

    def deduire_type(self):
        """Type déduit du contenu, ou None s'il n'y a rien pour trancher.

        Une seule nature donne ce type, plusieurs donnent « Mixte ». None quand
        aucune ligne ne porte d'article : le type déjà posé est alors conservé
        plutôt que remplacé par une valeur inventée.
        """
        types = self.types_des_lignes()
        if not types:
            return None
        return types[0] if len(types) == 1 else 'mixte'

    def appliquer_type_deduit(self, save=True):
        """Aligne `type_facture` sur le contenu. Sans effet si rien ne le dit."""
        type_ = self.deduire_type()
        if type_ is None or type_ == self.type_facture:
            return self.type_facture
        self.type_facture = type_
        if save:
            self.save(update_fields=['type_facture'])
        return type_

    def __str__(self): return f"Facture {self.numero}"
    class Meta(ModeleCentre.Meta):
        verbose_name = "Facture"
        ordering = ['-date_emission']
        permissions = [
            ('can_valider_facture', 'Peut valider une facture (brouillon → émise)'),
            # Annuler, chez nous, veut dire rembourser : l'argent ressort de la
            # caisse. Ce n'est donc pas la même main que celle qui corrige une
            # facture, d'où un droit distinct de `change_facture`.
            ('can_annuler_facture', 'Peut annuler une facture (et rembourser)'),
        ]


class LigneFacture(models.Model):
    facture = models.ForeignKey(Facture, on_delete=models.CASCADE, related_name='lignes')
    acte = models.ForeignKey(Acte, on_delete=models.SET_NULL, null=True, blank=True)
    # L'article du catalogue d'où vient la ligne. Le formulaire n'enregistrait
    # que son nom : la catégorie, connue à l'écran et servant à filtrer, était
    # jetée à la sauvegarde. Sans elle, impossible de dire de quelle nature est
    # une ligne — donc impossible d'en déduire le type de la facture.
    # Nul sur les lignes d'avant ce champ, et sur celles saisies à la main.
    article = models.ForeignKey(
        'services.Articleservice', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='lignes_facture', verbose_name="Article")
    # Le produit du stock, quand la ligne vient de la pharmacie plutôt que du
    # catalogue de prestations. Les deux liens coexistent parce que les deux
    # catalogues existent : `article` porte les actes et les examens,
    # `produit` les médicaments et les consommables. Une facture peut mêler les
    # deux — une consultation, une radio et une boîte de paracétamol.
    produit = models.ForeignKey(
        'stock.Produit', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='lignes_facture', verbose_name="Produit")
    # La ligne d'ordonnance dont vient cette ligne, quand la caisse a facturé
    # une prescription. Nul sur une ligne ajoutée au comptoir — elle n'a pas été
    # prescrite — et c'est cette absence qui la distingue.
    #
    # Sans ce lien, personne ne pouvait répondre à « cette ligne d'ordonnance
    # a-t-elle été payée ? ». Le patient qui disait avoir déjà un médicament le
    # voyait retirer de la facture, puis servi quand même au comptoir : la
    # dispensation partait de l'ordonnance, qui ignore tout de la caisse.
    ligne_ordonnance = models.ForeignKey(
        'consultations.LigneOrdonnance', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='lignes_facture',
        verbose_name="Ligne d'ordonnance")
    # La ligne de demande d'examen que cette ligne facture. Même rôle que
    # `ligne_ordonnance` du côté pharmacie : savoir, examen par examen, lequel
    # a été payé.
    ligne_demande_examen = models.ForeignKey(
        'laboratoire.LigneDemandeExamen', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='lignes_facture',
        verbose_name="Ligne de demande d'examen")
    libelle = models.CharField(max_length=300)
    quantite = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    prix_unitaire = models.DecimalField(max_digits=12, decimal_places=2)
    remise = models.DecimalField(max_digits=5, decimal_places=2, default=0)

    @property
    def montant_ligne(self):
        return arrondi_monetaire(
            self.quantite * self.prix_unitaire * (1 - self.remise / 100))

    class Meta:
        verbose_name = 'ligne facture'
        verbose_name_plural = 'lignes facture'
        # Le prix du catalogue n'est qu'un défaut : une perfusion vaut ce que
        # valent les produits qu'on y a mis, et le montant ne se connaît qu'au
        # comptoir. Sans ce droit, la case reste figée sur le prix catalogue —
        # un prix libre est aussi une remise sans trace.
        permissions = [
            ('can_modifier_prix_ligne',
             "Peut modifier le prix d'une ligne de facture"),
        ]


class Paiement(ModeleCentre):
    MODE = [('especes','Espèces'),('cheque','Chèque'),('mobile_money','Mobile Money'),('virement','Virement'),('assurance','Assurance'),('bon','Bon')]

    numero = models.CharField(max_length=20, unique=True, editable=False)
    facture = models.ForeignKey(Facture, on_delete=models.CASCADE, related_name='paiements')
    montant = models.DecimalField(max_digits=15, decimal_places=2)
    mode_paiement = models.CharField(max_length=20, choices=MODE)
    # Où l'argent est entré. Le champ « Journal » des écrans d'encaissement
    # existait déjà, mais le navigateur ne l'envoyait pas et le serveur ne le
    # lisait pas : le choix du caissier était perdu, et aucun paiement ne savait
    # de quelle caisse il relevait. SET_NULL plutôt que CASCADE — supprimer une
    # caisse ne doit pas effacer les encaissements passés par elle.
    caisse = models.ForeignKey(
        'facturation.Caisse', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='paiements', verbose_name="Caisse")
    # Session de la caissière qui a encaissé (comptabilite.SessionCaissiere) :
    # c'est elle qui dit, pour une caisse partagée, qui a reçu l'argent. Vide
    # pour les paiements antérieurs aux sessions de caisse.
    session = models.ForeignKey(
        'comptabilite.SessionCaissiere', on_delete=models.PROTECT, null=True, blank=True,
        related_name='paiements', verbose_name="Session de caisse")
    # Paiement de la part assurance, issu du règlement d'un assureur : il ne
    # passe par aucune caisse, et sa trésorerie est comptée avec le règlement.
    reglement_assurance = models.ForeignKey(
        'comptabilite.ReglementAssurance', on_delete=models.PROTECT, null=True, blank=True,
        related_name='paiements', verbose_name="Règlement d'assurance")
    # Ce que le patient a tendu, quand il a payé en espèces. `montant` reste ce
    # qui était dû : compter le billet entier gonflerait la caisse de la monnaie
    # rendue. Nul sur les autres modes, où il n'y a pas de monnaie.
    montant_recu = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True,
        verbose_name="Montant reçu")
    # Opérateur d'un paiement Mobile Money (Wave, Orange Money, MoMo…) : un
    # compte de trésorerie par opérateur, pour savoir à la clôture ce qui est
    # arrivé sur chaque compte marchand et le rapprocher de son relevé. Vide
    # sur les autres modes, et sur les paiements antérieurs à ce choix.
    operateur = models.ForeignKey(
        'comptabilite.CompteTresorerie', on_delete=models.PROTECT, null=True, blank=True,
        related_name='paiements', verbose_name="Opérateur Mobile Money",
        limit_choices_to={'type': 'mobile_money'})
    # N° de transaction de l'opérateur pour un paiement Mobile Money ; le
    # mémo de la caissière pour les autres modes.
    reference = models.CharField(max_length=100, blank=True)
    date_paiement = models.DateTimeField(auto_now_add=True)
    recu_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    notes = models.TextField(blank=True)

    def save(self, *args, **kwargs):
        if not self.numero:
            from django.utils import timezone
            annee = timezone.now().year
            prefix = f"PAI{annee}"
            # all_objects : voir Facture.save — le numéro est unique tous
            # centres confondus.
            last = Paiement.all_objects.filter(numero__startswith=prefix).order_by('-pk').first()
            count = (int(last.numero[len(prefix):]) + 1) if last else 1
            self.numero = f"{prefix}{count:07d}"
        super().save(*args, **kwargs)

    @property
    def monnaie_rendue(self):
        """Différence entre ce qui a été tendu et ce qui était dû.

        None quand rien n'a été saisi — les paiements antérieurs à ce champ, et
        tous ceux qui ne sont pas en espèces. Jamais négatif : un patient qui
        donne moins que le dû ne se voit pas rendre de monnaie, la facture
        reste simplement partiellement réglée.
        """
        if self.montant_recu is None:
            return None
        return max(self.montant_recu - self.montant, 0)

    def __str__(self): return f"Paiement {self.numero} - {self.montant} F"
    class Meta(ModeleCentre.Meta):
        verbose_name = "Paiement"
        ordering = ['-date_paiement']
        # Remplace un nom de groupe écrit en dur : un groupe se renomme dans
        # /admin/ et cassait le contrôle en silence, une permission non.
        permissions = [
            ('can_encaisser', 'Peut enregistrer un encaissement'),
        ]


class Caisse(models.Model):
    """Journal d'encaissement — « où l'argent est entré ».

    Venait de l'application `caisse`, supprimée : elle ne servait plus qu'à
    fournir cette liste, ses deux autres tables (sessions et transactions)
    n'ayant jamais reçu une seule ligne. Le modèle vit désormais là où il est
    lu, à côté de `Facture` et `Paiement`.

    Volontairement pas un `ModeleCentre` : la caisse reste visible de tous
    les centres (la comptabilité et le superviseur sont communs). Son champ
    `centre` dit seulement où elle se trouve : ses journées et ses sessions y
    sont rangées, quel que soit le centre actif de qui l'ouvre.
    """

    nom = models.CharField(max_length=100, verbose_name="Nom")
    code = models.CharField(max_length=20, unique=True, verbose_name="Code")
    centre = models.ForeignKey('centres.Centre', on_delete=models.PROTECT, null=True, blank=True,
                               related_name='caisses', verbose_name="Centre")
    actif = models.BooleanField(default=True, verbose_name="Active")
    # Codes séparés par des virgules, pris dans `Paiement.MODE`. Une liste
    # plutôt qu'une table de liaison : les modes sont une énumération figée du
    # code, pas une donnée que l'utilisateur ajoute.
    modes_paiement = models.CharField(
        max_length=200, blank=True, default='especes',
        verbose_name="Modes de paiement acceptés")
    # Personnes habilitées à ouvrir une session sur cette caisse. Aucune
    # désignée : toute personne ayant le droit d'encaisser peut l'utiliser
    # (voir comptabilite.caisse.caisses_autorisees).
    caissiers = models.ManyToManyField(
        User, blank=True, related_name='caisses_habilitees',
        verbose_name="Caissières habilitées")
    # Une sortie de caisse (petite dépense) au-delà de ce montant attend la
    # validation d'un superviseur avant de quitter la pochette.
    seuil_sortie = models.DecimalField(
        max_digits=15, decimal_places=2, default=10000,
        verbose_name="Seuil de validation des sorties (F)")

    def __str__(self): return self.nom

    #: Mode retenu quand une caisse n'en déclare aucun. Une caisse qui
    #: n'accepterait rien ne serait pas une caisse, et l'espèce est le cas
    #: courant au guichet.
    MODE_PAR_DEFAUT = 'especes'

    @property
    def modes(self):
        """Codes des modes acceptés, dans l'ordre de `Paiement.MODE`.

        Seuls les modes cochés sont proposés à l'encaissement. Les codes
        inconnus — un mode retiré du modèle depuis — sont écartés au passage.
        """
        choisis = {m for m in self.modes_paiement.split(',') if m}
        retenus = [code for code, _ in Paiement.MODE if code in choisis]
        return retenus or [self.MODE_PAR_DEFAUT]

    @property
    def modes_libelles(self):
        libelles = dict(Paiement.MODE)
        return [libelles[code] for code in self.modes]

    @property
    def total_encaisse(self):
        """Somme des paiements passés par cette caisse.

        Calculé, et non stocké : le champ `solde_actuel` qu'il remplace n'était
        écrit par aucun code. Ses quatre valeurs totalisaient 1 326 040 F quand
        l'ensemble des paiements jamais enregistrés en pesait 79 701 — seize
        fois moins. Un nombre que personne ne tient finit toujours par mentir.

        « Total encaissé » et non « solde » : une caisse a aussi un fonds de
        départ, des sorties, des versements en banque, dont l'application ne
        sait rien. Promettre un solde serait promettre plus qu'on ne tient.

        Les factures annulées sont écartées : chez nous annuler vaut
        remboursement, l'argent est ressorti du tiroir. Leurs paiements restent
        en base — la trace de ce qui est entré puis reparti — mais ils ne
        comptent plus ici, comme ils ne comptent plus dans les totaux de la
        liste des factures. Les deux écrans doivent dire le même chiffre.

        La vue de liste pose l'annotation `total` pour éviter une requête par
        ligne ; cette propriété sert les appels isolés.
        """
        from django.db.models import Sum
        # all_objects : `self.paiements` passe par le gestionnaire filtré par
        # centre, qui ne rend rien hors d'une requête HTTP — le total serait 0
        # dans un shell ou une commande. L'annotation de la vue de liste compte
        # elle aussi tous les centres, les deux chiffres doivent concorder.
        return Paiement.all_objects.filter(caisse=self).exclude(
            facture__statut='annulee').aggregate(s=Sum('montant'))['s'] or 0

    class Meta:
        verbose_name = "Caisse"
        verbose_name_plural = "Caisses"
        ordering = ['nom']
        # Libellés français : l'écran d'attribution des droits aux groupes
        # affiche ces textes tels quels. Même parti pris que sur hospitalisation
        # et soins — `default_permissions = ()` empêche Django d'ajouter en plus
        # ses quatre entrées anglaises.
        default_permissions = ()
        permissions = [
            ('view_caisse', 'Peut consulter les caisses'),
            ('add_caisse', 'Peut créer une caisse'),
            ('change_caisse', 'Peut modifier une caisse'),
            ('delete_caisse', 'Peut supprimer une caisse'),
        ]

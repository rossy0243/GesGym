# Formule étudiant : suivi par université

*Fiche pour l'équipe Royal Gym (réception, caisse, gérant, propriétaire)*

## En une phrase

GesGym sait désormais **qui est étudiant** et **dans quelle université**. On peut donc suivre les chiffres de la formule étudiant université par université.

## Les règles

1. **Qui est étudiant ?** Un membre qui a acheté au moins une fois une formule cochée « formule étudiant ». Ceux qui l'ont achetée avant la mise à jour sont comptés aussi.
2. **L'université est obligatoire à la vente d'une formule étudiant.** La caisse refuse d'encaisser tant qu'aucune université n'est choisie, sauf si l'étudiant est déjà rattaché à une université.
3. **On choisit l'université dans une liste, on ne tape pas son nom.** C'est le gérant ou le propriétaire qui tient cette liste. Cela évite d'avoir « UNIKIN » et « Univ. Kinshasa » comme deux universités différentes.
4. **Matricule et date de validité de la carte : facultatifs par défaut, obligatoires si le gérant ou le propriétaire le décide.** La case se trouve dans Membres > Étudiants > Universités et formules (« Rendre obligatoires le matricule et la date de validité de la carte »). Si elle est cochée, une formule étudiant ne se vend que si l'étudiant a un matricule et une carte encore valide le jour de la vente (déjà connus ou saisis à la vente). Une carte expirée bloque alors la vente jusqu'à ce qu'on saisisse la date de la nouvelle carte. L'entrée dans la salle n'est jamais bloquée par ce réglage. Si la case n'est pas cochée, remplissez ces champs si vous les avez. Un même matricule ne peut pas appartenir à deux étudiants de la même université. Quand ils sont facultatifs, une carte expirée ne bloque ni la vente ni l'entrée : elle apparaît en rouge pour qu'on demande la nouvelle. À la caisse, un champ laissé vide ne change pas ce qui est déjà connu.
5. **La carte d'étudiant n'est pas obligatoire.** Si vous l'avez vue, cochez « J'ai vu la carte d'étudiant » : votre nom et la date sont enregistrés. Le rapport montre combien d'étudiants n'ont pas encore été vérifiés.
6. **Un étudiant n'a qu'une université à la fois.** S'il change d'université, on met sa fiche à jour, et tout son historique passe à la nouvelle université.
7. **Une université ne se supprime pas, elle se « retire ».** Elle disparaît alors des listes de choix, mais ses étudiants et ses chiffres sont conservés.
8. **Les formules ne changent pas.** Cocher « formule étudiant » ne modifie ni le prix, ni la durée, ni les avantages, ni les abonnements déjà vendus.

## Qui fait quoi

| Rôle | Ce qu'il peut faire |
|---|---|
| Propriétaire, gérant | Choisir les formules étudiant, gérer la liste des universités, rendre le matricule et la carte obligatoires ou facultatifs, voir les statistiques et le bloc « Formule étudiant » du tableau de bord |
| Réception | Rattacher les étudiants, changer leur université, noter que la carte a été vue |
| Caisse | Choisir l'université au moment de vendre une formule étudiant |

## Au quotidien

### Vendre une formule étudiant (Caisse du jour > Nouveau paiement)

1. Choisissez le client, puis la formule étudiant.
2. Un encadré « Université de l'étudiant » apparaît. Il indique si le client est **déjà rattaché** (vous pouvez alors le laisser vide) ou **pas encore rattaché** (choisissez son université).
3. Si vous les avez, saisissez le matricule et la date de validité de la carte. Si vous avez vu sa carte, cochez « J'ai vu la carte d'étudiant ».
4. Encaissez comme d'habitude.

### Rattacher les étudiants déjà inscrits (Membres > Étudiants)

- La section **« À rattacher »** liste les membres qui ont déjà acheté une formule étudiant mais n'ont pas d'université.
- Quand l'un d'eux passe à l'accueil, choisissez son université, saisissez si possible son matricule et la date de validité de sa carte, cochez « Carte vue » si vous l'avez vue, puis cliquez sur **Rattacher**.
- Dans **« Étudiants rattachés »**, vous pouvez changer l'université, le matricule ou la date de validité d'un étudiant, ou cliquer sur « J'ai vu la carte ». La recherche fonctionne aussi par matricule, et le filtre « Carte expirée » liste les cartes à renouveler.

### Première mise en place (gérant ou propriétaire : Membres > Étudiants > Universités et formules)

1. Cochez la ou les formules étudiant, puis cliquez sur **Enregistrer**.
2. Ajoutez les universités, avec leur nom complet et leur sigle (par exemple « Université de Kinshasa » et « UNIKIN »).
3. Demandez à la réception de vider progressivement la liste « À rattacher ».

## Sur le tableau de bord

Le bloc **« Formule étudiant »** reprend les chiffres clés de la période affichée sur le tableau de bord : étudiants actifs, nouveaux étudiants, recettes et nombre de ventes, taux de renouvellement, et les 3 universités qui comptent le plus d'étudiants actifs. Il signale aussi les étudiants sans université et les cartes expirées ; un clic mène directement à la liste concernée. Le bouton « Détail par université » ouvre le rapport complet. Ce bloc n'apparaît que lorsqu'au moins une formule est marquée « formule étudiant ».

## Lire les statistiques (Rapports > Étudiants par université)

Choisissez une période : ce mois-ci, le mois dernier, les 3 derniers mois, cette année ou des dates précises.

| Indicateur | Ce qu'il compte |
|---|---|
| Étudiants | Tous les étudiants connus de l'université, sans tenir compte de la période |
| Actifs aujourd'hui | Étudiants dont l'abonnement étudiant couvre aujourd'hui (hors pause). Ce chiffre ne dépend pas de la période choisie |
| Abonnés sur la période | Étudiants dont un abonnement étudiant couvre au moins un jour de la période |
| Nouveaux | Étudiants dont le **tout premier** abonnement étudiant a été vendu pendant la période |
| Abonnements vendus | Abonnements étudiant vendus pendant la période, renouvellements compris, comptés à la date de vente |
| Recettes (CDF) | Argent réellement encaissé pour ces abonnements pendant la période. Un abonnement offert compte pour 0. C'est la même règle que le rapport financier |
| Renouvellement | Parmi les abonnements étudiant terminés pendant la période (jusqu'à hier), la part des étudiants qui ont repris un abonnement, quelle que soit la formule, au plus tard **30 jours** après la fin. Un renouvellement en avance compte aussi |
| Passages | Entrées accordées à ces étudiants. Un second passage le même jour ne compte pas |
| Passages / étudiant | Passages divisés par le nombre d'étudiants abonnés sur la période |
| Carte non vérifiée | Étudiants rattachés dont personne n'a encore vu la carte |
| Carte expirée | Étudiants dont la date de validité saisie est dépassée. Une carte sans date saisie n'est jamais comptée comme expirée |

La ligne **« Université non renseignée »** regroupe les étudiants pas encore rattachés. Elle diminue au fur et à mesure que la réception les rattache.

> À savoir : le taux de renouvellement des dernières semaines peut encore augmenter, car un étudiant dont l'abonnement vient de finir a encore 30 jours pour se réabonner.

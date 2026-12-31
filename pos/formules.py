"""
Presentation des formules au moment de la vente.

Triee par nom, la liste melait durees et tarifs : « Premium », « Premium Annuel »
et « Premium Trimestriel » se suivaient sur trois lignes presque identiques. Ici
on range par duree, puis par prix : le caissier trouve d'abord la duree, et ne
compare plus que des formules reellement differentes.
"""


def libelle_duree(jours):
    """« 1 mois », « 3 mois », « 1 an »... ou le nombre de jours s'il n'est pas rond."""
    if jours <= 1:
        return "À la journée"
    if jours < 28:
        return "Moins d'un mois"

    mois = round(jours / 30.4)
    # 30, 31, 90, 92, 360 ou 365 jours sont des mois pleins pour le client ; 45
    # jours n'en sont pas, et le dire « 1 mois » serait faux.
    if mois and abs(jours - 30.4 * mois) <= max(2.5, mois / 2):
        if mois % 12 == 0:
            annees = mois // 12
            return "1 an" if annees == 1 else f"{annees} ans"
        return f"{mois} mois"
    return f"{jours} jours"


def grouper_par_duree(plans):
    """``[{"libelle": "1 mois", "plans": [...]}, ...]``, du plus court au plus long."""
    groupes = []
    for plan in sorted(plans, key=lambda p: (p.duration_days, p.price, p.name)):
        libelle = libelle_duree(plan.duration_days)
        if not groupes or groupes[-1]["libelle"] != libelle:
            groupes.append({"libelle": libelle, "plans": []})
        groupes[-1]["plans"].append(plan)
    return groupes

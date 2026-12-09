from django.contrib.auth.decorators import login_required
from subscriptions import avantages
from django.db import transaction
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils.timezone import localtime, now
from django.views.decorators.http import require_POST

from members import invitations
from members.models import Member
from smartclub.access_control import ACCESS_ROLES
from smartclub.decorators import module_required, role_required
from datetime import timedelta

from django.core.paginator import Paginator

from compte.models import User

from . import door, relectures
from .models import AccessLog


# Ancien refus, devenu une simple mention. Le lecteur decide seul et
# ouvre : refuser ici affichait un feu vert sur le terminal pendant que
# le journal enregistrait un refus.
RETURN_LABEL = "Retour dans la salle"

# Refus oppose a un second passage presente autrement que par le visage.
# Le message s'adresse a l'equipe autant qu'au membre : il dit pourquoi.
SHARED_CREDENTIAL_REASON = (
    "Deja entre aujourd'hui. Un second passage n'est accepte que par reconnaissance faciale."
)
EXPIRED_QR_REASON = "QR code expire. Ouvrez l'espace membre pour obtenir le nouveau QR code."


def _today():
    return localtime(now()).date()


NO_SUBSCRIPTION_REASON = "Aucun abonnement enregistre"


def _subscription_refusal_reason(member):
    """
    Explique pourquoi un membre n'a pas d'abonnement valable aujourd'hui.

    Quatre situations tres differentes se presentaient sous le meme libelle :
    l'agent au portique ne savait pas s'il fallait encaisser, reactiver ou
    simplement dire au membre de revenir. On nomme donc le cas exact.
    """
    today = _today()
    subscriptions = member.subscriptions.filter(gym=member.gym, is_active=True)

    paused = (
        subscriptions.filter(is_paused=True, start_date__lte=today)
        .order_by("-end_date")
        .first()
    )
    if paused:
        return "Abonnement en pause"

    upcoming = (
        subscriptions.filter(is_paused=False, start_date__gt=today)
        .order_by("start_date")
        .first()
    )
    if upcoming:
        return f"Abonnement valable a partir du {upcoming.start_date:%d/%m/%Y}"

    expired = (
        member.subscriptions.filter(gym=member.gym, end_date__lt=today)
        .order_by("-end_date")
        .first()
    )
    if expired:
        return f"Abonnement echu le {expired.end_date:%d/%m/%Y}"

    return NO_SUBSCRIPTION_REASON


def _member_has_valid_access(member, require_valid_qr=False):
    if not member.is_active:
        return False, "Membre inactif"

    if member.status == "suspended":
        return False, "Membre suspendu"

    if require_valid_qr and member.qr_code_is_expired:
        return False, EXPIRED_QR_REASON

    # Un abonnement en pause met aussi en attente celui paye d'avance qui le
    # suit : sans cela, le membre entrerait pendant sa pause.
    en_pause = member.subscriptions.filter(
        gym=member.gym, is_active=True, is_paused=True
    ).exists()
    has_valid_subscription = not en_pause and member.subscriptions.filter(
        gym=member.gym,
        is_active=True,
        is_paused=False,
        start_date__lte=_today(),
        end_date__gte=_today(),
    ).exists()

    if not has_valid_subscription:
        return False, _subscription_refusal_reason(member)

    return True, ""


def _member_already_checked_in_today(gym, member):
    return AccessLog.objects.filter(
        gym=gym,
        member=member,
        access_granted=True,
        check_in_time__date=_today(),
    ).exists()


def _today_stats(gym):
    # Le personnel et les fiches du terminal ne comptent pas dans les
    # passages des membres : ils ont leur propre ligne ailleurs.
    logs_today = AccessLog.objects.filter(
        gym=gym,
        check_in_time__date=_today(),
    ).entrees().hors_personnel()

    return {
        # Un retour n'est pas une nouvelle visite : sans cette exclusion, un
        # membre qui ressort et revient compterait double.
        #
        # Une ouverture commandee depuis l'application n'en est pas une non
        # plus : personne ne s'est presente, et la compter gonflerait la
        # frequentation d'entrees sans visage.
        "entries": logs_today.filter(
            access_granted=True, is_return=False, member__isnull=False
        ).count(),
        "returns": logs_today.filter(is_return=True).count(),
        # Un invite n'est pas un abonne : il se compte, mais ailleurs.
        "guests": logs_today.filter(
            access_granted=True, guest_pass__isnull=False
        ).count(),
        "denied": logs_today.filter(access_granted=False).count(),
    }


# Cent passages par page : une journee chargee tient sur une page ou deux.
PASSAGES_PAR_PAGE = 100

# Sans periode choisie, l'historique montre la semaine ecoulee : c'est la
# question courante ("qui est passe ces jours-ci"), et cela borne la page.
JOURS_HISTORIQUE_PAR_DEFAUT = 7


def _fenetre_historique(request):
    """
    La periode couverte par l'historique, telle que demandee ou par defaut.

    Une date illisible dans l'adresse ne doit pas casser la page : on retombe
    sur la semaine ecoulee.
    """
    from datetime import date as _date

    def _lire(valeur, defaut):
        try:
            return _date.fromisoformat((valeur or "").strip())
        except ValueError:
            return defaut

    aujourd_hui = _today()
    debut_defaut = aujourd_hui - timedelta(days=JOURS_HISTORIQUE_PAR_DEFAUT - 1)

    depuis = _lire(request.GET.get("date_from"), debut_defaut)
    jusqu_a = _lire(request.GET.get("date_to"), aujourd_hui)
    if depuis > jusqu_a:
        depuis, jusqu_a = jusqu_a, depuis
    return depuis, jusqu_a


def _record_access(
    gym, member, user, method, require_valid_qr=False, device=None,
    allow_return=False, device_event_id="", sens=AccessLog.SENS_ENTREE,
):
    """
    Enregistre un passage et tranche s'il ouvre la porte.

    ``allow_return`` n'est vrai que pour un visage reconnu par le lecteur.
    Un QR code se prete, un nom se donne a l'accueil, un badge se passe de
    main en main : pour ces trois-la, un second passage le meme jour reste
    refuse, sinon un membre ferait entrer un ami avec ses identifiants. Un
    visage, personne ne peut le presenter a votre place.
    """
    # Le lecteur lit parfois deux fois de suite : le passage deja enregistre
    # fait foi, et la porte s'ouvre sans qu'une seconde ligne apparaisse.
    deja = relectures.passage_recent(gym, member=member, sens=sens)
    if deja is not None:
        return True, relectures.RELECTURE_REASON, deja

    with transaction.atomic():
        member = Member.objects.select_for_update().get(id=member.id, gym=gym)
        access_granted, reason = _member_has_valid_access(
            member,
            require_valid_qr=require_valid_qr,
        )

        deja_entre = access_granted and _member_already_checked_in_today(gym, member)

        est_un_retour = False
        if deja_entre and allow_return:
            # Visage reconnu : le membre est ressorti puis revenu. Le lecteur
            # lui a deja ouvert de toute facon ; refuser ici afficherait un
            # feu vert sur le terminal pendant qu'on enregistre un refus.
            est_un_retour = True
            reason = RETURN_LABEL
        elif deja_entre:
            # QR code, badge ou saisie du nom : ces identifiants se pretent.
            # Un second passage le meme jour, c'est peut-etre quelqu'un d'autre.
            access_granted = False
            reason = SHARED_CREDENTIAL_REASON

        log = AccessLog.objects.create(
            gym=gym,
            member=member,
            sens=sens,
            access_granted=access_granted,
            is_return=est_un_retour,
            denial_reason=reason,
            device_used=method,
            scanned_by=user,
            device=device,
            device_event_id=device_event_id,
        )

    return access_granted, reason, log


def _serialize_log(log):
    checked_at = localtime(log.check_in_time)

    # Une ouverture commandee depuis l'application n'a pas de membre : la
    # ligne porte alors le geste, pas une personne qui se serait presentee.
    return {
        "id": log.id,
        "member": log.nom_affiche,
        "phone": log.telephone_affiche,
        "qr_code": str(log.member.qr_code) if log.member else "",
        "time": checked_at.strftime("%H:%M"),
        "date": checked_at.strftime("%d/%m/%Y"),
        "date_iso": checked_at.strftime("%Y-%m-%d"),
        # Un retour se distingue d'une premiere entree : l'equipe doit voir
        # qu'il ne s'agit pas d'une visite supplementaire.
        "status": (
            "return" if log.is_return
            else "success" if log.access_granted
            else "denied"
        ),
        "is_return": log.is_return,
        "reason": log.denial_reason or "",
        "method": log.device_used or "-",
        "agent": log.scanned_by.get_full_name() or log.scanned_by.username if log.scanned_by else "-",
        "agent_id": str(log.scanned_by_id or ""),
    }

#vue (scanner + pointage manuel)
@login_required
@role_required(ACCESS_ROLES)
@module_required("ACCESS")
def acces_dashboard(request):
    gym = request.gym
    query = (request.GET.get("q") or "").strip()
    member_id = request.GET.get("member")
    section = request.GET.get("section", "scan")
    members = []
    selected_member = None

    # recherche membre (pointage manuel)
    if query:

        members = Member.objects.filter(
            gym=gym
        ).filter(
            Q(first_name__icontains=query) |
            Q(last_name__icontains=query) |
            Q(phone__icontains=query)
        ).order_by("first_name")[:10]


    # membre sélectionné
    if member_id:

        selected_member = get_object_or_404(
            Member,
            id=member_id,
            gym=gym
        )


    stats = _today_stats(gym)
    recent_logs = AccessLog.objects.filter(
        gym=gym
    ).select_related("member", "scanned_by", "guest_pass", "employee").order_by("-check_in_time")[:10]
    # L'historique portait les 200 derniers passages, sans le dire : la page
    # annoncait "200 entrees" comme s'il n'y en avait que 200, et rien ne
    # permettait de remonter plus loin. On borne par une periode - la semaine
    # ecoulee par defaut - et on tourne les pages.
    depuis, jusqu_a = _fenetre_historique(request)
    historique = (
        AccessLog.objects.filter(
            gym=gym,
            check_in_time__date__gte=depuis,
            check_in_time__date__lte=jusqu_a,
        )
        .select_related("member", "scanned_by", "guest_pass", "employee")
        .order_by("-check_in_time")
    )
    pages = Paginator(historique, PASSAGES_PAR_PAGE)
    page_historique = pages.get_page(request.GET.get("page"))

    parametres = request.GET.copy()
    parametres.pop("page", None)

    # Les agents se lisent sur les comptes, pas en parcourant tout le journal :
    # sur cinquante mille passages, l'ancien calcul chargeait cinquante mille
    # lignes pour afficher cinq noms.
    unique_agents = (
        User.objects.filter(access_scans__gym=gym)
        .distinct()
        .order_by("first_name", "last_name", "username")
    )


    return render(request, "access/acces.html", {
        "members": members,
        "selected_member": selected_member,
        "today_entries": stats["entries"],
        "today_denied": stats["denied"],
        "today_guests": stats["guests"],
        "section": section,
        "recent_logs": recent_logs,
        "history_logs": page_historique,
        "history_page": page_historique,
        "history_total": pages.count,
        "history_depuis": depuis.isoformat(),
        "history_jusqu_a": jusqu_a.isoformat(),
        "filtres_conserves": parametres.urlencode(),
        "history_agents": unique_agents,
    })

def _legacy_member_access_unused(request, qr_code):
    return member_access(request, qr_code)


@login_required
@role_required(ACCESS_ROLES)
@module_required("ACCESS")
def realtime_access(request):
    logs = AccessLog.objects.filter(
        gym=request.gym
    ).select_related("member", "scanned_by", "guest_pass", "employee").order_by("-check_in_time")[:10]

    return JsonResponse([_serialize_log(log) for log in logs], safe=False)


@login_required
@role_required(ACCESS_ROLES)
@require_POST
@module_required("ACCESS")
def manual_access_entry(request, member_id):
    member = get_object_or_404(
        Member,
        id=member_id,
        gym=request.gym
    )

    access_granted, reason, log = _record_access(
        gym=request.gym,
        member=member,
        user=request.user,
        method="Manuel",
    )

    door_status = door.summarize(
        door.open_doors(request.gym) if access_granted else []
    )

    return JsonResponse({
        "member": f"{member.first_name} {member.last_name}",
        "member_id": member.id,
        # Le kit se remet la ou le membre arrive : apres le scan comme apres une
        # ouverture manuelle, l'accueil voit ce qui lui revient.
        "avantages": avantages.etat(member),
        "access": access_granted,
        "reason": reason,
        "stats": _today_stats(request.gym),
        "log": _serialize_log(log),
        "door": door_status,
    })


def enregistrer_passage_invite(gym, carnet, user=None, device=None, methode=""):
    """
    Fait entrer - ou refuse - une personne invitee, et le journalise.

    Partage par le comptoir et par le lecteur : la meme regle doit s'appliquer
    ou que l'invite se presente. La ligne de journal n'a pas de membre, comme
    une ouverture manuelle, mais porte le carnet : c'est ce qui les distingue.
    """
    # Meme regle pour un invite - et ici, une relecture couterait en plus une
    # seance du carnet.
    deja = relectures.passage_recent(gym, guest_pass=carnet)
    if deja is not None:
        return True, relectures.RELECTURE_REASON, deja

    refus = invitations.refus_eventuel(carnet)
    if refus:
        log = AccessLog.objects.create(
            gym=gym,
            member=None,
            guest_pass=carnet,
            device=device,
            device_used=methode or f"Invite - {carnet.guest_name}",
            access_granted=False,
            denial_reason=refus,
            scanned_by=user,
        )
        return False, refus, log

    carnet = invitations.consommer(carnet)
    log = AccessLog.objects.create(
        gym=gym,
        member=None,
        guest_pass=carnet,
        device=device,
        device_used=invitations.libelle_passage(carnet),
        access_granted=True,
        denial_reason=f"Invite de {carnet.host.first_name} {carnet.host.last_name}",
        scanned_by=user,
    )
    return True, "", log


@login_required
@role_required(ACCESS_ROLES)
@require_POST
@module_required("ACCESS")
def member_access(request, qr_code):
    member = Member.objects.filter(qr_code=qr_code, gym=request.gym).first()

    # Un QR que les membres ne reconnaissent pas peut etre un carnet
    # d'invitation : meme geste au comptoir, meme porte qui s'ouvre.
    if member is None:
        carnet = invitations.retrouver(request.gym, qr_code)
        if carnet is None:
            raise Http404("Ce QR code ne correspond a personne.")

        access_granted, reason, log = enregistrer_passage_invite(
            request.gym, carnet, user=request.user, methode="QR Scanner"
        )
        return JsonResponse({
            "member": f"{carnet.guest_name} (invite)",
            "access": access_granted,
            "reason": reason,
            "stats": _today_stats(request.gym),
            "log": _serialize_log(log),
            "door": door.summarize(
                door.open_doors(request.gym) if access_granted else []
            ),
        })

    access_granted, reason, log = _record_access(
        gym=request.gym,
        member=member,
        user=request.user,
        method="QR Scanner",
        require_valid_qr=True,
    )

    # QR code valide : on commande l'ouverture physique. Un echec du materiel
    # n'annule pas l'acces, il est simplement signale a l'agent.
    door_status = door.summarize(
        door.open_doors(request.gym) if access_granted else []
    )

    return JsonResponse({
        "member": f"{member.first_name} {member.last_name}",
        "member_id": member.id,
        # Le kit se remet la ou le membre arrive : apres le scan comme apres une
        # ouverture manuelle, l'accueil voit ce qui lui revient.
        "avantages": avantages.etat(member),
        "access": access_granted,
        "reason": reason,
        "stats": _today_stats(request.gym),
        "log": _serialize_log(log),
        "door": door_status,
    })


@login_required
@role_required(ACCESS_ROLES)
@module_required("ACCESS")
def guest_passes(request):
    """
    Invitations en cours, pour verifier a l'entree.

    Quelqu'un se presente en disant « je viens en invite » : l'accueil retrouve
    son nom, voit qui l'invite et ce qu'il lui reste, sans avoir besoin du QR.
    """
    carnets = invitations.en_cours(request.gym)

    return JsonResponse({
        "invitations": [
            {
                "id": carnet.id,
                "invite": carnet.guest_name,
                "telephone": carnet.guest_phone,
                "hote": f"{carnet.host.first_name} {carnet.host.last_name}",
                "seances_restantes": carnet.sessions_left,
                "seances_accordees": carnet.sessions_allowed,
                "deja_passe": carnet.sessions_used > 0,
                "etat": carnet.state,
                "etat_libelle": carnet.state_label,
                "expire_le": localtime(carnet.expires_at).strftime("%d/%m/%Y"),
            }
            for carnet in carnets
        ]
    })

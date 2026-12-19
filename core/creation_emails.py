import logging
from email.utils import formataddr, parseaddr

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils.html import escape
from django.utils.text import slugify


logger = logging.getLogger(__name__)


def _clean_header_value(value):
    return " ".join(str(value or "").split())


def organization_sender(organization_name):
    display_name = _clean_header_value(organization_name)
    if not display_name:
        return settings.DEFAULT_FROM_EMAIL

    _, email_address = parseaddr(settings.DEFAULT_FROM_EMAIL)
    email_address = email_address or settings.DEFAULT_FROM_EMAIL
    return formataddr((display_name, email_address))


def _reply_to_for_organization(organization):
    email = (getattr(organization, "email", "") or "").strip()
    if not email:
        return []
    _name, parsed_email = parseaddr(email)
    return [email] if parsed_email else []


def _message_to_html(message, organization_name=""):
    paragraphs = []
    current_lines = []
    for line in message.splitlines():
        if line.strip():
            current_lines.append(escape(line))
            continue
        if current_lines:
            paragraphs.append("<br>".join(current_lines))
            current_lines = []
    if current_lines:
        paragraphs.append("<br>".join(current_lines))

    body = "\n".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
    # Le pied de page signait l'editeur du logiciel. Un membre qui recoit ce
    # courriel connait sa salle, pas SmartClub : voir un nom inconnu au bas
    # d'un message contenant son mot de passe ressemble a une tentative de
    # hameconnage.
    emetteur = _clean_header_value(organization_name)
    signature = (
        f"Email envoyé automatiquement par {escape(emetteur)} suite à une action sur votre compte."
        if emetteur
        else "Email envoyé automatiquement suite à une action sur votre compte."
    )
    return f"""<!doctype html>
<html>
  <body style="margin:0;padding:0;background:#f6f7f9;font-family:Arial,sans-serif;color:#111827;">
    <div style="max-width:640px;margin:0 auto;padding:24px;">
      <div style="background:#ffffff;border:1px solid #e5e7eb;border-radius:12px;padding:24px;line-height:1.55;">
        {body}
      </div>
      <p style="font-size:12px;color:#6b7280;margin:16px 4px 0;">
        {signature}
      </p>
    </div>
  </body>
</html>"""


def _send_creation_email(
    subject,
    message,
    recipient,
    organization_name="",
    organization=None,
    attachments=None,
    email_type="account-creation",
):
    recipient = (recipient or "").strip()
    if not recipient:
        return False

    email = EmailMultiAlternatives(
        subject=subject,
        body=message,
        from_email=organization_sender(organization_name),
        to=[recipient],
        reply_to=_reply_to_for_organization(organization),
        headers={
            "Auto-Submitted": "auto-generated",
            "X-Auto-Response-Suppress": "All",
            "X-SmartClub-Email-Type": email_type,
        },
    )
    email.attach_alternative(
        _message_to_html(message, organization_name), "text/html"
    )
    for filename, content, mimetype in attachments or []:
        email.attach(filename, content, mimetype)
    email.send(fail_silently=False)
    return True


def _gym_contact_lines(gym):
    """
    Coordonnees de la salle, en bloc, si elles sont renseignees.

    Rien a ecrire si la salle n'a rien declare : un bloc "Non renseigné" n'aide
    personne et alourdit le message.
    """
    if gym is None or not getattr(gym, "has_public_contact", False):
        return []

    lignes = ["", f"Votre salle : {gym.name}"]
    if gym.contact_address:
        lignes.append(f"- Adresse : {gym.contact_address}")
    if gym.contact_hours:
        lignes.append(f"- Horaires : {gym.contact_hours}")
    if gym.contact_phone:
        lignes.append(f"- Téléphone : {gym.contact_phone}")
    if gym.contact_email:
        lignes.append(f"- E-mail : {gym.contact_email}")
    return lignes


def send_member_creation_email(member, temporary_password="", portal_url=""):
    gym_name = member.gym.name if member.gym_id else "votre salle"
    organization = getattr(member.gym, "organization", None) if member.gym_id else None
    organization_name = organization.name if organization else ""
    username = member.user.username if getattr(member, "user", None) else "généré automatiquement"
    temporary_password = temporary_password or "généré automatiquement"
    card_attachment = []
    try:
        from members.card_images import render_member_card_png

        filename_slug = slugify(f"{member.first_name}-{member.last_name}") or f"membre-{member.id}"
        card_attachment = [
            (
                f"carte_membre_{filename_slug}.png",
                render_member_card_png(member),
                "image/png",
            )
        ]
    except Exception as exc:
        logger.exception("Impossible de générer la carte membre pour %s: %s", member, exc)

    lines = [
        f"Bonjour {member.first_name},",
        "",
        f"Votre fiche membre a été créée chez {gym_name}.",
    ]
    if organization_name:
        lines.append(f"Organisation : {organization_name}")
    lines.extend(
        [
            "",
            "Vos coordonnées enregistrées :",
            f"- Nom : {member.first_name} {member.last_name}",
            f"- Téléphone : {member.phone}",
            f"- Email : {member.email or 'Non renseigné'}",
            f"- Adresse : {member.address or 'Non renseignée'}",
            "",
            "Vos identifiants de connexion :",
            f"- Identifiant : {username}",
            f"- Mot de passe temporaire : {temporary_password}",
            "",
            "Vous devrez changer ce mot de passe lors de votre première connexion.",
            "Votre carte membre est jointe à cet email au format PNG.",
        ]
    )
    if portal_url:
        lines.extend(["", f"Espace membre : {portal_url}"])

    # Ou se presenter. Une organisation peut exploiter plusieurs salles :
    # sans adresse, le membre ne sait pas laquelle est la sienne.
    lines.extend(_gym_contact_lines(member.gym if member.gym_id else None))

    return _send_creation_email(
        subject=f"{organization_name or gym_name} - Vos coordonnées membre",
        message="\n".join(lines),
        recipient=member.email,
        organization_name=organization_name,
        organization=organization,
        attachments=card_attachment,
    )


def send_member_password_reset_email(member, temporary_password="", portal_url=""):
    """
    Previent un membre que son mot de passe a ete reinitialise par la salle.

    Distinct de l'e-mail de creation : le membre est deja inscrit, lui souhaiter
    la bienvenue serait deroutant. La carte membre n'est pas jointe non plus,
    son QR code n'ayant pas change.
    """
    gym_name = member.gym.name if member.gym_id else "votre salle"
    organization = getattr(member.gym, "organization", None) if member.gym_id else None
    organization_name = organization.name if organization else ""
    username = member.user.username if getattr(member, "user", None) else "inchange"
    temporary_password = temporary_password or "communiqué par la salle"

    lines = [
        f"Bonjour {member.first_name},",
        "",
        f"Le mot de passe de votre espace membre chez {organization_name or gym_name} "
        "vient d'être réinitialisé par l'équipe de la salle.",
        "",
        "Vos nouveaux identifiants :",
        f"- Identifiant : {username}",
        f"- Mot de passe temporaire : {temporary_password}",
        "",
        "Vous devrez choisir un nouveau mot de passe dès votre prochaine connexion.",
        "",
        "Vos autres informations ne changent pas : votre carte membre et son QR code "
        "restent valables.",
        "",
        "Si vous n'êtes pas à l'origine de cette demande, contactez la salle sans tarder.",
    ]
    if portal_url:
        lines.extend(["", f"Espace membre : {portal_url}"])

    return _send_creation_email(
        subject=f"{organization_name or gym_name} - Réinitialisation de votre mot de passe",
        message="\n".join(lines),
        recipient=member.email,
        organization_name=organization_name,
        organization=organization,
        email_type="password-reset",
    )


def send_pre_registration_received_email(pre_registration):
    gym_name = pre_registration.gym.name if pre_registration.gym_id else "votre salle"
    organization = getattr(pre_registration.gym, "organization", None) if pre_registration.gym_id else None
    organization_name = organization.name if organization else ""

    lines = [
        f"Bonjour {pre_registration.first_name},",
        "",
        f"Votre préinscription chez {organization_name or gym_name} a bien été reçue.",
        f"Salle de sport : {organization_name + ' - ' if organization_name else ''}{gym_name}.",
    ]
    lines.extend(
        [
            "",
            "Votre demande est en attente de confirmation.",
            "Passez à la salle afin que l'équipe confirme votre inscription et finalise votre fiche membre.",
            "",
            "Coordonnées reçues :",
            f"- Nom : {pre_registration.first_name} {pre_registration.last_name}",
            f"- Téléphone : {pre_registration.phone}",
            f"- Email : {pre_registration.email}",
            f"- Adresse : {pre_registration.address or 'Non renseignée'}",
            "",
            f"Validité de la demande : jusqu'au {pre_registration.expires_at:%d/%m/%Y %H:%M}.",
        ]
    )

    return _send_creation_email(
        subject=f"{organization_name or gym_name} - Préinscription reçue",
        message="\n".join(lines),
        recipient=pre_registration.email,
        organization_name=organization_name,
        organization=organization,
    )


def send_employee_creation_email(employee):
    gym_name = employee.gym.name if employee.gym_id else "votre salle"
    organization = getattr(employee.gym, "organization", None) if employee.gym_id else None
    organization_name = organization.name if organization else ""

    lines = [
        f"Bonjour {employee.name},",
        "",
        f"Votre fiche employé a été créée chez {gym_name}.",
    ]
    if organization_name:
        lines.append(f"Organisation : {organization_name}")
    lines.extend(
        [
            "",
            "Vos coordonnées enregistrées :",
            f"- Nom : {employee.name}",
            f"- Rôle : {employee.get_role_display()}",
            f"- Téléphone : {employee.phone or 'Non renseigné'}",
            f"- Email : {employee.email or 'Non renseigné'}",
            f"- Mode de rémunération : {employee.get_compensation_label()}",
        ]
    )
    if employee.compensation_type == employee.COMPENSATION_MONTHLY:
        lines.append(f"- Salaire mensuel : {employee.monthly_salary} CDF")
    else:
        lines.append(f"- Salaire journalier : {employee.daily_salary} CDF")

    lines.append(f"- Statut : {'Actif' if employee.is_active else 'Inactif'}")

    return _send_creation_email(
        subject=f"{organization_name or gym_name} - Vos coordonnées employé",
        message="\n".join(lines),
        recipient=employee.email,
        organization_name=organization_name,
        organization=organization,
    )


def notify_creation_email_failure(target_label, exc):
    logger.exception("Impossible d'envoyer l'email de création à %s: %s", target_label, exc)

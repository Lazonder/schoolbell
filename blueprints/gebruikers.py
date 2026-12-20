"""Blueprint (a group of related pages) for the user management page (admins
only).

One page that lists every account in ``data/users.json``, with forms to add a
user, change someone's role or tabs, set a new password, or delete an account.
Every page here is for admins only, via
:func:`webinterface.admin_page_required`.

Pages:

    GET   /gebruikers                  - list + form for a new user
    POST  /gebruikers/nieuw            - create a user
    POST  /gebruikers/<u>/wijzig       - change role and tabs
    POST  /gebruikers/<u>/wachtwoord   - set a new password
    POST  /gebruikers/<u>/verwijder    - delete a user

When :mod:`core.users` rejects something (ValueError), the message is shown at
the top of the page (a flash message), so a typo never ends in error 500
(server error). The real rules (protecting the last admin, minimum password
length, etc.) are in core/users.py; this file only connects them to the web
pages.
"""

from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_babel import gettext as _

import webinterface as wi
from core import users as users_mod


gebruikers_bp = Blueprint("gebruikers", __name__)


@gebruikers_bp.route("/gebruikers", methods=["GET"])
@wi.admin_page_required
def lijst():
    """Show the user management page.

    Users are sorted by name, so the order is always the same. The template
    gets the fixed tab order, so the checkboxes are in the same order as the
    menu.
    """
    users = users_mod.load_users()
    return render_template(
        "gebruikers.html",
        tab="gebruikers",
        csrf_token=wi.get_csrf_token(),
        users=sorted(users.items()),
        known_tabs=list(users_mod.TAB_ORDER),
    )


@gebruikers_bp.route("/gebruikers/nieuw", methods=["POST"])
@wi.admin_page_required
def nieuw():
    """Create a new user from the submitted form.

    All checks are in :func:`core.users.create_user`; this function passes the
    form values on and shows whatever message comes back. The user name is made
    lower case here, so the message shows the name as it will be stored.
    """
    username = (request.form.get("username") or "").strip().lower()
    password = request.form.get("password") or ""
    rol = (request.form.get("rol") or "gebruiker").strip().lower()
    # getlist returns [] when no checkbox is ticked. That is what we want for
    # "user without tabs" (allowed but useless: the start page logs them out).
    # For admins this list doesn't matter, because create_user always gives
    # them ["*"].
    tabs = request.form.getlist("tabs")
    try:
        users_mod.create_user(username, password, rol, tabs)
        flash(_("Gebruiker '%(u)s' aangemaakt.", u=username))
    except ValueError as e:
        flash(_("Fout bij aanmaken: %(err)s", err=str(e)))
    return redirect(url_for("gebruikers.lijst"))


@gebruikers_bp.route("/gebruikers/<username>/wijzig", methods=["POST"])
@wi.admin_page_required
def wijzig(username):
    """Change the role and/or tabs of an existing user.

    The form always sends both fields, even when only one changed;
    :func:`core.users.update_user` handles that fine and checks the combination
    again. The password is changed via a separate page, so this form doesn't
    need a password field.
    """
    rol = (request.form.get("rol") or "").strip().lower()
    tabs = request.form.getlist("tabs")
    try:
        users_mod.update_user(username, rol=rol, tabs=tabs)
        flash(_("Wijzigingen voor '%(u)s' opgeslagen.", u=username))
    except ValueError as e:
        flash(_("Fout bij wijzigen: %(err)s", err=str(e)))
    return redirect(url_for("gebruikers.lijst"))


@gebruikers_bp.route(
    "/gebruikers/<username>/wachtwoord", methods=["POST"]
)
@wi.admin_page_required
def wachtwoord(username):
    """Set a new password for a user.

    A separate page from /wijzig, so the normal form doesn't need to send the
    password along, and so browsers don't fill in a saved password when an
    admin only wants to switch a tab on or off.
    """
    password = request.form.get("password") or ""
    try:
        users_mod.update_user(username, password=password)
        flash(_("Wachtwoord voor '%(u)s' bijgewerkt.", u=username))
    except ValueError as e:
        flash(_("Fout: %(err)s", err=str(e)))
    return redirect(url_for("gebruikers.lijst"))


@gebruikers_bp.route(
    "/gebruikers/<username>/verwijder", methods=["POST"]
)
@wi.admin_page_required
def verwijder(username):
    """Delete a user.

    The protection of the last admin is in :func:`core.users.delete_user`; we
    catch its ValueError and show the message. The template also hides the
    delete button in the row of the admin who is logged in, so the classic
    mistake "I deleted myself" can't even happen.
    """
    try:
        users_mod.delete_user(username)
        flash(_("Gebruiker '%(u)s' verwijderd.", u=username))
    except ValueError as e:
        flash(_("Fout bij verwijderen: %(err)s", err=str(e)))
    return redirect(url_for("gebruikers.lijst"))

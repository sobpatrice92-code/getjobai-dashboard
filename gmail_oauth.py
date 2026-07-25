"""
gmail_oauth.py — Connexion Gmail via OAuth 2.0 (API Gmail, scope gmail.send)
============================================================================
Permet à un utilisateur de connecter son Gmail en 1 clic — SANS mot de passe
d'application. Le jeton (access + refresh) est stocké dans Supabase (table
users, colonnes gmail_oauth_* — migration ADD_GMAIL_OAUTH.sql côté getjobai)
et sert au Copilote (candidature_send / gmail_api) pour envoyer les
candidatures depuis SA boîte via l'API Gmail. Le mot de passe d'application
reste supporté en repli.

Secrets lus depuis l'environnement (Render) :
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REDIRECT_URI
Chiffrement au repos : mêmes clé et format que linkedin_oauth (LINKEDIN_TOKEN_KEY).

Le `state` OAuth est préfixé « g. » pour que le routeur de callback de
streamlit_app distingue un retour Google d'un retour LinkedIn (même redirect).
"""
import os
import time
import hmac
import base64
import hashlib
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx

from linkedin_oauth import enc_token, dec_token   # même chiffrement au repos

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
# gmail.send UNIQUEMENT (jamais de lecture) + identité pour pré-remplir l'adresse.
SCOPES = "https://www.googleapis.com/auth/gmail.send openid email"

_STATE_PREFIX = "g"


def _cfg():
    return (
        os.getenv("GOOGLE_CLIENT_ID", ""),
        os.getenv("GOOGLE_CLIENT_SECRET", ""),
        os.getenv("GOOGLE_REDIRECT_URI", "https://app.jobfacileai.com/"),
    )


def is_configured() -> bool:
    cid, secret, _ = _cfg()
    return bool(cid and secret)


# --- state signé (anti-CSRF), préfixé « g. » pour le routage du callback ------
def _sign(user_id: str) -> str:
    _, secret, _ = _cfg()
    key = (secret or "gja").encode()
    raw = base64.urlsafe_b64encode(user_id.encode()).decode().rstrip("=")
    ts = str(int(time.time()))
    msg = f"{_STATE_PREFIX}.{raw}.{ts}".encode()
    sig = hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]
    return f"{_STATE_PREFIX}.{raw}.{ts}.{sig}"


def est_state_gmail(state) -> bool:
    """True si ce state OAuth est un retour GOOGLE (préfixe « g. ») — utilisé
    par le routeur de callback pour ne pas le donner à LinkedIn."""
    return bool(state) and str(state).startswith(_STATE_PREFIX + ".")


def verify_state(state: str, max_age: int = 900):
    """Vérifie préfixe + signature + âge. Retourne user_id ou None."""
    try:
        pfx, raw, ts, sig = str(state).split(".", 3)
        if pfx != _STATE_PREFIX:
            return None
        _, secret, _ = _cfg()
        key = (secret or "gja").encode()
        good = hmac.new(key, f"{pfx}.{raw}.{ts}".encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, good):
            return None
        age = int(time.time()) - int(ts)
        if age < -60 or age > max_age:
            return None
        pad = "=" * (-len(raw) % 4)
        return base64.urlsafe_b64decode(raw + pad).decode()
    except Exception:
        return None


def build_authorize_url(user_id: str) -> str:
    cid, _, redirect = _cfg()
    q = urlencode({
        "response_type": "code",
        "client_id": cid,
        "redirect_uri": redirect,
        "state": _sign(user_id),
        "scope": SCOPES,
        # OBLIGATOIRES pour obtenir un refresh_token (envois pendant des mois
        # sans reconnexion) : offline + consentement explicite à chaque liaison.
        "access_type": "offline",
        "prompt": "consent",
    })
    return f"{AUTH_URL}?{q}"


def exchange_code(code: str) -> dict:
    """Échange le code d'autorisation contre access_token (+ refresh_token)."""
    cid, secret, redirect = _cfg()
    r = httpx.post(TOKEN_URL, data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect,
        "client_id": cid,
        "client_secret": secret,
    }, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=20)
    r.raise_for_status()
    return r.json()


def get_email(access_token: str) -> str:
    """Adresse du compte Google connecté (userinfo OpenID)."""
    r = httpx.get(USERINFO_URL,
                  headers={"Authorization": f"Bearer {access_token}"}, timeout=15)
    r.raise_for_status()
    return (r.json() or {}).get("email", "")


def store_token(db, user_id: str, token: dict, email: str = "") -> bool:
    """Enregistre le jeton dans users (colonnes gmail_oauth_*). Pré-remplit
    gmail_address avec l'adresse connectée si elle est encore vide (From de
    repli SMTP) — sans jamais écraser une adresse déjà configurée."""
    expires = (datetime.now(timezone.utc)
               + timedelta(seconds=int(token.get("expires_in", 3600)))).isoformat()
    patch = {
        "gmail_oauth_token": enc_token(token.get("access_token")),
        "gmail_oauth_expires": expires,
    }
    # Ne JAMAIS écraser le refresh_token par du vide : Google n'en renvoie un
    # qu'à la (re)liaison avec prompt=consent — le perdre forcerait une reconnexion.
    if token.get("refresh_token"):
        patch["gmail_oauth_refresh"] = enc_token(token.get("refresh_token"))
    if email:
        try:
            r0 = httpx.get(f"{db.url}/rest/v1/users?id=eq.{user_id}&select=gmail_address",
                           headers=db.headers, timeout=10)
            deja = (r0.json()[0].get("gmail_address") or "").strip() if (
                r0.status_code == 200 and r0.json()) else ""
        except Exception:
            deja = ""
        if not deja:
            patch["gmail_address"] = email
    url = f"{db.url}/rest/v1/users?id=eq.{user_id}"
    h = {**db.headers, "Content-Type": "application/json", "Prefer": "return=minimal"}
    r = httpx.patch(url, headers=h, json=patch, timeout=15)
    return r.status_code in (200, 204)


def get_status(db, user_id: str) -> dict:
    """État de connexion Gmail OAuth de l'utilisateur."""
    url = (f"{db.url}/rest/v1/users?id=eq.{user_id}"
           "&select=gmail_oauth_refresh,gmail_oauth_token,gmail_oauth_expires,gmail_address")
    try:
        r = httpx.get(url, headers=db.headers, timeout=10)
        if r.status_code == 200 and r.json():
            row = r.json()[0]
            connected = bool(row.get("gmail_oauth_refresh") or row.get("gmail_oauth_token"))
            return {"connected": connected,
                    "expires": row.get("gmail_oauth_expires"),
                    "address": row.get("gmail_address") or ""}
    except Exception:
        pass
    return {"connected": False, "expires": None, "address": ""}


def deconnecter(db, user_id: str) -> bool:
    """Efface les jetons OAuth (l'utilisateur retire l'accès). gmail_address et
    le mot de passe d'application (repli SMTP) sont conservés."""
    url = f"{db.url}/rest/v1/users?id=eq.{user_id}"
    h = {**db.headers, "Content-Type": "application/json", "Prefer": "return=minimal"}
    try:
        r = httpx.patch(url, headers=h, json={
            "gmail_oauth_token": None, "gmail_oauth_refresh": None,
            "gmail_oauth_expires": None}, timeout=15)
        return r.status_code in (200, 204)
    except Exception:
        return False


def handle_callback(db, session_user_id: str = None):
    """À appeler au retour Google (?code&state avec state « g.… »). Échange le
    code et stocke le jeton. Retourne (ok, message) ou None si pas un retour
    Gmail. Même liaison anti-CSRF que LinkedIn : le state signé doit désigner
    l'utilisateur ACTUELLEMENT connecté au dashboard."""
    import streamlit as st
    qp = st.query_params
    state = qp.get("state")
    if not est_state_gmail(state):
        return None                       # pas un retour Google -> autre routeur
    err = qp.get("error")
    if err:
        st.query_params.clear()
        return (False, f"Google a refusé l'autorisation : {err}")
    code = qp.get("code")
    if not code:
        return None
    user_id = verify_state(state)
    if not user_id:
        st.query_params.clear()
        return (False, "État OAuth invalide (lien expiré ou falsifié). Réessayez.")
    if not session_user_id or str(user_id) != str(session_user_id):
        st.query_params.clear()
        return (False, "Connexion Gmail refusée : reconnectez-vous au dashboard, "
                       "puis relancez « Connecter Gmail ».")
    try:
        token = exchange_code(code)
    except httpx.HTTPStatusError as e:
        st.query_params.clear()
        return (False, f"Échec échange du code Google (HTTP {e.response.status_code}) : "
                       f"{e.response.text[:200]}")
    except Exception as e:
        st.query_params.clear()
        return (False, f"Échec échange du code Google : {str(e)[:200]}")
    access = token.get("access_token")
    if not access:
        st.query_params.clear()
        return (False, f"Pas d'access_token reçu de Google : {token}")
    try:
        email = get_email(access)
    except Exception:
        email = ""   # non bloquant : l'envoi part du compte authentifié de toute façon
    store_token(db, user_id, token, email)
    st.query_params.clear()
    suffixe = f" ({email})" if email else ""
    return (True, f"✅ Gmail connecté{suffixe} ! Le Copilote peut envoyer vos "
                  f"candidatures — plus besoin de mot de passe d'application.")

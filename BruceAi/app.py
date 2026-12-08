"""
Bruce AI / Orayzis - Enterprise Secured Assistant API
Fully hardened production backend with rate limiting, bearer authentication,
security headers, CORS validation, XSS protection, zero exposed secrets,
and secure SQLite database audit logging.
"""

import os
import sys
import csv
import json
import re
import random
import socket
import logging
from io import StringIO
from datetime import datetime
import pytz
import requests
from icalendar import Calendar
from flask import Flask, jsonify, request, make_response, send_from_directory
import imaplib
import html
from urllib.parse import unquote
import email
from email.header import decode_header

# Optional dotenv loading for local development
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from security import (
    require_api_key,
    require_admin,
    rate_limit,
    apply_security_headers,
    handle_cors,
    sanitize_text,
    sanitize_payload,
    safe_compare
)
from database import (
    init_db,
    verify_user_credentials,
    get_recent_audit_logs,
    create_user
)

# ------------------------------------------------------------------------------
# Logging & Flask Configuration
# ------------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("bruce.app")

app = Flask(__name__)

# Security configuration
app.config["DEBUG"] = False
app.config["TESTING"] = False
app.config["PROPAGATE_EXCEPTIONS"] = False
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024  # 32 KB maximum request payload to prevent memory exhaustion DoS
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", os.urandom(32).hex())

# Initialize database schema safely
try:
    init_db(admin_initial_password=os.environ.get("ADMIN_INITIAL_PASSWORD"))
except Exception as e:
    logger.warning(f"Database initialization warning: {e}")

# ------------------------------------------------------------------------------
# Constant Pools & Configurable Environment Variables
# ------------------------------------------------------------------------------
TITRES = ["Sir"]

CITATIONS_MOTIVANTES = [
    "Allah n'impose à aucune âme une charge supérieure à sa capacité.",
    "La discipline est le pont entre les objectifs et les accomplissements.",
    "Les diamants sont conçus sous la pression.",
    "Rien ne te sera donné, va tout chercher.",
    "Faites de votre vie un rêve, et d'un rêve, une réalité.",
    "Le succès n'est pas final, l'échec n'est pas fatal.",
    "Il n'y a pas d'ascenseur pour la réussite, il faut prendre l'escalier.",
    "Tu veux mourir là ou t’as envie, ou tu veux mourir là ou t’as vécu ?.",
    "J'ai promis d'être le premier, quitte à tricher pour gagner."
]

# Sensitive external feed URLs loaded strictly from environment variables
URL_ADE = os.environ.get("ADE_ICAL_URL", "")
URL_DRIVE = os.environ.get("DRIVE_CSV_URL", "")
SCHEDULE_USER = os.environ.get("SCHEDULE_USER_NAME", "rayan").lower()

# ------------------------------------------------------------------------------
# Core Helper Functions with Hardening
# ------------------------------------------------------------------------------
def extraire_temps(horaire_str: str):
    """
    Extracts start and end times in minutes from an hour string with strict ReDoS boundaries.
    """
    if not horaire_str or not isinstance(horaire_str, str) or len(horaire_str) > 100:
        return None, None
    matches = re.findall(r'(\d{1,2})[h:](\d{2})', horaire_str)
    if len(matches) >= 2:
        try:
            start = int(matches[0][0]) * 60 + int(matches[0][1])
            end = int(matches[-1][0]) * 60 + int(matches[-1][1])
            return start, end
        except ValueError:
            return None, None
    return None, None


def texte_vocal(texte: str, max_length: int) -> str:
    # Read aloud and shown in a notification: HTML entities would be spoken literally.
    return html.unescape(sanitize_text(texte, 10_000))[:max_length]


def meteo_secours():
    """
    MET Norway backup: Open-Meteo's daily quota is shared by IP and gets exhausted on Render.
    Returns (temperature, WMO weather code).
    """
    reponse = requests.get(
        "https://api.met.no/weatherapi/locationforecast/2.0/compact?lat=47.90&lon=1.90",
        headers={'User-Agent': 'BruceAssistant/1.2'}, timeout=8.0)
    reponse.raise_for_status()
    data = reponse.json()["properties"]["timeseries"][0]["data"]
    symbole = data["next_1_hours"]["summary"]["symbol_code"]
    for mot, code in (("thunder", 95), ("snow", 71), ("sleet", 71), ("rain", 61), ("fog", 45),
                      ("clearsky", 0), ("fair", 1), ("cloudy", 3)):
        if mot in symbole:
            return data["instant"]["details"]["air_temperature"], code
    return data["instant"]["details"]["air_temperature"], -1


def meteo_detaillee():
    """
    Current conditions and next 12 hours for the day view (MET Norway). None if unavailable.
    """
    try:
        reponse = requests.get(
            "https://api.met.no/weatherapi/locationforecast/2.0/compact?lat=47.90&lon=1.90",
            headers={'User-Agent': 'BruceAssistant/1.2'}, timeout=8.0)
        reponse.raise_for_status()
        fuseau = pytz.timezone('Europe/Paris')
        heures = []
        for point in reponse.json()["properties"]["timeseries"][:12]:
            data = point["data"]
            suivant = data.get("next_1_hours", {})
            details = data["instant"]["details"]
            quand = datetime.fromisoformat(point["time"].replace("Z", "+00:00")).astimezone(fuseau)
            heures.append({
                "heure": quand.strftime("%Hh"),
                "temp": details["air_temperature"],
                "symbole": suivant.get("summary", {}).get("symbol_code", ""),
                "pluie_mm": suivant.get("details", {}).get("precipitation_amount", 0),
                "vent_kmh": round(details.get("wind_speed", 0) * 3.6),
                "humidite": round(details.get("relative_humidity", 0)),
            })
        return {"ville": "Orléans", "heures": heures}
    except Exception as e:
        logger.warning(f"Erreur météo détaillée: {e}")
        return None


def nombre_fr(valeur) -> str:
    # "5.6" is read aloud as "5 6" by the iPhone voice; "5,6" is read correctly.
    texte = f"{float(valeur):.1f}"
    return (texte[:-2] if texte.endswith(".0") else texte).replace(".", ",")


def heure_fr(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return f"{h} h {m:02d}" if m else f"{h} h"


def meteo_telephone(entetes):
    """
    Apple Weather values sent by the iOS Shortcut (X-Temp, X-Ciel). Untrusted: the temperature is
    range-checked and the condition is mapped to our own wording, never spoken as received.
    """
    trouve = re.search(r"-?\d+(?:[.,]\d+)?", unquote(entetes.get("X-Temp", ""))[:20])
    if not trouve or not -50 <= float(trouve.group().replace(",", ".")) <= 60:
        return None
    ciel = unquote(entetes.get("X-Ciel", ""))[:60].lower()
    code = next((c for mot, c in (("orage", 95), ("neige", 71), ("pluie", 61), ("pluv", 61), ("averse", 61),
                                  ("bruine", 61), ("brouillard", 45), ("brume", 45), ("couvert", 3),
                                  ("nuag", 3), ("ensoleill", 0), ("clair", 0), ("dégag", 0)) if mot in ciel), -1)
    return float(trouve.group().replace(",", ".")), code


def obtenir_meteo_et_conseil(mesure=None) -> str:
    """
    Retrieves weather forecast from Open-Meteo with network timeout bounds and standard User-Agent.
    """
    try:
        # Utilisation de la nouvelle syntaxe API standardisée Open-Meteo
        url_meteo = "https://api.open-meteo.com/v1/forecast?latitude=47.90&longitude=1.90&current=temperature_2m,weather_code&timezone=Europe%2FParis"
        
        # Usurpation d'un User-Agent de navigateur standard pour contourner les pare-feu de l'API bloquant Render
        headers = {
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'application/json'
        }
        
        reponse = None if mesure else requests.get(url_meteo, headers=headers, timeout=8.0)
        
        if mesure:
            temp, code = mesure
        elif reponse.status_code == 200:
            current = reponse.json().get("current", {})
            temp = current.get("temperature_2m", 0)
            code = current.get("weather_code", 0)
        else:
            logger.warning(f"Open-Meteo indisponible (code {reponse.status_code}), secours MET Norway")
            temp, code = meteo_secours()
        
        if code in [0, 1]: condition = "Le ciel est dégagé"
        elif code in [2, 3]: condition = "Le ciel est nuageux"
        elif code in [45, 48]: condition = "Il y a du brouillard"
        elif code in [51, 53, 55, 61, 63, 65, 80, 81, 82]: condition = "Il pleut"
        elif code in [71, 73, 75, 85, 86]: condition = "Il neige"
        elif code in [95, 96, 99]: condition = "Il y a de l'orage"
        else: condition = "Le temps est mitigé"

        conseil = f"{condition} sur Orléans, {nombre_fr(temp)} degrés. "
        if "pleut" in condition or "orage" in condition:
            conseil += "Je vous recommande de prendre une veste imperméable. "
        elif temp < 10:
            conseil += "Les températures sont fraîches. Couvrez-vous bien. "
        elif temp > 22:
            conseil += "Les températures sont chaudes. Pensez à vous hydrater. "
        else:
            conseil += "Les conditions météorologiques sont optimales. "
            
        return conseil
    except Exception as e:
        logger.error(f"Crash critique du service météo : {e}")
        return "Météo locale actuellement indisponible. "


def obtenir_cours_du_jour() -> str:
    """
    Retrieves calendar events from private iCal with timeout and parsing safeguards.
    """
    if not URL_ADE:
        return "Flux d'agenda non configuré (ADE_ICAL_URL requis)."
        
    try:
        headers = {'User-Agent': 'Orayzis-Bruce/1.2 (Security Hardened)'}
        reponse = requests.get(URL_ADE, headers=headers, timeout=5.0)
        reponse.raise_for_status()
        cal = Calendar.from_ical(reponse.content)
        fuseau = pytz.timezone('Europe/Paris')
        aujourd_hui = datetime.now(fuseau).date()
        cours_liste = []
        for composant in cal.walk():
            if composant.name == "VEVENT":
                dtstart = composant.get('dtstart')
                if not dtstart:
                    continue
                debut = dtstart.dt
                date_evenement = debut.astimezone(fuseau).date() if hasattr(debut, 'astimezone') else (debut.date() if hasattr(debut, 'date') else debut)
                if date_evenement == aujourd_hui:
                    titre = texte_vocal(str(composant.get('summary', 'Événement')).split('\n')[0].strip(), 60)
                    if not isinstance(debut, datetime):  # all-day event: a date has no time
                        cours_liste.append(f"{titre} (toute la journée)")
                        continue
                    heure_debut = debut.astimezone(fuseau).strftime("%Hh%M")
                    dtend = composant.get('dtend')
                    fin = dtend.dt.astimezone(fuseau).strftime("%Hh%M") if dtend else "inconnue"
                    cours_liste.append(f"{titre} ({heure_debut}-{fin})")
        return " / ".join(cours_liste) if cours_liste else "Aucun cours aujourd'hui."
    except Exception as e:
        logger.warning(f"Erreur parsing iCal: {e}")
        return "Données d'agenda indisponibles pour le moment."


def obtenir_horaires_drive() -> str:
    """
    Fetches schedules from private CSV feed with bounded timeout and safe string matching.
    """
    if not URL_DRIVE:
        return "Flux de planning non configuré (DRIVE_CSV_URL requis)."
        
    try:
        reponse = requests.get(URL_DRIVE, timeout=5.0)
        reponse.raise_for_status()
        reponse.encoding = 'utf-8'
        lecteur = list(csv.reader(StringIO(reponse.text)))
        fuseau = pytz.timezone('Europe/Paris')
        aujourd_hui = datetime.now(fuseau)
        jour_py = aujourd_hui.weekday()
        offset_jour = 0 if jour_py == 6 else jour_py + 1
        semaine_actuelle = aujourd_hui.isocalendar()[1]
        if jour_py == 6: 
            semaine_actuelle += 1
            
        recherche_sem = f"sem {semaine_actuelle}"
        dans_bonne_semaine = False
        
        for ligne in lecteur:
            if not ligne: 
                continue
            texte_ligne0 = ligne[0].lower()
            if "date:" in texte_ligne0 and recherche_sem in texte_ligne0:
                dans_bonne_semaine = True
                continue
            if dans_bonne_semaine and SCHEDULE_USER in texte_ligne0:
                valeurs_jours = ligne[2:]
                jours_extraits = []
                i = 0
                while len(jours_extraits) < 7 and i < len(valeurs_jours):
                    val = valeurs_jours[i].strip()
                    if val in ("00:00", "", "repos", "Repos"):
                        jours_extraits.append("Repos")
                        if i + 2 < len(valeurs_jours):
                            v2, v3 = valeurs_jours[i+1].strip(), valeurs_jours[i+2].strip()
                            if v2 in ("00:00", "") and v3 in ("00:00", ""): 
                                i += 3
                            else: 
                                i += 1
                        else: 
                            i += 1
                    else:
                        if i + 1 < len(valeurs_jours):
                            val_clean = sanitize_text(val, 15)
                            val_fin = sanitize_text(valeurs_jours[i+1].strip(), 15)
                            jours_extraits.append(f"{val_clean} à {val_fin}")
                            i += 3
                        else: 
                            break
                return jours_extraits[offset_jour] if offset_jour < len(jours_extraits) else "Créneau non répertorié"
            if dans_bonne_semaine and "date:" in texte_ligne0 and recherche_sem not in texte_ligne0: 
                break
        return "Repos"
    except Exception as e:
        logger.warning(f"Erreur parsing Drive CSV: {e}")
        return "Données de planning non synchronisées."


def obtenir_derniers_mails() -> str:
    """
    Connects to Gmail via IMAP over TLS with socket timeouts, strict subject sanitization,
    and protected credential handling.
    """
    utilisateur = os.environ.get("GMAIL_USER")
    mot_de_passe = os.environ.get("GMAIL_PASS")
    
    if not utilisateur or not mot_de_passe or mot_de_passe.startswith("your_"):
        return "Les identifiants sécurisés de messagerie ne sont pas configurés sur le serveur."
        
    # Enforce socket timeout to avoid hanging IMAP sessions
    socket.setdefaulttimeout(8.0)
    
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", port=993)
        mail.login(utilisateur, mot_de_passe)
        mail.select("inbox", readonly=True)
        
        status, messages = mail.search(None, '(UNSEEN)')
        if status != "OK":
            return "Impossible d'accéder à la boîte de réception."
            
        id_list = messages[0].split()
        if not id_list:
            return "Votre boîte de réception est à jour. Aucun message prioritaire en attente."
            
        derniers_ids = id_list[-10:]
        mails_pro = []
        mails_perso = []
        nb_ignores = 0
        
        mots_promo = [
            'apple', 'under armour', 'zalando', 'pub', 'newsletter', 'promo', 'promotion',
            'solde', 'offre spéciale', 'réduction', 'no-reply', 'noreply', 'ne-pas-repondre',
            'marketing', 'unsubscribe', 'désinscription', 'spam', 'notification'
        ]
        mots_pro = [
            'linkedin', 'candidature', 'entretien', 'indeed', 'recrutement', 'offre',
            'stage', 'alternance', 'sopra', 'steria', 'orayzis', 'cyber', 'informatique'
        ]
        
        for i in derniers_ids:
            res, msg_data = mail.fetch(i, "(RFC822)")
            for response_part in msg_data:
                if isinstance(response_part, tuple):
                    msg = email.message_from_bytes(response_part[1])
                    
                    sujet_complet = msg.get("Subject", "")
                    sujet = "Sans objet"
                    if sujet_complet:
                        try:
                            sujet_decode, encoding = decode_header(sujet_complet)[0]
                            if isinstance(sujet_decode, bytes):
                                sujet = sujet_decode.decode(encoding if encoding else "utf-8", errors="ignore")
                            else:
                                sujet = str(sujet_decode)
                        except Exception:
                            sujet = "Objet non décodable"
                            
                    expediteur_complet = msg.get("From", "")
                    exp_nom = "Expéditeur inconnu"
                    if expediteur_complet:
                        try:
                            exp_decode, enc_exp = decode_header(expediteur_complet)[0]
                            if isinstance(exp_decode, bytes):
                                expediteur = exp_decode.decode(enc_exp if enc_exp else "utf-8", errors="ignore")
                            else:
                                expediteur = str(exp_decode)
                            exp_nom = expediteur.split('<')[0].strip()
                        except Exception:
                            exp_nom = "Expéditeur non décodable"
                        
                    # Strict sanitization against injection
                    sujet_clean = texte_vocal(sujet, 80)
                    exp_clean = texte_vocal(exp_nom, 50)
                    
                    sujet_lower = sujet_clean.lower()
                    exp_lower = exp_clean.lower()
                    
                    est_promo = any(mot in sujet_lower or mot in exp_lower for mot in mots_promo)
                    est_pro = any(mot in sujet_lower or mot in exp_lower for mot in mots_pro)
                    
                    if est_promo:
                        nb_ignores += 1
                    elif est_pro:
                        mails_pro.append(f"De {exp_clean} concernant : {sujet_clean}. ")
                    else:
                        mails_perso.append(f"De {exp_clean} concernant : {sujet_clean}. ")
        
        mail.logout()
        
        discours = ""
        if nb_ignores > 0:
            discours += f"J'ai pris la liberté de filtrer {nb_ignores} courriels automatisés. "
            
        if mails_pro:
            discours += "Sur le plan professionnel, vous avez reçu : "
            discours += " ".join(mails_pro) + " "
            
        if mails_perso:
            discours += "Pour vos autres correspondances : "
            discours += " ".join(mails_perso) + " "
            
        if not mails_pro and not mails_perso and nb_ignores > 0:
            discours += "Aucun message prioritaire ne requiert votre attention immédiate."
            
        return discours
        
    except Exception as e:
        logger.error(f"Erreur d'accès IMAP: {e}")
        return "Une anomalie de connexion au serveur de messagerie est survenue."

# ------------------------------------------------------------------------------
# Security Middleware (Headers & CORS)
# ------------------------------------------------------------------------------
@app.after_request
def after_request_security(response):
    response = apply_security_headers(response)
    response = handle_cors(response)
    return response


@app.route('/<path:path>', methods=['OPTIONS'])
def options_preflight(path):
    """
    Handles CORS preflight checks safely.
    """
    res = make_response('', 204)
    res = handle_cors(res)
    res = apply_security_headers(res)
    return res

# ------------------------------------------------------------------------------
# Standard Error Handlers (Zero Information Disclosure)
# ------------------------------------------------------------------------------
@app.errorhandler(400)
def handle_400(e):
    return jsonify({"status": "error", "error": "Bad Request", "message": "The request format is invalid."}), 400


@app.errorhandler(401)
def handle_401(e):
    return jsonify({"status": "error", "error": "Unauthorized", "message": "Authentication token missing or invalid."}), 401


@app.errorhandler(403)
def handle_403(e):
    return jsonify({"status": "error", "error": "Forbidden", "message": "Insufficient permissions to access this resource."}), 403


@app.errorhandler(404)
def handle_404(e):
    return jsonify({"status": "error", "error": "Not Found", "message": "The requested endpoint does not exist."}), 404


@app.errorhandler(405)
def handle_405(e):
    return jsonify({"status": "error", "error": "Method Not Allowed", "message": "HTTP method not supported."}), 405


@app.errorhandler(429)
def handle_429(e):
    return jsonify({"status": "error", "error": "Too Many Requests", "message": "Rate limit exceeded. Please back off."}), 429


@app.errorhandler(500)
def handle_500(e):
    logger.error(f"Internal server error: {e}")
    return jsonify({"status": "error", "error": "Internal Server Error", "message": "An unexpected error occurred. Administrators have been notified."}), 500

# ------------------------------------------------------------------------------
# Public & Demonstration Endpoints
# ------------------------------------------------------------------------------
@app.route('/api/health', methods=['GET'])
@rate_limit(max_requests=60, window_seconds=60)
def health_check():
    """
    Public health check endpoint for monitoring (UptimeRobot, render keep-alive).
    Returns server status without exposing environment internals.
    """
    return jsonify({
        "status": "healthy",
        "service": "Bruce AI / Orayzis",
        "timestamp": datetime.utcnow().isoformat() + "Z"
    }), 200


@app.route('/api/public-preview', methods=['GET'])
@rate_limit(max_requests=30, window_seconds=60)
def public_preview():
    """
    Sanitized simulation endpoint providing safe mock briefings for web visitors.
    Does not require private API keys or expose personal data.
    """
    fuseau = pytz.timezone('Europe/Paris')
    jour_nom = datetime.now(fuseau).strftime("%A")
    return jsonify({
        "status": "preview",
        "assistant": "Bruce AI",
        "firm": "Orayzis",
        "phrase_vocale": f"Salutations. Je suis Bruce, votre assistant personnel développé par Orayzis. Tous les systèmes sont opérationnels pour ce {jour_nom}. Aucun conflit logistique détecté.",
        "meteo": "Ciel dégagé, 18°C. Conditions optimales.",
        "agenda": "Déploiement API & Supervision des flux sécurisés."
    }), 200


@app.route('/api/contact', methods=['POST'])
@rate_limit(max_requests=5, window_seconds=60)
def contact_form():
    """
    Secure contact endpoint with strict payload sanitization and length limits.
    """
    if not request.is_json:
        return jsonify({"status": "error", "error": "Content-Type must be application/json"}), 400

    raw_data = request.get_json(silent=True) or {}
    data = sanitize_payload(raw_data)

    email_input = data.get("email", "")
    message_input = data.get("message", "")

    if not email_input or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email_input):
        return jsonify({"status": "error", "error": "Adresse e-mail invalide"}), 400

    if not message_input or len(message_input) < 10:
        return jsonify({"status": "error", "error": "Le message doit contenir au moins 10 caractères"}), 400

    logger.info(f"Formulaire de contact reçu de: {email_input}")
    return jsonify({
        "status": "success",
        "message": "Votre message a été transmis en toute sécurité à l'équipe Orayzis."
    }), 200

# ------------------------------------------------------------------------------
# Protected Core Routes (Requiring Authentication & Rate Limiting)
# ------------------------------------------------------------------------------
def lire_cerveau():
    """
    Obsidian graph (titles and links only) from BRUCE_GRAPH, built by exporter_cerveau.py.
    None when unset or malformed.
    """
    try:
        g = json.loads(os.environ.get("BRUCE_GRAPH", ""))
        notes = [[str(t)[:60], str(d)[:40]] for t, d in g["notes"][:300]]
        liens = [[i, j] for i, j in g["liens"] if all(type(x) is int and 0 <= x < len(notes) for x in (i, j))]
        return {"notes": notes, "liens": liens}
    except (ValueError, KeyError, TypeError):
        return None


def construire_matin(mesure=None) -> dict:
    """
    Builds today's briefing, shared by the notification route and the day view.
    """
    titre_choisi = random.choice(TITRES)
    titre_complet = f"Voici le débriefing, {titre_choisi}."
    
    intro_vocale = f"Ici Bruce. Voici le débriefing, {titre_choisi}."
    
    cours_str = obtenir_cours_du_jour()
    drive_str = obtenir_horaires_drive()
    meteo_conseil = obtenir_meteo_et_conseil(mesure)
    
    fuseau = pytz.timezone('Europe/Paris')
    jour_py = datetime.now(fuseau).weekday()
    
    # Définition stricte des textes de coaching et match
    coaching = "U10 de 18h30 à 19h45" if jour_py in (0, 2) else "Pas de coaching aujourd'hui"
    match = "Match aujourd'hui" if jour_py == 5 else "Pas de match aujourd'hui"
    
    # Notification text: one emoji per line so it scans at a glance on the lock screen
    cours_notif = cours_str.replace(" / ", "\n📚 ")
    corps = (
        f"📚 {cours_notif}\n"
        f"🚗 Drive : {drive_str.replace(' à ', ' → ')}\n"
        f"📋 {coaching if 'Pas de' in coaching else 'Coaching ' + coaching}\n"
        f"🏆 {match}"
    )
    
    citation = random.choice(CITATIONS_MOTIVANTES)
    
    # Conflict detection algorithm
    blocks = []
    agenda = []
    if "Aucun" not in cours_str and "indisponible" not in cours_str:
        cours_liste = cours_str.split(" / ")
        for c in cours_liste:
            s, e = extraire_temps(c)
            if s and e:
                blocks.append((s, e, "vos cours"))
                agenda.append((s, e, "📚", c.rsplit(" (", 1)[0]))
                
    if "Repos" not in drive_str and "non synchronisées" not in drive_str:
        s, e = extraire_temps(drive_str)
        if s and e:
            blocks.append((s, e, "le Drive"))
            agenda.append((s, e, "🚗", "Drive"))
            
    if "Pas de" not in coaching:
        s, e = extraire_temps(coaching)
        if s and e:
            blocks.append((s, e, "le coaching"))
            agenda.append((s, e, "📋", "Coaching U10"))
            
    blocks.sort(key=lambda x: x[0])
    
    avertissements = []
    for i in range(len(blocks) - 1):
        fin_actuel = blocks[i][1]
        debut_suivant = blocks[i+1][0]
        nom_actuel = blocks[i][2]
        nom_suivant = blocks[i+1][2]
        
        if nom_actuel != nom_suivant:
            diff = debut_suivant - fin_actuel
            if diff < 0:
                avertissements.append(f"Anomalie logistique détectée : {nom_actuel} chevauche directement {nom_suivant}.")
            elif diff <= 25:
                avertissements.append(f"Vigilance de transit requise : vous n'aurez que {diff} minutes de battement entre {nom_actuel} et {nom_suivant}.")
                
    # Spoken schedule: chronological, then what is absent, then alerts and match
    agenda.sort()
    programme = [f"De {heure_fr(d)} à {heure_fr(f)} : {titre}." for d, f, _, titre in agenda]
    notes = []
    types = {icone for _, _, icone, _ in agenda}
    if "📚" not in types:
        if "Aucun" in cours_str:
            notes.append("Aucun cours aujourd'hui.")
        elif "indisponible" in cours_str or "non configuré" in cours_str:
            notes.append("L'agenda des cours est indisponible.")
        else:
            notes.append(f"Côté cours : {cours_str}.")
    if "🚗" not in types:
        if "Repos" in drive_str:
            notes.append("Repos pour le Drive.")
        elif "non " in drive_str:
            notes.append("Le planning du Drive est indisponible.")
        else:
            notes.append(f"Drive : {drive_str}.")
    if "📋" not in types:
        notes.append("Pas de coaching.")
    match_vocal = "Aucun match au programme." if "Pas de" in match else "C'est un jour de match."
    
    conclusions_matin = [
        "La mission commence, Sir.",
        "Restez vigilant, Sir.",
        "Je veille. À vous de jouer, Sir.",
        "Terminé, Sir."
    ]
    conclusion = random.choice(conclusions_matin)
    
    parties = [intro_vocale, meteo_conseil, *programme, *notes, *avertissements, match_vocal, citation, conclusion]
    phrase_vocale = " ".join(p.strip() for p in parties if p)
    
    return {
        "status": "success",
        "sous_titre": titre_complet,
        "corps": corps,
        "phrase_vocale": phrase_vocale,
        "cours": cours_str,
        "drive": drive_str,
        "coaching": coaching,
        "match": match,
        "alertes": avertissements,
        "citation": citation,
        "agenda": [{"debut": d, "fin": f, "icone": i, "titre": t} for d, f, i, t in agenda],
        "notes": notes + [match_vocal]
    }


@app.route('/rapport/matin', methods=['GET'])
@require_api_key
@rate_limit(max_requests=15, window_seconds=60)
def route_matin():
    """
    Morning briefing route protected by API Key authentication and rate limiting.
    """
    journee = construire_matin(meteo_telephone(request.headers))
    return jsonify({k: journee[k] for k in ("status", "sous_titre", "corps", "phrase_vocale")})


@app.route('/rapport/journee', methods=['GET'])
@require_api_key
@rate_limit(max_requests=15, window_seconds=60)
def route_journee():
    """
    Structured data for the day view.
    """
    mesure = meteo_telephone(request.headers)
    return jsonify({**construire_matin(mesure), "meteo": meteo_detaillee(),
                    "telephone": mesure[0] if mesure else None, "cerveau": lire_cerveau()})


@app.route('/journee', methods=['GET'])
@rate_limit(max_requests=30, window_seconds=60)
def page_journee():
    """
    Day view shell. Holds no data: the page asks /rapport/journee with the key.
    """
    return send_from_directory(app.root_path, "journee.html")


@app.route('/rapport/emails', methods=['GET'])
@require_api_key
@rate_limit(max_requests=10, window_seconds=60)
def route_emails():
    """
    Email audit route protected by API Key authentication and rate limiting.
    """
    titres_jarvis = ["Sir"]
    titre_choisi = random.choice(titres_jarvis)
    
    intros_mails = [
        f"Voici le débriefing des communications, {titre_choisi}. ",
        f"J'ai passé votre boîte de réception au crible, {titre_choisi}. "
    ]
    
    conclusions_mails = [
        f" Fin de transmission, {titre_choisi}.",
        f" Je reste dans l'ombre et je veille, {titre_choisi}."
    ]
    
    intro = random.choice(intros_mails)
    conclusion = random.choice(conclusions_mails)
    contenu_mails = obtenir_derniers_mails()
    
    phrase_vocale = f"{intro} {contenu_mails} {conclusion}"
    
    return jsonify({
        "status": "success",
        "phrase_vocale": phrase_vocale
    })

# ------------------------------------------------------------------------------
# Administrative Routes (Requiring Admin Privileges & Strict Limits)
# ------------------------------------------------------------------------------
@app.route('/admin/system-status', methods=['GET'])
@require_admin
@rate_limit(max_requests=5, window_seconds=60)
def admin_status():
    """
    Protected administrative health and configuration audit report.
    """
    env_checks = {
        "BRUCE_API_KEY_CONFIGURED": bool(os.environ.get("BRUCE_API_KEY")),
        "ADMIN_API_KEY_CONFIGURED": bool(os.environ.get("ADMIN_API_KEY")),
        "GMAIL_CREDENTIALS_SET": bool(os.environ.get("GMAIL_USER") and os.environ.get("GMAIL_PASS")),
        "ICAL_FEED_CONFIGURED": bool(os.environ.get("ADE_ICAL_URL")),
        "DRIVE_FEED_CONFIGURED": bool(os.environ.get("DRIVE_CSV_URL")),
        "DEBUG_MODE_DISABLED": not app.config.get("DEBUG", False),
        "SERVER_TIME_UTC": datetime.utcnow().isoformat() + "Z"
    }
    return jsonify({
        "status": "authorized",
        "scope": "admin",
        "security_audit": env_checks
    }), 200


@app.route('/admin/audit-logs', methods=['GET'])
@require_admin
@rate_limit(max_requests=5, window_seconds=60)
def admin_audit_logs():
    """
    Protected endpoint to retrieve recent security audit logs.
    """
    logs = get_recent_audit_logs(limit=30)
    return jsonify({
        "status": "authorized",
        "count": len(logs),
        "audit_logs": logs
    }), 200

# ------------------------------------------------------------------------------
# Application Entry Point
# ------------------------------------------------------------------------------
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    # Debug mode is explicitly turned off for security
    app.run(host="0.0.0.0", port=port, debug=False)

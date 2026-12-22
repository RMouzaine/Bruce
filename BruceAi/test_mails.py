"""Mail sorting check, with a fake mailbox: python3 test_mails.py"""
import os
from email.header import Header
from unittest.mock import patch

os.environ.update(GMAIL_USER="u", GMAIL_PASS="p")
import app


def brut(de, objet, extra=""):
    return f"From: {de}\r\nSubject: {objet}\r\n{extra}\r\n".encode()


BOITE = [
    brut("Maman <m@x.fr>", "Re: Fwd: Dimanche"),
    brut("Boutique <b@x.fr>", "Nouveautés".encode("ascii", "ignore").decode(), "List-Unsubscribe: <u>\r\n"),
    brut("Zalando <z@x.fr>", "Promo"),
    brut("Discord <d@x.fr>", "Nitro pour vous"),
    brut("RH <rh@x.fr>", Header("Votre candidature a été retenue, voici la suite du long processus", "utf-8").encode()),
    brut("seul@x.fr", ""),
]


class FauxImap:
    def __init__(self, *a, **k): pass
    def login(self, *a): pass
    def select(self, *a, **k): pass
    def logout(self): pass
    def search(self, *a): return "OK", [b" ".join(str(i).encode() for i in range(len(BOITE)))]
    def fetch(self, i, quoi): return "OK", [(b"", BOITE[int(i)]), b")"]


with patch("imaplib.IMAP4_SSL", FauxImap):
    r = app.obtenir_derniers_mails()
assert r["ignores"] == 3 and r["erreur"] is None, r
assert r["mails"] == [
    {"de": "RH", "objet": "Votre candidature a été retenue, voici la suite du long processus", "pro": True},
    {"de": "seul@x.fr", "objet": "Sans objet", "pro": False},
    {"de": "Maman", "objet": "Dimanche", "pro": False},
], r

vue = app.route_emails
while hasattr(vue, "__wrapped__"):
    vue = vue.__wrapped__
for boite, attendu in [
    (r, "3 mails à voir, Sir. RH : "),
    ({"mails": [], "ignores": 4, "erreur": None}, "Rien d'important"),
    ({"mails": [], "ignores": 0, "erreur": "Panne."}, "Panne."),
    ({"mails": r["mails"] + r["mails"][:1], "ignores": 0, "erreur": None}, "4 mails à voir"),
]:
    with app.app.test_request_context(), patch("app.obtenir_derniers_mails", return_value=boite):
        phrase = vue().get_json()["phrase_vocale"]
    assert phrase.startswith(attendu), phrase
assert phrase.endswith("Et 1 autre."), phrase
print("OK")

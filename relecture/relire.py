"""Relecture GRATUITE par Gemini des pages « à vérifier » des bases de fournisseurs (niveau sans frais d'AI Studio).

Lancé chaque jour par .github/workflows/relecture-gemini.yml. Pour chaque page de relecture/pages.json :
télécharge le PDF du quotidien (une fois par quotidien), en extrait la page, la fait lire par Gemini et range
la réponse dans <donnees>/resultats/. Rien n'est écrit dans la base : les réponses sont vérifiées puis appliquées
plus tard, avec l'accord de FasoMarchés.

Quotas gratuits par modèle et par jour (jour du Pacifique, remis à zéro vers 8 h à Ouagadougou) : voir MODELES.
Un modèle saturé (503) ou dont le quota du jour est atteint (429) est mis de côté jusqu'au prochain passage.

    python relecture/relire.py --donnees <dossier> [--minutes 100]
Secret : GEMINI_API_KEY (variable d'environnement), jamais écrit dans les fichiers ni les journaux.
"""
import argparse, base64, hashlib, json, os, re, sys, time, threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import pymupdf as fitz

ICI = Path(__file__).resolve().parent
# (modèle, requêtes par jour, requêtes par minute, pages difficiles d'abord ?)
# 27/11 : plus de limite par jour écrite ici, c'est Google qui refuse (429) quand le quota est fini. Valable
# seulement avec une clé au niveau SANS FRAIS : avec une clé payante, remettre un plafond.
SANS_LIMITE = 100000
MODELES = [
    ('gemini-3.8-flash', SANS_LIMITE, 5, True),
    ('gemini-3.6-flash', SANS_LIMITE, 5, True),
    ('gemini-3.5-flash', SANS_LIMITE, 5, True),
    ('gemini-4-hydrogen', SANS_LIMITE, 5, True),
    ('gemini-3.5-flash-lite', SANS_LIMITE, 15, False),
    ('gemini-3.1-flash-lite', SANS_LIMITE, 15, False),
]
DIFFICILES = ('ligne sans nom', 'IFU du journal absent', 'page sans tableau', 'page en image', 'deux entreprises')
CH = ['numero', 'nom', 'ifu', 'rccm', 'gerant', 'telephone', 'adresse', 'domaine', 'sous_domaine', 'statut', 'observations']
SCHEMA = {'type': 'ARRAY', 'items': {'type': 'OBJECT', 'properties': {k: {'type': 'STRING'} for k in CH}, 'required': CH}}
CONSIGNE = """Cette page vient du Quotidien des marchés publics du Burkina Faso. Elle contient une liste d'entreprises
(résultats d'un avis à manifestation d'intérêt pour constituer une base de données / un répertoire de fournisseurs).
Rends TOUTES les entreprises de la page, dans l'ordre, une par ligne du tableau, avec ces champs recopiés EXACTEMENT
comme imprimés : numero (n° d'ordre), nom (raison sociale), ifu, rccm, gerant (responsable / représentant),
telephone, adresse (BP, ville), domaine (titre de domaine ou de lot au-dessus des lignes, s'il y en a),
sous_domaine, statut (Retenu, Non retenu, Conforme...), observations (le reste). Chaîne vide si absent.
N'invente rien. Ignore les titres, en-têtes et pieds de page, et les tableaux qui ne sont pas des listes d'entreprises."""
URL_API = 'https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent'


def jour_pacifique():
    return (datetime.now(timezone.utc) - timedelta(hours=8)).strftime('%Y-%m-%d')


def nom_fichier(p):
    return hashlib.sha1(p['titre'].encode('utf-8')).hexdigest()[:12] + '_' + str(p['page']) + '.json'


class Quotas:
    """Compte les requêtes du jour par modèle (fichier etat.json dans les données) et espace les appels."""
    def __init__(self, fichier):
        self.fichier = fichier
        self.etat = json.loads(fichier.read_text(encoding='utf-8')) if fichier.exists() else {}
        self.verrou = threading.Lock(); self.dernier = {}; self.hors = set()   # hors : quota du jour atteint

    def compte(self, m):
        return self.etat.get(jour_pacifique(), {}).get(m, 0)

    def rendre(self, m):
        """Requête refusée (saturation) : ne compte pas dans le quota du jour."""
        with self.verrou:
            j = self.etat.setdefault(jour_pacifique(), {}); j[m] = max(0, j.get(m, 0) - 1)

    def reste(self, m, par_jour):
        return 0 if m in self.hors else max(0, par_jour - self.compte(m))

    def prendre(self, m, par_jour, rpm):
        with self.verrou:
            if self.reste(m, par_jour) <= 0:
                return False
            j = self.etat.setdefault(jour_pacifique(), {}); j[m] = j.get(m, 0) + 1
            attente = self.dernier.get(m, 0) + 60.0 / rpm + 0.5 - time.time()
            self.dernier[m] = max(time.time(), self.dernier.get(m, 0) + 60.0 / rpm + 0.5)
        if attente > 0:
            time.sleep(attente)
        return True

    def sauver(self):
        with self.verrou:
            self.fichier.write_text(json.dumps(self.etat, indent=1), encoding='utf-8')


def lire_page(cle, modele, pdf_page):
    corps = {'contents': [{'parts': [{'inline_data': {'mime_type': 'application/pdf',
                                                      'data': base64.b64encode(pdf_page).decode()}},
                                     {'text': CONSIGNE}]}],
             'generationConfig': {'responseMimeType': 'application/json', 'responseSchema': SCHEMA, 'temperature': 0}}
    r = requests.post(URL_API % modele, headers={'x-goog-api-key': cle}, json=corps, timeout=300)
    if not r.ok:
        msg = ''
        try:
            msg = r.json().get('error', {}).get('message', '')
        except ValueError:
            pass
        return r.status_code, msg.replace(cle, '***')[:200], None, None
    j = r.json()
    try:
        lignes = json.loads(j['candidates'][0]['content']['parts'][0]['text'])
    except (KeyError, IndexError, ValueError):
        return 200, 'réponse illisible', None, j.get('usageMetadata')
    return 200, '', lignes, j.get('usageMetadata')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--donnees', required=True)
    ap.add_argument('--minutes', type=float, default=100)
    a = ap.parse_args()
    cle = os.environ.get('GEMINI_API_KEY', '').strip()
    if not cle:
        sys.exit('GEMINI_API_KEY absente')
    don = Path(a.donnees); res = don / 'resultats'; res.mkdir(parents=True, exist_ok=True)
    fin = time.time() + a.minutes * 60
    pages = json.loads((ICI / 'pages.json').read_text(encoding='utf-8'))
    # Pages déjà lues : liste de noms (faites.txt, sans aucune donnée) + réponses de ce passage
    fichier_faites = don / 'faites.txt'
    faites = {f.name for f in res.glob('*.json')}
    if fichier_faites.exists():
        faites |= {l.strip() for l in fichier_faites.read_text(encoding='utf-8').splitlines() if l.strip()}
    reste =[p for p in pages if nom_fichier(p) not in faites]
    est_dure = [any(m in p['motif'] for m in DIFFICILES) for p in reste]
    dures = [p for p, d in zip(reste, est_dure) if d]
    faciles = [p for p, d in zip(reste, est_dure) if not d]
    print('pages : %d au total, %d déjà lues, %d à lire (%d difficiles)' % (len(pages), len(faites), len(reste), len(dures)),
          flush=True)
    q = Quotas(don / 'etat.json')
    pdfs = {}; verrou_pdf = threading.Lock(); compteur = {'lues': 0, 'erreurs': 0}; refus = {}

    def pdf_de(url):
        with verrou_pdf:
            if url not in pdfs:
                if len(pdfs) > 6:   # garde au plus quelques PDF en mémoire
                    pdfs.pop(next(iter(pdfs)))
                r = requests.get(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0'},
                                 timeout=180)
                r.raise_for_status()
                pdfs[url] = r.content
            return pdfs[url]

    # Une seule file : faciles devant, difficiles derrière. Les Flash Lite (500/jour) prennent par devant,
    # les Flash (meilleurs, 20/jour) par derrière : personne n'attend personne (25/11 : les Flash Lite restaient
    # inactifs tant que les Flash, saturés, n'avaient pas fini).
    file_pages = deque(faciles + dures)

    def travailleur(modele, par_jour, rpm, derriere):
        prendre = file_pages.pop if derriere else file_pages.popleft
        remettre = file_pages.append if derriere else file_pages.appendleft
        while time.time() < fin:
            try:
                p = prendre()
            except IndexError:
                return
            if not q.prendre(modele, par_jour, rpm):
                remettre(p); return
            try:
                doc = fitz.open(stream=pdf_de(p['url']), filetype='pdf')
                if int(p['page']) > len(doc):
                    (res / nom_fichier(p)).write_text(json.dumps({**p, 'erreur': 'page absente du PDF'}, ensure_ascii=False),
                                                      encoding='utf-8')
                    continue
                un = fitz.open(); un.insert_pdf(doc, from_page=int(p['page']) - 1, to_page=int(p['page']) - 1)
                code, msg, lignes, usage = lire_page(cle, modele, un.tobytes())
            except Exception as e:  # noqa: BLE001 — téléchargement ou réseau : on réessaiera au prochain passage
                compteur['erreurs'] += 1; print('  erreur %s p%s : %s' % (p['titre'][:30], p['page'], repr(e)[:120]), flush=True)
                continue
            if code in (429, 503, 500):
                remettre(p)
                if code == 429:
                    # Google répond « quota » aussi pour une limite par minute : on patiente et on réessaie.
                    # Le modèle n'est mis de côté qu'après 10 minutes de 429 sans aucune autre réponse
                    # (ni lecture réussie, ni saturation 503) : c'est alors le quota du jour.
                    debut = refus.setdefault(modele, time.time())
                    if time.time() - debut >= 600:
                        if modele not in q.hors:
                            print('  %s : refus de Google (429) depuis 10 min : %s' % (modele, msg), flush=True)
                        q.hors.add(modele); return
                    q.rendre(modele)
                    if time.time() + 65 > fin:
                        return
                    time.sleep(65); continue
                refus.pop(modele, None)
                q.rendre(modele)
                pause = (300 if derriere else 90) if code == 503 else 60   # saturation passagère : on réessaie plus tard
                if time.time() + pause > fin:
                    return
                print('  %s : %d, nouvel essai dans %d min' % (modele, code, pause // 60), flush=True)
                time.sleep(pause); continue
            if code != 200 or lignes is None:
                compteur['erreurs'] += 1; print('  %s p%s : %s %s' % (p['titre'][:30], p['page'], code, msg), flush=True)
                continue
            (res / nom_fichier(p)).write_text(json.dumps({**p, 'modele': modele, 'lignes': lignes, 'usage': usage,
                                                          'lu_le': datetime.now(timezone.utc).isoformat(timespec='seconds')},
                                                         ensure_ascii=False), encoding='utf-8')
            compteur['lues'] += 1; refus.pop(modele, None)
            if compteur['lues'] % 25 == 0:
                q.sauver(); print('  %d pages lues' % compteur['lues'], flush=True)

    with ThreadPoolExecutor(max_workers=40) as ex:
        for modele, par_jour, rpm, difficiles in MODELES:
            if q.reste(modele, par_jour) > 0:
                for _ in range(3 if rpm <= 5 else 14):
                    ex.submit(travailleur, modele, par_jour, rpm, difficiles)
    q.sauver()
    total = len(faites | {f.name for f in res.glob('*.json')})
    print('fin : %d pages lues ce passage, %d erreurs ; %d / %d pages lues au total' % (
        compteur['lues'], compteur['erreurs'], total, len(pages)), flush=True)


if __name__ == '__main__':
    main()

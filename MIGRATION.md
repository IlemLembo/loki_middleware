# Feuille de route : migrer depuis loki-middleware ≤ 0.1.11

Ce guide s'adresse à celles et ceux qui ont **déjà loki-middleware en production**
(version 0.1.11 ou antérieure) et veulent passer à la nouvelle version.

**En bref :** l'API ne change pas (mêmes classes, mêmes réglages dans `MIDDLEWARE`
ou `add_middleware`, mêmes variables d'environnement). Pour la majorité des
installations, la migration consiste à mettre le paquet à jour et à préparer la
base de géolocalisation locale. Le reste de ce guide liste les points à vérifier
pour qu'il n'y ait aucune surprise.

---

## 1. Ce qui change en résumé

| Sujet | Avant (≤ 0.1.11) | Maintenant |
|---|---|---|
| Géolocalisation | Une requête HTTP vers ipinfo.io (via `geocoder`) **à chaque requête** ; l'IP de vos utilisateurs part chez un tiers | Lecture d'une **base locale** (DB-IP Lite ou MaxMind GeoLite2), mise à jour automatiquement en arrière-plan |
| Activation de la géolocalisation | FastAPI : toujours active ; Django : `LOKI_ENABLE_GEOLOCATION=true` | **Identique** (FastAPI : active par défaut, désactivable ; Django : opt-in) |
| Caviardage | Clés listées dans `LOKI_SENSITIVE_FIELDS` | **Identique**, et s'applique aussi aux listes d'objets et aux paramètres d'URL (`?token=...`) |
| Taille des corps journalisés | Corps des requêtes complets ; réponses texte non-JSON (FastAPI) tronquées à 1000 caractères | **Identique**, et la limite est désormais réglable avec `LOKI_MAX_BODY_LOG_SIZE` (`0` = aucune limite) |
| IP client | `X-Real-IP` puis `X-Forwarded-For` | **Identique**, mais la valeur est validée, et seule la première IP de `X-Forwarded-For` est gardée |
| Alertes Telegram | Envoi synchrone ; une erreur d'envoi pouvait faire échouer la requête | Envoi en arrière-plan, contenu échappé, token jamais écrit dans les logs |
| Streaming (SSE) FastAPI | Mis en mémoire tampon par le middleware (flux bloqué) | Transmis tel quel |
| Django : JSON invalide, multipart, streaming | Pouvait provoquer une erreur 500 côté client | La journalisation ne casse plus jamais la réponse |
| Dépendances | `geocoder` (+ `future`, `ratelim`, `six`...) | `maxminddb`, `requests` ; `geocoder` supprimé |
| Vulnérabilités | 22 alertes Dependabot ouvertes | Corrigées (Django 6.1.4, certifi, urllib3, sqlparse) |

---

## 2. Feuille de route pas à pas

### Étape 1 : Préparer (en amont, environ 30 min)

- [ ] Lire les sections 3 et 4 de ce guide : elles listent ce qui peut changer dans vos logs et vos tableaux de bord Grafana.
- [ ] Noter la version actuelle pour pouvoir revenir en arrière : `pip show loki-middleware`.
- [ ] Vérifier si votre code utilise `geocoder` **directement** (il était installé par loki-middleware, il ne l'est plus) :
  ```bash
  grep -rn "import geocoder\|from geocoder" .
  ```
  Si oui, ajoutez `geocoder` à vos propres dépendances.
- [ ] Vérifier `LOKI_EXCLUDED_PATHS` (Django) : une **virgule en trop** (`/health,/static,`) désactivait auparavant la journalisation de **toutes** les routes (bug corrigé). Si c'est votre cas, vous allez soudainement recevoir des logs pour toutes les routes : retirez la virgule ou ajoutez les vrais chemins à exclure.

### Étape 2 : Mettre à jour le paquet

```bash
pip install -U loki-middleware
# ou
uv add loki-middleware@latest
```

Aucun changement de code n'est nécessaire : `FastapiLokiMiddleware`, `LokiLoggingMiddleware`,
`DjangoLokiMiddleware`, `LokiLogger` et `notify_on_telegram` gardent le même usage.

### Étape 3 : Préparer la base de géolocalisation

Concerne **toutes les apps FastAPI** (géolocalisation active par défaut) et les apps
Django qui ont `LOKI_ENABLE_GEOLOCATION=true`.

Par défaut, au premier démarrage, le middleware télécharge la base DB-IP City Lite
(environ 130 Mo) dans `~/.cache/loki_middleware/geoip/`, en arrière-plan. Le démarrage
n'est pas bloqué, et les logs ont `request_location: null` tant que la base n'est pas
prête. Choisissez **un** des scénarios suivants :

**A. Serveur classique / VM avec accès sortant** : rien à faire, ou simplement :
```bash
LOKI_GEOIP_DB_PATH=/var/lib/loki_middleware/dbip-city.mmdb   # dossier persistant, accessible en écriture
```

**B. Docker / Kubernetes (recommandé)** : télécharger la base **au build** pour que
chaque conteneur démarre avec la géolocalisation prête :
```dockerfile
ENV LOKI_GEOIP_DB_PATH=/opt/geoip/dbip-city.mmdb
RUN loki-geoip-update
```
- Système de fichiers en lecture seule ou nombreux replicas : ajoutez
  `LOKI_GEOIP_AUTO_UPDATE=false` et reconstruisez l'image chaque mois (DB-IP publie une
  nouvelle base mensuellement).
- Alternative : un volume partagé, mis à jour par un CronJob qui exécute
  `loki-geoip-update`. Les applications rechargent le nouveau fichier automatiquement.

**C. Serveur sans accès Internet** : télécharger le fichier ailleurs (`loki-geoip-update`
sur un poste connecté), le copier sur le serveur, puis :
```bash
LOKI_GEOIP_DB_PATH=/chemin/vers/dbip-city.mmdb
LOKI_GEOIP_AUTO_UPDATE=false
```
Vous pouvez aussi utiliser un miroir interne en HTTPS : `LOKI_GEOIP_DOWNLOAD_URL=https://...`.

**D. Base plus légère** : `LOKI_GEOIP_EDITION=country` (environ 10 Mo, pays seulement).

**E. MaxMind GeoLite2 au lieu de DB-IP** :
```bash
LOKI_GEOIP_PROVIDER=maxmind
LOKI_GEOIP_MAXMIND_ACCOUNT_ID=...
LOKI_GEOIP_MAXMIND_LICENSE_KEY=...
```

**F. Ne pas géolocaliser** : `LOKI_ENABLE_GEOLOCATION=false`.

> **Pare-feu :** autorisez la sortie HTTPS vers `download.db-ip.com` (ou `download.maxmind.com`).
> L'accès à `ipinfo.io` n'est plus nécessaire.
>
> **Licence :** la base DB-IP Lite est sous CC BY 4.0. Si vous **affichez** les
> localisations (tableau de bord partagé, etc.), mentionnez « IP Geolocation by DB-IP ».

### Étape 4 : Déployer d'abord en pré-production

- [ ] Démarrer l'application et vérifier dans la console :
  - `✅ Loki est accessible et prêt à recevoir les logs.`
  - `GeoIP database loaded: ...` (ou `GeoIP database updated ...`)
- [ ] Faire quelques requêtes et vérifier dans Grafana que `request_location` et
  `request_location_latlng` sont remplis pour des IP publiques.
- [ ] Si vous utilisez Telegram : provoquer une erreur 500 de test et vérifier la
  réception de l'alerte.
- [ ] Vérifier vos tableaux de bord et alertes Grafana (voir section 3).

### Étape 5 : Déployer en production et surveiller

- [ ] Déployer.
- [ ] Surveiller pendant les premières heures :
  - la présence de `request_location` après le téléchargement de la base ;
  - l'absence de messages `GeoIP database update failed` (accès réseau, droits d'écriture).

### Étape 6 : Retour arrière (si besoin)

```bash
pip install "loki-middleware==0.1.11"
```
Aucune donnée ni configuration n'est à migrer dans un sens comme dans l'autre : les
nouvelles variables d'environnement sont simplement ignorées par l'ancienne version.

---

## 3. Changements visibles dans les logs (tableaux de bord et requêtes LogQL)

| Champ | Avant | Maintenant | Action |
|---|---|---|---|
| `request_location` | Toujours une chaîne, ex. `"Paris, Île-de-France, France"`, ou `"None, None, None"` si inconnu | `"Paris, Île-de-France, France"`, parties manquantes omises, `null` si inconnu ou IP privée | Remplacez les filtres sur `"None, None, None"` par un test de valeur vide. Les filtres du type `request_location=~"Paris.*"` fonctionnent toujours |
| `request_ip` (FastAPI) | Valeur brute de `X-Forwarded-For`, ex. `"1.2.3.4, 10.0.0.1"` | Première IP valide : `"1.2.3.4"` | Ajustez les filtres qui comptaient sur la liste complète |
| `request_ip` (en-tête invalide) | Valeur brute de l'en-tête, quelle qu'elle soit | IP de la connexion | Aucune |
| `response_body` (FastAPI, texte non-JSON) | Tronqué à 1000 caractères + `...` | **Identique** par défaut | Pour changer la limite : `LOKI_MAX_BODY_LOG_SIZE` (`0` = complet) |
| `request_body` multipart (upload de fichiers) | Contenu brut (FastAPI), ou erreur (Django) | `"<multipart body, N bytes>"` | Aucune |
| Corps binaires (images, PDF...) | Contenu brut ou message d'erreur de décodage | `"<binary body (type), N bytes>"` | Aucune |
| `request_body` formulaire (Django) | Chaîne brute `"a=1&b=2"` | Objet `{"a": "1", "b": "2"}` (comme FastAPI) | Ajustez les requêtes `| json` qui lisaient la chaîne |
| `response_body` SSE (FastAPI) | Flux bufferisé | `"<streaming response, not captured>"` | Aucune |
| `request_location_latlng` (Django) | Absent | Présent | Aucune (nouveau champ) |
| En-tête `X-API-Request-ID` (Django) | Absent | Ajouté à la réponse, comme FastAPI | Aucune |
| Paramètres d'URL des clés caviardées | En clair dans `request_path` / `request_complete_path` | Masqués si la clé figure dans `LOKI_SENSITIVE_FIELDS` | Aucune |

---

## 4. Variables d'environnement

**Toutes les variables existantes gardent le même nom et le même sens.**

Nouvelles variables, **toutes optionnelles** :

| Variable | Défaut | Rôle |
|---|---|---|
| `LOKI_ENABLE_GEOLOCATION` | `true` (FastAPI) / `false` (Django) | Active ou désactive la géolocalisation (avant : Django seulement) |
| `LOKI_GEOIP_PROVIDER` | `dbip` | `dbip` (sans compte) ou `maxmind` |
| `LOKI_GEOIP_EDITION` | `city` | `city` ou `country` |
| `LOKI_GEOIP_DB_PATH` | `~/.cache/loki_middleware/geoip/<provider>-<edition>.mmdb` | Emplacement du fichier |
| `LOKI_GEOIP_AUTO_UPDATE` | `true` | Mise à jour automatique en arrière-plan |
| `LOKI_GEOIP_UPDATE_INTERVAL_DAYS` | `7` | Âge maximal du fichier avant nouveau téléchargement |
| `LOKI_GEOIP_DOWNLOAD_URL` | *(vide)* | Miroir HTTPS personnalisé |
| `LOKI_GEOIP_MAXMIND_ACCOUNT_ID` / `LOKI_GEOIP_MAXMIND_LICENSE_KEY` | *(vide)* | Identifiants MaxMind |
| `LOKI_GEOIP_MAX_DOWNLOAD_MB` | `512` | Taille maximale acceptée au téléchargement |
| `LOKI_MAX_BODY_LOG_SIZE` | *(non défini)* : réponses texte non-JSON FastAPI tronquées à **1000** caractères comme avant, le reste complet | Si défini : limite (en caractères) appliquée à tous les corps ; `0` = aucune limite |
| `LOKI_MAX_BODY_CAPTURE_BYTES` | **aucune limite** | Corps plus gros non mis en mémoire pour la journalisation |
| `LOKI_TRUST_PROXY_HEADERS` | `true` | `false` pour ignorer `X-Real-IP` / `X-Forwarded-For` |
| `LOKI_TRUSTED_PROXY_COUNT` | *(non défini)* | Nombre de proxys devant l'app : l'IP est prise N positions depuis la droite de `X-Forwarded-For` |
| `LOKI_REDACT_LOGS` | `true` | `false` désactive complètement le caviardage (déjà présent dans `env.example`, désormais pris en compte) |

---

## 5. Recommandations de sécurité (optionnelles mais conseillées)

Ces réglages ne sont **pas** activés par défaut afin de ne pas changer le
comportement de vos installations ; évaluez-les selon votre contexte :

1. **Application exposée sans reverse proxy** : `LOKI_TRUST_PROXY_HEADERS=false`.
   Sinon, n'importe quel client peut choisir l'IP qui apparaît dans vos logs en
   envoyant un en-tête `X-Forwarded-For`.
2. **Derrière un ou plusieurs proxys** (Nginx, load balancer...) : `LOKI_TRUSTED_PROXY_COUNT=1`
   (ou le nombre de proxys). L'IP est alors lue dans la partie de l'en-tête qu'un
   client ne peut pas falsifier.
3. **Données sensibles** : listez les clés à masquer, par exemple
   `LOKI_SENSITIVE_FIELDS=password,token,access_token,refresh_token,authorization,api_key`.
4. **Gros volumes ou gros fichiers** : fixez `LOKI_MAX_BODY_LOG_SIZE` et
   `LOKI_MAX_BODY_CAPTURE_BYTES` pour maîtriser le coût de stockage dans Loki et la
   mémoire utilisée.
5. **Mettez aussi à jour Django** dans vos projets : dernière version de correctif de
   votre branche (au minimum 6.1.4 pour la 6.1). Plusieurs failles critiques y ont
   été corrigées (injection SQL, SSRF, cache poisoning).

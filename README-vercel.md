# Déployer VidéoGrab sur Vercel

Le script `app.py` détecte Vercel tout seul (variable `VERCEL`) et change de mode. Aucun autre fichier que ceux-ci n'est nécessaire :

```
app.py             # l'application Flask complète (interface incluse)
requirements.txt   # flask, yt-dlp, imageio-ffmpeg (ffmpeg embarqué)
vercel.json        # maxDuration: 300
```

## Déploiement (2 minutes)

### Depuis un dépôt Git

1. Pousse ces 3 fichiers à la racine d'un dépôt GitHub.
2. Sur vercel.com : **Add New → Project → Import** le dépôt.
3. Framework Preset : **Other** (Vercel détecte Flask tout seul).
4. **Deploy**.

### Depuis le terminal

```bash
npm i -g vercel
cd dossier-du-projet
vercel          # préversion
vercel --prod   # production
```

## Variables d'environnement utiles

| Variable | Rôle |
|---|---|
| `VIDEODL_COOKIES_TXT` | Contenu complet du `cookies.txt` (obligatoire pour YouTube) |
| `VIDEODL_COOKIES_B64` | Le même contenu, encodé en base64 (plus sûr dans l'interface Vercel) |
| `VIDEODL_MAX_FILE_MB` | Taille max du fichier produit, défaut `480` (limite de `/tmp`) |
| `VIDEODL_PLAYER_CLIENTS` | Force des clients YouTube, ex. `android_vr,tv` |
| `VIDEODL_MAX_DURATION` | Durée max de la vidéo en secondes, `0` = illimité |
| `VIDEODL_ALLOW_PRIVATE` | `1` autorise les URL internes (tests uniquement) |

Pour mettre les cookies : **Project → Settings → Environment Variables**, ajoute `VIDEODL_COOKIES_TXT` avec le contenu du fichier, puis **Redeploy**.

## Ce qui change en mode serverless

- **Pas de tâche de fond** : `/api/download` (le mode « progression ») répond `501`. L'interface bascule automatiquement sur `/api/fetch`, qui télécharge puis renvoie le fichier **streamé** dans la même requête. La limite de 4,5 Mo des réponses Vercel ne s'applique pas aux flux.
- **Disque éphémère** : tout est écrit dans `/tmp`, supprimé dès la fin du flux.
- **Cookies par variable d'environnement** : `/api/cookies` (POST/DELETE) répond `501`, le panneau de l'interface devient informatif.
- **Pas d'installation de paquets à l'exécution** : les dépendances viennent de `requirements.txt`.

## Limites à connaître

| Contrainte | Valeur | Conséquence |
|---|---|---|
| Durée d'une requête | 300 s (Hobby) | une vidéo longue peut être coupée (`FUNCTION_INVOCATION_TIMEOUT`) |
| Espace `/tmp` | 512 Mo | fichiers limités à 480 Mo par défaut |
| Bundle Python | 500 Mo | yt-dlp + ffmpeg embarqué passent, mais restez sur ces 3 paquets |
| IP Vercel | datacenter | YouTube/Instagram demandent plus souvent une session : prévoyez les cookies |

Pour des vidéos longues, en 4K, ou pour plusieurs utilisateurs simultanés, un petit VPS (le mode normal du script, avec barre de progression) reste plus adapté : Vercel facture aussi le temps d'exécution.

## Vérifier que ça tourne

```bash
curl https://votre-projet.vercel.app/api/health
```

Réponse attendue : `{"serverless": true, "endpoint": "/api/fetch", ...}`.

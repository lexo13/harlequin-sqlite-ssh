# Guide utilisateur de harlequin-sqlite-ssh

Ce guide couvre tout ce que le [README](../../README.md) ne fait qu'effleurer :
la configuration, l'authentification, le comportement des bases distantes, la
sécurité, le dépannage et le fonctionnement de l'adaptateur.

[English version](../en/user-guide.md)

## Sommaire

1. [Local ou distant](#1-local-ou-distant)
2. [Chaînes de connexion](#2-chaînes-de-connexion)
3. [Options et `harlequin.toml`](#3-options-et-harlequintoml)
4. [Authentification](#4-authentification)
5. [Comportement des bases distantes](#5-comportement-des-bases-distantes)
6. [Utiliser `hsql`](#6-utiliser-hsql)
7. [Sécurité](#7-sécurité)
8. [Dépannage](#8-dépannage)
9. [Limites](#9-limites)
10. [Fonctionnement](#10-fonctionnement)

## 1. Local ou distant

L'adaptateur décide à partir des seules chaînes de connexion, sans jamais
chercher de fichier :

- **Local** : un chemin, `:memory:` ou une URI `file:`. L'adaptateur est alors
  l'adaptateur `sqlite` intégré à Harlequin, sans modification : mêmes
  options, même comportement, mêmes messages d'erreur.
- **Distant** : une chaîne qui commence par `ssh://`, ou de la forme
  `[user@]host:path`. La base de données est ouverte sur cet hôte, via SSH.

Une session est soit locale, soit distante. Toutes les bases d'une session
sont ouvertes par une seule connexion SQLite, qui s'exécute à un seul endroit :
vous ne pouvez donc pas mélanger des bases locales et distantes, et les bases
distantes doivent toutes se trouver sur le même hôte. Lancez une session
Harlequin par hôte.

Sans chaîne de connexion, l'adaptateur ouvre une base locale en mémoire, comme
l'adaptateur `sqlite`.

## 2. Chaînes de connexion

### URL `ssh://`

```text
ssh://[user@]host[:port]/absolute/path/to/app.db
```

- Le chemin qui suit l'hôte est absolu : `ssh://db/srv/app.db` ouvre
  `/srv/app.db`.
- Un chemin qui commence par `/~` est relatif à un répertoire personnel sur
  l'hôte distant : `ssh://db/~/app.db`, `ssh://db/~deploy/app.db`.
- Les caractères qui ont un sens particulier dans une URL sont encodés en
  pourcentage : `ssh://db/srv/my%20app.db` ouvre `/srv/my app.db`.
- Les hôtes IPv6 s'écrivent entre crochets :
  `ssh://[2001:db8::1]:2222/srv/app.db`.
- Les chaînes de requête, les fragments et les mots de passe sont refusés.

### Chaînes au format scp

```text
[user@]host:path
```

- Un chemin relatif part du répertoire personnel distant : `db:app.db`,
  `db:data/app.db`. Un chemin absolu reste absolu : `db:/srv/app.db`.
- Le chemin peut être une URI SQLite, pour transmettre des paramètres d'URI :
  `db:file:/srv/app.db?mode=ro&immutable=1`.
- Les hôtes IPv6 s'écrivent entre crochets : `[2001:db8::1]:/srv/app.db`.

### Ce qui reste local

Les chaînes qui commencent par `/`, `./`, `../`, `~`, `\`, `file:` ou
`:memory:` sont toujours locales, de même qu'une lettre seule suivie d'un
deux-points (`C:\data\app.db`, un lecteur Windows). Pour ouvrir un fichier
local dont le nom contient un deux-points, préfixez-le par `./`, comme avec
`scp` : `./backup:2026.db`.

### Hôtes et utilisateurs

L'hôte peut être n'importe quel nom accepté par `ssh`, y compris un alias de
`~/.ssh/config`, où vous pouvez définir son adresse réelle, son utilisateur,
son port, sa clé et ses hôtes de rebond. Un hôte peut contenir des lettres, des
chiffres et `. _ - : %` ; un utilisateur, des lettres, des chiffres et
`. _ -`. Pour tout autre caractère, utilisez un alias.

### Plusieurs bases de données

```bash
harlequin -a sqlite-ssh db:/srv/app.db db:/srv/archive.db
```

La première base est `main` ; les autres sont attachées sous leur nom de
fichier sans extension (`archive`), comme avec l'adaptateur `sqlite`.

## 3. Options et `harlequin.toml`

### Options SQLite

Toutes les options de l'adaptateur `sqlite` de Harlequin sont acceptées, avec
le même sens. Pour les bases distantes :

| Option | Comportement à distance |
|---|---|
| `--read-only` / `read_only` | Ouvre chaque base avec `mode=ro`, y compris les URI `file:`, que l'adaptateur `sqlite` laisse telles quelles : le fragment de l'URI, que SQLite ignore, est retiré, et une URI qui demande un autre mode est refusée. |
| `--mode` / `mode` | `ro`, `rw`, `rwc` (par défaut) ou `memory`. Avec `rwc`, une base qui n'existe pas est créée sur l'hôte distant : une faute de frappe dans le chemin y crée un fichier vide. Utilisez `rw` pour refuser les fichiers absents. |
| `--lock-timeout` | Appliquée par le SQLite distant. |
| `--detect-types` | Appliquée par le Python distant. Les valeurs `date` et `timestamp` arrivent sous forme de dates ; les autres valeurs converties arrivent sous forme de texte. |
| `--cached-statements` | Appliquée par le SQLite distant. |
| `--extension` / `extension` | Chemins sur l'hôte distant. Le Python distant doit pouvoir charger des extensions. |
| `--init-path` / `init_path` | Le script est lu sur votre machine (`~/.sqliterc` par défaut) et exécuté sur la base distante. Les chemins de ses commandes `.open` et `.load` sont des chemins distants. Les autres commandes point sont ignorées, comme avec l'adaptateur `sqlite`. |
| `--no-init` | Ignore le script d'initialisation. |

### Options distantes

| Option en ligne de commande | Clé de `harlequin.toml` | Valeur par défaut | Signification |
|---|---|---|---|
| `--remote-python` | `remote_python` | `python3` | Nom ou chemin du Python à lancer sur l'hôte distant, par exemple `/usr/bin/python3.11`. Lettres, chiffres et `_ . / + ~ -` uniquement. |
| `--remote-ssh-option` | `remote_ssh_option` | aucune | Une option `ssh -o`, `Keyword=value`. Répétez-la sur la ligne de commande ; donnez une liste dans un profil. Voir les mots-clés autorisés ci-dessous. |
| `--remote-timeout` | `remote_timeout` | `60` | Délai en secondes accordé à SSH pour se connecter et à l'agent pour répondre. |

Mots-clés autorisés pour `remote_ssh_option` : `AddressFamily`, `BindAddress`,
`Ciphers`, `Compression`, `ConnectTimeout`, `ConnectionAttempts`,
`HostKeyAlgorithms`, `HostName`, `IPQoS`, `IdentitiesOnly`, `IdentityFile`,
`KexAlgorithms`, `LogLevel`, `MACs`, `Port`, `PreferredAuthentications`,
`ProxyJump`, `PubkeyAcceptedAlgorithms`, `ServerAliveCountMax`,
`ServerAliveInterval`, `TCPKeepAlive`, `User`.

Les réglages de clé d'hôte (`StrictHostKeyChecking`, `UserKnownHostsFile`...)
et les sockets locaux (`ControlPath`, `IdentityAgent`...) sont volontairement
absents de cette liste : réglez-les dans `~/.ssh/config`.

Les valeurs peuvent contenir des lettres, des chiffres et
`_ . , : @ % ~ / + [ ] -`, sans espace. Tout le reste, y compris tout mot-clé
qui lance une commande, a sa place dans `~/.ssh/config` (voir
[Sécurité](#7-sécurité)).

Les options s'appellent `remote_*` parce que Harlequin réserve les clés `ssh_*`
(`ssh_host`, `ssh_forward`…) à ses propres tunnels SSH. Ces tunnels redirigent
un port vers un serveur de base de données ; un fichier SQLite n'en a pas, ils
ne s'appliquent donc pas à cet adaptateur.

### Profils

Harlequin lit `harlequin.toml` (ou `.harlequin.toml`, ou la table
`[tool.harlequin]` de `pyproject.toml`) dans le répertoire courant, dans son
répertoire de configuration utilisateur et dans votre répertoire personnel.
Voici un profil pour cet adaptateur :

```toml
default_profile = "app-prod"

[profiles.app-prod]
adapter = "sqlite-ssh"
conn_str = ["ssh://deploy@db.example.com/srv/app/app.db"]
read_only = true
remote_python = "/usr/bin/python3.11"
remote_ssh_option = ["IdentityFile=~/.ssh/deploy_ed25519", "ConnectTimeout=10"]
remote_timeout = "30"

[profiles.app-staging]
adapter = "sqlite-ssh"
conn_str = ["staging:app/app.db", "staging:app/audit.db"]
mode = "rw"
```

Lancez `harlequin -P app-prod`, ou simplement `harlequin` pour le profil par
défaut. `hsql --config validate` vérifie chaque profil par rapport aux options
que déclare chaque adaptateur.

## 4. Authentification

`ssh` s'exécute avec `BatchMode=yes`. Harlequin se connecte après que son
interface a pris le contrôle du terminal : `ssh` ne pourrait donc pas afficher
d'invite de mot de passe, de phrase secrète ou de clé d'hôte. Avec
`BatchMode`, il échoue aussitôt avec un message clair au lieu de rester
bloqué.

Chacune de ces solutions fonctionne :

- **Une clé sans phrase secrète**, définie avec `IdentityFile` dans
  `~/.ssh/config` ou dans `remote_ssh_option`.
- **Un `ssh-agent`** qui détient votre clé : `ssh-add ~/.ssh/id_ed25519` une
  fois par session de bureau.
- **Une connexion maître partagée**, qui permet aussi d'utiliser des mots de
  passe ou des codes à usage unique : ouvrez-la une fois dans un terminal,
  Harlequin la réutilise ensuite.

  ```text
  # ~/.ssh/config
  Host db
      HostName db.example.com
      User deploy
      ControlMaster auto
      ControlPath ~/.ssh/cm-%C
      ControlPersist 10m
  ```

  ```bash
  ssh -fN db                         # demande le mot de passe, puis reste ouverte
  harlequin -a sqlite-ssh db:/srv/app/app.db
  ```

**Clés d'hôte.** La première connexion à un hôte doit être acceptée une fois
dans un terminal (`ssh db.example.com`), pour que sa clé figure dans
`~/.ssh/known_hosts`. Autre possibilité : `StrictHostKeyChecking accept-new`
sous cet hôte dans `~/.ssh/config` accepte et enregistre une clé la première
fois, et refuse toujours une clé qui a changé.

**Testez la connexion** dans les conditions exactes qu'utilise l'adaptateur :

```bash
ssh -o BatchMode=yes db.example.com python3 --version
```

## 5. Comportement des bases distantes

**Le même que celui des bases locales**, avec les différences suivantes :

- **Les chemins** sont résolus sur l'hôte distant : `~` désigne le répertoire
  personnel distant, les chemins relatifs partent de celui-ci, et les liens
  symboliques sont résolus là-bas.
- **Transactions.** Avec Python 3.12 ou ultérieur sur l'hôte distant, les
  modes de transaction Auto et Manual de Harlequin fonctionnent comme avec une
  base locale. Avec un Python distant plus ancien, la connexion fonctionne en
  mode autocommit : chaque instruction est validée dès qu'elle se termine, et
  `BEGIN` … `COMMIT` permet toujours de regrouper des instructions.
- **L'annulation** d'une requête dans Harlequin, ou `hsql --timeout`,
  l'interrompt sur l'hôte distant. Une requête qui attend un verrou tenu par
  une autre connexion n'est pas arrêtée par l'annulation, comme avec une base
  locale, car SQLite n'interrompt pas cette attente : si le verrou est encore
  tenu après `lock_timeout` secondes (5 par défaut), la requête échoue avec
  `database is locked` ; s'il se libère avant, la requête s'exécute, et
  **une écriture annulée pendant son attente est appliquée et validée**.
  Vérifiez les données après avoir annulé une écriture qui attendait, ou
  écrivez dans une transaction que vous pouvez annuler.
- **Les résultats** transitent par lots : les 256 premières lignes avec la
  réponse à la requête, puis 2000 lignes par aller-retour. La limite de
  résultats de Harlequin s'applique toujours. Les BLOB sont encodés en base64
  pendant le transfert, ce qui les alourdit d'un tiers.
- **Perte de connexion.** Si la connexion SSH tombe, la requête suivante
  échoue avec `the connection was lost`. Il n'y a pas de reconnexion
  automatique, car une reconnexion perdrait sans prévenir les tables
  temporaires et les transactions ouvertes : redémarrez la session. Les
  keepalives (`ServerAliveInterval=30`, `ServerAliveCountMax=3`) sont activés
  sauf si votre configuration SSH les définit, pour qu'une session inactive ne
  soit pas coupée sans avertissement.
- **Les résultats tronqués** par la limite de lignes de Harlequin gardent un
  verrou de lecture sur la base distante jusqu'à ce que Harlequin les
  abandonne, ce qu'il fait dès que les résultats sont affichés, comme avec une
  base locale. La libération se fait en arrière-plan, même si vous n'envoyez
  aucune autre requête.
- **Bruit du shell.** Si le shell distant affiche quelque chose au démarrage
  (une bannière dans `.bashrc`), ce texte est ignoré, et Harlequin indique
  combien de lignes ont été ignorées.

## 6. Utiliser `hsql`

`hsql` exécute du SQL sans l'interface, avec les mêmes adaptateurs et les mêmes
profils :

```bash
hsql -a sqlite-ssh db:/srv/app/app.db -c "select count(*) from orders"
hsql -a sqlite-ssh -r db:/srv/app/app.db -c "select * from orders" --csv -o orders.csv
hsql -P app-prod --catalog-search customer
hsql -a sqlite-ssh --timeout 30 db:/srv/app/app.db -f report.sql
```

## 7. Sécurité

Ce qui se passe sur l'hôte distant :

- `ssh` lance `exec python3 -I -c '<bootstrap>'` dans votre shell distant. Ce
  code d'amorçage (bootstrap) lit le code source de l'agent depuis le canal
  SSH et l'exécute. Rien n'est installé ni écrit, sauf la base de données
  elle-même quand vous y écrivez (ou quand vous la créez, avec le mode `rwc`).
- L'agent s'exécute avec les droits de votre utilisateur distant, et ne peut
  faire que ce que SQLite peut faire avec ces droits. Son code source est
  `src/harlequin_sqlite_ssh/_agent.py`.
- `-I` (mode isolé) empêche Python d'importer un module laissé dans le
  répertoire personnel distant, comme un `sqlite3.py` ou un `json.py` qu'on y
  aurait déposé.
- Les requêtes et les résultats transitent uniquement dans la connexion SSH.

Ce qui se passe sur votre machine :

- `ssh` s'exécute avec `BatchMode=yes`, `-T` (pas de terminal), `-a` (pas de
  transfert d'agent), `-x` (pas de transfert X11) et `ClearAllForwardings=yes`
  (pas de redirection de port issue de votre configuration SSH).
- Harlequin lit `harlequin.toml` dans le répertoire courant. Un répertoire que
  vous n'avez pas créé, comme un dépôt cloné, pourrait donc fournir un profil.
  C'est pourquoi tout ce qui aboutit sur la ligne de commande `ssh` est
  vérifié : seuls les mots-clés `ssh -o` listés plus haut sont acceptés, et
  aucun d'eux ne lance de commande (`ProxyCommand`, `LocalCommand`,
  `KnownHostsCommand`, `PKCS11Provider`… sont refusés) ; les valeurs, les
  hôtes et les utilisateurs ne peuvent contenir ni espace ni caractère
  spécial du shell, puisque `ssh` peut les insérer dans une commande ; enfin,
  `remote_python` doit être un simple nom ou chemin d'exécutable. Rien dans un
  profil ne peut affaiblir la vérification des clés d'hôte ni diriger `ssh`
  vers un socket local : les requêtes ne partent donc que vers un hôte dont
  vous avez déjà accepté la clé. Les options de votre propre `~/.ssh/config`
  ne sont jamais restreintes.
- Le script d'initialisation (`init_path`, `~/.sqliterc` par défaut) est lu
  sur votre machine et son contenu est envoyé à l'hôte distant, sous forme de
  SQL. Un profil peut désigner n'importe quel fichier comme script
  d'initialisation : ne vous connectez qu'à des hôtes de confiance.
- Ces contrôles sont une seconde ligne de défense, pas un bac à sable :
  Harlequin fait confiance aux profils qu'il trouve, et un profil peut déjà
  faire charger une extension native, c'est-à-dire du code, à l'adaptateur
  `sqlite` local. Traitez un `harlequin.toml` que vous n'avez pas écrit comme
  un script que vous vous apprêtez à exécuter.
- Rien de ce qu'envoie l'hôte distant n'est exécuté localement : les réponses
  sont en JSON, et les valeurs ne sont que des nombres, du texte, des octets et
  des dates.

Recommandations :

- Préférez `read_only = true` pour les bases de production.
- Préférez `mode = "rw"` à `rwc` quand vous écrivez, pour qu'une faute de
  frappe dans un chemin ne puisse pas créer une nouvelle base vide.
- Avant d'utiliser un profil provenant d'un répertoire que vous n'avez pas
  créé, lisez-le : `hsql --config show`.

## 8. Dépannage

Les erreurs sont affichées avec les dernières lignes que `ssh` a écrites sur
sa sortie d'erreur, qui indiquent généralement la cause.

| Message | Cause | Solution |
|---|---|---|
| `Permission denied (publickey...)` | Aucune clé utilisable sans invite | Voir [Authentification](#4-authentification) ; testez avec `ssh -o BatchMode=yes host true`. |
| `Host key verification failed.` | La clé de l'hôte n'est pas dans `known_hosts` | Connectez-vous une fois avec `ssh host`, ou réglez `StrictHostKeyChecking accept-new` pour cet hôte dans `~/.ssh/config`. |
| `ssh exited with status 127` | Le Python distant est introuvable | Indiquez son chemin dans `remote_python` (`ssh host command -v python3`). |
| `SyntaxError` dans les lignes de stderr | Le Python distant est antérieur à 3.8 | Faites pointer `remote_python` vers un Python plus récent. |
| `no answer from the agent after N seconds` | Un réseau ou un hôte de rebond lent, ou une invite interactive dans un fichier de démarrage du shell | Augmentez `remote_timeout` ; rendez les fichiers de démarrage du shell silencieux pour les sessions non interactives. |
| `the agent never answered`, précédé de lignes affichées | Un fichier de démarrage du shell affiche trop de texte | N'affichez les bannières que dans les shells interactifs (`[[ $- == *i* ]]` en bash). |
| `unable to open database file` | Mauvais chemin, répertoire ou droits manquants, ou `mode=rw` sur un fichier absent | Vérifiez le chemin sur l'hôte distant ; rappelez-vous que les chemins relatifs partent du répertoire personnel distant. |
| `attempt to write a readonly database` | `read_only` ou `mode=ro` | Comportement attendu ; retirez cette option pour écrire. |
| `the connection was lost` | La connexion SSH est tombée | Redémarrez la session ; définissez `ServerAliveInterval` si les sessions inactives sont coupées. |
| `Cannot open local and remote databases in the same session` | Chaînes de connexion mélangées | Une session par emplacement. |
| `SSH option X cannot be set by this adapter` | Un mot-clé hors de la liste autorisée | Définissez-le dans `~/.ssh/config` pour cet hôte. |

## 9. Limites

- Pas d'invite de mot de passe, de phrase secrète ni de code à usage unique :
  utilisez une clé, un agent ou une connexion `ControlMaster`.
- Un seul hôte par session, et pas de mélange de bases locales et distantes.
- L'hôte distant doit disposer d'un shell POSIX et de Python 3.8 ou ultérieur ;
  les serveurs Windows ne sont pas pris en charge comme hôtes distants.
- Pas de reconnexion automatique après une coupure de la connexion SSH.
- Les valeurs de `remote_ssh_option` ne peuvent pas contenir d'espace ;
  utilisez `~/.ssh/config`.
- La base distante n'est pas mise en cache : chaque requête et chaque
  rafraîchissement du catalogue fait un aller-retour. Sur une liaison lente,
  préférez des requêtes ciblées.

## 10. Fonctionnement

```text
 votre machine                              hôte distant
 ┌───────────────────────────────┐   ssh    ┌───────────────────────────┐
 │ Harlequin                     │◀────────▶│ python3 -I -c <bootstrap> │
 │  HarlequinSqliteConnection    │  JSON    │  agent (_agent.py)        │
 │   └─ RemoteConnection (proxy) │  lines   │   └─ sqlite3.Connection   │
 └───────────────────────────────┘          │        └─ app.db          │
                                            └───────────────────────────┘
```

1. `locations.py` lit les chaînes de connexion et choisit entre local et
   distant.
2. Pour une session locale, l'adaptateur `sqlite` de Harlequin fait tout.
3. Pour une session distante, `transport.py` demande à `ssh -G` si des
   keepalives sont configurés, puis lance `ssh` avec une commande distante qui
   démarre le Python distant sur un code d'amorçage d'une ligne. Ce code
   d'amorçage lit le code source de l'agent, encodé en base64, sur la première
   ligne de son entrée, puis l'exécute.
4. L'agent s'annonce en indiquant les versions du Python et du SQLite
   distants, puis répond aux demandes une par une : ouverture, attachement,
   exécution, récupération, validation… Un thread de lecture séparé traite
   immédiatement les interruptions : c'est ainsi que l'annulation arrête une
   instruction en cours.
5. `remote.py` fournit `RemoteConnection` et `RemoteCursor`, qui implémentent
   la partie de `sqlite3.Connection` et de `sqlite3.Cursor` qu'utilise
   Harlequin, et lèvent les mêmes exceptions `sqlite3`. Ils sont transmis à la
   classe `HarlequinSqliteConnection` de Harlequin lui-même : le catalogue, la
   recherche, les complétions, les modes de transaction et l'annulation sont
   donc assurés par le code de Harlequin, sans modification.
6. À la fin de la session, l'agent ferme la base et se termine ; si la
   connexion SSH est coupée, il se termine de lui-même quand son entrée se
   ferme.

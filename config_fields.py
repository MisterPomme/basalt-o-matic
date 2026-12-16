"""UI field definitions for the basalt config (all common options).

Each field : (JSON key, label, type, values, where, description).
Types :
  switch        -> checkbox (absent from JSON when unchecked, except required keys)
  combo         -> dropdown (editable for free-form values)
  int           -> spinbox
  float         -> double spinbox
  str           -> text line
  strlist       -> text line, comma-separated values -> JSON list
  intlist       -> same, integers
The "where" field indicates the target section : "server", "engine" or "entry"
(first models[] entry).
The "description" feeds the field tooltip (source : basalt project's
docs/configuration/).
"""
from __future__ import annotations

# (key, label, type, values, where, description)
SERVER_FIELDS = [
    ("host", "Host", "str", None, "server",
     "Adresse d'écoute du serveur. 0.0.0.0 expose le réseau - jamais sans api-key."),
    ("port", "Port", "int", None, "server",
     "Port TCP du serveur (défaut 8080 ; basalt utilise souvent 8081)."),
    ("allowed-host", "Hôtes autorisés (Host, virgules ; '*' = off)", "strlist", None, "server",
     "Noms d'hôte supplémentaires acceptés dans l'en-tête Host. '*' désactive la vérification."),
    ("cors-origin", "Origines CORS (virgules)", "strlist", None, "server",
     "Origines web autorisées à appeler /v1/* (ex. http://localhost:3000)."),
    ("image-url-host", "Hôtes d'images URL (virgules)", "strlist", None, "server",
     "Hôtes autorisés pour les images passées par URL http(s) depuis d'autres machines."),
    ("image-dir", "Dossiers d'images (virgules)", "strlist", None, "server",
     "Dossiers autorisés pour les fichiers image envoyés depuis d'autres machines."),
    ("image-remote-only", "Traiter les requêtes locales comme distantes", "switch", None, "server",
     "Applique les restrictions d'images (url-host, image-dir) aussi aux requêtes locales."),
    ("max-payload-mib", "Taille max requête (MiB)", "int", None, "server",
     "Corps de requête maximal autorisé ; au-delà, le serveur répond 413 (défaut 256)."),
    ("model-cache-mib", "Parkage RAM des modèles (MiB, 0 = off)", "int", None, "server",
     "Garde en RAM un modèle écarté par le routeur (au lieu de le recharger du SSD). "
     "Nécessite ≥ 2 modèles et Linux."),
    ("lazy", "Démarrage paresseux (lazy)", "switch", None, "server",
     "Démarre sans charger le modèle ; le charge à la première requête."),
    ("open", "Ouvrir la page web au démarrage", "switch", None, "server",
     "Ouvre automatiquement la page web du serveur quand il est prêt."),
    ("debug", "Debug (une ligne par requête)", "switch", None, "server",
     "Une ligne de log par requête, plus le texte brut du modèle."),
    ("request-lines", "Résumé par requête sur stdout", "switch", None, "server",
     "Affiche le résumé de chaque requête sur la sortie standard."),
    ("health-loading", "/health pendant chargement", "combo", ["200", "503"], "server",
     "Réponse de GET /health pendant qu'un modèle charge : 200 (défaut) ou 503 "
     "(utile derrière un proxy qui considère tout 200 comme prêt)."),
    ("totals-file", "Fichier totaux (none/off = désactivé)", "str", None, "server",
     "Fichier gardant les compteurs de requêtes/tokens entre les redémarrages. "
     "'none' ou 'off' : non conservé."),
    ("cost-in", "Coût entrée (USD/M tokens)", "float", None, "server",
     "Prix d'un million de tokens d'entrée, pour le montant en dollars des totaux."),
    ("cost-out", "Coût sortie (USD/M tokens)", "float", None, "server",
     "Prix d'un million de tokens de sortie, pour le montant en dollars des totaux."),
]

ENGINE_FIELDS = [
    # --- context & KV
    ("max-context", "Contexte max (tokens)", "int", None, "engine",
     "Plus long contexte autorisé ; chaque slot l'atteint. Le KV cache grandit avec. "
     "Défaut moteur : 8192."),
    ("kv", "KV cache", "combo",
     ["fp16", "int8", "nvfp4", "q4_0", "k8v4", "k8v5", "fp8"], "engine",
     "Stockage du KV cache. fp16 = précision pleine ; int8 divise la VRAM par 2 "
     "(recommandé Qwen4) ; nvfp4/q4_0/k8v4/k8v5 : 4-8 bits compressés ; "
     "fp8 : DeepSeek/ERNIE/Hy4. Chaque modèle refuse les valeurs des autres."),
    ("kv-resident", "KV résident en VRAM (cellules, 0 = off)", "int", None, "engine",
     "Garde N cellules de KV en VRAM, le reste en RAM pinned. Flash-Next, Qwen4, "
     "Qwen3.8-27B. Attention : décode plus lent avec Qwen3.8-27B."),
    ("rope-scaling", "RoPE scaling", "combo", ["none", "linear", "yarn"], "engine",
     "Étend le contexte au-delà de la longueur entraînée. Flash-Next et Qwen3.8-27B. "
     "Change la rotation de chaque position - précision affectée."),
    ("rope-scale", "RoPE scale", "float", None, "engine",
     "Facteur pour linear/yarn. Flash-Next et Qwen3.8-27B."),
    # --- GPUs
    ("gpu", "GPU (ex. '0', '0,1', 'all')", "str", None, "entry",
     "Cartes utilisées, numérotées comme nvidia-smi. La première est la carte principale. "
     "'all' = toutes les cartes visibles."),
    ("gpu-mode", "Mode GPU", "combo", ["", "peer", "split", "tensor", "pool"], "entry",
     "Rôle des cartes ensemble : peer (une carte expert tier), split (coupure de "
     "couches), tensor, pool. Obligatoire si gpu nomme ≥ 2 cartes."),
    ("gpu-share", "Parts GPU (ex. '3,1')", "str", None, "entry",
     "Parts relatives par carte, dans l'ordre de gpu. Une valeur positive par carte."),
    ("peer-reserve-mib", "Réserve VRAM peer (MiB)", "int", None, "engine",
     "VRAM gardée libre sur la seconde carte après ses experts. Augmenter si le "
     "démarrage dit que les buffers peer ne rentrent pas (défaut 600)."),
    # --- experts memory
    ("resident-experts", "Experts résidents en RAM", "switch", None, "engine",
     "Garde en RAM page-locked les experts que le GPU ne tient pas (Flash-Next). "
     "Repli sur mapping fichier si la RAM manque."),
    ("resident-budget-gib", "Budget experts RAM (GiB)", "int", None, "engine",
     "Au plus N GiB d'experts en RAM, les plus chauds d'abord. Auto si absent."),
    ("vram-reserve-mib", "Réserve VRAM (MiB)", "int", None, "engine",
     "VRAM gardée libre sur la carte principale pour graphes, scratch et tête. "
     "Défaut propre à chaque modèle (700 Flash-Next, 1 Go Gemma/Inkling…)."),
    ("ram-reserve-mib", "Réserve RAM (MiB)", "int", None, "engine",
     "RAM laissée libre au reste du système ; les tiers d'experts prennent ce qui "
     "dépasse (défaut 2048). 0 = rien gardé, garde désactivée."),
    ("expert-cache", "Experts en VRAM ('auto' ou nombre)", "str", None, "engine",
     "Blobs d'experts gardés en VRAM. 'auto' prend ce qui rentre après poids, "
     "session et réserve. Un nombre exact est honoré ou le départ est refusé."),
    # --- n-gram table
    ("ple-io", "Lecture table n-gram", "combo", ["direct", "ram"], "engine",
     "Qwen4-35B-A3B, DeepSeek, Hy4-flash. direct : lecture SSD 4 Ko (pas de RAM) ; "
     "ram : table entière lockée en RAM (plus rapide, prend de la RAM). "
     "Disque rotatif : ram obligatoire."),
    ("ple-row-cache", "Cache lignes n-gram (0 = off)", "int", None, "engine",
     "Cache borné des lignes n-gram récupérées, 90 octets chacune (Qwen4-35B-A3B)."),
    ("ple-inflight", "Lectures SSD en vol", "int", None, "engine",
     "Lectures SSD simultanées de la table n-gram avec ple-io direct (Qwen4)."),
    # --- draft / spec
    ("spec", "Fenêtres de vérification (0 = off)", "int", None, "engine",
     "Fenêtres de vérification de au plus N tokens (speculative decoding). "
     "0 ou 1 désactive. Défauts : 8 MTP, 6 DSpark/DFly2, 16 Qwen3.8-27B."),
    ("drafter", "Drafter", "combo", ["", "dflash2", "mtp"], "engine",
     "Pour un pack avec les deux (Qwen4-35B-A3B) : quel drafter écrit. "
     "dflash2 ne tourne pas avec un split de couches."),
    ("draft-experts", "Experts par étage drafter (0 = tous)", "int", None, "engine",
     "Experts gardés par chaque étage du drafter (DeepSeek uniquement). 0 = tous (128)."),
    ("suffix-draft", "Suffix draft (tokens, 0 = off)", "int", None, "engine",
     "Prompt lookup : remplit une fenêtre depuis une répétition antérieure ≥ N tokens "
     "(Flash-Next, Qwen3.8-27B). Prend de la RAM hôte."),
    # --- adaptive
    ("adapt-every", "Round adaptatif toutes N fenêtres (0 = off)", "int", None, "engine",
     "Flash-Next uniquement. Un round adaptatif (échange d'experts VRAM↔RAM) toutes "
     "N fenêtres. Défaut : 1 sur un serveur, 4 en split."),
    ("adapt-swaps", "Experts échangés par round (0 = off)", "int", None, "engine",
     "Flash-Next. Maximum d'experts qu'un round échange vers le GPU principal "
     "(défaut 96). Rounds plus grands : rattrapage plus rapide, plus d'octets."),
    ("adapt-decay", "Décroissance routage", "float", None, "engine",
     "Flash-Next. Facteur appliqué aux comptages de routage après chaque round. "
     "Plus bas suit les changements de sujet plus vite (défaut 0.85)."),
    # --- slots / session
    ("max-running", "Req. simultanées (slots)", "int", None, "entry",
     "Nombre maximum de requêtes simultanées (comme max_num_seqs de vLLM). "
     "Plus de slots réservent plus de mémoire. GLM/ERNIE : un seul slot."),
    ("kv-pool", "Pool KV partagé", "switch", None, "entry",
     "Tous les slots puisent dans un pool KV unique (défaut on). Off : chaque slot "
     "garde son propre KV pour tout le contexte (demande max-running ≥ 2)."),
    ("idle-sleep", "Sommeil après inactivité (s, 0 = off)", "int", None, "entry",
     "Sommeil après N secondes d'inactivité : VRAM libérée, RAM gardée, réveil en "
     "quelques secondes. Linux uniquement."),
    ("idle-unload", "Décharge après inactivité (s, 0 = off)", "int", None, "entry",
     "Décharge le modèle après N secondes d'inactivité ; libère la VRAM pour "
     "d'autres programmes."),
    ("min-free-vram-mib", "VRAM libre min. pour charger (MiB)", "int", None, "entry",
     "Ne charge un modèle déchargé que si au moins N MiB de VRAM sont libres ; "
     "sinon 503."),
    ("fit-max-tokens", "Plafonner max_tokens au contexte restant", "switch", None, "entry",
     "Plafonne max_tokens au contexte restant au lieu de répondre 400."),
    ("grammar", "Grammaire JSON/outils dans le moteur", "switch", None, "entry",
     "Contraint les appels d'outils et formats JSON (json_object, json_schema) à "
     "leur schéma dans le moteur. Sans, d'autres formats JSON sont refusés (400)."),
    # --- vision
    ("vision", "Vision", "combo", ["off", "dynamic", "cpu", "0", "1"], "entry",
     "Entrée image. off/dynamic/cpu ou un numéro de GPU (sidecar sur cette carte). "
     "cpu est lent. Nécessite un modèle avec projecteur vision."),
    ("video-max-tokens", "Tokens max par vidéo", "int", None, "entry",
     "Tokens d'image maximum qu'une vidéo prend au total sur toutes ses frames "
     "(64 à 262144). Nécessite vision et FFmpeg 6-9."),
    # --- conversation cache
    ("prompt-cache", "Checkpoints de conversation", "int", None, "engine",
     "Checkpoints de conversation gardés (~118 Mo de RAM chacun sur Flash-Next). "
     "0 relit tout le prompt depuis le début."),
    ("conversation-cache-mib", "Cache conversations RAM (MiB, 0 = off)", "int", None, "engine",
     "Budget RAM pour les conversations parquées, hors celles des slots idle."),
    ("conversation-cache-disk-mib", "Cache conversations disque (MiB, 0 = off)", "int", None, "engine",
     "Budget disque pour les conversations parquées (au-delà de la RAM)."),
    # --- misc
    ("stall-seconds", "Stall (s, 0 = jamais)", "int", None, "engine",
     "Tue le moteur si le battement d'une requête s'arrête N secondes (le serveur "
     "le relance). Défaut 60 ; à Augmenter si les couches prompt lisent des experts "
     "depuis le SSD."),
    ("script-filter", "Filtre script", "combo", ["off", "auto", "ban-cjk"], "engine",
     "Supprime les fuites de script interlangues (CJK, cyrillique, etc.) en sortie. "
     "auto : pénalité adaptative ; ban-cjk : ban strict CJK/Hangul."),
    ("reasoning-effort", "Effort de raisonnement", "combo",
     ["", "none", "low", "medium", "high", "xhigh", "max"], "entry",
     "Effort de raisonnement pour les requêtes qui n'en nomment aucun "
     "(modèles à thinking)."),
    ("reasoning-budget-tokens", "Budget tokens de raisonnement", "int", None, "entry",
     "Budget de tokens de réflexion pour les requêtes qui n'en nomment aucun."),
    # --- sampling defaults
    ("temperature", "Température (défaut)", "float", None, "entry",
     "Température par défaut pour une requête qui omet le champ."),
    ("top-p", "Top-p (défaut)", "float", None, "entry",
     "Top-p (nucleus sampling) par défaut."),
    ("top-k", "Top-k (défaut)", "int", None, "entry",
     "Top-k par défaut."),
    ("min-p", "Min-p (défaut)", "float", None, "entry",
     "Min-p par défaut."),
    ("seed", "Seed (défaut)", "int", None, "entry",
     "Graine par défaut pour un échantillonnage reproductible."),
]

ALL_FIELDS = SERVER_FIELDS + ENGINE_FIELDS


def default_for(key: str):
    """Default (Python) value when absent from the config."""
    for f in ALL_FIELDS:
        if f[0] == key:
            t = f[2]
            if t == "switch":
                return False
            if t == "int":
                return 0
            if t == "float":
                return 0.0
            if t in ("strlist", "intlist"):
                return []
            if t == "combo":
                return f[3][0] if f[3] else ""
            return ""
    return None
# ai-detect

Détection et labeling des **modèles d'IA** et des **capacités de développement d'IA** dans
Artifactory, en complément de JFrog Xray et de Sonatype Nexus IQ / Repository Firewall.

| Exigence | Ce qui est fait | Où |
|---|---|---|
| **2.1 a (i)** nouvelles URL demandées | `ai-detect check-url` classe l'URL *avant* la création du remote ; filet de sécurité horaire (`scan --mode new`) pour les remotes créés hors circuit ou dont l'URL change | `check:url`, `scan` (new) |
| **2.1 a (ii)** proxys existants | URL + type de chaque remote classés, **et** contenu du cache scanné (ce qui a réellement été tiré par le proxy) | `scan` (full / incremental) |
| **2.1 b (i)** nouveaux dépôts locaux | scan complet dès l'apparition, indexation Xray activée automatiquement | `scan` (new) + `--ensure-xray-index` |
| **2.1 b (ii)** dépôts locaux existants | paquets IA stockés, fichiers de modèles (y compris dans les archives), dépendances transitives via Xray | `scan` (full / incremental) |
| **2.2** labeling | 2 axes : `genai` / `traditional` (+ `mixed`, `undetermined`) × `pretrained-model` / `dev-capability` ; propriétés Artifactory + labels Nexus IQ + rapports | `labeler.py`, `iq.py` |

Rien n'est écrit sans `--apply` : par défaut l'outil produit seulement les rapports.

---

## 1. Taxonomie des labels (2.2)

| Axe | Valeurs | Règle de décision |
|---|---|---|
| `ai.type` | `genai` | le modèle ou la brique **génère** du contenu (texte, image, son, code) : LLM, diffusion, TTS, SDK de LLM, orchestration d'agents, RAG |
| | `traditional` | **prédit ou discrimine** : classification, régression, détection, embeddings, ML classique (scikit-learn, XGBoost…) |
| | `mixed` | sert aux deux : PyTorch, TensorFlow, ONNX Runtime, hub Hugging Face, MLOps |
| | `undetermined` | IA certaine mais type non déductible (ex. `.safetensors` sans métadonnées) → revue |
| `ai.asset` | `pretrained-model` | poids déjà entraînés, **ou accès** à un modèle entraîné (hub de modèles, API d'inférence hébergée) |
| | `dev-capability` | de quoi **construire** de l'IA : frameworks, SDK, orchestration, runtimes d'inférence, bases vectorielles, MLOps |
| `ai.access` | `artifact`, `dependency`, `model-hub`, `hosted-api`, `package-source` | comment l'IA entre dans le SI |

**Label composite** (poussé vers Nexus IQ, utilisable en politique) : `ai-<type>-<model|capability>`,
soit 8 valeurs fixes + `ai-review` pour les signaux faibles :

```
ai-genai-model          ai-genai-capability
ai-traditional-model    ai-traditional-capability
ai-mixed-model          ai-mixed-capability
ai-undetermined-model   ai-undetermined-capability      ai-review
```

Exemples : `api.openai.com` → `ai-genai-model` (accès à un modèle pré-entraîné via API) ;
`langchain` → `ai-genai-capability` ; `scikit-learn` → `ai-traditional-capability` ;
`torch` → `ai-mixed-capability` ; un dossier avec `config.json` `LlamaForCausalLM` +
`.safetensors` → `ai-genai-model` ; un `model.pkl` à côté d'un `MLmodel` sklearn →
`ai-traditional-model`.

### Comment le type d'un modèle est déterminé

Par ordre de priorité, dans le dossier du modèle (fichiers < 2 Mo lus via l'API) :
1. métadonnées : `generation_config.json` / `model_index.json` (génératif), `config.json`
   (`architectures`, `model_type`, `_class_name` Diffusers), `adapter_config.json` (PEFT
   `task_type`), `README.md` (carte de modèle Hugging Face, `pipeline_tag`), `MLmodel`
   (MLflow, `flavors`) → confiance **high** ;
2. format intrinsèque : `.gguf` / `.llamafile` → génératif, `.pmml` / `.cbm` → traditionnel ;
3. indices dans le nom (`llama`, `qwen`, `sdxl`… / `bert`, `yolo`, `xgboost`…) → **medium** ;
4. sinon `undetermined` → `ai-undetermined-model`, revue.

Les formats ambigus (`.bin`, `.h5`, `.pb`, `.pkl`, `.joblib`) ne sont retenus que corroborés
(mot-clé dans le chemin ou métadonnées dans le dossier), pour limiter les faux positifs.

---

## 2. Où vivent les labels

**Propriétés Artifactory** sur chaque artefact concerné (interrogeables en AQL, utilisables
dans les filtres de watches Xray, visibles dans l'UI) :

| Propriété | Exemple |
|---|---|
| `ai.detected` | `true` |
| `ai.label` | `ai-genai-capability,ai-traditional-capability` |
| `ai.type` / `ai.asset` / `ai.access` / `ai.subtype` | `mixed` / `dev-capability` / `dependency` / `agent-framework,classical-ml` |
| `ai.confidence` / `ai.review` | `high` / `no` |
| `ai.rule` / `ai.components` | `pkg.pypi.genai-orchestration` / `langchain-core:0.3.1,scikit-learn:1.5.0` |
| `ai.detect.version` / `ai.detect.date` | traçabilité |

**Synthèse par dépôt** sur la racine (racine du cache pour un remote) : `ai.repo.status`
(`ai-detected` / `review` / `no-ai`), `ai.repo.labels`, `ai.repo.type`, `ai.repo.assets`,
`ai.repo.artifacts`, `ai.repo.endpoint` et `ai.repo.endpoint.labels` (classification de l'URL).
Un dépôt sans IA est marqué `no-ai` : c'est la preuve qu'il a été évalué.

**Nexus IQ** (`--iq`) : les 8 + 1 labels sont créés au niveau de l'organisation `IQ_ORG_ID`
puis assignés aux composants par SHA-1 (API *Component Labels* v2). Ils deviennent des
conditions de politique IQ (« Label is ai-genai-model »).

**Rapports** (`ai-report/`, publiés aussi dans `ai-governance-local/ai-detect/reports/`) :
`ai-inventory.json` (complet), `ai-findings.csv` (un signal par ligne, pour Excel),
`ai-summary.md` (tableau par dépôt + **nouveaux dépôts avec de l'IA** à valider).

Le labeling est **idempotent** : un artefact déjà correctement labellisé n'est pas réécrit ;
en mode `full`, les labels devenus faux (règle retirée, faux positif corrigé) sont supprimés.

---

## 3. Articulation avec JFrog Xray, Nexus IQ et Firewall

| Outil | Ce qu'il fait déjà | Ce qu'ai-detect ajoute |
|---|---|---|
| **Sonatype Repository Firewall** (plugin Artifactory) | inspecte les composants entrant par les remotes protégés, y compris les modèles Hugging Face, et met en quarantaine les malveillants / hors politique | la décision **en amont** sur l'URL du proxy (2.1 a i) ; les labels IA comme critère de politique |
| **Sonatype Lifecycle (IQ)** | détection et catégorisation des composants IA/ML dans les évaluations d'applications, risques sécurité et licence des modèles HF | une taxonomie **genai / traditional × modèle / capacité** imposée par l'exigence 2.2, appliquée aussi aux dépôts locaux et aux URL |
| **JFrog Xray** | graphe de composants (directs + transitifs) des artefacts indexés | ai-detect s'en sert pour les dépendances (2.1 b) et active l'indexation des nouveaux dépôts |
| **JFrog Shadow AI** (abonnement AI Catalog) | inventaire des **paquets de modèles** détectés par Xray, gestion dans l'UI | si vous avez l'abonnement : à utiliser en recoupement ; il ne couvre ni les capacités de développement, ni les URL, ni la distinction genai/traditional |

Principe : **ne pas dupliquer** la sécurité des modèles (malware, CVE, licences), qui reste à
Firewall / IQ / Xray. ai-detect fait l'**inventaire et la classification**, et pousse ses
labels là où les politiques s'appliquent.

---

## 4. Mise en route

### Prérequis

| Élément | Détail |
|---|---|
| Jeton JFrog (`JF_ACCESS_TOKEN`) | lecture sur tous les dépôts (y compris caches), permission **Annotate** pour poser les propriétés, accès Xray en lecture aux composants ; l'option `--ensure-xray-index` demande un compte admin Xray |
| Dépôt `ai-governance-local` | generic, **non indexé** par Xray : état (`ai-detect/state.json`) et rapports |
| Nexus IQ (optionnel) | `IQ_URL`, `IQ_USER`, `IQ_TOKEN`, `IQ_ORG_ID` (organisation racine ou celle des applications concernées) ; un utilisateur autorisé à gérer les labels de composants |

### Déroulé conseillé

1. **Simulation complète** : *Run pipeline* avec `AI_SCAN_MODE=full` (`AI_APPLY=false`).
   Relire `ai-summary.md` et `ai-findings.csv` avec la gouvernance IA ; ajuster
   `rules/ai-rules.yaml` (faux positifs / négatifs).
2. **Passage en écriture** : `AI_APPLY=true`, puis relancer **un `full`** (en simulation,
   l'état est mémorisé : seul un `full` labellise l'existant).
3. **Planifications** : `new` toutes les heures, `incremental` la nuit, `full` le week-end.
4. **Nexus IQ** : `AI_IQ=true`, puis créer les politiques IQ sur les labels (§5).

En local :

```sh
pip install -e ".[dev]"
ai-detect check-url https://api.openai.com/v1            # exit 10, ai-genai-model
JF_URL=https://artifactory.example.com JF_ACCESS_TOKEN=... \
  ai-detect scan --mode full --repos pypi-remote,ml-local --out /tmp/ai-report
```

### Demande de nouveau proxy (2.1 a i)

Le job `check:url` (variable `REQUESTED_URL`, et `REQUESTED_PACKAGE_TYPE` si connu) rend :

| Code | Statut | Suite |
|---|---|---|
| 0 | `not-ai` | circuit standard. Pour un registre généraliste (pypi.org…), le contenu reste couvert par Firewall et par le scan du cache |
| 10 | `ai` | **validation gouvernance IA** avant création ; le label proposé est dans `url-verdict.json` |
| 20 | `review` | URL inconnue avec des mots-clés IA (`llm-gateway…`, `.ai`…) : revue manuelle |

Si vos remotes sont gérés en code (Terraform, configuration YAML), branchez le même appel sur
les merge requests qui ajoutent ou modifient une `url`.

---

## 5. Exploiter les labels

**AQL** : tous les modèles génératifs pré-entraînés stockés

```
items.find({"@ai.asset":"pretrained-model","@ai.type":"genai"}).include("repo","path","name","property.*")
```

**Watch Xray dédiée aux modèles** : filtre de type `property` sur `ai.asset=pretrained-model`,
associée à une politique de licence / risque opérationnel. Exemple (`POST /xray/api/v2/watches`,
syntaxe des filtres à valider sur votre version d'Xray) :

```json
{
  "general_data": {"name": "ai-pretrained-models", "active": true},
  "project_resources": {"resources": [
    {"type": "repository", "name": "ml-local",
     "filters": [{"type": "property", "value": {"key": "ai.asset", "value": "pretrained-model"}}]}
  ]},
  "assigned_policies": [{"name": "ai-models-governance", "type": "license"}]
}
```

**Nexus IQ** : politique « AI generative usage » avec la condition *Label is* `ai-genai-model`
ou `ai-genai-capability`, action *Warn* au stade Build, pour rendre visible l'usage d'IA
générative dans les rapports Lifecycle.

---

## 6. Maintenir le référentiel

Tout est dans `rules/ai-rules.yaml` : URL (`urls`, `neutral_hosts`, `url_keywords`), paquets
par écosystème (`packages` : pypi, npm, maven, go, nuget, docker ; conda et gradle par alias),
formats et métadonnées de modèles. Un nom exact l'emporte sur un motif ; un hôte exact sur un
hôte générique. `ai-detect rules-check` et `pytest` tournent à chaque MR.

---

## 7. Limites connues et points à valider sur votre instance

- **Modèles dans les images Docker** : les couches ne sont pas inventoriées fichier par
  fichier ; on détecte les images IA connues et leurs paquets IA (via Xray), pas un `.gguf`
  copié dans une couche. Shadow AI (si abonnement) ou Firewall couvrent ce cas.
- **Archives** : la recherche de modèles dans les zip/tar/jar repose sur l'indexation des
  archives par Artifactory (domaine AQL `archive.entry`), qui ne couvre pas tous les types ni
  toutes les tailles. En cas d'erreur, l'étape est ignorée sans bloquer le scan.
- **Remotes** : les propriétés vont sur le cache `<remote>-cache` (suffixe configurable dans
  `JFrogClient`). Un remote jamais utilisé n'a pas de cache : seule l'URL est classée, et la
  synthèse est dans les rapports et l'état.
- **Gros dépôts** : `--max-xray` (500 par défaut) borne les appels Xray par passage ; les
  suivants sont traités aux passages incrémentaux. `--max-items` borne l'inventaire.
- **Nexus IQ** : l'assignation par SHA-1 n'aboutit que pour les composants connus d'IQ (les
  composants tiers, pas vos binaires internes) ; les échecs sont listés dans le rapport.
  Vérifier aussi que vos politiques **Firewall** (stade Proxy) prennent bien en compte les
  labels posés au niveau organisation.
- **API d'IA appelées depuis le code** (sans passer par un proxy) : hors périmètre ici ; les
  SDK correspondants sont détectés comme capacités `genai`, ce qui signale l'usage.
- **JFrog Catalog / Curation** : les labels Catalog (GraphQL) seraient le pendant JFrog des
  labels IQ pour des politiques Curation ; non branché tant que la mutation n'est pas validée
  sur votre version.

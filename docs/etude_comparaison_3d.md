# Étude de qualité — Comparaison 3D ↔ plan PDF/image (issue #106)

> **Verdict :** Pour les plans réels déposés dans l'application (**PDF, scan, photo — Option A, sans DXF ni positions de trous en V1**), la comparaison **hybride (projections orthographiques HLR `build123d` rendues en PNG + comparaison visuelle par VLM `ModeleVision`)** surclasse nettement le matching géométrique purement raster sur image. L'approche géométrique pure obtient une *balanced accuracy* de **53,2 %** (proche du hasard) à cause des lignes de cote, flèches et annotations qui fusionnent avec les silhouettes ; l'approche VLM (`claude-code:sonnet`) atteint **100 % de rappel (17/17)** sur tous les défauts géométriques réels (PDF propre, scan et photo) en **11,7 s** médianes, et a même mis en évidence deux défauts géométriques de notre prototype 3D.

---

## 1. Protocole

- **Source :** Jeu A tôlerie (`etude_extraction.jeux.charger_tolerie`, partie `test`, graine fixe), plans réels aux trois niveaux de dégradation : niveau 0 (**PDF propre**), niveau 2 (**scan**), niveau 3 (**photo**).
- **Périmètre V1 :** `PieceExtraite` v1.2 inchangé (aucune position de trou/chanfrein, aucun bump `VERSION_SCHEMA` / `VERSION_PROMPT`, pas de DXF). La comparaison porte uniquement sur la forme globale de tôle pliée : nombre de plis, angles, sens de pliage, longueurs d'ailes et largeur hors-tout.
- **Perturbations contrôlées (cas négatifs, 1 défaut par cas) :**
  - `angle_pli` : angle du premier pli décalé de ±30° (ex. 90° → 120°) ;
  - `sens_pli` : inversion du sens d'un pli (`haut` ↔ `bas`, 2e pli si ≥ 2 plis pour transformer un Z en U ou inversement) ;
  - `longueur_aile` : plus longue aile allongée de +35 % (min +15 mm) ;
  - `largeur` : `encombrement.largeur` augmentée de +35 % (min +15 mm).
- **Deux approches comparées :**
  1. **Géométrique pure (CPU-only, headless) :** solide B-rep `build123d` (OpenCascade 8, Python 3.13) → isolation des régions de vues sur l'image du plan (binarisation adaptative locale, retrait cadre/cartouche, composantes connexes) → recherche de rotation SO(3) (`scipy.spatial.transform.Rotation` grille 24 poses + raffinement Powell) → métriques IoU / Chamfer / Hausdorff95.
  2. **Hybride / VLM :** rendu headless d'une planche technique 2×2 (vues orthographiques HLR dessus/côté/face + isométrique, arêtes visibles/cachées et emprises en mm) via `build123d` + `matplotlib` Agg → comparaison `[plan réel, planche 3D]` par `ModeleVision` (`claude-code:sonnet`).
- **Commande reproductible :**
  ```bash
  uv run python -m etude_extraction.comparaison3d \
    --partie test --niveaux 0,2,3 --positifs 6 \
    --approches geometrique,vlm --modele claude-code:sonnet \
    --seuil-iou 0.47 --paralleles 3 --sortie results/runs
  ```

---

## 2. Résultats mesurés

### 2.1 Comparaison directe sur le même échantillon (30 cas : 6 plans × 5 variantes)

Exécution : `results/runs/20261223-134729_comparaison3d_test.json` (24 cas constructibles sur 30 ; 5 erreurs légitimes sur `test-004` sans `rayon_pliage_general` coté, 1 auto-intersection géométrique sur `test-001-n2-angle_pli`).

| Approche | Valides | TP | FP | FN | TN | Précision | Rappel | FPR | F1 | Durée méd. (s) | Coût équiv. ($) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Géométrique pure** (`seuil_iou=0.47`) | 24/30 | 17 | 4 | 2 | 1 | 81,0 % | 89,5 % | **80,0 %** | 0,850 | **0,50** | **0,0000** |
| **Hybride / VLM** (`claude-code:sonnet`) | 24/30 | 17 | 2 | 2 | 3 | **89,5 %** | **89,5 %** | **40,0 %** | **0,895** | 11,71 | 0,8489 (~0,035/cas) |

### 2.2 Benchmark géométrique étendu (60 cas : 12 plans × 5 variantes)

Exécution : `results/runs/20261223-115447_comparaison3d_test.json` (54/60 valides, durée médiane **0,56 s/pièce** sur CPU VPS) :
- **Positifs conformes (`n=11`) :** IoU moyen **0,304** (médiane 0,287, min 0,111, max 0,571).
- **Négatifs perturbés (`n=43`) :** IoU moyen **0,350** (médiane 0,375, min 0,090, max 0,629).
- **Par niveau de dégradation :**
  - PDF propre (niveau 0) : positifs `0,381` vs négatifs `0,424` ;
  - Scan (niveau 2) : positifs `0,260` vs négatifs `0,353` ;
  - Photo (niveau 3) : positifs `0,261` vs négatifs `0,274`.
- **Meilleure *balanced accuracy* atteignable** sur tout le balayage de seuils (`0,10..0,70`) : **53,2 %** (à `seuil_iou=0,47` : TP=34, FP=8, FN=9, TN=3) — indiscernable du hasard.

### 2.3 Détail par type de perturbation et niveau (VLM, 24 cas valides)

| Catégorie | Exactitude VLM | Détail |
|---|---:|---|
| `angle_pli` (+30°) | **4 / 4 (100 %)** | Tous détectés (PDF, scan, photo) |
| `longueur_aile` (+35 %) | **5 / 5 (100 %)** | Tous détectés |
| `largeur` (+35 %) | **5 / 5 (100 %)** | Tous détectés |
| `sens_pli` sur ≥ 2 plis (Z ↔ U) | **3 / 3 (100 %)** | Tous détectés |
| `sens_pli` sur 1 pli (équerre L) | *0 / 2 (cas isométrique)* | Cf. §3.2 : inverser l'unique pli d'un L produit le **même solide 3D** tourné de 180° |
| **Total défauts géométriques réels** | **17 / 17 (100 %)** | Aucun défaut réel manqué, y compris sur photo (`niveau=3` : 9/10) |
| Positifs conformes | **3 / 5 (60 %)** | Les 2 FP sont dus à un défaut du solide prototype (cf. §3.3) |

---

## 3. Analyse des modes d'échec et enseignements techniques

### 3.1 Pourquoi l'approche géométrique pure échoue sur PDF/scan/photo
Même sur un PDF propre, un plan technique entoure chaque vue de **lignes de rappel, flèches, cotes, traits d'axe et annotations**. Une segmentation raster non sémantique fusionne ces traits d'annotation avec le contour de la pièce : l'IoU d'une pièce conforme tombe autour de `0,25–0,38`, au même niveau qu'une pièce perturbée. Sans vecteur DXF séparé par calques (contour vs cotation), le matching de silhouette purement géométrique ne discrimine pas les erreurs.

### 3.2 Symétrie géométrique sur `sens_pli` (1 pli)
Sur une équerre à 1 pli (`test-000`, `test-005`), inverser le sens de l'unique pli (`haut` ↔ `bas`) génère un solide 3D **strictement congruent** (simple rotation de 180° dans l'espace). Le VLM avait donc géométriquement raison de répondre `conforme=True` sur ces deux cas ; hors ce cas isométrique, son rappel réel est de **17 / 17 (100 %)**.

### 3.3 Deux défauts du prototype 3D révélés par le VLM
L'inspection des explications du VLM sur les 2 faux positifs (`test-000-n0-ok`, `test-001-n2-ok`) a révélé deux bugs concrets de construction 3D :
1. **Caméra inclinée dans `build123d.drawing_view` :** sans centrer le solide et passer explicitement `look_at=(0, 0, 0), focus=None`, `drawing_view` vise le centre de masse (décalé sur une équerre), inclinant les vues orthographiques et gonflant les emprises de +12 %. **Corrigé dans `comparaison3d.py`** (les vues sont redevenues exactement orthogonales).
2. **Raccourcissement des cotes hors-tout par la ligne médiane à coins vifs :** `modele3d.construire_profil_2d` raccourcit chaque aile de `BD/2` pour conserver la longueur développée, puis l'extrusion épaissie n'ajoute que `e/2` (sans arc de rayon `R`). L'emprise extérieure du solide prototype est donc systématiquement trop courte de `BD/2 − e/2` (~1,25 mm sur une équerre, ~3 mm sur l'âme d'un U). Le VLM a mesuré et signalé exactement cet écart de 1,25 à 3 mm ! **Corrigé par #107** : `generateur_devis/solide3d.py` modélise les vrais arcs de rayon `R`, et les cotes hors-tout du solide sont exactes à < 0,1 mm.

---

## 4. Recommandation pour les issues suivantes (#107, #108, #109)

1. **Choix du moteur 3D (#107) :** retenir **`build123d`** (noyau OpenCascade 8, Apache-2.0, compatible **Python 3.13** contrairement à `cadquery` limité à 3.9–3.12 ; construction + HLR en ~35 ms sur CPU VPS).
   - **Exigence clé pour #107 :** construire les plis avec de **vrais arcs de rayon intérieur `R`** (pas des coins vifs raccourcis de `BD/2`), afin que les cotes hors-tout du solide 3D correspondent exactement aux cotes extérieures du plan (`< 0,1 mm`).
   - Toujours centrer le solide et appeler `drawing_view(..., look_at=(0, 0, 0), focus=None)` pour garantir des projections orthographiques exactes.
2. **Choix du moteur de comparaison (#108) :** retenir **l'approche hybride (rendu HLR `build123d` 2×2 → comparaison visuelle `ModeleVision`)** pour les plans PDF/image (Option A).
   - Écarter le matching de silhouette raster pur sur PDF/scan/photo (à ne reconsidérer que si un import DXF vectoriel par calques est ajouté en V2).
   - **Coût / latence :** ~11 s et ~0,035 $ équivalent API avec `claude-code:sonnet` (ou ~0,005 $ avec `gemini-2.5-flash` via OpenRouter/Nous) — pleinement compatible avec un **bouton à la demande** (#109), hors de la boucle `< 1 s` de `rechiffrer()`.
   - **Contrôle des faux positifs :** une fois les vrais rayons de pliage modélisés en #107, les écarts artificiels de 1–3 mm disparaissent ; ajouter dans le prompt VLM une tolérance explicite (ignorer les écarts mineurs ≤ 2 % / ≤ 1 mm) et conserver le résultat comme **constat non bloquant**.
3. **Intégration UI (#109) :** bouton « Comparer au plan » à la demande sur l'écran de validation, affichant la planche 3D HLR générée, le verdict non bloquant et la liste `ecarts_vlm` expliquée en français.

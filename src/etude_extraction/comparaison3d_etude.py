"""Orchestration et CLI de l'étude de qualité 3D ↔ plan (issue #106).

Usage :
    uv run python -m etude_extraction.comparaison3d \
        --partie test --niveaux 0,2,3 --positifs 12 \
        --approches geometrique,vlm --modele openrouter:google/gemini-2.5-flash \
        --seuil-iou 0.75 --sortie results/runs/
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from etude_extraction.comparaison3d import (
    ComparaisonResultat,
    TypePerturbation,
    calculer_metriques_etude,
    comparer_piece,
    perturber_piece,
)
from etude_extraction.jeux import charger_tolerie
from generateur_devis.extraction.documents import Plan
from generateur_devis.llm import ErreurModele, argument_modele, creer_modele
from generateur_devis.llm.base import ModeleVision
from generateur_devis.schema.piece import PieceExtraite

PERTURBATIONS: tuple[TypePerturbation, ...] = (
    "angle_pli",
    "sens_pli",
    "longueur_aile",
    "largeur",
)


@dataclass
class CasEtude:
    """Un cas d'évaluation (positif conforme ou négatif perturbé)."""

    identifiant: str
    niveau: Literal[0, 1, 2, 3]
    plan: Plan
    piece: PieceExtraite
    perturbateur: TypePerturbation | None
    conforme_verite: bool


def construire_cas_etude(
    partie: str = "test",
    niveaux: tuple[Literal[0, 1, 2, 3], ...] = (0, 2, 3),
    nb_positifs: int = 12,
    perturbations: tuple[TypePerturbation, ...] = PERTURBATIONS,
) -> list[CasEtude]:
    """Construit l'échantillon déterministe : positifs répartis sur ``niveaux`` + négatifs perturbés.

    Sélectionne les ``nb_positifs`` premiers plans triés du jeu tôlerie (Jeu A)
    qui possèdent un ``profil_pliage``, répartis équitablement entre les niveaux
    demandés (ex. 4 PDF propre + 4 scan + 4 photo), puis génère les variantes
    perturbées pour chaque positif.
    """
    jeux_par_niveau = {n: charger_tolerie(partie, n) for n in niveaux}
    # Liste de référence des échantillons (triés par identifiant)
    ref = jeux_par_niveau[niveaux[0]].echantillons
    eligibles = [e.identifiant for e in ref if e.verite.profil_pliage is not None][:nb_positifs]

    cas: list[CasEtude] = []
    for idx, ident in enumerate(eligibles):
        niveau = niveaux[idx % len(niveaux)]
        ech = next(
            (e for e in jeux_par_niveau[niveau].echantillons if e.identifiant == ident), None
        )
        if ech is None:
            continue
        cas.append(
            CasEtude(
                identifiant=f"{ident}-n{niveau}-ok",
                niveau=niveau,
                plan=ech.plan,
                piece=ech.verite,
                perturbateur=None,
                conforme_verite=True,
            )
        )
        for pert in perturbations:
            try:
                piece_p = perturber_piece(ech.verite, pert)
            except ValueError:
                continue
            cas.append(
                CasEtude(
                    identifiant=f"{ident}-n{niveau}-{pert}",
                    niveau=niveau,
                    plan=ech.plan,
                    piece=piece_p,
                    perturbateur=pert,
                    conforme_verite=False,
                )
            )
    return cas


def executer_etude(
    cas: list[CasEtude],
    approches: tuple[Literal["geometrique", "vlm"], ...] = ("geometrique",),
    seuil_iou: float = 0.75,
    modele: ModeleVision | None = None,
    paralleles: int = 2,
    dossier_sortie: Path | None = None,
    partie: str = "test",
) -> tuple[dict[str, list[ComparaisonResultat]], dict[str, dict], Path | None]:
    """Exécute les approches demandées sur ``cas`` et écrit le JSON de synthèse si demandé."""
    resultats_par_approche: dict[str, list[ComparaisonResultat]] = {}
    syntheses: dict[str, dict] = {}

    for approche in approches:
        if approche == "vlm" and paralleles > 1:
            with ThreadPoolExecutor(max_workers=paralleles) as pool:
                res = list(
                    pool.map(
                        lambda c, a=approche: comparer_piece(
                            plan=c.plan,
                            piece=c.piece,
                            approche=a,
                            identifiant=c.identifiant,
                            niveau=c.niveau,
                            perturbateur=c.perturbateur,
                            conforme_verite=c.conforme_verite,
                            seuil_iou=seuil_iou,
                            modele=modele,
                        ),
                        cas,
                    )
                )
        else:
            res = [
                comparer_piece(
                    plan=c.plan,
                    piece=c.piece,
                    approche=approche,
                    identifiant=c.identifiant,
                    niveau=c.niveau,
                    perturbateur=c.perturbateur,
                    conforme_verite=c.conforme_verite,
                    seuil_iou=seuil_iou,
                    modele=modele,
                )
                for c in cas
            ]
        resultats_par_approche[approche] = res
        syntheses[approche] = calculer_metriques_etude(res)

    chemin_json: Path | None = None
    if dossier_sortie is not None:
        dossier_sortie.mkdir(parents=True, exist_ok=True)
        horodatage = datetime.now().strftime("%Y%m%d-%H%M%S")
        chemin_json = dossier_sortie / f"{horodatage}_comparaison3d_{partie}.json"
        payload = {
            "partie": partie,
            "nb_cas": len(cas),
            "seuil_iou": seuil_iou,
            "modele_vlm": modele.nom if modele is not None else None,
            "syntheses": syntheses,
            "resultats": {
                a: [r.model_dump(mode="json") for r in rs]
                for a, rs in resultats_par_approche.items()
            },
        }
        chemin_json.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    return resultats_par_approche, syntheses, chemin_json


def tableau_synthese(syntheses: dict[str, dict]) -> str:
    """Tableau Markdown récapitulatif des métriques par approche."""
    lignes = [
        "| Approche | Valides | TP | FP | FN | TN | Précision | Rappel | FPR | F1 | Durée méd. (s) | Coût ($) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for approche, s in syntheses.items():
        cout = f"{s['cout_total_usd']:.4f}" if s["cout_total_usd"] is not None else "0.0000"
        lignes.append(
            f"| {approche} | {s['n_valides']}/{s['n_total']} | {s['tp']} | {s['fp']} | "
            f"{s['fn']} | {s['tn']} | {s['precision']:.1%} | {s['rappel']:.1%} | "
            f"{s['taux_faux_positifs']:.1%} | {s['f1']:.3f} | {s['duree_mediane_s']:.2f} | {cout} |"
        )
    return "\n".join(lignes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--partie", default="test", choices=["dev", "test"])
    parser.add_argument("--niveaux", default="0,2,3", help="Niveaux de dégradation séparés par ,")
    parser.add_argument("--positifs", type=int, default=12)
    parser.add_argument(
        "--approches",
        default="geometrique",
        help="Approches séparées par , (geometrique,vlm)",
    )
    parser.add_argument(
        "--modele",
        type=argument_modele,
        default="openrouter:google/gemini-2.5-flash",
        help="Modèle VLM (si approche vlm demandée)",
    )
    parser.add_argument("--seuil-iou", type=float, default=0.75)
    parser.add_argument("--limite", type=int, default=None, help="Limiter le nombre total de cas")
    parser.add_argument("--paralleles", type=int, default=2)
    parser.add_argument("--sortie", type=Path, default=Path("results/runs"))
    args = parser.parse_args(argv)

    approches_list = [a.strip() for a in args.approches.split(",") if a.strip()]
    for a in approches_list:
        if a not in ("geometrique", "vlm"):
            parser.error(f"Approche inconnue : {a}")
    approches = tuple(approches_list)  # type: ignore[assignment]

    # Validation du modèle AVANT chargement du jeu (règle du dépôt, issue #99).
    modele: ModeleVision | None = None
    if "vlm" in approches:
        try:
            modele = creer_modele(args.modele)
        except ErreurModele as exc:
            parser.error(f"Modèle d'IA indisponible : {exc}")

    niveaux = tuple(int(n.strip()) for n in args.niveaux.split(",") if n.strip())
    cas = construire_cas_etude(
        partie=args.partie,
        niveaux=niveaux,  # type: ignore[arg-type]
        nb_positifs=args.positifs,
    )
    if args.limite is not None:
        cas = cas[: args.limite]

    print(f"{len(cas)} cas à évaluer ({', '.join(approches)})…", file=sys.stderr)
    _, syntheses, chemin = executer_etude(
        cas=cas,
        approches=approches,  # type: ignore[arg-type]
        seuil_iou=args.seuil_iou,
        modele=modele,
        paralleles=args.paralleles,
        dossier_sortie=args.sortie,
        partie=args.partie,
    )
    print(tableau_synthese(syntheses))
    if chemin is not None:
        print(f"\nDétail : {chemin}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Tests unitaires de l'étude de comparaison 3D ↔ plan (issue #106)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image as PILImage
from PIL import ImageDraw

from etude_extraction.comparaison3d import (
    ComparaisonResultat,
    MetriquePaire,
    calculer_metriques_etude,
    comparer_geometrique,
    comparer_piece,
    comparer_vlm,
    construire_solide_3d,
    extraire_vues_plan,
    metrique_chamfer,
    metrique_hausdorff95,
    metrique_iou,
    perturber_piece,
    projeter_vues_3d,
    rendre_vues_3d_png,
)
from generateur_devis.extraction.documents import Plan
from generateur_devis.geometrie import ErreurGeometrie
from generateur_devis.llm.base import Image, ReponseModele
from generateur_devis.schema.piece import (
    Aile,
    Champ,
    Encombrement,
    Matiere,
    PieceExtraite,
    Pli,
    ProfilPliage,
)

FACTEUR_K = 0.40


def piece_support() -> PieceExtraite:
    """Pièce Z de référence (2 plis 90°, R=2 mm, épaisseur 2 mm, largeur 60 mm)."""
    return PieceExtraite(
        matiere=Matiere(epaisseur=Champ[float](valeur=2.0)),
        encombrement=Encombrement(
            longueur=Champ[float](valeur=58.0),
            largeur=Champ[float](valeur=60.0),
            hauteur=Champ[float](valeur=22.0),
        ),
        profil_pliage=ProfilPliage(
            cotation="exterieure",
            rayon_pliage_general=2.0,
            elements=[
                Aile(longueur=42.0),
                Pli(angle=90.0, sens="haut"),
                Aile(longueur=22.0),
                Pli(angle=90.0, sens="bas"),
                Aile(longueur=18.0),
            ],
        ),
    )


def piece_plate() -> PieceExtraite:
    """Plaque sans pli (une seule aile)."""
    return PieceExtraite(
        matiere=Matiere(epaisseur=Champ[float](valeur=2.0)),
        encombrement=Encombrement(
            longueur=Champ[float](valeur=100.0),
            largeur=Champ[float](valeur=50.0),
            hauteur=Champ[float](valeur=2.0),
        ),
        profil_pliage=ProfilPliage(
            cotation="exterieure",
            rayon_pliage_general=2.0,
            elements=[Aile(longueur=100.0)],
        ),
    )


def _image_plan_synthetique() -> bytes:
    """Plan raster synthétique contenant un cadre, un cartouche et deux vues rectangulaires."""
    img = PILImage.new("L", (800, 600), color=255)
    draw = ImageDraw.Draw(img)
    # Cadre extérieur
    draw.rectangle([10, 10, 790, 590], outline=0, width=2)
    # Cartouche bas-droite
    draw.rectangle([550, 480, 790, 590], outline=0, width=2)
    # Vue 1 (haut-gauche) : rectangle 180×180 (ratio ~1:1, proche vue de dessus 58×60)
    draw.rectangle([80, 80, 260, 260], outline=0, width=3)
    # Vue 2 (bas-gauche) : profil en Z (ratio ~58×22)
    draw.line([(80, 420), (200, 420), (200, 360), (260, 360)], fill=0, width=4)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FauxModeleVision:
    """Stub de ModeleVision pour tests déterministes sans appel réseau."""

    def __init__(self, payload: dict, cout_usd: float = 0.005) -> None:
        self.nom = "stub:vision"
        self._payload = payload
        self._cout_usd = cout_usd
        self.appels: list[tuple[str, str, int]] = []

    def generer(
        self, prompt_systeme: str, prompt_utilisateur: str, images: list[Image]
    ) -> ReponseModele:
        self.appels.append((prompt_systeme, prompt_utilisateur, len(images)))
        return ReponseModele(
            texte=json.dumps(self._payload),
            modele=self.nom,
            duree_s=0.12,
            cout_usd=self._cout_usd,
        )


# --- Construction 3D & projections --------------------------------------------


def test_construire_solide_3d_piece_support():
    solide = construire_solide_3d(piece_support(), facteur_k=FACTEUR_K)
    assert solide.is_valid
    # Volume attendu ~ développé (74.8) × épaisseur (2.0) × largeur (60.0) = 8976 mm³
    assert solide.volume == pytest.approx(8976.0, rel=0.05)


def test_construire_solide_3d_piece_plate():
    solide = construire_solide_3d(piece_plate(), facteur_k=FACTEUR_K)
    assert solide.is_valid
    assert solide.volume == pytest.approx(100.0 * 50.0 * 2.0, rel=0.05)


def test_construire_solide_3d_sans_profil_leve_erreur():
    piece = piece_support().model_copy(update={"profil_pliage": None})
    with pytest.raises(ErreurGeometrie):
        construire_solide_3d(piece, facteur_k=FACTEUR_K)


def test_projeter_vues_3d_retourne_vues_et_aire():
    solide = construire_solide_3d(piece_support(), facteur_k=FACTEUR_K)
    proj = projeter_vues_3d(solide, vues=("dessus", "cote", "devant"))
    assert set(proj.vues.keys()) == {"dessus", "cote", "devant"}
    for vue in proj.vues.values():
        assert len(vue.points) >= 3
        assert vue.aire_mm2 > 0


def test_rendre_vues_3d_png_produit_image_valide():
    solide = construire_solide_3d(piece_support(), facteur_k=FACTEUR_K)
    png = rendre_vues_3d_png(solide)
    assert png.startswith(b"\x89PNG")
    im = PILImage.open(io.BytesIO(png))
    assert im.width >= 400
    assert im.height >= 300


# --- Extraction de vues du plan & métriques 2D --------------------------------


def test_extraire_vues_plan_isole_regions_dessin():
    vues = extraire_vues_plan(_image_plan_synthetique())
    assert len(vues) >= 1
    assert all(v.masque.any() for v in vues)


def test_metriques_2d_identiques_et_disjointes():
    carre = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
    decale = [(100.0, 100.0), (110.0, 100.0), (110.0, 110.0), (100.0, 110.0)]
    assert metrique_iou(carre, carre) == pytest.approx(1.0, abs=1e-6)
    assert metrique_iou(carre, decale) == pytest.approx(0.0, abs=1e-6)
    assert metrique_chamfer(carre, carre) == pytest.approx(0.0, abs=1e-6)
    assert metrique_hausdorff95(carre, carre) == pytest.approx(0.0, abs=1e-6)
    assert metrique_chamfer(carre, decale) > 50.0


# --- Perturbations ------------------------------------------------------------


@pytest.mark.parametrize("kind", ["angle_pli", "sens_pli", "longueur_aile", "largeur"])
def test_perturber_piece_copie_constructible(kind: str):
    originale = piece_support()
    perturbee = perturber_piece(originale, kind)
    assert perturbee is not originale
    assert perturbee != originale
    # La pièce perturbée reste constructible en 3D
    solide = construire_solide_3d(perturbee, facteur_k=FACTEUR_K)
    assert solide.is_valid


def test_perturber_piece_plate_angle_leve_erreur():
    with pytest.raises(ValueError):
        perturber_piece(piece_plate(), "angle_pli")


# --- Comparaison géométrique & VLM -------------------------------------------


def test_comparer_geometrique_sur_plan_synthetique():
    plan = Plan(Path("synthetique.png"), [Image(_image_plan_synthetique(), "image/png")], "")
    res = comparer_geometrique(
        plan=plan,
        piece=piece_support(),
        identifiant="synth-001",
        niveau=0,
        perturbateur=None,
        conforme_verite=True,
        seuil_iou=0.5,
    )
    assert isinstance(res, ComparaisonResultat)
    assert res.approche == "geometrique"
    assert res.erreur is None
    assert res.duree_s >= 0.0
    assert len(res.metrics) >= 1
    assert all(isinstance(m, MetriquePaire) for m in res.metrics.values())


def test_comparer_vlm_utilise_modele_vision_et_deux_images():
    plan = Plan(Path("synthetique.png"), [Image(_image_plan_synthetique(), "image/png")], "")
    stub = _FauxModeleVision(
        {"conforme": True, "confiance": 0.92, "ecarts": [], "explication": "Profil cohérent."}
    )
    res = comparer_vlm(
        plan=plan,
        piece=piece_support(),
        modele=stub,
        identifiant="synth-001",
        niveau=0,
        perturbateur=None,
        conforme_verite=True,
    )
    assert res.approche == "vlm"
    assert res.decision_conforme is True
    assert res.cout_usd == pytest.approx(0.005)
    assert res.erreur is None
    assert len(stub.appels) == 1
    assert stub.appels[0][2] == 2  # [image_plan, image_vues_3d]


def test_comparer_piece_sans_profil_ne_plante_pas():
    plan = Plan(Path("synthetique.png"), [Image(_image_plan_synthetique(), "image/png")], "")
    piece_invalide = piece_support().model_copy(update={"profil_pliage": None})
    res = comparer_piece(
        plan=plan,
        piece=piece_invalide,
        approche="geometrique",
        identifiant="err-001",
        niveau=0,
        perturbateur=None,
        conforme_verite=True,
        seuil_iou=0.7,
    )
    assert res.erreur is not None
    assert res.decision_conforme is False


# --- Agrégation des métriques d'étude -----------------------------------------


def test_calculer_metriques_etude_tp_fp_fn_tn():
    # Positif conforme_verite=True -> TN si decision_conforme=True, FP si False (fausse alerte erreur)
    # Négatif conforme_verite=False -> TP si decision_conforme=False (erreur détectée), FN si True
    resultats = [
        ComparaisonResultat(
            identifiant="p1",
            approche="geometrique",
            niveau=0,
            perturbateur=None,
            conforme_verite=True,
            metrics={},
            decision_conforme=True,
            duree_s=0.5,
        ),
        ComparaisonResultat(
            identifiant="p2",
            approche="geometrique",
            niveau=0,
            perturbateur=None,
            conforme_verite=True,
            metrics={},
            decision_conforme=False,
            duree_s=0.7,
        ),
        ComparaisonResultat(
            identifiant="n1",
            approche="geometrique",
            niveau=0,
            perturbateur="angle_pli",
            conforme_verite=False,
            metrics={},
            decision_conforme=False,
            duree_s=0.6,
        ),
        ComparaisonResultat(
            identifiant="n2",
            approche="geometrique",
            niveau=0,
            perturbateur="largeur",
            conforme_verite=False,
            metrics={},
            decision_conforme=True,
            duree_s=0.8,
        ),
    ]
    agg = calculer_metriques_etude(resultats)
    assert agg["tp"] == 1
    assert agg["fp"] == 1
    assert agg["fn"] == 1
    assert agg["tn"] == 1
    assert agg["precision"] == pytest.approx(0.5)
    assert agg["rappel"] == pytest.approx(0.5)
    assert agg["taux_faux_positifs"] == pytest.approx(0.5)
    assert agg["f1"] == pytest.approx(0.5)
    assert agg["duree_mediane_s"] == pytest.approx(np.median([0.5, 0.7, 0.6, 0.8]))


def test_protocole_etude_reproductible_et_sortie_json(tmp_path: Path):
    """Protocole de bout en bout sur 2 plans Jeu A (positifs + négatifs) sans appel réseau."""
    from etude_extraction.comparaison3d_etude import (
        construire_cas_etude,
        executer_etude,
        tableau_synthese,
    )

    class _StubSequenceVLM:
        def __init__(self, verdicts: list[bool]) -> None:
            self.nom = "stub:vlm"
            self._verdicts = list(verdicts)
            self._index = 0

        def generer(
            self, prompt_systeme: str, prompt_utilisateur: str, images: list[Image]
        ) -> ReponseModele:
            assert len(images) == 2
            conforme = self._verdicts[self._index]
            self._index += 1
            return ReponseModele(
                texte=json.dumps(
                    {
                        "conforme": conforme,
                        "confiance": 0.9,
                        "ecarts": [] if conforme else ["Écart détecté par le stub."],
                        "explication": "Conforme." if conforme else "Non conforme.",
                    }
                ),
                modele=self.nom,
                duree_s=0.05,
                cout_usd=0.004,
            )

    cas = construire_cas_etude(partie="test", niveaux=(0, 2), nb_positifs=2)
    assert len(cas) == 10
    echantillon = cas[:4]
    assert echantillon[0].conforme_verite is True
    assert all(not c.conforme_verite for c in echantillon[1:])

    stub = _StubSequenceVLM(verdicts=[True, False, False, False])
    res1, syn1, chemin1 = executer_etude(
        cas=echantillon,
        approches=("geometrique", "vlm"),
        seuil_iou=0.70,
        modele=stub,
        paralleles=1,
        dossier_sortie=tmp_path,
        partie="test",
    )
    assert chemin1 is not None and chemin1.exists()
    data = json.loads(chemin1.read_text(encoding="utf-8"))
    assert set(data["syntheses"].keys()) == {"geometrique", "vlm"}

    assert res1["vlm"][0].decision_conforme is True
    assert all(r.decision_conforme is False for r in res1["vlm"][1:])
    vlm_s = syn1["vlm"]
    assert (vlm_s["tp"], vlm_s["fp"], vlm_s["fn"], vlm_s["tn"]) == (3, 0, 0, 1)
    assert vlm_s["precision"] == pytest.approx(1.0)
    assert vlm_s["rappel"] == pytest.approx(1.0)
    assert vlm_s["taux_faux_positifs"] == pytest.approx(0.0)
    assert vlm_s["f1"] == pytest.approx(1.0)
    assert vlm_s["duree_mediane_s"] > 0.0
    assert vlm_s["cout_total_usd"] == pytest.approx(0.016)

    geo_s = syn1["geometrique"]
    assert geo_s["n_valides"] == 4
    assert geo_s["duree_mediane_s"] > 0.0

    res2, _, _ = executer_etude(
        cas=echantillon,
        approches=("geometrique",),
        seuil_iou=0.70,
        dossier_sortie=None,
        partie="test",
    )
    assert [r.decision_conforme for r in res1["geometrique"]] == [
        r.decision_conforme for r in res2["geometrique"]
    ]
    md = tableau_synthese(syn1)
    assert "| geometrique |" in md
    assert "| vlm |" in md

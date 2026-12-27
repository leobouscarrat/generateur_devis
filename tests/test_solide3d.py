"""Solide 3D B-rep de la pièce pliée et projections HLR (``solide3d``, #107).

Les emprises et volumes attendus sont calculés à la main (e = 2, R = 2,
largeur 60, plis à 90° sauf mention) : en cotation extérieure, l'emprise
est donnée directement par les cotes du plan.
"""

from __future__ import annotations

import math

import pytest
from build123d import Edge

from generateur_devis.geometrie import ErreurGeometrie
from generateur_devis.schema.piece import (
    Aile,
    Champ,
    Encombrement,
    Matiere,
    PieceExtraite,
    Pli,
    ProfilPliage,
)
from generateur_devis.solide3d import construire_solide_3d, projeter_vue

E, R, LARGEUR = 2.0, 2.0, 60.0
ARC_90 = math.pi / 2 * (R + E / 2)  # longueur médiane d'un arc à 90°


def _piece(elements, cotation="exterieure", epaisseur=E, largeur=LARGEUR) -> PieceExtraite:
    return PieceExtraite(
        matiere=Matiere(epaisseur=Champ[float](valeur=epaisseur)),
        encombrement=Encombrement(largeur=Champ[float](valeur=largeur)),
        profil_pliage=ProfilPliage(cotation=cotation, rayon_pliage_general=R, elements=elements),
    )


def _haut():
    return Pli(angle=90.0, sens="haut")


def _bas():
    return Pli(angle=90.0, sens="bas")


# (nom, éléments, cotation, emprise X × Z attendue, longueur médiane attendue)
# Retrait d'une aile cotée à l'extérieur, par pli à 90° : (R + e) × tan 45° = 4 mm.
CAS = [
    ("plaque", [Aile(longueur=100.0)], "exterieure", (100.0, E), 100.0),
    ("equerre", [Aile(longueur=40.0), _haut(), Aile(longueur=30.0)], "exterieure",
     (40.0, 30.0), 36 + 26 + ARC_90),
    ("equerre_interieure", [Aile(longueur=40.0), _haut(), Aile(longueur=30.0)], "interieure",
     (40.0 + R + E, 30.0 + R + E), 40 + 30 + ARC_90),
    ("u", [Aile(longueur=30.0), _haut(), Aile(longueur=50.0), _haut(), Aile(longueur=30.0)],
     "exterieure", (30.0, 50.0), 26 + 42 + 26 + 2 * ARC_90),
    # Z : ailes extrêmes de part et d'autre de l'âme → emprise X = 42 + 18 − e.
    ("z", [Aile(longueur=42.0), _haut(), Aile(longueur=22.0), _bas(), Aile(longueur=18.0)],
     "exterieure", (58.0, 22.0), 38 + 14 + 14 + 2 * ARC_90),
    # Chapeau : les deux âmes ont leur face extérieure côté sommet → X = 20 + 40 + 20 − 2e.
    ("chapeau", [Aile(longueur=20.0), _haut(), Aile(longueur=30.0), _bas(), Aile(longueur=40.0),
                 _bas(), Aile(longueur=30.0), _haut(), Aile(longueur=20.0)],
     "exterieure", (76.0, 30.0), 16 + 22 + 32 + 22 + 16 + 4 * ARC_90),
]  # fmt: skip


@pytest.mark.parametrize(
    ("elements", "cotation", "emprise", "longueur_mediane"),
    [c[1:] for c in CAS],
    ids=[c[0] for c in CAS],
)
def test_solide_valide_aux_cotes_du_plan(elements, cotation, emprise, longueur_mediane):
    """Vrais arcs de rayon R : emprise hors-tout = cotes (< 0,1 mm), volume exact."""
    solide = construire_solide_3d(_piece(elements, cotation))

    assert solide.is_valid
    boite = solide.bounding_box().size
    assert (boite.X, boite.Y, boite.Z) == pytest.approx((emprise[0], LARGEUR, emprise[1]), abs=0.1)
    assert solide.volume == pytest.approx(longueur_mediane * E * LARGEUR, rel=1e-3)


def test_pli_non_droit_volume_exact():
    """Équerre à 45° cotée à l'intérieur : segments = cotes, arc θ × (R + e/2)."""
    elements = [Aile(longueur=40.0), Pli(angle=45.0, sens="bas"), Aile(longueur=30.0)]
    solide = construire_solide_3d(_piece(elements, "interieure"))

    assert solide.is_valid
    attendu = (70.0 + math.pi / 4 * (R + E / 2)) * E * LARGEUR
    assert solide.volume == pytest.approx(attendu, rel=1e-3)


@pytest.mark.parametrize(
    ("piece", "motif"),
    [
        (_piece([Aile(longueur=40.0)]).model_copy(update={"profil_pliage": None}), "absent"),
        (_piece([Aile(longueur=40.0), _haut()]), "alterner"),
        (_piece([Aile(longueur=40.0), _haut(), Aile(longueur=30.0)], "inconnue"), "inconnue"),
        (_piece([Aile(longueur=40.0), Pli(angle=90.0), Aile(longueur=30.0)]), "Sens du pli"),
        (_piece([Aile(longueur=40.0)], epaisseur=0.0), "Épaisseur"),
        (_piece([Aile(longueur=40.0)], largeur=0.0), "Largeur"),
        (_piece([Aile(longueur=3.0), _haut(), Aile(longueur=30.0)]), "trop courte"),
        (_piece([Aile(longueur=40.0), Pli(angle=180.0, sens="haut"), Aile(longueur=30.0)]),
         "écrasé"),
        # Trois ailes de 50 tournant de 135° : la dernière recoupe la première.
        (_piece([Aile(longueur=50.0), Pli(angle=135.0, sens="haut"), Aile(longueur=50.0),
                 Pli(angle=135.0, sens="haut"), Aile(longueur=50.0)]), "croise"),
    ],
    ids=["sans_profil", "non_alterne", "cotation_inconnue", "sens_inconnu", "sans_epaisseur",
         "sans_largeur", "aile_trop_courte", "pli_ecrase", "profil_croise"],
)  # fmt: skip
def test_piece_incomplete_ou_incoherente_leve_erreur_geometrie(piece, motif):
    with pytest.raises(ErreurGeometrie, match=motif):
        construire_solide_3d(piece)


def _emprise_2d(aretes: list[Edge]) -> tuple[float, float]:
    points = [a.position_at(t / 10) for a in aretes for t in range(11)]
    xs, ys = [p.X for p in points], [p.Y for p in points]
    return max(xs) - min(xs), max(ys) - min(ys)


@pytest.mark.parametrize(
    ("vue", "emprise"),
    [("cote", (40.0, 30.0)), ("dessus", (40.0, LARGEUR)), ("devant", (LARGEUR, 30.0))],
)
def test_projection_orthographique_aux_cotes(vue, emprise):
    """Vues nommées strictement orthogonales : emprise 2D = cotes de l'équerre."""
    solide = construire_solide_3d(_piece([Aile(longueur=40.0), _haut(), Aile(longueur=30.0)]))

    projection = projeter_vue(solide, vue)

    assert projection.visible
    assert _emprise_2d(projection.visible + projection.cachee) == pytest.approx(emprise, abs=0.1)


def test_projection_orientation_libre_et_arguments_exclusifs():
    solide = construire_solide_3d(_piece([Aile(longueur=40.0), _haut(), Aile(longueur=30.0)]))

    iso = projeter_vue(solide, origin=(350.0, -350.0, 280.0), up=(0.0, 0.0, 1.0))
    assert iso.visible and iso.cachee
    with pytest.raises(ValueError):
        projeter_vue(solide)
    with pytest.raises(ValueError):
        projeter_vue(solide, "cote", origin=(0.0, 0.0, 1.0), up=(0.0, 1.0, 0.0))

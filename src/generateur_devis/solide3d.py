"""Solide 3D B-rep de la pièce pliée et projections orthographiques HLR (#107).

Construit un solide fermé (``build123d`` / OpenCascade, headless, CPU) depuis
``PieceExtraite`` : épaisseur réelle ``e``, **vrais arcs** de rayon intérieur
``R`` aux plis, extrusion sur la largeur d'encombrement. Contrairement au
maillage de ``modele3d`` (ligne médiane à coins vifs, affichage Plotly), les
cotes hors-tout du solide sont celles de la pièce : c'est la base de la
comparaison au plan (#108).

Convention des cotes (cohérente avec ``geometrie.longueur_developpee``) :

- cotation extérieure (``Σ ailes − Σ BD``) : chaque aile est cotée jusqu'à
  l'arête vive fictive (intersection des faces extérieures prolongées) ; son
  segment droit vaut ``L − Σ (R + e) × tan(θ/2)`` sur ses plis adjacents ;
- cotation intérieure (``Σ ailes + Σ BA``) : l'aile cotée EST le segment droit
  (de tangente à tangente).

Repère : profil dans le plan XZ (développement selon X, élévation Z),
extrusion selon Y (largeur). Positions de trous/chanfreins non extraites en
V1 : le solide n'a pas de découpes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from build123d import Edge, Face, Line, Part, Pos, ThreePointArc, Vector, Wire, extrude

from generateur_devis.geometrie import ErreurGeometrie, rayon_pli, verifier_alternance
from generateur_devis.schema.piece import Aile, PieceExtraite, Pli

NomVue = Literal["dessus", "devant", "cote"]

AXES_VUES: dict[NomVue, tuple[tuple[float, float, float], tuple[float, float, float]]] = {
    "dessus": ((0.0, 0.0, 500.0), (0.0, 1.0, 0.0)),
    "cote": ((0.0, -500.0, 0.0), (0.0, 0.0, 1.0)),
    "devant": ((500.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
}
"""Vues nommées : (point de vue, direction « haut » de la vue). « cote » montre le profil."""


@dataclass(frozen=True)
class ProjectionVue:
    """Arêtes d'une projection orthographique HLR, dans le plan de la vue (mm)."""

    visible: list[Edge]
    cachee: list[Edge]


# Un tronçon de la ligne médiane : segment droit (longueur) ou arc (rayon, angle signé).
_Troncon = tuple[Literal["droit"], float] | tuple[Literal["arc"], float, float]


def _troncons(piece: PieceExtraite, epaisseur: float) -> list[_Troncon]:
    """Ligne médiane du profil : segments droits et arcs (rayon R + e/2, angle signé)."""
    profil = piece.profil_pliage
    if profil is None:
        msg = "Profil de pliage absent : impossible de construire le solide 3D."
        raise ErreurGeometrie(msg)
    verifier_alternance(profil)
    ailes = [e for e in profil.elements if isinstance(e, Aile)]
    plis = [e for e in profil.elements if isinstance(e, Pli)]
    if not plis:
        return [("droit", ailes[0].longueur)]
    if profil.cotation == "inconnue":
        msg = (
            "Cotation du profil inconnue : indiquez si les longueurs d'ailes sont "
            "cotées à l'extérieur ou à l'intérieur des plis."
        )
        raise ErreurGeometrie(msg)

    rayons = [rayon_pli(p, profil.rayon_pliage_general, i) for i, p in enumerate(plis)]
    for i, pli in enumerate(plis):
        if pli.sens == "inconnu":
            msg = f"Sens du pli n°{i + 1} inconnu : impossible de construire le solide 3D."
            raise ErreurGeometrie(msg)
        if profil.cotation == "exterieure" and pli.angle >= 180:
            msg = (
                f"Pli n°{i + 1} à {pli.angle:g}° : une cote extérieure à l'arête vive "
                "n'est pas définie pour un pli écrasé."
            )
            raise ErreurGeometrie(msg)

    def retrait(j: int) -> float:
        """Distance de l'arête vive fictive extérieure au début de l'arc du pli j."""
        if profil.cotation == "interieure":
            return 0.0
        return (rayons[j] + epaisseur) * math.tan(math.radians(plis[j].angle) / 2)

    troncons: list[_Troncon] = []
    for i, aile in enumerate(ailes):
        droit = aile.longueur - sum(retrait(j) for j in (i - 1, i) if 0 <= j < len(plis))
        if droit <= 0:
            msg = (
                f"Cotes contradictoires : l'aile n°{i + 1} ({aile.longueur:g} mm) est "
                f"trop courte pour ses plis (épaisseur {epaisseur:g} mm)."
            )
            raise ErreurGeometrie(msg)
        troncons.append(("droit", droit))
        if i < len(plis):
            signe = 1.0 if plis[i].sens == "haut" else -1.0
            troncons.append(("arc", rayons[i] + epaisseur / 2, signe * plis[i].angle))
    return troncons


def _point_arc(
    centre: tuple[float, float], rayon_signe: float, phi: float
) -> tuple[tuple[float, float], float]:
    """Point de l'arc où la direction vaut ``phi`` (rayon > 0 : virage à gauche)."""
    point = (centre[0] + rayon_signe * math.sin(phi), centre[1] - rayon_signe * math.cos(phi))
    return point, phi


def _section(troncons: list[_Troncon], epaisseur: float) -> Wire:
    """Contour fermé de la section (plan XZ) : deux faces décalées de ±e/2 + extrémités."""
    demi = epaisseur / 2

    def point(p: tuple[float, float], phi: float, cote: float) -> Vector:
        # Décalage le long de la normale gauche (−sin φ, cos φ) de la direction φ.
        return Vector(p[0] - cote * demi * math.sin(phi), 0.0, p[1] + cote * demi * math.cos(phi))

    gauche: list[Edge] = []
    droite: list[Edge] = []
    p, phi = (0.0, 0.0), 0.0
    for troncon in troncons:
        if troncon[0] == "droit":
            fin = (p[0] + troncon[1] * math.cos(phi), p[1] + troncon[1] * math.sin(phi))
            gauche.append(Line(point(p, phi, 1), point(fin, phi, 1)))
            droite.append(Line(point(p, phi, -1), point(fin, phi, -1)))
            p = fin
            continue
        _, rayon, angle = troncon
        delta = math.radians(angle)
        sens = 1.0 if delta > 0 else -1.0
        centre = (p[0] - sens * rayon * math.sin(phi), p[1] + sens * rayon * math.cos(phi))
        milieu, phi_m = _point_arc(centre, sens * rayon, phi + delta / 2)
        fin, phi_f = _point_arc(centre, sens * rayon, phi + delta)
        for cote, aretes in ((1, gauche), (-1, droite)):
            aretes.append(
                ThreePointArc(
                    point(p, phi, cote), point(milieu, phi_m, cote), point(fin, phi_f, cote)
                )
            )
        p, phi = fin, phi_f

    aretes = [
        *gauche,
        Line(gauche[-1].position_at(1), droite[-1].position_at(1)),
        *[a.reversed() for a in reversed(droite)],
        Line(droite[0].position_at(0), gauche[0].position_at(0)),
    ]
    return Wire(aretes)


def construire_solide_3d(piece: PieceExtraite) -> Part:
    """Solide B-rep de la pièce pliée : épaisseur réelle, vrais arcs de rayon R.

    Raises:
        ErreurGeometrie: profil absent/non alterné, cotation ou sens de pli
            inconnu, rayon non coté, épaisseur ou largeur absente, cotes
            contradictoires, ou échec du noyau CAO (jamais d'exception brute).
    """
    epaisseur = piece.matiere.epaisseur.valeur
    if epaisseur is None or epaisseur <= 0:
        msg = "Épaisseur de tôle absente ou invalide : impossible de construire le solide 3D."
        raise ErreurGeometrie(msg)
    largeur = piece.encombrement.largeur.valeur
    if largeur is None or largeur <= 0:
        msg = "Largeur d'encombrement absente ou invalide : impossible de construire le solide 3D."
        raise ErreurGeometrie(msg)

    troncons = _troncons(piece, epaisseur)
    try:
        # Section dans XZ (normale −Y) : extrusion vers +Y sur la largeur.
        solide = Part(
            extrude(Face(_section(troncons, epaisseur)), amount=largeur, dir=(0, 1, 0)).wrapped
        )
        valide = solide.is_valid
    except Exception as exc:  # noqa: BLE001 — toute erreur du noyau devient ErreurGeometrie
        msg = f"Échec de construction du solide 3D (profil qui se croise ?) : {exc}"
        raise ErreurGeometrie(msg) from exc
    if not valide:
        msg = "Solide 3D invalide : le profil se croise probablement (cotes contradictoires)."
        raise ErreurGeometrie(msg)
    return solide


def projeter_vue(
    solide: Part,
    vue: NomVue | None = None,
    *,
    origin: tuple[float, float, float] | None = None,
    up: tuple[float, float, float] | None = None,
) -> ProjectionVue:
    """Projection orthographique HLR (arêtes visibles et cachées) d'une vue.

    ``vue`` choisit une entrée de ``AXES_VUES`` ; sinon ``origin`` (point de
    vue) et ``up`` sont fournis. Le solide est centré à l'origine et la vue
    visée sur (0, 0, 0) : sans cela ``drawing_view`` vise le centre de masse
    (décalé sur une équerre) et incline la vue.

    Raises:
        ValueError: ni ``vue`` ni ``origin``/``up``, ou les deux.
        ErreurGeometrie: échec du noyau CAO.
    """
    if (vue is None) == (origin is None or up is None):
        msg = "Donner soit une vue nommée, soit un point de vue et une direction « haut »."
        raise ValueError(msg)
    if vue is not None:
        origin, up = AXES_VUES[vue]
    try:
        centre = solide.bounding_box().center()
        centre_origine = Pos(-centre.X, -centre.Y, -centre.Z) * solide
        visible, cachee = centre_origine.drawing_view(origin, up, look_at=(0, 0, 0), focus=None)
    except Exception as exc:  # noqa: BLE001 — toute erreur du noyau devient ErreurGeometrie
        msg = f"Échec de la projection du solide 3D : {exc}"
        raise ErreurGeometrie(msg) from exc
    return ProjectionVue(visible=list(visible), cachee=list(cachee))

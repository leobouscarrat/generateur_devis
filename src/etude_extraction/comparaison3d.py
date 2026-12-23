"""Étude de qualité : comparaison 3D ↔ plan PDF/image (issue #106).

Compare deux approches de validation sur les vrais plans déposés (PDF propre,
scan, photo — sans DXF ni positions de trous en V1) :
1. Géométrique pure (CPU-only, headless) : construction d'un solide B-rep
   ``build123d`` (noyau OpenCascade), isolation des vues sur l'image du plan,
   recherche de rotation ``scipy`` et métriques IoU / Chamfer / Hausdorff95.
2. Hybride / VLM : rendu headless des vues orthographiques HLR + isométrique
   du solide 3D (PNG), puis comparaison visuelle avec le plan d'entrée via
   l'interface ``ModeleVision`` existante (``generateur_devis.llm``).
"""

from __future__ import annotations

import io
import json
import math
import re
import time
from dataclasses import dataclass
from typing import Literal

import matplotlib
import numpy as np
from build123d import (
    Axis,
    BuildLine,
    BuildPart,
    BuildSketch,
    Part,
    Plane,
    Polyline,
    Pos,
    extrude,
    trace,
)
from PIL import Image as PILImage
from pydantic import BaseModel, ConfigDict
from scipy import ndimage
from scipy.optimize import minimize
from scipy.spatial import KDTree
from scipy.spatial.transform import Rotation
from shapely.geometry import MultiPoint, Polygon

from generateur_devis.extraction.documents import Plan
from generateur_devis.geometrie import ErreurGeometrie
from generateur_devis.llm import ErreurModele
from generateur_devis.llm.base import Image, ModeleVision
from generateur_devis.modele3d import construire_profil_2d
from generateur_devis.schema.piece import Aile, PieceExtraite, Pli

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

FACTEUR_K_DEFAUT = 0.40

TypePerturbation = Literal["angle_pli", "sens_pli", "longueur_aile", "largeur"]
NomVue = Literal["dessus", "cote", "devant"]

_AXES_VUES: dict[NomVue, tuple[tuple[float, float, float], tuple[float, float, float], Literal["X", "Y", "Z"]]] = {
    "dessus": ((0.0, 0.0, 500.0), (0.0, 1.0, 0.0), "Z"),
    "cote": ((0.0, -500.0, 0.0), (0.0, 0.0, 1.0), "Y"),
    "devant": ((500.0, 0.0, 0.0), (0.0, 0.0, 1.0), "X"),
}


class Silhouette(BaseModel):
    """Polygone 2D d'une vue orthographique (unités du plan, mm)."""

    model_config = ConfigDict(extra="forbid")

    vue: NomVue
    axe_projection: Literal["X", "Y", "Z"]
    points: list[tuple[float, float]]
    aire_mm2: float


class ProjectionResult(BaseModel):
    """Ensemble des silhouettes orthographiques d'un modèle 3D."""

    model_config = ConfigDict(extra="forbid")

    vues: dict[str, Silhouette]


class MetriquePaire(BaseModel):
    """Métriques de similarité 2D entre une vue du plan et une vue 3D projetée."""

    model_config = ConfigDict(extra="forbid")

    iou: float
    chamfer_mm: float
    hausdorff95_mm: float


class ComparaisonResultat(BaseModel):
    """Résultat d'une évaluation unitaire (un plan × un modèle 3D × une approche)."""

    model_config = ConfigDict(extra="forbid")

    identifiant: str
    approche: Literal["geometrique", "vlm"]
    niveau: Literal[0, 1, 2, 3]
    perturbateur: TypePerturbation | None
    conforme_verite: bool
    metrics: dict[str, MetriquePaire]
    decision_conforme: bool
    duree_s: float
    cout_usd: float | None = None
    explication_vlm: str | None = None
    ecarts_vlm: list[str] = []
    erreur: str | None = None


@dataclass
class VuePlanExtraite:
    """Région de vue isolée sur l'image raster du plan d'entrée."""

    index: int
    bbox: tuple[int, int, int, int]
    masque: np.ndarray
    silhouette_remplie: np.ndarray
    ratio_aspect: float


# --- 1. Construction du solide 3D B-rep (build123d / OpenCascade) -------------


def construire_solide_3d(piece: PieceExtraite, facteur_k: float = FACTEUR_K_DEFAUT) -> Part:
    """Construit un solide B-rep valide (épaisseur réelle) depuis ``PieceExtraite``.

    Réutilise la ligne médiane de ``modele3d.construire_profil_2d`` (plan X/Z),
    l'épaissit de ``matiere.epaisseur`` puis l'extrude sur ``encombrement.largeur``
    le long de l'axe Y.
    """
    largeur = piece.encombrement.largeur.valeur
    if largeur is None or largeur <= 0:
        msg = "Largeur d'encombrement absente ou invalide : impossible de construire le solide 3D."
        raise ErreurGeometrie(msg)
    epaisseur = piece.matiere.epaisseur.valeur
    if epaisseur is None or epaisseur <= 0:
        msg = "Épaisseur de tôle absente ou invalide : impossible de construire le solide 3D."
        raise ErreurGeometrie(msg)

    points_2d = construire_profil_2d(piece, facteur_k)
    try:
        with BuildPart() as bp:
            with BuildSketch(Plane.XZ):
                with BuildLine() as ln:
                    Polyline(*points_2d)
                trace(ln.wires(), line_width=epaisseur)
            extrude(amount=largeur)
        solide = bp.part
    except Exception as exc:
        msg = f"Échec de construction du solide B-rep : {exc}"
        raise ErreurGeometrie(msg) from exc

    if solide is None or not solide.is_valid:
        msg = "Solide B-rep invalide après construction."
        raise ErreurGeometrie(msg)
    return solide


def _echantillonner_aretes(aretes: list, n_par_arete: int = 8) -> list[tuple[float, float]]:
    """Échantillonne des points 2D le long d'une liste d'arêtes projetées build123d."""
    pts: list[tuple[float, float]] = []
    for arete in aretes:
        for t in np.linspace(0.0, 1.0, n_par_arete):
            v = arete.position_at(float(t))
            pts.append((float(v.X), float(v.Y)))
    return pts


def _projeter_hlr(
    solide: Part, origin: tuple[float, float, float], up: tuple[float, float, float]
) -> tuple[list, list]:
    """Projection HLR OpenCascade strictement orthographique (arêtes visibles et cachées).

    Le solide est centré à l'origine et ``look_at=(0, 0, 0), focus=None`` est imposé :
    sans cela, ``build123d.drawing_view`` vise le centre de masse (décalé sur une équerre)
    et incline la vue orthographique.
    """
    centre = solide.bounding_box().center()
    solide_centre = Pos(-centre.X, -centre.Y, -centre.Z) * solide
    if hasattr(solide_centre, "drawing_view"):
        vis, hid = solide_centre.drawing_view(origin, up, look_at=(0.0, 0.0, 0.0), focus=None)
    else:
        vis, hid = solide_centre.project_to_viewport(origin, up)
    return list(vis), list(hid)


def projeter_vues_3d(
    solide: Part,
    vues: tuple[NomVue, ...] = ("dessus", "cote", "devant"),
    angles_euler_deg: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> ProjectionResult:
    """Calcule les silhouettes 2D orthographiques du solide 3D (HLR OpenCascade)."""
    solide_oriente = solide
    rx, ry, rz = angles_euler_deg
    if any(abs(a) > 1e-6 for a in (rx, ry, rz)):
        solide_oriente = solide.rotate(Axis.X, rx)
        solide_oriente = solide_oriente.rotate(Axis.Y, ry)
        solide_oriente = solide_oriente.rotate(Axis.Z, rz)

    resultats: dict[str, Silhouette] = {}
    for nom in vues:
        origin, up, axe = _AXES_VUES[nom]
        vis, hid = _projeter_hlr(solide_oriente, origin, up)
        pts = _echantillonner_aretes(vis + hid, n_par_arete=6)
        if len(pts) < 3:
            resultats[nom] = Silhouette(vue=nom, axe_projection=axe, points=pts, aire_mm2=0.0)
            continue
        hull = MultiPoint(pts).convex_hull
        if isinstance(hull, Polygon):
            coords = [(float(x), float(y)) for x, y in list(hull.exterior.coords)[:-1]]
            aire = float(hull.area)
        else:
            coords = pts
            aire = 0.0
        resultats[nom] = Silhouette(vue=nom, axe_projection=axe, points=coords, aire_mm2=aire)
    return ProjectionResult(vues=resultats)


def rendre_vues_3d_png(
    solide: Part,
    vues: tuple[str, ...] = ("dessus", "cote", "devant", "iso"),
) -> bytes:
    """Rend une planche technique headless (vues HLR + isométrique) en PNG."""
    specs: dict[str, tuple[str, tuple[float, float, float], tuple[float, float, float]]] = {
        "dessus": ("Vue de dessus (XY)", (0.0, 0.0, 500.0), (0.0, 1.0, 0.0)),
        "cote": ("Vue de côté — profil (XZ)", (0.0, -500.0, 0.0), (0.0, 0.0, 1.0)),
        "devant": ("Vue de face (YZ)", (500.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
        "iso": ("Vue isométrique 3D", (350.0, -350.0, 280.0), (0.0, 0.0, 1.0)),
    }
    n = len(vues)
    ncols = 2 if n > 1 else 1
    nrows = math.ceil(n / ncols)
    fig, axes = plt.subplots(nrows, ncols, figsize=(9.0, 7.0), dpi=130)
    axes_list = list(np.atleast_1d(axes).ravel())

    for ax, nom in zip(axes_list, vues, strict=False):
        titre, origin, up = specs[nom]
        vis, hid = _projeter_hlr(solide, origin, up)
        all_x: list[float] = []
        all_y: list[float] = []

        for arete in hid:
            pts = [arete.position_at(float(t)) for t in np.linspace(0.0, 1.0, 10)]
            xs = [float(p.X) for p in pts]
            ys = [float(p.Y) for p in pts]
            ax.plot(xs, ys, color="#888888", linestyle="--", linewidth=0.9)
            all_x.extend(xs)
            all_y.extend(ys)

        for arete in vis:
            pts = [arete.position_at(float(t)) for t in np.linspace(0.0, 1.0, 12)]
            xs = [float(p.X) for p in pts]
            ys = [float(p.Y) for p in pts]
            ax.plot(xs, ys, color="#111111", linestyle="-", linewidth=1.6)
            all_x.extend(xs)
            all_y.extend(ys)

        if all_x and all_y:
            dx = max(all_x) - min(all_x)
            dy = max(all_y) - min(all_y)
            ax.set_title(f"{titre}\n({dx:.1f} × {dy:.1f} mm)", fontsize=9, fontweight="bold")
        else:
            ax.set_title(titre, fontsize=9)
        ax.set_aspect("equal", adjustable="box")
        ax.grid(True, linestyle=":", alpha=0.3)
        ax.tick_params(labelsize=7)

    for ax in axes_list[len(vues) :]:
        ax.axis("off")

    fig.suptitle("Modèle 3D reconstruit (sans trous/chanfreins — V1)", fontsize=11, fontweight="bold")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="white")
    plt.close(fig)
    return buf.getvalue()


# --- 2. Extraction des vues sur le vrai plan PDF/image ------------------------


def extraire_vues_plan(image_bytes: bytes, max_vues: int = 3) -> list[VuePlanExtraite]:
    """Isole les principales régions de vues sur l'image raster du plan (PDF/scan/photo).

    Binarisation adaptative locale (résiste aux ombres sur photo), suppression du
    cadre de page et du cartouche bas-droite, puis regroupement morphologique.
    """
    im = PILImage.open(io.BytesIO(image_bytes)).convert("L")
    w, h = im.size
    echelle = min(1.0, 900.0 / max(w, h))
    if echelle < 1.0:
        im = im.resize((int(w * echelle), int(h * echelle)), PILImage.Resampling.BILINEAR)
    arr = np.asarray(im, dtype=np.float32)
    hh, ww = arr.shape

    # Seuil adaptatif local : détecte l'encre sombre même sous éclairage irrégulier.
    fond = ndimage.uniform_filter(arr, size=41)
    encre = (fond - arr) > 18.0

    # Masque la marge extérieure (cadre de feuille / bords de photo).
    marge_y = max(4, int(0.03 * hh))
    marge_x = max(4, int(0.03 * ww))
    encre[:marge_y, :] = False
    encre[-marge_y:, :] = False
    encre[:, :marge_x] = False
    encre[:, -marge_x:] = False

    # Supprime les composantes qui traversent > 75 % de la largeur ou hauteur (cadre).
    labels_bruts, n_bruts = ndimage.label(encre)
    if n_bruts > 0:
        slices = ndimage.find_objects(labels_bruts)
        for idx, sl in enumerate(slices, start=1):
            if sl is None:
                continue
            sy, sx = sl
            bh = sy.stop - sy.start
            bw = sx.stop - sx.start
            if bw > 0.75 * ww or bh > 0.75 * hh:
                encre[labels_bruts == idx] = False

    # Masque la zone usuelle du cartouche (bas-droite).
    encre[int(0.76 * hh) :, int(0.55 * ww) :] = False

    # Fermeture morphologique pour regrouper les traits d'une même vue.
    rayon = max(5, int(0.015 * min(hh, ww)))
    structure = np.ones((rayon, rayon), dtype=bool)
    regroupe = ndimage.binary_closing(encre, structure=structure)
    regroupe = ndimage.binary_fill_holes(regroupe)

    labels, n_comp = ndimage.label(regroupe)
    if n_comp == 0:
        return []

    candidats: list[tuple[int, VuePlanExtraite]] = []
    aire_page = hh * ww
    for idx, sl in enumerate(ndimage.find_objects(labels), start=1):
        if sl is None:
            continue
        sy, sx = sl
        bh = sy.stop - sy.start
        bw = sx.stop - sx.start
        aire_bbox = bh * bw
        # Exclut le bruit minuscule et les régions quasi-pleine-page.
        if aire_bbox < 0.004 * aire_page or aire_bbox > 0.55 * aire_page:
            continue
        if bw < 20 or bh < 12:
            continue
        masque_encre = encre[sy, sx]
        if int(masque_encre.sum()) < 40:
            continue
        silhouette = ndimage.binary_fill_holes(
            ndimage.binary_dilation(masque_encre, iterations=2)
        )
        ratio = max(bw, bh) / max(1, min(bw, bh))
        candidats.append(
            (
                aire_bbox,
                VuePlanExtraite(
                    index=idx,
                    bbox=(sx.start, sy.start, sx.stop, sy.stop),
                    masque=masque_encre,
                    silhouette_remplie=silhouette,
                    ratio_aspect=float(ratio),
                ),
            )
        )

    candidats.sort(key=lambda item: item[0], reverse=True)
    return [vue for _, vue in candidats[:max_vues]]


# --- 3. Métriques 2D & recherche de rotation ----------------------------------


def _polygone_valide(points: list[tuple[float, float]]) -> Polygon | None:
    if len(points) < 3:
        return None
    poly = Polygon(points)
    if not poly.is_valid:
        poly = poly.buffer(0)
    if poly.is_empty or poly.area <= 0:
        return None
    return poly


def metrique_iou(
    poly_a: list[tuple[float, float]], poly_b: list[tuple[float, float]]
) -> float:
    """Intersection sur Union de deux polygones 2D (0.0 si vide/disjoint, 1.0 si identique)."""
    pa = _polygone_valide(poly_a)
    pb = _polygone_valide(poly_b)
    if pa is None or pb is None:
        return 0.0
    union = pa.union(pb).area
    if union <= 0:
        return 0.0
    return float(pa.intersection(pb).area / union)


def _distances_contours(
    poly_a: list[tuple[float, float]], poly_b: list[tuple[float, float]], n_ech: int = 128
) -> np.ndarray:
    pa = _polygone_valide(poly_a)
    pb = _polygone_valide(poly_b)
    if pa is None or pb is None:
        return np.array([math.inf])

    def _ech(poly: Polygon) -> np.ndarray:
        ext = poly.exterior
        dists = np.linspace(0.0, ext.length, n_ech, endpoint=False)
        return np.array([(ext.interpolate(float(d)).x, ext.interpolate(float(d)).y) for d in dists])

    pts_a = _ech(pa)
    pts_b = _ech(pb)
    d_ab, _ = KDTree(pts_b).query(pts_a)
    d_ba, _ = KDTree(pts_a).query(pts_b)
    return np.concatenate([d_ab, d_ba])


def metrique_chamfer(
    poly_a: list[tuple[float, float]], poly_b: list[tuple[float, float]]
) -> float:
    """Distance de Chamfer bidirectionnelle moyenne entre deux contours (mm)."""
    d = _distances_contours(poly_a, poly_b)
    return float(np.mean(d))


def metrique_hausdorff95(
    poly_a: list[tuple[float, float]], poly_b: list[tuple[float, float]]
) -> float:
    """Distance de Hausdorff au 95e percentile entre deux contours (mm)."""
    d = _distances_contours(poly_a, poly_b)
    return float(np.percentile(d, 95))


def _normaliser_masque(masque: np.ndarray, taille: int = 64) -> np.ndarray:
    """Centre et redimensionne un masque binaire dans une grille carrée (ratio conservé)."""
    ys, xs = np.nonzero(masque)
    if len(xs) == 0:
        return np.zeros((taille, taille), dtype=bool)
    crop = masque[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]
    ch, cw = crop.shape
    echelle = (taille - 4) / max(ch, cw)
    nw = max(1, int(round(cw * echelle)))
    nh = max(1, int(round(ch * echelle)))
    pil = PILImage.fromarray(crop.astype(np.uint8) * 255).resize(
        (nw, nh), PILImage.Resampling.NEAREST
    )
    redim = np.asarray(pil) > 127
    grille = np.zeros((taille, taille), dtype=bool)
    y0 = (taille - nh) // 2
    x0 = (taille - nw) // 2
    grille[y0 : y0 + nh, x0 : x0 + nw] = redim
    return grille


def _rasteriser_nuage_2d(pts_2d: np.ndarray, taille: int = 64) -> tuple[np.ndarray, float]:
    """Projette un nuage 2D normalisé sur une grille binaire (ratio conservé) + longueur L."""
    if len(pts_2d) == 0:
        return np.zeros((taille, taille), dtype=bool), 0.0
    mins = pts_2d.min(axis=0)
    maxs = pts_2d.max(axis=0)
    span = maxs - mins
    longueur = float(max(span[0], span[1]))
    if longueur <= 1e-6:
        return np.zeros((taille, taille), dtype=bool), 0.0
    echelle = (taille - 5) / longueur
    coords = (pts_2d - mins) * echelle
    ox = (taille - 1 - span[0] * echelle) / 2.0
    oy = (taille - 1 - span[1] * echelle) / 2.0
    xs = np.clip(np.round(coords[:, 0] + ox).astype(int), 0, taille - 1)
    ys = np.clip(np.round(coords[:, 1] + oy).astype(int), 0, taille - 1)
    grille = np.zeros((taille, taille), dtype=bool)
    grille[ys, xs] = True
    grille = ndimage.binary_dilation(grille, iterations=1)
    grille = ndimage.binary_fill_holes(grille)
    return grille, longueur


def _echantillonner_surface_solide(solide: Part, n_par_arete: int = 12) -> np.ndarray:
    """Échantillonne les sommets et arêtes du solide 3D (plus dense pour projection rapide)."""
    pts: list[tuple[float, float, float]] = []
    for arete in solide.edges():
        for t in np.linspace(0.0, 1.0, n_par_arete):
            p = arete.position_at(float(t))
            pts.append((float(p.X), float(p.Y), float(p.Z)))
    arr = np.array(pts, dtype=np.float64)
    if len(arr) > 0:
        arr = arr - arr.mean(axis=0)
    return arr


def _metriques_masques(
    masque_a: np.ndarray, masque_b: np.ndarray, longueur_mm: float
) -> MetriquePaire:
    inter = int(np.logical_and(masque_a, masque_b).sum())
    union = int(np.logical_or(masque_a, masque_b).sum())
    iou = float(inter / union) if union > 0 else 0.0

    # Contours binaires pour Chamfer et Hausdorff95 (en mm via l'échelle de la vue 3D).
    borda = np.logical_xor(masque_a, ndimage.binary_erosion(masque_a))
    bordb = np.logical_xor(masque_b, ndimage.binary_erosion(masque_b))
    pts_a = np.argwhere(borda)
    pts_b = np.argwhere(bordb)
    if len(pts_a) == 0 or len(pts_b) == 0 or longueur_mm <= 0:
        return MetriquePaire(iou=iou, chamfer_mm=999.0, hausdorff95_mm=999.0)
    d_ab, _ = KDTree(pts_b).query(pts_a)
    d_ba, _ = KDTree(pts_a).query(pts_b)
    d = np.concatenate([d_ab, d_ba])
    mm_par_px = longueur_mm / max(1.0, masque_a.shape[0] - 4.0)
    return MetriquePaire(
        iou=iou,
        chamfer_mm=float(np.mean(d) * mm_par_px),
        hausdorff95_mm=float(np.percentile(d, 95) * mm_par_px),
    )


def _meilleure_rotation_pour_vue(
    nuage_3d: np.ndarray, masque_cible: np.ndarray
) -> tuple[tuple[float, float, float], MetriquePaire]:
    """Recherche la rotation SO(3) maximisant l'IoU entre la projection 3D et la vue du plan."""
    cible = _normaliser_masque(masque_cible, taille=64)

    # Grille initiale : 6 directions orthographiques × 4 rotations dans le plan (24 poses).
    bases = [
        (0.0, 0.0),
        (90.0, 0.0),
        (-90.0, 0.0),
        (0.0, 90.0),
        (0.0, -90.0),
        (180.0, 0.0),
    ]
    meilleur_angles = (0.0, 0.0, 0.0)
    meilleur_iou = -1.0

    def _eval(angles_deg: tuple[float, float, float]) -> tuple[float, MetriquePaire]:
        rot = Rotation.from_euler("xyz", angles_deg, degrees=True)
        proj = rot.apply(nuage_3d)[:, :2]
        grille, longueur_mm = _rasteriser_nuage_2d(proj, taille=64)
        met = _metriques_masques(cible, grille, longueur_mm)
        return met.iou, met

    meilleur_met = MetriquePaire(iou=0.0, chamfer_mm=999.0, hausdorff95_mm=999.0)
    for rx, ry in bases:
        for rz in (0.0, 90.0, 180.0, 270.0):
            iou, met = _eval((rx, ry, rz))
            if iou > meilleur_iou:
                meilleur_iou = iou
                meilleur_angles = (rx, ry, rz)
                meilleur_met = met

    # Raffinement continu borné (±15°) via Powell autour du meilleur candidat.
    def _cout(x: np.ndarray) -> float:
        iou, _ = _eval((float(x[0]), float(x[1]), float(x[2])))
        return 1.0 - iou

    res = minimize(
        _cout,
        x0=np.array(meilleur_angles, dtype=np.float64),
        method="Powell",
        options={"maxiter": 20, "xtol": 2.0, "ftol": 0.01},
    )
    angles_opt = (float(res.x[0]), float(res.x[1]), float(res.x[2]))
    iou_opt, met_opt = _eval(angles_opt)
    if iou_opt > meilleur_iou:
        return angles_opt, met_opt
    return meilleur_angles, meilleur_met


def comparer_geometrique(
    plan: Plan,
    piece: PieceExtraite,
    identifiant: str,
    niveau: Literal[0, 1, 2, 3],
    perturbateur: TypePerturbation | None,
    conforme_verite: bool,
    seuil_iou: float = 0.75,
    facteur_k: float = FACTEUR_K_DEFAUT,
) -> ComparaisonResultat:
    """Approche 1 : isolation des vues sur le plan réel + recherche de rotation 3D."""
    t0 = time.perf_counter()
    try:
        solide = construire_solide_3d(piece, facteur_k=facteur_k)
        if not plan.images:
            raise ValueError("Aucune image dans le plan.")
        vues_plan = extraire_vues_plan(plan.images[0].donnees, max_vues=3)
        if not vues_plan:
            return ComparaisonResultat(
                identifiant=identifiant,
                approche="geometrique",
                niveau=niveau,
                perturbateur=perturbateur,
                conforme_verite=conforme_verite,
                metrics={},
                decision_conforme=False,
                duree_s=time.perf_counter() - t0,
                erreur="Aucune vue exploitable isolée sur le plan.",
            )
        nuage_3d = _echantillonner_surface_solide(solide)
        metriques: dict[str, MetriquePaire] = {}
        for i, vue in enumerate(vues_plan):
            _, met = _meilleure_rotation_pour_vue(nuage_3d, vue.silhouette_remplie)
            metriques[f"vue_{i + 1}"] = met

        # Décision : la meilleure vue appariée (et la moyenne des 2 meilleures) >= seuil.
        ious = sorted((m.iou for m in metriques.values()), reverse=True)
        score = float(np.mean(ious[: min(2, len(ious))]))
        return ComparaisonResultat(
            identifiant=identifiant,
            approche="geometrique",
            niveau=niveau,
            perturbateur=perturbateur,
            conforme_verite=conforme_verite,
            metrics=metriques,
            decision_conforme=score >= seuil_iou,
            duree_s=time.perf_counter() - t0,
        )
    except (ErreurGeometrie, ValueError, OSError) as exc:
        return ComparaisonResultat(
            identifiant=identifiant,
            approche="geometrique",
            niveau=niveau,
            perturbateur=perturbateur,
            conforme_verite=conforme_verite,
            metrics={},
            decision_conforme=False,
            duree_s=time.perf_counter() - t0,
            erreur=str(exc),
        )


# --- 4. Approche 2 : comparaison visuelle hybride / VLM -----------------------

_PROMPT_SYSTEME_VLM = """Tu es un ingénieur contrôle qualité en tôlerie industrielle.
On te fournit DEUX images :
1. Le plan technique 2D d'entrée (PDF, scan ou photo).
2. Les vues orthographiques (dessus, côté/profil, face) et isométrique d'un modèle 3D reconstruit.

Ta mission : vérifier si le modèle 3D correspond géométriquement à la pièce du plan.
Règles strictes :
- IGNORE complètement les trous, perçages, oblongs, chanfreins et gravures : le modèle 3D V1 ne les représente pas.
- Concentre-toi UNIQUEMENT sur la forme globale de tôle pliée : nombre de plis, angles de pliage (ex. 90° vs 120°), sens des plis (forme en L, U, Z, chapeau), proportions des ailes et largeur/longueur hors-tout (les cotes en mm sont indiquées sur les vues 3D).
- Réponds UNIQUEMENT par un objet JSON valide, sans texte autour :
{"conforme": true | false, "confiance": 0.0..1.0, "ecarts": ["..."], "explication": "..."}"""

_PROMPT_UTILISATEUR_VLM = (
    "Compare le plan technique (image 1) aux vues du modèle 3D reconstruit (image 2). "
    "Indique si le profil plié, les angles/sens de pli et les proportions générales concordent "
    "(en ignorant les trous et chanfreins)."
)


def _parser_json_vlm(texte: str) -> dict:
    """Extrait le premier objet JSON d'une réponse VLM (tolère les blocs ```json)."""
    propre = texte.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", propre, flags=re.DOTALL)
    if m:
        propre = m.group(1)
    else:
        debut = propre.find("{")
        fin = propre.rfind("}")
        if debut != -1 and fin != -1 and fin > debut:
            propre = propre[debut : fin + 1]
    return json.loads(propre)


def comparer_vlm(
    plan: Plan,
    piece: PieceExtraite,
    modele: ModeleVision,
    identifiant: str,
    niveau: Literal[0, 1, 2, 3],
    perturbateur: TypePerturbation | None,
    conforme_verite: bool,
    facteur_k: float = FACTEUR_K_DEFAUT,
) -> ComparaisonResultat:
    """Approche 2 : rendu headless des vues 3D + comparaison visuelle via ModeleVision."""
    t0 = time.perf_counter()
    try:
        solide = construire_solide_3d(piece, facteur_k=facteur_k)
        if not plan.images:
            raise ValueError("Aucune image dans le plan.")
        png_3d = rendre_vues_3d_png(solide)
        reponse = modele.generer(
            _PROMPT_SYSTEME_VLM,
            _PROMPT_UTILISATEUR_VLM,
            [plan.images[0], Image(png_3d, "image/png")],
        )
        data = _parser_json_vlm(reponse.texte)
        conforme = bool(data["conforme"])
        ecarts = [str(e) for e in data.get("ecarts", [])]
        explication = str(data.get("explication", ""))
        return ComparaisonResultat(
            identifiant=identifiant,
            approche="vlm",
            niveau=niveau,
            perturbateur=perturbateur,
            conforme_verite=conforme_verite,
            metrics={},
            decision_conforme=conforme,
            duree_s=time.perf_counter() - t0,
            cout_usd=reponse.cout_usd,
            explication_vlm=explication,
            ecarts_vlm=ecarts,
        )
    except (ErreurGeometrie, ErreurModele, ValueError, KeyError, json.JSONDecodeError) as exc:
        return ComparaisonResultat(
            identifiant=identifiant,
            approche="vlm",
            niveau=niveau,
            perturbateur=perturbateur,
            conforme_verite=conforme_verite,
            metrics={},
            decision_conforme=False,
            duree_s=time.perf_counter() - t0,
            erreur=str(exc),
        )


def comparer_piece(
    plan: Plan,
    piece: PieceExtraite,
    approche: Literal["geometrique", "vlm"],
    identifiant: str,
    niveau: Literal[0, 1, 2, 3],
    perturbateur: TypePerturbation | None,
    conforme_verite: bool,
    seuil_iou: float = 0.75,
    modele: ModeleVision | None = None,
    facteur_k: float = FACTEUR_K_DEFAUT,
) -> ComparaisonResultat:
    """Point d'entrée unifié de comparaison 3D ↔ plan pour une approche donnée."""
    if approche == "geometrique":
        return comparer_geometrique(
            plan=plan,
            piece=piece,
            identifiant=identifiant,
            niveau=niveau,
            perturbateur=perturbateur,
            conforme_verite=conforme_verite,
            seuil_iou=seuil_iou,
            facteur_k=facteur_k,
        )
    if modele is None:
        return ComparaisonResultat(
            identifiant=identifiant,
            approche="vlm",
            niveau=niveau,
            perturbateur=perturbateur,
            conforme_verite=conforme_verite,
            metrics={},
            decision_conforme=False,
            duree_s=0.0,
            erreur="Modèle VLM non fourni.",
        )
    return comparer_vlm(
        plan=plan,
        piece=piece,
        modele=modele,
        identifiant=identifiant,
        niveau=niveau,
        perturbateur=perturbateur,
        conforme_verite=conforme_verite,
        facteur_k=facteur_k,
    )


# --- 5. Perturbations contrôlées & agrégation des métriques -------------------


def perturber_piece(
    piece: PieceExtraite,
    type_perturbation: TypePerturbation,
) -> PieceExtraite:
    """Retourne une copie de ``piece`` avec exactement un défaut géométrique majeur.

    - ``angle_pli`` : décale l'angle du premier pli de ±30° (ex. 90° → 120°).
    - ``sens_pli`` : inverse le sens d'un pli (le 2e pli si ≥ 2 plis pour casser
      la forme Z↔U ; le 1er pli sinon).
    - ``longueur_aile`` : allonge la plus longue aile de +35 % (min +15 mm).
    - ``largeur`` : augmente ``encombrement.largeur`` de +35 % (min +15 mm).
    """
    copie = piece.model_copy(deep=True)
    if type_perturbation == "largeur":
        largeur = copie.encombrement.largeur.valeur
        if largeur is None or largeur <= 0:
            raise ValueError("Largeur absente : impossible de perturber la largeur.")
        copie.encombrement.largeur.valeur = round(largeur + max(15.0, 0.35 * largeur), 2)
        return copie

    if copie.profil_pliage is None:
        raise ValueError("Profil de pliage absent.")
    elements = copie.profil_pliage.elements

    if type_perturbation == "longueur_aile":
        ailes = [e for e in elements if isinstance(e, Aile)]
        if not ailes:
            raise ValueError("Aucune aile dans le profil.")
        aile = max(ailes, key=lambda a: a.longueur)
        aile.longueur = round(aile.longueur + max(15.0, 0.35 * aile.longueur), 2)
        return copie

    indices_plis = [i for i, e in enumerate(elements) if isinstance(e, Pli)]
    if not indices_plis:
        raise ValueError(f"Aucun pli : perturbation « {type_perturbation} » impossible.")

    if type_perturbation == "angle_pli":
        pli = elements[indices_plis[0]]
        assert isinstance(pli, Pli)
        nouvel_angle = pli.angle + 30.0 if pli.angle <= 145.0 else pli.angle - 30.0
        pli.angle = round(nouvel_angle, 2)
        return copie

    if type_perturbation == "sens_pli":
        # Sur 2+ plis, inverser le 2e pli transforme un Z en U (ou U en Z).
        cible = indices_plis[1] if len(indices_plis) >= 2 else indices_plis[0]
        pli = elements[cible]
        assert isinstance(pli, Pli)
        pli.sens = "bas" if pli.sens != "bas" else "haut"
        return copie

    raise ValueError(f"Perturbation inconnue : {type_perturbation}")


def calculer_metriques_etude(resultats: list[ComparaisonResultat]) -> dict[str, float | int | None]:
    """Calcule précision, rappel (détection d'erreur 3D), FPR, F1, latence et coût.

    Convention de détection d'anomalie :
    - Positif (classe cible = erreur 3D) : ``conforme_verite == False``
    - TP : erreur présente ET détectée (``decision_conforme == False``)
    - FN : erreur présente mais manquée (``decision_conforme == True``)
    - TN : pièce conforme ET acceptée (``decision_conforme == True``)
    - FP : pièce conforme mais rejetée à tort (``decision_conforme == False``)
    Les échantillons en erreur technique (``erreur is not None``) sont comptés à part.
    """
    valides = [r for r in resultats if r.erreur is None]
    erreurs = len(resultats) - len(valides)
    tp = sum(1 for r in valides if not r.conforme_verite and not r.decision_conforme)
    fn = sum(1 for r in valides if not r.conforme_verite and r.decision_conforme)
    tn = sum(1 for r in valides if r.conforme_verite and r.decision_conforme)
    fp = sum(1 for r in valides if r.conforme_verite and not r.decision_conforme)

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    rappel = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    fpr = fp / (fp + tn) if (fp + tn) > 0 else 0.0
    f1 = 2 * precision * rappel / (precision + rappel) if (precision + rappel) > 0 else 0.0

    durees = [r.duree_s for r in valides]
    couts = [r.cout_usd for r in valides if r.cout_usd is not None]
    return {
        "n_total": len(resultats),
        "n_valides": len(valides),
        "n_erreurs": erreurs,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": precision,
        "rappel": rappel,
        "taux_faux_positifs": fpr,
        "f1": f1,
        "duree_mediane_s": float(np.median(durees)) if durees else 0.0,
        "cout_total_usd": float(sum(couts)) if couts else None,
        "cout_moyen_usd": float(np.mean(couts)) if couts else None,
    }


if __name__ == "__main__":
    import sys

    from etude_extraction.comparaison3d_etude import main

    sys.exit(main())

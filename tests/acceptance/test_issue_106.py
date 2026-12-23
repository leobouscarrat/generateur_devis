"""Tests d'acceptance de l'étude de comparaison 3D ↔ plan (issue #106)."""

from __future__ import annotations

import json
from pathlib import Path

from etude_extraction.comparaison3d_etude import (
    construire_cas_etude,
    executer_etude,
    tableau_synthese,
)
from generateur_devis.llm.base import Image, ReponseModele


class _StubVLM:
    def __init__(self) -> None:
        self.nom = "stub:vlm"

    def generer(
        self, prompt_systeme: str, prompt_utilisateur: str, images: list[Image]
    ) -> ReponseModele:
        assert len(images) == 2
        return ReponseModele(
            texte=json.dumps(
                {
                    "conforme": True,
                    "confiance": 0.9,
                    "ecarts": [],
                    "explication": "Réponse stub.",
                }
            ),
            modele=self.nom,
            duree_s=0.05,
            cout_usd=0.004,
        )


def test_protocole_etude_reproductible_et_sortie_json(tmp_path: Path):
    """Exécute le protocole sur 2 plans réels Jeu A (positifs + négatifs) sans appel réseau."""
    cas = construire_cas_etude(partie="test", niveaux=(0, 2), nb_positifs=2)
    # 2 positifs + 2 × 4 négatifs = 10 cas
    assert len(cas) == 10
    assert sum(1 for c in cas if c.conforme_verite) == 2
    assert sum(1 for c in cas if not c.conforme_verite) == 8

    res1, syn1, chemin1 = executer_etude(
        cas=cas[:4],
        approches=("geometrique", "vlm"),
        seuil_iou=0.70,
        modele=_StubVLM(),
        paralleles=1,
        dossier_sortie=tmp_path,
        partie="test",
    )
    assert chemin1 is not None and chemin1.exists()
    data = json.loads(chemin1.read_text(encoding="utf-8"))
    assert set(data["syntheses"].keys()) == {"geometrique", "vlm"}
    assert len(data["resultats"]["geometrique"]) == 4
    assert len(data["resultats"]["vlm"]) == 4
    assert syn1["geometrique"]["n_valides"] == 4
    assert syn1["vlm"]["cout_total_usd"] is not None

    # Déterminisme sur l'approche géométrique
    res2, _, _ = executer_etude(
        cas=cas[:4],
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

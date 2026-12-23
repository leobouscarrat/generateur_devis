"""Tests d'acceptance de l'étude de comparaison 3D ↔ plan (issue #106)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from etude_extraction.comparaison3d_etude import (
    construire_cas_etude,
    executer_etude,
    tableau_synthese,
)
from generateur_devis.llm.base import Image, ReponseModele


class _StubVLM:
    """Stub déterministe rejouant une séquence de verdicts sans appel réseau."""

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


def test_protocole_etude_reproductible_et_sortie_json(tmp_path: Path):
    """Exécute le protocole sur 2 plans réels Jeu A (positifs + négatifs) sans appel réseau."""
    cas = construire_cas_etude(partie="test", niveaux=(0, 2), nb_positifs=2)
    # 2 positifs + 2 × 4 négatifs = 10 cas
    assert len(cas) == 10
    assert sum(1 for c in cas if c.conforme_verite) == 2
    assert sum(1 for c in cas if not c.conforme_verite) == 8

    # Sous-ensemble : 1 positif (index 0) + 3 négatifs (index 1..3)
    echantillon = cas[:4]
    assert echantillon[0].conforme_verite is True
    assert all(not c.conforme_verite for c in echantillon[1:])

    stub = _StubVLM(verdicts=[True, False, False, False])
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
    assert len(data["resultats"]["geometrique"]) == 4
    assert len(data["resultats"]["vlm"]) == 4

    # Vérification des verdicts individuels et métriques agrégées VLM
    assert res1["vlm"][0].decision_conforme is True
    assert all(r.decision_conforme is False for r in res1["vlm"][1:])
    vlm_s = syn1["vlm"]
    assert vlm_s["n_valides"] == 4
    assert (vlm_s["tp"], vlm_s["fp"], vlm_s["fn"], vlm_s["tn"]) == (3, 0, 0, 1)
    assert vlm_s["precision"] == pytest.approx(1.0)
    assert vlm_s["rappel"] == pytest.approx(1.0)
    assert vlm_s["taux_faux_positifs"] == pytest.approx(0.0)
    assert vlm_s["f1"] == pytest.approx(1.0)
    assert vlm_s["duree_mediane_s"] > 0.0
    assert vlm_s["cout_total_usd"] == pytest.approx(0.016)

    # Vérification des métriques agrégées géométriques (présentes et bornées)
    geo_s = syn1["geometrique"]
    assert geo_s["n_valides"] == 4
    assert geo_s["tp"] + geo_s["fp"] + geo_s["fn"] + geo_s["tn"] == 4
    assert 0.0 <= geo_s["precision"] <= 1.0
    assert 0.0 <= geo_s["rappel"] <= 1.0
    assert 0.0 <= geo_s["taux_faux_positifs"] <= 1.0
    assert 0.0 <= geo_s["f1"] <= 1.0
    assert geo_s["duree_mediane_s"] > 0.0

    # Déterminisme sur l'approche géométrique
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

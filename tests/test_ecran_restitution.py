"""Tests d'écran Streamlit : restitution, marge et émission de devis.

Couvre le parcours bout en bout validation → restitution → émission (historique
+ PDF client), le recalcul des alertes de contrôle prix et les bornes/saisie en %
de la marge (regroupe les anciens tests #54, #62, #102).
"""

from __future__ import annotations

import pytest
from _ecran_helpers import (
    fabrique_base_memoire,
    ouvrir_restitution,
    piece_support_complete,
)
from sqlalchemy import select
from streamlit.testing.v1 import AppTest

from generateur_devis.controles_prix import evaluer_controles_prix
from generateur_devis.data.tables import HistoriqueDevis
from generateur_devis.ui.app import CLE_DEVIS, CLE_RESULTAT


def _champ_marge(at: AppTest):
    return next(n for n in at.number_input if n.label == "Marge (%)")


def _appliquer_marge(at: AppTest, pourcentage: float) -> None:
    _champ_marge(at).set_value(pourcentage)
    next(b for b in at.button if b.label == "Appliquer la marge").click().run()
    assert not at.exception, [e.value for e in at.exception]


def _bouton_emettre(at: AppTest):
    return next(b for b in at.button if "Émettre le devis" in b.label)


def test_parcours_emission_sans_flan_au_depot(monkeypatch):
    """Dépôt sans matière → validation S235JR → émission : flan et historique complets."""
    fabrique = fabrique_base_memoire(monkeypatch)
    at = ouvrir_restitution(piece_support_complete())

    devis = at.session_state[CLE_DEVIS]
    assert devis.flan.largeur_mm == pytest.approx(60.0)
    assert devis.flan.longueur_developpee_mm == pytest.approx(74.8, abs=0.1)

    _bouton_emettre(at).click().run()

    assert not at.exception, [e.value for e in at.exception]
    assert not at.error
    assert at.session_state[CLE_DEVIS].statut == "emis"
    assert "pdf_client" in at.session_state
    with fabrique() as session:
        ligne = session.scalar(select(HistoriqueDevis).where(HistoriqueDevis.id == devis.id))
    assert ligne is not None
    assert ligne.matiere_id == "S235JR"
    assert ligne.flan_w_mm == pytest.approx(60.0)
    assert ligne.flan_l_mm == pytest.approx(74.8, abs=0.1)
    assert ligne.masse_kg == pytest.approx(0.0705, abs=0.001)


def test_alertes_controle_prix_recalculees_apres_hausse_marge(monkeypatch):
    """Marge portée à 90 % (avec plafond relevé) : les alertes de contrôle prix suivent."""
    fabrique = fabrique_base_memoire(monkeypatch, parametres={"marge_max": "0.95"})
    at = ouvrir_restitution(piece_support_complete())
    assert at.session_state[CLE_RESULTAT].alertes_controles == []

    _appliquer_marge(at, 90.0)

    devis = at.session_state[CLE_DEVIS]
    assert devis.marge == pytest.approx(0.90)
    with fabrique() as session:
        attendues = evaluer_controles_prix(
            devis.chiffrage, devis.piece_validee, devis.flan, devis.matiere_id, session
        )
    assert any(a.regle == "prix_au_kg" for a in attendues)
    assert len(at.warning) >= len(attendues)


@pytest.mark.parametrize("saisie", [150.0, 99.9, 60.1, -1.0])
def test_marge_hors_plage_refusee_et_champ_remis(monkeypatch, saisie):
    fabrique_base_memoire(monkeypatch, parametres={"marge_defaut": "0.25"})
    at = ouvrir_restitution()
    devis = at.session_state[CLE_DEVIS]
    prix = [p.prix_unitaire_eur for p in devis.chiffrage.paliers]
    nb_modifications = len(devis.modifications)

    _appliquer_marge(at, saisie)

    assert at.error
    assert _champ_marge(at).value == pytest.approx(25.0)
    devis = at.session_state[CLE_DEVIS]
    assert devis.marge == pytest.approx(0.25)
    assert [p.prix_unitaire_eur for p in devis.chiffrage.paliers] == prix
    assert len(devis.modifications) == nb_modifications
    assert not _bouton_emettre(at).disabled


@pytest.mark.parametrize("pourcentage", [0.0, 40.0, 60.0])
def test_marge_valide_appliquee_en_pourcentage(monkeypatch, pourcentage):
    fabrique_base_memoire(monkeypatch, parametres={"marge_defaut": "0.25"})
    at = ouvrir_restitution()

    _appliquer_marge(at, pourcentage)

    assert not at.error
    devis = at.session_state[CLE_DEVIS]
    attendue = pourcentage / 100.0
    assert devis.marge == pytest.approx(attendue)
    assert _champ_marge(at).value == pytest.approx(pourcentage)
    palier = devis.palier_commande()
    assert palier.prix_unitaire_eur == pytest.approx(
        palier.cout_unitaire_eur / (1.0 - attendue), rel=1e-9
    )
    assert not _bouton_emettre(at).disabled
    if pourcentage == 0.0:
        assert at.warning


def test_marge_identique_non_journalisee(monkeypatch):
    fabrique_base_memoire(monkeypatch, parametres={"marge_defaut": "0.25"})
    at = ouvrir_restitution()
    nb_modifications = len(at.session_state[CLE_DEVIS].modifications)

    _appliquer_marge(at, 25.0)

    assert not at.error
    assert len(at.session_state[CLE_DEVIS].modifications) == nb_modifications


def _origine_marge(at: AppTest) -> str:
    textes = [c.value for c in at.caption if "Origine de la marge" in c.value]
    assert len(textes) == 1, [c.value for c in at.caption]
    return textes[0]


@pytest.mark.parametrize(
    ("client_id", "attendus", "a_confirmer"),
    [
        ("CLI001", ["marge spécifique du client Client Alpha", "18 %"], False),
        ("CLI004", ["paramètre marge_defaut", "Client Delta", "25 %"], True),
        (None, ["paramètre marge_defaut", "aucun client", "25 %"], True),
    ],
)
def test_origine_de_la_marge_pre_remplie(monkeypatch, client_id, attendus, a_confirmer):
    """#105 : sous le champ Marge, l'origine (client nommé ou marge_defaut à confirmer)."""
    fabrique_base_memoire(monkeypatch, parametres={"marge_defaut": "0.25"})
    at = ouvrir_restitution(client_id=client_id)

    origine = _origine_marge(at)
    for attendu in attendus:
        assert attendu in origine
    assert ("⚠️" in origine and "à confirmer" in origine) == a_confirmer

    _appliquer_marge(at, 30.0)

    origine = _origine_marge(at)
    assert "modifiée par testeur" in origine
    assert attendus[0] in origine


@pytest.mark.parametrize("marge_defaut", ["0.97", "-0.1"])
def test_marge_administree_hors_plage_bloque_emission_sans_plantage(monkeypatch, marge_defaut):
    """Marge en vigueur hors plage : pas de plantage widget, erreur et émission bloquée."""
    fabrique_base_memoire(monkeypatch, parametres={"marge_defaut": marge_defaut})
    at = ouvrir_restitution()

    champ = _champ_marge(at)
    assert champ.value == pytest.approx(float(marge_defaut) * 100)
    assert champ.min is None
    assert champ.max is None
    assert at.error
    assert _bouton_emettre(at).disabled

    _appliquer_marge(at, 30.0)

    assert not at.error
    assert at.session_state[CLE_DEVIS].marge == pytest.approx(0.30)
    assert not _bouton_emettre(at).disabled

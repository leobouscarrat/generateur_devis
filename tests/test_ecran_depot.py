"""Tests d'écran Streamlit : dépôt du plan, contexte commercial et garde-fous d'écran.

Couvre : configuration Streamlit (magic désactivé, tracebacks masqués, aucune
chaîne isolée), saisie/normalisation des quantités, fichiers illisibles ou
non-plans, modèle d'IA mal configuré, matière choisie au dépôt et reprise
d'extraction sans nouvel appel IA (regroupe #55, #60, #63, #64 dépôt, #68, #92, #101).
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

import pymupdf
import pytest
from _ecran_helpers import (
    fabrique_base_memoire,
    lancer_app_devis,
    piece_equerre_simple,
    piece_support_complete,
)
from streamlit.testing.v1 import AppTest

from generateur_devis.extraction import ResultatExtraction
from generateur_devis.schema.piece import Anomalie
from generateur_devis.ui import app as app_module
from generateur_devis.ui import pipeline
from generateur_devis.ui.app import CLE_CONTEXTE, CLE_DEVIS, CLE_RESULTAT, parser_quantites
from generateur_devis.ui.pipeline import ResultatDevis

RACINE = Path(__file__).resolve().parents[1]
ECRANS = [
    RACINE / "src/generateur_devis/ui/app.py",
    RACINE / "src/generateur_devis/ui/admin.py",
]
LIBELLE_QUANTITES = "Quantités (séparées par des virgules)"


def _pdf_factice(texte: str = "SUPPORT") -> bytes:
    with pymupdf.open() as doc:
        doc.new_page().insert_text((72, 72), texte)
        return doc.tobytes()


def _interdit(*args, **kwargs):
    raise AssertionError("modèle appelé alors que le dépôt aurait dû bloquer avant")


def _deposer_fichier(fichier: tuple[str, bytes, str]) -> AppTest:
    at = AppTest.from_function(lancer_app_devis, default_timeout=30).run()
    at.file_uploader[0].set_value(fichier).run()
    next(b for b in at.button if b.label == "Lancer l'analyse").click().run()
    return at


def _verifier_reste_sur_depot_sans_fuite(at: AppTest) -> None:
    assert not at.exception, [e.value for e in at.exception]
    assert at.title[0].value == "Nouveau devis — dépôt du plan"
    assert at.error
    assert CLE_RESULTAT not in at.session_state
    assert any(b.label == "Lancer l'analyse" for b in at.button)
    for elem in (*at.error, *at.warning, *at.exception):
        assert "/tmp" not in elem.value
        assert ".hermes" not in elem.value
        assert "Traceback" not in elem.value
        assert ".py" not in elem.value


# --- Garde-fous Streamlit (#63, #101) -----------------------------------------


def test_config_streamlit_desactive_magic_et_tracebacks():
    config = tomllib.loads((RACINE / ".streamlit/config.toml").read_text(encoding="utf-8"))
    assert config["runner"]["magicEnabled"] is False
    assert config["client"]["showErrorDetails"] == "none"


@pytest.mark.parametrize("ecran", ECRANS, ids=lambda p: p.name)
def test_aucune_chaine_isolee_au_niveau_module(ecran: Path):
    """Hors docstring du module, aucune chaîne isolée au niveau module d'un écran."""
    arbre = ast.parse(ecran.read_text(encoding="utf-8"))
    isolees = [
        noeud.lineno
        for noeud in arbre.body[1:]
        if isinstance(noeud, ast.Expr)
        and isinstance(noeud.value, ast.Constant)
        and isinstance(noeud.value.value, str)
    ]
    assert isolees == [], f"chaînes isolées lignes {isolees}"


def test_ecran_devis_sans_docstring_affichee():
    at = AppTest.from_file(str(ECRANS[0]), default_timeout=30).run()
    assert not at.exception, [e.value for e in at.exception]
    assert at.title[0].value == "Nouveau devis — dépôt du plan"
    assert not any("Libellé affiché" in m.value for m in at.markdown)


# --- Quantités & formatage prix provisoire (#60) ------------------------------


@pytest.mark.parametrize(
    ("saisie", "attendu"),
    [("10, 1, 10", "Paliers retenus : 1, 10"), ("10,,20", "Paliers retenus : 10, 20")],
)
def test_depot_quantites_normalisees(monkeypatch, saisie, attendu):
    fabrique_base_memoire(monkeypatch)
    at = AppTest.from_function(lancer_app_devis, default_timeout=30).run()
    next(t for t in at.text_input if t.label == LIBELLE_QUANTITES).set_value(saisie).run()
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error
    assert any(attendu in c.value for c in at.caption)


def test_depot_quantites_invalides_bloque_analyse(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    at = AppTest.from_function(lancer_app_devis, default_timeout=30).run()
    next(t for t in at.text_input if t.label == LIBELLE_QUANTITES).set_value("10, 0").run()
    assert at.error
    assert next(b for b in at.button if b.label == "Lancer l'analyse").disabled


def test_prix_provisoire_et_vue_client_deux_decimales(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    at = AppTest.from_function(lancer_app_devis, default_timeout=30)
    at.session_state[CLE_RESULTAT] = ResultatDevis(piece=piece_equerre_simple(), matiere_id=None)
    at.session_state[CLE_CONTEXTE] = {
        "client_id": None,
        "quantites": parser_quantites("10, 1, 10"),
        "nom_modele": "test",
    }
    at.run()
    matiere = next(s for s in at.selectbox if s.label == "Matière")
    matiere.set_value(next(o for o in matiere.options if o.startswith("S235JR"))).run()

    assert next(s for s in at.selectbox if s.label == "Quantité commandée").options == ["1", "10"]
    df = at.table[0].value
    assert list(df["Quantité"]) == [1, 10]
    for col in ("Coût unitaire (€)", "Prix unitaire (€)"):
        assert all(isinstance(v, str) and re.fullmatch(r"\d+\.\d{2}", v) for v in df[col])

    next(t for t in at.text_input if t.label.startswith("Votre nom")).set_value("testeur").run()
    next(b for b in at.button if b.label == "Valider la pièce").click().run()
    vue_client = at.dataframe[0].value
    assert list(vue_client["quantite"]) == [1, 10]
    for col in ("prix_unitaire_eur", "prix_total_eur"):
        assert all(isinstance(v, str) and re.fullmatch(r"\d+\.\d{2}", v) for v in vue_client[col])


# --- Fichiers illisibles, non-plans et modèle mal configuré (#63, #64, #92) ---


@pytest.mark.parametrize(
    "fichier",
    [("vide.pdf", b"", "application/pdf"), ("faux.pdf", b"hello world", "application/pdf")],
)
def test_depot_fichier_illisible_reste_sur_depot(monkeypatch, fichier):
    fabrique_base_memoire(monkeypatch)
    monkeypatch.setattr(pipeline, "extraire", _interdit)
    monkeypatch.setattr(pipeline, "creer_modele", _interdit)
    at = _deposer_fichier(fichier)
    _verifier_reste_sur_depot_sans_fuite(at)


def test_depot_extraction_echouee_ou_non_plan_reste_sur_depot(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    monkeypatch.setattr(pipeline, "creer_modele", lambda nom: object())

    # 1. Extraction retourne None
    monkeypatch.setattr(
        pipeline,
        "extraire",
        lambda doc, modele, **kw: ResultatExtraction("test:m", "test", None, "JSON invalide"),
    )
    _verifier_reste_sur_depot_sans_fuite(_deposer_fichier(("plan.pdf", _pdf_factice(), "application/pdf")))

    # 2. Document non-plan signalé par l'IA
    piece_non_plan = piece_support_complete("S235JR")
    piece_non_plan.anomalies = [
        Anomalie(type="illisible", champ="document", description="Le document est un devis.")
    ]
    monkeypatch.setattr(
        pipeline,
        "extraire",
        lambda doc, modele, **kw: ResultatExtraction("test:m", "test", piece_non_plan, None),
    )
    _verifier_reste_sur_depot_sans_fuite(
        _deposer_fichier(("devis.pdf", _pdf_factice("DEVIS"), "application/pdf"))
    )


@pytest.mark.parametrize("modele_env", ["sonnet", "openrouter:modele-x"])
def test_depot_modele_mal_configure_ou_cle_absente(monkeypatch, modele_env):
    fabrique_base_memoire(monkeypatch)
    monkeypatch.setenv("MODELE_EXTRACTION", modele_env)
    monkeypatch.setattr("generateur_devis.llm.load_dotenv", lambda *a, **k: None)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(pipeline, "extraire", _interdit)
    at = _deposer_fichier(("plan.pdf", _pdf_factice(), "application/pdf"))
    _verifier_reste_sur_depot_sans_fuite(at)


# --- Matière choisie au dépôt (#55) & reprise après rechargement (#68) --------


def test_matiere_du_depot_prioritaire_et_matiere_inconnue_bloquee(monkeypatch):
    fabrique_base_memoire(monkeypatch)

    # 1. Matière du dépôt pré-sélectionnée (même en conflit avec le plan) et validée
    at = AppTest.from_function(lancer_app_devis, default_timeout=30)
    at.session_state[CLE_RESULTAT] = ResultatDevis(
        piece=piece_support_complete("304L"), matiere_id="S235JR"
    )
    at.session_state[CLE_CONTEXTE] = {
        "client_id": None,
        "quantites": [1, 100],
        "nom_modele": "test",
        "matiere_id": "S235JR",
    }
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert next(s for s in at.selectbox if s.label == "Matière").value.startswith("S235JR")
    assert at.warning
    next(t for t in at.text_input if t.label.startswith("Votre nom")).input("Testeur").run()
    next(b for b in at.button if b.label == "Valider la pièce").click().run()
    assert at.session_state[CLE_DEVIS].matiere_id == "S235JR"

    # 2. Matière inconnue ou absente sans choix au dépôt → aucune pré-sélection, validation bloquée
    for designation in ("16 GAUGE A36 STEEL", None):
        at2 = AppTest.from_function(lancer_app_devis, default_timeout=30)
        at2.session_state[CLE_RESULTAT] = ResultatDevis(
            piece=piece_support_complete(designation), matiere_id=None
        )
        at2.session_state[CLE_CONTEXTE] = {
            "client_id": None,
            "quantites": [1, 100],
            "nom_modele": "test",
            "matiere_id": None,
        }
        at2.run()
        liste = next(s for s in at2.selectbox if s.label == "Matière")
        assert liste.value is None
        assert not [b for b in at2.button if b.label == "Valider la pièce"]


def test_reprise_extraction_et_memoire_partagee(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    memoire = app_module._memoire_extractions()
    assert isinstance(memoire, dict)
    assert app_module._memoire_extractions() is memoire

    at = AppTest.from_function(lancer_app_devis, default_timeout=30)
    at.session_state[CLE_RESULTAT] = ResultatDevis(
        piece=piece_support_complete("S235JR"), matiere_id="S235JR", extraction_reprise=True
    )
    at.session_state[CLE_CONTEXTE] = {
        "client_id": None,
        "quantites": [1, 100],
        "nom_modele": "test",
        "matiere_id": None,
    }
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert at.info
    assert at.caption

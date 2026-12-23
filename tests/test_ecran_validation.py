"""Tests d'écran Streamlit : validation humaine, unités, profil, composants et assistant IA.

Couvre l'écran de validation : composants (candidat unique / ambigu / correction
IA non masquée), conversion pouces → mm et unité non lue, champs hors bornes,
profil absent ou non alterné, rayon aberrant / rayon propre au pli, cotation du
profil, anomalies IA en tête et assistant de correction (avant/après lisible et
diffs mal formés) (regroupe #56, #57, #58, #59, #64, #65, #66, #67, #69, #72, #84).
"""

from __future__ import annotations

import json

import pytest
from _ecran_helpers import (
    fabrique_base_memoire,
    lancer_app_devis,
    piece_equerre_simple,
    piece_support_complete,
)
from streamlit.proto.WidgetStates_pb2 import WidgetState, WidgetStates
from streamlit.testing.v1 import AppTest

from generateur_devis.extraction import correction
from generateur_devis.extraction.correction import DiffCorrection, PropositionCorrection
from generateur_devis.llm.base import ReponseModele
from generateur_devis.schema.piece import (
    Aile,
    Anomalie,
    Champ,
    Composant,
    Contours,
    Encombrement,
    Matiere,
    PieceExtraite,
    Pli,
    ProfilPliage,
    Source,
    Trou,
    Unite,
)
from generateur_devis.ui.app import CLE_CONTEXTE, CLE_PROPOSITION, CLE_RESULTAT
from generateur_devis.ui.pipeline import ResultatDevis
from generateur_devis.unites import convertir_en_mm

BLOC_COMPOSANTS = "Composants & opérations"


def _ouvrir_validation(
    resultat: ResultatDevis,
    proposition: PropositionCorrection | None = None,
    quantites: list[int] | None = None,
) -> AppTest:
    at = AppTest.from_function(lancer_app_devis, default_timeout=30)
    at.session_state[CLE_RESULTAT] = resultat
    at.session_state[CLE_CONTEXTE] = {
        "client_id": None,
        "quantites": quantites or [1, 100],
        "nom_modele": "test",
    }
    if proposition is not None:
        at.session_state[CLE_PROPOSITION] = proposition
    return at.run()


def _blocs_ventilation(at: AppTest) -> list[str]:
    for tableau in at.dataframe:
        df = tableau.value
        if "Bloc" in df.columns:
            return list(df["Bloc"])
    raise AssertionError("Tableau de ventilation des coûts absent")


def _editer_tableau_composants(at: AppTest, edition: dict) -> None:
    etat = object.__getattribute__(at.session_state, "_state")
    etat = getattr(etat, "_state", etat)
    wid = etat._key_id_mapper.get_id_from_key("editeur_composants")
    etats = WidgetStates()
    etats.widgets.extend(
        [w for w in at._tree.get_widget_states().widgets if w.id != wid]
        + [WidgetState(id=wid, string_value=json.dumps(edition))]
    )
    at._run(etats)


# --- Composants (#56) ---------------------------------------------------------


def test_composants_candidat_unique_vs_ambigu(monkeypatch):
    fabrique_base_memoire(monkeypatch)

    # 1. Candidat unique (M4) → pré-sélectionné et bloc 6 chiffré
    piece_m4 = piece_support_complete("S235JR")
    piece_m4.composants = [
        Composant(designation="Écrou à sertir M4", type="ecrou_a_sertir", filetage="M4", quantite=2)
    ]
    at_m4 = _ouvrir_validation(ResultatDevis(piece=piece_m4, matiere_id="S235JR"), quantites=[100])
    assert not at_m4.exception, [e.value for e in at_m4.exception]
    assert BLOC_COMPOSANTS in _blocs_ventilation(at_m4)
    assert any(b.label == "Valider la pièce" for b in at_m4.button)

    # 2. Plusieurs candidats (M6) → avertissement non bloquant, pas de bloc 6
    piece_m6 = piece_support_complete("S235JR")
    piece_m6.composants = [
        Composant(designation="Écrou à sertir M6", type="ecrou_a_sertir", filetage="M6", quantite=2)
    ]
    at_m6 = _ouvrir_validation(ResultatDevis(piece=piece_m6, matiere_id="S235JR"), quantites=[100])
    assert not at_m6.exception, [e.value for e in at_m6.exception]
    assert at_m6.warning
    assert BLOC_COMPOSANTS not in _blocs_ventilation(at_m6)
    assert any(b.label == "Valider la pièce" for b in at_m6.button)


def test_correction_ia_composant_non_masquee_par_saisie_precedente(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    piece = piece_support_complete("S235JR")
    piece.composants = [
        Composant(designation="Écrou à sertir M6", type="ecrou_a_sertir", filetage="M6", quantite=2)
    ]
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR"), quantites=[100])
    _editer_tableau_composants(
        at,
        {
            "edited_rows": {
                "0": {"quantite": 3, "reference": "ES-M6-A — Écrou à sertir M6 (0,20 €/u)"}
            },
            "added_rows": [],
            "deleted_rows": [],
        },
    )
    cout_avant = at.table[0].value["Coût unitaire (€)"].iloc[0]

    at.session_state[CLE_PROPOSITION] = PropositionCorrection(
        diffs=[
            DiffCorrection(
                type="modification_element",
                chemin="composants[0]",
                nouvelle_valeur={"quantite": 4},
            )
        ]
    )
    at.run()
    next(b for b in at.button if "Accepter" in b.label).click().run()

    assert not at.exception, [e.value for e in at.exception]
    assert at.session_state["editeur_composants"]["edited_rows"] == {}
    assert at.table[0].value["Coût unitaire (€)"].iloc[0] != cout_avant


# --- Unités pouces → mm & unité non lue (#57) ---------------------------------


def _piece_pouces(unite: Unite | None = "in", confiance: float | None = None) -> PieceExtraite:
    return PieceExtraite(
        unites=Champ[Unite](valeur=unite, confiance=confiance),
        matiere=Matiere(
            designation=Champ[str](valeur="S235JR"), epaisseur=Champ[float](valeur=0.06)
        ),
        encombrement=Encombrement(largeur=Champ[float](valeur=2.36)),
        profil_pliage=ProfilPliage(
            cotation="exterieure",
            rayon_pliage_general=0.08,
            elements=[
                Aile(longueur=1.65),
                Pli(angle=90.0, sens="haut"),
                Aile(longueur=0.87),
                Pli(angle=90.0, sens="bas"),
                Aile(longueur=0.71),
            ],
        ),
        contours=Contours(trous=[Trou(forme="rond", diametre=0.75, quantite=2)]),
    )


def test_ecran_plan_en_pouces_converti_et_trace(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    piece, conv = convertir_en_mm(_piece_pouces(confiance=0.4))
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR", conversion=conv))

    assert not at.exception, [e.value for e in at.exception]
    assert at.info
    assert any(e.label == "Valeurs converties" for e in at.expander)
    epaisseur = next(n for n in at.number_input if n.label == "Épaisseur (mm)")
    assert epaisseur.value == pytest.approx(1.524)
    assert at.error  # 1,524 mm non disponible au stock (pas d'arrondi)
    assert at.warning  # faible confiance unité


def test_ecran_unite_non_lue_alerte_meme_formulaire_bloque(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    piece, conv = convertir_en_mm(_piece_pouces(unite=None))
    piece.matiere.epaisseur.valeur = None
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR", conversion=conv))

    assert not at.exception, [e.value for e in at.exception]
    assert at.warning
    assert not [b for b in at.button if b.label == "Valider la pièce"]
    assert not [e for e in at.expander if e.label == "Valeurs converties"]


# --- Saisie hors bornes, anomalies IA, profil absent/non alterné (#58, #59, #64, #65) ---


def test_epaisseur_hors_bornes_anomalies_en_tete_et_deblocage(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    piece = piece_support_complete("S235JR")
    piece.matiere.epaisseur.valeur = 0.06
    piece.anomalies = [
        Anomalie(type="information_manquante", champ="traitement.type", description="absent"),
        Anomalie(type="incoherence", champ=None, description="cote contredite"),
    ]
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR"))

    assert not at.exception, [e.value for e in at.exception]
    epaisseur = next(n for n in at.number_input if n.label == "Épaisseur (mm)")
    assert epaisseur.value is None
    assert len(at.warning) >= 2  # anomalies IA affichées même formulaire bloqué
    assert at.error
    assert not [b for b in at.button if b.label == "Valider la pièce"]
    assert len(at.dataframe) == 2

    # Ressaisie → déblocage
    epaisseur.set_value(2.0).run()
    assert not at.exception, [e.value for e in at.exception]
    assert [b for b in at.button if b.label == "Valider la pièce"]


def test_retour_au_depot_conserve_contexte(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    piece = piece_support_complete("S235JR")
    piece.matiere.epaisseur.valeur = 0.06
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR"))

    retours = [b for b in at.button if b.label == "Retour au dépôt"]
    assert len(retours) == 1
    retours[0].click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert CLE_RESULTAT not in at.session_state
    assert CLE_CONTEXTE in at.session_state


@pytest.mark.parametrize("cas", ["profil_absent", "profil_non_alterne"])
def test_profil_invalide_bloque_proprement_sans_plantage(monkeypatch, cas):
    fabrique_base_memoire(monkeypatch)
    piece = piece_support_complete("S235JR")
    if cas == "profil_absent":
        piece.profil_pliage = None
    else:
        assert piece.profil_pliage is not None
        piece.profil_pliage.elements = [
            Aile(longueur=42.0),
            Aile(longueur=22.0),
            Pli(angle=90.0, sens="haut"),
            Aile(longueur=18.0),
        ]
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR"))

    assert not at.exception, [e.value for e in at.exception]
    assert at.error
    assert not [b for b in at.button if b.label == "Valider la pièce"]
    assert len(at.dataframe) == 2


# --- Rayon aberrant, rayon propre au pli, cotation (#66, #69, #72) ------------


def test_rayon_aberrant_bloque_puis_correction_debloque(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    piece = piece_support_complete("S235JR")
    assert piece.profil_pliage is not None
    piece.profil_pliage.rayon_pliage_general = 50.0
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR"))

    assert not at.exception, [e.value for e in at.exception]
    assert at.error
    assert at.warning
    assert at.info  # vraie raison de l'absence de 3D (pas « Pas de profil »)
    assert not any("Pas de profil de pliage" in i.value for i in at.info)
    valider = [b for b in at.button if b.label == "Valider la pièce"]
    assert all(b.disabled for b in valider)

    next(n for n in at.number_input if n.label == "Rayon de pliage général (mm)").set_value(2.0).run()
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error
    assert any(c.value == "Prix provisoire" for c in at.caption)


def test_rayon_propre_au_pli_declenche_alerte_faisabilite(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    piece = piece_equerre_simple("S235JR")
    assert piece.profil_pliage is not None
    piece.profil_pliage.elements[1] = Pli(angle=90.0, sens="haut", rayon_interieur=1.0)
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR"))

    assert not at.exception, [e.value for e in at.exception]
    assert at.warning
    assert [b for b in at.button if b.label == "Valider la pièce"]


def test_cotation_inconnue_bloque_puis_choix_debloque(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    piece = piece_support_complete("S235JR")
    assert piece.profil_pliage is not None
    piece.profil_pliage.cotation = "inconnue"
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR"))

    assert not at.exception, [e.value for e in at.exception]
    selecteur = next(s for s in at.selectbox if s.label == "Cotes du profil")
    assert selecteur.value is None
    assert at.error
    assert not [b for b in at.button if b.label == "Valider la pièce"]

    selecteur.select("exterieure").run()
    assert not at.exception, [e.value for e in at.exception]
    assert [b for b in at.button if b.label == "Valider la pièce"]


# --- Assistant de correction : avant/après lisible & diffs mal formés (#67, #84) ---


def test_assistant_avant_apres_lisible_sans_jargon_technique(monkeypatch):
    fabrique_base_memoire(monkeypatch)
    piece = piece_equerre_simple("S235JR")
    piece.composants = [
        Composant(
            designation="CRIMPING NUTS M6",
            type="ecrou_a_sertir",
            filetage="M6",
            quantite=2,
            confiance=0.9,
            source=Source(page=1, zone=(0.1, 0.2, 0.3, 0.4)),
        )
    ]
    prop = PropositionCorrection(
        diffs=[
            DiffCorrection(
                type="modification_element",
                chemin="composants[0]",
                nouvelle_valeur={"quantite": 4},
                justification="4 écrous",
            )
        ]
    )
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR"), proposition=prop)

    assert not at.exception, [e.value for e in at.exception]
    tableaux = [t.value for t in at.table if "Justification" in t.value.columns]
    assert len(tableaux) == 1
    cellules = [str(v) for ligne in tableaux[0].itertuples(index=False) for v in ligne]
    for interdit in ("confiance", "source", "composants[0]", "{"):
        assert not any(interdit in c for c in cellules)
    assert not next(b for b in at.button if b.label == "✅ Accepter").disabled


@pytest.mark.parametrize(
    "diff",
    [
        DiffCorrection(
            type="modification_element",
            chemin="profil_pliage.elements[0]",
            nouvelle_valeur={"sens": "haut"},
        ),
        DiffCorrection(
            type="remplacement",
            chemin="matiere.designation.valeur",
            nouvelle_valeur={"nuance": "DC01"},
        ),
    ],
    ids=["profil_absent", "designation_non_scalaire"],
)
def test_assistant_diff_mal_forme_refuse_sans_plantage(monkeypatch, diff):
    fabrique_base_memoire(monkeypatch)
    piece = PieceExtraite(
        matiere=Matiere(
            designation=Champ[str](valeur="S235JR"), epaisseur=Champ[float](valeur=2.0)
        ),
        encombrement=Encombrement(largeur=Champ[float](valeur=60.0)),
    )
    at = _ouvrir_validation(
        ResultatDevis(piece=piece, matiere_id="S235JR"),
        proposition=PropositionCorrection(diffs=[diff]),
    )
    assert not at.exception, [e.value for e in at.exception]
    assert at.error
    assert next(b for b in at.button if b.label == "✅ Accepter").disabled


def test_assistant_proposition_inapplicable_rejetee_avant_affichage(monkeypatch):
    fabrique_base_memoire(monkeypatch)

    class FauxModele:
        nom = "test:correction"

        def generer(self, systeme, message, images):
            texte = json.dumps(
                {
                    "diffs": [
                        {
                            "type": "modification_element",
                            "chemin": "profil_pliage.elements[1]",
                            "nouvelle_valeur": {"sens": "haut"},
                        }
                    ]
                }
            )
            return ReponseModele(texte=texte, modele=self.nom, duree_s=0.0)

    monkeypatch.setattr(correction, "creer_modele", lambda nom: FauxModele())
    piece = PieceExtraite(
        matiere=Matiere(
            designation=Champ[str](valeur="S235JR"), epaisseur=Champ[float](valeur=2.0)
        ),
        encombrement=Encombrement(largeur=Champ[float](valeur=60.0)),
    )
    at = _ouvrir_validation(ResultatDevis(piece=piece, matiere_id="S235JR"))
    at.text_area(key="texte_correction").input("le pli monte").run()
    next(b for b in at.button if b.label == "Proposer une correction").click()
    at.run()

    assert not at.exception, [e.value for e in at.exception]
    assert at.error
    assert CLE_PROPOSITION not in at.session_state

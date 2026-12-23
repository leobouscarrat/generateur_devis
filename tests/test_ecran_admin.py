"""Tests d'écran Streamlit : administration des référentiels.

Couvre l'écran d'administration connecté : absence de champ modèle libre,
proposition vide ou invalide, avertissement de rechargement, application +
persistance du message de succès, refus à l'application, consultation des
référentiels sans IA et ligne disparue (regroupe #79, #93, #94, #98).
"""

from __future__ import annotations

import pytest
from _ecran_helpers import fabrique_base_memoire, lancer_app_admin
from streamlit.testing.v1 import AppTest

from generateur_devis.admin_agent import ModificationAdmin, PropositionAdmin
from generateur_devis.data.tables import BorneControle, Matiere, Parametre
from generateur_devis.ui.admin import CLE_AUTEUR, CLE_PROPOSITION_ADMIN


def _ouvrir_admin(proposition: PropositionAdmin | None = None, auteur: str = "methodes") -> AppTest:
    at = AppTest.from_function(lancer_app_admin, default_timeout=30)
    at.session_state[CLE_AUTEUR] = auteur
    if proposition is not None:
        at.session_state[CLE_PROPOSITION_ADMIN] = proposition
    return at.run()


def _libelles_boutons(at: AppTest) -> list[str]:
    return [b.label for b in at.button]


def _liste_tables(at: AppTest):
    return next(s for s in at.selectbox if s.label == "Table")


def test_ecran_admin_sans_champ_modele_et_modele_invalide_sans_traceback(monkeypatch):
    """Aucun champ « Modèle de l'agent » ; un modèle mal configuré affiche une erreur sans traceback."""
    fabrique_base_memoire(monkeypatch, cible_admin=True)
    monkeypatch.setenv("MODELE_EXTRACTION", "modele-qui-nexiste-pas")
    at = _ouvrir_admin()

    assert not at.exception, [e.value for e in at.exception]
    assert all(t.label != "Modèle de l'agent" for t in at.text_input)
    assert "Proposer la modification" in _libelles_boutons(at)

    at.text_area[0].input("le S235JR passe à 1,25 €/kg").run()
    next(b for b in at.button if b.label == "Proposer la modification").click().run()

    assert not at.exception, [e.value for e in at.exception]
    assert len(at.error) == 1
    assert ".py" not in at.error[0].value
    assert "Proposer la modification" in _libelles_boutons(at)


@pytest.mark.parametrize(
    "remarque",
    ["La table historique_devis n'est pas administrable.", None],
    ids=["avec_remarque", "sans_remarque"],
)
def test_proposition_vide_retour_saisie(monkeypatch, remarque):
    fabrique_base_memoire(monkeypatch, cible_admin=True)
    at = _ouvrir_admin(PropositionAdmin(modifications=[], remarque=remarque))

    assert not at.exception, [e.value for e in at.exception]
    assert at.info
    libelles = _libelles_boutons(at)
    assert "✅ Accepter et appliquer" not in libelles
    assert "❌ Refuser" not in libelles
    assert "Nouvelle demande" in libelles

    next(b for b in at.button if b.label == "Nouvelle demande").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert CLE_PROPOSITION_ADMIN not in at.session_state
    assert "Proposer la modification" in _libelles_boutons(at)


def test_proposition_applicable_acceptation_et_persistance_succes(monkeypatch):
    """Proposition valide : avertissement visible, application écrite en base, succès affiché une fois."""
    fabrique = fabrique_base_memoire(monkeypatch, cible_admin=True)
    proposition = PropositionAdmin(
        modifications=[
            ModificationAdmin(
                type="mise_a_jour",
                table="parametres",
                ligne_id="marge_defaut",
                champ="valeur",
                valeur="0.3",
                justification="Marge portée à 30 %.",
            )
        ]
    )
    at = _ouvrir_admin(proposition)

    assert not at.exception, [e.value for e in at.exception]
    assert at.caption
    libelles = _libelles_boutons(at)
    assert "✅ Accepter et appliquer" in libelles
    assert "❌ Refuser" in libelles

    next(b for b in at.button if b.label == "✅ Accepter et appliquer").click().run()

    assert not at.exception, [e.value for e in at.exception]
    assert at.success
    assert "Proposer la modification" in _libelles_boutons(at)
    with fabrique() as session:
        assert float(session.get(Parametre, "marge_defaut").valeur) == pytest.approx(0.3)
    # Le message de succès n'est affiché qu'une fois.
    at.run()
    assert list(at.success) == []


def test_refus_revalidation_a_l_application_sans_ecriture(monkeypatch):
    fabrique = fabrique_base_memoire(monkeypatch, cible_admin=True)
    with fabrique() as session:
        prix_avant = session.get(Matiere, "S235JR").prix_eur_kg

    proposition = PropositionAdmin(
        modifications=[
            ModificationAdmin(
                type="mise_a_jour",
                table="matieres",
                ligne_id="S235JR",
                champ="prix_eur_kg",
                valeur=-1.0,
                justification="prix négatif",
            )
        ]
    )
    at = _ouvrir_admin(proposition)
    next(b for b in at.button if b.label == "✅ Accepter et appliquer").click().run()

    assert not at.exception, [e.value for e in at.exception]
    assert at.error
    with fabrique() as session:
        assert session.get(Matiere, "S235JR").prix_eur_kg == prix_avant


def test_proposition_ligne_disparue_retour_saisie_sans_plantage(monkeypatch):
    fabrique_base_memoire(monkeypatch, cible_admin=True)
    proposition = PropositionAdmin(
        modifications=[
            ModificationAdmin(
                type="mise_a_jour",
                table="matieres",
                ligne_id="MATIERE_RETIREE",
                champ="prix_eur_kg",
                valeur=1.25,
                justification="ligne absente",
            )
        ]
    )
    at = _ouvrir_admin(proposition)

    assert not at.exception, [e.value for e in at.exception]
    assert at.error
    libelles = _libelles_boutons(at)
    assert "✅ Accepter et appliquer" not in libelles
    assert "Nouvelle demande" in libelles

    next(b for b in at.button if b.label == "Nouvelle demande").click().run()
    assert CLE_PROPOSITION_ADMIN not in at.session_state
    assert "Proposer la modification" in _libelles_boutons(at)


def test_consultation_referentiels_sans_ia(monkeypatch):
    """Consultation en lecture seule : libellés lisibles, valeurs en vigueur, table vide et pendant une proposition."""
    fabrique = fabrique_base_memoire(monkeypatch, cible_admin=True)
    at = _ouvrir_admin(auteur="acheteur")

    assert not at.exception, [e.value for e in at.exception]
    liste = _liste_tables(at)
    assert "Matières" in liste.options
    assert "matieres" not in liste.options
    assert all("historique" not in o.lower() for o in liste.options)

    liste.select("matieres").run()
    df = at.dataframe[0].value
    s235 = df[df["id"] == "S235JR"].iloc[0]
    assert s235["prix_eur_kg"] == "1.10"

    # Table vide → info sans erreur
    with fabrique() as session:
        session.query(BorneControle).delete()
        session.commit()
    _liste_tables(at).select("bornes_controle").run()
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error
    assert at.info

    # Consultable pendant une proposition en attente
    prop = PropositionAdmin(
        modifications=[
            ModificationAdmin(
                type="mise_a_jour",
                table="matieres",
                ligne_id="S235JR",
                champ="prix_eur_kg",
                valeur=1.25,
            )
        ]
    )
    at_prop = _ouvrir_admin(prop, auteur="acheteur")
    _liste_tables(at_prop).select("postes").run()
    assert not at_prop.exception, [e.value for e in at_prop.exception]
    assert "✅ Accepter et appliquer" in _libelles_boutons(at_prop)
    postes = at_prop.dataframe[1].value
    assert postes[postes["id"] == "LASER_3KW"].iloc[0]["taux_horaire_eur_h"] == "120.00"

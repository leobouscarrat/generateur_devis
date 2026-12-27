"""Helpers partagés pour les tests d'écran Streamlit (AppTest).

Préfixé par ``_`` pour ne pas être collecté par pytest. Fournit une base SQLite
en mémoire seedée (``StaticPool`` partagé avec le thread AppTest) et les pièces
de référence afin d'éviter la duplication entre les modules ``test_ecran_*.py``.
"""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from streamlit.testing.v1 import AppTest

from generateur_devis.data.seed import seed
from generateur_devis.data.tables import Base, Parametre
from generateur_devis.schema.piece import (
    Aile,
    Champ,
    CoinCoupe,
    Contours,
    Encombrement,
    Matiere,
    PieceExtraite,
    Pli,
    ProfilPliage,
    Trou,
)
from generateur_devis.ui import admin as admin_module
from generateur_devis.ui import app as app_module
from generateur_devis.ui.app import CLE_CONTEXTE, CLE_RESULTAT
from generateur_devis.ui.pipeline import ResultatDevis


def fabrique_base_memoire(
    monkeypatch,
    *,
    cible_admin: bool = False,
    parametres: dict[str, str] | None = None,
) -> sessionmaker[Session]:
    """Crée une base SQLite en mémoire seedée et la branche sur ``app`` (et/ou ``admin``)."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    fabrique = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    with fabrique() as session:
        seed(session)
        for cle, valeur in (parametres or {}).items():
            param = session.get(Parametre, cle)
            if param is not None:
                param.valeur = valeur
        session.commit()
    monkeypatch.setattr(app_module, "get_session", fabrique)
    if cible_admin:
        monkeypatch.setattr(admin_module, "get_session", fabrique)
    return fabrique


def lancer_app_devis() -> None:
    from generateur_devis.ui.app import main

    main()


def lancer_app_admin() -> None:
    from generateur_devis.ui.admin import main

    main()


def piece_support_complete(matiere: str | None = None) -> PieceExtraite:
    """Le « SUPPORT » du §8 (Z, 2 plis 90°, R 2 mm, trous + chanfreins)."""
    return PieceExtraite(
        matiere=Matiere(
            designation=Champ[str](valeur=matiere),
            epaisseur=Champ[float](valeur=2.0),
        ),
        encombrement=Encombrement(largeur=Champ[float](valeur=60.0)),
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
        contours=Contours(
            trous=[
                Trou(forme="rond", diametre=8.75, quantite=2),
                Trou(forme="rond", diametre=7.5, quantite=2),
            ],
            coins=[
                CoinCoupe(type="chanfrein", cote1=20.0, quantite=2),
                CoinCoupe(type="chanfrein", cote1=5.0, quantite=2),
            ],
        ),
    )


def piece_equerre_simple(matiere: str | None = None) -> PieceExtraite:
    """Équerre simple (1 pli 90°, R 2 mm, épaisseur 2 mm, largeur 60 mm)."""
    return PieceExtraite(
        matiere=Matiere(
            designation=Champ[str](valeur=matiere),
            epaisseur=Champ[float](valeur=2.0),
        ),
        encombrement=Encombrement(largeur=Champ[float](valeur=60.0)),
        profil_pliage=ProfilPliage(
            cotation="exterieure",
            rayon_pliage_general=2.0,
            elements=[Aile(longueur=42.0), Pli(angle=90.0, sens="haut"), Aile(longueur=22.0)],
        ),
    )


def ouvrir_restitution(piece: PieceExtraite | None = None, client_id: str | None = None) -> AppTest:
    """Parcours dépôt sans matière → validation S235JR (Q=100) → écran Restitution."""
    at = AppTest.from_function(lancer_app_devis, default_timeout=30)
    at.session_state[CLE_RESULTAT] = ResultatDevis(
        piece=piece or piece_equerre_simple(), matiere_id=None
    )
    at.session_state[CLE_CONTEXTE] = {
        "client_id": client_id,
        "quantites": [1, 100],
        "nom_modele": "test",
    }
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    matiere = next(s for s in at.selectbox if s.label == "Matière")
    matiere.set_value(next(o for o in matiere.options if o.startswith("S235JR"))).run()
    next(t for t in at.text_input if t.label.startswith("Votre nom")).set_value("testeur").run()
    next(s for s in at.selectbox if s.label == "Quantité commandée").set_value(100).run()
    next(b for b in at.button if b.label == "Valider la pièce").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert at.title[0].value == "Restitution"
    return at

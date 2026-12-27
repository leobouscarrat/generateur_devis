"""Interface Streamlit du parcours devis (étapes 1 et 4, issues #23 et #24).

Lancement : ``uv run streamlit run src/generateur_devis/ui/app.py``.

Écran unique conditionné par ``st.session_state`` (YAGNI V1) : dépôt du plan
tant qu'il n'y a pas de résultat, validation humaine ensuite. Couche de
présentation **fine** : tout le calcul est dans ``ui.pipeline`` ; le rendu 3D
est dans ``ui.rendu3d``.
"""

from __future__ import annotations

import math
import os
import uuid
from collections.abc import Collection, MutableMapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

import pandas as pd
import streamlit as st

from generateur_devis.calcul_prix import calculer_bloc_finition
from generateur_devis.controles_prix import evaluer_controles_prix
from generateur_devis.data.acces import (
    TRAITEMENT_ID_PAR_TYPE,
    TYPE_COMPOSANT_PAR_TYPE_EXTRAIT,
    ComposantPydantic,
    get_client,
    get_parametre,
    get_traitement,
    list_clients,
    list_composants,
    list_matieres,
)
from generateur_devis.data.db import get_session
from generateur_devis.devis import (
    Devis,
    ErreurDevis,
    Modification,
    emettre,
    formater_marge,
    marge_en_pourcentage,
    marge_initiale,
    pourcentage_en_marge,
    verifier_marge,
)
from generateur_devis.extraction import ResultatExtraction
from generateur_devis.extraction.correction import (
    ErreurCorrection,
    PropositionCorrection,
    proposer_correction,
)
from generateur_devis.pdf import generer_pdf_client
from generateur_devis.schema.piece import (
    Aile,
    Champ,
    Composant,
    PieceExtraite,
    Pli,
    ProfilPliage,
    Trou,
)
from generateur_devis.ui.formatage import formater_valeur
from generateur_devis.ui.pipeline import ResultatDevis, orchestrer_devis, rechiffrer
from generateur_devis.ui.rendu3d import figure_modele_3d
from generateur_devis.ui.ventilation import lignes_trace, ventilation_couts
from generateur_devis.unites import ConversionUnites, message_unites, valeur_origine

TYPES_PLAN = ["pdf", "png", "jpg", "jpeg", "webp"]
CLE_RESULTAT = "resultat_devis"
CLE_DEVIS = "devis"
CLE_CONTEXTE = "contexte"
CLE_PIECE_CORRIGEE = "piece_corrigee"
CLE_PROPOSITION = "proposition_correction"
CLE_CORRECTIONS = "corrections_ia"
# Refus de la dernière marge saisie (affiché une fois, cf. _appliquer_marge).
CLE_MESSAGE_MARGE = "message_marge"
AVERTISSEMENT_MARGE_NULLE = "Marge 0 % : vente au prix de revient."

# Garde-fous d'UI des champs bornés : une seule source pour ``min_value=`` et
# pour la détection des valeurs initiales hors bornes (issue #58).
EPAISSEUR_MIN_MM = 0.1
LARGEUR_MIN_MM = 1.0
RAYON_MIN_MM = 0.1

# Clés purgées au retour au dépôt : état de la validation en cours + widgets à
# clé (sinon les éditions du data_editor du plan précédent sont rejouées sur le
# plan suivant). CLE_CONTEXTE (client, quantités) est conservé.
CLES_VALIDATION = (
    CLE_RESULTAT,
    CLE_PIECE_CORRIGEE,
    CLE_PROPOSITION,
    CLE_CORRECTIONS,
    "texte_en_cours",
    "texte_correction",
    "editeur_profil",
    "editeur_trous",
    "editeur_composants",
)

# Un F5 ouvre une nouvelle session Streamlit : tout l'état du devis est perdu (#68).
AVERTISSEMENT_RECHARGEMENT = (
    "Ne rechargez pas la page et n'utilisez pas le retour arrière du navigateur : "
    "le devis en cours et ses corrections seraient perdus. Utilisez « Retour au dépôt »."
)
AVERTISSEMENT_RECHARGEMENT_RESTITUTION = (
    "Ne rechargez pas la page et n'utilisez pas le retour arrière du navigateur : "
    "le devis non émis serait perdu. Émettez-le pour l'enregistrer."
)


@st.cache_resource
def _memoire_extractions() -> dict[str, ResultatExtraction]:
    """Extractions réussies, partagées par les sessions du serveur jusqu'à son
    redémarrage ; jamais sur disque (§11)."""
    return {}


@dataclass(frozen=True)
class ValeurInitiale:
    """Pré-saisie d'un champ borné et son origine, affichée sous le champ."""

    valeur: float | None  # injectée dans st.number_input(value=...) — None = vide
    origine: Literal["plan", "defaut", "absente", "hors_bornes"]
    explication: str  # toujours non vide


def _nombre_fr(valeur: float) -> str:
    """0.06 → « 0,06 » (format ``:g``, virgule décimale)."""
    return f"{valeur:g}".replace(".", ",")


def _mm_fr(valeur: float) -> str:
    """1.524 → « 1,52 » (précision d'affichage des mm, stockage exact)."""
    return formater_valeur("valeur_mm", valeur).replace(".", ",")


def valeur_initiale(
    libelle: str,
    lue: float | None,
    minimum: float,
    defaut: tuple[float, str] | None = None,
    unite: str = "mm",
    lue_sur_plan: str | None = None,
) -> ValeurInitiale:
    """Valeur à pré-saisir dans un champ borné, avec l'origine de la valeur.

    - lue >= minimum → origine ``plan`` ;
    - absente (None) avec ``defaut`` = (valeur, origine lisible) >= minimum →
      origine ``defaut``, « à confirmer » ;
    - absente sans défaut → champ vide, origine ``absente`` (bloquant) ;
    - lue (ou défaut) < minimum, <= 0 ou NaN → champ vide, origine
      ``hors_bornes`` (bloquant). Jamais remplacée par le minimum en silence,
      et une lecture aberrante ne retombe pas sur le défaut.

    ``lue_sur_plan`` : lecture d'origine quand ``lue`` vient d'une conversion
    (ex. « 0,06 in », issue #57) — affichée « 0,06 in → 1,52 mm ».
    """
    minimum_txt = f"minimum {_nombre_fr(minimum)} {unite}"
    if lue is None and defaut is None:
        return ValeurInitiale(None, "absente", f"{libelle} : non lu sur le plan, à saisir.")
    if lue is None:
        valeur, source = defaut
        desc = f"défaut atelier {_nombre_fr(valeur)} {unite} ({source})"
        if not valeur >= minimum:  # NaN compris
            return ValeurInitiale(
                None,
                "hors_bornes",
                f"{libelle} : absent du plan, {desc} hors bornes ({minimum_txt}), à saisir.",
            )
        return ValeurInitiale(valeur, "defaut", f"{libelle} : absent du plan, {desc}, à confirmer.")
    if not lue >= minimum:  # NaN compris
        lu_txt = (
            f"{lue_sur_plan} → {_mm_fr(lue)} {unite}"
            if lue_sur_plan
            else f"{_nombre_fr(lue)} {unite}"
        )
        return ValeurInitiale(
            None,
            "hors_bornes",
            f"{libelle} : valeur lue hors bornes : {lu_txt} ({minimum_txt}), à saisir.",
        )
    if lue_sur_plan:
        return ValeurInitiale(
            lue, "plan", f"{libelle} : lu sur le plan : {lue_sur_plan} → {_mm_fr(lue)} {unite}."
        )
    return ValeurInitiale(lue, "plan", f"{libelle} : lu sur le plan.")


@dataclass(frozen=True)
class MatiereInitiale:
    """Pré-sélection de la liste « Matière » et son origine (issue #55)."""

    matiere_id: str | None  # id du référentiel à pré-sélectionner ; None = liste vide
    origine: Literal["depot", "plan", "assistant", "inconnue", "absente"]
    explication: str  # toujours non vide, affichée sous la liste (⛔ si matiere_id is None)
    alerte: str | None = None  # conflit dépôt ≠ plan → ⚠️ en tête du formulaire


def matiere_initiale(
    matiere_depot: str | None,
    designation: str | None,
    ids_connus: Collection[str],
    corrigee: bool = False,
) -> MatiereInitiale:
    """Matière à pré-sélectionner : choix du dépôt, sinon désignation de la pièce si
    elle est un id du référentiel, sinon aucune. Jamais de repli sur une matière
    arbitraire. Même priorité que ``pipeline._resoudre_matiere``.

    ``designation`` : ``piece.matiere.designation.valeur`` de la pièce affichée
    (espaces retirés ; "" traité comme None). Correspondance exacte (sensible à
    la casse), comme ``get_matiere``. ``corrigee`` : True si cette désignation a
    été modifiée par l'assistant (diff accepté), pour annoncer la bonne origine.
    ``ids_connus`` : identifiants des matières du référentiel (la base).
    """
    designation = (designation or "").strip() or None
    source = "la correction de l'assistant" if corrigee else "le plan"
    prefixe = ""
    if matiere_depot is not None and matiere_depot not in ids_connus:
        prefixe = f"Choix du dépôt « {matiere_depot} » inconnu du référentiel ; "
        matiere_depot = None

    if matiere_depot is not None:
        if designation is None:
            return MatiereInitiale(
                matiere_depot, "depot", "Matière : choisie au dépôt (absente du plan)."
            )
        if designation == matiere_depot:
            return MatiereInitiale(
                matiere_depot, "depot", "Matière : choisie au dépôt, identique au plan."
            )
        return MatiereInitiale(
            matiere_depot,
            "depot",
            "Matière : choisie au dépôt.",
            f"⚠️ Matière : choix du dépôt {matiere_depot} retenu, "
            f"{source} indique « {designation} ».",
        )
    if designation is None:
        return MatiereInitiale(
            None,
            "absente",
            prefixe + "Matière : absente du plan et non choisie au dépôt : à choisir.",
        )
    if designation in ids_connus:
        if corrigee:
            return MatiereInitiale(
                designation, "assistant", prefixe + "Matière : corrigée par l'assistant."
            )
        return MatiereInitiale(designation, "plan", prefixe + "Matière : lue sur le plan.")
    lue = "corrigée par l'assistant" if corrigee else "lue sur le plan"
    return MatiereInitiale(
        None,
        "inconnue",
        prefixe + f"Matière : « {designation} » {lue}, inconnue du référentiel : à choisir.",
    )


def revenir_au_depot(etat: MutableMapping[str, object]) -> None:
    """Retire de ``etat`` (le session_state) les clés de CLES_VALIDATION."""
    for cle in CLES_VALIDATION:
        etat.pop(cle, None)


def _journaliser_correction(texte: str, proposition: PropositionCorrection, issue: str) -> None:
    """Accumule la correction proposée et son issue (injectée au Devis à la validation)."""
    st.session_state.setdefault(CLE_CORRECTIONS, []).append(
        {
            "texte": texte,
            "nb_modifications": len(proposition.diffs),
            "issue": issue,  # acceptee | refusee
        }
    )


def _ecran_assistant(piece: PieceExtraite) -> None:
    """Assistant de correction en texte libre (issue #25, architecture §9).

    L'IA propose un diff borné, affiché avant/après ; l'utilisateur accepte
    ou refuse explicitement — aucun changement sans accord.
    """
    contexte = st.session_state.get(CLE_CONTEXTE, {})
    nom_modele = contexte.get("nom_modele")

    with st.expander("✏️ Corriger en texte libre (assistant IA)"):
        proposition: PropositionCorrection | None = st.session_state.get(CLE_PROPOSITION)

        if proposition is None:
            texte = st.text_area(
                "Décrivez la correction",
                placeholder="Ex. « c'est de l'inox 2 mm avec 4 écrous M6 »",
                key="texte_correction",
            )
            if st.button("Proposer une correction", disabled=not nom_modele or not texte.strip()):
                try:
                    with st.spinner("L'assistant analyse la correction…"):
                        proposition = proposer_correction(piece, texte, nom_modele)
                    st.session_state[CLE_PROPOSITION] = proposition
                    st.session_state["texte_en_cours"] = texte
                    st.rerun()
                except ErreurCorrection as e:
                    st.error(str(e))
            return

        # --- Affichage avant / après ------------------------------------------
        st.caption(f"Correction : « {st.session_state.get('texte_en_cours', '')} »")
        if proposition.remarque:
            st.info(f"💬 {proposition.remarque}")
        lignes = proposition.ligne_avant_apres(piece)
        st.table(
            {
                "Champ": [c for c, _, _, _ in lignes],
                "Avant": [a for _, a, _, _ in lignes],
                "Après": [b for _, _, b, _ in lignes],
                "Justification": [j for _, _, _, j in lignes],
            }
        )
        try:
            piece_apres = proposition.appliquer(piece)
            for probleme in piece_apres.problemes_coherence():
                st.warning(f"⚠️ Après application : {probleme}")
        except ErreurCorrection as e:
            st.error(f"Correction inapplicable : {e}")
            piece_apres = None

        col_ok, col_non = st.columns(2)
        with col_ok:
            if st.button("✅ Accepter", disabled=piece_apres is None):
                st.session_state[CLE_PIECE_CORRIGEE] = piece_apres
                if piece_apres.composants != piece.composants:
                    # Tableau à lignes fixes : ses éditions survivent à un
                    # changement de valeurs et masqueraient la correction (#56).
                    st.session_state.pop("editeur_composants", None)
                _journaliser_correction(
                    st.session_state.get("texte_en_cours", ""), proposition, "acceptee"
                )
                st.session_state.pop(CLE_PROPOSITION, None)
                st.rerun()
        with col_non:
            if st.button("❌ Refuser"):
                _journaliser_correction(
                    st.session_state.get("texte_en_cours", ""), proposition, "refusee"
                )
                st.session_state.pop(CLE_PROPOSITION, None)
                st.rerun()


LIBELLES_ANOMALIE: dict[str, str] = {
    "information_manquante": "Information manquante",
    "incoherence": "Incohérence",
    "illisible": "Illisible",
    "autre": "Autre",
}
# Libellé affiché de chaque ``Anomalie.type`` (couvre exactement le schéma).
# Commentaire et non docstring : une chaîne isolée au niveau du module serait
# affichée à l'écran par le mode « magic » de Streamlit (#101).


def lignes_anomalies(piece: PieceExtraite) -> list[str]:
    """Anomalies signalées par l'IA, une ligne par anomalie, dans l'ordre d'extraction.

    Format : ``"<libellé du type> : <description>"``. Le chemin technique
    ``champ`` (ex. ``matiere.designation``) n'est pas affiché (jargon).
    """
    return [f"{LIBELLES_ANOMALIE[a.type]} : {a.description}" for a in piece.anomalies]


def _champs_peu_surs(piece: PieceExtraite, session) -> list[str]:
    """Champs du parcours lus avec une confiance sous le seuil (anomalies en tête).

    Seuil lu dans le paramètre ``seuil_confiance_champs`` (aucune valeur en dur).
    """
    seuil = float(get_parametre("seuil_confiance_champs", session))
    champs: list[tuple[str, Champ]] = [
        ("unité du plan", piece.unites),
        ("matière (désignation)", piece.matiere.designation),
        ("épaisseur", piece.matiere.epaisseur),
        ("largeur d'encombrement", piece.encombrement.largeur),
        ("référence", piece.identification.reference),
        ("désignation pièce", piece.identification.designation),
    ]
    return [
        f"{nom} : confiance {champ.confiance:.0%}"
        for nom, champ in champs
        if champ.confiance is not None and champ.confiance < seuil
    ]


def _cle_marge(devis: Devis) -> str:
    """Clé du champ marge (en %), propre au devis : un nouveau devis repart de sa marge."""
    return f"marge_pct_{devis.id}"


def _appliquer_marge() -> None:
    """Callback de « Appliquer la marge » : exécuté AVANT le rerun (issue #102).

    À ce moment la clé du widget est encore modifiable : après un refus, le
    champ est remis à la marge en vigueur et le motif est gardé en
    session_state pour être affiché une fois. Saisie identique à la marge
    affichée (comparée en %, même arrondi) : rien n'est journalisé.
    """
    devis: Devis = st.session_state[CLE_DEVIS]
    cle = _cle_marge(devis)
    pourcentage = st.session_state[cle]
    if pourcentage == marge_en_pourcentage(devis.marge):
        return
    with get_session() as session:
        marge_max = float(get_parametre("marge_max", session))
    try:
        devis.changer_marge(devis.auteur or "inconnu", pourcentage_en_marge(pourcentage), marge_max)
    except ErreurDevis as e:
        st.session_state[CLE_MESSAGE_MARGE] = str(e)
        st.session_state[cle] = marge_en_pourcentage(devis.marge)


def _ecran_restitution() -> None:
    """Écran 3 : restitution — vue interne / vue client, marge, émission (4.5).

    Vue interne : tracé complet + encart « Le modèle propose ». Vue client :
    prix et quantités seulement — les coûts ne sortent jamais (§6). Le PDF
    client est généré à l'émission.
    """
    st.title("Restitution")
    devis: Devis = st.session_state[CLE_DEVIS]
    lecture_seule = devis.statut == "emis"
    if lecture_seule:
        st.info(f"Devis {devis.id} émis le {devis.date_emission:%d/%m/%Y} — lecture seule.")
    else:
        st.caption("⚠️ " + AVERTISSEMENT_RECHARGEMENT_RESTITUTION)

    # --- Encart « Le modèle propose » (vue interne) ----------------------------
    piece = devis.piece_validee
    with st.expander("🤖 Le modèle propose", expanded=False):
        with get_session() as session_encart:
            champs = _champs_peu_surs(piece, session_encart)
        if champs:
            st.caption("Champs lus avec confiance faible (corrigés ou à surveiller) :")
            for champ in champs:
                st.write(f"- {champ}")
        corrections = [m for m in devis.modifications if m.champ == "correction_ia"]
        if corrections:
            st.caption("Corrections de l'assistant (proposées et leur issue) :")
            for correction in corrections:
                st.write(f"- « {correction.avant} » → {correction.apres}")
        if not champs and not corrections:
            st.write("Extraction conforme, aucune correction.")

    # --- Vue client : prix et quantités seulement (§6) --------------------------
    st.subheader("Vue client")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "quantite": p.quantite,
                    # Chaînes formatées : un float perdrait les zéros finaux
                    # (st.dataframe afficherait « 71.6 », « 72 »), cf. #60.
                    "prix_unitaire_eur": formater_valeur(
                        "prix_unitaire_eur", p.prix_unitaire_eur
                    ),
                    "prix_total_eur": formater_valeur(
                        "prix_unitaire_eur", p.prix_unitaire_eur * p.quantite
                    ),
                }
                for p in devis.chiffrage.paliers
            ]
        ),
        hide_index=True,
        width="stretch",
    )

    # --- Marge (modifiable jusqu'à l'émission, rechiffrée depuis coûts figés) ---
    # Saisie en % (stockage en fraction). Règle unique verifier_marge (#102) :
    # 0 ≤ marge ≤ marge_max (paramètre administré).
    refus_en_vigueur = None
    if not lecture_seule:
        with get_session() as session_marge:
            marge_max = float(get_parametre("marge_max", session_marge))
        # Marge posée à la validation (client ou marge_defaut) : hors plage si
        # la base est incohérente → ⛔ et émission désactivée, corrigeable ici.
        refus_en_vigueur = verifier_marge(devis.marge, marge_max)
        cle_marge = _cle_marge(devis)
        if cle_marge not in st.session_state:
            st.session_state[cle_marge] = marge_en_pourcentage(devis.marge)
        with st.form("marge"):
            # Pas de min_value/max_value : une marge administrée hors bornes
            # planterait le widget (#62) ; le refus vient de verifier_marge.
            st.number_input("Marge (%)", key=cle_marge, step=1.0, format="%.1f")
            explication = devis.explication_marge()
            if explication:
                st.caption(explication)
            st.form_submit_button("Appliquer la marge", on_click=_appliquer_marge)
        message_marge = st.session_state.pop(CLE_MESSAGE_MARGE, None)
        if message_marge:
            st.error(f"⛔ {message_marge}")
        if refus_en_vigueur:
            st.error(f"⛔ {refus_en_vigueur} Corrigez la marge pour pouvoir émettre le devis.")
        if devis.marge == 0:
            st.warning(f"⚠️ {AVERTISSEMENT_MARGE_NULLE}")

    # --- Vue interne : alertes (contrôles prix, comparaison historique) ----------
    # Recalculées depuis le Devis (pièce, flan, matière validés, marge courante),
    # jamais lues sur le résultat du dépôt (issue #54).
    with get_session() as session_alertes:
        alertes = evaluer_controles_prix(
            devis.chiffrage, devis.piece_validee, devis.flan, devis.matiere_id, session_alertes
        )
    for alerte in alertes:
        st.warning(f"⚖️ Contrôle prix ({alerte.regle}) : {alerte.message}")

    # --- Vue interne : tracé complet ---------------------------------------------
    with st.expander("🔍 Vue interne — tracé du calcul"):
        st.write(
            f"Coût palier commandé ({devis.quantite_commandee}) : "
            f"**{formater_valeur('cout_unitaire_eur', devis.palier_commande().cout_unitaire_eur)} €** "
            f"— marge {formater_marge(devis.marge)}"
        )
        st.dataframe(
            pd.DataFrame(
                [
                    {"bloc": t.bloc, "formule": t.formule, "table": t.table_origine}
                    for t in devis.chiffrage.trace
                ]
            ),
            hide_index=True,
            width="stretch",
        )

    # --- Émission : historique + PDF client ---------------------------------------
    if not lecture_seule:
        if st.button(
            "📤 Émettre le devis", type="primary", disabled=refus_en_vigueur is not None
        ):
            with get_session() as session:
                emettre(devis, devis.auteur or "inconnu", session)
                session.commit()
            st.session_state["pdf_client"] = generer_pdf_client(
                devis,
                int(get_parametre("validite_devis_jours", session)),
                str(get_parametre("conditions_generales", session)),
            )
            st.rerun()
    if "pdf_client" in st.session_state:
        st.download_button(
            "📄 Télécharger le PDF client",
            data=st.session_state["pdf_client"],
            file_name=f"{devis.id}.pdf",
            mime="application/pdf",
        )

    if st.button("Nouveau devis"):
        for cle in (
            CLE_RESULTAT,
            CLE_DEVIS,
            CLE_CONTEXTE,
            CLE_PIECE_CORRIGEE,
            CLE_PROPOSITION,
            CLE_CORRECTIONS,
            CLE_MESSAGE_MARGE,
            "pdf_client",
        ):
            st.session_state.pop(cle, None)
        st.rerun()


def main() -> None:
    if st.session_state.get(CLE_DEVIS) is not None:
        _ecran_restitution()
        return
    if st.session_state.get(CLE_RESULTAT) is None:
        ecran_depot()
    else:
        ecran_validation()


# ---------------------------------------------------------------------------
# Écran 1 — dépôt du plan et contexte commercial (issue #23)
# ---------------------------------------------------------------------------


def parser_quantites(saisie: str) -> list[int]:
    """Paliers de quantité saisis au dépôt : entiers > 0, dédoublonnés, triés croissants.

    Les segments vides sont ignorés (« 10,,20 » → [10, 20]).

    Raises:
        ValueError: aucun entier, segment non entier (« 1.5 », « a ») ou valeur ≤ 0.
    """
    quantites = [int(q.strip()) for q in saisie.split(",") if q.strip()]
    if not quantites or any(q <= 0 for q in quantites):
        msg = f"Quantités invalides : {saisie!r}."
        raise ValueError(msg)
    return sorted(set(quantites))


def ecran_depot() -> ResultatDevis | None:
    """Écran 1 : dépôt du plan + contexte commercial + lancement du pipeline."""
    st.title("Nouveau devis — dépôt du plan")

    plan = st.file_uploader("Plan (PDF ou image)", type=TYPES_PLAN)
    with get_session() as session:
        choix_clients = {c.nom: c.id for c in list_clients(session)}
        choix_matieres = _choix_matieres(session)
        paliers = [str(q) for q in get_parametre("paliers_quantite", session)]

    col1, col2 = st.columns(2)
    with col1:
        nom_client = st.selectbox("Client", ["(sans)"] + list(choix_clients))
        client_id = choix_clients.get(nom_client)
        matiere = st.selectbox(
            "Matière (prioritaire sur le plan)", ["(à extraire)"] + list(choix_matieres)
        )
        matiere_id = None if matiere == "(à extraire)" else choix_matieres[matiere]
    with col2:
        saisie = st.text_input("Quantités (séparées par des virgules)", ", ".join(paliers))
        quantites: list[int] | None = None
        try:
            quantites = parser_quantites(saisie)
        except ValueError:
            st.error("Quantités invalides : entiers positifs séparés par des virgules.")
        else:
            st.caption(f"Paliers retenus : {', '.join(map(str, quantites))}")
    # Modèle d'extraction : paramètre administrable (agent 5.2), invisible ici ;
    # la variable d'environnement MODELE_EXTRACTION surcharge le paramètre.
    with get_session() as session:
        nom_modele = os.environ.get("MODELE_EXTRACTION") or get_parametre(
            "modele_extraction", session
        )

    st.caption(
        "Un plan déjà analysé depuis le démarrage du serveur est repris immédiatement, "
        "sans nouvel appel IA."
    )
    if st.button(
        "Lancer l'analyse",
        disabled=plan is None or not nom_modele or quantites is None,
    ):
        with st.spinner("Extraction et chiffrage en cours…"), get_session() as session:
            resultat = orchestrer_devis(
                plan.read(),
                plan.name,
                client_id,
                quantites,
                matiere_id,
                nom_modele,
                session,
                memoire=_memoire_extractions(),
            )
        if resultat.piece is None:
            # Aucune pièce (fichier illisible, extraction impossible) : on reste
            # sur le dépôt, formulaire complet, pour déposer un autre fichier.
            st.error(resultat.erreur or "Aucune pièce extraite.")
        else:
            st.session_state[CLE_RESULTAT] = resultat
            st.session_state[CLE_CONTEXTE] = {
                "client_id": client_id,
                "quantites": quantites,
                "nom_modele": nom_modele,
                "matiere_id": matiere_id,  # choix du dépôt, None si « (à extraire) »
            }
            st.rerun()

    return st.session_state.get(CLE_RESULTAT)


def _afficher_constats(resultat: ResultatDevis) -> None:
    """Blocages et alertes : faisabilité d'abord, contrôles de prix ensuite."""
    for constat in resultat.constats:
        if constat.severite == "blocage":
            st.error(f"⛔ {constat.regle} — {constat.message}")
        else:
            st.warning(f"⚠️ {constat.regle} — {constat.message}")
    for constat in resultat.alertes_controles:
        st.warning(f"⚠️ {constat.regle} — {constat.message}")


# ---------------------------------------------------------------------------
# Écran 2 — validation humaine (issue #24)
# ---------------------------------------------------------------------------


def _nombre(valeur: object) -> float | None:
    """Nombre lu d'une cellule de data_editor, ou None si vide/NaN.

    ``st.data_editor`` renvoie ``NaN`` pour une cellule numérique vidée, et
    ``NaN`` est truthy — il doit être traité comme une valeur absente.
    """
    if valeur is None or valeur == "":
        return None
    try:
        nombre = float(valeur)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(nombre) else nombre


def _ligne_remplie(ligne: dict) -> bool:
    """Vrai si au moins une cellule porte une valeur (None, "" et NaN = vide).

    Une ligne neuve du data_editor a ses cellules numériques à ``NaN``
    (truthy) : elle doit être vue comme vide, pas comme une ligne remplie.
    """
    return any(
        v is not None and v != "" and not (isinstance(v, float) and math.isnan(v))
        for v in ligne.values()
    )


AIDE_PROFIL = (
    "une ligne par aile et par pli, dans l'ordre de la vue de côté ; "
    "pièce plate : une seule aile (longueur à plat)"
)
HORS_PERIMETRE_V1 = (
    "pièce non décrite par un profil à plis parallèles (plis sur plusieurs côtés, "
    "assemblage) : hors périmètre V1, utilisez « Retour au dépôt »"
)


def explication_profil(profil: ProfilPliage | None) -> str:
    """Origine du contenu du tableau du profil, affichée sous le tableau (issue #59).

    Toujours non vide : profil non lu → comment le saisir (pièce plate = une
    seule aile) et le cas hors périmètre V1 ; profil lu → nombre d'ailes et de
    plis. Un profil créé par l'assistant IA compte comme lu (la correction est
    tracée dans le journal de l'assistant).
    """
    if profil is None:
        return (
            f"Profil de pliage : non lu sur le plan, à saisir — {AIDE_PROFIL}. "
            f"Si {HORS_PERIMETRE_V1}."
        )
    n_ailes = sum(isinstance(e, Aile) for e in profil.elements)
    n_plis = len(profil.elements) - n_ailes
    return f"Profil de pliage : lu sur le plan ({n_ailes} aile(s), {n_plis} pli(s))."


Cotation = Literal["exterieure", "interieure"]

LIBELLES_COTATION: dict[str, str] = {
    "exterieure": "extérieures (longueurs d'ailes prises à l'extérieur des plis)",
    "interieure": "intérieures (longueurs d'ailes prises à l'intérieur des plis)",
}


def cotation_initiale(profil: ProfilPliage | None) -> tuple[Cotation | None, str]:
    """Pré-sélection du champ « Cotes du profil » et son explication (issue #69).

    Explication toujours non vide. Jamais de valeur par défaut : une cotation
    se lit sur le plan, ce n'est pas une règle d'atelier.
    """
    if profil is None:
        return None, (
            "Cotes du profil : pas de profil lu sur le plan — indiquez si les "
            "longueurs saisies sont prises à l'extérieur ou à l'intérieur des plis."
        )
    if profil.cotation == "inconnue":
        return None, (
            "Cotes du profil : non précisées sur le plan — indiquez si les longueurs "
            "d'ailes sont cotées à l'extérieur ou à l'intérieur des plis."
        )
    return profil.cotation, "Cotes du profil : lues sur le plan."


def erreur_profil_vide(lignes_profil: list[dict]) -> str | None:
    """Erreur bloquante si aucune ligne du profil n'est remplie, sinon None.

    Intercepte au formulaire le refus du moteur (« Profil de pliage absent »),
    avec un message qui dit comment s'en sortir (issue #59).
    """
    if any(_ligne_remplie(ligne) for ligne in lignes_profil):
        return None
    return (
        f"Profil de pliage vide : saisissez-le dans le tableau ci-dessus — {AIDE_PROFIL}. "
        f"Si {HORS_PERIMETRE_V1}."
    )


def _valider_lignes(lignes_profil: list[dict], lignes_trous: list[dict]) -> list[str]:
    """Valide les lignes des data_editor — aucune suppression silencieuse.

    Schéma attendu (documenté pour la conversion DataFrame → schéma pièce) :
    - profil : ``type`` (« aile » | « pli »), ``longueur`` (aile, mm > 0),
      ``angle`` (pli, degrés, 0 < angle ≤ 180 : bornes de ``schema.piece.Pli``),
      ``sens`` (pli, « haut » | « bas »), ``rayon`` (pli, mm >= RAYON_MIN_MM,
      vide = rayon général ; interdit sur une aile) ; les lignes alternent aile, pli,
      aile… et finissent par une aile (une seule erreur, sur la 1re ligne
      fautive ; les lignes de type invalide sont exclues de ce contrôle) ;
    - trous : ``forme``, ``diametre`` (mm > 0), ``quantite`` (≥ 1).

    Une ligne entièrement vide (:func:`_ligne_remplie`) est ignorée (ligne
    neuve du data_editor) ; une ligne **partiellement** remplie est une erreur
    explicite — elle ne doit jamais disparaître du chiffrage sans avertissement.
    """
    erreurs: list[str] = []
    types_valides: list[tuple[int, str]] = []
    for i, ligne in enumerate(lignes_profil, start=1):
        if not _ligne_remplie(ligne):
            continue
        type_, longueur, angle, sens = (
            ligne.get("type"),
            _nombre(ligne.get("longueur")),
            _nombre(ligne.get("angle")),
            ligne.get("sens"),
        )
        rayon = _nombre(ligne.get("rayon"))
        if type_ == "aile":
            if longueur is None or longueur <= 0:
                erreurs.append(f"Profil ligne {i} : aile sans longueur valide.")
            if rayon is not None:
                erreurs.append(
                    f"Profil ligne {i} : une aile n'a pas de rayon — vider la cellule "
                    "(le rayon se saisit sur la ligne du pli)."
                )
        elif type_ == "pli":
            if rayon is not None and not rayon >= RAYON_MIN_MM:
                erreurs.append(
                    f"Profil ligne {i} : rayon intérieur de {rayon:g} mm invalide "
                    f"(minimum {_nombre_fr(RAYON_MIN_MM)} mm) — corriger, ou vider la "
                    "cellule pour utiliser le rayon général."
                )
            if angle is None:
                erreurs.append(f"Profil ligne {i} : pli sans angle.")
            elif not 0 < angle <= 180:  # bornes du schéma (Pli.angle : gt=0, le=180)
                erreurs.append(
                    f"Profil ligne {i} : angle entre 0 et 180° attendu (reçu {angle:g})."
                )
            if sens not in ("haut", "bas"):
                erreurs.append(f"Profil ligne {i} : sens du pli « haut » ou « bas » attendu.")
        else:
            erreurs.append(f"Profil ligne {i} : type « aile » ou « pli » attendu, reçu {type_!r}.")
            continue
        types_valides.append((i, type_))
    for rang, (i, type_) in enumerate(types_valides):
        attendu = "aile" if rang % 2 == 0 else "pli"
        if type_ != attendu:
            erreurs.append(
                f"Profil ligne {i} : {attendu} attendu ici — les lignes alternent "
                "aile, pli, aile… et finissent par une aile."
            )
            break
    else:
        if types_valides and types_valides[-1][1] == "pli":
            erreurs.append("Profil : le profil doit finir par une aile.")
    for i, ligne in enumerate(lignes_trous, start=1):
        if not _ligne_remplie(ligne):
            continue
        forme = ligne.get("forme") or "rond"
        diametre, quantite = _nombre(ligne.get("diametre")), _nombre(ligne.get("quantite"))
        longueur, largeur = _nombre(ligne.get("longueur")), _nombre(ligne.get("largeur"))
        if forme == "rond":
            if diametre is None or diametre <= 0:
                erreurs.append(f"Trou ligne {i} : diamètre manquant ou invalide.")
        elif forme in ("oblong", "carre", "rectangulaire"):
            if longueur is None or longueur <= 0 or largeur is None or largeur <= 0:
                erreurs.append(
                    f"Trou ligne {i} : longueur et largeur requises pour un trou {forme}."
                )
            elif forme == "oblong" and longueur <= largeur:
                erreurs.append(
                    f"Trou ligne {i} : un trou oblong attend longueur > largeur."
                )
        else:  # « autre » : aire indéterminable, le calcul le refuserait plus loin
            erreurs.append(
                f"Trou ligne {i} : forme « autre » non chiffrable — préciser la forme."
            )
        if quantite is None or quantite < 1:
            erreurs.append(f"Trou ligne {i} : quantité ≥ 1 attendue.")
    return erreurs


def libelle_composant(c: ComposantPydantic) -> str:
    """« ES-M6-A — Écrou à sertir M6 (0,20 €/u) », lot signalé si qte_min > 1."""
    prix = formater_valeur("prix_unitaire_eur", c.prix_unitaire_eur).replace(".", ",")
    lot = f", lot ≥ {c.qte_min}" if c.qte_min > 1 else ""
    return f"{c.reference} — {c.designation} ({prix} €/u{lot})"


@dataclass(frozen=True)
class Rattachement:
    """Pré-sélection de la référence d'un composant et sa raison (issue #56)."""

    reference: str | None  # None = cellule vide
    explication: str  # jamais vide, affichée dans la colonne « origine »


def proposer_rattachement(
    composant: Composant, referentiel: list[ComposantPydantic]
) -> Rattachement:
    """Candidats = type mappé (``TYPE_COMPOSANT_PAR_TYPE_EXTRAIT``) ET filetage égal.

    Un seul candidat → pré-sélectionné « à confirmer » ; plusieurs → aucun
    (l'utilisateur choisit, jamais un choix fait par le code) ; aucun → vide.
    """
    type_ref = TYPE_COMPOSANT_PAR_TYPE_EXTRAIT.get(composant.type)
    candidats = (
        [
            c.reference
            for c in referentiel
            if c.type == type_ref and c.filetage == composant.filetage
        ]
        if type_ref is not None and composant.filetage is not None
        else []
    )
    if len(candidats) == 1:
        return Rattachement(
            candidats[0],
            f"Seule référence {type_ref} {composant.filetage} du référentiel : à confirmer.",
        )
    if candidats:
        return Rattachement(
            None, f"{len(candidats)} références possibles ({', '.join(candidats)}) : à choisir."
        )
    return Rattachement(
        None, "Aucune référence correspondante au référentiel : à choisir ou à ajouter (admin)."
    )


@dataclass(frozen=True)
class LectureComposants:
    """Composants lus du data_editor (issue #56)."""

    nomenclature: list[Composant]  # quantités éditées → editee.composants
    a_chiffrer: list[tuple[str, int]]  # couples pour rechiffrer
    non_chiffres: list[str]  # ⚠️ non bloquants
    erreurs: list[str]  # ⛔ bloquantes


def lire_composants(
    nomenclature: list[Composant],
    lignes: list[dict],
    reference_par_libelle: dict[str, str],
) -> LectureComposants:
    """Relit le tableau des composants, lignes dans l'ordre de ``nomenclature``.

    Schéma attendu des lignes : ``composant``, ``type``, ``filetage``,
    ``quantite``, ``reference`` (libellé lisible), ``origine``. Seules
    ``quantite`` (entier ≥ 1, lu NaN-sûr) et ``reference`` sont lues.
    Référence vide → composant non chiffré (⚠️, non bloquant) ; quantité vide,
    < 1 ou non entière → erreur bloquante.
    """
    lus: list[Composant] = []
    a_chiffrer: list[tuple[str, int]] = []
    non_chiffres: list[str] = []
    erreurs: list[str] = []
    for composant, ligne in zip(nomenclature, lignes, strict=True):
        quantite = _nombre(ligne.get("quantite"))
        if quantite is None or quantite < 1 or quantite != int(quantite):
            erreurs.append(
                f"Composant « {composant.designation} » : quantité entière ≥ 1 attendue."
            )
            lus.append(composant)
            continue
        quantite = int(quantite)
        lus.append(composant.model_copy(update={"quantite": quantite}))
        libelle = ligne.get("reference")
        reference = reference_par_libelle.get(libelle) if isinstance(libelle, str) else None
        if reference is None:
            non_chiffres.append(
                f"Composant non chiffré : {composant.designation} × {quantite} — "
                "choisissez sa référence dans le tableau des composants."
            )
        else:
            a_chiffrer.append((reference, quantite))
    return LectureComposants(lus, a_chiffrer, non_chiffres, erreurs)


def _choix_matieres(session) -> dict[str, str]:
    """Libellés lisibles → identifiants : « S235JR — acier (EN 10025) »."""
    return {
        f"{m.id} — {m.famille} ({m.norme})": m.id for m in list_matieres(session)
    }


def _lue(valeur: float | None) -> float | None:
    """Valeur lue sur le plan, NaN conservé (signalé hors bornes, pas absent)."""
    return None if valeur is None else float(valeur)


def _champ_borne(
    libelle: str, initiale: ValeurInitiale, minimum: float, step: float, **options
) -> float | None:
    """``st.number_input`` borné + origine de sa valeur affichée dessous."""
    saisie = st.number_input(
        libelle, min_value=minimum, value=initiale.valeur, step=step, **options
    )
    bloquant = saisie is None and initiale.origine in ("absente", "hors_bornes")
    st.caption(("⛔ " if bloquant else "") + initiale.explication)
    return saisie


def _en_pouces(
    conversion: ConversionUnites | None, chemin: str, valeur: float | None
) -> str | None:
    """« 0,06 in » si la valeur actuelle est celle issue de la conversion (#57)."""
    origine = valeur_origine(conversion, chemin, valeur)
    return None if origine is None else f"{_nombre_fr(origine)} in"


def explication_rayons_plis(
    profil: ProfilPliage | None,
    rayon_general: ValeurInitiale,
    conversion: ConversionUnites | None = None,
) -> str:
    """Origine des rayons par pli, affichée sous le tableau du profil (issue #72).

    Toujours non vide : la règle (cellule vide → rayon général, avec sa valeur
    et son origine), puis les rayons propres aux plis lus sur le plan, repérés
    par leur ligne initiale (index de l'élément + 1), avec la lecture en
    pouces si le plan est en pouces.
    """
    if rayon_general.valeur is None:
        general = "à saisir"
    else:
        origine = (
            "lu sur le plan" if rayon_general.origine == "plan" else "défaut atelier, à confirmer"
        )
        general = f"{_nombre_fr(rayon_general.valeur)} mm, {origine}"
    texte = (
        f"Rayon intérieur : propre au pli s'il est coté ; cellule vide → rayon général ({general})."
    )
    lus = []
    for i, element in enumerate(profil.elements if profil else []):
        r = getattr(element, "rayon_interieur", None)
        if r is None:
            continue
        pouces = _en_pouces(conversion, f"profil_pliage.elements[{i}].rayon_interieur", r)
        valeur = f"{pouces} → {_mm_fr(r)} mm" if pouces else f"{_nombre_fr(r)} mm"
        lus.append(f"ligne {i + 1} : {valeur}")
    if lus:
        return f"{texte} Lus sur le plan : {' ; '.join(lus)}."
    return f"{texte} Aucun rayon propre à un pli lu sur le plan."


def _afficher_unites(conversion: ConversionUnites) -> None:
    """Unité d'origine du plan, et valeurs converties en mm par le code (#57)."""
    niveau, message = message_unites(conversion)
    if niveau == "alerte":
        st.warning(f"⚠️ {message}")
        return
    st.info(message)
    if conversion.valeurs:
        with st.expander("Valeurs converties"):
            st.markdown(
                "\n".join(
                    f"- {v.chemin} : {_nombre_fr(v.valeur_origine)} in → {_mm_fr(v.valeur_mm)} mm"
                    for v in conversion.valeurs
                )
            )


def _editer_piece(
    piece: PieceExtraite,
    choix_matieres: dict[str, str],
    matiere: MatiereInitiale,
    conversion: ConversionUnites | None = None,
) -> tuple[PieceExtraite | None, str | None, list[str]]:
    """Formulaire borné V1 : matière, épaisseur, largeur, profil de pliage, trous.

    Retourne la pièce reconstruite, la matière choisie et les erreurs de
    saisie. Les valeurs par défaut à confirmer s'affichent en ⚠️ en tête du
    formulaire, l'origine de chaque valeur sous son champ. En cas
    d'erreur, la pièce est None : pas de recalcul sur un formulaire
    incomplet (jamais de suppression silencieuse d'un élément), mais tout le
    formulaire est rendu. Streamlit ré-exécute le script à chaque
    modification : le recalcul est donc immédiat (§4).
    """
    # Épaisseur et largeur : pas de défaut (une valeur arbitraire serait une
    # valeur en dur) — absente ou hors bornes → champ vide + ⛔ (issue #58).
    # Plan en pouces : la lecture d'origine est rappelée sous le champ (#57).
    epaisseur_lue = _lue(piece.matiere.epaisseur.valeur)
    largeur_lue = _lue(piece.encombrement.largeur.valeur)
    initiales = {
        "Épaisseur (mm)": valeur_initiale(
            "Épaisseur (mm)",
            epaisseur_lue,
            EPAISSEUR_MIN_MM,
            lue_sur_plan=_en_pouces(conversion, "matiere.epaisseur.valeur", epaisseur_lue),
        ),
        "Largeur d'encombrement (mm)": valeur_initiale(
            "Largeur d'encombrement (mm)",
            largeur_lue,
            LARGEUR_MIN_MM,
            lue_sur_plan=_en_pouces(conversion, "encombrement.largeur.valeur", largeur_lue),
        ),
    }
    # Rayon général : cote du plan si extraite, sinon défaut atelier
    # administrable (paramètre rayon_pliage_defaut_mm), à confirmer.
    rayon_extrait = piece.profil_pliage.rayon_pliage_general if piece.profil_pliage else None
    defaut_rayon = None
    if rayon_extrait is None:
        with get_session() as session:
            defaut_rayon = (
                float(get_parametre("rayon_pliage_defaut_mm", session)),
                "paramètre rayon_pliage_defaut_mm",
            )
    initiales["Rayon de pliage général (mm)"] = valeur_initiale(
        "Rayon de pliage général (mm)",
        _lue(rayon_extrait),
        RAYON_MIN_MM,
        defaut_rayon,
        lue_sur_plan=_en_pouces(conversion, "profil_pliage.rayon_pliage_general", rayon_extrait),
    )
    if matiere.alerte:
        st.warning(matiere.alerte)
    for initiale in initiales.values():
        if initiale.origine == "defaut":
            st.warning(f"⚠️ {initiale.explication}")

    col1, col2, col3, col4 = st.columns(4)
    with col1:
        # Pré-sélection sans repli sur l'index 0 : aucune matière connue →
        # liste vide + ⛔, choix explicite exigé (issue #55).
        ids = list(choix_matieres.values())
        index = ids.index(matiere.matiere_id) if matiere.matiere_id else None
        libelle = st.selectbox(
            "Matière", list(choix_matieres), index=index, placeholder="Choisir une matière"
        )
        matiere_id = choix_matieres[libelle] if libelle is not None else None
        st.caption(("⛔ " if matiere_id is None else "") + matiere.explication)
    with col2:
        epaisseur = _champ_borne(
            "Épaisseur (mm)", initiales["Épaisseur (mm)"], EPAISSEUR_MIN_MM, 0.5
        )
    with col3:
        largeur = _champ_borne(
            "Largeur d'encombrement (mm)",
            initiales["Largeur d'encombrement (mm)"],
            LARGEUR_MIN_MM,
            5.0,
        )
    with col4:
        rayon_general = _champ_borne(
            "Rayon de pliage général (mm)",
            initiales["Rayon de pliage général (mm)"],
            RAYON_MIN_MM,
            0.5,
            help=(
                "Utilisé pour tout pli sans cote de rayon. Pré-rempli depuis le plan, "
                "sinon depuis le paramètre rayon_pliage_defaut_mm (administrable)."
            ),
        )

    lignes_profil = []
    if piece.profil_pliage:
        for element in piece.profil_pliage.elements:
            if isinstance(element, Aile):
                lignes_profil.append(
                    {
                        "type": "aile",
                        "longueur": element.longueur,
                        "angle": None,
                        "sens": None,
                        "rayon": None,
                    }
                )
            else:
                lignes_profil.append(
                    {
                        "type": "pli",
                        "longueur": None,
                        "angle": element.angle,
                        "sens": element.sens,
                        "rayon": element.rayon_interieur,
                    }
                )
    st.caption("Profil de pliage (une ligne par élément, dans l'ordre)")
    tableau_profil = st.data_editor(
        pd.DataFrame(lignes_profil, columns=["type", "longueur", "angle", "sens", "rayon"]),
        num_rows="dynamic",
        key="editeur_profil",
        column_config={
            "type": st.column_config.SelectboxColumn(
                "type", options=["aile", "pli"], required=True
            ),
            # « inconnu » inclus : valeur possible de l'extraction — la
            # validation exige ensuite « haut » ou « bas ».
            "sens": st.column_config.SelectboxColumn(
                "sens", options=["haut", "bas", "inconnu"]
            ),
            # Pas de min_value : une valeur aberrante reste visible et la
            # validation la refuse avec un message (une seule borne, RAYON_MIN_MM).
            "rayon": st.column_config.NumberColumn(
                "Rayon intérieur (mm)",
                help="Pli uniquement. Vide = rayon de pliage général.",
            ),
        },
    )
    lignes_profil_editees = tableau_profil.to_dict("records")
    erreur_profil = erreur_profil_vide(lignes_profil_editees)
    st.caption(("⛔ " if erreur_profil else "") + explication_profil(piece.profil_pliage))
    st.caption(
        explication_rayons_plis(
            piece.profil_pliage, initiales["Rayon de pliage général (mm)"], conversion
        )
    )
    # Cotation : pré-remplie si lue, sinon choix exigé dès qu'il y a un pli
    # (pièce plate : sans effet sur le développé, non bloquante).
    cotation_init, explication_cotation = cotation_initiale(piece.profil_pliage)
    options_cotation = list(LIBELLES_COTATION)
    cotation = st.selectbox(
        "Cotes du profil",
        options_cotation,
        index=options_cotation.index(cotation_init) if cotation_init else None,
        format_func=LIBELLES_COTATION.__getitem__,
        placeholder="À choisir",
    )
    a_des_plis = any(
        _ligne_remplie(ligne) and ligne.get("type") == "pli" for ligne in lignes_profil_editees
    )
    cotation_manquante = cotation is None and a_des_plis
    st.caption(("⛔ " if cotation_manquante else "") + explication_cotation)

    st.caption("Trous (rond : diamètre ; oblong/carré/rectangulaire : longueur × largeur)")
    tableau_trous = st.data_editor(
        pd.DataFrame(
            [
                {
                    "forme": t.forme,
                    "diametre": t.diametre,
                    "longueur": t.longueur,
                    "largeur": t.largeur,
                    "quantite": t.quantite,
                }
                for t in piece.contours.trous
            ],
            columns=["forme", "diametre", "longueur", "largeur", "quantite"],
        ),
        num_rows="dynamic",
        key="editeur_trous",
        column_config={
            "forme": st.column_config.SelectboxColumn(
                "forme",
                options=["rond", "oblong", "carre", "rectangulaire", "autre"],
                required=True,
            ),
        },
    )

    elements: list[Aile | Pli] = []
    lignes_trous_editees = tableau_trous.to_dict("records")
    erreurs = [matiere.explication] if matiere_id is None else []
    erreurs += [
        initiales[libelle].explication
        if initiales[libelle].origine in ("absente", "hors_bornes")
        else f"{libelle} : valeur à saisir."
        for libelle, saisie in zip(initiales, (epaisseur, largeur, rayon_general), strict=True)
        if saisie is None
    ]
    if erreur_profil:
        erreurs.append(erreur_profil)
    if cotation_manquante:
        erreurs.append(explication_cotation)
    erreurs += _valider_lignes(lignes_profil_editees, lignes_trous_editees)
    if erreurs:
        return None, matiere_id, erreurs

    for ligne in lignes_profil_editees:
        if not _ligne_remplie(ligne):
            continue  # ligne vide du data_editor
        if ligne["type"] == "aile":
            elements.append(Aile(longueur=float(ligne["longueur"])))
        else:
            elements.append(
                Pli(
                    angle=float(ligne["angle"]),
                    sens=ligne["sens"],
                    rayon_interieur=_nombre(ligne.get("rayon")),
                )
            )
    trous = [
        Trou(
            forme=ligne["forme"] or "rond",
            diametre=_nombre(ligne.get("diametre")),
            longueur=_nombre(ligne.get("longueur")),
            largeur=_nombre(ligne.get("largeur")),
            quantite=int(_nombre(ligne.get("quantite")) or 1),
        )
        for ligne in lignes_trous_editees
        if _ligne_remplie(ligne)
    ]

    editee = piece.model_copy(deep=True)
    editee.matiere.epaisseur.valeur = epaisseur
    editee.matiere.designation.valeur = matiere_id
    editee.encombrement.largeur.valeur = largeur
    # Tableau vidé → plus de profil : jamais de retour silencieux à l'extrait.
    editee.profil_pliage = (
        ProfilPliage(
            # « inconnue » seulement pour une pièce plate (cotation sans effet) :
            # plus de bascule silencieuse vers « exterieure » (issue #69).
            cotation=cotation or "inconnue",
            rayon_pliage_general=rayon_general,
            elements=elements,
        )
        if elements
        else None
    )
    editee.contours.trous = trous
    return editee, matiere_id, []


def _editer_composants(
    piece: PieceExtraite, referentiel: list[ComposantPydantic]
) -> LectureComposants:
    """Tableau des composants : référence du référentiel à choisir (issue #56)."""
    if not piece.composants:
        return LectureComposants([], [], [], [])
    libelles = {libelle_composant(c): c.reference for c in referentiel}
    libelle_par_reference = {ref: lib for lib, ref in libelles.items()}
    rattachements = [proposer_rattachement(c, referentiel) for c in piece.composants]
    st.caption(
        "Composants (nomenclature) : choisissez la référence du référentiel pour les chiffrer"
    )
    tableau = st.data_editor(
        pd.DataFrame(
            [
                {
                    "composant": c.designation,
                    "type": c.type,
                    "filetage": c.filetage,
                    "quantite": c.quantite,
                    "reference": libelle_par_reference.get(r.reference),
                    "origine": r.explication,
                }
                for c, r in zip(piece.composants, rattachements, strict=True)
            ],
            columns=["composant", "type", "filetage", "quantite", "reference", "origine"],
        ),
        num_rows="fixed",
        key="editeur_composants",
        disabled=["composant", "type", "filetage", "origine"],
        column_config={
            "quantite": st.column_config.NumberColumn(
                "quantite", help="Lue sur le plan.", min_value=1, step=1, required=True
            ),
            "reference": st.column_config.SelectboxColumn(
                "reference", options=list(libelles), required=False
            ),
        },
    )
    return lire_composants(piece.composants, tableau.to_dict("records"), libelles)


def ecran_validation() -> None:
    """Écran 2 : validation humaine — anomalies en tête, 3D, recalcul immédiat."""
    st.title("Validation de la pièce")
    st.caption("⚠️ " + AVERTISSEMENT_RECHARGEMENT)
    # Bouton unique, rendu en premier : reste accessible quoi qu'il arrive
    # plus bas (extraction échouée, saisie bloquée, erreur imprévue).
    if st.button("Retour au dépôt"):
        revenir_au_depot(st.session_state)
        st.rerun()
    resultat_initial: ResultatDevis = st.session_state[CLE_RESULTAT]
    piece_extraite = resultat_initial.piece
    if piece_extraite is None:
        st.error(resultat_initial.erreur or "Aucune pièce extraite.")
        return
    if resultat_initial.extraction_reprise:
        st.info(
            "Plan déjà analysé : extraction reprise sans nouvel appel IA. "
            "Les corrections faites avant un rechargement ne sont pas conservées."
        )
    # Unité du plan avant le formulaire : visible même si la saisie est bloquée.
    if resultat_initial.conversion is not None:
        _afficher_unites(resultat_initial.conversion)
    # La pièce corrigée par l'assistant (acceptations précédentes) fait foi.
    piece: PieceExtraite = st.session_state.get(CLE_PIECE_CORRIGEE) or piece_extraite
    contexte = st.session_state.get(CLE_CONTEXTE, {})
    # Anomalies de la lecture d'origine (l'assistant ne les modifie pas), avant
    # le formulaire : visibles même si la saisie est bloquée (issue #64).
    for ligne in lignes_anomalies(piece_extraite):
        st.warning(f"⚠️ Signalé à la lecture du plan — {ligne}")

    _ecran_assistant(piece)

    with get_session() as session:
        choix_matieres = _choix_matieres(session)
        traitements = sorted(
            {tid for tid in TRAITEMENT_ID_PAR_TYPE.values() if get_traitement(tid, session)}
        )

        designation = piece.matiere.designation.valeur
        matiere = matiere_initiale(
            contexte.get("matiere_id"),
            designation,
            choix_matieres.values(),
            corrigee=designation != piece_extraite.matiere.designation.valeur,
        )
        editee, matiere_id, erreurs_saisie = _editer_piece(
            piece, choix_matieres, matiere, resultat_initial.conversion
        )
        # Rendu même si la saisie est bloquée (pas de formulaire masqué).
        composants = _editer_composants(piece, list_composants(session))
        erreurs_saisie = erreurs_saisie + composants.erreurs
        if editee is None or composants.erreurs:
            for erreur in erreurs_saisie:
                st.error(f"⛔ Saisie incomplète — {erreur}")
            st.info("Corrigez le formulaire : aucun élément n'est supprimé silencieusement.")
            return
        editee.composants = composants.nomenclature

        # --- Anomalies et alertes en tête ------------------------------------
        for probleme in editee.problemes_coherence():
            st.warning(f"⚠️ Cohérence : {probleme}")
        for champ in _champs_peu_surs(editee, session):
            st.warning(f"⚠️ Lecture incertaine — {champ}")
        for message in composants.non_chiffres:
            st.warning(f"⚠️ {message}")

        # --- Recalcul immédiat (chaque modification ré-exécute le script) ----
        resultat = rechiffrer(
            editee,
            matiere_id,
            contexte.get("client_id"),
            contexte.get("quantites"),
            session,
            composants=composants.a_chiffrer,
        )
        _afficher_constats(resultat)
        if resultat.erreur:
            st.error(resultat.erreur)
            return

        # --- Modèle 3D + prix provisoire --------------------------------------
        col_3d, col_prix = st.columns(2)
        with col_3d:
            figure, raison = figure_modele_3d(editee, float(get_parametre("facteur_k", session)))
            if figure is not None:
                st.plotly_chart(figure, width="stretch")
            else:
                st.info(raison)
        with col_prix:
            if resultat.chiffrage is not None:
                st.caption("Prix provisoire")
                st.table(
                    {
                        "Quantité": [p.quantite for p in resultat.chiffrage.paliers],
                        # Chaînes formatées : un float reconverti perdrait l'arrondi
                        # (st.table l'afficherait « 54.3600 », issue #60).
                        "Coût unitaire (€)": [
                            formater_valeur("cout_unitaire_eur", p.cout_unitaire_eur)
                            for p in resultat.chiffrage.paliers
                        ],
                        "Prix unitaire (€)": [
                            formater_valeur("prix_unitaire_eur", p.prix_unitaire_eur)
                            for p in resultat.chiffrage.paliers
                        ],
                    }
                )

        # --- Origine des coûts --------------------------------------------------
        if resultat.chiffrage is not None:
            with st.expander("D'où viennent les coûts ?"):
                st.caption(
                    "Coût(Q) = Σ coûts variables + Σ coûts fixes ÷ Q "
                    "(finition : max(variable, minimum de lot ÷ Q)) ; "
                    "prix = coût ÷ (1 − marge)."
                )
                st.dataframe(
                    [
                        {
                            "Bloc": ligne["bloc"],
                            # Chaînes formatées (2 décimales), cf. vue client.
                            "Variable (€/pièce)": formater_valeur(
                                "cout_unitaire_eur", ligne["variable_eur_piece"]
                            ),
                            "Fixe (€/lot)": formater_valeur(
                                "cout_unitaire_eur", ligne["fixe_eur_lot"]
                            ),
                            "Détail": ligne["detail"],
                        }
                        for ligne in ventilation_couts(resultat.chiffrage)
                    ],
                    hide_index=True,
                )
                st.caption("Trace complète du calcul (figée au chiffrage) :")
                st.dataframe(lignes_trace(resultat.chiffrage), hide_index=True)

        # --- Option traitement de surface --------------------------------------
        traitement = st.selectbox("Option traitement de surface", ["(aucune)"] + traitements)
        traitement_id = None if traitement == "(aucune)" else traitement

        # --- Validation → Devis -------------------------------------------------
        auteur = st.text_input("Votre nom (auteur des modifications)")
        quantite_commandee = None
        if resultat.chiffrage is not None:
            paliers = [p.quantite for p in resultat.chiffrage.paliers]
            quantite_commandee = st.selectbox("Quantité commandée", paliers)
        if st.button(
            "Valider la pièce",
            disabled=resultat.chiffrage is None or not auteur or quantite_commandee is None,
        ):
            client_id = contexte.get("client_id")
            client = get_client(client_id, session) if client_id else None
            marge, origine_marge = marge_initiale(
                client.nom if client else None,
                client.marge_specifique if client else None,
                float(get_parametre("marge_defaut", session)),
            )
            option = (
                calculer_bloc_finition(editee, resultat.flan, session, traitement_id=traitement_id)
                if traitement_id and resultat.flan
                else None
            )
            devis = Devis(
                id=f"D-{date.today().year}-{uuid.uuid4().hex[:4].upper()}",
                client_id=client_id,
                matiere_id=matiere_id,
                piece_validee=editee,
                chiffrage=resultat.chiffrage,
                flan=resultat.flan,
                marge=marge,
                origine_marge=origine_marge,
                options=[option] if option else [],
                quantite_commandee=quantite_commandee,
                auteur=auteur,
                date_creation=datetime.now(),
            )
            devis.valider(auteur)
            # Journal des corrections de l'assistant (proposées et leur issue).
            for correction in st.session_state.get(CLE_CORRECTIONS, []):
                devis.modifications.append(
                    Modification(
                        auteur=auteur,
                        date=datetime.now(),
                        champ="correction_ia",
                        avant=correction["texte"],
                        apres=(
                            f"{correction['issue']} "
                            f"({correction['nb_modifications']} modification(s))"
                        ),
                    )
                )
            st.session_state[CLE_DEVIS] = devis
            st.rerun()


# `streamlit run` exécute le script comme __main__ ; le garde-fou permet
# aussi l'import des fonctions pures dans les tests.
if __name__ == "__main__":
    main()

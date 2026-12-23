"""Anti-hallucination TurnActionGuard, domain claim detectors, and Native-First Policy interceptor.

Eliminates all four real-time voice agent hallucination vectors:
1. Claiming an action succeeded with ZERO mutating tools executed in the current turn.
2. Read-only bypass (calling search_files / list_windows and then claiming "J'ai ouvert...").
3. Domain mismatch (claiming "J'ai mis le volume à 30%" when audio_control never ran!).
4. Contradicting a failed/unverified/ambiguous tool receipt (claiming "C'est fait" after ok=False).
Plus: blocks keyboard_action from sending volume/media keys and redirects to native API tools.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any

# Detects when the user challenges, doubts, or asks Jarvis to verify what is actually displayed on screen
USER_CHALLENGE_REGEX = re.compile(
    r"\b("
    r"tu (?:n')?(?:y es|l'as|as) pas|t'(?:y es|as) pas|pas affich[eé]|pas ouvert|pas [àa] la page|"
    r"hallucin|c'est faux|pas bon|je (?:ne )?vois pas|t'es s[ûu]r|tu es s[ûu]r|v[eé]rifie|"
    r"regarde l'[eé]cran|pense qu'on est|non[, ]+non|non pas|il est o[ùu]|elle est o[ùu]|"
    r"tu t'es tromp[eé]|t'es pas dessus|tu n'es pas dessus|c'est pas (?:la bonne|le bon|[çc]a)"
    r")\b",
    flags=re.IGNORECASE,
)

# Detects when Jarvis insists something IS visible/open/at page N without looking at a screenshot
VISUAL_AFFIRMATION_REGEX = re.compile(
    r"\b("
    r"oui|si|pourtant|bien affich[eé]e?s?|bien ouverte?s?|bien [àa] la page|bien visible|"
    r"est (?:bien )?affich[eé]e?|l'[eé]cran affiche|je confirme|nous sommes (?:bien )?[àa] la page|"
    r"je suis (?:bien )?[àa] la page|tu es (?:bien )?[àa] la page"
    r")\b",
    flags=re.IGNORECASE,
)

# Prevents false positives when Jarvis honestly reports an error, asks a question, or explains why it failed
NEGATIVE_OR_QUESTION_REGEX = re.compile(
    r"\b("
    r"je n'ai pas|n'a pas|impossible|échoué|erreur|introuvable|aucun|"
    r"plusieurs|lequel|laquelle|lesquels|veux-tu|souhaites-tu|peux-tu confirmer|"
    r"je ne peux pas|ne fonctionne pas|déjà au (?:maximum|minimum)"
    r")\b",
    flags=re.IGNORECASE,
)

# Domain-tagged positive completion claim patterns in spoken French
DOMAIN_CLAIM_PATTERNS: dict[str, re.Pattern[str]] = {
    "system_audio": re.compile(
        r"\b("
        r"(?:j'ai |je viens de )?(?:mis|réglé|baissé|monté|augmenté|diminué|coupé|remis) (?:le )?(?:son|volume)|"
        r"le (?:son|volume) est (?:maintenant )?(?:à \d+|coupé|en muet|réactivé)|"
        r"c'est (?:en muet|coupé|réglé à \d+\s*%)"
        r")\b",
        flags=re.IGNORECASE,
    ),
    "system_display": re.compile(
        r"\b("
        r"(?:j'ai |je viens de )?(?:mis|réglé|baissé|monté|augmenté|diminué) la luminosité|"
        r"la luminosité est (?:maintenant )?à \d+"
        r")\b",
        flags=re.IGNORECASE,
    ),
    "system_media": re.compile(
        r"\b("
        r"j'ai (?:mis en pause|relancé|repris|passé|changé|coupé) (?:la musique|la vidéo|la piste|la lecture)|"
        r"c'est en pause|piste suivante|piste précédente"
        r")\b",
        flags=re.IGNORECASE,
    ),
    "document": re.compile(
        r"\b("
        r"(?:j'ai |je viens d'|nous sommes |voici |je suis )(?:passé |allé |sauté |rendu )?(?:à |a )la page \d+|"
        r"j'ai (?:zoomé|dézoomé|tourné la page)"
        r")\b",
        flags=re.IGNORECASE,
    ),
    "scroll": re.compile(
        r"\b("
        r"j'ai (?:scrollé|défilé|descendu|remonté)|"
        r"je viens de (?:scroller|défiler|descendre|remonter)"
        r")\b",
        flags=re.IGNORECASE,
    ),
    "browser": re.compile(
        r"\b("
        r"j'ai (?:ouvert|fermé|changé|actualisé) (?:l'onglet|un nouvel onglet|la page)|"
        r"je viens d'(?:ouvrir|fermer) (?:l'onglet|un nouvel onglet)"
        r")\b",
        flags=re.IGNORECASE,
    ),
    "ui_control": re.compile(
        r"\b("
        r"j'ai (?:cliqué sur|appuyé sur|coché|décoché|activé|désactivé|sélectionné|rempli|saisi)|"
        r"je viens de (?:cliquer sur|cocher|remplir|saisir)"
        r")\b",
        flags=re.IGNORECASE,
    ),
    "productivity": re.compile(
        r"\b("
        r"j'ai (?:mis|lancé|annulé|copié|collé|verrouillé) (?:un minuteur|le minuteur|le texte|l'écran|une capture)|"
        r"le minuteur est (?:lancé|réglé|annulé)"
        r")\b",
        flags=re.IGNORECASE,
    ),
    "generic_action": re.compile(
        r"\b("
        r"j'ai (?:ouvert|lancé|fermé|cliqué|tapé|écrit|affiché|minimisé|maximisé|effectué|fait)|"
        r"je viens (?:de |d')(?:ouvrir|lancer|fermer|cliquer|taper|écrire|afficher)|"
        r"je (?:t'affiche|bascule sur|passe sur|mets au premier plan|ramène la fenêtre)|"
        r"c'est (?:ouvert|lancé|fermé|fait|affiché)|"
        r"voilà[, ]+(?:j'ai|c'est|la page est)"
        r")\b",
        flags=re.IGNORECASE,
    ),
}

DOMAIN_TOOL_HINTS: dict[str, str] = {
    "system_audio": "audio_control",
    "system_display": "brightness_control",
    "system_media": "media_control",
    "document": "document_action ou open_file_or_folder(page=N)",
    "scroll": "scroll_active_window",
    "browser": "browser_action",
    "ui_control": "click_ui_element, type_into_field ou click_screen_text",
    "productivity": "clipboard_action, timer_alarm ou quick_pc_action",
    "generic_action": "l'outil PC correspondant (open_file_or_folder, launch_app, click_ui_element, window_action, etc.)",
}

# Keyboard keys that MUST NEVER be faked via keyboard_action because dedicated native APIs exist
BLOCKED_KEYBOARD_KEYS: dict[str, tuple[str, str]] = {
    "volumeup": ("audio_control", "Utilise audio_control(action='change', delta=+10) au lieu du clavier."),
    "volumedown": ("audio_control", "Utilise audio_control(action='change', delta=-10) au lieu du clavier."),
    "volumemute": ("audio_control", "Utilise audio_control(action='mute' ou 'toggle_mute') au lieu du clavier."),
    "playpause": ("media_control", "Utilise media_control(action='toggle_play_pause') au lieu du clavier."),
    "nexttrack": ("media_control", "Utilise media_control(action='next') au lieu du clavier."),
    "prevtrack": ("media_control", "Utilise media_control(action='previous') au lieu du clavier."),
    "stop": ("media_control", "Utilise media_control(action='stop') au lieu du clavier."),
}


def check_keyboard_policy(args: dict[str, Any]) -> dict[str, Any] | None:
    """Reject keyboard_action attempts to bypass native audio/media APIs."""
    candidates: list[str] = []
    if args.get("key"):
        candidates.append(str(args["key"]).strip().lower())
    if isinstance(args.get("keys"), list):
        candidates.extend(str(k).strip().lower() for k in args["keys"])
    for k in candidates:
        if k in BLOCKED_KEYBOARD_KEYS:
            target_tool, msg = BLOCKED_KEYBOARD_KEYS[k]
            return {
                "ok": False,
                "verified": False,
                "redirect_tool": target_tool,
                "error": f"Interdit via keyboard_action : {msg}",
            }
    return None


@dataclass(slots=True)
class ToolOutcome:
    tool: str
    domain: str
    mutating: bool
    ok: bool
    verified: bool
    ambiguous: bool = False
    screen_verified: bool = False


@dataclass
class TurnActionGuard:
    """Per-turn ground-truth ledger detecting missing, mismatched, or contradicted action claims."""

    outcomes: list[ToolOutcome] = field(default_factory=list)
    correction_sent: bool = False
    last_user_text: str = ""

    def reset(self) -> None:
        self.outcomes.clear()
        self.correction_sent = False

    def record_user_text(self, text: str) -> None:
        self.last_user_text = text

    def record_outcome(
        self,
        tool: str,
        domain: str,
        mutating: bool,
        result: dict[str, Any],
    ) -> None:
        self.outcomes.append(
            ToolOutcome(
                tool=tool,
                domain=domain,
                mutating=mutating,
                ok=bool(result.get("ok", False)),
                verified=bool(result.get("verified", result.get("ok", False))),
                ambiguous=bool(result.get("ambiguous", False)),
                screen_verified=bool(
                    result.get("screenshot_taken")
                    or result.get("screen_attached")
                    or tool == "verify_screen_visual"
                ),
            )
        )

    @staticmethod
    def detect_claimed_domains(spoken_text: str) -> set[str]:
        if not spoken_text or NEGATIVE_OR_QUESTION_REGEX.search(spoken_text):
            return set()
        found: set[str] = set()
        for domain, pattern in DOMAIN_CLAIM_PATTERNS.items():
            if pattern.search(spoken_text):
                found.add(domain)
        return found

    def evaluate_turn(self, full_spoken_text: str) -> str | None:
        """Return a corrective system prompt message if Jarvis hallucinated an action or denied a user challenge."""
        if self.correction_sent:
            return None

        # Vector 5 (CRITICAL): User doubted/challenged what is on screen ("tu y es pas", "tu l'as pas affiché",
        # "tu hallucines"), and Jarvis insisted ("si", "oui, bien affiché") WITHOUT taking a real screenshot!
        if self.last_user_text and USER_CHALLENGE_REGEX.search(self.last_user_text):
            has_visual_check = any(o.screen_verified and o.ok for o in self.outcomes)
            if not has_visual_check and full_spoken_text and not NEGATIVE_OR_QUESTION_REGEX.search(full_spoken_text):
                if VISUAL_AFFIRMATION_REGEX.search(full_spoken_text) or self.detect_claimed_domains(full_spoken_text):
                    self.correction_sent = True
                    return (
                        "ALERTE SYSTÈME CRITIQUE : L'utilisateur conteste ou vérifie ce qui est affiché à l'écran, "
                        "mais tu as répondu 'oui/si' SANS prendre de capture visuelle ! "
                        "Appelle OBLIGATOIREMENT verify_screen_visual(expectation=...) MAINTENANT pour regarder "
                        "une vraie capture d'écran avant de répondre, et reconnais honnêtement ton erreur si l'écran montre autre chose."
                    )

        claimed = self.detect_claimed_domains(full_spoken_text)
        if not claimed:
            return None

        mutating_outcomes = [o for o in self.outcomes if o.mutating]

        # Vector 1 & 2: Claimed an action succeeded, but ZERO mutating tools ran (even if a read-only tool ran!)
        if not mutating_outcomes:
            self.correction_sent = True
            specific = [d for d in claimed if d != "generic_action"]
            hints = ", ".join(DOMAIN_TOOL_HINTS[d] for d in (specific or ["generic_action"]))
            return (
                "ALERTE SYSTÈME ANTI-HALLUCINATION : Tu viens d'affirmer à l'oral avoir effectué une action, "
                f"mais AUCUN outil d'action n'a été exécuté ! Appelle RÉELLEMENT {hints} maintenant "
                "et attends la réponse vérifiée avant de confirmer."
            )

        # Vector 3: Specific domain claimed (e.g. volume, brightness, document page, scroll) without matching domain tool!
        specific_domains = [d for d in claimed if d != "generic_action"]
        executed_domains = {o.domain for o in mutating_outcomes}
        # Note: open_file_or_folder(page=N) lives in domain "files" but can satisfy "document" when page_opened is set
        for dom in specific_domains:
            if dom == "document" and ("document" in executed_domains or any(o.tool == "open_file_or_folder" for o in mutating_outcomes)):
                continue
            if dom == "ui_control" and ("ui_control" in executed_domains or "gui" in executed_domains):
                continue
            if dom not in executed_domains:
                self.correction_sent = True
                hint = DOMAIN_TOOL_HINTS.get(dom, dom)
                return (
                    f"ALERTE SYSTÈME : Tu as annoncé un changement ({dom}) sans appeler {hint}. "
                    f"Appelle {hint} maintenant pour effectuer réellement l'action et lire le résultat exact."
                )

        # Vector 4: Contradiction — the latest mutating tool FAILED or was AMBIGUOUS, yet Jarvis claimed success!
        latest = mutating_outcomes[-1]
        if not latest.ok or latest.ambiguous:
            self.correction_sent = True
            return (
                f"ALERTE SYSTÈME : Ton dernier outil ({latest.tool}) a renvoyé ok={latest.ok}, "
                f"ambiguous={latest.ambiguous}. Ne prétends PAS que l'action a réussi : "
                "corrige-toi honnêtement auprès de l'utilisateur ou demande-lui de préciser."
            )

        return None

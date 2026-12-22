"""Paste-lane walkthroughs (ADR 0043): where each credential comes from,
shown inside the form that asks for it.

The audience is written into the copy: people who have never minted an API
key, who log in to exactly one thing today (their Google account), and for
whom "the provider's token endpoint" is noise. Every walkthrough opens by
saying what the thing being pasted IS, numbers the clicks, spells every
button label they will actually see, and repeats the traps measured on the
reference drives (the secret shows once; Contabo has TWO passwords on one
page; OpenCode's console is the only door because its API forbids minting
personal keys). Both front-ends read this one source: the hub renders it as
HTML (with redacted screenshots once captured), the TUI renders it as
numbered plain text. Zero-paste survives only where the provider offers a
native handshake — OpenRouter's OAuth button, Cloudflare's device pairing,
the Tailscale claim.

Images live beside this module under ``walkthrough/<slug>/`` (package data,
served by the hub's ``/assets/`` lane). They are REDACTED captures — the
same character-precise blur the screenshot studio uses (``screenshots/``);
an operator's email, display name, avatar, card digits, and any key
fragment are blurred pixel-exact before anything is committed. A step's
``image`` field names the file; empty renders text only, so the guide ships
complete and photos enrich it lane by lane.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# Shared opening lines: the concept explanation, said once per provider in
# plain words. Kept as data so the TUI and the HTML render the SAME voice.
KEY_MEANING = (
    "An API key is a long random password this website gives YOU, so other "
    "programs (here: your new server) can use your account without your real "
    "login password. Anyone who holds it can act as that key, so it stays in "
    "your env file — never in a screenshot we commit."
)


@dataclass(frozen=True)
class Step:
    """One walkthrough step. ``text`` may hold the literal word ``LINK`` —
    the renderers substitute a live anchor for ``url`` there; otherwise the
    link trails the sentence. ``plain_extra`` is the URL shown in text mode
    (a terminal cannot render an anchor, so the TUI prints it after)."""

    text: str
    url: str = ""
    image: str = ""  # walkthrough/<slug>/<image> filename, "" = no picture
    link_label: str = ""  # anchor text when the step carries a URL


@dataclass(frozen=True)
class Walkthrough:
    title: str
    intro: str
    steps: tuple[Step, ...]

    def as_text(self) -> list[str]:
        """The TUI rendering: title, intro, numbered steps, every URL
        spelled out in full (terminals show links as text or nothing)."""
        lines = [self.title, self.intro]
        for number, step in enumerate(self.steps, start=1):
            text = step.text
            if step.url:
                if "LINK" in text:
                    text = text.replace("LINK", step.url)
                else:
                    text = f"{text}  {step.url}"
            lines.append(f"{number}. {text}")
        return lines


WALKTHROUGH_DIR = Path(__file__).parent / "walkthrough"

WALKTHROUGHS: dict[str, Walkthrough] = {
    "contabo": Walkthrough(
        title="Contabo: getting your four API values (about 3 minutes)",
        intro=(
            KEY_MEANING + " Contabo asks for FOUR values together — the form above has a box "
            "for each. All four live on ONE page of your Contabo account. A word "
            "of warning before you start: this page holds TWO passwords, and "
            "only one of them is what the form wants."
        ),
        steps=(
            Step(
                text=(
                    "Go to LINK (this is just your normal Contabo account — the "
                    "same login you use to see your bills and servers). Sign in "
                    "the way you always sign in."
                ),
                url="https://my.contabo.com/account/api_access",
                link_label="my.contabo.com/account/api_access",
            ),
            Step(
                text=(
                    "On that page you'll see a box titled API Access with two "
                    "values already filled in: a Client ID (a code shaped like "
                    "12ab34cd-…) and a Secret (a longer code with a Show/copy "
                    "button). Copy both into the first two boxes of our form. "
                    "If the box instead shows a Create button, click it once — "
                    "Contabo prints your Secret right then and only ever shows "
                    "it complete on that screen, so copy it immediately."
                ),
            ),
            Step(
                text=(
                    "Still on that page there's a SEPARATE password form 'for API "
                    "access'. Type any strong password of your own choosing into "
                    "it and save. This is the value our form calls the API "
                    "password — it is NOT the password you just used to log in to "
                    "the website (two different passwords live on this one page; "
                    "mixing them up is the single most common failure)."
                ),
            ),
            Step(
                text=(
                    "The 'API user' box in our form is simply the email address "
                    "you log in with. Once all four boxes are filled, press "
                    "Verify — our wizard quietly tests the four against Contabo's "
                    "own system before it writes anything down, and tells you in "
                    "plain words if one of them is off."
                ),
            ),
            Step(
                text=(
                    "Optional, only if you want a second person on this account: "
                    "type their email into the form's second-user box. We ask "
                    "Contabo to invite them; Contabo emails THEM a link to pick "
                    "their own password — no password ever passes through us. "
                    "Prefer the point-and-click way? The same list is under "
                    "Users & Permissions in the account menu."
                ),
            ),
        ),
    ),
    "openrouter": Walkthrough(
        title="OpenRouter: getting an API key (about 2 minutes)",
        intro=(
            KEY_MEANING + " Two ways in, and the first one means you never copy anything: "
            "the SIGN IN TO OPENROUTER button below sends you to OpenRouter's "
            "own sign-in page, and when you approve there the brand-new key "
            "comes back to the wizard by itself."
        ),
        steps=(
            Step(
                text=(
                    "Easiest: press the Sign in to OpenRouter button on this "
                    "form. Your browser opens OpenRouter's official sign-in "
                    "(the same page you'd reach by hand), you approve, and the "
                    "wizard receives a fresh key automatically — it never "
                    "passes through a box you have to copy."
                ),
            ),
            Step(
                text=(
                    "Or do it by hand on LINK: sign in the way you always "
                    "(Google button or the email-a-login-link option, whichever "
                    "you used when you created the account)."
                ),
                url="https://openrouter.ai/keys",
                link_label="openrouter.ai/keys",
            ),
            Step(
                text=(
                    "Click the Create key button, give it a name you'll "
                    "recognise later (dokploy-wizard is fine), and confirm. "
                    "OpenRouter now shows you the key — it starts with "
                    "sk-or-v1- and looks like random noise. Copy it the moment "
                    "you see it: that full value is displayed exactly once in "
                    "the account's lifetime; after reload you only see a mask."
                ),
            ),
            Step(
                text=(
                    "Paste it into the key box above and press Verify. We test "
                    "the key against OpenRouter's own website first — if it "
                    "doesn't work, nothing gets written and the form says why."
                ),
            ),
            Step(
                text=(
                    "Want a SECOND key for your terminal (the opencode CLI)?"
                    " Either run the Sign-in button once more and tick the CLI "
                    "box, or create a second key by hand and paste it into the "
                    "CLI box. Two keys means cancelling one never turns off the "
                    "other."
                ),
            ),
        ),
    ),
    "nvidia": Walkthrough(
        title="NVIDIA NIM: getting an API key (about 3 minutes)",
        intro=(
            KEY_MEANING + " NVIDIA's account system is a little baroque (one website for "
            "browsing models, another for the keys) — the numbered clicks below "
            "walk you through exactly what you'll see on screen."
        ),
        steps=(
            Step(
                text=(
                    "Open LINK and sign in with your NVIDIA account (the same "
                    "one you'd use for GeForce experiences; creating one is "
                    "free). This site is NVIDIA's 'playground' for their AI "
                    "models."
                ),
                url="https://build.nvidia.com",
                link_label="build.nvidia.com",
            ),
            Step(
                text=(
                    "Click the round avatar at the top-right corner of the page "
                    "and choose API Keys from the menu that drops down. Your "
                    "browser moves to a second NVIDIA address ("
                    "org.ngc.nvidia.com) — that's normal, it's the billing side "
                    "of the same account."
                ),
            ),
            Step(
                text=(
                    "On the API Keys page click the Generate Personal Key (or "
                    "Add Key) button. A small form opens: tick the Inference "
                    "checkbox for the Admin Scope (that's the permission your "
                    "server needs — 'I can make the models answer questions'), "
                    "pick any expiry you're comfortable with, and confirm."
                ),
            ),
            Step(
                text=(
                    "NVIDIA shows the new key once — it starts with nvapi- and "
                    "is long. Copy it straight away (there's usually a little "
                    "copy icon); after this screen you'll only ever see a mask."
                ),
            ),
            Step(
                text=(
                    "Paste it into the key box above and press Verify. We ask "
                    "NVIDIA's own model list for an answer with your key; a "
                    "good key writes your config, anything else just tells you."
                ),
            ),
        ),
    ),
    "opencode": Walkthrough(
        title="OpenCode Go: getting your API keys (about 2 minutes)",
        intro=(
            KEY_MEANING + " OpenCode is deliberately strict about these: their own help "
            "says a key can never create another key, so NOTHING can fetch "
            "this for you — the console page is the one door, and the wizard's "
            "job is only to check what you paste before it writes it down."
        ),
        steps=(
            Step(
                text=(
                    "Open LINK and sign in (the Google button is the usual "
                    "way — it's the same Google login you already know)."
                ),
                url="https://app.opencode.ai/settings/api-keys",
                link_label="app.opencode.ai/settings/api-keys",
            ),
            Step(
                text=(
                    "Click Create key (sometimes labeled Add). Give it a name "
                    "you'll remember — 'wizard' is fine. The site shows you the "
                    "new key, which starts with oc_sk-, exactly once: copy it "
                    "the moment it appears."
                ),
            ),
            Step(
                text=(
                    "Make a SECOND key the same way, and paste that one into "
                    "the CLI box on our form instead. Why two? One key is for "
                    "your new server, the other for the opencode command on "
                    "your computer — separate keys mean you can switch one off "
                    "later without breaking the other."
                ),
            ),
            Step(
                text=(
                    "Back on our form, press Verify. Each key you pasted is "
                    "tested against OpenCode's live model list first — working "
                    "keys get written, dead keys get explained."
                ),
            ),
        ),
    ),
}

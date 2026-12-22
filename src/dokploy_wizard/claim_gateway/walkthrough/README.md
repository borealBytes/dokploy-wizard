# Walkthrough captures (ADR 0043)

One directory per provider slug (`contabo/`, `openrouter/`, `nvidia/`,
`opencode/`), one PNG per guided step, named for what the beginner sees
(`api-access-card.png`, `create-key-button.png`). A step's `image` field in
`walkthroughs.py` names the file; empty renders text only, so the guides
ship complete and pictures enrich them lane by lane.

**Redaction is the admission ticket.** Captures come from a real operator
account, so the studio pipeline runs before anything lands here: the
screenshot studio's Range-rect blur (`screenshots/redact.mjs`, patterns from
`redact.env`) over the operator's email, display name, avatar, any card
digits, and every key fragment. A capture with a readable identity is a
bug, not a screenshot. The `/assets/` lane serves PNGs only.

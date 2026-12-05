#!/usr/bin/env python3
"""Re-word scheduled descriptions that were all stamped from one template sentence.

Why this exists: the Performance template had a single description wording, and a bulk
apply put it on every photo from a shoot. The queue therefore holds a hundred-odd
captions shaped

    <who> on stage during "<show>" at <venue>, <city>. <Mon YYYY>.

with only the name changing. The template now carries several wordings (see
caption_text.split_variants and migration 0042), which fixes every post titled from here
on — and none of the ones already waiting. This re-words those.

No language model, on purpose. The earlier de-duplication pass used one and had to
reject a share of its output for inventing promotional language and reformatting dates.
Here the sentence is taken apart into the five facts it was built from and put back
together with a different wording, so a fact cannot be dropped, added or rephrased —
only moved. A description that does not parse cleanly as that sentence is left alone;
hand-written captions are never touched.

Runs inside the backend container:

    docker compose exec -T backend python tools/reshape_descriptions.py          # dry run
    docker compose exec -T backend python tools/reshape_descriptions.py --apply

Only posts that are scheduled and not yet published are considered. The dry run and the
apply that follows it produce the same assignment (the shuffle is seeded). --apply first
writes every original to data/reshape_descriptions_before-<stamp>.json, and --restore
<that file> puts them back.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import caption_text  # noqa: E402

ACTOR = "caption_reshape"
SEED = "reshape-descriptions-v1"

# The template sentence, in every form the queue holds it. An earlier pass varied the
# verb, so "on stage during" also appears as "performing at", "during", "at" and so on.
# Curly and straight quotes are both matched and whichever the post used is kept.
_SENTENCE = re.compile(
    r"^(?P<performer>.+?) "
    r"(?:on stage during|on stage at|performing during|performing at|performing in|during|at|in) "
    r"(?P<open>[\"“])(?P<event>[^\"“”]+)(?P<close>[\"”]),? "
    r"(?:at |in )?(?P<venue>.+), (?P<city>[^,.]+)\. "
    r"(?P<date>[A-Z][a-z]{2,8} \d{4})\.?$"
)
_HANDLE = re.compile(r"@[A-Za-z0-9_.]+")
_FIELDS = ("performer", "event", "venue", "city", "date")


def parse(description: str | None) -> dict[str, str] | None:
    """The five template fields, or None when this isn't the template sentence."""
    text = (description or "").strip()
    if "\n" in text:
        return None
    match = _SENTENCE.match(text)
    return match.groupdict() if match else None


def render(wording: str, fields: dict[str, str]) -> str:
    """Fill a wording, keeping the quote characters this post was written with."""
    text = wording
    if fields["open"] != '"':
        text = text.replace('"{event}"', f"{fields['open']}{{event}}{fields['close']}")
    for key in _FIELDS:
        text = text.replace("{%s}" % key, fields[key])
    return text


def _problem(old: str, new: str, title: str, fields: dict[str, str]) -> str | None:
    """Why this rewrite must not be used, or None when it is safe."""
    if "{" in new or "}" in new:
        return "wording uses a field the sentence doesn't have"
    for key in _FIELDS:
        if fields[key] not in new:
            return f"lost the {key}"
    if sorted(_HANDLE.findall(old)) != sorted(_HANDLE.findall(new)):
        return "handles changed"
    if caption_text.title_is_redundant(title, old) and not caption_text.title_is_redundant(title, new):
        return "the title would come back on top of the caption"
    return None


def plan(rows: list[dict], wordings: list[str]) -> tuple[list[dict], list[dict]]:
    """Decide the new description for each row.

    rows: dicts with id, title, description, in publishing order. Returns (changes,
    skipped). Wordings are dealt like cards — each used once before any repeats, and
    never the same twice running — so posts that go out on consecutive days differ.
    A post whose dealt wording fails a check keeps its current text rather than taking
    another's turn.
    """
    rng = random.Random(SEED)
    changes: list[dict] = []
    skipped: list[dict] = []
    deck: list[str] = []
    last: str | None = None
    for row in rows:
        old = (row["description"] or "").strip()
        fields = parse(old)
        if fields is None:
            skipped.append({"id": row["id"], "description": old, "why": "not the template sentence"})
            continue
        if not deck:
            deck = list(wordings)
            rng.shuffle(deck)
            if len(deck) > 1 and deck[0] == last:
                deck[0], deck[1] = deck[1], deck[0]
        wording = deck.pop(0)
        last = wording
        new = render(wording, fields)
        why = _problem(old, new, row.get("title") or "", fields)
        if why:
            skipped.append({"id": row["id"], "description": old, "why": why})
        elif new != old:
            changes.append({"id": row["id"], "old": old, "new": new})
    return changes, skipped


def _queue(db) -> list[dict]:
    from sqlalchemy import select
    from models import Post

    posts = db.execute(
        select(Post)
        .where(Post.posted_at.is_(None), Post.scheduled_at.is_not(None))
        .order_by(Post.scheduled_at.asc(), Post.id.asc())
    ).scalars().all()
    return [{"id": p.id, "title": p.title, "description": p.description} for p in posts]


def _wordings(db) -> list[str]:
    from models import TitleTemplate

    template = db.get(TitleTemplate, "tpl_performance")
    return caption_text.split_variants(template.description_template if template else "")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    ap.add_argument("--restore", metavar="FILE", help="put back the originals from a snapshot")
    ap.add_argument("--show", type=int, default=12, help="how many before/after pairs to print")
    args = ap.parse_args()

    from database import SessionLocal
    from models import Post
    from services import events

    db = SessionLocal()
    try:
        if args.restore:
            originals = json.loads(Path(args.restore).read_text())
            restored = 0
            for item in originals:
                post = db.get(Post, item["id"])
                # Only where the text is still what this tool wrote, and the post hasn't
                # gone out since: an edit made afterwards is not ours to undo.
                if post and post.posted_at is None and (post.description or "").strip() == item["new"]:
                    post.description = item["old"]
                    events.log_event(db, post_id=post.id, event_type="edited", actor=ACTOR,
                                     details={"fields": ["description"], "restored": True})
                    restored += 1
            db.commit()
            print(f"restored {restored} of {len(originals)}")
            return 0

        wordings = _wordings(db)
        if len(wordings) < 2:
            print("The Performance template has one wording, so there is nothing to vary with.\n"
                  "Add alternates in Settings → Title Templates (or run the 0042 migration).")
            return 1
        rows = _queue(db)
        changes, skipped = plan(rows, wordings)
        unparsed = sum(1 for s in skipped if s["why"] == "not the template sentence")
        print(f"{len(rows)} scheduled posts · {len(changes)} to re-word · "
              f"{unparsed} left alone (not the template sentence) · "
              f"{len(skipped) - unparsed} held back by a check")
        for s in skipped:
            if s["why"] != "not the template sentence":
                print(f"  held back ({s['why']}): {s['description']!r}")
        for change in changes[: args.show]:
            print(f"\n  - {change['old']}\n  + " + change["new"].replace("\n", "\n    "))
        if not args.apply:
            print("\nDry run. Nothing written; re-run with --apply.")
            return 0

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        snapshot = Path(__file__).resolve().parents[1] / "data" / f"reshape_descriptions_before-{stamp}.json"
        snapshot.write_text(json.dumps(changes, indent=1, ensure_ascii=False))
        for change in changes:
            post = db.get(Post, change["id"])
            if post is None or post.posted_at is not None or (post.description or "").strip() != change["old"]:
                continue   # published or edited since the plan was made
            post.description = change["new"]
            events.log_event(db, post_id=post.id, event_type="edited", actor=ACTOR,
                             details={"fields": ["description"]})
        db.commit()
        print(f"\nApplied. Originals saved to {snapshot}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())

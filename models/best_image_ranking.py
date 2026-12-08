"""Ranking for the best image of the week / month / year.

Pure logic: takes image documents (as stored in ``image_messages``) and
returns the podium, with ties handled. No Discord or MongoDB in here so it
can be tested on its own.

How images are ranked
---------------------
1. Higher net score (👍 minus 👎) wins.
2. On the same net score, fewer 👎 wins: an image that reached 14 with no
   downvotes was liked more cleanly than one that got there 20 to 6.
3. If two images are still level after that, they are genuinely tied and
   **share the place**. Nobody loses a title to a coin flip or to having
   posted a few hours later.

Places use competition ranking ("1224"): two images sharing 1st place are
followed by 3rd place, not 2nd. A podium of size N shows every image whose
place is N or better, so a tie for the last podium spot shows all of them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Sequence

# Discord allows 10 embeds per message; one is the header.
MAX_IMAGE_EMBEDS = 9

PLACE_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def place_label(place: int) -> str:
    medal = PLACE_MEDALS.get(place, "🏅")
    return f"{medal} {ordinal(place)}"


def _score(doc: Dict) -> int:
    return int(doc.get("score") or 0)


def _downvotes(doc: Dict) -> int:
    return int(doc.get("thumbs_down") or 0)


def _created(doc: Dict) -> datetime:
    created = doc.get("created_at")
    return created if isinstance(created, datetime) else datetime.max


def rank_key(doc: Dict):
    """What decides the order. Equal keys are a genuine tie."""
    return (-_score(doc), _downvotes(doc))


def display_key(doc: Dict):
    """Full sort order: the rank key, then oldest first purely for a stable
    display order inside a shared place (it never changes anyone's place)."""
    return rank_key(doc) + (_created(doc), str(doc.get("message_id", "")))


@dataclass
class Place:
    place: int                      # 1, 2, 3... (competition ranking)
    images: List[Dict]              # one image, or several sharing the place

    @property
    def shared(self) -> bool:
        return len(self.images) > 1

    @property
    def score(self) -> int:
        return _score(self.images[0])

    @property
    def downvotes(self) -> int:
        return _downvotes(self.images[0])


@dataclass
class TieBreak:
    """Two places that had the same net score, split by downvotes."""
    score: int
    higher: Place
    lower: Place


@dataclass
class Podium:
    places: List[Place] = field(default_factory=list)
    tie_breaks: List[TieBreak] = field(default_factory=list)
    # Images that made the podium but could not get their own embed.
    overflow: List[Dict] = field(default_factory=list)
    eligible_count: int = 0

    @property
    def empty(self) -> bool:
        return not self.places

    @property
    def winners(self) -> List[Dict]:
        """Every image sharing 1st place."""
        return self.places[0].images if self.places else []

    @property
    def has_ties(self) -> bool:
        return bool(self.tie_breaks) or any(p.shared for p in self.places)

    def images(self) -> List[Dict]:
        return [img for p in self.places for img in p.images]

    def winner_author_ids(self) -> List[str]:
        """Distinct authors in 1st place, in display order."""
        seen: List[str] = []
        for img in self.winners:
            author_id = str(img.get("author_id", ""))
            if author_id and author_id not in seen:
                seen.append(author_id)
        return seen


def group_places(images: Sequence[Dict], min_score: int = 1) -> List[Place]:
    """Every eligible image grouped into places, best first."""
    eligible = sorted((d for d in images if _score(d) >= min_score), key=display_key)
    places: List[Place] = []
    position = 0
    for doc in eligible:
        position += 1
        if places and rank_key(places[-1].images[0]) == rank_key(doc):
            places[-1].images.append(doc)
        else:
            places.append(Place(place=position, images=[doc]))
    return places


def build_podium(
    images: Sequence[Dict],
    size: int = 1,
    min_score: int = 1,
    max_image_embeds: int = MAX_IMAGE_EMBEDS,
) -> Podium:
    """The top ``size`` places, with every tie kept together.

    ``size=1`` gives the winner(s) only; ``size=3`` gives 1st to 3rd.
    Images scoring below ``min_score`` never place: a 0-score image is not
    "the most upvoted" of anything.
    """
    size = max(1, int(size))
    all_places = group_places(images, min_score=min_score)
    podium = Podium(eligible_count=sum(len(p.images) for p in all_places))

    for place in all_places:
        if place.place > size:
            break
        podium.places.append(place)

    # Neighbouring places on the same net score were split by downvotes.
    for higher, lower in zip(podium.places, podium.places[1:]):
        if higher.score == lower.score:
            podium.tie_breaks.append(TieBreak(score=higher.score, higher=higher, lower=lower))

    # The last podium place may also have been split from the first place
    # *off* the podium; say so, or a runner-up wonders why they're missing.
    if podium.places and len(all_places) > len(podium.places):
        last, nxt = podium.places[-1], all_places[len(podium.places)]
        if last.score == nxt.score:
            podium.tie_breaks.append(TieBreak(score=last.score, higher=last, lower=nxt))

    shown = podium.images()
    if len(shown) > max_image_embeds:
        podium.overflow = shown[max_image_embeds:]

    return podium


def best_image(images: Sequence[Dict], min_score: Optional[int] = None) -> Optional[Dict]:
    """The single top image by the same rules (first in display order).

    ``min_score=None`` ranks every image, including zero and negative ones.
    """
    floor = min_score if min_score is not None else -(10 ** 9)
    places = group_places(images, min_score=floor)
    return places[0].images[0] if places else None

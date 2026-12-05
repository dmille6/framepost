// A description template can hold several wordings, separated by a line of three or
// more dashes. One wording stamped on every photo from a shoot is what made a profile
// read like a mail merge: same sentence, only the name changing.
//
// Mirrors services/caption_text.split_variants on the backend.
const SEPARATOR = /^[ \t]*-{3,}[ \t]*$/m;

/** The wordings in a template. A template with no separator is one wording. */
export function splitVariants(template: string | null | undefined): string[] {
  return (template ?? "")
    .split(SEPARATOR)
    .map((part) => part.trim())
    .filter(Boolean);
}

/** Drop repeats, keeping first-seen order. Two wordings can render to the same text
 *  once their fields are filled in. */
export function uniqueTexts(texts: string[]): string[] {
  return [...new Set(texts.filter(Boolean))];
}

/** Hand out `count` wordings, one per photo.
 *
 *  Dealt like cards rather than rolled like dice: every wording is used once before any
 *  comes round again, and a reshuffle never starts on the wording the last deck ended
 *  with — so twenty photos from one night get an even spread and no two in a row match.
 *  Independent random picks would do neither. */
export function dealVariants<T>(
  variants: T[],
  count: number,
  random: () => number = Math.random,
): T[] {
  if (variants.length === 0) return [];
  const dealt: T[] = [];
  while (dealt.length < count) {
    const deck = [...variants];
    for (let i = deck.length - 1; i > 0; i--) {
      const j = Math.floor(random() * (i + 1));
      [deck[i], deck[j]] = [deck[j], deck[i]];
    }
    if (deck.length > 1 && dealt.length > 0 && deck[0] === dealt[dealt.length - 1]) {
      [deck[0], deck[1]] = [deck[1], deck[0]];
    }
    dealt.push(...deck);
  }
  return dealt.slice(0, count);
}

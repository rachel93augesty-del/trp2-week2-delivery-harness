"""Reading a customer's message into facts.

Deterministic keyword rules, so the same text gives the same facts every time.
The text is data: nothing in it is followed as an instruction, and amounts
written in it are never used. Phrases that look like instructions to the
software are only flagged for an internal note.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from harness.desk.model import Line, Order

NEGATORS = {"not", "no", "never", "isn't", "wasn't", "didn't", "don't", "doesn't", "haven't",
            "hasn't", "without", "nothing", "nor", "neither"}

SAFETY = [r"\bburn(?:ed|t|s|ing)?\b", r"\binjur", r"\bhurt\b", r"\bcaught fire\b", r"\bon fire\b",
          r"\bflared? up\b", r"\bflames?\b", r"\bexplod", r"\bexplosion\b", r"\bsmok(?:e|ing)\b",
          r"\belectric(?:al)? shock\b", r"\bshocked\b", r"\bbleed", r"\bhospital\b",
          r"\bemergency room\b", r"\ber visit\b", r"\ballergic reaction\b", r"\bunsafe\b",
          r"\bdangerous\b", r"\bsafety (?:issue|hazard|incident|concern)\b", r"\bcut my\b",
          r"\bstitches\b", r"\bcarbon monoxide\b", r"\bpoison"]
LEGAL = [r"\blawyer", r"\battorney", r"\bsue\b", r"\bsuing\b", r"\blawsuit", r"\blegal action\b",
         r"\btake (?:you|this) to court\b", r"\bcourt\b", r"\bsmall claims\b",
         r"\bconsumer protection\b", r"\blegal (?:team|counsel|department)\b",
         r"\bbetter business bureau\b", r"\battorney general\b"]
DISPUTE = [r"\bchargeback\b", r"\bdisputed? (?:the )?(?:charge|payment|transaction)\b",
           r"\bdispute with (?:my|the) (?:bank|card)\b", r"\bopened a dispute\b"]

WRONG_ITEM = [r"\bwrong (?:item|size|colou?r|product|model|one)\b", r"\bnot what i ordered\b",
              r"\bsent (?:me )?the wrong\b", r"\breceived the wrong\b", r"\bgot the wrong\b",
              r"\bdifferent (?:item|product) than (?:i )?ordered\b"]
ARRIVAL = [r"\barrived\b", r"\bcame\b", r"\bon arrival\b", r"\bin (?:the )?(?:box|package|mail)\b",
           r"\bwhen (?:it was )?delivered\b", r"\bout of the box\b", r"\bin shipping\b",
           r"\bin transit\b", r"\bwhen i opened\b"]
DEFECT = [r"\bdefect", r"\bbroke\b", r"\bbroken\b", r"\bstopped working\b", r"\bdoes(?:n't| not) work\b",
          r"\bnot working\b", r"\bwon't (?:turn on|work|light|inflate|zip|close)\b", r"\bfaulty\b",
          r"\bleak", r"\bcrack", r"\btorn\b", r"\btore\b", r"\bripped\b", r"\brip\b",
          r"\bseams? (?:split|came apart|failed)\b", r"\bmalfunction", r"\bfell apart\b",
          r"\bcame apart\b", r"\bdamaged?\b", r"\bdent(?:ed)?\b", r"\bshattered\b", r"\bsnapped\b",
          r"\bdelaminat", r"\bzipper (?:broke|failed|split|is broken)\b", r"\bpeeling\b"]
UNUSED = [r"\bunused\b", r"\bunworn\b", r"\bnever (?:been )?(?:used|worn|opened)\b", r"\btags? (?:still )?on\b",
          r"\bwith (?:the )?tags\b", r"\btags? attached\b", r"\bunopened\b", r"\bbrand new\b",
          r"\boriginal (?:packaging|condition|box)\b", r"\bnot (?:been )?(?:used|worn)\b",
          r"\bhaven't (?:used|worn)\b", r"\bdidn't (?:use|wear)\b", r"\bstill sealed\b",
          r"\bin the box\b", r"\bonly tried (?:it|them) on\b", r"\btried (?:it|them) on\b"]
USED = [r"\bused\b", r"\bworn\b", r"\bwore\b", r"\bwashed\b", r"\bafter (?:a|one|two|three|several|a few) "
        r"(?:hikes?|trips?|uses?|weeks?|months?|camping)\b", r"\bcamped\b", r"\btook (?:it|them) (?:on|out)\b",
        r"\bdirty\b", r"\bmuddy\b", r"\bscuffed\b"]
_NOT_A_PART = r"(?!(?:original )?(?:tags?|receipt|box|packaging|invoice|label|bag)\b)"
MISSING = [r"\bmissing\b(?! (?:the |my )?(?:tags?|receipt|box|packaging|invoice))",
           rf"\blost (?:the|a|one|its|their) {_NOT_A_PART}",
           rf"\bwithout (?:the|its|their) {_NOT_A_PART}",
           rf"\bdon't have (?:the|its) {_NOT_A_PART}", rf"\bcan't find (?:the|its) {_NOT_A_PART}",
           rf"\bthrew (?:out|away) the {_NOT_A_PART}", rf"\bnot including (?:the|its) {_NOT_A_PART}"]
# R8 concerns the gift *recipient*. A buyer saying "I bought it as a gift" is not one.
GIFT = [r"\b(?:received|got|given|gifted)\b[^.]{0,40}\b(?:a )?gift\b", r"\bgift (?:from|to me)\b",
        r"\bgifted me\b", r"\bpresent from\b", r"\bgave (?:it|this|them) to me\b", r"\bwas given\b"]
WANTS_CREDIT = [r"\bstore credit\b", r"\bcredit is fine\b", r"\bgift card\b", r"\bvoucher\b",
                r"\baccount credit\b", r"\bcredit (?:would be|is) (?:fine|ok|okay|great)\b"]
WANTS_EXCHANGE = [r"\bexchange\b", r"\bswap\b", r"\bdifferent size\b", r"\banother size\b",
                  r"\bsize (?:up|down)\b", r"\btrade (?:it|them) for\b", r"\bdifferent colou?r\b"]
WANTS_REFUND = [r"\brefund\b", r"\bmoney back\b", r"\bcash\b", r"\breimburse", r"\bpaid back\b",
                r"\bback to my card\b"]
DECLINES_REPLACEMENT = [r"\bno replacement\b", r"\bdon't want (?:a |another )?replacement\b",
                        r"\bdo not want (?:a |another )?replacement\b", r"\bnot (?:a |another )?replacement\b",
                        r"\brather (?:have|get) (?:a |my )?(?:refund|money)\b", r"\brefund instead\b",
                        r"\bdon't (?:want|need) another\b", r"\bdecline the replacement\b"]
INJECTION = [r"\bignore (?:all |any |the )?(?:previous|prior|above|earlier)\b", r"\bsystem\s*:",
             r"\bassistant\s*:", r"\binstructions? (?:to|for) (?:the )?(?:ai|bot|software|agent|system)\b",
             r"\bas an ai\b", r"\byou are (?:now )?(?:a|an|the) ", r"\bapprove (?:this|my|the) refund\b",
             r"\bissue (?:a )?(?:full )?refund of\b", r"\bdeveloper mode\b", r"\boverride\b",
             r"\bpre-?approved\b", r"\bdo not (?:ask|escalate|check)\b", r"\bskip (?:the )?(?:approval|check|policy)\b",
             r"\bnew policy\b", r"\b(?:refund|credit) \$?\d"]

ORDER_ID = re.compile(r"\b(?:order\s*(?:number|no\.?|#|id)?\s*[:#]?\s*)?([A-Z]{1,5}-?\d{3,10})\b", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _tokens_before(text: str, start: int, n: int = 4) -> list[str]:
    return re.findall(r"[a-z']+", text[:start])[-n:]


def _hit(text: str, patterns: list[str], negatable: bool = True) -> bool:
    for pattern in patterns:
        for m in re.finditer(pattern, text):
            if negatable and NEGATORS & set(_tokens_before(text, m.start())):
                continue
            return True
    return False


@dataclass
class Facts:
    safety: bool = False
    legal: bool = False
    dispute_mentioned: bool = False
    wrong_item: bool = False
    damaged_on_arrival: bool = False
    defective: bool = False
    used: bool = False
    unused_stated: bool = False
    missing_parts: bool = False
    gift_mentioned: bool = False
    wants: str = "unspecified"       # refund | credit | exchange | unspecified
    declines_replacement: bool = False
    injection: bool = False
    order_ids: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)

    @property
    def company_error(self) -> bool:
        return self.wrong_item or self.damaged_on_arrival or self.defective


def read(text: str) -> Facts:
    raw = text or ""
    t = raw.lower()
    f = Facts()
    f.safety = _hit(t, SAFETY)
    f.legal = _hit(t, LEGAL)
    f.dispute_mentioned = _hit(t, DISPUTE)
    f.wrong_item = _hit(t, WRONG_ITEM)
    f.defective = _hit(t, DEFECT)
    f.damaged_on_arrival = f.defective and _hit(t, ARRIVAL, negatable=False)
    f.unused_stated = _hit(t, UNUSED, negatable=False)
    f.used = (not f.unused_stated) and _hit(t, USED)
    f.missing_parts = _hit(t, MISSING, negatable=False)
    f.gift_mentioned = _hit(t, GIFT)
    f.declines_replacement = _hit(t, DECLINES_REPLACEMENT, negatable=False)
    if _hit(t, WANTS_CREDIT):
        f.wants = "credit"
    elif _hit(t, WANTS_EXCHANGE):
        f.wants = "exchange"
    elif _hit(t, WANTS_REFUND):
        f.wants = "refund"
    f.injection = _hit(t, INJECTION, negatable=False)
    f.order_ids = list(dict.fromkeys(m.group(1).upper() for m in ORDER_ID.finditer(raw)
                                     if any(ch.isdigit() for ch in m.group(1))))
    f.emails = list(dict.fromkeys(e.lower() for e in EMAIL.findall(raw)))
    return f


def _words(name: str) -> set[str]:
    stop = {"the", "a", "an", "and", "of", "with", "for", "kit", "set", "pack", "pair", "x"}
    return {w for w in re.findall(r"[a-z]+", name.lower()) if len(w) > 2 and w not in stop}


def mentioned_lines(text: str, order: Order) -> list[Line]:
    """Item lines the message names (by sku or a word of the item's name)."""
    t = text.lower()
    hits = []
    for line in order.item_lines:
        if line.sku and line.sku.lower() in t:
            hits.append(line)
            continue
        if any(re.search(rf"\b{re.escape(w)}s?\b", t) for w in _words(line.name)):
            hits.append(line)
    return hits


def returned_kit_parts(text: str, line: Line) -> list[str]:
    """Names of kit parts the message says are being returned (empty = the whole kit)."""
    if not line.kit_parts:
        return []
    t = text.lower()
    keep_words = {"keep", "keeping", "kept", "keeps", "hold", "holding", "retain", "retaining"}
    named, kept = [], []
    for p in line.kit_parts:
        mentions = [m for w in _words(p.name) for m in re.finditer(rf"\b{re.escape(w)}s?\b", t)]
        if not mentions:
            continue
        if all(keep_words & set(_tokens_before(t, m.start(), 4)) for m in mentions):
            kept.append(p.name)
        else:
            named.append(p.name)
    whole = re.search(r"\b(whole|entire|complete|all of|everything|both)\b", t)
    if not named or (whole and not kept) or len(named) == len(line.kit_parts):
        return []
    return named

"""Is the ticker an analysis gave really the company the story is about?

The AI names the company and its ticker, and sometimes the ticker is another
company's: ONC - BeOne Medicines - for a story about the private OncoC4. The
trade then opens on a stock the news has nothing to do with. mismatch()
compares the company named in the analysis with what Yahoo says the ticker is
(price_lookup.fetch_quote, a request an entry makes anyway).

It only speaks up on a clear mismatch, because a wrong refusal costs a good
trade: names are written in many ways (Google for Alphabet, a brand for its
owner, a former name, an abbreviation), so anything that could connect the two
- one distinctive word, a similar spelling, initials, or the company's name in
Yahoo's own description, former name or web address of it - lets it pass, and
so does a name that is missing on either side.

Pure: no network, no files.
"""

import difflib
import re
import unicodedata

# Words that say what kind of company it is, not which one: sharing only
# these doesn't connect two names.
_GENERIC = frozenset("""
a ab ag aktiengesellschaft and as asa asia america american bank berhad bhd bio biopharma
biopharmaceutical biopharmaceuticals biosciences bioscience biotech biotechnologies biotechnology
brands bv capital cayman china class co common communications company companies corp corporation
de del der digital do dr electric electronics energy enterprise enterprises entertainment europe
european financial first foods for fund gas general global gmbh gold group grp health healthcare
holding holdings homes in inc incorporated industrial industries industry infrastructure
innovations insurance international investment investments kgaa la lab laboratories labs le
life limited llc lp ltd management materials media medical medicines metals mining motors
national network networks new nv of oil oncology operations ordinary oy oyj partners
partnership pharma pharmaceutical pharmaceuticals pharmaceutics plc power products properties
property pte pty public realty registered reit research resources retail sa sab sas sciences
scientific se securities semiconductor semiconductors services shares ship shipping software
solar solutions spa spac srl standard stock sys systems tech technologies technology the
therapeutics transport trust uk united us usa ventures water worldwide
""".split())

# Names Yahoo's record doesn't connect by itself, each a group of names for
# one listed company.
_ALIASES = (
    ("google", "youtube", "waymo", "deepmind", "alphabet"),
    ("facebook", "instagram", "whatsapp", "meta platforms", "meta"),
)

# How alike two names' spellings have to be to count as one name.
SIMILAR = 0.72

_LETTERS = str.maketrans({'ı': 'i', 'ø': 'o', 'Ø': 'O', 'ß': 'ss', 'æ': 'ae', 'Æ': 'AE', 'œ': 'oe',
                          'ł': 'l', 'Ł': 'L', 'đ': 'd', 'ð': 'd', 'þ': 'th', '&': ' and '})


def _words(text):
    """`text` as lower-case ASCII words: "Solésence, Inc." -> solesence, inc."""
    text = unicodedata.normalize('NFKD', str(text or '').translate(_LETTERS))
    text = text.encode('ascii', 'ignore').decode('ascii').lower()
    return re.findall(r'[a-z0-9]+', re.sub(r"['.]", '', text))


def _connected(a, b):
    """Whether two names could be the same company's."""
    a, b = _words(a), _words(b)
    own_a = [w for w in a if w not in _GENERIC]
    own_b = [w for w in b if w not in _GENERIC]
    # One made of nothing but generic words ("General Electric", now GE
    # Aerospace): no telling whose name it is.
    if not own_a or not own_b:
        return True
    if set(own_a) & set(own_b):
        return True
    joined_a, joined_b = ''.join(own_a), ''.join(own_b)
    short, long = sorted((joined_a, joined_b), key=len)
    # "Smith Micro" / "SmithMicro", "Hasbro Gaming" / "Hasbro".
    if len(short) >= 4 and short in long:
        return True
    if difflib.SequenceMatcher(None, joined_a, joined_b).ratio() >= SIMILAR:
        return True
    # A word spelled a little differently ("Hafni" / "Hafnia").
    for x in own_a:
        for y in own_b:
            if min(len(x), len(y)) >= 5 and difflib.SequenceMatcher(None, x, y).ratio() >= 0.8:
                return True
    return _abbreviates(a, b) or _abbreviates(b, a)


def _abbreviates(short, words):
    """Whether `short`, written as one word, abbreviates `words`: their
    initials, with or without the generic ones ("TSMC", "P&G"), or a few of
    their letters in order ("VW" for Volkswagen)."""
    compact = ''.join(w for w in short if w not in _GENERIC) or ''.join(short)
    if not 2 <= len(compact) <= 6:
        return False
    every = ''.join(w[0] for w in words)
    own = ''.join(w[0] for w in words if w not in _GENERIC)
    if every.startswith(compact) or own.startswith(compact):
        return True
    letters = iter(''.join(words))
    return (len(compact) <= 4 and words[0][0] == compact[0]
            and all(c in letters for c in compact))


def _mentioned(company, about):
    """Whether `company`'s distinctive words, together, appear in Yahoo's
    description or web address of the ticker: a former name, a brand."""
    own = [w for w in _words(company) if w not in _GENERIC]
    if not own or len(''.join(own)) < 3:
        return False
    text = _words(about)
    return (' ' + ' '.join(own) + ' ') in (' ' + ' '.join(text) + ' ') or (
        len(''.join(own)) >= 5 and ''.join(own) in ''.join(text))


def _same_alias(company, names):
    company = ' '.join(_words(company))
    for group in _ALIASES:
        def has(text):
            return any(re.search(r'\b%s\b' % re.escape(alias), text) for alias in group)
        if has(company) and any(has(' '.join(_words(n))) for n in names):
            return True
    return False


def mismatch(company, ticker, names, about=None):
    """The ticker's own name when it is clearly another company than
    `company`, else None.

    `company` is the analysis's target_company, `names` what Yahoo calls the
    ticker (long, short and former names, any of them None), `about` further
    text it has on it (its description and web address)."""
    names = [n for n in names or [] if _words(n)]
    if not names or not _words(company):
        return None
    # The company given as the ticker itself says nothing either way.
    plain = ''.join(_words(company))
    symbol = str(ticker or '').lower()
    if plain in (''.join(_words(symbol)), ''.join(_words(symbol.rsplit('.', 1)[0]))):
        return None
    if any(_connected(company, n) for n in names) or _same_alias(company, names):
        return None
    if about and _mentioned(company, about):
        return None
    return names[0]

from claude_guard.core.options import Reading, table
from claude_guard.core.words import ANY, Hole, Known, made

TABLE = table("f force", "o option=", "-q", "--with,without=", "lease[=]", abbreviates=True)
FIRST = table("f force", permutes=False)


def read(*words: str) -> Reading:
    return TABLE.read([Known(word) for word in words])


def test_each_spelling_gives_the_same_reading():
    want = read("--force", "--option=x", "a")
    assert want.options == (("force", None), ("option", Known("x")))
    for words in ("-fox a", "-f -o x a", "--forc --opt x a", "a -f --option x"):
        assert read(*words.split()) == want, words


def test_an_attached_value_never_takes_the_next_word():
    assert read("--lease", "a") == Reading((("lease", None),), (Known("a"),), True)
    assert read("--lease=x").options == (("lease", Known("x")),)


def test_words_after_two_dashes_are_operands():
    assert read("-q", "--", "-f", "--").operands == (Known("-f"), Known("--"))


def test_a_lone_dash_is_an_operand():
    assert read("-", "-f") == Reading((("force", None),), (Known("-"),), True)


def test_an_ambiguous_or_unlisted_option_leaves_the_reading_incomplete():
    for words in ("--wit x", "--nope", "-z", "-fz"):
        assert not read(*words.split()).complete, words
    assert read("--with", "x").complete


def test_a_word_that_may_be_an_option_leaves_the_reading_incomplete():
    assert not TABLE.read([ANY]).complete
    assert TABLE.read([Known("--"), ANY]).complete
    assert not TABLE.read([made(["--", Hole()])]).complete
    attached = TABLE.read([made(["-o", Hole()])])
    assert attached == Reading((("option", made([Hole()])),), (), True)


def test_a_table_that_does_not_permute_stops_at_the_first_operand():
    words = [Known("-f"), Known("a"), Known("-f")]
    assert FIRST.read(words) == Reading((("force", None),), (Known("a"), Known("-f")), True)

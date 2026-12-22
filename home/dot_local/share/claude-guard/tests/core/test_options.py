from hypothesis import given
from hypothesis import strategies as st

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


FLAGS = {"force": ["-f", "--force", "--fo"], "q": ["-q"]}
VALUED = {
    "option": ["-o{}", "-o {}", "--option={}", "--option {}", "--op={}", "-qo{}", "-fo {}"],
    "with": ["--with={}", "--with {}"],
}
values = st.sampled_from(["x", "a=b", "-f", "1"])
spelled = st.one_of(
    st.sampled_from([(name, None, text) for name, texts in FLAGS.items() for text in texts]),
    st.builds(
        lambda chosen, value: (chosen[0], value, chosen[1].format(value)),
        st.sampled_from([(name, text) for name, texts in VALUED.items() for text in texts]),
        values,
    ),
)


@given(st.lists(spelled, max_size=5), st.lists(st.sampled_from(["a", "b"]), max_size=2), st.data())
def test_no_spelling_hides_an_option(given_options, operands, data):
    texts = [text for *_, text in given_options]
    for operand in operands:
        texts.insert(data.draw(st.integers(0, len(texts))), operand)
    reading = read(*" ".join(texts).split())
    clustered = [
        option
        for name, value, text in given_options
        for option in (
            *((("q", None),) if text.startswith("-qo") else ()),
            *((("force", None),) if text.startswith("-fo") else ()),
            (name, value and Known(value)),
        )
    ]
    assert reading.complete
    assert list(reading.options) == clustered
    assert sorted(word.text for word in reading.operands) == sorted(operands)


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
    assert TABLE.read([made([Hole("DIR"), "/a"])]).complete
    assert TABLE.read([Known("--"), ANY]).complete
    assert not TABLE.read([made(["--", Hole()])]).complete
    attached = TABLE.read([made(["-o", Hole()])])
    assert attached == Reading((("option", made([Hole()])),), (), True)


def test_a_table_that_does_not_permute_stops_at_the_first_operand():
    words = [Known("-f"), Known("a"), Known("-f")]
    assert FIRST.read(words) == Reading((("force", None),), (Known("a"), Known("-f")), True)

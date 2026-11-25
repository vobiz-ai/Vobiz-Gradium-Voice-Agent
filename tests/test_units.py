import pytest

from bridge import Reslicer, byteswap16
from config import PROFILES, normalise_host
from llm import SentenceChunker


def test_sentence_chunker_splits_on_boundaries_and_holds_tail():
    c = SentenceChunker()
    out = c.feed("Bonjour, ravi de vous aider. La baguette co")
    assert out == ["Bonjour, ravi de vous aider."]
    out = c.feed("ûte 1,20 euros. Autre chose ?")
    assert out == ["La baguette coûte 1,20 euros."]
    assert c.flush() == "Autre chose ?"
    assert c.flush() is None


def test_sentence_chunker_does_not_emit_tiny_fragments():
    c = SentenceChunker()
    assert c.feed("No. ") == []  # too short to speak alone
    assert c.feed("That is not right, sorry. ") == ["No. That is not right, sorry."]


@pytest.mark.parametrize("mode", ["mulaw", "l16"])
def test_reslicer_emits_exact_20ms_frames_and_pads_the_tail(mode):
    p = PROFILES[mode]
    r = Reslicer(p)
    frames = r.feed(b"\x01" * (p.frame_bytes * 2 + 10))
    assert [len(f) for f in frames] == [p.frame_bytes] * 2
    tail = r.flush()
    assert len(tail) == p.frame_bytes
    assert tail.endswith(p.silence)
    assert r.flush() is None


def test_byteswap16_swaps_endianness_and_ignores_a_trailing_odd_byte():
    assert byteswap16(b"\x01\x02\x03\x04") == b"\x02\x01\x04\x03"
    assert byteswap16(b"\x01\x02\x03") == b"\x02\x01"


def test_normalise_host_strips_scheme_and_rejects_paths():
    assert normalise_host("https://abc.ngrok-free.app/") == "abc.ngrok-free.app"
    with pytest.raises(ValueError):
        normalise_host("https://abc.example.com/docs")


def test_spoken_words_ignores_backchannel_and_counts_real_words():
    from bridge import spoken_words

    assert spoken_words(["uh-huh"]) == 0
    assert spoken_words(["mm", "hmm"]) == 0
    assert spoken_words(["Hello there"]) == 2
    assert spoken_words(["oui"]) == 1
    assert spoken_words(["l'heure d'été"]) == 2

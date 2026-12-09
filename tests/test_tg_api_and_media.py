import asyncio

import pytest
from pydantic_ai import BinaryContent

from kmua.common.upload import UPLOAD_THRESHOLD_BYTES, UploadError
from kmua.config import app_config
from kmua.plugins.agent import input_format, state
from kmua.plugins.agent.tools import tg_ops


# --------------------------------------------------------------- tg markup


def test_webapp_button_builds_inline_keyboard():
    tg_ops._markup_allows_webapp.set(True)  # web_app is private-chat only
    markup, err = tg_ops._build_markup(
        {
            "kind": "inline",
            "rows": [[{"text": "Play", "web_app": "https://game.example/play"}]],
        }
    )
    assert err is None
    button = markup.inline_keyboard[0][0]
    assert button.text == "Play"
    assert button.web_app is not None
    assert button.web_app.url == "https://game.example/play"


def test_webapp_button_rejected_outside_private_chat():
    tg_ops._markup_allows_webapp.set(False)
    markup, err = tg_ops._build_markup(
        {"rows": [[{"text": "Play", "web_app": "https://game.example/play"}]]}
    )
    assert markup is None
    assert "private chat" in err


def test_url_and_callback_buttons():
    markup, err = tg_ops._build_markup(
        {
            "rows": [
                [
                    {"text": "Site", "url": "https://example.com"},
                    {"text": "Pick", "callback_data": "x"},
                ]
            ]
        }
    )
    assert err is None
    row = markup.inline_keyboard[0]
    assert row[0].url == "https://example.com"
    assert row[1].callback_data == "x"


def test_reply_keyboard_uses_plain_buttons():
    markup, err = tg_ops._build_markup(
        {"kind": "reply", "rows": [[{"text": "Yes"}, {"text": "No"}]]}
    )
    assert err is None
    assert type(markup).__name__ == "ReplyKeyboardMarkup"
    assert [b.text for b in markup.keyboard[0]] == ["Yes", "No"]


def test_button_without_action_is_rejected():
    markup, err = tg_ops._build_markup({"rows": [[{"text": "dead"}]]})
    assert markup is None
    assert "no action" in err


def test_remove_returns_none_without_error():
    assert tg_ops._build_markup("remove") == (None, None)
    assert tg_ops._build_markup({"kind": "remove"}) == (None, None)


def test_send_methods_accept_reply_markup():
    for method in ("sendMessage", "sendPhoto", "sendPoll", "sendGame"):
        assert "reply_markup" in tg_ops._METHODS[method][1], method


def test_new_methods_registered():
    for method in (
        "sendLocation",
        "sendVenue",
        "sendContact",
        "sendMediaGroup",
        "sendGame",
        "editMessageText",
        "deleteMessage",
        "pinChatMessage",
        "sendChatAction",
    ):
        assert method in tg_ops._METHODS, method


# --------------------------------------------------------------- video


def test_animation_and_video_note_are_deliverable(monkeypatch):
    monkeypatch.setattr(app_config, "agent_multimodal", True)
    monkeypatch.setattr(
        app_config, "agent_multimodal_inputs", ["photo", "video", "animation"]
    )

    def msg(media, **payload):
        base = type("M", (), {"media": media, "photo": None, "sticker": None,
                              "document": None, "video": None, "animation": None,
                              "video_note": None})()
        for k, v in payload.items():
            setattr(base, k, v)
        return base

    animation = type("A", (), {"file_id": "f", "file_size": 5 * 1024 * 1024})()
    assert input_format.is_deliverable(msg(
        input_format.pyrogram.enums.MessageMediaType.ANIMATION, animation=animation
    )) is True

    note = type("V", (), {"file_id": "f", "file_size": 5 * 1024 * 1024})()
    assert input_format.is_deliverable(msg(
        input_format.pyrogram.enums.MessageMediaType.VIDEO_NOTE, video_note=note
    )) is True


def test_oversized_video_is_still_deliverable(monkeypatch):
    """A big video must not be dropped: the download step extracts a frame."""
    monkeypatch.setattr(app_config, "agent_multimodal", True)
    monkeypatch.setattr(app_config, "agent_multimodal_inputs", ["video"])
    big = type("V", (), {"file_id": "f", "file_size": 500 * 1024 * 1024})()
    message = type("M", (), {
        "media": input_format.pyrogram.enums.MessageMediaType.VIDEO,
        "video": big, "photo": None, "sticker": None, "document": None,
        "animation": None, "video_note": None,
    })()
    assert input_format.is_deliverable(message) is True


def test_audio_still_capped(monkeypatch):
    monkeypatch.setattr(app_config, "agent_multimodal", True)
    monkeypatch.setattr(app_config, "agent_multimodal_inputs", ["audio"])
    big = type("A", (), {"file_id": "f", "file_size": 50 * 1024 * 1024})()
    message = type("M", (), {
        "media": input_format.pyrogram.enums.MessageMediaType.AUDIO,
        "audio": big, "photo": None, "sticker": None, "document": None,
        "video": None, "animation": None, "video_note": None,
    })()
    assert input_format.is_deliverable(message) is False


@pytest.mark.asyncio
async def test_video_frame_extraction_on_real_mp4(tmp_path):
    from kmua.common import utils

    if utils.FFMPEG is None:
        pytest.skip("ffmpeg not available")
    video = tmp_path / "v.mp4"
    proc = await asyncio.create_subprocess_exec(
        utils.FFMPEG, "-y", "-f", "lavfi",
        "-i", "testsrc=size=64x64:rate=5:duration=1",
        "-pix_fmt", "yuv420p", str(video),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.communicate()
    frame = await utils.video_first_frame(video.read_bytes())
    assert frame is not None and frame[:2] == b"\xff\xd8", "expected a JPEG frame"


# --------------------------------------------------------------- effort


def test_effort_override_key_is_per_chat():
    assert state.chat_effort_override_key(-100123) != state.chat_effort_override_key(-100456)
    assert "effort" in state.chat_effort_override_key(-100123)


# --------------------------------------------------------------- upload


def test_upload_threshold_matches_telegram_bot_cap():
    assert UPLOAD_THRESHOLD_BYTES == 50 * 1024 * 1024


def test_small_media_is_sent_directly(monkeypatch):
    result = asyncio.run(
        tg_ops._media_kwargs("sendDocument", "document", "a.bin", b"x" * 1024)
    )
    kwargs, note = result
    assert note is None and kwargs is not None
    assert hasattr(kwargs["document"], "read")


def test_oversized_media_uploads_and_returns_link(monkeypatch):
    async def fake_upload(name, data):
        return "https://catbox.moe/abc.bin", "catbox"

    monkeypatch.setattr(tg_ops, "upload_file", fake_upload)
    big = b"x" * (UPLOAD_THRESHOLD_BYTES + 1)
    kwargs, note = asyncio.run(
        tg_ops._media_kwargs("sendDocument", "document", "big.bin", big)
    )
    assert kwargs is None
    assert "https://catbox.moe/abc.bin" in note
    assert "catbox" in note


def test_upload_failure_is_reported(monkeypatch):
    async def failing(name, data):
        raise UploadError("both hosts refused")

    monkeypatch.setattr(tg_ops, "upload_file", failing)
    big = b"x" * (UPLOAD_THRESHOLD_BYTES + 1)
    kwargs, note = asyncio.run(
        tg_ops._media_kwargs("sendDocument", "document", "big.bin", big)
    )
    assert kwargs is None
    assert "uploading it failed" in note


# --------------------------------------------------------------- dice

def test_numeric_die_reports_its_face():
    from types import SimpleNamespace

    assert input_format._dice_text(SimpleNamespace(emoji="🎲", value=4)) == "[dice rolled 4]"


def test_basketball_and_football_report_the_documented_outcome():
    """PTB documents 4-5 as a score and 1-3 as a miss; those are exact."""
    from types import SimpleNamespace

    for value in (4, 5):
        text = input_format._dice_text(SimpleNamespace(emoji="🏀", value=value))
        assert "scored" in text, text
        text = input_format._dice_text(SimpleNamespace(emoji="⚽", value=value))
        assert "goal" in text, text
    for value in (1, 2, 3):
        assert "missed" in input_format._dice_text(
            SimpleNamespace(emoji="🏀", value=value))


def test_darts_and_bowling_only_claim_their_endpoints():
    from types import SimpleNamespace

    assert "bullseye" in input_format._dice_text(SimpleNamespace(emoji="🎯", value=6))
    assert "missed the board" in input_format._dice_text(
        SimpleNamespace(emoji="🎯", value=1))
    # The middle values have no documented meaning and must not be guessed.
    for value in (2, 3, 4, 5):
        text = input_format._dice_text(SimpleNamespace(emoji="🎯", value=value))
        assert "unclear" in text and "do not guess" in text
    assert "strike" in input_format._dice_text(SimpleNamespace(emoji="🎳", value=6))
    assert "gutter" in input_format._dice_text(SimpleNamespace(emoji="🎳", value=1))


def test_slot_maps_value_to_three_reels():
    from types import SimpleNamespace

    assert "bar, bar, bar" in input_format._dice_text(
        SimpleNamespace(emoji="🎰", value=1))
    assert "seven, seven, seven" in input_format._dice_text(
        SimpleNamespace(emoji="🎰", value=64))
    # Distinct reels must not be reported as a match.
    text = input_format._dice_text(SimpleNamespace(emoji="🎰", value=30))
    assert "all three match" not in text


def test_dice_is_text_only_not_unprocessed():
    """A rolled dice must not be reported as unviewable content."""
    import pyrogram

    message = type("M", (), {
        "media": pyrogram.enums.MessageMediaType.DICE,
        "dice": None, "photo": None, "sticker": None, "document": None,
        "video": None, "animation": None, "video_note": None,
    })()
    assert input_format._unprocessed_reason(message) is None


def test_dice_and_peer_media_have_type_names():
    import pyrogram

    names = input_format._MEDIA_TYPE_NAMES
    for kind in (
        pyrogram.enums.MessageMediaType.DICE,
        pyrogram.enums.MessageMediaType.GAME,
        pyrogram.enums.MessageMediaType.LOCATION,
        pyrogram.enums.MessageMediaType.VENUE,
        pyrogram.enums.MessageMediaType.CONTACT,
        pyrogram.enums.MessageMediaType.POLL,
    ):
        assert kind in names, kind

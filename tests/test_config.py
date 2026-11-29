import pytest
from unittest.mock import patch, mock_open
from src.config import init_bot, get_bot_token

def test_get_bot_token_no_config():
    with patch("builtins.open", mock_open(read_data="")):
        with patch("src.config.init_bot") as mock_init_bot:
            with pytest.raises(KeyError):
                get_bot_token()


def test_allowed_chat_ids(tmp_path):
    from src.config import get_allowed_chat_ids
    config = tmp_path / "config.ini"
    config.write_text("[Telegram]\nsecret_token=abc\n")
    assert get_allowed_chat_ids(str(config)) is None
    config.write_text("[Telegram]\nsecret_token=abc\nallowed_chat_ids=111, 222\n")
    assert get_allowed_chat_ids(str(config)) == {111, 222}

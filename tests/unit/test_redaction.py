import logging

from front_office.redaction import (
    RedactingFilter,
    clear_registered_secrets,
    redact,
    register_secret,
)


def test_registered_values_are_masked():
    clear_registered_secrets()
    register_secret("AEBsuperlongcookievalue1234567890")
    assert "AEBsuperlong" not in redact("cookie=AEBsuperlongcookievalue1234567890; x")


def test_swid_shape_is_masked_even_when_unregistered():
    clear_registered_secrets()
    out = redact("SWID={12345678-ABCD-1234-ABCD-1234567890AB}")
    assert "12345678-ABCD" not in out


def test_espn_s2_query_shape_is_masked():
    out = redact("GET /x?espn_s2=AEBabc%2Fdef&view=mTeam")
    assert "AEBabc" not in out and "view=mTeam" in out


def test_logging_filter_redacts_args(caplog):
    clear_registered_secrets()
    register_secret("tokentokentoken")
    logger = logging.getLogger("t")
    logger.addFilter(RedactingFilter())
    with caplog.at_level(logging.INFO, logger="t"):
        logger.info("value %s here", "tokentokentoken")
    assert "tokentokentoken" not in caplog.text
    assert "[redacted]" in caplog.text

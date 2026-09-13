from front_office.chat.engage import Incoming, should_engage

OWNER = 1


def inc(**kw):
    base = dict(
        author_id=OWNER,
        content="hi",
        channel_name="ops",
        is_thread=False,
        thread_owner_is_bot=False,
        mentions_bot=False,
        replies_to_bot=False,
    )
    base.update(kw)
    return Incoming(**base)


def test_only_owner_and_not_commands():
    assert not should_engage(inc(author_id=2, mentions_bot=True), OWNER)
    assert not should_engage(inc(content="!status", mentions_bot=True), OWNER)


def test_mentions_replies_threads_and_home_channels():
    assert should_engage(inc(mentions_bot=True), OWNER)
    assert should_engage(inc(replies_to_bot=True), OWNER)
    assert should_engage(inc(is_thread=True, thread_owner_is_bot=True), OWNER)
    assert should_engage(inc(channel_name="front-office"), OWNER)
    assert should_engage(inc(channel_name="team-mambas"), OWNER)
    assert not should_engage(inc(channel_name="ops"), OWNER)

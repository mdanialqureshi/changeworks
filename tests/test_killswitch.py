import pytest

from changeworks.state.killswitch import KillSwitch


@pytest.mark.parametrize("value", ["false", "FALSE", " 0 ", "off", "No"])
def test_running(value):
    ks = KillSwitch({"pause": value})
    assert not ks.is_paused()
    assert ks.check_or_stop() is None


@pytest.mark.parametrize("value", ["true", "1", "on", "yes", "", "maybe"])
def test_paused(value):
    assert KillSwitch({"pause": value}).check_or_stop() == "paused"


def test_missing_flag_fails_closed():
    assert KillSwitch({}).check_or_stop() == "paused"


def test_non_string_fails_closed():
    assert KillSwitch({"pause": None}).check_or_stop() == "paused"


def test_unreadable_flag_fails_closed():
    class Broken(dict):
        def get(self, key, default=None):
            raise RuntimeError("SSM unavailable")

    assert KillSwitch(Broken()).check_or_stop() == "paused"


def test_reads_on_every_check():
    params = {"/changeworks/pause": "false"}
    ks = KillSwitch(params, key="/changeworks/pause")
    assert ks.check_or_stop() is None
    params["/changeworks/pause"] = "true"
    assert ks.check_or_stop() == "paused"

from kdenlive_api.dbus_client import KdenliveDBus

HDR = "method return time=1 sender=:1.4 -> destination=:1.11 serial=3 reply_serial=2\n"


def test_bare_boolean_false_is_false():
    assert KdenliveDBus._parse_dbus_send_output(HDR + "   boolean false") is False


def test_bare_boolean_true_is_true():
    assert KdenliveDBus._parse_dbus_send_output(HDR + "   boolean true") is True


def test_string_and_int_stay_strings():
    assert KdenliveDBus._parse_dbus_send_output(HDR + '   string "false"') == "false"
    assert KdenliveDBus._parse_dbus_send_output(HDR + "   int32 5") == "5"

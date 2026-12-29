"""MS600 offline protocol vectors. These tests never open a serial port."""
import struct
import unittest

from ms600_rtu import crc16, decode, request


# Transcribed verbatim from V2.7 page 8, §5.4.
H2S = bytes.fromhex(
    "01 03 1C 00 00 1388 00 02 48 3253 00 00 00 0002 00 00 00 0007 D0 "
    "00 00 13 88 00 00 0000408D"
)


def framed(body):
    return body + crc16(body).to_bytes(2, "little")


def sample(address=1, alarm=0, name=b"CO", decimals=0, unit=0, value=4321):
    payload = struct.pack(">IH6sHHIII", value, alarm, name, decimals, unit,
                          123456, 987654, 0xFEED0123)
    return framed(bytes((address, 3, 28)) + payload)


class MS600Tests(unittest.TestCase):
    def test_crc_and_vendor_requests(self):
        self.assertEqual(crc16(b"123456789"), 0x4B37)
        self.assertEqual(request(1, 1), bytes.fromhex("01030005000ED40F"))
        self.assertEqual(request(1, 2), bytes.fromhex("01030025000ED5C5"))
        self.assertEqual(request(1, 6), bytes.fromhex("010300A5000ED42D"))
        self.assertEqual(request(247, 6), bytes.fromhex("F70300A5000EC0BB"))
        for channel in range(1, 7):
            command = request(17, channel)
            self.assertEqual(len(command), 8)
            self.assertEqual(struct.unpack(">BBHH", command[:6]), (17, 3, 5+32*(channel-1), 14))
            self.assertEqual(crc16(command), 0)

    def test_vendor_reply(self):
        self.assertEqual(crc16(H2S[:-2]), 0x8D40)
        self.assertEqual(decode(H2S, 1, 1), dict(
            channel=1, name="H2S", value=50.0, unit="PPM", decimals=2,
            alarm=2, alarm_text="高报警", low=20.0, high=50.0))

    def test_invalid_arguments_never_make_request(self):
        for i in (0, 1):
            for val in (None, False, True, "1", 1.0, -1, 0, (248, 7)[i]):
                args = [1, 1]
                args[i] = val
                with self.subTest(args=args):
                    with self.assertRaises(ValueError):
                        request(*args)
                    with self.assertRaises(ValueError):
                        decode(H2S, *args)

    def test_four_byte_values_scale_and_reserved_data(self):
        for dp in range(4):
            raw = sample(247, alarm=dp, name=b"CH4   ", decimals=dp, unit=2, value=7654321)
            d = decode(raw, 247, 6)
            self.assertEqual((d["channel"], d["name"], d["unit"]), (6, "CH4", "%LEL"))
            self.assertEqual(d["alarm_text"], ("无报警", "低报警", "高报警", "高低报警联动")[dp])
            self.assertEqual((d["value"], d["low"], d["high"]),
                             (7654321 / 10**dp, 123456 / 10**dp, 987654 / 10**dp))
        self.assertEqual(decode(sample(value=0), 1, 2)["value"], 0.0)

    def test_no_readings_for_offline_fault_or_unknown_unit(self):
        for alarm, text in ((4, "离线"), (5, "故障")):
            d = decode(sample(alarm=alarm, name=b""), 1, 1)
            self.assertEqual((d["alarm"], d["alarm_text"], d["name"]), (alarm, text, ""))
            self.assertEqual((d["value"], d["low"], d["high"]), (None, None, None))
        for unit in (0x0D, 0x1A, 0xFFFF):
            d = decode(sample(unit=unit, alarm=1), 1, 1)
            self.assertEqual((d["value"], d["low"], d["high"]), (None, None, None))
            self.assertEqual(d["alarm"], 1)
            self.assertNotEqual(d["unit"], "PPM")

    def test_invalid_metadata(self):
        for options in (dict(name=b""), dict(name=b"C\x00O"), dict(name=b"H\xff"),
                        dict(name=b"H\n"), dict(decimals=4), dict(alarm=6)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                decode(sample(**options), 1, 1)

    def test_reject_damaged_crc_or_partial_frames(self):
        for bad in (None, "01", b"", H2S[:-1], H2S+b"\x00", H2S+H2S, H2S[:-2]+b"\x8D\x40"):
            with self.assertRaises(ValueError):
                decode(bad, 1, 1)
        for i in range(len(H2S)):
            bad = bytearray(H2S)
            bad[i] ^= 1
            with self.assertRaisesRegex(ValueError, "CRC"):
                decode(bad, 1, 1)

    def test_correct_crc_cannot_mask_wrong_header(self):
        for prefix in (b"\x02\x03\x1C", b"\x01\x04\x1C", b"\x01\x03\x1A", b"\x01\x83\x1C"):
            with self.assertRaises(ValueError):
                decode(framed(prefix+H2S[3:-2]), 1, 1)
        with self.assertRaises(ValueError):
            decode(framed(b"\x01\x03\x1C"), 1, 1)

    def test_modbus_exception_requires_valid_crc_and_station(self):
        error = bytes.fromhex("01 83 02 C0 F1")
        with self.assertRaisesRegex(ValueError, "异常码 0x02"):
            decode(error, 1, 1)
        with self.assertRaisesRegex(ValueError, "从站地址"):
            decode(error, 2, 1)
        with self.assertRaisesRegex(ValueError, "CRC"):
            decode(error[:-1]+b"\x00", 1, 1)


if __name__ == "__main__":
    unittest.main()

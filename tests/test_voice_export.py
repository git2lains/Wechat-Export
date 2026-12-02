# -*- coding: utf-8 -*-
import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
import wave
from contextlib import closing
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]


def load_core():
    wechatauto = ModuleType("wechatauto")
    wechatauto.WeChatDB = Mock(side_effect=AssertionError("Real WeChatDB is forbidden"))
    wechatauto.MediaDownloader = Mock(side_effect=AssertionError("Real media is forbidden"))

    zstandard = ModuleType("zstandard")
    zstandard.ZstdDecompressor = Mock()

    pillow = ModuleType("PIL")
    pillow.Image = Mock()
    pillow.ImageStat = Mock()

    with patch.dict(sys.modules, {
        "wechatauto": wechatauto,
        "zstandard": zstandard,
        "PIL": pillow,
    }):
        spec = importlib.util.spec_from_file_location(
            "_voice_export_exporter_core",
            ROOT / "exporter_core.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def build_opus_raw_v1(packets, rate_code=2, channels=1, extra=0):
    buf = bytearray(b"#!OPUS_RAW_V1")
    buf.extend((rate_code, channels, extra))
    for pkt in packets:
        buf.extend(struct.pack("<H", len(pkt)))
        buf.extend(pkt)
    return bytes(buf)


def build_minimal_wav_bytes(sample_rate=16000, frames=320):
    bio = io.BytesIO()
    with wave.open(bio, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x01\x00" * frames)
    return bio.getvalue()


def parse_ogg_pages(ogg_bytes: bytes, crc_fn):
    pages = []
    pos = 0
    while pos < len(ogg_bytes):
        assert ogg_bytes[pos:pos + 4] == b"OggS", f"bad capture at {pos}"
        version = ogg_bytes[pos + 4]
        assert version == 0
        header_type = ogg_bytes[pos + 5]
        granule = struct.unpack_from("<Q", ogg_bytes, pos + 6)[0]
        serial = struct.unpack_from("<I", ogg_bytes, pos + 14)[0]
        page_seq = struct.unpack_from("<I", ogg_bytes, pos + 18)[0]
        stored_crc = struct.unpack_from("<I", ogg_bytes, pos + 22)[0]
        num_segs = ogg_bytes[pos + 26]
        lacing = ogg_bytes[pos + 27:pos + 27 + num_segs]
        body_len = sum(lacing)
        page_end = pos + 27 + num_segs + body_len
        raw_page = bytearray(ogg_bytes[pos:page_end])
        raw_page[22:26] = b"\x00\x00\x00\x00"
        calc_crc = crc_fn(bytes(raw_page))
        assert stored_crc == calc_crc, f"CRC mismatch on page {page_seq}"

        packets = []
        body = ogg_bytes[pos + 27 + num_segs:page_end]
        bpos = 0
        cur = bytearray()
        for seg in lacing:
            cur.extend(body[bpos:bpos + seg])
            bpos += seg
            if seg < 255:
                packets.append(bytes(cur))
                cur = bytearray()
        pages.append({
            "header_type": header_type,
            "granule": granule,
            "serial": serial,
            "page_seq": page_seq,
            "lacing": list(lacing),
            "packets": packets,
        })
        pos = page_end
    return pages


class FakeVoiceDB:
    def __init__(self, root: Path, voice_rows: list[tuple], messages: list[dict]):
        self.root = root
        self.account_dir = str(root)
        self.target = {"username": "wxid_friend", "nick_name": "Friend", "remark": "Friend"}
        self.self_info = {"username": "wxid_self", "nick_name": "Self"}
        self.nicks = {"wxid_friend": "Friend", "wxid_self": "Self"}

        msg_path = root / "message_0.db"
        media_path = root / "media_0.db"
        self._paths = {
            "message\\message_0.db": msg_path,
            "message\\media_0.db": media_path,
        }
        self._db_files = [
            ("message\\message_0.db", str(msg_path), None),
            ("message\\media_0.db", str(media_path), None),
        ]

        table = "Msg_" + hashlib.md5(self.target["username"].encode("utf-8")).hexdigest()
        with closing(sqlite3.connect(msg_path)) as conn:
            conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
            conn.executemany(
                "INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)",
                [(1, "wxid_friend"), (2, "wxid_self")],
            )
            conn.execute(
                f"CREATE TABLE {table} (local_id INTEGER, local_type INTEGER, "
                "server_id INTEGER, real_sender_id INTEGER, create_time INTEGER, "
                "message_content TEXT, compress_content TEXT, sort_seq INTEGER)"
            )
            for msg in messages:
                conn.execute(
                    f"INSERT INTO {table} (local_id, local_type, server_id, "
                    "real_sender_id, create_time, message_content, compress_content, sort_seq) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        msg["local_id"], 34, msg["server_id"],
                        msg.get("real_sender_id", 1), msg["create_time"],
                        msg.get("message_content", "<msg><voicemsg /></msg>"),
                        None, msg["sort_seq"],
                    ),
                )
            conn.commit()

        with closing(sqlite3.connect(media_path)) as conn:
            conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
            conn.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (1, 'wxid_friend')")
            conn.execute(
                "CREATE TABLE VoiceInfo (chat_name_id INTEGER, svr_id INTEGER, "
                "local_id INTEGER, create_time INTEGER, voice_data BLOB)"
            )
            conn.executemany(
                "INSERT INTO VoiceInfo (chat_name_id, svr_id, local_id, create_time, voice_data) "
                "VALUES (?, ?, ?, ?, ?)",
                voice_rows,
            )
            conn.commit()

    def _message_dbs(self):
        return ["message\\message_0.db"]

    def _open(self, rel):
        return sqlite3.connect(self._paths[rel].as_uri() + "?mode=ro", uri=True)

    def search_contact(self, keyword):
        return [self.target.copy()]

    def get_self_info(self):
        return self.self_info.copy()

    def _nickname_index(self):
        return self.nicks.copy()


class VoiceExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = load_core()

    def test_sniff_voice_format(self):
        self.assertEqual(self.core._sniff_voice_format(b"#!SILK_V3abc"), "silk")
        self.assertEqual(self.core._sniff_voice_format(b"\x02#!SILK_V3abc"), "silk")
        self.assertEqual(self.core._sniff_voice_format(b"#!OPUS_RAW_V1\x02\x01\x00"), "opus_raw_v1")
        self.assertEqual(self.core._sniff_voice_format(b"OggS\x00\x02"), "ogg")
        self.assertEqual(self.core._sniff_voice_format(b"RIFF\x24\x00\x00\x00WAVE"), "wav")
        self.assertEqual(self.core._sniff_voice_format(b"#!AMR\n123"), "amr")
        self.assertEqual(self.core._sniff_voice_format(b"ID3\x03\x00"), "mp3")
        self.assertEqual(self.core._sniff_voice_format(b"\x00\x01\x02\x03"), "unknown")

    def test_opus_packet_samples_48k_rfc6716(self):
        # 0xb8 -> config=23 (CELT WB 20ms -> 960), code=0 (1 frame)
        self.assertEqual(self.core._opus_packet_samples_48k(b"\xb8\x00"), 960)
        # config=0 (SILK NB 10ms -> 480), code=1 (2 frames)
        self.assertEqual(self.core._opus_packet_samples_48k(bytes([(0 << 3) | 1, 0x00])), 960)
        # config=12 (Hybrid SWB 10ms -> 480), code=3 with 3 frames
        self.assertEqual(self.core._opus_packet_samples_48k(bytes([(12 << 3) | 3, 0x03, 0x00])), 1440)
        # config=16 (CELT NB 2.5ms -> 120), code=0
        self.assertEqual(self.core._opus_packet_samples_48k(bytes([16 << 3, 0x00])), 120)

        with self.assertRaises(ValueError):
            self.core._opus_packet_samples_48k(b"")
        with self.assertRaises(ValueError):
            self.core._opus_packet_samples_48k(bytes([(0 << 3) | 3]))
        with self.assertRaises(ValueError):
            self.core._opus_packet_samples_48k(bytes([(0 << 3) | 3, 0x00]))

    def test_wechat_opus_raw_to_ogg_pages_crc_and_pagination(self):
        # Include >255 byte packet and >50 packets to exercise multi-segment & multi-page logic.
        big_pkt = b"\xb8" + b"\xaa" * 300
        small_pkt = b"\xb8\x11\x22\x33"
        packets = [big_pkt] + [small_pkt] * 55
        raw = build_opus_raw_v1(packets, rate_code=2, channels=1, extra=0)

        ogg = self.core._wechat_opus_raw_to_ogg(raw)
        pages = parse_ogg_pages(ogg, self.core._ogg_crc32)

        self.assertGreaterEqual(len(pages), 4)  # BOS + Tags + >=2 audio pages
        self.assertEqual(pages[0]["header_type"], 0x02)
        self.assertEqual(pages[0]["granule"], 0)
        head = pages[0]["packets"][0]
        self.assertEqual(head[:8], b"OpusHead")
        ver, ch, pre_skip, rate, gain, mapping = struct.unpack_from("<BBHIhB", head, 8)
        self.assertEqual((ver, ch, pre_skip, rate, gain, mapping), (1, 1, 0, 16000, 0, 0))

        self.assertEqual(pages[1]["header_type"], 0x00)
        self.assertTrue(pages[1]["packets"][0].startswith(b"OpusTags"))

        # Verify lacing for the 301-byte packet: [255, 46]
        self.assertEqual(pages[2]["lacing"][:2], [255, 46])
        self.assertEqual(pages[-1]["header_type"], 0x04)
        self.assertEqual(pages[-1]["granule"], 56 * 960)
        decoded_packets = [pkt for p in pages[2:] for pkt in p["packets"]]
        self.assertEqual(decoded_packets, packets)

    def test_wechat_opus_raw_to_ogg_rejects_corrupt_streams(self):
        with self.assertRaises(ValueError):
            self.core._wechat_opus_raw_to_ogg(b"#!OPUS_RAW_V1\x02\x01\x00")
        with self.assertRaises(ValueError):
            self.core._wechat_opus_raw_to_ogg(b"#!OPUS_RAW_V1\x02\x01\x00\x05\x00\xb8\x01")
        with self.assertRaises(ValueError):
            self.core._wechat_opus_raw_to_ogg(b"#!OPUS_RAW_V1\x02\x01\x00\x00\x00")

    def test_decode_silk_cleans_up_44_byte_empty_wav_on_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            silk = root / "clip.silk"
            wav = root / "clip.wav"
            silk.write_bytes(b"#!SILK_V3bad")
            wav.write_bytes(b"RIFF" + b"\x00" * 40)  # Simulate stale 44-byte header

            def fake_run(cmd, **_kwargs):
                out_idx = cmd.index("-o") + 1
                Path(cmd[out_idx]).write_bytes(b"RIFF" + b"\x00" * 40)
                res = Mock()
                res.returncode = 1
                res.stderr = b"Error: invalid silk header"
                return res

            with (
                patch.object(self.core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(self.core.subprocess, "run", side_effect=fake_run),
            ):
                ok, reason = self.core._decode_silk_to_wav(silk, wav)

            self.assertFalse(ok)
            self.assertIn("SILK→WAV 失败", reason)
            self.assertFalse(wav.exists())

    def test_write_voice_opus_raw_soundfile_and_stale_cleanup(self):
        raw_opus = build_opus_raw_v1([b"\xb8\x01\x02"] * 4)
        with tempfile.TemporaryDirectory() as td:
            voice_dir = Path(td) / "voices"
            voice_dir.mkdir(parents=True)
            # Pre-seed stale failure artifacts from earlier version
            stale_silk = voice_dir / "100_1.silk"
            stale_wav = voice_dir / "100_1.wav"
            stale_silk.write_bytes(raw_opus)
            stale_wav.write_bytes(b"RIFF" + b"\x00" * 40)

            fake_sf = ModuleType("soundfile")

            class FakeArray:
                shape = (320, 1)

                def __len__(self):
                    return 320

                def __getitem__(self, item):
                    return self

                def clip(self, _a, _b):
                    return self

                def __mul__(self, _val):
                    return self

                def astype(self, _dt, copy=False):
                    return self

                def tobytes(self):
                    return b"\x02\x00" * 320

            fake_sf.read = Mock(return_value=(FakeArray(), 16000))

            row = {"local_id": 1, "sort_seq": 100, "server_id": 11, "create_time": 1700000000}
            with (
                patch.object(self.core, "_voice_data_from_row", return_value=(raw_opus, None)),
                patch.dict(sys.modules, {"soundfile": fake_sf}),
            ):
                media, reason, _ = self.core._write_voice_from_row(None, row, "wxid_friend", voice_dir)

            self.assertIsNone(reason)
            self.assertTrue(media["decoded"])
            self.assertEqual(media["format"], "wav")
            self.assertIsNone(media["silk_path"])
            self.assertTrue(Path(media["path"]).is_file())
            self.assertGreater(Path(media["path"]).stat().st_size, 44)
            self.assertFalse(stale_silk.exists())

    def test_write_voice_opus_raw_ffmpeg_fallback(self):
        raw_opus = build_opus_raw_v1([b"\xb8\x01\x02"] * 4)
        valid_wav = build_minimal_wav_bytes()

        def fake_run(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(valid_wav)
            res = Mock()
            res.returncode = 0
            res.stderr = b""
            return res

        with tempfile.TemporaryDirectory() as td:
            voice_dir = Path(td) / "voices"
            row = {"local_id": 2, "sort_seq": 200, "server_id": 22, "create_time": 1700000000}
            with (
                patch.object(self.core, "_voice_data_from_row", return_value=(raw_opus, None)),
                patch.dict(sys.modules, {"soundfile": None}),
                patch.object(self.core, "_find_ffmpeg", return_value="ffmpeg.exe"),
                patch.object(self.core.subprocess, "run", side_effect=fake_run),
            ):
                media, reason, _ = self.core._write_voice_from_row(None, row, "wxid_friend", voice_dir)

            self.assertIsNone(reason)
            self.assertTrue(media["decoded"])
            self.assertEqual(media["format"], "wav")
            self.assertTrue(Path(media["path"]).is_file())

    def test_write_voice_opus_raw_no_decoder_falls_back_to_ogg(self):
        raw_opus = build_opus_raw_v1([b"\xb8\x01\x02"] * 4)
        with tempfile.TemporaryDirectory() as td:
            voice_dir = Path(td) / "voices"
            row = {"local_id": 3, "sort_seq": 300, "server_id": 33, "create_time": 1700000000}
            with (
                patch.object(self.core, "_voice_data_from_row", return_value=(raw_opus, None)),
                patch.dict(sys.modules, {"soundfile": None}),
                patch.object(self.core, "_find_ffmpeg", return_value=None),
            ):
                media, reason, _ = self.core._write_voice_from_row(None, row, "wxid_friend", voice_dir)

            self.assertFalse(media["decoded"])
            self.assertEqual(media["format"], "ogg")
            self.assertIsNone(media["silk_path"])
            self.assertIn("Opus→WAV 失败", reason)
            out = Path(media["path"])
            self.assertTrue(out.is_file())
            self.assertEqual(out.suffix, ".ogg")
            self.assertTrue(out.read_bytes().startswith(b"OggS"))

    def test_export_chat_mixed_silk_and_opus_transcribe_and_cache(self):
        silk_data = b"#!SILK_V3fake_silk_payload"
        opus_data = build_opus_raw_v1([b"\xb8\x01\x02"] * 4)
        valid_wav = build_minimal_wav_bytes()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_root = root / "db"
            db_root.mkdir()
            out_root = root / "out"
            local_appdata = root / "localappdata"

            messages = [
                {"local_id": 1, "server_id": 101, "create_time": 1700000001, "sort_seq": 10},
                {"local_id": 2, "server_id": 102, "create_time": 1700000002, "sort_seq": 20},
            ]
            voice_rows = [
                (1, 101, 1, 1700000001, silk_data),
                (1, 102, 2, 1700000002, opus_data),
            ]
            fake_db = FakeVoiceDB(db_root, voice_rows, messages)

            def fake_silk_decode(_silk_path, wav_path):
                wav_path.write_bytes(valid_wav)
                return True, None

            def fake_audio_decode(_bytes, _ext, wav_path):
                wav_path.write_bytes(valid_wav)
                return True, None

            fake_recognizer = object()
            asr_calls = []

            def fake_transcribe(_recognizer, wav_path):
                asr_calls.append(wav_path.name)
                return f"转写-{wav_path.stem}", None

            with (
                patch.dict(os.environ, {"LOCALAPPDATA": str(local_appdata)}),
                patch.object(self.core, "WeChatDB", return_value=fake_db),
                patch.object(self.core, "MediaDownloader", return_value=object()),
                patch.object(self.core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(self.core, "local_asr_status", return_value=(True, "")),
                patch.object(self.core, "_create_local_asr_recognizer", return_value=fake_recognizer),
                patch.object(self.core, "_decode_silk_to_wav", side_effect=fake_silk_decode),
                patch.object(self.core, "_decode_audio_bytes_to_wav", side_effect=fake_audio_decode),
                patch.object(self.core, "_transcribe_wav_local", side_effect=fake_transcribe),
            ):
                res1 = self.core.export_chat(
                    "Friend",
                    out_root=out_root,
                    export_voices=True,
                    transcribe_voices=True,
                )
                stats1 = res1["media_stats"]
                self.assertEqual(stats1["voices_requested"], 2)
                self.assertEqual(stats1["voices_exported"], 2)
                self.assertEqual(stats1["voices_decoded"], 2)
                self.assertEqual(stats1["voice_transcripts"], 2)
                self.assertEqual(stats1["voice_transcripts_local"], 2)
                self.assertEqual(stats1["voice_transcripts_cached"], 0)
                self.assertEqual(stats1["voice_transcripts_failed"], 0)
                self.assertEqual(len(asr_calls), 2)

                # Re-exporting should reuse voice_asr_cache.json for both SILK and OPUS voices
                res2 = self.core.export_chat(
                    "Friend",
                    out_root=out_root,
                    export_voices=True,
                    transcribe_voices=True,
                )
                stats2 = res2["media_stats"]
                self.assertEqual(stats2["voice_transcripts"], 2)
                self.assertEqual(stats2["voice_transcripts_local"], 2)
                self.assertEqual(stats2["voice_transcripts_cached"], 2)
                self.assertEqual(stats2["voice_transcripts_failed"], 0)
                self.assertEqual(len(asr_calls), 2)

            data = json.loads(Path(res2["json"]).read_text(encoding="utf-8-sig"))
            self.assertEqual(
                [m["transcript"] for m in data["messages"]],
                ["转写-10_1", "转写-20_2"],
            )


if __name__ == "__main__":
    unittest.main()
